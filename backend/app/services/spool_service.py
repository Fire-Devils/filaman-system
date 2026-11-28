from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any

from sqlalchemy import select, update, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.rfid import rfid_hex_key, rfid_storage_value, rfid_uids_equal
from app.core.security import Principal
from app.models import AppSettings, Filament, Location, Spool, SpoolEvent, SpoolStatus

# Aggregation window for consumption events (in minutes)
# Events within this window from the same source will be aggregated
CONSUMPTION_AGGREGATION_WINDOW_MINUTES = 5

# Sentinel for "argument not supplied" in set_rfid_uids (None means "clear").
_UNSET: Any = object()

# Moving a spool from 'new' to one of these starts its moisture exposure.
OPENING_STATUS_KEYS = frozenset({"opened", "active", "drying"})

ARCHIVED_STATUS_KEY = "archived"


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

    async def get_spool(self, spool_id: int) -> Spool | None:
        result = await self.db.execute(
            select(Spool)
            .where(Spool.id == spool_id)
            .options(
                selectinload(Spool.filament).selectinload(Filament.manufacturer),
                selectinload(Spool.status),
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
                    selectinload(Spool.status),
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
                    selectinload(Spool.status),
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
        return result.scalar_one_or_none()

    async def _create_event(
        self,
        spool_id: int,
        event_type: str,
        event_at: datetime,
        user_id: int | None = None,
        device_id: int | None = None,
        source: str | None = None,
        delta_weight_g: float | None = None,
        measured_weight_g: float | None = None,
        from_status_id: int | None = None,
        to_status_id: int | None = None,
        from_location_id: int | None = None,
        to_location_id: int | None = None,
        note: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> SpoolEvent:
        spool = await self.db.get(Spool, spool_id)
        event = SpoolEvent(
            spool_id=spool_id,
            filament_id=spool.filament_id if spool else None,
            event_type=event_type,
            event_at=event_at,
            user_id=user_id,
            device_id=device_id,
            source=source,
            delta_weight_g=delta_weight_g,
            measured_weight_g=measured_weight_g,
            from_status_id=from_status_id,
            to_status_id=to_status_id,
            from_location_id=from_location_id,
            to_location_id=to_location_id,
            note=note,
            meta=meta,
        )
        self.db.add(event)
        await self.db.flush()
        return event

    async def _handle_auto_empty(
        self,
        spool: Spool,
        remaining: float,
        trigger_event_id: int,
        event_at: datetime,
    ) -> None:
        if remaining == 0 and spool.status.key != "empty":
            empty_status = await self._get_status_by_key("empty")
            if empty_status:
                self.mark_archived(
                    spool, spool.status.key if spool.status else None, "empty", event_at
                )
                spool.status_id = empty_status.id
                await self._create_event(
                    spool_id=spool.id,
                    event_type="empty",
                    event_at=event_at,
                    source="system",
                    from_status_id=spool.status_id,
                    to_status_id=empty_status.id,
                    meta={
                        "auto": True,
                        "trigger_event_id": trigger_event_id,
                    },
                )

    @staticmethod
    def mark_archived(
        spool: Spool,
        old_status_key: str | None,
        new_status_key: str | None,
        at: datetime,
    ) -> bool:
        """Keep archived_at in step with a status change.

        Sets it when the spool enters "archived" (re-archiving keeps the value),
        clears it when the spool leaves. Returns True if the change crosses the
        archive boundary (entering or leaving), False for everything else.
        """
        was = old_status_key == ARCHIVED_STATUS_KEY
        now = new_status_key == ARCHIVED_STATUS_KEY
        if now:
            # An already archived spool keeps its date, even an unknown one.
            if not was:
                # event_at comes from the client: never archive in the future.
                aware = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
                spool.archived_at = min(aware, datetime.now(timezone.utc))
        elif spool.archived_at is not None:
            spool.archived_at = None
        return was != now

    async def move_status_with_archive_event(
        self,
        spool: Spool,
        old_status: SpoolStatus | None,
        new_status: SpoolStatus,
        at: datetime,
        principal: Principal | None = None,
        source: str = "ui",
    ) -> bool:
        """Set spool.status_id and maintain archived_at; log ONE event only when
        the move enters or leaves "archived". Does not commit. Re-archiving an
        archived spool is a no-op. Returns True if an event was written."""
        crossed = self.mark_archived(
            spool,
            old_status.key if old_status else None,
            new_status.key,
            at,
        )
        spool.status_id = new_status.id
        if not crossed:
            return False
        await self._create_event(
            spool_id=spool.id,
            event_type=new_status.key,
            event_at=at,
            user_id=getattr(principal, "user_id", None),
            device_id=getattr(principal, "device_id", None),
            source=source,
            from_status_id=old_status.id if old_status else None,
            to_status_id=new_status.id,
        )
        return True

    @staticmethod
    def mark_opened(
        spool: Spool,
        old_status_key: str | None,
        new_status_key: str | None,
        at: datetime,
    ) -> None:
        """Set opened_at on the first move from 'new' to opened/active/drying."""
        if (
            old_status_key == "new"
            and new_status_key in OPENING_STATUS_KEYS
            and spool.opened_at is None
        ):
            spool.opened_at = at

    async def _handle_auto_opened(
        self,
        spool: Spool,
        event_at: datetime,
    ) -> None:
        """Auto-transition from 'new' to 'opened' when weight changes."""
        if spool.status and spool.status.key == "new":
            opened_status = await self._get_status_by_key("opened")
            if opened_status:
                old_status_id = spool.status_id
                spool.status_id = opened_status.id
                self.mark_opened(spool, "new", "opened", event_at)
                await self._create_event(
                    spool_id=spool.id,
                    event_type="opened",
                    event_at=event_at,
                    source="system",
                    from_status_id=old_status_id,
                    to_status_id=opened_status.id,
                    meta={
                        "auto": True,
                        "reason": "weight_changed",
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
            ["remaining_weight_g", "empty_spool_weight_g", "spool_core_weight_g", "last_used_at", "status_id", "status"],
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
            event = await self._create_event(
                spool_id=spool.id,
                event_type="measurement",
                event_at=event_at,
                user_id=principal.user_id if principal else None,
                device_id=principal.device_id if principal else None,
                source=source,
                measured_weight_g=measured_weight_g,
                note=note,
                meta=meta,
            )
            await self.db.commit()
            return event, spool.remaining_weight_g

        remaining = measured_weight_g - tara
        clamped = False

        if remaining < 0:
            remaining = 0
            meta["clamped_to_zero"] = True
            clamped = True

        event = await self._create_event(
            spool_id=spool.id,
            event_type="measurement",
            event_at=event_at,
            user_id=principal.user_id if principal else None,
            device_id=principal.device_id if principal else None,
            source=source,
            measured_weight_g=measured_weight_g,
            note=note,
            meta=meta if meta else None,
        )

        spool.remaining_weight_g = remaining

        await self._handle_auto_opened(spool, event_at)

        if remaining == 0 and not clamped:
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
        event = await self._create_event(
            spool_id=spool.id,
            event_type="spool_full",
            event_at=event_at,
            user_id=principal.user_id if principal else None,
            device_id=principal.device_id if principal else None,
            source=source,
            measured_weight_g=measured_weight_g,
            note=note,
            meta={
                "old_tara_g": old_tara,
                "new_tara_g": new_tara,
                "old_remaining_g": old_remaining,
                "new_remaining_g": nominal,
                "nominal_g": nominal,
                "core_g": core,
            },
        )
        spool.empty_spool_weight_g = new_tara
        spool.remaining_weight_g = nominal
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
        spool.empty_spool_weight_g = old_tara
        spool.remaining_weight_g = old_remaining
        meta["undone"] = True
        meta["undone_at"] = now.isoformat()
        target.meta = meta
        undo_event = await self._create_event(
            spool_id=spool.id,
            event_type="spool_full_undone",
            event_at=now,
            user_id=principal.user_id if principal else None,
            device_id=principal.device_id if principal else None,
            source="ui",
            meta={
                "undone_event_id": target.id,
                "restored_tara_g": old_tara,
                "restored_remaining_g": old_remaining,
            },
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
                event = await self._create_event(
                    spool_id=spool.id,
                    event_type="manual_adjust",
                    event_at=event_at,
                    user_id=principal.user_id if principal else None,
                    device_id=principal.device_id if principal else None,
                    source=source,
                    delta_weight_g=delta_weight_g,
                    note=note,
                    meta=meta,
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
                event = await self._create_event(
                    spool_id=spool.id,
                    event_type="manual_adjust",
                    event_at=event_at,
                    user_id=principal.user_id if principal else None,
                    device_id=principal.device_id if principal else None,
                    source=source,
                    measured_weight_g=measured_weight_g,
                    note=note,
                    meta=meta,
                )
                await self.db.commit()
                return event, spool.remaining_weight_g

            remaining = measured_weight_g - tara

        else:
            raise ValueError(f"Invalid adjustment_type: {adjustment_type}")

        clamped = False
        if remaining < 0:
            remaining = 0
            meta["clamped_to_zero"] = True
            clamped = True

        event = await self._create_event(
            spool_id=spool.id,
            event_type="manual_adjust",
            event_at=event_at,
            user_id=principal.user_id if principal else None,
            device_id=principal.device_id if principal else None,
            source=source,
            delta_weight_g=delta_weight_g,
            measured_weight_g=measured_weight_g,
            note=note,
            meta=meta,
        )

        spool.remaining_weight_g = remaining

        await self._handle_auto_opened(spool, event_at)

        if remaining == 0 and not clamped:
            await self._handle_auto_empty(spool, remaining, event.id, event_at)

        await self.db.commit()
        return event, remaining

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
        if key is not None:
            existing_keyed = await self._get_consumption_by_source_event_key(
                spool.id, key
            )
            if existing_keyed is not None:
                return existing_keyed, spool.remaining_weight_g

            meta: dict[str, Any] = {"source_event_key": key}

            if spool.remaining_weight_g is None:
                event = await self._create_event(
                    spool_id=spool.id,
                    event_type="print_consumption",
                    event_at=event_at,
                    user_id=principal.user_id if principal else None,
                    device_id=principal.device_id if principal else None,
                    source=source,
                    delta_weight_g=delta_weight_g,
                    note=note,
                    meta=meta,
                )
                await self.db.commit()
                return event, None

            remaining = spool.remaining_weight_g + delta_weight_g
            clamped = False
            if remaining < 0:
                remaining = 0
                meta["clamped_to_zero"] = True
                clamped = True

            event = await self._create_event(
                spool_id=spool.id,
                event_type="print_consumption",
                event_at=event_at,
                user_id=principal.user_id if principal else None,
                device_id=principal.device_id if principal else None,
                source=source,
                delta_weight_g=delta_weight_g,
                note=note,
                meta=meta,
            )

            spool.remaining_weight_g = remaining
            spool.last_used_at = event_at

            await self._handle_auto_opened(spool, event_at)

            if remaining == 0 and not clamped:
                await self._handle_auto_empty(spool, remaining, event.id, event_at)

            await self.db.commit()
            return event, remaining

        # Check if we can aggregate with a recent event
        existing_event = await self._get_aggregatable_consumption_event(
            spool_id=spool.id,
            source=source,
            current_time=event_at,
        )

        if existing_event is not None:
            # Aggregate: update existing event instead of creating new one
            existing_meta = dict(existing_event.meta or {})
            aggregation_count = existing_meta.get("aggregation_count", 1) + 1

            # Keep track of first event time
            if "first_event_at" not in existing_meta:
                existing_meta["first_event_at"] = existing_event.event_at.isoformat()

            existing_meta["aggregation_count"] = aggregation_count

            # Accumulate delta
            new_delta = (existing_event.delta_weight_g or 0) + delta_weight_g
            if not isfinite(new_delta):
                raise ValueError("Aggregated consumption weight must be finite")
            existing_event.delta_weight_g = new_delta
            existing_event.event_at = event_at
            existing_event.meta = existing_meta

            # Update spool remaining weight
            if spool.remaining_weight_g is not None:
                remaining = spool.remaining_weight_g + delta_weight_g
                if remaining < 0:
                    remaining = 0
                    existing_meta["clamped_to_zero"] = True
                    existing_event.meta = existing_meta

                spool.remaining_weight_g = remaining
                spool.last_used_at = event_at

                await self._handle_auto_opened(spool, event_at)

                if remaining == 0:
                    await self._handle_auto_empty(
                        spool, remaining, existing_event.id, event_at
                    )

            await self.db.commit()
            return existing_event, spool.remaining_weight_g

        # No aggregation possible - create new event
        meta = {}

        if spool.remaining_weight_g is None:
            event = await self._create_event(
                spool_id=spool.id,
                event_type="print_consumption",
                event_at=event_at,
                user_id=principal.user_id if principal else None,
                device_id=principal.device_id if principal else None,
                source=source,
                delta_weight_g=delta_weight_g,
                note=note,
                meta=meta if meta else None,
            )
            await self.db.commit()
            return event, None

        remaining = spool.remaining_weight_g + delta_weight_g
        clamped = False

        if remaining < 0:
            remaining = 0
            meta["clamped_to_zero"] = True
            clamped = True

        event = await self._create_event(
            spool_id=spool.id,
            event_type="print_consumption",
            event_at=event_at,
            user_id=principal.user_id if principal else None,
            device_id=principal.device_id if principal else None,
            source=source,
            delta_weight_g=delta_weight_g,
            note=note,
            meta=meta if meta else None,
        )

        spool.remaining_weight_g = remaining
        spool.last_used_at = event_at

        await self._handle_auto_opened(spool, event_at)

        if remaining == 0 and not clamped:
            await self._handle_auto_empty(spool, remaining, event.id, event_at)

        await self.db.commit()
        return event, remaining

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

        old_status_id = spool.status_id
        old_status = await self.db.get(SpoolStatus, old_status_id)
        self.mark_opened(
            spool, old_status.key if old_status else None, status_key, event_at
        )
        self.mark_archived(
            spool, old_status.key if old_status else None, status_key, event_at
        )

        event = await self._create_event(
            spool_id=spool.id,
            event_type=status_key,
            event_at=event_at,
            user_id=principal.user_id if principal else None,
            device_id=principal.device_id if principal else None,
            source=source,
            from_status_id=old_status_id,
            to_status_id=new_status.id,
            note=note,
            meta=meta,
        )

        spool.status_id = new_status.id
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
                selectinload(Spool.status),
            )
        )
        spools = {s.id: s for s in result.scalars().unique().all()}

        for sid in spool_ids:
            spool = spools.get(sid)
            if not spool:
                continue

            old_status_id = spool.status_id
            self.mark_opened(
                spool,
                spool.status.key if spool.status else None,
                status_key,
                event_at,
            )
            self.mark_archived(
                spool,
                spool.status.key if spool.status else None,
                status_key,
                event_at,
            )
            await self._create_event(
                spool_id=spool.id,
                event_type=status_key,
                event_at=event_at,
                user_id=principal.user_id if principal else None,
                source=source,
                from_status_id=old_status_id,
                to_status_id=new_status.id,
                note=note,
            )
            spool.status_id = new_status.id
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
        event = await self._create_event(
            spool_id=spool.id,
            event_type="dried",
            event_at=when,
            user_id=principal.user_id if principal else None,
            device_id=principal.device_id if principal else None,
            source=source,
            note=note,
            meta=meta or None,
        )
        # A back-dated entry must not move the reference point backwards.
        if spool.last_dried_at is None or when > spool.last_dried_at:
            spool.last_dried_at = when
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
    ) -> SpoolEvent:
        from_location_id = spool.location_id

        event = await self._create_event(
            spool_id=spool.id,
            event_type="move_location",
            event_at=event_at,
            user_id=principal.user_id if principal else None,
            device_id=principal.device_id if principal else None,
            source=source,
            from_location_id=from_location_id,
            to_location_id=to_location_id,
            note=note,
        )

        spool.location_id = to_location_id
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
        blocked_event_id: int | None = None
        rebuild_core_weight = await self._resolve_core_weight(spool)

        for event in events:
            if event.event_type == "measurement":
                tara = self._get_tara(spool, rebuild_core_weight)
                if tara is None:
                    blocked_event_id = event.id
                    remaining = None
                    await self._create_event(
                        spool_id=spool.id,
                        event_type="manual_adjust",
                        event_at=datetime.now(timezone.utc),
                        source="system",
                        meta={
                            "source": "rebuild",
                            "warning": "tara_missing",
                            "last_plausible_remaining_g": last_plausible_remaining,
                            "affected_event_id": blocked_event_id,
                        },
                        note="Rebuild blocked: tara missing, remaining set to NULL",
                    )
                    spool.remaining_weight_g = None
                    await self.db.commit()
                    return None

                remaining = event.measured_weight_g - tara
                if remaining < 0:
                    remaining = 0

            elif event.event_type == "manual_adjust":
                adj_type = event.meta.get("adjustment_type") if event.meta else None
                if adj_type == "absolute":
                    tara = self._get_tara(spool, rebuild_core_weight)
                    if tara is None:
                        blocked_event_id = event.id
                        remaining = None
                        await self._create_event(
                            spool_id=spool.id,
                            event_type="manual_adjust",
                            event_at=datetime.now(timezone.utc),
                            source="system",
                            meta={
                                "source": "rebuild",
                                "warning": "tara_missing",
                                "last_plausible_remaining_g": last_plausible_remaining,
                                "affected_event_id": blocked_event_id,
                            },
                            note="Rebuild blocked: tara missing, remaining set to NULL",
                        )
                        spool.remaining_weight_g = None
                        await self.db.commit()
                        return None

                    remaining = event.measured_weight_g - tara
                    if remaining < 0:
                        remaining = 0

                elif adj_type == "relative" and remaining is not None:
                    remaining += event.delta_weight_g
                    if remaining < 0:
                        remaining = 0

            elif event.event_type == "spool_full":
                event_meta = event.meta or {}
                if not event_meta.get("undone"):
                    new_remaining = event_meta.get("new_remaining_g")
                    if new_remaining is not None:
                        remaining = max(new_remaining, 0)

            elif event.event_type == "print_consumption" and remaining is not None:
                remaining += event.delta_weight_g
                if remaining < 0:
                    remaining = 0

            if remaining is not None:
                last_plausible_remaining = remaining

        spool.remaining_weight_g = remaining

        if remaining == 0 and spool.status.key != "empty":
            empty_status = await self._get_status_by_key("empty")
            if empty_status:
                self.mark_archived(
                    spool, spool.status.key if spool.status else None, "empty", datetime.now(timezone.utc)
                )
                spool.status_id = empty_status.id
                await self._create_event(
                    spool_id=spool.id,
                    event_type="empty",
                    event_at=datetime.now(timezone.utc),
                    source="system",
                    to_status_id=empty_status.id,
                    meta={
                        "auto": True,
                        "source": "rebuild",
                        "reason": "remaining_rebuilt_to_zero",
                    },
                )

        await self.db.commit()
        return remaining
