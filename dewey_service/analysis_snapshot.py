"""Immutable registration evidence owned by the receipt, independent of the retry journal."""

from __future__ import annotations

from daylily_tapdb import generic_instance, generic_instance_lineage
from sqlalchemy import select

from dewey_service.sequencer_run_contracts import OutboxEventEnvelope, RegistrationReceipt
from dewey_service.services.base import DeweyConflictError, DeweyNotFoundError
from dewey_service.tapdb_backend import (
    IDEMPOTENCY_TEMPLATE,
    OUTBOX_EVENT_TEMPLATE,
    REGISTRATION_RECEIPT_TEMPLATE,
    normalize_instance_payload,
)

SCHEMA = "dewey.analysis-registration/1"
RECEIPT_EDGE = "has_registration_receipt"
MEMBER_EDGE = "original_analysis_member"
EVENT_EDGE = "registration_event"

# These facts are reserved even when this particular analysis did not declare a value.
OWNER_FIELDS = frozenset(
    {
        "schema_version",
        "analysis_euid",
        "run_artifact_set_euid",
        "run_euid",
        "sidecar_artifact_euid",
        "command_id",
        "result_status",
        "result_root_uri",
        "manifest_sha256",
        "sample_identifiers",
        "registration_contract",
        "artifact_manifest_rows",
        "artifact_manifest_sha256",
        "artifact_lineage",
        "entity_owner_systems",
        "euid_spec_versions",
        "euid_tenant_ids",
        "compute_status",
        "storage_mode",
        "analysis_run_euid",
        "export_status",
        "configuration_revision_euid",
        "identity_registration",
        "original_artifact_lineage",
        "multiqc_packages",
        "supplemental_qeo_collection",
        "original_registration_request_sha256",
        "artifact_role",
        "relative_path",
        "logical_name",
        "sha256_evidence",
    }
)


def protect_owner_metadata(record, proposed):
    data = normalize_instance_payload(record)
    current = data.get("metadata") or {}
    if data.get("artifact_set_type") != "analysis_results" and not (
        data.get("producer_system") == "ursa"
        and (
            "analysis_euid" in current
            or current.get("registration_contract") == "analysis_results.v1"
        )
    ):
        return
    if any(
        (key in current) != (key in proposed) or current.get(key) != proposed.get(key)
        for key in OWNER_FIELDS
    ):
        raise DeweyConflictError("Registered analysis facts are immutable. Edit annotations only.")


def bind_snapshot(service, session, result_set, receipt, event, members):
    """Bind the receipt's immutable original roster separately from the editable set."""
    backend = service.backend
    backend.create_lineage(
        session, parent=result_set, child=receipt, relationship_type=RECEIPT_EDGE
    )
    backend.create_lineage(session, parent=receipt, child=event, relationship_type=EVENT_EDGE)
    session.add_all([backend._new_lineage(receipt, member, MEMBER_EDGE) for member in members])
    session.flush()


def receipt_for(service, session, *, field, value):
    query = service.backend._template_query(session, template_code=REGISTRATION_RECEIPT_TEMPLATE)
    data = generic_instance.json_addl
    receipts = (
        query.filter(
            data["registration_kind"].astext == "analysis_results",
            data[field].astext == value,
        )
        .limit(2)
        .all()
    )
    if len(receipts) > 1:
        raise DeweyConflictError("Multiple original analysis registration receipts match")
    return receipts[0] if receipts else None


def _linked(session, parent, relation):
    edge = generic_instance_lineage
    return session.scalars(
        select(edge.child_instance_uid).where(
            edge.parent_instance_uid == parent.uid,
            edge.relationship_type == relation,
            edge.is_deleted.is_(False),
        )
    ).all()


def _historical_response(service, session, receipt, data, result_set, event):
    """The pre-snapshot format requires the original journal *and* contemporaneous evidence."""
    journal = service.backend.find_by_json_field(
        session,
        template_code=IDEMPOTENCY_TEMPLATE,
        field="idempotency_lookup_key",
        value=f"analysis_results.register:{data['idempotency_key']}",
    )
    if journal is None:
        raise DeweyConflictError("Historical registration has no original member evidence")
    original = normalize_instance_payload(journal)["response"]
    members = original["artifact_set"]["members"]
    roster = {row["artifact_euid"]: row["storage_uri"] for row in members}
    declared = [*data["registered_artifacts"], *data["skipped_existing"]]
    if (
        original["receipt_euid"] != receipt.euid
        or original["receipt"] != _receipt_body(data)
        or original["outbox_event"] != event
        or original["artifact_set"]["artifact_set_euid"] != result_set.euid
        or len(roster) != len(members)
        or len(roster) != len(declared)
        or roster != {row["artifact_euid"]: row["storage_uri"] for row in declared}
        or roster != {row["artifact_euid"]: row["storage_uri"] for row in original["manifest"]}
        or len(original["manifest"]) != len(roster)
    ):
        raise DeweyConflictError("Historical receipt, event and original membership disagree")
    # Later additions are permitted. The original roster must still have unique native edges.
    edge = generic_instance_lineage
    linked = session.scalars(
        select(generic_instance.euid)
        .join(edge, edge.child_instance_uid == generic_instance.uid)
        .where(
            edge.parent_instance_uid == result_set.uid,
            edge.is_deleted.is_(False),
            edge.relationship_type == "artifact_set_member",
            generic_instance.euid.in_(roster),
            generic_instance.is_deleted.is_(False),
        )
    ).all()
    if len(linked) != len(roster) or set(linked) != set(roster):
        raise DeweyConflictError("Historical registration has ambiguous original member lineage")
    return original


def _receipt_body(data):
    return {key: data[key] for key in RegistrationReceipt.model_fields if key in data}


def original_registration(service, session, result_set, receipt):
    """Read one declared storage format. A damaged snapshot never becomes a legacy receipt."""
    data = normalize_instance_payload(receipt)
    try:
        if (
            data["registration_kind"] != "analysis_results"
            or data["status"] != "registered"
            or data["failed"]
            or data["artifact_set_euid"] != result_set.euid
        ):
            raise DeweyConflictError("The receipt does not attest this analysis registration")
        row = service.backend.find_by_euid(
            session, template_code=OUTBOX_EVENT_TEMPLATE, euid=data["outbox_event_euid"]
        )
        if row is None:
            raise DeweyConflictError("The original analysis registration event is unavailable")
        envelope = normalize_instance_payload(row)
        event = {k: envelope[k] for k in OutboxEventEnvelope.model_fields if k in envelope}
        links = _linked(session, result_set, RECEIPT_EDGE)
        if "analysis_snapshot" not in data and not links:
            original = _historical_response(service, session, receipt, data, result_set, event)
        else:
            snapshot = data["analysis_snapshot"]
            if (
                snapshot["schema"] != SCHEMA
                or links != [receipt.uid]
                or _linked(session, receipt, EVENT_EDGE) != [row.uid]
            ):
                raise DeweyConflictError(
                    "The original registration has ambiguous receipt or event lineage"
                )
            roster = snapshot["artifact_set"]["artifact_euids"]
            edge = generic_instance_lineage
            linked = session.scalars(
                select(generic_instance.euid)
                .join(edge, edge.child_instance_uid == generic_instance.uid)
                .where(
                    edge.parent_instance_uid == receipt.uid,
                    edge.is_deleted.is_(False),
                    edge.relationship_type == MEMBER_EDGE,
                    generic_instance.is_deleted.is_(False),
                )
            ).all()
            if len(linked) != len(roster) or set(linked) != set(roster):
                raise DeweyConflictError("The original registration has incomplete member lineage")
            original = {
                "receipt_euid": receipt.euid,
                "receipt": _receipt_body(data),
                "outbox_event": event,
                "manifest_sha256": event["payload"]["manifest_sha256"],
                **{
                    key: snapshot[key]
                    for key in ("manifest", "artifact_set", "euid_spec_versions", "euid_tenant_ids")
                },
            }
        facts = event["payload"]
        meta = original["artifact_set"]["metadata"]
        if not (
            isinstance(original.get("euid_spec_versions"), dict)
            and isinstance(original.get("euid_tenant_ids"), dict)
            and isinstance(meta.get("result_root_uri"), str)
        ):
            raise DeweyConflictError("Registration lacks original scope, versions or root evidence")
        if (
            event["event_type"] != "daylily.dewey.analysis-results.registered.v1"
            or facts["artifact_set_euid"] != result_set.euid
            or original["artifact_set"]["artifact_set_euid"] != result_set.euid
            or original["manifest_sha256"] != facts["manifest_sha256"]
            or any(
                meta[k] != facts[k]
                for k in ("analysis_euid", "command_id", "result_status", "manifest_sha256")
            )
        ):
            raise DeweyConflictError(
                "The original registration and event identify different results"
            )
        return original
    except (KeyError, TypeError, AttributeError) as exc:
        raise DeweyConflictError("Original analysis registration evidence is incomplete") from exc


def registration_replay(service, session, key, fingerprint):
    """A missing retry cache must never permit a second original registration."""
    receipt = receipt_for(service, session, field="idempotency_key", value=key)
    if receipt is None:
        return None
    data = normalize_instance_payload(receipt)
    if (
        "analysis_snapshot" in data
        and data["analysis_snapshot"].get("request_fingerprint") != fingerprint
    ):
        raise DeweyConflictError("The original analysis declaration differs from this request")
    result_set = service._registry_record(session, data["artifact_set_euid"], action="metadata")
    original = original_registration(service, session, result_set, receipt)
    service._authorize_receipt_records(session, original["artifact_set"]["artifact_euids"])
    return original


def registration_by_receipt(service, receipt_euid):
    """Resolve the committed envelope for the producer, including failed terminal analyses."""
    with service.backend.session_scope(commit=False) as session:
        receipt = service.backend.find_by_euid(
            session,
            template_code=REGISTRATION_RECEIPT_TEMPLATE,
            euid=receipt_euid,
        )
        if receipt is None:
            raise DeweyNotFoundError("No such analysis registration receipt")
        data = normalize_instance_payload(receipt)
        if data.get("registration_kind") != "analysis_results":
            raise DeweyNotFoundError("No such analysis registration receipt")
        result_set = service._registry_record(session, data["artifact_set_euid"], action="metadata")
        response = original_registration(service, session, result_set, receipt)
        service._authorize_receipt_records(session, response["artifact_set"]["artifact_euids"])
        return response
