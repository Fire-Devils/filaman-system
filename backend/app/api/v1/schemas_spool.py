from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, FiniteFloat, computed_field

from app.core.config import settings

from .schemas_entity_extra_field import (
    EntityExtraFieldDefinitions,
    optional_entity_definitions_field,
)
from .schemas_filament import FilamentDetailResponse


class SpoolStatusResponse(BaseModel):
    id: int
    key: str
    label: str
    description: str | None
    sort_order: int

    class Config:
        from_attributes = True


class LocationCreate(BaseModel):
    name: str
    identifier: str | None = None
    location_type: str | None = Field(default=None, max_length=50)
    custom_fields: dict[str, Any] | None = None
    airtight: bool = False


class LocationUpdate(BaseModel):
    name: str | None = None
    identifier: str | None = None
    location_type: str | None = Field(default=None, max_length=50)
    custom_fields: dict[str, Any] | None = None
    airtight: bool | None = None


class LocationResponse(BaseModel):
    id: int
    name: str
    identifier: str | None
    location_type: str | None = None
    custom_fields: dict[str, Any] | None
    airtight: bool = False
    spool_count: int = 0

    class Config:
        from_attributes = True


class LocationBulkTypeUpdate(BaseModel):
    location_ids: list[int] = Field(min_length=1, max_length=1000)
    location_type: str | None = Field(default=None, max_length=50)


class LocationBulkDelete(BaseModel):
    location_ids: list[int] = Field(min_length=1, max_length=1000)


class LocationBulkResult(BaseModel):
    updated: list[int] = []
    deleted: list[int] = []
    # Left alone rather than failing the whole request: locations still holding
    # active spools (delete) or printer-managed AMS slots (type change).
    skipped: list[int] = []
    not_found: list[int] = []


class SpoolCreate(BaseModel):
    filament_id: int
    status_id: int | None = None
    lot_number: str | None = None
    rfid_uid: str | None = None
    rfid_uid_2: str | None = None
    external_id: str | None = None
    location_id: int | None = None
    purchase_date: datetime | None = None
    purchase_price: FiniteFloat | None = None
    stocked_in_at: datetime | None = None
    initial_total_weight_g: FiniteFloat | None = None
    empty_spool_weight_g: FiniteFloat | None = None
    spool_core_weight_g: FiniteFloat | None = None
    remaining_weight_g: FiniteFloat | None = None
    spool_outer_diameter_mm: FiniteFloat | None = None
    spool_width_mm: FiniteFloat | None = None
    spool_material: str | None = None
    low_weight_threshold_g: int = 100
    is_refill: bool = False
    resealed: bool = False
    custom_fields: dict[str, Any] | None = None
    custom_field_definitions: EntityExtraFieldDefinitions | None = (
        optional_entity_definitions_field()
    )


class SpoolBulkCreate(SpoolCreate):
    quantity: int = Field(1, ge=1, le=100)

class SpoolUpdate(BaseModel):
    filament_id: int | None = None
    status_id: int | None = None
    lot_number: str | None = None
    rfid_uid: str | None = None
    rfid_uid_2: str | None = None
    external_id: str | None = None
    location_id: int | None = None
    purchase_date: datetime | None = None
    purchase_price: FiniteFloat | None = None
    initial_total_weight_g: FiniteFloat | None = None
    empty_spool_weight_g: FiniteFloat | None = None
    spool_core_weight_g: FiniteFloat | None = None
    spool_outer_diameter_mm: FiniteFloat | None = None
    spool_width_mm: FiniteFloat | None = None
    spool_material: str | None = None
    low_weight_threshold_g: int | None = None
    is_refill: bool | None = None
    resealed: bool | None = None
    stocked_in_at: datetime | None = None
    opened_at: datetime | None = None
    last_dried_at: datetime | None = None
    custom_fields: dict[str, Any] | None = None
    custom_field_definitions: EntityExtraFieldDefinitions | None = (
        optional_entity_definitions_field()
    )


class MoistureStatus(BaseModel):
    level: Literal["dry", "fair", "damp", "wet"]
    days_exposed: int
    reference_at: datetime
    sensitivity: Literal["high", "medium", "low"]


class SpoolMetrics(BaseModel):
    remaining_percent: float | None
    remaining_length_m: float | None
    effective_remaining_weight_g: float | None


class SpoolValuation(BaseModel):
    remaining_value: float | None


class SpoolResponse(BaseModel):
    valuation: SpoolValuation | None = Field(None, exclude_if=lambda value: value is None)
    metrics: SpoolMetrics | None = Field(None, exclude_if=lambda value: value is None)
    label_field_aliases: dict[str, str | dict[str, Any]] | None = Field(None, exclude_if=lambda value: value is None)
    id: int
    filament_id: int
    status_id: int
    lot_number: str | None
    rfid_uid: str | None
    rfid_uid_2: str | None = None
    external_id: str | None
    location_id: int | None
    purchase_date: datetime | None
    purchase_price: float | None
    stocked_in_at: datetime | None
    last_used_at: datetime | None
    opened_at: datetime | None = None
    archived_at: datetime | None = None
    last_dried_at: datetime | None = None
    resealed: bool = False
    moisture: MoistureStatus | None = None
    initial_total_weight_g: float | None
    empty_spool_weight_g: float | None
    spool_core_weight_g: float | None
    remaining_weight_g: float | None
    spool_outer_diameter_mm: float | None
    spool_width_mm: float | None
    spool_material: str | None
    low_weight_threshold_g: int
    is_refill: bool = False
    created_at: datetime
    custom_fields: dict[str, Any] | None
    custom_field_definitions: EntityExtraFieldDefinitions | None = (
        optional_entity_definitions_field(omit_none=True)
    )
    filament: FilamentDetailResponse | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def web_url(self) -> str | None:
        """Detail page in the web UI; null unless PUBLIC_URL is configured."""
        if not settings.public_url:
            return None
        return f"{settings.public_url}/spools/{self.id}"

    class Config:
        from_attributes = True


class MeasurementRequest(BaseModel):
    measured_weight_g: FiniteFloat
    event_at: datetime | None = None
    note: str | None = None


class AdjustmentRequest(BaseModel):
    adjustment_type: str
    delta_weight_g: FiniteFloat | None = None
    measured_weight_g: FiniteFloat | None = None
    event_at: datetime | None = None
    note: str | None = None


class ConsumptionRequest(BaseModel):
    delta_weight_g: FiniteFloat
    event_at: datetime | None = None
    note: str | None = None


class StatusChangeRequest(BaseModel):
    status: str
    event_at: datetime | None = None
    note: str | None = None
    meta: dict[str, Any] | None = None


class DryRequest(BaseModel):
    temp_c: float | None = Field(None, ge=0, le=300)
    duration_hours: float | None = Field(None, gt=0, le=240)
    note: str | None = None
    dried_at: datetime | None = None


class BulkDryRequest(DryRequest):
    spool_ids: list[int] = Field(..., min_length=1)


class BulkStatusChangeRequest(BaseModel):
    spool_ids: list[int]
    status: str
    note: str | None = None


class BulkSpoolUpdateRequest(BaseModel):
    spool_ids: list[int] = Field(..., min_length=1)
    location_id: int | None = None
    clear_location: bool = False
    status_id: int | None = None
    low_weight_threshold_g: int | None = None
    empty_spool_weight_g: FiniteFloat | None = None
    spool_core_weight_g: FiniteFloat | None = None
    clear_spool_core_weight: bool = False
    purchase_price: FiniteFloat | None = None
    resealed: bool | None = None
    custom_fields: dict[str, Any] | None = None


class BulkSpoolDeleteRequest(BaseModel):
    spool_ids: list[int] = Field(..., min_length=1)
    permanent: bool = False

class MoveLocationRequest(BaseModel):
    location_id: int | None
    event_at: datetime | None = None
    note: str | None = None


class SpoolEventColor(BaseModel):
    hex_code: str
    name: str | None = None


class SpoolEventResponse(BaseModel):
    id: int
    # None once the spool was deleted permanently.
    spool_id: int | None
    filament_id: int | None = None
    event_type: str
    event_at: datetime
    user_id: int | None
    device_id: int | None
    source: str | None
    delta_weight_g: float | None
    measured_weight_g: float | None
    from_status_id: int | None
    to_status_id: int | None
    from_location_id: int | None
    to_location_id: int | None
    note: str | None
    meta: dict[str, Any] | None
    # Enriched filament context (populated by the all-events listing); may be
    # null when the spool or its filament has since been deleted.
    manufacturer_name: str | None = None
    manufacturer_color_name: str | None = None
    filament_name: str | None = Field(default=None, exclude_if=lambda value: value is None)
    material_type: str | None = None
    # Current location of the spool (not the location at event time).
    location_name: str | None = None
    colors: list[SpoolEventColor] | None = None

    class Config:
        from_attributes = True


class DeviceMeasurementRequest(BaseModel):
    rfid_uid: str | None = None
    external_id: str | None = None
    measured_weight_g: FiniteFloat
    event_at: datetime | None = None
