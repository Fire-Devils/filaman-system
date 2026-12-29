import asyncio
import fcntl
import json as _json
import os
import re
import tempfile
import time
from contextlib import AsyncExitStack, asynccontextmanager
from math import isfinite
from pathlib import Path
from typing import TextIO

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from sqlalchemy import select, text
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.auth import router as auth_router
from app.api.auth_oidc import router as auth_oidc_router
from app.api.deps import DBSession
from app.api.mcp_server import router as mcp_router
from app.api.v1.router import api_router, mount_deferred_plugin_routers
from app.core.async_tasks import finish_on_cancel
from app.core.config import MANUFACTURER_LOGO_DIR, settings
from app.core.database import async_session_maker
from app.core.event_bus import event_bus
from app.core.fdb_http import load_instance_id
from app.core.logging_config import setup_logging
from app.core.middleware import AuthMiddleware, CsrfMiddleware, RequestIdMiddleware
from app.core.primary_socket import serve_primary_socket
from app.core.seeds import run_all_seeds
from app.core.shared_health import shared_display_store, shared_health_store
from app.core.worker_reload import worker_is_draining
from app.models.plugin import InstalledPlugin
from app.plugins.manager import plugin_manager
from app.services.plugin_service import (
    PLUGINS_DIR,
    is_integration_slug,
    provision_installed_plugin_dependencies,
)

setup_logging()
logger = __import__("logging").getLogger(__name__)

# ---------------------------------------------------------------------------
# Startup guard – ensures seeds and plugin-start run only once across all
# Gunicorn workers.  Uses an exclusive file lock so only the first worker
# executes these tasks; the others skip them.
# ---------------------------------------------------------------------------
_STARTUP_LOCK_PATH = Path(tempfile.gettempdir()) / "filaman-startup.lock"
_is_primary = False
_lock_fd: TextIO | None = None
_primary_socket = AsyncExitStack()
_DISPLAY_REFRESH_INTERVAL = 15
_WATCHDOG_INTERVAL = 60  # seconds
_TAKEOVER_INTERVAL = 1  # seconds
_FIRMWARE_IMPORT_FIRST_DELAY = 5 * 60
_FIRMWARE_IMPORT_INTERVAL = 6 * 60 * 60
_FILAMENTDB_CONTRIB_INTERVAL = 30 * 60
_SUPPORT_SYNC_INTERVAL = 60 * 60
_INVENTORY_SNAPSHOT_INTERVAL = 60 * 60
_LABEL_ASSET_CLEANUP_INTERVAL = 24 * 60 * 60
_LABEL_ASSET_REQUEST_BYTES = 6 * 1024 * 1024
_next_label_asset_cleanup = 0.0


def _label_asset_request_too_large_response() -> JSONResponse:
    return JSONResponse(
        status_code=413,
        content={
            "detail": {
                "code": "request_too_large",
                "message": "Label image request cannot exceed 6 MiB",
            }
        },
    )


_SUPPORT_REQUEST_BYTES = 10 * 1024 * 1024
_SUPPORT_UPLOAD_PATH = re.compile(r"^/api/v1/support/tickets(?:/[^/]+/messages)?/?$")


def _body_limit(path: str) -> int | None:
    """Upload routes whose body is limited before the form is parsed."""
    if path == "/api/v1/me/label-assets":
        return _LABEL_ASSET_REQUEST_BYTES
    if _SUPPORT_UPLOAD_PATH.match(path):
        return _SUPPORT_REQUEST_BYTES
    return None


def _request_too_large_response(path: str) -> JSONResponse:
    if path == "/api/v1/me/label-assets":
        return _label_asset_request_too_large_response()
    return JSONResponse(
        status_code=413,
        content={"detail": {"code": "request_too_large", "message": "The request is too large"}},
    )


class _UploadBodyLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or (limit := _body_limit(scope["path"])) is None
        ):
            await self.app(scope, receive, send)
            return

        content_length = dict(scope["headers"]).get(b"content-length", b"")
        if content_length.isdigit():
            if int(content_length) > limit:
                await _request_too_large_response(scope["path"])(
                    scope, receive, send
                )
                return
            await self.app(scope, receive, send)
            return

        received = 0
        messages: list[Message] = []
        while True:
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    await _request_too_large_response(scope["path"])(
                        scope, receive, send
                    )
                    return
            messages.append(message)
            if message["type"] == "http.disconnect" or not message.get(
                "more_body", False
            ):
                break

        replay = iter(messages)

        async def replay_receive() -> Message:
            return next(replay, {
                "type": "http.request",
                "body": b"",
                "more_body": False,
            })

        await self.app(scope, replay_receive, send)


def run_migrations() -> None:
    """Alembic-Migrationen programmatisch ausfuehren (upgrade head).

    Wird synchron ausgefuehrt. Dank der Anpassung in env.py wird dabei
    automatisch ein synchroner DB-Treiber verwendet, auch wenn die App
    asynchron konfiguriert ist.
    """
    from alembic import command
    from alembic.config import Config

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option(
        "script_location",
        str(__import__("pathlib").Path(__file__).resolve().parent.parent / "alembic"),
    )
    # Wir muessen hier nichts mehr an der URL drehen, das macht env.py jetzt selbst.

    command.upgrade(alembic_cfg, "head")


# ---------------------------------------------------------------------------
# Driver watchdog – runs in every Gunicorn worker as a background task.
#
# Primary worker:  periodically checks driver health and restarts dead
#                  drivers or starts missing ones.
# Secondary workers: periodically try to acquire the startup lock.  If they
#                    succeed the previous primary is gone and they take over
#                    driver management.
# ---------------------------------------------------------------------------
async def _driver_watchdog() -> None:
    """Background task: monitors driver health and handles primary failover."""
    if _is_primary:
        # Delay maintenance while the freshly started drivers connect.
        await asyncio.sleep(30)

    while True:
        try:
            if _is_primary:
                try:
                    await _cleanup_stale_label_assets()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Label asset cleanup error (will retry tomorrow)")
                await _watchdog_health_check()
            else:
                await _watchdog_try_takeover()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Driver watchdog error (will retry next cycle)")

        await asyncio.sleep(_WATCHDOG_INTERVAL if _is_primary else _TAKEOVER_INTERVAL)


async def _display_snapshot_loop() -> None:
    # Keep Display freshness independent of the slower driver recovery cycle.
    while True:
        if _is_primary and not worker_is_draining():
            try:
                states = await plugin_manager.get_display_states()
                if states:
                    shared_display_store.publish(states)
            except Exception:
                logger.exception("Display snapshot refresh failed")
        await asyncio.sleep(_DISPLAY_REFRESH_INTERVAL if _is_primary else _TAKEOVER_INTERVAL)


async def _firmware_auto_import_loop() -> None:
    """Import new ESP firmware from GitHub (opt-in setting), primary worker only."""
    from app.services.firmware_github import run_firmware_auto_import_once

    delay = _FIRMWARE_IMPORT_FIRST_DELAY
    while True:
        await asyncio.sleep(delay)
        delay = _FIRMWARE_IMPORT_INTERVAL if _is_primary else _TAKEOVER_INTERVAL
        if not _is_primary or worker_is_draining():
            continue
        try:
            await run_firmware_auto_import_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Firmware auto import failed (will retry later)")


async def _inventory_snapshot_loop() -> None:
    """Store the stock figures of today at start and then hourly (primary worker only)."""
    from app.services.inventory_snapshots import run_inventory_snapshot_once

    delay = 5
    while True:
        await asyncio.sleep(delay)
        delay = _INVENTORY_SNAPSHOT_INTERVAL if _is_primary else _TAKEOVER_INTERVAL
        if not _is_primary or worker_is_draining():
            continue
        try:
            await run_inventory_snapshot_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Inventory snapshot failed (will retry later)")


async def _filamentdb_contributions_loop() -> None:
    """Stand der FilaMan-DB-Einreichungen alle 30 min abgleichen (nur Primary-Worker)."""
    from app.services.filamentdb_contribution_service import run_refresh_once

    delay = 60  # erster Lauf kurz nach dem Start, danach alle 30 min
    while True:
        await asyncio.sleep(delay)
        delay = _FILAMENTDB_CONTRIB_INTERVAL if _is_primary else _TAKEOVER_INTERVAL
        if not _is_primary or worker_is_draining():
            continue
        try:
            await run_refresh_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("FilaMan-DB contribution refresh failed (will retry later)")


async def _support_sync_loop() -> None:
    """Sync support tickets hourly (primary worker only), only while a ticket is open.

    The first run is delayed by a stable offset per installation. Without an open
    ticket no request is made at all.
    """
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.models import AppSettings
    from app.services import support_service

    try:
        async with async_session_maker() as db:
            offset = support_service.instance_offset_seconds(
                await db.scalar(select(AppSettings.instance_id).where(AppSettings.id == 1))
            )
    except Exception:
        offset = 0
    delay = _SUPPORT_SYNC_INTERVAL + offset
    while True:
        await asyncio.sleep(delay)
        delay = _SUPPORT_SYNC_INTERVAL if _is_primary else _TAKEOVER_INTERVAL
        if not _is_primary or worker_is_draining():
            continue
        try:
            if await support_service.has_open_tickets():
                await support_service.run_sync_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Support ticket sync failed (will retry later)")


async def _cleanup_stale_label_assets() -> None:
    """Delete label images that have remained unreferenced for 30 days."""
    global _next_label_asset_cleanup
    now = time.monotonic()
    if now < _next_label_asset_cleanup:
        return
    _next_label_asset_cleanup = now + _LABEL_ASSET_CLEANUP_INTERVAL

    from app.services.label_asset_service import cleanup_orphaned_label_assets

    async with async_session_maker() as db:
        deleted = await cleanup_orphaned_label_assets(db)
        await db.commit()
    if deleted:
        logger.info("Removed %s stale label image(s)", deleted)


async def _watchdog_health_check() -> None:
    """Primary worker: restart dead drivers and start missing ones."""
    from sqlalchemy import select

    from app.models.plugin import InstalledPlugin
    from app.models.printer import Printer

    health = plugin_manager.get_health()

    # Publish current health so secondary workers
    # can return accurate status to the frontend.
    shared_health_store.publish(health, replace=True)

    # Deaktivierte Plugins ermitteln
    async with async_session_maker() as db:
        disabled_result = await db.execute(
            select(InstalledPlugin.driver_key).where(
                InstalledPlugin.is_active.is_(False),
                InstalledPlugin.driver_key.isnot(None),
            )
        )
        disabled_drivers = {r for r in disabled_result.scalars().all()}

        active_result = await db.execute(
            select(Printer.id, Printer.driver_key).where(
                Printer.is_active == True,
                Printer.deleted_at.is_(None),
            )
        )
        active_rows = active_result.all()

    active_printer_ids = {row.id for row in active_rows}

    # 1. Stop local drivers that should not be running anymore.
    for printer_id, status in list(health.items()):
        current_driver_key = status.get("driver_key")
        if (
            printer_id not in active_printer_ids
            or current_driver_key in disabled_drivers
        ):
            logger.info(
                "Watchdog: stopping stale driver for printer %s (active=%s, disabled=%s)",
                printer_id,
                printer_id in active_printer_ids,
                current_driver_key in disabled_drivers,
            )
            await plugin_manager.stop_printer(printer_id)

    # Refresh local health after stale-driver cleanup.
    health = plugin_manager.get_health()

    # 2. Restart drivers that report running=False
    for printer_id, status in list(health.items()):
        current_driver_key = status.get("driver_key")
        if (
            printer_id not in active_printer_ids
            or current_driver_key in disabled_drivers
        ):
            continue
        if not status.get("running", True):
            logger.warning(
                f"Watchdog: driver for printer {printer_id} not running, restarting"
            )
            await plugin_manager.stop_printer(printer_id)
            # Reload printer from DB to get current config
            async with async_session_maker() as db:
                result = await db.execute(
                    select(Printer).where(
                        Printer.id == printer_id,
                        Printer.is_active == True,
                        Printer.deleted_at.is_(None),
                    )
                )
                printer = result.scalar_one_or_none()
            if printer:
                if printer.driver_key in disabled_drivers:
                    logger.info(
                        f"Watchdog: skipping printer {printer_id}: plugin '{printer.driver_key}' is deactivated"
                    )
                    continue
                started = await plugin_manager.start_printer(printer)
                if started:
                    logger.info(f"Watchdog: restarted driver for printer {printer_id}")
                else:
                    logger.error(
                        f"Watchdog: failed to restart driver for printer {printer_id}"
                    )

    # 3. Start drivers for active printers that have no local driver.
    # Also verify plugin state to avoid starting disabled driver plugins.
    async with async_session_maker() as db:
        result = await db.execute(
            select(Printer).where(
                Printer.id.in_(active_printer_ids),
            )
        )
        active_printers = result.scalars().all()

    for printer in active_printers:
        if printer.id not in plugin_manager.drivers:
            if printer.driver_key in disabled_drivers:
                continue
            logger.info(
                f"Watchdog: no driver for active printer {printer.id}, starting"
            )
            started = await plugin_manager.start_printer(printer)
            if started:
                logger.info(f"Watchdog: started driver for printer {printer.id}")
            else:
                logger.error(
                    f"Watchdog: failed to start driver for printer {printer.id}"
                )


def _try_primary_lock() -> bool:
    global _lock_fd

    # Close the descriptor on contention or I/O failure. Only contention makes us a standby.
    fd = _STARTUP_LOCK_PATH.open("a")
    acquired = False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        acquired = True
    except BlockingIOError:
        return False
    finally:
        if not acquired:
            fd.close()
    _lock_fd = fd
    return True


async def _watchdog_try_takeover() -> None:
    """Standby workers can take over once the primary releases election."""
    if worker_is_draining() or not _try_primary_lock():
        return

    await _start_primary_drivers(app)
    if _is_primary:
        logger.info("Watchdog: acquired lock and started drivers as primary worker")


def _release_primary_lock() -> None:
    global _is_primary, _lock_fd
    _is_primary = False
    if _lock_fd is not None:
        _lock_fd.close()
        _lock_fd = None


async def _start_primary_drivers(app: FastAPI, *, initial: bool = False) -> None:
    global _is_primary
    if initial and not os.environ.get("FILAMAN_GUNICORN_INSTANCE"):
        # App servers without the master hook still need dependencies before driver startup.
        try:
            from app.api.v1.router import mount_plugin_router_on_app

            availability = await provision_installed_plugin_dependencies()
            mounted = getattr(app.state, "plugin_routes", {})
            for key, available in availability.items():
                if (key in mounted) != available:
                    mount_plugin_router_on_app(app, key)
        except BaseException:
            _release_primary_lock()
            raise

    async with AsyncExitStack() as rollback:
        # Unwind in reverse order: close admission, settle drivers, clear snapshots, unlock.
        rollback.callback(_release_primary_lock)
        rollback.callback(shared_health_store.cleanup)
        rollback.callback(shared_display_store.cleanup)
        rollback.push_async_callback(lambda: finish_on_cancel(plugin_manager.stop_all()))
        await plugin_manager.start_all()
        if worker_is_draining():
            return

        rollback.push_async_callback(_primary_socket.aclose)
        publish = await _primary_socket.enter_async_context(serve_primary_socket(app))
        # Replace any snapshots from a worker that was killed before cleanup.
        shared_health_store.publish(plugin_manager.get_health(), replace=True)
        shared_display_store.publish({}, replace=True)
        if worker_is_draining():
            return

        # The staged socket becomes routable only after drivers and snapshots are ready.
        publish()
        _is_primary = True
        rollback.pop_all()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _is_primary

    logger.info("Starting FilaMan backend...")
    logger.info(f"Using database URL: {settings.database_url}")

    # Ensure persistent directories exist
    MANUFACTURER_LOGO_DIR.mkdir(parents=True, exist_ok=True)

    # Skip migrations in app context if configured (e.g. in Docker where entrypoint handles it)
    if os.getenv("RUN_MIGRATIONS_IN_APP", "true").lower() == "true":
        try:
            run_migrations()
            logger.info("Database migrations checked/applied")
        except Exception as e:
            logger.error(f"Error running migrations in app startup: {e}")
            raise
    else:
        logger.info("Skipping in-app migrations (RUN_MIGRATIONS_IN_APP is false)")

    async with event_bus.run():
        # Only the elected worker seeds the database and starts drivers.
        _is_primary = _try_primary_lock()
        if _is_primary:
            logger.info("Primary worker – running seeds and starting plugins")
            try:
                async with async_session_maker() as db:
                    await run_all_seeds(db)
            except BaseException:
                _release_primary_lock()
                raise
            await _start_primary_drivers(app, initial=True)
        else:
            logger.info("Secondary worker – skipping seeds and plugin start")

        # Every worker loads the random installation ID sent to the FilaMan-DB.
        # A failure only means that no ID header is sent.
        try:
            async with async_session_maker() as db:
                await load_instance_id(db)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not load the instance ID (%s)", type(exc).__name__)

        # Start the driver watchdog in every worker (handles health checks
        # for the primary and automatic takeover for secondary workers).
        watchdog_task = asyncio.create_task(_driver_watchdog())
        display_task = asyncio.create_task(_display_snapshot_loop())
        firmware_task = asyncio.create_task(_firmware_auto_import_loop())
        contrib_task = asyncio.create_task(_filamentdb_contributions_loop())
        snapshot_task = asyncio.create_task(_inventory_snapshot_loop())
        support_task = asyncio.create_task(_support_sync_loop())

        try:
            logger.info("FilaMan backend started")
            yield
        finally:
            logger.info("Shutting down FilaMan backend...")
            await finish_on_cancel(_shutdown_workers(
                    watchdog_task, display_task, firmware_task, contrib_task, snapshot_task, support_task
                ))
            logger.info("FilaMan backend stopped")


async def _shutdown_workers(*tasks: asyncio.Task[None]) -> None:
    # A watchdog may be mid-promotion. Let it settle before checking ownership.
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)

    if _is_primary:
        try:
            await _primary_socket.aclose()
        finally:
            await plugin_manager.stop_all()
            shared_health_store.cleanup()
            shared_display_store.cleanup()
            # Keep the lock file so every standby keeps locking the same inode.
            _release_primary_lock()


def _read_version() -> str:
    """Installierte Version aus version.txt lesen."""
    candidates = [
        Path("/app/version.txt"),
        Path(__file__).resolve().parents[2] / "version.txt",
    ]
    for p in candidates:
        if p.is_file():
            return p.read_text().strip()
    return "0.0.0"


app = FastAPI(
    title=settings.app_name,
    version=_read_version(),
    debug=settings.debug,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)


@app.exception_handler(RequestValidationError)
async def request_validation_error_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    # JSON decoding can overflow a number before request validation rejects it.
    return JSONResponse(
        status_code=422,
        content={
            "detail": jsonable_encoder(
                exc.errors(),
                custom_encoder={
                    float: lambda value: value if isfinite(value) else str(value)
                },
            )
        },
    )


cors_origins: list[str] = []
if settings.cors_origins == "*":
    cors_origins = ["*"]
elif settings.cors_origins:
    cors_origins = [
        origin.strip() for origin in settings.cors_origins.split(",") if origin.strip()
    ]

if cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

app.add_middleware(RequestIdMiddleware)
app.add_middleware(CsrfMiddleware)
app.add_middleware(AuthMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(_UploadBodyLimitMiddleware)

# Note: Rate limiting for /auth/login is handled by nginx (see nginx.conf)
# This ensures consistent limits across all Gunicorn workers


# Redirect /spool → /spools (singular → plural alias)
# Covers both API paths (/api/v1/spool/...) and frontend paths (/spool/...)
# Uses 307 to preserve the HTTP method (POST stays POST)
_SPOOL_SINGULAR_PREFIXES = ("/spool/", "/api/v1/spool/")
_SPOOL_SINGULAR_EXACT = ("/spool", "/api/v1/spool")


@app.middleware("http")
async def redirect_singular_spool(request, call_next):
    path = request.url.path
    for prefix in _SPOOL_SINGULAR_PREFIXES:
        plural = prefix[:-1] + "s/"  # e.g. "/spools/", "/api/v1/spools/"
        if path.startswith(prefix) and not path.startswith(plural):
            new_path = plural + path[len(prefix) :]
            return RedirectResponse(
                url=str(request.url.replace(path=new_path)), status_code=307
            )
    for exact in _SPOOL_SINGULAR_EXACT:
        if path == exact:
            return RedirectResponse(
                url=str(request.url.replace(path=exact + "s")), status_code=307
            )
    return await call_next(request)


# Slow-Request Logging Middleware - helps diagnose performance issues
_SLOW_REQUEST_THRESHOLD = 5.0  # Log requests taking longer than 5 seconds


@app.middleware("http")
async def log_slow_requests(request, call_next):
    start = time.monotonic()
    response = await call_next(request)
    duration = time.monotonic() - start

    if duration > _SLOW_REQUEST_THRESHOLD:
        path = request.url.path
        query = str(request.url.query) if request.url.query else ""
        logger.warning(
            f"SLOW REQUEST: {request.method} {path}"
            + (f"?{query}" if query else "")
            + f" took {duration:.2f}s (status: {response.status_code})"
        )
    return response


# Allow iframe embedding from any origin for Bambuddy and self-hosted integrations
@app.middleware("http")
async def allow_iframe_embedding(request, call_next):
    response = await call_next(request)
    
    # Remove restrictive X-Frame-Options header (if set by upstream proxy)
    if "x-frame-options" in response.headers:
        del response.headers["x-frame-options"]
    
    # Allow embedding from any origin
    # This enables Bambuddy and other self-hosted integrations to display
    # FilaMan pages in iframes
    response.headers.setdefault("content-security-policy", "frame-ancestors *")
    
    return response


# Cache-Control Middleware for static files
@app.middleware("http")
async def add_cache_control_header(request, call_next):
    path = request.url.path
    is_api = path.startswith(("/api/", "/auth/"))
    is_label_render = path.startswith(("/api/v1/labels/spool/", "/api/v1/labels/filament/")) and path.rstrip("/").endswith("/render")
    try:
        response = await call_next(request)
    except Exception:
        if not is_label_render:
            raise
        logger.exception("Unhandled label render error")
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal Server Error"},
            headers={"Cache-Control": "no-store"},
        )
    if is_label_render:
        response.headers["Cache-Control"] = "no-store"
    elif path.startswith(("/plugins/", "/plugin-view/")):
        # Revalidate even hashed assets so deactivation takes effect on new requests.
        if response.status_code >= 400:
            response.headers["Cache-Control"] = "no-store"
        else:
            directives = {
                directive.strip().lower()
                for value in response.headers.getlist("Cache-Control")
                for directive in value.split(",")
            }
            if "no-store" not in directives:
                response.headers["Cache-Control"] = "private, no-cache" if "private" in directives else "no-cache"
    elif path in (
        "/spool-reel.js", "/plugin-fonts.css", "/color-harmonies.js", "/color-harmonies.css", "/icons.svg"
    ):
        # Sprite v=2 is a one-time cache reset; future deployments revalidate.
        response.headers["Cache-Control"] = "no-cache"
    elif not is_api and (
        path.startswith(("/_astro/", "/img/"))
        or path.endswith((".js", ".css", ".png", ".jpg", ".svg", ".woff2", ".ico"))
    ):
        # Cache hashed static assets for 1 year
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif not is_api and response.headers.get("content-type", "").startswith(
        "text/html"
    ):
        # HTML pages: always revalidate so new deployments are picked up immediately
        response.headers["Cache-Control"] = "no-cache"
    return response


app.include_router(auth_router)
app.include_router(auth_oidc_router)
app.include_router(api_router)
app.include_router(mcp_router)
mount_deferred_plugin_routers(app)


# --- Plugin Page Serving (works in both debug and production) ---
# Dynamic catch-all: resolves plugin pages at request time so that
# plugins installed after server start are served without restart.


@app.get("/plugin-page/{plugin_slug:path}")
async def serve_plugin_page(plugin_slug: str):
    from fastapi import HTTPException
    from sqlalchemy import select

    from app.models.plugin import InstalledPlugin

    if not PLUGINS_DIR.is_dir():
        raise HTTPException(status_code=404, detail="Plugin page not found")

    for entry in PLUGINS_DIR.iterdir():
        if not entry.is_dir():
            continue
        manifest = entry / "plugin.json"
        page_file = entry / "page.html"
        if not manifest.is_file() or not page_file.is_file():
            continue
        try:
            meta = _json.loads(manifest.read_text(encoding="utf-8"))
            if meta.get("page_url", "").strip() == f"/plugin-page/{plugin_slug}":
                # Pruefen ob das Plugin aktiviert ist
                plugin_key = meta.get("plugin_key", entry.name)
                async with async_session_maker() as db:
                    result = await db.execute(
                        select(InstalledPlugin.is_active).where(
                            InstalledPlugin.plugin_key == plugin_key
                        )
                    )
                    is_active = result.scalar_one_or_none()
                if is_active is False:
                    raise HTTPException(status_code=404, detail="Plugin is deactivated")
                return FileResponse(str(page_file))
        except HTTPException:
            raise
        except Exception:
            logger.debug("Could not inspect plugin page in %s", entry.name, exc_info=True)

    raise HTTPException(status_code=404, detail="Plugin page not found")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/health/ready")
async def health_ready():
    db_ok = False
    try:
        async with async_session_maker() as db:
            await db.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        logger.exception("DB health check failed")

    plugins_ok = True
    plugin_health = plugin_manager.get_health()
    for health in plugin_health.values():
        if health.get("status") == "error":
            plugins_ok = False
            break

    if db_ok and plugins_ok:
        return {"status": "ok", "db": "ok", "plugins": "ok"}

    return {
        "status": "not_ready",
        "db": "ok" if db_ok else "fail",
        "plugins": "ok" if plugins_ok else "fail",
    }


# ---------------------------------------------------------------------------
# Uploads directory – serves manufacturer logos and other user-uploaded assets.
# In Docker the canonical location is /app/data/uploads; during local
# development we fall back to <PROJECT_ROOT>/data/uploads.
# ---------------------------------------------------------------------------
from fastapi.staticfiles import StaticFiles as _StaticFiles

_uploads_dir = Path("/app/data/uploads")
if not _uploads_dir.is_dir():
    from app.core.config import PROJECT_ROOT

    _uploads_dir = PROJECT_ROOT / "data" / "uploads"
_uploads_dir.mkdir(parents=True, exist_ok=True)
(_uploads_dir / "manufacturer-logos").mkdir(exist_ok=True)

app.mount("/uploads", _StaticFiles(directory=str(_uploads_dir)), name="uploads")
logger.info("Serving uploads from '%s'", _uploads_dir)

async def serve_plugin_view(plugin_slug: str, db: DBSession):
    if plugin_slug in ("", "index.html"):
        return FileResponse(os.path.join(static_files_path, "plugin-view/index.html"))
    plugin_slug = plugin_slug.removesuffix("/")
    if not is_integration_slug(plugin_slug):
        raise HTTPException(status_code=404, detail="Plugin is unavailable")
    active = await db.scalar(
        select(InstalledPlugin.id).where(
            InstalledPlugin.plugin_type == "integration",
            InstalledPlugin.page_url == f"/plugin-view/{plugin_slug}",
            InstalledPlugin.is_active.is_(True),
        ).limit(1)
    )
    if active is None:
        raise HTTPException(status_code=404, detail="Plugin is unavailable")
    return FileResponse(Path(static_files_path).parent / "plugin-shell.html")


# The Docker image always ships the frontend and needs these page routes with
# DEBUG=true as well; a development checkout has no /app/static.
if not settings.debug or os.path.isdir("/app/static"):
    static_files_path = "/app/static"
    if not os.path.exists(static_files_path) or not os.path.isdir(static_files_path):
        logger.warning(
            f"Static files directory '{static_files_path}' not found. "
            "Frontend will not be served."
        )
    else:
        logger.info(f"Serving static files from '{static_files_path}'")

        # Serve detail pages for dynamic routes
        # IMPORTANT: These must come BEFORE the /{id} routes to avoid "new" being parsed as int
        @app.get("/filaments/new")
        async def serve_filament_new():
            return FileResponse(
                os.path.join(static_files_path, "filaments/new/index.html")
            )

        @app.get("/spools/new")
        async def serve_spool_new():
            return FileResponse(
                os.path.join(static_files_path, "spools/new/index.html")
            )

        @app.get("/spools/detail")
        async def serve_spool_detail_placeholder():
            return FileResponse(
                os.path.join(static_files_path, "spools/detail/index.html")
            )

        @app.get("/spools/detail/edit")
        async def serve_spool_edit_placeholder():
            return FileResponse(
                os.path.join(static_files_path, "spools/detail/edit/index.html")
            )

        @app.get("/spools/print")
        async def serve_spools_print():
            return FileResponse(
                os.path.join(static_files_path, "spools/print/index.html")
            )

        @app.get("/spools/{id}")
        async def serve_spool_detail(id: int):
            return FileResponse(
                os.path.join(static_files_path, "spools/detail/index.html")
            )

        @app.get("/spools/{id}/edit")
        async def serve_spool_edit(id: int):
            return FileResponse(
                os.path.join(static_files_path, "spools/detail/edit/index.html")
            )

        @app.get("/spools/detail/print")
        async def serve_spool_print_placeholder():
            return FileResponse(
                os.path.join(static_files_path, "spools/detail/print/index.html")
            )

        @app.get("/spools/{id}/print")
        async def serve_spool_print(id: int):
            return FileResponse(
                os.path.join(static_files_path, "spools/detail/print/index.html")
            )

        @app.get("/printers/detail")
        async def serve_printer_detail_placeholder():
            return FileResponse(
                os.path.join(static_files_path, "printers/detail/index.html")
            )

        @app.get("/printers/{id}")
        async def serve_printer_detail(id: int):
            return FileResponse(
                os.path.join(static_files_path, "printers/detail/index.html")
            )

        @app.get("/print-jobs/detail")
        async def serve_print_job_detail_placeholder():
            return FileResponse(
                os.path.join(static_files_path, "print-jobs/detail/index.html")
            )

        @app.get("/print-jobs/{id}")
        async def serve_print_job_detail(id: int):
            return FileResponse(
                os.path.join(static_files_path, "print-jobs/detail/index.html")
            )

        @app.get("/filaments/colors")
        async def serve_filament_colors():
            return FileResponse(
                os.path.join(static_files_path, "filaments/colors/index.html")
            )

        @app.get("/filaments/detail")
        async def serve_filament_detail_placeholder():
            return FileResponse(
                os.path.join(static_files_path, "filaments/detail/index.html")
            )

        @app.get("/filaments/detail/edit")
        async def serve_filament_edit_placeholder():
            return FileResponse(
                os.path.join(static_files_path, "filaments/detail/edit/index.html")
            )

        @app.get("/filaments/print")
        async def serve_filaments_print():
            return FileResponse(
                os.path.join(static_files_path, "filaments/print/index.html")
            )

        @app.get("/filaments/detail/print")
        async def serve_filament_print_placeholder():
            return FileResponse(
                os.path.join(static_files_path, "filaments/detail/print/index.html")
            )

        @app.get("/filaments/{id}/print")
        async def serve_filament_print(id: int):
            return FileResponse(
                os.path.join(static_files_path, "filaments/detail/print/index.html")
            )

        @app.get("/filaments/{id}")
        async def serve_filament_detail(id: int):
            return FileResponse(
                os.path.join(static_files_path, "filaments/detail/index.html")
            )

        @app.get("/filaments/{id}/edit")
        async def serve_filament_edit(id: int):
            return FileResponse(
                os.path.join(static_files_path, "filaments/detail/edit/index.html")
            )

        app.add_api_route(
            "/plugin-view/{plugin_slug:path}", serve_plugin_view, methods=["GET", "HEAD"]
        )

        @app.get("/admin/oidc")
        async def serve_admin_oidc():
            return FileResponse(
                os.path.join(static_files_path, "admin/oidc/index.html")
            )

        app.mount(
            "/", _StaticFiles(directory=static_files_path, html=True), name="static"
        )
