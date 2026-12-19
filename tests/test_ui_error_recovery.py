"""Account-switch recovery without widening access or changing API errors."""

from html import escape

import pytest
from fastapi import HTTPException

from dewey_service.literature import LiteratureUnavailableError
from dewey_service.recipient_identity import IdentityRequestRejected
from dewey_service.service import DeweyNotFoundError
from dewey_service.staff_session import StaffSessionEnded


def _reject_binding(monkeypatch, *, recipient_only=False, broker_status=None):
    profile = {
        "email": "user@example.test",
        "sub": "user-fixture",
        "recipient_only": recipient_only,
        "identity_grant_id": "browser-grant",
        "identity_revision": 1,
    }

    def load(request):
        if not recipient_only and broker_status is None:
            raise StaffSessionEnded()
        return profile

    monkeypatch.setattr("dewey_service.auth._load_ui_profile", load)

    def reject(*args, **kwargs):
        if broker_status == 503:
            raise HTTPException(503, "Current recipient identity is unavailable")
        raise IdentityRequestRejected(broker_status or 401)

    monkeypatch.setattr("dewey_service.recipient_identity.verify_recipient_binding", reject)


@pytest.mark.parametrize(
    "page,target",
    [
        ("/", "/login?next=%2F"),
        ("/ui", "/login?next=%2Fui"),
        ("/add?private=discard", "/login?next=%2Fadd"),
        ("/literature?query=private", "/login?next=%2Fliterature"),
        ("/admin", "/login"),
        ("/records/%5Cother", "/login"),
    ],
)
def test_staff_binding_rejection_offers_direct_sign_in(client, monkeypatch, page, target):
    _reject_binding(monkeypatch)
    response = client.get(page, headers={"Accept": "text/html"}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == target
    assert response.headers["referrer-policy"] == "no-referrer"
    login = client.get(target)
    assert login.status_code == 200
    assert 'href="/auth/login' in login.text
    assert "/auth/logout" not in login.text
    assert client.get("/static/console.css", follow_redirects=False).status_code == 200


@pytest.mark.parametrize("broker_status,expected", [(401, 503), (403, 403), (422, 503), (503, 503)])
def test_staff_denial_or_outage_is_not_an_expiry(client, monkeypatch, broker_status, expected):
    _reject_binding(monkeypatch, broker_status=broker_status)
    response = client.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert response.status_code == expected
    assert "location" not in response.headers


@pytest.mark.parametrize(
    "method,page,recipient_only,headers",
    [
        ("GET", "/", True, {"Accept": "text/html"}),
        ("GET", "/add", True, {"Accept": "text/html"}),
        ("GET", "/fetch/example", False, {"Accept": "text/html"}),
        ("GET", "/api/v1/me/preferences", False, {"Accept": "text/html"}),
        ("GET", "/ui", False, {"Authorization": "Bearer fixture", "Accept": "text/html"}),
        ("GET", "/add", False, {"Accept": "application/json"}),
        ("POST", "/ui/register", False, {"Accept": "text/html"}),
    ],
)
def test_binding_denial_does_not_redirect_other_clients(
    client, monkeypatch, method, page, recipient_only, headers
):
    _reject_binding(monkeypatch, recipient_only=recipient_only)
    response = client.request(method, page, headers=headers, follow_redirects=False)
    assert response.status_code == 401
    assert "location" not in response.headers
    if (
        page.startswith("/api/")
        or "Authorization" in headers
        or headers["Accept"] == "application/json"
    ):
        assert response.headers["content-type"].startswith("application/json")
        if "Authorization" not in headers:
            assert response.json()["detail"] == "staff_session_ended"


@pytest.mark.parametrize(
    "error,status_code,message",
    [
        (HTTPException(403, "No current recipient grant"), 403, "No current recipient grant"),
        (HTTPException(410, "Share expired"), 410, "Share expired"),
        (DeweyNotFoundError("Share missing"), 404, "Share missing"),
        (LiteratureUnavailableError("Literature unavailable"), 503, "Literature unavailable"),
        (HTTPException(403, '<script>alert("x")</script>'), 403, '<script>alert("x")</script>'),
    ],
)
def test_standalone_errors_offer_logout_and_preserve_api_errors(
    client, error, status_code, message, monkeypatch
):
    from tests.support.auth_flow import complete_direct

    complete_direct(
        monkeypatch,
        client,
        "operator@staff.example.invalid",
        "sub-1",
        "Fixture Operator",
        ["dewey-readwrite"],
    )

    def fail():
        raise error

    client.app.add_api_route("/recovery-fixture", fail)
    client.app.add_api_route("/api/recovery-fixture", fail)
    response = client.get("/recovery-fixture", headers={"Accept": "text/html"})
    assert response.status_code == status_code
    assert escape(message) in response.text
    assert "<script>" not in response.text
    assert 'href="https://localhost/auth/logout"' in response.text
    assert "Log out of Dewey / switch accounts" in response.text

    api = client.get("/api/recovery-fixture", headers={"Accept": "text/html"})
    assert api.status_code == status_code
    assert api.json() == {"detail": message}


@pytest.mark.parametrize("recipient_only,path", [(True, "/ui"), (False, "/admin")])
def test_browser_middleware_denials_offer_logout(client, monkeypatch, recipient_only, path):
    monkeypatch.setattr(
        "dewey_service.auth._load_ui_profile",
        lambda request: {
            "sub": "account-fixture",
            "email": "recipient@example.test",
            "roles": ["READ_ONLY"],
            "groups": [],
            "recipient_only": recipient_only,
        },
    )
    browser = client.get(path, headers={"Accept": "text/html"})
    assert browser.status_code == 403
    assert 'href="https://localhost/auth/logout"' in browser.text
    machine = client.get(path)
    assert machine.status_code == 403
    assert machine.headers["content-type"].startswith("application/json")


def test_share_boundary_browser_denial_preserves_status_and_headers(client):
    del client.headers[client.app.state.settings.share_ingress_assertion_header]
    response = client.get("/fetch/fixture", headers={"Accept": "text/html"}, follow_redirects=False)
    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"
    assert "Verified Dewey ingress is required" in response.text
    assert 'href="https://localhost/auth/logout"' in response.text


def test_authentication_error_offers_existing_logout_route(client):
    response = client.get("/auth/error?reason=not_authorized")
    assert response.status_code == 403
    assert 'href="/auth/logout"' in response.text
    assert "Log out of Dewey / switch accounts" in response.text
