"""Issue a named recipient a registered result on the authority of its Atlas Test release."""

import json
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID

import httpx
from daylily_tapdb import generic_instance, generic_instance_lineage
from daylily_tapdb.external_references import ExternalLinkSpec, TapDBObjectTarget
from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from starlette.concurrency import run_in_threadpool

from dewey_service.analysis_result_registration import analysis_result_registration
from dewey_service.file_versions import exact_version_id
from dewey_service.integrations.tapdb_external_references import (
    attach_observed_reference,
    owner_version,
)
from dewey_service.registry_access import Principal, principal_context, record_clause
from dewey_service.services.base import DeweyConflictError, DeweyNotFoundError
from dewey_service.share_context import require_trusted_tailnet

BASE = "/api/v1/atlas/commercial-deliveries"
RESOLVER = "/api/accessioning-v3/integrations/dewey/commercial-delivery-authorizations/resolve"
AUTHORIZATION_HEADER = "X-Atlas-Delivery-Authorization"
SUBJECT_PREFIX = "service:atlas-commercial-delivery:"
Text = Annotated[str, Field(strict=True, min_length=1)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_CURRENT = ContextVar("dewey_atlas_commercial_grant", default=None)


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CustomerGrant(Contract):
    order_euid: Text
    customer_euid: Text
    recipient_euid: Text
    recipient_email: Text
    command_id: Text


class IssuerGrant(Contract):
    tenant_id: UUID
    tests: dict[str, CustomerGrant]


class ResultMember(Contract):
    artifact_euid: Text
    revision: Text
    version_id: Text | None
    relative_path: Text

    @field_validator("relative_path")
    @classmethod
    def exact_relative_path(cls, value):
        if (
            "\\" in value
            or "\x00" in value
            or any(part in {"", ".", ".."} for part in value.split("/"))
        ):
            raise ValueError("A sold file must have an exact relative path")
        return value


class Delivery(CustomerGrant):
    euid_spec_versions: dict[Text, Text]
    schema_version: Literal["atlas.commercial-result-delivery/2"]
    audience: Literal["recipients"]
    content_mode: Literal["download"]
    delivery_modes: list[Literal["gateway"]] = Field(min_length=1, max_length=1)
    read_mode: Literal["locked", "warn", "follow"]
    # Keep the original timestamp spelling in the signed request. The common
    # policy normalizes and authorizes its lifetime once, on first issue.
    expires_at: Text | None
    max_accesses: Annotated[int, Field(gt=0, strict=True)] | None
    tenant_id: UUID
    test_euid: Text
    terms_euid: Text
    release_euid: Text
    release_basis: Literal["coverage_met", "engineering_supervisor_exception"]
    execution_euid: Text
    artifact_set_euid: Text
    registration_receipt_euid: Text
    root_euid: Text
    root_revision: Text
    manifest_sha256: Digest
    files: list[ResultMember] = Field(min_length=1)

    @model_validator(mode="after")
    def require_locked_versions(self):
        if self.read_mode == "locked":
            for member in self.files:
                if not exact_version_id(member.version_id):
                    raise ValueError(
                        f"Locked file {member.artifact_euid} needs an exact S3 version"
                    )
        return self

    @field_validator("files")
    @classmethod
    def independent_files(cls, value):
        if len({f.artifact_euid for f in value}) != len(value) or len(
            {f.relative_path for f in value}
        ) != len(value):
            raise ValueError("A contracted package must identify distinct files and paths")
        return value


class Authority(Contract):
    issuer: Literal["atlas"]
    audience: Literal["dewey-commercial-delivery"]
    operation: Literal["issue", "audit"]
    request_sha256: Digest
    tenant_id: UUID
    test_euid: Text
    customer_euid: Text
    release_euid: Text
    recipient_euid: Text
    recipient_email: Text

    def subject(self):
        scope = [
            str(self.tenant_id),
            self.test_euid,
            self.customer_euid,
            self.release_euid,
            self.recipient_euid,
            self.recipient_email,
        ]
        return (
            SUBJECT_PREFIX + sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()
        )


def is_delivery_route(method, path):
    if method == "POST" and path == BASE:
        return True
    parts = path.removeprefix(BASE + "/").split("/")
    return (
        method == "GET"
        and path.startswith(BASE + "/")
        and len(parts) == 2
        and bool(parts[0])
        and parts[1] == "audit"
    )


def current_grant():
    return _CURRENT.get()


@contextmanager
def delivery_context(authority, files=()):
    principal = Principal(
        subject=authority.subject(),
        service=True,
        internal=True,
        roles=("READ_WRITE",),
        tenant_ids=(str(authority.tenant_id),),
    )
    token = _CURRENT.set((authority, frozenset(files)))
    try:
        with principal_context(principal):
            yield
    finally:
        _CURRENT.reset(token)


def request_digest(operation, payload, key):
    data = {"operation": operation, "request": payload, "request_key": key}
    canonical = json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return sha256(canonical.encode("utf-8")).hexdigest()


async def authorize(request, *, operation, payload, key):
    if not getattr(request.state, "trusted_atlas_workload", False):
        require_trusted_tailnet(request)
    settings = request.app.state.settings
    raw = settings.atlas_commercial_delivery_grant
    if not raw or not settings.atlas_preview_origin:
        raise HTTPException(503, "The Atlas commercial delivery issuer is not configured")
    try:
        grant = IssuerGrant.model_validate(raw)
    except ValidationError:
        raise HTTPException(503, "The Atlas commercial delivery grant is invalid") from None
    tickets = request.headers.getlist(AUTHORIZATION_HEADER)
    if (
        len(tickets) != 1
        or not tickets[0]
        or request.headers.get("authorization")
        or request.headers.get("cookie")
    ):
        raise HTTPException(401, "Supply one dedicated Atlas delivery authorization")
    digest = request_digest(operation, payload, key)
    try:
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=10) as client:
            response = await client.post(
                settings.atlas_preview_origin + RESOLVER,
                headers={AUTHORIZATION_HEADER: tickets[0]},
                json={"operation": operation, "request_sha256": digest},
            )
    except httpx.HTTPError:
        raise HTTPException(503, "The Atlas release issuer is unavailable") from None
    if response.status_code in (401, 403):
        raise HTTPException(403, "Atlas did not authorize this exact delivery operation")
    if response.status_code != 200:
        raise HTTPException(503, "The Atlas release issuer could not resolve the authorization")
    try:
        authority = Authority.model_validate(response.json())
    except (ValidationError, ValueError):
        raise HTTPException(503, "Atlas returned an invalid release authorization") from None
    granted = grant.tests.get(authority.test_euid)
    if (
        authority.operation != operation
        or authority.request_sha256 != digest
        or authority.tenant_id != grant.tenant_id
        or granted is None
        or any(
            getattr(authority, field) != getattr(granted, field)
            for field in ("customer_euid", "recipient_euid", "recipient_email")
        )
    ):
        raise HTTPException(403, "The release falls outside the configured customer and Test grant")
    if operation == "issue" and (
        payload["tenant_id"] != str(authority.tenant_id)
        or payload["test_euid"] != authority.test_euid
        or payload["release_euid"] != authority.release_euid
        or any(payload[key] != value for key, value in granted.model_dump().items())
    ):
        raise HTTPException(
            403, "The signed release and its original order, customer or recipient differ"
        )
    return authority


def revision(member):
    version = member.get("version_id")
    if isinstance(version, str) and version:
        return version
    location = member.get("location_revision")
    if type(location) is not int or location < 1:
        raise DeweyConflictError("The selected result file has no registered location revision")
    return str(location)


def bind_registration(service, session, issued):
    selected = {f.artifact_euid: f for f in issued.files}
    result_set = service._registry_record(session, issued.artifact_set_euid, action="metadata")
    source = analysis_result_registration(
        service,
        issued.artifact_set_euid,
        producer=None,
        session=session,
        result_set=result_set,
        receipt_euid=issued.registration_receipt_euid,
        selected_files=selected,
    )
    expected = {
        "receipt_euid": issued.registration_receipt_euid,
        "root_euid": issued.root_euid,
        "root_revision": issued.root_revision,
        "execution_euid": issued.execution_euid,
        "command_id": issued.command_id,
        "manifest_sha256": issued.manifest_sha256,
    }
    tenant = str(issued.tenant_id)
    for field, expected_value in expected.items():
        if source[field] != expected_value:
            raise DeweyConflictError(f"The signed Test differs from the registered {field}")
    if source["execution_relationship"]["target_tenant_id"] != tenant:
        raise DeweyConflictError("The Ursa execution owner differs from the Test tenant")
    for field in ("tenant_id", "root_tenant_id", "receipt_tenant_id"):
        if source[field] not in (None, tenant):
            raise DeweyConflictError(f"The registered {field} differs from the Test tenant")
    current = (
        service._registry_query(session, scopes=("artifact",))
        .join(
            generic_instance_lineage,
            generic_instance_lineage.child_instance_uid == generic_instance.uid,
        )
        .filter(
            generic_instance_lineage.parent_instance_uid == result_set.uid,
            generic_instance_lineage.relationship_type == "artifact_set_member",
            generic_instance_lineage.is_deleted.is_(False),
            generic_instance.euid.in_(selected),
            record_clause(session, generic_instance, "share"),
        )
        .order_by(generic_instance.uid)
        .with_for_update(of=generic_instance)
        .all()
    )
    original = {m["artifact_euid"]: m for m in source["original_files"]}
    if len(current) != len(selected) or set(original) != set(selected):
        raise DeweyConflictError(
            "A sold file is absent from the original or current registered result set"
        )
    root = source["result_root_uri"].rstrip("/") + "/"
    by_euid = {record.euid: record for record in current}
    for record in current:
        file = selected[record.euid]
        service._artifact_member_from_instance(record, expected_kind="artifact_object")
        for binding, member in (
            ("original", original[record.euid]),
            ("current", service._artifact_response(record)),
        ):
            if "tenant_id" not in member or member["tenant_id"] not in (None, tenant):
                raise DeweyConflictError(f"{record.euid} has an invalid {binding} tenant binding")
            if (
                member.get("storage_kind") != "object"
                or member.get("storage_uri") != root + file.relative_path
                or "version_id" not in member
                or member["version_id"] != file.version_id
                or revision(member) != file.revision
            ):
                raise DeweyConflictError(
                    f"{record.euid} differs from its {binding} registered path, version or revision"
                )
    return result_set, [by_euid[euid] for euid in selected]


def attach_release(service, session, share, result_set, issued):
    service.backend.create_lineage(
        session, parent=result_set, child=share, relationship_type="released_as_commercial_share"
    )
    for relation, kind, euid in (
        ("authorized_by_atlas_release", "fulfillment-receipt", issued.release_euid),
        ("fulfills_atlas_test", "test", issued.test_euid),
        ("fulfills_atlas_order", "order", issued.order_euid),
        ("for_atlas_customer", "customer", issued.customer_euid),
        ("applies_atlas_terms", "terms", issued.terms_euid),
        ("released_to_atlas_recipient", "recipient", issued.recipient_euid),
    ):
        attach_observed_reference(
            session,
            share,
            ExternalLinkSpec(
                target=TapDBObjectTarget(
                    "atlas",
                    euid,
                    issued.tenant_id,
                    kind,
                    target_euid_spec_version=owner_version(issued.euid_spec_versions, euid),
                ),
                relationship_type=relation,
                assertion_authority="dewey.atlas-commercial-delivery",
                asserted_at=datetime.now(timezone.utc),
                assertion_provenance=issued.manifest_sha256,
            ),
        )


def issue(service, authority, body, key):
    ids = [file.artifact_euid for file in body.files]
    with delivery_context(authority, ids):
        _, result = service.create_share(
            target_kind="mixed_set",
            targets=[{"target_kind": "artifact_object", "target_euid": euid} for euid in ids],
            audience=body.audience,
            grants=[
                {
                    "recipient_type": "email",
                    "recipient": body.recipient_email,
                    "target_euids": ids,
                    "max_accesses": body.max_accesses,
                }
            ],
            content_mode=body.content_mode,
            delivery_modes=body.delivery_modes,
            expires_at=body.expires_at,
            purpose=(
                "Engineering release by supervisor exception"
                if body.release_basis == "engineering_supervisor_exception"
                else "Contracted Test result delivery"
            ),
            name="Order.Test " + body.test_euid,
            idempotency_key=key,
            commercial_release=body,
            read_mode=body.read_mode,
        )
        return result


def read_audit(service, authority, share, limit, cursor):
    with delivery_context(authority):
        audit = service.list_share_audit(share, limit=limit, continuation_token=cursor)
    fields = (
        "euid",
        "euid_spec_version",
        "tenant_id",
        "created_at",
        "actor_email",
        "actor_email_verified",
        "actor_service",
        "policy_revision",
        "event_type",
        "decision",
    )
    detail_fields = (
        "method",
        "status_code",
        "read_mode",
        "change_status",
        "response_completion_observed",
        "download_completion_observed",
        "server_bytes_sent",
        "archive_members_completed",
    )
    items = []
    for event in audit["items"]:
        kind = event.get("event_type")
        denied = kind == "authorization" and event.get("decision") == "deny"
        signin = kind == "recipient_signin_failed" and event.get("decision") == "deny"
        if (
            not denied
            and not signin
            and kind
            not in {
                "archive_completed",
                "archive_interrupted",
                "gateway_response_completed",
                "gateway_disconnect_or_failure",
                "gateway_setup_failed",
                "gateway_condition_result",
            }
        ):
            continue
        recipient = (
            event.get("actor_email_verified") is True
            and event.get("actor_service") is False
            and (event.get("actor_email") or "").casefold() == authority.recipient_email.casefold()
        )
        if not recipient and not (denied or signin):
            continue
        # list_share_audit projects each event's explicit native scope. Never
        # infer global membership or attach a different tenant's event to a Test.
        if "tenant_id" not in event or event["tenant_id"] not in (None, str(authority.tenant_id)):
            raise DeweyConflictError("This share event lacks the authorized Test or global scope")
        row = {key: event.get(key) for key in fields}
        if not recipient or signin:
            # A failure belongs to the share. It establishes no buyer identity.
            row.update(actor_email=None, actor_email_verified=False)
            row["details"] = {}
            items.append(row)
            continue
        details = event.get("details") or {}
        row["details"] = {key: details[key] for key in detail_fields if key in details}
        items.append(row)
    return {**audit, "items": items}


def attach_atlas_commercial_delivery(app):
    router = APIRouter()

    @router.post(BASE)
    async def issue_delivery(
        request: Request,
        body: Delivery,
        key: str = Header(alias="Idempotency-Key", min_length=1, max_length=512),
    ):
        authority = await authorize(
            request, operation="issue", payload=body.model_dump(mode="json"), key=key
        )
        try:
            return await run_in_threadpool(issue, app.state.service, authority, body, key)
        except DeweyNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (DeweyConflictError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get(BASE + "/{share_euid}/audit")
    async def audit(
        request: Request,
        share_euid: str,
        limit: int = Query(100, ge=1, le=100),
        continuation_token: str | None = None,
    ):
        payload = {
            "share_euid": share_euid,
            "limit": limit,
            "continuation_token": continuation_token,
        }
        authority = await authorize(request, operation="audit", payload=payload, key="")
        try:
            return await run_in_threadpool(
                read_audit, app.state.service, authority, share_euid, limit, continuation_token
            )
        except DeweyNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (DeweyConflictError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from exc

    app.include_router(router)
