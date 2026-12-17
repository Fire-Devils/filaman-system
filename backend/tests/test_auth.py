from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from app.api.auth import LOCKOUT_DURATION_MINUTES, MAX_LOGIN_ATTEMPTS
from app.core.security import hash_password, hash_token, generate_token_secret
from app.models import User, UserSession


class TestAuthLogin:
    @pytest.mark.asyncio
    async def test_login_success(self, client: AsyncClient, admin_user):
        response = await client.post(
            "/auth/login",
            json={
                "email": "test-admin@example.com",
                "password": "testpassword",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["email"] == "test-admin@example.com"
        assert "session_id" in response.cookies
        assert "csrf_token" in response.cookies

    @pytest.mark.asyncio
    async def test_login_invalid_password(self, client: AsyncClient, admin_user):
        response = await client.post(
            "/auth/login",
            json={
                "email": "test-admin@example.com",
                "password": "wrongpassword",
            },
        )

        assert response.status_code == 401
        assert response.json()["detail"]["code"] == "invalid_credentials"

    @pytest.mark.asyncio
    async def test_login_invalid_email(self, client: AsyncClient):
        response = await client.post(
            "/auth/login",
            json={
                "email": "nonexistent@example.com",
                "password": "testpassword",
            },
        )

        assert response.status_code == 401
        assert response.json()["detail"]["code"] == "invalid_credentials"

    @pytest.mark.asyncio
    async def test_login_disabled_user(self, client: AsyncClient, db_session):
        user = User(
            email="disabled@example.com",
            password_hash=hash_password("testpassword"),
            is_active=False,
        )
        db_session.add(user)
        await db_session.commit()

        response = await client.post(
            "/auth/login",
            json={
                "email": "disabled@example.com",
                "password": "testpassword",
            },
        )

        assert response.status_code == 401
        assert response.json()["detail"]["code"] == "account_disabled"


class TestBruteForceProtection:
    """Tests for brute-force protection on login endpoint."""

    @pytest.mark.asyncio
    async def test_failed_login_increments_counter(
        self, client: AsyncClient, db_session
    ):
        """Failed login attempts should increment the failed_login_count."""
        user = User(
            email="bruteforce-test@example.com",
            password_hash=hash_password("correctpassword"),
            is_active=True,
        )
        db_session.add(user)
        await db_session.commit()
        await db_session.refresh(user)

        # Attempt login with wrong password
        response = await client.post(
            "/auth/login",
            json={
                "email": "bruteforce-test@example.com",
                "password": "wrongpassword",
            },
        )

        assert response.status_code == 401

        # Refresh user and check counter
        await db_session.refresh(user)
        assert user.failed_login_count == 1

    @pytest.mark.asyncio
    async def test_account_locks_after_max_attempts(
        self, client: AsyncClient, db_session
    ):
        """Account should be locked after MAX_LOGIN_ATTEMPTS failed attempts."""
        user = User(
            email="lockout-test@example.com",
            password_hash=hash_password("correctpassword"),
            is_active=True,
        )
        db_session.add(user)
        await db_session.commit()

        # Make MAX_LOGIN_ATTEMPTS failed attempts
        for i in range(MAX_LOGIN_ATTEMPTS):
            response = await client.post(
                "/auth/login",
                json={
                    "email": "lockout-test@example.com",
                    "password": "wrongpassword",
                },
            )

            if i < MAX_LOGIN_ATTEMPTS - 1:
                assert response.status_code == 401
            else:
                # Last attempt should trigger lockout
                assert response.status_code == 429
                detail = response.json()["detail"]
                assert detail["code"] == "account_locked"
                assert "retry_after" in detail

        # Verify account is locked
        await db_session.refresh(user)
        assert user.locked_until is not None
        assert user.locked_until > datetime.now(timezone.utc)

    @pytest.mark.asyncio
    async def test_locked_account_rejects_login(self, client: AsyncClient, db_session):
        """Locked account should reject login even with correct password."""
        user = User(
            email="locked-user@example.com",
            password_hash=hash_password("correctpassword"),
            is_active=True,
            locked_until=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        db_session.add(user)
        await db_session.commit()

        response = await client.post(
            "/auth/login",
            json={
                "email": "locked-user@example.com",
                "password": "correctpassword",
            },
        )

        assert response.status_code == 429
        detail = response.json()["detail"]
        assert detail["code"] == "account_locked"
        assert "retry_after" in detail

    @pytest.mark.asyncio
    async def test_lock_expires_allows_login(self, client: AsyncClient, db_session):
        """Expired lock should allow login with correct password."""
        user = User(
            email="expired-lock@example.com",
            password_hash=hash_password("correctpassword"),
            is_active=True,
            locked_until=datetime.now(timezone.utc) - timedelta(minutes=1),  # Expired
            failed_login_count=3,
        )
        db_session.add(user)
        await db_session.commit()

        response = await client.post(
            "/auth/login",
            json={
                "email": "expired-lock@example.com",
                "password": "correctpassword",
            },
        )

        assert response.status_code == 200

        # Verify counters are reset
        await db_session.refresh(user)
        assert user.failed_login_count == 0
        assert user.locked_until is None

    @pytest.mark.asyncio
    async def test_successful_login_resets_failed_count(
        self, client: AsyncClient, db_session
    ):
        """Successful login should reset failed_login_count."""
        user = User(
            email="reset-test@example.com",
            password_hash=hash_password("correctpassword"),
            is_active=True,
            failed_login_count=3,
        )
        db_session.add(user)
        await db_session.commit()

        response = await client.post(
            "/auth/login",
            json={
                "email": "reset-test@example.com",
                "password": "correctpassword",
            },
        )

        assert response.status_code == 200

        await db_session.refresh(user)
        assert user.failed_login_count == 0


class TestAuthMe:
    @pytest.mark.asyncio
    async def test_me_authenticated(self, auth_client):
        client, _ = auth_client

        response = await client.get("/auth/me")

        assert response.status_code == 200
        data = response.json()
        assert data["email"] == "test-admin@example.com"
        assert data["is_superadmin"] is True
        assert "permissions" in data

    @pytest.mark.asyncio
    async def test_me_unauthenticated(self, client: AsyncClient):
        response = await client.get("/auth/me")

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_me_ignores_non_object_ui_preferences(self, auth_client, admin_user, db_session):
        client, _ = auth_client
        admin_user.ui_preferences = ["invalid restored preferences"]
        await db_session.commit()

        response = await client.get("/api/v1/me")

        assert response.status_code == 200
        assert response.json()["id"] == admin_user.id
        assert "X-Filaman-Theme" not in response.headers


class TestMePreferences:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored", [["invalid"], "invalid", 1, True, None])
    @pytest.mark.parametrize("method", ["get", "patch"])
    async def test_sidebar_recovers_non_object_preferences(
        self, auth_client, admin_user, db_session, stored, method
    ):
        client, csrf = auth_client
        admin_user.ui_preferences = stored
        await db_session.commit()

        response = await client.request(
            method, "/api/v1/me/preferences/sidebar", headers={"X-CSRF-Token": csrf},
            **({"json": {"theme": "dark"}} if method == "patch" else {}),
        )

        assert response.status_code == 200
        assert response.json() == {
            "sidebar": None, "theme": "dark" if method == "patch" else None, "expanded": None,
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored, expected", [
        (None, {"sidebar": None, "theme": None, "expanded": None}),
        (["invalid"], {"sidebar": None, "theme": None, "expanded": None}),
        ("invalid", {"sidebar": None, "theme": None, "expanded": None}),
        ({"sidebar": {"navigation": [{"id": "bad id!"}]}, "theme": "dark", "expanded": True},
         {"sidebar": None, "theme": "dark", "expanded": None}),
        ({"sidebar": {"remember": True, "compact": True}, "theme": "unknown", "expanded": True},
         {"sidebar": {"navigation": [], "plugins": [], "compact": True, "hover": True,
                      "remember": True, "showColorMode": True}, "theme": None, "expanded": True}),
        ({"sidebar": {"remember": True}, "theme": "light", "expanded": {"invalid": True}},
         {"sidebar": {"navigation": [], "plugins": [], "compact": False, "hover": True,
                      "remember": True, "showColorMode": True}, "theme": "light", "expanded": None}),
        ({"sidebar": {}, "expanded": True},
         {"sidebar": {"navigation": [], "plugins": [], "compact": False, "hover": True,
                      "remember": False, "showColorMode": True}, "theme": None, "expanded": None}),
    ])
    async def test_sidebar_recovers_invalid_stored_fields_independently(
        self, auth_client, admin_user, db_session, stored, expected
    ):
        client, csrf = auth_client
        unrelated = {"dashboard_hidden_widgets": ["filamentStats"], "future_preference": {"enabled": True}}
        admin_user.ui_preferences = {**unrelated, "sidebar_settings": stored}
        await db_session.commit()

        response = await client.get("/api/v1/me/preferences/sidebar")
        assert response.status_code == 200
        assert response.json() == expected
        response = await client.patch(
            "/api/v1/me/preferences/sidebar", headers={"X-CSRF-Token": csrf}, json={},
        )
        assert response.status_code == 200
        assert response.json() == expected
        await db_session.refresh(admin_user)
        assert admin_user.ui_preferences == {**unrelated, "sidebar_settings": expected}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", [
        {"sidebar": []}, {"sidebar": {"compact": "invalid"}}, {"expanded": {}},
        {"sidebar": {"navigation": [{"id": "bad id!"}]}},
        {"sidebar": {"navigation": [{"id": "/spools"}] * 129}},
        {"sidebar": {"plugins": [{"id": "moonraker"}] * 513}},
        {"expected_sidebar": {"navigation": [{"id": "x" * 129}]}},
    ])
    async def test_sidebar_rejects_invalid_incoming_preferences(self, auth_client, payload):
        client, csrf = auth_client
        response = await client.patch(
            "/api/v1/me/preferences/sidebar", headers={"X-CSRF-Token": csrf}, json=payload,
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    @pytest.mark.parametrize("compact", [True, None])
    async def test_sidebar_preferences_survive_sessions_and_reject_stale_writes(
        self, auth_client, normal_user, compact
    ):
        client, csrf = auth_client
        headers = {"X-CSRF-Token": csrf}
        path = "/api/v1/me/preferences/sidebar"
        assert (await client.get(path)).json() == {"sidebar": None, "theme": None, "expanded": None}

        sidebar = {
            "navigation": [{"id": "/filaments/colors", "shown": False}],
            "plugins": [{"id": "moonraker", "shown": True, "pinned": False}],
            "remember": True,
            "compact": compact,
        }
        saved = await client.patch(path, headers=headers, json={
            "sidebar": sidebar, "expected_sidebar": None, "theme": "dark", "expanded": True,
        })
        assert saved.status_code == 200
        assert saved.json()["theme"] == "dark"
        assert saved.json()["expanded"] is True
        assert saved.json()["sidebar"]["plugins"] == sidebar["plugins"]
        assert saved.json()["sidebar"]["compact"] is compact
        assert (await client.get("/api/v1/me")).headers["X-Filaman-Theme"] == "dark"

        stale = await client.patch(path, headers=headers, json={"sidebar": {}, "expected_sidebar": None})
        assert stale.status_code == 409
        assert (await client.patch(path, headers=headers, json={"theme": "unknown"})).status_code == 422
        assert (await client.patch(
            f"{path}?account_id={normal_user.id}", headers=headers, json={"theme": "light"},
        )).status_code == 403
        imported = await client.patch(
            path, headers=headers, json={"sidebar": {}, "theme": "light", "import_legacy": True, "expanded": False},
        )
        assert imported.json() == saved.json()
        dashboard = await client.patch(
            "/api/v1/me/preferences", headers=headers, json={"dashboard_hidden_widgets": ["filamentStats"]},
        )
        assert dashboard.json() == {"dashboard_hidden_widgets": ["filamentStats"], "dashboard_widget_order": [], "dashboard_layout": "grid", "dashboard_widget_sizes": {}}
        assert (await client.get(path)).json() == saved.json()

        await client.post("/auth/logout", headers=headers)
        assert (await client.get(path)).status_code == 401
        client.cookies.clear()
        credentials = {"email": "test-admin@example.com", "password": "testpassword"}
        assert (await client.post("/auth/login", json=credentials)).status_code == 200
        assert (await client.get(path)).json() == saved.json()
        await client.post("/auth/logout", headers={"X-CSRF-Token": client.cookies.get("csrf_token")})
        client.cookies.clear()
        assert (await client.post("/auth/login", json={**credentials, "email": normal_user.email})).status_code == 200
        assert (await client.get(path)).json() == {"sidebar": None, "theme": None, "expanded": None}
        assert "X-Filaman-Theme" not in (await client.get("/api/v1/me")).headers

    @pytest.mark.asyncio
    async def test_sidebar_presets_are_independent_and_versioned(self, auth_client, normal_user):
        client, csrf = auth_client
        headers = {"X-CSRF-Token": csrf}
        user_id = (await client.get("/api/v1/me")).json()["id"]
        path = "/api/v1/me/preferences/sidebar-presets"
        url = f"{path}?account_id={user_id}"
        other = f"{path}?account_id={normal_user.id}"
        active = "/api/v1/me/preferences/sidebar-layout"
        group = {"kind": "group", "id": "group/work", "label": "Work", "links": [
            {"kind": "divider", "id": "divider/one"}, {"id": "/spools", "pinned": True},
            {"id": "sidebar-color-mode"}, {"id": "sidebar-profile", "pinned": True},
        ]}
        data = {"name": "  Workshop  ", "layout": {"rows": [group], "compact": True}, "expected_version": None}
        assert (await client.get(url)).json() == []
        assert (await client.get(other)).status_code == 403
        assert (await client.put(other, headers=headers, json=data)).status_code == 403
        for illegal in ({"name": " "}, {"name": "x" * 61}, {"layout": {"rows": [group, group]}}):
            assert (await client.put(url, headers=headers, json={**data, **illegal})).status_code == 422
        before = (await client.get(active)).json()
        created = await client.put(url, headers=headers, json=data)
        assert created.status_code == 200
        first = created.json()
        assert first["name"] == "Workshop"
        assert first["layout"]["rows"][0]["links"][1]["pinned"] is True
        assert [member["id"] for member in first["layout"]["rows"][0]["links"]] == [
            member["id"] for member in group["links"]
        ]
        assert (await client.get(active)).json() == before
        assert (await client.put(url, headers=headers, json={**data, "name": "workshop"})).status_code == 409
        assert (await client.patch(active, headers=headers, json={"layout": first["layout"]})).status_code == 200
        assert (await client.get(active)).json()["layout"] == first["layout"]
        assert (await client.get(url)).json() == [first]
        edit = {**data, "layout": {"rows": []}, "expected_version": first["version"]}
        second = (await client.put(url, headers=headers, json=edit)).json()
        assert second["version"] != first["version"]
        assert (await client.put(url, headers=headers, json=edit)).status_code == 409
        stale = f"{path}/{first['version']}?account_id={user_id}"
        assert (await client.delete(stale, headers=headers)).status_code == 409
        assert (await client.get(url)).json() == [second]
        remove = f"{path}/{second['version']}?account_id="
        assert (await client.delete(remove + str(normal_user.id), headers=headers)).status_code == 403
        assert (await client.delete(remove + str(user_id), headers=headers)).status_code == 204
        assert (await client.get(url)).json() == []
        assert (await client.get(active)).json()["layout"] == first["layout"]

    @pytest.mark.asyncio
    async def test_sidebar_preset_limit_allows_updating_existing_copies(self, auth_client, admin_user, db_session):
        client, csrf = auth_client
        headers = {"X-CSRF-Token": csrf}
        url = f"/api/v1/me/preferences/sidebar-presets?account_id={admin_user.id}"
        admin_user.ui_preferences = {"sidebar_presets": [
            {"name": f"Layout {i}", "version": str(i), "layout": {"rows": []}} for i in range(100)
        ]}
        await db_session.commit()
        data = {"name": "Spare", "layout": {"rows": [], "compact": True}, "expected_version": None}
        extra = await client.put(url, headers=headers, json=data)
        assert extra.status_code == 422
        assert extra.json()["detail"]["code"] == "sidebar_preset_limit"
        updated = await client.put(url, headers=headers, json={**data, "name": "Layout 0", "expected_version": "0"})
        assert updated.status_code == 200
        assert updated.json()["layout"]["compact"] is True
        assert len((await client.get(url)).json()) == 100

    @pytest.mark.asyncio
    async def test_sidebar_layout_keeps_legacy_payload_and_account_scope(self, auth_client, normal_user):
        client, csrf = auth_client
        headers = {"X-CSRF-Token": csrf}
        legacy = "/api/v1/me/preferences/sidebar"
        path = legacy + "-layout"
        empty = {"sidebar": None, "theme": None, "expanded": None}
        assert (await client.get(legacy)).json() == empty
        assert (await client.get(path)).json() == {**empty, "layout": None, "group_expanded": {}}
        assert (await client.get(f"{path}?account_id={normal_user.id}")).status_code == 403

        group = {"kind": "group", "id": "group/work", "label": "Work", "caret": True, "remember": True}
        link = {"kind": "link", "id": "/spools"}
        layout = {"rows": [group, link]}
        duplicate = {"rows": [group, link, link]}
        assert (await client.patch(path, headers=headers, json={"layout": duplicate})).status_code == 422
        response = await client.patch(path, headers=headers, json={"layout": layout, "expected_layout": None})
        assert response.status_code == 200
        saved_layout = response.json()["layout"]
        assert (await client.patch(path, headers=headers, json={"layout": layout, "expected_layout": None})).status_code == 409
        assert (await client.patch(path, headers=headers, json={"group_expanded": {"group/work": False}})).json()["group_expanded"] == {"group/work": False}
        assert (await client.patch(legacy, headers=headers, json={"theme": "light"})).json() == {**empty, "theme": "light"}
        after = (await client.get(path)).json()
        assert after["layout"] == saved_layout
        assert after["group_expanded"] == {"group/work": False}
        cleared = await client.patch(path, headers=headers, json={
            "layout": {"rows": [link]}, "expected_layout": saved_layout,
        })
        assert cleared.status_code == 200
        assert cleared.json()["group_expanded"] == {}

    @pytest.mark.asyncio
    async def test_legacy_sidebar_updates_grouped_preferences_without_moving_sections(self, auth_client):
        client, csrf = auth_client
        headers = {"X-CSRF-Token": csrf}
        legacy = "/api/v1/me/preferences/sidebar"
        path = legacy + "-layout"
        divider = {"kind": "divider", "id": "divider/work"}
        layout = {"compact": True, "rows": [
            {"kind": "link", "id": "/printers"},
            {"kind": "group", "id": "group/work", "label": "Work", "caret": True, "remember": True,
             "links": [{"id": "/spools"}, divider, {"id": "/filaments"}, {"id": "plugin/moonraker"}]},
            {"kind": "link", "id": "/manufacturers"},
            {"kind": "group", "id": "plugin-nav", "caret": True, "links": [{"id": "plugin/swatch"}]},
            {"kind": "link", "id": "sidebar-color-mode"},
        ]}
        saved = await client.patch(path, headers=headers, json={"layout": layout, "group_expanded": {"group/work": False}})
        baseline = saved.json()["layout"]
        preferences = {
            "compact": None, "hover": False, "remember": True, "showColorMode": False,
            "navigation": [
                {"id": "/manufacturers"}, {"id": "/printers"}, {"id": "/filaments"},
                {"id": "/spools", "shown": False}, {"id": "sidebar-plugins-header", "shown": False},
            ],
            "plugins": [{"id": "moonraker", "shown": False, "pinned": True}],
        }
        result = await client.patch(legacy, headers=headers, json={"sidebar": preferences, "expanded": True})
        assert result.status_code == 200
        assert set(result.json()) == {"sidebar", "theme", "expanded"}
        assert result.json() == (await client.get(legacy)).json()
        assert result.json()["sidebar"]["compact"] is None
        assert result.json()["expanded"] is True
        grouped = (await client.get(path)).json()
        assert grouped["layout"]["compact"] is None
        manufacturers, work, printers, plugins, color = grouped["layout"]["rows"]
        assert [manufacturers["id"], work["id"], printers["id"]] == ["/manufacturers", "group/work", "/printers"]
        assert work["label"] == "Work"
        assert work["links"] == [
            {"id": "/filaments", "shown": True, "pinned": False}, divider,
            {"id": "/spools", "shown": False, "pinned": False},
            {"id": "plugin/moonraker", "shown": False, "pinned": True},
        ]
        assert (plugins["show_header"], plugins["caret"], plugins["hover"], plugins["remember"]) == (False, True, False, True)
        assert plugins["links"] == [{"id": "plugin/swatch", "shown": True, "pinned": False}]
        assert color["shown"] is False
        assert grouped["group_expanded"] == {"group/work": False, "plugin-nav": True}
        stale = await client.patch(path, headers=headers, json={"layout": layout, "expected_layout": baseline})
        assert stale.status_code == 409
        assert (await client.patch(legacy, headers=headers, json={"expanded": False})).status_code == 200
        assert (await client.get(path)).json()["group_expanded"] == {"group/work": False, "plugin-nav": False}
        assert (await client.patch(legacy, headers=headers, json={"sidebar": {}, "import_legacy": True})).status_code == 200
        assert (await client.get(path)).json()["layout"] == grouped["layout"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("first_save", [True, False])
    async def test_legacy_spacing_edit_preserves_loaded_layout(self, auth_client, first_save):
        client, csrf = auth_client
        headers = {"X-CSRF-Token": csrf}
        legacy = "/api/v1/me/preferences/sidebar"
        path = legacy + "-layout"
        old = {
            "navigation": [{"id": "/spools"}, {"id": "/printers"}, {"id": "sidebar-plugins-header"}],
            "plugins": [{"id": "swatch", "pinned": True}], "compact": None,
            "hover": True, "remember": False, "showColorMode": True,
        }
        baseline = None if first_save else (await client.patch(legacy, headers=headers, json={"sidebar": old})).json()["sidebar"]
        layout = {"rows": [
            {"kind": "link", "id": "/printers"}, {"kind": "link", "id": "/spools", "shown": False},
            {"kind": "group", "id": "plugin-nav", "show_header": False, "caret": True, "remember": True,
             "links": [{"id": "plugin/swatch", "pinned": False}]},
        ]}
        saved = (await client.patch(path, headers=headers, json={"layout": layout})).json()["layout"]
        result = await client.patch(legacy, headers=headers, json={
            "sidebar": {**old, "compact": True}, "expected_sidebar": baseline,
        })
        assert result.status_code == 200
        assert (await client.get(path)).json()["layout"] == {**saved, "compact": True}

    @pytest.mark.asyncio
    async def test_sidebar_layout_rejects_stale_disclosure_without_changing_other_groups(self, auth_client):
        client, csrf = auth_client
        headers = {"X-CSRF-Token": csrf}
        path = "/api/v1/me/preferences/sidebar-layout"
        layout = {"rows": [
            {"kind": "group", "id": f"group/{name}", "label": name, "caret": True, "remember": True}
            for name in ("work", "stock")
        ]}
        saved = await client.patch(path, headers=headers, json={"layout": layout, "group_expanded": {"group/work": True}})
        baseline = saved.json()["layout"]
        await client.patch(path, headers=headers, json={"group_expanded": {"group/work": False, "group/stock": True}})
        undo = {"layout": baseline, "expected_layout": baseline, "group_expanded": {"group/work": True}}
        stale = await client.patch(path, headers=headers, json={**undo, "expected_group_expanded": {"group/work": True}})
        assert stale.status_code == 409
        assert (await client.get(path)).json()["group_expanded"] == {"group/work": False, "group/stock": True}
        applied = await client.patch(path, headers=headers, json={**undo, "expected_group_expanded": {"group/work": False}})
        assert applied.status_code == 200
        assert applied.json()["group_expanded"] == {"group/work": True, "group/stock": True}

    @pytest.mark.asyncio
    async def test_sidebar_layout_round_trips_dividers_inside_groups(self, auth_client):
        client, csrf = auth_client
        path = "/api/v1/me/preferences/sidebar-layout"
        divider = {"kind": "divider", "id": "divider/work"}
        group = {
            "kind": "group",
            "id": "group/work",
            "label": "Work",
            "links": [divider, {"id": "/spools", "shown": True, "pinned": True}],
        }
        headers = {"X-CSRF-Token": csrf}
        duplicate = await client.patch(path, headers=headers, json={"layout": {"rows": [group, divider]}})
        assert duplicate.status_code == 422
        response = await client.patch(path, headers=headers, json={"layout": {"rows": [group]}})
        assert response.status_code == 200
        assert response.json()["layout"]["rows"][0]["links"] == group["links"]
        assert (await client.get(path)).json()["layout"] == response.json()["layout"]

    @pytest.mark.asyncio
    async def test_grouped_sidebar_save_inherits_latest_legacy_disclosure(self, auth_client):
        client, csrf = auth_client
        headers = {"X-CSRF-Token": csrf}
        legacy = "/api/v1/me/preferences/sidebar"
        current = await client.patch(legacy, headers=headers, json={"sidebar": {
            "navigation": [
                {"id": "group/archived"},
                {"id": "divider/archived"},
                {"id": "sidebar-plugins-header", "shown": False},
            ],
            "remember": True,
        }, "expanded": False})
        baseline = current.json()["sidebar"]
        assert (await client.patch(legacy, headers=headers, json={"expanded": True})).status_code == 200
        result = await client.patch(legacy + "-layout", headers=headers, json={
            "layout": {"rows": [{
                "kind": "group", "id": "plugin-nav", "show_header": False, "caret": True, "remember": True,
            }]},
            "expected_sidebar": baseline, "expected_layout": None,
        })
        assert result.status_code == 200
        assert result.json()["group_expanded"] == {"plugin-nav": True}
        assert result.json()["layout"]["compact"] is None
        assert (await client.get(legacy)).json()["sidebar"] == baseline

    @pytest.mark.asyncio
    async def test_preferences_roundtrip(self, auth_client):
        client, csrf = auth_client

        initial = await client.get("/api/v1/me/preferences")
        assert initial.status_code == 200
        assert initial.json() == {"dashboard_hidden_widgets": [], "dashboard_widget_order": [], "dashboard_layout": "grid", "dashboard_widget_sizes": {}}

        updated = await client.patch(
            "/api/v1/me/preferences",
            json={"dashboard_hidden_widgets": ["filamentStats", "filamentTypes", "filamentStats"]},
            headers={"X-CSRF-Token": csrf},
        )
        assert updated.status_code == 200
        assert updated.json()["dashboard_hidden_widgets"] == ["filamentStats", "filamentTypes"]

        again = await client.get("/api/v1/me/preferences")
        assert again.json()["dashboard_hidden_widgets"] == ["filamentStats", "filamentTypes"]

    @pytest.mark.asyncio
    async def test_preferences_reject_invalid_widget_id(self, auth_client):
        client, csrf = auth_client

        response = await client.patch(
            "/api/v1/me/preferences",
            json={"dashboard_hidden_widgets": ["bad id!"]},
            headers={"X-CSRF-Token": csrf},
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_preferences_unauthenticated(self, client: AsyncClient):
        response = await client.get("/api/v1/me/preferences")

        assert response.status_code == 401


class TestAuthLogout:
    @pytest.mark.asyncio
    async def test_logout_success(self, auth_client, db_session):
        client, csrf_token = auth_client

        response = await client.post(
            "/auth/logout",
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200

        # httpx does not automatically remove expired cookies from the jar,
        # so check the response Set-Cookie header instead.
        set_cookie_headers = response.headers.get_list("set-cookie")
        session_deleted = any(
            "session_id" in h
            and ("max-age=0" in h.lower() or "expires=thu, 01 jan 1970" in h.lower())
            for h in set_cookie_headers
        )
        assert session_deleted, (
            f"Expected session_id cookie to be deleted. Set-Cookie headers: {set_cookie_headers}"
        )


class TestCSRF:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("headers", [{}, {"x-filaman-primary-hop": "1"}])
    async def test_csrf_required_for_mutating_requests(self, auth_client, headers):
        client, _ = auth_client

        response = await client.post(
            "/api/v1/locations",
            json={"name": "Test Location"},
            headers=headers,
        )

        assert response.status_code == 403
        assert response.json()["code"] == "csrf_failed"

    @pytest.mark.asyncio
    async def test_csrf_valid_token_accepted(self, auth_client):
        client, csrf_token = auth_client

        response = await client.post(
            "/api/v1/locations",
            json={"name": "Test Location"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 201

    @pytest.mark.asyncio
    async def test_csrf_mismatch_rejected(self, auth_client):
        client, _ = auth_client

        response = await client.post(
            "/api/v1/locations",
            json={"name": "Test Location"},
            headers={"X-CSRF-Token": "wrong-token"},
        )

        assert response.status_code == 403
        assert response.json()["code"] == "csrf_failed"

    @pytest.mark.asyncio
    async def test_csrf_not_required_for_get(self, auth_client):
        client, _ = auth_client

        response = await client.get("/api/v1/locations")

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_csrf_cookie_renewed_when_session_rolls(
        self, client: AsyncClient, admin_user, db_session
    ):
        """When a rolling session is extended, the CSRF cookie must be renewed
        with the same value so its lifetime stays in lock-step with the
        session cookie. Otherwise it expires 30 days after login while the
        session keeps rolling, producing spurious csrf_failed errors."""
        # Session that expires in < 15 days -> triggers rolling extension.
        secret = generate_token_secret()
        session = UserSession(
            user_id=admin_user.id,
            session_token_hash=hash_token(secret),
            expires_at=datetime.now(timezone.utc) + timedelta(days=10),
        )
        db_session.add(session)
        await db_session.commit()
        await db_session.refresh(session)

        csrf_token = generate_token_secret()
        client.cookies.set("session_id", f"sess.{session.id}.{secret}")
        client.cookies.set("csrf_token", csrf_token)

        response = await client.get("/api/v1/me")
        assert response.status_code == 200

        set_cookies = [
            v for k, v in response.headers.multi_items() if k.lower() == "set-cookie"
        ]
        # Both cookies must be re-issued together on a rolling extension.
        assert any(c.startswith("session_id=") for c in set_cookies)
        csrf_set = [c for c in set_cookies if c.startswith("csrf_token=")]
        assert csrf_set, "CSRF cookie was not renewed on rolling session extension"
        # Same token value is reused so in-flight requests keep validating.
        assert f"csrf_token={csrf_token}" in csrf_set[0]

    @pytest.mark.asyncio
    async def test_csrf_cookie_not_renewed_without_rolling(self, auth_client):
        """A healthy session far from expiry must not re-issue the CSRF cookie
        on every request (only session-rolling triggers renewal)."""
        client, _ = auth_client

        response = await client.get("/api/v1/me")
        assert response.status_code == 200

        set_cookies = [
            v for k, v in response.headers.multi_items() if k.lower() == "set-cookie"
        ]
        assert not any(c.startswith("csrf_token=") for c in set_cookies)


class TestAuthMiddleware:
    @pytest.mark.asyncio
    async def test_session_auth(self, auth_client):
        client, _ = auth_client

        response = await client.get("/api/v1/me")

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_api_key_auth(self, client: AsyncClient, admin_user, db_session):
        from app.models import UserApiKey

        secret = generate_token_secret()
        api_key = UserApiKey(
            user_id=admin_user.id,
            name="Test Key",
            key_hash=hash_token(secret),
        )
        db_session.add(api_key)
        await db_session.commit()
        await db_session.refresh(api_key)

        token = f"uak.{api_key.id}.{secret}"
        response = await client.get(
            "/api/v1/me",
            headers={"Authorization": f"ApiKey {token}"},
        )

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_device_auth(self, client: AsyncClient, db_session):
        from app.models import Device

        secret = generate_token_secret()
        device = Device(
            name="Test Device",
            device_type="scale",
            token_hash=hash_token(secret),
            scopes=["spool_events:create_measurement"],
        )
        db_session.add(device)
        await db_session.commit()
        await db_session.refresh(device)

        token = f"dev.{device.id}.{secret}"
        response = await client.get(
            "/api/v1/spools",
            headers={"Authorization": f"Device {token}"},
        )

        assert response.status_code == 200


class TestLoginEmailCaseInsensitive:
    @pytest.mark.asyncio
    async def test_login_ignores_email_case_and_whitespace(
        self, client: AsyncClient, db_session
    ):
        db_session.add(
            User(
                email="Mixed@Example.com",
                password_hash=hash_password("correctpassword"),
                is_active=True,
            )
        )
        await db_session.commit()

        for email in ("mixed@example.com", "MIXED@EXAMPLE.COM "):
            response = await client.post(
                "/auth/login",
                json={"email": email, "password": "correctpassword"},
            )
            assert response.status_code == 200, email

    @pytest.mark.asyncio
    async def test_login_ambiguous_legacy_emails_require_exact_match(
        self, client: AsyncClient, db_session
    ):
        db_session.add_all(
            [
                User(
                    email="Dup@Example.com",
                    password_hash=hash_password("passwordone"),
                    is_active=True,
                ),
                User(
                    email="dup@example.com",
                    password_hash=hash_password("passwordtwo"),
                    is_active=True,
                ),
            ]
        )
        await db_session.commit()

        exact = await client.post(
            "/auth/login",
            json={"email": "Dup@Example.com", "password": "passwordone"},
        )
        assert exact.status_code == 200

        # No exact match: the password must not be probed against both accounts.
        ambiguous = await client.post(
            "/auth/login",
            json={"email": "DUP@EXAMPLE.COM", "password": "passwordtwo"},
        )
        assert ambiguous.status_code == 401
