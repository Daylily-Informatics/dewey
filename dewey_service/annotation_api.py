"""Dewey-owned managed annotations submitted by a broker-delegated human."""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx
from daylily_tapdb.euid import binding_spec_version
from fastapi import APIRouter, HTTPException, Request
from itsdangerous import BadSignature
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from dewey_service import atlas_session_records
from dewey_service.artifact_ui import resolve_artifact_type
from dewey_service.audit import authenticated_user_email_context
from dewey_service.auth import LoginError, project_broker_identity
from dewey_service.recipient_identity import registered_request
from dewey_service.registry_access import Principal, is_staff_email, principal_context
from dewey_service.storage import StorageObjectNotFoundError, storage_authorization_context
from dewey_service.tapdb_backend import utc_now_iso

MAX_BYTES = 50 * 1024 * 1024


class AnnotationContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: dict[str, str]
    target_url: str = Field(min_length=1, max_length=2048)
    description: str = Field(default="", max_length=2000)


class CreateAnnotationUpload(AnnotationContext):
    model_config = ConfigDict(extra="forbid")
    filename: str = Field(min_length=1, max_length=255)
    size: int = Field(ge=1, le=MAX_BYTES)
    content_type: str = Field(default="application/octet-stream", max_length=128)


class CompleteAnnotationUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    upload_token: str = Field(min_length=1, max_length=16000)


@asynccontextmanager
async def delegated(request, operation, resource, *, calling_service="kahlo"):
    settings = request.app.state.settings
    token = request.headers.get("X-DAYLILY-Delegation")
    if not token or request.headers.get("authorization"):
        raise HTTPException(401, "A single human delegation credential is required")
    if (
        not settings.external_broker_service_token
        or not settings.external_broker_handoff_exchange_url
    ):
        raise HTTPException(503, "Dewey registered broker configuration is required")
    protected_upload = (
        calling_service == "atlas"
        and operation in {"dewey.atlas-document.upload", "dewey.atlas-document.complete"}
        and resource.startswith(atlas_session_records.OPERATION_PREFIX)
    )
    if protected_upload:
        stage = ":create" if operation == "dewey.atlas-document.upload" else ":complete"
        if not resource.endswith(stage):
            raise HTTPException(403, "Session record operation does not match the upload stage")
    authorization = {
        "action": "hipaa_permission" if protected_upload else "introspect",
        "credential": token,
        "operation": operation,
        "resource": resource,
    }
    try:
        async with httpx.AsyncClient(
            timeout=10, verify=settings.external_broker_ca_bundle or True
        ) as client:
            response = await client.post(
                settings.external_broker_handoff_exchange_url,
                headers={
                    "Authorization": f"Bearer {settings.external_broker_service_token}",
                    "X-DAYLILY-Service-ID": settings.external_broker_service_id,
                },
                json={"delegation": authorization},
            )
    except httpx.RequestError as exc:
        raise HTTPException(503, "Login delegation service unavailable") from exc
    if response.status_code != 200:
        raise HTTPException(
            response.status_code if response.status_code in {401, 403} else 503,
            "Human delegation was rejected or is unavailable",
        )
    try:
        claims = response.json()
    except ValueError as exc:
        raise HTTPException(503, "Invalid Login delegation response") from exc
    if not isinstance(claims, dict) or not isinstance(claims.get("user"), dict):
        raise HTTPException(503, "Invalid Login delegation response")
    if claims.get("calling_service") != calling_service:
        raise HTTPException(403, "Human delegation from the required service is required")
    # Login authenticated the human for this caller, operation and resource.
    # A delegation neither consumes nor establishes a Dewey browser session.
    if claims["user"].get("recipient_identity") is not None:
        raise HTTPException(403, "Recipient credentials cannot authorize a human delegation")
    try:
        user = project_broker_identity(claims["user"], request)
    except LoginError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    if calling_service == "kahlo" and "daylily:internal-user" not in user.cognito_groups:
        raise HTTPException(403, "Internal human delegation from Kahlo is required")
    if calling_service == "atlas":
        verified = claims["user"]
        if (
            verified.get("email_verified") is not True
            or verified.get("verification_state") != "verified"
        ):
            raise HTTPException(403, "Atlas documents require a verified canonical human")
        if (
            operation == "dewey.atlas-document.preview"
            and claims.get("accession_staff_scope") is None
            and (
                "daylily:internal-user" not in user.cognito_groups
                or not is_staff_email(user.email)
            )
        ):
            raise HTTPException(403, "Atlas preview requires a verified internal staff viewer")
        tenant_ids = verified.get("tenant_ids") or []
        tenant = request.app.state.service.backend.tenant_id
        if not tenant:
            # Dewey's retained global store remains global. Login's explicit
            # primary tenant owns new document provenance and viewer policy.
            tenant = verified.get("primary_tenant_id")
        if not tenant or tenant not in tenant_ids:
            raise HTTPException(403, "The delegated human is not entitled to this Dewey tenant")
        claims["delegated_tenant_id"] = tenant
    actor = Principal(
        subject=user.user_sub,
        email=user.email,
        roles=tuple(user.roles),
        groups=tuple(user.cognito_groups),
        internal=(
            "daylily:internal-user" in user.cognito_groups
            or user.email.rpartition("@")[2] in settings.registry_internal_domains
        ),
        service=False,
        annotation_upload=operation in {"dewey.annotation.create", "dewey.annotation.complete"},
        email_verified=claims["user"].get("email_verified") is True,
        tenant_ids=tuple(claims["user"].get("tenant_ids") or ()),
    )
    if calling_service == "atlas" and claims.get("accession_staff_scope") is not None:
        from dewey_service.atlas_custody import StaffScope

        scope = StaffScope.from_claims(claims, actor)
        claims["delegated_tenant_id"] = str(scope.custody_tenant_id)
        actor = replace(
            actor,
            atlas_staff_customers=tuple(map(str, scope.customer_tenant_ids)),
            atlas_all_customers=scope.all_customers,
            atlas_staff_custody_tenant_id=str(scope.custody_tenant_id),
        )

    def verify_session_record():
        # Only the owner knows whether an existing file is a session record.
        # Reuse the original credential, bound to this exact operation and file.
        if protected_upload:
            return claims
        response = registered_request(
            settings,
            "external_broker_handoff_exchange_url",
            {"delegation": {**authorization, "action": "hipaa_permission"}},
        )
        if response.status_code != 200:
            raise HTTPException(
                response.status_code if response.status_code in {401, 403} else 503,
                "Login could not authorize this session record",
            )
        try:
            decision = response.json()
        except ValueError as exc:
            raise HTTPException(503, "Invalid Login permission response") from exc
        if not isinstance(decision, dict) or any(
            decision.get(key) != claims.get(key)
            for key in (
                "calling_service",
                "operation",
                "operation_id",
                "resource",
                "accession_staff_scope",
            )
        ):
            raise HTTPException(403, "Login delegation scope changed")
        return decision

    eligible = protected_upload or (
        calling_service == "atlas"
        and operation in {"dewey.atlas-document.resolve", "dewey.atlas-document.preview"}
    )
    with (
        principal_context(actor),
        authenticated_user_email_context(actor.email),
        atlas_session_records.permission_request(
            actor, verify_session_record if eligible else None
        ),
    ):
        yield actor, claims


def managed_payload(service, actor, resource, body):
    validate_context(body)
    metadata = {
        "annotation_operation_id": resource,
        "annotation_owner_subject": actor.subject,
        "calling_service": "kahlo",
        "declared_size": body.size,
        "target": body.target,
        "target_url": body.target_url,
        "run_name": body.target["run_name"],
        "xfer_name": body.target.get("xfer_name", ""),
        "description": body.description.strip(),
    }
    return {
        "artifact_type": resolve_artifact_type("other", body.filename),
        "original_filename": service._safe_filename(body.filename),
        "content_type": body.content_type.strip() or None,
        "producer_system": "kahlo",
        "producer_object_euid": None,
        "metadata": metadata,
        "lock_after_import": False,
        "description": body.description.strip(),
    }


def managed_key(service, actor, resource, payload):
    spec = {
        k: payload[k]
        for k in (
            "artifact_type",
            "original_filename",
            "content_type",
            "producer_system",
            "producer_object_euid",
            "metadata",
            "lock_after_import",
            "description",
        )
    }
    spec["description"] = spec["description"] or None
    return service._managed_key(
        namespace="uploads",
        seed=f"annotation:{actor.subject}:{resource}:create:{service._fingerprint(spec)}",
        filename=payload["original_filename"],
    )


def managed_receipt(service, actor, resource, receipt):
    try:
        payload = service._upload_serializer.loads(receipt)
        meta = payload["metadata"]
        if (
            meta["annotation_operation_id"] != resource
            or meta["annotation_owner_subject"] != actor.subject
            or meta["calling_service"] != "kahlo"
            or payload["bucket"] != service.managed_storage_bucket
            or payload["key"] != managed_key(service, actor, resource, payload)
        ):
            raise HTTPException(
                403, "Managed upload receipt does not belong to this human, operation and location"
            )
        return payload
    except (BadSignature, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(401, "Invalid managed upload receipt") from exc


def validate_context(body):
    import re

    target = body.target
    if (
        target.get("scope") not in {"run", "attempt"}
        or not re.fullmatch(r"[a-f0-9]{64}", target.get("run_identity_key", ""))
        or not target.get("run_name")
        or any(
            len(v) > 1024 or any(ord(c) < 32 or ord(c) == 127 for c in v) for v in target.values()
        )
    ):
        raise HTTPException(400, "Exact run context and a printable run name are required")
    if target["scope"] == "attempt":
        identity = target.get("attempt_id", "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", identity) or not target.get(
            "xfer_name"
        ):
            raise HTTPException(400, "Exact transfer context and name are required")
        expected = "/seqnas/xfer/" + quote(identity, safe="")
    else:
        if target.get("attempt_id"):
            raise HTTPException(400, "Physical run context cannot name a transfer attempt")
        expected = "/seqnas/physical-run/" + target["run_identity_key"]
    parsed = urlsplit(body.target_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path != expected
    ):
        raise HTTPException(400, "Canonical Kahlo target URL must match the exact run or transfer")


def link_context(service, actor, euid, operation_id, body):
    """Append a human-audited native external reference; never change file ownership."""
    validate_context(body)
    operation_id = str(UUID(operation_id))
    payload = {
        "euid": euid,
        "target": body.target,
        "target_url": body.target_url,
        "description": body.description.strip(),
    }
    key = f"seqnas-context:{actor.subject}:{operation_id}"
    fingerprint = service._fingerprint(payload)
    with service.backend.session_scope(commit=True) as session:
        lock = int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big", signed=True)
        session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock})
        record = service._registry_record(session, euid, action="edit", lock=True)
        replay = service._idempotency_replay(
            session,
            operation="annotation.context.link",
            idempotency_key=key,
            fingerprint=fingerprint,
        )
        if replay is not None:
            return {
                **replay.response,
                "euid_spec_version": binding_spec_version(record.euid_spec_version),
                "tenant_id": str(record.tenant_id) if record.tenant_id else None,
            }
        external = service._find_or_create_external_object(
            session,
            external_system="kahlo",
            external_object_type="seqnas_annotation",
            external_object_id=f"{actor.subject}:{operation_id}",
            external_uri=body.target_url,
        )
        service.backend.update_instance_json(
            session,
            external,
            {
                "metadata": {
                    **payload,
                    "run_name": body.target["run_name"],
                    "xfer_name": body.target.get("xfer_name", ""),
                    "created_at": utc_now_iso(),
                    "created_by": {"subject": actor.subject, "email": actor.email},
                }
            },
        )
        service._ensure_external_object_relation(
            session,
            artifact_instance=record,
            external_object=external,
            relation_type="seqnas_annotation",
        )
        service._registry_event(session, record, "seqnas_context_linked")
        result = service._registry_payload(session, record)
        service._store_idempotency(
            session,
            operation="annotation.context.link",
            idempotency_key=key,
            fingerprint=fingerprint,
            status_code=200,
            response=result,
        )
        return result


@contextmanager
def managed_access(service, actor, key):
    # Explicit Dewey policy for internal-human annotations: only this operation's
    # managed object, with no download, listing, deletion or overwrite capability.
    # Existing record/ancestor restrictions continue to be evaluated.
    def authorize(bucket, requested_key, *, action):
        if (
            not actor.annotation_upload
            or not actor.internal
            or actor.service
            or bucket != service.managed_storage_bucket
            or requested_key != key
            or action not in {"metadata", "upload"}
        ):
            raise HTTPException(403, "Operation is outside the managed annotation scope")
        service.require_storage_access(bucket, key, action="metadata")

    with storage_authorization_context(authorize):
        yield


def attach_annotation_api(app):
    router = APIRouter(prefix="/api/v1/annotations", tags=["annotations"])
    service = app.state.service

    @router.post("/uploads/{operation_id}")
    async def create(request: Request, operation_id: UUID, body: CreateAnnotationUpload):
        resource = str(operation_id)
        async with delegated(request, "dewey.annotation.create", resource) as (actor, claims):
            spec = managed_payload(service, actor, resource, body)
            with managed_access(service, actor, managed_key(service, actor, resource, spec)):
                _, payload = await run_in_threadpool(
                    service.create_upload_session,
                    **spec,
                    idempotency_key=f"annotation:{actor.subject}:{resource}:create",
                )
                return payload

    @router.post("/uploads/{operation_id}/resume")
    async def resume(request: Request, operation_id: UUID, body: CompleteAnnotationUpload):
        resource = str(operation_id)
        async with delegated(request, "dewey.annotation.create", resource) as (actor, claims):
            token = managed_receipt(service, actor, resource, body.upload_token)
            with managed_access(service, actor, token["key"]):
                storage = service._require_storage()
                try:
                    await run_in_threadpool(
                        storage.head_object, bucket=token["bucket"], key=token["key"]
                    )
                except StorageObjectNotFoundError:
                    upload = await run_in_threadpool(
                        storage.generate_presigned_upload,
                        bucket=token["bucket"],
                        key=token["key"],
                        expires_in=service.upload_session_ttl_seconds,
                        content_type=token["content_type"],
                    )
                    # Keep the original signed registration token and idempotency fingerprint.
                    return {
                        "status": "ready",
                        "upload_token": body.upload_token,
                        "upload_method": upload["method"],
                        "upload_url": upload["url"],
                        "upload_headers": upload["headers"],
                        "expires_in": service.upload_session_ttl_seconds,
                    }
                return {"status": "stored"}

    @router.post("/uploads/{operation_id}/complete")
    async def complete(request: Request, operation_id: UUID, body: CompleteAnnotationUpload):
        resource = str(operation_id)
        async with delegated(request, "dewey.annotation.complete", resource) as (actor, claims):
            # A fresh human credential can recover already-stored bytes after PUT expiry.
            token = managed_receipt(service, actor, resource, body.upload_token)
            with managed_access(service, actor, token["key"]):
                try:
                    obj = await run_in_threadpool(
                        service._require_storage().head_object,
                        bucket=token["bucket"],
                        key=token["key"],
                    )
                except StorageObjectNotFoundError as exc:
                    raise HTTPException(
                        409, "File bytes are not present; resume this upload operation"
                    ) from exc
                size = token["metadata"].get("declared_size")
                if type(size) is not int or obj.size != size or not 0 < size <= MAX_BYTES:
                    raise HTTPException(
                        409, "Stored file size differs from the declared annotation size"
                    )
                _, result = await run_in_threadpool(
                    service.complete_upload_session,
                    upload_token=body.upload_token,
                    checksums={},
                    metadata={},
                    idempotency_key=f"annotation:{actor.subject}:{resource}:complete",
                    annotation_recovery=True,
                )

            resolved = await run_in_threadpool(service.resolve_registry, result["artifact_euid"])
            if resolved.get("owner") not in {actor.email, actor.subject}:
                raise HTTPException(
                    409, "Dewey artifact owner differs from the authenticated human"
                )
            context = AnnotationContext(
                target=token["metadata"]["target"],
                target_url=token["metadata"]["target_url"],
                description=token["description"] or "",
            )
            return await run_in_threadpool(
                link_context, service, actor, resolved["euid"], resource, context
            )

    @router.post("/artifacts/{euid}/context")
    async def context(request: Request, euid: str, body: AnnotationContext):
        async with delegated(request, "dewey.annotation.link", euid) as (actor, claims):
            return await run_in_threadpool(
                link_context, service, actor, euid, claims["operation_id"], body
            )

    @router.get("/artifacts/{euid}")
    async def resolve(request: Request, euid: str):
        async with delegated(request, "dewey.artifact.resolve", euid):
            return await run_in_threadpool(service.resolve_registry, euid)

    @router.post("/artifacts/{euid}/access")
    async def access(request: Request, euid: str):
        async with delegated(request, "dewey.artifact.access", euid):
            return await run_in_threadpool(service.registry_download, euid=euid, ttl_seconds=300)

    app.include_router(router)
