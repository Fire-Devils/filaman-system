"""Admin-Endpoints fuer System, Plugin-Management und Killswitch."""

import asyncio
import base64
import binascii
import io
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Any, BinaryIO, Literal, cast
from urllib.parse import quote

import httpx
from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ValidationError
from sqlalchemy import Date, DateTime, LargeBinary, delete, func, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.inspection import inspect as sa_inspect
from sqlalchemy.orm import undefer
from starlette.concurrency import run_in_threadpool
from starlette.types import Receive, Scope, Send

from app.api.deps import (
    DBSession,
    PrincipalDep,
    RequirePermission,
    ensure_any_permission,
)
from app.api.v1.printers import (
    _is_primary_worker,
    _proxy_to_primary,
)
from app.core.async_tasks import finish_on_cancel
from app.core.cache import response_cache
from app.core.config import settings
from app.core.event_bus import event_bus
from app.core.fdb_http import load_instance_id
from app.services import support_service, system_changelog
from app.services.firmware_changelog import VERSION_RE
from app.core.file_lock import FileLockBusy
from app.core.security import Principal
from app.core.seeds import BUILTIN_PLUGINS, DEPRECATED_PLUGINS
from app.core.shared_health import shared_display_store, shared_health_store
from app.core.worker_reload import (
    request_worker_reload,
    worker_is_gunicorn,
    worker_reload_available,
)
from app.models import (
    AppSettings,
    Color,
    Device,
    Filament,
    FilamentColor,
    FilamentPrinterInitialization,
    FilamentPrinterParam,
    FilamentPrinterProfile,
    FilamentRating,
    InstalledPlugin,
    LabelAsset,
    LabelPreset,
    LabelPresetAsset,
    Location,
    Manufacturer,
    OAuthIdentity,
    OIDCAuthState,
    OIDCSettings,
    Permission,
    Printer,
    PrinterSlot,
    PrinterSlotAssignment,
    PrinterSlotEvent,
    PrintJob,
    PrintJobUsage,
    PrintProject,
    Role,
    RolePermission,
    Spool,
    InventorySnapshot,
    NewsRead,
    NewsReport,
    SpoolEvent,
    SpoolPrinterParam,
    SpoolStatus,
    SystemExtraField,
    User,
    UserApiKey,
    UserPermission,
    UserRole,
    UserSession,
)
from app.models.label_preset import (
    label_preset_name_key,
    normalize_label_preset_name,
)
from app.services.backup_stream import (
    BACKUP_FORMAT,
    BACKUP_VERSION,
    BackupRecordTooLarge,
    BackupStreamError,
    LegacyBackupJSONError,
    atomic_binary_writer,
    detect_backup_format,
    read_legacy_backup,
    read_record,
    write_json,
    write_record,
)
from app.services.filamentdb_import_service import (
    FilamentDBImportError,
    FilamentDBImportService,
)
from app.services.label_asset_service import (
    extract_label_asset_ids,
    set_label_preset_asset_references,
    validate_canonical_label_image,
)
from app.services.label_preset_v1 import convert_label_preset_data
from app.services.sqlite_backup import (
    copy_sqlite_database,
    sqlite_database_path,
    unique_backup_name,
    validate_restore_source,
    write_sqlite_snapshot,
)
from app.services.plugin_catalog import (
    CatalogRelease,
    CatalogSelection,
    fetch_catalog,
    fetch_verified_zip,
)
from app.services.plugin_service import (
    MAX_ZIP_SIZE,
    PluginInstallError,
    PluginInstallService,
    plugin_restore_lock,
    version_key,
)
from app.services.plugin_ui_launchers import (
    Mode as LauncherMode,
)
from app.services.plugin_ui_launchers import (
    PluginEditorLauncher,
    UiLauncherItem,
    discover_ui_launchers,
)
from app.services.plugin_ui_launchers import (
    Surface as LauncherSurface,
)

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/admin/system", tags=["admin-system"])
BACKUP_BATCH_ROWS = 20
PluginManagementPrincipal = Annotated[
    Principal, RequirePermission("admin:plugins_manage")
]

# Oeffentlicher Router fuer Plugin-Navigation (kein Admin-Prefix)
public_router = APIRouter(tags=["plugins"])


# ------------------------------------------------------------------ #
#  Response-Schemas
# ------------------------------------------------------------------ #


class PluginNavItem(BaseModel):
    """Navigations-Eintrag fuer ein Plugin mit eigener Seite."""

    plugin_key: str
    name: str
    page_url: str
    icon_url: str | None = None

    class Config:
        from_attributes = True


class FilamentPluginHookItem(PluginNavItem):
    editor_launcher: PluginEditorLauncher | None = None


class PluginResponse(BaseModel):
    id: int
    plugin_key: str
    name: str
    version: str
    description: str | None
    author: str | None
    homepage: str | None
    license: str | None
    plugin_type: str
    driver_key: str | None
    page_url: str | None
    icon_url: str | None = None
    config_schema: dict | None
    capabilities: dict | None = None
    is_active: bool
    installed_at: datetime
    installed_by: int | None

    class Config:
        from_attributes = True


class PluginInstallResponse(BaseModel):
    message: str
    plugin: PluginResponse


class AvailablePluginResponse(BaseModel):
    plugin_key: str
    name: str
    version: str
    description: str | None = None
    download_url: str
    publisher: str
    repository_url: str
    min_filaman_version: str
    is_compatible: bool
    release_id: str
    is_installed: bool = False
    requires_newer_zip: bool = False
    installed_version: str | None = None
    icon_url: str | None = None
    update_available: bool = False


class PluginToggleRequest(BaseModel):
    is_active: bool


# ------------------------------------------------------------------ #
#  Public Endpoints (kein Admin-Prefix)
# ------------------------------------------------------------------ #


@public_router.get("/plugin-nav", response_model=list[PluginNavItem])
async def plugin_nav(
    db: DBSession,
    _principal: PrincipalDep,
):
    result = await db.execute(
        select(InstalledPlugin)
        .where(InstalledPlugin.is_active.is_(True))
        .where(InstalledPlugin.show_in_nav.is_(True))
        .where(InstalledPlugin.page_url.isnot(None))
        .where(InstalledPlugin.page_url != "")
        .order_by(InstalledPlugin.name)
    )
    return [PluginNavItem.model_validate(plugin) for plugin in result.scalars()]


@public_router.get("/plugin-icons/{plugin_key}")
async def plugin_icon(plugin_key: str, db: DBSession, _principal: PrincipalDep):
    from app.services import plugin_service
    from app.services.plugin_icon_service import BUILTIN_ICONS_DIR, read_plugin_icon

    plugin = await db.scalar(select(InstalledPlugin).where(InstalledPlugin.plugin_key == plugin_key))
    if plugin is None or not plugin.icon:
        raise HTTPException(status_code=404, detail="Plugin icon not found")
    builtin = any(p["plugin_key"] == plugin_key for p in BUILTIN_PLUGINS)
    base_dir = BUILTIN_ICONS_DIR if builtin else plugin_service.PLUGINS_DIR
    try:
        data = read_plugin_icon(base_dir / plugin.plugin_key, plugin.icon)
    except (OSError, ValueError):
        raise HTTPException(status_code=404, detail="Plugin icon not found")
    return Response(data, media_type="image/svg+xml", headers={
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-cache",
    })


@public_router.get("/plugin-ui-launchers", response_model=list[UiLauncherItem])
async def plugin_ui_launchers(
    db: DBSession, principal: PrincipalDep, surface: LauncherSurface,
    mode: LauncherMode | None = None,
):
    editor = surface.endswith(".editor")
    if editor != (mode is not None):
        raise HTTPException(status_code=422, detail="mode is required only for editor surfaces")
    entity, location = surface.split(".")
    if location != "library":
        await ensure_any_permission(db, principal, f"{entity}:{'create' if mode == 'create' else 'update'}")
    return await discover_ui_launchers(db, surface, mode)


@public_router.get("/filament-plugin-hooks", response_model=list[FilamentPluginHookItem], response_model_exclude_unset=True)
async def filament_plugin_hooks(
    db: DBSession,
    principal: PrincipalDep,
    surface: Literal["create", "edit", "selection"],
    include_launcher: bool = False,
):
    await ensure_any_permission(
        db, principal, "filaments:create" if surface == "create" else "filaments:update"
    )
    capability = "selection" if surface == "selection" else "editor"
    plugins = await db.scalars(
        select(InstalledPlugin)
        .where(InstalledPlugin.is_active.is_(True))
        .where(InstalledPlugin.page_url.startswith("/plugin-page/"))
        .order_by(InstalledPlugin.name, InstalledPlugin.plugin_key)
    )
    result = []
    for plugin in plugins:
        hooks = plugin.capabilities.get("filament_ui") if isinstance(plugin.capabilities, dict) else None
        if (
            isinstance(hooks, dict)
            and hooks.get(capability) is True
            and re.fullmatch(r"/plugin-page/[a-z0-9][a-z0-9_-]*(?:/[a-z0-9][a-z0-9_-]*)*", plugin.page_url or "")
        ):
            item = FilamentPluginHookItem.model_validate(plugin)
            if surface == "edit" and include_launcher and isinstance(hooks.get("editor_launcher"), dict):
                try:
                    launcher = PluginEditorLauncher.model_validate(hooks["editor_launcher"])
                except ValidationError:
                    pass
                else:
                    item.editor_launcher = launcher
            result.append(item)
    return result


# ------------------------------------------------------------------ #
#  Admin Endpoints
# ------------------------------------------------------------------ #


@router.get("/plugins", response_model=list[PluginResponse])
async def list_plugins(
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """Alle installierten Plugins auflisten."""
    service = PluginInstallService(db)
    plugins = await service.list_installed()
    return plugins


GITHUB_SYSTEM_RELEASES_URL = (
    "https://api.github.com/repos/Fire-Devils/filaman-system/releases/latest"
)

def _is_compatible(release: CatalogRelease, installed: str) -> bool:
    return version_key(installed) >= version_key(release.min_filaman_version)


async def _available_plugin_rows(
    db: DBSession, releases: dict[str, CatalogRelease], core_version: str
) -> list[AvailablePluginResponse]:
    if not releases:
        return []
    service = PluginInstallService(db)
    installed = {p.plugin_key: p for p in await service.list_installed()}
    rows = []
    for release in releases.values():
        existing = installed.get(release.plugin_key)
        has_files = existing is not None and service.has_plugin_files(release.plugin_key, existing.version)
        compatible = _is_compatible(release, core_version)
        installed_order = version_key(existing.version) if existing else ()
        release_order = version_key(release.version)
        rows.append(
            AvailablePluginResponse(
                plugin_key=release.plugin_key,
                name=release.name,
                version=release.version,
                description=release.description,
                download_url=release.download_url,
                publisher=release.publisher,
                repository_url=release.repository_url,
                min_filaman_version=release.min_filaman_version,
                is_compatible=compatible,
                release_id=release.release_id,
                is_installed=has_files,
                requires_newer_zip=not has_files and installed_order > release_order,
                installed_version=existing.version if existing else None,
                icon_url=existing.icon_url if existing and has_files else None,
                update_available=compatible and existing is not None and release_order > installed_order,
            )
        )
    return rows


async def _catalog_for_admin() -> dict[str, CatalogRelease]:
    try:
        return await fetch_catalog()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Plugin catalog unavailable: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={"code": "registry_unavailable", "message": "Could not load the plugin catalog. Try again."},
        ) from exc


# ------------------------------------------------------------------ #
#  Version-Check (System + Plugins) with 24h cache
# ------------------------------------------------------------------ #

_VERSION_CACHE: dict[str, Any] = {"data": None, "ts": 0.0}
_VERSION_CACHE_TTL = 3600  # 1 hour in seconds


def _reset_version_cache_age() -> None:
    """Force the next version-check to refetch (e.g. after the update-check setting changed)."""
    _VERSION_CACHE["ts"] = 0.0


def _invalidate_version_cache() -> None:
    """Version-Cache invalidieren (nach Plugin-Installation/-Deinstallation)."""
    _VERSION_CACHE["data"] = None
    _VERSION_CACHE["firmware"] = None
    _VERSION_CACHE["ts"] = 0.0


def _read_installed_version() -> str:
    """Installierte System-Version aus version.txt lesen."""
    # In Docker: /app/version.txt; lokal: ../version.txt relativ zum Backend
    candidates = [
        Path("/app/version.txt"),
        Path(__file__).resolve().parents[4] / "version.txt",
    ]
    for p in candidates:
        if p.is_file():
            return p.read_text().strip()
    return "unknown"


class FirmwareUpdateInfo(BaseModel):
    project: str
    latest_version: str
    current_version: str | None = None
    update_available: bool = False


async def _firmware_updates(db: AsyncSession, latest: dict[str, str]) -> list[FirmwareUpdateInfo]:
    """Compare GitHub firmware versions with the current ones in FilaMan (fresh from the DB)."""
    from app.models import Device, DeviceFirmware
    from app.services.firmware_github import used_firmware_projects

    # Without any active device (e.g. Spoolman-scale users) firmware hints are noise.
    has_device = await db.scalar(
        select(Device.id).where(Device.is_active.is_(True), Device.deleted_at.is_(None)).limit(1)
    )
    if has_device is None:
        return []
    used = await used_firmware_projects(db)
    rows = (
        await db.execute(select(DeviceFirmware.project, DeviceFirmware.version).where(DeviceFirmware.is_current.is_(True)))
    ).all()
    current = {project: version for project, version in rows}
    result = []
    for project, latest_version in sorted(latest.items()):
        if used is not None and project not in used:
            continue
        cur = current.get(project)
        result.append(
            FirmwareUpdateInfo(
                project=project,
                latest_version=latest_version,
                current_version=cur,
                update_available=cur is None or version_key(latest_version) > version_key(cur),
            )
        )
    return result


class VersionCheckResponse(BaseModel):
    installed_version: str
    latest_version: str | None = None
    update_available: bool = False
    latest_plugins: list[AvailablePluginResponse] = []
    firmware_updates: list[FirmwareUpdateInfo] = []
    firmware_auto_import: bool = False
    firmware_update_check: bool = True
    system_update_check: bool = True


async def _has_active_device(db: AsyncSession) -> bool:
    from app.models import Device

    found = await db.scalar(
        select(Device.id).where(Device.is_active.is_(True), Device.deleted_at.is_(None)).limit(1)
    )
    return found is not None


async def _system_update_check(db: AsyncSession) -> bool:
    value = await db.scalar(select(AppSettings.system_update_check).where(AppSettings.id == 1))
    return True if value is None else bool(value)


async def _firmware_update_check(db: AsyncSession) -> bool:
    """Effective value: stored setting AND at least one active device."""
    value = await db.scalar(select(AppSettings.firmware_update_check).where(AppSettings.id == 1))
    if value is not None and not value:
        return False
    return await _has_active_device(db)


async def _fetch_firmware_latest() -> dict[str, str]:
    from app.services import firmware_github

    try:
        return (await firmware_github.fetch_latest_release_info())["projects"]
    except firmware_github.GithubUnavailableError:
        logger.warning("Failed to fetch latest ESP firmware version from GitHub")
        return {}


async def _firmware_auto_import(db: AsyncSession) -> bool:
    return bool(await db.scalar(select(AppSettings.firmware_auto_import).where(AppSettings.id == 1)))


class SystemChangelogEntry(BaseModel):
    version: str
    date: str | None = None
    changes: dict[str, list[dict[str, str]]]
    body: str | None = None


class SystemChangelogResponse(BaseModel):
    versions: list[SystemChangelogEntry]
    stale: bool


@router.get("/changelog/upstream", response_model=SystemChangelogResponse)
async def upstream_changelog(
    principal: PrincipalDep,
    version: str | None = Query(None, max_length=32, pattern=VERSION_RE.pattern),
):
    """Release notes of the upstream FilaMan repository (includes not-yet-installed versions)."""
    try:
        versions, stale = await system_changelog.get_changelog([version] if version else [])
        return SystemChangelogResponse(versions=versions, stale=stale)
    except Exception:
        logger.warning("Upstream changelog failed", exc_info=True)
        return SystemChangelogResponse(versions=[], stale=True)


@router.get("/version-check", response_model=VersionCheckResponse)
async def version_check(
    db: DBSession,
    principal: PrincipalDep,
):
    """Check current installations against cached upstream release metadata."""
    now = time.time()
    installed = _read_installed_version()

    # Return cached data if still fresh
    if (
        _VERSION_CACHE["data"] is not None
        and (now - _VERSION_CACHE["ts"]) < _VERSION_CACHE_TTL
    ):
        cached = dict(_VERSION_CACHE["data"])
        releases = cached.pop("catalog")
        # Always use current installed version (may change after update)
        cached["installed_version"] = installed
        system_check = await _system_update_check(db)
        cached["system_update_check"] = system_check
        if not system_check:
            cached["latest_version"] = None
        cached["update_available"] = (
            version_key(cached["latest_version"]) > version_key(installed)
            if cached["latest_version"] else False
        )
        check = await _firmware_update_check(db)
        if check and _VERSION_CACHE.get("firmware") is None:
            _VERSION_CACHE["firmware"] = await _fetch_firmware_latest()
        cached["firmware_update_check"] = check
        cached["firmware_updates"] = (
            await _firmware_updates(db, _VERSION_CACHE.get("firmware") or {}) if check else []
        )
        cached["firmware_auto_import"] = await _firmware_auto_import(db)
        cached["latest_plugins"] = await _available_plugin_rows(db, releases, installed)
        return VersionCheckResponse(**cached)

    # Fetch latest system version from GitHub
    latest_version: str | None = None
    system_check = await _system_update_check(db)
    if system_check:
        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                resp = await client.get(
                    GITHUB_SYSTEM_RELEASES_URL,
                    headers={"Accept": "application/vnd.github+json"},
                )
                resp.raise_for_status()
                release_data = resp.json()
                tag = release_data.get("tag_name", "")
                # Strip leading 'v' if present
                latest_version = tag.lstrip("v") if tag else None
            except httpx.HTTPError:
                logger.warning("Failed to fetch latest system version from GitHub")

    try:
        releases = await fetch_catalog()
    except (httpx.HTTPError, ValueError):
        logger.warning("Failed to fetch plugin updates from the catalog")
        releases = {}

    check = await _firmware_update_check(db)
    firmware_latest = await _fetch_firmware_latest() if check else None

    update_available = version_key(latest_version) > version_key(installed) if latest_version else False

    result_data = {
        "installed_version": installed,
        "latest_version": latest_version,
        "update_available": update_available,
        "system_update_check": system_check,
    }

    _VERSION_CACHE["data"] = {"latest_version": latest_version, "catalog": releases}
    _VERSION_CACHE["firmware"] = firmware_latest
    _VERSION_CACHE["ts"] = now

    return VersionCheckResponse(
        **result_data,
        firmware_updates=await _firmware_updates(db, firmware_latest) if check else [],
        firmware_update_check=check,
        firmware_auto_import=await _firmware_auto_import(db),
        latest_plugins=await _available_plugin_rows(db, releases, installed),
    )


@router.get("/plugins/available", response_model=list[AvailablePluginResponse])
async def list_available_plugins(
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """List approved plugin releases and their local install status."""
    return await _available_plugin_rows(db, await _catalog_for_admin(), _read_installed_version())


async def _active_plugin_printers(db: DBSession, driver_key: str | None) -> list[Printer]:
    if not driver_key:
        return []
    return list((await db.scalars(
        select(Printer).where(
            Printer.driver_key == driver_key,
            Printer.is_active == True,
            Printer.deleted_at.is_(None),
        )
    )).all())


async def _activate_plugin_locally(
    request: Request, plugin: InstalledPlugin, printers: list[Printer],
    previous_type: str | None = None,
) -> None:
    from app.plugins.manager import plugin_manager

    await plugin_manager.reload_driver(plugin.driver_key or plugin.plugin_key, printers)
    router_types = ("import", "integration")
    if plugin.plugin_type in router_types or previous_type in router_types:
        from app.api.v1.router import mount_plugin_router_on_app

        mount_plugin_router_on_app(request.app, plugin.plugin_key)


async def _recovered_plugins(db: DBSession, service: PluginInstallService) -> list[InstalledPlugin]:
    if not service.recovered_plugins:
        return []
    return list((await db.scalars(
        select(InstalledPlugin).where(InstalledPlugin.plugin_key.in_(service.recovered_plugins))
    )).all())


async def _activate_recovered_plugins(
    request: Request, db: DBSession, plugins: list[InstalledPlugin],
) -> None:
    for plugin in plugins:
        printers = await _active_plugin_printers(db, plugin.driver_key) if plugin.is_active else []
        await _activate_plugin_locally(request, plugin, printers)


def _plugin_change_needs_proxy() -> bool:
    return worker_is_gunicorn() and not _is_primary_worker()


async def _install_plugin_archive(
    request: Request,
    db: DBSession,
    data: bytes,
    user_id: int,
    expected_release: tuple[str, str] | None = None,
    *,
    update_only: bool = False,
) -> PluginInstallResponse:
    service = PluginInstallService(db)

    async def activate(plugin: InstalledPlugin, previous_type: str | None) -> None:
        _invalidate_version_cache()
        response_cache.delete("plugin_nav")
        router_types = ("import", "integration")
        recovered = await _recovered_plugins(db, service)
        routes_changed = (
            plugin.plugin_type in router_types or previous_type in router_types
            or any(peer.plugin_type in router_types for peer in recovered)
        )
        if routes_changed and request_worker_reload():
            return

        printers = await _active_plugin_printers(db, plugin.driver_key) if plugin.is_active else []
        await _activate_plugin_locally(request, plugin, printers, previous_type)
        await _activate_recovered_plugins(request, db, recovered)

    plugin, is_upgrade = await service.install_from_zip(
        data,
        installed_by=user_id,
        expected_release=expected_release,
        after_install=activate,
        update_only=update_only,
    )
    action = "aktualisiert" if is_upgrade else "installiert"
    return PluginInstallResponse(
        message=f"Plugin '{plugin.name}' v{plugin.version} erfolgreich {action}",
        plugin=PluginResponse.model_validate(plugin),
    )


@router.post(
    "/plugins/install-from-registry",
    response_model=PluginInstallResponse,
    status_code=status.HTTP_201_CREATED,
)
async def install_from_registry(
    request: Request,
    body: CatalogSelection,
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """Install the exact approved catalog release."""
    if _plugin_change_needs_proxy():
        # Update All can resume an install that the worker never received.
        return await _proxy_to_primary(
            request, "POST", request.url.path, body.model_dump(),
            timeout=120.0, report_handoff=True,
        )

    release = (await _catalog_for_admin()).get(body.plugin_key)
    if not release or release.version != body.version or release.release_id != body.release_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "catalog_release_unavailable", "message": "This release changed or was withdrawn. Reopen the catalog."},
        )
    if not _is_compatible(release, _read_installed_version()):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "catalog_release_incompatible",
                "message": f"This plugin requires FilaMan {release.min_filaman_version} or newer.",
            },
        )

    try:
        return await _install_plugin_archive(
            request, db, await fetch_verified_zip(release), principal.user_id,
            expected_release=(release.plugin_key, release.version),
            update_only=body.update_only,
        )
    except PluginInstallError as e:
        if e.code in {"catalog_downgrade", "catalog_plugin_uninstalled", "plugin_mutation_in_progress"}:
            status_code = status.HTTP_409_CONFLICT
        elif e.code in {"download_failed", "checksum_mismatch"}:
            status_code = status.HTTP_502_BAD_GATEWAY
        else:
            status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
        raise HTTPException(status_code=status_code, detail={"code": e.code, "message": str(e)}) from e


@router.post(
    "/plugins/install",
    response_model=PluginInstallResponse,
    status_code=status.HTTP_201_CREATED,
)
async def install_plugin(
    request: Request,
    db: DBSession,
    file: Annotated[UploadFile, File()],
    principal: PluginManagementPrincipal,
):
    """Plugin aus ZIP-Datei installieren oder aktualisieren.

    Fuehrt die vollstaendige Pruefkette durch:
    - ZIP-Validierung
    - Struktur-Pruefung (plugin.json, __init__.py, driver.py)
    - Manifest-Validierung
    - Sicherheits-Pruefung
    - Treiber-Klassen-Pruefung
    - Upgrade oder Neuinstallation
    """
    # Content-Type pruefen
    if file.content_type not in (
        "application/zip",
        "application/x-zip-compressed",
        "application/octet-stream",
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "invalid_content_type",
                "message": f"Erwartet ZIP-Datei, erhalten: {file.content_type}",
            },
        )

    # Datei lesen
    zip_data = await file.read(MAX_ZIP_SIZE + 1)

    if not zip_data:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "empty_file",
                "message": "Leere Datei",
            },
        )

    if len(zip_data) > MAX_ZIP_SIZE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "zip_too_large", "message": "Plugin ZIP exceeds the 10 MB limit."},
        )

    if _plugin_change_needs_proxy():
        return await _proxy_to_primary(
            request, "POST", request.url.path,
            files={"file": (file.filename or "plugin.zip", zip_data, file.content_type)},
            timeout=120.0,
        )

    try:
        return await _install_plugin_archive(request, db, zip_data, principal.user_id)
    except PluginInstallError as e:
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
                if e.code == "plugin_mutation_in_progress"
                else status.HTTP_422_UNPROCESSABLE_ENTITY
            ),
            detail={
                "code": e.code,
                "message": str(e),
            },
        )


@router.delete("/plugins/{plugin_key}", status_code=status.HTTP_204_NO_CONTENT)
async def uninstall_plugin(
    plugin_key: str,
    db: DBSession,
    principal: PluginManagementPrincipal,
    request: Request,
    delete_data: bool = Query(
        False,
        description="Also delete SystemExtraFields and printer_params created by this plugin",
    ),
):
    """Plugin deinstallieren."""
    if _plugin_change_needs_proxy():
        path = f"/api/v1/admin/system/plugins/{quote(plugin_key, safe='')}"
        await _proxy_to_primary(request, "DELETE", path, timeout=120.0)
        return

    service = PluginInstallService(db)

    async def before_delete(plugin: InstalledPlugin) -> None:
        driver_key = plugin.driver_key or plugin_key
        if not delete_data:
            return

        from app.models.printer import Printer
        from app.models.printer_params import FilamentPrinterParam, SpoolPrinterParam
        from app.models.system_extra_field import SystemExtraField

        # Delete SystemExtraFields with source matching this plugin
        await db.execute(
            delete(SystemExtraField).where(SystemExtraField.source == driver_key)
        )

        # Find all printers belonging to this plugin (including soft-deleted)
        printer_result = await db.execute(
            select(Printer.id).where(Printer.driver_key == driver_key)
        )
        printer_ids = [row[0] for row in printer_result.all()]

        if printer_ids:
            await db.execute(
                delete(FilamentPrinterInitialization).where(
                    FilamentPrinterInitialization.printer_id.in_(printer_ids)
                )
            )
            await db.execute(
                delete(FilamentPrinterParam).where(
                    FilamentPrinterParam.printer_id.in_(printer_ids)
                )
            )
            await db.execute(
                delete(SpoolPrinterParam).where(
                    SpoolPrinterParam.printer_id.in_(printer_ids)
                )
            )

    async def deactivate(plugin: InstalledPlugin) -> None:
        _invalidate_version_cache()
        response_cache.delete("plugin_nav")
        router_types = ("import", "integration")
        recovered = await _recovered_plugins(db, service)
        if (
            plugin.plugin_type in router_types or any(peer.plugin_type in router_types for peer in recovered)
        ) and request_worker_reload():
            return
        await _activate_plugin_locally(request, plugin, [])
        await _activate_recovered_plugins(request, db, recovered)

    try:
        await service.uninstall(plugin_key, before_delete, deactivate)
    except PluginInstallError as e:
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
                if e.code == "plugin_mutation_in_progress"
                else status.HTTP_404_NOT_FOUND
            ),
            detail={"code": e.code, "message": str(e)},
        ) from e


class PluginToggleResponse(BaseModel):
    plugin: PluginResponse
    affected_printers: int = 0


@router.get("/plugins/{plugin_key}/affected-printers")
async def get_affected_printers(
    plugin_key: str,
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """Anzahl aktiver Drucker zurueckgeben, die von diesem Plugin abhaengen."""
    service = PluginInstallService(db)
    plugin = await service.get_plugin(plugin_key)
    if not plugin:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "not_found",
                "message": f"Plugin '{plugin_key}' nicht gefunden",
            },
        )

    if not plugin.driver_key:
        return {"count": 0, "printers": []}

    result = await db.execute(
        select(Printer.id, Printer.name).where(
            Printer.driver_key == plugin.driver_key,
            Printer.is_active == True,
            Printer.deleted_at.is_(None),
        )
    )
    rows = result.all()
    return {
        "count": len(rows),
        "printers": [{"id": r.id, "name": r.name} for r in rows],
    }


@router.patch("/plugins/{plugin_key}/active", response_model=PluginToggleResponse)
async def toggle_plugin_active(
    plugin_key: str,
    body: PluginToggleRequest,
    db: DBSession,
    principal: PluginManagementPrincipal,
    request: Request,
):
    """Plugin aktivieren oder deaktivieren — Treiber werden gestoppt/gestartet."""
    if _plugin_change_needs_proxy():
        # Keep malformed dot segments intact for the primary's plugin-key validation.
        plugin_segment = quote(plugin_key, safe="").replace(".", "%2E")
        path = f"/api/v1/admin/system/plugins/{plugin_segment}/active"
        return await _proxy_to_primary(request, "PATCH", path, body.model_dump(), timeout=120.0)

    from app.plugins.manager import plugin_manager

    service = PluginInstallService(db)
    try:
        plugin = await service.set_active(plugin_key, body.is_active)
    except PluginInstallError as e:
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
                if e.code == "plugin_mutation_in_progress"
                else status.HTTP_404_NOT_FOUND
            ),
            detail={
                "code": e.code,
                "message": str(e),
            },
        )

    affected = 0

    if plugin.driver_key:
        affected_result = await db.execute(
            select(Printer.id).where(
                Printer.driver_key == plugin.driver_key,
                Printer.deleted_at.is_(None),
            )
        )
        affected_printer_ids = [r.id for r in affected_result.all()]

        if not body.is_active:
            # Deaktivierung: alle laufenden Treiber dieses Plugins stoppen
            for pid, drv in list(plugin_manager.drivers.items()):
                if getattr(drv, "driver_key", None) == plugin.driver_key:
                    await plugin_manager.stop_printer(pid)
                    affected += 1

            # Clear shared entries immediately so secondaries don't report
            # stale running/connected states.
            for pid in affected_printer_ids:
                shared_health_store.clear(pid)
                shared_display_store.clear(pid)
        else:
            # Aktivierung: aktive Drucker dieses Plugins starten
            result = await db.execute(
                select(Printer).where(
                    Printer.driver_key == plugin.driver_key,
                    Printer.is_active == True,
                    Printer.deleted_at.is_(None),
                )
            )
            for p in result.scalars().all():
                if p.id not in plugin_manager.drivers:
                    started = await plugin_manager.start_printer(p)
                    if started:
                        affected += 1

    return PluginToggleResponse(
        plugin=PluginResponse.model_validate(plugin),
        affected_printers=affected,
    )


@router.get("/plugins/{plugin_key}", response_model=PluginResponse)
async def get_plugin(
    plugin_key: str,
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """Details eines installierten Plugins abrufen."""
    service = PluginInstallService(db)
    plugin = await service.get_plugin(plugin_key)

    if not plugin:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "not_found",
                "message": f"Plugin '{plugin_key}' nicht gefunden",
            },
        )

    return plugin


# ------------------------------------------------------------------ #
#  FilamentDB Import Endpoints
# ------------------------------------------------------------------ #


class FilamentDBImportRequest(BaseModel):
    spool_detail_target: str = "filament"  # "filament" | "manufacturer" | "both"
    manufacturer_ids: list[int] | None = None  # FDB-IDs, None = alle
    filament_ids: list[int] | None = (
        None  # FDB-IDs, None = alle der gewaehlten Hersteller
    )
    update_filament_ids: list[int] | None = None  # FDB-IDs zum Aktualisieren
    skip_fuzzy_ids: list[int] | None = (
        None  # FDB-IDs, fuer die Fuzzy-Matching uebersprungen wird
    )
    snapshot_id: str | None = None


class FilamentDBPreviewResponse(BaseModel):
    snapshot_id: str | None = None
    summary: dict[str, int]
    manufacturers: list[dict[str, Any]]
    materials: list[dict[str, Any]]


class FilamentDBFilamentsRequest(BaseModel):
    manufacturer_ids: list[int]
    snapshot_id: str | None = None


class FilamentDBFilamentsResponse(BaseModel):
    snapshot_id: str | None = None
    filaments: list[dict[str, Any]]
    colors: list[dict[str, str]]


class FilamentDBDiffRequest(BaseModel):
    filament_ids: list[int]
    snapshot_id: str | None = None


class FilamentDBDiffLinkedRequest(BaseModel):
    snapshot_id: str | None = None


class FilamentDBLinkItem(BaseModel):
    local_id: int
    fdb_id: int


class FilamentDBLinkRequest(BaseModel):
    snapshot_id: str | None = None
    items: list[FilamentDBLinkItem] = []
    replace: bool = False


class FilamentDBLinkedFilamentSelection(BaseModel):
    fdb_id: int
    fields: list[str]


class FilamentDBLinkedManufacturerSelection(BaseModel):
    fdb_manufacturer_id: int
    fields: list[str]


class FilamentDBUpdateLinkedRequest(BaseModel):
    snapshot_id: str | None = None
    filaments: list[FilamentDBLinkedFilamentSelection] = []
    manufacturers: list[FilamentDBLinkedManufacturerSelection] = []


class FilamentDBImportResultResponse(BaseModel):
    manufacturers_created: int
    manufacturers_skipped: int
    colors_created: int
    colors_skipped: int
    filaments_created: int
    filaments_skipped: int
    filaments_updated: int
    manufacturers_updated: int = 0
    logos_downloaded: int
    logos_failed: int
    errors: list[str]
    warnings: list[str]
    snapshot_id: str | None = None


async def _require_filamentdb_active(db) -> None:
    """Pruefen ob das FilamentDB-Plugin aktiv ist, sonst 503."""
    result = await db.execute(
        select(InstalledPlugin).where(
            InstalledPlugin.plugin_key == "filamentdb_import",
        )
    )
    plugin = result.scalar_one_or_none()
    if not plugin or not plugin.is_active:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "plugin_disabled",
                "message": "FilamentDB plugin is disabled",
            },
        )


@router.post("/filamentdb-import/test-connection")
async def filamentdb_test_connection(
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """Verbindung zur FilamentDB testen."""
    await _require_filamentdb_active(db)
    service = FilamentDBImportService(db)
    try:
        result = await service.test_connection()
        return result
    except FilamentDBImportError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": e.code, "message": str(e)},
        )


def _filamentdb_internal_error(exc: Exception, context: str) -> JSONResponse:
    """500-Antwort fuer unerwartete FilamentDB-Fehler: Traceback nur ins Log, nicht in die Antwort."""
    logger.error("Unexpected error in %s", context, exc_info=exc)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "detail": {
                "code": "internal_error",
                "message": f"Unerwarteter Fehler: {type(exc).__name__}",
                "type": type(exc).__name__,
            }
        },
    )


@router.post("/filamentdb-import/preview")
async def filamentdb_preview(
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """Vorschau der zu importierenden FilamentDB-Daten (nur Hersteller + Materialien)."""
    await _require_filamentdb_active(db)
    service = FilamentDBImportService(db)
    try:
        preview = await service.preview_manufacturers(force_refresh=True)
        return JSONResponse(
            {
                "snapshot_id": preview.snapshot_id,
                "summary": preview.summary,
                "manufacturers": preview.manufacturers,
                "materials": preview.materials,
            }
        )
    except FilamentDBImportError as e:
        logger.warning("FilamentDB Import Error: %s", e, exc_info=True)
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": {"code": e.code, "message": str(e)}},
        )
    except Exception as e:
        return _filamentdb_internal_error(e, "FilamentDB preview")


@router.post("/filamentdb-import/filaments")
async def filamentdb_filaments(
    body: FilamentDBFilamentsRequest,
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """Filamente + Farben fuer ausgewaehlte Hersteller laden."""
    await _require_filamentdb_active(db)
    service = FilamentDBImportService(db)
    try:
        result = await service.fetch_filaments(
            body.manufacturer_ids,
            snapshot_id=body.snapshot_id,
        )
        return JSONResponse(
            {
                "snapshot_id": result.snapshot_id,
                "filaments": result.filaments,
                "colors": result.colors,
            }
        )
    except FilamentDBImportError as e:
        logger.warning("FilamentDB Filaments Error: %s", e, exc_info=True)
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": {"code": e.code, "message": str(e)}},
        )
    except Exception as e:
        return _filamentdb_internal_error(e, "FilamentDB filaments")


@router.post("/filamentdb-import/diff")
async def filamentdb_diff(
    body: FilamentDBDiffRequest,
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """Existierende Filamente mit FilamentDB-Daten vergleichen."""
    await _require_filamentdb_active(db)
    service = FilamentDBImportService(db)
    try:
        diff = await service.diff_filaments(
            body.filament_ids,
            snapshot_id=body.snapshot_id,
        )
        return JSONResponse(
            {
                "snapshot_id": diff.snapshot_id,
                "results": diff.results,
            }
        )
    except FilamentDBImportError as e:
        logger.warning("FilamentDB Diff Error: %s", e, exc_info=True)
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": {"code": e.code, "message": str(e)}},
        )
    except Exception as e:
        return _filamentdb_internal_error(e, "FilamentDB diff")


@router.post("/filamentdb-import/diff-linked")
async def filamentdb_diff_linked(
    body: FilamentDBDiffLinkedRequest,
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """Alle mit der FilamentDB verknuepften lokalen Filamente vergleichen."""
    await _require_filamentdb_active(db)
    service = FilamentDBImportService(db)
    try:
        return JSONResponse(
            await service.diff_linked_filaments(snapshot_id=body.snapshot_id)
        )
    except FilamentDBImportError as e:
        logger.warning("FilamentDB Diff-Linked Error: %s", e, exc_info=True)
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": {"code": e.code, "message": str(e)}},
        )
    except Exception as e:
        return _filamentdb_internal_error(e, "FilamentDB diff-linked")


@router.post("/filamentdb-import/unlinked-suggestions")
async def filamentdb_unlinked_suggestions(
    body: FilamentDBDiffLinkedRequest,
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """Vorschlaege fuer unverknuepfte lokale Filamente."""
    await _require_filamentdb_active(db)
    service = FilamentDBImportService(db)
    try:
        return JSONResponse(
            await service.unlinked_suggestions(snapshot_id=body.snapshot_id)
        )
    except FilamentDBImportError as e:
        logger.warning("FilamentDB unlinked-suggestions Error: %s", e, exc_info=True)
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": {"code": e.code, "message": str(e)}},
        )
    except Exception as e:
        return _filamentdb_internal_error(e, "FilamentDB unlinked-suggestions")


@router.post("/filamentdb-import/link")
async def filamentdb_link_filaments(
    body: FilamentDBLinkRequest,
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """Lokale Filamente mit FilamentDB-Filamenten verknuepfen."""
    await _require_filamentdb_active(db)
    service = FilamentDBImportService(db)
    try:
        return JSONResponse(
            await service.link_filaments(
                [i.model_dump() for i in body.items],
                snapshot_id=body.snapshot_id,
                replace=body.replace,
            )
        )
    except FilamentDBImportError as e:
        logger.warning("FilamentDB link Error: %s", e, exc_info=True)
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": {"code": e.code, "message": str(e)}},
        )
    except Exception as e:
        return _filamentdb_internal_error(e, "FilamentDB link")


async def _publish_import_events(outcome: Any) -> None:
    """Dieselben Events wie die normalen PATCH-/POST-Wege, damit offene Ansichten nachladen."""
    if outcome.manufacturers_updated or outcome.manufacturers_created or outcome.logos_downloaded:
        await event_bus.publish({"event": "manufacturers_changed"})
    if outcome.filaments_updated or outcome.filaments_created:
        await event_bus.publish({"event": "filaments_changed"})


@router.post(
    "/filamentdb-import/update-linked",
    response_model=FilamentDBImportResultResponse,
)
async def filamentdb_update_linked(
    body: FilamentDBUpdateLinkedRequest,
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """Ausgewaehlte verknuepfte Filamente aktualisieren (legt nichts neu an)."""
    await _require_filamentdb_active(db)
    service = FilamentDBImportService(db)
    try:
        outcome = await service.update_linked_filaments(
            [f.model_dump() for f in body.filaments],
            [m.model_dump() for m in body.manufacturers],
            snapshot_id=body.snapshot_id,
        )
        await _publish_import_events(outcome)
        return outcome
    except FilamentDBImportError as e:
        logger.warning("FilamentDB Update-Linked Error: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": e.code, "message": str(e)},
        )
    except Exception as e:
        return _filamentdb_internal_error(e, "FilamentDB update-linked")


@router.post(
    "/filamentdb-import/execute",
    response_model=FilamentDBImportResultResponse,
)
async def filamentdb_execute(
    body: FilamentDBImportRequest,
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """FilamentDB-Import ausfuehren."""
    await _require_filamentdb_active(db)
    # Validate spool_detail_target
    valid_targets = ("filament", "manufacturer", "both")
    if body.spool_detail_target not in valid_targets:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "invalid_target",
                "message": f"spool_detail_target muss einer von {valid_targets} sein",
            },
        )

    service = FilamentDBImportService(db)
    try:
        result = await service.execute(
            body.spool_detail_target,
            manufacturer_ids=body.manufacturer_ids,
            filament_ids=body.filament_ids,
            update_filament_ids=body.update_filament_ids,
            skip_fuzzy_ids=body.skip_fuzzy_ids,
            snapshot_id=body.snapshot_id,
        )
        await _publish_import_events(result)
        return result
    except FilamentDBImportError as e:
        logger.warning("FilamentDB Import Execution Error: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": e.code, "message": str(e)},
        )
    except Exception as e:
        return _filamentdb_internal_error(e, "FilamentDB import execution")


# ------------------------------------------------------------------ #
#  Killswitch – Alle Daten ausser Users/Auth/RBAC loeschen
# ------------------------------------------------------------------ #


class KillswitchResponse(BaseModel):
    message: str
    deleted: dict[str, int]


@router.delete("/killswitch", response_model=KillswitchResponse)
async def killswitch(
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """Alle Spulen, Filamente, Hersteller, Farben, Standorte, Drucker
    und zugehoerige Events/Logs loeschen.

    Benutzer, Rollen, Berechtigungen, Devices und Plugins bleiben erhalten.
    Spool-Statuses (Seed-Daten) bleiben ebenfalls erhalten.

    Erfordert Superadmin-Berechtigung (admin:plugins_manage).
    """
    if not principal.is_superadmin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "forbidden",
                "message": "Only superadmins can execute the killswitch",
            },
        )

    deleted: dict[str, int] = {}

    # Reihenfolge beachten: abhaengige Tabellen zuerst loeschen
    tables_in_order: list[tuple[str, type]] = [
        ("print_job_usages", PrintJobUsage),
        ("print_jobs", PrintJob),
        ("print_projects", PrintProject),
        ("printer_slot_events", PrinterSlotEvent),
        ("printer_slot_assignments", PrinterSlotAssignment),
        ("printer_slots", PrinterSlot),
        ("filament_printer_profiles", FilamentPrinterProfile),
        ("filament_printer_params", FilamentPrinterParam),
        ("filament_printer_initializations", FilamentPrinterInitialization),
        ("spool_printer_params", SpoolPrinterParam),
        ("printers", Printer),
        ("spool_events", SpoolEvent),
        ("inventory_snapshots", InventorySnapshot),
        ("spools", Spool),
        ("filament_ratings", FilamentRating),
        ("filament_colors", FilamentColor),
        ("filaments", Filament),
        ("colors", Color),
        ("manufacturers", Manufacturer),
        ("locations", Location),
    ]

    try:
        for table_name, model in tables_in_order:
            result = await db.execute(delete(model))
            deleted[table_name] = cast(CursorResult[Any], result).rowcount or 0

        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.exception("KILLSWITCH failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "killswitch_failed", "message": str(exc)},
        )

    total = sum(deleted.values())
    logger.warning(
        "KILLSWITCH executed by user %s – %d rows deleted across %d tables",
        principal.user_id,
        total,
        len([v for v in deleted.values() if v > 0]),
    )

    response_cache.clear()

    return KillswitchResponse(
        message=f"Killswitch executed. {total} rows deleted.",
        deleted=deleted,
    )


# ------------------------------------------------------------------ #
#  Backup / Restore Endpoints
# ------------------------------------------------------------------ #


class BackupPluginInfo(BaseModel):
    plugin_key: str
    version: str


class BackupMetadata(BaseModel):
    export_date: str
    app_version: str
    schema_version: str | None
    plugins: list[BackupPluginInfo] | None = None


class BackupImportResponse(BaseModel):
    message: str
    imported: dict[str, int]
    plugins_installed: list[str] | None = None
    plugins_warnings: list[str] | None = None


INVENTORY_BACKUP_TABLES: tuple[tuple[str, type[Any]], ...] = (
    ("manufacturers", Manufacturer),
    ("colors", Color),
    ("locations", Location),
    ("filaments", Filament),
    ("filament_colors", FilamentColor),
    ("filament_ratings", FilamentRating),
    ("system_extra_fields", SystemExtraField),
    ("printers", Printer),
    ("filament_printer_profiles", FilamentPrinterProfile),
    ("filament_printer_params", FilamentPrinterParam),
    ("filament_printer_initializations", FilamentPrinterInitialization),
    ("spools", Spool),
    ("spool_printer_params", SpoolPrinterParam),
    ("spool_events", SpoolEvent),
    ("inventory_snapshots", InventorySnapshot),
    ("printer_slots", PrinterSlot),
    ("printer_slot_assignments", PrinterSlotAssignment),
    ("printer_slot_events", PrinterSlotEvent),
    ("print_projects", PrintProject),
    ("print_jobs", PrintJob),
    ("print_job_usages", PrintJobUsage),
)

COMPLETE_BACKUP_TABLES: tuple[tuple[str, type[Any]], ...] = (
    ("spool_statuses", SpoolStatus),
    ("permissions", Permission),
    ("roles", Role),
    ("app_settings", AppSettings),
    ("users", User),
    ("user_roles", UserRole),
    ("user_permissions", UserPermission),
    ("role_permissions", RolePermission),
    ("oauth_identities", OAuthIdentity),
    ("user_api_keys", UserApiKey),
    ("user_sessions", UserSession),
    ("label_assets", LabelAsset),
    ("label_presets", LabelPreset),
    ("label_preset_assets", LabelPresetAsset),
    ("oidc_settings", OIDCSettings),
    ("oidc_auth_states", OIDCAuthState),
    ("devices", Device),
    ("installed_plugins", InstalledPlugin),
    *INVENTORY_BACKUP_TABLES,
)


def _serialize_row(row: Any) -> dict[str, Any]:
    """Serialize SQLAlchemy model instance to dict with JSON-compatible values."""
    result = {}
    mapper = sa_inspect(type(row))

    for attr in mapper.column_attrs:
        if isinstance(row, (Filament, Color)) and attr.key == "record_token":
            continue  # Restored records get fresh identity tokens, including on older hosts.
        if isinstance(row, AppSettings) and attr.key in ("support_key_enc", "news_stats_key_enc"):
            continue  # These keys never leave this installation.
        col = attr.columns[0]
        value = getattr(row, attr.key)

        if isinstance(value, date):  # datetime is a date subclass
            result[col.name] = value.isoformat()
        elif isinstance(value, bytes):
            result[col.name] = base64.b64encode(value).decode("ascii")
        else:
            result[col.name] = value

    return result


def _deserialize_row(
    model: type[Any], table_name: str, row_data: dict[str, Any]
) -> dict[str, Any]:
    mapper = sa_inspect(model)
    col_to_attr = {attr.columns[0].name: attr.key for attr in mapper.column_attrs}
    columns = {attr.columns[0].name: attr.columns[0] for attr in mapper.column_attrs}
    attr_data: dict[str, Any] = {}
    for col_name, value in row_data.items():
        attr_name = col_to_attr.get(col_name, col_name)
        column_type = getattr(columns.get(col_name), "type", None)
        if isinstance(value, str) and isinstance(column_type, LargeBinary):
            try:
                attr_data[attr_name] = base64.b64decode(value, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError(
                    f"Invalid base64 data for {table_name}.{col_name}"
                ) from exc
            continue
        is_datetime_column = isinstance(column_type, DateTime) or isinstance(
            getattr(column_type, "impl", None), DateTime
        )
        is_date_column = isinstance(column_type, Date) or isinstance(
            getattr(column_type, "impl", None), Date
        )
        if isinstance(value, str) and is_date_column:
            try:
                attr_data[attr_name] = date.fromisoformat(value)
            except ValueError:
                attr_data[attr_name] = value
        elif isinstance(value, str) and is_datetime_column:
            try:
                attr_data[attr_name] = datetime.fromisoformat(
                    value.replace("Z", "+00:00")
                )
            except (ValueError, AttributeError):
                attr_data[attr_name] = value
        else:
            attr_data[attr_name] = value
    return attr_data


async def _write_backup_file(
    db: DBSession,
    path: Path,
    *,
    kind: str,
    metadata: dict[str, Any],
    tables: tuple[tuple[str, type[Any]], ...],
    format: Literal["json", "jsonl", "auto"] = "jsonl",
) -> Path:
    """Write rows atomically to disk; auto falls back for oversized JSONL records."""
    if format == "auto":
        try:
            return await _write_backup_file(
                db, path, kind=kind, metadata=metadata, tables=tables, format="jsonl"
            )
        except BackupRecordTooLarge:
            pass
        return await _write_backup_file(
            db, path, kind=kind, metadata=metadata, tables=tables, format="json"
        )

    path = path.with_suffix(f".{format}")
    counts = {table_name: 0 for table_name, _model in tables}
    with atomic_binary_writer(path) as stream:
        if format == "jsonl":
            write_record(
                stream,
                {
                    "format": BACKUP_FORMAT,
                    "version": BACKUP_VERSION,
                    "kind": kind,
                    "metadata": metadata,
                },
            )
        else:
            stream.write(b'{"metadata":')
            write_json(stream, {**metadata, "kind": kind})
            stream.write(b',"data":{')
        for table_index, (table_name, model) in enumerate(tables):
            if format == "json":
                if table_index:
                    stream.write(b",")
                write_json(stream, table_name)
                stream.write(b":[")
            result = await db.stream(
                select(model)
                .options(undefer("*"))
                .execution_options(
                    yield_per=1 if model is LabelAsset else BACKUP_BATCH_ROWS
                )
            )
            try:
                async for row in result.scalars():
                    try:
                        if format == "jsonl":
                            write_record(
                                stream,
                                {"table": table_name, "row": _serialize_row(row)},
                            )
                        else:
                            if counts[table_name]:
                                stream.write(b",")
                            write_json(stream, _serialize_row(row))
                    except BackupRecordTooLarge as exc:
                        raise BackupRecordTooLarge(
                            f"Cannot export {table_name}: {exc}"
                        ) from exc
                    counts[table_name] += 1
            finally:
                await result.close()
            if format == "json":
                stream.write(b"]")
        if format == "jsonl":
            write_record(stream, {"end": True, "counts": counts})
        else:
            stream.write(b"}}")
    return path


class _BackupFileResponse(FileResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Also covers range rejection, failed sends, and task cancellation.
            Path(self.path).unlink(missing_ok=True)


def _temporary_backup_path() -> Path:
    descriptor, name = tempfile.mkstemp(suffix=".jsonl")
    os.close(descriptor)
    path = Path(name)
    path.unlink()
    return path


async def _get_schema_version(db: DBSession) -> str | None:
    """Get current Alembic schema version from alembic_version table."""
    try:
        result = await db.execute(text("SELECT version_num FROM alembic_version"))
        version = result.scalar_one_or_none()
        return version
    except SQLAlchemyError:
        return None


async def _backup_plugin_list(db: DBSession) -> list[BackupPluginInfo]:
    builtin_keys = {p["plugin_key"] for p in BUILTIN_PLUGINS}
    result = await db.scalars(
        select(InstalledPlugin).where(InstalledPlugin.installed_by.isnot(None))
    )
    return [
        BackupPluginInfo(plugin_key=p.plugin_key, version=p.version)
        for p in result
        if p.plugin_key not in builtin_keys and p.plugin_key not in DEPRECATED_PLUGINS
    ]


async def _write_backup_snapshot(
    db: DBSession,
    path: Path,
    kind: Literal["complete", "inventory"],
    format: Literal["json", "jsonl", "auto"],
    *,
    auto_backup: bool = False,
) -> Path:
    # Permission checks may already have opened a transaction in the request session.
    engine = db.bind.engine if isinstance(db.bind, AsyncConnection) else db.bind
    async with AsyncSession(engine) as snapshot:
        if snapshot.get_bind().dialect.name == "sqlite":
            # The SQLite driver's legacy transaction mode doesn't start a transaction for SELECT.
            await snapshot.execute(text("BEGIN"))
        else:
            await snapshot.connection(execution_options={"isolation_level": "REPEATABLE READ"})

        plugins = None
        if kind == "complete" and not auto_backup:
            plugins = await _backup_plugin_list(snapshot) or None
        metadata = BackupMetadata(
            export_date=datetime.now(UTC).isoformat(),
            app_version=_read_installed_version(),
            schema_version=await _get_schema_version(snapshot),
            plugins=plugins,
        ).model_dump(exclude={"plugins"} if auto_backup else None)
        if auto_backup:
            metadata["auto_backup"] = True
        tables = COMPLETE_BACKUP_TABLES if kind == "complete" else INVENTORY_BACKUP_TABLES
        return await _write_backup_file(
            snapshot, path, kind=kind, metadata=metadata, tables=tables, format=format
        )


@router.get("/backup/export")
async def export_backup(
    db: DBSession,
    principal: PluginManagementPrincipal,
    format: Literal["json", "jsonl", "auto"] = "json",
):
    """Export complete database backup as JSON.

    Exports all tables including users, passwords, sessions, API keys,
    roles, devices, plugins, and all domain data.

    WARNING: Contains sensitive data (password hashes, API keys, secrets).
    Store securely!
    """
    if not principal.is_superadmin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "forbidden",
                "message": "Only superadmins can export backups",
            },
        )

    logger.info(f"Starting backup export by user {principal.user_id}")

    timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    path = _temporary_backup_path()
    try:
        path = await _write_backup_snapshot(db, path, "complete", format)
    except BaseException:
        path.unlink(missing_ok=True)
        raise

    logger.info(f"Backup export completed by user {principal.user_id}")
    return _BackupFileResponse(
        path,
        media_type=(
            "application/x-ndjson" if path.suffix == ".jsonl" else "application/json"
        ),
        filename=f"filaman_backup_{timestamp}{path.suffix}",
    )


@router.get("/backup/export-inventory")
async def export_inventory_backup(
    db: DBSession,
    principal: PluginManagementPrincipal,
    format: Literal["json", "jsonl", "auto"] = "json",
):
    """Export inventory data only (no users, auth, devices, plugins).

    Exports: manufacturers, colors, locations, filaments, spools, printers,
    ratings, events, and all related domain data.

    Does NOT export: users, passwords, API keys, sessions, roles, permissions,
    devices, plugins, OIDC settings.

    Safe to share between instances.
    """
    logger.info(f"Starting inventory backup export by user {principal.user_id}")

    timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    path = _temporary_backup_path()
    try:
        path = await _write_backup_snapshot(db, path, "inventory", format)
    except BaseException:
        path.unlink(missing_ok=True)
        raise

    logger.info(f"Inventory backup export completed by user {principal.user_id}")
    return _BackupFileResponse(
        path,
        media_type=(
            "application/x-ndjson" if path.suffix == ".jsonl" else "application/json"
        ),
        filename=f"filaman_inventory_{timestamp}{path.suffix}",
    )


async def _create_auto_backup(db: DBSession) -> Path:
    """Create automatic backup before import/restore operations."""
    backup_dir = _get_backup_dir()
    backup_dir.mkdir(parents=True, exist_ok=True)

    backup_path = backup_dir / unique_backup_name("auto_backup_before_import", "jsonl")
    backup_path = await _write_backup_snapshot(db, backup_path, "complete", "auto", auto_backup=True)

    logger.info(f"Auto-backup created: {backup_path}")
    return backup_path


async def _delete_all_data(db: DBSession) -> dict[str, int]:
    """Delete all data from all tables in reverse dependency order."""
    deleted = {}

    for table_name, model in reversed(COMPLETE_BACKUP_TABLES):
        result = await db.execute(delete(model))
        deleted[table_name] = cast(CursorResult[Any], result).rowcount or 0
        logger.info(f"Deleted {deleted[table_name]} rows from {table_name}")

    return deleted


async def _delete_inventory_data(db: DBSession) -> dict[str, int]:
    """Delete only inventory/domain data (preserve users, auth, devices, plugins)."""
    deleted = {}

    for table_name, model in reversed(INVENTORY_BACKUP_TABLES):
        result = await db.execute(delete(model))
        deleted[table_name] = cast(CursorResult[Any], result).rowcount or 0
        logger.info(f"Deleted {deleted[table_name]} inventory rows from {table_name}")

    return deleted


async def _import_inventory_data(
    db: DBSession, data: Mapping[str, Any]
) -> dict[str, int]:
    """Import only inventory/domain data."""
    return await _import_mapping_data(db, data, INVENTORY_BACKUP_TABLES)


async def _import_backup_row(
    db: DBSession,
    table_name: str,
    model: type[Any],
    row_data: Mapping[str, Any],
) -> None:
    attr_data = _deserialize_row(model, table_name, dict(row_data))

    if model is AppSettings:
        # ID and support key are one pair and belong to this installation, not to the backup.
        attr_data.pop("support_key_enc", None)
        attr_data.pop("news_stats_key_enc", None)
        attr_data.pop("instance_id", None)
    if model is LabelPreset and isinstance(attr_data.get("name"), str):
        attr_data["name"] = normalize_label_preset_name(attr_data["name"])
        attr_data["name_key"] = label_preset_name_key(attr_data["name"])
        attr_data["data"] = convert_label_preset_data(attr_data.get("data"), attr_data.get("preset_type"))
    elif model is LabelAsset:
        canonical = await run_in_threadpool(
            validate_canonical_label_image, attr_data.get("content", b"")
        )
        if (
            canonical.sha256 != attr_data.get("sha256")
            or canonical.byte_size != attr_data.get("byte_size")
            or canonical.width != attr_data.get("width")
            or canonical.height != attr_data.get("height")
            or attr_data.get("media_type") != "image/png"
        ):
            raise ValueError("Invalid canonical label image in backup")
    elif model is LabelPresetAsset:
        preset_id = attr_data.get("preset_id")
        asset_id = attr_data.get("asset_id")
        preset = await db.get(LabelPreset, preset_id)
        asset = await db.get(LabelAsset, asset_id)
        if (
            preset is None
            or asset is None
            or preset.user_id != attr_data.get("user_id")
            or asset.user_id != attr_data.get("user_id")
        ):
            raise ValueError("Invalid label image reference in backup")
        if preset.data.get("version") != 2:
            db.add(model(**attr_data))
        return

    if model is InstalledPlugin and not attr_data.get("icon"):
        builtin = next((p for p in BUILTIN_PLUGINS if p["plugin_key"] == attr_data.get("plugin_key")), None)
        if builtin:
            attr_data["icon"] = builtin.get("icon")

    instance = model(**attr_data)
    db.add(instance)


async def _finish_backup_import(
    db: DBSession, imported: dict[str, int]
) -> dict[str, int]:
    if "label_preset_assets" not in imported:
        return imported

    last_id: int | None = None
    while True:
        query = select(LabelPreset).order_by(LabelPreset.id).limit(BACKUP_BATCH_ROWS)
        if last_id is not None:
            query = query.where(LabelPreset.id > last_id)
        presets = list((await db.scalars(query)).all())
        if not presets:
            break
        for preset in presets:
            if preset.data.get("version") != 2:
                continue
            asset_ids = extract_label_asset_ids(preset.data)
            await set_label_preset_asset_references(db, preset, asset_ids)
        last_id = presets[-1].id
    await db.flush()
    imported["label_preset_assets"] = await db.scalar(
        select(func.count()).select_from(LabelPresetAsset)
    ) or 0
    return imported


async def _import_mapping_data(
    db: DBSession,
    data: Mapping[str, Any],
    tables: tuple[tuple[str, type[Any]], ...],
) -> dict[str, int]:
    imported = {table_name: 0 for table_name, _model in tables}
    for table_name, model in tables:
        source = data.get(table_name, [])
        if isinstance(source, io.IOBase):
            rows = (json.loads(line) for line in source)
        elif isinstance(source, list):
            rows = iter(source)
        else:
            raise BackupStreamError(f"Backup table {table_name} must be a list")
        count = 0
        for count, row_data in enumerate(rows, start=1):
            if not isinstance(row_data, Mapping):
                raise BackupStreamError(
                    f"Backup row for {table_name} must be an object"
                )
            await _import_backup_row(db, table_name, model, row_data)
            if model is LabelAsset or count % BACKUP_BATCH_ROWS == 0:
                await db.flush()
        if count:
            await db.flush()
            logger.info("Imported %d rows into %s", count, table_name)
        imported[table_name] = count
    return await _finish_backup_import(db, imported)


async def _import_all_data(
    db: DBSession, data: Mapping[str, Any]
) -> dict[str, int]:
    """Import all data in dependency order."""
    return await _import_mapping_data(db, data, COMPLETE_BACKUP_TABLES)


def _read_jsonl_header(
    stream: BinaryIO, expected_kind: Literal["complete", "inventory"]
) -> dict[str, Any]:
    header = read_record(stream)
    if (
        header is None
        or set(header) != {"format", "version", "kind", "metadata"}
        or header.get("format") != BACKUP_FORMAT
        or header.get("version") != BACKUP_VERSION
        or header.get("kind") != expected_kind
        or not isinstance(header.get("metadata"), dict)
    ):
        raise BackupStreamError("Invalid backup header")
    return header["metadata"]


async def _import_jsonl_data(
    db: DBSession,
    stream: BinaryIO,
    *,
    expected_kind: Literal["complete", "inventory"],
    tables: tuple[tuple[str, type[Any]], ...],
) -> tuple[dict[str, int], dict[str, Any]]:
    metadata = _read_jsonl_header(stream, expected_kind)
    positions = {table_name: index for index, (table_name, _model) in enumerate(tables)}
    models = dict(tables)
    imported = {table_name: 0 for table_name, _model in tables}
    current_position = -1

    while (record := read_record(stream)) is not None:
        if record.get("end") is True:
            counts = record.get("counts")
            # Older JSONL backups predate the optional initialization table.
            if (
                isinstance(counts, dict)
                and imported.get("filament_printer_initializations") == 0
                and "filament_printer_initializations" not in counts
            ):
                counts = {**counts, "filament_printer_initializations": 0}
            if (
                set(record) != {"end", "counts"}
                or counts != imported
            ):
                raise BackupStreamError("Backup footer counts do not match")
            if read_record(stream) is not None:
                raise BackupStreamError("Backup contains data after its footer")
            if current_position >= 0:
                await db.flush()
            return await _finish_backup_import(db, imported), metadata

        if set(record) != {"table", "row"} or not isinstance(record.get("row"), dict):
            raise BackupStreamError("Invalid backup row record")
        table_name = record.get("table")
        if not isinstance(table_name, str) or table_name not in positions:
            raise BackupStreamError("Backup contains an unknown table")
        position = positions[table_name]
        if position < current_position:
            raise BackupStreamError("Backup tables are out of order")
        if position > current_position:
            if current_position >= 0:
                await db.flush()
            current_position = position
        await _import_backup_row(db, table_name, models[table_name], record["row"])
        imported[table_name] += 1
        if (
            models[table_name] is LabelAsset
            or imported[table_name] % BACKUP_BATCH_ROWS == 0
        ):
            await db.flush()

    raise BackupStreamError("Backup footer is missing")


async def _reinstall_plugins_from_backup(
    request: Request,
    db: DBSession,
    plugins: list[BackupPluginInfo],
    installed_by: int,
) -> tuple[list[str], list[str]]:
    """Reinstall user-installed plugins from backup via the plugin registry.

    Downloads and installs plugins that were listed in the backup metadata.
    Skips builtin and deprecated plugins.

    Returns:
        Tuple of (installed plugin messages, warning messages).
    """
    builtin_keys = {p["plugin_key"] for p in BUILTIN_PLUGINS}
    deprecated_keys = set(DEPRECATED_PLUGINS)

    # Filter to only installable plugins
    to_install = [
        p
        for p in plugins
        if p.plugin_key not in builtin_keys and p.plugin_key not in deprecated_keys
    ]

    if not to_install:
        return [], []

    installed: list[str] = []
    warnings: list[str] = []

    # Fetch available plugins from registry
    try:
        available = await fetch_catalog()
    except Exception as exc:  # noqa: BLE001 — plugin downloads are optional after restore.
        logger.warning("Plugin-Registry nicht erreichbar: %s", exc)
        for p in to_install:
            warnings.append(
                f"Plugin '{p.plugin_key}' konnte nicht installiert werden "
                f"(Registry nicht erreichbar)"
            )
        return installed, warnings

    service = PluginInstallService(db)
    reload_workers = worker_reload_available()

    async def activate(plugin: InstalledPlugin, previous_type: str | None) -> None:
        printers = await _active_plugin_printers(db, plugin.driver_key) if plugin.is_active else []
        await _activate_plugin_locally(request, plugin, printers, previous_type)
        await _activate_recovered_plugins(request, db, await _recovered_plugins(db, service))

    core_version = _read_installed_version()
    for plugin_info in to_install:
        key = plugin_info.plugin_key
        registry_entry = available.get(key)

        if not registry_entry:
            warnings.append(f"Plugin '{key}' ist nicht in der Registry verfuegbar")
            continue

        if (
            not _is_compatible(registry_entry, core_version)
            or version_key(registry_entry.version) < version_key(plugin_info.version)
        ):
            warnings.append(f"Plugin '{key}': no compatible catalog release at or above {plugin_info.version}")
            continue

        try:
            plugin, _ = await service.install_from_zip(
                zip_data=await fetch_verified_zip(registry_entry),
                installed_by=installed_by,
                expected_release=(registry_entry.plugin_key, registry_entry.version),
                after_install=None if reload_workers else activate,
                backup_restore_locked=True,
            )
            installed.append(f"Plugin '{plugin.name}' v{plugin.version} installiert")
            logger.info(
                "Backup-Import: Plugin '%s' v%s aus Registry installiert",
                plugin.name,
                plugin.version,
            )
        except (PluginInstallError, OSError, SQLAlchemyError) as exc:
            await db.rollback()
            reason = str(exc) if isinstance(exc, PluginInstallError) else "Could not save plugin files or metadata"
            warnings.append(f"Plugin '{key}': Installation fehlgeschlagen ({reason})")
            logger.warning(
                "Backup-Import: Plugin '%s' konnte nicht installiert werden: %s",
                key,
                exc,
            )

    if installed and reload_workers and not request_worker_reload():
        warnings.append("Restart FilaMan to activate the restored plugins.")
    return installed, warnings


_BACKUP_CONTENT_TYPES = {
    "application/json",
    "application/x-ndjson",
    "application/jsonl",
    "text/plain",
    "application/octet-stream",
}


@asynccontextmanager
async def _prepare_backup_upload(
    file: UploadFile, expected_kind: Literal["complete", "inventory"]
) -> AsyncIterator[tuple[Literal["jsonl", "legacy-json"], dict[str, Any], dict[str, BinaryIO] | None]]:
    await file.seek(0)
    backup_format = detect_backup_format(file.file)
    if backup_format == "jsonl":
        metadata = _read_jsonl_header(file.file, expected_kind)
        await file.seek(0)
        yield backup_format, metadata, None
        return

    tables = COMPLETE_BACKUP_TABLES if expected_kind == "complete" else INVENTORY_BACKUP_TABLES
    with ExitStack() as stack:
        metadata, data = await run_in_threadpool(
            stack.enter_context,
            read_legacy_backup(file.file, {name for name, _model in tables}),
        )
        if expected_kind == "complete" and (
            metadata.get("kind", "complete") != "complete"
            or not {"users", "roles", "permissions", "spool_statuses"}.issubset(data)
        ):
            raise BackupStreamError("A full restore requires a complete database backup")
        yield backup_format, metadata, data


def _invalid_backup_error(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail={
            "code": "invalid_json" if isinstance(exc, LegacyBackupJSONError) else "invalid_backup_structure",
            "message": str(exc),
        },
    )


def _backup_restore_busy() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": "plugin_mutation_in_progress",
            "message": "A plugin change or another backup restore is in progress. Try again.",
        },
    )


@router.post("/backup/import", response_model=BackupImportResponse)
async def import_backup(
    request: Request,
    db: DBSession,
    file: Annotated[UploadFile, File()],
    principal: PluginManagementPrincipal,
):
    """Import complete database backup from JSON.

    WARNING: This will DELETE ALL EXISTING DATA and replace it with the backup.
    An automatic backup of current data will be created before import.

    Only superadmins can perform this operation.
    """
    if not principal.is_superadmin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "forbidden",
                "message": "Only superadmins can import backups",
            },
        )

    if (file.content_type or "").partition(";")[0].strip().lower() not in _BACKUP_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "invalid_content_type",
                "message": f"Expected backup file, received: {file.content_type}",
            },
        )

    async with AsyncExitStack() as stack:
        try:
            backup_format, backup_metadata, legacy_data = await stack.enter_async_context(
                _prepare_backup_upload(file, "complete")
            )
        except BackupStreamError as exc:
            raise _invalid_backup_error(exc) from exc

        raw_plugins = backup_metadata.get("plugins")
        try:
            plugin_list = [BackupPluginInfo(**item) for item in raw_plugins or []]
        except (TypeError, ValueError) as exc:
            raise _invalid_backup_error(
                BackupStreamError("Invalid plugin metadata")
            ) from exc

        logger.info(f"Starting backup import by user {principal.user_id}")
        logger.info(f"Backup metadata: {backup_metadata}")

        try:
            # Hold the restore lock through recovery so another restore cannot replace this snapshot mid-install.
            stack.enter_context(plugin_restore_lock())
            # Step 1: Create automatic backup of current data
            auto_backup_path = await _create_auto_backup(db)
            logger.info(f"Auto-backup created at: {auto_backup_path}")

            # A backup must never change this installation's ID or support key.
            previous_instance_id = await db.scalar(
                select(AppSettings.instance_id).where(AppSettings.id == 1)
            )
            previous_support_key = await db.scalar(
                select(AppSettings.support_key_enc).where(AppSettings.id == 1)
            )

            previous_news_stats_key = await db.scalar(
                select(AppSettings.news_stats_key_enc).where(AppSettings.id == 1)
            )

            # Drop ORM objects whose IDs the restore can replace.
            db.expunge_all()

            # For SQLite: defer FK constraint checks until COMMIT so that
            # INSERT order within a single flush does not matter.  This
            # PRAGMA *can* be set inside a transaction (unlike foreign_keys).
            if settings.database_url.startswith("sqlite"):
                await db.execute(text("PRAGMA defer_foreign_keys = ON"))

            # Step 2: Delete all existing data. Local support tickets belong to the old
            # user ids and are not part of a backup, so they are dropped with the users.
            support_files = await support_service.purge_all_local(db)
            await db.execute(delete(NewsRead))  # read marks belong to the old user ids
            await db.execute(delete(NewsReport))  # counter reports are local to this installation
            deleted = await _delete_all_data(db)
            logger.info(f"Deleted data: {deleted}")

            # Step 3: Import new data
            if backup_format == "jsonl":
                file.file.seek(0)
                imported, backup_metadata = await _import_jsonl_data(
                    db,
                    file.file,
                    expected_kind="complete",
                    tables=COMPLETE_BACKUP_TABLES,
                )
            else:
                assert legacy_data is not None
                imported = await _import_all_data(db, legacy_data)
            logger.info(f"Imported data: {imported}")

            # Keep this installation's ID and support key together, in the same transaction.
            own_identity = {
                "instance_id": previous_instance_id, "support_key_enc": previous_support_key,
                "news_stats_key_enc": previous_news_stats_key,
            }
            kept = await db.execute(
                update(AppSettings).where(AppSettings.id == 1).values(**own_identity)
            )
            if kept.rowcount == 0:
                db.add(AppSettings(id=1, **own_identity))

            # Commit transaction (deferred FK constraints checked here)
            await db.commit()

            logger.info(f"Backup import completed successfully by user {principal.user_id}")

            try:
                await load_instance_id(db, preferred=previous_instance_id)
            except Exception as exc:  # noqa: BLE001 — the backup is already committed.
                await db.rollback()
                logger.warning("Could not reload the instance ID (%s)", type(exc).__name__)
            await support_service.remove_files(support_files)

            response_cache.clear()
            _invalidate_version_cache()

            # Step 4: Reinstall user-installed plugins from backup
            plugins_installed = None
            plugins_warnings = None
            if plugin_list or imported.get("installed_plugins"):
                try:
                    # Automatic backups and older exports may have plugin rows without a header list.
                    if not plugin_list:
                        plugin_list = await _backup_plugin_list(db)
                    plugins_installed, plugins_warnings = await _reinstall_plugins_from_backup(
                        request, db, plugin_list, principal.user_id
                    )
                except Exception as exc:  # noqa: BLE001 — the backup is already committed.
                    await db.rollback()
                    logger.warning("Plugin reinstall after restore failed (%s)", type(exc).__name__)
                    plugins_warnings = ["Backup restored. Some plugins could not be reinstalled."]
                if plugins_installed:
                    logger.info(
                        "Backup-Import: %d Plugin(s) installiert",
                        len(plugins_installed),
                    )
                if plugins_warnings:
                    logger.warning(
                        "Backup-Import: %d Plugin-Warnung(en)",
                        len(plugins_warnings),
                    )

            return BackupImportResponse(
                message=f"Backup imported successfully. Auto-backup created at: {auto_backup_path.name}",
                imported=imported,
                plugins_installed=plugins_installed or None,
                plugins_warnings=plugins_warnings or None,
            )

        except asyncio.CancelledError:
            await db.rollback()
            raise
        except FileLockBusy as exc:
            await db.rollback()
            raise _backup_restore_busy() from exc
        except (BackupStreamError, ValueError) as exc:
            await db.rollback()
            logger.warning("Backup import rejected: %s", exc)
            raise _invalid_backup_error(exc) from exc
        except Exception as exc:  # noqa: BLE001 — rollback any failure without logging sensitive backup values.
            await db.rollback()
            logger.error("Backup import failed (%s)", type(exc).__name__)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "code": "import_failed",
                    "message": "Import failed",
                },
            )


@router.post("/backup/import-inventory", response_model=BackupImportResponse)
async def import_inventory_backup(
    db: DBSession,
    file: Annotated[UploadFile, File()],
    principal: PluginManagementPrincipal,
):
    """Import inventory data only (preserves users, auth, devices, plugins).

    Imports: manufacturers, colors, locations, filaments, spools, printers,
    and all related domain data.

    Does NOT import/affect: users, passwords, sessions, roles, permissions,
    devices, plugins, OIDC settings.

    An automatic backup will be created before import.
    """
    if (file.content_type or "").partition(";")[0].strip().lower() not in _BACKUP_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "invalid_content_type",
                "message": f"Expected backup file, received: {file.content_type}",
            },
        )

    async with AsyncExitStack() as stack:
        try:
            backup_format, backup_metadata, legacy_data = await stack.enter_async_context(
                _prepare_backup_upload(file, "inventory")
            )
        except BackupStreamError as exc:
            raise _invalid_backup_error(exc) from exc

        logger.info(f"Starting inventory backup import by user {principal.user_id}")
        logger.info(f"Backup metadata: {backup_metadata}")

        try:
            auto_backup_path = await _create_auto_backup(db)
            logger.info(f"Auto-backup created at: {auto_backup_path}")

            # Drop ORM objects whose IDs the restore can replace.
            db.expunge_all()

            # For SQLite: defer FK constraint checks until COMMIT
            if settings.database_url.startswith("sqlite"):
                await db.execute(text("PRAGMA defer_foreign_keys = ON"))

            deleted = await _delete_inventory_data(db)
            logger.info(f"Deleted inventory data: {deleted}")

            if backup_format == "jsonl":
                file.file.seek(0)
                imported, _metadata = await _import_jsonl_data(
                    db,
                    file.file,
                    expected_kind="inventory",
                    tables=INVENTORY_BACKUP_TABLES,
                )
            else:
                assert legacy_data is not None
                imported = await _import_inventory_data(db, legacy_data)
            logger.info(f"Imported inventory data: {imported}")

            await db.commit()

            logger.info(
                f"Inventory backup import completed successfully by user {principal.user_id}"
            )

            response_cache.clear()

            return BackupImportResponse(
                message=f"Inventory backup imported successfully. Auto-backup created at: {auto_backup_path.name}",
                imported=imported,
            )

        except (BackupStreamError, ValueError) as exc:
            await db.rollback()
            logger.warning("Inventory backup import rejected: %s", exc)
            raise _invalid_backup_error(exc) from exc
        except Exception as exc:  # noqa: BLE001 — rollback any failure without logging sensitive backup values.
            await db.rollback()
            logger.error("Inventory backup import failed (%s)", type(exc).__name__)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "code": "import_failed",
                    "message": "Import failed",
                },
            )


# ------------------------------------------------------------------ #
#  SQLite Backup List & Restore
# ------------------------------------------------------------------ #


def _get_backup_dir() -> Path:
    """Backup-Verzeichnis ermitteln (env BACKUP_DIR oder Standard)."""
    return Path(os.environ.get("BACKUP_DIR") or "/app/data/backups")


def _get_db_path() -> Path | None:
    """SQLite-Datenbankpfad aus DATABASE_URL extrahieren. None bei Nicht-SQLite."""
    return sqlite_database_path(settings.database_url)


class SqliteBackupEntry(BaseModel):
    filename: str
    size_bytes: int
    created_at: str


class SqliteBackupListResponse(BaseModel):
    is_sqlite: bool
    backup_dir: str
    backups: list[SqliteBackupEntry]


class SqliteRestoreRequest(BaseModel):
    filename: str


class SqliteRestoreResponse(BaseModel):
    message: str
    restored_file: str
    auto_backup: str


@router.get("/backup/sqlite-list", response_model=SqliteBackupListResponse)
async def list_sqlite_backups(
    principal: PluginManagementPrincipal,
):
    """Vorhandene SQLite-Backup-Dateien auflisten."""
    if not principal.is_superadmin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "forbidden",
                "message": "Only superadmins can list backups",
            },
        )

    db_path = _get_db_path()
    if db_path is None:
        return SqliteBackupListResponse(is_sqlite=False, backup_dir="", backups=[])

    backup_dir = _get_backup_dir()
    if not backup_dir.is_dir():
        return SqliteBackupListResponse(
            is_sqlite=True, backup_dir=str(backup_dir), backups=[]
        )

    entries: list[SqliteBackupEntry] = []
    for f in sorted(backup_dir.glob("*.db"), reverse=True):
        stat = f.stat()
        entries.append(
            SqliteBackupEntry(
                filename=f.name,
                size_bytes=stat.st_size,
                created_at=datetime.fromtimestamp(
                    stat.st_mtime, tz=UTC
                ).isoformat(),
            )
        )

    return SqliteBackupListResponse(
        is_sqlite=True, backup_dir=str(backup_dir), backups=entries
    )


@router.post("/backup/sqlite-restore", response_model=SqliteRestoreResponse)
async def restore_sqlite_backup(
    body: SqliteRestoreRequest,
    db: DBSession,
    principal: PluginManagementPrincipal,
):
    """SQLite-Backup wiederherstellen.

    Erstellt zuerst ein Auto-Backup, schliesst dann alle DB-Verbindungen
    und stellt den Snapshot ueber die SQLite-Backup-API wieder her.
    """
    if not principal.is_superadmin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "forbidden",
                "message": "Only superadmins can restore backups",
            },
        )

    db_path = _get_db_path()
    if db_path is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "not_sqlite",
                "message": "SQLite restore is only available for SQLite databases",
            },
        )

    safe_name = re.match(r"^[\w.\-]+$", body.filename)
    if not safe_name or ".." in body.filename:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_filename", "message": "Invalid backup filename"},
        )

    backup_dir = _get_backup_dir()
    backup_file = backup_dir / body.filename

    if not backup_file.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "backup_not_found",
                "message": f"Backup file '{body.filename}' not found",
            },
        )

    logger.info(
        "SQLite restore requested by user %s: %s", principal.user_id, body.filename
    )

    try:
        with plugin_restore_lock():
            backup_dir.mkdir(parents=True, exist_ok=True)
            try:
                await asyncio.to_thread(validate_restore_source, backup_file)
            except (ValueError, sqlite3.DatabaseError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail={"code": "invalid_backup", "message": "Select a valid FilaMan SQLite backup"},
                ) from exc
            auto_backup_name = unique_backup_name("auto_before_restore", "db")
            auto_backup_path = backup_dir / auto_backup_name

            async def restore() -> None:
                await asyncio.to_thread(write_sqlite_snapshot, db_path, auto_backup_path)
                logger.info("Auto-backup created before restore: %s", auto_backup_path)

                from app.core.database import engine

                await db.close()
                await engine.dispose()
                await asyncio.to_thread(copy_sqlite_database, backup_file, db_path)
                response_cache.clear()
                logger.info("SQLite database restored from: %s", backup_file)

            await finish_on_cancel(restore())

    except HTTPException:
        raise
    except FileLockBusy as exc:
        raise _backup_restore_busy() from exc
    except Exception as exc:
        logger.exception("SQLite restore failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "restore_failed", "message": f"Restore failed: {exc}"},
        )

    return SqliteRestoreResponse(
        message=f"Database restored from '{body.filename}'. Please reload the application.",
        restored_file=body.filename,
        auto_backup=auto_backup_name,
    )


@router.delete("/backup/sqlite/{filename}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_sqlite_backup(
    filename: str,
    principal: PluginManagementPrincipal,
):
    """Einzelne SQLite-Backup-Datei loeschen."""
    if not principal.is_superadmin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "forbidden",
                "message": "Only superadmins can delete backups",
            },
        )

    safe_name = re.match(r"^[\w.\-]+$", filename)
    if not safe_name or ".." in filename:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_filename", "message": "Invalid backup filename"},
        )

    backup_file = _get_backup_dir() / filename

    if not backup_file.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "backup_not_found",
                "message": f"Backup file '{filename}' not found",
            },
        )

    backup_file.unlink()
    logger.info("SQLite backup deleted by user %s: %s", principal.user_id, filename)
