"""Scoped Atlas and Bloom capabilities at the in-memory API boundary."""

import asyncio
import hashlib
import json
from contextlib import nullcontext
from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from daylily_tapdb.euid import HISTORICAL_SPEC_VERSION
from fastapi import HTTPException
from starlette.datastructures import Headers

from dewey_service import plan_evidence as plan
from dewey_service import pool_rule_evaluator as pool
from dewey_service import private_download as private
from dewey_service.registry_access import Principal, principal_context
from dewey_service.services.base import DeweyConflictError, DeweyNotFoundError

DOCUMENT = "selected-analysis-inputs.json"
URI = "s3://fixture/approved/data.json"


@pytest.fixture
def authority():
    return plan.Authority(
        issuer="atlas",
        audience="dewey-plan-evidence",
        tenant_id=uuid4(),
        test_euid="test",
        sku_euid="sku",
        selection_euid="selection",
        claim_euid="claim",
        instance_id="instance",
        attempt_id="attempt",
        input_revision="input",
        job_euid="job",
        execution_euid="execution",
        result_receipt_euid="receipt",
        result_set_euid="set",
        stage="package",
        operation="publish",
        target=DOCUMENT,
        request_key="pilot-" + "a" * 64,
        euid_spec_versions={
            name: HISTORICAL_SPEC_VERSION for name in ("test", "selection", "claim", "execution")
        },
    )


@pytest.fixture
def grant(authority):
    return pool.EvaluatorGrant(
        tenant_id=authority.tenant_id,
        token_sha256=hashlib.sha256(b"fixture").hexdigest(),
        approval_euid="approval",
        approval_revision="approved",
    )


@pytest.fixture
def request_for(authority, grant):
    settings = SimpleNamespace(
        atlas_plan_evidence_tests={"test": {"tenant_id": authority.tenant_id, "sku_euid": "sku"}},
        atlas_preview_origin="https://atlas.invalid",
        pool_rule_evaluator_grant=[grant],
    )
    record = dict(
        artifact_euid="approval",
        euid_spec_version="1.0.1",
        version_id="approved",
        location_revision=5,
        tenant_id=str(grant.tenant_id),
        storage_kind="object",
        storage_backend="s3",
        storage_uri=URI,
        producer_system="atlas",
        producer_object_euid="test",
        original_filename=DOCUMENT,
    )
    service = SimpleNamespace(
        backend=SimpleNamespace(session_scope=lambda **kw: nullcontext(Mock())),
        _registry_record=Mock(return_value=SimpleNamespace(uid="approval")),
        _artifact_response=Mock(return_value=record),
        registry_download=Mock(return_value={"receipt": "download"}),
        create_upload_session=Mock(return_value=(201, {"upload": "file"})),
        complete_upload_session=Mock(return_value=(200, {"file": "record"})),
    )

    def make(path, method="GET", *, body=None, key=None, query="", headers=None):
        pairs = {"Authorization": "Bearer fixture", **(headers or {})}
        if key:
            pairs["Idempotency-Key"] = key
        return SimpleNamespace(
            state=SimpleNamespace(),
            app=SimpleNamespace(state=SimpleNamespace(settings=settings, service=service)),
            method=method,
            url=SimpleNamespace(path=path, query=query),
            headers=Headers(pairs),
            json=AsyncMock(return_value=body),
        )

    return SimpleNamespace(make=make, settings=settings, service=service, record=record)


def assert_denied(status, fn, *args, **kwargs):
    with pytest.raises(HTTPException) as error:
        fn(*args, **kwargs)
    assert error.value.status_code == status


@pytest.fixture
def issuer(monkeypatch, authority):
    result = Mock(status_code=200)
    result.json.return_value = authority.model_dump(mode="json")
    post = AsyncMock(return_value=result)
    client = AsyncMock()
    client.__aenter__.return_value = SimpleNamespace(post=post)
    monkeypatch.setattr(plan.httpx, "AsyncClient", Mock(return_value=client))
    return post


@pytest.mark.parametrize(
    "condition,status",
    [
        ("private", 403),
        ("unenrolled", 403),
        ("transport", 503),
        ("refused", 401),
        ("unavailable", 503),
        ("invalid", 503),
        ("different_sku", 403),
        ("different_tenant", 403),
    ],
)
def test_atlas_authority_is_private_and_tenant_bound(request_for, issuer, condition, status):
    req = request_for.make(plan.UPLOADS, "POST", query="extra" if condition == "private" else "")
    settings = request_for.settings
    if condition == "unenrolled":
        settings.atlas_plan_evidence_tests = {}
    elif condition == "transport":
        issuer.side_effect = httpx.ConnectError("offline")
    elif condition in {"refused", "unavailable"}:
        issuer.return_value.status_code = status
    elif condition == "invalid":
        issuer.return_value.json.return_value = {}
    elif condition == "different_sku":
        settings.atlas_plan_evidence_tests["test"]["sku_euid"] = "other"
    elif condition == "different_tenant":
        settings.atlas_plan_evidence_tests["test"]["tenant_id"] = uuid4()
    assert_denied(status, asyncio.run, plan.authority_for(req, "fixture"))
    request_for.service.create_upload_session.assert_not_called()


def test_atlas_upload_pins_issuer_document_and_attempt(request_for, authority, issuer):
    body = dict(
        artifact_type="analysis-input-manifests",
        original_filename=DOCUMENT,
        content_type="application/json",
        producer_system="atlas",
        producer_object_euid="test",
    )
    request = request_for.make(
        plan.UPLOADS, "POST", key=authority.request_key + ":begin", body=body
    )
    assert asyncio.run(plan.handle(request, "fixture")).status_code == 201
    issuer.assert_awaited_once_with(
        "https://atlas.invalid" + plan.RESOLVER, headers={"X-Atlas-Plan-Evidence": "fixture"}
    )
    finish = authority.document_key() + ":complete"
    req = request_for.make(
        plan.UPLOADS + "/file/complete", "POST", key=authority.request_key + ":complete", body={}
    )
    assert asyncio.run(plan.handle(req, "fixture")).status_code == 200
    assert request_for.service.complete_upload_session.call_args.kwargs["idempotency_key"] == finish
    signed = {"atlas_plan_evidence": authority.document_binding()}
    plan.require_upload(signed, authority, finish)
    plan.require_upload({}, None, None)
    assert_denied(403, plan.require_upload, signed, None, finish)
    assert_denied(403, plan.require_upload, signed, authority, finish + "x")
    assert_denied(403, plan.perform, req, authority, body)
    assert_denied(403, plan.perform, request, authority, {})
    assert_denied(
        403, plan.perform, request, authority.model_copy(update={"stage": "release"}), body
    )
    assert_denied(403, plan.perform, request_for.make(plan.UPLOADS, "POST"), authority, body)


@pytest.mark.parametrize(
    "error,status",
    [(DeweyNotFoundError(), 404), (DeweyConflictError(), 409), (ValueError(), 422), (None, 422)],
)
def test_plan_errors_preserve_status(request_for, authority, issuer, error, status):
    req = request_for.make(
        plan.UPLOADS + "/file/complete", "POST", key=authority.request_key + ":complete", body={}
    )
    if error is None:
        req.json.side_effect = ValueError()
    else:
        request_for.service.complete_upload_session.side_effect = error
    assert_denied(status, asyncio.run, plan.handle(req, "fixture"))


def test_plan_read_enforces_revision_scope_and_download_right(request_for, authority, monkeypatch):
    record = request_for.record
    service = request_for.service
    read = authority.model_copy(
        update={"operation": "read", "stage": "release", "target": "approval"}
    )
    assert_denied(403, plan.authorized_record, service, read)
    meta = read.model_copy(
        update={"read_source": plan.ReadSource(kind="pinned", revision="approved")}
    )
    assert_denied(403, plan.perform, request_for.make("/api/v1/artifacts/other"), meta, None)
    result = plan.perform(request_for.make("/api/v1/artifacts/approval"), meta, None)
    assert json.loads(result.body) == record
    access = request_for.make("/api/v1/records/approval/access", "POST")
    assert_denied(403, plan.perform, access, meta, {"ttl_seconds": 300})
    read = meta.model_copy(
        update={"read_source": meta.read_source.model_copy(update={"download": True})}
    )
    assert_denied(403, plan.perform, access, read, {})
    assert plan.perform(access, read, {"ttl_seconds": 300}).status_code == 200
    assert service.registry_download.call_args.kwargs["expected_location"] == (URI, "approved")
    download = Mock(return_value="receipt")
    monkeypatch.setattr(private, "serve_private_download", download)
    assert (
        plan.perform(request_for.make("/api/v1/storage/downloads/receipt"), read, None) == "receipt"
    )
    assert download.call_args.kwargs["pinned_record"] == record
    record["version_id"] = "wrong"
    assert_denied(403, plan.authorized_record, service, read)
    record["tenant_id"] = str(uuid4())
    assert_denied(403, plan.authorized_record, service, read)


def test_native_document_requires_all_four_owner_declarations(request_for, authority, monkeypatch):
    observed = []

    def target(service, euid, tenant, kind, *, target_euid_spec_version):
        observed.append((service, euid, tenant, kind, target_euid_spec_version))
        return euid

    monkeypatch.setattr(plan, "TapDBObjectTarget", target)
    monkeypatch.setattr(plan, "ExternalLinkSpec", SimpleNamespace)
    attach = Mock()
    monkeypatch.setattr(plan, "attach_observed_reference", attach)
    plan.retain_evidence(Mock(), Mock(), authority)
    assert [o[1] for o in observed] == ["test", "claim", "selection", "execution"]
    assert all(o[2] == authority.tenant_id and o[4] == HISTORICAL_SPEC_VERSION for o in observed)
    assert [c.args[2].relationship_type for c in attach.call_args_list] == [
        row[0] for row in plan.links(authority)
    ]
    read = authority.model_copy(
        update={
            "read_source": plan.ReadSource(kind="plan_document"),
            "operation": "read",
            "stage": "release",
            "target": "approval",
        }
    )
    resolver = Mock()
    resolver.resolve.return_value = SimpleNamespace(is_deleted=False, uid="owner")
    monkeypatch.setattr(plan, "ExternalReferenceService", Mock(return_value=resolver))
    assert plan.authorized_record(request_for.service, read) == (request_for.record, True)
    resolver.resolve.return_value = None
    assert_denied(403, plan.authorized_record, request_for.service, read)


def test_pool_grant_has_tenant_namespace_and_pinned_revision(request_for, grant):
    assert pool.evaluator_grants(None) == []
    assert pool.evaluator_grants(grant) == [grant]
    assert grant.namespace == "pool-rule-evaluations/" + str(grant.tenant_id)
    service = request_for.service
    request_for.record["version_id"] = "changed"
    assert_denied(409, pool.pinned_approval, service, grant)
    request_for.settings.pool_rule_evaluator_grant = [grant, grant]
    assert_denied(
        503, asyncio.run, pool.handle(request_for.make("/api/v1/records/approval"), "fixture")
    )


def test_pool_upload_is_scoped_to_one_evaluation(request_for, grant, backend):
    key = "pool-rule-evaluation/" + "a" * 64
    data = dict(
        artifact_type="pool_index_rule_evaluation",
        original_filename="a" * 64 + ".json",
        content_type="application/json",
        producer_system="bloom",
        producer_object_euid="proposal",
        metadata={"evaluation_id": key},
    )

    def start(body):
        return asyncio.run(
            pool.handle(
                request_for.make(pool.UPLOADS, "POST", body=body, key=key + ":begin"), "fixture"
            )
        )

    assert_denied(422, start, {})
    assert_denied(422, start, {**data, "metadata": {}})
    assert_denied(422, start, {**data, "original_filename": "unexpected.json"})
    assert start(data).status_code == 201
    finish = request_for.make(
        pool.UPLOADS + "/file/complete", "POST", body={}, key=key + ":complete"
    )
    assert asyncio.run(pool.handle(finish, "fixture")).status_code == 200
    scoped = "pool-rule:" + str(grant.tenant_id) + ":" + key + ":complete"
    payload = {**data, "pool_rule_grant": grant.binding()}
    pool.require_signed_upload(payload, grant, scoped)
    pool.require_signed_upload({}, None, None)
    assert_denied(403, pool.require_signed_upload, payload, None, scoped)
    assert_denied(403, pool.require_signed_upload, payload, grant, "other")
    service = request_for.service
    service.backend.create_instance = backend.create_instance
    service.backend.create_lineage = backend.create_lineage
    artifact = SimpleNamespace(uid=1000)
    pool.retain_evidence(service, backend, artifact, payload, grant)
    [link] = backend.lineages
    assert link.relationship_type == "has_storage_operation"
    assert link.child_instance.json_addl["evaluation_id"] == key


@pytest.mark.parametrize(
    "error,status", [(DeweyNotFoundError(), 404), (DeweyConflictError(), 409), (ValueError(), 400)]
)
def test_pool_error_mapping(request_for, error, status):
    request_for.service._registry_record.side_effect = error
    assert_denied(
        status, asyncio.run, pool.handle(request_for.make("/api/v1/records/approval"), "fixture")
    )


def test_pool_only_exposes_its_approval_and_private_receipt(request_for, monkeypatch):
    path = "/api/v1/records/approval"
    req = request_for.make(path)
    assert_denied(401, asyncio.run, pool.handle(req, "unrecognized"))
    assert_denied(
        403, asyncio.run, pool.handle(request_for.make(path, query="selector"), "fixture")
    )
    assert_denied(403, asyncio.run, pool.handle(request_for.make("/account"), "fixture"))
    bad = request_for.make(path + "/access", "POST", body={"extra": True})
    assert_denied(422, asyncio.run, pool.handle(bad, "fixture"))
    bad.json.side_effect = json.JSONDecodeError("invalid", "", 0)
    assert_denied(422, asyncio.run, pool.handle(bad, "fixture"))
    record = json.loads(asyncio.run(pool.handle(req, "fixture")).body)
    assert "storage_uri" not in record and record["version_id"] == "approved"
    assert record["euid_spec_version"] == request_for.record["euid_spec_version"]
    assert (
        asyncio.run(
            pool.handle(request_for.make(path + "/access", "POST", body={}), "fixture")
        ).status_code
        == 200
    )
    download = Mock(return_value="receipt")
    monkeypatch.setattr(private, "serve_private_download", download)
    assert (
        asyncio.run(pool.handle(request_for.make("/api/v1/storage/downloads/receipt"), "fixture"))
        == "receipt"
    )
    assert download.call_args.kwargs["pinned_record"] == request_for.record


@pytest.fixture
def receipt(service, backend, storage):
    data = {
        "actor": "fixture-service-operator",
        "operation": "download_issued",
        "version_id": "approved",
        "uri": URI,
        "expires_in": 300,
        "created_at": datetime.now(UTC).isoformat(),
        "inline_type": None,
        "etag": "file-etag",
    }
    from dewey_service.registry_access import OPERATION_TEMPLATE

    row = backend.create_instance(
        backend, template_code=OPERATION_TEMPLATE, name="download receipt", json_addl=data
    )
    service.require_storage_access = Mock()
    storage.object_response = Mock(
        return_value={
            "ContentLength": 4,
            "ETag": "file-etag",
            "Body": BytesIO(b"data"),
        }
    )
    return row


@pytest.mark.parametrize("method", ["GET", "HEAD", "RANGE"])
def test_private_response_is_version_bound_and_never_a_bearer_url(
    service, storage, request_for, receipt, method
):
    headers = {}
    if method == "RANGE":
        headers["Range"] = "bytes=0-3"
        storage.object_response.return_value["ContentRange"] = "bytes 0-3/4"
    request = request_for.make("/download", "HEAD" if method == "HEAD" else "GET", headers=headers)
    response = private.serve_private_download(
        receipt.euid, request, service, pinned_record=request_for.record
    )
    assert response.status_code == (206 if method == "RANGE" else 200)
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["Content-Disposition"].startswith("attachment")
    args = storage.object_response.call_args.kwargs
    assert args["version_id"] == "approved" and args["if_match"] == "file-etag"
    assert args["byte_range"] == headers.get("Range")
    if method == "HEAD":
        assert response.body == b""
    else:

        async def read():
            return b"".join([part async for part in response.body_iterator])

        assert asyncio.run(read()) == b"data"
        assert storage.object_response.return_value["Body"].closed


@pytest.mark.parametrize(
    "changes,status",
    [
        ({"actor": "other"}, 403),
        ({"expires_in": 0}, 410),
        ({"version_id": "different"}, 403),
        ({"operation": "unrelated"}, 403),
    ],
)
def test_receipt_denials_precede_byte_access(
    service, storage, request_for, receipt, changes, status
):
    receipt.json_addl.update(changes)
    assert_denied(
        status,
        private.stream_current_receipt,
        receipt.euid,
        request_for.make("/download"),
        service,
        pinned_record=request_for.record,
    )
    storage.object_response.assert_not_called()


def test_invalid_ranges_and_non_pdf_receipts_are_rejected(service, storage, request_for, receipt):
    req = request_for.make("/download", headers={"range": "bytes=1-2,3-4"})
    assert_denied(416, private.stream_current_receipt, receipt.euid, req, service)
    assert_denied(415, private.stream_current_receipt, receipt.euid, req, service, pdf_page=True)
    receipt.json_addl["inline_type"] = "application/pdf"
    assert_denied(416, private.stream_current_receipt, receipt.euid, req, service, pdf_page=True)
    storage.object_response.assert_not_called()


def test_pdf_preview_uses_approved_receipt_and_render_path(
    service, request_for, receipt, monkeypatch
):
    receipt.json_addl["inline_type"] = "application/pdf"
    monkeypatch.setattr("dewey_service.atlas_pdf_preview.render_first_page", lambda body: b"page")
    response = private.stream_current_receipt(
        receipt.euid, request_for.make("/download"), service, pdf_page=True
    )
    assert response.body == b"page" and response.media_type == "image/png"


def test_service_cannot_claim_human_receipt(service, request_for, receipt):
    actor = Principal(subject="another-service", service=True, roles=("READ_ONLY",))
    with principal_context(actor):
        assert_denied(
            403,
            private.serve_private_download,
            receipt.euid,
            request_for.make("/download"),
            service,
        )


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_session_record_download_rechecks_permission_after_issuance(
    service, request_for, receipt, storage, method
):
    from dewey_service import atlas_session_records as records

    person = Principal(
        subject="staff",
        email="staff@staff.example.invalid",
        internal=True,
        email_verified=True,
        roles=("ADMIN",),
    )
    receipt.json_addl.update(
        actor=person.subject,
        inline_type="application/pdf",
        uri=f"s3://{service.managed_storage_bucket}/{records.prefix(service)}file/original.pdf",
    )
    request = request_for.make("/download", method)
    grant = {"subject": person.subject, "hipaa": True}
    with principal_context(person), records.permission_request(person, lambda: grant):
        response = private.stream_current_receipt(receipt.euid, request, service)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "private, no-store"
    storage.object_response.reset_mock()
    grant["hipaa"] = False
    with principal_context(person), records.permission_request(person, lambda: grant):
        assert_denied(403, private.stream_current_receipt, receipt.euid, request, service)
        assert_denied(
            403, private.stream_current_receipt, receipt.euid, request, service, pdf_page=True
        )
    storage.object_response.assert_not_called()
