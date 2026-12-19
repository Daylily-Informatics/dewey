from __future__ import annotations

import io
import zipfile
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from daylily_tapdb.euid import HISTORICAL_SPEC_VERSION
from fastapi.testclient import TestClient

from dewey_service.app import create_app
from tests.test_sharing_policy_branch_coverage_v12 import harness


def _login_user(monkeypatch, client, groups: list[str] | None = None) -> None:
    from tests.support.auth_flow import complete_direct

    callback = complete_direct(
        monkeypatch,
        client,
        "operator@staff.example.invalid",
        "sub-1",
        "Fixture Operator",
        groups or ["dewey-readwrite"],
    )
    assert callback.status_code == 303
    assert callback.headers["location"] == "/ui"


def _create_personal_share(client, euid, *, kind="artifact_object", hours=24):
    """Submit the per-selection request made by share-forms.js."""
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
    response = client.post(
        "/api/v1/shares",
        headers={"Idempotency-Key": f"download-{euid}"},
        json={
            "target_kind": kind,
            "target_euid": euid,
            "name": f"Download {euid}",
            "purpose": "download",
            "allowed_users": ["operator@staff.example.invalid"],
            "delivery_modes": ["gateway"],
            "expires_at": expires_at,
        },
    )
    assert response.status_code == 200
    share = response.json()
    assert share["status_code"] == 201
    assert share["target_kind"] == kind
    assert share["target_euid"] == euid
    assert share["delivery_modes"] == ["gateway"]
    assert share["allowed_users"] == ["operator@staff.example.invalid"]
    assert share["expires_at"] == expires_at and "ttl_seconds" not in share
    assert "presigned_s3" not in response.text
    return share


def test_artifacts_page_requires_login_and_serves_bulk_template(monkeypatch, client) -> None:
    response = client.get("/artifacts", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=%2Fartifacts"
    assert 'data-section="Add"' not in response.text

    _login_user(monkeypatch, client)

    page = client.get("/artifacts")
    assert page.status_code == 200
    assert 'data-section="Add"' in page.text
    assert 'data-writable="true"' in page.text
    assert 'href="/ui"' in page.text
    assert 'href="/sets"' in page.text
    assert 'href="/storage"' in page.text
    assert "/static/registry.js" in page.text
    assert 'id="content" aria-busy="true"' in page.text

    template = client.get("/artifacts/bulk-template.tsv")
    assert template.status_code == 200
    assert template.headers["content-type"].startswith("text/tab-separated-values")
    assert "source_mode\tartifact_type\tsource_uri" in template.text
    assert "artifact_set_label" in template.text


def test_artifacts_prefix_registration_form_creates_one_prefix_artifact(
    monkeypatch,
    client,
    fake_service,
) -> None:
    _login_user(monkeypatch, client)

    response = client.post(
        "/artifacts/register-prefix",
        data={
            "root_uri": "s3://bucket-8/prefix-only/run-a",
            "artifact_type": "folder",
            "producer_system": "atlas",
            "producer_object_euid": "RUN-A",
            "prefix_meta_title": "Prefix Run A",
            "prefix_meta_tags": "prefix only",
        },
    )

    assert response.status_code == 200
    assert "S3 Prefix Registration" in response.text
    assert "Prefix Artifact" in response.text
    assert len(fake_service.artifacts) == 1
    artifact = next(iter(fake_service.artifacts.values()))
    assert artifact["storage_kind"] == "prefix"
    assert artifact["node_kind"] == "prefix"
    assert artifact["is_terminal"] is False
    assert artifact["storage_uri"] == "s3://bucket-8/prefix-only/run-a/"
    assert artifact["producer_system"] == "atlas"
    assert artifact["metadata"]["tags"] == ["prefix", "only"]


def test_artifacts_register_search_download_and_artifact_share(
    monkeypatch,
    client,
    fake_service,
) -> None:
    _login_user(monkeypatch, client)

    register = client.post(
        "/artifacts/register",
        data={
            "artifact_type": "report",
            "producer_system": "atlas",
            "producer_object_euid": "REL-42",
            "artifact_meta_study_id": "STUDY-42",
            "artifact_meta_sample_id": "SAMPLE-42",
            "artifact_meta_tags": "tumor rna",
            "artifact_meta_notes": "UI artifact intake",
            "grouping_mode": "create",
            "artifact_set_type": "batch",
            "artifact_set_label": "UI Batch 42",
            "artifact_set_description": "Register from local, URL, and S3 inputs.",
            "artifact_set_meta_program": "oncology",
            "artifact_set_meta_tags": "release,ui",
            "url_sources": "https://example.com/reports/report-a.txt",
            "s3_mode": "reference",
            "s3_sources": "s3://bucket-1/inbox/",
        },
        files=[("file_data", ("local-report.txt", b"alpha", "text/plain"))],
    )
    assert register.status_code == 200
    assert "Registration Report" in register.text
    assert "UI Batch 42" in register.text
    assert len(fake_service.artifacts) == 4
    assert len(fake_service.artifact_sets) == 1
    first_artifact = next(iter(fake_service.artifacts.values()))
    assert first_artifact["metadata"]["tags"] == ["tumor", "rna"]
    artifact_set = next(iter(fake_service.artifact_sets.values()))
    assert artifact_set["member_count"] == 4
    assert artifact_set["metadata"]["program"] == "oncology"

    search = client.post(
        "/artifacts/search",
        data={
            "artifact_filter_tags": "tumor rna",
            "artifact_match_mode": "greedy",
        },
    )
    assert search.status_code == 200
    assert "4 matches" in search.text
    first_euid = first_artifact["artifact_euid"]
    assert f'href="/artifacts/euid/{first_euid}"' in search.text
    assert f'href="/records/{first_euid}"' in search.text
    assert f'action="/artifacts/euid/{first_euid}/download"' not in search.text
    assert 'data-create-links data-email="operator@staff.example.invalid"' in search.text
    assert "/static/share-forms.js" in search.text

    export = client.post(
        "/artifacts/search/export",
        data={
            "artifact_filter_study_id": "STUDY-42",
            "artifact_match_mode": "exact",
            "format": "json",
        },
    )
    assert export.status_code == 200
    export_payload = export.json()
    assert export_payload["row_count"] == 4
    assert export_payload["items"][0]["record_type"] == "artifact"

    selected = list(fake_service.artifacts)[:2]
    download = client.post(
        "/artifacts/download",
        data={
            "artifact_euids": selected,
            "download_naming_mode": "hybrid",
            "download_include_metadata": "yes",
        },
    )
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
        names = set(archive.namelist())
    assert "local-report.txt" in names
    assert "local-report.txt.dewey.yaml" in names

    for euid in selected:
        _create_personal_share(client, euid)
    assert {row["target_euid"] for row in fake_service.shares.values()} == set(selected)

    recent = client.get("/artifacts?section=recent_artifacts")
    assert recent.status_code == 200
    assert 'data-section="Add"' in recent.text
    listing = client.get("/api/v1/artifacts", headers={"Authorization": "Bearer token-123"})
    assert listing.status_code == 200
    assert listing.json()["total"] == 4
    assert "local-report.txt" in {row["original_filename"] for row in listing.json()["items"]}


def test_artifact_dag_page_and_storage_browser_routes(
    monkeypatch,
    client,
    fake_service,
) -> None:
    _login_user(monkeypatch, client)

    imported = client.post(
        "/artifacts/import-run-prefix",
        data={
            "root_uri": "s3://bucket-7/runs/RUN504352/2026/504352-20260404_1215/",
            "platform": "ultima",
            "owner_email": "owner@staff.example.invalid",
            "finalize": "no",
        },
    )
    assert imported.status_code == 200

    run_artifact = next(
        item for item in fake_service.artifacts.values() if item["node_kind"] == "run_folder"
    )

    page = client.get(f"/artifacts/dag?artifact_euid={run_artifact['artifact_euid']}")
    assert page.status_code == 200
    assert 'data-section="S3 Browser"' in page.text
    assert "/static/registry.js" in page.text

    browse_api = client.get(
        "/api/v1/storage/browse",
        params={"root_uri": run_artifact["storage_uri"]},
    )
    assert browse_api.status_code == 200
    browse_payload = browse_api.json()
    assert browse_payload["root_uri"] == run_artifact["storage_uri"]
    assert browse_payload["prefixes"]

    graph_api = client.get(f"/api/v1/artifacts/{run_artifact['artifact_euid']}/graph")
    assert graph_api.status_code == 200
    graph_payload = graph_api.json()
    assert graph_payload["root_euid"] == run_artifact["artifact_euid"]
    assert graph_payload["nodes"]
    assert graph_payload["edges"]


def test_artifact_detail_page_and_authenticated_download_package(
    monkeypatch, client, fake_service
) -> None:
    _login_user(monkeypatch, client)

    register = client.post(
        "/artifacts/register",
        data={"artifact_type": "report"},
        files=[("file_data", ("detail-report.txt", b"alpha", "text/plain"))],
    )
    assert register.status_code == 200

    artifact_euid = next(iter(fake_service.artifacts))
    detail = client.get(f"/artifacts/euid/{artifact_euid}")
    assert detail.status_code == 200
    assert f'data-euid="{artifact_euid}"' in detail.text
    assert 'data-section="Record"' in detail.text
    record = client.get(
        f"/api/v1/artifacts/{artifact_euid}",
        headers={"Authorization": "Bearer token-123"},
    )
    assert record.status_code == 200
    assert record.json()["original_filename"] == "detail-report.txt"
    assert record.json()["storage_uri"].startswith("s3://")

    share = _create_personal_share(client, artifact_euid, hours=30)
    path = f"/api/v1/shares/{share['share_euid']}"
    retired = client.post(f"{path}/access-package", json={"delivery_mode": "presigned_s3"})
    assert retired.status_code == 422
    assert retired.json()["detail"][0]["loc"] == ["body", "delivery_mode"]
    assert "signed_url" not in retired.text
    opened = client.post(f"{path}/access-package", json={"delivery_mode": "gateway"})
    assert opened.status_code == 200
    package = opened.json()
    assert package["delivery_mode"] == "gateway"
    assert package["share_euid"] == share["share_euid"]
    fetch = f"/fetch/{share['share_euid']}"
    pins = "policy_revision=1&activation_generation=0"
    assert package["browser_path"] == f"{fetch}?{pins}"
    assert package["manifest_path"] == f"{fetch}?format=manifest&{pins}"
    assert package["archive_path"] == f"{fetch}?format=tar&{pins}"
    assert "signed_url" not in opened.text and "presigned_s3" not in opened.text

    shares = client.get("/shares")
    assert shares.status_code == 200
    assert 'data-section="Sharing"' in shares.text
    revoke = client.post(f"{path}/revoke", json={"policy_revision": share["policy_revision"]})
    assert revoke.status_code == 200
    assert revoke.json()["policy_revision"] == share["policy_revision"] + 1
    assert fake_service.shares[share["share_euid"]]["status"] == "revoked"
    assert (
        client.post(f"{path}/access-package", json={"delivery_mode": "gateway"}).status_code == 410
    )


def test_artifacts_register_infers_artifact_type_from_extension(
    monkeypatch, client, fake_service
) -> None:
    _login_user(monkeypatch, client)

    register = client.post(
        "/artifacts/register",
        data={
            "artifact_type": "n/a",
            "url_sources": "https://example.com/reports/report-a.txt",
            "s3_mode": "reference",
            "s3_sources": "s3://bucket-1/data/results.json",
        },
        files=[("file_data", ("variants.vcf.gz", b"##fileformat=VCF", "application/gzip"))],
    )

    assert register.status_code == 200
    assert len(fake_service.artifacts) == 3
    artifact_types = sorted(item["artifact_type"] for item in fake_service.artifacts.values())
    assert artifact_types == ["json", "report", "vcf"]


def test_artifacts_bulk_directory_limit_and_artifact_set_routes(
    monkeypatch,
    client,
    fake_service,
) -> None:
    _login_user(monkeypatch, client)

    directory_limit = client.post(
        "/artifacts/register",
        data={"artifact_type": "report"},
        files=[
            ("directory_data", (f"nested/file-{index}.txt", b"x", "text/plain"))
            for index in range(1001)
        ],
    )
    assert directory_limit.status_code == 200
    assert "Too many directory files. Maximum is 1000." in directory_limit.text

    bulk_tsv = (
        "source_mode\tartifact_type\tsource_uri\tbucket\tkey\toriginal_filename\tproducer_system\t"
        "producer_object_euid\tartifact_set_type\tartifact_set_label\tartifact_set_description\t"
        "title\tsample_id\tstudy_id\tassay\tpipeline\trecorded_at\ttags\tnotes\n"
        "reference\tvcf\ts3://bucket-7/releases/sample-a.vcf.gz\t\t\tsample-a.vcf.gz\tatlas\t"
        "REL-1\trelease\tRelease Alpha\tRelease import\tVariant Release\tS-1\tST-1\tWGS\t"
        "caller\t\talpha,release\tBulk row 1\n"
        "register\treport\t\tbucket-7\treports/case-report.pdf\tcase-report.pdf\tbloom\tDOC-1\t"
        "release\tRelease Alpha\tRelease import\tCase Report\tS-2\tST-1\tRNA\twriter\t\t"
        "beta,release\tBulk row 2\n"
    )
    bulk = client.post(
        "/artifacts/bulk-upload",
        files={
            "bulk_tsv": ("artifacts.tsv", bulk_tsv.encode("utf-8"), "text/tab-separated-values")
        },
    )
    assert bulk.status_code == 200
    assert "Bulk Report" in bulk.text
    assert len(fake_service.artifacts) == 2
    assert len(fake_service.artifact_sets) == 1
    bulk_set = next(iter(fake_service.artifact_sets.values()))
    assert bulk_set["label"] == "Release Alpha"
    assert bulk_set["member_count"] == 2

    selected = list(fake_service.artifacts)
    create = client.post(
        "/artifacts/sets/create",
        data={
            "artifact_set_type": "collection",
            "artifact_set_label": "Selected Results",
            "artifact_set_description": "Artifacts selected from search results.",
            "artifact_set_meta_program": "oncology",
            "artifact_set_additional_metadata_json": '{"release_owner":"operator@example.com"}',
            "artifact_search_form_state": "{}",
            "artifact_set_search_form_state": "{}",
            "artifact_euids": selected,
        },
    )
    assert create.status_code == 200
    assert "Latest Artifact Set" in create.text
    created_set = next(
        item for item in fake_service.artifact_sets.values() if item["label"] == "Selected Results"
    )
    assert created_set["label"] == "Selected Results"
    assert created_set["member_count"] == 2
    assert created_set["metadata"]["program"] == "oncology"

    set_search = client.post(
        "/artifacts/sets/search",
        data={
            "artifact_set_label": "Selected Results",
            "artifact_set_match_mode": "exact",
        },
    )
    assert set_search.status_code == 200
    assert created_set["artifact_set_euid"] in set_search.text

    set_export = client.post(
        "/artifacts/sets/export",
        data={
            "artifact_set_label": "Selected Results",
            "artifact_set_match_mode": "exact",
            "format": "json",
        },
    )
    assert set_export.status_code == 200
    set_export_payload = set_export.json()
    assert set_export_payload["row_count"] == 1
    assert set_export_payload["items"][0]["record_type"] == "artifact_set"

    assert (
        'data-share-form="personal-set" data-email="operator@staff.example.invalid"'
        in set_search.text
    )
    set_euid = created_set["artifact_set_euid"]
    set_share = client.post(
        "/api/v1/shares",
        headers={"Idempotency-Key": "unsupported-set-transport"},
        json={
            "target_kind": "artifact_set",
            "target_euid": set_euid,
            "delivery_modes": ["rclone_http"],
            "allowed_users": ["operator@staff.example.invalid"],
        },
    )
    assert set_share.status_code == 422
    assert set_share.json()["detail"][0]["loc"] == ["body", "delivery_modes", 0]
    assert fake_service.shares == {}
    assert "share_password" not in set_search.text
    managed = _create_personal_share(client, set_euid, kind="artifact_set")
    assert set(fake_service.shares) == {managed["share_euid"]}
    assert fake_service.artifact_sets[created_set["artifact_set_euid"]] == created_set
    assert len(fake_service.artifacts) == 2


def test_artifact_detail_external_reference_validate_and_create(
    monkeypatch, test_settings, fake_service
) -> None:
    test_settings.external_reference_targets = [
        {
            "service_id": "ursa",
            "base_url": "https://localhost:8913",
            "object_path": "/api/dag/v2/object/{euid}",
            "detail_url_template": "https://ursa.dev.science.example.invalid/object/{euid}",
            "verify_ssl": False,
            "dag_read_token": "native-read-token",
        }
    ]

    class _Response:
        status_code = 200

        @staticmethod
        def json() -> dict:
            return {
                "service_id": "ursa",
                "euid": "Z-RGX-15T",
                "display_label": "Result Graph",
                "record_type": "instance",
                "euid_spec_version": HISTORICAL_SPEC_VERSION,
                "tenant_id": None,
                "category": "analysis",
                "type": "run-linked",
                "subtype": "generic",
                "version": "1.0",
            }

    class _ManifestResponse:
        status_code = 200

        @staticmethod
        def json() -> dict:
            return {"service_id": "ursa", "contract": "dag:v2"}

    class _AsyncClient:
        def __init__(self, *, timeout: float, verify: bool) -> None:
            self.timeout = timeout
            self.verify = verify

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url: str, *, headers: dict):
            assert headers["Authorization"] == "Bearer native-read-token"
            if url == "https://localhost:8913/api/dag/manifest":
                return _ManifestResponse()
            assert url == "https://localhost:8913/api/dag/v2/object/Z-RGX-15T"
            return _Response()

    monkeypatch.setattr("dewey_service.app.httpx.AsyncClient", _AsyncClient)

    def _validate_manifest(payload, *, expected_service_id):
        assert payload == {"service_id": expected_service_id, "contract": "dag:v2"}
        return None

    monkeypatch.setattr(
        "daylily_tapdb.web.dag_v2.validate_dag_v2_manifest",
        _validate_manifest,
    )
    app = create_app(settings=test_settings, service=fake_service)
    with TestClient(
        app,
        base_url=test_settings.share_application_origin,
        client=(test_settings.share_trusted_proxy_peer, 4300),
        headers={
            test_settings.share_ingress_assertion_header: test_settings.share_ingress_assertion
        },
    ) as local_client:
        _login_user(monkeypatch, local_client)
        register = local_client.post(
            "/artifacts/register",
            data={"artifact_type": "report"},
            files=[("file_data", ("linked-report.txt", b"alpha", "text/plain"))],
        )
        assert register.status_code == 200
        artifact_euid = next(iter(fake_service.artifacts))
        validate = local_client.post(
            f"/artifacts/euid/{artifact_euid}/external-reference/validate",
            data={"external_reference_euid": "Z-RGX-15T", "relation_type": "analysis_result"},
        )
        assert validate.status_code == 200
        assert "Validated ursa / Z-RGX-15T" in validate.text
        create = local_client.post(
            f"/artifacts/euid/{artifact_euid}/external-reference/create",
            data={"external_reference_euid": "Z-RGX-15T", "relation_type": "analysis_result"},
        )
        assert create.status_code == 200
        assert len(fake_service.external_relations) == 1
        assert fake_service.external_relations[0]["relation_type"] == "analysis_result"
        external_object = next(iter(fake_service.external_objects.values()))
        assert external_object["external_object_type"] == "analysis"


def test_artifact_detail_external_reference_requires_explicit_targets(monkeypatch, client) -> None:
    _login_user(monkeypatch, client)
    register = client.post(
        "/artifacts/register",
        data={"artifact_type": "report"},
        files=[("file_data", ("missing-target-report.txt", b"alpha", "text/plain"))],
    )
    assert register.status_code == 200
    artifact_euid = "AT-000001"
    validate = client.post(
        f"/artifacts/euid/{artifact_euid}/external-reference/validate",
        data={"external_reference_euid": "Z-RGX-15T"},
    )
    assert validate.status_code == 400
    assert "external_reference_targets is required" in validate.text


def test_artifact_detail_rejects_invalid_share_days(monkeypatch, client, fake_service) -> None:
    _login_user(monkeypatch, client)
    register = client.post(
        "/artifacts/register",
        data={"artifact_type": "report"},
        files=[("file_data", ("duration-report.txt", b"alpha", "text/plain"))],
    )
    assert register.status_code == 200
    # Use an external recipient so the 365-day ceiling applies.
    # Use the real sharing policy with offline persistence for the registered object.
    artifact_euid, artifact = next(iter(fake_service.artifacts.items()))
    h = harness()
    h.artifact(artifact_euid, **artifact)
    h.service._dispatch_share_notifications = Mock(return_value=[])
    monkeypatch.setattr(fake_service, "create_share", h.service.create_share)
    too_long = client.post(
        "/api/v1/shares",
        headers={"Idempotency-Key": "external-share-too-long"},
        json={
            "target_kind": "artifact_object",
            "target_euid": artifact_euid,
            "allowed_users": ["recipient@example.test"],
            "delivery_modes": ["gateway"],
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=365.01)).isoformat(),
        },
    )
    assert too_long.status_code == 400
    assert "within 365 days" in too_long.json()["detail"]
    assert not any(item.type == "share" for item in h.rows)
    h.service._dispatch_share_notifications.assert_not_called()


def test_gui_quick_registration_preserves_native_conflict(monkeypatch, client, fake_service):
    from fastapi import HTTPException

    _login_user(monkeypatch, client)
    calls = []

    def conflict(**kwargs):
        calls.append(kwargs)
        raise HTTPException(409, "TapDB revision conflict; explicitly reconcile")

    monkeypatch.setattr(fake_service, "import_artifact_from_uri", conflict)
    response = client.post("/ui/register", data={"source_s3_uri": "s3://fixture-bucket/input.txt"})
    assert response.status_code == 409
    assert len(calls) == 1


def test_gui_multi_upload_conflict_stops_later_writes(monkeypatch, client, fake_service):
    from fastapi import HTTPException

    _login_user(monkeypatch, client)
    calls = []

    def conflict(**kwargs):
        calls.append(kwargs)
        raise HTTPException(409, "TapDB revision conflict; explicitly reconcile")

    monkeypatch.setattr(fake_service, "upload_artifact_bytes", conflict)
    response = client.post(
        "/artifacts/register",
        data={"artifact_type": "report"},
        files=[
            ("directory_data", ("first.txt", b"one", "text/plain")),
            ("directory_data", ("second.txt", b"two", "text/plain")),
        ],
    )
    assert response.status_code == 409
    assert len(calls) == 1


def test_gui_bulk_conflict_stops_later_rows(monkeypatch, client, fake_service):
    from fastapi import HTTPException

    _login_user(monkeypatch, client)
    calls = []

    def conflict(**kwargs):
        calls.append(kwargs)
        raise HTTPException(409, "TapDB revision conflict; explicitly reconcile")

    monkeypatch.setattr(fake_service, "import_artifact_from_uri", conflict)
    body = (
        "source_mode\tartifact_type\tsource_uri\n"
        "reference\treport\ts3://fixture-bucket/first.txt\n"
        "reference\treport\ts3://fixture-bucket/second.txt\n"
    )
    response = client.post(
        "/artifacts/bulk-upload",
        files={"bulk_tsv": ("artifacts.tsv", body.encode(), "text/tab-separated-values")},
    )
    assert response.status_code == 409
    assert len(calls) == 1
