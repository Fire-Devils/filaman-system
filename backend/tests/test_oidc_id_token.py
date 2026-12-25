"""ID token verification of the OIDC callback, against a faked provider."""

import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from joserfc import jwt
from joserfc.jwk import ECKey, OKPKey, RSAKey
from joserfc.jws import JWSRegistry

from app.api import auth_oidc
from app.models import OIDCAuthState, OIDCSettings

ISSUER = "https://idp.example.com"
CLIENT_ID = "filaman"
NONCE = "nonce-1"

RSA = RSAKey.generate_key(2048, parameters={"kid": "rsa"}, private=True)
RSA_OTHER = RSAKey.generate_key(2048, parameters={"kid": "rsa"}, private=True)
EC = ECKey.generate_key("P-256", parameters={"kid": "ec"}, private=True)
ED = OKPKey.generate_key("Ed25519", parameters={"kid": "ed"}, private=True)


def _public(key, **extra):
    return {**key.as_dict(private=False), **extra}


def _claims(**changes):
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "subject-1",
        "email": "test-admin@example.com",
        "email_verified": True,
        "nonce": NONCE,
        "iat": now,
        "exp": now + 300,
    }
    claims.update(changes)
    return {k: v for k, v in claims.items() if v is not None}


def _sign(key=RSA, alg="RS256", kid="rsa", claims=None, **header):
    head = {"alg": alg, **header}
    if kid:
        head["kid"] = kid
    registry = JWSRegistry(algorithms=[alg], strict_check_header=False)
    registry.max_header_length = 16384
    return jwt.encode(head, claims or _claims(), key, registry=registry)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _forge(header: dict, secret: bytes | None) -> str:
    signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(_claims()).encode())}"
    signature = b"" if secret is None else hmac.new(secret, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64(signature)}"


def _rsa_public_bytes(encoding):
    return RSA.public_key.public_bytes(encoding, serialization.PublicFormat.SubjectPublicKeyInfo)


@pytest.fixture
def login(client, db_session, admin_user, monkeypatch):
    async def run(id_token, keys):
        db_session.add(
            OIDCSettings(id=1, enabled=True, issuer_url=ISSUER, client_id=CLIENT_ID, client_secret_enc="x")
        )
        db_session.add(
            OIDCAuthState(
                state="state-1",
                code_verifier="verifier",
                nonce=NONCE,
                redirect_uri="http://test/auth/oidc/callback",
                created_at=datetime.now(timezone.utc),
            )
        )
        await db_session.commit()

        async def discover(issuer_url):
            return {"token_endpoint": f"{ISSUER}/token", "jwks_uri": f"{ISSUER}/jwks"}

        class Response:
            def __init__(self, data):
                self.data = data

            def raise_for_status(self):
                pass

            def json(self):
                return self.data

        class Provider:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def post(self, url, data):
                return Response({"id_token": id_token})

            async def get(self, url):
                return Response({"keys": keys})

        monkeypatch.setattr(auth_oidc, "_discover", discover)
        monkeypatch.setattr(auth_oidc, "decrypt_secret", lambda value: "secret")
        monkeypatch.setattr(auth_oidc.httpx, "AsyncClient", Provider)

        response = await client.get("/auth/oidc/callback?code=c&state=state-1")
        assert response.status_code == 302
        return response.headers["location"]

    return run


OK = "/"
FAILED = "/login?error=oidc_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_token, keys",
    [
        pytest.param(lambda: _sign(), [_public(RSA)], id="rs256"),
        pytest.param(lambda: _sign(alg="PS384"), [_public(RSA)], id="ps384"),
        pytest.param(lambda: _sign(EC, "ES256", "ec"), [_public(RSA), _public(EC)], id="es256"),
        pytest.param(lambda: _sign(ED, "EdDSA", "ed"), [_public(ED)], id="eddsa"),
        pytest.param(lambda: _sign(ED, "Ed25519", "ed"), [_public(ED)], id="ed25519"),
        pytest.param(lambda: _sign(claims=_claims(aud=["other", CLIENT_ID])), [_public(RSA)], id="aud-list"),
        pytest.param(lambda: _sign(kid=None), [_public(EC), _public(RSA)], id="no-kid"),
        pytest.param(lambda: _sign(kid="unknown"), [_public(RSA)], id="unknown-kid-single-key"),
        pytest.param(lambda: _sign(x5c=["A" * 2000], custom="x"), [_public(RSA)], id="extra-headers"),
        pytest.param(
            lambda: _sign(),
            [{"kty": "PQC", "kid": "rsa"}, "junk", _public(RSA_OTHER, use="enc"), _public(RSA, use="sig")],
            id="unusable-entries-skipped",
        ),
        pytest.param(lambda: _sign(claims=_claims(exp=int(time.time()) - 20)), [_public(RSA)], id="within-leeway"),
        pytest.param(lambda: _sign(claims=_claims(iat=int(time.time()) + 3600)), [_public(RSA)], id="iat-ahead"),
    ],
)
async def test_valid_id_token_logs_in(login, make_token, keys):
    assert await login(make_token(), keys) == OK


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_token, keys",
    [
        pytest.param(
            lambda: _forge({"alg": "HS256", "kid": "rsa"}, _rsa_public_bytes(serialization.Encoding.PEM)),
            [_public(RSA)],
            id="hs256-public-pem",
        ),
        pytest.param(
            lambda: _forge({"alg": "HS256", "kid": "rsa"}, _rsa_public_bytes(serialization.Encoding.DER)),
            [_public(RSA)],
            id="hs256-public-der",
        ),
        pytest.param(
            lambda: _forge({"alg": "HS256", "kid": "h"}, b"s" * 32),
            [{"kty": "oct", "kid": "h", "k": _b64(b"s" * 32)}],
            id="hs256-oct-jwk",
        ),
        pytest.param(lambda: _forge({"alg": "none", "kid": "rsa"}, None), [_public(RSA)], id="alg-none"),
        pytest.param(lambda: _sign(RSA_OTHER), [_public(RSA)], id="wrong-key"),
        pytest.param(lambda: _sign(claims=_claims(iss="https://evil.example.com")), [_public(RSA)], id="wrong-iss"),
        pytest.param(lambda: _sign(claims=_claims(iss=ISSUER + "/")), [_public(RSA)], id="iss-trailing-slash"),
        pytest.param(lambda: _sign(claims=_claims(aud="other")), [_public(RSA)], id="wrong-aud"),
        pytest.param(lambda: _sign(claims=_claims(aud=["a", "b"])), [_public(RSA)], id="wrong-aud-list"),
        pytest.param(lambda: _sign(claims={**_claims(), "aud": None}), [_public(RSA)], id="null-aud"),
        pytest.param(lambda: _sign(claims=_claims(exp=int(time.time()) - 120)), [_public(RSA)], id="expired"),
        pytest.param(
            lambda: _sign(claims={k: v for k, v in _claims().items() if k != "exp"}), [_public(RSA)], id="missing-exp"
        ),
        pytest.param(
            lambda: _sign(claims={k: v for k, v in _claims().items() if k != "aud"}), [_public(RSA)], id="missing-aud"
        ),
        pytest.param(
            lambda: _sign(claims={k: v for k, v in _claims().items() if k != "iss"}), [_public(RSA)], id="missing-iss"
        ),
        pytest.param(lambda: _sign(claims=_claims(nbf=int(time.time()) + 120)), [_public(RSA)], id="nbf-future"),
        pytest.param(lambda: _sign(claims=_claims(iat="soon")), [_public(RSA)], id="iat-not-a-number"),
        pytest.param(lambda: _sign(claims=_claims(sub=5)), [_public(RSA)], id="sub-not-a-string"),
        pytest.param(lambda: _sign(claims=_claims(nonce="other")), [_public(RSA)], id="wrong-nonce"),
        pytest.param(lambda: _sign(kid="unknown"), [_public(RSA), _public(EC)], id="unknown-kid-several-keys"),
        pytest.param(lambda: _sign(), [_public(RSA, use="enc")], id="enc-key"),
        pytest.param(lambda: _sign(), [_public(RSA, alg="RS512")], id="key-alg-mismatch"),
        pytest.param(lambda: _sign(), [], id="empty-jwks"),
        pytest.param(lambda: "not-a-token", [_public(RSA)], id="garbage"),
    ],
)
async def test_invalid_id_token_is_rejected(login, make_token, keys):
    assert await login(make_token(), keys) == FAILED
