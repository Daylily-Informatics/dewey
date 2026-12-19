"""Version identity, authorized reads and explicitly selected S3 retention."""

from __future__ import annotations

import base64
import binascii
from datetime import datetime, timezone
from typing import Literal

from daylily_tapdb.euid import binding_spec_version
from fastapi import Header, HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from dewey_service.registry_access import OPERATION_TEMPLATE, principal
from dewey_service.storage import StorageError
from dewey_service.tapdb_backend import (
    normalize_instance_payload,
    utc_now_iso,
)

ReadMode = Literal["follow", "warn", "locked"]


class FileView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    read_mode: ReadMode


class FileEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    size: int | None = Field(default=None, ge=0, strict=True)
    full_object_sha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")


class Retention(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["GOVERNANCE", "COMPLIANCE"]
    retain_until: AwareDatetime


class ProtectSelection(Retention):
    file_euids: list[str] = Field(min_length=1)


def exact_version_id(value):
    return (
        isinstance(value, str)
        and bool(value)
        and value != "null"
        and value == value.strip()
        and value.isprintable()
    )


def versioned(data):
    return (
        data.get("storage_backend") == "s3"
        and data.get("storage_kind") == "object"
        and exact_version_id(data.get("version_id"))
    )


def compare_file(baseline, observed):
    """Compare existing evidence. Equal sizes, ETags and paths do not prove equality."""
    if versioned(baseline) and exact_version_id(observed.version_id):
        return "unchanged" if observed.version_id == baseline["version_id"] else "changed"
    evidence = baseline.get("registration_evidence", {})
    if (
        evidence.get("size") is not None
        and observed.size is not None
        and observed.size != evidence["size"]
    ):
        return "changed"
    digest = evidence.get("full_object_sha256")
    if digest and observed.sha256 and observed.checksum_type == "FULL_OBJECT":
        try:
            current = base64.b64decode(observed.sha256, validate=True)
        except (binascii.Error, ValueError):
            return "unknown"
        if len(current) == 32:
            return "unchanged" if digest.lower() == current.hex() else "changed"
    return "unknown"


def gateway_read_metadata(receipt, metadata):
    """Use the existing authorized GET/HEAD result, including the full size for ranges."""
    from dewey_service.storage import StorageObject

    mode = receipt.get("read_mode")
    if not mode:
        return {}
    if mode != "warn":
        return {"read_mode": mode}
    size = metadata.get("ContentLength")
    if metadata.get("ContentRange"):
        total = metadata["ContentRange"].rpartition("/")[2]
        size = int(total) if total.isdigit() else None
    obj = StorageObject(
        bucket=receipt["bucket"],
        key=receipt["key"],
        version_id=metadata.get("VersionId"),
        size=size,
        sha256=metadata.get("ChecksumSHA256") if not metadata.get("ContentRange") else None,
        checksum_type=metadata.get("ChecksumType"),
    )
    return read_disposition(mode, receipt["registration_baseline"], obj)


def read_disposition(mode, baseline, observed):
    if mode == "follow":
        return {"read_mode": mode}
    if mode == "locked":
        if not versioned(baseline):
            raise HTTPException(
                409, "Locked content identity cannot be established without an exact VersionId"
            )
        return {"read_mode": mode, "version_id": baseline["version_id"]}
    return {"read_mode": mode, "change_status": compare_file(baseline, observed)}


def link_file_version(service, session, row):
    """A location node groups storage versions. It never stands in for a file."""
    data = normalize_instance_payload(row)
    if not versioned(data):
        return
    db = service.backend
    identity = service._fingerprint(
        {"tenant": str(row.tenant_id), "bucket": data["bucket"], "key": data["key"]}
    )
    db.lock_external_key(session, operation="file.location", key=identity)
    location = db.find_by_json_field(
        session,
        template_code=OPERATION_TEMPLATE,
        field="file_location_key",
        value=identity,
    )
    if location is None:
        location = db.create_instance(
            session,
            template_code=OPERATION_TEMPLATE,
            name="Registered S3 file location",
            json_addl={
                "operation": "file.location_registered",
                "file_location_key": identity,
                "actor": principal().subject,
                "created_at": utc_now_iso(),
            },
        )
    db.create_lineage(session, parent=row, child=location, relationship_type="version_at")


def registered_versions(service, session, euid):
    row = service._registry_record(session, euid)
    data = normalize_instance_payload(row)
    if not versioned(data):
        raise HTTPException(409, "Version history requires a registered S3 VersionId")
    db = service.backend
    locations = db.list_children(session, parent=row, relationship_type="version_at")
    if len(locations) != 1:
        raise HTTPException(409, "The version requires native file location lineage")
    siblings = db.list_parents(session, child=locations[0], relationship_type="version_at")
    history = {}
    for sibling in siblings:
        candidate = normalize_instance_payload(sibling)
        if (
            sibling.bstatus != "archived"
            and row.tenant_id == sibling.tenant_id
            and versioned(candidate)
            and candidate["storage_uri"] == data["storage_uri"]
        ):
            history[sibling.euid] = {
                "euid": sibling.euid,
                "euid_spec_version": binding_spec_version(sibling.euid_spec_version),
                "storage_uri": data["storage_uri"],
                "version_id": candidate["version_id"],
                "created_at": candidate["created_at"],
                "retention_mode": candidate.get("retention_mode"),
                "retain_until": candidate.get("retain_until"),
            }
    return history


def protect_coordinate(service, session, target, data, mode, until):
    """Apply retention once per exact registered version, including shared manifests."""
    if not versioned(data):
        raise ValueError("AWS retention requires a stable S3 VersionId")
    db = service.backend
    coordinate = {field: data[field] for field in ("bucket", "key", "version_id")}
    identity = service._fingerprint({"tenant": str(target.tenant_id), **coordinate})
    db.lock_external_key(session, operation="retention.version", key=identity)
    evidence = db.find_by_json_field(
        session,
        template_code=OPERATION_TEMPLATE,
        field="retention_coordinate",
        value=identity,
    )
    now = datetime.now(timezone.utc)
    if until <= now:
        raise ValueError("The retention expiry must be in the future")
    if evidence is not None:
        existing = normalize_instance_payload(evidence)
        expiry = datetime.fromisoformat(existing["retain_until"])
        if expiry > now:
            until = max(until, expiry)
            if existing["retention_mode"] == "COMPLIANCE":
                mode = "COMPLIANCE"
            if mode == existing["retention_mode"] and until == expiry:
                service.require_storage_access(
                    coordinate["bucket"],
                    coordinate["key"],
                    action="retention",
                    session=session,
                )
                db.create_lineage(
                    session, parent=evidence, child=target, relationship_type="retention_of"
                )
                return {"retention_mode": mode, "retain_until": existing["retain_until"]}
    service._lock_artifact_payload(artifact_payload=data, mode=mode, retain_until=until)
    result = {"retention_mode": mode, "retain_until": until.isoformat().replace("+00:00", "Z")}
    if evidence is None:
        evidence = db.create_instance(
            session,
            template_code=OPERATION_TEMPLATE,
            name="Registered S3 version protection",
            json_addl={
                "operation": "retention.version",
                "retention_coordinate": identity,
                "actor": principal().subject,
                "created_at": utc_now_iso(),
                **coordinate,
                **result,
            },
        )
    else:
        db.update_instance_json(session, evidence, {**result, "actor": principal().subject})
    db.create_lineage(session, parent=evidence, child=target, relationship_type="retention_of")
    return result


def protect_files(service, euid, selection, key):
    """Persist a selection before applying retention, then commit each member separately."""
    actor = principal()
    if not actor.writable:
        raise HTTPException(403, "Retention requires write access")
    if not key.strip() or len(set(selection.file_euids)) != len(selection.file_euids):
        raise ValueError("An idempotency key and distinct file EUIDs are required")
    db = service.backend
    command = service._fingerprint({"actor": actor.subject, "request": key})
    fingerprint = service._fingerprint({"source": euid, **selection.model_dump(mode="json")})
    with db.session_scope(commit=True) as session:
        db.lock_external_key(session, operation="retention.batch", key=command)
        source = service._registry_record(session, euid)
        if source.type == "artifact_set":
            source = service._registry_record(session, euid, action="edit", lock=True)
            visible = {
                member.euid
                for member in db.list_children(
                    session,
                    parent=source,
                    relationship_type="artifact_set_member",
                )
            }
        else:
            visible = registered_versions(service, session, euid).keys()
        if not set(selection.file_euids).issubset(visible):
            raise HTTPException(403, "Select only visible versions in this history or set")
        rows = [
            service._registry_record(session, selected, action="edit")
            for selected in selection.file_euids
        ]
        if not all(
            row.tenant_id == source.tenant_id and versioned(normalize_instance_payload(row))
            for row in rows
        ):
            raise ValueError("Select only exact S3 versions from the same tenant")
        receipt = db.find_by_json_field(
            session, template_code=OPERATION_TEMPLATE, field="retention_command", value=command
        )
        if receipt is None:
            if selection.retain_until <= datetime.now(timezone.utc):
                raise ValueError("Choose a future retention expiry")
            receipt = db.create_instance(
                session,
                template_code=OPERATION_TEMPLATE,
                name="Version retention request",
                json_addl={
                    "operation": "retention.request",
                    "retention_command": command,
                    "fingerprint": fingerprint,
                    "actor": actor.subject,
                    "status": "requested",
                    "mode": selection.mode,
                    "retain_until": selection.retain_until.isoformat(),
                    "created_at": utc_now_iso(),
                },
            )
            db.create_lineage(
                session, parent=receipt, child=source, relationship_type="retention_scope"
            )
            for row in rows:
                db.create_lineage(
                    session, parent=receipt, child=row, relationship_type="retention_member"
                )
        elif normalize_instance_payload(receipt)["fingerprint"] != fingerprint:
            raise HTTPException(409, "This retention request already has another selection")
        request_euid = receipt.euid
        request_spec = binding_spec_version(receipt.euid_spec_version)
    outcomes = []
    for selected in selection.file_euids:
        try:
            _, result = service.lock_artifact_storage(
                artifact_euid=selected,
                mode=selection.mode,
                retain_until=selection.retain_until.isoformat(),
                idempotency_key=service._fingerprint({"command": command, "member": selected}),
            )
            outcomes.append(
                {
                    "euid": selected,
                    "status": "protected",
                    "retain_until": result["retain_until"],
                    "mode": result["retention_mode"],
                    "version_id": result["version_id"],
                }
            )
        except StorageError as error:
            outcomes.append({"euid": selected, "status": "failed", "error": type(error).__name__})
    complete = sum(outcome["status"] == "protected" for outcome in outcomes)
    status = "protected" if complete == len(outcomes) else "partial" if complete else "failed"
    with db.session_scope(commit=True) as session:
        receipt = db.find_by_euid(
            session, template_code=OPERATION_TEMPLATE, euid=request_euid, for_update=True
        )
        db.update_instance_json(session, receipt, {"status": status, "outcomes": outcomes})
    return {
        "receipt_euid": request_euid,
        "receipt_euid_spec_version": request_spec,
        "status": status,
        "members": outcomes,
    }


def issue_view(service, euid, mode):
    """A working view is a separate reference. Direct file links always retain VersionId."""
    db = service.backend
    actor = principal()
    with db.session_scope(commit=True) as session:
        row = service._registry_record(session, euid, action="download")
        data = normalize_instance_payload(row)
        if data.get("storage_kind") != "object" or data.get("storage_backend") != "s3":
            raise HTTPException(409, "Working file references require an S3 object")
        if mode == "locked" and not versioned(data):
            raise HTTPException(409, "Locked references require a registered S3 VersionId")
        identity = service._fingerprint(
            {
                "actor": actor.subject,
                "euid": row.euid,
                "mode": mode,
                "location": data["storage_uri"],
                "version": data.get("version_id"),
            }
        )
        db.lock_external_key(session, operation="file.view", key=identity)
        view = db.find_by_json_field(
            session,
            template_code=OPERATION_TEMPLATE,
            field="file_view_key",
            value=identity,
        )
        if view is None:
            view = db.create_instance(
                session,
                template_code=OPERATION_TEMPLATE,
                name="Registered file read policy",
                json_addl={
                    "operation": "file.read_reference",
                    "file_view_key": identity,
                    "actor": actor.subject,
                    "read_mode": mode,
                    "created_at": utc_now_iso(),
                    "storage_uri": data["storage_uri"],
                    "version_id": data.get("version_id"),
                },
            )
            db.create_lineage(session, parent=view, child=row, relationship_type="view_of")
        return {
            "read_reference_euid": view.euid,
            "read_mode": mode,
            "euid_spec_version": binding_spec_version(view.euid_spec_version),
        }


def read_view(service, view_euid, ttl):
    db = service.backend
    with db.session_scope(commit=False) as session:
        view = db.find_by_euid(session, template_code=OPERATION_TEMPLATE, euid=view_euid)
        if view is None:
            raise HTTPException(404, "Unknown file reference")
        data = normalize_instance_payload(view)
        if (
            data.get("operation") != "file.read_reference"
            or data.get("actor") != principal().subject
        ):
            raise HTTPException(404, "Unknown file reference")
        targets = db.list_children(session, parent=view, relationship_type="view_of")
        if len(targets) != 1:
            raise HTTPException(404, "File reference is unavailable")
        euid = targets[0].euid
    return service.registry_download(
        euid=euid,
        read_mode=data["read_mode"],
        ttl_seconds=ttl,
        expected_location=(data["storage_uri"], data["version_id"]),
    )


def attach_file_versions(router, service):
    from fastapi import Query

    @router.post("/records/{euid}/read-references")
    def create_view(euid: str, request: FileView):
        return issue_view(service, euid, request.read_mode)

    @router.post("/read-references/{view_euid}/access")
    def access_view(view_euid: str, ttl_seconds: int | None = Query(None, ge=1, le=3600)):
        return read_view(service, view_euid, ttl_seconds)

    @router.get("/records/{euid}/versions")
    def history(euid: str):
        with service.backend.session_scope(commit=False) as session:
            rows = registered_versions(service, session, euid)
            return {
                "versions": sorted(rows.values(), key=lambda row: (row["created_at"], row["euid"]))
            }

    @router.post("/records/{euid}/retention")
    def retain(euid: str, selection: ProtectSelection, key: str = Header(alias="Idempotency-Key")):
        return protect_files(service, euid, selection, key)
