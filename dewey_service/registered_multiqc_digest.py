"""Record a first file digest measured by an accepted supplemental MultiQC collection."""

import re

from dewey_service.registry_access import require_record
from dewey_service.services.base import DeweyConflictError, DeweyNotFoundError
from dewey_service.tapdb_backend import (
    ARTIFACT_TEMPLATE,
    REGISTRATION_RECEIPT_TEMPLATE,
    normalize_instance_payload,
)

SOURCE = "registered_multiqc_collection"


def bind_collection_digests(service, session, response, *, only_artifact=None):
    result_set = response["artifact_set"]
    metadata = result_set["metadata"]
    if metadata.get("supplemental_qeo_collection") is not True:
        if only_artifact is not None:
            raise DeweyConflictError("A supplemental MultiQC collection registration is required")
        return []
    receipt = response["receipt"]
    event = response["outbox_event"]["payload"]
    if (
        receipt["registration_kind"] != "analysis_results"
        or receipt["status"] != "registered"
        or receipt["failed"]
        or event["result_status"] != "succeeded"
        or event["artifact_set_euid"] != receipt["artifact_set_euid"]
        or result_set["artifact_set_euid"] != receipt["artifact_set_euid"]
    ):
        raise DeweyConflictError("A successful native analysis result registration is required")
    members = {
        m["storage_uri"]: m
        for m in result_set["members"]
        if m["storage_kind"] == "object"
        and m["producer_system"] == "ursa"
        and m["producer_object_euid"] == event["analysis_euid"]
        and (only_artifact is None or m["artifact_euid"] == only_artifact)
    }
    measurements = {}
    for package in metadata["multiqc_packages"]:
        for item in package["files"]:
            member = members.get(item["storage_uri"])
            if member is None or (
                only_artifact is None and member["checksums"].get("sha256") is not None
            ):
                continue
            euid = member["artifact_euid"]
            digest = item["sha256"]
            if (
                not isinstance(digest, str)
                or not re.fullmatch("[0-9a-f]{64}", digest)
                or item["size_bytes"] != member["size"]
                or (euid in measurements and measurements[euid][1] != digest)
            ):
                raise DeweyConflictError(
                    "The registered collection has inconsistent member measurements"
                )
            measurements[euid] = member, digest
    if only_artifact is not None and only_artifact not in measurements:
        raise DeweyConflictError("The registration has no MultiQC measurement for this artifact")
    if not measurements:
        return []
    receipt_row = service.backend.find_by_euid(
        session,
        template_code=REGISTRATION_RECEIPT_TEMPLATE,
        euid=response["receipt_euid"],
    )
    outcomes = []
    for euid in sorted(measurements):
        member, digest = measurements[euid]
        row = service.backend.find_by_euid(
            session, template_code=ARTIFACT_TEMPLATE, euid=euid, for_update=True
        )
        if row is None:
            raise DeweyNotFoundError("The registered analysis artifact is unavailable")
        artifact = service._artifact_response(row)
        if any(
            artifact[key] != member[key]
            for key in (
                "storage_uri",
                "version_id",
                "location_revision",
                "size",
                "producer_system",
                "producer_object_euid",
            )
        ):
            raise DeweyConflictError("The artifact changed since the supplemental registration")
        sha = artifact["checksums"].get("sha256")
        if sha is not None and sha != digest:
            raise DeweyConflictError("The collection disagrees with the existing artifact checksum")
        if sha is None:
            service.backend.update_instance_json(
                session,
                row,
                {
                    "checksums": {**artifact["checksums"], "sha256": digest},
                    "metadata": {**artifact["metadata"], "sha256_evidence": SOURCE},
                },
            )
        else:
            require_record(service.backend, session, row, "edit")
        edge = service.backend.create_lineage(
            session,
            parent=row,
            child=receipt_row,
            relationship_type="sha256_measured_in_registration",
            properties={"sha256": digest, "location_revision": member["location_revision"]},
        )
        outcomes.append({"artifact_euid": euid, "sha256": digest, "lineage_euid": str(edge.euid)})
    return outcomes


def bind_registered_member(service, receipt_euid, artifact_euid):
    with service.backend.session_scope(commit=True) as session:
        receipt = service.backend.find_by_euid(
            session, template_code=REGISTRATION_RECEIPT_TEMPLATE, euid=receipt_euid
        )
        if receipt is None:
            raise DeweyNotFoundError("Registration receipt not found")
        data = normalize_instance_payload(receipt)
        if data["registration_kind"] != "analysis_results":
            raise DeweyConflictError("An analysis result registration receipt is required")
        from dewey_service.analysis_snapshot import original_registration

        result_set = service._registry_record(session, data["artifact_set_euid"], action="metadata")
        response = original_registration(service, session, result_set, receipt)
        service._registry_record(session, artifact_euid, action="edit")
        (result,) = bind_collection_digests(service, session, response, only_artifact=artifact_euid)
        return {"registration_receipt_euid": receipt_euid, **result}
