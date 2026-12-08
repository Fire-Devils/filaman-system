"""JSON data file for support tickets (contract: docs/support-messages.md, "JSON-Dateien").

The file (for example the MQTT debug export of a printer) is parsed, masked on the
server and re-serialized compactly before it is stored or sent. The browser masks
it as well, but the server never trusts that.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from app.core.log_redaction import Redactor

MAX_DATA_FILE_BYTES = 2 * 1024 * 1024
# Same limits as the FilaMan-DB (check_data_file there): deeper or larger files are refused.
MAX_DEPTH = 32
MAX_VALUES = 1_000_000
MASK = "***"

# Same words as backend/app/core/log_redaction.py and frontend/src/lib/debug-log-export.ts.
_SECRET_KEY_RE = re.compile(
    r"pass|secret|token|apikey|accesscode|credential|privatekey|auth|cookie|session|serial|devid|email|ssid|psk|host|username|ipaddr|macaddr"
)
_SECRET_WORDS = {"sn", "ip", "mac", "user", "pw", "pwd"}
_TOPIC_DEVICE_RE = re.compile(r"(^|/)device/[^/]+")
_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass
class DataFile:
    name: str
    data: bytes


def key_words(key: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).lower()
    return [w for w in re.split(r"[^a-z0-9]+", spaced) if w]


def is_secret_key(key: str) -> bool:
    words = key_words(key)
    return any(w in _SECRET_WORDS for w in words) or bool(_SECRET_KEY_RE.search("".join(words)))


def sanitize_filename(name: str | None) -> str:
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    if base.lower().endswith(".json"):
        base = base[:-5]
    base = _NAME_RE.sub("_", base).strip("._")[:80] or "data"
    return f"{base}.json"


def _mask_string(text: str, redactor: Redactor) -> str:
    return _TOPIC_DEVICE_RE.sub(r"\1device/" + MASK, redactor.redact(text))


def check_shape(value: Any) -> None:
    """Refuse nesting deeper than MAX_DEPTH or more than MAX_VALUES values (iterative, no recursion)."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    count = 0
    while stack:
        item, depth = stack.pop()
        count += 1
        if count > MAX_VALUES:
            raise ValueError("data_file_invalid")
        if isinstance(item, dict):
            if depth > MAX_DEPTH:
                raise ValueError("data_file_invalid")
            stack.extend((v, depth + 1) for v in item.values())
        elif isinstance(item, list):
            if depth > MAX_DEPTH:
                raise ValueError("data_file_invalid")
            stack.extend((v, depth + 1) for v in item)


def redact_json(value: Any, redactor: Redactor, depth: int = 0) -> Any:
    if depth > MAX_DEPTH:
        raise ValueError("data_file_invalid")
    if isinstance(value, str):
        return _mask_string(value, redactor)
    if isinstance(value, dict):
        return {
            str(k): MASK if is_secret_key(str(k)) else redact_json(v, redactor, depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_json(v, redactor, depth + 1) for v in value]
    return value


def build_data_file(raw: bytes, filename: str | None, redactor: Redactor) -> DataFile:
    """Validate, mask and compact. Raises ``ValueError`` with the DB error code as text."""
    if not raw:
        raise ValueError("data_file_invalid")
    if len(raw) > MAX_DATA_FILE_BYTES:
        raise ValueError("data_file_too_large")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError("data_file_invalid") from None
    if not isinstance(parsed, (dict, list)):
        raise ValueError("data_file_invalid")
    check_shape(parsed)
    try:
        masked = redact_json(parsed, redactor)
        data = json.dumps(masked, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (RecursionError, TypeError, ValueError):
        raise ValueError("data_file_invalid") from None
    if len(data) > MAX_DATA_FILE_BYTES:
        raise ValueError("data_file_too_large")
    return DataFile(sanitize_filename(filename), data)
