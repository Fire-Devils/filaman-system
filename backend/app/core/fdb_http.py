"""Gemeinsame Header für Anfragen an die FilaMan-DB."""

import re
from functools import lru_cache
from pathlib import Path

_VERSION_RE = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,4}(?:[-.][0-9A-Za-z.]{1,16})?$")


@lru_cache(maxsize=1)
def installed_version() -> str:
    """Installierte Version aus version.txt, sonst ``unknown``."""
    for path in (Path("/app/version.txt"), Path(__file__).resolve().parents[3] / "version.txt"):
        if path.is_file():
            version = path.read_text().strip()
            return version if _VERSION_RE.match(version) else "unknown"
    return "unknown"


def fdb_headers() -> dict[str, str]:
    """User-Agent mit der FilaMan-Version (keine Instanzkennung). Nur für die FilaMan-DB verwenden."""
    return {"User-Agent": f"FilaMan/{installed_version()}"}
