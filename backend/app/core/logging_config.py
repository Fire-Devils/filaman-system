import fcntl
import logging
import logging.handlers
import os
import sys
import time
import uuid
from contextvars import ContextVar
from pathlib import Path

from pythonjsonlogger import jsonlogger

from app.core.config import DATA_DIR, settings

request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)


def get_request_id() -> str | None:
    return request_id_ctx.get()


def set_request_id(request_id: str | None) -> None:
    request_id_ctx.set(request_id)


class CustomJsonFormatter(jsonlogger.JsonFormatter):
    def add_fields(self, log_record, record, message_dict):
        super().add_fields(log_record, record, message_dict)

        log_record["timestamp"] = self.formatTime(record, self.datefmt)
        log_record["level"] = record.levelname
        log_record["logger"] = record.name

        request_id = get_request_id()
        if request_id:
            log_record["request_id"] = request_id

        if record.exc_info:
            log_record["exception"] = self.formatException(record.exc_info)


# ── File logging for support tickets ────────────────────────────────────────

LOG_FILE_PREFIX = "app-"
LOG_FILE_BYTES_PER_WORKER = 2 * 1024 * 1024
# One live file plus one rotated backup per worker, together <= 2 MB.
_LOG_FILE_MAX_BYTES = LOG_FILE_BYTES_PER_WORKER // 2
_LOG_BACKUP_COUNT = 1
# Leftovers of ended workers: bounded by count, total size and age.
LOG_KEEP_DEAD_FILES = 8
LOG_KEEP_DEAD_BYTES = 10 * 1024 * 1024
LOG_KEEP_DEAD_SECONDS = 7 * 24 * 3600
_MAX_RECORD_CHARS = 32 * 1024

FILE_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s"
FILE_LOG_DATEFMT = "%Y-%m-%dT%H:%M:%S%z"

# Loggers whose records never reach the file (access logs carry IPs and URLs).
_FILE_EXCLUDED = ("uvicorn.access", "gunicorn.access")
# Third-party loggers that only appear from WARNING on (URLs may carry tokens).
_FILE_QUIET = ("httpx", "httpcore", "sqlalchemy", "uvicorn", "gunicorn", "urllib3")

_file_handler: logging.Handler | None = None
_lock_fd: int | None = None
_stderr_notice_at = 0.0


def _under(name: str, prefixes: tuple[str, ...]) -> bool:
    return any(name == p or name.startswith(p + ".") for p in prefixes)


class _FileLogFilter(logging.Filter):
    """Adds the request id and applies the file-only level rules."""

    def __init__(self, own_prefixes: tuple[str, ...]) -> None:
        super().__init__()
        self._own = own_prefixes

    def filter(self, record: logging.LogRecord) -> bool:
        if _under(record.name, _FILE_EXCLUDED):
            return False
        if record.levelno < logging.WARNING and not _under(record.name, self._own):
            return False
        if _under(record.name, _FILE_QUIET) and record.levelno < logging.WARNING:
            return False
        record.request_id = get_request_id() or "-"
        return True


class _StdoutLevelFilter(logging.Filter):
    """Keeps stdout as it was: loggers lowered for the file still obey the old level."""

    def __init__(self, own_prefixes: tuple[str, ...], level: int) -> None:
        super().__init__()
        self._own = own_prefixes
        self._level = level

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= self._level or not _under(record.name, self._own)


class _SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Private files (0600); I/O errors never reach the application."""

    def _open(self):
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        return os.fdopen(fd, "a", encoding=self.encoding, errors="replace")

    def handleError(self, record) -> None:  # full disk, vanished directory, ...
        global _stderr_notice_at
        now = time.monotonic()
        if now - _stderr_notice_at > 300:
            _stderr_notice_at = now
            try:
                sys.stderr.write("filaman: writing the log file failed; file logging is degraded\n")
            except Exception:
                pass


class _FileFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        if len(text) > _MAX_RECORD_CHARS:
            text = text[: _MAX_RECORD_CHARS // 2] + " …[truncated]… " + text[-_MAX_RECORD_CHARS // 2:]
        return text


def _worker_id() -> str:
    return f"{LOG_FILE_PREFIX}{os.getpid()}-{int(time.time())}-{uuid.uuid4().hex[:6]}"


def resolve_log_dir() -> Path:
    return Path(settings.log_dir) if settings.log_dir else DATA_DIR / "logs"


def _lock_is_free(path: Path) -> bool:
    """True when no running process holds the worker's lock (dead worker).

    A flock dies with its process, so a reused PID cannot keep a stale file alive.
    """
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def cleanup_old_logs(log_dir: Path, own_id: str | None = None, *, now: float | None = None) -> None:
    """Remove files of ended workers; keep a bounded newest set."""
    now = time.time() if now is None else now
    try:
        locks = [p for p in log_dir.glob(LOG_FILE_PREFIX + "*.lock") if p.stem != own_id]
    except OSError:
        return
    groups = []
    for lock in locks:
        if not _lock_is_free(lock):
            continue
        files = [p for p in log_dir.glob(lock.stem + ".log*") if p.is_file()]
        try:
            mtime = max([lock.stat().st_mtime] + [f.stat().st_mtime for f in files])
            size = sum(f.stat().st_size for f in files)
        except OSError:
            continue
        groups.append((mtime, size, lock, files))
    groups.sort(key=lambda g: g[0], reverse=True)
    kept_bytes = 0
    for index, (mtime, size, lock, files) in enumerate(groups):
        kept_bytes += size
        if index < LOG_KEEP_DEAD_FILES and kept_bytes <= LOG_KEEP_DEAD_BYTES and now - mtime <= LOG_KEEP_DEAD_SECONDS:
            continue
        for path in [*files, lock]:
            try:
                path.unlink()
            except OSError:
                pass


def _plugin_logger_names() -> list[str]:
    """Top-level logger names of installed plugins (`<key>.router`)."""
    try:
        if settings.plugins_dir:
            base = Path(settings.plugins_dir)
        elif Path("/app/data").is_dir():
            base = Path("/app/data/plugins")
        else:
            return []
        return [p.name for p in base.iterdir() if p.is_dir() and p.name.isidentifier()]
    except OSError:
        return []


def flush_file_log() -> None:
    """Push buffered records to disk (the support collector reads the files)."""
    handler = _file_handler
    if handler is not None:
        try:
            handler.flush()
        except Exception:
            pass


def _detach_file_handler() -> None:
    global _file_handler, _lock_fd
    if _file_handler is not None:
        logging.getLogger().removeHandler(_file_handler)
        try:
            _file_handler.close()
        except Exception:
            pass
        _file_handler = None
    if _lock_fd is not None:
        try:
            os.close(_lock_fd)
        except OSError:
            pass
        _lock_fd = None


def setup_file_logging(log_dir: Path | None = None, *, level: int = logging.INFO) -> Path | None:
    """Attach the per-worker rotating file. Never raises; returns the file or None."""
    global _file_handler, _lock_fd
    _detach_file_handler()
    try:
        log_dir = log_dir or resolve_log_dir()
        log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(log_dir, 0o700)
        except OSError:
            pass
        worker = _worker_id()
        _lock_fd = os.open(log_dir / f"{worker}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = log_dir / f"{worker}.log"
        handler = _SafeRotatingFileHandler(
            path, maxBytes=_LOG_FILE_MAX_BYTES, backupCount=_LOG_BACKUP_COUNT,
            encoding="utf-8", delay=True,
        )
        plugin_names = _plugin_logger_names()
        handler.setLevel(level)
        handler.addFilter(_FileLogFilter(("app", *plugin_names)))
        handler.setFormatter(_FileFormatter(FILE_LOG_FORMAT, datefmt=FILE_LOG_DATEFMT))
        for name in ("app", *plugin_names):
            logging.getLogger(name).setLevel(min(level, logging.getLogger(name).getEffectiveLevel()))
        logging.getLogger().addHandler(handler)
        _file_handler = handler
        cleanup_old_logs(log_dir, worker)
        return path
    except Exception as exc:  # unwritable or full disk must never stop the app
        _detach_file_handler()
        try:
            sys.stderr.write(f"filaman: file logging disabled ({exc.__class__.__name__})\n")
        except Exception:
            pass
        return None


def setup_logging():
    # Use WARNING level in production (debug=false), INFO in development
    if settings.debug:
        log_level = getattr(logging, settings.log_level.upper(), logging.INFO)
    else:
        log_level = logging.WARNING

    handler = logging.StreamHandler(sys.stdout)
    # stdout keeps its behaviour even when app/plugin loggers are lowered for the file.
    handler.addFilter(_StdoutLevelFilter(("app", *_plugin_logger_names()), log_level))

    if settings.log_format == "json":
        formatter = CustomJsonFormatter(
            "%(timestamp)s %(level)s %(name)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )
    else:
        formatter = logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )

    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)
    root_logger.handlers = [handler]

    for logger_name in ["uvicorn", "uvicorn.access"]:
        logging.getLogger(logger_name).setLevel(log_level)

    # SQLAlchemy: only show warnings in production, info in debug
    sqlalchemy_level = logging.INFO if settings.debug else logging.WARNING
    logging.getLogger("sqlalchemy.engine").setLevel(sqlalchemy_level)
    logging.getLogger("sqlalchemy.pool").setLevel(sqlalchemy_level)

    if settings.log_to_file:
        setup_file_logging(level=min(logging.INFO, log_level))
        # A forked worker gets its own file and lock instead of sharing the parent's.
        if hasattr(os, "register_at_fork") and not getattr(setup_logging, "_fork_hook", False):
            setup_logging._fork_hook = True  # type: ignore[attr-defined]
            os.register_at_fork(after_in_child=lambda: settings.log_to_file and setup_file_logging(
                level=min(logging.INFO, logging.getLogger().level or logging.INFO)))
