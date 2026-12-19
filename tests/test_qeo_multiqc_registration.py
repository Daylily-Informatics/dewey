from __future__ import annotations

from hashlib import sha256

from fastapi.testclient import TestClient

from dewey_service.app import create_app
from dewey_service.qeo_package_contract import PackageRegistration
from dewey_service.qeo_resolver_auth import issue_resolver_credential
from tests.test_qeo_package_resolver import manifest


def test_multiqc_registration_route_auth_and_computed_idempotency(
    tmp_path,
    test_settings,
    service,
    backend,
) -> None:
    request = PackageRegistration.model_validate(manifest(backend))
    credential_file = tmp_path / "resolver-token"
    credential = issue_resolver_credential(credential_file, lifetime_days=1)
    test_settings.qeo_resolver_token_sha256 = credential["token_sha256"]
    test_settings.qeo_resolver_token_expires_at = credential["expires_at"]
    # Authenticate the same explicit operator that owns the seeded artifacts.
    test_settings.registry_service_principals = {
        sha256(b"token-123").hexdigest(): {
            "subject": "fixture-service-operator",
            "roles": ["ADMIN"],
        }
    }
    app = create_app(settings=test_settings, service=service)

    with TestClient(
        app,
        base_url=test_settings.share_application_origin,
        client=(test_settings.share_trusted_proxy_peer, 4300),
        headers={
            test_settings.share_ingress_assertion_header: test_settings.share_ingress_assertion
        },
    ) as client:
        unauthenticated = client.post(
            "/api/v1/artifact-sets/multiqc/register",
            json=request.model_dump(mode="json"),
        )
        authenticated = client.post(
            "/api/v1/artifact-sets/multiqc/register",
            headers={"Authorization": "Bearer token-123"},
            json=request.model_dump(mode="json"),
        )
        assert authenticated.status_code == 200, authenticated.json()
        replay = client.post(
            "/api/v1/artifact-sets/multiqc/register",
            headers={"Authorization": "Bearer token-123"},
            json=request.model_dump(mode="json"),
        )
        resolved = client.post(
            "/api/v1/resolve/multiqc",
            headers={"Authorization": "Bearer " + credential_file.read_text().strip()},
            json={"kind": "artifact_set", "euid": authenticated.json()["artifact_set_euid"]},
        )

    assert unauthenticated.status_code == 401
    assert authenticated.json()["status_code"] == 201
    assert authenticated.json()["artifact_set_euid"].startswith("AS-")
    assert replay.status_code == 200 and replay.json() == authenticated.json()
    assert resolved.status_code == 200
    assert resolved.json() == {
        key: value for key, value in authenticated.json().items() if key != "status_code"
    }
    assert resolved.json()["contract"] == request.contract
    assert resolved.json()["complete_data_package"] is True
