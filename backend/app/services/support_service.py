"""Support tickets of this installation: local state, sending and syncing with the FilaMan-DB.

Contract: docs/support-messages.md. Rules this module keeps:

* A ticket is created locally first (``status == "draft"``). It only becomes a real
  ticket when the FilaMan-DB accepted it. Failed sends keep the draft, including
  screenshots and browser errors, and are retried with the same ``client_ref``.
* The log is collected on the server, freshly at every send, and is never stored.
* The support key never leaves this module in plaintext: not into responses, logs
  or backups.
* A failure of the FilaMan-DB is never turned into a 401 (the frontend treats 401 as
  "logged out").
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException
from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config as app_config
from app.core import fdb_http
from app.core.app_secret import AppSecretError, decrypt_app_secret, encrypt_app_secret
from app.models import (
    AppSettings,
    SupportAttachment,
    SupportMessage,
    SupportSender,
    SupportState,
    SupportTicket,
    User,
)
from app.services import filamentdb_contrib_client as _client
from app.services.filamentdb_contrib_client import FilamentDBError
from app.services.support_datafile import MAX_DATA_FILE_BYTES, DataFile, build_data_file
from app.services.support_log_service import collect_support_context, collect_support_log

logger = logging.getLogger(__name__)

CLOSED_STATUSES = ("done", "rejected")
TICKET_TYPES = ("bug", "feature", "question", "feedback")
MAX_SCREENSHOTS = 3
MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024
MAX_IMAGE_PIXELS = 12_000_000
MAX_IMAGE_SIDE = 12_000
MAX_DRAFTS_PER_USER = 10
MAX_BROWSER_ERRORS = 50
MAX_BROWSER_ERRORS_BYTES = 64 * 1024
SYNC_COOLDOWN = timedelta(seconds=60)
SYNC_PAGE_LIMIT = 200
SYNC_MAX_PAGES = 20
REMOTE_TIMEOUT = 30.0
DATA_FILE_TYPE = "application/json"
ALLOWED_IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
SUPPORT_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{43}\Z")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def utcnow() -> datetime:
    return datetime.now(UTC)


def error(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    detail: dict[str, Any] = {"code": code, "message": message}
    detail.update(extra)
    return HTTPException(status_code=status, detail=detail)


def clean_text(value: str, *, multiline: bool) -> str:
    text = value.encode("utf-8", "ignore").decode("utf-8")
    if multiline:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        return _CONTROL_RE.sub("", text).strip()
    return " ".join(_CONTROL_RE.sub("", text).split())


# ── Sender, key and instance ─────────────────────────────────────────────


async def get_sender_ref(db: AsyncSession, user_id: int) -> str:
    """Random pseudonym of the user, created once (safe against parallel requests)."""
    ref = await db.scalar(select(SupportSender.sender_ref).where(SupportSender.user_id == user_id))
    if ref:
        return ref
    try:
        db.add(SupportSender(user_id=user_id, sender_ref=secrets.token_hex(16)))
        await db.commit()
    except IntegrityError:
        await db.rollback()  # another request was faster
    ref = await db.scalar(select(SupportSender.sender_ref).where(SupportSender.user_id == user_id))
    if not ref:
        raise error(500, "support_sender_missing", "Could not create the sender reference")
    return ref


def new_support_key() -> str:
    """32 random bytes, base64url without padding (43 characters)."""
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")


@dataclass(frozen=True)
class Credentials:
    instance_id: str
    key: str = ""

    def __repr__(self) -> str:  # never print the key
        return f"Credentials(instance_id={self.instance_id!r}, key=***)"


def _decrypt_key(enc: str) -> str:
    try:
        key = decrypt_app_secret(enc)
    except AppSecretError as exc:
        raise error(
            409,
            "support_key_undecryptable",
            "The stored support key cannot be decrypted. An administrator can set up the support connection again.",
        ) from exc
    if not SUPPORT_KEY_RE.match(key):
        raise error(409, "support_key_undecryptable", "The stored support key is invalid.")
    return key


async def ensure_key_enc(db: AsyncSession, new_enc: str) -> str:
    """Store ``new_enc`` only if no key exists yet; returns whatever is stored (first writer wins)."""
    await db.execute(
        update(AppSettings).where(AppSettings.id == 1, AppSettings.support_key_enc.is_(None)).values(support_key_enc=new_enc)
    )
    await db.commit()
    enc = await db.scalar(select(AppSettings.support_key_enc).where(AppSettings.id == 1))
    if not enc:
        raise error(500, "support_key_missing", "Could not create the support key")
    return enc


async def get_credentials(db: AsyncSession) -> Credentials:
    """Instance ID and support key; both are created once and safe against parallel workers."""
    instance_id = await fdb_http.load_instance_id(db)
    if not instance_id:
        raise error(500, "support_instance_missing", "The installation ID is not available")
    enc = await db.scalar(select(AppSettings.support_key_enc).where(AppSettings.id == 1))
    if not enc:
        enc = await ensure_key_enc(db, encrypt_app_secret(new_support_key()))
    return Credentials(instance_id=instance_id, key=_decrypt_key(enc))


async def reset_connection(db: AsyncSession) -> None:
    """New instance ID and new key. Tickets of the old ID stay as local copies, not connected."""
    await fdb_http.load_instance_id(db)
    new_id = uuid.uuid4().hex
    await db.execute(
        update(AppSettings)
        .where(AppSettings.id == 1)
        .values(instance_id=new_id, support_key_enc=encrypt_app_secret(new_support_key()))
    )
    state = await _ensure_state(db)
    state.since_cursor = None
    state.last_sync_at = None
    state.last_sync_attempt_at = None
    await db.commit()
    await fdb_http.load_instance_id(db)
    logger.info("Support connection was set up again")


# ── Remote requests ──────────────────────────────────────────────────────


def _remote_url(path: str) -> str:
    return _client.api_url(f"/support{path}")


async def remote_request(
    creds: Credentials,
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    files: list[tuple[str, bytes, str]] | None = None,
    raw: bool = False,
) -> Any:
    """Request to the FilaMan-DB support API. Raises ``FilamentDBError``."""
    headers = dict(fdb_http.fdb_headers())
    headers["X-FilaMan-Instance"] = creds.instance_id
    headers["X-FilaMan-Support-Key"] = creds.key
    multipart: list[tuple[str, Any]] | None = None
    if payload is not None:
        multipart = [("payload", (None, json.dumps(payload, ensure_ascii=False)))]
        for name, data, content_type in files or []:
            field = "data_file" if content_type == DATA_FILE_TYPE else "screenshots"
            multipart.append((field, (name, data, content_type)))
    try:
        async with httpx.AsyncClient(timeout=REMOTE_TIMEOUT, transport=_client._TRANSPORT) as http:
            resp = await http.request(method, _remote_url(path), headers=headers, params=params, files=multipart)
    except httpx.TimeoutException as exc:
        raise FilamentDBError(504, "support_timeout", "The FilaMan-DB is not responding") from exc
    except httpx.HTTPError as exc:
        raise FilamentDBError(502, "support_unreachable", "The FilaMan-DB cannot be reached") from exc
    if resp.status_code >= 400:
        raise _client._error_from_response(resp)
    if raw:
        return resp
    if resp.status_code == 204 or not resp.content:
        return None
    try:
        return resp.json()
    except ValueError as exc:
        raise FilamentDBError(502, "support_remote_invalid", "The FilaMan-DB returned invalid data") from exc


def to_http(exc: FilamentDBError) -> HTTPException:
    """Never 401 (logout), clear messages for key, limit and outage."""
    status, code, message = exc.status_code, exc.code, exc.message
    extra: dict[str, Any] = {}
    headers: dict[str, str] | None = None
    if status == 403 and code == "support_key_invalid":
        status = 409
        message = (
            "The FilaMan-DB rejected the support key of this installation. "
            "An administrator can set up the support connection again."
        )
    elif status == 401:
        status, code = 502, "support_remote_unauthorized"
        message = "The FilaMan-DB refused the request"
    elif status == 429:
        retry = exc.retry_after
        if retry is not None:
            extra["retry_after"] = int(retry)
            headers = {"Retry-After": str(int(retry))}
        code = code if code != "filamentdb_rate_limited" else "support_rate_limited"
    elif status >= 500 and status not in (502, 504):
        status = 502
    elif status == 403:
        status = 409
    detail = {"code": code, "message": message, **extra}
    return HTTPException(status_code=status, detail=detail, headers=headers)


def _send_error(exc: FilamentDBError | HTTPException) -> dict[str, Any]:
    if isinstance(exc, FilamentDBError):
        exc = to_http(exc)
    detail = exc.detail if isinstance(exc.detail, dict) else {"code": "support_error", "message": str(exc.detail)}
    out: dict[str, Any] = {"code": str(detail.get("code")), "message": str(detail.get("message"))[:500]}
    if isinstance(detail.get("retry_after"), int):
        out["retry_after"] = detail["retry_after"]
    return out


# ── Local attachments ────────────────────────────────────────────────────


def attachments_dir() -> Path:
    """Local screenshots of drafts: below DATA_DIR, never in a public folder."""
    return app_config.DATA_DIR / "support_attachments"


def _write_attachment(name: str, data: bytes) -> None:
    folder = attachments_dir()
    folder.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(folder, 0o700)
    except OSError:
        pass
    fd = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def _read_attachment(name: str) -> bytes | None:
    if not re.fullmatch(r"[0-9a-f]{32}\.(png|jpg|webp|json)", name):
        return None
    try:
        return (attachments_dir() / name).read_bytes()
    except OSError:
        return None


def _remove_files(names: list[str]) -> None:
    for name in names:
        if not re.fullmatch(r"[0-9a-f]{32}\.(png|jpg|webp|json)", name):
            continue
        try:
            (attachments_dir() / name).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Could not remove a support screenshot file")


async def remove_files(names: list[str]) -> None:
    if names:
        await asyncio.to_thread(_remove_files, names)


@dataclass
class Image:
    content_type: str
    data: bytes
    width: int
    height: int


def _inspect_image(data: bytes) -> Image:
    from PIL import Image as PILImage

    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        content_type = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        content_type = "image/jpeg"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        content_type = "image/webp"
    else:
        raise error(422, "screenshot_invalid", "Screenshots must be PNG, JPEG or WebP images")
    try:
        # Pillow's global limit stays untouched (label rendering uses it); verify() decodes nothing.
        with PILImage.open(io.BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as img:
            width, height = img.size
            if width * height <= MAX_IMAGE_PIXELS and max(width, height) <= MAX_IMAGE_SIDE:
                img.verify()
    except Exception as exc:  # noqa: BLE001 - Pillow raises many types for bad data
        raise error(422, "screenshot_invalid", "The screenshot is not a valid image") from exc
    if width * height > MAX_IMAGE_PIXELS or max(width, height) > MAX_IMAGE_SIDE:
        raise error(422, "screenshot_too_large_dimensions", "The screenshot has too many pixels")
    return Image(content_type, data, width, height)


async def inspect_images(raw_images: list[bytes]) -> list[Image]:
    if len(raw_images) > MAX_SCREENSHOTS:
        raise error(422, "too_many_screenshots", "At most 3 screenshots")
    out = []
    for data in raw_images:
        if not data:
            raise error(422, "screenshot_invalid", "The screenshot is empty")
        if len(data) > MAX_SCREENSHOT_BYTES:
            raise error(413, "screenshot_too_large", "Screenshots may be at most 2 MB")
        out.append(await asyncio.to_thread(_inspect_image, data))
    return out


async def _store_images(
    db: AsyncSession, images: list[Image], ticket_id: int, message_id: int | None, written: list[str]
) -> None:
    for image in images:
        name = f"{uuid.uuid4().hex}.{ALLOWED_IMAGE_TYPES[image.content_type]}"
        await asyncio.to_thread(_write_attachment, name, image.data)
        written.append(name)
        db.add(
            SupportAttachment(
                ticket_id=ticket_id,
                message_id=message_id,
                filename=name,
                content_type=image.content_type,
                size=len(image.data),
                width=image.width,
                height=image.height,
            )
        )


async def prepare_data_file(db: AsyncSession, raw: bytes, filename: str | None) -> DataFile:
    """Mask a JSON data file with the same known secrets as the support log."""
    from app.core.log_redaction import Redactor, collect_known_secrets

    secrets, serials, usernames = await collect_known_secrets(db)
    redactor = Redactor(secrets=secrets, serials=serials, usernames=usernames)
    try:
        return await asyncio.to_thread(build_data_file, raw, filename, redactor)
    except ValueError as exc:
        if str(exc) == "data_file_too_large":
            raise error(413, "data_file_too_large", "The data file may be at most 2 MB") from None
        raise error(422, "data_file_invalid", "The data file must be a UTF-8 JSON object or array") from None


async def _store_data_file(
    db: AsyncSession, data_file: DataFile | None, ticket_id: int, message_id: int | None, written: list[str]
) -> None:
    if data_file is None:
        return
    name = f"{uuid.uuid4().hex}.json"
    await asyncio.to_thread(_write_attachment, name, data_file.data)
    written.append(name)
    db.add(
        SupportAttachment(
            ticket_id=ticket_id,
            message_id=message_id,
            filename=name,
            content_type=DATA_FILE_TYPE,
            size=len(data_file.data),
            display_name=data_file.name[:120],
        )
    )


# ── Parsing and output ───────────────────────────────────────────────────


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def is_connected(ticket: SupportTicket, current_instance_id: str | None) -> bool:
    return ticket.status == "draft" or (ticket.remote_id is not None and ticket.instance_id == current_instance_id)


async def _attachments(db: AsyncSession, ticket_ids: list[int]) -> dict[int, list[SupportAttachment]]:
    out: dict[int, list[SupportAttachment]] = {}
    if ticket_ids:
        rows = await db.execute(
            select(SupportAttachment).where(SupportAttachment.ticket_id.in_(ticket_ids)).order_by(SupportAttachment.id)
        )
        for att in rows.scalars():
            out.setdefault(att.ticket_id, []).append(att)
    return out


def _attachment_out(ticket_id: int, att: SupportAttachment) -> dict[str, Any]:
    if att.content_type == DATA_FILE_TYPE:
        return {
            "id": att.id,
            "kind": "data_file",
            "content_type": att.content_type,
            "filename": att.display_name or "data.json",
            "size_bytes": att.size,
            "url": f"/api/v1/support/tickets/{ticket_id}/attachments/{att.id}",
        }
    return {
        "id": att.id,
        "kind": "screenshot",
        "content_type": att.content_type,
        "size": att.size,
        "width": att.width,
        "height": att.height,
        "url": f"/api/v1/support/tickets/{ticket_id}/attachments/{att.id}",
    }


async def unread_ticket_ids(db: AsyncSession, user_id: int) -> set[int]:
    newer = exists().where(
        SupportMessage.ticket_id == SupportTicket.id,
        SupportMessage.author == "support",
        or_(SupportTicket.read_at.is_(None), SupportMessage.created_at > SupportTicket.read_at),
    )
    rows = await db.execute(select(SupportTicket.id).where(SupportTicket.user_id == user_id, newer))
    return set(rows.scalars())


async def ticket_out(
    db: AsyncSession, ticket: SupportTicket, *, detail: bool, current_instance_id: str | None, unread: set[int]
) -> dict[str, Any]:
    atts = (await _attachments(db, [ticket.id])).get(ticket.id, [])
    out: dict[str, Any] = {
        "id": ticket.id,
        "client_ref": ticket.client_ref,
        "type": ticket.type,
        "status": ticket.status,
        "is_draft": ticket.status == "draft",
        "connected": is_connected(ticket, current_instance_id),
        "title": ticket.title,
        "fixed_in_version": ticket.fixed_in_version,
        "has_log": ticket.has_log,
        "send_error": ticket.send_error,
        "unread": ticket.id in unread,
        "created_at": _iso(ticket.created_at),
        "updated_at": _iso(ticket.remote_updated_at or ticket.updated_at),
        "closed_at": _iso(ticket.closed_at),
    }
    messages = (
        (await db.execute(select(SupportMessage).where(SupportMessage.ticket_id == ticket.id).order_by(SupportMessage.created_at, SupportMessage.id)))
        .scalars()
        .all()
    )
    out["message_count"] = len(messages)
    out["draft_message_count"] = sum(1 for m in messages if m.state == "draft")
    if detail:
        out.update(
            {
                "body": ticket.body,
                "steps": ticket.steps,
                "handbook_key": ticket.handbook_key,
                "language": ticket.language,
                "sender_name": ticket.sender_name,
                "attachments": [_attachment_out(ticket.id, a) for a in atts if a.message_id is None],
                "messages": [
                    {
                        "id": m.id,
                        "author": m.author,
                        "body": m.body,
                        "state": m.state,
                        "attach_log": m.attach_log,
                        "ai_generated": bool(m.ai_generated),
                        "send_error": m.send_error,
                        "created_at": _iso(m.created_at),
                        "attachments": [_attachment_out(ticket.id, a) for a in atts if a.message_id == m.id],
                    }
                    for m in messages
                ],
            }
        )
    return out


async def load_ticket(db: AsyncSession, user_id: int, ticket_id: int) -> SupportTicket:
    """Own ticket or 404 (also for admins and for other users' ids)."""
    ticket = (
        await db.execute(
            select(SupportTicket).where(SupportTicket.id == ticket_id, SupportTicket.user_id == user_id)
        )
    ).scalar_one_or_none()
    if ticket is None:
        raise error(404, "support_ticket_not_found", "Ticket not found")
    return ticket


async def present(db: AsyncSession, user_id: int, ticket: SupportTicket, *, detail: bool = True) -> dict[str, Any]:
    await db.refresh(ticket)  # a rolled-back send expires loaded objects
    instance_id = await db.scalar(select(AppSettings.instance_id).where(AppSettings.id == 1))
    return await ticket_out(
        db, ticket, detail=detail, current_instance_id=instance_id, unread=await unread_ticket_ids(db, user_id)
    )


async def list_tickets(db: AsyncSession, user_id: int) -> list[dict[str, Any]]:
    instance_id = await db.scalar(select(AppSettings.instance_id).where(AppSettings.id == 1))
    unread = await unread_ticket_ids(db, user_id)
    tickets = (
        (await db.execute(select(SupportTicket).where(SupportTicket.user_id == user_id).order_by(SupportTicket.id.desc())))
        .scalars()
        .all()
    )
    return [await ticket_out(db, t, detail=False, current_instance_id=instance_id, unread=unread) for t in tickets]


async def mark_read(db: AsyncSession, ticket: SupportTicket) -> None:
    # The time of the newest reply comes from the FilaMan-DB; its clock may differ from ours.
    newest = await db.scalar(
        select(func.max(SupportMessage.created_at)).where(
            SupportMessage.ticket_id == ticket.id, SupportMessage.author == "support"
        )
    )
    if newest is not None:
        ticket.read_at = newest
        await db.commit()


# ── Merging remote state ─────────────────────────────────────────────────


def _with_data_files(item: dict[str, Any]) -> list[Any]:
    """``attachments`` plus a possible separate ``data_files`` list (both shapes of the DB)."""
    out: list[Any] = list(item["attachments"]) if isinstance(item.get("attachments"), list) else []
    for entry in item["data_files"] if isinstance(item.get("data_files"), list) else []:
        if isinstance(entry, dict):
            out.append({**entry, "kind": "data_file"})
    return out


async def apply_remote(db: AsyncSession, ticket: SupportTicket, remote: dict[str, Any]) -> list[str]:
    """Merge a ticket of the FilaMan-DB into the local one. Returns local files to delete."""
    to_remove: list[str] = []
    if isinstance(remote.get("id"), int):
        ticket.remote_id = remote["id"]
    status = remote.get("status")
    if isinstance(status, str) and status != "draft":
        ticket.status = status[:20]
    fixed = remote.get("fixed_in_version")
    ticket.fixed_in_version = fixed[:40] if isinstance(fixed, str) and fixed else None
    ticket.has_log = bool(remote.get("has_log"))
    ticket.remote_created_at = _parse_time(remote.get("created_at")) or ticket.remote_created_at
    ticket.remote_updated_at = _parse_time(remote.get("updated_at")) or ticket.remote_updated_at
    ticket.closed_at = _parse_time(remote.get("closed_at"))
    ticket.send_error = None
    ticket.browser_errors = None

    local_atts = (await _attachments(db, [ticket.id])).get(ticket.id, [])
    local_messages = (
        (await db.execute(select(SupportMessage).where(SupportMessage.ticket_id == ticket.id))).scalars().all()
    )

    def merge_attachments(message_id: int | None, items: Any) -> None:
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                continue
            is_data = item.get("kind") == "data_file"
            existing = next(
                (
                    a
                    for a in local_atts
                    if a.remote_id == item["id"]
                    and a.message_id == message_id
                    and (a.content_type == DATA_FILE_TYPE) == is_data
                ),
                None,
            )
            ctype = DATA_FILE_TYPE if is_data else str(item.get("content_type") or "")
            if ctype not in ALLOWED_IMAGE_TYPES and not is_data:
                continue
            if existing is None:
                existing = SupportAttachment(ticket_id=ticket.id, message_id=message_id, remote_id=item["id"],
                                             content_type=ctype, size=0)
                db.add(existing)
                local_atts.append(existing)
            existing.content_type = ctype
            if is_data:
                size = item.get("size_bytes", item.get("size"))
                existing.size = size if isinstance(size, int) else 0
                existing.display_name = clean_text(str(item.get("filename") or "data.json"), multiline=False)[:120]
                existing.width = existing.height = None
                continue
            existing.size = int(item["size"]) if isinstance(item.get("size"), int) else 0
            existing.width = item["width"] if isinstance(item.get("width"), int) else None
            existing.height = item["height"] if isinstance(item.get("height"), int) else None

    # Attachments of the ticket itself.
    atts = _with_data_files(remote)
    if atts:
        stale = [a for a in local_atts if a.message_id is None and a.filename]
        for att in stale:
            to_remove.append(att.filename or "")
            await db.delete(att)
            local_atts.remove(att)
        merge_attachments(None, atts)

    for item in remote.get("messages") if isinstance(remote.get("messages"), list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), int):
            continue
        ref = item.get("client_ref") if isinstance(item.get("client_ref"), str) else None
        message = next((m for m in local_messages if m.remote_id == item["id"]), None)
        if message is None and ref:
            message = next((m for m in local_messages if m.client_ref == ref), None)
        author = "sender" if item.get("author") == "sender" else "support"
        created = _parse_time(item.get("created_at")) or utcnow()
        if message is None:
            message = SupportMessage(ticket_id=ticket.id, author=author, body="", created_at=created)
            db.add(message)
            local_messages.append(message)
        message.remote_id = item["id"]
        message.client_ref = ref or message.client_ref
        message.author = author
        message.body = clean_text(str(item.get("body") or ""), multiline=True)[:10_000]
        message.state = "sent"
        # Only a real JSON true counts; sender messages are never AI generated.
        message.ai_generated = author == "support" and item.get("ai_generated") is True
        message.send_error = None
        message.browser_errors = None
        message.created_at = created
        await db.flush()
        message_atts = _with_data_files(item)
        for att in [a for a in local_atts if a.message_id == message.id and a.filename] if message_atts else []:
            to_remove.append(att.filename or "")
            await db.delete(att)
            local_atts.remove(att)
        merge_attachments(message.id, message_atts)
    await db.flush()
    return [n for n in to_remove if n]


# ── Drafts ───────────────────────────────────────────────────────────────


async def _draft_count(db: AsyncSession, user_id: int) -> int:
    tickets = await db.scalar(
        select(func.count()).select_from(SupportTicket).where(SupportTicket.user_id == user_id, SupportTicket.status == "draft")
    )
    messages = await db.scalar(
        select(func.count())
        .select_from(SupportMessage)
        .join(SupportTicket, SupportTicket.id == SupportMessage.ticket_id)
        .where(SupportTicket.user_id == user_id, SupportMessage.state == "draft")
    )
    return int(tickets or 0) + int(messages or 0)


def clean_browser_errors(value: Any) -> list[Any] | None:
    """Only the last 50 dict entries, at most 64 KB (the server masks them at send time)."""
    if not isinstance(value, list):
        return None
    items = [item for item in value if isinstance(item, dict)][-MAX_BROWSER_ERRORS:]
    while items and len(json.dumps(items, ensure_ascii=False, default=str).encode("utf-8")) > MAX_BROWSER_ERRORS_BYTES:
        items = items[1:]
    return items or None


async def create_ticket(
    db: AsyncSession,
    user: User,
    *,
    data: dict[str, Any],
    images: list[Image],
    data_file: DataFile | None = None,
) -> SupportTicket:
    """Store a draft ticket. ``data`` is already validated; the caller sends it afterwards."""
    if await _draft_count(db, user.id) >= MAX_DRAFTS_PER_USER:
        raise error(409, "support_too_many_drafts", "Too many unsent tickets. Send or discard some first.")
    creds = await get_credentials(db)
    now = utcnow()
    ticket = SupportTicket(
        user_id=user.id,
        instance_id=creds.instance_id,
        client_ref=str(uuid.uuid4()),
        status="draft",
        has_log=False,
        context_extra=data.get("context_extra"),
        logs_confirmed_at=now if data["type"] == "bug" else None,
        browser_errors=clean_browser_errors(data.get("browser_errors")) if data["type"] == "bug" else None,
        **{k: data[k] for k in ("type", "title", "body", "steps", "handbook_key", "language", "sender_name")},
    )
    written: list[str] = []
    try:
        db.add(ticket)
        await db.flush()
        await _store_images(db, images, ticket.id, None, written)
        await _store_data_file(db, data_file, ticket.id, None, written)
        await db.commit()
    except BaseException:
        await db.rollback()
        await remove_files(written)
        raise
    return ticket


async def add_message(
    db: AsyncSession,
    user: User,
    ticket: SupportTicket,
    *,
    data: dict[str, Any],
    images: list[Image],
    data_file: DataFile | None = None,
) -> SupportMessage:
    if ticket.status == "draft":
        raise error(409, "support_ticket_is_draft", "Send the ticket first")
    if ticket.status == "rejected":
        raise error(409, "support_ticket_rejected", "Rejected tickets take no replies")
    await _require_connected(db, ticket)
    if data["attach_log"] and ticket.type != "bug":
        raise error(422, "log_not_allowed", "Logs are only allowed for bug reports")
    if await _draft_count(db, user.id) >= MAX_DRAFTS_PER_USER:
        raise error(409, "support_too_many_drafts", "Too many unsent messages. Send or discard some first.")
    message = SupportMessage(
        ticket_id=ticket.id,
        author="sender",
        body=data["body"],
        state="draft",
        client_ref=str(uuid.uuid4()),
        attach_log=data["attach_log"],
        logs_confirmed_at=utcnow() if data["attach_log"] else None,
        browser_errors=clean_browser_errors(data.get("browser_errors")) if data["attach_log"] else None,
        created_at=utcnow(),
    )
    written: list[str] = []
    try:
        db.add(message)
        await db.flush()
        await _store_images(db, images, ticket.id, message.id, written)
        await _store_data_file(db, data_file, ticket.id, message.id, written)
        await db.commit()
    except BaseException:
        await db.rollback()
        await remove_files(written)
        raise
    return message


async def _require_connected(db: AsyncSession, ticket: SupportTicket) -> Credentials:
    creds = await get_credentials(db)
    if ticket.status != "draft" and (ticket.remote_id is None or ticket.instance_id != creds.instance_id):
        raise error(
            409,
            "support_ticket_disconnected",
            "This ticket belongs to an earlier support connection and can no longer be changed here.",
        )
    return creds


async def _file_payloads(db: AsyncSession, ticket_id: int, message_id: int | None) -> list[tuple[str, bytes, str]]:
    rows = (
        await db.execute(
            select(SupportAttachment)
            .where(
                SupportAttachment.ticket_id == ticket_id,
                SupportAttachment.message_id.is_(None) if message_id is None else SupportAttachment.message_id == message_id,
                SupportAttachment.filename.is_not(None),
            )
            .order_by(SupportAttachment.id)
        )
    ).scalars().all()
    out = []
    for att in rows:
        data = await asyncio.to_thread(_read_attachment, att.filename or "")
        if data is None:
            raise error(409, "support_attachment_missing", "A screenshot of this draft is no longer available")
        if att.content_type == DATA_FILE_TYPE:
            out.append((att.display_name or "data.json", data, att.content_type))
        else:
            out.append((f"screenshot.{ALLOWED_IMAGE_TYPES[att.content_type]}", data, att.content_type))
    return out


async def _collect_log(db: AsyncSession, browser_errors: Any) -> str:
    try:
        return await collect_support_log(db, browser_errors)
    except Exception as exc:  # noqa: BLE001 - never send without a safely masked log
        logger.error("Support log could not be collected (%s)", type(exc).__name__)
        raise error(500, "support_log_failed", "The log could not be collected, nothing was sent") from exc


async def send_ticket(db: AsyncSession, user_id: int, ticket: SupportTicket) -> dict[str, Any] | None:
    """Send a draft. Failures keep the draft and are stored in ``send_error`` (returned)."""
    if ticket.status != "draft":
        return None
    try:
        creds = await get_credentials(db)
        sender_ref = await get_sender_ref(db, user_id)
        payload: dict[str, Any] = {
            "client_ref": ticket.client_ref,
            "sender_ref": sender_ref,
            "sender_name": ticket.sender_name,
            "type": ticket.type,
            "title": ticket.title,
            "body": ticket.body,
            "language": ticket.language,
            "context": {**await collect_support_context(db), **(ticket.context_extra or {})},
        }
        if ticket.steps:
            payload["steps"] = ticket.steps
        if ticket.handbook_key:
            payload["handbook_key"] = ticket.handbook_key
        if ticket.type == "bug":
            if ticket.logs_confirmed_at is None:
                raise error(422, "log_confirmation_required", "The log has to be confirmed")
            payload["log"] = await _collect_log(db, ticket.browser_errors)
            payload["logs_confirmed_at"] = _iso(ticket.logs_confirmed_at)
        files = await _file_payloads(db, ticket.id, None)
        await db.commit()  # no open transaction while waiting (would lock SQLite)
        remote = await remote_request(creds, "POST", "/tickets", payload=payload, files=files)
    except FilamentDBError as exc:
        return await _keep_draft(db, ticket, _send_error(exc))
    except HTTPException as exc:
        return await _keep_draft(db, ticket, _send_error(exc))
    if not isinstance(remote, dict):
        return await _keep_draft(db, ticket, {"code": "support_remote_invalid", "message": "Invalid answer"})
    ticket.instance_id = creds.instance_id  # a draft always goes out with the current connection
    removable = await apply_remote(db, ticket, remote)
    await db.commit()
    await remove_files(removable)
    return None


async def _keep_draft(db: AsyncSession, ticket: SupportTicket | SupportMessage, err: dict[str, Any]) -> dict[str, Any]:
    await db.rollback()
    await db.refresh(ticket)  # rollback expired it; a lazy load later would fail in async code
    ticket.send_error = err
    await db.commit()
    return err


async def send_draft_messages(db: AsyncSession, user_id: int, ticket: SupportTicket) -> dict[str, Any] | None:
    """Send the draft replies of a ticket in order; stops at the first failure."""
    drafts = (
        (
            await db.execute(
                select(SupportMessage)
                .where(SupportMessage.ticket_id == ticket.id, SupportMessage.state == "draft")
                .order_by(SupportMessage.created_at, SupportMessage.id)
            )
        )
        .scalars()
        .all()
    )
    for message in drafts:
        err = await _send_message(db, user_id, ticket, message)
        if err is not None:
            return err
    return None


async def _send_message(db: AsyncSession, user_id: int, ticket: SupportTicket, message: SupportMessage) -> dict[str, Any] | None:
    try:
        creds = await _require_connected(db, ticket)
        sender_ref = await get_sender_ref(db, user_id)
        payload: dict[str, Any] = {"client_ref": message.client_ref, "sender_ref": sender_ref, "body": message.body}
        if message.attach_log:
            if message.logs_confirmed_at is None:
                raise error(422, "log_confirmation_required", "The log has to be confirmed")
            payload["log"] = await _collect_log(db, message.browser_errors)
            payload["logs_confirmed_at"] = _iso(message.logs_confirmed_at)
        files = await _file_payloads(db, ticket.id, message.id)
        await db.commit()  # see send_ticket
        remote = await remote_request(creds, "POST", f"/tickets/{ticket.remote_id}/messages", payload=payload, files=files)
    except FilamentDBError as exc:
        return await _keep_draft(db, message, _send_error(exc))
    except HTTPException as exc:
        if exc.status_code == 409 and isinstance(exc.detail, dict) and exc.detail.get("code") == "support_ticket_disconnected":
            raise
        return await _keep_draft(db, message, _send_error(exc))
    if not isinstance(remote, dict):
        return await _keep_draft(db, message, {"code": "support_remote_invalid", "message": "Invalid answer"})
    removable = await apply_remote(db, ticket, remote)
    await db.commit()
    await remove_files(removable)
    return None


async def discard_message(db: AsyncSession, ticket: SupportTicket, message_id: int) -> None:
    message = (
        await db.execute(select(SupportMessage).where(SupportMessage.id == message_id, SupportMessage.ticket_id == ticket.id))
    ).scalar_one_or_none()
    if message is None or message.state != "draft":
        raise error(404, "support_message_not_found", "Draft message not found")
    names = await _local_files(db, ticket.id, message.id)
    await db.execute(delete(SupportAttachment).where(SupportAttachment.message_id == message.id))
    await db.delete(message)
    await db.commit()
    await remove_files(names)


async def _local_files(db: AsyncSession, ticket_id: int, message_id: int | None = None, *, whole: bool = False) -> list[str]:
    stmt = select(SupportAttachment.filename).where(SupportAttachment.ticket_id == ticket_id, SupportAttachment.filename.is_not(None))
    if not whole:
        stmt = stmt.where(SupportAttachment.message_id.is_(None) if message_id is None else SupportAttachment.message_id == message_id)
    return [n for n in (await db.execute(stmt)).scalars() if n]


async def close_ticket(db: AsyncSession, user_id: int, ticket: SupportTicket) -> None:
    if ticket.status == "draft":
        raise error(409, "support_ticket_is_draft", "Send or discard the ticket first")
    if ticket.status == "rejected":
        raise error(409, "support_ticket_rejected", "Ticket is already closed")
    creds = await _require_connected(db, ticket)
    sender_ref = await get_sender_ref(db, user_id)
    await db.commit()
    try:
        remote = await remote_request(creds, "POST", f"/tickets/{ticket.remote_id}/close", params={"sender_ref": sender_ref})
    except FilamentDBError as exc:
        raise to_http(exc) from exc
    if isinstance(remote, dict):
        removable = await apply_remote(db, ticket, remote)
        await db.commit()
        await remove_files(removable)


async def delete_ticket(db: AsyncSession, user_id: int, ticket: SupportTicket) -> None:
    """Delete locally; a connected ticket is deleted at the FilaMan-DB first (log included)."""
    # Drafts and tickets of an earlier connection never need the key.
    instance_id = await fdb_http.load_instance_id(db)
    if ticket.status != "draft" and ticket.remote_id is not None and ticket.instance_id == instance_id:
        creds = await get_credentials(db)
        sender_ref = await get_sender_ref(db, user_id)
        await db.commit()
        try:
            await remote_request(creds, "DELETE", f"/tickets/{ticket.remote_id}", params={"sender_ref": sender_ref})
        except FilamentDBError as exc:
            if not (exc.status_code == 404 and exc.code == "support_ticket_not_found"):
                raise to_http(exc) from exc
    await purge_local(db, [ticket.id])


async def purge_local(db: AsyncSession, ticket_ids: list[int]) -> None:
    names: list[str] = []
    for ticket_id in ticket_ids:
        names += await _local_files(db, ticket_id, whole=True)
    # Explicit deletes: they must not depend on the database enforcing the cascade.
    await db.execute(delete(SupportAttachment).where(SupportAttachment.ticket_id.in_(ticket_ids)))
    await db.execute(delete(SupportMessage).where(SupportMessage.ticket_id.in_(ticket_ids)))
    await db.execute(delete(SupportTicket).where(SupportTicket.id.in_(ticket_ids)))
    await db.commit()
    await remove_files(names)


async def purge_all_local(db: AsyncSession) -> list[str]:
    """For a backup restore: tickets belong to the old user ids. Returns files to delete."""
    names = [
        n
        for n in (await db.execute(select(SupportAttachment.filename).where(SupportAttachment.filename.is_not(None)))).scalars()
        if n
    ]
    for model in (SupportAttachment, SupportMessage, SupportTicket, SupportSender):
        await db.execute(delete(model))
    return names


# ── Attachment proxy ─────────────────────────────────────────────────────


async def read_attachment(
    db: AsyncSession, user: User, ticket: SupportTicket, attachment_id: int
) -> tuple[bytes, str, str | None]:
    """(data, content type, file name for data files). Ownership of the ticket is checked by the caller."""
    att = (
        await db.execute(
            select(SupportAttachment).where(SupportAttachment.id == attachment_id, SupportAttachment.ticket_id == ticket.id)
        )
    ).scalar_one_or_none()
    if att is None:
        raise error(404, "support_attachment_not_found", "Screenshot not found")
    if att.filename:
        data = await asyncio.to_thread(_read_attachment, att.filename)
        if data is None:
            raise error(404, "support_attachment_gone", "Screenshot is no longer available")
        return data, att.content_type, att.display_name if att.content_type == DATA_FILE_TYPE else None
    creds = await _require_connected(db, ticket)
    if att.remote_id is None:
        raise error(404, "support_attachment_gone", "Screenshot is no longer available")
    try:
        resp = await remote_request(
            creds, "GET", f"/tickets/{ticket.remote_id}/attachments/{att.remote_id}", raw=True
        )
    except FilamentDBError as exc:
        if exc.status_code == 404:
            raise error(404, "support_attachment_gone", "Screenshot is no longer available") from exc
        raise to_http(exc) from exc
    content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
    data = resp.content
    if att.content_type == DATA_FILE_TYPE:
        if content_type != DATA_FILE_TYPE or len(data) > MAX_DATA_FILE_BYTES * 2:
            raise error(502, "support_attachment_invalid", "The data file has an unexpected format")
        return data, content_type, att.display_name
    if content_type not in ALLOWED_IMAGE_TYPES or len(data) > MAX_SCREENSHOT_BYTES * 2:
        raise error(502, "support_attachment_invalid", "The screenshot has an unexpected format")
    return data, content_type, None


# ── Sync ─────────────────────────────────────────────────────────────────


async def _ensure_state(db: AsyncSession) -> SupportState:
    state = await db.get(SupportState, 1)
    if state is None:
        try:
            db.add(SupportState(id=1))
            await db.commit()
        except IntegrityError:
            await db.rollback()
        state = await db.get(SupportState, 1)
    assert state is not None
    await db.refresh(state)
    return state


async def sync_info(db: AsyncSession) -> dict[str, Any]:
    state = await _ensure_state(db)
    next_at = state.last_sync_attempt_at + SYNC_COOLDOWN if state.last_sync_attempt_at else None
    return {"last_sync_at": _iso(state.last_sync_at), "next_sync_allowed_at": _iso(next_at)}


async def _acquire_sync_slot(db: AsyncSession) -> None:
    """60 s lock per installation across all workers: one conditional UPDATE decides."""
    await _ensure_state(db)
    now = utcnow()
    result = await db.execute(
        update(SupportState)
        .where(
            SupportState.id == 1,
            or_(SupportState.last_sync_attempt_at.is_(None), SupportState.last_sync_attempt_at <= now - SYNC_COOLDOWN),
        )
        .values(last_sync_attempt_at=now)
    )
    await db.commit()
    if result.rowcount == 0:
        state = await _ensure_state(db)
        last = state.last_sync_attempt_at or now
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        wait = max(1, int((last + SYNC_COOLDOWN - now).total_seconds()) + 1)
        raise error(
            429,
            "support_sync_cooldown",
            "Syncing is only possible once a minute. Please wait a moment.",
            retry_after=wait,
        )


async def _syncable_count(db: AsyncSession, instance_id: str, *, open_only: bool) -> int:
    stmt = select(func.count()).select_from(SupportTicket).where(
        SupportTicket.remote_id.is_not(None), SupportTicket.instance_id == instance_id, SupportTicket.status != "draft"
    )
    if open_only:
        stmt = stmt.where(SupportTicket.status.not_in(CLOSED_STATUSES))
    return int(await db.scalar(stmt) or 0)


async def sync(db: AsyncSession, *, open_only: bool = False) -> dict[str, Any]:
    """Fetch changes of this installation. No connected ticket means no request at all."""
    instance_id = await fdb_http.load_instance_id(db)
    if not instance_id or await _syncable_count(db, instance_id, open_only=open_only) == 0:
        return {"synced": False, "reason": "no_tickets", **await sync_info(db)}
    creds = await get_credentials(db)
    await _acquire_sync_slot(db)
    state = await _ensure_state(db)
    since = state.since_cursor
    if since is None:
        # Without "since" the FilaMan-DB reports no deleted tickets.
        since = await db.scalar(
            select(func.min(SupportTicket.remote_created_at)).where(
                SupportTicket.remote_id.is_not(None), SupportTicket.instance_id == creds.instance_id
            )
        )
        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
    removable: list[str] = []
    deleted_total = 0
    updated = 0
    server_time: datetime | None = None
    complete = False
    try:
        for _ in range(SYNC_MAX_PAGES):
            params: dict[str, Any] = {"limit": SYNC_PAGE_LIMIT}
            if since is not None:
                params["since"] = _iso(since)
            page = await remote_request(creds, "GET", "/tickets", params=params)
            if not isinstance(page, dict):
                raise FilamentDBError(502, "support_remote_invalid", "The FilaMan-DB returned invalid data")
            server_time = _parse_time(page.get("server_time")) or utcnow()
            remote_tickets = [t for t in page.get("tickets", []) if isinstance(t, dict) and isinstance(t.get("id"), int)]
            ids = [t["id"] for t in remote_tickets]
            local = {}
            if ids:
                rows = await db.execute(
                    select(SupportTicket).where(SupportTicket.remote_id.in_(ids), SupportTicket.instance_id == creds.instance_id)
                )
                local = {t.remote_id: t for t in rows.scalars()}
            for remote in remote_tickets:
                ticket = local.get(remote["id"])
                if ticket is not None:
                    removable += await apply_remote(db, ticket, remote)
                    updated += 1
            deleted_ids = [i for i in page.get("deleted_ids", []) if isinstance(i, int)]
            if deleted_ids:
                rows = await db.execute(
                    select(SupportTicket.id).where(
                        SupportTicket.remote_id.in_(deleted_ids), SupportTicket.instance_id == creds.instance_id
                    )
                )
                gone = list(rows.scalars())
                if gone:
                    deleted_total += len(gone)
                    for ticket_id in gone:
                        removable += await _local_files(db, ticket_id, whole=True)
                    await db.execute(delete(SupportAttachment).where(SupportAttachment.ticket_id.in_(gone)))
                    await db.execute(delete(SupportMessage).where(SupportMessage.ticket_id.in_(gone)))
                    await db.execute(delete(SupportTicket).where(SupportTicket.id.in_(gone)))
            await db.commit()
            if not page.get("has_more"):
                complete = True
                break
            latest = max((_parse_time(t.get("updated_at")) for t in remote_tickets if _parse_time(t.get("updated_at"))), default=None)
            if latest is None or (since is not None and latest <= since):
                break
            since = latest
    except FilamentDBError as exc:
        await db.rollback()
        raise to_http(exc) from exc
    await remove_files(removable)
    state = await _ensure_state(db)
    if complete and server_time is not None:
        state.since_cursor = server_time
        state.last_sync_at = utcnow()
        await db.commit()
    return {"synced": True, "updated": updated, "deleted": deleted_total, **await sync_info(db)}


def instance_offset_seconds(instance_id: str | None) -> int:
    """Stable offset per installation (0-30 min) so installations do not sync at the same second."""
    try:
        return int(instance_id[:8], 16) % 1800 if instance_id else 0
    except ValueError:
        return 0


async def run_sync_once() -> None:
    """Background job (hourly, primary worker): only with open connected tickets."""
    from app.core.database import async_session_maker

    async with async_session_maker() as db:
        try:
            await sync(db, open_only=True)
        except HTTPException as exc:
            await db.rollback()
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            logger.info("Support sync skipped: %s", detail.get("code", exc.status_code))


async def has_open_tickets() -> bool:
    from app.core.database import async_session_maker

    async with async_session_maker() as db:
        instance_id = await db.scalar(select(AppSettings.instance_id).where(AppSettings.id == 1))
        return bool(instance_id) and await _syncable_count(db, instance_id, open_only=True) > 0


async def unread_count(db: AsyncSession, user_id: int) -> int:
    return len(await unread_ticket_ids(db, user_id))


_PAGE_RE = re.compile(r"^/[A-Za-z0-9_.~:%/-]{0,199}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}\Z")


def sanitize_page(value: Any) -> str | None:
    """Path only (no query/hash), IDs and long opaque segments replaced, max. 200 characters."""
    if not isinstance(value, str):
        return None
    path = value.split("?", 1)[0].split("#", 1)[0].strip()
    if not _PAGE_RE.match(path):
        return None
    parts = []
    for part in path.split("/"):
        if part.isdigit() or re.fullmatch(r"[0-9a-fA-F-]{32,36}", part):
            part = ":id"
        elif len(part) >= 24:
            part = ":token"
        parts.append(part)
    return "/".join(parts)[:200]


def sanitize_request_id(value: Any) -> str | None:
    return value if isinstance(value, str) and _REQUEST_ID_RE.match(value) else None
