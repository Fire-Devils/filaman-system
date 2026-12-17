from typing import Annotated, Literal, Self
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    model_validator,
)
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import DBSession, PrincipalDep
from app.core.csrf import maybe_attach_csrf_cookie
from app.core.security import Principal, hash_password_async, verify_password_async
from app.models import Role, User

router = APIRouter(prefix="/me", tags=["me"])


class MeResponse(BaseModel):
    id: int
    email: str
    display_name: str | None
    language: str
    is_superadmin: bool
    roles: list[str] = []
    permissions: list[str] = []

    class Config:
        from_attributes = True


class MeUpdate(BaseModel):
    display_name: str | None = None
    language: str | None = None


WidgetId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


DashboardLayout = Literal["grid", "masonry"]


class WidgetSize(BaseModel):
    """Per-card size: width in columns (or the full row), height as a step."""

    model_config = ConfigDict(extra="forbid")

    w: Literal[1, 2, 3, "full"] = 1
    h: Literal["auto", "s", "m", "l"] = "auto"


WidgetSizes = Annotated[dict[WidgetId, WidgetSize], Field(max_length=50)]


class PreferencesResponse(BaseModel):
    dashboard_hidden_widgets: list[str] = []
    dashboard_widget_order: list[str] = []
    dashboard_layout: DashboardLayout = "grid"
    dashboard_widget_sizes: dict[str, WidgetSize] = {}


class PreferencesUpdate(BaseModel):
    dashboard_hidden_widgets: Annotated[list[WidgetId], Field(max_length=50)] | None = None
    dashboard_widget_order: Annotated[list[WidgetId], Field(max_length=50)] | None = None
    dashboard_layout: DashboardLayout | None = None
    dashboard_widget_sizes: WidgetSizes | None = None


class SidebarItemPreference(BaseModel):
    id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_/-]{1,128}$")]
    shown: bool = True
    pinned: bool | None = None


class SidebarPreferences(BaseModel):
    navigation: Annotated[list[SidebarItemPreference], Field(max_length=128)] = Field(default_factory=list)
    plugins: Annotated[list[SidebarItemPreference], Field(max_length=512)] = Field(default_factory=list)
    compact: bool | None = False
    hover: bool = True
    remember: bool = False
    showColorMode: bool = True


class SidebarPreferencesResponse(BaseModel):
    sidebar: SidebarPreferences | None = None
    theme: Literal["brand", "light", "dark"] | None = None
    expanded: bool | None = None


class SidebarPreferencesUpdate(SidebarPreferencesResponse):
    expected_sidebar: SidebarPreferences | None = None
    import_legacy: bool = False


LayoutId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_/-]{1,135}$")]
GroupLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
SIDEBAR_LAYOUT_LIMIT = 768


class SidebarLayoutMember(BaseModel):
    id: LayoutId
    shown: bool = True
    pinned: bool = False


class SidebarLayoutLink(BaseModel):
    kind: Literal["link"]
    id: LayoutId
    shown: bool = True


class SidebarLayoutDivider(BaseModel):
    kind: Literal["divider"]
    id: Annotated[str, StringConstraints(pattern=r"^divider/[A-Za-z0-9_-]{1,120}$")]


class SidebarLayoutGroup(BaseModel):
    kind: Literal["group"]
    id: Annotated[str, StringConstraints(pattern=r"^(?:plugin-nav|admin-nav|group/[A-Za-z0-9_-]{1,122})$")]
    label: GroupLabel | None = None
    shown: bool = True
    show_header: bool = True
    caret: bool = False
    hover: bool = False
    remember: bool = False
    links: Annotated[list[SidebarLayoutDivider | SidebarLayoutMember], Field(max_length=SIDEBAR_LAYOUT_LIMIT)] = Field(default_factory=list)


SidebarLayoutRow = Annotated[SidebarLayoutLink | SidebarLayoutDivider | SidebarLayoutGroup, Field(discriminator="kind")]


class SidebarLayout(BaseModel):
    rows: Annotated[list[SidebarLayoutRow], Field(max_length=SIDEBAR_LAYOUT_LIMIT)]
    compact: bool | None = None

    @model_validator(mode="after")
    def validate_rows(self) -> Self:
        ids = [row.id for row in self.rows]
        for row in self.rows:
            if isinstance(row, SidebarLayoutGroup):
                if row.id.startswith("group/") and row.label is None:
                    raise ValueError("Custom sidebar groups require a label")
                ids.extend(link.id for link in row.links)
                links = row.links
            elif isinstance(row, SidebarLayoutLink):
                links = [row]
            else:
                continue
            for link in links:
                if isinstance(link, SidebarLayoutDivider):
                    continue
                if link.id in {"plugin-nav", "admin-nav"} or link.id.startswith(("group/", "divider/")):
                    raise ValueError("Sidebar groups and dividers cannot be placed as links")
        if len(ids) > SIDEBAR_LAYOUT_LIMIT or len(set(ids)) != len(ids):
            raise ValueError("Sidebar layout exceeds the row limit or contains duplicate entries")
        return self


class SidebarPresetInput(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60, pattern=r"^[^\x00-\x1f\x7f]+$")]
    layout: SidebarLayout


class SidebarPresetWrite(SidebarPresetInput):
    # Null explicitly creates a copy. An update must match the copy that was loaded.
    expected_version: str | None


class SidebarPreset(SidebarPresetInput):
    version: str


class SidebarLayoutResponse(SidebarPreferencesResponse):
    layout: SidebarLayout | None = None
    group_expanded: dict[LayoutId, bool] = Field(default_factory=dict)


class SidebarLayoutUpdate(SidebarPreferencesUpdate):
    layout: SidebarLayout | None = None
    expected_layout: SidebarLayout | None = None
    group_expanded: Annotated[dict[LayoutId, bool | None], Field(max_length=SIDEBAR_LAYOUT_LIMIT)] = Field(default_factory=dict)
    expected_group_expanded: Annotated[dict[LayoutId, bool | None], Field(max_length=SIDEBAR_LAYOUT_LIMIT)] = Field(default_factory=dict)


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


@router.get("", response_model=MeResponse)
async def get_me(
    request: Request,
    principal: PrincipalDep,
    db: DBSession,
):
    result = await db.execute(
        select(User)
        .where(User.id == principal.user_id)
        .options(selectinload(User.roles).selectinload(Role.permissions))
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "User not found"},
        )

    roles = [r.key for r in user.roles]
    permissions = list(set(
        p.key for r in user.roles for p in r.permissions
    ))

    payload = MeResponse(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        language=user.language,
        is_superadmin=user.is_superadmin,
        roles=roles,
        permissions=permissions,
    )
    response = JSONResponse(content=jsonable_encoder(payload))
    prefs = user.ui_preferences
    sidebar = prefs.get("sidebar_settings") if isinstance(prefs, dict) else None
    if isinstance(sidebar, dict) and (theme := sidebar.get("theme")) in ("brand", "light", "dark"):
        response.headers["X-Filaman-Theme"] = theme
    maybe_attach_csrf_cookie(request, response)
    return response


@router.patch("", response_model=MeResponse)
async def update_me(
    data: MeUpdate,
    principal: PrincipalDep,
    db: DBSession,
):
    result = await db.execute(
        select(User)
        .where(User.id == principal.user_id)
        .options(selectinload(User.roles).selectinload(Role.permissions))
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "User not found"},
        )

    if data.display_name is not None:
        user.display_name = data.display_name
    if data.language is not None:
        user.language = data.language

    await db.commit()
    await db.refresh(user, attribute_names=["language", "display_name"])

    roles = [r.key for r in user.roles]
    permissions = list(set(
        p.key for r in user.roles for p in r.permissions
    ))

    return MeResponse(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        language=user.language,
        is_superadmin=user.is_superadmin,
        roles=roles,
        permissions=permissions,
    )


_WIDGET_SIZES_ADAPTER = TypeAdapter(WidgetSizes)


def _stored_widget_sizes(raw: object) -> dict[str, WidgetSize]:
    """Saved sizes that no longer validate are dropped instead of failing the whole response."""
    try:
        return _WIDGET_SIZES_ADAPTER.validate_python(raw or {})
    except ValidationError:
        return {}


def _preferences_payload(user: User) -> PreferencesResponse:
    prefs = user.ui_preferences or {}
    layout = prefs.get("dashboard_layout")
    return PreferencesResponse(
        dashboard_hidden_widgets=list(prefs.get("dashboard_hidden_widgets") or []),
        dashboard_widget_order=list(prefs.get("dashboard_widget_order") or []),
        dashboard_layout=layout if layout in ("grid", "masonry") else "grid",
        dashboard_widget_sizes=_stored_widget_sizes(prefs.get("dashboard_widget_sizes")),
    )


async def _preferences_user(db: AsyncSession, user_id: int, *, lock: bool = False) -> User:
    query = select(User).where(User.id == user_id).execution_options(populate_existing=True)
    if lock:
        if db.get_bind().dialect.name == "sqlite":
            # Acquire SQLite's write lock before reading the shared preferences JSON.
            await db.execute(update(User).where(User.id == user_id).values(updated_at=User.updated_at))
        else:
            query = query.with_for_update()
    user = await db.scalar(query)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "User not found"},
        )
    return user


@router.get("/preferences", response_model=PreferencesResponse)
async def get_preferences(principal: PrincipalDep, db: DBSession):
    user = await _preferences_user(db, principal.user_id)
    return _preferences_payload(user)


@router.patch("/preferences", response_model=PreferencesResponse)
async def update_preferences(
    data: PreferencesUpdate,
    principal: PrincipalDep,
    db: DBSession,
):
    user = await _preferences_user(db, principal.user_id, lock=True)

    # Reassign a new dict so SQLAlchemy detects the JSON change.
    prefs = dict(user.ui_preferences or {})
    if data.dashboard_hidden_widgets is not None:
        prefs["dashboard_hidden_widgets"] = sorted(set(data.dashboard_hidden_widgets))
    if data.dashboard_widget_order is not None:
        # Order matters, so de-duplicate while keeping the first occurrence.
        prefs["dashboard_widget_order"] = list(dict.fromkeys(data.dashboard_widget_order))
    if data.dashboard_layout is not None:
        prefs["dashboard_layout"] = data.dashboard_layout
    if data.dashboard_widget_sizes is not None:
        prefs["dashboard_widget_sizes"] = {
            widget: size.model_dump() for widget, size in data.dashboard_widget_sizes.items()
        }
    user.ui_preferences = prefs

    await db.commit()
    return _preferences_payload(user)


def _sidebar_preferences_payload(prefs: object) -> SidebarPreferencesResponse:
    saved = prefs.get("sidebar_settings") if isinstance(prefs, dict) else None
    current = SidebarPreferencesResponse()
    if isinstance(saved, dict):
        # Restored JSON may contain invalid fields; retain the valid preferences.
        for field in SidebarPreferencesResponse.model_fields:
            try:
                parsed = SidebarPreferencesResponse.model_validate({field: saved.get(field)})
            except ValidationError:
                continue
            setattr(current, field, getattr(parsed, field))
    if not current.sidebar or not current.sidebar.remember:
        current.expanded = None
    return current


def _saved_group_expansion(layout: SidebarLayout | None, expanded: object) -> dict[str, bool]:
    if not layout or not isinstance(expanded, dict):
        return {}
    return {
        row.id: expanded[row.id] for row in layout.rows
        if isinstance(row, SidebarLayoutGroup) and row.caret and row.remember
        and isinstance(expanded.get(row.id), bool)
    }


def _sidebar_layout_payload(prefs: dict, current: SidebarPreferencesResponse) -> SidebarLayoutResponse:
    saved = prefs.get("sidebar_settings")
    result = SidebarLayoutResponse(**current.model_dump())
    if not isinstance(saved, dict):
        return result
    try:
        result.layout = SidebarLayout.model_validate(saved["layout"]) if saved.get("layout") is not None else None
    except ValidationError:
        return result
    result.group_expanded = _saved_group_expansion(result.layout, saved.get("group_expanded"))
    return result


def _sidebar_conflict() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": "sidebar_changed", "message": "Sidebar settings have changed"},
    )


def _apply_legacy_sidebar(
    layout: SidebarLayout, sidebar: SidebarPreferences, baseline: SidebarPreferences | None,
) -> None:
    """An older editor sends its entire form. Only project edits it actually made."""
    def indexed(items: list[SidebarItemPreference], prefix: str = "") -> dict[str, SidebarItemPreference]:
        result: dict[str, SidebarItemPreference] = {}
        for item in items:
            result.setdefault(prefix + item.id, item)
        return result

    navigation = indexed(sidebar.navigation)
    plugins = indexed(sidebar.plugins, "plugin/")
    old_navigation = indexed(baseline.navigation) if baseline else {}
    old_plugins = indexed(baseline.plugins, "plugin/") if baseline else {}
    navigation_order = {} if list(navigation) == list(old_navigation) else {key: i for i, key in enumerate(navigation)}
    plugin_order = {} if list(plugins) == list(old_plugins) else {key: i for i, key in enumerate(plugins)}
    fields = sidebar.model_fields_set
    if baseline:
        fields = {field for field in fields if getattr(sidebar, field) != getattr(baseline, field)}
    if "compact" in fields:
        layout.compact = sidebar.compact

    def update_link(link: SidebarLayoutLink | SidebarLayoutMember) -> None:
        preference = plugins.get(link.id) or navigation.get(link.id)
        if preference is not None:
            old = old_plugins.get(link.id) or old_navigation.get(link.id)
            if old is None or old.shown != preference.shown:
                link.shown = preference.shown
            if isinstance(link, SidebarLayoutMember) and link.id in plugins and (old is None or old.pinned != preference.pinned):
                link.pinned = preference.pinned is not False
        elif link.id == "sidebar-color-mode" and "showColorMode" in fields:
            link.shown = sidebar.showColorMode

    def update_order(rows: list, positions: dict[str, int]) -> None:
        slots = [index for index, row in enumerate(rows)
                 if not isinstance(row, (SidebarLayoutGroup, SidebarLayoutDivider)) and row.id in positions]
        ordered = sorted((rows[index] for index in slots), key=lambda row: positions[row.id])
        for index, row in zip(slots, ordered, strict=True):
            rows[index] = row

    for row in layout.rows:
        if isinstance(row, SidebarLayoutLink):
            update_link(row)
        elif isinstance(row, SidebarLayoutGroup):
            header_id = {"plugin-nav": "sidebar-plugins-header", "admin-nav": "sidebar-admin-header"}.get(row.id)
            if header_id in navigation and navigation[header_id] != old_navigation.get(header_id):
                row.show_header = navigation[header_id].shown
            if row.id == "plugin-nav":
                if "hover" in fields:
                    row.hover = sidebar.hover
                if "remember" in fields:
                    row.remember = sidebar.remember
            for member in row.links:
                if isinstance(member, SidebarLayoutMember):
                    update_link(member)
            update_order(row.links, navigation_order)
            update_order(row.links, plugin_order)
    update_order(layout.rows, navigation_order)


def _sidebar_presets(user: User) -> list[SidebarPreset]:
    return [SidebarPreset.model_validate(item) for item in (user.ui_preferences or {}).get("sidebar_presets", [])]


async def _store_sidebar_presets(db: AsyncSession, user: User, presets: list[SidebarPreset]) -> None:
    user.ui_preferences = {**(user.ui_preferences or {}), "sidebar_presets": [p.model_dump() for p in presets]}
    await db.commit()


@router.get("/preferences/sidebar-presets")
async def get_sidebar_presets(principal: PrincipalDep, db: DBSession, account_id: int) -> list[SidebarPreset]:
    _check_sidebar_account(principal.user_id, account_id)
    return _sidebar_presets(await _preferences_user(db, principal.user_id))


@router.put("/preferences/sidebar-presets")
async def save_sidebar_preset(
    data: SidebarPresetWrite, principal: PrincipalDep, db: DBSession, account_id: int,
) -> SidebarPreset:
    _check_sidebar_account(principal.user_id, account_id)
    user = await _preferences_user(db, principal.user_id, lock=True)
    presets = _sidebar_presets(user)
    existing = next((p for p in presets if p.name.casefold() == data.name.casefold()), None)
    if (existing.version if existing else None) != data.expected_version:
        raise _sidebar_conflict()
    saved = SidebarPreset(name=data.name, layout=data.layout, version=uuid4().hex)
    if existing:
        presets[presets.index(existing)] = saved
    else:
        if len(presets) >= 100:
            raise HTTPException(status_code=422, detail={"code": "sidebar_preset_limit"})
        presets.append(saved)
    await _store_sidebar_presets(db, user, presets)
    return saved


@router.delete("/preferences/sidebar-presets/{version}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_sidebar_preset(version: str, principal: PrincipalDep, db: DBSession, account_id: int) -> None:
    _check_sidebar_account(principal.user_id, account_id)
    user = await _preferences_user(db, principal.user_id, lock=True)
    presets = _sidebar_presets(user)
    remaining = [preset for preset in presets if preset.version != version]
    if len(remaining) == len(presets):
        raise _sidebar_conflict()
    await _store_sidebar_presets(db, user, remaining)


@router.get("/preferences/sidebar", response_model=SidebarPreferencesResponse)
async def get_sidebar_preferences(principal: PrincipalDep, db: DBSession, account_id: int | None = None):
    _check_sidebar_account(principal.user_id, account_id)
    user = await _preferences_user(db, principal.user_id)
    return _sidebar_preferences_payload(user.ui_preferences)


@router.patch("/preferences/sidebar", response_model=SidebarPreferencesResponse)
async def update_sidebar_preferences(
    data: SidebarPreferencesUpdate, principal: PrincipalDep, db: DBSession, account_id: int | None = None
):
    return await _update_sidebar(data, principal, db, account_id)


@router.get("/preferences/sidebar-layout", response_model=SidebarLayoutResponse)
async def get_sidebar_layout(principal: PrincipalDep, db: DBSession, account_id: int | None = None):
    _check_sidebar_account(principal.user_id, account_id)
    user = await _preferences_user(db, principal.user_id)
    prefs = user.ui_preferences or {}
    return _sidebar_layout_payload(prefs if isinstance(prefs, dict) else {}, _sidebar_preferences_payload(prefs))


@router.patch("/preferences/sidebar-layout", response_model=SidebarLayoutResponse)
async def update_sidebar_layout(
    data: SidebarLayoutUpdate, principal: PrincipalDep, db: DBSession, account_id: int | None = None
):
    return await _update_sidebar(data, principal, db, account_id)


async def _update_sidebar(
    data: SidebarPreferencesUpdate, principal: Principal, db: AsyncSession, account_id: int | None
) -> SidebarPreferencesResponse:
    _check_sidebar_account(principal.user_id, account_id)
    user = await _preferences_user(db, principal.user_id, lock=True)
    prefs = dict(user.ui_preferences) if isinstance(user.ui_preferences, dict) else {}
    current = _sidebar_preferences_payload(prefs)
    if "expected_sidebar" in data.model_fields_set and data.expected_sidebar != current.sidebar:
        raise _sidebar_conflict()
    importing_sidebar = data.import_legacy and current.sidebar is None
    legacy_write = not data.import_legacy or importing_sidebar
    layout_state = _sidebar_layout_payload(prefs, current)
    if isinstance(data, SidebarLayoutUpdate):
        if "expected_layout" in data.model_fields_set and data.expected_layout != layout_state.layout:
            raise _sidebar_conflict()
        if any(layout_state.group_expanded.get(key) != value for key, value in data.expected_group_expanded.items()):
            raise _sidebar_conflict()
    if data.sidebar is not None and legacy_write:
        current.sidebar = data.sidebar
    if data.theme is not None and (not data.import_legacy or current.theme is None):
        current.theme = data.theme
    if current.sidebar and current.sidebar.remember:
        if data.expanded is not None and legacy_write:
            current.expanded = data.expanded
    else:
        current.expanded = None
    saved = prefs.get("sidebar_settings")
    sidebar_settings = {**(saved if isinstance(saved, dict) else {}), **current.model_dump()}
    if isinstance(data, SidebarLayoutUpdate):
        layout = data.layout if "layout" in data.model_fields_set else layout_state.layout
        expanded = {**layout_state.group_expanded, **data.group_expanded}
        if layout and layout_state.layout is None and current.expanded is not None:
            expanded.setdefault("plugin-nav", current.expanded)
        sidebar_settings["layout"] = layout.model_dump() if layout else None
        sidebar_settings["group_expanded"] = _saved_group_expansion(layout, expanded)
        current = SidebarLayoutResponse(**current.model_dump(), layout=layout, group_expanded=sidebar_settings["group_expanded"])
    elif not data.import_legacy and layout_state.layout is not None and (data.sidebar is not None or data.expanded is not None):
        if data.sidebar is not None:
            baseline = data.expected_sidebar
            if baseline is None and "expected_sidebar" in data.model_fields_set:
                # The old editor sends every default row on first save. Its original order is unknown.
                baseline = SidebarPreferences(
                    navigation=[SidebarItemPreference(id=item.id) for item in data.sidebar.navigation],
                    plugins=[SidebarItemPreference(id=item.id, pinned=True) for item in data.sidebar.plugins],
                    compact=None,
                )
            _apply_legacy_sidebar(layout_state.layout, data.sidebar, baseline)
        if data.expanded is not None and current.expanded is not None:
            layout_state.group_expanded["plugin-nav"] = current.expanded
        sidebar_settings["layout"] = layout_state.layout.model_dump()
        sidebar_settings["group_expanded"] = _saved_group_expansion(layout_state.layout, layout_state.group_expanded)
    prefs["sidebar_settings"] = sidebar_settings
    user.ui_preferences = prefs
    await db.commit()
    return current


def _check_sidebar_account(user_id: int, account_id: int | None) -> None:
    if account_id is not None and account_id != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Signed-in account changed")


@router.post("/change-password")
async def change_password(
    data: ChangePasswordRequest,
    principal: PrincipalDep,
    db: DBSession,
):
    result = await db.execute(select(User).where(User.id == principal.user_id))
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "User not found"},
        )

    if not user.password_hash:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "no_password", "message": "User has no password set (OAuth only)"},
        )

    if not await verify_password_async(data.current_password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "invalid_password", "message": "Current password is incorrect"},
        )

    user.password_hash = await hash_password_async(data.new_password)
    await db.commit()

    return {"message": "Password changed successfully"}
