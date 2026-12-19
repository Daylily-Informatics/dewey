"""One request principal and SQL authorization contract for the Dewey registry.

Policies are typed TapDB objects attached by lineage. Policy subjects are verified
identity predicates, never client-supplied EUID relationships.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.security.utils import get_authorization_scheme_param
from sqlalchemy import and_, case, exists, false, func, literal, or_, select, true
from sqlalchemy.orm import aliased
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, RedirectResponse

from dewey_service.dag_auth import dedicated_dag_actor
from dewey_service.settings import Settings, get_settings
from dewey_service.staff_session import StaffSessionEnded
from dewey_service.ui_errors import access_error_response

if TYPE_CHECKING:
    from dewey_service.owy_prefix_auth import Scope

POLICY_TEMPLATE = "access/registry_policy/generic/1.0/"
TOKEN_TEMPLATE = "access/api_client/generic/1.0/"
OPERATION_TEMPLATE = "operational/storage_operation/generic/1.0/"
REGISTRY_TYPES = {"artifact", "artifact_set"}


def personal_token_status(record: dict[str, Any], now: datetime) -> str:
    status = record["status"]
    if status == "active" and datetime.fromisoformat(record["expires_at"]) <= now:
        return "expired"
    return status


@dataclass(frozen=True)
class Principal:
    subject: str
    email: str = ""
    roles: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    internal: bool = False
    service: bool = False
    annotation_upload: bool = False
    identity_grant_id: str = ""
    identity_revision: int = 0
    identity_expires_at: str = ""
    email_verified: bool = False
    recipient_only: bool = False
    token_euid: str = ""
    tenant_ids: tuple[str, ...] = ()
    registry_tenant: UUID | None = None
    owy_scope: Scope | None = None
    pool_rule_tenant: UUID | None = None
    plan_evidence_writer: bool = False
    atlas_staff_customers: tuple[str, ...] | None = None
    atlas_all_customers: bool = False
    atlas_staff_custody_tenant_id: str | None = None

    @property
    def admin(self) -> bool:
        return "ADMIN" in self.roles

    @property
    def writable(self) -> bool:
        return self.admin or "READ_WRITE" in self.roles


_PRINCIPAL: ContextVar[Principal | None] = ContextVar("dewey_registry_principal", default=None)
_MAINTENANCE: ContextVar[bool] = ContextVar("dewey_registry_maintenance", default=False)


# HTTP workers use their own app's settings. CLI operations use the selected deployment.
_REQUEST_SETTINGS: ContextVar[Settings | None] = ContextVar("dewey_request_settings", default=None)


def access_settings() -> Settings:
    settings = _REQUEST_SETTINGS.get()
    return get_settings() if settings is None else settings


def is_staff_email(email: str) -> bool:
    domain = access_settings().registry_staff_domain
    return bool(domain and email.count("@") == 1 and email.rpartition("@")[2].lower() == domain)


def require_internal_person(request, actor, *, session_only=False):
    from dewey_service.share_context import require_trusted_tailnet

    require_trusted_tailnet(request)
    return require_internal_identity(actor, session_only=session_only)


def require_internal_identity(actor, *, session_only=False):
    if (
        actor is None
        or actor.service
        or actor.recipient_only
        or not actor.email_verified
        or not is_staff_email(actor.email)
        or (session_only and (actor.token_euid or not actor.identity_grant_id))
    ):
        raise HTTPException(403, "A verified internal Dewey user is required")
    return actor


def current_principal() -> Principal | None:
    return _PRINCIPAL.get()


def principal() -> Principal:
    actor = _PRINCIPAL.get()
    if actor is None:
        raise HTTPException(401, "A verified Dewey principal is required")
    return actor


@contextmanager
def principal_context(actor: Principal, *, maintenance: bool = False):
    token = _PRINCIPAL.set(actor)
    mode = _MAINTENANCE.set(maintenance)
    try:
        yield actor
    finally:
        _MAINTENANCE.reset(mode)
        _PRINCIPAL.reset(token)


def maintenance_mode() -> bool:
    return _MAINTENANCE.get()


def domain_suffixes(email: str) -> list[str]:
    domain = email.rpartition("@")[2].lower()
    parts = domain.split(".")
    return [".".join(parts[i:]) for i in range(max(0, len(parts) - 1))]


def audience_clause(data, actor: Principal):
    scope = data["scope"].astext
    choices = [scope == "authenticated"]
    if actor.internal:
        choices.append(scope == "internal")
    if actor.email:
        choices.append(data["users"].contains([actor.email]))
        choices.extend(data["domains"].contains([d]) for d in domain_suffixes(actor.email))
    choices.extend(data["groups"].contains([g]) for g in actor.groups)
    return or_(*choices)


def owner_clause(data, actor: Principal):
    choices = [data["owner_subject"].astext == actor.subject]
    if actor.email:
        choices.append(data["owner_email"].astext == actor.email)
    return or_(*choices)


def share_clause(data, actor: Principal, *, active_only: bool = True):
    """SQL discovery exposes management rights only; recipients use canonical evaluation."""
    from dewey_service.share_context import share_context_available

    if not share_context_available():
        return false()
    return owner_clause(data, actor)


def direct_record_clause(session, model, action: str = "metadata", *, batch=False):
    from dewey_service import atlas_session_records
    from dewey_service.atlas_manifests import record_access

    standard = _registry_acl_clause(session, model, action, batch=batch)
    actor = current_principal()
    protected = atlas_session_records.record_access(model, actor, action)
    if maintenance_mode():
        return and_(standard, protected)
    return and_(standard, protected, record_access(model, actor, action))


def _registry_acl_clause(session, model, action, *, batch=False):
    """Apply the record policy in SQL before pagination and counts."""
    from daylily_tapdb import generic_instance, generic_instance_lineage

    actor = _PRINCIPAL.get()
    if maintenance_mode():
        return true()
    if actor is None or actor.recipient_only:
        return false()
    if actor.admin:
        return true()
    if action in {"edit", "share"} and not actor.writable:
        return false()
    policy = aliased(generic_instance)
    edge = aliased(generic_instance_lineage)
    data = policy.json_addl
    allowed = owner_clause(data, actor)
    if action in {"metadata", "download"}:
        allowed = or_(allowed, audience_clause(data[action], actor))
        if action == "metadata" and actor.email:
            allowed = or_(
                allowed,
                data["edit_users"].contains([actor.email]),
                data["share_users"].contains([actor.email]),
            )
    elif actor.email:
        allowed = or_(allowed, data[f"{action}_users"].contains([actor.email]))
    if action == "share":
        from dewey_service.atlas_commercial_delivery import current_grant

        delivery = current_grant()
        if delivery and delivery[1]:
            allowed = or_(
                allowed,
                and_(
                    model.euid.in_(delivery[1]),
                    model.type == "artifact",
                    data["explicit_restriction"].astext == "false",
                    data["download"]["scope"].astext == "internal",
                ),
            )
        from dewey_service.qeo_source import current_target

        target = current_target()
        if target:
            allowed = or_(
                allowed,
                and_(
                    model.euid == target,
                    data["explicit_restriction"].astext == "false",
                    data["download"]["scope"].astext == "internal",
                ),
            )
    if action == "edit":
        from dewey_service.qeo_source import current_reference_target

        target = current_reference_target()
        if target:
            allowed = or_(
                allowed,
                and_(
                    model.euid == target,
                    data["explicit_restriction"].astext == "false",
                    data["download"]["scope"].astext == "internal",
                ),
            )
    grants = (
        select(edge.parent_instance_uid)
        .join_from(edge, policy, policy.uid == edge.child_instance_uid)
        .where(
            edge.relationship_type == "registry_policy",
            edge.is_deleted.is_(False),
            policy.is_deleted.is_(False),
            policy.type == "registry_policy",
            allowed,
        )
    )
    # Read grants depend only on the actor and policy. A semijoin lets the
    # planner use the same eligible parents for multiple result rows.
    if batch and action in {"metadata", "download"}:
        granted = model.uid.in_(grants.where(edge.parent_instance_uid.is_not(None)))
    else:
        granted = exists(grants.where(edge.parent_instance_uid == model.uid)).correlate(model)
    return and_(model.bstatus != "archived", granted)


def record_clause(session, model, action: str = "metadata", *, batch_ancestors=False):
    """A child cannot bypass a protected ancestor through another registration."""
    from daylily_tapdb import generic_instance, generic_instance_lineage

    actor = _PRINCIPAL.get()
    direct = direct_record_clause(session, model, action, batch=batch_ancestors)
    if maintenance_mode() or (actor is not None and actor.admin):
        return direct
    # S3 inheritance needs a complete coordinate. CASE keeps PostgreSQL from
    # visiting artifact/policy subplans for ordinary, coordinate-free sets.
    coordinates = and_(
        model.json_addl["storage_backend"].astext == "s3",
        model.json_addl["bucket"].astext.is_not(None),
        model.json_addl["key"].astext.is_not(None),
    )
    if action in {"metadata", "download"} and actor is not None:
        grant_parent = aliased(generic_instance)
        own_policy = aliased(generic_instance)
        own_edge = aliased(generic_instance_lineage)
        explicitly_restricted = exists(
            select(literal(1))
            .select_from(own_edge)
            .join(own_policy, own_policy.uid == own_edge.child_instance_uid)
            .where(
                own_edge.parent_instance_uid == model.uid,
                own_edge.relationship_type == "registry_policy",
                own_edge.is_deleted.is_(False),
                own_policy.is_deleted.is_(False),
                own_policy.json_addl["explicit_restriction"].astext == "true",
            )
        ).correlate(model)
        prefix_filters = (
            grant_parent.type == "artifact",
            grant_parent.is_deleted.is_(False),
            grant_parent.json_addl["storage_kind"].astext == "prefix",
            grant_parent.json_addl["storage_backend"].astext == "s3",
        )
        prefix = select(
            grant_parent.uid,
            grant_parent.domain_code,
            grant_parent.issuer_app_code,
            grant_parent.json_addl["bucket"].astext.label("bucket"),
            grant_parent.json_addl["key"].astext.label("key"),
        ).where(
            *prefix_filters,
            direct_record_clause(session, grant_parent, action, batch=batch_ancestors),
        )
        if batch_ancestors:
            prefixes = prefix.cte("granted_s3_prefixes").prefix_with(
                "MATERIALIZED", dialect="postgresql"
            )
        else:
            prefixes = prefix.subquery()
        inherited = exists(
            select(literal(1))
            .select_from(prefixes)
            .where(
                prefixes.c.uid != model.uid,
                prefixes.c.domain_code == model.domain_code,
                prefixes.c.issuer_app_code == model.issuer_app_code,
                prefixes.c.bucket == model.json_addl["bucket"].astext,
                func.left(model.json_addl["key"].astext, func.length(prefixes.c.key))
                == prefixes.c.key,
            )
        ).correlate(model)
        direct = or_(
            direct,
            case(
                (
                    coordinates,
                    and_(
                        model.bstatus != "archived",
                        ~explicitly_restricted,
                        inherited,
                    ),
                ),
                else_=false(),
            ),
        )
    if batch_ancestors:
        denied = _denied_storage_ancestors(session, action)
        key = model.json_addl["key"].astext
        blocked = exists(
            select(literal(1))
            .select_from(denied)
            .where(
                denied.c.uid != model.uid,
                denied.c.domain_code == model.domain_code,
                denied.c.issuer_app_code == model.issuer_app_code,
                model.json_addl["storage_backend"].astext == "s3",
                denied.c.bucket == model.json_addl["bucket"].astext,
                or_(
                    denied.c.key == key,
                    and_(
                        denied.c.kind == "prefix",
                        func.left(key, func.length(denied.c.key)) == denied.c.key,
                    ),
                ),
            )
        ).correlate(model)
        return and_(direct, case((coordinates, ~blocked), else_=true()))
    parent = aliased(generic_instance)
    policy = aliased(generic_instance)
    edge = aliased(generic_instance_lineage)
    restricted = exists(
        select(literal(1))
        .select_from(edge)
        .join(policy, policy.uid == edge.child_instance_uid)
        .where(
            edge.parent_instance_uid == parent.uid,
            edge.relationship_type == "registry_policy",
            edge.is_deleted.is_(False),
            policy.is_deleted.is_(False),
            policy.json_addl["explicit_restriction"].astext == "true",
        )
    ).correlate(parent)
    ancestor_denied = exists(
        select(literal(1))
        .select_from(parent)
        .where(
            parent.type == "artifact",
            parent.uid != model.uid,
            parent.domain_code == model.domain_code,
            parent.issuer_app_code == model.issuer_app_code,
            parent.is_deleted.is_(False),
            # PostgreSQL may otherwise run the correlated policy subplans for
            # unrelated artifacts before checking their storage coordinates.
            # Keep indexable tenant/type filters outside CASE; evaluate policy
            # only for an actual exact alias or prefix ancestor. NULL relevance
            # never matched the former AND predicate and still does not match.
            case(
                (
                    and_(
                        parent.json_addl["storage_backend"].astext == "s3",
                        model.json_addl["storage_backend"].astext == "s3",
                        parent.json_addl["bucket"].astext == model.json_addl["bucket"].astext,
                        or_(
                            parent.json_addl["key"].astext == model.json_addl["key"].astext,
                            and_(
                                parent.json_addl["storage_kind"].astext == "prefix",
                                func.left(
                                    model.json_addl["key"].astext,
                                    func.length(parent.json_addl["key"].astext),
                                )
                                == parent.json_addl["key"].astext,
                            ),
                        ),
                    ),
                    and_(
                        or_(parent.bstatus == "archived", restricted),
                        ~direct_record_clause(
                            session, parent, "download" if action == "download" else "metadata"
                        ),
                    ),
                ),
                else_=false(),
            ),
        )
    ).correlate(model)
    return and_(direct, case((coordinates, ~ancestor_denied), else_=true()))


def _denied_storage_ancestors(session, action):
    """Evaluate restricted or archived ancestor coordinates once per discovery query."""
    from daylily_tapdb import generic_instance, generic_instance_lineage

    parent = aliased(generic_instance)
    edge = aliased(generic_instance_lineage)
    policy = aliased(generic_instance)
    restricted_ids = (
        select(edge.parent_instance_uid)
        .join_from(edge, policy, edge.child_instance_uid == policy.uid)
        .where(
            edge.relationship_type == "registry_policy",
            edge.is_deleted.is_(False),
            policy.is_deleted.is_(False),
            policy.json_addl["explicit_restriction"].astext == "true",
        )
    )
    # Only archived and explicitly restricted records can deny descendants.
    protected = (
        select(parent.uid)
        .where(
            parent.type == "artifact",
            parent.is_deleted.is_(False),
            parent.json_addl["storage_backend"].astext == "s3",
            or_(parent.bstatus == "archived", parent.uid.in_(restricted_ids)),
        )
        .cte("protected_s3_ancestors")
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )
    return (
        select(
            parent.uid,
            parent.domain_code,
            parent.issuer_app_code,
            parent.json_addl["bucket"].astext.label("bucket"),
            parent.json_addl["key"].astext.label("key"),
            parent.json_addl["storage_kind"].astext.label("kind"),
        )
        .join_from(parent, protected, parent.uid == protected.c.uid)
        .where(
            ~direct_record_clause(
                session, parent, "download" if action == "download" else "metadata"
            ),
        )
        .cte("denied_s3_ancestors")
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )


def visibility_clause(session, model, *, types=None, batch_ancestors=False):
    from dewey_service import atlas_session_records
    from dewey_service.atlas_manifests import record_access

    standard = _registry_visibility(session, model, types, batch_ancestors=batch_ancestors)
    actor = current_principal()
    protected = atlas_session_records.record_access(model, actor, "metadata")
    if actor is not None and actor.registry_tenant is not None:
        standard = and_(standard, model.tenant_id == actor.registry_tenant)
    if maintenance_mode():
        return and_(standard, protected)
    return and_(standard, protected, record_access(model, actor, "metadata"))


def _registry_visibility(session, model, types, *, batch_ancestors=False):
    actor = _PRINCIPAL.get()
    if maintenance_mode():
        return true()
    from dewey_service.share_context import share_context_available

    protected_types = {
        "share_grant",
        "share_event",
        "share_revision",
        "share_alias",
        "artifact_location_revision",
    }
    if not share_context_available():
        protected_types.add("share")
    visible_type = ~model.type.in_(protected_types)
    if actor is not None and actor.admin:
        return visible_type
    if actor is None:
        return false()
    if types and set(types) <= REGISTRY_TYPES:
        return record_clause(session, model, batch_ancestors=batch_ancestors)
    if types and not set(types) & {
        *REGISTRY_TYPES,
        "share",
        "external_object",
        "external_object_relation",
    }:
        return visible_type
    from daylily_tapdb import generic_instance, generic_instance_lineage

    target = aliased(generic_instance)
    edge = aliased(generic_instance_lineage)
    can_manage_share = exists(
        select(literal(1))
        .select_from(edge)
        .join(target, target.uid == edge.parent_instance_uid)
        .where(
            edge.child_instance_uid == model.uid,
            edge.relationship_type == "has_share",
            edge.is_deleted.is_(False),
            target.is_deleted.is_(False),
            record_clause(session, target, "share"),
        )
    ).correlate(model)
    source = aliased(generic_instance)
    source_edge = aliased(generic_instance_lineage)
    external_edge = aliased(generic_instance_lineage)
    readable_relation = exists(
        select(literal(1))
        .select_from(source_edge)
        .join(source, source.uid == source_edge.parent_instance_uid)
        .where(
            source_edge.child_instance_uid == model.uid,
            source_edge.relationship_type == "has_external_relation",
            source_edge.is_deleted.is_(False),
            source.is_deleted.is_(False),
            source.type.in_(REGISTRY_TYPES),
            record_clause(session, source),
        )
    ).correlate(model)
    readable_external = exists(
        select(literal(1))
        .select_from(external_edge)
        .join(source_edge, source_edge.child_instance_uid == external_edge.child_instance_uid)
        .join(source, source.uid == source_edge.parent_instance_uid)
        .where(
            external_edge.parent_instance_uid == model.uid,
            external_edge.relationship_type == "is_external_relation_for",
            source_edge.relationship_type == "has_external_relation",
            external_edge.is_deleted.is_(False),
            source_edge.is_deleted.is_(False),
            source.is_deleted.is_(False),
            source.type.in_(REGISTRY_TYPES),
            record_clause(session, source),
        )
    ).correlate(model)
    any_external_link = exists(
        select(literal(1))
        .select_from(external_edge)
        .where(
            external_edge.parent_instance_uid == model.uid,
            external_edge.relationship_type == "is_external_relation_for",
            external_edge.is_deleted.is_(False),
        )
    ).correlate(model)
    return and_(
        visible_type,
        or_(
            and_(model.type.in_(REGISTRY_TYPES), record_clause(session, model)),
            and_(
                model.type == "share", or_(share_clause(model.json_addl, actor), can_manage_share)
            ),
            and_(model.type == "external_object_relation", readable_relation),
            and_(
                model.type == "external_object",
                or_(readable_external, and_(~any_external_link, literal(actor.internal))),
            ),
            ~model.type.in_(
                [*REGISTRY_TYPES, "share", "external_object", "external_object_relation"]
            ),
        ),
    )


def require_record(backend, session, record, action: str):
    from daylily_tapdb import generic_instance

    if record.bstatus == "archived" and not maintenance_mode():
        raise HTTPException(410, "This Dewey registration is archived")
    allowed = (
        session.query(generic_instance.uid)
        .filter(
            generic_instance.uid == record.uid,
            record_clause(session, generic_instance, action),
        )
        .first()
    )
    if not allowed:
        raise HTTPException(403, f"Dewey {action} permission is required")


def default_policy(actor: Principal) -> dict[str, Any]:
    private_owner = (
        actor.pool_rule_tenant is not None
        or actor.plan_evidence_writer
        or (actor.owy_scope is not None and actor.owy_scope.handoff is not None)
    )
    audience = {
        "scope": "private" if private_owner else "internal",
        "users": [],
        "domains": [],
        "groups": [],
    }
    return {
        "owner_subject": actor.subject,
        "owner_email": actor.email,
        "metadata": dict(audience),
        "download": dict(audience),
        "edit_users": [],
        "share_users": [],
        "explicit_restriction": private_owner,
    }


def validate_policy(value: dict[str, Any]) -> dict[str, Any]:
    unknown = set(value) - {"metadata", "download", "edit_users", "share_users"}
    if unknown:
        raise ValueError("Unsupported policy fields: " + ", ".join(sorted(unknown)))
    out: dict[str, Any] = {}
    for field, rule in value.items():
        if field in {"edit_users", "share_users"}:
            if not isinstance(rule, list) or any(
                not isinstance(v, str) or "@" not in v for v in rule
            ):
                raise ValueError(f"{field} must contain email addresses")
            out[field] = sorted({v.strip().lower() for v in rule})
            continue
        if not isinstance(rule, dict) or set(rule) - {"scope", "users", "domains", "groups"}:
            raise ValueError(f"Invalid {field} audience")
        if rule.get("scope") not in {"private", "internal", "recipients", "authenticated"}:
            raise ValueError(f"{field}.scope is required")
        normalized = {"scope": rule["scope"]}
        for key in ("users", "domains", "groups"):
            items = rule.get(key, [])
            if not isinstance(items, list) or any(
                not isinstance(v, str) or not v.strip() for v in items
            ):
                raise ValueError(f"{field}.{key} must be a list of nonempty strings")
            normalized[key] = sorted(
                {v.strip().lower() if key != "groups" else v.strip() for v in items}
            )
        if any("@" not in v for v in normalized["users"]):
            raise ValueError("Audience users must be email addresses")
        if any("." not in v or any(c in v for c in "/*@ ") for v in normalized["domains"]):
            raise ValueError("Audience domains must be explicit DNS suffixes")
        if normalized["scope"] == "private" and any(
            normalized[key] for key in ("users", "domains", "groups")
        ):
            raise ValueError("A private audience cannot include additional recipients")
        out[field] = normalized
    return out


def _admin_path(path: str) -> bool:
    return (
        path.startswith(("/tapdb", "/api/dag", "/admin", "/ui/anomalies", "/ui/observability"))
        or path == "/graph"
    )


def _observation_request(request: Request) -> bool:
    # These private JSON endpoints outside /api/ enforce their own permissions.
    return request.method == "GET" and request.scope["path"] in {
        "/health",
        "/obs_services",
        "/obs_documentation",
        "/api_health",
        "/endpoint_health",
        "/db_health",
        "/auth_health",
        "/my_health",
    }


def _management_login(request: Request) -> RedirectResponse | None:
    """Return only to a local management page. Never repeat a write or forward a query."""
    from dewey_service.share_routing import public_recipient_route

    path = request.scope["path"]
    if (
        request.method != "GET"
        or not getattr(request.state, "trusted_tailnet", False)
        or getattr(request.state, "public_recipient", False)
        or request.headers.get("authorization")
        or path.startswith(("/api/", "/__dewey_preview/", "/static/"))
        or path in {"/healthz", "/readyz"}
        or (path != "/" and public_recipient_route(request.method, path))
        or _observation_request(request)
    ):
        return None
    target = "/login"
    if (
        not _admin_path(path)
        and path.startswith("/")
        and "//" not in path
        and not any(part in {".", ".."} for part in path.split("/"))
        and not any(ch in path for ch in "\\?#%")
        and path.isprintable()
    ):
        target += "?" + urlencode({"next": path})
    return RedirectResponse(
        target,
        status_code=303,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


class RegistryPrincipalMiddleware(BaseHTTPMiddleware):
    """Runs inside SessionMiddleware; records authenticated personal-token requests."""

    async def dispatch(self, request: Request, call_next):
        token = _REQUEST_SETTINGS.set(request.app.state.settings)
        try:
            response = await self._dispatch(request, call_next)
        finally:
            _REQUEST_SETTINGS.reset(token)
        if getattr(request.state, "clear_dewey_cookie", False):
            request.app.state.web_session_config.browser.logout(request, response)
        actor = getattr(request.state, "registry_principal", None)
        if actor is not None and actor.token_euid:
            route = request.scope.get("route").path if request.scope.get("route") else "unmatched"
            receipt = (actor.token_euid, request.method, route, response.status_code)
            if getattr(request.state, "registry_token_audit", None) == receipt:
                # This exact successful response was audited in its registration
                # transaction; no second post-commit connection is needed.
                return response
            from dewey_service.audit import authenticated_user_email_context

            def record():
                with principal_context(actor), authenticated_user_email_context(actor.email):
                    request.app.state.service.record_token_request(
                        actor,
                        method=request.method,
                        route=route,
                        status_code=response.status_code,
                    )

            await run_in_threadpool(record)
        return response

    async def _dispatch(self, request: Request, call_next):
        from dewey_service.auth import _load_ui_profile, clear_browser_identity
        from dewey_service.browser_identity import clear_session_principal
        from dewey_service.share_routing import public_recipient_route

        settings = request.app.state.settings
        actor = None
        try:
            from dewey_service.pool_rule_evaluator import TOKEN_PREFIX, handle

            scheme, bearer = get_authorization_scheme_param(request.headers.get("authorization"))
            from dewey_service import owy_prefix_auth, plan_evidence

            if any(
                owy_prefix_auth.TOKEN_PREFIX in header
                for header in request.headers.getlist("authorization")
            ):
                actor = owy_prefix_auth.authenticate(request, bearer)

            if scheme.lower() == "bearer" and bearer.startswith(plan_evidence.TOKEN_PREFIX):
                return await plan_evidence.handle(request, bearer)
            if scheme.lower() == "bearer" and bearer.startswith(TOKEN_PREFIX):
                return await handle(request, bearer)
            # An expired credential must not prevent a new OAuth flow or logout.
            # These endpoints establish/clear identity and never consume a share.
            path = request.url.path
            auth_path = path in {
                "/healthz",
                "/readyz",
                "/login",
                "/auth/login",
                "/auth/callback",
                "/auth/daylily/callback",
                "/auth/error",
                "/auth/logout",
                "/logout",
                "/signed-out",
            } or (path.startswith("/static/") and public_recipient_route(request.method, path))
            profile = None
            if not auth_path and (
                actor is not None
                or request.headers.get("authorization")
                or request.headers.get("x-daylily-delegation")
            ):
                # Explicit API credentials neither inherit nor depend on a browser cookie.
                clear_session_principal(request)
            elif not auth_path:
                try:
                    profile = await run_in_threadpool(_load_ui_profile, request)
                    if (
                        getattr(request.state, "cognito_auth_reason", None) == "session_expired"
                        and settings.auth_mode == "external_broker"
                    ):
                        raise StaffSessionEnded()
                except StaffSessionEnded as exc:
                    request.state.clear_dewey_cookie = True
                    await run_in_threadpool(clear_browser_identity, request)
                    if (
                        "text/html" in request.headers.get("accept", "").lower()
                        and (login := _management_login(request)) is not None
                    ):
                        return login
                    return access_error_response(request, exc.detail, status_code=401)
                if getattr(request.state, "cognito_auth_reason", None) == "session_expired":
                    request.state.clear_dewey_cookie = True
            if profile:
                email = profile["email"].lower()
                binding = {}
                if profile.get("identity_grant_id"):
                    from dewey_service.recipient_identity import verify_browser_binding

                    binding = await run_in_threadpool(
                        verify_browser_binding,
                        settings,
                        grant_id=profile["identity_grant_id"],
                        revision=profile["identity_revision"],
                        recipient_only=profile.get("recipient_only") is True,
                    )
                    if binding["email"] != email or binding["canonical_user_id"] != profile["sub"]:
                        raise HTTPException(401, "Recipient identity changed; sign in again")
                actor = Principal(
                    subject=profile["sub"],
                    email=email,
                    roles=tuple(profile["roles"]),
                    groups=tuple(profile["groups"]),
                    internal=(
                        "daylily:internal-user" in profile["groups"]
                        or email.rpartition("@")[2] in settings.registry_internal_domains
                    ),
                    tenant_ids=tuple(profile.get("tenant_ids", ())),
                    identity_grant_id=binding.get("grant_id", ""),
                    identity_revision=binding.get("revision", 0),
                    identity_expires_at=binding.get("expires_at", ""),
                    email_verified=(
                        binding.get("email_verified") is True
                        or (
                            settings.auth_mode == "cognito"
                            and profile.get("email_verified") is True
                        )
                    ),
                    recipient_only=bool(profile.get("recipient_only", False)),
                )
            authorization = request.headers.get("authorization", "")
            if actor is None and authorization.startswith("Bearer "):
                token = authorization[7:].strip()
                if token in settings.api_tokens():
                    identity = settings.registry_service_principals.get(
                        sha256(token.encode()).hexdigest()
                    )
                    if not identity or not identity.get("subject"):
                        return JSONResponse(
                            {"detail": "Service credential has no configured registry identity"},
                            status_code=503,
                        )
                    actor = Principal(
                        subject=identity["subject"],
                        roles=tuple(identity["roles"]),
                        registry_tenant=UUID(identity["tenant_id"])
                        if "tenant_id" in identity
                        else None,
                        tenant_ids=(identity["tenant_id"],) if "tenant_id" in identity else (),
                        internal=True,
                        service=True,
                    )
                elif token.startswith("dewey_user_"):
                    actor = await run_in_threadpool(
                        request.app.state.service.authenticate_registry_token, token
                    )
            request.state.registry_principal = actor
            recipient_route = public_recipient_route(request.method, path) or path.startswith(
                "/__dewey_preview/"
            )
            if (
                getattr(request.state, "public_recipient", False)
                and actor is not None
                and actor.service
            ):
                raise HTTPException(403, "The recipient listener requires a verified person")
            if actor is not None and not actor.service and not recipient_route:
                require_internal_person(request, actor)
            if actor is not None and actor.recipient_only:
                if path == "/" and "text/html" not in request.headers.get("accept", ""):
                    return JSONResponse(
                        {"detail": "This credential is limited to shared content"}, status_code=403
                    )
                if not public_recipient_route(request.method, path) and not path.startswith(
                    "/__dewey_preview/"
                ):
                    return access_error_response(
                        request, "This credential is limited to shared content", status_code=403
                    )
            dag_reader = None
            if scheme.lower() == "bearer":
                dag_reader = dedicated_dag_actor(request, settings, bearer)
            # The private integration routes below validate their own signed service
            # or delegation credential. All other human surfaces require a session.
            delegated = bool(request.headers.get("X-DAYLILY-Delegation")) and (
                path.startswith(("/api/v1/annotations/", "/api/v1/atlas/artifacts/"))
                or path == "/api/v1/atlas/artifacts"
                or (
                    path.startswith("/api/v1/records/")
                    and path.endswith(("/atlas-preview", "/ocr-highlight"))
                )
            )
            qeo_private = request.method == "POST" and path in {
                "/api/v1/qeo/report-source",
                "/api/v1/qeo/report-evidence",
                "/api/v1/resolve/multiqc",
            }
            from dewey_service.atlas_commercial_delivery import (
                AUTHORIZATION_HEADER,
                is_delivery_route,
            )

            commercial = bool(request.headers.get(AUTHORIZATION_HEADER)) and is_delivery_route(
                request.method, path
            )
            private_machine = (
                dag_reader is not None
                or delegated
                or qeo_private
                or commercial
                or (request.method == "POST" and path == "/api/v2/sequencer-runs/register")
            )
            if actor is None and not (
                recipient_route or auth_path or private_machine or path in {"/healthz", "/readyz"}
            ):
                if (login := _management_login(request)) is not None:
                    return login
                raise HTTPException(401, "Sign in to Dewey on Tailscale")
            if (
                actor is not None
                and actor.service
                and not path.startswith("/api/")
                and not _observation_request(request)
            ):
                raise HTTPException(403, "Service credentials are limited to private APIs")
            if path.startswith("/tapdb/change-password"):
                return access_error_response(
                    request, "Credentials are managed by shared DAYLILY login", status_code=410
                )
            if _admin_path(path) and dag_reader is None and (actor is None or not actor.admin):
                if actor is None and not path.startswith("/api/"):
                    return RedirectResponse("/login", status_code=303)
                return access_error_response(
                    request, "Dewey admin access required", status_code=403
                )
            # Token and cookie are never forwarded to another host or logged.
            context = _PRINCIPAL.set(actor)
            request.state.registry_principal = actor
            request.state.dag_reader = dag_reader
            from dewey_service.atlas_session_records import permission_request
            from dewey_service.audit import authenticated_user_email_context
            from dewey_service.staff_session import require_staff_session

            staff = getattr(request.state, "verified_dewey_staff", None)

            def check_session_record_access():
                return require_staff_session(
                    settings, staff.app_context["staff_session"], subject=actor.subject, hipaa=True
                )

            try:
                with (
                    authenticated_user_email_context(actor.email if actor else None),
                    permission_request(actor, check_session_record_access if staff else None),
                ):
                    return await call_next(request)
            finally:
                _PRINCIPAL.reset(context)
        except HTTPException as exc:
            return access_error_response(request, exc.detail, status_code=exc.status_code)
