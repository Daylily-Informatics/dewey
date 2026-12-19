from __future__ import annotations

import importlib.metadata
import json
from pathlib import Path

import jsonschema
import pytest


def _schema_root() -> Path:
    return Path(__file__).parent / "fixtures" / "dayhoff_observability"


def _validate(name: str, payload: dict) -> None:
    schema = json.loads((_schema_root() / name).read_text(encoding="utf-8"))
    jsonschema.validate(payload, schema)


def _login_operator(monkeypatch, client, *, groups=None) -> None:
    from tests.support.auth_flow import complete_direct

    complete_direct(
        monkeypatch,
        client,
        "operator@staff.example.invalid",
        "sub-1",
        "Fixture Operator",
        groups or ["dewey-readwrite"],
    )


def _service_headers() -> dict[str, str]:
    return {"Authorization": "Bearer token-123"}


def test_healthz_is_public(client) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    payload = response.json()
    _validate("healthz.schema.json", payload)
    assert payload["status"] == "ok"


def test_readyz_reports_backend_state(client, fake_service) -> None:
    fake_service.backend = None
    response = client.get("/readyz")
    assert response.status_code == 503
    body = response.json()
    _validate("readyz.schema.json", body)
    assert body["status"] == "degraded"
    assert body["checks"]["database"]["status"] == "unknown"
    assert body["checks"]["database"]["detail"] == "backend unavailable"
    assert body["checks"]["database"]["details"]["sharing_schema"] == "conversion_required"
    assert body["ready"] is False


@pytest.mark.parametrize(
    ("database_status", "sharing_ready", "expected_status", "expected_schema"),
    [
        ("ok", True, 200, "verified"),
        ("ok", False, 503, "conversion_required"),
        ("error", True, 503, "conversion_required"),
    ],
)
def test_readyz_preserves_canonical_schema_for_sharing_readiness(
    monkeypatch,
    client,
    fake_service,
    database_status,
    sharing_ready,
    expected_status,
    expected_schema,
) -> None:
    probe = {
        "status": database_status,
        "latency_ms": 1.25,
        "detail": "synthetic database probe",
    }
    monkeypatch.setattr("dewey_service.app.probe_database", lambda _service: dict(probe))
    schema_calls = []

    def schema_ready():
        schema_calls.append(True)
        return sharing_ready

    monkeypatch.setattr(fake_service, "sharing_upgrade_ready", schema_ready, raising=False)
    response = client.get("/readyz")
    assert response.status_code == expected_status
    body = response.json()
    _validate("readyz.schema.json", body)
    assert body["ready"] is (expected_status == 200)
    assert body["status"] == ("ok" if expected_status == 200 else "degraded")
    assert "sharing_schema" not in body
    assert body["checks"]["database"]["status"] == database_status
    assert body["checks"]["database"]["observed_at"]
    assert body["checks"]["database"]["details"]["sharing_schema"] == expected_schema
    assert len(schema_calls) == (1 if database_status == "ok" else 0)


def test_privileged_observability_routes_require_auth(client) -> None:
    for path in [
        "/health",
        "/obs_services",
        "/obs_documentation",
        "/api_health",
        "/endpoint_health",
        "/db_health",
        "/auth_health",
        "/api/anomalies",
        "/api/anomalies/ANM-000001",
    ]:
        response = client.get(path)
        assert response.status_code == 401, path


def test_obs_services_advertises_canonical_capabilities(client) -> None:
    response = client.get("/obs_services", headers=_service_headers())
    assert response.status_code == 200
    body = response.json()
    assert body["projection"]["state"] == "ready"
    assert body["endpoints"] == [
        {"path": "/healthz", "auth": "none", "kind": "liveness"},
        {"path": "/readyz", "auth": "none", "kind": "readiness"},
        {"path": "/health", "auth": "operator_or_service_token", "kind": "summary"},
        {"path": "/obs_services", "auth": "operator_or_service_token", "kind": "discovery"},
        {
            "path": "/obs_documentation",
            "auth": "operator_or_service_token",
            "kind": "documentation",
            "contract_version": "dayhoff.documentation.v1",
        },
        {"path": "/api_health", "auth": "operator_or_service_token", "kind": "api_rollup"},
        {
            "path": "/endpoint_health",
            "auth": "operator_or_service_token",
            "kind": "endpoint_rollup",
        },
        {"path": "/db_health", "auth": "operator_or_service_token", "kind": "database"},
        {"path": "/my_health", "auth": "authenticated_self", "kind": "self"},
        {"path": "/auth_health", "auth": "operator_or_service_token", "kind": "auth"},
        {"path": "/api/anomalies", "auth": "bearer_token", "kind": "anomaly_list"},
        {
            "path": "/api/anomalies/{anomaly_id}",
            "auth": "bearer_token",
            "kind": "anomaly_detail",
        },
        {
            "path": "/api/dag/v2/object/{euid}",
            "auth": "session_or_bearer",
            "kind": "dag_exact_lookup",
        },
        {"path": "/api/dag/v2/data", "auth": "session_or_bearer", "kind": "dag_native_graph"},
        {
            "path": "/api/dag/v2/search",
            "auth": "session_or_bearer",
            "kind": "dag_object_search",
        },
    ]
    assert body["extensions"] == [
        "dewey.operator_ui",
        "dewey.anomalies_v1",
        "tapdb.dag_v2",
    ]
    assert body["dependencies"] == {
        "configured_services": [],
        "observed_services": [],
    }


def test_dewey_provider_serves_only_release_content(client) -> None:
    discovery = client.get("/obs_services", headers=_service_headers()).json()
    publication = client.get("/obs_documentation", headers=_service_headers())
    assert publication.status_code == 200
    assert publication.headers["cache-control"] == "private, no-store"
    body = publication.json()
    _validate("obs_documentation.v1.schema.json", body)
    assert body["contract_version"] == "dayhoff.documentation.v1"
    assert body["service"] == discovery["service"]
    assert body["version"] == discovery["build"]["version"]
    assert [item["id"] for item in body["documents"]] == ["trace-storage-revisions"]
    assert [item["id"] for item in body["glossary"]] == [
        "prefix",
        "prefix-revision",
        "file-version",
    ]


def test_health_payload_is_service_token_accessible(client, fake_service) -> None:
    fake_service.backend = None
    client.get("/readyz")
    response = client.get("/health", headers=_service_headers())
    assert response.status_code == 200
    body = response.json()
    assert body["service"] == "dewey"
    assert body["projection"]["state"] == "ready"
    assert "database" in body["checks"]
    assert body["checks"]["database"]["detail"] == "backend unavailable"


def test_api_and_endpoint_rollups_capture_traffic(client) -> None:
    client.get("/api/v1/artifacts", headers=_service_headers())
    client.get("/health", headers=_service_headers())

    api_response = client.get("/api_health", headers=_service_headers())
    assert api_response.status_code == 200
    api_body = api_response.json()
    families = {item["family"]: item for item in api_body["families"]}
    assert "artifacts" in families
    assert families["artifacts"]["request_count"] >= 1

    endpoint_response = client.get("/endpoint_health", headers=_service_headers())
    assert endpoint_response.status_code == 200
    endpoint_body = endpoint_response.json()
    items = endpoint_body["items"]
    assert items
    route_templates = {(item["method"], item["route_template"]) for item in items}
    assert ("GET", "/api/v1/artifacts") in route_templates
    assert ("GET", "/health") in route_templates
    assert "/api/v1/artifacts/AT-123" not in {item["route_template"] for item in items}


def test_db_health_reports_probe_and_rollups(client, fake_service) -> None:
    fake_service.backend = None
    response = client.get("/db_health", headers=_service_headers())
    assert response.status_code == 200
    body = response.json()
    assert body["projection"]["state"] == "ready"
    assert body["database"]["status"] == "unknown"
    assert body["database"]["latest"]["fingerprint"]
    assert body["database"]["schema_drift"]["status"] in {
        "clean",
        "drift",
        "check_failed",
        "not_run",
    }


def test_my_health_requires_session_and_rejects_bearer(monkeypatch, client) -> None:
    bearer_only = client.get("/my_health", headers=_service_headers())
    assert bearer_only.status_code == 401

    _login_operator(monkeypatch, client)
    response = client.get("/my_health")
    assert response.status_code == 200
    body = response.json()
    assert body["principal"]["email"] == "operator@staff.example.invalid"
    assert body["principal"]["auth_mode"] == "cognito"
    assert body["principal"]["service_principal"] is False


def test_auth_health_reports_session_and_service_token_modes(monkeypatch, client) -> None:
    _login_operator(monkeypatch, client)
    assert client.get("/health").status_code == 200

    # The explicit credential selects service authentication even with a live cookie.
    response = client.get("/auth_health", headers=_service_headers())
    assert response.status_code == 200
    body = response.json()
    assert body["projection"]["state"] == "ready"
    assert body["auth"]["cognito_configured"] is True
    assert body["auth"]["status_counts"]["ok"] >= 2
    current, previous = body["auth"]["recent"][:2]
    assert current["mode"] == "service_token" and current["service_principal"] is True
    assert previous["mode"] == "cognito" and previous["service_principal"] is False
    assert body["auth"]["sessions"]["supported"] is False
    assert body["auth"]["sessions"]["active_session_count"] is None


def test_observability_page_renders_for_logged_in_operator(monkeypatch, client) -> None:
    _login_operator(monkeypatch, client)
    denied = client.get("/ui/observability")
    assert denied.status_code == 403
    assert "Schema drift:" not in denied.text
    _login_operator(monkeypatch, client, groups=["platform-admin"])
    client.get("/api/v1/artifacts", headers=_service_headers())

    response = client.get("/ui/observability")
    assert response.status_code == 200
    assert "Observability" in response.text
    assert "/obs_services" in response.text
    assert "/api/v1/artifacts" in response.text
    assert "Schema drift:" in response.text
    assert "Sessions supported:" in response.text


def test_observability_payload_reports_package_version(client) -> None:
    response = client.get("/health", headers=_service_headers())
    assert response.status_code == 200
    body = response.json()
    assert body["build"]["version"] == importlib.metadata.version("dewey-service")
    assert client.app.version == importlib.metadata.version("dewey-service")
