"""Authoritative, revision-scoped sequencing file assignments.

The producer supplies the original row and exact registered files. Bloom
decides which physical library, if any, can use that row.
"""

from typing import Literal

from daylily_tapdb.euid import binding_spec_version
from fastapi import HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from dewey_service.prefix_revisions import _snapshot, frozen_members
from dewey_service.registry_access import principal
from dewey_service.tapdb_backend import (
    REGISTRATION_RECEIPT_TEMPLATE,
    normalize_instance_payload,
    utc_now_iso,
)


class FilePin(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    artifact_euid: str = Field(min_length=1)
    revision: str = Field(min_length=1)


class Member(FilePin):
    kind: Literal["read_1", "read_2", "aligned_cram", "cram_index", "aligned_bam"]
    scope: Literal["single_library", "registered_subset"]
    subset_of: FilePin | None = None
    pair_id: str | None = Field(default=None, min_length=1)
    lane: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def subset(self):
        if (self.scope == "registered_subset") != (self.subset_of is not None):
            raise ValueError("A registered subset requires the exact mixed file and revision")
        return self


class MemberAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    dataset_revision: str = Field(min_length=1)
    row_key: str = Field(min_length=1)
    sheet_member_key: str = Field(min_length=1)
    files: list[Member] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_files(self):
        selected = {item.artifact_euid for item in self.files}
        mixed = {item.subset_of.artifact_euid for item in self.files if item.subset_of}
        if len(selected) != len(self.files) or selected & mixed:
            raise ValueError("Use each member once and exclude mixed parent files")
        return self


def _file(service, session, pin, tenant):
    obj = service._registry_record(session, pin.artifact_euid)
    if obj.type != "artifact" or str(obj.tenant_id) != tenant:
        raise HTTPException(404, "Unavailable sequencing file")
    doc = service._artifact_response(obj)
    version = doc.get("version_id")
    if (
        doc["storage_kind"] != "object"
        or version == "null"
        or (version is None and doc.get("location_revision") is None)
        or str(version if version is not None else doc["location_revision"]) != pin.revision
        or doc["metadata"].get("result_input_eligible") is False
        or doc["metadata"].get("data_use") in {"testing", "exercise_only"}
    ):
        raise HTTPException(
            409, "A member requires an eligible registered file at the selected revision"
        )
    return obj, doc


def _selected(service, session, snapshot, group, assignment):
    if snapshot["manifest"]["dataset_revision"] != assignment.dataset_revision:
        raise HTTPException(409, "This processing revision has a different dataset identity")
    if (
        snapshot["backend"] != "s3"
        or snapshot["processing_context"].get("result_input_eligible") is False
        or snapshot["processing_context"].get("data_use") in {"testing", "exercise_only"}
    ):
        raise HTTPException(409, "Use a result-eligible S3 processing revision")
    actual = service.backend.list_children(
        session, parent=group, relationship_type="artifact_set_member"
    )
    if {row.euid for row in actual} != {item.artifact_euid for item in assignment.files}:
        raise HTTPException(409, "The selected files must equal the exact Dewey file set")
    frozen = frozen_members(snapshot) if "members" in snapshot["manifest"] else None
    selected = []
    for item in assignment.files:
        file, record = _file(service, session, item, snapshot["tenant_id"])
        parent = None
        if item.subset_of:
            parent, record = _file(service, session, item.subset_of, snapshot["tenant_id"])
        # Membership comes from the producer's explicit assignment. A prefix
        # coordinate alone never enrolls siblings. A subset can live elsewhere.
        uri, root = record["storage_uri"], snapshot["storage_uri"]
        if not uri.startswith(root) or any(
            x in {"", ".", ".."} for x in uri[len(root) :].split("/")
        ):
            raise HTTPException(409, "A member source is outside this processing revision")
        if frozen is not None and (
            uri[len(root) :] not in frozen
            or frozen[uri[len(root) :]]["version_id"] != record["version_id"]
        ):
            raise HTTPException(409, "The source file is absent from this versioned manifest")
        selected.append((item, file, parent))
    return selected


def _read(service, session, revision, group, receipt, snapshot):
    data = normalize_instance_payload(receipt)
    backend = service.backend
    # Project the frozen roles, including after later additions to the mutable
    # registry set. Current permissions still govern every referenced file.
    files = backend.list_children(session, parent=receipt, relationship_type="assigned_member_file")
    sources = backend.list_children(
        session, parent=receipt, relationship_type="assigned_mixed_source"
    )
    revisions = backend.list_parents(session, child=receipt, relationship_type="member_assignment")
    sets = backend.list_children(session, parent=receipt, relationship_type="assigned_member_set")
    if (
        [row.uid for row in revisions] != [revision.uid]
        or [row.uid for row in sets] != [group.uid]
        or {row.euid for row in files} != {f["artifact_euid"] for f in data["files"]}
        or {row.euid for row in sources}
        != {f["subset_of"]["artifact_euid"] for f in data["files"] if f["subset_of"]}
    ):
        raise HTTPException(409, "The recorded member file lineage is incomplete")
    service._authorize_receipt_records(session, [row.euid for row in (*files, *sources)])
    return _response(revision, group, receipt, data, snapshot)


def _response(revision, group, receipt, data, snapshot):
    return {
        "schema": "dewey.revision-member-set/1",
        "prefix_euid": snapshot["prefix_euid"],
        "platform": snapshot["processing_context"]["platform"],
        "revision_euid": revision.euid,
        "artifact_set_euid": group.euid,
        "file_set_euid_spec_version": binding_spec_version(group.euid_spec_version),
        "receipt_euid": receipt.euid,
        "euid_spec_version": binding_spec_version(receipt.euid_spec_version),
        "tenant_id": str(receipt.tenant_id),
        **{
            name: data[name]
            for name in ("dataset_revision", "row_key", "sheet_member_key", "files")
        },
    }


def resolve(service, revision_euid, set_euid, body=None):
    actor = principal()
    writing = body is not None
    if (
        actor.owy_scope is not None
        or actor.registry_tenant is None
        or not actor.service
        or (writing and not actor.writable)
    ):
        raise HTTPException(
            403, "A tenant service credential for sequencing membership is required"
        )
    db = service.backend
    with db.session_scope(commit=writing) as session:
        revision, snapshot = _snapshot(service, session, revision_euid, edit=writing)
        if snapshot["processing_context"].get("platform") not in {"ILMN", "ONT", "ULTIMA"}:
            raise HTTPException(409, "A sequencing processing revision must identify its platform")
        group = service._registry_record(
            session, set_euid, action="edit" if writing else "metadata", lock=writing
        )
        if (
            group.type != "artifact_set"
            or str(group.tenant_id) != snapshot["tenant_id"]
            or str(actor.registry_tenant) != str(group.tenant_id)
        ):
            raise HTTPException(404, "Unavailable file set for the selected revision")
        key = service._fingerprint(
            {"tenant": snapshot["tenant_id"], "revision": revision.euid, "set": group.euid}
        )
        if writing:
            db.lock_external_key(session, operation="revision-member-set", key=key)
        receipt = db.find_by_json_field(
            session,
            template_code=REGISTRATION_RECEIPT_TEMPLATE,
            field="member_assignment_key",
            value=key,
        )
        payload = body.model_dump(mode="json") if writing else None
        if receipt is not None:
            if writing and normalize_instance_payload(receipt)[
                "fingerprint"
            ] != service._fingerprint(payload):
                raise HTTPException(
                    409, "A changed assignment requires its own file set or processing revision"
                )
            return 200, _read(service, session, revision, group, receipt, snapshot)
        if not writing:
            raise HTTPException(404, "No member file assignment for this revision and set")
        files = _selected(service, session, snapshot, group, body)
        receipt = db.create_instance(
            session,
            template_code=REGISTRATION_RECEIPT_TEMPLATE,
            name="Sequencing member assignment",
            json_addl={
                "registration_kind": "revision_member_set",
                "registered_at": utc_now_iso(),
                "producer_subject": actor.subject,
                "member_assignment_key": key,
                "fingerprint": service._fingerprint(payload),
                **payload,
            },
        )
        db.create_lineage(
            session, parent=revision, child=group, relationship_type="revision_member_set"
        )
        db.create_lineage(
            session, parent=revision, child=receipt, relationship_type="member_assignment"
        )
        db.create_lineage(
            session, parent=receipt, child=group, relationship_type="assigned_member_set"
        )
        for item, file, parent in files:
            db.create_lineage(
                session,
                parent=receipt,
                child=file,
                relationship_type="assigned_member_file",
                properties=item.model_dump(mode="json", exclude={"artifact_euid", "subset_of"}),
            )
            if parent:
                db.create_lineage(
                    session, parent=receipt, child=parent, relationship_type="assigned_mixed_source"
                )
                db.create_lineage(
                    session, parent=parent, child=file, relationship_type="registered_subset"
                )
        return 201, _response(revision, group, receipt, payload, snapshot)


def attach_member_sets(router, service):
    path = "/prefix-revisions/{revision_euid}/member-sets/{set_euid}"

    @router.post(path, status_code=201)
    def register_members(
        revision_euid: str, set_euid: str, body: MemberAssignment, response: Response
    ):
        """Bind explicit producer roles once for this file set and processing revision."""
        response.status_code, result = resolve(service, revision_euid, set_euid, body)
        return result

    @router.get(path)
    def read_members(revision_euid: str, set_euid: str):
        """Read one immutable assignment without enumerating storage."""
        return resolve(service, revision_euid, set_euid)[1]
