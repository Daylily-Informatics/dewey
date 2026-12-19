"""Consume one Atlas Plan's document authority at Dewey's native artifact operations."""

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

import httpx
from daylily_tapdb import generic_instance_lineage
from daylily_tapdb.external_references import (
    ExternalLinkSpec,
    ExternalReferenceService,
    TapDBObjectTarget,
)
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from dewey_service.integrations.tapdb_external_references import (
    attach_observed_reference,
    owner_version,
)
from dewey_service.registry_access import Principal, principal_context

TOKEN_PREFIX = "atlas_plan_evidence_"
RESOLVER = "/api/accessioning-v3/integrations/dewey/plan-evidence-authorizations/resolve"
UPLOADS = "/api/v1/artifacts/upload-sessions"
DOCUMENTS = {
    "selected-analysis-inputs.json": ("package", "analysis-input-manifests"),
    "platform-coverage-decision.json": ("release", "qc-decisions"),
}
READ_PATH = re.compile(r"/api/v1/(artifacts|records)/([A-Za-z0-9-]+)(/access)?")
DOWNLOAD = re.compile(r"/api/v1/storage/downloads/([A-Za-z0-9-]+)")
FINISH = re.compile(re.escape(UPLOADS) + r"/([A-Za-z0-9_.-]+)/complete")


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_min_length=1)


class TestGrant(Contract):
    tenant_id: UUID
    sku_euid: str


class ReadSource(Contract):
    kind: Literal["pinned", "plan_document"]
    revision: str | None = None
    download: bool = False


class Authority(Contract):
    euid_spec_versions: dict[str, str]
    issuer: Literal["atlas"]
    audience: Literal["dewey-plan-evidence"]
    tenant_id: UUID
    test_euid: str
    sku_euid: str
    selection_euid: str
    claim_euid: str
    instance_id: str
    attempt_id: str
    input_revision: str
    job_euid: str
    execution_euid: str
    result_receipt_euid: str
    result_set_euid: str
    stage: Literal["package", "release", "atlas-outcome"]
    operation: Literal["publish", "read"]
    target: str
    request_key: str | None = Field(default=None, pattern=r"^pilot-[a-f0-9]{64}$")
    supplemental_coverage: bool = False
    read_source: ReadSource | None = None

    def binding(self):
        return self.model_dump(
            mode="json",
            exclude={
                "euid_spec_versions",
                "issuer",
                "audience",
                "stage",
                "operation",
                "target",
                "read_source",
                "request_key",
                "supplemental_coverage",
            },
        )

    def subject(self):
        canonical = json.dumps(self.binding(), sort_keys=True, separators=(",", ":"))
        return "service:atlas-plan-evidence:" + hashlib.sha256(canonical.encode()).hexdigest()

    def document_key(self):
        return self.subject() + ":" + self.target + ":" + self.request_key

    def document_binding(self):
        return {**self.binding(), "document": self.target, "request_key": self.request_key}


async def authority_for(request, token):
    if (
        getattr(request.state, "public_recipient", False)
        or request.headers.get("cookie")
        or len(request.headers.getlist("authorization")) != 1
        or request.url.query
    ):
        raise HTTPException(403, "Use the private Atlas Plan evidence operation")
    settings = request.app.state.settings
    if not settings.atlas_plan_evidence_tests or not settings.atlas_preview_origin:
        raise HTTPException(403, "Atlas engineering evidence has no enrolled Tests")
    try:
        async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
            result = await client.post(
                settings.atlas_preview_origin + RESOLVER, headers={"X-Atlas-Plan-Evidence": token}
            )
    except httpx.HTTPError:
        raise HTTPException(503, "The Atlas evidence issuer is unavailable") from None
    if result.status_code in (401, 403):
        raise HTTPException(result.status_code, "The Atlas Plan evidence authority was refused")
    if result.status_code != 200:
        raise HTTPException(503, "Atlas could not resolve the evidence authority")
    try:
        authority = Authority.model_validate(result.json())
        raw = settings.atlas_plan_evidence_tests.get(authority.test_euid)
        grant = TestGrant.model_validate(raw) if raw is not None else None
    except (ValueError, ValidationError):
        raise HTTPException(
            503, "The Atlas evidence authority or configured grant is invalid"
        ) from None
    if (
        grant is None
        or grant.tenant_id != authority.tenant_id
        or grant.sku_euid != authority.sku_euid
    ):
        raise HTTPException(403, "The Test and its issued SKU must be enrolled in this tenant")
    return authority


def links(authority):
    return (
        ("evidence_for_test", "atlas", "test", authority.test_euid),
        ("evidence_for_claim", "atlas", "plan-claim", authority.claim_euid),
        ("evidence_for_selection", "atlas", "analysis-input-selection", authority.selection_euid),
        ("evidence_for_execution", "ursa", "analysis_execution", authority.execution_euid),
    )


def retain_evidence(session, artifact, authority):
    now = datetime.now(timezone.utc)
    for relation, service, kind, euid in links(authority):
        attach_observed_reference(
            session,
            artifact,
            ExternalLinkSpec(
                target=TapDBObjectTarget(
                    service,
                    euid,
                    authority.tenant_id,
                    kind,
                    target_euid_spec_version=owner_version(authority.euid_spec_versions, euid),
                ),
                relationship_type=relation,
                assertion_authority="dewey.atlas-plan-evidence",
                asserted_at=now,
                assertion_provenance=authority.document_key(),
            ),
        )


def require_upload(payload, authority, key):
    binding = payload.get("atlas_plan_evidence")
    if binding is None and authority is None:
        return
    if (
        authority is None
        or binding != authority.document_binding()
        or key != authority.document_key() + ":complete"
    ):
        raise HTTPException(403, "This upload requires its original Plan, attempt and document")


def owns_document(session, artifact, authority):
    resolver = ExternalReferenceService(session)
    for relation, service, kind, euid in links(authority):
        target = resolver.resolve(
            TapDBObjectTarget(
                service,
                euid,
                authority.tenant_id,
                kind,
                target_euid_spec_version=owner_version(authority.euid_spec_versions, euid),
            )
        )
        if (
            target is None
            or target.is_deleted
            or session.query(generic_instance_lineage.uid)
            .filter_by(
                parent_instance_uid=artifact.uid,
                child_instance_uid=target.uid,
                relationship_type=relation,
                is_deleted=False,
            )
            .first()
            is None
        ):
            return False
    return True


def authorized_record(service, authority):
    source = authority.read_source
    if source is None or authority.stage == "package":
        raise HTTPException(403, "The Plan stage has no such evidence read")
    with service.backend.session_scope(commit=False) as session:
        artifact = service._registry_record(session, authority.target, action="metadata")
        record = service._artifact_response(artifact)
        if record["artifact_euid"] != authority.target or record["tenant_id"] not in (
            None,
            str(authority.tenant_id),
        ):
            raise HTTPException(403, "The artifact is outside the Test tenant")
        revision = record.get("version_id") or str(record["location_revision"])
        if source.kind == "pinned" and source.revision and revision == source.revision:
            return record, source.download
        if source.kind == "plan_document":
            if (
                record.get("producer_system") == "atlas"
                and record.get("producer_object_euid") == authority.test_euid
                and record.get("original_filename") in DOCUMENTS
                and owns_document(session, artifact, authority)
            ):
                return record, True
        raise HTTPException(403, "The file revision is outside the Test's issued evidence")


def perform(request, authority, body):
    from dewey_service.private_download import serve_private_download

    path, method = request.url.path, request.method
    writing = authority.operation == "publish"
    role = "READ_WRITE" if writing else "READ_ONLY"
    actor = Principal(
        subject=authority.subject(),
        service=True,
        internal=True,
        roles=(role,),
        tenant_ids=(str(authority.tenant_id),),
        plan_evidence_writer=writing,
    )
    service = request.app.state.service
    with principal_context(actor):
        if writing:
            spec = DOCUMENTS.get(authority.target)
            if (
                spec is None
                or spec[0] != authority.stage
                or method != "POST"
                or not authority.request_key
            ):
                raise HTTPException(403, "The Plan stage cannot publish this document")
            suffix = ":begin" if path == UPLOADS else ":complete"
            if request.headers.getlist("Idempotency-Key") != [authority.request_key + suffix]:
                raise HTTPException(403, "The upload must retain the authorized request key")
            if path == UPLOADS:
                descriptor = {
                    "artifact_type": spec[1],
                    "original_filename": authority.target,
                    "content_type": "application/json",
                    "producer_system": "atlas",
                    "producer_object_euid": authority.test_euid,
                }
                if body != descriptor:
                    raise HTTPException(
                        403, "The upload descriptor differs from the authorized Test document"
                    )
                code, result = service.create_upload_session(
                    **descriptor,
                    metadata={},
                    lock_after_import=False,
                    plan_evidence=authority,
                    idempotency_key=authority.document_key() + ":begin",
                )
            else:
                finish = FINISH.fullmatch(path)
                if not finish or body != {}:
                    raise HTTPException(
                        403, "Only begin and complete of this document are authorized"
                    )
                code, result = service.complete_upload_session(
                    upload_token=finish[1],
                    checksums=None,
                    metadata=None,
                    plan_evidence=authority,
                    idempotency_key=authority.document_key() + ":complete",
                )
            return JSONResponse({**result, "status_code": code}, status_code=code)
        route, download = READ_PATH.fullmatch(path), DOWNLOAD.fullmatch(path)
        if not ((route and route[2] == authority.target) or (download and method == "GET")):
            raise HTTPException(403, "This credential permits one registered artifact")
        record, readable = authorized_record(service, authority)
        if route and route[1] == "artifacts" and not route[3] and method == "GET":
            return JSONResponse(jsonable_encoder(record))
        if not readable or record["storage_kind"] != "object" or record["storage_backend"] != "s3":
            raise HTTPException(403, "This evidence grant permits metadata only")
        if download:
            return serve_private_download(download[1], request, service, pinned_record=record)
        if (
            not route
            or route[1] != "records"
            or route[3] != "/access"
            or method != "POST"
            or body != {"ttl_seconds": 300}
        ):
            raise HTTPException(403, "Use the scoped registered-file access operation")
        revision = record.get("version_id") or str(record["location_revision"])
        return JSONResponse(
            service.registry_download(
                euid=authority.target,
                ttl_seconds=300,
                expected_location=(record["storage_uri"], record["version_id"]),
                expected_revision=revision,
            )
        )


async def handle(request, token):
    from dewey_service.services.base import DeweyConflictError, DeweyNotFoundError

    authority = await authority_for(request, token)
    try:
        body = await request.json() if request.method == "POST" else None
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(422, "A JSON descriptor is required") from None
    try:
        return await run_in_threadpool(perform, request, authority, body)
    except DeweyNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except DeweyConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
