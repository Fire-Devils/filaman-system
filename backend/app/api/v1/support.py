"""Support tickets of the logged-in user (contract: docs/support-messages.md).

Every endpoint is for a logged-in *user* (web session or a user's API key, e.g. the
mobile app; no device) and strictly limited to the user's own tickets: foreign ids are 404, also for admins.
Authorization is always a dependency (``support_user`` / ``AdminSupportUser``).
Errors of the FilaMan-DB are never passed on as 401 (that would log the user out).
"""

import json
import logging
import re
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import select

from app.api.deps import DBSession, RequirePermission, require_auth, resolve_user_permissions
from app.models import User
from app.services import support_service as svc
from app.services.support_datafile import sanitize_filename
from app.services.support_log_service import collect_support_log

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/support", tags=["Support"])

MAX_REQUEST_BYTES = 10 * 1024 * 1024
MAX_PAYLOAD_CHARS = 200_000


async def support_user(request: Request, db: DBSession) -> User:
    """Active user behind a web session or an unrestricted user API key; scoped keys and devices get 403 (not 401)."""
    principal = await require_auth(request)
    msg = "Support requires a user login or a user API key"
    if principal.auth_type not in ("session", "api_key") or principal.user_id is None:
        raise svc.error(403, "support_session_required", msg)
    if principal.auth_type == "api_key" and principal.scopes is not None:
        # Scoped keys (e.g. read-only MCP keys) must not send tickets with logs.
        raise svc.error(403, "support_session_required", msg)
    user = await db.get(User, principal.user_id)
    if user is None or not user.is_active:
        raise svc.error(403, "support_session_required", msg)
    return user


SupportUser = Annotated[User, Depends(support_user)]


async def _admin_check(user: SupportUser, db: DBSession, _perm=RequirePermission("admin:system")) -> User:
    return user


AdminSupportUser = Annotated[User, Depends(_admin_check)]


# ── Input ────────────────────────────────────────────────────────────────


class TicketIn(BaseModel):
    type: Literal["bug", "feature", "question", "feedback"]
    title: str = Field(..., min_length=1, max_length=400)
    body: str = Field(..., min_length=1, max_length=20_000)
    steps: str | None = Field(None, max_length=10_000)
    handbook_key: str | None = Field(None, max_length=200)
    sender_name: str | None = Field(None, max_length=400)
    language: str = Field("en", max_length=32)
    logs_confirmed: bool = False
    browser_errors: list[Any] | None = None
    page: str | None = Field(None, max_length=1000)
    request_id: str | None = Field(None, max_length=200)

    @field_validator("browser_errors")
    @classmethod
    def _limit_errors(cls, value: list[Any] | None) -> list[Any] | None:
        return value[-200:] if value else value


class MessageIn(BaseModel):
    body: str = Field(..., min_length=1, max_length=20_000)
    attach_log: bool = False
    logs_confirmed: bool = False
    browser_errors: list[Any] | None = None

    @field_validator("browser_errors")
    @classmethod
    def _limit_errors(cls, value: list[Any] | None) -> list[Any] | None:
        return value[-200:] if value else value


class LogPreviewIn(BaseModel):
    browser_errors: list[Any] | None = None


def _validation_error(exc: ValidationError) -> HTTPException:
    fields = sorted({".".join(str(p) for p in e["loc"]) for e in exc.errors() if e["loc"]})
    return svc.error(422, "validation_error", "Invalid fields: " + (", ".join(fields) or "payload"), fields=fields)


def _bad(field: str, message: str) -> HTTPException:
    return svc.error(422, "validation_error", message, fields=[field])


async def _read_form(
    request: Request, payload: str, screenshots: list[UploadFile], data_files: list[UploadFile] | None = None
) -> tuple[dict[str, Any], list[bytes], tuple[bytes, str | None] | None]:
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_REQUEST_BYTES:
        raise svc.error(413, "request_too_large", "The request is too large")
    if len(payload) > MAX_PAYLOAD_CHARS:
        raise svc.error(413, "request_too_large", "The request is too large")
    try:
        data = json.loads(payload)
    except (ValueError, RecursionError):
        raise svc.error(422, "payload_invalid", "Field 'payload' is not valid JSON") from None
    if not isinstance(data, dict):
        raise svc.error(422, "payload_invalid", "Field 'payload' must be a JSON object")
    if len(screenshots) > svc.MAX_SCREENSHOTS:
        raise svc.error(422, "too_many_screenshots", "At most 3 screenshots")
    images: list[bytes] = []
    for upload in screenshots:
        chunks: list[bytes] = []
        total = 0
        while chunk := await upload.read(64 * 1024):
            total += len(chunk)
            if total > svc.MAX_SCREENSHOT_BYTES:
                raise svc.error(413, "screenshot_too_large", "Screenshots may be at most 2 MB")
            chunks.append(chunk)
        images.append(b"".join(chunks))
    data_file: tuple[bytes, str | None] | None = None
    if data_files:
        if len(data_files) > 1:
            raise svc.error(422, "too_many_data_files", "At most one data file")
        upload = data_files[0]
        chunks = []
        total = 0
        while chunk := await upload.read(64 * 1024):
            total += len(chunk)
            if total > svc.MAX_DATA_FILE_BYTES:
                raise svc.error(413, "data_file_too_large", "The data file may be at most 2 MB")
            chunks.append(chunk)
        data_file = (b"".join(chunks), upload.filename)
    return data, images, data_file


def _ticket_data(model: TicketIn, user: User) -> dict[str, Any]:
    title = svc.clean_text(model.title, multiline=False)
    body = svc.clean_text(model.body, multiline=True)
    steps = svc.clean_text(model.steps, multiline=True) if model.steps else None
    name = svc.clean_text(model.sender_name or user.display_name or "", multiline=False)
    if not 5 <= len(title) <= 120:
        raise _bad("title", "The title needs 5 to 120 characters")
    if not 20 <= len(body) <= 10_000:
        raise _bad("body", "The description needs 20 to 10,000 characters")
    if not 1 <= len(name) <= 100:
        raise _bad("sender_name", "The display name needs 1 to 100 characters")
    if steps is not None and len(steps) > 5_000:
        raise _bad("steps", "The steps may have at most 5,000 characters")
    language = model.language if re.fullmatch(r"[A-Za-z]{2,3}(?:[_-][A-Za-z0-9]{2,8})?", model.language) else "en"
    handbook_key = model.handbook_key
    if model.type == "bug":
        if not steps:
            raise svc.error(422, "steps_required", "Steps to reproduce are required for bugs")
        if not model.logs_confirmed:
            raise svc.error(422, "log_confirmation_required", "Confirm that you have read what is sent along")
    elif model.type == "question":
        if not handbook_key or not re.fullmatch(r"[\w.:/#-]{1,100}", handbook_key):
            raise svc.error(422, "handbook_key_required", "Choose the manual chapter first")
    if model.type != "question":
        handbook_key = None
    if model.type != "bug":
        steps = steps if model.type in ("feature", "feedback") else None
    extra: dict[str, Any] = {}
    if page := svc.sanitize_page(model.page):
        extra["page"] = page
    if request_id := svc.sanitize_request_id(model.request_id):
        extra["request_id"] = request_id
    return {
        "type": model.type,
        "title": title,
        "body": body,
        "steps": steps,
        "handbook_key": handbook_key,
        "language": language,
        "sender_name": name,
        "browser_errors": model.browser_errors,
        "context_extra": extra or None,
    }


# ── Overview ─────────────────────────────────────────────────────────────


@router.get("/status")
async def get_status(user: SupportUser, db: DBSession):
    permissions = await resolve_user_permissions(db, user.id)
    return {
        "unread_count": await svc.unread_count(db, user.id),
        "open_tickets": len(
            [t for t in await svc.list_tickets(db, user.id) if t["status"] not in svc.CLOSED_STATUSES and not t["is_draft"]]
        ),
        "display_name": user.display_name or "",
        "is_admin": bool(user.is_superadmin or "admin:system" in permissions),
        "language": getattr(user, "language", None) or "en",
        **await svc.sync_info(db),
    }


@router.get("/tickets")
async def list_tickets(user: SupportUser, db: DBSession):
    return {"items": await svc.list_tickets(db, user.id)}


@router.post("/tickets", status_code=201)
async def create_ticket(
    request: Request,
    user: SupportUser,
    db: DBSession,
    payload: Annotated[str, Form()],
    screenshots: Annotated[list[UploadFile], File()] = [],  # noqa: B006
    data_file: Annotated[list[UploadFile], File()] = [],  # noqa: B006
):
    uid = user.id
    raw, files, raw_data_file = await _read_form(request, payload, screenshots, data_file)
    try:
        model = TicketIn.model_validate(raw)
    except ValidationError as exc:
        raise _validation_error(exc) from None
    data = _ticket_data(model, user)
    images = await svc.inspect_images(files)
    prepared = await svc.prepare_data_file(db, *raw_data_file) if raw_data_file else None
    ticket = await svc.create_ticket(db, user, data=data, images=images, data_file=prepared)
    await svc.send_ticket(db, uid, ticket)
    return await svc.present(db, uid, ticket)


@router.get("/tickets/{ticket_id}")
async def get_ticket(ticket_id: int, user: SupportUser, db: DBSession):
    uid = user.id
    ticket = await svc.load_ticket(db, uid, ticket_id)
    return await svc.present(db, uid, ticket)


@router.post("/tickets/{ticket_id}/messages", status_code=201)
async def add_message(
    ticket_id: int,
    request: Request,
    user: SupportUser,
    db: DBSession,
    payload: Annotated[str, Form()],
    screenshots: Annotated[list[UploadFile], File()] = [],  # noqa: B006
    data_file: Annotated[list[UploadFile], File()] = [],  # noqa: B006
):
    uid = user.id
    ticket = await svc.load_ticket(db, uid, ticket_id)
    raw, files, raw_data_file = await _read_form(request, payload, screenshots, data_file)
    try:
        model = MessageIn.model_validate(raw)
    except ValidationError as exc:
        raise _validation_error(exc) from None
    body = svc.clean_text(model.body, multiline=True)
    if not 2 <= len(body) <= 10_000:
        raise _bad("body", "The message needs 2 to 10,000 characters")
    if model.attach_log and not model.logs_confirmed:
        raise svc.error(422, "log_confirmation_required", "Confirm that you have read what is sent along")
    images = await svc.inspect_images(files)
    prepared = await svc.prepare_data_file(db, *raw_data_file) if raw_data_file else None
    await svc.add_message(
        db,
        user,
        ticket,
        data={"body": body, "attach_log": model.attach_log, "browser_errors": model.browser_errors},
        images=images,
        data_file=prepared,
    )
    await svc.send_draft_messages(db, uid, ticket)
    return await svc.present(db, uid, ticket)


@router.post("/tickets/{ticket_id}/resend")
async def resend(ticket_id: int, user: SupportUser, db: DBSession):
    uid = user.id
    ticket = await svc.load_ticket(db, uid, ticket_id)
    if ticket.status == "draft":
        await svc.send_ticket(db, uid, ticket)
    else:
        await svc.send_draft_messages(db, uid, ticket)
    return await svc.present(db, uid, ticket)


@router.post("/tickets/{ticket_id}/close")
async def close_ticket(ticket_id: int, user: SupportUser, db: DBSession):
    uid = user.id
    ticket = await svc.load_ticket(db, uid, ticket_id)
    await svc.close_ticket(db, uid, ticket)
    return await svc.present(db, uid, ticket)


@router.post("/tickets/{ticket_id}/read", status_code=204)
async def read_ticket(ticket_id: int, user: SupportUser, db: DBSession):
    uid = user.id
    ticket = await svc.load_ticket(db, uid, ticket_id)
    await svc.mark_read(db, ticket)
    return Response(status_code=204)


@router.delete("/tickets/{ticket_id}", status_code=204)
async def delete_ticket(ticket_id: int, user: SupportUser, db: DBSession):
    uid = user.id
    ticket = await svc.load_ticket(db, uid, ticket_id)
    await svc.delete_ticket(db, uid, ticket)
    return Response(status_code=204)


@router.delete("/tickets/{ticket_id}/messages/{message_id}", status_code=204)
async def discard_message(ticket_id: int, message_id: int, user: SupportUser, db: DBSession):
    uid = user.id
    ticket = await svc.load_ticket(db, uid, ticket_id)
    await svc.discard_message(db, ticket, message_id)
    return Response(status_code=204)


@router.get("/tickets/{ticket_id}/attachments/{attachment_id}")
async def get_attachment(ticket_id: int, attachment_id: int, user: SupportUser, db: DBSession):
    uid = user.id
    # Ownership is checked before anything is read or fetched.
    ticket = await svc.load_ticket(db, uid, ticket_id)
    data, content_type, data_name = await svc.read_attachment(db, user, ticket, attachment_id)
    if data_name is not None:
        safe = sanitize_filename(data_name)
        return Response(
            content=data,
            media_type="application/json",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
                "Content-Disposition": f'attachment; filename="{safe}"',
                "Content-Security-Policy": "default-src 'none'; sandbox",
                "Cross-Origin-Resource-Policy": "same-origin",
            },
        )
    return Response(
        content=data,
        media_type=content_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'inline; filename="screenshot.{svc.ALLOWED_IMAGE_TYPES[content_type]}"',
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cross-Origin-Resource-Policy": "same-origin",
        },
    )


@router.post("/sync")
async def sync_now(user: SupportUser, db: DBSession):
    return await svc.sync(db)


@router.post("/log-preview")
async def log_preview(body: LogPreviewIn, user: AdminSupportUser, db: DBSession):
    try:
        log = await collect_support_log(db, body.browser_errors)
    except Exception as exc:  # noqa: BLE001
        logger.error("Support log preview failed (%s)", type(exc).__name__)
        raise svc.error(500, "support_log_failed", "The log could not be collected") from exc
    return {"log": log, "size": len(log.encode("utf-8"))}


@router.post("/reset-connection", status_code=204)
async def reset_connection(user: AdminSupportUser, db: DBSession):
    await svc.reset_connection(db)
    return Response(status_code=204)
