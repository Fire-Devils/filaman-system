import asyncio
import importlib
import inspect
import json
import logging
import math
import sys
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from weakref import WeakSet, WeakValueDictionary

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.core.async_tasks import await_driver_startup, finish_on_cancel
from app.core.cache import response_cache
from app.core.database import async_session_maker
from app.core.event_bus import event_bus
from app.core.file_lock import FileLockBusy
from app.core.shared_health import shared_display_store, shared_health_store
from app.models import Printer
from app.models.filament import Filament, FilamentColor
from app.models.plugin import InstalledPlugin
from app.models.printer import PrinterSlot, PrinterSlotAssignment
from app.models.printer_params import (
    FilamentPrinterInitialization,
    FilamentPrinterParam,
    SpoolPrinterParam,
)
from app.models.spool import Spool
from app.models.system_extra_field import SystemExtraField
from app.plugins.base import BaseDriver
from app.services.plugin_service import PLUGINS_DIR as USER_PLUGINS_DIR
from app.services.plugin_service import plugin_archive_lock
from app.services.spoolman_extra_field_mapping import (
    SpoolmanFieldError,
    convert_spoolman_value,
)
from app.services.spoolman_projection import owns_retained_source
from app.utils.colors import visible_rgb_hex_or_legacy

logger = logging.getLogger(__name__)
_EVENT_DRAIN_TIMEOUT = 5
_EVENT_CANCEL_TIMEOUT = 5
_DRIVER_START_TIMEOUT = 10
_DRIVER_STOP_TIMEOUT = 10
_DRIVER_REFRESH_TIMEOUT = 5
_DRIVER_RECONNECT_TIMEOUT = _DRIVER_START_TIMEOUT + _DRIVER_STOP_TIMEOUT
_DISPLAY_STATE_TIMEOUT = 0.4

# Built-in plugins ship with the image and live alongside this file
BUILTIN_PLUGINS_DIR = Path(__file__).parent

# Ensure user-installed plugins are discoverable under the app.plugins namespace
# so that imports like 'from app.plugins.bambulab.driver import Driver' resolve
# to /app/data/plugins/bambulab/driver.py in Docker.
if USER_PLUGINS_DIR != BUILTIN_PLUGINS_DIR:
    if str(USER_PLUGINS_DIR) not in sys.path:
        sys.path.insert(0, str(USER_PLUGINS_DIR))
    import app.plugins as _plugins_pkg

    if str(USER_PLUGINS_DIR) not in _plugins_pkg.__path__:
        _plugins_pkg.__path__.insert(0, str(USER_PLUGINS_DIR))


class EventEmitter:
    def __init__(self, printer_id: int, handler: Callable[[dict], None]):
        self.printer_id = printer_id
        self.handler = handler

    def emit(self, event_dict: dict[str, Any]) -> None:
        event_dict["printer_id"] = self.printer_id
        try:
            self.handler(event_dict)
        except Exception:
            logger.exception("Error handling event for printer %s", self.printer_id)


class PluginManager:
    def __init__(self):
        self.drivers: dict[int, BaseDriver] = {}
        self.health_status: dict[int, dict[str, Any]] = {}
        self._event_tasks: set[asyncio.Task[None]] = set()
        self._event_sources: dict[int, object] = {}
        self._accept_events = True
        self._display_tasks: dict[int, asyncio.Task[dict[str, Any] | None]] = {}
        self._timed_out_display_tasks: WeakSet[asyncio.Task[dict[str, Any] | None]] = WeakSet()
        # Plugin locks protect module reloads. Printer locks also cover changes across driver keys.
        self._driver_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._printer_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self._slot_write_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()

    def _driver_lock(self, driver_key: str) -> asyncio.Lock:
        lock = self._driver_locks.get(driver_key)
        if lock is None:
            lock = self._driver_locks[driver_key] = asyncio.Lock()
        return lock

    def _printer_lock(self, printer_id: int) -> asyncio.Lock:
        lock = self._printer_locks.get(printer_id)
        if lock is None:
            lock = self._printer_locks[printer_id] = asyncio.Lock()
        return lock

    def _create_event_handler(self, printer_id: int) -> Callable[[dict], None]:
        # Register before start() can emit and invalidate this token when that driver stops.
        source = self._event_sources[printer_id] = object()

        def handler(event: dict) -> None:
            if not self._accept_events or self._event_sources.get(printer_id) is not source:
                return
            logger.debug(
                f"Event handler called for printer {printer_id}: {event.get('event_type')}"
            )
            try:
                # Some drivers reuse their mutable slot records between reports.
                if event.get("event_type") == "slots_update":
                    event = deepcopy(event)
                task = asyncio.get_running_loop().create_task(self._handle_event(printer_id, event))
                self._event_tasks.add(task)
                task.add_done_callback(self._event_finished)
            except Exception:
                logger.exception("Failed to create task for event")

        return handler

    def _event_finished(self, task: asyncio.Task[None]) -> None:
        self._event_tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.error("Printer driver event failed", exc_info=exc)

    async def _handle_event(self, printer_id: int, event: dict) -> None:
        event_type = event.get("event_type")
        slots_count = len(event.get("slots", []))
        logger.info(
            f"Received event {event_type} for printer {printer_id} (slots: {slots_count})"
        )

        if event_type == "slots_update":
            await self._handle_slots_update(
                printer_id,
                event.get("slots", []),
                event.get("ams_info"),
                event.get("active_spool_id"),
            )
        elif event_type == "printer_status":
            # Forward printer status to frontend (heartbeat)
            await event_bus.publish(
                {
                    "event": "printer_status",
                    "printer_id": printer_id,
                    "connected": event.get("connected", False),
                    "timestamp": event.get("timestamp"),
                }
            )

    @staticmethod
    def _canonicalize_slot_index(slot_index: str) -> str:
        """Collapse legacy external VT keys (``255-254`` / ``255-255``) to ``255-0`` / ``255-1``."""
        if not slot_index or "-" not in slot_index:
            return slot_index
        a, _, t = slot_index.partition("-")
        try:
            ams_id, tray = int(a), int(t)
        except ValueError:
            return slot_index
        if ams_id == 254:
            tray = 1 if tray in (1, 255) else 0
            ams_id = 255
        elif ams_id == 255:
            if tray == 254:
                tray = 0
            elif tray == 255:
                tray = 1
        return f"{ams_id}-{tray}"

    @staticmethod
    def _slot_index_to_no(slot_index: str) -> int:
        """Convert driver slot_index string (e.g. '0-1', '255-0') to integer slot_no."""
        slot_index = PluginManager._canonicalize_slot_index(slot_index)
        parts = slot_index.split("-", 1)
        if len(parts) == 2:
            try:
                unit, tray = int(parts[0]), int(parts[1])
                if unit >= 200:  # external tray
                    return 1000 + tray
                return unit * 4 + tray
            except ValueError:
                pass
        return hash(slot_index) % 10000

    @staticmethod
    def _parse_spool_id(raw: Any) -> int | None:
        """Coerce a driver-supplied spool id to a positive int, else None."""
        if raw is None or isinstance(raw, bool):
            return None
        try:
            parsed = int(raw)
        except (TypeError, ValueError, OverflowError):
            return None
        return parsed if parsed > 0 else None

    @staticmethod
    def _ams_unit_id(slot_index: str) -> int | None:
        """AMS or AMS-HT unit id for a slot, or None for an external holder.

        External trays (``254`` / ``255``) are not AMS bays. Unplugging one
        does not go through the disappeared-unit pass; the legacy-key pass
        still retires ``255-254`` / ``255-255``.
        """
        canon = PluginManager._canonicalize_slot_index(slot_index or "")
        if not canon or "-" not in canon:
            return None
        ams_text, _, _tray = canon.partition("-")
        try:
            ams_id = int(ams_text)
        except ValueError:
            return None
        if ams_id in (254, 255):
            return None
        return ams_id

    @staticmethod
    def _reported_ams_unit_ids(ams_info: dict | None) -> set[int] | None:
        """Unit ids in this snapshot.

        ``None`` means the driver did not send a unit list (the empty
        refresh path). An empty set means the snapshot listed no AMS or
        AMS-HT units. Moonraker always sends a list (empty without an AMS);
        its toolheads are not AMS units, but the snapshot rule keeps them
        active because they are reported in the same snapshot.
        """
        if not isinstance(ams_info, dict) or "ams_units" not in ams_info:
            return None
        units = ams_info.get("ams_units")
        if not isinstance(units, list):
            return None
        ids: set[int] = set()
        for unit in units:
            if not isinstance(unit, dict):
                continue
            try:
                ids.add(int(unit["ams_id"]))
            except (KeyError, TypeError, ValueError):
                continue
        return ids

    @staticmethod
    def _color_key(value: Any) -> str:
        """First 6 hex digits, so ``FF0000`` and ``FF0000FF`` compare equal."""
        text = str(value or "").strip().lstrip("#")
        if len(text) >= 6 and all(c in "0123456789abcdefABCDEF" for c in text[:6]):
            return text[:6].upper()
        return ""

    @staticmethod
    def _materials_conflict(stored: str, incoming: str) -> bool:
        """True when two material names cannot be the same filament.

        ``PLA`` and ``PLA-CF`` do not conflict: the printer's tray code is
        often more specific than the filament's material type.
        """
        left = stored.strip().lower()
        right = incoming.strip().lower()
        if not left or not right or left == right:
            return False
        return not (left.startswith(right) or right.startswith(left))

    @staticmethod
    def _tray_contradicts_stored(incoming: dict, stored: dict | None) -> bool:
        """True when a loaded tray cannot still be the spool last saved here.

        A restart sends no spool id for a bay that still holds the same
        filament. A swap sends no spool id too, but the material or color
        has changed. Only that second case should drop the stored link.
        """
        previous = stored or {}
        if PluginManager._materials_conflict(
            str(previous.get("tray_type") or ""),
            str(incoming.get("tray_type") or ""),
        ):
            return True
        old_color = PluginManager._color_key(previous.get("tray_color"))
        new_color = PluginManager._color_key(incoming.get("tray_color"))
        return bool(old_color and new_color and old_color != new_color)

    async def _apply_spool_to_assignment(
        self,
        db: AsyncSession,
        assignment: PrinterSlotAssignment,
        spool_id: int | None,
        meta: dict,
        *,
        present: bool | None = None,
    ) -> dict:
        """Point an assignment at a spool and mirror its material/color into meta."""
        meta = dict(meta or {})

        spool: Spool | None = None
        if spool_id is not None:
            # Look the spool up before touching the assignment, and without
            # autoflush: a pending assignment pointing at an unknown spool
            # would be flushed by this very query and break the spools FK.
            with db.no_autoflush:
                spool_res = await db.execute(
                    select(Spool)
                    .options(
                        selectinload(Spool.filament).selectinload(Filament.manufacturer),
                        selectinload(Spool.filament)
                        .selectinload(Filament.filament_colors)
                        .selectinload(FilamentColor.color),
                    )
                    .where(Spool.id == spool_id)
                )
                spool = spool_res.scalar_one_or_none()
            if spool is None:
                # The driver reported a spool this FilaMan does not know. Linking
                # it would break the spools FK and drop every slot of the
                # printer, so keep the bay loaded but unlinked.
                logger.warning(
                    "Printer slot reports unknown spool %s; leaving the slot unlinked",
                    spool_id,
                )

        known_spool_id = spool.id if spool is not None else None
        assignment.spool_id = known_spool_id
        assignment.present = (spool_id is not None) if present is None else present
        meta["active_spool_id"] = known_spool_id

        if spool_id is None:
            if not assignment.present:
                meta.pop("tray_type", None)
                meta.pop("tray_color", None)
            return meta
        if spool is None:
            return meta

        assignment.spool = spool
        filament = spool.filament
        if filament is not None:
            if filament.material_type:
                meta["tray_type"] = filament.material_type
            if filament.filament_colors:
                first_color = filament.filament_colors[0].color
                if first_color and first_color.hex_code:
                    meta["tray_color"] = visible_rgb_hex_or_legacy(
                        first_color.hex_code
                    ).replace("#", "")
        return meta

    async def _handle_slots_update(
        self,
        printer_id: int,
        slots_data: list[dict],
        ams_info: dict | None = None,
        active_spool_id_raw: Any | None = None,
    ) -> None:
        """Upsert PrinterSlot and PrinterSlotAssignment from driver slot events."""
        try:
            if active_spool_id_raw is None and isinstance(ams_info, dict):
                active_spool_id_raw = ams_info.get("active_spool_id")

            active_spool_id: int | None = None
            if active_spool_id_raw is not None:
                try:
                    parsed_active = int(active_spool_id_raw)
                    if parsed_active > 0:
                        active_spool_id = parsed_active
                except (TypeError, ValueError, OverflowError):
                    active_spool_id = None

            # A slower snapshot must not overwrite a later removal or insertion.
            lock = self._slot_write_locks.setdefault(printer_id, asyncio.Lock())
            async with lock, async_session_maker() as db:
                # Set when the driver reports spool ownership per slot; suppresses
                # the printer-wide fallback below.
                per_slot_spools = False

                # Upsert slots if any. An empty list is the driver-health
                # refresh and must not retire bays.
                if slots_data:
                    reported_ams_units = self._reported_ams_unit_ids(ams_info)
                    reported_active_indexes: set[str] = set()
                    for slot_data in slots_data:
                        slot_index = self._canonicalize_slot_index(
                            slot_data.get("slot_index", "") or ""
                        )
                        slot_no = self._slot_index_to_no(slot_index)
                        slot_name = slot_data.get("slot_name", f"Slot {slot_no}")
                        reported_kind = slot_data.get("slot_kind")
                        slot_fields: dict = {"slot_index": slot_index}
                        if isinstance(reported_kind, str) and reported_kind:
                            slot_fields["slot_kind"] = reported_kind
                        active = slot_data.get("is_active") is not False
                        present = active and slot_data.get("present", False)
                        if active:
                            reported_active_indexes.add(slot_index)

                        # Upsert PrinterSlot — eager-load assignment to avoid MissingGreenlet
                        result = await db.execute(
                            select(PrinterSlot)
                            .options(selectinload(PrinterSlot.assignment))
                            .where(
                                PrinterSlot.printer_id == printer_id,
                                PrinterSlot.slot_no == slot_no,
                            )
                        )
                        printer_slot = result.scalar_one_or_none()

                        is_new = False
                        if not printer_slot:
                            if not active:
                                continue
                            printer_slot = PrinterSlot(
                                printer_id=printer_id,
                                slot_no=slot_no,
                                name=slot_name,
                                is_active=True,
                                custom_fields=slot_fields,
                            )
                            db.add(printer_slot)
                            await db.flush()
                            is_new = True
                        else:
                            printer_slot.name = slot_name
                            printer_slot.is_active = active
                            printer_slot.custom_fields = {
                                **(printer_slot.custom_fields or {}),
                                **slot_fields,
                            }

                        # Build meta dict from driver-specific fields
                        meta = {}
                        for key in (
                            "tray_type",
                            "tray_color",
                            "tray_info_idx",
                            "nozzle_temp_min",
                            "nozzle_temp_max",
                            "setting_id",
                            "cali_idx",
                        ):
                            if key in slot_data:
                                meta[key] = slot_data[key]

                        # Upsert PrinterSlotAssignment
                        # For new slots, always create assignment (no lazy-load risk)
                        # For existing slots, assignment is eager-loaded via selectinload
                        stored_meta: dict = {}
                        stored_spool_id = None
                        if not is_new and printer_slot.assignment:
                            assignment = printer_slot.assignment
                            stored_meta = dict(assignment.meta or {})
                            stored_spool_id = assignment.spool_id
                            assignment.present = present
                            assignment.meta = meta
                        else:
                            assignment = PrinterSlotAssignment(
                                slot_id=printer_slot.id,
                                present=present,
                                meta=meta,
                            )
                            db.add(assignment)

                        # Drivers that track a spool per slot (e.g. multi-toolhead
                        # Moonraker) report it here; that beats the printer-wide
                        # active spool, which cannot say *which* slot it belongs to.
                        if "spool_id" in slot_data or not active:
                            per_slot_spools |= active
                            incoming_spool_id = (
                                self._parse_spool_id(slot_data.get("spool_id")) if active else None
                            )
                            # A loaded bay with no spool id means the driver does
                            # not know the spool (Bambuddy's sticky map is empty
                            # after a restart). Keep the stored link, and its
                            # meta, unless the live tray is a different filament.
                            # An empty bay (present false) still clears it.
                            if (
                                active
                                and incoming_spool_id is None
                                and present
                                and stored_spool_id
                                and not self._tray_contradicts_stored(meta, stored_meta)
                            ):
                                assignment.spool_id = stored_spool_id
                                assignment.meta = stored_meta
                                assignment.present = present
                            else:
                                assignment.meta = await self._apply_spool_to_assignment(
                                    db,
                                    assignment,
                                    incoming_spool_id,
                                    meta,
                                    present=slot_data.get("present") if active else False,
                                )
                                assignment.updated_at = datetime.now(UTC)

                    # Retire legacy external keys (255-254 / 255-255) once the
                    # canonical 255-0 / 255-1 rows exist, so AMS View and the
                    # printer page stop listing four External bays on H2C/H2D.
                    all_slots = (
                        (
                            await db.execute(
                                select(PrinterSlot).where(
                                    PrinterSlot.printer_id == printer_id
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    active_indexes = {
                        (s.custom_fields or {}).get("slot_index")
                        for s in all_slots
                        if s.is_active and (s.custom_fields or {}).get("slot_index")
                    }
                    for slot in all_slots:
                        raw = (slot.custom_fields or {}).get("slot_index") or ""
                        canon = self._canonicalize_slot_index(raw)
                        if (
                            slot.is_active
                            and raw
                            and canon != raw
                            and (
                                canon in active_indexes
                                or (
                                    raw in ("255-254", "255-255")
                                    and active_indexes & {"255-0", "255-1"}
                                )
                            )
                        ):
                            slot.is_active = False
                            logger.info(
                                f"Deactivated legacy external slot {raw!r} "
                                f"on printer {printer_id} (canonical {canon})"
                            )
                            continue
                        # A snapshot that names AMS units drops bays it no
                        # longer lists, unless this snapshot reported the slot
                        # active itself (e.g. Moonraker toolheads). Otherwise an unplugged AMS-HT stays
                        # active and the Display API keeps drawing an empty HT.
                        if reported_ams_units is None or not slot.is_active:
                            continue
                        if canon in reported_active_indexes:
                            continue
                        unit_id = self._ams_unit_id(raw)
                        if unit_id is not None and unit_id not in reported_ams_units:
                            slot.is_active = False
                            logger.info(
                                "Deactivated unplugged AMS unit %s slot %s on printer %s",
                                unit_id,
                                raw,
                                printer_id,
                            )

                    await db.commit()
                    logger.info(
                        f"Updated {len(slots_data)} slots for printer {printer_id}"
                    )
                    # Broadcast to SSE clients
                    await event_bus.publish(
                        {"event": "slots_update", "printer_id": printer_id}
                    )

                active_spool_synced = False
                if active_spool_id_raw is not None and not per_slot_spools:
                    slot_result = await db.execute(
                        select(PrinterSlot)
                        .options(selectinload(PrinterSlot.assignment))
                        .where(PrinterSlot.printer_id == printer_id, PrinterSlot.is_active.is_(True))
                        .order_by(PrinterSlot.slot_no)
                    )
                    printer_slots = slot_result.scalars().all()

                    active_slot: PrinterSlot | None = None
                    if len(printer_slots) > 1:
                        # A printer-wide active spool means "loaded in the toolhead"
                        # and cannot name a slot, so on AMS/MMU printers stamping it
                        # into 0-0 would overwrite that slot's real assignment.
                        # Callers passing an empty slot list (driver_health refresh,
                        # driver startup) reach here on every poll.
                        logger.debug(
                            f"Skipping active-spool fallback for printer {printer_id}: "
                            f"{len(printer_slots)} slots, active spool names none of them"
                        )
                    else:
                        for slot in printer_slots:
                            slot_index = (slot.custom_fields or {}).get("slot_index")
                            if slot_index == "0-0":
                                active_slot = slot
                                break
                        if active_slot is None and printer_slots:
                            active_slot = printer_slots[0]

                    if active_slot is not None:
                        assignment = active_slot.assignment
                        if assignment is None:
                            assignment = PrinterSlotAssignment(
                                slot_id=active_slot.id,
                                present=active_spool_id is not None,
                                meta={},
                            )
                            db.add(assignment)
                            await db.flush()

                        # Publishing unchanged state would trigger another health read via SSE.
                        previous_state = (
                            assignment.spool_id,
                            assignment.present,
                            assignment.meta,
                        )
                        assignment.meta = await self._apply_spool_to_assignment(
                            db, assignment, active_spool_id, assignment.meta or {}
                        )
                        active_spool_synced = previous_state != (
                            assignment.spool_id,
                            assignment.present,
                            assignment.meta,
                        )
                        if active_spool_synced:
                            assignment.updated_at = datetime.now(UTC)

                if active_spool_synced:
                    await db.commit()
                    await event_bus.publish(
                        {"event": "slots_update", "printer_id": printer_id},
                        {"event": "printer_update", "printer_id": printer_id},
                    )

                # Persist AMS/slot summary to Printer.custom_fields
                if ams_info:
                    printer = await db.get(Printer, printer_id)
                    if printer:
                        if active_spool_id_raw is not None and isinstance(
                            ams_info, dict
                        ):
                            ams_info = {
                                **ams_info,
                                "active_spool_id": active_spool_id,
                            }
                        printer.custom_fields = {
                            **(printer.custom_fields or {}),
                            "slot_summary": ams_info,
                        }
                        flag_modified(printer, "custom_fields")
                        await db.commit()
                        logger.info(f"Persisted slot_summary for printer {printer_id}")
                        await event_bus.publish(
                            {"event": "printer_update", "printer_id": printer_id}
                        )
        except Exception:
            logger.exception("Error applying slot updates for printer %s", printer_id)

    def load_driver(self, driver_key: str) -> type[BaseDriver] | None:
        from app.services.plugin_service import plugin_dependencies_available

        # app.plugins.__path__ includes both USER_PLUGINS_DIR and BUILTIN_PLUGINS_DIR,
        # so a single import covers user-installed and built-in plugins.
        try:
            with plugin_archive_lock(driver_key, reading=True):
                if not plugin_dependencies_available(USER_PLUGINS_DIR / driver_key):
                    logger.warning("Driver %s has unresolved plugin dependencies", driver_key)
                    return None
                module = importlib.import_module(f"app.plugins.{driver_key}.driver")
                driver_class = getattr(module, "Driver", None)
                if driver_class and issubclass(driver_class, BaseDriver):
                    return driver_class
        except FileLockBusy:
            logger.info("Plugin files are changing. Driver %s will be retried.", driver_key)
        except ImportError as exc:
            logger.warning("Could not load plugin %s: %s", driver_key, exc)
        except Exception:
            logger.exception("Could not load plugin %s", driver_key)
        return None

    async def start_printer(self, printer: Printer) -> bool:
        async with self._driver_lock(printer.driver_key), self._printer_lock(printer.id):
            return await self._start_printer(printer)

    async def reload_driver(self, driver_key: str, printers: Iterable[Printer] = ()) -> None:
        async with self._driver_lock(driver_key):
            for printer_id, driver in list(self.drivers.items()):
                if driver.driver_key == driver_key:
                    await self.stop_printer(printer_id)

            prefix = f"app.plugins.{driver_key}"
            for name in list(sys.modules):
                if name == prefix or name.startswith(prefix + "."):
                    del sys.modules[name]
            importlib.invalidate_caches()

            for printer in printers:
                async with self._printer_lock(printer.id):
                    await self._start_printer(printer)

    async def _start_printer(self, printer: Printer) -> bool:
        if printer.id in self.drivers:
            return True

        driver_class = self.load_driver(printer.driver_key)
        if not driver_class:
            logger.error(f"Driver not found: {printer.driver_key}")
            self.health_status[printer.id] = {
                "driver_key": printer.driver_key,
                "status": "error",
                "message": f"Driver not found: {printer.driver_key}",
            }
            return False

        emitter = EventEmitter(printer.id, self._create_event_handler(printer.id))
        config = printer.driver_config or {}
        driver = None

        try:
            # Ensure plugin-specific extra fields exist before starting the driver
            await self._ensure_plugin_extra_fields(printer.driver_key)
            await self._migrate_spoolman_bambu_fields(printer.driver_key)
            await self._copy_params_to_new_printer(printer.driver_key, printer.id)

            driver = driver_class(
                printer_id=printer.id,
                config=config,
                emitter=emitter.emit,
            )
            driver.validate_config()
            await await_driver_startup(driver.start(), _DRIVER_START_TIMEOUT)

            # Sync the active spool before the first load of the spool page.
            await self.refresh_driver_slots(printer.id, driver)

            self.health_status[printer.id] = self.read_driver_health(printer.id, driver)
            self.drivers[printer.id] = driver
            logger.info(f"Started driver {printer.driver_key} for printer {printer.id}")
            return True
        except (Exception, asyncio.CancelledError) as exc:
            self._event_sources.pop(printer.id, None)
            if driver is not None:
                try:
                    await finish_on_cancel(driver.stop(), timeout=_DRIVER_STOP_TIMEOUT)
                except Exception:
                    logger.exception("Could not stop partially started driver for printer %s", printer.id)
            if isinstance(exc, asyncio.CancelledError):
                raise
            logger.error(f"Error starting driver for printer {printer.id}: {exc}")
            self.health_status[printer.id] = {
                "driver_key": printer.driver_key,
                "status": "error",
                "message": "Driver start timed out" if isinstance(exc, TimeoutError) else str(exc),
            }
            return False

    async def refresh_driver_slots(self, printer_id: int, driver: BaseDriver) -> None:
        refresh_status = getattr(driver, "refresh_status", None)
        if not callable(refresh_status):
            return
        try:
            payload = refresh_status()
            if inspect.isawaitable(payload):
                payload = await await_driver_startup(payload, _DRIVER_REFRESH_TIMEOUT)
            if isinstance(payload, dict):
                await self._handle_slots_update(printer_id, [], None, payload.get("active_spool_id"))
        except Exception:
            logger.debug("Could not refresh slots for printer %s", printer_id, exc_info=True)

    async def stop_printer(self, printer_id: int) -> None:
        async with self._printer_lock(printer_id):
            driver = self.drivers.pop(printer_id, None)
            self.health_status.pop(printer_id, None)
            self._event_sources.pop(printer_id, None)
            # Invalidate snapshots under the same lock that guards the replacement.
            shared_health_store.clear(printer_id)
            shared_display_store.clear(printer_id)
            display_task = self._display_tasks.pop(printer_id, None)
            try:
                if display_task is not None and not display_task.done():
                    display_task.cancel()
                    await finish_on_cancel(
                        asyncio.gather(display_task, return_exceptions=True), timeout=_DRIVER_STOP_TIMEOUT
                    )
            finally:
                if driver:
                    try:
                        await finish_on_cancel(driver.stop(), timeout=_DRIVER_STOP_TIMEOUT)
                        logger.info(f"Stopped driver for printer {printer_id}")
                    except Exception:
                        logger.exception("Error stopping driver for printer %s", printer_id)

    async def start_all(self) -> None:
        async with async_session_maker() as db:
            # Deaktivierte Plugins ermitteln (driver_key)
            disabled_result = await db.execute(
                select(InstalledPlugin.driver_key).where(
                    InstalledPlugin.is_active.is_(False),
                    InstalledPlugin.driver_key.isnot(None),
                )
            )
            disabled_drivers = {r for r in disabled_result.scalars().all()}

            result = await db.execute(
                select(Printer).where(
                    Printer.is_active.is_(True),
                    Printer.deleted_at.is_(None),
                )
            )
            printers = result.scalars().all()

            self._accept_events = True
            for printer in printers:
                if printer.driver_key in disabled_drivers:
                    logger.info(
                        f"Skipping printer {printer.id}: plugin '{printer.driver_key}' is deactivated"
                    )
                    continue
                await self.start_printer(printer)

    async def stop_all(self) -> None:
        # Prevent new writes while admitted events finish or roll back before election moves.
        self._accept_events = False
        self._event_sources.clear()
        try:
            for printer_id in list(self.drivers):
                await self.stop_printer(printer_id)
        finally:
            tasks = tuple(self._event_tasks)
            if tasks:
                pending = tasks
                try:
                    _, pending = await asyncio.wait(tasks, timeout=_EVENT_DRAIN_TIMEOUT)
                    if pending:
                        logger.warning("Cancelling %d unfinished printer events during handoff", len(pending))
                finally:
                    for task in pending:
                        task.cancel()
                    await finish_on_cancel(asyncio.gather(*tasks, return_exceptions=True), timeout=_EVENT_CANCEL_TIMEOUT)

    async def reconnect_all(self) -> dict[int, str]:
        """Reconnect all active printers. Returns {printer_id: status} map."""
        results: dict[int, str] = {}
        async with async_session_maker() as db:
            result = await db.execute(
                select(Printer).where(
                    Printer.is_active.is_(True),
                    Printer.deleted_at.is_(None),
                    ~select(InstalledPlugin.id).where(
                        InstalledPlugin.driver_key == Printer.driver_key,
                        InstalledPlugin.is_active.is_(False),
                    ).exists(),
                )
            )
            printers = result.scalars().all()

        for printer in printers:
            if (result := await self._reconnect_printer(printer)) is not None:
                results[printer.id] = result
        return results

    async def _reconnect_printer(self, printer: Printer) -> str | None:
        async with self._driver_lock(printer.driver_key), self._printer_lock(printer.id):
            # A prior printer may have taken long enough for this printer to change.
            async with async_session_maker() as db:
                disabled_plugin = select(InstalledPlugin.id).where(
                    InstalledPlugin.driver_key == Printer.driver_key,
                    InstalledPlugin.is_active.is_(False),
                ).exists()
                current = await db.scalar(select(Printer).where(
                    Printer.id == printer.id,
                    Printer.driver_key == printer.driver_key,
                    Printer.is_active.is_(True),
                    Printer.deleted_at.is_(None),
                    ~disabled_plugin,
                ).execution_options(populate_existing=True))
            if current is None:
                return None

            driver = self.drivers.get(printer.id)
            if driver is None:
                started = await self._start_printer(current)
                result = "started" if started else "start_failed"
            else:
                try:
                    await await_driver_startup(driver.reconnect(), _DRIVER_RECONNECT_TIMEOUT)
                except TimeoutError:
                    logger.warning("Reconnect timed out for printer %s", printer.id)
                    result = "error: reconnect timed out"
                except Exception as e:
                    logger.exception("Reconnect failed for printer %s", printer.id)
                    result = f"error: {e}"
                else:
                    result = "reconnected"
                self.health_status[printer.id] = self.read_driver_health(printer.id, driver)

            if (health := self.health_status.get(printer.id)) is not None:
                shared_health_store.publish({printer.id: health})
            return result

    @staticmethod
    def read_driver_health(printer_id: int, driver: BaseDriver) -> dict[str, Any]:
        try:
            return driver.health()
        except Exception:
            logger.exception("Could not read health for printer %s", printer_id)
            return {"driver_key": driver.driver_key, "status": "error"}

    def get_health(self) -> dict[int, dict[str, Any]]:
        self.health_status.update({
            printer_id: self.read_driver_health(printer_id, driver)
            for printer_id, driver in self.drivers.items()
        })
        return dict(self.health_status)

    async def get_display_states(
        self, printer_ids: Iterable[int] | None = None
    ) -> dict[int, dict[str, Any]]:
        """Live state of every local driver, for the Display API.

        A driver without ``get_display_state()`` falls back to ``health()``:
        that already carries ``connected`` and the AMS ``ams_units``, which is
        what the display service needs for the online badge and the climate.
        """
        ids = list(self.drivers if printer_ids is None else printer_ids)
        drivers = {printer_id: self.drivers[printer_id] for printer_id in ids if printer_id in self.drivers}

        async def collect(printer_id: int) -> dict[str, Any] | None:
            try:
                state = await self.get_display_state(printer_id)
                return json.loads(json.dumps(state, allow_nan=False))
            except Exception:
                logger.debug("get_display_state failed for printer %s", printer_id, exc_info=True)
                return None

        tasks = {}
        for printer_id in drivers:
            task = self._display_tasks.get(printer_id)
            if task is None or task.done():
                task = self._display_tasks[printer_id] = asyncio.create_task(collect(printer_id))
            if task not in self._timed_out_display_tasks:
                tasks[printer_id] = task
        if not tasks:
            return {}

        # A stuck getter keeps its task slot until it exits, so later polls cannot spawn copies.
        _, pending = await asyncio.wait(tasks.values(), timeout=_DISPLAY_STATE_TIMEOUT)
        for task in pending:
            if task not in self._timed_out_display_tasks:
                self._timed_out_display_tasks.add(task)
                task.cancel()

        states = {}
        for printer_id, task in tasks.items():
            if (
                task in self._timed_out_display_tasks
                or task.cancelled()
                or self.drivers.get(printer_id) is not drivers[printer_id]
            ):
                continue
            state = task.result()
            if state is not None:
                states[printer_id] = state
        return states

    async def get_display_state(self, printer_id: int) -> dict[str, Any] | None:
        """Live state of one local driver, or None when there is no driver here."""
        driver = self.drivers.get(printer_id)
        if driver is None:
            return None
        state: Any = None
        getter = getattr(driver, "get_display_state", None)
        if getter is not None:
            state = getter()
            if inspect.isawaitable(state):
                state = await state
        if not isinstance(state, dict):
            health = getattr(driver, "health", None)
            state = health() if callable(health) else None
        return state if isinstance(state, dict) else None

    # -- Plugin Extra-Field Management ----------------------------------------

    @staticmethod
    def _plugin_search_dirs() -> list[Path]:
        """Return plugin directories in search priority order (user-installed first)."""
        dirs = [USER_PLUGINS_DIR]
        if BUILTIN_PLUGINS_DIR != USER_PLUGINS_DIR:
            dirs.append(BUILTIN_PLUGINS_DIR)
        return dirs

    # -- Plugin Extra-Field Management ----------------------------------------

    def _load_plugin_json(self, driver_key: str) -> dict[str, Any] | None:
        """Load and return the parsed plugin.json for a given driver."""
        for base_dir in self._plugin_search_dirs():
            json_path = base_dir / driver_key / "plugin.json"
            try:
                return json.loads(json_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
        logger.warning(f"Could not load plugin.json for {driver_key}")
        return None

    def _option_labels(self, driver_key: str, options_file: str) -> dict[str, str]:
        """Read the plugin catalog shared by dropdowns and assignment."""
        for base_dir in self._plugin_search_dirs():
            try:
                raw = json.loads((base_dir / driver_key / options_file).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            return {
                idx: info.get("name", idx) if isinstance(info, dict) else str(info)
                for idx, info in raw.items() if not idx.startswith("_")
            }
        logger.warning(f"Could not load {options_file} for {driver_key}")
        return {}

    def _resolve_options(
        self, driver_key: str, field_def: dict[str, Any]
    ) -> list[str] | None:
        if options_file := field_def.get("options_file"):
            return sorted(self._option_labels(driver_key, options_file).values())
        return field_def.get("options")

    def get_printer_parameter_fields(self, driver_key: str, target_type: str | None = None) -> list[dict[str, Any]]:
        """Read declared driver fields without global ownership or a running driver."""
        manifest = self._load_plugin_json(driver_key)
        config = (manifest or {}).get("printer_params", {})
        if target_type and target_type not in config.get("target_types", []):
            return []
        return [
            {
                "key": field["key"],
                "label": field["label"],
                "field_type": field.get("field_type", "text"),
                "options": self._resolve_options(driver_key, field),
                "config": field.get("config"),
            }
            for field in config.get("fields", [])
            if not target_type or field.get("target_type", target_type) == target_type
        ]

    async def _ensure_plugin_extra_fields(self, driver_key: str) -> None:
        """Create or update plugin-defined SystemExtraFields from plugin.json.

        Reads printer_params.fields from the plugin's plugin.json and creates/updates
        corresponding SystemExtraField entries for each target_type.  Also cleans up
        legacy fields listed in printer_params.migration.legacy_renames.
        Idempotent — safe to call on every start.
        """
        plugin_json = self._load_plugin_json(driver_key)
        if not plugin_json:
            return

        printer_params_cfg = plugin_json.get("printer_params")
        if not printer_params_cfg:
            return  # Plugin defines no printer params

        target_types = printer_params_cfg.get("target_types", [])
        field_defs = printer_params_cfg.get("fields", [])
        migration = printer_params_cfg.get("migration", {})
        legacy_renames = migration.get("legacy_renames", {})

        if not target_types or not field_defs:
            return

        resolved_fields = self.get_printer_parameter_fields(driver_key)

        async with async_session_maker() as db:
            # Create or update field definitions
            for target_type in target_types:
                for fdef in resolved_fields:
                    result = await db.execute(
                        select(SystemExtraField).where(
                            SystemExtraField.target_type == target_type,
                            SystemExtraField.key == fdef["key"],
                        )
                    )
                    field = result.scalar_one_or_none()

                    if field:
                        # Update options/label/field_type if changed (plugin may have been updated)
                        changed = False
                        if fdef["options"] is not None:
                            # JSON-safe comparison: always force-update options from options_file
                            # to avoid subtle SQLAlchemy JSON deserialization mismatches
                            db_options_json = json.dumps(
                                field.options or [], ensure_ascii=False, sort_keys=True
                            )
                            new_options_json = json.dumps(
                                fdef["options"], ensure_ascii=False, sort_keys=True
                            )
                            if db_options_json != new_options_json:
                                logger.info(
                                    f"Updating options for {target_type}/{fdef['key']} ({len(fdef['options'])} entries)"
                                )
                                field.options = fdef["options"]
                                flag_modified(field, "options")
                                changed = True
                        if field.label != fdef["label"]:
                            field.label = fdef["label"]
                            changed = True
                        if field.field_type != fdef["field_type"]:
                            field.field_type = fdef["field_type"]
                            changed = True
                        db_config_json = json.dumps(
                            field.config or {}, ensure_ascii=False, sort_keys=True
                        )
                        new_config_json = json.dumps(
                            fdef["config"] or {}, ensure_ascii=False, sort_keys=True
                        )
                        if db_config_json != new_config_json:
                            field.config = fdef["config"]
                            flag_modified(field, "config")
                            changed = True
                        if changed:
                            logger.info(
                                f"Updated {target_type}/{fdef['key']} field definition"
                            )
                    else:
                        db.add(
                            SystemExtraField(
                                target_type=target_type,
                                key=fdef["key"],
                                label=fdef["label"],
                                field_type=fdef["field_type"],
                                options=fdef["options"],
                                config=fdef["config"],
                                source=driver_key,
                            )
                        )
                        logger.info(
                            f"Created {target_type}/{fdef['key']} SystemExtraField"
                        )

            # Clean up legacy fields: renamed keys that now have new names
            current_keys = {f["key"] for f in resolved_fields}
            for old_key in legacy_renames:
                if old_key in current_keys:
                    continue  # Old key is still a valid current key, skip
                for target_type in target_types:
                    legacy = await db.execute(
                        select(SystemExtraField).where(
                            SystemExtraField.target_type == target_type,
                            SystemExtraField.key == old_key,
                            SystemExtraField.source == driver_key,
                        )
                    )
                    legacy_field = legacy.scalar_one_or_none()
                    if legacy_field:
                        await db.delete(legacy_field)
                        logger.info(
                            f"Removed legacy {target_type}/{old_key} SystemExtraField"
                        )

            # Clean up legacy fields with old target_type (e.g. 'filament' instead of 'filament_printer_param')
            legacy_target_cleanup = await db.execute(
                select(SystemExtraField).where(
                    SystemExtraField.source == driver_key,
                    SystemExtraField.target_type.notin_(target_types),
                )
            )
            for legacy_field in legacy_target_cleanup.scalars().all():
                await db.delete(legacy_field)
                logger.info(
                    f"Removed legacy {legacy_field.target_type}/{legacy_field.key} SystemExtraField (wrong target_type)"
                )

            await db.commit()

            # Invalidate extra_fields cache after plugin fields are created/updated
            for target_type in target_types:
                response_cache.delete(f"extra_fields:{target_type}:{driver_key}")
                response_cache.delete(f"extra_fields:{target_type}:all")
            response_cache.delete("extra_fields:all:all")

    async def _migrate_spoolman_bambu_fields(self, driver_key: str) -> None:
        """Migrate bambu_* calibration data from custom_fields into printer_params tables.

        Extracts per-printer calibration fields (bambu_setting_id, bambu_k_value, etc.)
        from custom_fields.spoolman_extra and top-level custom_fields, creates
        FilamentPrinterParam / SpoolPrinterParam entries for all existing printers of
        this driver, then removes the migrated keys from custom_fields.

        Uses legacy_renames from plugin.json to rename old field keys.
        Idempotent — upserts every entity/printer/parameter combination independently."""
        # Load legacy_renames from plugin.json
        plugin_json = self._load_plugin_json(driver_key)
        if not plugin_json:
            return
        printer_params_cfg = plugin_json.get("printer_params", {})
        migration = printer_params_cfg.get("migration", {})
        legacy_renames = migration.get("legacy_renames", {})
        allowed_keys = self._bambu_parameter_keys(driver_key, printer_params_cfg)
        if allowed_keys == set():
            return

        # Only BambuLab treats the legacy Spoolman material index as tray_info_idx.
        RENAME_KEYS = dict(legacy_renames)
        if driver_key == "bambulab":
            RENAME_KEYS["bambu_idx"] = "bambu_tray_idx"

        KEEP_IN_CUSTOM_FIELDS: set[str] = {
            # Bambuddy profile metadata — not printer calibration params.
            "bambu_profile_base_name",
            "bambu_profiles_by_model",
            "bambu_slicer_filament",
            "bambu_slicer_filament_name",
            "bambu_color_name",
            # Spool identity (RFID tag UIDs) written by the driver — not params.
            "bambu_rfid_tag_1",
            "bambu_rfid_tag_2",
        }

        async with async_session_maker() as db:
            # Find all active printers for this driver
            result = await db.execute(
                select(Printer).where(
                    Printer.driver_key == driver_key,
                    Printer.deleted_at.is_(None),
                )
            )
            printers = result.scalars().all()
            if not printers:
                return

            printer_ids = [p.id for p in printers]
            # Rename only this driver's rows; an existing destination is authoritative.
            for model, entity_key in (
                (FilamentPrinterParam, "filament_id"),
                (SpoolPrinterParam, "spool_id"),
            ):
                if not legacy_renames:
                    break
                rows = list(await db.scalars(select(model).where(
                    model.printer_id.in_(printer_ids),
                    model.param_key.in_([*legacy_renames, *legacy_renames.values()]),
                )))
                existing = {
                    (getattr(row, entity_key), row.printer_id, row.param_key)
                    for row in rows
                }
                for row in rows:
                    new_key = legacy_renames.get(row.param_key)
                    if not new_key or (allowed_keys is not None and new_key not in allowed_keys):
                        continue
                    identity = (getattr(row, entity_key), row.printer_id, new_key)
                    if identity in existing:
                        await db.delete(row)
                    else:
                        row.param_key = new_key
                        existing.add(identity)
            await db.commit()

            # --- Restore identity keys misfiled as printer params by older versions ---
            await self._restore_kept_keys_from_params(
                db,
                SpoolPrinterParam,
                SpoolPrinterParam.spool_id,
                Spool,
                KEEP_IN_CUSTOM_FIELDS,
                printer_ids,
            )
            await self._restore_kept_keys_from_params(
                db,
                FilamentPrinterParam,
                FilamentPrinterParam.filament_id,
                Filament,
                KEEP_IN_CUSTOM_FIELDS,
                printer_ids,
            )
            # --- Filaments ---
            filaments = await self._lock_filament_temperature_initialization(db)
            if any(f.extruder_temp_range_c or f.bed_temp_range_c for f in filaments):
                # Native defaults must not hide inherited calibration on unstarted printers.
                for printer_id in printer_ids:
                    await self._copy_params_to_new_printer(driver_key, printer_id, session=db)
            # Missing calibration rows can mean the user cleared them after initialization.
            result = await db.execute(
                select(
                    FilamentPrinterInitialization.filament_id,
                    FilamentPrinterInitialization.printer_id,
                ).where(FilamentPrinterInitialization.printer_id.in_(printer_ids)).with_for_update()
            )
            initialized_temperatures = set(result.all())
            filament_param_keys = {
                "bambu_nozzle_temp_min",
                "bambu_nozzle_temp_max",
                "bambu_bed_temp",
            }
            for filament in filaments:
                filament_param_keys.update(
                    self._extract_bambu_params(
                        self._bambu_migration_source_fields(filament, allowed_keys, RENAME_KEYS),
                        KEEP_IN_CUSTOM_FIELDS, RENAME_KEYS
                    )
                )
            existing_filament_params = {
                (row.filament_id, row.printer_id, row.param_key): row
                for row in await db.scalars(
                    select(FilamentPrinterParam).where(
                        FilamentPrinterParam.printer_id.in_(printer_ids),
                        FilamentPrinterParam.param_key.in_(filament_param_keys),
                    ).with_for_update().execution_options(populate_existing=True)
                )
            }
            migrated_filaments = 0

            for filament in filaments:
                bambu_params, preserve_invalid_nozzle_range = (
                    self._extract_bambu_migration(
                        self._bambu_migration_source_fields(filament, allowed_keys, RENAME_KEYS),
                        KEEP_IN_CUSTOM_FIELDS, RENAME_KEYS
                    )
                )
                if allowed_keys is not None:
                    bambu_params = {k: v for k, v in bambu_params.items() if k in allowed_keys}
                native_temperatures = self._native_bambu_temperature_params(filament, allowed_keys)
                if not bambu_params and not native_temperatures:
                    continue

                await self._upsert_bambu_params(
                    db,
                    FilamentPrinterParam,
                    existing_filament_params,
                    filament.id,
                    "filament_id",
                    printer_ids,
                    bambu_params,
                    fallback_params=native_temperatures,
                    fallback_printer_ids={
                        printer_id
                        for printer_id in printer_ids
                        if (filament.id, printer_id) not in initialized_temperatures
                    },
                )
                if native_temperatures:
                    for printer_id in printer_ids:
                        if (filament.id, printer_id) not in initialized_temperatures:
                            db.add(
                                FilamentPrinterInitialization(
                                    filament_id=filament.id, printer_id=printer_id
                                )
                            )
                            initialized_temperatures.add((filament.id, printer_id))
                if bambu_params:
                    self._clean_bambu_keys_from_cf(
                        filament,
                        KEEP_IN_CUSTOM_FIELDS,
                        preserve_nozzle_temperature=preserve_invalid_nozzle_range,
                        source_fields=self._bambu_migration_source_fields(
                            filament, allowed_keys, RENAME_KEYS, for_cleanup=True,
                        ),
                    )
                migrated_filaments += 1

            # --- Spools ---
            result = await db.execute(
                select(Spool).where(Spool.custom_fields.isnot(None))
            )
            spools = result.scalars().all()
            spool_param_keys = {
                key
                for spool in spools
                for key in self._extract_bambu_params(
                    self._bambu_migration_source_fields(spool, allowed_keys, RENAME_KEYS),
                    KEEP_IN_CUSTOM_FIELDS, RENAME_KEYS
                )
            }
            existing_spool_params = {
                (row.spool_id, row.printer_id, row.param_key): row
                for row in await db.scalars(
                    select(SpoolPrinterParam).where(
                        SpoolPrinterParam.printer_id.in_(printer_ids),
                        SpoolPrinterParam.param_key.in_(spool_param_keys),
                    )
                )
            }
            migrated_spools = 0

            for spool in spools:
                bambu_params, preserve_invalid_nozzle_range = (
                    self._extract_bambu_migration(
                        self._bambu_migration_source_fields(spool, allowed_keys, RENAME_KEYS),
                        KEEP_IN_CUSTOM_FIELDS, RENAME_KEYS
                    )
                )
                if allowed_keys is not None:
                    bambu_params = {k: v for k, v in bambu_params.items() if k in allowed_keys}
                if not bambu_params:
                    continue

                await self._upsert_bambu_params(
                    db,
                    SpoolPrinterParam,
                    existing_spool_params,
                    spool.id,
                    "spool_id",
                    printer_ids,
                    bambu_params,
                )
                self._clean_bambu_keys_from_cf(
                    spool,
                    KEEP_IN_CUSTOM_FIELDS,
                    preserve_nozzle_temperature=preserve_invalid_nozzle_range,
                    source_fields=self._bambu_migration_source_fields(
                        spool, allowed_keys, RENAME_KEYS, for_cleanup=True,
                    ),
                )
                migrated_spools += 1

            await db.commit()
            if migrated_filaments or migrated_spools:
                logger.info(
                    f"Migrated Spoolman fields to printer_params: "
                    f"{migrated_filaments} filaments, {migrated_spools} spools "
                    f"(for {len(printer_ids)} {driver_key} printers)"
                )

    @staticmethod
    async def _restore_kept_keys_from_params(
        db: AsyncSession,
        param_model: type[FilamentPrinterParam] | type[SpoolPrinterParam],
        entity_column: Any,
        entity_model: type[Filament] | type[Spool],
        keep_keys: set[str],
        printer_ids: list[int],
    ) -> None:
        """Move keep_keys back from printer_params into custom_fields.

        Existing custom_fields values win; the param rows are deleted either way."""
        result = await db.execute(
            select(param_model).where(
                param_model.param_key.in_(list(keep_keys)),
                param_model.printer_id.in_(printer_ids),
            )
        )
        rows = result.scalars().all()
        if not rows:
            return

        restored: dict[int, dict[str, str]] = {}
        for row in sorted(rows, key=lambda r: r.printer_id):
            entity_id = getattr(row, entity_column.key)
            if row.param_value:
                restored.setdefault(entity_id, {}).setdefault(
                    row.param_key, row.param_value
                )
            await db.delete(row)

        for entity_id, values in restored.items():
            entity = await db.get(entity_model, entity_id)
            if entity is None:
                continue
            cf = dict(entity.custom_fields or {})
            for key, value in values.items():
                if not cf.get(key):
                    cf[key] = value
            entity.custom_fields = cf
            flag_modified(entity, "custom_fields")

        await db.commit()
        logger.info(
            f"Restored {len(rows)} misfiled {param_model.__tablename__} rows "
            f"to custom_fields"
        )

    @staticmethod
    async def _upsert_bambu_params(
        db: AsyncSession,
        param_model: type[FilamentPrinterParam] | type[SpoolPrinterParam],
        existing_params: dict[tuple[int, int, str], Any],
        entity_id: int,
        entity_id_field: str,
        printer_ids: list[int],
        params: dict[str, str],
        *,
        fallback_params: dict[str, str] | None = None,
        fallback_printer_ids: set[int] | None = None,
    ) -> None:
        """Persist every desired entity/printer/parameter value before cleanup."""
        for printer_id in printer_ids:
            use_fallback = (
                fallback_printer_ids is None or printer_id in fallback_printer_ids
            )
            desired_params = params
            if use_fallback and fallback_params:
                calibrated_params = dict(params)
                for key in {*fallback_params, "bambu_nozzle_temp_min", "bambu_nozzle_temp_max"}:
                    existing = existing_params.get((entity_id, printer_id, key))
                    if existing is not None:
                        calibrated_params[key] = existing.param_value
                desired_params = {
                    **PluginManager._bambu_temperature_fallbacks(fallback_params, calibrated_params),
                    **params,
                }
            for param_key, param_value in desired_params.items():
                existing = existing_params.get((entity_id, printer_id, param_key))
                if existing is not None:
                    continue
                row = param_model(
                    **{
                        entity_id_field: entity_id,
                        "printer_id": printer_id,
                        "param_key": param_key,
                        "param_value": param_value,
                    }
                )
                db.add(row)
                existing_params[(entity_id, printer_id, param_key)] = row

        # Do not remove source values until every desired row has passed DB validation.
        await db.flush()

    @staticmethod
    async def _lock_filament_temperature_initialization(
        db: AsyncSession, filament_ids: list[int] | None = None,
    ) -> list[Filament]:
        # SQLite ignores FOR UPDATE; the no-op write serializes startup and explicit edits.
        filters = () if filament_ids is None else (Filament.id.in_(filament_ids),)
        await db.execute(update(Filament).where(*filters).values(
            id=Filament.id, updated_at=Filament.updated_at,
        ).execution_options(synchronize_session=False))
        return list(await db.scalars(select(Filament).where(*filters)
                                    .with_for_update().execution_options(populate_existing=True)))

    async def initialize_filament_temperatures(
        self, db: AsyncSession, filament_id: int, printer_id: int,
        pending_values: dict[str, str | None] | None = None,
    ) -> None:
        """Seed untouched native defaults in the caller's explicit-mutation transaction."""
        printer = await db.get(Printer, printer_id)
        if not printer or not printer.driver_key:
            return
        allowed_keys = self._bambu_parameter_keys(printer.driver_key)
        temperature_keys = {'bambu_nozzle_temp_min', 'bambu_nozzle_temp_max', 'bambu_bed_temp'}
        intended_keys = temperature_keys if pending_values is None else temperature_keys.intersection(pending_values)
        if allowed_keys is not None and not intended_keys.intersection(allowed_keys):
            return
        filaments = await self._lock_filament_temperature_initialization(db, [filament_id])
        initialized = await db.scalar(select(FilamentPrinterInitialization).where(
            FilamentPrinterInitialization.filament_id == filament_id,
            FilamentPrinterInitialization.printer_id == printer_id,
        ).with_for_update().execution_options(populate_existing=True))
        if not filaments or initialized is not None:
            return
        native = self._native_bambu_temperature_params(filaments[0], allowed_keys)
        existing = {
            (row.filament_id, row.printer_id, row.param_key): row
            for row in await db.scalars(select(FilamentPrinterParam).where(
                FilamentPrinterParam.filament_id == filament_id,
                FilamentPrinterParam.printer_id == printer_id,
            ).with_for_update().execution_options(populate_existing=True))
        }
        calibrated = {key[2]: row.param_value for key, row in existing.items()}
        native = self._bambu_temperature_fallbacks(native, {**calibrated, **(pending_values or {})})
        await self._upsert_bambu_params(
            db, FilamentPrinterParam, existing, filament_id, "filament_id", [printer_id], {},
            fallback_params=native,
        )
        db.add(FilamentPrinterInitialization(filament_id=filament_id, printer_id=printer_id))

    def _bambu_parameter_keys(self, driver_key: str, config: dict | None = None) -> set[str] | None:
        if config is None:
            config = (self._load_plugin_json(driver_key) or {}).get("printer_params", {})
        fields = config.get("fields")
        if not fields and driver_key == "bambulab":
            return None  # Keep legacy BambuLab manifests working without declarations.
        return {field["key"] for field in fields or [] if field["key"].startswith("bambu_")}

    @staticmethod
    def _bambu_migration_source_fields(
        entity: Filament | Spool, allowed_keys: set[str] | None, rename_keys: dict[str, str],
        *, for_cleanup: bool = False,
    ) -> dict:
        """Retained promotion snapshots and undeclared extras are not calibration."""
        aliases = getattr(entity, "label_field_aliases", None) or {}
        definitions = entity.custom_field_definitions or {}
        temperature_keys = {
            "nozzle_temperature": {"bambu_nozzle_temp_min", "bambu_nozzle_temp_max"},
            "settings_extruder_temp": {"bambu_nozzle_temp_min", "bambu_nozzle_temp_max"},
            "settings_bed_temp": {"bambu_bed_temp"},
        }

        def eligible(key, value, prefix=""):
            targets = temperature_keys.get(key, {rename_keys.get(key, key)})
            return not owns_retained_source(
                aliases.get(prefix + key), value, definitions.get(prefix + key)
            ) and (
                allowed_keys is None
                or (targets <= allowed_keys if for_cleanup else bool(targets & allowed_keys))
            )

        cf = entity.custom_fields or {}
        source = {k: v for k, v in cf.items() if eligible(k, v)}
        extra = cf.get("spoolman_extra")
        if isinstance(extra, dict):
            source["spoolman_extra"] = {
                k: v for k, v in extra.items() if eligible(k, v, "spoolman_extra.")
            }
        return source

    @staticmethod
    def _bambu_temperature_fallbacks(
        native_params: dict[str, str], calibrated_params: dict[str, str | None],
        fallback_params: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        """Keep native endpoints only when compatible with the surviving opposite bound."""
        opposites = {
            "bambu_nozzle_temp_min": "bambu_nozzle_temp_max",
            "bambu_nozzle_temp_max": "bambu_nozzle_temp_min",
        }
        candidates = {key: value for key, value in native_params.items() if key not in calibrated_params}
        effective_params = {
            **(fallback_params or {}),
            **candidates,
            **{key: value for key, value in calibrated_params.items() if value not in (None, "")},
        }
        fallback = {}
        for key, value in candidates.items():
            try:
                opposite = float(effective_params.get(opposites.get(key)))
            except (TypeError, ValueError, OverflowError):
                pass
            else:
                if math.isfinite(opposite) and (
                    (key.endswith("_min") and float(value) > opposite)
                    or (key.endswith("_max") and float(value) < opposite)
                ):
                    continue
            fallback[key] = value
        return fallback

    @staticmethod
    def _native_bambu_temperature_params(
        filament: Filament, allowed_keys: set[str] | None = None
    ) -> dict[str, str]:
        """Use native temperatures only below legacy fields and printer overrides."""
        params = {}
        for raw_range, min_key, max_key in (
            (
                filament.extruder_temp_range_c,
                "bambu_nozzle_temp_min",
                "bambu_nozzle_temp_max",
            ),
            (filament.bed_temp_range_c, "bambu_bed_temp", None),
        ):
            if not isinstance(raw_range, dict):
                continue
            try:
                temperature_range = convert_spoolman_value(raw_range, "float_range")
            except SpoolmanFieldError:
                continue
            minimum, maximum = temperature_range["min"], temperature_range["max"]
            # Bambu has one bed target; prefer the lower available endpoint.
            if max_key is None and minimum is None:
                minimum = maximum
            if minimum is not None:
                params[min_key] = str(minimum).removesuffix(".0")
            if max_key is not None and maximum is not None:
                params[max_key] = str(maximum).removesuffix(".0")
        return {
            key: value for key, value in params.items()
            if allowed_keys is None or key in allowed_keys
        }

    @staticmethod
    def _extract_bambu_params(
        custom_fields: dict[str, Any] | None,
        keep_keys: set[str],
        rename_keys: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Extract bambu_* calibration params from custom_fields.

        Keys in rename_keys are mapped to new names (e.g. bambu_idx -> bambu_tray_idx)."""
        params, _ = PluginManager._extract_bambu_migration(
            custom_fields, keep_keys, rename_keys
        )
        return params

    @staticmethod
    def _extract_bambu_migration(
        custom_fields: dict[str, Any] | None,
        keep_keys: set[str],
        rename_keys: dict[str, str] | None = None,
    ) -> tuple[dict[str, str], bool]:
        """Extract params and report whether an invalid native range must be kept."""
        cf = custom_fields or {}
        spoolman_extra = cf.get("spoolman_extra", {})
        if not isinstance(spoolman_extra, dict):
            spoolman_extra = {}

        rename_keys = rename_keys or {}
        params: dict[str, str] = {}
        # From spoolman_extra (lower priority)
        for k, v in spoolman_extra.items():
            if k.startswith("bambu_") and k not in keep_keys and v is not None and v != "":
                mapped_key = str(rename_keys.get(k, k))
                params[mapped_key] = str(v)
        # From top-level (higher priority, overwrites spoolman_extra)
        for k, v in cf.items():
            if (
                k.startswith("bambu_")
                and k not in keep_keys
                and k != "spoolman_extra"
                and v is not None and v != ""
            ):
                mapped_key = str(rename_keys.get(k, k))
                params[mapped_key] = str(v)

        # Migrate settings_bed_temp -> bambu_bed_temp (low priority, bambu_* wins)
        if "bambu_bed_temp" not in params:
            bed_temp = cf.get("settings_bed_temp")
            if bed_temp is not None and bed_temp != "":
                params["bambu_bed_temp"] = str(bed_temp)

        # Migrate nozzle temperatures (priority: bambu_* > spoolman_extra.nozzle_temperature > settings_extruder_temp > old bambu_nozzle_temp)
        nozzle_range = cf.get(
            "nozzle_temperature", spoolman_extra.get("nozzle_temperature")
        )
        preserve_invalid_nozzle_range = False
        if isinstance(nozzle_range, dict):
            try:
                validated_range = convert_spoolman_value(nozzle_range, "float_range")
            except SpoolmanFieldError:
                nozzle_min = nozzle_max = None
                preserve_invalid_nozzle_range = True
            else:
                nozzle_min = validated_range["min"]
                nozzle_max = validated_range["max"]
        elif isinstance(nozzle_range, (list, tuple)) and len(nozzle_range) >= 2:
            nozzle_min, nozzle_max = nozzle_range[0], nozzle_range[1]
        elif isinstance(nozzle_range, (list, tuple)) and len(nozzle_range) == 1:
            nozzle_min = nozzle_max = nozzle_range[0]
        else:
            nozzle_min = nozzle_max = None

        if "bambu_nozzle_temp_min" not in params:
            if nozzle_min is not None:
                params["bambu_nozzle_temp_min"] = str(nozzle_min)
            elif cf.get("settings_extruder_temp") is not None and cf["settings_extruder_temp"] != "":
                params["bambu_nozzle_temp_min"] = str(cf["settings_extruder_temp"])
            else:
                # Fallback: old bambu_nozzle_temp value
                old_nozzle = params.pop("bambu_nozzle_temp", None)
                if old_nozzle:
                    params["bambu_nozzle_temp_min"] = old_nozzle
        else:
            params.pop("bambu_nozzle_temp", None)

        if "bambu_nozzle_temp_max" not in params:
            if nozzle_max is not None:
                params["bambu_nozzle_temp_max"] = str(nozzle_max)
            elif cf.get("settings_extruder_temp") is not None and cf["settings_extruder_temp"] != "":
                params["bambu_nozzle_temp_max"] = str(cf["settings_extruder_temp"])

        return params, preserve_invalid_nozzle_range

    @staticmethod
    def _clean_bambu_keys_from_cf(
        entity: Filament | Spool,
        keep_keys: set[str],
        *,
        preserve_nozzle_temperature: bool = False,
        source_fields: dict | None = None,
    ) -> None:
        """Remove migrated bambu_* keys from entity custom_fields."""
        cf = entity.custom_fields or {}
        source_fields = cf if source_fields is None else source_fields

        # Remove top-level bambu_* keys (except keep_keys)
        # Keys to remove after migration (bambu_* except keep_keys + settings_* temps)
        SETTINGS_MIGRATE_KEYS = {
            "nozzle_temperature",
            "settings_bed_temp",
            "settings_extruder_temp",
        }
        new_cf = {
            k: v
            for k, v in cf.items()
            if not (
                k in source_fields
                and (
                    (k.startswith("bambu_") and k not in keep_keys)
                    or (
                        k in SETTINGS_MIGRATE_KEYS
                        and not (preserve_nozzle_temperature and k == "nozzle_temperature")
                    )
                )
            )
        }

        # Clean bambu_* and nozzle_temperature from spoolman_extra
        spoolman_extra = new_cf.get("spoolman_extra")
        if isinstance(spoolman_extra, dict):
            SPOOLMAN_MIGRATE_KEYS = {"nozzle_temperature"}
            cleaned = {
                k: v
                for k, v in spoolman_extra.items()
                if k not in source_fields.get("spoolman_extra", {})
                or (
                    not (k.startswith("bambu_") and k not in keep_keys)
                    and (k not in SPOOLMAN_MIGRATE_KEYS or preserve_nozzle_temperature)
                )
            }
            if cleaned:
                new_cf["spoolman_extra"] = cleaned
            else:
                new_cf.pop("spoolman_extra", None)

        entity.custom_fields = new_cf if new_cf else None
        flag_modified(entity, "custom_fields")

    async def _copy_params_to_new_printer(
        self,
        driver_key: str,
        printer_id: int,
        *,
        session: AsyncSession | None = None,
    ) -> None:
        """Copy printer_params from an existing printer of the same driver to a new one.

        Called on every printer start.  If this printer has no printer_params
        but another printer with the same driver_key does, copies all params.
        Also searches soft-deleted printers as fallback source (for 'data kept' scenario).
        Idempotent — skips if printer already has params.
        """
        owns_session = session is None
        async with (async_session_maker() if owns_session else nullcontext(session)) as db:
            if owns_session:
                await self._lock_filament_temperature_initialization(db)
            # Check if this printer already has any params
            existing = await db.execute(
                select(FilamentPrinterParam.id)
                .where(
                    FilamentPrinterParam.printer_id == printer_id,
                )
                .limit(1).with_for_update()
            )
            has_filament_params = existing.scalar_one_or_none() is not None

            existing = await db.execute(
                select(SpoolPrinterParam.id)
                .where(
                    SpoolPrinterParam.printer_id == printer_id,
                )
                .limit(1).with_for_update()
            )
            has_spool_params = existing.scalar_one_or_none() is not None

            if has_filament_params and has_spool_params:
                return  # Already has params

            # Find source printer: first try active printers, then soft-deleted
            source_id: int | None = None
            for include_deleted in (False, True):
                query = select(Printer.id).where(
                    Printer.driver_key == driver_key,
                    Printer.id != printer_id,
                )
                if not include_deleted:
                    query = query.where(Printer.deleted_at.is_(None))
                result = await db.execute(query.with_for_update())
                candidate_ids = [row[0] for row in result.all()]

                for cid in candidate_ids:
                    check = await db.execute(
                        select(FilamentPrinterParam.id)
                        .where(
                            FilamentPrinterParam.printer_id == cid,
                        )
                        .limit(1).with_for_update()
                    )
                    if check.scalar_one_or_none() is not None:
                        source_id = cid
                        break
                if source_id is not None:
                    break

            if source_id is None:
                return  # No source printer with params found

            copied_filament = 0
            copied_spool = 0

            # Copy filament params, excluding pairs already initialized and then cleared.
            if not has_filament_params:
                initialized = select(FilamentPrinterInitialization.filament_id).where(
                    FilamentPrinterInitialization.printer_id == printer_id,
                ).with_for_update()
                result = await db.execute(
                    select(FilamentPrinterParam).where(
                        FilamentPrinterParam.printer_id == source_id,
                        FilamentPrinterParam.filament_id.notin_(initialized),
                    ).with_for_update().execution_options(populate_existing=True)
                )
                for param in result.scalars().all():
                    db.add(
                        FilamentPrinterParam(
                            filament_id=param.filament_id,
                            printer_id=printer_id,
                            param_key=param.param_key,
                            param_value=param.param_value,
                        )
                    )
                    copied_filament += 1

            # Copy spool params
            if not has_spool_params:
                result = await db.execute(
                    select(SpoolPrinterParam).where(
                        SpoolPrinterParam.printer_id == source_id,
                    ).with_for_update().execution_options(populate_existing=True)
                )
                for param in result.scalars().all():
                    db.add(
                        SpoolPrinterParam(
                            spool_id=param.spool_id,
                            printer_id=printer_id,
                            param_key=param.param_key,
                            param_value=param.param_value,
                        )
                    )
                    copied_spool += 1

            if copied_filament or copied_spool:
                if owns_session:
                    await db.commit()
                logger.info(
                    f"Copied printer_params from printer {source_id} to {printer_id}: "
                    f"{copied_filament} filament params, {copied_spool} spool params"
                )

    # -- Filament Data Enrichment (Fallback Logic) ----------------------------

    async def enrich_filament_data(
        self,
        spool_id: int,
        printer_id: int,
        filament_data: dict[str, Any],
    ) -> dict[str, Any]:
        """Enrich filament_data dict with printer-specific params.

        Fallback order:
        1. Spool-level printer_params for this printer
        2. Filament-level printer_params for this printer
        3. Declared native temperatures for pairs not initialized or cleared
        4. Values already in filament_data
        """
        async with async_session_maker() as db:
            # 1. Get spool to find filament_id
            spool = await db.get(Spool, spool_id)
            if not spool:
                return filament_data

            filament_id = spool.filament_id
            printer = await db.get(Printer, printer_id)
            initialized = await db.get(FilamentPrinterInitialization, (filament_id, printer_id))
            native_params = {}
            if initialized is None:
                filament = await db.get(Filament, filament_id)
                if printer and filament:
                    allowed_keys = self._bambu_parameter_keys(printer.driver_key)
                    native_params = self._native_bambu_temperature_params(filament, allowed_keys)

            # 2. Load filament-level params for this printer
            result = await db.execute(
                select(FilamentPrinterParam).where(
                    FilamentPrinterParam.filament_id == filament_id,
                    FilamentPrinterParam.printer_id == printer_id,
                )
            )
            filament_params = {
                p.param_key: p.param_value for p in result.scalars().all()
            }

            # 3. Load spool-level params for this printer (overrides filament-level)
            result = await db.execute(
                select(SpoolPrinterParam).where(
                    SpoolPrinterParam.spool_id == spool_id,
                    SpoolPrinterParam.printer_id == printer_id,
                )
            )
            spool_params = {p.param_key: p.param_value for p in result.scalars().all()}

        # 4. Merge: spool_params override filament_params
        calibrated_params = {**filament_params, **spool_params}
        caller_params = {
            key: filament_data.get(key) if filament_data.get(key) not in (None, "")
            else filament_data.get(key.removeprefix("bambu_"))
            for key in ("bambu_nozzle_temp_min", "bambu_nozzle_temp_max")
        }
        merged_params = {
            **self._bambu_temperature_fallbacks(native_params, calibrated_params, caller_params),
            **calibrated_params,
        }

        # 5. Only set non-empty values into filament_data
        enriched = {**filament_data}
        for key, value in merged_params.items():
            if value is not None and value != "":
                enriched[key] = value

        # BambuLab consumes wire keys; other drivers consume the original params.
        if printer and printer.driver_key == "bambulab":
            material = merged_params.get("bambu_tray_idx") or merged_params.get("bambu_idx")
            if material:
                # Older dropdowns stored "code — name"; newer ones store the catalog name.
                candidate = material.partition(" — ")[0].strip()
                labels = self._option_labels("bambulab", "bambu_filaments.json")
                code = next((idx for idx, label in labels.items() if label == candidate), candidate)
                if len(code.split()) == 1:
                    enriched["tray_info_idx"] = code
                elif enriched.get("tray_info_idx") == material:
                    # Manual assignment can also supply the unresolved label as its default.
                    enriched["tray_info_idx"] = "GFL99"
            if setting_id := merged_params.get("bambu_setting_id"):
                enriched["setting_id"] = setting_id

            temperatures = {}
            for key in ("nozzle_temp_min", "nozzle_temp_max"):
                try:
                    value = float(merged_params.get(f"bambu_{key}"))
                    if math.isfinite(value) and value >= 0:
                        temperatures[key] = round(value)
                except (TypeError, ValueError, OverflowError):
                    continue
            try:
                minimum = float(temperatures.get("nozzle_temp_min", enriched.get("nozzle_temp_min", 190)))
                maximum = float(temperatures.get("nozzle_temp_max", enriched.get("nozzle_temp_max", 230)))
                if minimum <= maximum:
                    enriched.update(temperatures)
            except (TypeError, ValueError, OverflowError):
                pass

        # 6. Inject the FilaMan spool and filament IDs so plugin drivers can
        # resolve spool- AND filament-level config (e.g. per-model slicer
        # profiles stored in Filament.custom_fields) at assign time.
        enriched["id"] = spool_id
        enriched["filament_id"] = filament_id

        return enriched


plugin_manager = PluginManager()
