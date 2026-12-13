"""AppSettings model for global application configuration."""

from sqlalchemy import Boolean, Float, String, Text, true as sa_true
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class AppSettings(Base, TimestampMixin):
    """Single-row table storing global application settings.

    Only one row (id=1) is expected. The application upserts this row
    whenever a setting is modified.
    """

    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(autoincrement=True, primary_key=True)
    login_disabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    label_qr_base_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), default="EUR", nullable=False)
    rfid_extended_data_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    rfid_protocol: Mapped[str] = mapped_column(String(20), default="openspool", nullable=False)
    rfid_display_colons: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    default_spool_core_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    default_empty_spool_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    # "Spool full" (scale): nominal filament weight fallback and plausibility
    # window for the derived empty-spool weight.
    spool_full_nominal_weight_g: Mapped[float] = mapped_column(
        Float, default=1000.0, server_default="1000", nullable=False
    )
    spool_full_tara_min_g: Mapped[float] = mapped_column(
        Float, default=100.0, server_default="100", nullable=False
    )
    spool_full_tara_max_g: Mapped[float] = mapped_column(
        Float, default=350.0, server_default="350", nullable=False
    )
    spool_full_overwrite_threshold_g: Mapped[float] = mapped_column(
        Float, default=5.0, server_default="5", nullable=False
    )
    # Fallback when no slicer profile resolves for a filament/model: "generic"
    # (Generic <material>) or "bambu" (Bambu-brand basic profile for the material).
    bambu_unmatched_profile_fallback: Mapped[str] = mapped_column(
        String(20), default="generic", nullable=False
    )
    filament_lookup_source: Mapped[str] = mapped_column(
        String(20), default="filamandb", nullable=False
    )
    # MCP server (/mcp) for AI assistants. Off by default; write tools need a
    # second, separate opt-in.
    mcp_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    mcp_write_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Periodically import new ESP firmware images from GitHub releases.
    firmware_auto_import: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Check GitHub for new ESP firmware versions (update hints, banner).
    firmware_update_check: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=sa_true(), nullable=False
    )
    # Check GitHub for new FilaMan versions (update hint on the admin page).
    system_update_check: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=sa_true(), nullable=False
    )
    # Keep only the current and the latest other ESP firmware per project.
    firmware_keep_latest_only: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Show news from the FilaMan-DB (fetched live, rules checked locally).
    news_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=sa_true(), nullable=False
    )
    # Report anonymously which news were shown and read (random token per news).
    news_stats_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=sa_true(), nullable=False
    )
    # Random installation ID sent to the FilaMan-DB (only to count installations).
    # Never exposed through the API. Created once, not derived from any user data.
    instance_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Secret that binds this installation to its support tickets at the FilaMan-DB
    # (Fernet-encrypted). Never exposed through the API, logs or backup exports.
    support_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Own random key for the anonymous news counters (Fernet-encrypted), separate from the
    # support key. Never leaves the installation: not in the API, logs or backup exports.
    news_stats_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
