"""Dewey result projection and supplemental digest evidence over an in-memory registry."""

import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from daylily_tapdb.euid import HISTORICAL_SPEC_VERSION

from dewey_service import analysis_result_registration as registration
from dewey_service import registered_multiqc_digest as collection
from dewey_service.analysis_snapshot import SCHEMA, bind_snapshot
from dewey_service.sequencer_run_contracts import RegistrationReceipt
from dewey_service.services.base import DeweyConflictError, DeweyNotFoundError
from dewey_service.services.sequencer_runs import ANALYSIS_RESULTS_EVENT_TYPE
from dewey_service.tapdb_backend import (
    ARTIFACT_SET_TEMPLATE,
    ARTIFACT_TEMPLATE,
    EXTERNAL_OBJECT_TEMPLATE,
    IDEMPOTENCY_TEMPLATE,
)

ROOT = "s3://results-fixture/analysis/"
DIGEST = "f" * 64


@pytest.fixture(params=["historical", "snapshot"])
def accepted(service, backend, monkeypatch, request):
    snapshot = request.param == "snapshot"

    def create(template, **fields):
        return backend.create_instance(
            backend, template_code=template, name="result fixture", json_addl=fields
        )

    result = create(ARTIFACT_SET_TEMPLATE, artifact_set_type="analysis_results")
    result.tenant_id = uuid4()
    root = create(ARTIFACT_TEMPLATE, storage_kind="prefix", storage_uri=ROOT)
    root.euid_spec_version = "2.0.0"
    execution = "fixture-execution"
    member = create(
        ARTIFACT_TEMPLATE,
        storage_kind="object",
        storage_uri=ROOT + "report.html",
        version_id="file-version",
        producer_system="ursa",
        producer_object_euid=execution,
        size=19,
    )
    measurement = {
        "storage_uri": member.json_addl["storage_uri"],
        "size_bytes": 19,
        "sha256": DIGEST,
    }
    bound = dict(
        target_service_id="ursa",
        target_object_kind="analysis_execution",
        target_object_euid=execution,
        target_euid_spec_version=HISTORICAL_SPEC_VERSION,
        target_tenant_id=str(uuid4()),
    )
    reference = create(EXTERNAL_OBJECT_TEMPLATE)
    reference.json_addl["properties"] = bound.copy()
    native_create = backend.create_lineage

    def edge(session, *, parent, child, relationship_type, properties=None):
        row = native_create(
            session, parent=parent, child=child, relationship_type=relationship_type
        )
        row.euid = f"fixture-edge-{row.uid}"
        row.json_addl = {"properties": properties or {}}
        return row

    monkeypatch.setattr(backend, "create_lineage", edge)
    membership = edge(backend, parent=result, child=root, relationship_type="artifact_set_member")
    edge(backend, parent=result, child=member, relationship_type="artifact_set_member")
    facts = {
        "analysis_euid": execution,
        "result_status": "succeeded",
        "command_id": "fixture-command",
        "manifest_sha256": "b" * 64,
    }
    result.json_addl["metadata"] = {
        **facts,
        "result_root_uri": ROOT,
        "supplemental_qeo_collection": True,
        "multiqc_packages": [{"files": [measurement]}],
        "euid_spec_versions": {execution: bound["target_euid_spec_version"]},
        "euid_tenant_ids": {execution: bound["target_tenant_id"]},
    }
    artifact_set = service._artifact_set_response(backend, result)
    members = {item["artifact_euid"]: item for item in artifact_set["members"]}
    event, envelope = service._create_outbox_event(
        backend,
        event_type=ANALYSIS_RESULTS_EVENT_TYPE,
        payload={**facts, "artifact_set_euid": result.euid},
        correlation_id="fixture-correlation",
        causation_id="fixture-request",
    )
    receipt, receipt_body = service._create_receipt(
        backend,
        receipt=RegistrationReceipt(
            request_id="fixture-request",
            idempotency_key="result",
            artifact_set_euid=result.euid,
            registration_kind="analysis_results",
            status="registered",
            registered_at="2026-12-01T00:00:00+00:00",
            registered_artifacts=[
                {"artifact_euid": euid, "storage_uri": item["storage_uri"]}
                for euid, item in members.items()
            ],
            outbox_event_euid=event.euid,
        ),
    )
    original = {
        "artifact_set": artifact_set,
        "manifest": service._manifest_rows(list(members.values())),
        **service._registration_owners(receipt, event, artifact_set, members),
    }
    response = {
        **original,
        "manifest_sha256": facts["manifest_sha256"],
        "outbox_event": envelope,
        "receipt_euid": receipt.euid,
        "receipt": receipt_body,
    }
    journal = create(
        IDEMPOTENCY_TEMPLATE,
        idempotency_lookup_key="analysis_results.register:result",
        response=deepcopy(response),
    )
    if snapshot:
        receipt.json_addl["analysis_snapshot"] = {"schema": SCHEMA, **original}
        bind_snapshot(service, backend, result, receipt, event, [root, member])
    else:
        response = journal.json_addl["response"]
    owner_source = result if snapshot else root
    assertion = edge(
        backend,
        parent=owner_source,
        child=reference,
        relationship_type="produced_by_analysis_execution",
        properties={
            "asserted_at": receipt_body["registered_at"],
            "assertion_authority": "dewey.analysis_results.register",
            "assertion_provenance": json.dumps(
                {
                    "contract": "analysis_results.v1",
                    "source": "native_analysis_results_request",
                    "path": "",
                }
            ),
        },
    )
    declarations = [bound]

    class References:
        def __init__(self, session):
            assert session is backend

        def list_for_source(self, source, **criteria):
            assert source is owner_source
            assert criteria == dict(
                relationship_type="produced_by_analysis_execution",
                assertion_authority="dewey.analysis_results.register",
                limit=2,
            )
            return {"items": declarations}

        def resolve(self, target):
            assert target.target_object_euid == execution
            assert target.target_euid_spec_version == HISTORICAL_SPEC_VERSION
            assert str(target.target_tenant_id) == str(bound["target_tenant_id"])
            return reference

    # Keep local fixture labels outside the Meridian codec. The real native
    # target constructor is covered by the TapDB adoption tests.
    monkeypatch.setattr(registration, "TapDBObjectTarget", SimpleNamespace)
    monkeypatch.setattr(registration, "ExternalReferenceService", References)
    return SimpleNamespace(
        service=service,
        result=result,
        root=root,
        member=member,
        receipt=receipt,
        event=event,
        snapshot=snapshot,
        owner_source=owner_source,
        journal=journal,
        membership=membership,
        assertion=assertion,
        declarations=declarations,
        reference=reference,
        response=response,
    )


@pytest.mark.parametrize("provided", [False, True])
def test_projection_uses_original_receipt_and_each_independent_owner_binding(accepted, provided):
    a = accepted
    options = {}
    if provided:
        options = dict(
            session=a.service.backend,
            result_set=a.result,
            receipt_euid=a.receipt.euid,
            selected_files=[a.member.euid],
        )
        a.declarations[0]["target_tenant_id"] = None
        a.reference.json_addl["properties"]["target_tenant_id"] = None
        a.response["artifact_set"]["metadata"]["euid_tenant_ids"]["fixture-execution"] = None
    result = registration.analysis_result_registration(a.service, a.result.euid, **options)
    assert (
        result["euid_spec_version"]
        == result["receipt_euid_spec_version"]
        == HISTORICAL_SPEC_VERSION
    )
    assert result["root_euid_spec_version"] == "2.0.0"
    assert result["root_euid"] == a.root.euid
    assert result["tenant_id"] == str(a.result.tenant_id)
    assert result["root_tenant_id"] is None
    assert result["execution_relationship"].items() >= a.declarations[0].items()
    assert result["execution_relationship"]["source_euid"] == a.owner_source.euid
    assert result["outbox_event_euid"] == a.event.euid
    assert result["root_member_lineage_euid"] == a.membership.euid
    if provided:
        assert result["original_files"] == [a.response["artifact_set"]["members"][1]]
        assert "manifest" not in result
    else:
        assert result["original_files"] == a.response["artifact_set"]["members"]
        for key in ("manifest", "euid_spec_versions", "euid_tenant_ids"):
            assert result[key] == a.response[key]


@pytest.mark.parametrize(
    "change",
    [
        lambda a: setattr(a.receipt, "is_deleted", True),
        lambda a: a.receipt.json_addl.update(status="failed"),
        lambda a: setattr(a.event, "is_deleted", True),
        lambda a: a.event.json_addl["payload"].update(result_status="failed"),
        lambda a: a.receipt.json_addl.update(registered_artifacts=[]),
        lambda a: setattr(a.membership, "is_deleted", True),
        lambda a: a.response["artifact_set"]["members"].pop(0),
        lambda a: a.response["artifact_set"]["members"][0].update(location_revision=None),
        lambda a: a.declarations.clear(),
        lambda a: a.declarations[0].update(target_service_id="unknown"),
        lambda a: setattr(a.reference, "is_deleted", True),
        lambda a: a.assertion.json_addl["properties"].update(assertion_provenance="broken"),
        lambda a: a.assertion.json_addl["properties"].update(assertion_authority="unknown"),
    ],
)
def test_projection_rejects_unattested_results(accepted, change):
    change(accepted)
    with pytest.raises(DeweyConflictError):
        registration.analysis_result_registration(accepted.service, accepted.result.euid)


def test_only_historical_registrations_depend_on_the_retry_journal(accepted):
    a = accepted
    a.journal.is_deleted = True
    if a.snapshot:
        result = registration.analysis_result_registration(a.service, a.result.euid)
        assert result["original_files"] == a.response["artifact_set"]["members"]
        digest = collection.bind_registered_member(a.service, a.receipt.euid, a.member.euid)
        assert digest["sha256"] == DIGEST
    else:
        with pytest.raises(DeweyConflictError, match="no original member evidence"):
            registration.analysis_result_registration(a.service, a.result.euid)
        with pytest.raises(DeweyConflictError, match="no original member evidence"):
            collection.bind_registered_member(a.service, a.receipt.euid, a.member.euid)


def test_projection_requires_an_analysis_result_set(accepted):
    with pytest.raises(DeweyNotFoundError):
        registration.analysis_result_registration(accepted.service, accepted.root.euid)


def test_collection_binds_one_digest_edge_and_replays_without_mutation(accepted):
    a = accepted
    first = collection.bind_registered_member(a.service, a.receipt.euid, a.member.euid)
    prior_revision = a.member.record_revision
    assert collection.bind_registered_member(a.service, a.receipt.euid, a.member.euid) == first
    assert a.member.record_revision == prior_revision
    assert a.member.json_addl["checksums"] == {"sha256": DIGEST}
    assert a.member.json_addl["metadata"]["sha256_evidence"] == collection.SOURCE
    [edge] = [
        e
        for e in a.service.backend.lineages
        if e.relationship_type == "sha256_measured_in_registration"
    ]
    assert edge.parent_instance is a.member and edge.child_instance is a.receipt
    assert first["lineage_euid"] == edge.euid


@pytest.mark.parametrize(
    "change",
    [
        lambda a: a.receipt.json_addl.update(registration_kind="different"),
        lambda a: setattr(a.event, "is_deleted", True),
        lambda a: a.response["artifact_set"]["metadata"].update(supplemental_qeo_collection=False),
        lambda a: a.event.json_addl["payload"].update(result_status="failed"),
        lambda a: a.response["artifact_set"]["metadata"]["multiqc_packages"][0]["files"][0].update(
            size_bytes=22
        ),
        lambda a: a.response["artifact_set"]["members"][1].update(producer_system="different"),
        lambda a: a.member.json_addl.update(version_id="changed"),
        lambda a: a.member.json_addl.update(checksums={"sha256": "e" * 64}),
    ],
)
def test_collection_rejects_unrelated_or_changed_results(accepted, change):
    change(accepted)
    with pytest.raises(DeweyConflictError):
        collection.bind_registered_member(
            accepted.service, accepted.receipt.euid, accepted.member.euid
        )


def test_collection_rejects_incomplete_registered_member_lineage(accepted):
    accepted.member.is_deleted = True
    with pytest.raises(DeweyConflictError, match="member lineage"):
        collection.bind_registered_member(
            accepted.service, accepted.receipt.euid, accepted.member.euid
        )


def test_collection_reports_missing_rows(accepted):
    a = accepted
    with pytest.raises(DeweyNotFoundError):
        collection.bind_registered_member(a.service, a.receipt.euid, "fixture-missing-member")
    a.receipt.is_deleted = True
    with pytest.raises(DeweyNotFoundError, match="Registration receipt not found"):
        collection.bind_registered_member(a.service, a.receipt.euid, a.member.euid)


def test_bulk_collection_does_not_remeasure_or_use_non_supplemental_inputs(accepted):
    a = accepted
    a.response["artifact_set"]["members"][1]["checksums"] = {"sha256": DIGEST}
    assert collection.bind_collection_digests(a.service, a.service.backend, a.response) == []
    a.response["artifact_set"]["metadata"]["supplemental_qeo_collection"] = False
    assert collection.bind_collection_digests(a.service, a.service.backend, a.response) == []
