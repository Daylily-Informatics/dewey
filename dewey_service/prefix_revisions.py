"""Immutable Dewey sequencing snapshots. Local coordinates are catalog metadata only."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any, Literal

from daylily_tapdb.euid import binding_spec_version
from fastapi import Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from dewey_service.file_versions import Retention, exact_version_id, protect_coordinate
from dewey_service.registry_access import OPERATION_TEMPLATE, principal
from dewey_service.services.registry_storage import parse_s3_uri
from dewey_service.storage import StorageError
from dewey_service.tapdb_backend import (
    PREFIX_REVISION_TEMPLATE,
    REGISTRATION_RECEIPT_TEMPLATE,
    normalize_instance_payload,
    utc_now_iso,
)


def local_coordinate(settings, namespace, uri, *, prefix):
    """Resolve an authorized host/root declaration without touching the filesystem."""
    authority = settings.local_storage_namespaces.get(namespace)
    actor = principal()
    if (
        not authority
        or not actor.service
        or actor.registry_tenant is None
        or not actor.writable
        or not isinstance(authority.get("producer_subjects"), list)
        or actor.subject not in authority["producer_subjects"]
    ):
        raise HTTPException(403, "An authorized local storage producer is required")
    host, sep, path = uri.partition(":")
    if (
        not sep
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host)
        or host != authority.get("host")
    ):
        raise ValueError("The local host must exactly match the registered namespace")
    root = authority.get("root")
    if not isinstance(root, str) or not root.startswith("/") or root == "/":
        raise ValueError("The namespace requires an absolute non-root storage directory")
    if (
        not path.startswith("/")
        or path.endswith("/") != prefix
        or any(ord(c) < 32 for c in path)
        or any(part in ("", ".", "..") for part in path.removesuffix("/").split("/")[1:])
        or not PurePosixPath(path).is_relative_to(PurePosixPath(root))
        or (not prefix and PurePosixPath(path) == PurePosixPath(root))
    ):
        raise ValueError(
            "Use an absolute path in the namespace and a trailing slash only for prefixes"
        )
    return host, path


class PrefixRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    backend: Literal["local", "s3"]
    namespace: str | None = None
    storage_uri: str
    processing_context: dict[str, Any] = Field(min_length=1)
    manifest: dict[str, Any]
    retention: Retention | None = None

    @model_validator(mode="after")
    def validate_revision(self):
        label = self.manifest.get("dataset_revision")
        if not isinstance(label, str) or not label.strip() or label != label.strip():
            raise ValueError("manifest.dataset_revision requires an exact nonempty string")
        if "members" in self.manifest and not isinstance(self.manifest["members"], list):
            raise ValueError("manifest.members must be an array")
        if self.backend == "s3":
            if (
                self.namespace is not None
                or parse_s3_uri(self.storage_uri, prefix=True)[2] != self.storage_uri
            ):
                raise ValueError("An S3 prefix requires its exact URI ending in / and no namespace")
        elif not self.namespace:
            raise ValueError("A local prefix requires its registered namespace")
        return self


def _project(service, session, revision):
    from dewey_service.owy_prefix_auth import active_scope, validate_revision

    db = service.backend
    if str(revision.tenant_id) not in principal().tenant_ids:
        raise HTTPException(404, "The prefix revision is unavailable")
    prefixes = db.list_children(session, parent=revision, relationship_type="revision_of")
    if len(prefixes) != 1:
        raise HTTPException(404, "The prefix is unavailable")
    prefix = service._registry_record(session, prefixes[0].euid)
    receipts = db.list_parents(session, child=revision, relationship_type="registered")
    if len(receipts) != 1:
        if active_scope() is not None:
            raise HTTPException(404, "The prefix revision is unavailable")
        raise HTTPException(409, "The revision requires exactly one native registration receipt")
    receipt = receipts[0]

    validate_revision(revision, prefix, receipt)
    if (
        not prefix.tenant_id
        or revision.tenant_id != prefix.tenant_id
        or receipt.tenant_id != prefix.tenant_id
    ):
        raise HTTPException(409, "The revision, receipt and prefix require one owning tenant")
    data = normalize_instance_payload(revision)
    return {
        **{k: data[k] for k in ("storage_uri", "backend", "processing_context", "manifest")},
        "namespace": data.get("namespace"),
        "kind": "prefix_revision",
        "tenant_id": str(prefix.tenant_id),
        "prefix_euid": prefix.euid,
        "prefix_euid_spec_version": binding_spec_version(prefix.euid_spec_version),
        "revision_euid": revision.euid,
        "euid_spec_version": binding_spec_version(revision.euid_spec_version),
        "receipt_euid": receipt.euid,
        "receipt_euid_spec_version": binding_spec_version(receipt.euid_spec_version),
    }


def revision_identity(service, prefix, dataset_revision):
    return service._fingerprint(
        {
            "tenant": str(prefix.tenant_id),
            "prefix": prefix.euid,
            "dataset_revision": dataset_revision,
        }
    )


def register_revision(service, body):
    from dewey_service.owy_prefix_auth import validate_registration

    actor = principal()
    if not actor.service or not actor.writable or actor.registry_tenant is None:
        raise HTTPException(403, "A tenant-scoped write-enabled service identity is required")
    validate_registration(body)
    db = service.backend
    storage = {"kind": "prefix", "uri": body.storage_uri}
    if body.backend == "local":
        storage["namespace"] = body.namespace
    snapshot = body.model_dump(exclude_none=True, exclude={"retention"})
    with db.session_scope(commit=True) as session:
        _, record = service.register_registry(
            storage,
            idempotency_key="prefix:"
            + service._fingerprint(
                {"actor": actor.subject, "tenant": str(actor.registry_tenant), **storage}
            ),
            receipt_only=True,
            registration_session=session,
        )
        prefix = service._registry_record(session, record["euid"], action="edit", lock=True)
        data = normalize_instance_payload(prefix)
        if (data["storage_uri"], data["storage_kind"], data.get("namespace")) != (
            body.storage_uri,
            "prefix",
            body.namespace,
        ):
            raise HTTPException(409, "The registered storage coordinate has changed")
        identity = revision_identity(service, prefix, body.manifest["dataset_revision"])
        revision = db.find_by_json_field(
            session, template_code=PREFIX_REVISION_TEMPLATE, field="revision_key", value=identity
        )
        fingerprint = service._fingerprint(snapshot)
        if revision is not None:
            if normalize_instance_payload(revision)["fingerprint"] != fingerprint:
                raise HTTPException(
                    409, "This dataset revision is already bound to different evidence"
                )
            return 200, _project(service, session, revision)
        revision = db.create_instance(
            session,
            template_code=PREFIX_REVISION_TEMPLATE,
            name="Prefix revision",
            json_addl={
                **snapshot,
                "revision_key": identity,
                "fingerprint": fingerprint,
                "created_at": utc_now_iso(),
                "producer_subject": actor.subject,
            },
        )
        db.create_lineage(session, parent=revision, child=prefix, relationship_type="revision_of")
        receipt = db.create_instance(
            session,
            template_code=REGISTRATION_RECEIPT_TEMPLATE,
            name="Prefix registration",
            json_addl={
                "registration_kind": "prefix_revision",
                "registered_at": utc_now_iso(),
                "producer_subject": actor.subject,
                "fingerprint": fingerprint,
            },
        )
        db.create_lineage(session, parent=receipt, child=revision, relationship_type="registered")
        return 201, _project(service, session, revision)


def _snapshot(service, session, euid, *, edit=False):
    revision = service.backend.find_by_euid(
        session,
        template_code=PREFIX_REVISION_TEMPLATE,
        euid=euid,
    )
    if revision is None:
        raise HTTPException(404, "Unknown prefix revision")
    value = _project(service, session, revision)
    if edit:
        service._registry_record(session, value["prefix_euid"], action="edit")
    return revision, value


def frozen_members(snapshot):
    """Read only explicit versions in the saved manifest. Never enumerate a live prefix."""
    if snapshot["backend"] != "s3":
        raise HTTPException(409, "A local registration cannot supply versioned S3 bytes")
    members = snapshot["manifest"].get("members")
    if not members:
        raise HTTPException(409, "An exact nonempty member manifest is required")
    bucket, base, _ = parse_s3_uri(snapshot["storage_uri"], prefix=True)
    selected = {}
    for member in members:
        if not isinstance(member, dict):
            raise HTTPException(409, "The manifest requires named, versioned members")
        key, version = member.get("relative_key"), member.get("version_id")
        if (
            not isinstance(key, str)
            or not key
            or key in selected
            or any(component in {"", ".", ".."} for component in key.split("/"))
            or any(ord(c) < 32 for c in key)
            or not exact_version_id(version)
        ):
            raise HTTPException(
                409, "Each manifest member needs a unique relative key and exact S3 VersionId"
            )
        selected[key] = {
            "bucket": bucket,
            "key": base + key,
            "version_id": version,
            "storage_backend": "s3",
            "storage_kind": "object",
        }
    return selected


def retain_revision(service, euid, request, key):
    """One operation owns a frozen revision and independent, resumable member results."""
    actor = principal()
    if not actor.writable or not (actor.internal or actor.admin):
        raise HTTPException(403, "An internal write-enabled identity is required")
    if not key.strip():
        raise ValueError("A retention request needs an idempotency key")
    db = service.backend
    command = service._fingerprint({"actor": actor.subject, "request": key})
    fingerprint = service._fingerprint({"revision": euid, **request.model_dump(mode="json")})
    with db.session_scope(commit=True) as session:
        db.lock_external_key(session, operation="retention.batch", key=command)
        revision, snapshot = _snapshot(service, session, euid, edit=True)
        selected = frozen_members(snapshot)
        receipt = db.find_by_json_field(
            session,
            template_code=OPERATION_TEMPLATE,
            field="retention_command",
            value=command,
        )
        if receipt is None:
            receipt = db.create_instance(
                session,
                template_code=OPERATION_TEMPLATE,
                name="Prefix revision protection",
                json_addl={
                    "operation": "retention.request",
                    "retention_command": command,
                    "fingerprint": fingerprint,
                    "actor": actor.subject,
                    "status": "requested",
                    **request.model_dump(mode="json"),
                    "created_at": utc_now_iso(),
                },
            )
            db.create_lineage(
                session, parent=receipt, child=revision, relationship_type="retention_scope"
            )
        elif normalize_instance_payload(receipt)["fingerprint"] != fingerprint:
            raise HTTPException(409, "This retention key is bound to a different selection")
        request_euid = receipt.euid
        request_spec = binding_spec_version(receipt.euid_spec_version)
    outcomes = []
    for member, coordinate in selected.items():
        member_key = service._fingerprint({"command": command, "member": member})
        with db.session_scope(commit=True) as session:
            db.lock_external_key(session, operation="retention.member", key=member_key)
            service._registry_record(session, snapshot["prefix_euid"], action="edit")
            result = db.find_by_json_field(
                session,
                template_code=OPERATION_TEMPLATE,
                field="retention_member_key",
                value=member_key,
            )
            if result is not None:
                prior = normalize_instance_payload(result)["outcome"]
                if prior["status"] == "protected":
                    outcomes.append(prior)
                    continue
            receipt = db.find_by_euid(session, template_code=OPERATION_TEMPLATE, euid=request_euid)
            try:
                outcome = protect_coordinate(
                    service,
                    session,
                    receipt,
                    coordinate,
                    request.mode,
                    request.retain_until,
                )
                outcome["status"] = "protected"
            except StorageError as error:
                outcome = {"status": "failed", "error": type(error).__name__}
            outcome.update(relative_key=member, version_id=coordinate["version_id"])
            if result is None:
                result = db.create_instance(
                    session,
                    template_code=OPERATION_TEMPLATE,
                    name="Manifest member retention",
                    json_addl={
                        "operation": "retention.member",
                        "retention_member_key": member_key,
                        "outcome": outcome,
                        "actor": actor.subject,
                        "created_at": utc_now_iso(),
                    },
                )
                db.create_lineage(
                    session, parent=receipt, child=result, relationship_type="retention_member"
                )
            else:
                db.update_instance_json(session, result, {"outcome": outcome})
            outcomes.append(outcome)
    complete = sum(item["status"] == "protected" for item in outcomes)
    status = "protected" if complete == len(outcomes) else "partial" if complete else "failed"
    with db.session_scope(commit=True) as session:
        receipt = db.find_by_euid(
            session, template_code=OPERATION_TEMPLATE, euid=request_euid, for_update=True
        )
        db.update_instance_json(session, receipt, {"status": status, "protected_count": complete})
    return {
        "receipt_euid": request_euid,
        "receipt_euid_spec_version": request_spec,
        "status": status,
        "members": outcomes,
    }


def attach_prefix_revisions(router, service):
    from dewey_service.owy_member_handoff import attach_handoff
    from dewey_service.revision_member_sets import attach_member_sets

    attach_handoff(router, service)
    attach_member_sets(router, service)

    @router.post("/prefix-revisions", status_code=201)
    def register(
        body: PrefixRevision,
        response: Response,
        key: str | None = Header(None, alias="Idempotency-Key"),
    ):
        if body.retention is not None and not (key or "").strip():
            raise ValueError("Specify Idempotency-Key for registration with retention")
        code, receipt = register_revision(service, body)
        if body.retention is not None:
            receipt["retention"] = retain_revision(
                service,
                receipt["revision_euid"],
                body.retention,
                "register:" + key,
            )
        response.status_code = code
        return receipt

    @router.get("/prefix-revisions/{revision_euid}")
    def read(revision_euid: str):
        with service.backend.session_scope(commit=False) as session:
            return _snapshot(service, session, revision_euid)[1]

    @router.post("/prefix-revisions/{revision_euid}/retention")
    def retain(revision_euid: str, request: Retention, key: str = Header(alias="Idempotency-Key")):
        return retain_revision(service, revision_euid, request, key)

    @router.post("/prefix-revisions/{revision_euid}/access")
    def access(revision_euid: str, relative_key: str):
        with service.backend.session_scope(commit=False) as session:
            _, snapshot = _snapshot(service, session, revision_euid)
            coordinate = frozen_members(snapshot).get(relative_key)
            if coordinate is None:
                raise HTTPException(404, "This member is outside the selected revision")
        return service.registry_download(
            euid=snapshot["prefix_euid"],
            relative_key=relative_key,
            version_id=coordinate["version_id"],
            read_mode="locked",
            frozen_revision=revision_euid,
        )
