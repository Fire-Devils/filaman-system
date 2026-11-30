"""Support log: file logging, masking, collection."""

import io
import json
import logging
import os
import stat
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core import logging_config
from app.core.log_redaction import Redactor, redact_text, secrets_from_config
from app.services import support_log_service as svc
from app.services.support_log_service import LogEntry


# ── helpers ────────────────────────────────────────────────────────────────


def mask(text: str, **kwargs) -> str:
    return Redactor(**kwargs).redact(text)


@pytest.fixture
def isolated_logging():
    """Restore root handlers and logger levels touched by file logging."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    app_level = logging.getLogger("app").level
    yield
    logging_config._detach_file_handler()
    root.handlers = handlers
    root.setLevel(level)
    logging.getLogger("app").setLevel(app_level)


def stamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S%z")


# ── masking: positives ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text, leaked",
    [
        ("Authorization: Bearer abcDEF123456", "abcDEF123456"),
        ("authorization=Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA"),
        ("{'Authorization': 'Bearer xyz987654321'}", "xyz987654321"),
        ('{"authorization": "Bearer tok12345678"}', "tok12345678"),
        ('msg="{\\"Authorization\\": \\"Bearer esc12345678\\"}"', "esc12345678"),
        ("Proxy-Authorization: Basic QWxhZGRpbjpvcGVu", "QWxhZGRpbjpvcGVu"),
        ("sent Bearer Zx81Qp0aLmN3", "Zx81Qp0aLmN3"),
        ("Cookie: session=abc123; csrf_token=def456", "abc123"),
        ("Set-Cookie: sid=topsecretvalue; Path=/", "topsecretvalue"),
        ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r", "eyJzdWIi"),
        ('{"password": "pw with space"}', "pw with space"),
        ("password=hunter22", "hunter22"),
        ("passwd: s3cr3t!x", "s3cr3t!x"),
        ("{'access_code': '12345678'}", "12345678"),
        ("accessCode=ab12cd34", "ab12cd34"),
        ('{"api_key": "AKIA1234567890"}', "AKIA1234567890"),
        ("x-api-key: k_live_123456", "k_live_123456"),
        ("client_secret=abcdef123456", "abcdef123456"),
        ("refresh_token='r.t.0123456789'", "0123456789"),
        ("access_token: ya29.a0Af", "ya29.a0Af"),
        ("secret_key=SuperSecretValue", "SuperSecretValue"),
        ("DB url postgresql://filaman:dbpass99@db:5432/x", "dbpass99"),
        ("mqtts://user:pw@broker/topic", "user:pw"),
        ("GET /cb?code=abc123&state=zz", "abc123"),
        ("GET /x?api_key=zzz999&y=1", "zzz999"),
        ("https://h/p?token=t0k3n&a=b", "t0k3n"),
        ("token sess.12.AbCdEfGhIjKlMnOpQrStUv", "AbCdEfGhIjKlMnOpQrStUv"),
        ("dev.3.0123456789abcdefghijkl used", "0123456789abcdefghijkl"),
        ("-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBg\n-----END PRIVATE KEY-----", "MIIEvQIBADANBg"),
        ("-----BEGIN RSA PRIVATE KEY-----\nAAA\nBBB", "BBB"),  # unterminated
        ("fernet gAAAAABmXyZ1234567890abcdefghijklmnopqrstuv==", "gAAAAABmXyZ"),
        ("mail me at max.mustermann@example.com now", "max.mustermann"),
        ("contact jörg.müller@bücher.de", "jörg"),
        ("peer 192.168.178.23:8883 closed", "192.168.178.23"),
        ("peer 10.0.0.5", "10.0.0.5"),
        ("v6 2001:db8::ff00:42:8329 up", "ff00"),
        ("v6 fe80::1ff:fe23:4567:890a", "fe23"),
        ("v6 2001:0db8:85a3:0000:0000:8a2e:0370:7334 up", "8a2e"),
        ("mac aa:bb:cc:dd:ee:ff seen", "aa:bb:cc"),
        ("mac AA-BB-CC-DD-EE-01", "AA-BB-CC"),
        ("topic device/01S00C441700010/report", "01S00C441700010"),
        ('{"serial": "ABCD1234XYZ"}', "ABCD1234XYZ"),
        ("serial_number=SN-998877", "SN-998877"),
        ("random blob " + "aB3" * 20, "aB3aB3aB3aB3aB3aB3aB3"),
    ],
)
def test_masks(text, leaked):
    out = mask(text)
    assert leaked not in out, out


def test_known_secrets_and_variants():
    secret = "p@ss/w0rd&more"
    out = mask(f"raw {secret} enc p%40ss%2Fw0rd%26more json p@ss/w0rd&more", secrets=[secret])
    assert "w0rd" not in out and "w0rd%26" not in out


def test_known_secret_json_escaped():
    secret = 'quo"te-secret'
    out = mask('{"msg": "' + secret.replace('"', '\\"') + '"}', secrets=[secret])
    assert "te-secret" not in out


def test_short_known_secrets_do_not_destroy_the_log():
    out = mask("level on, mode ok, a=1 ab abc", secrets=["on", "ok", "a", "abc", "1"])
    assert out == "level on, mode ok, a=1 ab abc"


def test_known_secret_minimum_length_is_six():
    assert "abcde" in mask("abcde here", secrets=["abcde"])
    assert "abcdef" not in mask("abcdef here", secrets=["abcdef"])


def test_stored_serials_are_masked_consistently():
    out = mask("a ZZ-77-0001 b ZZ-77-0001 c YY-88-0002", serials=["ZZ-77-0001", "YY-88-0002"])
    assert out == "a <serial-1> b <serial-1> c <serial-2>"


def test_serial_keys_get_placeholders():
    out = mask('{"serial": "ABCD1234XYZ", "dev_id": "ABCD1234XYZ"}')
    assert out.count("<serial-1>") == 2


def test_usernames_masked_when_long_enough():
    out = mask("login by Hans Müller ok; by Bob ok", usernames=["Hans Müller", "Bob"])
    assert "Hans" not in out and "Bob ok" in out


def test_usernames_skip_reserved_words_and_paths():
    out = mask("GET /api/v1/admin/users by admin", usernames=["admin", "users"])
    assert out == "GET /api/v1/admin/users by admin"


def test_user_name_not_masked_inside_words():
    out = mask("Testing the Tester", usernames=["Test Person", "Testi"])
    assert out == "Testing the Tester"


def test_ips_get_consistent_placeholders():
    out = mask("a 192.168.1.5 b 10.0.0.9 c 192.168.1.5 d 2001:db8::1 e 2001:db8::1")
    assert out == "a <ip-1> b <ip-2> c <ip-1> d <ip-3> e <ip-3>"


def test_ip_state_is_kept_across_calls():
    redactor = Redactor()
    assert redactor.redact("x 10.1.1.1") == "x <ip-1>"
    assert redactor.redact("y 10.1.1.2 z 10.1.1.1") == "y <ip-2> z <ip-1>"


def test_macs_consistent_regardless_of_case_and_separator():
    out = mask("aa:bb:cc:dd:ee:ff and AA-BB-CC-DD-EE-FF and 00:11:22:33:44:55")
    assert out == "<mac-1> and <mac-1> and <mac-2>"


def test_fail_closed_on_internal_error(monkeypatch):
    redactor = Redactor()

    def boom(self, line):
        raise RuntimeError("boom")

    monkeypatch.setattr(Redactor, "_line", boom)
    with pytest.raises(RuntimeError):
        redactor.redact("password=abc12345")


def test_redact_rejects_non_text():
    with pytest.raises(TypeError):
        Redactor().redact(b"password=abc")  # type: ignore[arg-type]


def test_idempotent():
    once = mask("password=hunter22 from 10.0.0.1 mail a@b.de")
    assert mask(once) == once or "hunter22" not in mask(once)


# ── masking: negatives ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "2026-11-30T12:34:56+0100 INFO app.main started",
        "2026-11-30 12:34:56,789 WARNING something",
        "time 12:34:56 elapsed 00:00:01",
        "FilaMan 2.20.0 started",
        "version 2.20.0-rc1 plugin 1.4.2 api v2.3.4",
        "driver bambulab 2.14.2 loaded",
        "loopback 127.0.0.1 and 0.0.0.0 and ::1",
        "invalid 999.999.999.999 and 1.2.3 and 300.1.1.1",
        "request 3f2b8c1e-5d4a-4b7e-9c1d-0a1b2c3d4e5f done",
        "Basic information about the printer",
        "Bearer authentication is required here",
        "token_count: 5 tokens: 12",
        "token_type: bearer",
        "password_set: true",
        "token: null",
        "password: None",
        "Straße Müllerstraße Größe ÄÖÜ äöü ß fehlgeschlagen",
        "Drucker „Bürostütze“ verbunden – Düse 0,4 mm",
        "pass 3 of 5 passed",
        "mqtt topic device/report ready, ams unit 1 slot 2",
        "path /app/app/plugins/spoolmanapi/service_with_a_very_long_name_that_has_no_digits_at_all.py",
        "20261130T123456 compact stamp",
        "hash " + "a" * 64,
        "ratio 1:2:3 and 10:20:30",
        "C++ std::vector and Foo::Bar",
    ],
)
def test_leaves_harmless_text(text):
    assert mask(text) == text


def test_timestamps_survive_with_neighbouring_secrets():
    out = mask("2026-11-30T12:34:56+0100 ERROR x token=abc12345 at 12:00:00")
    assert out.startswith("2026-11-30T12:34:56+0100 ERROR x token=<redacted> at 12:00:00")


# ── masking: typical driver lines ──────────────────────────────────────────


def test_bambu_lines():
    line = (
        "2026-11-30T10:00:00+0100 INFO app.plugins.bambulab.driver [rid-1] connect "
        "mqtts://bblp:12345678@192.168.1.50:8883 serial 01S00C441700010 report topic device/01S00C441700010/report"
    )
    out = mask(line, secrets=["12345678"])
    for leaked in ("12345678", "192.168.1.50", "01S00C441700010", "bblp:"):
        assert leaked not in out
    assert out.startswith("2026-11-30T10:00:00+0100 INFO app.plugins.bambulab.driver [rid-1] connect")
    assert "8883" in out


def test_moonraker_line():
    out = mask("moonraker ws://192.168.0.77:7125/websocket?token=abcd1234efgh connected, klippy ready")
    assert "192.168.0.77" not in out and "abcd1234efgh" not in out
    assert "klippy ready" in out and "7125" in out


def test_bambuddy_line():
    out = mask('bambuddy GET http://10.1.2.3:8000/api/v1/printers x-api-key: bb_live_998877665 status=200')
    assert "10.1.2.3" not in out and "bb_live_998877665" not in out
    assert "status=200" in out


def test_json_log_line():
    line = json.dumps({
        "timestamp": "2026-11-30T10:00:00+0100", "level": "ERROR", "logger": "app.x",
        "message": "login failed for max@example.com from 192.168.5.5", "request_id": "r-1",
    })
    out = mask(line)
    assert "max@example.com" not in out and "192.168.5.5" not in out
    assert '"timestamp": "2026-11-30T10:00:00+0100"' in out


def test_stacktrace_lines_are_masked_too():
    text = 'Traceback (most recent call last):\n  File "/app/x.py", line 3\n    connect(password="pw123456")\nValueError: bad 10.2.3.4'
    out = mask(text)
    assert "pw123456" not in out and "10.2.3.4" not in out and "Traceback" in out


# ── masking: config harvesting and performance ─────────────────────────────


def test_secrets_from_config_picks_secret_keys_only():
    found = secrets_from_config({"host": "printer.lan", "access_code": "abc12345", "mode": "cloud-mode",
                                 "nested": {"api_token": "tok-98765"}, "port": 8883})
    assert {"printer.lan", "abc12345", "tok-98765"} <= set(found)
    assert "cloud-mode" not in found


def test_secrets_from_config_includes_decrypted_value(monkeypatch):
    from app.core import app_secret

    monkeypatch.setenv("FILAMAN_ENC_KEY", "test-key")
    token = app_secret.encrypt_app_secret("plain-secret-value")
    found = secrets_from_config({"password": token})
    assert token in found and "plain-secret-value" in found


def test_two_megabytes_stays_within_cpu_budget():
    sample = (
        "2026-11-30T12:34:56+0100 INFO app.plugins.x [3f2b8c1e-5d4a-4b7e] poll 192.168.1.5 ok token=abcdef123456 "
        "user a@b.de aa:bb:cc:dd:ee:ff version 2.20.0\n"
    )
    text = (sample * (2 * 1024 * 1024 // len(sample) + 1))[: 2 * 1024 * 1024]
    # Measure the redactor's work without counting time waiting for a shared runner's CPU.
    start = time.process_time()
    Redactor(secrets=["abcdef123456"], usernames=["Hans Müller"]).redact(text)
    assert time.process_time() - start < 3


@pytest.mark.parametrize(
    "payload",
    ["x" * 2_000_000, 'password="' * 200_000, "a@" * 500_000, "1.2.3." * 300_000, "abcd:" * 400_000,
     "-----BEGIN PRIVATE KEY-----" * 70_000, "Bearer " * 250_000, "eyJ" * 600_000, "http://" * 250_000,
     "a." * 900_000, "::" * 800_000, ("1" * 60 + ".") * 30_000],
    ids=["x", "kv-quote", "at", "ipv4", "colons", "pk-begin", "bearer", "jwt", "url", "dots", "ipv6", "longdigits"],
)
def test_no_catastrophic_backtracking(payload):
    start = time.perf_counter()
    Redactor().redact(payload)
    assert time.perf_counter() - start < 3


# ── file logging ───────────────────────────────────────────────────────────


def test_file_handler_modes_rotation_and_size(tmp_path, isolated_logging):
    log_dir = tmp_path / "logs"
    path = logging_config.setup_file_logging(log_dir, level=logging.INFO)
    assert path is not None
    assert stat.S_IMODE(log_dir.stat().st_mode) == 0o700
    log = logging.getLogger("app.test_rotation")
    log.setLevel(logging.INFO)
    for i in range(30_000):
        log.info("line %d %s", i, "x" * 100)
    logging_config.flush_file_log()
    files = [p for p in log_dir.iterdir() if ".log" in p.name]
    assert len(files) == 2  # live file + one backup
    assert sum(p.stat().st_size for p in files) <= logging_config.LOG_FILE_BYTES_PER_WORKER
    for p in files:
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert "line 29999" in path.read_text()


def test_file_gets_info_for_app_but_stdout_level_is_unchanged(tmp_path, monkeypatch, isolated_logging):
    from app.core.config import settings

    monkeypatch.setattr(settings, "debug", False)
    monkeypatch.setattr(settings, "log_to_file", True)
    monkeypatch.setattr(settings, "log_dir", str(tmp_path / "logs"))
    monkeypatch.setattr(settings, "log_format", "json")
    stdout = io.StringIO()
    monkeypatch.setattr("sys.stdout", stdout)
    logging_config.setup_logging()
    root = logging.getLogger()
    stream = next(h for h in root.handlers if isinstance(h, logging.StreamHandler)
                  and not isinstance(h, logging.FileHandler))
    assert root.level == logging.WARNING
    logging.getLogger("app.x").info("info-line")
    logging.getLogger("app.x").warning("warn-line")
    logging.getLogger("thirdparty").info("third-info")
    logging.getLogger("thirdparty").warning("third-warn")
    logging_config.flush_file_log()
    assert "info-line" not in stdout.getvalue() and "third-info" not in stdout.getvalue()
    assert "warn-line" in stdout.getvalue() and "third-warn" in stdout.getvalue()
    text = "".join(p.read_text() for p in (tmp_path / "logs").glob("app-*.log"))
    assert "info-line" in text and "warn-line" in text and "third-warn" in text
    assert "third-info" not in text


def test_stdout_format_is_unchanged_json_and_text(tmp_path, monkeypatch, isolated_logging):
    from app.core.config import settings

    monkeypatch.setattr(settings, "debug", True)
    monkeypatch.setattr(settings, "log_level", "INFO")
    monkeypatch.setattr(settings, "log_to_file", True)
    monkeypatch.setattr(settings, "log_dir", str(tmp_path / "logs"))
    for fmt in ("json", "text"):
        monkeypatch.setattr(settings, "log_format", fmt)
        stdout = io.StringIO()
        monkeypatch.setattr("sys.stdout", stdout)
        logging_config.setup_logging()
        logging.getLogger("app.fmt").info("hello")
        out = stdout.getvalue().strip()
        if fmt == "json":
            data = json.loads(out)
            assert set(data) >= {"timestamp", "level", "logger", "message"} and "request_id" not in data
        else:
            assert out.split(" ", 3)[1:3] == ["INFO", "app.fmt"] and "[" not in out.split(" ", 3)[3][:1]


def test_file_excludes_access_logs_and_quiet_loggers(tmp_path, isolated_logging):
    path = logging_config.setup_file_logging(tmp_path / "l", level=logging.DEBUG)
    for name in ("uvicorn.access", "gunicorn.access", "httpx", "httpcore.http11", "sqlalchemy.engine"):
        lg = logging.getLogger(name)
        old, was_disabled = lg.level, lg.disabled
        lg.disabled = False  # earlier tests (alembic.ini) may have switched loggers off
        lg.setLevel(logging.DEBUG)
        lg.info("hidden-info-%s", name)
        lg.warning("shown-warning-%s", name) if "access" not in name else lg.error("hidden-error-%s", name)
        lg.setLevel(old)
        lg.disabled = was_disabled
    logging_config.flush_file_log()
    text = path.read_text()
    assert "hidden-" not in text
    assert "shown-warning-httpx" in text and "shown-warning-sqlalchemy.engine" in text


def test_request_id_is_written(tmp_path, isolated_logging):
    path = logging_config.setup_file_logging(tmp_path / "l")
    logging_config.set_request_id("req-42")
    try:
        logging.getLogger("app.rid").warning("with id")
    finally:
        logging_config.set_request_id(None)
    logging.getLogger("app.rid").warning("without id")
    logging_config.flush_file_log()
    lines = path.read_text().splitlines()
    assert "[req-42] with id" in lines[0] and "[-] without id" in lines[1]


def test_multiline_exception_is_one_record_in_file(tmp_path, isolated_logging):
    path = logging_config.setup_file_logging(tmp_path / "l")
    try:
        raise ValueError("kaputt")
    except ValueError:
        logging.getLogger("app.exc").exception("failed")
    logging_config.flush_file_log()
    assert "Traceback" in path.read_text() and "ValueError: kaputt" in path.read_text()


def test_oversized_record_is_truncated(tmp_path, isolated_logging):
    path = logging_config.setup_file_logging(tmp_path / "l")
    logging.getLogger("app.big").warning("y" * 500_000)
    logging_config.flush_file_log()
    assert path.stat().st_size < 100_000


def test_unwritable_directory_never_raises(tmp_path, isolated_logging):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert logging_config.setup_file_logging(blocker / "logs") is None
    logging.getLogger("app.ok").warning("still fine")  # no handler attached, no exception


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
def test_readonly_directory_never_raises(tmp_path, isolated_logging):
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        assert logging_config.setup_file_logging(ro / "logs") is None
    finally:
        ro.chmod(0o700)


def test_full_disk_is_swallowed(tmp_path, monkeypatch, isolated_logging):
    logging_config.setup_file_logging(tmp_path / "l")
    handler = logging_config._file_handler

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(handler, "_open", full)
    monkeypatch.setattr(logging_config, "_stderr_notice_at", 0.0)
    logging.getLogger("app.full").error("cannot be written")  # must not raise


def test_log_to_file_off_creates_nothing(tmp_path, monkeypatch, isolated_logging):
    from app.core.config import settings

    monkeypatch.setattr(settings, "log_to_file", False)
    monkeypatch.setattr(settings, "log_dir", str(tmp_path / "logs"))
    logging_config.setup_logging()
    assert not (tmp_path / "logs").exists()


def test_test_suite_does_not_touch_real_data_dir():
    from app.core.config import DATA_DIR, settings

    assert settings.log_to_file is False
    assert not any(DATA_DIR.glob("logs/app-*.log")) or os.environ["LOG_TO_FILE"] == "false"


# ── cleanup ────────────────────────────────────────────────────────────────


def _make_dead_worker(log_dir: Path, name: str, size: int, age_seconds: float, *, now: float) -> None:
    lock = log_dir / f"{name}.lock"
    log = log_dir / f"{name}.log"
    lock.write_text("")
    log.write_text("x" * size)
    stamp_time = now - age_seconds
    for p in (lock, log):
        os.utime(p, (stamp_time, stamp_time))


def test_cleanup_removes_old_dead_workers_but_keeps_fresh(tmp_path):
    now = time.time()
    _make_dead_worker(tmp_path, "app-1-1-aaaaaa", 100, 8 * 24 * 3600, now=now)
    _make_dead_worker(tmp_path, "app-2-2-bbbbbb", 100, 3600, now=now)
    logging_config.cleanup_old_logs(tmp_path, "app-9-9-own", now=now)
    assert not (tmp_path / "app-1-1-aaaaaa.log").exists() and not (tmp_path / "app-1-1-aaaaaa.lock").exists()
    assert (tmp_path / "app-2-2-bbbbbb.log").exists()


def test_cleanup_limits_count_and_size(tmp_path):
    now = time.time()
    for i in range(12):
        _make_dead_worker(tmp_path, f"app-{i}-1-{i:06d}", 10, 60 * i, now=now)
    logging_config.cleanup_old_logs(tmp_path, None, now=now)
    assert len(list(tmp_path.glob("*.log"))) == logging_config.LOG_KEEP_DEAD_FILES
    assert (tmp_path / "app-0-1-000000.log").exists()  # newest kept

    for p in tmp_path.iterdir():
        p.unlink()
    big = logging_config.LOG_KEEP_DEAD_BYTES // 2 + 1
    for i in range(3):
        _make_dead_worker(tmp_path, f"app-{i}-1-{i:06d}", big, 60 * i, now=now)
    logging_config.cleanup_old_logs(tmp_path, None, now=now)
    assert len(list(tmp_path.glob("*.log"))) == 1


def test_cleanup_never_touches_running_workers(tmp_path, isolated_logging):
    first = logging_config.setup_file_logging(tmp_path)
    # a second "process" is simulated by a lock that stays held by this one
    live_lock = next(tmp_path.glob("app-*.lock"))
    assert first is not None
    os.utime(live_lock, (0, 0))
    now = time.time()
    # a new worker starts later and cleans up, the old lock is still held => untouched
    import fcntl

    fd = os.open(tmp_path / "app-5-5-cccccc.lock", os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    (tmp_path / "app-5-5-cccccc.log").write_text("live")
    os.utime(tmp_path / "app-5-5-cccccc.lock", (0, 0))
    os.utime(tmp_path / "app-5-5-cccccc.log", (0, 0))
    try:
        logging_config.cleanup_old_logs(tmp_path, "someone-else", now=now)
    finally:
        os.close(fd)
    assert (tmp_path / "app-5-5-cccccc.log").exists()


def test_cleanup_with_pid_reuse_uses_lock_not_pid(tmp_path):
    now = time.time()
    # Name carries our own PID, but no lock is held: the file belongs to a dead worker.
    _make_dead_worker(tmp_path, f"app-{os.getpid()}-1-dddddd", 10, 30 * 24 * 3600, now=now)
    logging_config.cleanup_old_logs(tmp_path, "app-other", now=now)
    assert not list(tmp_path.glob("*.log"))


def test_cleanup_ignores_missing_directory(tmp_path):
    logging_config.cleanup_old_logs(tmp_path / "nope", None)


# ── collection: parsing, merging, selection ────────────────────────────────

NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone(timedelta(hours=1)))


def line(minutes_ago: float, level: str, msg: str, name: str = "app.x") -> str:
    return f"{stamp(NOW - timedelta(minutes=minutes_ago))} {level} {name} [-] {msg}"


def test_parse_keeps_stacktraces_together():
    text = "\n".join([
        line(5, "ERROR", "boom"), "Traceback (most recent call last):", '  File "x.py"', "ValueError: bad",
        line(4, "INFO", "next"),
    ])
    entries = svc.parse_entries(text)
    assert len(entries) == 2 and "ValueError: bad" in entries[0].text and entries[1].text.endswith("next")
    assert entries[0].level == logging.ERROR


def test_parse_drops_orphan_continuation_at_file_start():
    entries = svc.parse_entries("  orphan trace line\n" + line(1, "INFO", "ok"))
    assert [e.text.endswith("ok") for e in entries] == [True]


def test_merge_across_workers_by_time_without_duplicates(tmp_path):
    (tmp_path / "app-1-1-aaaaaa.log").write_text("\n".join([line(10, "INFO", "a1"), line(4, "INFO", "a2")]))
    (tmp_path / "app-2-2-bbbbbb.log").write_text("\n".join([line(8, "INFO", "b1"), line(4, "INFO", "a2"),
                                                            line(2, "ERROR", "b2"), "Traceback:", "  x"]))
    (tmp_path / "app-2-2-bbbbbb.log.1").write_text(line(12, "WARNING", "b0"))
    (tmp_path / "unrelated.txt").write_text(line(1, "INFO", "ignored"))
    entries = svc.read_log_entries(tmp_path)
    assert [e.text.split("] ")[1].split("\n")[0] for e in entries] == ["b0", "a1", "b1", "a2", "b2"]
    assert entries[-1].text.endswith("  x")


def test_read_missing_dir_is_empty(tmp_path):
    assert svc.read_log_entries(tmp_path / "missing") == []


def _entries(spec):
    return [LogEntry(NOW - timedelta(minutes=m), getattr(logging, lvl), f"E{i}-{lvl}") for i, (m, lvl) in enumerate(spec)]


def test_selection_last_500_plus_300_older_warnings_within_24h():
    spec = [(1400 - i * 0.5, "WARNING" if i % 2 == 0 else "INFO") for i in range(2000)]  # oldest first
    entries = _entries(spec)
    chosen = svc.select_entries(entries, NOW)
    assert set(range(1500, 2000)) <= set(chosen)
    older = [i for i in chosen if i < 1500]
    assert all(entries[i].level >= logging.WARNING for i in older)
    assert len(older) == 300 and max(older) == 1498  # the newest of the older warnings
    assert chosen == sorted(chosen)


def test_selection_ignores_old_warnings_and_debug():
    entries = _entries([(60 * 30, "ERROR"), (60 * 25, "WARNING"), (60 * 23, "WARNING"), (5, "DEBUG")] + [(1, "INFO")] * 500)
    chosen = svc.select_entries(entries, NOW)
    assert 0 not in chosen and 1 not in chosen and 2 in chosen and 3 not in chosen


def test_gaps_are_marked():
    entries = _entries([(10, "INFO")] * 3)
    texts = [e.text for e in entries]
    assert svc.render_entries(texts, [1], 3).splitlines() == [
        "… 1 Einträge ausgelassen …", "E1-INFO", "… 1 Einträge ausgelassen …"]
    assert svc.render_entries(texts, [0, 1, 2], 3) == "E0-INFO\nE1-INFO\nE2-INFO"


def test_fit_drops_oldest_info_first_then_oldest_warning():
    entries = _entries([(50, "WARNING"), (40, "INFO"), (30, "INFO"), (20, "WARNING"), (10, "INFO")])
    texts = [e.text + "." * 100 for e in entries]
    kept = list(range(5))
    full = len(svc.render_entries(texts, kept, 5).encode())
    result = svc.fit_entries(entries, texts, kept, full - 150)
    assert "E1-INFO" not in result and "E2-INFO" not in result
    assert "E0-WARNING" in result and "E3-WARNING" in result and "E4-INFO" in result
    tight = svc.fit_entries(entries, texts, kept, 330)
    assert "E1-INFO" not in tight and "E2-INFO" not in tight and "E4-INFO" not in tight
    assert "E3-WARNING" in tight
    assert len(tight.encode()) <= 330


def test_fit_never_cuts_in_the_middle_of_an_entry():
    entries = _entries([(10 - i, "INFO") for i in range(9)])
    texts = [e.text + "tail" for e in entries]
    out = svc.fit_entries(entries, texts, list(range(9)), 120)
    for l in out.splitlines():
        assert l.endswith("tail") or l.startswith("… ")


def test_shorten_middle_marks_and_respects_limit():
    long = "a" * 10_000 + "ü" * 10_000 + "z" * 10_000
    out = svc.shorten_middle(long, 1000)
    assert len(out.encode()) <= 1000 and "[gekürzt]" in out and out.startswith("a") and out.endswith("z")
    out.encode("utf-8")  # valid UTF-8, no split character
    assert svc.shorten_middle("short", 1000) == "short"


# ── collection: end to end ─────────────────────────────────────────────────


def _assemble(entries, **over):
    args = dict(redactor=Redactor(), environment={"filaman_version": "2.20.0", "db_type": "sqlite",
                                                  "install_type": "docker", "plugins": []},
                health={"1": {"status": "ok"}}, browser_errors=[], entries=entries, now=NOW)
    args.update(over)
    return svc.assemble_support_log(**args)


def test_assemble_has_sections_in_order_and_is_masked():
    entries = svc.parse_entries(line(3, "ERROR", "login a@b.de from 10.0.0.1 password=hunter22"))
    out = _assemble(entries, browser_errors=[{"kind": "api", "path": "/x", "status": 500, "request_id": "r1"}],
                    health={"7": {"status": "ok", "host": "10.0.0.1", "token": "tok123456"}})
    assert out.index("Umgebung") < out.index("Treiber-Zustand") < out.index("Browserfehler") < out.index("App-Log")
    for leaked in ("a@b.de", "10.0.0.1", "hunter22", "tok123456"):
        assert leaked not in out
    assert "<ip-1>" in out and out.count("<ip-1>") >= 2  # same IP, same placeholder in both sections


def test_assemble_stays_within_200kb_with_huge_inputs():
    entries = svc.parse_entries("\n".join(line(i % 1000 / 10, "WARNING" if i % 2 else "INFO", "m" * 900 + str(i))
                                          for i in range(2000)))
    big_health = {str(i): {"blob": "q" * 20_000} for i in range(30)}
    errors = [{"kind": "error", "message": "e" * 5000, "stack": "s" * 5000} for _ in range(50)]
    out = _assemble(sorted(entries, key=lambda e: e.time), health=big_health, browser_errors=errors)
    assert len(out.encode("utf-8")) <= svc.MAX_TOTAL_BYTES
    head = out[: out.index("===== App-Log")]
    assert len(head.encode()) <= svc.MAX_SECTIONS_BYTES
    assert "Einträge ausgelassen" in out
    assert out.count("\n… ") + out.startswith("… ") >= 1


def test_overlong_entry_is_shortened_in_the_middle():
    huge = line(1, "ERROR", "start " + "x" * 100_000 + " end")
    out = _assemble(svc.parse_entries(huge))
    assert "[gekürzt]" in out and "start" in out and out.rstrip().endswith("end")
    assert len(out.encode()) <= svc.MAX_TOTAL_BYTES


def test_selection_counts_entries_not_lines():
    stack = "\n".join([line(1, "ERROR", "boom")] + ["  frame"] * 200)
    entries = svc.parse_entries("\n".join([stack] + [line(0.5, "INFO", f"i{i}") for i in range(400)]))
    out = _assemble(entries)
    assert out.count("  frame") == 200 and "i399" in out


def test_assemble_without_entries():
    out = _assemble([])
    assert "(keine Einträge)" in out


def test_assemble_fails_closed(monkeypatch):
    monkeypatch.setattr(Redactor, "redact", lambda self, text: (_ for _ in ()).throw(RuntimeError("no")))
    with pytest.raises(RuntimeError):
        _assemble(svc.parse_entries(line(1, "INFO", "password=abc12345")))


def test_browser_errors_are_sanitised_and_limited():
    errors = [{"kind": "error", "message": "m" * 5000, "evil": {"nested": 1}, "status": 500}] * 80 + ["junk", 5]
    text = svc._browser_text(errors, Redactor())
    lines = text.splitlines()
    assert len(lines) == 50 - 2 or len(lines) <= 50
    assert "evil" not in text and all(len(l) < 1200 for l in lines)
    assert svc._browser_text("nope", Redactor()) == "(keine)" and svc._browser_text([], Redactor()) == "(keine)"


async def test_collect_support_log_end_to_end(db_session, tmp_path, monkeypatch, isolated_logging):
    from app.core.config import settings
    from app.models.printer import Printer

    printer = Printer(name="P", driver_key="bambu_mqtt",
                      driver_config={"host": "printer.lan.example", "access_code": "code-98765432",
                                     "serial": "SERIAL-ABC-123"})
    db_session.add(printer)
    await db_session.commit()
    monkeypatch.setattr(settings, "log_dir", str(tmp_path / "logs"))
    logging_config.setup_file_logging(tmp_path / "logs")
    logging.getLogger("app.e2e").warning("connect printer.lan.example code-98765432 SERIAL-ABC-123 from 192.168.9.9")
    logging_config.flush_file_log()
    out = await svc.collect_support_log(db_session, [{"kind": "api", "path": "/api/v1/x", "status": 500}])
    for leaked in ("printer.lan.example", "code-98765432", "SERIAL-ABC-123", "192.168.9.9", "Test Admin"):
        assert leaked not in out
    assert "<serial-1>" in out and "App-Log" in out and "/api/v1/x" in out
    assert len(out.encode("utf-8")) <= svc.MAX_TOTAL_BYTES


async def test_collect_fails_closed_when_secret_lookup_fails(db_session, monkeypatch):
    async def broken(db):
        raise RuntimeError("db down")

    monkeypatch.setattr(svc, "collect_known_secrets", broken)
    with pytest.raises(RuntimeError):
        await svc.collect_support_log(db_session, [])


async def test_collect_support_context(db_session):
    context = await svc.collect_support_context(db_session)
    assert set(context) == {"filaman_version", "db_type", "install_type", "plugins"}
    assert context["db_type"] == "sqlite" or isinstance(context["db_type"], str)
    assert len(json.dumps(context).encode()) <= svc.MAX_CONTEXT_BYTES
    assert "hostname" not in json.dumps(context).lower()


async def test_context_is_trimmed_to_8kb(db_session):
    from app.models.plugin import InstalledPlugin

    for i in range(60):
        db_session.add(InstalledPlugin(plugin_key=f"plugin-{i}", name="n", version="1." + "9" * 28, plugin_type="driver"))
    await db_session.commit()
    context = await svc.collect_support_context(db_session)
    assert len(json.dumps(context, ensure_ascii=False).encode()) <= svc.MAX_CONTEXT_BYTES


def test_stdout_still_shows_lowered_non_app_loggers_in_debug(tmp_path, monkeypatch, isolated_logging):
    """debug + LOG_LEVEL=WARNING: sqlalchemy INFO reached stdout before and still does."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "debug", True)
    monkeypatch.setattr(settings, "log_level", "WARNING")
    monkeypatch.setattr(settings, "log_to_file", True)
    monkeypatch.setattr(settings, "log_dir", str(tmp_path / "logs"))
    stdout = io.StringIO()
    monkeypatch.setattr("sys.stdout", stdout)
    logging_config.setup_logging()
    logging.getLogger("sqlalchemy.engine").info("sql-info")
    logging.getLogger("app.y").info("app-info")
    logging.getLogger("app.y").warning("app-warning")
    out = stdout.getvalue()
    assert "sql-info" in out and "app-warning" in out and "app-info" not in out


@pytest.mark.parametrize(
    "line, secret",
    [
        ("Access code: 12345678", "12345678"),
        ("lan_access_code 12345678", "12345678"),
        ("password is hunter2hunter", "hunter2hunter"),
        ("ssid=x psk=wlanpass", "wlanpass"),
        ("pw=geheim", "geheim"),
        ("Kennwort: geheim1", "geheim1"),
        ("X-FilaMan-Support-Key: " + "aB3_" * 10 + "xyz", "aB3_"),
        ("support_key='" + "aB3-" * 10 + "xyz'", "aB3-"),
        ("X-FilaMan-Instance: " + "ab" * 16, "abab"),
        ("instance_id=" + "0123456789abcdef" * 2, "0123456789abcdef"),
        ("hallo MANUEL", "MANUEL"),
        ("/home/manuel/app/x.py", "manuel"),
    ],
)
def test_review_gaps_are_masked(line, secret):
    assert secret not in Redactor(usernames=["Manuel"]).redact(line)


@pytest.mark.parametrize(
    "line",
    [
        "password reset requested",
        "api key missing for printer",
        "access code rejected by printer",
        "power=12 pwm=3 spool 12",
        "Worker instance started in 12 ms",
    ],
)
def test_harmless_lines_stay(line):
    assert Redactor().redact(line) == line


def test_sections_are_masked_before_shortening():
    secret = "S3cret" * 300
    text = svc.assemble_support_log(
        redactor=Redactor(),
        environment={},
        health={"1": {"pad": "x" * 2900, "access_code": secret, "more": "y" * 9000}},
        browser_errors=[{"message": "z" * 780 + " token=" + "T0pSecret" * 20}],
        entries=[],
        now=datetime.now(timezone.utc),
    )
    assert "S3cret" not in text and "T0pSecret" not in text
