import inspect
import logging
from datetime import datetime, timezone
from functools import partial
from ipaddress import ip_address
from threading import Lock

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.api.deps import (
    DBSession,
    PrincipalDep,
    RequirePermission,
    ensure_any_permission,
)
from app.utils.colors import visible_rgb_hex_or_legacy

logger = logging.getLogger(__name__)


def _device_url(address: str, path: str) -> httpx.URL:
    try:
        parsed = ip_address(address)
    except ValueError:
        parsed = None
    if (
        parsed is None
        or parsed.is_unspecified
        or parsed.is_loopback
        or parsed.is_link_local
        or parsed.is_multicast
        or parsed.is_reserved
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "unsafe_device_address",
                "message": "Device address is not allowed for outbound requests",
            },
        )
    return httpx.URL(scheme="http", host=str(parsed), path=path)


def _is_primary_worker() -> bool:
    """Resolve primary worker state lazily to avoid import cycles."""
    try:
        from app import main as app_main
        return bool(getattr(app_main, "_is_primary", False))
    except Exception:
        return False


from app.api.v1.schemas_device import HeartbeatRequest, OtaReportRequest, LocateRequest, LocateResponse, WeighRequest, WeighResponse, SpoolFullRequest, SpoolFullResponse, WriteTagRequest, WriteTagResponse, RfidResultRequest, RfidResultResponse, WriteStatusResponse, TagDataRequest, TagScanStatusResponse
from app.core.event_bus import event_bus
from app.core.security import Principal, generate_token_secret, hash_token
from app.models import AppSettings, Device, DeviceFirmware, Location, Spool
from app.models.filament import Color, FilamentColor, Manufacturer
from app.services import firmware_service
from app.services.spool_service import SpoolFullRuleError, SpoolService

_MATERIAL_TEMP_DEFAULTS: dict[str, tuple[int, int]] = {
    "PLA": (180, 230),
    "PETG": (220, 250),
    "ABS": (230, 270),
    "ASA": (240, 270),
    "TPU": (220, 250),
    "TPE": (220, 250),
    "NYLON": (240, 280),
    "PA": (240, 280),
    "PC": (260, 300),
    "HIPS": (220, 250),
    "PVA": (170, 200),
    "PLA+": (180, 230),
}
_DEFAULT_TEMP = (190, 230)

# Drivers whose health() reports auto_assign_confirm; "off" skips the printer.
_CONFIRMABLE_AUTO_ASSIGN_DRIVERS = frozenset({"moonraker_filaman", "snapmaker_u1"})


def _rfid_temperature(value: str | None, default: int) -> int:
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        try:
            return round(float(value))
        except (ValueError, OverflowError):
            return default


async def _build_extended_data(db: DBSession, spool: Spool, protocol: str) -> dict:
    """Baut das Extended-Data-Dict für RFID-Tags aus den Spulen-/Filamentdaten."""
    filament = spool.filament
    material_type = filament.material_type if filament else "PLA"

    # Farbe (erste Farbe des Filaments)
    color_hex = "FFFFFF"
    if filament:
        fc_result = await db.execute(
            select(Color.hex_code)
            .join(FilamentColor, FilamentColor.color_id == Color.id)
            .where(FilamentColor.filament_id == filament.id)
            .order_by(FilamentColor.position)
            .limit(1)
        )
        raw_hex = fc_result.scalar_one_or_none()
        if raw_hex:
            color_hex = visible_rgb_hex_or_legacy(raw_hex).replace("#", "")

    # Hersteller
    brand = "Generic"
    if filament and filament.manufacturer_id:
        mfr_result = await db.execute(
            select(Manufacturer.name).where(Manufacturer.id == filament.manufacturer_id)
        )
        mfr_name = mfr_result.scalar_one_or_none()
        if mfr_name:
            brand = mfr_name

    # Temperaturen: aus SpoolPrinterParam / FilamentPrinterParam (bambu_nozzle_temp_min/max)
    min_temp, max_temp = _MATERIAL_TEMP_DEFAULTS.get(material_type.upper(), _DEFAULT_TEMP)
    if filament:
        from app.models.printer_params import FilamentPrinterParam
        from app.plugins.manager import PluginManager

        param_result = await db.execute(
            select(FilamentPrinterParam.param_key, FilamentPrinterParam.param_value)
            .where(
                FilamentPrinterParam.filament_id == filament.id,
                FilamentPrinterParam.param_key.in_(["bambu_nozzle_temp_min", "bambu_nozzle_temp_max"]),
            )
        )
        params = {row.param_key: row.param_value for row in param_result.all()}
        native_params = PluginManager._bambu_temperature_fallbacks(
            PluginManager._native_bambu_temperature_params(filament), params,
            {"bambu_nozzle_temp_min": min_temp, "bambu_nozzle_temp_max": max_temp},
        )
        min_temp = _rfid_temperature(native_params.get("bambu_nozzle_temp_min"), min_temp)
        max_temp = _rfid_temperature(native_params.get("bambu_nozzle_temp_max"), max_temp)
        min_temp = _rfid_temperature(params.get("bambu_nozzle_temp_min"), min_temp)
        max_temp = _rfid_temperature(params.get("bambu_nozzle_temp_max"), max_temp)

    data = {
        "protocol": protocol,
        "version": "1.0",
        "type": material_type,
        "color_hex": color_hex,
        "brand": brand,
        "min_temp": str(min_temp),
        "max_temp": str(max_temp),
    }
    if protocol == "anycubic":
        data.update(_anycubic_extra_data(spool, filament))
    return data


def _anycubic_extra_data(spool: Spool, filament) -> dict:
    """Zusatzfelder, die die Waage fuer ein Anycubic-Tag braucht (nur wenn bekannt)."""
    extra: dict = {"diameter": float(filament.diameter_mm) if filament and filament.diameter_mm else 1.75}

    # Netto-Fuellgewicht: Filament-Nennwert, sonst Spule (Brutto - Leerspule)
    weight = filament.raw_material_weight_g if filament else None
    if not weight and spool.initial_total_weight_g and spool.empty_spool_weight_g:
        weight = spool.initial_total_weight_g - spool.empty_spool_weight_g
    if weight and weight > 0:
        extra["weight"] = round(weight)

    bed = filament.bed_temp_range_c if filament else None
    if isinstance(bed, dict):
        bed_min, bed_max = bed.get("min"), bed.get("max")
        bed_min = bed_max if bed_min is None else bed_min
        bed_max = bed_min if bed_max is None else bed_max
        if bed_min is not None and bed_max is not None:
            try:
                extra["bed_min_temp"] = round(float(bed_min))
                extra["bed_max_temp"] = round(float(bed_max))
            except (TypeError, ValueError, OverflowError):
                pass
    return extra

router = APIRouter(prefix="/devices", tags=["devices"])


async def get_current_device(
    db: DBSession,
    principal: PrincipalDep,
) -> Device:
    if principal.auth_type != "device" or principal.device_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "unauthenticated", "message": "Device authentication required"},
        )

    result = await db.execute(select(Device).where(Device.id == principal.device_id))
    device = result.scalar_one_or_none()

    if not device or not device.is_active or device.deleted_at:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "unauthenticated", "message": "Device not found or inactive"},
        )

    return device


@router.post("/register", response_model=dict)
async def register_device(
    db: DBSession,
    x_device_code: str = Header(..., alias="X-Device-Code"),
):
    # Find device by code
    result = await db.execute(select(Device).where(Device.device_code == x_device_code))
    device = result.scalar_one_or_none()
    
    if not device:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Invalid device code"},
        )
        
    if device.token_hash: # If token already exists, maybe it's already registered?
        # Allow re-registration? Or reject?
        # Let's allow re-registration but generate new token (rotate)
        pass
        
    # Generate Token
    secret = generate_token_secret()
    device.token_hash = hash_token(secret)
    device.device_code = None # Invalidate the code (one-time use)
    device.is_active = True  # Activate device after registration
    await db.commit()
    
    token = f"dev.{device.id}.{secret}"
    return {"token": token}


@router.post("/heartbeat", response_model=dict)
async def device_heartbeat(
    data: HeartbeatRequest,
    db: DBSession,
    device: Device = Depends(get_current_device),
):
    device.ip_address = str(data.ip_address)
    device.last_seen_at = datetime.now(timezone.utc)
    if data.firmware_version:
        device.firmware_version = data.firmware_version
        # The "ok" report right before the device reboots can get lost. Running the
        # target version is proof enough that the update went through.
        if (
            device.last_ota_result == "started"
            and device.last_ota_to
            and data.firmware_version == device.last_ota_to
        ):
            device.last_ota_result = "ok"
            device.last_ota_error = None
            device.last_ota_at = datetime.now(timezone.utc)
    if data.firmware_project:
        device.firmware_project = data.firmware_project
    await db.commit()

    result: dict = {"status": "ok"}
    if data.firmware_project and data.firmware_version:
        entry = await _current_firmware(db, data.firmware_project)
        if (
            entry is not None
            and entry.version != data.firmware_version
            # This version already failed on the device and was rolled back.
            and not (device.last_ota_result == "rolled_back" and device.last_ota_to == entry.version)
        ):
            result["firmware_update"] = entry.version
    return result


async def _current_firmware(db, project: str) -> DeviceFirmware | None:
    return (
        await db.execute(
            select(DeviceFirmware).where(
                DeviceFirmware.project == project, DeviceFirmware.is_current.is_(True)
            )
        )
    ).scalar_one_or_none()


@router.get("/firmware/latest", response_model=dict)
async def get_latest_firmware(
    db: DBSession,
    project: str,
    device: Device = Depends(get_current_device),
):
    entry = await _current_firmware(db, project)
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "No firmware for this project"},
        )
    return {
        "project": entry.project,
        "version": entry.version,
        "size": entry.size,
        "sha256": entry.sha256,
        "url": f"/api/v1/devices/firmware/{entry.sha256}.bin",
    }


@router.get("/firmware/{sha256}.bin")
async def download_firmware(
    sha256: str,
    db: DBSession,
    device: Device = Depends(get_current_device),
):
    not_found = HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={"code": "not_found", "message": "Firmware not found"},
    )
    if not firmware_service.SHA256_RE.match(sha256):
        raise not_found
    entry = (
        await db.execute(select(DeviceFirmware).where(DeviceFirmware.sha256 == sha256))
    ).scalar_one_or_none()
    path = firmware_service.firmware_path(sha256)
    if entry is None or not path.is_file():
        raise not_found
    # "identity" keeps GZipMiddleware from compressing the image, so the ESP
    # gets an exact Content-Length for progress and size checks.
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=f"{sha256}.bin",
        headers={"Content-Encoding": "identity"},
    )


@router.post("/ota-report", response_model=dict)
async def device_ota_report(
    data: OtaReportRequest,
    db: DBSession,
    device: Device = Depends(get_current_device),
):
    device.last_ota_result = data.result
    device.last_ota_error = data.error[:255] if data.error else None
    device.last_ota_from = data.from_version
    device.last_ota_to = data.to_version
    device.last_ota_at = datetime.now(timezone.utc)
    await db.commit()
    return {"status": "ok"}


@router.get("/active", response_model=list[dict])
async def list_active_devices(
    db: DBSession,
    principal=RequirePermission("spools:read"),
):
    # Find active devices (last seen < 3 min)
    now = datetime.now(timezone.utc)
    # We filter in Python because of the 3 min logic, or we can do it in SQL
    # select * from devices where last_seen_at > now - 3min
    from datetime import timedelta
    threshold = now - timedelta(minutes=3)
    
    result = await db.execute(
        select(Device).where(
            Device.last_seen_at >= threshold,
            Device.deleted_at.is_(None),
            Device.is_active.is_(True)
        )
    )
    devices = result.scalars().all()
    
    return [
        {
            "id": d.id,
            "name": d.name,
            "ip_address": d.ip_address,
        }
        for d in devices
    ]


@router.post("/{device_id}/write-tag", response_model=WriteTagResponse)
async def write_rfid_tag(
    device_id: int,
    data: WriteTagRequest,
    db: DBSession,
    principal: PrincipalDep,
):
    if data.spool_id:
        await ensure_any_permission(db, principal, "spools:update")
    elif data.location_id:
        await ensure_any_permission(db, principal, "locations:update")
        location = await db.get(Location, data.location_id)
        if location is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "not_found", "message": "Location not found"},
            )
        if location.is_driver_managed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "driver_managed_location",
                    "message": (
                        f"Location {location.name!r} is an AMS slot managed by a "
                        "printer driver and cannot take a location tag."
                    ),
                },
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "bad_request",
                "message": "Either spool_id or location_id must be provided",
            },
        )

    # Find Device
    result = await db.execute(select(Device).where(Device.id == device_id))
    device = result.scalar_one_or_none()
    
    if not device or not device.is_active or device.deleted_at or not device.ip_address:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Device not found, inactive or has no IP address"},
        )

    # Prepare request to device
    device_url = _device_url(device.ip_address, "/api/v1/rfid/write")
    payload = {}
    if data.spool_id:
        payload["spool_id"] = data.spool_id
    else:
        payload["location_id"] = data.location_id

    # Extended Data: nur wenn Spool und Setting aktiv
    if data.spool_id:
        settings_result = await db.execute(select(AppSettings).where(AppSettings.id == 1))
        app_settings = settings_result.scalar_one_or_none()
        if app_settings and app_settings.rfid_extended_data_enabled:
            spool_result = await db.execute(
                select(Spool)
                .options(selectinload(Spool.filament))
                .where(Spool.id == data.spool_id)
            )
            spool_obj = spool_result.scalar_one_or_none()
            if spool_obj:
                payload.update(await _build_extended_data(
                    db, spool_obj, app_settings.rfid_protocol
                ))

    # Log the attempt
    logger.info(f"Triggering RFID write on device {device_id} at {device_url}")
    logger.debug(f"Payload: {payload}")

    # Initialize status in custom_fields
    if device.custom_fields is None:
        device.custom_fields = {}
    
    # We use a copy to ensure SQLAlchemy detects the change in the dict
    new_custom_fields = dict(device.custom_fields)
    new_custom_fields["last_write_result"] = {
        "status": "pending",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        # Consumed by /rfid-result: which slot the chip replaces when both are full.
        "spool_id": data.spool_id,
        "replace_slot": data.replace_slot,
    }
    device.custom_fields = new_custom_fields
    await db.commit()

    # Fire & Forget: Send request to device but don't wait for RFID result
    # The device will send the result back via /rfid-result endpoint
    try:
        headers = {
            "User-Agent": "FilaMan-Backend/1.0",
            "Accept": "application/json",
        }
        
        async with httpx.AsyncClient(
            timeout=5.0,  # Short timeout just to trigger the device
            http2=False,
            headers=headers,
            follow_redirects=False,
        ) as client:
            # Fire and forget - we don't wait for the RFID result
            await client.post(device_url, json=payload)
            
    except Exception as e:
        # Log but don't fail - the device might still process the request
        logger.warning(f"Could not reach device {device_id} for trigger: {e}")

    # Return immediately - device will send result via /rfid-result
    return WriteTagResponse(
        success=True, 
        message="Schreibvorgang wurde gestartet. Bitte Tag bereit halten..."
    )


@router.get("/{device_id}/write-status", response_model=WriteStatusResponse)
async def get_write_status(
    device_id: int,
    db: DBSession,
    principal=RequirePermission("spools:read"),
):
    """
    Fragt den Status des letzten Schreibvorgangs für ein Gerät ab.
    """
    result = await db.execute(select(Device).where(Device.id == device_id))
    device = result.scalar_one_or_none()
    
    if not device:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Device not found"},
        )
        
    last_result = (device.custom_fields or {}).get("last_write_result")
    if not last_result:
        return WriteStatusResponse(status="none")
        
    return WriteStatusResponse(**last_result)


@router.post("/rfid-result", response_model=RfidResultResponse)
async def device_rfid_result(
    data: RfidResultRequest,
    db: DBSession,
    device: Device = Depends(get_current_device),
):
    """
    Device ruft diesen Endpoint auf, nachdem der RFID-Schreibvorgang abgeschlossen ist.
    """
    logger.info(f"Received RFID result from device {device.id}: success={data.success}, tag_uuid={data.tag_uuid}")
    
    # Initialize status update
    write_result = {
        "status": "success" if data.success else "error",
        "tag_uuid": data.tag_uuid,
        "error_message": data.error_message,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "removed_from": None
    }
    
    if not data.success:
        logger.warning(f"RFID write failed on device {device.id}: {data.error_message}")
        if device.custom_fields is None: device.custom_fields = {}
        new_cf = dict(device.custom_fields)
        new_cf["last_write_result"] = write_result
        device.custom_fields = new_cf
        await db.commit()
        return RfidResultResponse(status="ok", message="Failure noted")
    
    if not data.tag_uuid:
        logger.warning(f"RFID result missing tag_uuid from device {device.id}")
        write_result["status"] = "error"
        write_result["error_message"] = "No tag_uuid provided"
        if device.custom_fields is None: device.custom_fields = {}
        new_cf = dict(device.custom_fields)
        new_cf["last_write_result"] = write_result
        device.custom_fields = new_cf
        await db.commit()
        return RfidResultResponse(status="error", message="No tag_uuid provided")

    # A spool has two RFID slots. Writing a tag ADDS the chip to the first free
    # slot (a Bambu spool carries one chip per side); the service steals the UID
    # from any other spool/location first so the unique indexes never trip.
    # If both slots are taken the secondary is replaced: the chip has already
    # been written physically, so refusing here would desync DB and chip.
    service = SpoolService(db)
    removed_info: list[str] = []

    # Slot chosen in the write-tag request (UI "replace tag 1/2"), if any.
    pending = (device.custom_fields or {}).get("last_write_result") or {}
    replace_slot = None
    if (
        pending.get("status") == "pending"
        and data.spool_id
        and pending.get("spool_id") == data.spool_id
    ):
        replace_slot = pending.get("replace_slot")

    target_spool = None
    target_location = None
    # Only a spool explicitly targeted by spool_id keeps the chip when the same
    # write also (re)assigns a location; a spool merely *found* by the UID is a
    # previous owner and must lose it.
    assigned_spool_id: int | None = None

    if data.spool_id:
        spool_res = await db.execute(select(Spool).where(Spool.id == data.spool_id))
        target_spool = spool_res.scalar_one_or_none()
        if target_spool:
            assigned_spool_id = target_spool.id
            change = await service.add_rfid_uid(
                target_spool,
                data.tag_uuid,
                replace_secondary=True,
                replace_slot=replace_slot,
            )
            removed_info.extend(change.removed_from)
            if change.replaced_uid:
                removed_info.append(
                    f"Spule #{target_spool.id} ({change.replaced_slot}. Tag "
                    f"{change.replaced_uid} ersetzt)"
                )
            if change.already_assigned:
                logger.info(f"Spool {data.spool_id} already has RFID UID {data.tag_uuid}")
            else:
                logger.info(
                    f"Added RFID UID {data.tag_uuid} to spool {data.spool_id} "
                    f"(slots now {target_spool.rfid_uid!r}, {target_spool.rfid_uid_2!r})"
                )
        else:
            write_result["status"] = "error"
            write_result["error_message"] = "Target spool not found"
    elif data.tag_uuid:
        # No spool_id provided, try to find spool by tag_uuid (either slot)
        target_spool = await service.find_spool_by_rfid(data.tag_uuid)
        if target_spool:
            logger.info(f"Found spool {target_spool.id} by tag_uuid {data.tag_uuid}")
        else:
            # Spool not found by tag_uuid - this is expected for new spools without tags
            logger.info(f"No spool found with tag_uuid {data.tag_uuid}")

    # Handle location
    if data.location_id:
        loc_res = await db.execute(select(Location).where(Location.id == data.location_id))
        target_location = loc_res.scalar_one_or_none()
        if target_location and target_location.is_driver_managed:
            # The identifier is the driver's AMS address. Replacing it with a
            # chip UID is what makes the printer driver lose the slot.
            write_result["status"] = "error"
            write_result["error_message"] = (
                "AMS slots are managed by the printer driver and cannot take a location tag."
            )
            logger.warning(
                f"Refused location tag for driver-managed location {target_location.id}"
            )
        elif target_location:
            removed_info.extend(
                await service.release_rfid_uid(
                    data.tag_uuid,
                    exclude_spool_id=assigned_spool_id,
                    exclude_location_id=target_location.id,
                )
            )
            target_location.identifier = data.tag_uuid
            logger.info(f"Updated location {data.location_id} with identifier {data.tag_uuid}")
        else:
            write_result["status"] = "error"
            write_result["error_message"] = "Target location not found"

    for owner in removed_info:
        logger.info(f"RFID UID {data.tag_uuid} removed from {owner}")
    if removed_info:
        write_result["removed_from"] = ", ".join(removed_info)

    # Update spool weight if provided (e.g., when writing tag to new spool)
    if data.remaining_weight_g is not None:
        spool_to_update = None
        
        # Priority: 1. target_spool (already found above), 2. find by tag_uuid, 3. find by spool_id
        if target_spool:
            spool_to_update = target_spool
        elif data.tag_uuid:
            # Try to find spool by tag_uuid (might have been assigned above or already existed)
            spool_to_update = await service.find_spool_by_rfid(data.tag_uuid)
        
        if not spool_to_update and data.spool_id:
            spool_res = await db.execute(
                select(Spool).where(Spool.id == data.spool_id)
            )
            spool_to_update = spool_res.scalar_one_or_none()
        
        if spool_to_update:
            # Older firmware sent the gross scale reading here as "remaining".
            # Prefer /scale/weight for tara-aware remaining + Opened + pending.
            # Only seed remaining when the spool has none yet.
            if spool_to_update.remaining_weight_g is None:
                spool_to_update.remaining_weight_g = data.remaining_weight_g
                logger.info(
                    f"Seeded spool {spool_to_update.id} remaining weight to "
                    f"{data.remaining_weight_g}g from rfid-result"
                )
            else:
                logger.info(
                    f"Ignoring rfid-result remaining_weight_g="
                    f"{data.remaining_weight_g} for spool {spool_to_update.id} "
                    f"(already {spool_to_update.remaining_weight_g}g; use scale/weight)"
                )
        else:
            logger.warning(f"Could not find spool to update weight for tag_uuid {data.tag_uuid}, spool_id {data.spool_id}")

    # Save result to device status
    if device.custom_fields is None: device.custom_fields = {}
    new_cf = dict(device.custom_fields)
    new_cf["last_write_result"] = write_result
    device.custom_fields = new_cf
    
    await db.commit()
    return RfidResultResponse(status="ok", message="Processed successfully")


@router.post("/scale/weight", response_model=WeighResponse)
async def weigh_spool(
    data: WeighRequest,
    request: Request,
    db: DBSession,
    device: Device = Depends(get_current_device),
):
    # Drivers only live on the primary Gunicorn worker. Proxy the whole request
    # there so auto-assign can reach them; the primary handles measurement too.
    if device.auto_assign_enabled and not _is_primary_worker():
        from app.api.v1.printers import _proxy_to_primary

        payload = await _proxy_to_primary(
            request,
            method="POST",
            path="/api/v1/devices/scale/weight",
            json_body=data.model_dump(),
        )
        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "primary_proxy_failed",
                    "message": "Primary worker did not return a valid weigh response.",
                },
            )
        return WeighResponse.model_validate(payload)

    service = SpoolService(db)

    # Find Spool: UUID has priority over ID (backward compatible)
    spool = None

    if data.tag_uuid:
        # Normalize UUID to lowercase for case-insensitive comparison
        normalized_uuid = data.tag_uuid.lower()
        logger.info(f"Searching for spool with tag_uuid: '{data.tag_uuid}' (normalized: '{normalized_uuid}')")
        spool = await service.get_spool_by_identifier(rfid_uid=normalized_uuid, external_id=None)
        logger.info(f"Found spool: {spool.id if spool else 'NONE'}")
        # The scale is a tag reader too: let "open scanned spool" see this scan.
        # Committed by record_measurement below, or right before the 404.
        from app.api.v1.tag import record_reader_scan
        from app.core.rfid import rfid_hex_key

        await record_reader_scan(
            db,
            f"device-{device.id}",
            device.name,
            rfid_hex_key(data.tag_uuid) or data.tag_uuid.strip().upper(),
            spool,
        )

    if not spool and data.spool_id:
        spool = await service.get_spool(data.spool_id)

    if not spool:
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )

    # Cache filament data BEFORE record_measurement() commits the session
    # (after commit, lazy-loaded relationships are expired in async SQLAlchemy)
    filament = spool.filament
    filament_material_type = filament.material_type if filament else "PLA"
    filament_designation = filament.designation if filament else None
    base_color = "FFFFFF"
    if filament:
        # Direct query to avoid async lazy-load issues with filament.colors relationship
        from app.models.filament import FilamentColor, Color
        fc_result = await db.execute(
            select(Color.hex_code)
            .join(FilamentColor, FilamentColor.color_id == Color.id)
            .where(FilamentColor.filament_id == filament.id)
            .order_by(FilamentColor.position)
            .limit(1)
        )
        hex_code = fc_result.scalar_one_or_none()
        if hex_code:
            base_color = visible_rgb_hex_or_legacy(hex_code).replace("#", "")
    # Record Measurement
    principal = Principal(auth_type="device", device_id=device.id, scopes=device.scopes)
    
    event, remaining = await service.record_measurement(
        spool=spool,
        measured_weight_g=data.measured_weight_g,
        event_at=datetime.now(timezone.utc),
        principal=principal,
        source="device",
        note=f"Recorded by device {device.name}",
    )
    # Auto-assign: let one running driver claim the spool from this weigh.
    # Drivers only live on the primary Gunicorn worker; proxy if we're not it.
    logger.debug(f"Auto-assign check: device={device.name} (id={device.id}), auto_assign_enabled={device.auto_assign_enabled}")
    pending_armed = False
    if device.auto_assign_enabled:
        try:
            from app.plugins.manager import plugin_manager
            logger.debug(f"Auto-assign: plugin_manager has {len(plugin_manager.drivers)} active drivers: {list(plugin_manager.drivers.keys())}")

            base_filament_data = {
                "tray_info_idx": "GFL99",
                "nozzle_temp_min": 190,
                "nozzle_temp_max": 230,
                "material_type": filament_material_type,
                "color": base_color,
            }
            # Prefer the chip UID from this weigh request so pending RFID match
            # works even when /rfid-result has not committed spools.rfid_uid yet
            # (common right after Write Tag).
            if data.tag_uuid:
                base_filament_data["rfid_uid"] = data.tag_uuid

            timeout = device.auto_assign_timeout or 60

            candidates = []
            for printer_id, driver in list(plugin_manager.drivers.items()):
                assign = getattr(driver, "assign_pending_spool", None)
                if not callable(assign):
                    continue
                try:
                    parameter = inspect.signature(assign).parameters.get("claim")
                except (TypeError, ValueError):
                    parameter = None
                supports_claim = parameter is not None and parameter.kind in (
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.KEYWORD_ONLY,
                )
                try:
                    health = driver.health()
                    connected = health.get("connected") is not False
                    if (
                        getattr(driver, "driver_key", None) in _CONFIRMABLE_AUTO_ASSIGN_DRIVERS
                        and health.get("auto_assign_confirm") == "off"
                    ):
                        continue
                    enriched_data = await plugin_manager.enrich_filament_data(
                        spool_id=spool.id,
                        printer_id=printer_id,
                        filament_data={**base_filament_data},
                    )
                    candidates.append((connected, supports_claim, printer_id, driver, assign, enriched_data))
                except Exception as e:
                    logger.error(f"Auto-assign failed for printer {printer_id}: {e}")

            # Prepare the printer profiles before arming any driver so an
            # insertion cannot claim a weigh while others are still preparing.
            candidates.sort(key=lambda candidate: (not candidate[0], not candidate[1]))
            claim_lock = Lock()
            claim = partial(claim_lock.acquire, False)
            for _, supports_claim, printer_id, driver, assign, enriched_data in candidates:
                if claim_lock.locked():
                    break
                if pending_armed and not supports_claim:
                    continue
                if plugin_manager.drivers.get(printer_id) is not driver:
                    continue
                # Legacy drivers cannot share a claim. Reserve it before
                # invoking one, since a driver can fail after storing a pending spool.
                if not supports_claim and not claim():
                    break
                try:
                    await assign(
                        spool_id=spool.id,
                        filament_data=enriched_data,
                        timeout_seconds=timeout,
                        **({"claim": claim} if supports_claim else {}),
                    )
                    pending_armed = True
                    logger.info(f"Auto-assign: pending spool {spool.id} on printer {printer_id} (timeout: {timeout}s)")
                except Exception as e:
                    logger.error(f"Auto-assign failed for printer {printer_id}: {e}")
            if not pending_armed:
                logger.warning(
                    f"Auto-assign: spool {spool.id} weighed/opened on device "
                    f"'{device.name}' but no driver armed pending "
                    f"(drivers={list(plugin_manager.drivers.keys())}, "
                    f"primary_worker={_is_primary_worker()}). "
                    f"AMS insert will not auto-assign until another weigh on the primary worker."
                )
        except Exception as e:
            logger.error(f"Auto-assign error: {e}")
    else:
        logger.debug(f"Auto-assign SKIPPED: device '{device.name}' (id={device.id}) has auto_assign_enabled=False")

    return WeighResponse(
        remaining_weight_g=remaining if remaining is not None else 0.0,
        spool_id=spool.id,
        filament_name=filament_designation
    )


@router.post("/scale/spool-full", response_model=SpoolFullResponse)
async def spool_full(
    data: SpoolFullRequest,
    db: DBSession,
    device: Device = Depends(get_current_device),
):
    """Teach the empty-spool weight from a weighed, completely full spool."""
    service = SpoolService(db)

    spool = None
    if data.tag_uuid:
        spool = await service.get_spool_by_identifier(
            rfid_uid=data.tag_uuid.lower(), external_id=None
        )
    if not spool and data.spool_id:
        spool = await service.get_spool(data.spool_id)
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )

    # Cache before the service commits (relationships expire afterwards).
    spool_id = spool.id
    filament_name = spool.filament.designation if spool.filament else None

    principal = Principal(auth_type="device", device_id=device.id, scopes=device.scopes)
    try:
        _, new_tara, old_tara = await service.record_spool_full(
            spool=spool,
            measured_weight_g=data.measured_weight_g,
            confirm_overwrite=data.confirm_overwrite,
            principal=principal,
            source="device",
            note=f"Recorded by device {device.name}",
        )
    except SpoolFullRuleError as exc:
        code = (
            status.HTTP_409_CONFLICT
            if exc.code == "tara_differs"
            else status.HTTP_422_UNPROCESSABLE_ENTITY
        )
        raise HTTPException(status_code=code, detail=exc.detail)

    await db.refresh(spool)
    return SpoolFullResponse(
        spool_id=spool_id,
        old_tara_g=old_tara,
        new_tara_g=new_tara,
        remaining_weight_g=spool.remaining_weight_g,
        filament_name=filament_name,
    )


@router.post("/scale/locate", response_model=LocateResponse)
async def locate_spool(
    data: LocateRequest,
    db: DBSession,
    device: Device = Depends(get_current_device),
):
    service = SpoolService(db)
    
    # Find Spool: UUID has priority over ID (backward compatible)
    spool = None
    if data.spool_tag_uuid:
        spool = await service.get_spool_by_identifier(rfid_uid=data.spool_tag_uuid, external_id=None)
    if not spool and data.spool_id:
        spool = await service.get_spool(data.spool_id)
        
    if not spool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Spool not found"},
        )

    # Find Location: UUID has priority over ID (backward compatible)
    location = None
    if data.location_tag_uuid:
        result = await db.execute(select(Location).where(Location.identifier == data.location_tag_uuid))
        location = result.scalar_one_or_none()
    if not location and data.location_id:
        result = await db.execute(select(Location).where(Location.id == data.location_id))
        location = result.scalar_one_or_none()

    if not location:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Location not found"},
        )
        
    # Move Spool
    principal = Principal(auth_type="device", device_id=device.id, scopes=device.scopes)
    
    await service.move_location(
        spool=spool,
        to_location_id=location.id,
        event_at=datetime.now(timezone.utc),
        principal=principal,
        source="device",
        note=f"Located by device {device.name}"
    )
    await event_bus.publish({"event": "spools_changed"})

    return LocateResponse(
        success=True,
        spool_id=spool.id,
        location_id=location.id,
        location_name=location.name
    )


@router.post("/{device_id}/request-tag-scan", response_model=dict)
async def request_tag_scan(
    device_id: int,
    db: DBSession,
    principal=RequirePermission("spools:create"),
):
    """Fordert das Gerät auf, den nächsten NFC-Tag zu lesen und die Daten zurückzusenden."""
    result = await db.execute(select(Device).where(Device.id == device_id))
    device = result.scalar_one_or_none()

    if not device or not device.is_active or device.deleted_at or not device.ip_address:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Device not found, inactive or has no IP address"},
        )

    device_url = _device_url(device.ip_address, "/api/v1/rfid/scan-request")

    # Status auf pending setzen
    if device.custom_fields is None:
        device.custom_fields = {}
    new_cf = dict(device.custom_fields)
    new_cf["last_tag_scan"] = {
        "status": "pending",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    device.custom_fields = new_cf
    await db.commit()

    # Scan-Request ans Gerät senden und Ergebnis prüfen
    request_error: str | None = None
    try:
        async with httpx.AsyncClient(timeout=5.0, http2=False, follow_redirects=False) as client:
            response = await client.post(device_url, json={})

        if response.status_code >= 400:
            if response.status_code == status.HTTP_404_NOT_FOUND:
                request_error = "Geraete-Firmware unterstuetzt '/api/v1/rfid/scan-request' nicht."
            else:
                request_error = f"Geraet antwortete mit HTTP {response.status_code}."
    except Exception as e:
        request_error = f"Geraet nicht erreichbar: {e}"

    if request_error:
        logger.warning(
            "Tag scan request failed for device %s (%s): %s",
            device_id,
            device_url,
            request_error,
        )

        new_cf = dict(device.custom_fields or {})
        new_cf["last_tag_scan"] = {
            "status": "error",
            "error_message": request_error,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        device.custom_fields = new_cf
        await db.commit()

        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "code": "device_scan_request_failed",
                "message": "Tag-Scan konnte auf dem Geraet nicht gestartet werden. Bitte Firmware/Verbindung pruefen.",
            },
        )

    return {"success": True, "message": "Scan-Request gesendet"}


@router.post("/tag-data", response_model=dict)
async def receive_tag_data(
    data: TagDataRequest,
    db: DBSession,
    device: Device = Depends(get_current_device),
):
    """Empfängt Tag-Daten vom Gerät und speichert sie für den Frontend-Polling-Mechanismus."""
    import json as _json

    logger.info(f"Received tag data from device {device.id}: {data.tag_json[:100]}...")

    parse_ok = True
    try:
        tag_data = _json.loads(data.tag_json)
    except Exception:
        parse_ok = False
        tag_data = {"raw": data.tag_json}

    scan_status = "success"
    scan_error_message: str | None = None

    if not parse_ok:
        scan_status = "error"
        scan_error_message = "Ungueltige Tag-Daten vom Geraet empfangen"
    elif isinstance(tag_data, dict):
        status_hint = str(tag_data.get("scan_status") or tag_data.get("status") or "").strip().lower()
        if status_hint in {"error", "timeout", "failed", "failure"}:
            scan_status = "error"
            scan_error_message = str(tag_data.get("error_message") or "Tag-Scan fehlgeschlagen")

    if scan_status == "error":
        logger.warning(
            "Received tag scan error from device %s: %s",
            device.id,
            scan_error_message,
        )

    if device.custom_fields is None:
        device.custom_fields = {}
    new_cf = dict(device.custom_fields)
    new_cf["last_tag_scan"] = {
        "status": scan_status,
        "tag_data": tag_data if scan_status == "success" else None,
        "error_message": scan_error_message,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    device.custom_fields = new_cf
    await db.commit()

    return {"status": "ok"}


@router.get("/{device_id}/tag-scan-result", response_model=TagScanStatusResponse)
async def get_tag_scan_result(
    device_id: int,
    db: DBSession,
    principal=RequirePermission("spools:read"),
):
    """Gibt den Status und das Ergebnis des letzten Tag-Scans zurück."""
    result = await db.execute(select(Device).where(Device.id == device_id))
    device = result.scalar_one_or_none()

    if not device:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Device not found"},
        )

    last_scan = (device.custom_fields or {}).get("last_tag_scan")
    if not last_scan:
        return TagScanStatusResponse(status="none")

    return TagScanStatusResponse(**last_scan)
