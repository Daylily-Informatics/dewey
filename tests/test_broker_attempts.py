"""Dewey keeps simultaneous Login attempts independent in the same browser."""

from copy import copy
from time import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner

from dewey_service import auth, recipient_identity, staff_session
from dewey_service.app import create_app
from dewey_service.browser_identity import ATTEMPT_PREFIX, LOGOUT_GENERATION
from dewey_service.registry_access import OPERATION_TEMPLATE
from dewey_service.settings import Settings
from tests.conftest import explicit_application_settings
from tests.support.auth_flow import complete_direct
from tests.test_recipient_identity_contract import binding, staff_membership

CALLBACK = "/auth/daylily/callback"
SESSION = "__Host-dewey_session"
INVALID = "/auth/error?reason=invalid_state"
DENIED = "/auth/error?reason=not_authorized"


@pytest.fixture
def browser(monkeypatch, fake_service):
    settings = Settings(
        **explicit_application_settings(),
        api_bearer_token="token-123",
        session_secret_key="fixture-signing-secret",
        auth_mode="external_broker",
        external_broker_service_id="dewey",
        external_broker_login_url="https://login.example.test/auth/login",
        external_broker_share_login_url="https://login.example.test/auth/share",
        external_broker_handoff_exchange_url="https://login.example.test/auth/handoff/consume",
        external_broker_service_token="fixture-service-credential",
        external_broker_callback_url="https://localhost" + CALLBACK,
        external_broker_logout_url="https://login.example.test/auth/logout",
    )
    grants, children, exchanged, revoked = {}, {}, [], []
    membership = staff_membership()

    async def exchange(*, settings, code):
        exchanged.append(code)
        if code == "denied":
            raise auth.LoginError("not_authorized", "Denied", status_code=403)
        if code == "unavailable":
            raise HTTPException(503, "Login is unavailable")
        recipient = code == "recipient"
        subject = "other" if code == "different" else "operator"
        proof = binding(
            recipient_only=recipient,
            canonical_user_id=subject,
            grant_id="grant-" + code,
            email=subject + "@staff.example.invalid",
        )
        grants[proof["grant_id"]] = proof
        payload = {
            "recipient_identity": proof,
            "user": {
                "email": proof["email"],
                "email_verified": True,
                "verification_state": "verified",
                "canonical_user_id": subject,
                "groups": ["daylily:global-admin"],
            },
        }
        if not recipient:
            payload["user"].update(membership)
            payload["user"]["service_entitlements"] = [{"service": "dewey", "roles": ["admin"]}]
            child = {
                "service": "dewey",
                "child_id": "child-" + code,
                "subject": subject,
                "expires_at": int(time()) + 1800,
            }
            payload["staff_session"] = child
            children[child["child_id"]] = child
        if code == "buyer":
            payload["access_purpose"] = "commercial_buyer"
        return payload

    def operation(settings, field, body):
        request = body["session"]
        child = children[request["child_id"]]
        if request["action"] == "revoke":
            revoked.append(child["child_id"])
            return httpx.Response(200, json={"child_id": child["child_id"], "status": "revoked"})
        return httpx.Response(200, json={"staff_session": child})

    monkeypatch.setattr(auth, "exchange_external_broker_handoff", exchange)
    monkeypatch.setattr(staff_session, "registered_request", operation)
    monkeypatch.setattr(
        recipient_identity,
        "verify_recipient_binding",
        lambda settings, grant_id, revision: grants[grant_id],
    )
    monkeypatch.setattr(
        recipient_identity,
        "revoke_recipient_identity",
        lambda settings, grant_id, revision: revoked.append(grant_id),
    )
    app = create_app(settings=settings, service=fake_service)
    with TestClient(
        app,
        base_url=settings.share_application_origin,
        client=(settings.share_trusted_proxy_peer, 4200),
        follow_redirects=False,
    ) as http:
        yield SimpleNamespace(
            http=http,
            private={settings.share_ingress_assertion_header: settings.share_ingress_assertion},
            public={
                settings.share_public_ingress_assertion_header: settings.share_public_ingress_assertion
            },
            exchanged=exchanged,
            revoked=revoked,
            signin_failures=fake_service.share_signin_failures,
            bindings=lambda: [
                row.json_addl
                for row in fake_service.backend.instances.get(OPERATION_TEMPLATE, [])
                if row.json_addl.get("operation") == "browser_session_binding"
            ],
        )


def starts(browser, *targets, public=False):
    # Construct all requests before any response. They carry the same initial cookies.
    requests = [
        browser.http.build_request(
            "GET",
            "/auth/login",
            params={"next": target},
            headers=browser.public if public else browser.private,
        )
        for target in targets
    ]
    result = []
    for request in requests:
        response = browser.http.send(request)
        assert response.status_code == 303
        redirect = urlsplit(response.headers["location"])
        params = parse_qs(redirect.query)
        (cookie,) = [c for c in response.cookies.jar if c.name.startswith(ATTEMPT_PREFIX)]
        result.append(
            SimpleNamespace(
                state=params["state"][0],
                destination=params["next"][0],
                route=redirect.path,
                cookie=copy(cookie),
                header=response.headers["set-cookie"],
            )
        )
    return result


def finish(browser, attempt, code, *, public=False):
    return browser.http.get(
        CALLBACK,
        params={"state": attempt.state, "code": code},
        headers=browser.public if public else browser.private,
    )


@pytest.mark.parametrize("older_last", [True, False])
def test_add_and_library_can_finish_in_either_order(browser, older_last):
    b = browser
    first, second = starts(b, "/add", "/ui")
    assert first.state != second.state and first.cookie.name != second.cookie.name
    assert first.state not in first.cookie.name
    assert all(
        attr in first.header
        for attr in ("Secure", "HttpOnly", "SameSite=lax", "Max-Age=600", "Path=/")
    )
    assert "Domain=" not in first.header and "__Host-dewey_flow" not in b.http.cookies
    order = [(first, "add", "/add"), (second, "library", "/ui")]
    if older_last:
        order.reverse()
    for index, (attempt, code, target) in enumerate(order):
        assert finish(b, attempt, code).headers["location"] == target
        assert attempt.cookie.name not in b.http.cookies
        if index == 0:
            assert order[1][0].cookie.name in b.http.cookies
        assert b.http.get("/ui", headers=b.private).status_code == 200
    assert b.exchanged == [step[1] for step in order]
    assert [x["status"] for x in b.bindings()] == ["revoked", "active"]
    assert b.http.get("/ui", headers=b.private).status_code == 200
    assert finish(b, second, "late").headers["location"] == INVALID
    assert b.exchanged == [step[1] for step in order]
    assert b.http.get("/ui", headers=b.private).status_code == 200


@pytest.mark.parametrize(
    "failure", ["denied", "different", "buyer", "recipient", "unavailable", ""]
)
def test_bad_late_callback_keeps_good_session_preview_and_sibling_attempt(browser, failure):
    b = browser
    live, late, pending = starts(b, "/ui", "/add", "/literature")
    assert finish(b, live, "live").headers["location"] == "/ui"
    active = b.http.cookies[SESSION]
    rejected = finish(b, late, failure)
    if failure == "unavailable":
        assert rejected.status_code == 503
    else:
        assert rejected.headers["location"] == (
            DENIED if failure else "/auth/error?reason=missing_code"
        )
    assert b.http.cookies[SESSION] == active and not b.revoked
    assert [x["status"] for x in b.bindings()] == ["active"]
    assert late.cookie.name not in b.http.cookies
    assert pending.cookie.name in b.http.cookies
    assert b.http.get("/ui", headers=b.private).status_code == 200
    assert finish(b, pending, "next").headers["location"] == "/literature"


def test_tampered_swapped_expired_or_ambiguous_state_cannot_consume_a_sibling(browser, monkeypatch):
    b = browser
    with monkeypatch.context() as patch:
        patch.setattr(TimestampSigner, "get_timestamp", lambda self: int(time()) - 601)
        (expired,) = starts(b, "/ui")
    first, second = starts(b, "/ui", "/add")
    assert finish(b, expired, "expired").headers["location"] == INVALID
    invalid = copy(first.cookie)
    for value in ("broken", second.cookie.value):
        invalid.value = value
        b.http.cookies.jar.set_cookie(invalid)
        assert finish(b, first, "invalid").headers["location"] == INVALID
    duplicate = b.http.get(
        CALLBACK,
        params={"state": [first.state, second.state], "code": "duplicate"},
        headers=b.private,
    )
    assert duplicate.headers["location"] == INVALID
    assert b.exchanged == [] and second.cookie.name in b.http.cookies
    assert finish(b, second, "valid").headers["location"] == "/add"
    assert b.http.get("/auth/callback?state=wrong&code=late", headers=b.private).status_code == 403
    assert b.http.get("/ui", headers=b.private).status_code == 200


def test_public_recipient_and_staff_intent_remain_separate(browser):
    b = browser
    (staff,) = starts(b, "/add")
    share, wrong = starts(b, "/fetch/example?view=detail", "/admin", public=True)
    assert staff.route == "/auth/login" and share.route == wrong.route == "/auth/share"
    assert wrong.destination == "/"
    assert finish(b, wrong, "staff", public=True).headers["location"] == DENIED
    assert b.signin_failures == [wrong.destination]
    assert (
        finish(b, share, "recipient", public=True).headers["location"]
        == "/fetch/example?view=detail"
    )
    active = b.http.cookies[SESSION]
    assert finish(b, staff, "late-staff").headers["location"] == DENIED
    assert b.signin_failures == [wrong.destination]
    assert b.http.cookies[SESSION] == active
    assert b.http.get("/ui", headers=b.private).status_code == 403
    (pending,) = starts(b, "/recipient/account", public=True)
    logout = b.http.post("/auth/logout", headers=b.public)
    assert logout.status_code == 303 and b.revoked == ["grant-recipient"]
    assert pending.cookie.name not in b.http.cookies and SESSION not in b.http.cookies


def test_logout_revokes_only_current_child_and_invalidates_delayed_attempt_responses(browser):
    b = browser
    live, pending, delayed = starts(b, "/ui", "/add", "/literature")
    assert finish(b, live, "live").status_code == 303
    b.http.cookies.jar.clear(delayed.cookie.domain, delayed.cookie.path, delayed.cookie.name)
    assert b.http.get("/auth/logout", headers=b.private).status_code == 200
    assert pending.cookie.name in b.http.cookies
    logout = b.http.post("/auth/logout", headers={**b.private, "Origin": "https://localhost"})
    assert logout.headers["location"] == "/signed-out" and b.revoked == ["child-live"]
    assert SESSION not in b.http.cookies and pending.cookie.name not in b.http.cookies
    assert LOGOUT_GENERATION in b.http.cookies
    b.http.cookies.jar.set_cookie(delayed.cookie)
    assert finish(b, delayed, "after-logout").headers["location"] == INVALID
    assert b.exchanged == ["live"] and [x["status"] for x in b.bindings()] == ["revoked"]
    (new,) = starts(b, "/add")
    assert finish(b, new, "new").headers["location"] == "/add"


def test_staff_attempt_cannot_be_used_on_public_listener_or_redirect_off_site(browser):
    b = browser
    attempt, *unsafe = starts(b, "/ui", "//example.test/", "/%2Foutside", "/%5Coutside")
    assert finish(b, attempt, "public", public=True).headers["location"] == DENIED
    assert not b.exchanged
    assert all(start.destination == "/ui" for start in unsafe)
    assert finish(b, unsafe[0], "safe").headers["location"] == "/ui"


def test_recipient_logout_cancels_pending_attempts_even_when_grant_revocation_needs_retry(
    browser, monkeypatch
):
    b = browser
    (pending,) = starts(b, "/recipient/account", public=True)
    assert b.http.post("/auth/logout", headers=b.public).status_code == 303
    assert pending.cookie.name not in b.http.cookies
    share, pending = starts(b, "/recipient/account", "/fetch/example", public=True)
    assert finish(b, share, "recipient", public=True).status_code == 303

    def unavailable(*args, **kwargs):
        raise HTTPException(503, "Revocation unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(recipient_identity, "revoke_recipient_identity", unavailable)
        failed = b.http.post("/auth/logout", headers=b.public)
    assert failed.status_code == 503 and pending.cookie.name not in b.http.cookies
    assert finish(b, pending, "late", public=True).headers["location"] == INVALID
    assert b.http.post("/auth/logout", headers=b.public).status_code == 303
    assert b.revoked == ["grant-recipient"] and SESSION not in b.http.cookies


def test_native_invalid_callback_preserves_the_existing_session(client, monkeypatch):
    complete_direct(
        monkeypatch,
        client,
        "operator@staff.example.invalid",
        "staff",
        "Operator",
        ["dewey-readwrite"],
    )
    response = client.get("/auth/callback?state=late&code=late", follow_redirects=False)
    assert response.headers["location"] == INVALID
    assert client.get("/ui", follow_redirects=False).status_code == 200
