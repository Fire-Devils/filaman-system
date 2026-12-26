"""Central spool event log.

Every change to a tracked spool field ends up in exactly one event that records
the field's value before and after the change, in ``meta["changes"]``::

    {"remaining_weight_g": [30.0, 0.0], "last_used_at": ["2026-…", "2026-…"]}

- ``SpoolEventLog.record`` is the intended way to change tracked fields: the
  caller passes target values, the log applies them and writes the event.
- ``app.core.spool_event_listener`` logs every other ORM change of a tracked
  field (PATCH, the Spoolman API, plugins, …) with source ``untracked``.
- ``SpoolEventLog.undo_from`` undoes the newest events: it checks that each field
  still holds the event's "after" value and puts "before" back. Anything that
  bypassed the ORM (bulk SQL, direct database edits) makes it refuse instead.

Deleting an event from the middle of the history is not supported: it would
need a replay of every later event.
"""

from __future__ import annotations

from datetime import datetime, timezone
from math import isclose
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.location import Location
from app.models.print_job import PrintJobUsage
from app.models.spool import Spool, SpoolEvent, SpoolStatus

TRACKED_FIELDS = (
    "remaining_weight_g",
    "empty_spool_weight_g",
    "status_id",
    "location_id",
    "opened_at",
    "archived_at",
    "last_used_at",
    "last_dried_at",
)
# Recorded and restored along with a tracked change, but not tracked on their
# own: the listener does not log plain edits of them. An undo therefore cannot
# tell a later edit from a mistake, so it restores them only if they still hold
# the event's "after" value and otherwise leaves the newer value alone.
COMPANION_FIELDS = ("initial_total_weight_g",)
DATETIME_FIELDS = frozenset({"opened_at", "archived_at", "last_used_at", "last_dried_at"})
CHANGES_KEY = "changes"
CLAIMS_KEY = "spool_event_claims"

ARCHIVED_STATUS_KEY = "archived"
# Moving a spool from 'new' to one of these starts its moisture exposure.
NEW_STATUS_KEY = "new"
OPENING_STATUS_KEYS = frozenset({"opened", "active", "drying"})

# Event types that change spool state. Written before change tracking existed
# (no "changes" key), they cannot be undone; other types without it are
# informational and are simply removed by an undo.
STATE_EVENT_TYPES = frozenset(
    {
        "print_consumption",
        "measurement",
        "manual_adjust",
        "spool_full",
        "spool_full_undone",
        "move_location",
        "dried",
    }
)

_MISSING = object()


class SpoolEventLogError(Exception):
    """An undo was refused; ``detail`` is the API payload, nothing changed."""

    def __init__(self, code: str, status_code: int, detail: dict[str, Any]):
        super().__init__(code)
        self.code = code
        self.status_code = status_code
        self.detail = {"code": code, **detail}


# --- values ---------------------------------------------------------------


def normalize(field: str, value: Any) -> Any:
    """Datetimes are kept as aware UTC so a database round trip is lossless."""
    if value is not None and field in DATETIME_FIELDS:
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return value


def dump(field: str, value: Any) -> Any:
    """JSON-safe form of a tracked value, as stored in meta["changes"]."""
    value = normalize(field, value)
    return value.isoformat() if isinstance(value, datetime) else value


def parse(field: str, raw: Any) -> Any:
    """Inverse of dump()."""
    if raw is None or field not in DATETIME_FIELDS:
        return raw
    return normalize(field, datetime.fromisoformat(raw))


def same(field: str, current: Any, recorded: Any) -> bool:
    """Does the spool's current value equal a recorded (dumped) value?"""
    if field in DATETIME_FIELDS:
        return normalize(field, current) == parse(field, recorded)
    if current is None or recorded is None:
        return current is None and recorded is None
    if isinstance(current, (int, float)) and isinstance(recorded, (int, float)):
        return isclose(float(current), float(recorded), abs_tol=1e-6)
    return current == recorded


def link_columns(diff: dict[str, list[Any]]) -> dict[str, Any]:
    """from_/to_ status and location columns, filled from a change set."""
    columns: dict[str, Any] = {}
    if "status_id" in diff:
        columns["from_status_id"], columns["to_status_id"] = diff["status_id"]
    if "location_id" in diff:
        columns["from_location_id"], columns["to_location_id"] = diff["location_id"]
    return columns


def status_changes(
    spool: Spool, old_key: str | None, new_status: SpoolStatus, at: datetime
) -> dict[str, Any]:
    """Target values for a status change, including opened_at and archived_at.

    opened_at is set on the first move from 'new' to opened/active/drying and
    cleared when the spool goes back to 'new'.
    archived_at is set when the spool enters "archived" (re-archiving keeps the
    date, a client date in the future is capped at now) and cleared when it
    leaves.
    """
    changes: dict[str, Any] = {"status_id": new_status.id}
    new_key = new_status.key
    if old_key == "new" and new_key in OPENING_STATUS_KEYS and spool.opened_at is None:
        changes["opened_at"] = at
    elif new_key == NEW_STATUS_KEY and spool.opened_at is not None:
        changes["opened_at"] = None
    if new_key == ARCHIVED_STATUS_KEY:
        if old_key != ARCHIVED_STATUS_KEY:
            changes["archived_at"] = min(
                normalize("archived_at", at), datetime.now(timezone.utc)
            )
    elif spool.archived_at is not None:
        changes["archived_at"] = None
    return changes


# --- claims: fields already logged in this transaction --------------------


def claim(info: dict, spool_id: int, field: str, value: Any) -> None:
    """Tell the catch-all listener this value is already in an event."""
    info.setdefault(CLAIMS_KEY, {})[(spool_id, field)] = dump(field, value)


def is_claimed(info: dict, spool_id: int, field: str, value: Any) -> bool:
    return info.get(CLAIMS_KEY, {}).get((spool_id, field), _MISSING) == dump(field, value)


def summary(spool: Spool) -> dict[str, Any]:
    return {
        "remaining_weight_g": spool.remaining_weight_g,
        "status": spool.status.key if spool.status else None,
        "location_id": spool.location_id,
    }


# --- the log ----------------------------------------------------------------


class SpoolEventLog:
    """The only code that changes tracked spool fields on purpose."""

    def __init__(self, db: AsyncSession):
        self.db = db

    def _apply(self, spool: Spool, changes: dict[str, Any] | None) -> dict[str, list[Any]]:
        diff: dict[str, list[Any]] = {}
        for field, new in (changes or {}).items():
            if field not in TRACKED_FIELDS and field not in COMPANION_FIELDS:
                raise ValueError(f"{field} is not a tracked spool field")
            new = normalize(field, new)
            old = getattr(spool, field)
            if dump(field, old) == dump(field, new):
                continue
            diff[field] = [dump(field, old), dump(field, new)]
            setattr(spool, field, new)
            if field in TRACKED_FIELDS:
                claim(self.db.info, spool.id, field, new)
        return diff

    async def record(
        self,
        spool: Spool,
        event_type: str,
        *,
        event_at: datetime,
        changes: dict[str, Any] | None = None,
        principal: Any = None,
        source: str | None = None,
        note: str | None = None,
        meta: dict[str, Any] | None = None,
        skip_if_unchanged: bool = False,
        **columns: Any,
    ) -> SpoolEvent | None:
        """Apply ``changes`` (field -> target value) and write one event.

        ``columns`` sets further event columns (delta_weight_g,
        measured_weight_g, …) and may override the from_/to_ columns derived
        from the changes. With ``skip_if_unchanged`` nothing is written when no
        field actually changes (returns None). Does not commit.
        """
        diff = self._apply(spool, changes)
        if skip_if_unchanged and not diff:
            return None
        values: dict[str, Any] = {
            "spool_id": spool.id,
            "filament_id": spool.filament_id,
            "event_type": event_type,
            "event_at": event_at,
            "user_id": getattr(principal, "user_id", None),
            "device_id": getattr(principal, "device_id", None),
            "source": source,
            "note": note,
            "meta": {**(meta or {}), CHANGES_KEY: diff},
            **link_columns(diff),
        }
        values.update(columns)
        event = SpoolEvent(**values)
        self.db.add(event)
        await self.db.flush()
        return event

    async def amend(
        self,
        event: SpoolEvent,
        spool: Spool,
        changes: dict[str, Any],
        meta: dict[str, Any] | None = None,
        **columns: Any,
    ) -> SpoolEvent:
        """Fold a further change into an event (consumption merging).

        Each field keeps its first "before" and moves its "after". Only valid
        while the event is the newest non-automatic one of the spool.
        """
        diff = self._apply(spool, changes)
        merged_meta = {**(event.meta or {}), **(meta or {})}
        merged = dict(merged_meta.get(CHANGES_KEY) or {})
        for field, (before, after) in diff.items():
            merged[field] = [merged[field][0], after] if field in merged else [before, after]
        merged_meta[CHANGES_KEY] = merged
        event.meta = merged_meta
        for name, value in columns.items():
            setattr(event, name, value)
        await self.db.flush()
        return event

    def claim_current(self, spool: Spool) -> None:
        """Mark the spool's current tracked values as logged (e.g. after a reset
        that deleted the events instead of recording new ones)."""
        for field in TRACKED_FIELDS:
            claim(self.db.info, spool.id, field, getattr(spool, field))

    # --- undo -------------------------------------------------------------

    async def lock(self, spool: Spool) -> None:
        """Reload the tracked fields under a write lock held until commit."""
        if self.db.get_bind().dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. A no-op UPDATE starts its write transaction.
            await self.db.execute(
                update(Spool)
                .where(Spool.id == spool.id)
                .values(updated_at=Spool.updated_at)
                .execution_options(synchronize_session=False)
            )
        await self.db.refresh(
            spool, [*TRACKED_FIELDS, *COMPANION_FIELDS, "status"], with_for_update=True
        )

    async def newest_event_id(self, spool_id: int) -> int | None:
        result = await self.db.execute(
            select(func.max(SpoolEvent.id)).where(SpoolEvent.spool_id == spool_id)
        )
        return result.scalar_one_or_none()

    async def _require_event(self, spool: Spool, event_id: int) -> None:
        found = await self.db.execute(
            select(SpoolEvent.id).where(
                SpoolEvent.id == event_id, SpoolEvent.spool_id == spool.id
            )
        )
        if found.scalar_one_or_none() is None:
            raise SpoolEventLogError("event_not_found", 404, {"event_id": event_id})

    async def _resolve_trigger(self, spool: Spool, event_id: int) -> int:
        """Follow ``trigger_event_id`` of automatic events back to the cause."""
        for _ in range(20):
            event = await self.db.get(SpoolEvent, event_id)
            meta = (event.meta if event else None) or {}
            trigger_id = meta.get("trigger_event_id")
            if not meta.get("auto") or not isinstance(trigger_id, int) or trigger_id >= event_id:
                break
            trigger = await self.db.get(SpoolEvent, trigger_id)
            if trigger is None or trigger.spool_id != spool.id:
                break
            event_id = trigger_id
        return event_id

    async def is_fully_tracked(self, spool_id: int) -> bool:
        """True if every event of the spool can be undone exactly."""
        result = await self.db.execute(
            select(SpoolEvent).where(SpoolEvent.spool_id == spool_id)
        )
        return not any(self._untracked_state_event(e) for e in result.scalars())

    @staticmethod
    def _untracked_state_event(event: SpoolEvent) -> bool:
        if CHANGES_KEY in (event.meta or {}):
            return False
        return (
            event.event_type in STATE_EVENT_TYPES
            or event.to_status_id is not None
            or event.to_location_id is not None
        )

    async def undo_from(self, spool: Spool, first_event_id: int) -> dict[str, Any]:
        """Undo ``first_event_id`` and every newer event, newest first by id.

        Each event's recorded "before" values are put back after checking that
        the spool still holds its "after" values; then the event is deleted.
        The caller holds the lock (lock()) and commits or rolls back; on an
        error nothing must be committed. Raises SpoolEventLogError:
        event_not_found (404), not_reversible, untracked_change,
        status_missing (409).

        If ``first_event_id`` is an automatic event (``meta.auto`` with a
        ``trigger_event_id``), the undo starts at the event that caused it.
        """
        await self._require_event(spool, first_event_id)
        first_event_id = await self._resolve_trigger(spool, first_event_id)
        result = await self.db.execute(
            select(SpoolEvent)
            .where(SpoolEvent.spool_id == spool.id, SpoolEvent.id >= first_event_id)
            .order_by(SpoolEvent.id.desc())
        )
        events = list(result.scalars())
        before = summary(spool)
        warnings: list[dict[str, Any]] = []
        for event in events:
            await self._revert(spool, event, warnings)
        ids = [e.id for e in events]
        if ids:
            await self.db.execute(
                update(PrintJobUsage)
                .where(PrintJobUsage.spool_event_id.in_(ids))
                .values(spool_event_id=None)
                .execution_options(synchronize_session=False)
            )
            for event in events:
                await self.db.delete(event)
        await self.db.flush()
        await self.db.refresh(spool, ["status"])
        return {
            "spool_id": spool.id,
            "undone_count": len(events),
            "undone": [
                {"id": e.id, "event_type": e.event_type, "event_at": e.event_at}
                for e in events
            ],
            "warnings": warnings,
            "before": before,
            "after": summary(spool),
        }

    async def _revert(
        self, spool: Spool, event: SpoolEvent, warnings: list[dict[str, Any]]
    ) -> None:
        meta = event.meta or {}
        changes = meta.get(CHANGES_KEY)
        if changes is None:
            if self._untracked_state_event(event):
                raise SpoolEventLogError(
                    "not_reversible",
                    409,
                    {
                        "event_id": event.id,
                        "event_type": event.event_type,
                        "reason": "written_before_change_tracking",
                    },
                )
            return  # informational event: nothing to restore
        for field, pair in changes.items():
            companion = field in COMPANION_FIELDS
            if (
                not (companion or field in TRACKED_FIELDS)
                or not isinstance(pair, list)
                or len(pair) != 2
            ):
                raise SpoolEventLogError(
                    "not_reversible",
                    409,
                    {"event_id": event.id, "event_type": event.event_type, "reason": "unknown_change"},
                )
            before, after = pair
            current = getattr(spool, field)
            if not same(field, current, after):
                if companion:
                    continue
                raise SpoolEventLogError(
                    "untracked_change",
                    409,
                    {
                        "event_id": event.id,
                        "event_type": event.event_type,
                        "field": field,
                        "expected": after,
                        "current": dump(field, current),
                    },
                )
            value = await self._restorable(field, parse(field, before), event, warnings)
            setattr(spool, field, value)
            if not companion:
                claim(self.db.info, spool.id, field, value)
        if event.event_type == "spool_full_undone":
            await self._reopen_spool_full(event)

    async def _restorable(
        self, field: str, value: Any, event: SpoolEvent, warnings: list[dict[str, Any]]
    ) -> Any:
        if value is None:
            if field == "status_id":
                raise SpoolEventLogError(
                    "not_reversible", 409, {"event_id": event.id, "reason": "no_previous_status"}
                )
            return None
        if field == "status_id" and await self.db.get(SpoolStatus, value) is None:
            raise SpoolEventLogError(
                "status_missing", 409, {"event_id": event.id, "status_id": value}
            )
        if field == "location_id" and await self.db.get(Location, value) is None:
            warnings.append({"code": "location_missing", "event_id": event.id, "location_id": value})
            return None
        return value

    async def _reopen_spool_full(self, undo_event: SpoolEvent) -> None:
        """Rewinding an undo of spool_full makes that spool_full active again."""
        target_id = (undo_event.meta or {}).get("undone_event_id")
        target = await self.db.get(SpoolEvent, target_id) if target_id else None
        if target is not None:
            target_meta = dict(target.meta or {})
            target_meta.pop("undone", None)
            target_meta.pop("undone_at", None)
            target.meta = target_meta
