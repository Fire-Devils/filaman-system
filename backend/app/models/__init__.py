from app.models.app_settings import AppSettings
from app.models.base import Base
from app.models.device import Device
from app.models.device_firmware import DeviceFirmware
from app.models.filament import (
    Color,
    Filament,
    FilamentColor,
    FilamentPrinterProfile,
    FilamentRating,
    Manufacturer,
)
from app.models.filamentdb_contribution import FilamentDBContribution
from app.models.label_asset import LabelAsset, LabelPresetAsset
from app.models.label_preset import LabelPreset
from app.models.label_print_request import LabelPrintRequest
from app.models.location import Location
from app.models.material_preset import MaterialPreset
from app.models.news import NewsRead, NewsReport
from app.models.oidc_settings import OIDCAuthState, OIDCSettings
from app.models.plugin import InstalledPlugin
from app.models.print_job import PrintJob, PrintJobUsage, PrintProject
from app.models.printer import (
    Printer,
    PrinterSlot,
    PrinterSlotAssignment,
    PrinterSlotEvent,
)
from app.models.inventory_snapshot import InventorySnapshot
from app.models.printer_params import (
    FilamentPrinterInitialization,
    FilamentPrinterParam,
    SpoolPrinterParam,
)
from app.models.rbac import Permission, Role, RolePermission, UserPermission, UserRole
from app.models.spool import Spool, SpoolEvent, SpoolStatus
from app.models.spool_link_suggestion import SpoolLinkSuggestion
from app.models.support import (
    SupportAttachment,
    SupportMessage,
    SupportSender,
    SupportState,
    SupportTicket,
)
from app.models.system_extra_field import SystemExtraField
from app.models.tag_reader import TagReader
from app.models.user import OAuthIdentity, User, UserApiKey, UserSession

__all__ = [
    "SupportAttachment",
    "SupportMessage",
    "SupportSender",
    "SupportState",
    "SupportTicket",
    "AppSettings",
    "Base",
    "Color",
    "Device",
    "DeviceFirmware",
    "Filament",
    "FilamentColor",
    "FilamentPrinterInitialization",
    "FilamentPrinterParam",
    "FilamentDBContribution",
    "FilamentPrinterProfile",
    "FilamentRating",
    "InstalledPlugin",
    "NewsRead",
    "NewsReport",
    "LabelAsset",
    "LabelPreset",
    "LabelPresetAsset",
    "LabelPrintRequest",
    "Location",
    "Manufacturer",
    "MaterialPreset",
    "OAuthIdentity",
    "OIDCAuthState",
    "OIDCSettings",
    "Permission",
    "PrintJob",
    "PrintJobUsage",
    "PrintProject",
    "Printer",
    "PrinterSlot",
    "InventorySnapshot",
    "PrinterSlotAssignment",
    "PrinterSlotEvent",
    "Role",
    "RolePermission",
    "Spool",
    "SpoolEvent",
    "SpoolLinkSuggestion",
    "SpoolPrinterParam",
    "SpoolStatus",
    "SystemExtraField",
    "TagReader",
    "User",
    "UserApiKey",
    "UserPermission",
    "UserRole",
    "UserSession",
]

# Registers the catch-all that logs spool changes made outside SpoolEventLog.
import app.core.spool_event_listener  # noqa: E402,F401
