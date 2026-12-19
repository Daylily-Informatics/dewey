"""Dewey custody of a restricted Atlas accessioning session PDF.

Only a request authenticated by Login can acquire the extra permission. A receipt,
cookie, registry policy, storage prefix or role alone never carries this decision.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256

from fastapi import HTTPException
from sqlalchemy import or_

from dewey_service.registry_access import Principal, require_internal_identity

ROLE = "session_record"
POLICY = "dewey.atlas-session-record/1"
MARKER = "atlas_session_record"
TENANT = "atlas_session_custody_tenant_id"
OPERATION_PREFIX = "atlas-session-record:"
FILENAME = "accessioning-session-record.pdf"


@dataclass
class _Request:
    actor: Principal
    verify: Callable[[], dict]
    granted: bool = False


_REQUEST: ContextVar[_Request | None] = ContextVar("session_record_request", default=None)


@contextmanager
def permission_request(actor, verify):
    # Context propagation into the request's worker thread shares the decision,
    # never a credential on the serializable Principal or on a persisted session.
    token = _REQUEST.set(_Request(actor, verify) if actor and verify else None)
    try:
        yield
    finally:
        _REQUEST.reset(token)


def authorized(actor):
    request = _REQUEST.get()
    return request is not None and request.actor is actor and request.granted


def authorize_resolution(service, session, euid):
    """Determine the exact file's access policy before the scoped listing query."""
    from daylily_tapdb import generic_instance

    request = _REQUEST.get()
    if not request:
        return
    protected = (
        service._registry_query(session, scopes=("artifact",), authorize=False)
        .with_entities(generic_instance.uid)
        .filter(
            generic_instance.euid == euid,
            generic_instance.json_addl[MARKER].astext == "true",
        )
        .first()
    )
    if protected:
        require_permission(request.actor)


def require_permission(actor):
    request = _REQUEST.get()
    require_internal_identity(actor)
    if not actor.internal or actor.token_euid or not request or request.actor is not actor:
        raise HTTPException(403, "A current Login HIPAA permission is required")
    if not request.granted:
        grant = request.verify()
        if grant.get("subject") != actor.subject or grant.get("hipaa") is not True:
            raise HTTPException(403, "A current Login HIPAA permission is required")
        request.granted = True


def binding(metadata, scope, operation_id, key, actor):
    if metadata.get("atlas_document_role") != ROLE:
        if key.startswith(OPERATION_PREFIX):
            raise HTTPException(403, "Session record reservations require the signed file role")
        return {}
    base, _, stage = key.rpartition(":")
    if (
        scope is None
        or key != operation_id
        or stage not in {"create", "complete"}
        or not base.startswith(OPERATION_PREFIX)
        or metadata.get("registration_source") != "atlas_receiving"
        or metadata.get("receiving_operation") != base
    ):
        raise HTTPException(403, "A signed Atlas session record operation is required")
    require_permission(actor)
    slot = sha256(f"{scope.custody_tenant_id}:{actor.subject}:{base}".encode()).hexdigest()
    return {"session_record_slot": slot}


def record_fields(provenance):
    if not provenance or not provenance.get("session_record_slot"):
        return {}
    return {MARKER: True, TENANT: provenance["initial_custody_tenant_id"]}


def record_access(model, actor, action):
    ordinary = model.json_addl[MARKER].astext.is_distinct_from("true")
    if action not in {"metadata", "download"} or not authorized(actor):
        return ordinary
    tenants = (
        (actor.atlas_staff_custody_tenant_id,)
        if actor.atlas_staff_custody_tenant_id
        else actor.tenant_ids
    )
    return or_(ordinary, model.json_addl[TENANT].astext.in_(tenants))


def prefix(service):
    return f"{service.managed_storage_prefix}/atlas-session-records/"


def reserved(service, bucket, key):
    return bucket == service.managed_storage_bucket and key.startswith(prefix(service))


def key_for(service, provenance):
    return prefix(service) + provenance["session_record_slot"] + "/" + FILENAME


def allowed_storage(service, actor, bucket, key, action, record):
    from dewey_service.atlas_documents import registration_context_value
    from dewey_service.tapdb_backend import normalize_instance_payload

    if not authorized(actor) or bucket != service.managed_storage_bucket:
        return False
    provenance = registration_context_value()
    if provenance and provenance.get("session_record_slot"):
        return action in {"metadata", "upload"} and key == key_for(service, provenance)
    # Independent SQL authorization for this exact registered object must also
    # succeed. A parent prefix, an unrelated alias and a pending PUT cannot grant it.
    return (
        action in {"metadata", "download"}
        and record is not None
        and normalize_instance_payload(record).get(MARKER) is True
    )
