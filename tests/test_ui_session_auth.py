from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from dewey_service.app import create_app
from dewey_service.browser_identity import build_web_session_config
from dewey_service.settings import Settings
from tests.conftest import explicit_application_settings
from tests.support.auth_flow import complete_direct
from tests.test_recipient_identity_contract import binding, staff_membership


def _set_explicit_config_path(monkeypatch, tmp_path) -> None:
    config_path = tmp_path / "dewey-config-test.yaml"
    monkeypatch.setenv("DEWEY_CONFIG", str(config_path))


def _login_user(
    monkeypatch,
    client,
    *,
    email: str = "operator@staff.example.invalid",
    sub: str = "sub-1",
    name: str = "Operator Example",
    groups: list[str] | None = None,
) -> None:
    callback = complete_direct(monkeypatch, client, email, sub, name, groups or ["dewey-readwrite"])
    assert callback.status_code == 303
    assert callback.headers["location"] == "/ui"


def test_html_login_redirect_preserves_next_path(client) -> None:
    response = client.get("/ui", headers={"accept": "text/html"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=%2Fui"

    login_page = client.get(response.headers["location"])
    assert login_page.status_code == 200
    assert 'href="/auth/login?next=%2Fui"' in login_page.text
    assert "Continue with DAYLILY Login" in login_page.text
    assert "Continue through the shared DAYLILY login" in login_page.text
    assert "Sign In with Cognito" not in login_page.text


def test_root_redirects_to_login_page(client) -> None:
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=/"


def test_root_redirects_authenticated_session_to_ui(monkeypatch, client) -> None:
    _login_user(monkeypatch, client)

    response = client.get("/", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/ui"


def test_ui_requires_session_login(client) -> None:
    response = client.get("/ui", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=%2Fui"
    assert 'data-section="Library"' not in response.text


def test_cognito_callback_sets_session(monkeypatch, client) -> None:
    _login_user(monkeypatch, client)

    ui = client.get("/ui")
    assert ui.status_code == 200
    assert 'data-section="Library"' in ui.text
    assert 'data-admin="false"' in ui.text
    assert 'href="/add"' in ui.text
    assert "/admin" not in ui.text


def test_cognito_callback_rejects_disallowed_email_domain(monkeypatch, client) -> None:
    callback = complete_direct(
        monkeypatch,
        client,
        "operator@outside.invalid",
        "sub-1",
        "Operator Example",
        ["dewey-readwrite"],
    )

    assert callback.status_code in {302, 303}
    assert callback.headers["location"] == "/auth/error?reason=not_authorized"


@pytest.mark.parametrize(
    "params",
    [
        {"code": "code-1"},
        {"code": "code-1", "state": "wrong-state"},
    ],
)
def test_cognito_callback_rejects_missing_or_invalid_state(monkeypatch, client, params) -> None:
    response = client.get("/auth/callback", params=params, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/auth/error?reason=invalid_state"


def test_auth_error_page_renders(client) -> None:
    response = client.get("/auth/error", params={"reason": "invalid_state"})

    assert response.status_code == 403
    assert "Sign-in was blocked" in response.text


def test_auth_error_page_renders_human_readable_logout_misconfiguration(client) -> None:
    response = client.get(
        "/auth/error",
        params={"reason": "cognito_logout_misconfigured"},
    )

    assert response.status_code == 403
    assert "Dewey cleared your local session" in response.text


def test_auth_login_redirects_to_local_auth_error_when_cognito_is_misconfigured(
    monkeypatch, client
) -> None:
    monkeypatch.setattr(
        "dewey_service.app.start_browser_login",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("callback mismatch")),
    )

    response = client.get("/auth/login?next=/ui", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/auth/error?reason=cognito_sign_in_misconfigured"


def test_session_expiration_returns_to_login(monkeypatch, client, test_settings) -> None:
    _login_user(monkeypatch, client)

    stale_config = build_web_session_config(
        settings=test_settings.model_copy(
            update={"share_session_generation": "expired-generation"}
        ),
        server_instance_id="restart-2",
    )
    client.app.state.web_session_config = stale_config

    response = client.get("/ui", headers={"accept": "text/html"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=%2Fui"
    assert 'data-section="Library"' not in response.text


def test_dashboard_quick_register_infers_artifact_type_for_local_file(
    monkeypatch, client, fake_service
) -> None:
    _login_user(monkeypatch, client)

    response = client.post(
        "/ui/register",
        data={"artifact_type": "n/a", "artifact_tags": "tumor urgent"},
        files=[("file_data", ("sample.vcf.gz", b"##fileformat=VCF", "application/gzip"))],
    )

    assert response.status_code == 200
    assert "Registered sample.vcf.gz as vcf." in response.text
    artifact = next(iter(fake_service.artifacts.values()))
    assert artifact["artifact_type"] == "vcf"
    assert artifact["metadata"]["tags"] == ["tumor", "urgent"]

    ui = client.get("/ui")
    assert ui.status_code == 200
    assert 'data-section="Library"' in ui.text
    record = client.get(f"/records/{artifact['artifact_euid']}")
    assert record.status_code == 200
    assert 'data-section="Record"' in record.text
    assert f'data-euid="{artifact["artifact_euid"]}"' in record.text


def test_dashboard_quick_register_imports_public_url(monkeypatch, client, fake_service) -> None:
    _login_user(monkeypatch, client)

    response = client.post(
        "/ui/register",
        data={
            "artifact_type": "n/a",
            "source_url": "https://example.com/results/report.pdf",
        },
    )

    assert response.status_code == 200
    assert "Imported https://example.com/results/report.pdf as pdf." in response.text
    artifact = next(iter(fake_service.artifacts.values()))
    assert artifact["artifact_type"] == "pdf"
    assert artifact["import_mode"] == "copy"
    assert artifact["source_uri"] == "https://example.com/results/report.pdf"


def test_dashboard_quick_register_references_s3_uri(monkeypatch, client, fake_service) -> None:
    _login_user(monkeypatch, client)

    response = client.post(
        "/ui/register",
        data={
            "artifact_type": "n/a",
            "source_s3_uri": "s3://demo-bucket/path/sample.bam",
        },
    )

    assert response.status_code == 200
    assert "Registered s3://demo-bucket/path/sample.bam as bam." in response.text
    artifact = next(iter(fake_service.artifacts.values()))
    assert artifact["artifact_type"] == "bam"
    assert artifact["import_mode"] == "reference"
    assert artifact["storage_uri"] == "s3://demo-bucket/path/sample.bam"


def test_admin_session_exposes_admin_tab_and_page(monkeypatch, tmp_path, client) -> None:
    _set_explicit_config_path(monkeypatch, tmp_path)
    _login_user(monkeypatch, client, groups=["platform-admin"])

    ui = client.get("/ui")
    assert ui.status_code == 200
    assert "/admin" in ui.text
    header = ui.text.split("</header>", 1)[0]
    assert 'href="/account" title="Account settings">operator@staff.example.invalid</a>' in header
    assert '<form method="post" action="/auth/logout">' in header
    assert '<button type="submit">Log out</button>' in header

    admin = client.get("/admin")
    assert admin.status_code == 200
    assert 'data-section="Admin"' in admin.text
    assert 'data-admin="true"' in admin.text


def test_logout_clears_session_and_redirects_to_cognito(monkeypatch, client, test_settings) -> None:
    _login_user(monkeypatch, client)

    logout = client.post("/auth/logout", follow_redirects=False)
    assert logout.status_code == 303

    parsed = urlparse(logout.headers["location"])
    params = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "dewey-auth.example.com"
    assert parsed.path == "/logout"
    assert params["client_id"] == [test_settings.cognito_app_client_id]
    assert params["redirect_uri"] == [test_settings.cognito_redirect_uri.rstrip("/")]
    assert params["response_type"] == ["code"]
    assert params["state"][0]

    ui = client.get("/ui", follow_redirects=False)
    assert ui.status_code == 303
    assert ui.headers["location"] == "/login?next=%2Fui"


def test_logout_get_clears_session_and_redirects_to_cognito(
    monkeypatch, client, test_settings
) -> None:
    _login_user(monkeypatch, client)

    logout = client.get("/auth/logout", follow_redirects=False)
    assert logout.status_code == 303

    parsed = urlparse(logout.headers["location"])
    params = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "dewey-auth.example.com"
    assert parsed.path == "/logout"
    assert params["client_id"] == [test_settings.cognito_app_client_id]
    assert params["redirect_uri"] == [test_settings.cognito_redirect_uri.rstrip("/")]
    assert params["response_type"] == ["code"]


def test_plain_logout_post_clears_session_and_redirects_to_cognito(
    monkeypatch, client, test_settings
) -> None:
    _login_user(monkeypatch, client)

    logout = client.post("/logout", follow_redirects=False)
    assert logout.status_code == 303

    parsed = urlparse(logout.headers["location"])
    params = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "dewey-auth.example.com"
    assert parsed.path == "/logout"
    assert params["client_id"] == [test_settings.cognito_app_client_id]
    assert params["redirect_uri"] == [test_settings.cognito_redirect_uri.rstrip("/")]


def test_plain_logout_get_alias_redirects_to_canonical_auth_logout(client) -> None:
    logout = client.get("/logout", follow_redirects=False)
    assert logout.status_code == 303
    assert logout.headers["location"] == "/auth/logout"


def test_logout_redirects_to_local_auth_error_when_cognito_is_misconfigured(
    monkeypatch, client
) -> None:
    _login_user(monkeypatch, client)
    monkeypatch.setattr(
        "dewey_service.app.build_cognito_logout_url",
        lambda **_kwargs: (_ for _ in ()).throw(ValueError("logout mismatch")),
    )

    logout = client.post("/auth/logout", follow_redirects=False)

    assert logout.status_code == 303
    assert logout.headers["location"] == "/auth/error?reason=cognito_logout_misconfigured"


def test_two_browsers_can_keep_distinct_authenticated_sessions(monkeypatch, client) -> None:
    _login_user(
        monkeypatch,
        client,
        email="operator-a@staff.example.invalid",
        sub="sub-a",
        name="Operator A",
    )

    settings = client.app.state.settings
    with TestClient(
        client.app,
        base_url=settings.share_application_origin,
        client=(settings.share_trusted_proxy_peer, 4301),
        headers={settings.share_ingress_assertion_header: settings.share_ingress_assertion},
    ) as other_client:
        _login_user(
            monkeypatch,
            other_client,
            email="operator-b@staff.example.invalid",
            sub="sub-b",
            name="Operator B",
        )

        ui_a = client.get("/ui")
        ui_b = other_client.get("/ui")

        assert ui_a.status_code == 200
        assert ui_b.status_code == 200
        assert ">operator-a@staff.example.invalid</a>" in ui_a.text
        assert "operator-b@staff.example.invalid" not in ui_a.text
        assert ">operator-b@staff.example.invalid</a>" in ui_b.text
        assert "operator-a@staff.example.invalid" not in ui_b.text


def test_logout_from_one_browser_does_not_clear_the_other(monkeypatch, client) -> None:
    _login_user(
        monkeypatch,
        client,
        email="shared@staff.example.invalid",
        sub="sub-shared",
        name="Shared Operator",
    )

    settings = client.app.state.settings
    with TestClient(
        client.app,
        base_url=settings.share_application_origin,
        client=(settings.share_trusted_proxy_peer, 4301),
        headers={settings.share_ingress_assertion_header: settings.share_ingress_assertion},
    ) as other_client:
        _login_user(
            monkeypatch,
            other_client,
            email="shared@staff.example.invalid",
            sub="sub-shared",
            name="Shared Operator",
        )

        logout = client.post("/auth/logout", follow_redirects=False)
        assert logout.status_code == 303

        signed_out = client.get("/ui", follow_redirects=False)
        assert signed_out.status_code == 303
        assert signed_out.headers["location"] == "/login?next=%2Fui"
        ui_other = other_client.get("/ui")
        assert ui_other.status_code == 200
        assert "shared@staff.example.invalid" in ui_other.text


def _login_child(monkeypatch, identity):
    child = {
        "child_id": "fixture-dewey-session",
        "service": "dewey",
        "subject": identity["canonical_user_id"],
        "expires_at": int(datetime.fromisoformat(identity["expires_at"]).timestamp()),
    }
    requests, failures = [], []

    def send(settings, field, body):
        assert field == "external_broker_handoff_exchange_url"
        operation = body["session"]
        requests.append(operation)
        if failures:
            return failures.pop(0)
        if operation["action"] == "revoke":
            return httpx.Response(200, json={"child_id": child["child_id"], "status": "revoked"})
        return httpx.Response(200, json={"staff_session": child})

    monkeypatch.setattr("dewey_service.staff_session.registered_request", send)
    return child, requests, failures


@pytest.mark.parametrize("retry", [False, True])
def test_external_broker_login_sets_admin_session(
    monkeypatch, tmp_path, fake_service, retry
) -> None:
    _set_explicit_config_path(monkeypatch, tmp_path)
    settings = Settings(
        **explicit_application_settings(),
        api_bearer_token="token-123",
        session_secret_key="session-secret",
        auth_mode="external_broker",
        external_broker_service_id="dewey",
        external_broker_login_url="https://dev.login.staff.example.invalid:8916/login",
        external_broker_handoff_exchange_url="https://dev.login.staff.example.invalid:8916/api/handoff/exchange",
        external_broker_service_token="dewey-service-token",
        external_broker_callback_url="https://localhost:8914/auth/daylily/callback",
        external_broker_logout_url="https://dev.login.staff.example.invalid:8916/logout",
    )

    identity = {
        "grant_id": "internal-browser-grant",
        "revision": 1,
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "kind": "browser",
        "active": True,
        "audience": "dewey",
        "canonical_user_id": "user-johnm",
        "email": "owner@staff.example.invalid",
        "provider_subject": "internal-admin",
        "recipient_only": False,
        "email_verified": True,
    }
    monkeypatch.setattr(
        "dewey_service.recipient_identity.verify_recipient_binding",
        lambda *args, **kwargs: identity,
    )

    revoked = []
    monkeypatch.setattr(
        "dewey_service.recipient_identity.revoke_recipient_identity",
        lambda _, **kwargs: revoked.append(kwargs),
    )
    child, operations, failures = _login_child(monkeypatch, identity)
    membership = staff_membership()

    async def _exchange(*_args, **_kwargs):
        return {
            "recipient_identity": identity,
            "staff_session": child,
            "user": {
                **membership,
                "email_verified": True,
                "verification_state": "verified",
                "email": "owner@staff.example.invalid",
                "canonical_user_id": "user-johnm",
                "display_name": "John M",
                "groups": ["daylily:global-admin"],
                "service_entitlements": [
                    {"service": "dewey", "roles": ["admin"]},
                ],
            },
        }

    monkeypatch.setattr("dewey_service.auth.exchange_external_broker_handoff", _exchange)
    app = create_app(settings=settings, service=fake_service)
    with TestClient(
        app,
        base_url="https://localhost:8914",
        client=(settings.share_trusted_proxy_peer, 4300),
        headers={settings.share_ingress_assertion_header: settings.share_ingress_assertion},
    ) as broker_client:
        login = broker_client.get("/auth/login?next=/admin", follow_redirects=False)
        assert login.status_code == 303
        parsed = urlparse(login.headers["location"])
        params = parse_qs(parsed.query)
        assert parsed.netloc == "dev.login.staff.example.invalid:8916"
        assert params["service"] == ["dewey"]
        assert params["callback_url"] == ["https://localhost:8914/auth/daylily/callback"]

        callback = broker_client.get(
            "/auth/daylily/callback",
            params={"code": "handoff-1", "state": params["state"][0]},
            follow_redirects=False,
        )
        assert callback.status_code == 303
        assert callback.headers["location"] == "/admin"

        admin = broker_client.get("/admin")
        assert admin.status_code == 200, admin.text[:250]
        assert 'data-section="Admin"' in admin.text
        assert 'data-admin="true"' in admin.text

        confirmation = broker_client.get("/auth/logout", follow_redirects=False)
        assert confirmation.status_code == 200
        assert 'method="post" action="/auth/logout"' in confirmation.text
        assert broker_client.post("/auth/logout", follow_redirects=False).status_code == 403
        target = {"child_id": child["child_id"], "subject": identity["canonical_user_id"]}
        assert operations == [{"action": "introspect", **target}]
        origin = {"Origin": "https://localhost:8914"}
        if retry:
            failures.append(httpx.Response(503, json={"detail": "unavailable"}))
            failed = broker_client.post("/auth/logout", headers=origin, follow_redirects=False)
            assert failed.status_code == 503
            assert "Retry sign-out" in failed.text
            assert "Signed out of Dewey" not in failed.text
            assert "__Host-dewey_session" not in broker_client.cookies
            assert "Retry sign-out" in broker_client.get("/signed-out").text
            assert operations[-1] == {"action": "revoke", **target}
        logout = broker_client.post("/auth/logout", headers=origin, follow_redirects=False)
        assert logout.status_code == 303
        assert logout.headers["location"] == "/signed-out"
        assert revoked == []
        assert operations[-1] == {"action": "revoke", **target}
        signed_out = broker_client.get("/signed-out", follow_redirects=False)
        assert signed_out.status_code == 200
        assert "Signed out of Dewey" in signed_out.text
        assert 'href="/auth/login"' in signed_out.text
        assert "__Host-dewey_session" not in broker_client.cookies


def test_external_broker_login_next_root_reaches_ui(monkeypatch, tmp_path, fake_service) -> None:
    _set_explicit_config_path(monkeypatch, tmp_path)
    settings = Settings(
        **explicit_application_settings(),
        api_bearer_token="token-123",
        session_secret_key="session-secret",
        auth_mode="external_broker",
        external_broker_service_id="dewey",
        external_broker_login_url="https://dev.login.staff.example.invalid:8916/login",
        external_broker_handoff_exchange_url="https://dev.login.staff.example.invalid:8916/api/handoff/exchange",
        external_broker_service_token="dewey-service-token",
        external_broker_callback_url="https://localhost:8914/auth/daylily/callback",
        external_broker_logout_url="https://dev.login.staff.example.invalid:8916/logout",
    )

    identity = {
        "grant_id": "internal-browser-grant",
        "revision": 1,
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "kind": "browser",
        "active": True,
        "audience": "dewey",
        "canonical_user_id": "user-johnm",
        "email": "owner@staff.example.invalid",
        "provider_subject": "internal-admin",
        "recipient_only": False,
        "email_verified": True,
    }
    monkeypatch.setattr(
        "dewey_service.recipient_identity.verify_recipient_binding",
        lambda *args, **kwargs: identity,
    )
    child, operations, failures = _login_child(monkeypatch, identity)
    membership = staff_membership()

    async def _exchange(*_args, **_kwargs):
        return {
            "recipient_identity": identity,
            "staff_session": child,
            "user": {
                **membership,
                "email_verified": True,
                "verification_state": "verified",
                "email": "owner@staff.example.invalid",
                "canonical_user_id": "user-johnm",
                "display_name": "John M",
                "groups": ["daylily:global-admin"],
                "service_entitlements": [
                    {"service": "dewey", "roles": ["admin"]},
                ],
            },
        }

    monkeypatch.setattr("dewey_service.auth.exchange_external_broker_handoff", _exchange)
    app = create_app(settings=settings, service=fake_service)
    with TestClient(
        app,
        base_url="https://localhost:8914",
        client=(settings.share_trusted_proxy_peer, 4300),
        headers={settings.share_ingress_assertion_header: settings.share_ingress_assertion},
    ) as broker_client:
        login = broker_client.get("/auth/login?next=/", follow_redirects=False)
        assert login.status_code == 303
        state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]

        callback = broker_client.get(
            "/auth/daylily/callback",
            params={"code": "handoff-1", "state": state},
            follow_redirects=False,
        )
        assert callback.status_code == 303
        assert callback.headers["location"] == "/"

        root = broker_client.get("/", follow_redirects=False)
        assert root.status_code == 303
        assert root.headers["location"] == "/ui"

        ui = broker_client.get("/ui")
        assert ui.status_code == 200
        assert 'data-section="Library"' in ui.text
        explicit = broker_client.get(
            "/api/v1/me/preferences", headers={"Authorization": "Bearer unrecognized"}
        )
        assert explicit.status_code == 401
        assert [op["action"] for op in operations] == ["introspect", "introspect"]
        failures.extend(
            [
                httpx.Response(401, json={"detail": "Invalid service credential"}),
                httpx.Response(403, json={"detail": "staff_access_denied"}),
                httpx.Response(401, json={"detail": "staff_session_ended"}),
            ]
        )
        html = {"Accept": "text/html"}
        for expected in (503, 403):
            denied = broker_client.get("/ui", headers=html, follow_redirects=False)
            assert denied.status_code == expected and "location" not in denied.headers
            assert "__Host-dewey_session" in broker_client.cookies
        expired = broker_client.get("/add?private=drop", headers=html, follow_redirects=False)
        assert expired.status_code == 303 and expired.headers["location"] == "/login?next=%2Fadd"
        assert "__Host-dewey_session" not in broker_client.cookies
        assert all(op["action"] == "introspect" for op in operations)


def test_external_broker_callback_rejects_missing_roles(monkeypatch, fake_service) -> None:
    settings = Settings(
        **explicit_application_settings(),
        api_bearer_token="token-123",
        session_secret_key="session-secret",
        auth_mode="external_broker",
        external_broker_service_id="dewey",
        external_broker_login_url="https://dev.login.staff.example.invalid:8916/login",
        external_broker_handoff_exchange_url="https://dev.login.staff.example.invalid:8916/api/handoff/exchange",
        external_broker_service_token="dewey-service-token",
        external_broker_callback_url="https://localhost:8914/auth/daylily/callback",
        external_broker_logout_url="https://dev.login.staff.example.invalid:8916/logout",
    )

    identity = binding(
        recipient_only=False, email="viewer@staff.example.invalid", canonical_user_id="user-viewer"
    )
    child, operations, _ = _login_child(monkeypatch, identity)

    async def _exchange(*_args, **_kwargs):
        return {
            "recipient_identity": identity,
            "staff_session": child,
            "user": {
                **staff_membership(),
                "email_verified": True,
                "verification_state": "verified",
                "email": "viewer@staff.example.invalid",
                "canonical_user_id": "user-viewer",
                "groups": [],
                "service_entitlements": [{"service": "atlas", "roles": ["admin"]}],
            },
        }

    monkeypatch.setattr("dewey_service.auth.exchange_external_broker_handoff", _exchange)
    app = create_app(settings=settings, service=fake_service)
    with TestClient(
        app,
        base_url="https://localhost:8914",
        client=(settings.share_trusted_proxy_peer, 4300),
        headers={settings.share_ingress_assertion_header: settings.share_ingress_assertion},
    ) as broker_client:
        login = broker_client.get("/auth/login", follow_redirects=False)
        state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]
        callback = broker_client.get(
            "/auth/daylily/callback",
            params={"code": "handoff-1", "state": state},
            follow_redirects=False,
        )

    assert callback.status_code == 303
    assert callback.headers["location"] == "/auth/error?reason=not_authorized"
    assert "__Host-dewey_session" not in broker_client.cookies
    assert operations == []
