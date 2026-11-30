"""Collects the masked log bundle attached to support tickets.

Reads the per-worker log files, merges them by time and appends environment,
driver state and browser errors. The result is always masked; if masking fails
an exception is raised, never unmasked text.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.core import logging_config
from app.core.log_redaction import Redactor, collect_known_secrets

logger = logging.getLogger(__name__)

MAX_TOTAL_BYTES = 200 * 1024
MAX_SECTIONS_BYTES = 60 * 1024
MAX_ENV_BYTES = 4 * 1024
MAX_HEALTH_BYTES = 36 * 1024
MAX_PRINTER_HEALTH_BYTES = 6 * 1024
MAX_BROWSER_BYTES = 20 * 1024
MAX_ENTRY_BYTES = 16 * 1024
RECENT_ENTRIES = 500
OLDER_WARNING_ENTRIES = 300
OLDER_WARNING_WINDOW = timedelta(hours=24)
MAX_CONTEXT_BYTES = 8 * 1024
MAX_BROWSER_ERRORS = 50

_ENTRY_START = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4}) ([A-Z]+) ")


@dataclass
class LogEntry:
    time: datetime
    level: int
    text: str


# ── reading and merging ────────────────────────────────────────────────────


def _level_number(name: str) -> int:
    value = logging.getLevelName(name)
    return value if isinstance(value, int) else logging.INFO


def parse_entries(text: str) -> list[LogEntry]:
    """Split a log file into entries; continuation lines stay with their entry."""
    entries: list[LogEntry] = []
    current: list[str] | None = None
    meta: tuple[datetime, int] | None = None

    def flush() -> None:
        if current is not None and meta is not None:
            entries.append(LogEntry(meta[0], meta[1], "\n".join(current)))

    for line in text.split("\n"):
        match = _ENTRY_START.match(line)
        if match:
            flush()
            try:
                stamp = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S%z")
            except ValueError:
                current, meta = None, None
                continue
            current, meta = [line], (stamp, _level_number(match.group(2)))
        elif current is not None:
            current.append(line)
    flush()
    return entries


def read_log_entries(log_dir: Path) -> list[LogEntry]:
    """All entries of all worker files, oldest first, without duplicates (blocking I/O)."""
    try:
        files = sorted(p for p in log_dir.glob(logging_config.LOG_FILE_PREFIX + "*.log*") if p.is_file())
    except OSError:
        return []
    entries: list[LogEntry] = []
    for path in files:
        try:
            entries.extend(parse_entries(path.read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    seen: set[str] = set()
    unique = []
    for entry in sorted(entries, key=lambda e: e.time):  # stable: keeps file order for ties
        if entry.text in seen:
            continue
        seen.add(entry.text)
        unique.append(entry)
    return unique


def select_entries(entries: list[LogEntry], now: datetime) -> list[int]:
    """Indices to keep: last 500 from INFO up, plus up to 300 older WARNING+ of the last 24 h."""
    candidates = [i for i, e in enumerate(entries) if e.level >= logging.INFO]
    recent = candidates[-RECENT_ENTRIES:]
    older = [
        i
        for i in candidates[:-RECENT_ENTRIES]
        if entries[i].level >= logging.WARNING and now - entries[i].time <= OLDER_WARNING_WINDOW
    ]
    return sorted(older[-OLDER_WARNING_ENTRIES:] + recent)


# ── rendering ──────────────────────────────────────────────────────────────


def _bytes(text: str) -> int:
    return len(text.encode("utf-8"))


def shorten_middle(text: str, limit: int) -> str:
    """Cut the middle of an overlong text and say so; result stays within ``limit`` bytes."""
    if _bytes(text) <= limit:
        return text
    marker = "\n… [gekürzt] …\n"
    half = max((limit - _bytes(marker)) // 2, 0)
    head = text.encode("utf-8")[:half].decode("utf-8", "ignore")
    tail = text.encode("utf-8")[-half:].decode("utf-8", "ignore") if half else ""
    return head + marker + tail


def _omitted(count: int) -> str:
    return f"… {count} Einträge ausgelassen …"


def render_entries(texts: list[str], kept: list[int], total: int) -> str:
    """Join kept entries; every gap (also at the ends) gets a marker line."""
    lines: list[str] = []
    previous = -1
    for index in kept:
        if index - previous - 1 > 0:
            lines.append(_omitted(index - previous - 1))
        lines.append(texts[index])
        previous = index
    if total - previous - 1 > 0:
        lines.append(_omitted(total - previous - 1))
    return "\n".join(lines)


def fit_entries(entries: list[LogEntry], texts: list[str], kept: list[int], budget: int) -> str:
    """Drop the oldest INFO entries first, then the oldest WARNING+, until the text fits."""
    total = len(entries)
    order = [i for i in kept if entries[i].level < logging.WARNING] + [
        i for i in kept if entries[i].level >= logging.WARNING
    ]

    def build(dropped: int) -> str:
        gone = set(order[:dropped])
        return render_entries(texts, [i for i in kept if i not in gone], total)

    if _bytes(build(0)) <= budget:
        return build(0)
    low, high = 0, len(order)  # build(low) too big, build(high) = only markers
    while high - low > 1:
        mid = (low + high) // 2
        if _bytes(build(mid)) <= budget:
            high = mid
        else:
            low = mid
    result = build(high)
    return result if _bytes(result) <= budget else shorten_middle(result, budget)


# ── sections ───────────────────────────────────────────────────────────────


def _install_type() -> str:
    if os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("HASSIO_TOKEN"):
        return "homeassistant-addon"
    if Path("/.dockerenv").exists() or Path("/app/version.txt").is_file():
        return "docker"
    return "source"


def _db_type() -> str:
    from app.core.config import settings

    return settings.database_url.split(":", 1)[0].split("+", 1)[0] or "unknown"


async def _plugin_summaries(db: Any) -> list[dict[str, Any]]:
    from app.models.plugin import InstalledPlugin

    rows = (await db.execute(select(InstalledPlugin).order_by(InstalledPlugin.plugin_key))).scalars().all()
    return [
        {"key": p.plugin_key, "version": p.version, "type": p.plugin_type, "active": bool(p.is_active)}
        for p in rows[:60]
    ]


async def collect_support_context(db: Any) -> dict[str, Any]:
    """Small structured facts for the ticket ``context`` field (max. 8 KB, no hostname)."""
    from app.core.fdb_http import installed_version

    context: dict[str, Any] = {
        "filaman_version": installed_version(),
        "db_type": _db_type(),
        "install_type": _install_type(),
        "plugins": await _plugin_summaries(db),
    }
    while _bytes(json.dumps(context, ensure_ascii=False)) > MAX_CONTEXT_BYTES and context["plugins"]:
        context["plugins"] = context["plugins"][: len(context["plugins"]) // 2]
    return context


def _driver_health() -> dict[str, Any]:
    from app.core.shared_health import shared_health_store
    from app.plugins.manager import plugin_manager

    try:
        health = plugin_manager.get_health() if plugin_manager.drivers else shared_health_store.read_all()
    except Exception:
        logger.warning("Could not read driver health for the support log", exc_info=True)
        return {"error": "unavailable"}
    return {str(printer_id): value for printer_id, value in sorted(health.items())}


def _health_text(health: dict[str, Any], redactor: Redactor) -> str:
    parts = []
    for printer_id, value in health.items():
        try:
            line = json.dumps({printer_id: value}, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            line = json.dumps({printer_id: "unserializable"})
        parts.append(shorten_middle(redactor.redact(line), MAX_PRINTER_HEALTH_BYTES))
    return "\n".join(parts) if parts else "(keine Drucker-Treiber aktiv)"


_BROWSER_FIELDS = ("kind", "message", "method", "path", "status", "request_id", "time", "stack")


def _browser_text(browser_errors: Any, redactor: Redactor) -> str:
    if not isinstance(browser_errors, list):
        return "(keine)"
    lines = []
    for item in browser_errors[-MAX_BROWSER_ERRORS:]:
        if not isinstance(item, dict):
            continue
        clean = {
            key: (redactor.redact(item[key][:20_000])[:800] if isinstance(item[key], str) else item[key])
            for key in _BROWSER_FIELDS
            if key in item and isinstance(item[key], (str, int, float, bool, type(None)))
        }
        lines.append(redactor.redact(json.dumps(clean, ensure_ascii=False, sort_keys=True)))
    return "\n".join(lines) if lines else "(keine)"


def _newest_lines(text: str, limit: int) -> str:
    lines = text.split("\n")
    kept: list[str] = []
    size = 0
    for line in reversed(lines):
        size += _bytes(line) + 1
        if size > limit:
            break
        kept.append(line)
    if len(kept) < len(lines):
        kept.append(_omitted(len(lines) - len(kept)))
    return "\n".join(reversed(kept))


def _section(title: str, body: str) -> str:
    return f"===== {title} =====\n{body}\n"


def assemble_support_log(
    *,
    redactor: Redactor,
    environment: dict[str, Any],
    health: dict[str, Any],
    browser_errors: Any,
    entries: list[LogEntry],
    now: datetime,
) -> str:
    """Build the final text (blocking, pure). Raises if masking fails."""
    env_text = json.dumps(environment, ensure_ascii=False, sort_keys=True, indent=1)
    # Mask before shortening: a secret cut in half would no longer be recognised.
    masked_env = shorten_middle(redactor.redact(env_text), MAX_ENV_BYTES)
    masked_health = _health_text(health, redactor)
    masked_browser = _browser_text(browser_errors, redactor)

    masked_health = _newest_lines(masked_health, MAX_HEALTH_BYTES)
    masked_browser = _newest_lines(masked_browser, MAX_BROWSER_BYTES)
    head = (
        _section("Umgebung", masked_env)
        + _section("Treiber-Zustand", masked_health)
        + _section("Browserfehler", masked_browser)
    )
    if _bytes(head) > MAX_SECTIONS_BYTES:
        head = shorten_middle(head, MAX_SECTIONS_BYTES) + "\n"

    selected = select_entries(entries, now)
    texts = [""] * len(entries)
    for index in selected:
        texts[index] = shorten_middle(redactor.redact(entries[index].text), MAX_ENTRY_BYTES)

    log_header = "===== App-Log =====\n"
    budget = MAX_TOTAL_BYTES - _bytes(head) - _bytes(log_header) - 1
    body = fit_entries(entries, texts, selected, budget) if entries else "(keine Einträge)"
    result = head + log_header + body + "\n"
    if _bytes(result) > MAX_TOTAL_BYTES:  # defensive; budgets above make this unreachable
        result = shorten_middle(result, MAX_TOTAL_BYTES)
    return result


async def collect_support_log(db: Any, browser_errors: Any = None) -> str:
    """Masked support log, UTF-8, at most 200 KB. Raises instead of returning unmasked text."""
    secrets, serials, usernames = await collect_known_secrets(db)
    environment = await collect_support_context(db)
    health = _driver_health()
    redactor = Redactor(secrets=secrets, serials=serials, usernames=usernames)
    log_dir = logging_config.resolve_log_dir()

    def work() -> str:
        logging_config.flush_file_log()
        return assemble_support_log(
            redactor=redactor,
            environment=environment,
            health=health,
            browser_errors=browser_errors,
            entries=read_log_entries(log_dir),
            now=datetime.now(timezone.utc),
        )

    return await asyncio.to_thread(work)
