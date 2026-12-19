"""Authentication helpers for Dewey API and browser UI."""

from __future__ import annotations

import secrets
from dataclasses import asdict, replace
from typing import Any
from urllib.parse import unquote, urlencode, urlsplit

from daylily_auth_cognito.errors import AccessDenied, InvalidCredentials, Unavailable
from daylily_auth_cognito.runtime import VerifiedLogin
from daylily_auth_cognito.sessions import SessionProfile, Subject
from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.concurrency import run_in_threadpool

from dewey_service.ai_agent_access import (
    AgentTokenError,
    is_ai_agent_token,
    validate_ai_agent_request,
)
from dewey_service.audit import set_current_authenticated_user_email
from dewey_service.browser_identity import (
    BrokerAttempt,
    SessionPrincipal,
    WebSessionConfig,
    clear_session_principal,
    direct_login,
    finish_broker_attempt,
    issue_browser_session,
    load_broker_attempt,
    load_session_principal,
    save_broker_attempt,
)
from dewey_service.rbac import Role, normalize_session_profile, profile_has_role
from dewey_service.settings import Settings
from dewey_service.staff_session import StaffSession, StaffSessionEnded, require_staff_session
from dewey_service.ui_errors import access_error_response

_AUTH_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


class LoginError(ValueError):
    """Safe UI disposition for a failed sign-in."""

    def __init__(self, reason: str, message: str, *, status_code: int, redirect_to_error=False):
        super().__init__(message)
        self.reason = reason
        self.status_code = status_code


def generate_state() -> str:
    return secrets.token_urlsafe(24)


def _bare_host(value: str) -> str:
    cleaned = str(value or "").strip().rstrip("/")
    if not cleaned:
        raise ValueError("cognito_domain must be a bare host, not a URL")
    parsed = urlsplit(cleaned)
    if parsed.scheme or parsed.netloc or any(char in cleaned for char in "/?#"):
        raise ValueError("cognito_domain must be a bare host, not a URL")
    return cleaned


def _require_allowed_cognito_email_domain(settings: Settings, email: str) -> None:
    valid, message = settings.validate_cognito_email_domain(email)
    if not valid:
        raise LoginError(
            "not_authorized",
            message or "This account is not provisioned for Dewey access.",
            status_code=status.HTTP_403_FORBIDDEN,
            redirect_to_error=True,
        )


def build_cognito_logout_url(*, settings: Settings, state: str | None = None) -> str:
    import urllib.parse

    domain = _bare_host(settings.cognito_domain)
    logout_target = settings.cognito_redirect_uri
    query: dict[str, str] = {
        "client_id": settings.cognito_app_client_id,
        "redirect_uri": logout_target.rstrip("/"),
        "response_type": "code",
    }
    if state:
        query["state"] = state
    params = urllib.parse.urlencode(query)
    return f"https://{domain}/logout?{params}"


def build_browser_login_href(*, next_path: str | None = None) -> str:
    href = "/auth/login"
    cleaned = str(next_path or "").strip()
    if cleaned:
        href = f"{href}?{urlencode({'next': cleaned})}"
    return href


def start_browser_login(
    request: Request,
    config: WebSessionConfig,
    next_path: str | None = None,
):
    settings: Settings = request.app.state.settings
    if settings.auth_mode == "external_broker":
        return start_external_broker_login(request, settings=settings, next_path=next_path)
    pending = direct_login(
        request, lambda evidence: resolve_operator_principal(evidence, request)
    ).start(return_path=_safe_next_path(next_path or "/ui"))
    request.session["direct_binding"] = pending.binding
    return RedirectResponse(pending.url, status_code=303, headers={"Cache-Control": "no-store"})


def _safe_next_path(value: str | None) -> str:
    cleaned = str(value or "").strip()
    if not cleaned.startswith("/") or cleaned.startswith("//") or not cleaned.isprintable():
        return "/ui"
    path = unquote(urlsplit(cleaned).path)
    if path.startswith("//") or "\\" in path or not path.isprintable():
        return "/ui"
    return cleaned


def start_external_broker_login(
    request: Request,
    *,
    settings: Settings,
    next_path: str | None = None,
) -> RedirectResponse:
    state = secrets.token_urlsafe(32)
    target = _safe_next_path(next_path or "/ui")
    recipient = urlsplit(target).path.startswith(
        ("/fetch/", "/shares/", "/api/v2/recipient/", "/recipient/")
    )
    if getattr(request.state, "public_recipient", False):
        if not recipient:
            target = "/"
        recipient = True
    if not recipient and "pending_staff_logout" in request.session:
        return RedirectResponse("/auth/logout", status_code=303)
    login_url = (
        settings.external_broker_share_login_url
        if recipient
        else settings.external_broker_login_url
    )
    if recipient and not login_url:
        raise HTTPException(503, "Recipient login is not configured")
    query = urlencode(
        {
            "service": settings.external_broker_service_id,
            "next": target,
            "callback_url": settings.external_broker_callback_url,
            "state": state,
        }
    )
    response = RedirectResponse(
        url=f"{login_url.rstrip('/')}?{query}",
        status_code=status.HTTP_303_SEE_OTHER,
        headers=_AUTH_HEADERS,
    )
    save_broker_attempt(
        request,
        response,
        settings,
        BrokerAttempt(state=state, destination=target, recipient=recipient),
    )
    return response


async def complete_browser_login(
    request: Request,
    config: WebSessionConfig,
    *,
    code: str | None,
    state: str | None,
) -> RedirectResponse:
    if request.app.state.settings.auth_mode != "cognito":
        raise HTTPException(403, "Direct Cognito sign-in is disabled")
    previous_user = load_session_principal(request)
    if not state or "direct_binding" not in request.session:
        return RedirectResponse("/auth/error?reason=invalid_state", status_code=303)
    try:
        flow = direct_login(request, lambda evidence: resolve_operator_principal(evidence, request))
        result = await run_in_threadpool(
            flow.finish,
            state=state or "",
            code=code or "",
            binding=request.session.pop("direct_binding", ""),
        )
        response = RedirectResponse(
            result.return_path, status_code=303, headers={"Referrer-Policy": "no-referrer"}
        )
        issue_browser_session(
            request,
            response,
            SessionPrincipal(**result.context["principal"]),
            previous_user=previous_user,
            valid_until=result.valid_until,
        )
        return response
    except (LoginError, InvalidCredentials, AccessDenied) as exc:
        reason = exc.reason if isinstance(exc, LoginError) else "auth_error"
        return RedirectResponse(f"/auth/error?reason={reason}", status_code=303)
    except Unavailable as exc:
        raise HTTPException(503, "Login provider unavailable") from exc


async def exchange_external_broker_handoff(*, settings: Settings, code: str) -> dict[str, Any]:
    from dewey_service.recipient_identity import registered_request
    from dewey_service.staff_session import login_response

    response = await run_in_threadpool(
        registered_request, settings, "external_broker_handoff_exchange_url", {"code": code}
    )
    if response.status_code == 400:
        raise LoginError("auth_error", "Invalid handoff", status_code=400)
    try:
        return login_response(response)
    except StaffSessionEnded as exc:
        raise LoginError("session_expired", "Staff session ended", status_code=401) from exc


def _service_entitlement_roles(user: dict[str, Any], *, service_id: str) -> list[str]:
    entitlements = user.get("service_entitlements") or []
    out: list[str] = []
    if isinstance(entitlements, dict):
        entitlement = entitlements.get(service_id)
        entitlements = [entitlement] if isinstance(entitlement, dict) else []
    for entitlement in entitlements:
        if not isinstance(entitlement, dict):
            continue
        if str(entitlement.get("service") or service_id).strip() != service_id:
            continue
        for role in entitlement.get("roles") or []:
            normalized = str(role or "").strip().lower().replace("-", "_")
            if normalized in {"admin", "administrator"}:
                out.append("dewey-admin")
            elif normalized in {"read_write", "readwrite", "write", "operator", "internal_user"}:
                out.append("dewey-readwrite")
            elif normalized in {"read_only", "readonly", "read", "viewer", "auditor"}:
                out.append("dewey-readonly")
            elif normalized == "external_share":
                out.append("daylily:external-share-user")
    return out


def project_broker_identity(user: dict[str, Any], request: Request) -> SessionPrincipal:
    """Project verified Login claims. Only a browser handoff can bind a session."""
    settings: Settings = request.app.state.settings
    email = str(user.get("email") or "").strip().lower()
    subject = str(user.get("canonical_user_id") or "").strip()
    name = str(user.get("display_name") or user.get("name") or "").strip() or None
    if not email or not subject:
        raise LoginError(
            "auth_error",
            "External broker handoff missing required user identity",
            status_code=status.HTTP_401_UNAUTHORIZED,
            redirect_to_error=True,
        )
    from uuid import UUID

    recipient_only = (
        isinstance(user.get("recipient_identity"), dict)
        and user["recipient_identity"].get("recipient_only") is True
    )
    # Recipient sessions never inherit staff tenant access from a simultaneous login.
    tenants = [] if recipient_only else user.get("tenant_ids")
    if user.get("email_verified") is not True or user.get("verification_state") != "verified":
        raise LoginError("not_authorized", "Login must verify the canonical email", status_code=401)
    if not isinstance(tenants, list):
        raise LoginError("auth_error", "Login tenant memberships must be a list", status_code=401)
    try:
        for tenant in tenants:
            if not isinstance(tenant, str) or str(UUID(tenant)) != tenant or UUID(tenant).int == 0:
                raise ValueError("Invalid membership")
        if not recipient_only:
            for field in ("tenant_id", "primary_tenant_id"):
                if user.get(field) is not None and user[field] not in tenants:
                    raise ValueError("Selected tenant is absent from Login memberships")
    except ValueError as exc:
        raise LoginError("auth_error", "Invalid Login tenant membership", status_code=401) from exc
    groups = [str(item).strip() for item in user.get("groups") or [] if str(item).strip()]
    groups.extend(_service_entitlement_roles(user, service_id=settings.external_broker_service_id))
    binding = user.get("recipient_identity")
    if binding is not None:
        from dewey_service.recipient_identity import _binding

        try:
            binding = _binding(binding)
            if (
                user.get("email_verified") is not True
                or user.get("verification_state") != "verified"
                or binding["canonical_user_id"] != subject
                or binding["email"] != email
                or binding["kind"] != "browser"
            ):
                raise HTTPException(401, "Recipient identity does not match the handoff")
        except HTTPException as exc:
            raise LoginError(
                "not_authorized",
                "Verified recipient identity is required",
                status_code=401,
                redirect_to_error=True,
            ) from exc
        if binding["recipient_only"]:
            groups = ["daylily:external-share-user", "dewey-readonly"]
    # Invited external share recipients are deliberately outside internal domains.
    if "daylily:external-share-user" not in groups:
        _require_allowed_cognito_email_domain(settings, email)
    else:
        groups.append("dewey-readonly")
    profile = normalize_session_profile(
        email=email,
        sub=subject,
        groups=list(dict.fromkeys(groups)),
        group_role_map=settings.cognito_group_role_map,
    )
    if not profile["roles"]:
        raise LoginError(
            "not_authorized",
            "External broker user has no Dewey roles",
            status_code=status.HTTP_403_FORBIDDEN,
            redirect_to_error=True,
        )
    return SessionPrincipal(
        user_sub=profile["sub"],
        email=profile["email"],
        name=name,
        roles=list(profile["roles"]),
        cognito_groups=list(profile["groups"]),
        auth_mode="external_broker",
        # The broker record can contain many providers, service entitlements and
        # audit fields. Cookie sessions retain only the canonical binding used
        # below, its service child and a recipient proof when sharing is enabled.
        app_context={
            "canonical_user": {"canonical_user_id": subject},
            "tenant_ids": list(dict.fromkeys(tenants)),
            "recipient_identity": binding,
            "recipient_only": binding is not None and binding["recipient_only"],
        },
    )


def resolve_external_broker_principal(
    user: dict[str, Any], request: Request, *, staff_session=None
) -> SessionPrincipal:
    """Require the Dewey child exclusively on the browser staff path."""
    identity = project_broker_identity(user, request)
    if identity.app_context["recipient_only"]:
        if staff_session is not None:
            raise LoginError(
                "not_authorized", "A recipient cannot join a staff session", status_code=403
            )
    else:
        try:
            staff_session = StaffSession.for_subject(staff_session, identity.user_sub).model_dump()
        except StaffSessionEnded as exc:
            raise LoginError(
                "not_authorized", "A current Dewey staff session is required", status_code=403
            ) from exc
    return replace(identity, app_context={**identity.app_context, "staff_session": staff_session})


async def complete_external_broker_login(
    request: Request,
    config: WebSessionConfig,
    *,
    code: str | None,
    state: str | None,
) -> Response:
    settings: Settings = request.app.state.settings
    if settings.auth_mode != "external_broker":
        raise HTTPException(403, "External broker sign-in is disabled")
    attempt = load_broker_attempt(request, settings, state)
    if attempt is None:
        return RedirectResponse(
            url="/auth/error?reason=invalid_state",
            status_code=status.HTTP_303_SEE_OTHER,
            headers=_AUTH_HEADERS,
        )
    previous_user = load_session_principal(request)
    try:
        if not code or len(request.query_params.getlist("code")) > 1:
            raise LoginError("missing_code", "Expected one handoff code", status_code=401)
        if (
            not attempt.recipient
            and (
                getattr(request.state, "public_recipient", False)
                or "pending_staff_logout" in request.session
            )
        ) or (
            previous_user is not None
            and bool(previous_user.app_context.get("recipient_only")) != attempt.recipient
        ):
            raise LoginError("not_authorized", "Sign-in intent has changed", status_code=403)
        payload = await exchange_external_broker_handoff(settings=settings, code=code)
        user = payload.get("user")
        if not isinstance(user, dict):
            raise LoginError(
                "auth_error",
                "External broker handoff response omitted user",
                status_code=status.HTTP_401_UNAUTHORIZED,
                redirect_to_error=True,
            )
        binding = payload.get("recipient_identity")
        if (
            payload.get("access_purpose") is not None
            or payload.get("buyer_identity") is not None
            or attempt.recipient
            != (isinstance(binding, dict) and binding.get("recipient_only") is True)
        ):
            raise LoginError(
                "not_authorized",
                "Handoff does not match the requested sign-in",
                status_code=401,
                redirect_to_error=True,
            )
        principal = resolve_external_broker_principal(
            {**user, "recipient_identity": binding},
            request,
            staff_session=payload.get("staff_session"),
        )
        if previous_user is not None and previous_user.user_sub != principal.user_sub:
            raise LoginError(
                "not_authorized", "Sign out before switching accounts", status_code=403
            )
        response = RedirectResponse(attempt.destination, status_code=303, headers=_AUTH_HEADERS)
        child = principal.app_context["staff_session"]
        await run_in_threadpool(
            issue_browser_session,
            request,
            response,
            principal,
            previous_user=None,
            valid_until=child["expires_at"] if child else None,
        )
        # A failed handoff or an unissuable cookie must not revoke a working preview.
        if previous_user is not None:
            from dewey_service.preview_sessions import revoke_session_binding

            await run_in_threadpool(revoke_session_binding, request, user=previous_user)
    except LoginError as exc:
        response = RedirectResponse(
            url=f"/auth/error?reason={exc.reason}",
            status_code=status.HTTP_303_SEE_OTHER,
            headers=_AUTH_HEADERS,
        )
    except HTTPException as exc:
        response = access_error_response(
            request, exc.detail, status_code=exc.status_code, headers=_AUTH_HEADERS
        )
    if attempt.recipient and (
        response.status_code >= 400
        or response.headers.get("location", "").startswith("/auth/error?")
    ):
        await run_in_threadpool(
            request.app.state.service.record_share_signin_failure, attempt.destination
        )
    finish_broker_attempt(response, settings, attempt)
    return response


def clear_browser_identity(request: Request) -> None:
    """Retire the local preview and principal without canceling a pending sign-in."""
    from dewey_service.preview_sessions import revoke_session_binding

    revoke_session_binding(request)
    clear_session_principal(request)


def clear_ui_session(request: Request) -> None:
    clear_browser_identity(request)
    request.session.pop("direct_binding", None)


def resolve_operator_principal(evidence: VerifiedLogin, request: Request) -> SessionProfile:
    claims = evidence.identity.claims
    email = str(claims.get("email") or claims.get("preferred_username") or "").strip().lower()
    sub = str(claims.get("sub") or "").strip()
    name = str(claims.get("name") or claims.get("given_name") or "").strip() or None
    if not email or not sub:
        raise LoginError(
            "auth_error",
            "Cognito response missing required claims",
            status_code=401,
        )

    groups = claims.get("cognito:groups") or []
    if not isinstance(groups, (tuple, list)):
        groups = []

    settings: Settings = request.app.state.settings
    _require_allowed_cognito_email_domain(settings, email)
    profile = normalize_session_profile(
        email=email,
        sub=sub,
        groups=list(groups),
        group_role_map=settings.cognito_group_role_map,
    )
    if not profile["roles"]:
        raise AccessDenied("An assigned Dewey role is required")
    person = SessionPrincipal(
        user_sub=profile["sub"],
        email=profile["email"],
        name=name,
        roles=list(profile["roles"]),
        cognito_groups=list(profile["groups"]),
        auth_mode="cognito",
        app_context={
            "verified_email": claims.get("email_verified") is True and claims.get("email") == email
        },
    )
    return SessionProfile(
        subject=Subject(evidence.identity.issuer, evidence.identity.subject),
        context={"principal": asdict(person)},
        valid_until=evidence.identity.expires_at,
    )


def require_api_auth(settings: Settings):
    bearer = HTTPBearer(auto_error=False)

    def _require_api_auth(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> str:
        if credentials is None:
            set_current_authenticated_user_email(None)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        token = str(credentials.credentials or "").strip()
        registry_actor = getattr(request.state, "registry_principal", None)
        if getattr(registry_actor, "owy_scope", None) is not None:
            # RegistryPrincipalMiddleware admits these credentials only on their exact routes.
            set_current_authenticated_user_email(None)
            return token
        if token not in settings.api_tokens() and not (
            registry_actor and token.startswith("dewey_user_")
        ):
            set_current_authenticated_user_email(None)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        read_post = request.method == "POST" and request.url.path in {
            "/api/v1/resolve/artifact",
            "/api/v1/resolve/artifact-set",
            "/api/search/v2/query",
            "/api/search/v2/export",
        }
        if (
            registry_actor is not None
            and not registry_actor.writable
            and request.method not in {"GET", "HEAD"}
            and not read_post
        ):
            raise HTTPException(403, "Dewey write permission is required")
        set_current_authenticated_user_email(registry_actor.email if registry_actor else None)
        return token

    return _require_api_auth


def _load_ui_profile(request: Request) -> dict[str, Any] | None:
    principal = load_session_principal(request)
    if principal is not None:
        settings: Settings = request.app.state.settings
        if settings.share_session_generation:
            from dewey_service.preview_sessions import current_session_binding

            try:
                current_session_binding(request, request.app.state.service)
            except HTTPException as exc:
                if exc.status_code != 401:
                    raise
                clear_session_principal(request)
                request.state.cognito_auth_reason = "session_expired"
                set_current_authenticated_user_email(None)
                return None
        request.state.auth_mode = principal.auth_mode
        if principal.auth_mode == "external_broker":
            canonical = principal.app_context.get("canonical_user", {}).get("canonical_user_id")
            if not canonical or canonical != principal.user_sub:
                raise StaffSessionEnded()
            # Handlers may also require this profile after registry admission. A successful
            # lookup is scoped to this exact signed principal and this request only.
            if (
                principal.app_context.get("recipient_only") is not True
                and getattr(request.state, "verified_dewey_staff", None) is not principal
            ):
                require_staff_session(
                    settings, principal.app_context.get("staff_session"), subject=canonical
                )
                request.state.verified_dewey_staff = principal
        profile = normalize_session_profile(
            email=principal.email,
            sub=principal.user_sub,
            groups=principal.cognito_groups,
            group_role_map=settings.cognito_group_role_map,
        )
        if principal.auth_mode == "external_broker":
            profile["tenant_ids"] = principal.app_context["tenant_ids"]
        if principal.auth_mode == "cognito":
            profile["email_verified"] = principal.app_context.get("verified_email") is True
        binding = principal.app_context.get("recipient_identity")
        if isinstance(binding, dict):
            profile.update(
                {
                    "identity_grant_id": binding.get("grant_id", ""),
                    "identity_revision": binding.get("revision", 0),
                    "identity_expires_at": binding.get("expires_at", ""),
                    "email_verified": binding.get("email_verified") is True,
                    "recipient_only": binding["recipient_only"],
                }
            )
        email = str(profile.get("email") or "").strip().lower()
        if not email:
            set_current_authenticated_user_email(None)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authenticated Dewey user email is required",
            )
        set_current_authenticated_user_email(email)
        request.state.authorized_by_email = email
        return profile

    return None


def has_ui_session(request: Request) -> bool:
    """Return whether the current browser request has a usable Dewey UI session."""
    try:
        return _load_ui_profile(request) is not None
    except HTTPException:
        return False


def require_ui_session(request: Request) -> dict[str, Any]:
    profile = _load_ui_profile(request)
    if profile is None:
        set_current_authenticated_user_email(None)
        store = getattr(request.app.state, "observability", None)
        if store is not None:
            store.record_auth_event(
                status="denied",
                mode="anonymous",
                detail="ui_session",
                service_principal=False,
            )
        detail = (
            "Session expired"
            if getattr(request.state, "cognito_auth_reason", None) == "session_expired"
            else "Login required"
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)

    store = getattr(request.app.state, "observability", None)
    if store is not None:
        store.record_auth_event(
            status="ok",
            mode=str(getattr(request.state, "auth_mode", "cognito") or "cognito"),
            detail="ui_session",
            service_principal=False,
        )
    return profile


def require_ui_admin_session(request: Request) -> dict[str, Any]:
    profile = require_ui_session(request)
    if not profile_has_role(profile, Role.ADMIN):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )
    return profile


def build_session_profile(
    *,
    settings: Settings,
    email: str,
    sub: str,
    groups: list[str] | tuple[str, ...] | None,
) -> dict[str, Any]:
    return normalize_session_profile(
        email=email,
        sub=sub,
        groups=groups,
        group_role_map=settings.cognito_group_role_map,
    )


def require_observability_access(settings: Settings):
    bearer = HTTPBearer(auto_error=False)

    def _require_observability_access(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> dict[str, Any]:
        profile = _load_ui_profile(request)
        if isinstance(profile, dict):
            auth_mode = str(getattr(request.state, "auth_mode", "cognito") or "cognito")
            store = getattr(request.app.state, "observability", None)
            if store is not None:
                store.record_auth_event(
                    status="ok",
                    mode=auth_mode,
                    detail="session",
                    service_principal=False,
                )
            return {"auth_mode": auth_mode, "service_principal": False, "profile": profile}

        set_current_authenticated_user_email(None)
        if credentials is not None:
            token = str(credentials.credentials or "").strip()
            if is_ai_agent_token(token):
                try:
                    grant = validate_ai_agent_request(request, token)
                except AgentTokenError as exc:
                    raise HTTPException(
                        status_code=exc.status_code,
                        detail=exc.detail,
                        headers={"WWW-Authenticate": "Bearer"}
                        if exc.status_code == status.HTTP_401_UNAUTHORIZED
                        else None,
                    ) from exc
                return {
                    "auth_mode": "ai_agent_token",
                    "service_principal": False,
                    "ai_agent": {
                        "agent_id": grant.agent_id,
                        "token_id": grant.token_id,
                        "authorized_by_email": grant.issued_by_email,
                        "endpoint_id": grant.endpoint_id,
                        "expires_at": grant.expires_at,
                    },
                    "profile": {
                        "email": grant.issued_by_email,
                        "sub": f"ai-agent:{grant.agent_id}",
                        "roles": ["dewey-readonly"],
                        "groups": ["ai-agent"],
                    },
                }
            if token in settings.api_tokens():
                set_current_authenticated_user_email(None)
                store = getattr(request.app.state, "observability", None)
                if store is not None:
                    store.record_auth_event(
                        status="ok",
                        mode="service_token",
                        detail="bearer",
                        service_principal=True,
                    )
                request.state.auth_mode = "service_token"
                return {"auth_mode": "service_token", "service_principal": True}

        set_current_authenticated_user_email(None)
        store = getattr(request.app.state, "observability", None)
        if store is not None:
            store.record_auth_event(
                status="denied",
                mode="anonymous",
                detail="observability",
                service_principal=False,
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return _require_observability_access


def require_session_or_api_auth(settings: Settings):
    bearer = HTTPBearer(auto_error=False)

    def _require_session_or_api_auth(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> dict[str, Any]:
        registry_actor = getattr(request.state, "registry_principal", None)
        if registry_actor is not None and not registry_actor.service:
            return {
                "auth_mode": "registry",
                "service_principal": False,
                "profile": {
                    "email": registry_actor.email,
                    "sub": registry_actor.subject,
                    "roles": list(registry_actor.roles),
                    "groups": list(registry_actor.groups),
                },
            }
        profile = _load_ui_profile(request)
        if isinstance(profile, dict):
            auth_mode = str(getattr(request.state, "auth_mode", "cognito") or "cognito")
            store = getattr(request.app.state, "observability", None)
            if store is not None:
                store.record_auth_event(
                    status="ok",
                    mode=auth_mode,
                    detail="session_or_bearer",
                    service_principal=False,
                )
            return {"auth_mode": auth_mode, "service_principal": False, "profile": profile}

        set_current_authenticated_user_email(None)
        if credentials is not None:
            token = str(credentials.credentials or "").strip()
            if token in settings.api_tokens():
                set_current_authenticated_user_email(None)
                store = getattr(request.app.state, "observability", None)
                if store is not None:
                    store.record_auth_event(
                        status="ok",
                        mode="service_token",
                        detail="session_or_bearer",
                        service_principal=True,
                    )
                request.state.auth_mode = "service_token"
                return {"auth_mode": "service_token", "service_principal": True}

        set_current_authenticated_user_email(None)
        store = getattr(request.app.state, "observability", None)
        if store is not None:
            store.record_auth_event(
                status="denied",
                mode="anonymous",
                detail="session_or_bearer",
                service_principal=False,
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Login or bearer token required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return _require_session_or_api_auth
