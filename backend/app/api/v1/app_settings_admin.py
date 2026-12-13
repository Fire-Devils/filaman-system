from typing import Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from app.api.deps import DBSession, RequirePermission
from app.core.cache import response_cache
from app.core.config import normalize_label_qr_base_url
from app.models import AppSettings

router = APIRouter(prefix="/admin/app-settings", tags=["admin"])


class AppSettingsResponse(BaseModel):
    login_disabled: bool
    currency: str
    rfid_extended_data_enabled: bool
    rfid_protocol: str
    rfid_display_colons: bool = False
    default_spool_core_weight_g: float | None = None
    default_empty_spool_weight_g: float | None = None
    bambu_unmatched_profile_fallback: str = "generic"
    filament_lookup_source: str = "filamandb"
    mcp_enabled: bool = False
    mcp_write_enabled: bool = False
    firmware_auto_import: bool = False
    firmware_update_check: bool = True
    system_update_check: bool = True
    # Read-only: any active device exists (without one the check is effectively off).
    firmware_has_device: bool = True
    firmware_keep_latest_only: bool = True
    news_enabled: bool = True
    news_stats_enabled: bool = True
    spool_full_nominal_weight_g: float = 1000.0
    spool_full_tara_min_g: float = 100.0
    spool_full_tara_max_g: float = 350.0
    spool_full_overwrite_threshold_g: float = 5.0


class AppSettingsUpdate(BaseModel):
    label_qr_base_url: str | None = Field(None, max_length=2048)
    login_disabled: bool | None = None
    currency: (
        Literal[
            "EUR",
            "USD",
            "GBP",
            "CHF",
            "CAD",
            "AUD",
            "JPY",
            "SEK",
            "NOK",
            "DKK",
            "PLN",
            "CZK",
            "BRL",
            "UAH",
        ]
        | None
    ) = None
    rfid_extended_data_enabled: bool | None = None
    rfid_protocol: Literal["openspool", "anycubic"] | None = None
    rfid_display_colons: bool | None = None
    default_spool_core_weight_g: float | None = None
    default_empty_spool_weight_g: float | None = Field(None, ge=0)
    bambu_unmatched_profile_fallback: Literal["generic", "bambu"] | None = None
    filament_lookup_source: Literal["filamandb", "disabled"] | None = None
    mcp_enabled: bool | None = None
    mcp_write_enabled: bool | None = None
    firmware_auto_import: bool | None = None
    firmware_update_check: bool | None = None
    system_update_check: bool | None = None
    firmware_keep_latest_only: bool | None = None
    news_enabled: bool | None = None
    news_stats_enabled: bool | None = None
    spool_full_nominal_weight_g: float | None = Field(None, gt=0)
    spool_full_tara_min_g: float | None = Field(None, ge=0)
    spool_full_tara_max_g: float | None = Field(None, ge=0)
    spool_full_overwrite_threshold_g: float | None = Field(None, ge=0)

    @field_validator("label_qr_base_url")
    @classmethod
    def validate_label_qr_base_url(cls, value: str | None) -> str | None:
        return normalize_label_qr_base_url(value) if value is not None else None


def _available_lookup_source(value: str) -> str:
    return value if value in ("filamandb", "disabled") else "filamandb"


async def _with_device_flag(db: DBSession, resp: AppSettingsResponse) -> AppSettingsResponse:
    from app.api.v1.system import _has_active_device

    resp.firmware_has_device = await _has_active_device(db)
    return resp


def _to_response(settings_row: AppSettings) -> AppSettingsResponse:
    return AppSettingsResponse(
        login_disabled=settings_row.login_disabled,
        currency=settings_row.currency,
        rfid_extended_data_enabled=settings_row.rfid_extended_data_enabled,
        rfid_protocol=(
            settings_row.rfid_protocol if settings_row.rfid_protocol == "anycubic" else "openspool"
        ),
        rfid_display_colons=settings_row.rfid_display_colons,
        default_spool_core_weight_g=settings_row.default_spool_core_weight_g,
        default_empty_spool_weight_g=settings_row.default_empty_spool_weight_g,
        bambu_unmatched_profile_fallback=settings_row.bambu_unmatched_profile_fallback,
        filament_lookup_source=_available_lookup_source(settings_row.filament_lookup_source),
        mcp_enabled=settings_row.mcp_enabled,
        mcp_write_enabled=settings_row.mcp_write_enabled,
        firmware_auto_import=settings_row.firmware_auto_import,
        firmware_update_check=settings_row.firmware_update_check,
        system_update_check=settings_row.system_update_check,
        firmware_keep_latest_only=settings_row.firmware_keep_latest_only,
        news_enabled=settings_row.news_enabled,
        news_stats_enabled=settings_row.news_stats_enabled,
        spool_full_nominal_weight_g=settings_row.spool_full_nominal_weight_g,
        spool_full_tara_min_g=settings_row.spool_full_tara_min_g,
        spool_full_tara_max_g=settings_row.spool_full_tara_max_g,
        spool_full_overwrite_threshold_g=settings_row.spool_full_overwrite_threshold_g,
    )


@router.get("/", response_model=AppSettingsResponse)
async def get_app_settings(
    db: DBSession,
    principal=RequirePermission("admin:users_manage"),
):
    result = await db.execute(select(AppSettings).where(AppSettings.id == 1))
    settings_row = result.scalar_one_or_none()
    if settings_row is None:
        return await _with_device_flag(
            db,
            AppSettingsResponse(
                login_disabled=False,
                currency="EUR",
                rfid_extended_data_enabled=False,
                rfid_protocol="openspool",
                rfid_display_colons=False,
                default_empty_spool_weight_g=250.0,
                filament_lookup_source="filamandb",
            ),
        )

    return await _with_device_flag(db, _to_response(settings_row))


@router.put("/", response_model=AppSettingsResponse)
async def update_app_settings(
    data: AppSettingsUpdate,
    db: DBSession,
    principal=RequirePermission("admin:users_manage"),
):
    result = await db.execute(select(AppSettings).where(AppSettings.id == 1))
    settings_row = result.scalar_one_or_none()
    if settings_row is None:
        settings_row = AppSettings(id=1)
        db.add(settings_row)

    NULLABLE_SETTINGS = {"default_spool_core_weight_g", "default_empty_spool_weight_g"}
    update_data = data.model_dump(exclude_unset=True)
    update_data = {k: v for k, v in update_data.items() if v is not None or k in NULLABLE_SETTINGS}
    new_min = update_data.get("spool_full_tara_min_g", settings_row.spool_full_tara_min_g)
    new_max = update_data.get("spool_full_tara_max_g", settings_row.spool_full_tara_max_g)
    if new_min is not None and new_max is not None and new_min > new_max:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_tara_range", "message": "spool_full_tara_min_g must be <= spool_full_tara_max_g"},
        )
    was_pruning = bool(settings_row.firmware_keep_latest_only)
    system_check_before = bool(settings_row.system_update_check)
    for key, value in update_data.items():
        setattr(settings_row, key, value)

    await db.commit()
    await db.refresh(settings_row)
    if settings_row.firmware_keep_latest_only and not was_pruning:
        from app.services.firmware_service import prune_firmware

        await prune_firmware(db)

    if bool(settings_row.system_update_check) != system_check_before:
        from app.api.v1.system import _reset_version_cache_age

        _reset_version_cache_age()

    response_cache.delete("app_settings_public")

    return await _with_device_flag(db, _to_response(settings_row))


public_router = APIRouter(prefix="/app-settings", tags=["app-settings"])


@public_router.get("/public-info", response_model=AppSettingsResponse)
async def get_public_app_settings(db: DBSession):
    cached = response_cache.get("app_settings_public")
    if cached is not None:
        return cached

    result = await db.execute(select(AppSettings).where(AppSettings.id == 1))
    settings_row = result.scalar_one_or_none()
    if settings_row is None:
        resp = AppSettingsResponse(
            login_disabled=False,
            currency="EUR",
            rfid_extended_data_enabled=False,
            rfid_protocol="openspool",
            rfid_display_colons=False,
            default_empty_spool_weight_g=250.0,
            filament_lookup_source="filamandb",
        )
    else:
        resp = _to_response(settings_row)

    response_cache.set("app_settings_public", resp, ttl=300)
    return resp
