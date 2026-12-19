"""QEO report-source contract isolated from storage, database and identity providers."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from daylily_tapdb import generic_instance
from daylily_tapdb.euid import HISTORICAL_SPEC_VERSION
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from dewey_service import qeo_source as source
from dewey_service.registry_access import Principal, principal_context
from dewey_service.tapdb_backend import ARTIFACT_TEMPLATE

ROOT = "s3://fixture/reports/"
URI = ROOT + "report.html"
ACTOR = Principal(subject=source.SUBJECT, internal=True, service=True, roles=("READ_WRITE",))


@pytest.fixture
def settings():
    return SimpleNamespace(
        qeo_source_s3_roots=[ROOT],
        share_application_origin="https://fixture.invalid",
        qeo_source_share_domains=["staff.example.invalid", "services.example.invalid"],
    )


def test_credential_is_single_purpose_and_has_a_finite_lifetime(tmp_path, settings):
    with pytest.raises(ValueError):
        source.issue_source_credential(tmp_path / "bad", lifetime_days=0)
    path = tmp_path / "qeo"
    issued = source.issue_source_credential(path, lifetime_days=1)
    assert "token" not in issued
    assert path.stat().st_mode & 0o077 == 0
    settings.qeo_source_token_sha256 = issued["token_sha256"]
    settings.qeo_source_token_expires_at = issued["expires_at"]
    auth = source.require_qeo_source_auth(settings)
    token = HTTPAuthorizationCredentials(scheme="Bearer", credentials=path.read_text().strip())
    assert auth(token) == source.SUBJECT
    with pytest.raises(HTTPException) as invalid:
        auth(None)
    assert invalid.value.status_code == 401
    settings.qeo_source_token_expires_at = "invalid"
    with pytest.raises(HTTPException) as disabled:
        auth(token)
    assert disabled.value.status_code == 503


@pytest.mark.parametrize("value", ["https://fixture/reports", URI + "?query", URI + "#fragment"])
def test_disallow_alternate_report_locators(settings, value):
    with pytest.raises(ValueError):
        source.require_allowed_source(settings, value)


def test_source_boundaries_require_exact_approved_parent(settings):
    with pytest.raises(HTTPException) as outside:
        source.require_allowed_source(settings, "s3://fixture/reports-other/report.html")
    assert outside.value.status_code == 403


@pytest.mark.parametrize("fail", [False, True])
def test_evidence_scopes_tenant_and_version_to_owning_reference(settings, fail):
    body = source.QeoEvidenceReferenceRequest(
        report_artifact_euid="report",
        evidence_euid="evidence",
        evidence_euid_spec_version=HISTORICAL_SPEC_VERSION,
        tenant_id=uuid4(),
        canonical_uri="https://qeo.invalid/report",
    )

    def create(**kwargs):
        assert source.current_reference_target() == "report"
        assert kwargs["reference_target"] == dict(
            kind="tapdb_object",
            target_tenant_id=str(body.tenant_id),
            target_euid_spec_version=HISTORICAL_SPEC_VERSION,
        )
        if fail:
            raise ValueError("rejected")
        return 201, {"external_object_euid": "reference"}

    service = SimpleNamespace(
        get_artifact=lambda _: {"storage_uri": URI},
        create_external_object=create,
        attach_external_object_relation=lambda **kw: (201, kw),
    )
    with principal_context(ACTOR):
        with pytest.raises(ValueError, match="HTTPS"):
            source.link_evidence(
                service,
                settings,
                body.model_copy(update={"canonical_uri": "http://qeo.invalid/report"}),
            )
        if fail:
            with pytest.raises(ValueError, match="rejected"):
                source.link_evidence(service, settings, body)
        else:
            relation = source.link_evidence(service, settings, body)["relation"]
            assert relation["target_euid"] == "report"
            assert relation["external_object_euid"] == "reference"
        assert source.current_reference_target() is None


def test_scoped_share_predicate_uses_only_the_authoritative_target():
    assert source.share_target_clause(generic_instance).value is False
    with principal_context(ACTOR), source.target_context("report"):
        clause = source.share_target_clause(generic_instance).compile()
        assert {"report", "share_revision", "share_revision_target"} <= set(clause.params.values())
    assert source.current_target() is None


@pytest.fixture
def report(backend, service):
    row = backend.create_instance(
        backend,
        template_code=ARTIFACT_TEMPLATE,
        name="report",
        json_addl={
            "storage_kind": "object",
            "storage_uri": URI,
            "key": "reports/report.html",
            "report_bundle": {
                "schema_version": 1,
                "kind": "multiqc",
                "mode": "standalone",
                "source_key": "reports/report.html",
                "root_key": "reports/",
                "entrypoint": "report.html",
                "include_patterns": ["report.html"],
            },
        },
    )
    row.tenant_id = uuid4()
    share = {
        "status": "active",
        "expires_at": (datetime.now(UTC) + timedelta(days=10)).isoformat(),
        "content_mode": "www",
        "report_bundles": {row.euid: {}},
        "members": [row.euid],
        "euid": "report-share",
        "tenant_id": None,
        "euid_spec_version": "2.0.0",
        "fetch_path": "/fetch/report-share",
        "policy_revision": 2,
    }
    service.list_shares = Mock(return_value=[share])
    service.create_share = Mock(return_value=(201, share))
    service.import_artifact_from_uri = Mock(return_value=(201, service._artifact_response(row)))
    return row, share


@pytest.mark.parametrize(
    "mode", ["existing", "artifact", "new", "ambiguous", "incomplete", "inactive"]
)
def test_report_uses_owner_identity_and_refuses_ineligible_shares(settings, report, service, mode):
    row, share = report
    request = source.QeoSourceRequest(kind="source", value=URI)
    if mode in {"artifact", "incomplete"}:
        request = source.QeoSourceRequest(kind="artifact", value=row.euid)
    if mode == "new":
        service.list_shares.return_value = []
        service.backend.instances[ARTIFACT_TEMPLATE].remove(row)

        def register(**kwargs):
            service.backend.instances[ARTIFACT_TEMPLATE].append(row)
            return 201, service._artifact_response(row)

        service.import_artifact_from_uri.side_effect = register
    if mode == "ambiguous":
        service.backend.instances[ARTIFACT_TEMPLATE].append(row)
    if mode == "incomplete":
        row.json_addl.pop("report_bundle")
    if mode == "inactive":
        share["status"] = "revoked"
    if mode in {"ambiguous", "incomplete", "inactive"}:
        with pytest.raises(
            ValueError,
            match={
                "ambiguous": "Multiple registered",
                "incomplete": "complete MultiQC",
                "inactive": "webshare is inactive",
            }[mode],
        ):
            source.ensure_source(service, settings, request)
        return
    receipt = source.ensure_source(service, settings, request)
    assert receipt["report_artifact_euid"] == row.euid
    assert receipt["report_artifact_tenant_id"] == str(row.tenant_id)
    assert receipt["report_artifact_euid_spec_version"] == HISTORICAL_SPEC_VERSION
    assert receipt["webshare_euid_spec_version"] == "2.0.0"
    assert receipt["webshare_tenant_id"] is None
    assert receipt["report_url"] == "https://fixture.invalid/fetch/report-share"
    if mode == "new":
        assert service.import_artifact_from_uri.call_args.kwargs["source_uri"] == URI
        assert service.create_share.call_args.kwargs["target_euid"] == row.euid
    else:
        service.import_artifact_from_uri.assert_not_called()
        service.create_share.assert_not_called()
