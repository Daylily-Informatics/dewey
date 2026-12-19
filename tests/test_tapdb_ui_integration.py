"""Dewey auth and TapDB 18 mount contract, using the installed GUI/DAG factories."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from starlette.requests import Request

from dewey_service.app import create_app
from dewey_service.dag_auth import dedicated_dag_actor
from dewey_service.integrations import tapdb_ui


def test_real_dag_v2_manifest_requires_scoped_auth_and_advertises_exact_paths(
    client, test_settings
):
    denied = client.get("/api/dag/manifest")
    assert denied.status_code == 401
    assert denied.json() == {"detail": "Sign in to Dewey on Tailscale"}
    assert (
        client.get("/api/dag/manifest", headers={"Authorization": "Bearer token-123"}).status_code
        == 403
    )
    token = "dewey_dag_native_reader_fixture"
    test_settings.dag_read_token_sha256 = hashlib.sha256(token.encode()).hexdigest()
    test_settings.dag_read_actor = "native-dag-reader-fixture"
    response = client.get("/api/dag/manifest", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["contract"] == "dag:v2"
    assert payload["service_id"] == "dewey"
    assert {item["path"] for item in payload["endpoints"]} == {
        "/api/dag/v2/object/{euid}",
        "/api/dag/v2/data",
        "/api/dag/v2/search",
    }
    assert payload["features"]["outbound_fetch"] is False
    # The new combined search routes are outside the existing read grant.
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/dag/combined/v1/capabilities", headers=headers).status_code == 403
    assert client.post("/api/dag/combined/v1/search", headers=headers, json={}).status_code == 403
    for path in ("/api/dag/data", "/api/dag/search", "/api/dag/external"):
        assert client.get(path, headers={"Authorization": f"Bearer {token}"}).status_code == 403


def test_actual_embedded_gui_rejects_anonymous_html_and_json(client):
    response = client.get("/tapdb/graph", follow_redirects=False)
    assert response.status_code == 303
    assert "/login" in response.headers["location"]
    response = client.get("/tapdb/api/graph", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"


def test_observability_uses_successful_mount_manifest(client):
    response = client.get("/obs_services", headers={"Authorization": "Bearer token-123"})
    assert response.status_code == 200
    payload = response.json()
    assert "tapdb.dag_v2" in payload["extensions"]
    assert "tapdb.dag_v1" not in payload["extensions"]
    assert payload["tapdb_dag_contract_version"] == "dag:v2"
    assert payload["dag_v2"]["service_id"] == "dewey"
    assert "external_payload.tapdb_graph" not in payload.get("external_ref_models", [])


@pytest.mark.parametrize("config_path", ["", "relative.yaml", "/missing/dewey-config.yaml"])
def test_missing_config_fails_startup(test_settings, fake_service, config_path):
    test_settings.tapdb_config_path = config_path
    with pytest.raises(RuntimeError, match="config"):
        create_app(settings=test_settings, service=fake_service)


def test_failed_dag_mount_is_fatal(monkeypatch, test_settings):
    app = FastAPI()
    monkeypatch.setattr(
        tapdb_ui,
        "mount_tapdb_dag_surfaces",
        lambda *a, **k: SimpleNamespace(
            mounted=False,
            reason="invalid_config",
            diagnostic="scope mismatch",
        ),
    )
    with pytest.raises(RuntimeError, match="DAG v2 unavailable.*scope mismatch"):
        tapdb_ui.mount_tapdb_surfaces(app, settings=test_settings)
    assert not any(getattr(route, "path", None) == "/tapdb" for route in app.routes)


def test_dag_session_auth_projects_stable_subject(monkeypatch, test_settings):
    import asyncio

    profile = {"service_principal": False, "profile": {"sub": "test-subject"}}
    monkeypatch.setattr(
        tapdb_ui,
        "require_session_or_api_auth",
        lambda settings: lambda request, credentials: profile,
    )
    dependency = tapdb_ui.build_dag_auth_dependency(test_settings)
    request = Request({"type": "http", "method": "GET", "path": "/api/dag/manifest", "headers": []})
    result = asyncio.run(dependency(request, None))
    assert result == {"sub": "test-subject"}
    profile["profile"] = {"email": "operator@example.test"}
    with pytest.raises(HTTPException):
        asyncio.run(dependency(request, None))


def test_dag_read_credential_is_limited_to_native_get_routes(test_settings, client):
    import asyncio

    token = "dewey_dag_test_only"
    test_settings.dag_read_token_sha256 = hashlib.sha256(token.encode()).hexdigest()
    test_settings.dag_read_actor = "dewey-dag-reader-test"
    test_settings.api_bearer_tokens = token
    assert token not in test_settings.api_tokens()
    dependency = tapdb_ui.build_dag_auth_dependency(test_settings)
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/dag/manifest",
            "headers": [],
            "app": client.app,
        }
    )
    # The native dependency consumes middleware admission, never a raw reader token.
    with pytest.raises(HTTPException) as denied:
        asyncio.run(dependency(request, credentials))
    assert denied.value.status_code == 401
    request.state.dag_reader = dedicated_dag_actor(request, test_settings, token)
    assert asyncio.run(dependency(request, credentials)) == {"username": "dewey-dag-reader-test"}
    with pytest.raises(HTTPException) as error:
        dedicated_dag_actor(request, test_settings, "dewey_dag_wrong")
    assert error.value.status_code == 401
    write_request = Request(
        {"type": "http", "method": "POST", "path": "/api/v1/objects", "headers": []}
    )
    with pytest.raises(HTTPException) as error:
        dedicated_dag_actor(write_request, test_settings, token)
    assert error.value.status_code == 403


def test_host_bridge_keeps_admin_identity_read_only(monkeypatch, test_settings):
    monkeypatch.setattr(
        tapdb_ui,
        "require_ui_session",
        lambda request: {
            "sub": "test-subject",
            "email": "operator@example.test",
            "name": "Test Operator",
            "roles": ["ADMIN"],
        },
    )
    app = FastAPI()
    app.state.settings = test_settings
    request = Request(
        {"type": "http", "method": "GET", "path": "/tapdb/graph", "headers": [], "app": app}
    )
    user = tapdb_ui.build_tapdb_host_bridge(test_settings).resolve_user(request)
    assert user["uid"] == "test-subject"
    assert user["role"] == "user"
    assert user["actor_subject"] == "test-subject"
    assert user["actor_issuer"] == "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_fixture"


def test_gui_only_accepts_complete_authenticated_identity(monkeypatch):
    monkeypatch.setattr(
        tapdb_ui, "require_ui_session", lambda request: {"email": "operator@example.test"}
    )
    with pytest.raises(HTTPException):
        tapdb_ui._resolve_host_user(None)


def test_dag_v2_data_routes_reject_anonymous_requests(client):
    assert client.get("/api/dag/v2/data").status_code == 401
    assert client.get("/api/dag/v2/search").status_code == 401
    assert client.get("/api/dag/v2/object/persisted-object-test").status_code == 401


def test_graph_uses_native_gui_and_preferences_require_browser_session(client, monkeypatch):
    from tests.test_ui_session_auth import _login_user

    anonymous = client.get("/graph", follow_redirects=False)
    assert anonymous.status_code == 303 and anonymous.headers["location"] == "/login"
    assert client.get("/api/v1/me/preferences").status_code == 401
    assert client.put("/api/v1/me/preferences", json={}).status_code == 401
    _login_user(monkeypatch, client)
    assert client.get("/graph", follow_redirects=False).status_code == 403
    _login_user(monkeypatch, client, groups=["platform-admin"])
    graph = client.get("/graph")
    assert graph.status_code == 200
    assert 'src="/tapdb/graph"' in graph.text
    assert "/api/dag/data" not in graph.text
