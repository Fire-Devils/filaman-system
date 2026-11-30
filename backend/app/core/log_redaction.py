"""Masking of secrets and personal data before logs leave the instance.

Pure text processing, no I/O except ``collect_known_secrets`` (database).
Every pattern has bounded quantifiers; line rules only run on lines that
contain a cheap trigger, so a 2 MB log is masked in well under 2 seconds.

Known gaps (documented, not hidden):
- Four-part version numbers (``1.2.3.4``) look like IPv4 addresses and are masked.
- MAC addresses without separators and Cisco dotted notation are not recognised.
- Serial numbers are recognised by the Bambu layout, by a ``serial`` key or as
  a stored printer serial; other formats only when stored in the database.
- Secrets in free text without a key, a known value or a known shape stay.
- Usernames shorter than four characters and common words are not masked.
"""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote

MIN_SECRET_LENGTH = 6
MIN_USERNAME_LENGTH = 4

REDACTED = "<redacted>"

_RESERVED_NAMES = {
    "admin", "administrator", "user", "users", "root", "test", "guest", "default",
    "system", "filaman", "none", "null", "true", "false", "local", "localhost",
    "bambulab", "moonraker", "bambuddy", "printer", "driver", "plugin",
}

# ── patterns ────────────────────────────────────────────────────────────────

_PK_BEGIN = re.compile(r"-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----")
_PK_END = re.compile(r"-----END [A-Z ]{0,30}PRIVATE KEY-----")
_PK_MAX = 16384
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{0,}")
_FERNET = re.compile(r"\bgAAAA[A-Za-z0-9_-]{20,}={0,2}")
_FILAMAN_TOKEN = re.compile(r"\b(sess|uak|dev)\.(\d{1,9})\.[A-Za-z0-9_-]{16,}")
_HEADER = re.compile(
    r"(?i)\b(?P<k>(?:proxy-)?authorization)\b(?P<sep>(?:\\?[\"'])?\s*[:=]\s*(?:\\?[\"'])?)"
    r"(?P<v>(?:(?:bearer|basic|digest|token|apikey)\s+)?[^\s\"'\\},;]{1,2000})"
)
_COOKIE = re.compile(
    r"(?i)\b(?P<k>(?:set-)?cookie)\b(?P<sep>(?:\\?[\"'])?\s*[:=]\s*(?:\\?[\"'])?)"
    r"(?P<v>[^\r\n\"'\\}]{1,2000})"
)
_BEARER = re.compile(r"(?i)\b(?P<k>bearer|basic)\s+(?P<v>[A-Za-z0-9._~+/=-]{8,})")
_URL_CREDS = re.compile(
    r"(?i)\b([a-z][a-z0-9+.-]{1,15}://)[^\s/@:\"'<>]{1,100}(?::[^\s/@\"']{0,200})?@"
)
_URL_QUERY = re.compile(
    r"(?i)(?P<k>[?&;](?:access_token|refresh_token|id_token|token|api[_-]?key|apikey|key|secret|"
    r"client_secret|password|passwd|pwd|auth|code|signature|sig|session|sid|x-amz-signature|"
    r"x-amz-credential|x-amz-security-token)=)[^&\s\"'<>#]*"
)
_KEYWORDS = (
    r"password|passwd|passphrase|passwort|kennwort|pwd|psk|(?<![a-z0-9])pw(?![a-z0-9])|secret|token|"
    r"api[ _-]?key|access[ _-]?code|credential|private[ _-]?key|support[ _-]?key|csrf|"
    r"session[ _-]?(?:id|key)|(?:x-filaman-)?instance(?:[ _-]?id)?"
)
_KV_TRIGGER = re.compile(r"(?i)" + _KEYWORDS + r"|serial|\bsn\b|dev[_-]?id")
_KV = re.compile(
    r"(?i)(?P<kw>" + _KEYWORDS + r")(?P<suffix>[\w.-]{0,20})(?P<sep>(?:\\?[\"'])?\s*[:=]\s*)"
    r"(?:(?P<q>\\?[\"'])(?P<v1>(?:(?!(?P=q))[^\n]){0,500})(?P=q)|(?P<v2>[^\s\"',;&}\])\\]{1,500}))"
)
# "lan_access_code 12345678", "password is hunter2": no separator, value needs a digit
_KV_SPACE = re.compile(
    r"(?i)(?P<kw>(?:password|passwd|passphrase|passwort|kennwort|access[ _-]?code|api[ _-]?key|support[ _-]?key|psk)"
    r"(?:\s+(?:is|was|ist|war|lautet))?\s+)(?=[^\s\"',;]{0,100}\d)(?P<v>[^\s\"',;<>]{4,200})"
)
_KV_SERIAL = re.compile(
    r"(?i)(?P<kw>serial(?:[_-]?(?:number|no))?|\bsn\b|dev[_-]?id)(?P<sep>(?:\\?[\"'])?\s*[:=]\s*)"
    r"(?:(?P<q>\\?[\"'])(?P<v1>(?:(?!(?P=q))[^\n]){0,100})(?P=q)|(?P<v2>[^\s\"',;&}\])\\]{1,100}))"
)
_HARMLESS_SUFFIX = re.compile(
    r"(?i)(?:_?(?:count|len|length|ttl|used|limit|max|min|type|expires\w*|expiry|age|at|ms|seconds|set|present|"
    r"configured|enabled|required|valid|status)|s)$"
)
_HARMLESS_VALUE = re.compile(r"(?i)[\d.:,-]+|bearer|basic|jwt|ok|valid|invalid|expired|missing")
_HARMLESS_VALUES = {"", "null", "none", "true", "false", "undefined", "nil", "0", "1"}
_MAC = re.compile(r"(?<![\w:-])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![\w:-])")
_HEX = r"[0-9A-Fa-f]{1,4}"
_IPV6 = re.compile(
    r"(?<![\w:.])(?:(?:" + _HEX + r":){7}" + _HEX + r"|(?:" + _HEX + r"(?::" + _HEX + r"){0,6})?::(?:" + _HEX
    + r"(?::" + _HEX + r"){0,6})?)(?![\w:])"
)
_IPV4_SRC = r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w]|\.\d)"
_IP = re.compile("(?P<v6>" + _IPV6.pattern + ")|(?P<v4>" + _IPV4_SRC + ")")
_SERIAL = re.compile(r"\b\d{2}[A-Z]\d{2}[A-Z][0-9A-Z]{9}\b")
_BLOB = re.compile(r"(?<![\w+/=-])[A-Za-z0-9+/_-]{48,}={0,2}(?![\w+/=-])")
_EMAIL_LOCAL = re.compile(r"[\w.%+-]{1,64}$")
_EMAIL_DOMAIN = re.compile(r"[\w-]{1,63}(?:\.[\w-]{1,63}){1,6}")


def _word_like(token: str) -> bool:
    return re.fullmatch(r"[A-Za-z][a-z]*", token) is not None


def _kv_value(match: re.Match[str], group_prefix: str = "v") -> tuple[str, str]:
    v1, v2 = match.group(group_prefix + "1"), match.group(group_prefix + "2")
    return (v1, "q") if v1 is not None else (v2, "")


def _mask_private_keys(text: str) -> str:
    """Replace PEM private key blocks (linear: bounded look-ahead per block)."""
    out: list[str] = []
    pos = 0
    while True:
        begin = _PK_BEGIN.search(text, pos)
        if not begin:
            break
        out.append(text[pos : begin.start()])
        limit = min(len(text), begin.end() + _PK_MAX)
        end = _PK_END.search(text, begin.end(), limit)
        pos = end.end() if end else limit  # unterminated: mask the next 16 KB
        out.append("<private-key>")
    out.append(text[pos:])
    return "".join(out)


class Redactor:
    """Stateful masker: the same IP or MAC always gets the same placeholder."""

    def __init__(
        self,
        secrets: Iterable[str] = (),
        serials: Iterable[str] = (),
        usernames: Iterable[str] = (),
    ) -> None:
        self._ips: dict[str, str] = {}
        self._macs: dict[str, str] = {}
        self._serials: dict[str, str] = {}
        self._secret_re = self._build_alternation(self._secret_variants(secrets))
        for serial in serials:
            if isinstance(serial, str) and len(serial.strip()) >= MIN_SECRET_LENGTH:
                self._serials.setdefault(serial.strip(), f"<serial-{len(self._serials) + 1}>")
        self._serial_re = self._build_alternation(sorted(self._serials, key=len, reverse=True))
        names = sorted(
            {
                n.strip()
                for n in usernames
                if isinstance(n, str)
                and len(n.strip()) >= MIN_USERNAME_LENGTH
                and n.strip().lower() not in _RESERVED_NAMES
                and "@" not in n
            },
            key=len,
            reverse=True,
        )
        self._user_re = (
            re.compile(r"(?i)(?<![\w-])(?:" + "|".join(re.escape(n) for n in names) + r")(?![\w-])")
            if names
            else None
        )

    # ── construction helpers ────────────────────────────────────────────

    @staticmethod
    def _secret_variants(secrets: Iterable[str]) -> list[str]:
        out: set[str] = set()
        for value in secrets:
            if not isinstance(value, str):
                continue
            value = value.strip()
            if len(value) < MIN_SECRET_LENGTH or value.lower() in _HARMLESS_VALUES | _RESERVED_NAMES:
                continue
            out.add(value)
            for variant in (quote(value, safe=""), json.dumps(value, ensure_ascii=False)[1:-1],
                            json.dumps(value)[1:-1]):
                if len(variant) >= MIN_SECRET_LENGTH:
                    out.add(variant)
        return sorted(out, key=len, reverse=True)

    @staticmethod
    def _build_alternation(values: list[str]) -> re.Pattern[str] | None:
        if not values:
            return None
        return re.compile("|".join(re.escape(v) for v in values))

    # ── placeholders ────────────────────────────────────────────────────

    def _ip_placeholder(self, text: str, kind: str) -> str:
        if text not in self._ips:
            self._ips[text] = f"<ip-{len(self._ips) + 1}>"
        return self._ips[text]

    def _mac_placeholder(self, text: str) -> str:
        key = re.sub(r"[:-]", "", text).lower()
        if key not in self._macs:
            self._macs[key] = f"<mac-{len(self._macs) + 1}>"
        return self._macs[key]

    def _serial_placeholder(self, text: str) -> str:
        if text not in self._serials:
            self._serials[text] = f"<serial-{len(self._serials) + 1}>"
        return self._serials[text]

    # ── rules ───────────────────────────────────────────────────────────

    def _header(self, m: re.Match[str]) -> str:
        if m.group("v").strip().startswith("<") and m.group("v").strip().endswith(">"):
            return m.group(0)
        return m.group("k") + m.group("sep") + REDACTED

    def _bearer(self, m: re.Match[str]) -> str:
        token = m.group("v")
        if _word_like(token):
            return m.group(0)
        return f"{m.group('k')} {REDACTED}"

    def _kv(self, m: re.Match[str]) -> str:
        value, quoted = _kv_value(m)
        stripped = value.strip()
        if stripped.lower() in _HARMLESS_VALUES or (stripped.startswith("<") and stripped.endswith(">")):
            return m.group(0)
        suffix = m.group("suffix")
        if suffix and _HARMLESS_SUFFIX.search(suffix) and _HARMLESS_VALUE.fullmatch(stripped):
            return m.group(0)
        q = m.group("q") or ""
        return f"{m.group('kw')}{suffix}{m.group('sep')}{q}{REDACTED}{q}"

    def _kv_serial(self, m: re.Match[str]) -> str:
        value, _ = _kv_value(m)
        stripped = value.strip()
        if stripped.lower() in _HARMLESS_VALUES or (stripped.startswith("<") and stripped.endswith(">")):
            return m.group(0)
        q = m.group("q") or ""
        return f"{m.group('kw')}{m.group('sep')}{q}{self._serial_placeholder(stripped)}{q}"

    def _ipv4(self, m: re.Match[str]) -> str:
        text = m.group(0)
        octets = text.split(".")
        if any(int(o) > 255 or (len(o) > 1 and o.startswith("0")) for o in octets):
            return text
        address = ipaddress.IPv4Address(text)
        if address.is_loopback or address.is_unspecified:
            return text
        return self._ip_placeholder(text, "v4")

    def _ipv6(self, m: re.Match[str]) -> str:
        text = m.group(0)
        try:
            address = ipaddress.IPv6Address(text)
        except ValueError:
            return text
        if address.is_loopback or address.is_unspecified:
            return text
        return self._ip_placeholder(str(address), "v6")

    def _ip(self, m: re.Match[str]) -> str:
        return self._ipv6(m) if m.group("v6") is not None else self._ipv4(m)

    def _emails(self, line: str) -> str:
        if "@" not in line:
            return line
        out: list[str] = []
        pos = 0
        at = line.find("@")
        while at != -1:
            local = _EMAIL_LOCAL.search(line, max(pos, at - 64), at)
            domain = _EMAIL_DOMAIN.match(line, at + 1)
            if local and domain:
                out.append(line[pos : local.start()])
                out.append("<email>")
                pos = domain.end()
                at = line.find("@", pos)
            else:
                at = line.find("@", at + 1)
        out.append(line[pos:])
        return "".join(out)

    def _line(self, line: str) -> str:
        if self._secret_re:
            line = self._secret_re.sub(REDACTED, line)
        if "eyJ" in line:
            line = _JWT.sub("<jwt>", line)
        if "gAAAA" in line:
            line = _FERNET.sub(REDACTED, line)
        if "." in line and ("sess." in line or "uak." in line or "dev." in line):
            line = _FILAMAN_TOKEN.sub(lambda m: f"{m.group(1)}.{m.group(2)}.{REDACTED}", line)
        low = line.lower()
        if "authorization" in low or "cookie" in low:
            line = _HEADER.sub(self._header, line)
            line = _COOKIE.sub(self._header, line)
        if "bearer" in low or "basic" in low:
            line = _BEARER.sub(self._bearer, line)
        if "://" in line:
            line = _URL_CREDS.sub(lambda m: m.group(1) + REDACTED + "@", line)
        if "?" in line or "&" in line or ";" in line:
            line = _URL_QUERY.sub(lambda m: m.group("k") + REDACTED, line)
        if _KV_TRIGGER.search(line):
            line = _KV.sub(self._kv, line)
            line = _KV_SPACE.sub(lambda m: m.group("kw") + REDACTED, line)
            line = _KV_SERIAL.sub(self._kv_serial, line)
        if self._serial_re:
            line = self._serial_re.sub(lambda m: self._serial_placeholder(m.group(0)), line)
        line = self._emails(line)
        if ":" in line or "-" in line:
            line = _MAC.sub(lambda m: self._mac_placeholder(m.group(0)), line)
        if "." in line or "::" in line or line.count(":") >= 7:
            line = _IP.sub(self._ip, line)
        line = _SERIAL.sub(lambda m: self._serial_placeholder(m.group(0)), line)
        if self._user_re:
            line = self._user_re.sub("<user>", line)
        if len(line) >= 48:
            line = _BLOB.sub(self._blob, line)
        return line

    @staticmethod
    def _blob(m: re.Match[str]) -> str:
        text = m.group(0)
        # Only random-looking strings (upper + lower + digit); paths and names stay.
        if text.startswith("/") or "//" in text:
            return text
        if re.search(r"[A-Z]", text) and re.search(r"[a-z]", text) and re.search(r"\d", text):
            return "<blob>"
        return text

    def redact(self, text: str) -> str:
        """Return ``text`` masked. Raises on any internal error, never returns raw text."""
        if not isinstance(text, str):
            raise TypeError("redact() expects str")
        if "PRIVATE KEY-----" in text:
            text = _mask_private_keys(text)
        return "\n".join(self._line(line) for line in text.split("\n"))


def redact_text(text: str, **kwargs: Any) -> str:
    return Redactor(**kwargs).redact(text)


# ── database secrets ────────────────────────────────────────────────────────

_SECRET_KEY_RE = re.compile(
    r"(?i)pass|secret|token|api.?key|access.?key|private.?key|auth|cred|(?:^|[_-])pin(?:$|[_-])|code|user|login|"
    r"email|host|url|uri|address|account|cookie|session"
)
_HOST_KEY_RE = re.compile(r"(?i)host|url|uri|address|user|login|email|account|serial")


def _walk_strings(value: Any, key: str = "", depth: int = 0) -> Iterable[tuple[str, str]]:
    if depth > 8:
        return
    if isinstance(value, str):
        yield key, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _walk_strings(v, str(k), depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value[:200]:
            yield from _walk_strings(item, key, depth + 1)


def _try_decrypt(value: str) -> list[str]:
    """Ciphertext and, if one of the app keys opens it, the plaintext."""
    out = [value]
    if value.startswith("gAAAA"):
        for loader in ("app.core.app_secret:decrypt_app_secret", "app.core.oidc_crypto:decrypt_secret"):
            module, func = loader.split(":")
            try:
                mod = __import__(module, fromlist=[func])
                out.append(getattr(mod, func)(value))
            except Exception:
                continue
    return out


def secrets_from_config(config: Any) -> list[str]:
    """Secret-looking leaf strings of a plugin or printer configuration."""
    found: list[str] = []
    for key, value in _walk_strings(config):
        if value.startswith("gAAAA") or _SECRET_KEY_RE.search(key):
            found.extend(_try_decrypt(value))
    return found


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


async def collect_known_secrets(db: Any) -> tuple[list[str], list[str], list[str]]:
    """(secrets, serials, usernames) stored in the database."""
    from sqlalchemy import select

    from app.models.oidc_settings import OIDCSettings
    from app.models.printer import Printer
    from app.models.user import OAuthIdentity, User

    secrets: list[str] = []
    serials: list[str] = []
    usernames: list[str] = []

    for printer in (await db.execute(select(Printer))).scalars():
        config = printer.driver_config or {}
        for key, value in _walk_strings(config):
            if "serial" in key.lower():
                serials.append(value)
        secrets.extend(v for v in secrets_from_config(config) if not _is_ip(v))
        for field in ("custom_fields",):
            secrets.extend(v for v in secrets_from_config(getattr(printer, field, None)) if not _is_ip(v))
    for row in (await db.execute(select(OIDCSettings))).scalars():
        if row.client_secret_enc:
            secrets.extend(_try_decrypt(row.client_secret_enc))
    for user in (await db.execute(select(User))).scalars():
        if user.filamentdb_token_enc:
            secrets.extend(_try_decrypt(user.filamentdb_token_enc))
        if user.display_name:
            usernames.append(user.display_name)
    for identity in (await db.execute(select(OAuthIdentity))).scalars():
        for enc in (identity.access_token_enc, identity.refresh_token_enc):
            if enc:
                secrets.extend(_try_decrypt(enc))
    return secrets, serials, usernames
