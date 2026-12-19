"""Dewey-owned Atlas uploads and previews with broker-verified human provenance."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Literal
from urllib.parse import quote
from uuid import UUID

from daylily_tapdb import generic_instance
from daylily_tapdb.euid import binding_spec_version
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_
from starlette.concurrency import run_in_threadpool

from dewey_service import atlas_session_records as session_records
from dewey_service.annotation_api import delegated
from dewey_service.atlas_custody import (
    ChangeCustody,
    SharedCustody,
    StaffScope,
    custody_for_listing,
    effective_custody,
    ignore_scan,
    require_file_scope,
    transfer,
)
from dewey_service.atlas_manifests import record_fields
from dewey_service.atlas_pdf_preview import RasterRequest, raster
from dewey_service.atlas_scan_ocr import drain, eligible, scan_result
from dewey_service.ocr_preview import Highlight, highlighted_page
from dewey_service.registry_access import (
    OPERATION_TEMPLATE,
    is_staff_email,
    principal,
    record_clause,
    require_internal_identity,
    require_record,
)
from dewey_service.tapdb_backend import normalize_instance_payload, utc_now_iso

RASTER_PREVIEW_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
PREVIEW_CONTENT_TYPES = RASTER_PREVIEW_TYPES | {"application/pdf", "text/plain"}
MAX_PREVIEW_BYTES = 50 * 1024 * 1024
PROVENANCE_OPERATION = "atlas_document_registered"
_REGISTRATION: ContextVar[dict[str, Any] | None] = ContextVar("atlas_registration", default=None)


class Upload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    artifact_type: str = Field(min_length=1)
    original_filename: str = Field(min_length=1, max_length=255)
    content_type: str | None = None
    producer_system: Literal["atlas"] = "atlas"
    producer_object_euid: None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    lock_after_import: bool = False


class Complete(BaseModel):
    model_config = ConfigDict(extra="forbid")
    upload_token: str = Field(min_length=1, max_length=16000)
    checksums: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


def registration_context_value():
    return _REGISTRATION.get()


@contextmanager
def registration_context(request, actor, claims, metadata, key):
    if not actor.writable:
        raise HTTPException(403, "Dewey document upload requires write permission")
    value = {
        "contract": "dewey.atlas-registration/v1",
        "issuer": request.app.state.settings.external_broker_handoff_exchange_url,
        "subject": actor.subject,
        "email": actor.email,
        "email_verified": True,
        "internal": "daylily:internal-user" in actor.groups,
        "calling_service": "atlas",
        "tenant_id": claims["delegated_tenant_id"],
        "operation_id": claims["operation_id"],
    }
    scope = None
    if claims.get("accession_staff_scope") is not None:
        scope = StaffScope.from_claims(claims, actor)
        value["initial_custody_tenant_id"] = str(scope.custody_tenant_id)
    from dewey_service.atlas_manifests import binding

    value.update(binding(metadata, scope, claims["operation_id"], key, actor))
    value.update(session_records.binding(metadata, scope, claims["operation_id"], key, actor))
    token = _REGISTRATION.set(value)
    try:
        yield
    finally:
        _REGISTRATION.reset(token)


def require_upload_registrant(token_payload):
    """A signed Atlas upload can only be completed by its original verified human."""
    retained = token_payload.get("atlas_registration")
    current = registration_context_value()
    if retained is None and current is None:
        return None
    if not isinstance(retained, dict) or current is None:
        raise HTTPException(403, "This upload requires its original Atlas human delegation")
    identity = (
        "contract",
        "issuer",
        "subject",
        "email",
        "email_verified",
        "internal",
        "calling_service",
        "tenant_id",
    )
    if any(retained.get(key) != current.get(key) for key in identity):
        raise HTTPException(403, "Upload registration identity or tenant changed")
    if retained.get("initial_custody_tenant_id") and (
        current.get("initial_custody_tenant_id") != retained["initial_custody_tenant_id"]
    ):
        raise HTTPException(403, "Verified staff custody changed during the upload")
    if (retained.get("manifest_customers"), retained.get("manifest_slot")) != (
        current.get("manifest_customers"),
        current.get("manifest_slot"),
    ):
        raise HTTPException(403, "The signed manifest customer binding changed")
    if retained.get("session_record_slot") != current.get("session_record_slot"):
        raise HTTPException(403, "The signed session record reservation changed")
    if (token_payload.get("metadata") or {}).get("atlas_document_role") == session_records.ROLE:
        if not retained.get("session_record_slot"):
            raise HTTPException(403, "This upload has no restricted session record reservation")
    return retained


def retain_registration(
    service, session, *, artifact, provenance, payload, source_etag=None, document_role=None
):
    """Create a typed receipt and lineage in the artifact's creation transaction."""
    receipt = service.backend.create_instance(
        session,
        template_code=OPERATION_TEMPLATE,
        name="Atlas document registered",
        json_addl={
            **provenance,
            **record_fields(provenance),
            **session_records.record_fields(provenance),
            "operation": PROVENANCE_OPERATION,
            "actor": principal().subject,
            "created_at": utc_now_iso(),
            "status": "complete",
            "storage_uri": payload["storage_uri"],
            "version_id": payload["version_id"],
            "source_etag": source_etag,
            "document_role": document_role,
        },
    )
    service.backend.create_lineage(
        session,
        parent=artifact,
        child=receipt,
        relationship_type="has_storage_operation",
    )

    if provenance.get("initial_custody_tenant_id"):
        fields = {"atlas_custody_tenant_id": provenance["initial_custody_tenant_id"]}
        if provenance.get("manifest_customers") or provenance.get("session_record_slot"):
            fields.update(record_fields(provenance))
            fields.update(session_records.record_fields(provenance))
            policy = service._registry_policy(session, artifact)
            service.backend.update_instance_json(session, policy, {"explicit_restriction": True})
        service.backend.update_instance_json(session, artifact, fields)
    if document_role in {"paperwork", "tube_scan"} and eligible(
        normalize_instance_payload(artifact)
    ):
        from dewey_service.atlas_scan_ocr import enqueue

        enqueue(
            service,
            session,
            artifact,
            normalize_instance_payload(receipt),
            actor=principal().subject,
        )


def registered_page(settings, euid):
    if not settings.share_application_origin:
        raise HTTPException(503, "Dewey's explicit application origin is required")
    return f"{settings.share_application_origin}/records/{quote(euid, safe='')}"


def _require_private_atlas_image(request, actor):
    """A broker-verified Atlas human may read a scan through the managed private application."""
    from dewey_service.share_context import current_share_audit_context

    settings = request.app.state.settings
    ingress = current_share_audit_context()
    peer = request.scope.get("client")
    public_assertion = request.headers.getlist(settings.share_public_ingress_assertion_header)
    private_assertion = request.headers.getlist(settings.share_ingress_assertion_header)
    if (
        not settings.share_trusted_proxy_peer
        or not settings.share_ingress_assertion
        or not settings.share_public_ingress_assertion
        or not peer
        or peer[0] != settings.share_trusted_proxy_peer
        or ingress.get("managed_origin") is not True
        or ingress.get("public_recipient") is not False
        or public_assertion
        or (private_assertion and ingress.get("trusted_tailnet") is not True)
    ):
        raise HTTPException(
            403, "Atlas scan images require the managed private application ingress"
        )
    require_internal_identity(actor)


def preview(service, settings, euid, *, scope=None):
    with service.backend.session_scope(commit=False) as session:
        artifact = service._registry_record(session, euid, action="download")
        require_record(service.backend, session, artifact, "metadata")
        value = normalize_instance_payload(artifact)
        if (
            artifact.type != "artifact"
            or value.get("storage_kind") != "object"
            or value.get("storage_backend") != "s3"
        ):
            raise HTTPException(415, "Only registered Dewey file objects have Atlas previews")
        receipts = [
            row
            for row in service.backend.list_children(
                session,
                parent=artifact,
                relationship_type="has_storage_operation",
            )
            if row.type == "storage_operation"
            and normalize_instance_payload(row).get("operation") == PROVENANCE_OPERATION
        ]
        if len(receipts) != 1:
            raise HTTPException(
                403, "Verified original Atlas registration provenance is unavailable"
            )
        provenance = normalize_instance_payload(receipts[0])
        if (
            provenance.get("contract") != "dewey.atlas-registration/v1"
            or provenance.get("calling_service") != "atlas"
            or provenance.get("issuer") != settings.external_broker_handoff_exchange_url
            or not provenance.get("subject")
            or provenance.get("email_verified") is not True
            or provenance.get("internal") is not True
            or (scope is None and not is_staff_email(str(provenance.get("email") or "")))
            or not provenance.get("tenant_id")
            or (scope is None and provenance["tenant_id"] not in principal().tenant_ids)
            or (
                scope is None
                and value.get("atlas_custody_tenant_id") is not None
                and value["atlas_custody_tenant_id"] not in principal().tenant_ids
            )
            or provenance.get("storage_uri") != value.get("storage_uri")
            or provenance.get("version_id") != value.get("version_id")
        ):
            raise HTTPException(
                403, "Original registration does not authorize this document preview"
            )
        require_file_scope(artifact, effective_custody(artifact, receipts[0]), scope)
        filename = value.get("original_filename")
        location = (value["storage_uri"], value.get("version_id"))
        artifact_spec = binding_spec_version(artifact.euid_spec_version)
    record_url = registered_page(settings, euid)
    access = service.registry_download(
        euid=euid,
        ttl_seconds=300,
        inline_preview=True,
        expected_location=location,
    )
    if access.get("delivery") != "private_gateway":
        raise HTTPException(403, "This document requires direct Dewey download permission")
    result = {
        "artifact_euid": euid,
        "euid_spec_version": artifact_spec,
        "access_receipt_euid_spec_version": access["receipt_euid_spec_version"],
        "record_url": record_url,
        "download_url": access["url"],
        "content_type": access["content_type"],
        "size": access["size"],
        "original_filename": filename,
        "expires_in": access["expires_in"],
        "access_receipt_euid": access["receipt_euid"],
    }
    if access["content_type"] == "application/pdf":
        result["raster"] = {
            "url": access["url"] + "/pdf-page-1.png",
            "content_type": "image/png",
            "page": 1,
        }
    return result


class ExistingFileSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(default="", max_length=250)
    page: int = Field(default=1, ge=1, le=100000)
    page_size: int = Field(default=25, ge=1, le=50)


def existing_file_summary(record, settings, *, custodian=None):
    value = normalize_instance_payload(record)
    return {
        "artifact_euid": record.euid,
        "file_status": record.bstatus,
        "euid_spec_version": binding_spec_version(record.euid_spec_version),
        "tenant_id": str(record.tenant_id) if record.tenant_id else None,
        "name": value.get("original_filename") or record.name,
        "content_type": value.get("content_type"),
        "created_at": record.created_dt.isoformat(),
        "custody_tenant_id": custodian,
        "customer_tenant_ids": value.get("atlas_shared_customer_tenant_ids", []),
        "record_url": registered_page(settings, record.euid),
    }


def existing_files(service, settings, tenant_id, *, search=None, euid=None, scope=None):
    artifact = generic_instance
    with service.backend.session_scope(commit=False) as session:
        if euid is not None:
            session_records.authorize_resolution(service, session, euid)
        query = service._registry_query(session, scopes=("artifact",)).filter(
            artifact.json_addl["storage_kind"].astext == "object",
            artifact.json_addl["storage_backend"].astext == "s3",
            record_clause(session, artifact, "download"),
        )
        # The entire mixed original is either visible or absent, including in pagination.
        associated = artifact.json_addl["atlas_shared_customer_tenant_ids"]
        if scope is None:
            query = query.filter(associated.is_(None))
        elif not scope.all_customers:
            query = query.filter(
                or_(
                    associated.is_(None),
                    associated.contained_by(
                        [
                            str(customer)
                            for customer in scope.customer_tenant_ids
                            if customer != scope.custody_tenant_id
                        ]
                    ),
                )
            )
        native_custody = custody_for_listing(artifact, settings)
        query = query.add_columns(native_custody.label("custodian"))
        if scope is None or not scope.all_customers:
            tenants = (
                {UUID(tenant_id)}
                if scope is None
                else {scope.custody_tenant_id, *scope.customer_tenant_ids}
            )
            granted = native_custody.in_([str(tenant) for tenant in tenants])
            query = query.filter(
                or_(granted, native_custody.is_(None)) if scope is None else granted
            )
        if euid is not None:
            record = query.filter(artifact.euid == euid).one_or_none()
            if record is None or record[0].bstatus == "deleted":
                raise HTTPException(404, "Registered Dewey file unavailable")
            return existing_file_summary(record[0], settings, custodian=record[1])
        # Keep authorized resolution and previews for every existing association.
        query = query.filter(artifact.bstatus.notin_(("ignored", "deleted")))
        text = search.text.strip().lower()
        if text:
            query = query.filter(
                or_(
                    func.lower(artifact.euid).contains(text, autoescape=True),
                    func.lower(artifact.name).contains(text, autoescape=True),
                    func.lower(artifact.json_addl["original_filename"].astext).contains(
                        text, autoescape=True
                    ),
                    func.lower(artifact.json_addl["description"].astext).contains(
                        text, autoescape=True
                    ),
                )
            )
        rows = (
            query.order_by(artifact.created_dt.desc(), artifact.euid)
            .offset((search.page - 1) * search.page_size)
            .limit(search.page_size + 1)
            .all()
        )
        return {
            "items": [
                existing_file_summary(row, settings, custodian=tenant)
                for row, tenant in rows[: search.page_size]
            ],
            "has_more": len(rows) > search.page_size,
        }


def attach_atlas_documents(app):
    router = APIRouter(prefix="/api/v1", tags=["Atlas documents"])
    service = app.state.service

    @router.post("/atlas/artifacts/search")
    async def search_existing(request: Request, body: ExistingFileSearch):
        async with delegated(
            request, "dewey.atlas-document.search", "existing-files", calling_service="atlas"
        ) as (actor, claims):
            return await run_in_threadpool(
                existing_files,
                service,
                app.state.settings,
                claims["delegated_tenant_id"],
                search=body,
                scope=StaffScope.from_claims(claims, actor)
                if "accession_staff_scope" in claims
                else None,
            )

    @router.get("/atlas/artifacts/{euid}")
    async def resolve_existing(request: Request, euid: str):
        async with delegated(
            request, "dewey.atlas-document.resolve", euid, calling_service="atlas"
        ) as (actor, claims):
            return await run_in_threadpool(
                existing_files,
                service,
                app.state.settings,
                claims["delegated_tenant_id"],
                euid=euid,
                scope=StaffScope.from_claims(claims, actor)
                if "accession_staff_scope" in claims
                else None,
            )

    @router.post("/atlas/artifacts/upload-sessions")
    async def create_upload(
        request: Request,
        body: Upload,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=512),
    ):
        async with delegated(
            request, "dewey.atlas-document.upload", idempotency_key, calling_service="atlas"
        ) as (actor, claims):
            if body.metadata.get("atlas_document_role") == session_records.ROLE and (
                body.content_type != "application/pdf"
                or body.original_filename != session_records.FILENAME
                or body.artifact_type != "other"
                or body.lock_after_import
            ):
                raise HTTPException(422, "Invalid Atlas session record PDF reservation")
            if body.metadata.get("atlas_document_role") == "tube_scan":
                StaffScope.from_claims(claims, actor)
                if not (body.content_type or "").startswith("image/"):
                    raise HTTPException(422, "Tube scans must be images")
            if body.metadata.get(
                "atlas_document_role"
            ) == "bulk_manifest" and body.content_type not in {
                "text/csv",
                "text/tab-separated-values",
            }:
                raise HTTPException(422, "A bulk manifest must be CSV or TSV")
            with registration_context(request, actor, claims, body.metadata, idempotency_key):
                code, payload = await run_in_threadpool(
                    service.create_upload_session,
                    **body.model_dump(),
                    idempotency_key=idempotency_key,
                )
        if body.metadata.get("atlas_document_role") == "bulk_manifest":
            payload = {**payload, "custody_policy": "dewey.daylily-bulk-manifest/1"}
        if body.metadata.get("atlas_document_role") == session_records.ROLE:
            payload = {**payload, "custody_policy": session_records.POLICY}
        return {"status_code": code, **payload}

    @router.post("/atlas/artifacts/upload-sessions/complete")
    async def complete_upload(
        request: Request,
        body: Complete,
        background_tasks: BackgroundTasks,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=512),
    ):
        async with delegated(
            request, "dewey.atlas-document.complete", idempotency_key, calling_service="atlas"
        ) as (actor, claims):
            with registration_context(request, actor, claims, body.metadata, idempotency_key):
                code, payload = await run_in_threadpool(
                    service.complete_upload_session,
                    **body.model_dump(),
                    idempotency_key=idempotency_key,
                )
        if (payload.get("metadata") or {}).get("atlas_document_role") in {
            "tube_scan",
            "paperwork",
        } and eligible(payload):
            background_tasks.add_task(drain, service, app.state.settings)
        if body.metadata.get("atlas_document_role") == session_records.ROLE:
            payload = {**payload, "custody_policy": session_records.POLICY}
        return {
            "status_code": code,
            **payload,
            "record_url": registered_page(app.state.settings, payload["artifact_euid"]),
        }

    @router.post("/records/{euid}/atlas-preview")
    async def document_preview(
        request: Request, euid: str, representation: Literal["metadata", "image"] = "metadata"
    ):
        async with delegated(
            request, "dewey.atlas-document.preview", euid, calling_service="atlas"
        ) as (actor, claims):
            scope = (
                StaffScope.from_claims(claims, actor) if "accession_staff_scope" in claims else None
            )
            if representation == "image":
                _require_private_atlas_image(request, actor)
            result = await run_in_threadpool(
                preview, service, app.state.settings, euid, scope=scope
            )
            if representation == "metadata":
                return result
            if result["content_type"] not in RASTER_PREVIEW_TYPES:
                raise HTTPException(415, "A raster image is required for a scan thumbnail")
            from dewey_service.private_download import stream_current_receipt

            # Only the receipt just issued for this artifact can reach the streaming path.
            return await run_in_threadpool(
                stream_current_receipt, result["access_receipt_euid"], request, service
            )

    @router.get("/atlas/artifacts/{euid}/ocr")
    async def read_scan_text(request: Request, euid: str):
        async with delegated(
            request, "dewey.atlas-document.ocr.read", euid, calling_service="atlas"
        ) as (actor, claims):
            return await run_in_threadpool(
                scan_result, service, app.state.settings, actor, claims, euid
            )

    @router.post("/atlas/artifacts/{euid}/ocr")
    async def request_scan_text(
        request: Request,
        euid: str,
        background_tasks: BackgroundTasks,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=512),
    ):
        async with delegated(
            request, "dewey.atlas-document.ocr.run", euid, calling_service="atlas"
        ) as (actor, claims):
            result = await run_in_threadpool(
                scan_result, service, app.state.settings, actor, claims, euid, key=idempotency_key
            )
        if result["status"] == "pending":
            background_tasks.add_task(drain, service, app.state.settings)
        return result

    @router.post("/atlas/artifacts/{euid}/ignore")
    async def mark_scan_ignored(
        request: Request,
        euid: str,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=512),
    ):
        from dewey_service.atlas_custody import require_removal_instruction

        # Resolve the existing file identity only. No read token authorizes a disposition.
        async with delegated(
            request, "dewey.atlas-document.resolve", euid, calling_service="atlas"
        ) as (actor, claims):
            await require_removal_instruction(request, actor, claims, euid, idempotency_key)
            return await run_in_threadpool(
                ignore_scan, service, app.state.settings, actor, claims, euid, idempotency_key
            )

    @router.post("/atlas/artifacts/{euid}/custody")
    async def assign_custody(
        request: Request,
        euid: str,
        body: ChangeCustody,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=512),
    ):
        async with delegated(
            request, "dewey.atlas-document.custody", body.resource(euid), calling_service="atlas"
        ) as (actor, claims):
            return await run_in_threadpool(
                transfer, service, app.state.settings, actor, claims, euid, body, idempotency_key
            )

    @router.post("/atlas/artifacts/{euid}/shared-custody")
    async def assign_shared_custody(
        request: Request,
        euid: str,
        body: SharedCustody,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=512),
    ):
        async with delegated(
            request,
            "dewey.atlas-document.shared-custody",
            body.resource(euid),
            calling_service="atlas",
        ) as (actor, claims):
            return await run_in_threadpool(
                transfer, service, app.state.settings, actor, claims, euid, body, idempotency_key
            )

    @router.post("/records/{euid}/ocr-highlight")
    def evidence_highlight(euid: str, body: Highlight):
        png = highlighted_page(service, app.state.settings, euid, body)
        return Response(
            png,
            media_type="image/png",
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    @router.post("/records/{euid}/atlas-preview-image")
    async def document_preview_image(request: Request, euid: str, body: RasterRequest):
        from dewey_service.registry_access import require_internal_person

        require_internal_person(request, getattr(request.state, "registry_principal", None))
        settings = app.state.settings
        if not settings.atlas_preview_origin:
            raise HTTPException(503, "Atlas PDF preview origin is not configured")
        if request.headers.get("origin") != settings.atlas_preview_origin:
            raise HTTPException(403, "Atlas PDF preview requires its configured browser origin")
        png = await run_in_threadpool(raster, service, settings, euid, body.capability)
        return Response(
            png,
            media_type="image/png",
            headers={
                "Cache-Control": "private, no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            },
        )

    app.include_router(router)
