"""Community-Beiträge an die FilaMan-DB: Token, Einreichen, Abgleich, Druckprofile.

Der Token ist persönlich (je User, verschlüsselt in ``users``). Token verwalten,
Senden, Bewerten und Melden brauchen ``filamentdb:contribute`` (als Dependency im
Funktionskopf) und laufen mit dem Token des aufrufenden Users. Die Liste zeigt
die eigenen Beiträge, mit ``admin:system`` alle. Ein
Community-Profil übernehmen ``filaments:update``. Fehler der FilaMan-DB kommen
mit eigenem Code an die Oberfläche (``filamentdb_token_invalid``,
``daily_limit_reached``, ``implausible_value`` mit ``field`` …); ein ungültiger
Token wird absichtlich nicht als 401 zurückgegeben.
"""

import logging
import time
from collections.abc import Awaitable
from typing import Any, Literal, TypeVar

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select

from app.api.deps import DBSession, PrincipalDep, RequirePermission, ensure_any_permission, resolve_user_permissions
from app.core.app_secret import encrypt_app_secret
from app.models import FilamentDBContribution, FilamentPrinterProfile, User
from app.models.plugin import InstalledPlugin
from app.services import filamentdb_contribution_service as svc
from app.services.filamentdb_contrib_client import FilamentDBError, fdb_request

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/filamentdb", tags=["FilamentDB Contributions"])

T = TypeVar("T")
EntityType = Literal["manufacturer", "filament", "printer_model", "print_profile"]

_CONTRIBUTE = RequirePermission("filamentdb:contribute")

# Ab diesem Score gilt ein Treffer der DB als echtes Duplikat.
_DUPLICATE_SCORE = 0.65


_LINK_PERMISSION = {
    "manufacturer": "manufacturers:update",
    "filament": "filaments:update",
    "print_profile": "filaments:update",
    "printer_model": "printers:update",
}


async def _guard(coro: Awaitable[T]) -> T:
    try:
        return await coro
    except FilamentDBError as exc:
        raise exc.to_http() from exc


# ── Token (Profileinstellungen, je User) ─────────────────────────────────


class TokenSet(BaseModel):
    token: str = Field(..., min_length=8, max_length=200)


class TokenStatus(BaseModel):
    saved: bool
    display_name: str | None = None
    scopes: list[str] | None = None


async def _own_user(db: DBSession, principal) -> User:
    """Der Token gehört dem eingeloggten User; API-Keys/Geräte ohne User scheitern."""
    user = await svc.get_user(db, principal.user_id)
    if user is None:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "filamentdb_token_user_required",
                "message": "The FilaMan-DB token belongs to a user account",
            },
        )
    return user


@router.get("/token", response_model=TokenStatus)
async def get_token_status(db: DBSession, principal=RequirePermission("filamentdb:contribute")):
    """Nie den Token selbst, nur ob einer gespeichert ist."""
    user = await _own_user(db, principal)
    saved = bool(user.filamentdb_token_enc)
    return TokenStatus(saved=saved, display_name=user.filamentdb_token_name if saved else None)


@router.put("/token", response_model=TokenStatus)
async def set_token(
    data: TokenSet, db: DBSession, principal=RequirePermission("filamentdb:contribute")
):
    user = await _own_user(db, principal)
    token = data.token.strip()
    who = await _guard(fdb_request("GET", "/token/whoami", token=token))
    who = who if isinstance(who, dict) else {}
    user.filamentdb_token_enc = encrypt_app_secret(token)
    user.filamentdb_token_name = who.get("display_name")
    await db.commit()
    return TokenStatus(
        saved=True, display_name=who.get("display_name"), scopes=who.get("scopes")
    )


@router.post("/token/test", response_model=TokenStatus)
async def test_token(db: DBSession, principal=RequirePermission("filamentdb:contribute")):
    user = await _own_user(db, principal)
    token = await _guard(svc.require_token(db, user.id))
    who = await _guard(fdb_request("GET", "/token/whoami", token=token))
    who = who if isinstance(who, dict) else {}
    if who.get("display_name") and who["display_name"] != user.filamentdb_token_name:
        user.filamentdb_token_name = who["display_name"]
        await db.commit()
    return TokenStatus(
        saved=True, display_name=who.get("display_name"), scopes=who.get("scopes")
    )


@router.delete("/token", response_model=TokenStatus)
async def delete_token(db: DBSession, principal=RequirePermission("filamentdb:contribute")):
    user = await _own_user(db, principal)
    user.filamentdb_token_enc = None
    user.filamentdb_token_name = None
    await db.commit()
    return TokenStatus(saved=False)


# ── Status für die Oberfläche ────────────────────────────────────────────


@router.get("/contributions/status")
async def contribution_status(db: DBSession, principal: PrincipalDep):
    """Plugin aktiv und Token des Users gespeichert (Knöpfe nur dann zeigen)."""
    plugin = await db.scalar(
        select(InstalledPlugin).where(InstalledPlugin.plugin_key == "filamentdb_import")
    )
    user = await svc.get_user(db, principal.user_id)
    saved = bool(user and user.filamentdb_token_enc)
    return {
        "plugin_active": bool(plugin and plugin.is_active),
        "token_saved": saved,
        "display_name": user.filamentdb_token_name if saved else None,
    }


# ── Einreichen ───────────────────────────────────────────────────────────


class ContributionRef(BaseModel):
    type: EntityType
    # Negativ nur bei printer_model: Modell eines Druckprofils (-Profil-ID).
    local_id: int = Field(..., ne=0)


class SubmitRequest(ContributionRef):
    action: Literal["submit", "link"] = "submit"
    match_id: int | None = Field(None, gt=0)
    shown_matches: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    # Felder, die beim Verknüpfen aus dem FilaMan-DB-Eintrag ins lokale Filament übernommen werden.
    adopt_fields: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _check_adopt_fields(self) -> "SubmitRequest":
        if not self.adopt_fields:
            return self
        from app.services.filamentdb_adopt import ADOPTABLE_FIELDS

        if self.action != "link" or self.type != "filament":
            raise ValueError("adopt_fields is only allowed when linking a filament")
        unknown = [k for k in self.adopt_fields if k not in ADOPTABLE_FIELDS]
        if unknown:
            raise ValueError(f"unknown adopt field: {unknown[0]}")
        return self


@router.post("/contributions/sendable")
async def sendable_contribution(
    data: ContributionRef, db: DBSession, principal=_CONTRIBUTE
):
    return {"sendable": await svc.is_sendable(db, data.type, data.local_id, principal.user_id)}


@router.post("/contributions/preview")
async def preview_contribution(
    data: ContributionRef, db: DBSession, principal=_CONTRIBUTE
):
    return await _guard(svc.preview(db, principal.user_id, data.type, data.local_id))


@router.post("/contributions/submit")
async def submit_contribution(
    data: SubmitRequest, db: DBSession, principal=_CONTRIBUTE
):
    if data.action == "link":
        # Verknüpfen schreibt am lokalen Objekt: dessen Update-Recht ist zusätzlich nötig.
        link_permission = (
            "filaments:update"
            if data.type == "printer_model" and data.local_id < 0
            else _LINK_PERMISSION[data.type]
        )
        await ensure_any_permission(db, principal, link_permission)
    row = await _guard(
        svc.submit(
            db,
            principal.user_id,
            data.type,
            data.local_id,
            action=data.action,
            match_id=data.match_id,
            shown_matches=data.shown_matches,
            adopt_fields=data.adopt_fields,
        )
    )
    if data.type == "print_profile":
        # Die Zähler hängen an der DB-Filament-ID; ein Einreichen ändert sie, also alles leeren.
        clear_profile_count_cache()
    return await svc.serialize(db, row)


class BulkCheckRequest(BaseModel):
    type: Literal["manufacturer", "filament"]
    auto_link_exact: bool = False
    ids: list[int] = Field(..., min_length=1, max_length=svc.BULK_BATCH_MAX)


class BulkCandidatesRequest(BaseModel):
    type: Literal["manufacturer", "filament"]


@router.post("/contributions/bulk-candidates")
async def bulk_candidates_contributions(
    data: BulkCandidatesRequest, db: DBSession, principal=_CONTRIBUTE
):
    """Ids der lokal unverknüpften Hersteller/Filamente (ohne Aufruf an die DB)."""
    return await _guard(svc.bulk_candidates(db, principal.user_id, data.type))


@router.post("/contributions/bulk-check")
async def bulk_check_contributions(
    data: BulkCheckRequest, db: DBSession, principal=_CONTRIBUTE
):
    """Alle unverknüpften Hersteller/Filamente gegen die DB abgleichen, ein Paket (max. 25 ids) je Aufruf."""
    if data.auto_link_exact:
        # Auto-Verknüpfen schreibt an lokalen Objekten: deren Update-Recht ist nötig.
        await ensure_any_permission(db, principal, _LINK_PERMISSION[data.type])
    return await _guard(
        svc.bulk_check(
            db,
            principal.user_id,
            data.type,
            auto_link_exact=data.auto_link_exact,
            ids=data.ids,
        )
    )


class UnlinkRequest(BaseModel):
    type: Literal["manufacturer", "filament"]
    local_id: int


@router.post("/contributions/unlink")
async def unlink_contribution(data: UnlinkRequest, db: DBSession, principal=_CONTRIBUTE):
    """Nimmt eine Verknüpfung zurück (entfernt nur ``custom_fields.filamentdb_id``)."""
    await ensure_any_permission(db, principal, _LINK_PERMISSION[data.type])
    await _guard(svc.unlink(db, data.type, data.local_id))
    return {"type": data.type, "local_id": data.local_id, "unlinked": True}


async def _sees_all(db: DBSession, principal) -> bool:
    """Wer ``admin:system`` hat, sieht die Beiträge aller User."""
    if principal.is_superadmin:
        return True
    if principal.user_id is None:
        return False
    return "admin:system" in await resolve_user_permissions(db, principal.user_id)


_LIST_LIMIT = 500


async def _list_for(db: DBSession, principal, stmt) -> dict[str, Any]:
    all_users = await _sees_all(db, principal)
    if not all_users:
        stmt = stmt.where(FilamentDBContribution.created_by == principal.user_id)
    total = await db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    rows = (await db.scalars(stmt.limit(_LIST_LIMIT))).all()
    names = await svc.user_labels(db, {r.created_by for r in rows})
    return {
        "items": [await svc.serialize(db, row, user_names=names) for row in rows],
        "all_users": all_users,
        "total": total,  # additiv: größer als len(items), wenn die Liste auf 500 begrenzt wurde
    }


@router.get("/contributions")
async def list_contributions(
    db: DBSession,
    principal: PrincipalDep,
    entity_type: EntityType | None = None,
    local_id: int | None = Query(None, gt=0),
):
    stmt = select(FilamentDBContribution).order_by(FilamentDBContribution.id.desc())
    if entity_type:
        stmt = stmt.where(FilamentDBContribution.entity_type == entity_type)
    if local_id:
        stmt = stmt.where(FilamentDBContribution.local_id == local_id)
    return await _list_for(db, principal, stmt)


@router.post("/contributions/{contribution_id}/withdraw")
async def withdraw_contribution(contribution_id: int, db: DBSession, principal=_CONTRIBUTE):
    """Eigene, noch nicht entschiedene Einreichung zurückziehen."""
    return await _guard(svc.withdraw(db, principal.user_id, contribution_id))


@router.post("/contributions/refresh")
async def refresh_contributions(db: DBSession, principal=_CONTRIBUTE):
    await _guard(svc.refresh(db, principal.user_id))
    stmt = select(FilamentDBContribution).order_by(FilamentDBContribution.id.desc())
    return await _list_for(db, principal, stmt)


# ── Druckplatten vorschlagen ─────────────────────────────────────────────


class BuildPlateSuggestBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)


@router.post("/build-plates/suggest")
async def suggest_build_plate(
    data: BuildPlateSuggestBody,
    db: DBSession,
    principal=_CONTRIBUTE,
):
    """Druckplatte als Vorschlag an die FilaMan-DB; bei starkem Treffer nur Hinweis."""
    name = data.name.strip()
    if not name:
        raise HTTPException(
            status_code=422,
            detail={"code": "name_required", "message": "Name must not be empty"},
        )
    token = await _guard(svc.require_token(db, principal.user_id))
    payload = {"name": name}
    check = await _guard(
        fdb_request(
            "POST", "/contribute/check", token=token, json={"type": "build_plate", "data": payload}
        )
    )
    matches = check.get("matches", []) if isinstance(check, dict) else []
    best = None
    for m in matches:
        if not isinstance(m, dict):
            continue
        score = m.get("score")
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            continue
        if score >= _DUPLICATE_SCORE and (best is None or score > best["score"]):
            best = m
    if best is not None:
        label = best.get("label") or best.get("name")
        return {
            "status": "duplicate",
            "match": {
                "id": best.get("id") if isinstance(best.get("id"), int) else None,
                "name": label if isinstance(label, str) else None,
                "score": best["score"],
            },
        }
    await _guard(
        fdb_request(
            "POST",
            "/contribute",
            token=token,
            json={
                "type": "build_plate",
                "data": payload,
                "client_ref": f"filaman-build-plate-{name.lower()}"[:100],
                "shown_matches": [],
            },
        )
    )
    from app.api.v1.filamentdb_proxy import clear_build_plates_cache

    clear_build_plates_cache()
    return {"status": "submitted"}


# ── Community-Druckprofile ───────────────────────────────────────────────


_PROFILE_COUNT_TTL = 15 * 60.0
_profile_count_cache: dict[int, tuple[float, int]] = {}


def clear_profile_count_cache(filament_id: int | None = None) -> None:
    if filament_id is None:
        _profile_count_cache.clear()
    else:
        _profile_count_cache.pop(filament_id, None)


@router.get("/print-profiles/count")
async def count_print_profiles(
    principal: PrincipalDep,
    filament_id: int = Query(..., gt=0),
):
    """Anzahl Community-Profile zu einem DB-Filament (15 Minuten im Speicher gehalten)."""
    now = time.monotonic()
    cached = _profile_count_cache.get(filament_id)
    if cached is not None and now - cached[0] < _PROFILE_COUNT_TTL:
        return {"count": cached[1]}
    try:
        data = await fdb_request(
            "GET", "/print-profiles", params={"filament_id": filament_id, "page": 1, "page_size": 1}
        )
        total = data.get("total") if isinstance(data, dict) else None
        count = int(total) if isinstance(total, (int, float)) else None
    except (FilamentDBError, ValueError, TypeError):
        count = None
    if count is None:
        return {"count": None}
    _profile_count_cache[filament_id] = (now, count)
    return {"count": count}


@router.get("/print-profiles")
async def search_print_profiles(
    db: DBSession,
    principal: PrincipalDep,
    filament_id: int = Query(..., gt=0),
    printer_model_id: int | None = Query(None, gt=0),
    nozzle_diameter_mm: float | None = Query(None, gt=0),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    local_filament_id: int | None = Query(None, gt=0),
):
    """Öffentlich in der DB; mit gespeichertem Token kommt zusätzlich ``is_own``.

    Mit ``local_filament_id`` enthält jedes Item ``imported_printer_ids``: die Drucker
    (None = ohne Drucker) der lokalen Profile dieses Filaments, die aus dem Eintrag
    übernommen wurden."""
    params: dict[str, Any] = {"filament_id": filament_id, "page": page, "page_size": page_size}
    if printer_model_id:
        params["printer_model_id"] = printer_model_id
    if nozzle_diameter_mm:
        params["nozzle_diameter_mm"] = nozzle_diameter_mm
    token = None
    try:
        token = await svc.get_token(db, principal.user_id)
    except FilamentDBError:
        token = None
    try:
        result = await fdb_request("GET", "/print-profiles", token=token, params=params)
    except FilamentDBError as exc:
        if token and (exc.status_code == 401 or exc.code in ("invalid_token", "filamentdb_token_invalid")):
            # Öffentliche Suche: ein ungültiger Token darf sie nicht blockieren. Ohne Token (dann ohne ``is_own``).
            try:
                result = await fdb_request("GET", "/print-profiles", token=None, params=params)
            except FilamentDBError as retry_exc:
                raise retry_exc.to_http() from retry_exc
        else:
            raise exc.to_http() from exc
    if local_filament_id and isinstance(result, dict) and isinstance(result.get("items"), list):
        items = [i for i in result["items"] if isinstance(i, dict)]
        ids = [i["id"] for i in items if isinstance(i.get("id"), int)]
        imported = await svc.imported_printer_ids(db, local_filament_id, ids)
        for item in items:
            item["imported_printer_ids"] = imported.get(item.get("id"), [])
    return result


class RatingBody(BaseModel):
    stars: int = Field(..., ge=1, le=5)


class ReportBody(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)


@router.put("/print-profiles/{profile_id}/rating")
async def rate_print_profile(
    profile_id: int,
    data: RatingBody,
    db: DBSession,
    principal=_CONTRIBUTE,
):
    token = await _guard(svc.require_token(db, principal.user_id))
    return await _guard(
        fdb_request(
            "PUT", f"/print-profiles/{profile_id}/rating", token=token, json={"stars": data.stars}
        )
    )


@router.post("/print-profiles/{profile_id}/report", status_code=201)
async def report_print_profile(
    profile_id: int,
    data: ReportBody,
    db: DBSession,
    principal=_CONTRIBUTE,
):
    token = await _guard(svc.require_token(db, principal.user_id))
    await _guard(
        fdb_request(
            "POST",
            f"/print-profiles/{profile_id}/report",
            token=token,
            json={"reason": data.reason.strip()},
        )
    )
    return {"reported": True}


# ── Preise aus der FilaMan-DB ────────────────────────────────────────────


class OfferBody(BaseModel):
    url: str = Field(..., min_length=1, max_length=1000, pattern=r"^https?://\S+$")
    price: float = Field(..., gt=0, le=100000)
    currency: str = Field(..., min_length=3, max_length=3, pattern=r"^[A-Za-z]{3}$")


class OfferReportBody(BaseModel):
    reason: Literal["dead_link", "wrong_price", "unavailable"]
    comment: str | None = Field(None, max_length=500)


@router.get("/filaments/{fdb_filament_id}/offers")
async def list_filament_offers(fdb_filament_id: int, db: DBSession, principal: PrincipalDep):
    """Öffentlich in der DB, daher ohne Token: ein ungültiger Token soll das Lesen nicht blockieren."""
    return await _guard(fdb_request("GET", f"/filaments/{fdb_filament_id}/offers", token=None))


@router.post("/filaments/{fdb_filament_id}/offers", status_code=201)
async def create_filament_offer(
    fdb_filament_id: int, data: OfferBody, db: DBSession, principal=_CONTRIBUTE
):
    token = await _guard(svc.require_token(db, principal.user_id))
    return await _guard(
        fdb_request(
            "POST",
            f"/filaments/{fdb_filament_id}/offers",
            token=token,
            json={"url": data.url, "price": data.price, "currency": data.currency.upper()},
        )
    )


@router.post("/offers/{offer_id}/report", status_code=201)
async def report_filament_offer(
    offer_id: int, data: OfferReportBody, db: DBSession, principal=_CONTRIBUTE
):
    token = await _guard(svc.require_token(db, principal.user_id))
    body: dict[str, Any] = {"reason": data.reason}
    if data.comment and data.comment.strip():
        body["comment"] = data.comment.strip()
    return await _guard(fdb_request("POST", f"/offers/{offer_id}/report", token=token, json=body))


class ImportProfileBody(BaseModel):
    filament_id: int = Field(..., gt=0)
    printer_id: int | None = Field(None, gt=0)
    duplicate: bool = False


@router.post("/print-profiles/{profile_id}/import", status_code=201)
async def import_print_profile(
    profile_id: int,
    data: ImportProfileBody,
    db: DBSession,
    principal=RequirePermission("filaments:update"),
):
    """Community-Profil als lokales Profil für den gewählten Drucker anlegen."""
    profile: FilamentPrinterProfile = await _guard(
        svc.import_community_profile(
            db,
            principal.user_id,
            profile_id,
            data.filament_id,
            data.printer_id,
            duplicate=data.duplicate,
        )
    )
    clear_profile_count_cache()
    return {"id": profile.id, "filament_id": profile.filament_id, "printer_id": profile.printer_id}
