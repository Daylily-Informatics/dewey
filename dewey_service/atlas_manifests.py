"""Dewey custody for original Atlas bulk receipts, including the pending upload."""

from hashlib import sha256
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, or_

ROLE = "bulk_manifest"
NAMESPACE = "atlas-staff-manifests"


def binding(metadata, scope, operation_id, key, actor):
    if metadata.get("atlas_document_role") != ROLE:
        return {}
    base, _, stage = key.rpartition(":")
    if (
        scope is None
        or key != operation_id
        or stage not in {"create", "complete"}
        or not base.startswith("atlas-bulk-manifest:")
        or metadata.get("registration_source") != "atlas_bulk_receiving"
    ):
        raise HTTPException(403, "A verified Atlas bulk receipt delegation is required")
    raw = metadata.get("atlas_manifest_customer_tenant_ids")
    if not isinstance(raw, list) or not raw:
        raise HTTPException(422, "A bulk manifest requires its customer tenants")
    try:
        order_tenants = {UUID(str(item)) for item in raw}
    except ValueError:
        raise HTTPException(422, "Invalid bulk manifest customer scope") from None
    # Atlas can file commercial Orders in staff custody. Login must explicitly
    # grant that catalog tenant or all customers, just as it does for other Orders.
    if any(not tenant.int for tenant in order_tenants) or (
        not scope.all_customers and not order_tenants.issubset(scope.customer_tenant_ids)
    ):
        raise HTTPException(403, "The bulk manifest exceeds the delegated customer scope")
    ordered = sorted(map(str, order_tenants))
    if raw != ordered:
        raise HTTPException(422, "Customer tenants must be distinct and in canonical order")
    slot = sha256(f"{scope.custody_tenant_id}:{actor.subject}:{base}".encode()).hexdigest()
    return {"manifest_customers": ordered, "manifest_slot": slot}


def prefix(service):
    return f"{service.managed_storage_prefix}/{NAMESPACE}/"


def reserved(service, bucket, key):
    return bucket == service.managed_storage_bucket and key.startswith(prefix(service))


def key_for(service, provenance):
    return prefix(service) + provenance["manifest_slot"] + "/original"


def uploading(service, bucket, key, action):
    from dewey_service.atlas_documents import registration_context_value

    provenance = registration_context_value()
    return (
        action in {"metadata", "upload"}
        and provenance
        and provenance.get("manifest_slot")
        and bucket == service.managed_storage_bucket
        and key == key_for(service, provenance)
    )


def record_fields(provenance):
    if not provenance or not provenance.get("manifest_customers"):
        return {}
    order_tenants = provenance["manifest_customers"]
    custody = provenance["initial_custody_tenant_id"]
    fields = {
        "atlas_bulk_manifest": True,
        "atlas_shared_customer_tenant_ids": [
            tenant for tenant in order_tenants if tenant != custody
        ],
    }
    if custody in order_tenants:
        fields["atlas_manifest_shared_custody_tenant_id"] = custody
    return fields


def record_access(model, actor, action):
    marker = model.json_addl["atlas_bulk_manifest"].astext
    ordinary = marker.is_distinct_from("true")
    if (
        action not in {"metadata", "download"}
        or actor is None
        or actor.atlas_staff_customers is None
    ):
        return ordinary
    shared_custody = model.json_addl["atlas_manifest_shared_custody_tenant_id"].astext
    custody_grant = shared_custody.is_(None)
    staff_custody = actor.atlas_staff_custody_tenant_id
    if staff_custody and (
        actor.atlas_all_customers or staff_custody in actor.atlas_staff_customers
    ):
        custody_grant = or_(custody_grant, shared_custody == staff_custody)
    permitted = and_(marker == "true", custody_grant)
    if not actor.atlas_all_customers:
        permitted = and_(
            permitted,
            model.json_addl["atlas_shared_customer_tenant_ids"].contained_by(
                list(actor.atlas_staff_customers)
            ),
        )
    return or_(ordinary, permitted)
