"""Zuordnung von FilamentDB-Farben (Hex + Bezeichnung) zur lokalen Farbbibliothek.

Regeln:
- Je (Hex, echter Name) ein Bibliothekseintrag. Gesucht wird nach normalisiertem Hex
  (``#RRGGBBFF`` == ``#RRGGBB``) und Name (exakt, sonst ohne Gross/Klein und getrimmt).
- Ohne echten Namen (leer oder nur ein Hex-Code) wird ein vorhandener Eintrag mit gleichem Hex
  verwendet (bevorzugt mit echtem Namen, kleinste ID), sonst einer mit dem Hex als Namen angelegt.
- Bestehende Bibliotheksfarben werden nie umbenannt oder geloescht.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.filament import Color
from app.services.filamentdb_contribution_service import is_hex_only_name
from app.utils.colors import normalize_hex_color

COLOR_NAME_MAX = 100


def hex_key(hex_code: Any) -> str:
    """Vergleichsschluessel eines Hex-Codes (opak ``FF``-Alpha entspricht dem 6-stelligen Wert)."""
    try:
        normalized = normalize_hex_color(hex_code)
    except ValueError:
        return str(hex_code or "").strip().upper()
    if len(normalized) == 9 and normalized.endswith("FF"):
        return normalized[:7]
    return normalized


def name_key(name: str | None) -> str:
    return (name or "").strip().casefold()


def real_name(name: Any) -> str | None:
    """Getrimmter, auf 100 Zeichen begrenzter Name; ``None`` bei leer oder nur Hex."""
    if not isinstance(name, str):
        return None
    cleaned = name.strip()
    if not cleaned or is_hex_only_name(cleaned):
        return None
    return cleaned[:COLOR_NAME_MAX].strip()


def color_key(hex_code: Any, name: str | None) -> tuple[str, str]:
    """Schluessel fuer color_map: (Hex-Schluessel, Name-Schluessel oder '' ohne echten Namen)."""
    return hex_key(hex_code), name_key(name) if name else ""


def fdb_color_entries(fil_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Farben eines FilamentDB-Filaments in Listenreihenfolge.

    Je Eintrag: ``hex_code``, ``name`` (echter Name oder None; bei einfarbigen Filamenten mit
    ``color_name`` des Filaments als Rueckfall), ``override`` (roher FDB-Name, fuer
    ``display_name_override``), ``position`` und ``index``.
    """
    raw = fil_data.get("colors") or []
    entries: list[dict[str, Any]] = []
    for index, c in enumerate(raw):
        if not isinstance(c, dict) or not c.get("hex_code"):
            continue
        try:
            position = int(c.get("position") or 0)
        except (TypeError, ValueError):
            position = 0
        override = c.get("color_name")
        entries.append(
            {
                "hex_code": c["hex_code"],
                "name": real_name(override),
                "override": override,
                "position": position,
                "index": index,
            }
        )
    if not raw:
        hex_code = fil_data.get("hex_color")
        if hex_code:
            entries.append(
                {
                    "hex_code": hex_code,
                    "name": real_name(fil_data.get("color_name")),
                    "override": None,
                    "position": 1,
                    "index": 0,
                }
            )
    elif len(entries) == 1 and entries[0]["name"] is None:
        entries[0]["name"] = real_name(fil_data.get("color_name"))
    return entries


def fdb_color_entries_ordered(fil_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Wie ``fdb_color_entries``, in Positionsreihenfolge (ohne Position ans Ende)."""
    return sorted(
        fdb_color_entries(fil_data),
        key=lambda e: (e["position"] if e["position"] >= 1 else 10**6, e["index"]),
    )


def colors_diff(fil_data: dict[str, Any], local: list[tuple[str, str | None]]) -> dict[str, Any] | None:
    """Farbaenderung eines Filaments gegenueber der FilamentDB oder None.

    ``local``: (Hex, wirksamer Name) je Position. Eine Aenderung ist eine abweichende Hexliste oder
    ein abweichender wirksamer Name an einer Position, an der die FilamentDB einen echten Namen
    liefert (Gross/Klein und Raender zaehlen nicht). Ohne FDB-Farben keine Aenderung.
    """
    entries = fdb_color_entries_ordered(fil_data)
    if not entries:
        return None
    changed = [hex_key(e["hex_code"]) for e in entries] != [hex_key(h) for h, _n in local]
    if not changed:
        changed = any(
            e["name"] is not None and name_key(e["name"]) != name_key(local_name)
            for e, (_h, local_name) in zip(entries, local, strict=True)
        )
    if not changed:
        return None
    return {
        "field": "colors",
        "old": [{"hex_code": (h or "").lower(), "name": n} for h, n in local],
        "new": [{"hex_code": e["hex_code"].lower(), "name": e["name"]} for e in entries],
    }


@dataclass
class _Row:
    id: int
    name: str
    key: str


class ColorLibrary:
    """Bibliothek einmal geladen; neue Eintraege werden mitgefuehrt (keine Abfrage je Farbe)."""

    def __init__(self, rows: list[tuple[int, str, str]]):
        self._by_hex: dict[str, list[_Row]] = {}
        for color_id, name, hex_code in sorted(rows):
            self._add(color_id, name, hex_code)

    def _add(self, color_id: int, name: str, hex_code: str) -> None:
        self._by_hex.setdefault(hex_key(hex_code), []).append(_Row(color_id, name or "", name_key(name)))

    @classmethod
    async def load(cls, db: AsyncSession) -> ColorLibrary:
        rows = (await db.execute(select(Color.id, Color.name, Color.hex_code))).all()
        return cls([(r[0], r[1], r[2]) for r in rows])

    def find(self, hex_code: Any, name: str) -> int | None:
        candidates = self._by_hex.get(hex_key(hex_code), [])
        exact = next((r for r in candidates if r.name == name), None)
        if exact is not None:
            return exact.id
        key = name_key(name)
        folded = next((r for r in candidates if r.key == key), None)
        return folded.id if folded is not None else None

    def find_unnamed(self, hex_code: Any) -> int | None:
        candidates = self._by_hex.get(hex_key(hex_code), [])
        if not candidates:
            return None
        named = [r for r in candidates if r.name.strip() and not is_hex_only_name(r.name)]
        return (named or candidates)[0].id

    async def resolve(self, db: AsyncSession, hex_code: Any, name: str | None) -> tuple[int, bool]:
        """(Color-ID, neu angelegt). ``name`` ist ein echter Name oder None."""
        existing = self.find(hex_code, name) if name else self.find_unnamed(hex_code)
        if existing is not None:
            return existing, False
        new_name = name or str(hex_code).strip().upper()[:COLOR_NAME_MAX]
        color = Color(name=new_name, hex_code=hex_code)
        db.add(color)
        await db.flush()
        self._add(color.id, new_name, color.hex_code)
        return color.id, True
