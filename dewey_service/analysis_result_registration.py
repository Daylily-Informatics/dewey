"""Frozen terminal registration and its producer execution assertion."""

from __future__ import annotations

import json
from contextlib import nullcontext
from typing import get_args

from daylily_tapdb import generic_instance_lineage
from daylily_tapdb.euid import binding_spec_version
from daylily_tapdb.external_references import ExternalReferenceService, TapDBObjectTarget
from fastapi import HTTPException

from dewey_service.analysis_snapshot import original_registration, receipt_for
from dewey_service.registry_access import Principal
from dewey_service.sequencer_run_contracts import TerminalResultStatus
from dewey_service.services.base import DeweyConflictError, DeweyNotFoundError
from dewey_service.tapdb_backend import (
    normalize_instance_payload,
)


def _link(session, parent, child, relationship):
    edges = (
        session.query(generic_instance_lineage)
        .filter_by(
            parent_instance_uid=parent.uid,
            child_instance_uid=child.uid,
            relationship_type=relationship,
            is_deleted=False,
        )
        .limit(2)
        .all()
    )
    if len(edges) != 1:
        raise DeweyConflictError(f"The result registration has no unique {relationship} link")
    return edges[0]


def _scope(row):
    return str(row.tenant_id) if row.tenant_id is not None else None


def _execution_relationship(session, source, execution_euid):
    # TapDB projects the stored reference under its native specification. A
    # historical binding cannot be inferred from the display EUID.
    references = ExternalReferenceService(session)
    relation = "produced_by_analysis_execution"
    matches = references.list_for_source(
        source,
        relationship_type=relation,
        assertion_authority="dewey.analysis_results.register",
        limit=2,
    )["items"]
    if len(matches) != 1:
        raise DeweyConflictError("The registered result needs exactly one execution assertion")
    bound = matches[0]
    if (
        bound.get("target_service_id") != "ursa"
        or bound.get("target_object_euid") != execution_euid
        or bound.get("target_object_kind") != "analysis_execution"
    ):
        raise DeweyConflictError("Execution assertion and owner receipt disagree")
    from uuid import UUID

    target = TapDBObjectTarget(
        target_service_id="ursa",
        target_object_kind="analysis_execution",
        target_object_euid=execution_euid,
        target_euid_spec_version=bound["target_euid_spec_version"],
        target_tenant_id=UUID(bound["target_tenant_id"]) if bound.get("target_tenant_id") else None,
    )
    reference = references.resolve(target)
    if reference is None or reference.is_deleted:
        raise DeweyConflictError("The registered execution has no active owner reference")
    edge = _link(session, source, reference, "produced_by_analysis_execution")
    target_fields = (reference.json_addl or {}).get("properties", {})
    assertion = (edge.json_addl or {}).get("properties", {})
    try:
        provenance = json.loads(assertion["assertion_provenance"])
    except (KeyError, ValueError, TypeError):
        provenance = None
    if (
        target_fields.get("target_object_kind") != "analysis_execution"
        or assertion.get("assertion_authority") != "dewey.analysis_results.register"
        or provenance
        != {
            "contract": "analysis_results.v1",
            "source": "native_analysis_results_request",
            "path": "",
        }
    ):
        raise DeweyConflictError("The execution reference does not attest this registration")
    return {
        "source_kind": source.type,
        "source_euid": source.euid,
        "asserted_at": assertion["asserted_at"],
        "assertion_provenance": assertion["assertion_provenance"],
        "lineage_euid": edge.euid,
        "lineage_euid_spec_version": binding_spec_version(edge.euid_spec_version),
        "external_reference_euid_spec_version": binding_spec_version(reference.euid_spec_version),
        "lineage_revision": edge.record_revision,
        "relationship_type": edge.relationship_type,
        "external_reference_euid": reference.euid,
        "assertion_authority": assertion["assertion_authority"],
        "target_service_id": target_fields["target_service_id"],
        "target_object_euid": target_fields["target_object_euid"],
        "target_euid_spec_version": target.target_euid_spec_version,
        "target_object_kind": target_fields["target_object_kind"],
        "target_tenant_id": target_fields.get("target_tenant_id"),
    }


def analysis_result_registration(
    service,
    set_euid,
    *,
    producer: Principal | None = None,
    session=None,
    selected_files=(),
    result_set=None,
    receipt_euid=None,
):
    scope = service.backend.session_scope(commit=False) if session is None else nullcontext(session)
    with scope as session:
        if result_set is None:
            result_set = service._registry_record(session, set_euid, action="metadata")
        if (
            result_set.euid != set_euid
            or result_set.type != "artifact_set"
            or normalize_instance_payload(result_set).get("artifact_set_type") != "analysis_results"
        ):
            raise DeweyNotFoundError("This record is not an analysis result set")

        receipt = receipt_for(service, session, field="artifact_set_euid", value=set_euid)
        if receipt is None or (receipt_euid is not None and receipt.euid != receipt_euid):
            raise DeweyConflictError(
                "The original analysis result receipt is unavailable for this set"
            )
        registration = normalize_instance_payload(receipt)
        snapshot = original_registration(service, session, result_set, receipt)
        recorded_set = snapshot["artifact_set"]
        event = snapshot["outbox_event"]["payload"]
        status = event["result_status"]
        if status not in get_args(TerminalResultStatus):
            raise DeweyConflictError("The registered analysis has no supported terminal outcome")
        if status != "succeeded":
            # Only the authenticated owner can finalize a non-successful attempt.
            # A commercial selection never carries producer authority.
            if producer is None or selected_files:
                raise DeweyConflictError(
                    "This analysis result does not attest successful computation"
                )
            if (
                not producer.service
                or producer.subject
                != normalize_instance_payload(service._registry_policy(session, result_set))[
                    "owner_subject"
                ]
            ):
                raise HTTPException(
                    403, "Only the owning producer may read this terminal assertion"
                )
        if not selected_files:
            service._authorize_receipt_records(session, recorded_set["artifact_euids"])

        metadata = recorded_set["metadata"]
        root_uri = metadata["result_root_uri"]
        roots = [
            (row["artifact_euid"], disposition)
            for disposition in ("registered_artifacts", "skipped_existing")
            for row in registration[disposition]
            if row["storage_uri"] == root_uri
        ]
        if len(roots) != 1:
            raise DeweyConflictError("The registration receipt does not identify one result root")
        root_euid, disposition = roots[0]
        root = service._registry_record(session, root_euid, action="metadata")
        membership = _link(session, result_set, root, "artifact_set_member")
        recorded_roots = [
            member
            for member in recorded_set["members"]
            if member["artifact_euid"] == root.euid
            and member["storage_kind"] == "prefix"
            and member["storage_uri"] == root_uri
        ]
        if len(recorded_roots) != 1:
            raise DeweyConflictError("The original result root has no unique registered location")
        location = recorded_roots[0]
        root_revision = location.get("version_id") or location.get("location_revision")
        if root_revision is None:
            raise DeweyConflictError("The original result root has no registered location revision")
        source = result_set if "analysis_snapshot" in registration else root
        execution = _execution_relationship(session, source, event["analysis_euid"])
        if source is result_set:
            owner = event["analysis_euid"]
            if (
                metadata["euid_spec_versions"][owner] != execution["target_euid_spec_version"]
                or metadata["euid_tenant_ids"][owner] != execution["target_tenant_id"]
            ):
                raise DeweyConflictError("The typed producer and declared execution scope disagree")
        result = {
            "artifact_set_euid": result_set.euid,
            "euid_spec_version": binding_spec_version(result_set.euid_spec_version),
            "receipt_euid_spec_version": binding_spec_version(receipt.euid_spec_version),
            "root_euid_spec_version": binding_spec_version(root.euid_spec_version),
            "root_member_lineage_euid_spec_version": binding_spec_version(
                membership.euid_spec_version
            ),
            "artifact_set_revision": result_set.record_revision,
            "tenant_id": _scope(result_set),
            "receipt_euid": receipt.euid,
            "receipt_revision": receipt.record_revision,
            "receipt_tenant_id": _scope(receipt),
            "receipt_sha256": registration["receipt_sha256"],
            "registered_at": registration["registered_at"],
            "root_euid": root.euid,
            "root_revision": str(root_revision),
            "root_record_revision": root.record_revision,
            "root_tenant_id": _scope(root),
            "root_registration_disposition": disposition,
            "root_member_lineage_euid": membership.euid,
            "execution_euid": execution["target_object_euid"],
            "execution_relationship": execution,
            "command_id": event["command_id"],
            "result_status": event["result_status"],
            "compute_status": metadata.get("compute_status"),
            "storage_mode": metadata.get("storage_mode"),
            "result_root_uri": root_uri,
            "manifest_sha256": event["manifest_sha256"],
            "outbox_event_euid": registration["outbox_event_euid"],
        }
        if selected_files:
            result["original_files"] = [
                member
                for member in recorded_set["members"]
                if member["artifact_euid"] in selected_files
            ]
        else:
            result.update(
                original_files=recorded_set["members"],
                manifest=snapshot["manifest"],
                metadata=metadata,
                euid_spec_versions=snapshot["euid_spec_versions"],
                euid_tenant_ids=snapshot["euid_tenant_ids"],
            )
        return result
