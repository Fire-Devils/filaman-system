from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Integer, String, Text, event, false, func, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, TZDateTime


class SpoolStatus(Base, TimestampMixin):
    __tablename__ = "spool_statuses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(
        String(50), nullable=False, unique=True, index=True
    )
    label: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_system: Mapped[bool] = mapped_column(default=False)

    spools: Mapped[list["Spool"]] = relationship(back_populates="status")
    events_from: Mapped[list["SpoolEvent"]] = relationship(
        back_populates="from_status", foreign_keys="[SpoolEvent.from_status_id]"
    )
    events_to: Mapped[list["SpoolEvent"]] = relationship(
        back_populates="to_status", foreign_keys="[SpoolEvent.to_status_id]"
    )


class Spool(Base, TimestampMixin):
    __tablename__ = "spools"
    label_field_aliases: Mapped[dict[str, str | dict[str, Any]] | None] = mapped_column(JSON, nullable=True)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    filament_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("filaments.id"), nullable=False, index=True
    )
    status_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("spool_statuses.id"), nullable=False, index=True
    )

    lot_number: Mapped[str | None] = mapped_column(
        String(100), nullable=True, index=True
    )

    rfid_uid: Mapped[str | None] = mapped_column(
        String(100), nullable=True, unique=True, index=True
    )
    # Second chip on the same physical spool (Bambu spools carry one per side).
    # Always filled after rfid_uid: the service shifts it down when the primary
    # is removed, so rfid_uid is never empty while a chip is assigned.
    rfid_uid_2: Mapped[str | None] = mapped_column(
        String(100), nullable=True, unique=True, index=True
    )
    external_id: Mapped[str | None] = mapped_column(
        String(100), nullable=True, unique=True, index=True
    )

    location_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("locations.id"), nullable=True, index=True
    )

    purchase_date: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    purchase_price: Mapped[float | None] = mapped_column(Float, nullable=True)

    stocked_in_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    # Moisture tracking: first time the spool left "new" and last drying run.
    opened_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    last_dried_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    # When the spool entered status "archived"; NULL otherwise (or unknown for old data).
    archived_at: Mapped[datetime | None] = mapped_column(
        TZDateTime(), nullable=True, index=True
    )

    initial_total_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    empty_spool_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    spool_core_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    remaining_weight_g: Mapped[float | None] = mapped_column(
        Float, nullable=True, index=True
    )

    spool_outer_diameter_mm: Mapped[float | None] = mapped_column(Float, nullable=True)
    spool_width_mm: Mapped[float | None] = mapped_column(Float, nullable=True)
    spool_material: Mapped[str | None] = mapped_column(String(100), nullable=True)

    low_weight_threshold_g: Mapped[int] = mapped_column(
        Integer, nullable=False, default=100
    )

    # Informational only: filament sold without its own spool. Never read by any
    # weight, tare, stock or statistics logic.
    is_refill: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )

    custom_fields: Mapped[dict[str, Any] | None] = mapped_column(nullable=True)
    custom_field_definitions: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )

    filament: Mapped["Filament"] = relationship(back_populates="spools")
    status: Mapped["SpoolStatus"] = relationship(back_populates="spools")
    location: Mapped["Location"] = relationship(back_populates="spools")
    # Events outlive the spool (FK ondelete SET NULL), see permanent deletion.
    events: Mapped[list["SpoolEvent"]] = relationship(
        back_populates="spool", cascade="save-update, merge", passive_deletes=True
    )
    slot_assignments: Mapped[list["PrinterSlotAssignment"]] = relationship(
        back_populates="spool"
    )
    slot_events: Mapped[list["PrinterSlotEvent"]] = relationship(back_populates="spool")
    printer_params: Mapped[list["SpoolPrinterParam"]] = relationship(
        back_populates="spool", cascade="all, delete-orphan"
    )

    @property
    def moisture(self) -> dict[str, Any] | None:
        """Moisture status; None unless status and filament are already loaded."""
        from app.services.spool_moisture import compute_moisture

        unloaded = sa_inspect(self).unloaded
        if "status" in unloaded or "filament" in unloaded:
            return None
        if self.status is None or self.filament is None:
            return None
        from app.services.material_presets import cached_interval_days

        interval = self.filament.drying_interval_days
        if interval is None:
            interval = cached_interval_days(
                self.filament.material_type, self.filament.material_subgroup
            )
        return compute_moisture(
            self.status.key,
            self.filament.material_type,
            self.filament.material_subgroup,
            self.opened_at,
            self.last_dried_at,
            interval_days=interval,
        )


class SpoolEvent(Base):
    __tablename__ = "spool_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # NULL once the spool was deleted permanently: the event stays for statistics.
    spool_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("spools.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Filament of the spool at event time, survives deleting the spool.
    filament_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("filaments.id", ondelete="SET NULL"), nullable=True, index=True
    )

    event_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    event_at: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False, index=True)

    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True, index=True
    )
    device_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("devices.id"), nullable=True, index=True
    )

    source: Mapped[str | None] = mapped_column(String(50), nullable=True)
    delta_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    measured_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)

    from_status_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("spool_statuses.id"), nullable=True
    )
    to_status_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("spool_statuses.id"), nullable=True
    )
    from_location_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("locations.id"), nullable=True
    )
    to_location_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("locations.id"), nullable=True
    )

    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    meta: Mapped[dict[str, Any] | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime(), default=func.now(), nullable=False
    )

    spool: Mapped["Spool | None"] = relationship(back_populates="events")
    filament: Mapped["Filament | None"] = relationship(foreign_keys=[filament_id], viewonly=True)
    user: Mapped["User"] = relationship(back_populates="spool_events")
    device: Mapped["Device"] = relationship(back_populates="spool_events")
    from_status: Mapped["SpoolStatus"] = relationship(
        back_populates="events_from", foreign_keys=[from_status_id]
    )
    to_status: Mapped["SpoolStatus"] = relationship(
        back_populates="events_to", foreign_keys=[to_status_id]
    )
    from_location: Mapped["Location"] = relationship(
        back_populates="events_from", foreign_keys=[from_location_id]
    )
    to_location: Mapped["Location"] = relationship(
        back_populates="events_to", foreign_keys=[to_location_id]
    )


from app.models.device import Device
from app.models.filament import Filament
from app.models.location import Location
from app.models.printer import PrinterSlotAssignment, PrinterSlotEvent
from app.models.printer_params import SpoolPrinterParam
from app.models.user import User


@event.listens_for(Spool, "before_update")
def _keep_archived_at_in_step(mapper, connection, spool: Spool) -> None:
    """Maintain archived_at when code assigns status_id directly (e.g. plugins).

    SpoolService sets the date itself; an explicitly changed date always wins.
    """
    state = sa_inspect(spool)
    history = state.attrs.status_id.history
    if not history.has_changes() or state.attrs.archived_at.history.has_changes():
        return
    archived_id = connection.execute(
        select(SpoolStatus.id).where(SpoolStatus.key == "archived")
    ).scalar()
    if archived_id is None:
        return
    if spool.status_id != archived_id:
        spool.archived_at = None
    elif spool.archived_at is None and archived_id not in (history.deleted or ()):
        # A date already set (possibly flushed before the status) is kept.
        spool.archived_at = datetime.now(timezone.utc)
