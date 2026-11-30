from math import isfinite
from typing import Any

from pydantic import (
    BaseModel,
    Field,
    FiniteFloat,
    computed_field,
    field_validator,
    model_validator,
)

from app.api.v1.schemas import InventoryValuation
from app.api.v1.schemas_entity_extra_field import (
    EntityExtraFieldDefinitions,
    optional_entity_definitions_field,
)
from app.services.abrasive import effective_abrasive, min_nozzle_mm
from app.services.extra_field_validation import normalize_numeric_range
from app.services.filamentdb_field_mapping import normalize_spool_image_file
from app.utils.colors import normalize_hex_color_if_valid

# mypy does not support decorators stacked above @property.
# pydantic still supports this usage at runtime.
# mypy: disable-error-code=prop-decorator


class NumericRange(BaseModel):
    min: int | float | None = None
    max: int | float | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize(cls, value: Any) -> dict[str, int | float | None]:
        return normalize_numeric_range(value)


class ManufacturerCreate(BaseModel):
    name: str
    url: str | None = None
    empty_spool_weight_g: FiniteFloat | None = None
    spool_outer_diameter_mm: FiniteFloat | None = None
    spool_width_mm: FiniteFloat | None = None
    spool_material: str | None = None
    custom_fields: dict[str, Any] | None = None
    fdb_protected: bool = False
    fdb_protect_filaments: bool = False

    @model_validator(mode="after")
    def _inherit_needs_protection(self):
        if not self.fdb_protected:
            self.fdb_protect_filaments = False
        return self


class ManufacturerUpdate(BaseModel):
    name: str | None = None
    url: str | None = None
    empty_spool_weight_g: FiniteFloat | None = None
    spool_outer_diameter_mm: FiniteFloat | None = None
    spool_width_mm: FiniteFloat | None = None
    spool_material: str | None = None
    custom_fields: dict[str, Any] | None = None
    fdb_protected: bool | None = None
    fdb_protect_filaments: bool | None = None


class ManufacturerSummaryResponse(BaseModel):
    """Lightweight manufacturer representation for nested responses (e.g. in FilamentDetailResponse).
    Omits computed aggregate fields that are only meaningful in dedicated manufacturer endpoints."""

    id: int
    name: str
    url: str | None
    logo_file: str | None = None
    label_logo_file: str | None = None
    empty_spool_weight_g: float | None = None
    spool_outer_diameter_mm: float | None = None
    spool_width_mm: float | None = None
    spool_material: str | None = None
    custom_fields: dict[str, Any] | None
    fdb_protected: bool = False
    fdb_protect_filaments: bool = False

    @computed_field
    @property
    def logo_url(self) -> str | None:
        if self.logo_file:
            return f"/api/v1/manufacturers/{self.id}/logo"
        return None

    @computed_field
    @property
    def label_logo_url(self) -> str | None:
        if self.label_logo_file:
            return f"/api/v1/manufacturers/{self.id}/label-logo"
        return None

    class Config:
        from_attributes = True


class ManufacturerResponse(ManufacturerSummaryResponse):
    valuation: InventoryValuation | None = Field(None, exclude_if=lambda value: value is None)
    filament_count: int = 0
    spool_count: int = 0
    archived_spool_count: int = 0
    total_price_available: float = 0.0
    remaining_price_available: float = 0.0
    total_price_all: float = 0.0
    materials: list[str] = []


class ColorFilterStop(BaseModel):
    id: int
    hex: str


class ColorCreate(BaseModel):
    name: str
    hex_code: str
    custom_fields: dict[str, Any] | None = None

    @field_validator("hex_code")
    @classmethod
    def validate_hex_code(cls, value: str) -> str:
        return normalize_hex_color_if_valid(value)


class ColorUpdate(BaseModel):
    name: str | None = None
    hex_code: str | None = None
    custom_fields: dict[str, Any] | None = None

    @field_validator("hex_code")
    @classmethod
    def validate_hex_code(cls, value: str | None) -> str | None:
        if value is None:
            raise ValueError("hex_code cannot be null")
        return normalize_hex_color_if_valid(value)


class ColorResponse(BaseModel):
    id: int
    name: str
    hex_code: str
    custom_fields: dict[str, Any] | None = None
    usage_count: int = 0
    filament_count: int | None = Field(None, exclude_if=lambda value: value is None)
    spool_count: int | None = Field(None, exclude_if=lambda value: value is None)

    class Config:
        from_attributes = True


class CatalogColorResponse(BaseModel):
    id: int
    name: str
    hex_code: str
    usage_count: int


class ColorCatalogSnapshot(BaseModel):
    items: list[CatalogColorResponse]


class FilamentColorEntry(BaseModel):
    """A single color assignment for a filament (used in create/replace)."""

    color_id: int
    position: int = 1
    display_name_override: str | None = None


class FilamentColorResponse(BaseModel):
    """Color entry as returned by the API."""

    id: int
    color_id: int
    position: int
    display_name_override: str | None
    color: ColorResponse | None = None

    class Config:
        from_attributes = True


class FilamentColorsReplace(BaseModel):
    """Body for PUT /filaments/{id}/colors."""

    color_mode: str = Field(..., pattern="^(single|multi)$")
    multi_color_style: str | None = Field(None, pattern="^(striped|gradient)$")
    colors: list[FilamentColorEntry] = []


class FilamentStandardProperties(BaseModel):
    filamentdb_spool_profile_id: int | None = Field(None, gt=0, strict=True)
    filamentdb_spool_image_file: str | None = None

    @field_validator('filamentdb_spool_image_file')
    @classmethod
    def validate_spool_image_file(cls, value: str | None) -> str | None:
        return normalize_spool_image_file(value)

    manufacturer_sku: str | None = None
    datasheet_url: str | None = None
    image_url: str | None = None
    is_discontinued: bool = False
    drying_temp_c: FiniteFloat | None = None
    drying_time_hours: FiniteFloat | None = None
    drying_interval_days: int | None = Field(None, gt=0)
    softening_temp_c: FiniteFloat | None = None
    cooling_fan_range_percent: NumericRange | None = None
    chamber_temp_c: FiniteFloat | None = None
    max_volumetric_speed_mm3_s: FiniteFloat | None = None
    flow_ratio: FiniteFloat | None = None
    pressure_advance_k: FiniteFloat | None = None
    ams_compatibility: list[str] | None = None
    build_plate_compatibility: list[str] | None = None
    price_currency: str | None = Field(None, pattern="^[A-Z]{3}$")

    @field_validator("cooling_fan_range_percent")
    @classmethod
    def validate_fan_range(cls, value: NumericRange | None) -> NumericRange | None:
        if value is not None and any(
            endpoint is not None and not 0 <= endpoint <= 100
            for endpoint in (value.min, value.max)
        ):
            raise ValueError("fan percentage must be between 0 and 100")
        return value


class FilamentCreate(FilamentStandardProperties):
    manufacturer_id: int
    designation: str
    material_type: str
    material_subgroup: str | None = None
    is_abrasive: bool | None = None
    diameter_mm: FiniteFloat
    manufacturer_color_name: str | None = None
    finish_type: str | None = None
    raw_material_weight_g: FiniteFloat | None = None
    default_spool_weight_g: FiniteFloat | None = None
    low_stock_threshold_g: FiniteFloat | None = Field(None, ge=0)
    spool_outer_diameter_mm: FiniteFloat | None = None
    spool_width_mm: FiniteFloat | None = None
    spool_material: str | None = None
    price: FiniteFloat | None = None
    shop_url: str | None = None
    density_g_cm3: FiniteFloat | None = None
    extruder_temp_range_c: NumericRange | None = None
    bed_temp_range_c: NumericRange | None = None
    color_mode: str = "single"
    multi_color_style: str | None = None
    custom_fields: dict[str, Any] | None = None
    custom_field_definitions: EntityExtraFieldDefinitions | None = (
        optional_entity_definitions_field()
    )
    colors: list[FilamentColorEntry] | None = None
    fdb_protected: bool = False


class ResolveFilamentFromTagRequest(BaseModel):
    brand: str | None = None
    type: str | None = None
    subtype: str | None = None
    color_hex: str | None = None
    min_temp: int | float | str | None = None
    max_temp: int | float | str | None = None
    diameter: float | str | None = None

    @field_validator("min_temp", "max_temp", "diameter")
    @classmethod
    def validate_finite_tag_number(cls, value: float | str | None) -> int | float | str | None:
        if value is None:
            return value
        try:
            number = float(value)
        except ValueError:
            return value
        except OverflowError as exc:
            raise ValueError("value must be a finite number") from exc
        if not isfinite(number):
            raise ValueError("value must be a finite number")
        return value


class ResolveFilamentFromTagResponse(BaseModel):
    filament_id: int
    filament_created: bool
    filament_updated: bool
    manufacturer_id: int
    manufacturer_name: str
    manufacturer_created: bool
    material_type: str
    designation: str
    min_temp: int | None = None
    max_temp: int | None = None
    system_extra_fields_created: list[str] = []


class FilamentUpdate(FilamentStandardProperties):
    manufacturer_id: int | None = None
    designation: str | None = None
    material_type: str | None = None
    material_subgroup: str | None = None
    is_abrasive: bool | None = None
    diameter_mm: FiniteFloat | None = None
    manufacturer_color_name: str | None = None
    finish_type: str | None = None
    raw_material_weight_g: FiniteFloat | None = None
    default_spool_weight_g: FiniteFloat | None = None
    low_stock_threshold_g: FiniteFloat | None = Field(None, ge=0)
    spool_outer_diameter_mm: FiniteFloat | None = None
    spool_width_mm: FiniteFloat | None = None
    spool_material: str | None = None
    price: FiniteFloat | None = None
    shop_url: str | None = None
    density_g_cm3: FiniteFloat | None = None
    extruder_temp_range_c: NumericRange | None = None
    bed_temp_range_c: NumericRange | None = None
    color_mode: str | None = None
    multi_color_style: str | None = None
    fdb_protected: bool | None = None
    custom_fields: dict[str, Any] | None = None
    custom_field_definitions: EntityExtraFieldDefinitions | None = (
        optional_entity_definitions_field()
    )


class FilamentResponse(FilamentStandardProperties):
    filamentdb_spool_profile_id: int | None = Field(None, gt=0, strict=True, exclude_if=lambda value: value is None)
    label_field_aliases: dict[str, str | dict[str, Any]] | None = None
    filamentdb_spool_image_file: str | None = Field(None, exclude_if=lambda value: value is None)
    id: int
    manufacturer_id: int
    designation: str
    material_type: str
    material_subgroup: str | None
    is_abrasive: bool | None = None
    diameter_mm: float
    manufacturer_color_name: str | None
    finish_type: str | None
    raw_material_weight_g: float | None
    default_spool_weight_g: float | None
    low_stock_threshold_g: float | None = None
    spool_outer_diameter_mm: float | None = None
    spool_width_mm: float | None = None
    spool_material: str | None = None
    price: float | None
    shop_url: str | None
    density_g_cm3: float | None
    extruder_temp_range_c: NumericRange | None = None
    bed_temp_range_c: NumericRange | None = None
    color_mode: str
    multi_color_style: str | None
    fdb_protected: bool = False
    custom_fields: dict[str, Any] | None
    custom_field_definitions: EntityExtraFieldDefinitions | None = (
        optional_entity_definitions_field(omit_none=True)
    )

    @computed_field
    @property
    def abrasive(self) -> bool:
        return effective_abrasive(self)

    @computed_field
    @property
    def min_nozzle_mm(self) -> float | None:
        return min_nozzle_mm(self)

    class Config:
        from_attributes = True


class FilamentDetailResponse(FilamentResponse):
    manufacturer: ManufacturerSummaryResponse | None = None
    spool_count: int = 0
    total_remaining_weight_g: float | None = None
    spool_status_ids: list[int] = []
    colors: list[FilamentColorResponse] = []

    @computed_field
    @property
    def fdb_protected_by_manufacturer(self) -> bool:
        m = self.manufacturer
        return bool(m and m.fdb_protected and m.fdb_protect_filaments)


class FilamentListItem(FilamentDetailResponse):
    unknown_remaining_weight_spool_count: int | None = Field(None, exclude_if=lambda value: value is None)
    record_token: str | None = Field(None, exclude_if=lambda value: value is None)


class BulkFilamentUpdateRequest(BaseModel):
    filament_ids: list[int] = Field(..., min_length=1)
    price: FiniteFloat | None = None
    diameter_mm: FiniteFloat | None = None
    default_spool_weight_g: FiniteFloat | None = None
    density_g_cm3: FiniteFloat | None = None
    # Explicit null clears the threshold, omitting the field leaves it unchanged.
    low_stock_threshold_g: FiniteFloat | None = Field(None, ge=0)


class BulkFilamentDeleteRequest(BaseModel):
    filament_ids: list[int] = Field(..., min_length=1)
    force: bool = False
