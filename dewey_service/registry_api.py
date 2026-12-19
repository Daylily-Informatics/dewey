"""Public EUID registry and storage operations; every client calls these services."""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from dewey_service.analysis_result_registration import analysis_result_registration
from dewey_service.file_versions import (
    FileEvidence,
    ProtectSelection,
    ReadMode,
    Retention,
    attach_file_versions,
    protect_files,
)
from dewey_service.registry_access import principal
from dewey_service.services.base import DeweyConflictError, DeweyNotFoundError
from dewey_service.services.catalog_provenance import CONTROLLER_REPLACEMENT_RELATIONSHIP
from dewey_service.services.fsx_access import FSxRequirement


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["object", "prefix", "set"]
    uri: str | None = None
    namespace: str | None = None
    registration_evidence: FileEvidence | None = None
    retention: Retention | None = None
    name: str | None = None
    description: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    member_euids: list[str] = Field(default_factory=list)
    producer_system: str | None = None
    artifact_type: str | None = None
    version_id: str | None = None


class MultiQCBundleRepair(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_bundle_digest: str = Field(min_length=64, max_length=64)
    repair_shares: bool = False


class RegistryDefaultsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    delivery_lifetime_seconds: int = Field(default=None, ge=1, le=3600, strict=True)
    listing_cache_ttl_seconds: int = Field(default=None, ge=0, le=300, strict=True)


class PersonalTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    lifetime_days: int = Field(default=30, ge=1, le=365, strict=True)
    role: Literal["READ_ONLY", "READ_WRITE", "ADMIN"] | None = None


class MetadataUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    description: str | None = None
    metadata: dict[str, Any] | None = None
    metadata_updates: dict[str, Any] | None = None
    add_tags: list[str] | None = None


class FSxAccessUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requirement: FSxRequirement | None


class SequencingInputEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence_uri: str


class AccessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    relative_key: str = ""
    ttl_seconds: int | None = Field(default=None, ge=1, le=3600)


class RecipientGrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_accesses: int | None = Field(default=None, ge=1, strict=True)
    recipient_type: Literal["email", "domain"]
    recipient: str
    include_subdomains: bool = False
    include_patterns: list[str] = Field(default_factory=lambda: ["**"])
    exclude_patterns: list[str] = Field(default_factory=list)
    expires_at: str | None = None
    target_euids: list[str] | None = None


class ShareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    purpose: str | None = None
    audience: Literal["recipients", "public_registered"] = "recipients"
    allowed_users: list[str] = Field(default_factory=list)
    allowed_domains: list[str] = Field(default_factory=list)
    expires_at: str | None = None
    lifetime_days: int | None = Field(default=None, ge=1, strict=True)
    grants: list[RecipientGrantRequest] | None = None
    include_patterns: list[str] = Field(default_factory=lambda: ["**"])
    exclude_patterns: list[str] = Field(default_factory=list)
    denied_emails: list[str] = Field(default_factory=list)
    delivery_modes: list[Literal["gateway"]] = Field(default_factory=lambda: ["gateway"])
    content_mode: Literal["download", "www"] = "download"
    read_mode: ReadMode | None = None
    report_entrypoint: str | None = None
    report_bundle_root: str = ""


class GrantRevocationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy_revision: int = Field(ge=1)
    reason: str | None = None


class ShareRevivalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy_revision: int = Field(ge=1)
    expires_at: str = Field(min_length=1)
    grant_euids: list[str]
    reason: str = Field(min_length=1)
    reauthorize_public_registered: bool = False


class SlugClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str
    policy_revision: int = Field(ge=1)


class LocationRebindRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    storage_uri: str
    expected_location_revision: int = Field(ge=1)
    reason: str = Field(min_length=1)
    version_id: str | None = None


class UploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    uri: str
    size: int = Field(ge=0, le=5 * 1024**4)
    content_type: str = "application/octet-stream"
    replace_etag: str | None = None


class DeletePreview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    uri: str
    kind: Literal["object", "prefix"]


class DeleteExecution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manifest_sha256: str
    confirmation: Literal["DELETE"]


def attach_registry_api(app, *, templates):
    service = app.state.service
    router = APIRouter(prefix="/api/v1", tags=["EUID registry"], dependencies=[Depends(principal)])
    from dewey_service.prefix_revisions import attach_prefix_revisions
    from dewey_service.report_preview import attach_report_preview

    attach_prefix_revisions(router, service)
    attach_file_versions(router, service)
    attach_report_preview(app, router, service)
    from dewey_service.share_gateway import attach_share_gateway

    attach_share_gateway(app, router, service)
    from dewey_service.fetch import attach_fetch_routes

    attach_fetch_routes(app, service)
    from dewey_service.recipient_api import attach_recipient_account

    attach_recipient_account(app, service, templates)

    @app.middleware("http")
    async def private_registry_responses(request, call_next):
        response = await call_next(request)
        if request.method == "GET" and request.url.path == "/obs_documentation":
            response.headers["Cache-Control"] = "private, no-store"
        elif request.method in {"GET", "HEAD"} and request.url.path.startswith(
            "/__dewey_preview/assets/"
        ):
            # The authorized report handler owns mandatory revalidation for
            # its assets. Errors without an explicit policy remain no-store.
            response.headers.setdefault("Cache-Control", "no-store")
        else:
            response.headers["Cache-Control"] = "no-store"
        # Native same-origin forms need their Origin for the allowlist check.
        # Preserve the stricter policy set by isolated preview responses.
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    @router.patch("/records/{euid}/owner")
    def owner(euid: str, data: dict[str, str] = Body(...)):
        if set(data) != {"email"}:
            raise ValueError("Supply only the new owner's email")
        return service.transfer_registry_owner(euid, data["email"])

    from botocore.exceptions import ClientError

    from dewey_service.storage import (
        StorageError,
        StorageObjectNotFoundError,
        StoragePermissionError,
    )

    @app.exception_handler(ClientError)
    async def provider_error(request, exc):
        code = exc.response.get("Error", {}).get("Code", "Unknown")
        status = (
            403
            if code in {"403", "AccessDenied"}
            else 404
            if code in {"404", "NoSuchKey", "NoSuchBucket", "NotFound"}
            else 409
            if code in {"PreconditionFailed", "ConditionalRequestConflict", "412"}
            else 502
        )
        detail = (
            "The object changed or already exists; review the target again"
            if status == 409
            else f"S3 returned {code}; check the selected location and server permissions"
        )
        return JSONResponse({"detail": detail}, status_code=status)

    from botocore.exceptions import ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError
    from sqlalchemy.exc import DBAPIError

    @app.exception_handler(DBAPIError)
    async def database_error(request, exc):
        code = getattr(exc.orig, "pgcode", None) or getattr(exc.orig, "sqlstate", None)
        timeout = code in {"57014", "55P03"}
        return JSONResponse(
            {
                "detail": "Database read deadline exceeded; narrow the query or retry"
                if timeout
                else "Dewey database operation failed; inspect service diagnostics"
            },
            status_code=504 if timeout else 503,
        )

    @app.exception_handler(TimeoutError)
    @app.exception_handler(ConnectTimeoutError)
    @app.exception_handler(ReadTimeoutError)
    @app.exception_handler(EndpointConnectionError)
    async def read_timeout(request, exc):
        return JSONResponse(
            {"detail": "Storage read did not complete within its deadline; retry explicitly"},
            status_code=504,
        )

    @app.exception_handler(StorageError)
    async def storage_error(request, exc):
        status = (
            403
            if isinstance(exc, StoragePermissionError)
            else 404
            if isinstance(exc, StorageObjectNotFoundError)
            else 502
        )
        return JSONResponse({"detail": str(exc)}, status_code=status)

    @app.exception_handler(PermissionError)
    async def permission_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    # Existing exception handling remains available to the established contracts.
    @app.exception_handler(DeweyNotFoundError)
    async def missing(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(DeweyConflictError)
    async def conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @router.post("/records", status_code=201)
    def register(
        request: Request,
        data: Registration,
        idempotency_key: str = Header(alias="Idempotency-Key"),
        projection: Literal["full", "receipt"] = "full",
    ):
        actor = principal()
        token_request = (
            {"method": request.method, "route": request.scope["route"].path}
            if actor.token_euid
            else None
        )
        if data.retention and not (
            (data.kind == "object" and (data.uri or "").startswith("s3://") and data.version_id)
            or (data.kind == "set" and data.member_euids)
        ):
            raise ValueError(
                "Registration retention requires exact S3 versions or an explicit file set"
            )
        code, result = service.register_registry(
            data.model_dump(exclude_none=True, exclude={"retention"}),
            idempotency_key=idempotency_key,
            token_request=token_request,
            receipt_only=projection == "receipt",
        )
        if data.retention:
            members = data.member_euids if data.kind == "set" else [result["euid"]]
            selection = ProtectSelection(file_euids=members, **data.retention.model_dump())
            protection = protect_files(
                service, result["euid"], selection, "register:" + idempotency_key
            )
            result = {**result, "retention": protection}
        response = JSONResponse(result, status_code=code)
        if token_request is not None:
            # The service returned only after the mutation/receipt and request
            # audit committed together. Never publish this marker before commit.
            request.state.registry_token_audit = (
                actor.token_euid,
                token_request["method"],
                token_request["route"],
                code,
            )
        return response

    @router.get("/registry/multiqc-candidates")
    def multiqc_candidates(page: int = Query(1, ge=1), limit: int = Query(100, ge=1, le=1000)):
        return service.multiqc_registration_candidates(page=page, limit=limit)

    @router.get("/records/{euid}/multiqc-bundle")
    def multiqc_bundle_plan(euid: str):
        return service.inspect_multiqc_registration(euid)

    @router.post("/records/{euid}/multiqc-bundle")
    def multiqc_bundle_repair(euid: str, data: MultiQCBundleRepair):
        return service.repair_multiqc_registration(euid, **data.model_dump())

    @router.get("/records/{euid}")
    def resolve(euid: str, projection: str = "full"):
        return service.resolve_registry(euid, projection=projection)

    @router.get("/records/{euid}/metadata")
    def record_metadata(euid: str):
        return service.registry_section(euid, "metadata")

    @router.get("/records/{euid}/analysis-result-registration")
    def result_registration(euid: str):
        """Frozen execution evidence. Only the producing service may read failed or canceled results."""
        return analysis_result_registration(service, euid, producer=principal())

    @router.get("/analysis-results/registrations/{receipt_euid}")
    def registration_receipt(receipt_euid: str):
        """Read one original registration under current set and member metadata rights."""
        from dewey_service.analysis_snapshot import registration_by_receipt

        return registration_by_receipt(service, receipt_euid)

    @router.get("/records/{euid}/activity")
    def record_activity(
        euid: str, page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100)
    ):
        return service.registry_section(euid, "activity", page=page, limit=limit)

    @router.get("/records/{euid}/members")
    def record_members(euid: str, page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100)):
        return service.registry_section(euid, "members", page=page, limit=limit)

    @router.patch("/records/{euid}")
    def edit(euid: str, data: MetadataUpdate, projection: Literal["full", "receipt"] = "full"):
        return service.update_registry(
            euid, data.model_dump(exclude_unset=True), receipt_only=projection == "receipt"
        )

    @router.patch("/records/{euid}/fsx-access")
    def edit_fsx_access(euid: str, data: FSxAccessUpdate):
        return service.update_fsx_access(euid, data.requirement)

    @router.put("/records/{euid}/sequencing-inputs/{input_euid}")
    def record_sequencing_input(euid: str, input_euid: str, data: SequencingInputEvidence):
        return service.record_sequencing_input(euid, input_euid, data.evidence_uri)

    @router.get("/records/{euid}/sequencing-inputs")
    def sequencing_inputs(
        euid: str, page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100)
    ):
        return service.catalog_provenance(euid, inputs=True, page=page, limit=limit)

    @router.get("/records/{euid}/analysis-controllers")
    def analysis_controllers(
        euid: str, page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100)
    ):
        return service.catalog_provenance(euid, inputs=False, page=page, limit=limit)

    @router.put("/records/{euid}/replacements/{replacement_euid}")
    def record_replacement(euid: str, replacement_euid: str, data: SequencingInputEvidence):
        return service.record_controller_replacement(euid, replacement_euid, data.evidence_uri)

    @router.get("/records/{euid}/replacements")
    def replacements(euid: str, page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100)):
        return service.catalog_provenance(
            euid,
            inputs=False,
            relationship_type=CONTROLLER_REPLACEMENT_RELATIONSHIP,
            page=page,
            limit=limit,
        )

    @router.get("/records/{euid}/predecessors")
    def predecessors(euid: str, page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100)):
        return service.catalog_provenance(
            euid,
            inputs=True,
            relationship_type=CONTROLLER_REPLACEMENT_RELATIONSHIP,
            page=page,
            limit=limit,
        )

    @router.post("/records/{euid}/location-rebind")
    def location_rebind(euid: str, data: LocationRebindRequest):
        return service.rebind_artifact_location(euid, **data.model_dump())

    @router.post("/records/{euid}/archive")
    def archive(euid: str):
        return service.archive_registry(euid)

    @router.patch("/records/{euid}/permissions")
    def permissions(euid: str, data: dict[str, Any] = Body(...)):
        return service.update_registry_permissions(euid, data)

    @router.get("/records/{euid}/contents")
    def contents(
        euid: str,
        relative_prefix: str = "",
        continuation_token: str | None = None,
        limit: int = Query(100, ge=1, le=1000),
        refresh: bool = False,
    ):
        return service.registry_contents(
            euid,
            relative_prefix=relative_prefix,
            continuation_token=continuation_token,
            limit=limit,
            refresh=refresh,
        )

    @router.post("/records/{euid}/members")
    def add_member(
        euid: str,
        data: dict[str, str] = Body(...),
        idempotency_key: str = Header(alias="Idempotency-Key"),
    ):
        code, result = service.add_artifact_set_member(
            artifact_set_euid=euid,
            artifact_euid=data["artifact_euid"],
            idempotency_key=idempotency_key,
        )
        return JSONResponse(result, status_code=code)

    @router.delete("/records/{euid}/members/{member_euid}")
    def remove_member(
        euid: str, member_euid: str, idempotency_key: str = Header(alias="Idempotency-Key")
    ):
        code, result = service.remove_artifact_set_member(
            artifact_set_euid=euid, artifact_euid=member_euid, idempotency_key=idempotency_key
        )
        return JSONResponse(result, status_code=code)

    @router.post("/records/{euid}/access")
    def access(euid: str, data: AccessRequest = Body(default=AccessRequest())):
        return service.registry_download(euid=euid, **data.model_dump())

    @router.get("/records/{euid}/shares")
    def record_shares(euid: str, limit: int = Query(20, ge=1, le=2000)):
        """Current authorized shares that select this registered file."""
        return {"items": service.list_shares(target_euid=euid, limit=limit)}

    @router.post("/records/{euid}/shares", status_code=201)
    def share(
        euid: str, data: ShareRequest, idempotency_key: str = Header(alias="Idempotency-Key")
    ):
        code, result = service.share_registry(
            euid, data.model_dump(exclude_unset=True), idempotency_key=idempotency_key
        )
        return JSONResponse(result, status_code=code)

    @router.post("/records/{euid}/shares/preview")
    def preview_selection(euid: str, data: ShareRequest):
        return service.preview_share_selection(euid, data.model_dump(exclude_unset=True))

    @router.post("/registry/search")
    def search(data: dict[str, Any] = Body(default={})):
        return service.search_registry(data)

    @router.post("/registry/search/counts")
    def search_counts(data: dict[str, Any] = Body(default={})):
        return service.search_registry(data, counts_only=True)

    @router.get("/registry/shares")
    def share_index(
        page: int = Query(1, ge=1),
        page_size: int = Query(25, ge=1, le=100),
        q: str = "",
        sort: Literal["created_at", "name"] = "created_at",
        include_expired: bool = True,
    ):
        return service.list_registry_shares(
            page=page, page_size=page_size, q=q, sort=sort, include_expired=include_expired
        )

    @router.get("/registry/shares/{euid}")
    def share_detail(euid: str):
        return service.registry_share_detail(euid)

    @router.get("/registry/shares/{euid}/aliases")
    def share_aliases(euid: str):
        return service.list_share_aliases(euid)

    @router.post("/registry/shares/{euid}/aliases", status_code=201)
    def claim_alias(euid: str, data: SlugClaimRequest):
        return service.claim_share_slug(euid, data.slug, policy_revision=data.policy_revision)

    @router.post("/registry/shares/{euid}/aliases/{slug}/revoke")
    def revoke_alias(euid: str, slug: str, data: GrantRevocationRequest):
        return service.revoke_share_slug(euid, slug, policy_revision=data.policy_revision)

    @router.get("/registry/sharing-report")
    def sharing_report(
        starts_at: str,
        ends_at: str | None = None,
        owner_subject: str | None = None,
        status: str | None = None,
        audience: str | None = None,
        content_mode: str | None = None,
        created_from: str | None = None,
        created_before: str | None = None,
        older_than_days: int | None = Query(None, ge=0),
        never_accessed: bool = False,
    ):
        return service.sharing_report(
            starts_at=starts_at,
            ends_at=ends_at,
            owner_subject=owner_subject,
            status=status,
            audience=audience,
            content_mode=content_mode,
            created_from=created_from,
            created_before=created_before,
            older_than_days=older_than_days,
            never_accessed=never_accessed,
        )

    @router.get("/registry/sharing-inventory")
    def sharing_inventory(
        owner_subject: str | None = None,
        status: str | None = None,
        audience: str | None = None,
        content_mode: str | None = None,
        created_from: str | None = None,
        created_before: str | None = None,
        older_than_days: int | None = Query(None, ge=0),
        never_accessed: bool = False,
        page: int = Query(1, ge=1),
        page_size: int = Query(100, ge=1, le=200),
        observed_at: str | None = None,
        expected_inventory_sha256: str | None = None,
    ):
        return service.sharing_inventory(
            owner_subject=owner_subject,
            status=status,
            audience=audience,
            content_mode=content_mode,
            created_from=created_from,
            created_before=created_before,
            older_than_days=older_than_days,
            never_accessed=never_accessed,
            page=page,
            page_size=page_size,
            observed_at=observed_at,
            expected_inventory_sha256=expected_inventory_sha256,
        )

    @router.get("/registry/shares/{euid}/contents")
    def share_contents(
        euid: str,
        target_euid: str | None = None,
        prefix: str = "",
        limit: int = Query(200, ge=1, le=1000),
        continuation_token: str | None = None,
    ):
        return service.list_share_contents(
            euid,
            target_euid=target_euid,
            prefix=prefix,
            limit=limit,
            continuation_token=continuation_token,
        )

    @router.get("/registry/shares/{euid}/activity")
    def share_activity(
        euid: str, limit: int = Query(100, ge=1, le=200), continuation_token: str | None = None
    ):
        return service.list_share_audit(euid, limit=limit, continuation_token=continuation_token)

    @router.post("/registry/shares/{euid}/grants/{grant_euid}/revoke")
    def revoke_grant(euid: str, grant_euid: str, data: GrantRevocationRequest):
        return service.revoke_share_grant(
            euid, grant_euid, policy_revision=data.policy_revision, reason=data.reason
        )

    @router.patch("/registry/shares/{euid}")
    def share_edit(euid: str, data: dict[str, Any] = Body(...)):
        return service.modify_registry_share(euid, data)

    @router.post("/registry/shares/{euid}/revive")
    def share_revive(euid: str, data: ShareRevivalRequest):
        return service.revive_share(euid, **data.model_dump())

    @router.post("/registry/shares/{euid}/revoke")
    def share_revoke(euid: str, data: GrantRevocationRequest):
        return service.revoke_share(
            euid,
            revoked_by=principal().subject,
            reason=data.reason,
            policy_revision=data.policy_revision,
        )

    @router.post("/registry/shares/{euid}/invite")
    def invite(euid: str, data: dict[str, str] = Body(...)):
        if set(data) != {"email"}:
            raise ValueError("Supply only the recipient email")
        return service.invite_registry_recipient(euid, data["email"])

    @router.get("/storage/buckets", tags=["S3 storage"])
    def buckets(
        continuation_token: str | None = None,
        locations_page: int = Query(default=1, ge=1),
        refresh: bool = False,
    ):
        return service.registry_buckets(
            continuation_token, locations_page=locations_page, refresh=refresh
        )

    @router.get("/storage/object", tags=["S3 storage"])
    def object_detail(uri: str):
        return service.registry_object(uri)

    @router.post("/storage/access", tags=["S3 storage"])
    def storage_access(data: dict[str, Any] = Body(...)):
        return service.registry_download(uri=data["uri"], ttl_seconds=data.get("ttl_seconds"))

    @router.post("/storage/uploads", tags=["S3 storage"])
    def upload(data: UploadRequest):
        return service.begin_registry_upload(**data.model_dump())

    @router.put("/storage/uploads/{euid}/parts/{number}", tags=["S3 storage"])
    async def part(euid: str, number: int, request: Request):
        from starlette.concurrency import run_in_threadpool

        # Reject an oversized part before buffering it; never accept an unbounded body.
        with service.backend.session_scope(commit=False) as session:
            _, operation = service._storage_operation(session, euid)
        maximum = operation["part_size"]
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > maximum:
                raise HTTPException(413, "Part exceeds the declared upload part size")
            body.extend(chunk)
        return await run_in_threadpool(service.upload_registry_part, euid, number, bytes(body))

    @router.post("/storage/uploads/{euid}/complete", tags=["S3 storage"])
    def complete(euid: str):
        return service.complete_registry_upload(euid)

    @router.post("/storage/uploads/{euid}/abort", tags=["S3 storage"])
    def abort(euid: str):
        return service.complete_registry_upload(euid, abort=True)

    @router.post("/storage/deletions/preview", tags=["S3 storage"])
    def deletion_preview(data: DeletePreview):
        return service.preview_registry_delete(**data.model_dump())

    @router.post("/storage/deletions/{euid}/execute", tags=["S3 storage"])
    def deletion_execute(euid: str, data: DeleteExecution):
        return service.execute_registry_delete(euid, **data.model_dump())

    @router.get("/storage/operations/{euid}", tags=["S3 storage"])
    def operation(euid: str):
        with service.backend.session_scope(commit=False) as session:
            _, data = service._storage_operation(session, euid)
            return {
                "operation_euid": euid,
                **{
                    k: v
                    for k, v in data.items()
                    if k not in {"upload_id", "properties", "principal", "token_sha256"}
                },
            }

    @router.get("/account/tokens")
    def tokens():
        return service.registry_tokens()

    @router.get("/registry/admin")
    def administration():
        if not principal().admin:
            raise HTTPException(403, "Admin access required")
        from dewey_service.settings import build_effective_config_rows, get_config_file_path

        return {
            "version": app.version,
            "git": app.state.git_metadata,
            "config": build_effective_config_rows(
                app.state.settings, config_path=get_config_file_path()
            ),
            **service.registry_defaults(),
            "tokens": service.registry_tokens(),
        }

    @router.get("/registry/admin/access/{kind}")
    def access_inventory(
        kind: Literal["users", "tokens", "shares", "usage"],
        page: int = Query(1, ge=1),
        page_size: int = Query(50, ge=1, le=100),
        euid: str | None = None,
    ):
        return service.access_administration(kind, page=page, page_size=page_size, euid=euid)

    @router.get("/registry/share-expiry-policy")
    def scoped_share_expiry_policy():
        return service.share_expiry_policy()

    @router.get("/registry/defaults")
    def defaults():
        return service.registry_defaults()

    @router.patch("/registry/defaults")
    def change_defaults(data: RegistryDefaultsUpdate):
        return service.update_registry_defaults(data.model_dump(exclude_unset=True))

    @router.post("/account/tokens", status_code=201)
    def token_create(data: PersonalTokenRequest):
        return service.issue_registry_token(**data.model_dump())

    @router.post("/account/tokens/{euid}/revoke")
    def token_revoke(euid: str):
        return service.revoke_registry_token(euid)

    app.include_router(router)

    def page(request: Request, section: str, *, euid=""):
        if section in {"Sharing", "Share"}:
            from dewey_service.share_context import require_trusted_tailnet

            require_trusted_tailnet(request)
        actor = getattr(request.state, "registry_principal", None)
        if actor is None:
            next_path = request.url.path
            if request.url.query:
                next_path += "?" + request.url.query
            return RedirectResponse("/login?" + urlencode({"next": next_path}), status_code=303)
        return templates.TemplateResponse(
            request=request,
            name="registry.html",
            context={"section": section, "euid": euid, "actor": actor, "version": app.version},
        )

    @app.get("/ui", include_in_schema=False)
    @app.get("/search", include_in_schema=False)
    def library_page(request: Request):
        return page(request, "Library")

    @app.get("/sets", include_in_schema=False)
    def sets_page(request: Request):
        return page(request, "Sets")

    @app.get("/storage", include_in_schema=False)
    @app.get("/artifacts/dag", include_in_schema=False)
    def storage_page(request: Request):
        return page(request, "S3 Browser")

    @app.get("/records/{euid}", include_in_schema=False)
    @app.get("/artifacts/euid/{euid}", include_in_schema=False)
    def record_page(request: Request, euid: str):
        return page(request, "Record", euid=euid)

    @app.get("/artifacts", include_in_schema=False)
    @app.get("/add", include_in_schema=False)
    def add_page(request: Request):
        return page(request, "Add")

    @app.get("/shares", include_in_schema=False)
    def shares_page(request: Request):
        return page(request, "Sharing")

    @app.get("/shares/{euid}", include_in_schema=False)
    def recipient_page(request: Request, euid: str):
        actor = getattr(request.state, "registry_principal", None)
        if getattr(request.state, "public_recipient", False) or (
            actor is not None and actor.recipient_only
        ):
            from urllib.parse import quote

            return RedirectResponse("/fetch/" + quote(euid, safe=""), status_code=303)
        return page(request, "Share", euid=euid)

    @app.get("/account", include_in_schema=False)
    def account_page(request: Request):
        return page(request, "Account")

    @app.get("/literature", include_in_schema=False)
    def literature_page(request: Request):
        return page(request, "Literature")

    @app.get("/admin", include_in_schema=False)
    def admin_page(request: Request):
        return page(request, "Admin")
