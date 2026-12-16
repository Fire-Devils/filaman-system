"""Catch-all for spool changes that did not go through SpoolEventLog.record.

Runs before every ORM flush of every session. A tracked spool field that
changed without being claimed by an event (PATCH, the Spoolman API, plugins,
future code) gets an event with source ``untracked`` holding its value before
and after, so rewind stays exact. Bulk SQL and direct database edits bypass
the ORM and are not seen here; rewind refuses when it meets their traces.

Also keeps ``archived_at`` and ``opened_at`` in step when code assigns ``status_id`` directly.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session

from app.models.spool import Spool, SpoolEvent, SpoolStatus
from app.services.spool_event_log import (
    ARCHIVED_STATUS_KEY,
    CHANGES_KEY,
    CLAIMS_KEY,
    NEW_STATUS_KEY,
    OPENING_STATUS_KEYS,
    TRACKED_FIELDS,
    claim,
    dump,
    is_claimed,
    link_columns,
)


def _scalar(session: Session, statement) -> Any:
    # The connection, not the session: a session query would autoflush.
    return session.connection().execute(statement).scalar()


def _keep_archived_at_in_step(session: Session, spool: Spool, state) -> None:
    """archived_at follows a directly assigned status_id; an explicitly
    changed date always wins."""
    history = state.attrs.status_id.history
    if not history.has_changes() or state.attrs.archived_at.history.has_changes():
        return
    archived_id = _scalar(
        session, select(SpoolStatus.id).where(SpoolStatus.key == ARCHIVED_STATUS_KEY)
    )
    if archived_id is None:
        return
    if spool.status_id != archived_id:
        if spool.archived_at is not None:
            spool.archived_at = None
    elif spool.archived_at is None and archived_id not in (history.deleted or ()):
        spool.archived_at = datetime.now(timezone.utc)


def _clear_opened_at_on_new(session: Session, spool: Spool, state) -> None:
    """A directly assigned status 'new' resets opened_at, unless the date
    was changed explicitly."""
    if (
        spool.opened_at is None
        or not state.attrs.status_id.history.has_changes()
        or state.attrs.opened_at.history.has_changes()
    ):
        return
    new_key = _scalar(
        session, select(SpoolStatus.key).where(SpoolStatus.id == spool.status_id)
    )
    if new_key == NEW_STATUS_KEY:
        spool.opened_at = None


def _set_stocked_in_at_on_first_use(session: Session, spool: Spool, state) -> None:
    """First move to opened/active/drying stamps stocked_in_at; an existing
    or explicitly changed value is never overwritten."""
    if (
        spool.stocked_in_at is not None
        or not state.attrs.status_id.history.has_changes()
        or state.attrs.stocked_in_at.history.has_changes()
    ):
        return
    new_key = _scalar(
        session, select(SpoolStatus.key).where(SpoolStatus.id == spool.status_id)
    )
    if new_key in OPENING_STATUS_KEYS:
        spool.stocked_in_at = datetime.now(timezone.utc)


def _previous_value(session: Session, spool: Spool, field: str, history) -> Any:
    if history.deleted:
        return history.deleted[0]
    # Assigned without being loaded first: the row still holds the old value.
    return _scalar(session, select(getattr(Spool, field)).where(Spool.id == spool.id))


def _event_type(session: Session, diff: dict[str, list[Any]]) -> tuple[str, dict[str, Any]]:
    if "status_id" in diff:
        key = _scalar(session, select(SpoolStatus.key).where(SpoolStatus.id == diff["status_id"][1]))
        return key or "status_change", {}
    if set(diff) == {"location_id"}:
        return "move_location", {}
    return "manual_adjust", {"adjustment_type": "edit"}


@event.listens_for(Session, "before_flush")
def log_untracked_spool_changes(session: Session, flush_context, instances) -> None:
    spools = [obj for obj in session.dirty if isinstance(obj, Spool)]
    for spool in spools:
        state = inspect(spool)
        if not state.persistent:
            continue
        _keep_archived_at_in_step(session, spool, state)
        _clear_opened_at_on_new(session, spool, state)
        _set_stocked_in_at_on_first_use(session, spool, state)
        diff: dict[str, list[Any]] = {}
        for field in TRACKED_FIELDS:
            history = state.attrs[field].history
            if not history.has_changes():
                continue
            new = getattr(spool, field)
            if is_claimed(session.info, spool.id, field, new):
                continue  # already in an event written by SpoolEventLog
            old = _previous_value(session, spool, field, history)
            if dump(field, old) == dump(field, new):
                continue
            diff[field] = [dump(field, old), dump(field, new)]
        if not diff:
            continue
        event_type, meta = _event_type(session, diff)
        session.add(
            SpoolEvent(
                spool_id=spool.id,
                filament_id=spool.filament_id,
                event_type=event_type,
                event_at=datetime.now(timezone.utc),
                source="untracked",
                meta={**meta, CHANGES_KEY: diff},
                **link_columns(diff),
            )
        )
        for field in diff:
            claim(session.info, spool.id, field, getattr(spool, field))


@event.listens_for(Session, "after_commit")
@event.listens_for(Session, "after_rollback")
def _forget_claims(session: Session) -> None:
    session.info.pop(CLAIMS_KEY, None)
