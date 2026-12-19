from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from daylily_auth_cognito.runtime import VerifiedIdentity, VerifiedLogin
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

import dewey_service.auth as auth_mod
from dewey_service.audit import (
    authenticated_user_email_context,
    current_authenticated_user_email,
)
from dewey_service.browser_identity import SessionPrincipal
from dewey_service.rbac import Role
from dewey_service.settings import Settings


def _settings() -> Settings:
    return Settings(
        cognito_domain="auth.example.com",
        cognito_app_client_id="client-1",
        cognito_app_client_secret="secret-1",
        cognito_redirect_uri="https://localhost:8914/auth/callback",
        cognito_logout_url="https://localhost:8914/login",
    )


def _verified_login(email, *, verified=True):
    identity = VerifiedIdentity(
        issuer="https://id.example.test",
        subject="sub-1",
        client_id="client-1",
        expires_at=int(time.time()) + 3600,
        claims={
            "email": email,
            "sub": "sub-1",
            "email_verified": verified,
            "cognito:groups": ["dewey-readonly"],
        },
    )
    return VerifiedLogin(identity, None)


def test_generate_state_returns_unique_nonce() -> None:
    first = auth_mod.generate_state()
    second = auth_mod.generate_state()

    assert first
    assert second
    assert first != second


def test_login_starts_pkce_and_keeps_verifier_off_the_wire(client):
    from urllib.parse import parse_qs, urlparse

    result = client.get("/auth/login", follow_redirects=False)
    params = parse_qs(urlparse(result.headers["location"]).query)
    assert params["code_challenge_method"] == ["S256"]
    assert params["state"] and params["nonce"] and params["code_challenge"]
    assert "code_verifier" not in params


def test_build_cognito_logout_url_includes_state() -> None:
    url = auth_mod.build_cognito_logout_url(settings=_settings(), state="logout-state")

    assert url.startswith("https://auth.example.com/logout?")
    assert "client_id=client-1" in url
    assert "redirect_uri=https%3A%2F%2Flocalhost%3A8914%2Fauth%2Fcallback" in url
    assert "response_type=code" in url
    assert "state=logout-state" in url


def test_provider_rejection_never_issues_a_session(client, monkeypatch):
    from urllib.parse import parse_qs, urlparse

    from daylily_auth_cognito.browser import Cognito

    def reject(*args):
        raise auth_mod.InvalidCredentials("exchange failed")

    monkeypatch.setattr(Cognito, "_redeem", reject)
    login = client.get("/auth/login", follow_redirects=False)
    state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]
    result = client.get(
        "/auth/callback", params={"state": state, "code": "fake"}, follow_redirects=False
    )
    assert result.headers["location"] == "/auth/error?reason=auth_error"
    assert "__Host-dewey_session" not in client.cookies


def test_require_api_auth_validates_tokens() -> None:
    dependency = auth_mod.require_api_auth(_settings())
    request = SimpleNamespace(
        state=SimpleNamespace(), method="GET", url=SimpleNamespace(path="/api/v1/records")
    )
    good = HTTPAuthorizationCredentials(scheme="Bearer", credentials="dewey-dev-token")
    bad = HTTPAuthorizationCredentials(scheme="Bearer", credentials="wrong-token")

    with authenticated_user_email_context("operator@example.com"):
        assert dependency(request, good) == "dewey-dev-token"
        assert current_authenticated_user_email() is None

    with pytest.raises(HTTPException) as missing_exc:
        with authenticated_user_email_context("operator@example.com"):
            dependency(request, None)
    assert missing_exc.value.status_code == 401
    assert missing_exc.value.detail == "Missing bearer token"
    assert current_authenticated_user_email() is None

    with pytest.raises(HTTPException) as invalid_exc:
        with authenticated_user_email_context("operator@example.com"):
            dependency(request, bad)
    assert invalid_exc.value.status_code == 401
    assert invalid_exc.value.detail == "Invalid bearer token"
    assert current_authenticated_user_email() is None


def test_require_ui_session_requires_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    request = SimpleNamespace(
        session={},
        app=SimpleNamespace(state=SimpleNamespace(settings=_settings())),
        state=SimpleNamespace(),
    )
    monkeypatch.setattr(
        auth_mod,
        "load_session_principal",
        lambda _request: SessionPrincipal(
            name=None,
            auth_mode="cognito",
            app_context={},
            user_sub="sub-1",
            email="user@example.com",
            cognito_groups=["dewey-readwrite"],
            roles=[Role.READ_WRITE.value],
        ),
    )
    with authenticated_user_email_context(None):
        profile = auth_mod.require_ui_session(request)
        assert profile["email"] == "user@example.com"
        assert profile["roles"] == [Role.READ_WRITE.value]
        assert current_authenticated_user_email() == "user@example.com"

    monkeypatch.setattr(auth_mod, "load_session_principal", lambda _request: None)
    with authenticated_user_email_context("operator@example.com"):
        with pytest.raises(HTTPException) as exc:
            auth_mod.require_ui_session(
                SimpleNamespace(
                    session={},
                    app=SimpleNamespace(state=SimpleNamespace(settings=_settings())),
                    state=SimpleNamespace(),
                )
            )
        assert current_authenticated_user_email() is None
    assert exc.value.status_code == 401
    assert exc.value.detail == "Login required"


def test_require_ui_admin_session_requires_admin_role(monkeypatch: pytest.MonkeyPatch) -> None:
    request = SimpleNamespace(
        session={},
        app=SimpleNamespace(state=SimpleNamespace(settings=_settings())),
        state=SimpleNamespace(),
    )
    monkeypatch.setattr(
        auth_mod,
        "load_session_principal",
        lambda _request: SessionPrincipal(
            name=None,
            auth_mode="cognito",
            app_context={},
            user_sub="sub-1",
            email="user@example.com",
            cognito_groups=["platform-admin"],
            roles=[Role.ADMIN.value],
        ),
    )
    with authenticated_user_email_context(None):
        assert auth_mod.require_ui_admin_session(request)["email"] == "user@example.com"
        assert current_authenticated_user_email() == "user@example.com"

    monkeypatch.setattr(
        auth_mod,
        "load_session_principal",
        lambda _request: SessionPrincipal(
            name=None,
            auth_mode="cognito",
            app_context={},
            user_sub="sub-1",
            email="user@example.com",
            cognito_groups=["dewey-readwrite"],
            roles=[Role.READ_WRITE.value],
        ),
    )
    with authenticated_user_email_context(None):
        with pytest.raises(HTTPException) as exc:
            auth_mod.require_ui_admin_session(
                SimpleNamespace(
                    session={},
                    app=SimpleNamespace(state=SimpleNamespace(settings=_settings())),
                    state=SimpleNamespace(),
                )
            )
        assert current_authenticated_user_email() == "user@example.com"
    assert exc.value.status_code == 403


def test_resolve_operator_principal_accepts_allowed_email_domain():
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=_settings())))
    profile = auth_mod.resolve_operator_principal(
        _verified_login("operator@staff.example.invalid"), request
    )
    principal = SessionPrincipal(**profile.context["principal"])
    assert principal.email == "operator@staff.example.invalid"
    assert principal.roles == [Role.READ_ONLY.value]
    assert principal.app_context["verified_email"] is True


def test_verified_token_without_email_proof_cannot_claim_verified_address():
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=_settings())))
    profile = auth_mod.resolve_operator_principal(
        _verified_login("operator@staff.example.invalid", verified=False), request
    )
    assert profile.context["principal"]["app_context"]["verified_email"] is False


def test_resolve_operator_principal_rejects_disallowed_email_domain():
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=_settings())))
    with pytest.raises(auth_mod.LoginError, match="account|domain"):
        auth_mod.resolve_operator_principal(_verified_login("operator@outside.invalid"), request)
