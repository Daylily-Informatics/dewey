"""Broker-authorized custodianship of evidence held in Dewey's native file registry."""

from datetime import datetime, timezone
from hashlib import sha256
from uuid import UUID

from daylily_tapdb import generic_instance, generic_instance_lineage
from daylily_tapdb.euid import binding_spec_version
from daylily_tapdb.external_references import ExternalLinkSpec, TapDBObjectTarget
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, field_validator
from sqlalchemy import String, case, cast, func, select
from sqlalchemy.orm import aliased

from dewey_service.integrations.tapdb_external_references import attach_observed_reference
from dewey_service.registry_access import OPERATION_TEMPLATE, require_record
from dewey_service.tapdb_backend import normalize_instance_payload, utc_now_iso


class StaffScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    custody_tenant_id: UUID
    all_customers: StrictBool
    customer_tenant_ids: list[UUID]

    @classmethod
    def from_claims(cls, claims, actor):
        if actor.service or not actor.email_verified or "daylily:internal-user" not in actor.groups:
            raise HTTPException(403, "Verified DAYLILY staff delegation required")
        try:
            return cls.model_validate(claims.get("accession_staff_scope"))
        except ValidationError:
            raise HTTPException(403, "A current Atlas staff scope is required") from None

    def permits(self, tenant, *, customer_only=False):
        if tenant == self.custody_tenant_id:
            return not customer_only
        return self.all_customers or tenant in self.customer_tenant_ids


class ChangeCustody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_tenant_id: UUID
    destination_tenant_id: UUID
    verification_euid_spec_version: str = Field(min_length=1)
    verification_euid: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")

    def resource(self, euid):
        return (
            f"artifact:{euid}:from:{self.source_tenant_id}:to:{self.destination_tenant_id}"
            f":verification:{self.verification_euid}"
        )


class SharedCustody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    customer_tenant_ids: list[UUID] = Field(min_length=2)
    verification_euid_spec_version: str = Field(min_length=1)
    verification_euid: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")

    @field_validator("customer_tenant_ids")
    @classmethod
    def ordered_customers(cls, value):
        if len(set(value)) != len(value) or any(tenant.int == 0 for tenant in value):
            raise ValueError("Shared evidence requires distinct, nonzero customer tenants")
        return sorted(value, key=str)

    def resource(self, euid):
        customers = ",".join(str(customer) for customer in self.customer_tenant_ids)
        digest = sha256(customers.encode()).hexdigest()
        return f"artifact:{euid}:customers:{digest}:verification:{self.verification_euid}"


def associated_customers(record):
    values = normalize_instance_payload(record).get("atlas_shared_customer_tenant_ids", [])
    if not isinstance(values, list):
        raise HTTPException(409, "Invalid shared evidence custody")
    try:
        return {UUID(value) for value in values}
    except (TypeError, ValueError, AttributeError):
        raise HTTPException(409, "Invalid shared evidence customer scope") from None


def require_file_scope(record, current, scope):
    customers = associated_customers(record)
    if customers and (
        scope is None or not all(scope.permits(t, customer_only=True) for t in customers)
    ):
        raise HTTPException(403, "The entire shared evidence customer scope is required")
    if scope and not scope.permits(current):
        raise HTTPException(403, "The file custodian is outside the staff scope")


def registered_source(service, session, artifact, settings):
    """Identify the immutable Atlas registration from its native operation lineage."""
    from dewey_service.atlas_documents import PROVENANCE_OPERATION

    receipts = [
        row
        for row in service.backend.list_children(
            session, parent=artifact, relationship_type="has_storage_operation"
        )
        if row.type == "storage_operation"
        and normalize_instance_payload(row).get("operation") == PROVENANCE_OPERATION
    ]
    if len(receipts) != 1:
        raise HTTPException(409, "This file has no unique Atlas registration receipt")
    receipt = receipts[0]
    provenance = normalize_instance_payload(receipt)
    data = normalize_instance_payload(artifact)
    if (
        provenance.get("contract") != "dewey.atlas-registration/v1"
        or provenance.get("calling_service") != "atlas"
        or provenance.get("issuer") != settings.external_broker_handoff_exchange_url
        or not provenance.get("subject")
        or provenance.get("email_verified") is not True
        or not provenance.get("tenant_id")
        or provenance.get("storage_uri") != data.get("storage_uri")
        or provenance.get("version_id") != data.get("version_id")
    ):
        raise HTTPException(409, "The file does not match its Atlas registration")
    return receipt


def effective_custody(artifact, receipt):
    data = normalize_instance_payload(artifact)
    origin = normalize_instance_payload(receipt)
    # Older uploads retained Login's concrete tenant on the immutable registration.
    # A present, malformed custody field must not be treated as an older upload.
    try:
        registered = UUID(origin["tenant_id"])
        if "atlas_custody_tenant_id" in data:
            return UUID(data["atlas_custody_tenant_id"])
        if "initial_custody_tenant_id" in origin:
            return UUID(origin["initial_custody_tenant_id"])
        return registered
    except (KeyError, TypeError, ValueError, AttributeError):
        raise HTTPException(409, "Invalid Atlas registration custody") from None


def custody_for_listing(artifact, settings):
    """Project current custody or a single matching registration for older global files."""
    from dewey_service.atlas_documents import PROVENANCE_OPERATION

    receipt = aliased(generic_instance)
    edge = aliased(generic_instance_lineage)
    proof, data = receipt.json_addl, artifact.json_addl
    registered = (
        select(
            case(
                (
                    func.count(receipt.uid) == 1,
                    func.min(
                        func.coalesce(
                            proof["initial_custody_tenant_id"].astext, proof["tenant_id"].astext
                        )
                    ),
                ),
                else_=None,
            )
        )
        .select_from(edge)
        .join(receipt, receipt.uid == edge.child_instance_uid)
        .where(
            edge.parent_instance_uid == artifact.uid,
            edge.relationship_type == "has_storage_operation",
            edge.is_deleted.is_(False),
            receipt.is_deleted.is_(False),
            receipt.type == "storage_operation",
            proof["operation"].astext == PROVENANCE_OPERATION,
            proof["contract"].astext == "dewey.atlas-registration/v1",
            proof["issuer"].astext == settings.external_broker_handoff_exchange_url,
            proof["calling_service"].astext == "atlas",
            proof["email_verified"].astext == "true",
            proof["subject"].astext.is_not(None),
            proof["storage_uri"].astext == data["storage_uri"].astext,
            proof["version_id"].astext.is_not_distinct_from(data["version_id"].astext),
        )
        .correlate(artifact)
        .scalar_subquery()
    )
    return func.coalesce(
        data["atlas_custody_tenant_id"].astext,
        case((data["producer_system"].astext == "atlas", registered)),
        cast(artifact.tenant_id, String),
    )


def authorize_operation(key, claims):
    if claims.get("operation_id") != key:
        raise HTTPException(403, "Delegation must match this operation's idempotency key")


def transfer(service, settings, actor, claims, euid, request, key):
    scope = StaffScope.from_claims(claims, actor)
    authorize_operation(key, claims)
    if not actor.writable:
        raise HTTPException(403, "Evidence custody requires Dewey write permission")
    shared = isinstance(request, SharedCustody)
    if shared:
        if not all(scope.permits(t, customer_only=True) for t in request.customer_tenant_ids):
            raise HTTPException(403, "Shared custody exceeds the delegated customer scope")
        operation = "dewey.atlas-document.shared-custody"
        destination = scope.custody_tenant_id
    else:
        if not scope.permits(request.source_tenant_id) or not scope.permits(
            request.destination_tenant_id, customer_only=True
        ):
            raise HTTPException(403, "Custody assignment exceeds the delegated scope")
        if request.source_tenant_id == request.destination_tenant_id:
            raise HTTPException(422, "A custody assignment requires distinct tenants")
        operation = "dewey.atlas-document.custody"
        destination = request.destination_tenant_id

    fingerprint = service._fingerprint(
        {
            "resource": request.resource(euid),
            "verification_euid": request.verification_euid,
            "verification_euid_spec_version": request.verification_euid_spec_version,
        }
    )
    with service.backend.session_scope(commit=True) as session:
        service.backend.lock_external_key(session, operation=operation, key=key)
        record = service._registry_record(session, euid, action="edit", lock=True)
        require_record(service.backend, session, record, "download")
        data = normalize_instance_payload(record)
        if data.get("producer_system") == "atlas":
            registration = registered_source(service, session, record, settings)
            before = effective_custody(record, registration)
        else:
            custodian = data.get("atlas_custody_tenant_id") or record.tenant_id
            if custodian is None:
                raise HTTPException(409, "This file has no recorded custodian")
            before = UUID(str(custodian))
        require_file_scope(record, before, scope)
        replay = service._idempotency_replay(
            session, operation=operation, idempotency_key=key, fingerprint=fingerprint
        )
        if replay:
            return replay.response
        prior_customers = associated_customers(record)
        fields = {"atlas_custody_tenant_id": str(destination)}
        receipt_fields = {
            "source_tenant_id": str(before),
            "destination_tenant_id": str(destination),
        }
        if shared:
            requested = set(request.customer_tenant_ids)
            if not prior_customers.issubset(requested):
                raise HTTPException(409, "An assignment cannot remove prior evidence customers")
            if before != scope.custody_tenant_id and before not in requested:
                raise HTTPException(
                    409, "Include the evidence's current customer in the assignment"
                )
            customers = [str(t) for t in request.customer_tenant_ids]
            fields["atlas_shared_customer_tenant_ids"] = customers
            receipt_fields.update(customer_tenant_ids=customers, custody_tenant_id=str(destination))
        elif prior_customers:
            raise HTTPException(409, "A shared original must remain in DAYLILY custody")
        elif before != request.source_tenant_id:
            raise HTTPException(409, "The recorded file custodian changed")

        receipt = service.backend.create_instance(
            session,
            template_code=OPERATION_TEMPLATE,
            name="Atlas evidence custody assignment",
            json_addl={
                "operation": operation,
                "operation_id": key,
                "status": "complete",
                "actor": actor.subject,
                "created_at": utc_now_iso(),
                **receipt_fields,
            },
        )
        service.backend.create_lineage(
            session, parent=record, child=receipt, relationship_type="has_storage_operation"
        )
        spec = ExternalLinkSpec(
            target=TapDBObjectTarget(
                "atlas",
                request.verification_euid,
                scope.custody_tenant_id,
                "verification",
                target_euid_spec_version=request.verification_euid_spec_version,
            ),
            relationship_type="authorized_by_verification",
            assertion_authority=operation,
            asserted_at=datetime.now(timezone.utc),
            assertion_provenance=key,
        )
        attach_observed_reference(session, receipt, spec)
        service.backend.update_instance_json(session, record, fields)
        result = {
            "artifact_euid": record.euid,
            "receipt_euid": receipt.euid,
            "euid_spec_version": binding_spec_version(record.euid_spec_version),
            "receipt_euid_spec_version": binding_spec_version(receipt.euid_spec_version),
            "tenant_id": str(record.tenant_id) if record.tenant_id else None,
            "receipt_target_tenant_id": str(receipt.tenant_id) if receipt.tenant_id else None,
            **receipt_fields,
            "status": "complete",
        }
        service._store_idempotency(
            session,
            operation=operation,
            idempotency_key=key,
            fingerprint=fingerprint,
            status_code=200,
            response=result,
        )
        return result


async def require_removal_instruction(request, actor, claims, euid, key):
    """Authenticate the explicit change independently of the resolved file identity."""
    import httpx

    scope = StaffScope.from_claims(claims, actor)
    authorize_operation(key, claims)
    tokens = request.headers.getlist("X-Atlas-Scan-Instruction")
    if len(tokens) != 1 or not tokens[0].strip() or request.headers.get("cookie"):
        raise HTTPException(401, "Supply one explicit Atlas scan instruction")
    origin = request.app.state.settings.atlas_preview_origin
    if not origin or not origin.startswith("https://"):
        raise HTTPException(503, "Atlas issuer is not configured")
    expected = {
        "artifact_euid": euid,
        "operation_id": key,
        "actor": actor.subject,
        "custody_tenant_id": str(scope.custody_tenant_id),
    }
    try:
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=10) as client:
            response = await client.post(
                origin.rstrip("/")
                + "/api/accessioning-v3/integrations/dewey/scan-dispositions/resolve",
                headers={"X-Atlas-Scan-Instruction": tokens[0]},
                json=expected,
            )
        if response.status_code in (401, 403):
            raise HTTPException(403, "Atlas did not authorize this scan instruction")
        response.raise_for_status()
        if response.json() != {"operation": "retain_ignored_scan", **expected}:
            raise HTTPException(403, "Atlas authorized a different scan instruction")
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "Cannot resolve the Atlas scan instruction") from None


def ignore_scan(service, settings, actor, claims, euid, key):
    """Retire a scan from new selections without revoking access to existing evidence."""
    scope = StaffScope.from_claims(claims, actor)
    authorize_operation(key, claims)
    if not actor.writable:
        raise HTTPException(403, "Marking a scan ignored requires Dewey write permission")
    operation = "dewey.atlas-document.ignore"
    fingerprint = service._fingerprint({"artifact_euid": euid, "actor": actor.subject})
    with service.backend.session_scope(commit=True) as session:
        service.backend.lock_external_key(session, operation=operation, key=key)
        record = service._registry_record(session, euid, action="edit", lock=True)
        previous = record.bstatus
        if previous in {"deleted", "archived"} or record.is_deleted:
            raise HTTPException(404, "The scan is no longer available")
        require_record(service.backend, session, record, "download")
        data = normalize_instance_payload(record)
        media = data.get("content_type")
        if (
            data.get("storage_kind") != "object"
            or data.get("storage_backend") != "s3"
            or not isinstance(media, str)
            or not media.lower().startswith("image/")
        ):
            raise HTTPException(422, "Select a registered scan image")
        if data.get("producer_system") == "atlas":
            registration = registered_source(service, session, record, settings)
            custodian = effective_custody(record, registration)
        else:
            tenant = data.get("atlas_custody_tenant_id", record.tenant_id)
            if tenant is None:
                raise HTTPException(409, "This file has no recorded custodian")
            try:
                custodian = UUID(str(tenant))
            except ValueError:
                raise HTTPException(409, "Invalid file custody") from None
        require_file_scope(record, custodian, scope)
        replay = service._idempotency_replay(
            session, operation=operation, idempotency_key=key, fingerprint=fingerprint
        )
        if replay:
            return replay.response
        if previous != "ignored":
            service.backend.update_persisted_fields(session, record, {"bstatus": "ignored"})
        receipt = service.backend.create_instance(
            session,
            template_code=OPERATION_TEMPLATE,
            name="Atlas retained scan disposition",
            json_addl={
                "operation": operation,
                "operation_id": key,
                "actor": actor.subject,
                "status": "complete",
                "created_at": utc_now_iso(),
                "previous_status": previous,
                "file_status": "ignored",
            },
        )
        service.backend.create_lineage(
            session, parent=record, child=receipt, relationship_type="has_storage_operation"
        )
        result = {
            "artifact_euid": record.euid,
            "receipt_euid": receipt.euid,
            "euid_spec_version": binding_spec_version(record.euid_spec_version),
            "receipt_euid_spec_version": binding_spec_version(receipt.euid_spec_version),
            "tenant_id": str(record.tenant_id) if record.tenant_id else None,
            "receipt_target_tenant_id": str(receipt.tenant_id) if receipt.tenant_id else None,
            "status": "ignored",
            "retained": True,
        }
        service._store_idempotency(
            session,
            operation=operation,
            idempotency_key=key,
            fingerprint=fingerprint,
            status_code=200,
            response=result,
        )
        return result
