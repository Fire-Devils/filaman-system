from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.models.base import Base, TimestampMixin, TZDateTime
from app.utils.colors import normalize_hex_color_if_valid


class Manufacturer(Base, TimestampMixin):
    __tablename__ = "manufacturers"
    # SQLite only: never hand the id of a deleted row to a new one.
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(
        String(255), nullable=False, unique=True, index=True
    )
    url: Mapped[str | None] = mapped_column(String(500), nullable=True)

    empty_spool_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    spool_outer_diameter_mm: Mapped[float | None] = mapped_column(Float, nullable=True)
    spool_width_mm: Mapped[float | None] = mapped_column(Float, nullable=True)
    spool_material: Mapped[str | None] = mapped_column(String(100), nullable=True)

    logo_file: Mapped[str | None] = mapped_column(String(500), nullable=True)
    label_logo_file: Mapped[str | None] = mapped_column(String(500), nullable=True)

    custom_fields: Mapped[dict[str, Any] | None] = mapped_column(nullable=True)

    # Schutz vor dem FilaMan-DB-Abgleich (nur automatische/Sammelwege; manuell bleibt alles erlaubt)
    fdb_protected: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    fdb_protect_filaments: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )

    filaments: Mapped[list["Filament"]] = relationship(back_populates="manufacturer")


class Color(Base, TimestampMixin):
    __tablename__ = "colors"

    record_token: Mapped[str] = mapped_column(String(32), nullable=False, default=lambda: uuid4().hex)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    hex_code: Mapped[str] = mapped_column(String(9), nullable=False)
    custom_fields: Mapped[dict[str, Any] | None] = mapped_column(nullable=True)

    __table_args__ = (UniqueConstraint("name", "hex_code", name="uq_colors_name_hex"),)

    filament_colors: Mapped[list["FilamentColor"]] = relationship(
        back_populates="color"
    )

    @validates("hex_code")
    def _validate_hex_code(self, key: str, value: str | None) -> str:
        if value is None:
            raise ValueError("hex_code cannot be null")
        return normalize_hex_color_if_valid(value)


class Filament(Base, TimestampMixin):
    __tablename__ = "filaments"
    # SQLite only: never hand the id of a deleted row to a new one.
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    record_token: Mapped[str] = mapped_column(String(32), nullable=False, default=lambda: uuid4().hex)
    manufacturer_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("manufacturers.id"), nullable=False, index=True
    )

    designation: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    material_type: Mapped[str] = mapped_column(
        "type", String(50), nullable=False, index=True
    )
    material_subgroup: Mapped[str | None] = mapped_column(
        String(100), nullable=True, index=True
    )
    is_abrasive: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    diameter_mm: Mapped[float] = mapped_column(Float, nullable=False)

    manufacturer_color_name: Mapped[str | None] = mapped_column(
        String(255), nullable=True
    )
    finish_type: Mapped[str | None] = mapped_column(String(50), nullable=True)

    raw_material_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    default_spool_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_stock_threshold_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    spool_outer_diameter_mm: Mapped[float | None] = mapped_column(Float, nullable=True)
    spool_width_mm: Mapped[float | None] = mapped_column(Float, nullable=True)
    spool_material: Mapped[str | None] = mapped_column(String(100), nullable=True)

    price: Mapped[float | None] = mapped_column(Float, nullable=True)
    filamentdb_spool_image_file: Mapped[str | None] = mapped_column(String(500), nullable=True)
    filamentdb_spool_profile_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    shop_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    density_g_cm3: Mapped[float | None] = mapped_column(Float, nullable=True)
    extruder_temp_range_c: Mapped[dict[str, int | float | None] | None] = mapped_column(
        JSON, nullable=True
    )
    bed_temp_range_c: Mapped[dict[str, int | float | None] | None] = mapped_column(
        JSON, nullable=True
    )
    manufacturer_sku: Mapped[str | None] = mapped_column(String(255), nullable=True)
    datasheet_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_discontinued: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    drying_temp_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    drying_time_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    drying_interval_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    softening_temp_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    cooling_fan_range_percent: Mapped[dict[str, int | float | None] | None] = (
        mapped_column(JSON, nullable=True)
    )
    chamber_temp_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_volumetric_speed_mm3_s: Mapped[float | None] = mapped_column(
        Float, nullable=True
    )
    flow_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    pressure_advance_k: Mapped[float | None] = mapped_column(Float, nullable=True)
    ams_compatibility: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    build_plate_compatibility: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True
    )
    price_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)

    color_mode: Mapped[str] = mapped_column(
        String(20), nullable=False, default="single"
    )
    label_field_aliases: Mapped[dict[str, str | dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    multi_color_style: Mapped[str | None] = mapped_column(String(20), nullable=True)

    custom_fields: Mapped[dict[str, Any] | None] = mapped_column(nullable=True)
    fdb_protected: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    custom_field_definitions: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )

    manufacturer: Mapped["Manufacturer"] = relationship(back_populates="filaments")
    filament_colors: Mapped[list["FilamentColor"]] = relationship(
        back_populates="filament", cascade="all, delete-orphan"
    )
    spools: Mapped[list["Spool"]] = relationship(back_populates="filament")
    printer_profiles: Mapped[list["FilamentPrinterProfile"]] = relationship(
        back_populates="filament", cascade="all, delete-orphan"
    )
    ratings: Mapped[list["FilamentRating"]] = relationship(
        back_populates="filament", cascade="all, delete-orphan"
    )
    printer_params: Mapped[list["FilamentPrinterParam"]] = relationship(
        back_populates="filament", cascade="all, delete-orphan"
    )

    printer_initializations: Mapped[list["FilamentPrinterInitialization"]] = relationship(
        back_populates="filament", cascade="all, delete-orphan"
    )

    @property
    def colors(self) -> list["FilamentColor"]:
        return self.filament_colors


class FilamentColor(Base):
    __tablename__ = "filament_colors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    filament_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("filaments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    color_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("colors.id"), nullable=False, index=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    display_name_override: Mapped[str | None] = mapped_column(
        String(100), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime(), default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "filament_id", "position", name="uq_filament_colors_filament_position"
        ),
    )

    filament: Mapped["Filament"] = relationship(back_populates="filament_colors")
    color: Mapped["Color"] = relationship(back_populates="filament_colors")


class FilamentRating(Base, TimestampMixin):
    __tablename__ = "filament_ratings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    filament_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("filaments.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False
    )
    stars: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "filament_id", "user_id", name="uq_filament_ratings_filament_user"
        ),
    )

    filament: Mapped["Filament"] = relationship(back_populates="ratings")
    user: Mapped["User"] = relationship(back_populates="filament_ratings")


class FilamentPrinterProfile(Base, TimestampMixin):
    __tablename__ = "filament_printer_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    filament_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("filaments.id", ondelete="CASCADE"), nullable=False
    )
    # Optional: Verknüpfung mit einem eigenen Drucker des Users. Das Profil gilt
    # für das Druckermodell (ID der FilaMan-DB oder Hersteller + Modell).
    printer_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("printers.id"), nullable=True
    )
    filamentdb_printer_model_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    printer_manufacturer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    printer_model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    profile_name: Mapped[str] = mapped_column(String(255), nullable=False)

    is_default_for_printer: Mapped[bool] = mapped_column(default=False)

    nozzle_diameter_mm: Mapped[float | None] = mapped_column(Float, nullable=True)
    extruder_type: Mapped[str | None] = mapped_column(String(50), nullable=True)

    nozzle_temp_c: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bed_temp_c: Mapped[int | None] = mapped_column(Integer, nullable=True)
    chamber_temp_c: Mapped[int | None] = mapped_column(Integer, nullable=True)

    print_speed_mm_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    travel_speed_mm_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    first_layer_speed_mm_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_volumetric_flow_mm3_s: Mapped[float | None] = mapped_column(
        Float, nullable=True
    )

    flowrate_percent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    extrusion_multiplier: Mapped[float | None] = mapped_column(Float, nullable=True)
    pressure_advance_k: Mapped[float | None] = mapped_column(Float, nullable=True)
    linear_advance_k: Mapped[float | None] = mapped_column(Float, nullable=True)

    retraction_mm: Mapped[float | None] = mapped_column(Float, nullable=True)
    retraction_speed_mm_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deretraction_speed_mm_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    retraction_extra_prime_mm3: Mapped[float | None] = mapped_column(
        Float, nullable=True
    )

    fan_percent_min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fan_percent_max: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fan_first_layer_percent: Mapped[int | None] = mapped_column(Integer, nullable=True)

    z_hop_mm: Mapped[float | None] = mapped_column(Float, nullable=True)
    z_hop_only_when_retracting: Mapped[bool | None] = mapped_column(nullable=True)
    bridge_flow_percent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bridge_fan_percent: Mapped[int | None] = mapped_column(Integer, nullable=True)

    build_plate: Mapped[str | None] = mapped_column(String(100), nullable=True)

    material_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    custom_fields: Mapped[dict[str, Any] | None] = mapped_column(nullable=True)

    filament: Mapped["Filament"] = relationship(back_populates="printer_profiles")
    printer: Mapped["Printer | None"] = relationship(back_populates="filament_profiles")


from app.models.printer import Printer
from app.models.printer_params import FilamentPrinterInitialization, FilamentPrinterParam
from app.models.spool import Spool
from app.models.user import User
