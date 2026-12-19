"""Tenant and file-revision grants for the Bloom pool-rule evaluator."""

from __future__ import annotations

import hashlib
import hmac
import re
from json import JSONDecodeError
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from dewey_service.registry_access import Principal, principal_context
from dewey_service.services.base import DeweyConflictError, DeweyNotFoundError

TOKEN_PREFIX = "dewey_pool_index_"
SUBJECT = "service:bloom-pool-index-pilot"
UPLOADS = "/api/v1/artifacts/upload-sessions"
EVALUATION_ID = re.compile(r"pool-rule-evaluation/([0-9a-f]{64})")


class EvaluatorGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    tenant_id: UUID
    token_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    approval_euid: str = Field(min_length=1, pattern=r"^[A-Za-z0-9-]+$")
    approval_revision: str = Field(min_length=1)

    @property
    def namespace(self):
        return f"pool-rule-evaluations/{self.tenant_id}"

    def binding(self):
        return {
            "subject": SUBJECT,
            "tenant_id": str(self.tenant_id),
            "approval_euid": self.approval_euid,
            "approval_revision": self.approval_revision,
        }


def evaluator_grants(raw):
    if not raw:
        return []
    entries = raw if isinstance(raw, list) else [raw]
    grants = [EvaluatorGrant.model_validate(entry) for entry in entries]
    if len({grant.token_sha256 for grant in grants}) != len(grants):
        raise ValueError("An evaluator credential must identify one approval revision")
    return grants


def pinned_approval(service, grant):
    # Use the same record and ACL as the normal registry, without exposing related records.
    with service.backend.session_scope() as session:
        artifact = service._registry_record(session, grant.approval_euid, action="metadata")
        value = service._artifact_response(artifact)
    revision = value["version_id"] or str(value["location_revision"])
    if (
        value["artifact_euid"] != grant.approval_euid
        or revision != grant.approval_revision
        or value["tenant_id"] not in (None, str(grant.tenant_id))
        or value["storage_kind"] != "object"
        or value["storage_backend"] != "s3"
    ):
        raise HTTPException(409, "The registered approval no longer matches the evaluator grant")
    return value


def scoped_begin(service, grant, body, idempotency_key):
    if set(body) != {
        "artifact_type",
        "original_filename",
        "content_type",
        "producer_system",
        "producer_object_euid",
        "metadata",
    }:
        raise HTTPException(422, "The pool-rule evaluation upload descriptor is required")
    metadata = body["metadata"]
    if not isinstance(metadata, dict) or set(metadata) != {"evaluation_id"}:
        raise HTTPException(422, "One immutable evaluation identity is required")
    evaluation_id = metadata["evaluation_id"]
    match = EVALUATION_ID.fullmatch(evaluation_id) if isinstance(evaluation_id, str) else None
    proposal = body["producer_object_euid"]
    if (
        not match
        or body["original_filename"] != match[1] + ".json"
        or body["artifact_type"] != "pool_index_rule_evaluation"
        or body["content_type"] != "application/json"
        or body["producer_system"] != "bloom"
        or not isinstance(proposal, str)
        or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", proposal)
        or idempotency_key != evaluation_id + ":begin"
    ):
        raise HTTPException(
            422, "The evidence filename, type, producer and evaluation key must agree"
        )
    code, result = service.create_upload_session(
        **body,
        lock_after_import=False,
        pool_rule_grant=grant,
        idempotency_key=f"pool-rule:{grant.tenant_id}:{idempotency_key}",
    )
    return JSONResponse({**result, "status_code": code}, status_code=code)


def require_signed_upload(payload, grant, key):
    """Fence both directions before the generic registered upload can commit."""
    binding = payload.get("pool_rule_grant")
    if binding is None and grant is None:
        return
    if grant is None or binding != grant.binding():
        raise HTTPException(403, "The upload requires its original tenant-bound evaluator")
    evaluation_id = payload.get("metadata", {}).get("evaluation_id")
    if (
        not isinstance(evaluation_id, str)
        or not EVALUATION_ID.fullmatch(evaluation_id)
        or key != f"pool-rule:{grant.tenant_id}:{evaluation_id}:complete"
    ):
        raise HTTPException(403, "The upload and completion identity differ")


def retain_evidence(service, session, artifact, payload, grant):
    from dewey_service.registry_access import OPERATION_TEMPLATE
    from dewey_service.tapdb_backend import utc_now_iso

    pinned_approval(service, grant)
    # Bloom's decision writer attaches both exact Dewey versions to the native proposal.
    # The dedicated Dewey role writes only within its tenant, including its own audit.
    registration = service.backend.create_instance(
        session,
        template_code=OPERATION_TEMPLATE,
        name="Pool-rule evaluation registered",
        json_addl={
            "operation": "pool_rule_evaluation_registered",
            "actor": SUBJECT,
            "status": "complete",
            "evaluation_id": payload["metadata"]["evaluation_id"],
            "created_at": utc_now_iso(),
            "tenant_id": str(grant.tenant_id),
        },
    )
    service.backend.create_lineage(
        session, parent=artifact, child=registration, relationship_type="has_storage_operation"
    )


async def handle(request, token):
    """This credential is consumed here; it never enters general API authentication."""
    raw = request.app.state.settings.pool_rule_evaluator_grant
    try:
        grants = evaluator_grants(raw)
    except (ValueError, ValidationError):
        raise HTTPException(
            503, "The pool-rule evaluator grant is not configured correctly"
        ) from None
    digest = hashlib.sha256(token.encode()).hexdigest()
    grant = next((g for g in grants if hmac.compare_digest(digest, g.token_sha256)), None)
    if grant is None:
        raise HTTPException(401, "Invalid pool-rule evaluator credential")
    if request.url.query:
        raise HTTPException(403, "The evaluator cannot override storage or record selectors")
    path, method = request.url.path, request.method
    approval = "/api/v1/records/" + grant.approval_euid
    finish = re.fullmatch(re.escape(UPLOADS) + r"/([A-Za-z0-9_.-]+)/complete", path)
    download = (
        re.fullmatch(r"/api/v1/storage/downloads/([^/]+)", path)
        if method in {"GET", "HEAD"}
        else None
    )
    if (
        not download
        and (method, path)
        not in {("GET", approval), ("POST", approval + "/access"), ("POST", UPLOADS)}
        and not (finish and method == "POST")
    ):
        raise HTTPException(
            403, "This credential is limited to its pinned approval and evaluation uploads"
        )
    body = {}
    if method == "POST":
        try:
            body = await request.json()
        except (JSONDecodeError, UnicodeDecodeError):
            raise HTTPException(422, "A JSON object is required") from None
        if not isinstance(body, dict) or (path != UPLOADS and body):
            raise HTTPException(422, "This operation accepts an empty JSON object")
    writing_evidence = path == UPLOADS or finish is not None
    actor = Principal(
        subject=SUBJECT,
        roles=("READ_WRITE",),
        service=True,
        internal=True,
        tenant_ids=(str(grant.tenant_id),),
        pool_rule_tenant=grant.tenant_id if writing_evidence else None,
    )
    service = request.app.state.service
    key = request.headers.get("Idempotency-Key")

    def execute():
        with principal_context(actor):
            if path == UPLOADS:
                return scoped_begin(service, grant, body, key)
            if finish:
                code, result = service.complete_upload_session(
                    upload_token=finish[1],
                    checksums=None,
                    metadata=None,
                    pool_rule_grant=grant,
                    idempotency_key=f"pool-rule:{grant.tenant_id}:{key}",
                )
                return JSONResponse({**result, "status_code": code}, status_code=code)
            record = pinned_approval(service, grant)
            if download:
                from dewey_service.private_download import serve_private_download

                return serve_private_download(download[1], request, service, pinned_record=record)
            if method == "GET":
                fields = (
                    "artifact_euid",
                    "euid_spec_version",
                    "tenant_id",
                    "version_id",
                    "location_revision",
                    "storage_kind",
                    "storage_backend",
                )
                return JSONResponse({field: record[field] for field in fields})
            result = service.registry_download(
                euid=grant.approval_euid,
                expected_location=(record["storage_uri"], record["version_id"]),
                expected_revision=grant.approval_revision,
            )
            return JSONResponse(result)

    try:
        return await run_in_threadpool(execute)
    except DeweyNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except DeweyConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
