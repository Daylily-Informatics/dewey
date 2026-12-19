"""Managed reservations preserve the declared operation and owner across retries."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from dewey_service.atlas_documents import registration_context
from dewey_service.registry_access import principal
from dewey_service.tapdb_backend import IDEMPOTENCY_TEMPLATE
from tests.test_evidence_owner_boundaries import authority as authority
from tests.test_evidence_owner_boundaries import grant as grant


def create(service, key="upload", **options):
    return service.create_upload_session(
        artifact_type="other",
        original_filename="example.json",
        content_type="application/json",
        producer_system="atlas",
        producer_object_euid=None,
        description="fixture",
        lock_after_import=False,
        idempotency_key=key,
        **options,
    )[1]


def complete(service, upload, key="finish", metadata=None, **options):
    return service.complete_upload_session(
        upload_token=upload["upload_token"],
        checksums={},
        metadata=metadata,
        idempotency_key=key,
        **options,
    )


def store(storage, upload):
    storage.seed_object(
        bucket=upload["bucket"], key=upload["key"], size=32, version_id="file-version"
    )


def test_receiving_reservation_renews_only_its_original_location_and_owner(
    service, storage, backend
):
    metadata = {"registration_source": "atlas_receiving", "atlas_document_role": "other"}
    settings = SimpleNamespace(external_broker_handoff_exchange_url="https://issuer.invalid")
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings)))
    claims = {"delegated_tenant_id": str(uuid4()), "operation_id": "upload"}
    with registration_context(request, principal(), claims, metadata, "upload"):
        original = create(service, metadata=metadata)
        assert create(service, metadata=metadata) == original
        record = backend.instances[IDEMPOTENCY_TEMPLATE][0]
        record.json_addl["response"]["created_at"] = "2000-01-01T00:00:00Z"
        renewed = create(service, metadata=metadata)
        assert renewed["created_at"] != record.json_addl["response"]["created_at"]
        assert renewed["key"] == original["key"]
        store(storage, renewed)
        with pytest.raises(ValueError, match="role"):
            complete(service, renewed, metadata={"atlas_document_role": "other-role"})
        status, receipt = complete(service, renewed)
        assert status == 201 and receipt["version_id"] == "file-version"
        assert receipt["euid_spec_version"] and "tenant_id" in receipt
        assert complete(service, renewed) == (status, receipt)
        assert any(edge.relationship_type == "has_storage_operation" for edge in backend.lineages)
    with pytest.raises(HTTPException, match="original Atlas"):
        complete(service, renewed)


def test_pool_evaluator_reservation_needs_identical_grant_and_operation(
    service, storage, grant, monkeypatch
):
    evaluation = "pool-rule-evaluation/" + "a" * 64
    upload = create(service, metadata={"evaluation_id": evaluation}, pool_rule_grant=grant)
    assert grant.namespace in upload["key"]
    store(storage, upload)
    with pytest.raises(HTTPException, match="evaluator"):
        complete(service, upload)
    with pytest.raises(HTTPException, match="differ"):
        complete(service, upload, pool_rule_grant=grant)
    verify = Mock()
    monkeypatch.setattr("dewey_service.pool_rule_evaluator.pinned_approval", verify)
    status, _ = complete(
        service,
        upload,
        key=f"pool-rule:{grant.tenant_id}:{evaluation}:complete",
        pool_rule_grant=grant,
    )
    assert status == 201
    verify.assert_called_once_with(service, grant)


def test_plan_document_uses_tenant_namespace_and_scoped_completion(
    service, storage, authority, monkeypatch
):
    upload = create(service, metadata={}, plan_evidence=authority)
    assert f"atlas-plan-evidence/{authority.tenant_id}/" in upload["key"]
    store(storage, upload)
    with pytest.raises(HTTPException, match="original Plan"):
        complete(service, upload)
    retained = Mock()
    monkeypatch.setattr("dewey_service.plan_evidence.retain_evidence", retained)
    status, receipt = complete(
        service, upload, key=authority.document_key() + ":complete", plan_evidence=authority
    )
    assert status == 201 and receipt["artifact_euid"] == retained.call_args.args[1].euid
    assert retained.call_args.args[2] is authority
