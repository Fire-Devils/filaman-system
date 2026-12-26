from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any

from sqlalchemy import select, update, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.rfid import rfid_hex_key, rfid_storage_value, rfid_uids_equal
from app.core.security import Principal
from app.models import (
    AppSettings,
    Filament,
    Location,
    PrintJobUsage,
    Spool,
    SpoolEvent,
    SpoolStatus,
)
from app.services.spool_event_log import (
    ARCHIVED_STATUS_KEY,
    CHANGES_KEY,
    OPENING_STATUS_KEYS,
    SpoolEventLog,
    SpoolEventLogError,
    status_changes,
    same,
    summary,
)

# Aggregation window for consumption events (in minutes)
# Events within this window from the same source will be aggregated
CONSUMPTION_AGGREGATION_WINDOW_MINUTES = 5

# Sentinel for "argument not supplied" in set_rfid_uids (None means "clear").
_UNSET: Any = object()

__all__ = [
    "ARCHIVED_STATUS_KEY",
    "CONSUMPTION_AGGREGATION_WINDOW_MINUTES",
    "OPENING_STATUS_KEYS",
    "RfidChange",
    "RfidSlotsFullError",
    "SpoolEventLogError",
    "SpoolFullRuleError",
    "SpoolService",
]


class RfidSlotsFullError(Exception):
    """Both RFID slots of the spool are taken and replacing was not allowed."""


class SpoolFullRuleError(Exception):
    """Business-rule failure of the spool-full flow; detail is the API payload."""

    def __init__(self, code: str, detail: dict[str, Any]):
        super().__init__(code)
        self.code = code
        self.detail = detail


@dataclass
class RfidChange:
    """Outcome of an RFID add: who lost the chip, and what this spool dropped."""

    removed_from: list[str] = field(default_factory=list)
    replaced_uid: str | None = None
    replaced_slot: int | None = None
    already_assigned: bool = False


class SpoolService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.log = SpoolEventLog(db)

    async def get_spool(self, spool_id: int) -> Spool | None:
        result = await self.db.execute(
            select(Spool)
            .where(Spool.id == spool_id)
            .options(
                selectinload(Spool.filament).selectinload(Filament.manufacturer),
                selectinload(Spool.status), selectinload(Spool.location),
            )
        )
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # RFID: two chips per spool (rfid_uid + rfid_uid_2)
    # ------------------------------------------------------------------

    @staticmethod
    def _uid_filter(column, uid: str):
        """Compare a stored UID without changing its persisted spelling."""
        raw = uid.strip().upper()
        conditions = [func.upper(func.trim(column)) == raw]
        hex_key = rfid_hex_key(uid)
        if hex_key is not None:
            stored_hex = func.upper(
                func.replace(
                    func.replace(func.replace(func.trim(column), ":", ""), "-", ""),
                    " ",
                    "",
                )
            )
            conditions.append(stored_hex == hex_key)
        return or_(*conditions)

    @classmethod
    def _rfid_filter(cls, uid: str):
        """SQL condition: either RFID slot holds ``uid`` in any hex spelling."""
        return or_(
            cls._uid_filter(Spool.rfid_uid, uid),
            cls._uid_filter(Spool.rfid_uid_2, uid),
        )

    @staticmethod
    def _normalize_slots(spool: Spool) -> None:
        """Keep the invariant: rfid_uid is filled before rfid_uid_2, no duplicates."""
        if spool.rfid_uid and spool.rfid_uid_2 and rfid_uids_equal(
            spool.rfid_uid, spool.rfid_uid_2
        ):
            spool.rfid_uid_2 = None
        if spool.rfid_uid is None and spool.rfid_uid_2 is not None:
            spool.rfid_uid, spool.rfid_uid_2 = spool.rfid_uid_2, None

    @staticmethod
    def spool_has_rfid(spool: Spool, uid: str | None) -> bool:
        return rfid_uids_equal(spool.rfid_uid, uid) or rfid_uids_equal(
            spool.rfid_uid_2, uid
        )

    async def find_spool_by_rfid(
        self, uid: str | None, *, exclude_spool_id: int | None = None
    ) -> Spool | None:
        """Find the spool owning ``uid`` in either slot (no relationships loaded)."""
        if not uid or not uid.strip():
            return None
        query = select(Spool).where(self._rfid_filter(uid))
        if exclude_spool_id is not None:
            query = query.where(Spool.id != exclude_spool_id)
        result = await self.db.execute(query.limit(1))
        return result.scalar_one_or_none()

    async def release_rfid_uid(
        self,
        uid: str,
        *,
        exclude_spool_id: int | None = None,
        exclude_location_id: int | None = None,
    ) -> list[str]:
        """Take ``uid`` away from every other spool slot and location identifier.

        Flushes before returning so a subsequent assignment of the same UID
        cannot trip the unique indexes.  Returns human-readable owners that
        lost the chip (same wording the write-tag flow has always reported).
        """
        removed: list[str] = []
        spool_query = select(Spool).where(self._rfid_filter(uid))
        if exclude_spool_id is not None:
            spool_query = spool_query.where(Spool.id != exclude_spool_id)
        for other in (await self.db.execute(spool_query)).scalars().all():
            if rfid_uids_equal(other.rfid_uid, uid):
                other.rfid_uid = None
            if rfid_uids_equal(other.rfid_uid_2, uid):
                other.rfid_uid_2 = None
            self._normalize_slots(other)
            removed.append(f"Spule #{other.id}")

        loc_query = select(Location).where(self._uid_filter(Location.identifier, uid))
        if exclude_location_id is not None:
            loc_query = loc_query.where(Location.id != exclude_location_id)
        for loc in (await self.db.execute(loc_query)).scalars().all():
            loc.identifier = None
            removed.append(f"Standort '{loc.name}'")

        if removed:
            await self.db.flush()
        return removed

    async def set_rfid_uids(
        self,
        spool: Spool,
        *,
        rfid_uid: str | None = _UNSET,
        rfid_uid_2: str | None = _UNSET,
    ) -> list[str]:
        """Set one or both RFID slots to the given values (None clears a slot).

        Submitted spelling is preserved. Values are normalised only for
        comparison; equivalent spellings collapse as duplicates. The primary
        slot is back-filled from the secondary so ``rfid_uid`` is never empty
        while a chip exists. Any UID new to this spool is stolen from other
        owners. Returns previous owners. Flushes, does not commit.
        """
        primary = (
            spool.rfid_uid if rfid_uid is _UNSET else rfid_storage_value(rfid_uid)
        )
        secondary = (
            spool.rfid_uid_2
            if rfid_uid_2 is _UNSET
            else rfid_storage_value(rfid_uid_2)
        )
        if primary and secondary and rfid_uids_equal(primary, secondary):
            secondary = None
        if primary is None and secondary is not None:
            primary, secondary = secondary, None

        removed: list[str] = []
        for new_uid in (primary, secondary):
            if new_uid and not self.spool_has_rfid(spool, new_uid):
                removed.extend(
                    await self.release_rfid_uid(new_uid, exclude_spool_id=spool.id)
                )

        spool.rfid_uid = primary
        spool.rfid_uid_2 = secondary
        await self.db.flush()
        return removed

    async def add_rfid_uid(
        self,
        spool: Spool,
        uid: str,
        *,
        replace_secondary: bool = False,
        replace_slot: int | None = None,
    ) -> RfidChange:
        """Attach ``uid`` to the first free slot of ``spool``.

        No-op when the chip is already on this spool.  ``replace_slot`` (1 or
        2) forces the chip into that slot, replacing whatever is there — the
        UI offers this when both slots are full (e.g. tag 1 fell off).
        Otherwise, when both slots are taken the secondary is replaced if
        ``replace_secondary`` is set (write-tag flow: the chip is already
        physically written, so refusing would desync DB and chip), else
        :class:`RfidSlotsFullError`.
        """
        stored_uid = rfid_storage_value(uid)
        if stored_uid is None:
            raise ValueError("RFID UID must not be empty")
        if self.spool_has_rfid(spool, stored_uid):
            return RfidChange(already_assigned=True)
        if replace_slot in (1, 2):
            if replace_slot == 1:
                replaced = spool.rfid_uid
                removed = await self.set_rfid_uids(spool, rfid_uid=stored_uid)
            else:
                replaced = spool.rfid_uid_2
                removed = await self.set_rfid_uids(spool, rfid_uid_2=stored_uid)
            return RfidChange(
                removed_from=removed,
                replaced_uid=replaced,
                replaced_slot=replace_slot if replaced else None,
            )
        if spool.rfid_uid is None:
            return RfidChange(removed_from=await self.set_rfid_uids(spool, rfid_uid=stored_uid))
        if spool.rfid_uid_2 is None:
            return RfidChange(removed_from=await self.set_rfid_uids(spool, rfid_uid_2=stored_uid))
        if not replace_secondary:
            raise RfidSlotsFullError(
                f"Spool #{spool.id} already has two RFID tags; remove one first"
            )
        replaced = spool.rfid_uid_2
        removed = await self.set_rfid_uids(spool, rfid_uid_2=stored_uid)
        return RfidChange(removed_from=removed, replaced_uid=replaced, replaced_slot=2)

    async def remove_rfid_uid(self, spool: Spool, uid: str) -> bool:
        """Detach ``uid`` from whichever slot holds it. Returns False if absent."""
        if rfid_uids_equal(spool.rfid_uid, uid):
            await self.set_rfid_uids(spool, rfid_uid=None)
            return True
        if rfid_uids_equal(spool.rfid_uid_2, uid):
            await self.set_rfid_uids(spool, rfid_uid_2=None)
            return True
        return False

    async def get_spool_by_identifier(
        self, rfid_uid: str | None, external_id: str | None
    ) -> Spool | None:
        if rfid_uid and rfid_uid.strip():
            result = await self.db.execute(
                select(Spool)
                .where(self._rfid_filter(rfid_uid))
                .options(
                    selectinload(Spool.filament).selectinload(Filament.manufacturer),
                    selectinload(Spool.status), selectinload(Spool.location),
                )
                .limit(1)
            )
            spool = result.scalar_one_or_none()
            if spool:
                return spool
        if external_id:
            result = await self.db.execute(
                select(Spool)
                .where(Spool.external_id == external_id)
                .options(
                    selectinload(Spool.filament).selectinload(Filament.manufacturer),
                    selectinload(Spool.status), selectinload(Spool.location),
                )
            )
            return result.scalar_one_or_none()
        return None

    def _get_tara(self, spool: Spool, core_weight_g: float = 0.0) -> float | None:
        base = None
        if spool.empty_spool_weight_g is not None:
            base = spool.empty_spool_weight_g
        elif spool.filament and spool.filament.default_spool_weight_g is not None:
            base = spool.filament.default_spool_weight_g
        if base is None:
            return None
        return base + core_weight_g

    async def _resolve_core_weight(self, spool: Spool) -> float:
        """Return the effective core weight for a spool.

        Priority:
        1. Per-spool spool_core_weight_g (including explicit 0 to disable default)
        2. Global default_spool_core_weight_g from AppSettings
        3. 0 (no adjustment)
        """
        if spool.spool_core_weight_g is not None:
            return spool.spool_core_weight_g
        settings_result = await self.db.execute(
            select(AppSettings).where(AppSettings.id == 1)
        )
        app_settings = settings_result.scalar_one_or_none()
        if app_settings and app_settings.default_spool_core_weight_g is not None:
            return app_settings.default_spool_core_weight_g
        return 0.0

    async def _get_status_by_key(self, key: str) -> SpoolStatus | None:
        result = await self.db.execute(
            select(SpoolStatus).where(SpoolStatus.key == key)
        )
        return result.scalar_one_or_none()

    async def _get_consumption_by_source_event_key(
        self,
        spool_id: int,
        source_event_key: str,
    ) -> SpoolEvent | None:
        """Return the print_consumption event already tagged with this key, if any."""
        result = await self.db.execute(
            select(SpoolEvent)
            .where(
                SpoolEvent.spool_id == spool_id,
                SpoolEvent.event_type == "print_consumption",
                SpoolEvent.meta["source_event_key"].as_string() == source_event_key,
            )
            .order_by(SpoolEvent.event_at.desc())
            .limit(1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def _get_aggregatable_consumption_event(
        self,
        spool_id: int,
        source: str,
        current_time: datetime,
    ) -> SpoolEvent | None:
        """
        Find a recent consumption event that can be aggregated with a new one.

        Returns the most recent print_consumption event for this spool if:
        - It's from the same source
        - It's within the aggregation window (5 minutes)
        - It is not an idempotent keyed event (those must stay single-shot)
        - It records its changes, so merging keeps each first "before"
        - It is still the newest event apart from automatic follow-ups: rewind
          undoes events newest first, so grams must not be folded in out of order

        Otherwise returns None (a new event should be created).
        """
        window_start = current_time - timedelta(
            minutes=CONSUMPTION_AGGREGATION_WINDOW_MINUTES
        )

        result = await self.db.execute(
            select(SpoolEvent)
            .where(
                SpoolEvent.spool_id == spool_id,
                SpoolEvent.event_type == "print_consumption",
                SpoolEvent.source == source,
                SpoolEvent.event_at >= window_start,
                # Keyed events are idempotent one-shots; never fold other
                # consumptions into them (or vice versa via a later lookup).
                SpoolEvent.meta["source_event_key"].as_string().is_(None),
            )
            .order_by(SpoolEvent.event_at.desc())
            .limit(1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        candidate = result.scalar_one_or_none()
        if candidate is None or CHANGES_KEY not in (candidate.meta or {}):
            return None
        later = await self.db.execute(
            select(SpoolEvent.meta).where(
                SpoolEvent.spool_id == spool_id, SpoolEvent.id > candidate.id
            )
        )
        if any(not (meta or {}).get("auto") for meta in later.scalars()):
            return None
        return candidate

    async def _current_status_key(self, spool: Spool) -> str | None:
        """Key of spool.status_id; the status relationship may be stale."""
        status = await self.db.get(SpoolStatus, spool.status_id)
        return status.key if status else None

    async def _handle_auto_empty(
        self,
        spool: Spool,
        remaining: float,
        trigger_event_id: int,
        event_at: datetime,
    ) -> None:
        if remaining != 0:
            return
        old_key = await self._current_status_key(spool)
        if old_key == "empty":
            return
        empty_status = await self._get_status_by_key("empty")
        if empty_status:
            await self.log.record(
                spool,
                "empty",
                event_at=event_at,
                source="system",
                changes=status_changes(spool, old_key, empty_status, event_at),
                meta={"auto": True, "trigger_event_id": trigger_event_id},
            )

    async def set_status(
        self,
        spool: Spool,
        new_status: SpoolStatus,
        at: datetime,
        *,
        principal: Principal | None = None,
        source: str = "ui",
        note: str | None = None,
        meta: dict[str, Any] | None = None,
        always_log: bool = False,
    ) -> SpoolEvent | None:
        """Change the status and log it as an event of type ``new_status.key``.

        Keeps opened_at and archived_at in step (see status_changes). A move to
        the status the spool already has writes nothing, unless ``always_log``.
        Does not commit.
        """
        old_id = spool.status_id
        if old_id == new_status.id and not always_log:
            return None
        old_key = await self._current_status_key(spool)
        return await self.log.record(
            spool,
            new_status.key,
            event_at=at,
            principal=principal,
            source=source,
            note=note,
            meta=meta,
            changes=status_changes(spool, old_key, new_status, at),
            from_status_id=old_id,
            to_status_id=new_status.id,
        )

    async def _handle_auto_opened(
        self,
        spool: Spool,
        event_at: datetime,
        trigger_event_id: int | None = None,
    ) -> None:
        """Auto-transition from 'new' to 'opened' when weight changes."""
        if await self._current_status_key(spool) != "new":
            return
        opened_status = await self._get_status_by_key("opened")
        if opened_status:
            await self.log.record(
                spool,
                "opened",
                event_at=event_at,
                source="system",
                changes=status_changes(spool, "new", opened_status, event_at),
                meta={
                    "auto": True,
                    "reason": "weight_changed",
                    "trigger_event_id": trigger_event_id,
                },
            )

    async def lock_balance(self, spool: Spool) -> None:
        """Refresh the current balance under a write lock held until commit."""
        if self.db.get_bind().dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. A no-op UPDATE starts its write transaction.
            await self.db.execute(
                update(Spool)
                .where(Spool.id == spool.id)
                .values(updated_at=Spool.updated_at)
                .execution_options(synchronize_session=False)
            )
        await self.db.refresh(
            spool,
            ["remaining_weight_g", "empty_spool_weight_g", "initial_total_weight_g", "spool_core_weight_g", "last_used_at", "status_id", "status"],
            with_for_update=True,
        )

    async def record_measurement(
        self,
        spool: Spool,
        measured_weight_g: float,
        event_at: datetime,
        principal: Principal | None = None,
        source: str = "ui",
        note: str | None = None,
    ) -> tuple[SpoolEvent, float | None]:
        await self.lock_balance(spool)
        core_weight_g = await self._resolve_core_weight(spool)
        tara = self._get_tara(spool, core_weight_g)
        meta: dict[str, Any] = {}

        if tara is None:
            meta["tara_missing"] = True
            event = await self.log.record(
                spool,
                "measurement",
                event_at=event_at,
                principal=principal,
                source=source,
                note=note,
                meta=meta,
                measured_weight_g=measured_weight_g,
            )
            await self.db.commit()
            return event, spool.remaining_weight_g

        remaining = measured_weight_g - tara
        clamped = False

        if remaining < 0:
            remaining = 0
            meta["clamped_to_zero"] = True
            clamped = True

        event = await self.log.record(
            spool,
            "measurement",
            event_at=event_at,
            principal=principal,
            source=source,
            note=note,
            meta=meta,
            measured_weight_g=measured_weight_g,
            changes={"remaining_weight_g": remaining},
        )

        await self._handle_auto_opened(spool, event_at, event.id)

        await self._handle_auto_empty(spool, remaining, event.id, event_at)

        await self.db.commit()
        return event, remaining

    async def _get_app_settings(self) -> AppSettings | None:
        result = await self.db.execute(select(AppSettings).where(AppSettings.id == 1))
        return result.scalar_one_or_none()

    async def record_spool_full(
        self,
        spool: Spool,
        measured_weight_g: float,
        confirm_overwrite: bool = False,
        event_at: datetime | None = None,
        principal: Principal | None = None,
        source: str = "device",
        note: str | None = None,
    ) -> tuple[SpoolEvent, float, float | None]:
        """Teach the empty-spool weight from a weighed, completely full spool.

        new_tara = measured - nominal - core; stored in empty_spool_weight_g
        (without core, matching _get_tara which adds the core again). The
        remaining weight is set to the nominal filament weight.

        Raises SpoolFullRuleError (tara_out_of_range / tara_differs) without
        changing anything. Returns (event, new_tara_g, old_tara_g).
        """
        event_at = event_at or datetime.now(timezone.utc)
        await self.lock_balance(spool)

        app_settings = await self._get_app_settings()
        tara_min = app_settings.spool_full_tara_min_g if app_settings else 100.0
        tara_max = app_settings.spool_full_tara_max_g if app_settings else 350.0
        threshold = app_settings.spool_full_overwrite_threshold_g if app_settings else 5.0

        filament = spool.filament
        nominal = filament.raw_material_weight_g if filament else None
        if nominal is None or nominal <= 0:
            nominal = (
                app_settings.spool_full_nominal_weight_g if app_settings else 1000.0
            )
        core = await self._resolve_core_weight(spool)
        new_tara = measured_weight_g - nominal - core
        old_tara = spool.empty_spool_weight_g

        if not (tara_min <= new_tara <= tara_max):
            await self.db.rollback()
            raise SpoolFullRuleError(
                "tara_out_of_range",
                {
                    "code": "tara_out_of_range",
                    "new_tara_g": new_tara,
                    "min_g": tara_min,
                    "max_g": tara_max,
                },
            )
        if (
            old_tara is not None
            and abs(new_tara - old_tara) > threshold
            and not confirm_overwrite
        ):
            await self.db.rollback()
            raise SpoolFullRuleError(
                "tara_differs",
                {
                    "code": "tara_differs",
                    "old_tara_g": old_tara,
                    "new_tara_g": new_tara,
                },
            )

        old_remaining = spool.remaining_weight_g
        event = await self.log.record(
            spool,
            "spool_full",
            event_at=event_at,
            principal=principal,
            source=source,
            note=note,
            measured_weight_g=measured_weight_g,
            meta={
                "old_tara_g": old_tara,
                "new_tara_g": new_tara,
                "old_remaining_g": old_remaining,
                "new_remaining_g": nominal,
                "nominal_g": nominal,
                "core_g": core,
            },
            changes={
                "empty_spool_weight_g": new_tara,
                "remaining_weight_g": nominal,
                # Gross without the core: capacity is gross - empty.
                "initial_total_weight_g": nominal + new_tara,
            },
        )
        await self.db.commit()
        return event, new_tara, old_tara

    async def undo_spool_full(
        self,
        spool: Spool,
        event_id: int,
        principal: Principal | None = None,
    ) -> SpoolEvent:
        """Revert the newest, not yet undone spool_full event of a spool.

        Raises SpoolFullRuleError: event_not_found, not_spool_full, already_undone,
        not_latest_spool_full.
        """
        await self.lock_balance(spool)
        try:
            return await self._undo_spool_full_locked(spool, event_id, principal)
        except SpoolFullRuleError:
            # Release the write lock taken by lock_balance before reporting.
            await self.db.rollback()
            raise

    async def _undo_spool_full_locked(
        self,
        spool: Spool,
        event_id: int,
        principal: Principal | None,
    ) -> SpoolEvent:
        result = await self.db.execute(
            select(SpoolEvent).where(
                SpoolEvent.id == event_id, SpoolEvent.spool_id == spool.id
            )
        )
        target = result.scalar_one_or_none()
        if target is None:
            raise SpoolFullRuleError("event_not_found", {"code": "event_not_found"})
        if target.event_type != "spool_full":
            raise SpoolFullRuleError("not_spool_full", {"code": "not_spool_full"})
        meta = dict(target.meta or {})
        if meta.get("undone"):
            raise SpoolFullRuleError("already_undone", {"code": "already_undone"})

        latest_result = await self.db.execute(
            select(SpoolEvent)
            .where(
                SpoolEvent.spool_id == spool.id,
                SpoolEvent.event_type == "spool_full",
            )
            .order_by(SpoolEvent.event_at.desc(), SpoolEvent.id.desc())
        )
        latest = next(
            (e for e in latest_result.scalars().all() if not (e.meta or {}).get("undone")),
            None,
        )
        if latest is None or latest.id != target.id:
            raise SpoolFullRuleError(
                "not_latest_spool_full", {"code": "not_latest_spool_full"}
            )

        now = datetime.now(timezone.utc)
        old_tara = meta.get("old_tara_g")
        old_remaining = meta.get("old_remaining_g")
        changes: dict[str, Any] = {
            "empty_spool_weight_g": old_tara,
            "remaining_weight_g": old_remaining,
        }
        # Missing on older events; a gross weight edited since then stays.
        gross = (meta.get(CHANGES_KEY) or {}).get("initial_total_weight_g")
        if gross and same("initial_total_weight_g", spool.initial_total_weight_g, gross[1]):
            changes["initial_total_weight_g"] = gross[0]
        meta["undone"] = True
        meta["undone_at"] = now.isoformat()
        target.meta = meta
        undo_event = await self.log.record(
            spool,
            "spool_full_undone",
            event_at=now,
            principal=principal,
            source="ui",
            meta={
                "undone_event_id": target.id,
                "restored_tara_g": old_tara,
                "restored_remaining_g": old_remaining,
            },
            changes=changes,
        )
        await self.db.commit()
        return undo_event

    async def record_adjustment(
        self,
        spool: Spool,
        adjustment_type: str,
        event_at: datetime,
        delta_weight_g: float | None = None,
        measured_weight_g: float | None = None,
        principal: Principal | None = None,
        source: str = "ui",
        note: str | None = None,
    ) -> tuple[SpoolEvent, float | None]:
        meta: dict[str, Any] = {"adjustment_type": adjustment_type}

        if adjustment_type == "relative":
            if delta_weight_g is None:
                raise ValueError("delta_weight_g required for relative adjustment")

            await self.lock_balance(spool)
            if spool.remaining_weight_g is None:
                event = await self.log.record(
                    spool,
                    "manual_adjust",
                    event_at=event_at,
                    principal=principal,
                    source=source,
                    note=note,
                    meta=meta,
                    delta_weight_g=delta_weight_g,
                )
                await self.db.commit()
                return event, None

            remaining = spool.remaining_weight_g + delta_weight_g

        elif adjustment_type == "absolute":
            if measured_weight_g is None:
                raise ValueError("measured_weight_g required for absolute adjustment")

            await self.lock_balance(spool)
            core_weight_g = await self._resolve_core_weight(spool)
            tara = self._get_tara(spool, core_weight_g)

            if tara is None:
                meta["tara_missing"] = True
                event = await self.log.record(
                    spool,
                    "manual_adjust",
                    event_at=event_at,
                    principal=principal,
                    source=source,
                    note=note,
                    meta=meta,
                    measured_weight_g=measured_weight_g,
                )
                await self.db.commit()
                return event, spool.remaining_weight_g

            remaining = measured_weight_g - tara

        else:
            raise ValueError(f"Invalid adjustment_type: {adjustment_type}")

        if remaining < 0:
            remaining = 0
            meta["clamped_to_zero"] = True

        event = await self.log.record(
            spool,
            "manual_adjust",
            event_at=event_at,
            principal=principal,
            source=source,
            note=note,
            meta=meta,
            delta_weight_g=delta_weight_g,
            measured_weight_g=measured_weight_g,
            changes={"remaining_weight_g": remaining},
        )

        await self._handle_auto_opened(spool, event_at, event.id)

        await self._handle_auto_empty(spool, remaining, event.id, event_at)

        await self.db.commit()
        return event, remaining

    async def change_tara(
        self,
        spool: Spool,
        new_tara: float | None,
        *,
        shift_remaining: bool,
        keep_gross: bool = False,
        principal: Principal | None = None,
        source: str = "ui",
    ) -> SpoolEvent | None:
        """Change the empty-spool weight as one manual_adjust event.

        With ``shift_remaining`` the remaining weight moves by -delta_tara so the
        gross weight stays constant (single-spool edit). A tare learned for the
        first time is added to a gross weight that only holds the net filament
        weight, unless ``keep_gross`` (the caller set the gross weight itself).
        Does not commit.
        """
        old_tara = spool.empty_spool_weight_g
        if old_tara == new_tara:
            return None
        old_remaining = spool.remaining_weight_g
        changes: dict[str, Any] = {"empty_spool_weight_g": new_tara}
        meta: dict[str, Any] = {
            "adjustment_type": "tara_change",
            "old_tara_g": old_tara,
            "new_tara_g": new_tara,
        }
        delta_weight_g = None
        if (
            shift_remaining
            and old_tara is not None
            and new_tara is not None
            and old_remaining is not None
        ):
            delta_tara = new_tara - old_tara
            new_remaining = old_remaining - delta_tara
            if new_remaining < 0:
                new_remaining = 0.0
                meta["clamped_to_zero"] = True
            changes["remaining_weight_g"] = new_remaining
            meta["old_remaining_g"] = old_remaining
            meta["new_remaining_g"] = new_remaining
            delta_weight_g = -delta_tara
        gross = spool.initial_total_weight_g
        if not keep_gross and not old_tara and (new_tara or 0) > 0 and gross is not None:
            filament = await self.db.get(Filament, spool.filament_id)
            net = filament.raw_material_weight_g if filament else None
            if net and net > 0 and abs(gross - net) <= 0.01:
                changes["initial_total_weight_g"] = gross + new_tara
        return await self.log.record(
            spool,
            "manual_adjust",
            event_at=datetime.now(timezone.utc),
            principal=principal,
            source=source,
            meta=meta,
            delta_weight_g=delta_weight_g,
            changes=changes,
        )

    async def record_consumption(
        self,
        spool: Spool,
        delta_weight_g: float,
        event_at: datetime,
        principal: Principal | None = None,
        source: str = "ui",
        note: str | None = None,
        source_event_key: str | None = None,
    ) -> tuple[SpoolEvent, float | None]:
        if not isfinite(delta_weight_g):
            raise ValueError("Consumption weight must be finite")
        if delta_weight_g > 0:
            delta_weight_g = -delta_weight_g

        await self.lock_balance(spool)

        # Bambuddy (and similar drivers) tag each usage report with a stable
        # key so WebSocket redelivery does not subtract the same grams twice.
        # Keyed events are single-shot: never aggregate, never re-apply.
        key = (source_event_key or "").strip() or None
        meta: dict[str, Any] = {}
        if key is not None:
            existing_keyed = await self._get_consumption_by_source_event_key(
                spool.id, key
            )
            if existing_keyed is not None:
                return existing_keyed, spool.remaining_weight_g
            meta["source_event_key"] = key
        else:
            existing_event = await self._get_aggregatable_consumption_event(
                spool_id=spool.id,
                source=source,
                current_time=event_at,
            )
            if existing_event is not None:
                return await self._aggregate_consumption(
                    spool, existing_event, delta_weight_g, event_at
                )

        if spool.remaining_weight_g is None:
            event = await self.log.record(
                spool,
                "print_consumption",
                event_at=event_at,
                principal=principal,
                source=source,
                note=note,
                meta=meta,
                delta_weight_g=delta_weight_g,
            )
            await self.db.commit()
            return event, None

        remaining = spool.remaining_weight_g + delta_weight_g
        if remaining < 0:
            remaining = 0
            meta["clamped_to_zero"] = True

        event = await self.log.record(
            spool,
            "print_consumption",
            event_at=event_at,
            principal=principal,
            source=source,
            note=note,
            meta=meta,
            delta_weight_g=delta_weight_g,
            changes={"remaining_weight_g": remaining, "last_used_at": event_at},
        )

        await self._handle_auto_opened(spool, event_at, event.id)

        await self._handle_auto_empty(spool, remaining, event.id, event_at)

        await self.db.commit()
        return event, remaining

    async def _aggregate_consumption(
        self,
        spool: Spool,
        existing_event: SpoolEvent,
        delta_weight_g: float,
        event_at: datetime,
    ) -> tuple[SpoolEvent, float | None]:
        """Fold a consumption into the newest booking of the same source."""
        existing_meta = dict(existing_event.meta or {})
        existing_meta["aggregation_count"] = existing_meta.get("aggregation_count", 1) + 1
        # Keep track of first event time
        if "first_event_at" not in existing_meta:
            existing_meta["first_event_at"] = existing_event.event_at.isoformat()

        new_delta = (existing_event.delta_weight_g or 0) + delta_weight_g
        if not isfinite(new_delta):
            raise ValueError("Aggregated consumption weight must be finite")

        changes: dict[str, Any] = {}
        remaining = spool.remaining_weight_g
        if remaining is not None:
            remaining = remaining + delta_weight_g
            if remaining < 0:
                remaining = 0
                existing_meta["clamped_to_zero"] = True
            changes = {"remaining_weight_g": remaining, "last_used_at": event_at}

        await self.log.amend(
            existing_event,
            spool,
            changes,
            meta=existing_meta,
            delta_weight_g=new_delta,
            event_at=event_at,
        )

        if remaining is not None:
            await self._handle_auto_opened(spool, event_at, existing_event.id)
            await self._handle_auto_empty(
                spool, remaining, existing_event.id, event_at
            )

        await self.db.commit()
        return existing_event, spool.remaining_weight_g

    # ------------------------------------------------------------------
    # Undo events (see app/services/spool_event_log.py)
    # ------------------------------------------------------------------

    async def undo_events(
        self,
        spool: Spool,
        *,
        from_event_id: int | None = None,
        expected_newest_event_id: int | None = None,
        remaining_weight_g: float | None = None,
        status_key: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Undo ``from_event_id`` and every newer event; without it, all events.

        Every event restores the values it recorded before its change
        (weight_source "recorded"). Undoing all events also handles spools
        with events written before change tracking, by estimate (see
        _undo_all_estimated), and accepts ``remaining_weight_g`` and
        ``status_key`` as the new starting state. A partial undo over such
        events is refused (not_reversible).

        ``expected_newest_event_id`` guards against events that arrived after
        the caller looked (409 history_changed). All or nothing; ``dry_run``
        returns the same report without changing anything.

        Raises SpoolEventLogError (event_not_found, history_changed,
        overrides_need_all, not_reversible, untracked_change, status_missing)
        and SpoolFullRuleError (weight_not_derivable, status_not_found).
        """
        undo_all = from_event_id is None
        if not undo_all and (remaining_weight_g is not None or status_key is not None):
            raise SpoolEventLogError(
                "overrides_need_all",
                422,
                {"message": "remaining_weight_g and status only apply when undoing all events"},
            )
        await self.log.lock(spool)
        try:
            newest = await self.log.newest_event_id(spool.id)
            if expected_newest_event_id is not None and newest != expected_newest_event_id:
                raise SpoolEventLogError(
                    "history_changed",
                    409,
                    {
                        "expected_newest_event_id": expected_newest_event_id,
                        "newest_event_id": newest,
                    },
                )
            if not undo_all:
                report = await self.log.undo_from(spool, from_event_id)
                report["weight_source"] = "recorded"
            else:
                target_status = None
                if status_key is not None:
                    target_status = await self._get_status_by_key(status_key)
                    if target_status is None:
                        raise SpoolFullRuleError(
                            "status_not_found",
                            {"code": "status_not_found", "status": status_key},
                        )
                if await self.log.is_fully_tracked(spool.id):
                    report = await self._undo_all_recorded(
                        spool, remaining_weight_g, target_status
                    )
                else:
                    report = await self._undo_all_estimated(
                        spool, remaining_weight_g, target_status
                    )
        except Exception:
            # Nothing stays half-undone, and the write lock is released.
            await self.db.rollback()
            raise
        if dry_run:
            await self.db.rollback()
        else:
            await self.db.commit()
        report["dry_run"] = dry_run
        return report

    @staticmethod
    def _apply_start_status(spool: Spool, target_status: SpoolStatus) -> None:
        if target_status.key == "new":
            spool.opened_at = None
        if target_status.key != ARCHIVED_STATUS_KEY:
            spool.archived_at = None
        spool.status_id = target_status.id

    def _apply_start_overrides(
        self,
        spool: Spool,
        override_weight_g: float | None,
        target_status: SpoolStatus | None,
        weight_source: str,
    ) -> str:
        """Apply the overrides of an undo-all as the new, unlogged starting state."""
        if override_weight_g is not None:
            spool.remaining_weight_g = override_weight_g
            weight_source = "override"
        if target_status is not None:
            self._apply_start_status(spool, target_status)
        # No events are left behind, so the listener must not log this either.
        self.log.claim_current(spool)
        return weight_source

    async def _undo_all_recorded(
        self,
        spool: Spool,
        override_weight_g: float | None,
        target_status: SpoolStatus | None,
    ) -> dict[str, Any]:
        first_id = (
            await self.db.execute(
                select(func.min(SpoolEvent.id)).where(SpoolEvent.spool_id == spool.id)
            )
        ).scalar_one_or_none()
        if first_id is not None:
            report = await self.log.undo_from(spool, first_id)
        else:
            report = {
                "spool_id": spool.id,
                "undone_count": 0,
                "undone": [],
                "warnings": [],
                "before": summary(spool),
            }
        report["weight_source"] = self._apply_start_overrides(
            spool,
            override_weight_g,
            target_status,
            "recorded" if first_id is not None else "unchanged",
        )
        await self.db.flush()
        await self.db.refresh(spool, ["status"])
        report["after"] = summary(spool)
        return report

    async def _undo_all_estimated(
        self,
        spool: Spool,
        override_weight_g: float | None,
        target_status: SpoolStatus | None,
    ) -> dict[str, Any]:
        """Undo all events of a spool with events written before change tracking.

        - status: ``from_status_id`` of the earliest status event (older
          automatic "empty" events stored the new status there and are skipped).
        - location: ``from_location_id`` of the earliest move.
        - weight: if the log holds only deltas (consumption, relative
          adjustment) they are added back (a consumption clamped at zero adds
          back more than it took); with absolute weights in the log the
          baseline initial_total - empty_spool weight is used; otherwise
          WeightNotDerivable (409) unless a weight override is given.
        - opened_at / archived_at follow the restored status, last_used_at is
          cleared.
        """
        # Insertion order, not event_at: from_* fields describe the spool when
        # the event was written, and event_at can be back-dated.
        result = await self.db.execute(
            select(SpoolEvent)
            .where(SpoolEvent.spool_id == spool.id)
            .order_by(SpoolEvent.id.asc())
        )
        events = list(result.scalars().all())
        before = summary(spool)

        # --- status ---------------------------------------------------------
        if target_status is None:
            first_status_id = next(
                (
                    e.from_status_id
                    for e in events
                    if e.from_status_id is not None
                    # Older automatic "empty" events stored the new status as
                    # from_status_id too; they say nothing about the old one.
                    and e.from_status_id != e.to_status_id
                ),
                None,
            )
            target_status = (
                await self.db.get(SpoolStatus, first_status_id)
                if first_status_id is not None
                else await self.db.get(SpoolStatus, spool.status_id)
            )

        # --- location -------------------------------------------------------
        first_move = next((e for e in events if e.event_type == "move_location"), None)
        if first_move is not None:
            spool.location_id = first_move.from_location_id

        # --- weight ---------------------------------------------------------
        weight_source = "unchanged"
        if override_weight_g is not None:
            spool.remaining_weight_g = override_weight_g
            weight_source = "override"
        elif spool.remaining_weight_g is not None and events:
            absolute = any(
                e.event_type in ("measurement", "spool_full")
                or (
                    e.event_type == "manual_adjust"
                    and (e.meta or {}).get("adjustment_type") == "absolute"
                )
                for e in events
            )
            if not absolute:
                delta_sum = sum(
                    e.delta_weight_g or 0.0
                    for e in events
                    if e.event_type in ("print_consumption", "manual_adjust")
                )
                spool.remaining_weight_g = max(
                    spool.remaining_weight_g - delta_sum, 0.0
                )
                weight_source = "deltas"
            elif (
                spool.initial_total_weight_g is not None
                and spool.empty_spool_weight_g is not None
            ):
                spool.remaining_weight_g = max(
                    spool.initial_total_weight_g - spool.empty_spool_weight_g, 0.0
                )
                weight_source = "initial"
            else:
                raise SpoolFullRuleError(
                    "weight_not_derivable", {"code": "weight_not_derivable"}
                )

        # --- status side effects --------------------------------------------
        if target_status is not None:
            self._apply_start_status(spool, target_status)
        spool.last_used_at = None
        # No events are left behind, so the listener must not log this either.
        self.log.claim_current(spool)

        # --- delete -----------------------------------------------------------
        event_ids = [e.id for e in events]
        if event_ids:
            await self.db.execute(
                update(PrintJobUsage)
                .where(PrintJobUsage.spool_event_id.in_(event_ids))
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
                for e in reversed(events)
            ],
            "weight_source": weight_source,
            "warnings": [],
            "before": before,
            "after": summary(spool),
        }

    async def change_status(
        self,
        spool: Spool,
        status_key: str,
        event_at: datetime,
        principal: Principal | None = None,
        source: str = "ui",
        note: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> SpoolEvent:
        new_status = await self._get_status_by_key(status_key)
        if new_status is None:
            raise ValueError(f"Status not found: {status_key}")

        event = await self.set_status(
            spool,
            new_status,
            event_at,
            principal=principal,
            source=source,
            note=note,
            meta=meta,
            always_log=True,
        )
        await self.db.commit()
        return event

    async def change_statuses_bulk(
        self,
        spool_ids: list[int],
        status_key: str,
        principal: Principal | None = None,
        source: str = "ui",
        note: str | None = None,
    ) -> int:
        new_status = await self._get_status_by_key(status_key)
        if new_status is None:
            raise ValueError(f"Status not found: {status_key}")

        event_at = datetime.now(timezone.utc)
        count = 0

        # Bulk-fetch all spools in one query instead of N+1 per-spool selects
        result = await self.db.execute(
            select(Spool)
            .where(Spool.id.in_(spool_ids))
            .options(
                selectinload(Spool.filament).selectinload(Filament.manufacturer),
                selectinload(Spool.status), selectinload(Spool.location),
            )
        )
        spools = {s.id: s for s in result.scalars().unique().all()}

        for sid in spool_ids:
            spool = spools.get(sid)
            if not spool:
                continue
            await self.set_status(
                spool,
                new_status,
                event_at,
                principal=principal,
                source=source,
                note=note,
                always_log=True,
            )
            count += 1

        await self.db.commit()
        return count

    async def record_drying(
        self,
        spool: Spool,
        principal: Principal | None = None,
        source: str = "ui",
        temp_c: float | None = None,
        duration_hours: float | None = None,
        note: str | None = None,
        dried_at: datetime | None = None,
        commit: bool = True,
    ) -> SpoolEvent:
        """Log a drying run: sets last_dried_at and creates a 'dried' event."""
        when = dried_at or datetime.now(timezone.utc)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        meta = {
            key: value
            for key, value in (("temp_c", temp_c), ("duration_hours", duration_hours))
            if value is not None
        }
        # A back-dated entry must not move the reference point backwards.
        changes = (
            {"last_dried_at": when}
            if spool.last_dried_at is None or when > spool.last_dried_at
            else {}
        )
        event = await self.log.record(
            spool,
            "dried",
            event_at=when,
            principal=principal,
            source=source,
            note=note,
            meta=meta,
            changes=changes,
        )
        # A drying run ends the resealed state.
        spool.resealed = False
        if commit:
            await self.db.commit()
        return event

    async def move_location(
        self,
        spool: Spool,
        to_location_id: int | None,
        event_at: datetime,
        principal: Principal | None = None,
        source: str = "ui",
        note: str | None = None,
        commit: bool = True,
    ) -> SpoolEvent:
        from_location_id = spool.location_id
        event = await self.log.record(
            spool,
            "move_location",
            event_at=event_at,
            principal=principal,
            source=source,
            note=note,
            changes={"location_id": to_location_id},
            from_location_id=from_location_id,
            to_location_id=to_location_id,
        )
        # Loading into a printer/AMS slot ends the resealed state.
        if spool.resealed and to_location_id is not None:
            target = await self.db.get(Location, to_location_id)
            if target is not None and target.is_driver_managed:
                spool.resealed = False
        if commit:
            await self.db.commit()
        return event

    async def rebuild_remaining_weight(self, spool: Spool) -> float | None:
        result = await self.db.execute(
            select(SpoolEvent)
            .where(SpoolEvent.spool_id == spool.id)
            .order_by(SpoolEvent.event_at.asc())
        )
        events = result.scalars().all()

        # Start with net material weight if weight data is available,
        # so spools with no events get the correct initial remaining value
        remaining: float | None = None
        if (
            spool.initial_total_weight_g is not None
            and spool.empty_spool_weight_g is not None
        ):
            remaining = max(
                spool.initial_total_weight_g - spool.empty_spool_weight_g, 0
            )

        last_plausible_remaining: float | None = spool.remaining_weight_g
        rebuild_core_weight = await self._resolve_core_weight(spool)

        for event in events:
            blocked = False
            if event.event_type == "measurement":
                tara = self._get_tara(spool, rebuild_core_weight)
                if tara is None:
                    blocked = True
                else:
                    remaining = max(event.measured_weight_g - tara, 0)

            elif event.event_type == "manual_adjust":
                adj_type = event.meta.get("adjustment_type") if event.meta else None
                if adj_type == "absolute":
                    tara = self._get_tara(spool, rebuild_core_weight)
                    if tara is None:
                        blocked = True
                    else:
                        remaining = max(event.measured_weight_g - tara, 0)

                elif adj_type == "relative" and remaining is not None:
                    remaining = max(remaining + event.delta_weight_g, 0)

            elif event.event_type == "spool_full":
                event_meta = event.meta or {}
                if not event_meta.get("undone"):
                    new_remaining = event_meta.get("new_remaining_g")
                    if new_remaining is not None:
                        remaining = max(new_remaining, 0)

            elif event.event_type == "print_consumption" and remaining is not None:
                remaining = max(remaining + event.delta_weight_g, 0)

            if blocked:
                await self.log.record(
                    spool,
                    "manual_adjust",
                    event_at=datetime.now(timezone.utc),
                    source="system",
                    note="Rebuild blocked: tara missing, remaining set to NULL",
                    meta={
                        "source": "rebuild",
                        "warning": "tara_missing",
                        "last_plausible_remaining_g": last_plausible_remaining,
                        "affected_event_id": event.id,
                    },
                    changes={"remaining_weight_g": None},
                )
                await self.db.commit()
                return None

            if remaining is not None:
                last_plausible_remaining = remaining

        rebuild_event = None
        if remaining != spool.remaining_weight_g:
            rebuild_event = await self.log.record(
                spool,
                "manual_adjust",
                event_at=datetime.now(timezone.utc),
                source="system",
                meta={"source": "rebuild"},
                changes={"remaining_weight_g": remaining},
            )

        if remaining == 0 and await self._current_status_key(spool) != "empty":
            empty_status = await self._get_status_by_key("empty")
            if empty_status:
                now = datetime.now(timezone.utc)
                old_key = await self._current_status_key(spool)
                meta: dict[str, Any] = {
                    "auto": True,
                    "source": "rebuild",
                    "reason": "remaining_rebuilt_to_zero",
                }
                if rebuild_event is not None:
                    meta["trigger_event_id"] = rebuild_event.id
                await self.log.record(
                    spool,
                    "empty",
                    event_at=now,
                    source="system",
                    meta=meta,
                    changes=status_changes(spool, old_key, empty_status, now),
                )

        await self.db.commit()
        return remaining
