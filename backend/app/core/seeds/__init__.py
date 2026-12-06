import logging
import shutil
import sys

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import hash_password_async, normalize_email
from app.models import Permission, Role, SpoolStatus, User, UserRole
from app.models.plugin import InstalledPlugin
from app.services.plugin_service import PLUGINS_DIR, PluginInstallService

logger = logging.getLogger(__name__)


SPOOL_STATUSES = [
    {
        "key": "new",
        "label": "New",
        "description": "New spool, not yet used",
        "sort_order": 1,
    },
    {
        "key": "opened",
        "label": "Opened",
        "description": "Spool opened but not yet in use",
        "sort_order": 2,
    },
    {
        "key": "drying",
        "label": "Drying",
        "description": "Currently drying in dryer",
        "sort_order": 3,
    },
    {
        "key": "active",
        "label": "Active",
        "description": "Currently in use",
        "sort_order": 4,
    },
    {
        "key": "empty",
        "label": "Empty",
        "description": "No filament remaining",
        "sort_order": 5,
    },
    {
        "key": "archived",
        "label": "Archived",
        "description": "Archived, no longer in use",
        "sort_order": 6,
    },
]

PERMISSIONS = [
    {"key": "filaments:read", "description": "View filaments", "category": "filaments"},
    {
        "key": "filaments:create",
        "description": "Create filaments",
        "category": "filaments",
    },
    {
        "key": "filaments:update",
        "description": "Update filaments",
        "category": "filaments",
    },
    {
        "key": "filaments:delete",
        "description": "Delete filaments",
        "category": "filaments",
    },
    # manufacturers:read / colors:read / locations:read were removed in migration
    # d5f3b8c2a614: reading is open to every authenticated principal (the list and
    # detail endpoints use PrincipalDep), so nothing ever checked these keys.
    # See docs/permissions.md before re-adding them.
    {
        "key": "manufacturers:create",
        "description": "Create manufacturers",
        "category": "manufacturers",
    },
    {
        "key": "manufacturers:update",
        "description": "Update manufacturers",
        "category": "manufacturers",
    },
    {
        "key": "manufacturers:delete",
        "description": "Delete manufacturers",
        "category": "manufacturers",
    },
    {"key": "colors:create", "description": "Create colors", "category": "colors"},
    {"key": "colors:update", "description": "Update colors", "category": "colors"},
    {"key": "colors:delete", "description": "Delete colors", "category": "colors"},
    {"key": "spools:read", "description": "View spools", "category": "spools"},
    {"key": "spools:create", "description": "Create spools", "category": "spools"},
    {"key": "spools:update", "description": "Update spools", "category": "spools"},
    {"key": "spools:delete", "description": "Delete spools", "category": "spools"},
    # Adjusting weight, archiving, moving and consuming a spool are all guarded
    # by the matching spool_events:create_* permission below. The former
    # spools:adjust_weight / spools:archive / spools:move_location /
    # spools:consume duplicates were never checked anywhere and were removed in
    # migration a4d1c8b7e903.
    {
        "key": "spool_events:read",
        "description": "View spool events",
        "category": "spool_events",
    },
    {
        "key": "spool_events:create_measurement",
        "description": "Create spool measurements",
        "category": "spool_events",
    },
    {
        "key": "spool_events:create_adjustment",
        "description": "Create spool adjustments",
        "category": "spool_events",
    },
    {
        "key": "spool_events:create_consumption",
        "description": "Create spool consumption records",
        "category": "spool_events",
    },
    {
        "key": "spool_events:undo",
        "description": "Undo spool events newest first, restoring the spool's state before them",
        "category": "spool_events",
    },
    {
        "key": "spool_events:create_status",
        "description": "Create spool status changes",
        "category": "spool_events",
    },
    {
        "key": "spool_events:create_move_location",
        "description": "Create spool location moves",
        "category": "spool_events",
    },
    {
        "key": "locations:create",
        "description": "Create locations",
        "category": "locations",
    },
    {
        "key": "locations:update",
        "description": "Update locations",
        "category": "locations",
    },
    {
        "key": "locations:delete",
        "description": "Delete locations",
        "category": "locations",
    },
    {"key": "printers:read", "description": "View printers", "category": "printers"},
    {
        "key": "display:read",
        "description": "Read the display feed (dashboards, swatch boards)",
        "category": "display",
    },
    {
        "key": "printers:create",
        "description": "Create printers",
        "category": "printers",
    },
    {
        "key": "printers:update",
        "description": "Update printers",
        "category": "printers",
    },
    {
        "key": "printers:delete",
        "description": "Delete printers",
        "category": "printers",
    },
    # Reading print jobs/projects needs authentication only (docs/permissions.md).
    {
        "key": "print_jobs:create",
        "description": "Create print jobs and projects",
        "category": "print_jobs",
    },
    {
        "key": "print_jobs:update",
        "description": "Update, complete and cancel print jobs and projects",
        "category": "print_jobs",
    },
    {
        "key": "print_jobs:delete",
        "description": "Delete print jobs and projects",
        "category": "print_jobs",
    },
    # ratings:read / ratings:write / ratings:delete were removed in migration
    # a4d1c8b7e903: FilamentRating has no API endpoints, so nothing ever checked
    # them. Re-add them here (and grant them) if ratings ever get an API.
    {
        "key": "user_api_keys:read_own",
        "description": "View own API keys",
        "category": "user_api_keys",
    },
    {
        "key": "user_api_keys:create_own",
        "description": "Create own API keys",
        "category": "user_api_keys",
    },
    {
        "key": "user_api_keys:delete_own",
        "description": "Delete own API keys",
        "category": "user_api_keys",
    },
    # user_api_keys:update_own / :rotate_own were removed in migration
    # d5f3b8c2a614: me_api_keys.py has no update and no rotate endpoint, so the
    # keys could never be checked. The three keys above stay deliberately
    # unenforced (self-service on the caller's own keys) — see
    # docs/permissions.md.
    {
        "key": "admin:users_manage",
        "description": "Manage users (admin)",
        "category": "admin",
    },
    {
        "key": "admin:rbac_manage",
        "description": "Manage roles and permissions (admin)",
        "category": "admin",
    },
    {
        "key": "admin:devices_manage",
        "description": "Manage devices (admin)",
        "category": "admin",
    },
    {
        "key": "admin:plugins_manage",
        "description": "Manage plugins (admin)",
        "category": "admin",
    },
    {
        "key": "filamentdb:contribute",
        "description": "Send data to the FilaMan-DB, rate and report community print profiles",
        "category": "filaments",
    },
    {
        "key": "admin:system",
        "description": "Manage system configuration and extra fields (admin)",
        "category": "admin",
    },
]

ROLES = [
    {"key": "viewer", "name": "Viewer", "description": "Read-only access"},
    {
        "key": "user",
        "name": "User",
        "description": "Standard user with read/write access",
    },
    {
        "key": "admin",
        "name": "Administrator",
        "description": "Full access administrator",
    },
]

VIEWER_PERMISSIONS = [
    "filaments:read",
    "spools:read",
    "spool_events:read",
    "printers:read",
    "display:read",
]

USER_PERMISSIONS = [
    "filaments:read",
    "printers:read",
    "display:read",
    "spools:read",
    "spools:create",
    "spools:update",
    "spool_events:read",
    "spool_events:create_measurement",
    "spool_events:create_adjustment",
    "spool_events:create_consumption",
    "spool_events:create_status",
    "spool_events:create_move_location",
    "print_jobs:create",
    "print_jobs:update",
    "user_api_keys:read_own",
    "user_api_keys:create_own",
    "user_api_keys:delete_own",
    "filamentdb:contribute",
]

ADMIN_PERMISSIONS = [p["key"] for p in PERMISSIONS]


async def seed_spool_statuses(db: AsyncSession) -> None:
    for status_data in SPOOL_STATUSES:
        result = await db.execute(
            select(SpoolStatus).where(SpoolStatus.key == status_data["key"])
        )
        if result.scalar_one_or_none() is None:
            status = SpoolStatus(**status_data, is_system=True)
            db.add(status)
    await db.commit()


async def seed_permissions(db: AsyncSession) -> None:
    for perm_data in PERMISSIONS:
        result = await db.execute(
            select(Permission).where(Permission.key == perm_data["key"])
        )
        existing = result.scalar_one_or_none()
        if existing is None:
            permission = Permission(**perm_data, is_system=True)
            db.add(permission)
        elif existing.category != perm_data.get("category"):
            existing.category = perm_data.get("category")
    await db.commit()


async def seed_roles(db: AsyncSession) -> None:
    for role_data in ROLES:
        result = await db.execute(select(Role).where(Role.key == role_data["key"]))
        if result.scalar_one_or_none() is None:
            role = Role(**role_data, is_system=True)
            db.add(role)
    await db.commit()


async def seed_role_permissions(db: AsyncSession) -> None:
    from app.models.rbac import RolePermission

    role_perms_map = {
        "viewer": VIEWER_PERMISSIONS,
        "user": USER_PERMISSIONS,
        "admin": ADMIN_PERMISSIONS,
    }

    for role_key, perm_keys in role_perms_map.items():
        if perm_keys is None:
            continue

        role_result = await db.execute(select(Role).where(Role.key == role_key))
        role = role_result.scalar_one_or_none()
        if role is None:
            continue

        for perm_key in perm_keys:
            perm_result = await db.execute(
                select(Permission).where(Permission.key == perm_key)
            )
            permission = perm_result.scalar_one_or_none()
            if permission is None:
                continue

            existing = await db.execute(
                select(RolePermission).where(
                    RolePermission.role_id == role.id,
                    RolePermission.permission_id == permission.id,
                )
            )
            if existing.scalar_one_or_none() is None:
                role_perm = RolePermission(role_id=role.id, permission_id=permission.id)
                db.add(role_perm)

    await db.commit()


async def seed_admin_user_from_env(db: AsyncSession) -> None:
    if not settings.admin_email or not settings.admin_password:
        return

    result = await db.execute(
        select(User.id).where(
            func.lower(User.email) == normalize_email(settings.admin_email)
        )
    )
    if result.scalars().first() is not None:
        return

    password_hash = await hash_password_async(settings.admin_password)

    admin_role_result = await db.execute(select(Role).where(Role.key == "admin"))
    admin_role = admin_role_result.scalar_one_or_none()

    user = User(
        email=normalize_email(settings.admin_email),
        password_hash=password_hash,
        display_name=settings.admin_display_name or "Admin",
        language=settings.admin_language or "en",
        is_superadmin=settings.admin_superadmin,
        email_verified=True,
        is_active=True,
    )
    db.add(user)
    await db.flush()

    if admin_role:
        user_role = UserRole(user_id=user.id, role_id=admin_role.id)
        db.add(user_role)

    await db.commit()


# User-installed plugins to auto-remove on next startup.
# Add a plugin_key here when a plugin is deprecated and should be cleaned up
# automatically during a version update.
DEPRECATED_PLUGINS: list[str] = [
    "spoolmandb",
]


async def remove_deprecated_plugins(db: AsyncSession) -> None:
    """Remove deprecated user-installed plugins on startup."""
    for plugin_key in DEPRECATED_PLUGINS:
        result = await db.execute(
            select(InstalledPlugin).where(InstalledPlugin.plugin_key == plugin_key)
        )
        plugin = result.scalar_one_or_none()
        if not plugin:
            continue

        # Plugin-Verzeichnis entfernen
        target_dir = PLUGINS_DIR / plugin_key
        if target_dir.exists():
            shutil.rmtree(target_dir)

        # Module-Cache bereinigen
        prefix = f"app.plugins.{plugin_key}"
        for mod_name in list(sys.modules.keys()):
            if mod_name.startswith(prefix):
                del sys.modules[mod_name]

        # DB-Eintrag loeschen
        await db.delete(plugin)
        await db.commit()

        logger.info("Deprecated plugin '%s' automatisch entfernt", plugin_key)


BUILTIN_PLUGINS = [
    {
        "plugin_key": "spoolman_import",
        "icon": "icon.svg",
        "name": "Spoolman Import",
        "version": "1.0.0",
        "description": "Import filaments, spools, manufacturers and locations from a Spoolman instance",
        "author": "FilaMan",
        "plugin_type": "import",
        "page_url": "/admin/system/spoolman-import",
    },
    {
        "plugin_key": "filamentdb_import",
        "icon": "icon.svg",
        "name": "FilaMan-DB",
        "version": "1.0.0",
        "description": "Import, match and submit data with the FilaMan-DB",
        "author": "FilaMan",
        "plugin_type": "import",
        "page_url": "/filamentdb",
        "show_in_nav": True,
    },
]


async def seed_builtin_plugins(db: AsyncSession) -> None:
    """Register built-in plugins so they appear in the plugin list."""
    svc = PluginInstallService(db)
    for plugin_data in BUILTIN_PLUGINS:
        await svc.register_builtin(**plugin_data)


async def run_all_seeds(db: AsyncSession) -> None:
    await remove_deprecated_plugins(db)
    await seed_spool_statuses(db)
    await seed_permissions(db)
    await seed_roles(db)
    await seed_role_permissions(db)
    await seed_admin_user_from_env(db)
    await seed_builtin_plugins(db)
