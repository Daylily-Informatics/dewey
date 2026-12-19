"""Dewey-owned sign-in transactions, identity projection and browser sessions."""

from __future__ import annotations

import base64
import hmac
import json
import re
import secrets
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from daylily_auth_cognito.browser import Cognito, Login, Transaction
from daylily_auth_cognito.errors import AccessDenied, InvalidCredentials
from daylily_auth_cognito.runtime import CognitoVerifier
from daylily_auth_cognito.sessions import SignedCookieSessions, Subject
from daylily_auth_cognito.web import Browser
from fastapi import Request, Response
from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.middleware.sessions import SessionMiddleware

from dewey_service.audit import human_issuer
from dewey_service.registry_access import OPERATION_TEMPLATE, Principal, principal_context

ATTEMPT_LIFETIME = 600
ATTEMPT_PREFIX = "__Host-dewey-attempt-"
LOGOUT_GENERATION = "__Host-dewey-logout-generation"


@dataclass(frozen=True)
class SessionPrincipal:
    user_sub: str
    email: str
    name: str | None
    roles: list[str]
    cognito_groups: list[str]
    auth_mode: str
    app_context: dict[str, Any]


@dataclass(frozen=True)
class WebSessionConfig:
    browser: Browser
    issuer: str
    server_instance_id: str
    session_max_age: int
    callback: str


def _key(settings, purpose: bytes) -> bytes:
    secret = settings.session_secret_key.encode()
    if not secret or settings.session_secret_key == "dewey-session-secret-change-me":
        raise ValueError("Dewey requires a configured application session signing secret")
    return hmac.digest(secret, b"dewey/browser/v4/" + purpose, "sha256")


class BrokerAttempt(BaseModel):
    """One tab's return path and sign-in intent, never an access credential."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    state: str
    destination: str
    recipient: bool


def _attempt_cookie(settings, state: str) -> str:
    digest = hmac.digest(_key(settings, b"attempt-name"), state.encode(), "sha256")
    return ATTEMPT_PREFIX + digest.hex()


def _attempt_signer(request: Request, settings) -> URLSafeTimedSerializer:
    # All simultaneous starts see the same generation. Only logout rotates it,
    # including for starts whose response is still in flight during logout.
    generation = request.cookies.get(LOGOUT_GENERATION, "")
    return URLSafeTimedSerializer(
        _key(settings, b"broker-attempt"),
        salt=f"dewey-attempt-v1:{settings.external_broker_callback_url}:{generation}",
    )


def save_broker_attempt(request: Request, response: Response, settings, attempt: BrokerAttempt):
    response.set_cookie(
        _attempt_cookie(settings, attempt.state),
        _attempt_signer(request, settings).dumps(attempt.model_dump()),
        max_age=ATTEMPT_LIFETIME,
        secure=True,
        httponly=True,
        samesite="lax",
    )


def load_broker_attempt(request: Request, settings, state: str | None) -> BrokerAttempt | None:
    if not state or len(request.query_params.getlist("state")) > 1:
        return None
    value = request.cookies.get(_attempt_cookie(settings, state))
    if not value:
        return None
    try:
        signed = _attempt_signer(request, settings).loads(value, max_age=ATTEMPT_LIFETIME)
        attempt = BrokerAttempt.model_validate(signed)
    except (BadData, ValidationError):
        return None
    return attempt if attempt.state == state else None


def finish_broker_attempt(response: Response, settings, attempt: BrokerAttempt):
    response.delete_cookie(
        _attempt_cookie(settings, attempt.state), secure=True, httponly=True, samesite="lax"
    )


def cancel_broker_attempts(request: Request, response: Response):
    for name in request.cookies:
        if re.fullmatch(ATTEMPT_PREFIX + "[0-9a-f]{64}", name):
            response.delete_cookie(name, secure=True, httponly=True, samesite="lax")
    response.set_cookie(
        LOGOUT_GENERATION, secrets.token_urlsafe(32), secure=True, httponly=True, samesite="lax"
    )


def build_web_session_config(*, settings, server_instance_id=None) -> WebSessionConfig:
    callback = (
        settings.external_broker_callback_url
        if settings.auth_mode == "external_broker"
        else settings.cognito_redirect_uri
    )
    url = urlsplit(callback)
    expected = (
        "/auth/daylily/callback" if settings.auth_mode == "external_broker" else "/auth/callback"
    )
    if (
        url.scheme != "https"
        or not url.hostname
        or url.path != expected
        or url.username
        or url.password
        or url.query
        or url.fragment
    ):
        raise ValueError(f"Dewey requires the registered HTTPS callback at {expected}")
    issuer = human_issuer(settings)
    lifetime = 3600 * 8
    sessions = SignedCookieSessions(
        signing_key=_key(settings, b"principal"),
        scope=f"dewey:{settings.auth_mode}:{issuer}:{callback}:{settings.share_session_generation}",
        lifetime=lifetime,
        absolute_lifetime=lifetime,
        context_fields=frozenset({"principal"}),
        authorize=lambda session: (
            session.identity.issuer == issuer
            and session.identity.subject == session.context["principal"]["user_sub"]
            and session.context["principal"]["auth_mode"] == settings.auth_mode
        ),
    )
    return WebSessionConfig(
        Browser(sessions=sessions, cookie="__Host-dewey_session"),
        issuer,
        server_instance_id or secrets.token_urlsafe(16),
        lifetime,
        callback,
    )


def configure_session_middleware(app, config):
    # Transient navigation, anti-forgery and retry data. Never an access credential.
    app.add_middleware(
        SessionMiddleware,
        secret_key=_key(app.state.settings, b"flow").hex(),
        session_cookie="__Host-dewey_flow",
        https_only=True,
        same_site="lax",
        max_age=600,
    )


def load_session_principal(request: Request) -> SessionPrincipal | None:
    if hasattr(request.state, "dewey_principal"):
        return request.state.dewey_principal
    config = request.app.state.web_session_config
    if not request.cookies.get(config.browser.cookie):
        return None
    try:
        session = config.browser.current(request)
    except (InvalidCredentials, AccessDenied):
        request.state.cognito_auth_reason = "session_expired"
        request.state.dewey_principal = None
        return None
    principal = SessionPrincipal(**session.context["principal"])
    request.state.dewey_principal = principal
    return principal


def clear_session_principal(request):
    request.state.dewey_principal = None


def issue_browser_session(request, response, principal, *, previous_user, valid_until=None):
    from dewey_service.preview_sessions import establish_session_binding

    config = request.app.state.web_session_config
    principal = establish_session_binding(
        request, config, user=principal, previous_user=previous_user
    )
    config.browser.establish(
        request,
        response,
        Subject(config.issuer, principal.user_sub),
        context={"principal": asdict(principal)},
        valid_until=valid_until,
    )
    request.state.dewey_principal = principal


class LoginTransactions:
    """Shared, one-use PKCE transactions for direct Cognito sign-in only."""

    def __init__(self, service, settings):
        self.backend = service.backend
        self.cipher = Fernet(base64.urlsafe_b64encode(_key(settings, b"pkce")))
        self.actor = Principal(subject="dewey:browser-login", service=True)

    def put(self, key, transaction):
        encrypted = self.cipher.encrypt(json.dumps(asdict(transaction)).encode()).decode()
        with principal_context(self.actor), self.backend.session_scope(commit=True) as session:
            self.backend.create_instance(
                session,
                template_code=OPERATION_TEMPLATE,
                name="Direct login transaction",
                json_addl={
                    "operation": "direct_login",
                    "transaction_key": key,
                    "expires_at": transaction.expires_at,
                    "sealed": encrypted,
                },
            )

    def take(self, key):
        from dewey_service.tapdb_backend import normalize_instance_payload

        with principal_context(self.actor), self.backend.session_scope(commit=True) as session:
            row = self.backend.find_by_json_field(
                session,
                template_code=OPERATION_TEMPLATE,
                field="transaction_key",
                value=key,
                for_update=True,
            )
            if row is None:
                return None
            data = normalize_instance_payload(row)
            if data.get("operation") != "direct_login" or not data.get("sealed"):
                return None
            self.backend.update_instance_json(session, row, {"sealed": None, "status": "consumed"})
            values = json.loads(self.cipher.decrypt(data["sealed"].encode()))
            for field in ("scopes", "provider"):
                values[field] = tuple(values[field])
            return Transaction(**values)


def direct_login(request, resolve):
    settings = request.app.state.settings
    if settings.auth_mode != "cognito":
        raise InvalidCredentials("Direct Cognito sign-in is disabled")
    provider = Cognito(
        verifier=CognitoVerifier(
            region=settings.cognito_region,
            user_pool_id=settings.cognito_user_pool_id,
            client_id=settings.cognito_app_client_id,
        ),
        domain=settings.cognito_domain,
        client_secret=settings.cognito_app_client_secret or None,
    )
    return Login(
        name="dewey",
        provider=provider,
        callback_url=settings.cognito_redirect_uri,
        transactions=LoginTransactions(request.app.state.service, settings),
        lifetime=600,
        scopes=("openid", "email", "profile"),
        resolve=resolve,
    )
