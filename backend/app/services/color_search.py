"""Color filtering shared by paginated inventory lists."""

from colorsys import rgb_to_hsv
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import LargeBinary, cast, func, or_, select

from app.models import Color, Filament, FilamentColor
from app.utils.colors import normalize_hex_color


def filament_has_named_color():
    return Filament.filament_colors.any(FilamentColor.color.has(func.length(Color.name) > 0))


def filament_color_filter(
    names: list[str] | None, unassigned: bool, dialect: str, color_ids: list[int] | None = None,
):
    if len(names or []) + len(color_ids or []) > 200 or any(len(name) > 100 for name in names or []):
        raise HTTPException(422, detail={"message": "Select up to 200 color names or IDs. Names may have up to 100 characters."})
    max_color_id = 2**31 - 1 if dialect == "postgresql" else 2**63 - 1
    if any(not 1 <= color_id <= max_color_id for color_id in color_ids or []):
        raise HTTPException(422, detail={"message": "Color ID is outside the supported range."})
    if not names and not color_ids and not unassigned:
        return None
    # MySQL's default text collation folds case; browser color names are exact.
    binary = dialect in {"mysql", "mariadb"}
    name_column = cast(Color.name, LargeBinary) if binary else Color.name
    values = [name.encode("utf-8") for name in names or []] if binary else names
    conditions = []
    if names:
        conditions.append(Filament.filament_colors.any(FilamentColor.color.has(name_column.in_(values))))
    if color_ids:
        conditions.append(Filament.filament_colors.any(FilamentColor.color_id.in_(color_ids)))
    if unassigned:
        conditions.append(~filament_has_named_color())
    return or_(*conditions)


Percentage = Annotated[float, Field(ge=0, le=100)]
Hue = Annotated[float, Field(ge=0, le=360)]
HSV_TOLERANCE = 1e-9


class ColorRangeFilter(BaseModel):
    mode: Literal["none", "color", "black", "white", "grey"]
    harmony: Literal["single", "complementary", "triadic"] = "single"
    hue_from: Hue = Field(0, alias="hueFrom")
    hue_to: Hue = Field(360, alias="hueTo")
    saturation_from: Percentage = Field(0, alias="saturationFrom")
    saturation_to: Percentage = Field(100, alias="saturationTo")
    value_from: Percentage = Field(0, alias="valueFrom")
    value_to: Percentage = Field(100, alias="valueTo")
    neutral_value_from: Percentage | None = Field(None, alias="neutralValueFrom")
    neutral_value_to: Percentage | None = Field(None, alias="neutralValueTo")
    neutral_saturation_to: Percentage | None = Field(None, alias="neutralSaturationTo")
    include_transparent: bool = Field(False, alias="includeTransparent")

    def matches(self, raw_hex: str) -> bool:
        try:
            color = normalize_hex_color(raw_hex)[1:]
        except ValueError:
            return False
        transparent = len(color) == 8 and color[-2:] != "FF"
        if transparent and not self.include_transparent:
            return False
        if self.mode == "none":
            return transparent
        hue, saturation, value = rgb_to_hsv(*(int(color[i : i + 2], 16) / 255 for i in (0, 2, 4)))
        if self.mode == "color":
            span = self.hue_to - self.hue_from
            offsets = {"single": (0,), "complementary": (0, 180), "triadic": (0, 120, 240)}[self.harmony]
            distances = ((hue * 360 - self.hue_from - offset) % 360 for offset in offsets)
            # Keep mathematically exact endpoints inclusive after floating-point conversion.
            if abs(span) < 360 and not any(
                distance <= span % 360 + HSV_TOLERANCE or distance >= 360 - HSV_TOLERANCE
                for distance in distances
            ):
                return False
            saturation_range = sorted((self.saturation_from, self.saturation_to))
            value_range = sorted((self.value_from, self.value_to))
        else:
            start, end, maximum_saturation = {
                "black": (0, 20, 20), "white": (80, 100, 10), "grey": (35, 65, 10)
            }[self.mode]
            saturation_range = (0, self.neutral_saturation_to if self.neutral_saturation_to is not None else maximum_saturation)
            value_range = sorted((
                self.neutral_value_from if self.neutral_value_from is not None else start,
                self.neutral_value_to if self.neutral_value_to is not None else end,
            ))
        return (
            saturation_range[0] - HSV_TOLERANCE <= saturation * 100 <= saturation_range[1] + HSV_TOLERANCE
            and value_range[0] - HSV_TOLERANCE <= value * 100 <= value_range[1] + HSV_TOLERANCE
        )


async def filament_color_range_filter(db, raw: str):
    try:
        color_filter = ColorRangeFilter.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(status_code=422, detail="Invalid color filter") from None
    if color_filter.mode == "none" and not color_filter.include_transparent:
        return None
    codes = (await db.scalars(select(Color.hex_code).distinct())).all()
    matching = [code for code in codes if color_filter.matches(code)]
    return Filament.filament_colors.any(FilamentColor.color.has(Color.hex_code.in_(matching)))
