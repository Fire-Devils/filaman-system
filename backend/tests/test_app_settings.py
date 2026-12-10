import pytest

from app.models import AppSettings


class TestAppSettingsAdmin:
    @pytest.mark.asyncio
    async def test_get_app_settings_returns_defaults(self, auth_client):
        """GET /admin/app-settings should return default values if no row exists."""
        client, _ = auth_client

        response = await client.get("/api/v1/admin/app-settings/")

        assert response.status_code == 200
        data = response.json()
        assert data["login_disabled"] is False
        assert data["rfid_display_colons"] is False
        assert data["filament_lookup_source"] == "filamandb"

    @pytest.mark.asyncio
    async def test_filament_lookup_source_roundtrip_and_public_info(self, auth_client):
        client, csrf_token = auth_client

        response = await client.put(
            "/api/v1/admin/app-settings/",
            json={"filament_lookup_source": "disabled"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        assert response.json()["filament_lookup_source"] == "disabled"

        public_response = await client.get("/api/v1/app-settings/public-info")
        assert public_response.status_code == 200
        assert public_response.json()["filament_lookup_source"] == "disabled"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["both", "ofd"], ids=["unknown", "feature-absent"])
    async def test_filament_lookup_source_rejects_unavailable_values(self, auth_client, source):
        client, csrf_token = auth_client
        response = await client.put(
            "/api/v1/admin/app-settings/",
            json={"filament_lookup_source": source},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_legacy_ofd_setting_uses_filamandb_without_overwriting_it(self, auth_client, db_session):
        client, _ = auth_client
        db_session.add(AppSettings(id=1, filament_lookup_source="ofd"))
        await db_session.commit()

        admin_response = await client.get("/api/v1/admin/app-settings/")
        public_response = await client.get("/api/v1/app-settings/public-info")

        assert admin_response.json()["filament_lookup_source"] == "filamandb"
        assert public_response.json()["filament_lookup_source"] == "filamandb"
        assert (await db_session.get(AppSettings, 1)).filament_lookup_source == "ofd"

    @pytest.mark.asyncio
    async def test_put_app_settings_creates_row(self, auth_client):
        """PUT /admin/app-settings should create a new row with id=1 if not exists."""
        client, csrf_token = auth_client

        response = await client.put(
            "/api/v1/admin/app-settings/",
            json={"login_disabled": True},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["login_disabled"] is True

    @pytest.mark.asyncio
    async def test_put_get_roundtrip(self, auth_client):
        """PUT + GET should persist the value correctly."""
        client, csrf_token = auth_client

        # PUT
        put_response = await client.put(
            "/api/v1/admin/app-settings/",
            json={"login_disabled": True},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert put_response.status_code == 200

        # GET
        get_response = await client.get("/api/v1/admin/app-settings/")
        assert get_response.status_code == 200
        data = get_response.json()
        assert data["login_disabled"] is True

    @pytest.mark.asyncio
    async def test_rfid_display_colons_roundtrip_and_public_info(self, auth_client):
        client, csrf_token = auth_client

        response = await client.put(
            "/api/v1/admin/app-settings/",
            json={"rfid_display_colons": False},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert response.status_code == 200
        assert response.json()["rfid_display_colons"] is False

        admin_response = await client.get("/api/v1/admin/app-settings/")
        assert admin_response.json()["rfid_display_colons"] is False

        public_response = await client.get("/api/v1/app-settings/public-info")
        assert public_response.status_code == 200
        assert public_response.json()["rfid_display_colons"] is False

    @pytest.mark.asyncio
    async def test_put_without_display_colons_keeps_default_off(self, auth_client):
        client, csrf_token = auth_client

        response = await client.put(
            "/api/v1/admin/app-settings/",
            json={"currency": "USD"},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert response.status_code == 200
        assert response.json()["rfid_display_colons"] is False

        enabled = await client.put(
            "/api/v1/admin/app-settings/",
            json={"rfid_display_colons": True},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert enabled.json()["rfid_display_colons"] is True

    @pytest.mark.asyncio
    async def test_put_app_settings_updates_existing(self, auth_client):
        """PUT /admin/app-settings should update existing row."""
        client, csrf_token = auth_client

        # First PUT
        response1 = await client.put(
            "/api/v1/admin/app-settings/",
            json={"login_disabled": True},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert response1.status_code == 200
        assert response1.json()["login_disabled"] is True

        # Second PUT (update)
        response2 = await client.put(
            "/api/v1/admin/app-settings/",
            json={"login_disabled": False},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert response2.status_code == 200
        assert response2.json()["login_disabled"] is False

    @pytest.mark.asyncio
    async def test_get_app_settings_requires_auth(self, client):
        """GET /admin/app-settings should require authentication."""
        response = await client.get("/api/v1/admin/app-settings/")

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_put_app_settings_requires_auth(self, client):
        """PUT /admin/app-settings should require authentication."""
        response = await client.put(
            "/api/v1/admin/app-settings/",
            json={"login_disabled": True},
        )

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_get_app_settings_returns_currency_default(self, auth_client):
        """GET /admin/app-settings should return default currency EUR."""
        client, _ = auth_client

        response = await client.get("/api/v1/admin/app-settings/")

        assert response.status_code == 200
        data = response.json()
        assert data["currency"] == "EUR"

    @pytest.mark.asyncio
    async def test_put_app_settings_updates_currency(self, auth_client):
        """PUT /admin/app-settings should update currency field."""
        client, csrf_token = auth_client

        response = await client.put(
            "/api/v1/admin/app-settings/",
            json={"currency": "USD"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["currency"] == "USD"

    @pytest.mark.asyncio
    async def test_put_app_settings_accepts_uah_currency(self, auth_client):
        """PUT /admin/app-settings should accept UAH as currency."""
        client, csrf_token = auth_client

        response = await client.put(
            "/api/v1/admin/app-settings/",
            json={"currency": "UAH"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        assert response.json()["currency"] == "UAH"

    @pytest.mark.asyncio
    async def test_put_app_settings_currency_invalid_code(self, auth_client):
        """PUT /admin/app-settings with invalid currency code should return 422."""
        client, csrf_token = auth_client

        response = await client.put(
            "/api/v1/admin/app-settings/",
            json={"currency": "XXX"},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_put_app_settings_currency_null_partial_update(self, auth_client):
        """PUT /admin/app-settings with currency=null should preserve existing value."""
        client, csrf_token = auth_client

        # First set currency to USD
        await client.put(
            "/api/v1/admin/app-settings/",
            json={"currency": "USD"},
            headers={"X-CSRF-Token": csrf_token},
        )

        # Then PUT with null (partial update)
        response = await client.put(
            "/api/v1/admin/app-settings/",
            json={"currency": None},
            headers={"X-CSRF-Token": csrf_token},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["currency"] == "USD"

    @pytest.mark.asyncio
    async def test_public_info_includes_currency(self, client, auth_client):
        """GET /app-settings/public-info should include currency field."""
        auth_client_inst, csrf_token = auth_client

        # Set currency to GBP via admin endpoint
        await auth_client_inst.put(
            "/api/v1/admin/app-settings/",
            json={"currency": "GBP"},
            headers={"X-CSRF-Token": csrf_token},
        )

        # Check public endpoint
        response = await client.get("/api/v1/app-settings/public-info")

        assert response.status_code == 200
        data = response.json()
        assert data["currency"] == "GBP"


class TestAppSettingsPublic:
    @pytest.mark.asyncio
    async def test_public_info_no_auth(self, client):
        """GET /app-settings/public-info should NOT require auth."""
        response = await client.get("/api/v1/app-settings/public-info")

        assert response.status_code == 200
        data = response.json()
        assert data["login_disabled"] is False
        assert data["rfid_display_colons"] is False

    @pytest.mark.asyncio
    async def test_public_info_returns_login_disabled_true(self, client, auth_client):
        """GET /app-settings/public-info should return login_disabled=true after update."""
        auth_client_inst, csrf_token = auth_client

        # First update to true via admin endpoint
        await auth_client_inst.put(
            "/api/v1/admin/app-settings/",
            json={"login_disabled": True},
            headers={"X-CSRF-Token": csrf_token},
        )

        # Then check public endpoint
        response = await client.get("/api/v1/app-settings/public-info")

        assert response.status_code == 200
        data = response.json()
        assert data["login_disabled"] is True


class TestLoginBypass:
    @pytest.mark.asyncio
    async def test_login_with_disabled_auth_maps_to_admin(self, client, auth_client):
        """POST /auth/login with login_disabled=true should map any credentials to admin."""
        auth_client_inst, csrf_token = auth_client

        # Enable login_disabled via admin endpoint
        await auth_client_inst.put(
            "/api/v1/admin/app-settings/",
            json={"login_disabled": True},
            headers={"X-CSRF-Token": csrf_token},
        )

        # Login with arbitrary credentials — should succeed and map to a superadmin
        response = await client.post(
            "/auth/login",
            json={"email": "anyone@example.com", "password": "anything"},
        )

        assert response.status_code == 200
        data = response.json()
        assert "email" in data
        assert "user_id" in data


    @pytest.mark.asyncio
    async def test_login_with_disabled_auth_no_admin_returns_500(self, client, db_session):
        """POST /auth/login with login_disabled=true and no admin user should return 500."""
        from app.models import AppSettings, User
        from sqlalchemy import update

        # Create app_settings row with login_disabled=true
        settings = AppSettings(id=1, login_disabled=True)
        db_session.add(settings)

        # Deactivate all superadmins
        await db_session.execute(
            update(User).where(User.is_superadmin.is_(True)).values(is_active=False)
        )
        await db_session.commit()

        response = await client.post(
            "/auth/login",
            json={"email": "anyone@example.com", "password": "anything"},
        )

        assert response.status_code == 500
        data = response.json()
        assert data["detail"]["code"] == "no_admin_user"

    @pytest.mark.asyncio
    async def test_login_normal_when_not_disabled(self, client, admin_user):
        """POST /auth/login with login_disabled=false should require valid credentials."""
        # Login with wrong password — should fail
        response = await client.post(
            "/auth/login",
            json={"email": admin_user.email, "password": "wrongpassword"},
        )

        assert response.status_code == 401
        data = response.json()
        assert data["detail"]["code"] == "invalid_credentials"

    @pytest.mark.asyncio
    async def test_version_check_accessible_to_authenticated_user(self, auth_client):
        """GET /api/v1/admin/system/version-check should be accessible to authenticated user."""
        client, _ = auth_client
        response = await client.get("/api/v1/admin/system/version-check")
        assert response.status_code == 200
        data = response.json()
        assert "installed_version" in data
        assert "update_available" in data


@pytest.mark.asyncio
async def test_label_qr_base_url_roundtrip_and_fallback(auth_client, monkeypatch):
    from app.core.config import settings

    client, csrf = auth_client
    monkeypatch.setattr(settings, "public_url", "https://fila.example/proxy")
    url = "/api/v1/labels/qr-settings"
    assert (await client.get(url)).json() == {
        "base_url": "", "effective_base_url": "https://fila.example/proxy",
    }
    for value, status in [
        ("http://user:password@fila.example", 422),
        ("https://fila.example/?query=yes", 422),
        ("ftp://fila.example", 422),
        ("https://fila.example/" + "a" * 1500, 422),
        ("https://fila.example/" + "é" * 250, 422),
        ("https://fila.example/".ljust(1201, "a"), 422),
        ("https://fila.example/".ljust(1200, "a"), 200),
        (" http://192.168.1.50:8080/fila/ ", 200),
    ]:
        response = await client.put(
            "/api/v1/admin/app-settings/", json={"label_qr_base_url": value},
            headers={"X-CSRF-Token": csrf},
        )
        assert response.status_code == status
        assert "label_qr_base_url" not in response.json()

    assert (await client.get(url)).json() == {
        "base_url": "http://192.168.1.50:8080/fila", "effective_base_url": "http://192.168.1.50:8080/fila",
    }
    assert "label_qr_base_url" not in (await client.get("/api/v1/app-settings/public-info")).json()
    response = await client.put(
        "/api/v1/admin/app-settings/", json={"label_qr_base_url": ""}, headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 200
    assert (await client.get(url)).json()["effective_base_url"] == "https://fila.example/proxy"
