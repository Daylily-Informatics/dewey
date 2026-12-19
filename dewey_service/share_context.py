"""Request-local, verified ingress and identity for managed sharing."""

from __future__ import annotations

import hashlib
import hmac
import re
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import HTTPException

_CONTEXT: ContextVar[dict | None] = ContextVar("dewey_share_context", default=None)


def current_share_audit_context() -> dict:
    value = _CONTEXT.get() or {}
    return {
        key: value[key]
        for key in (
            "request_id",
            "trusted_tailnet",
            "trusted_atlas_workload",
            "public_recipient",
            "managed_origin",
        )
        if key in value
    }


def share_context_available() -> bool:
    value = _CONTEXT.get()
    from dewey_service.registry_access import current_principal

    actor = current_principal()
    from dewey_service.atlas_commercial_delivery import current_grant
    from dewey_service.qeo_source import current_target

    qeo_source = bool(current_target())
    delivery = current_grant()
    verified_person = bool(actor and actor.email and actor.email_verified and not actor.service)
    commercial = bool(
        delivery and actor and actor.service and actor.subject == delivery[0].subject()
    )
    return bool(
        value
        and value.get("managed_origin") is True
        and actor
        and actor.subject
        and (
            (
                (value.get("trusted_tailnet") is True or value.get("public_recipient") is True)
                and (qeo_source or verified_person)
            )
            or (
                commercial
                and not value.get("public_recipient")
                and (value.get("trusted_tailnet") or value.get("trusted_atlas_workload"))
            )
        )
    )


def require_share_context() -> dict:
    if not share_context_available():
        raise HTTPException(
            403, "Managed sharing requires verified ingress and a current verified-email identity"
        )
    from dewey_service.registry_access import principal

    actor = principal()
    return {
        **dict(_CONTEXT.get()),
        "identity_verified": True,
        "subject": actor.subject,
        "email": actor.email,
    }


@contextmanager
def share_context_context(value: dict):
    token = _CONTEXT.set(dict(value))
    try:
        yield
    finally:
        _CONTEXT.reset(token)


def require_trusted_tailnet(request) -> None:
    """Accept only an assertion from the configured private proxy transport.

    The proxy MUST remove the client-supplied assertion and set its configured
    secret only on its Tailscale-bound listener. Uvicorn must not rewrite the
    transport peer using forwarded headers. No IP/Host header proves ingress.
    """
    settings = request.app.state.settings
    peer = request.scope.get("client")
    configured_peer = settings.share_trusted_proxy_peer
    expected = settings.share_ingress_assertion
    values = request.headers.getlist(settings.share_ingress_assertion_header)
    if (
        not configured_peer
        or not expected
        or not peer
        or peer[0] != configured_peer
        or len(values) != 1
        or not hmac.compare_digest(values[0].encode("latin-1"), expected.encode("utf-8"))
    ):
        raise HTTPException(403, "Trusted Tailscale ingress is required")


def require_share_ingress(request) -> None:
    """Recipient transport may be private or the explicitly asserted public gateway."""
    if not (
        getattr(request.state, "trusted_tailnet", False)
        or getattr(request.state, "public_recipient", False)
    ):
        raise HTTPException(403, "Verified sharing ingress is required")


class ManagedShareIngressMiddleware:
    """Pure ASGI context; principal resolution can safely run inside it."""

    def __init__(self, app, *, settings):
        self.app, self.settings = app, settings

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        peer = scope.get("client")
        header = self.settings.share_ingress_assertion_header.lower().encode("ascii")
        values = [value for name, value in scope.get("headers", ()) if name.lower() == header]
        expected = self.settings.share_ingress_assertion
        trusted = bool(
            self.settings.share_trusted_proxy_peer
            and expected
            and peer
            and peer[0] == self.settings.share_trusted_proxy_peer
            and len(values) == 1
            and hmac.compare_digest(values[0], expected.encode("utf-8"))
        )
        public_header = self.settings.share_public_ingress_assertion_header.lower().encode("ascii")
        public_values = [
            value for name, value in scope.get("headers", ()) if name.lower() == public_header
        ]
        public_expected = self.settings.share_public_ingress_assertion
        public = bool(
            self.settings.share_trusted_proxy_peer
            and public_expected
            and peer
            and peer[0] == self.settings.share_trusted_proxy_peer
            and len(public_values) == 1
            and hmac.compare_digest(public_values[0], public_expected.encode("utf-8"))
        )
        # Conflicting assertions are invalid, never a privilege upgrade.
        if trusted and public:
            trusted = public = False
        from starlette.datastructures import Headers

        headers = Headers(scope=scope)
        authority, origin = headers.get("host", ""), headers.get("origin")
        application = self.settings.share_application_origin
        content = bool(
            re.fullmatch(
                r"pv-[0-9a-f]{32}\." + re.escape(self.settings.share_content_host_suffix), authority
            )
            and scope.get("path", "").startswith("/__dewey_preview/")
        )
        managed_origin = (
            authority == urlsplit(application).netloc and origin in {None, application}
        ) or (content and origin in {None, application, "https://" + authority})
        from dewey_service.atlas_commercial_delivery import is_delivery_route

        workload = False
        if (
            managed_origin
            and not public
            and expected
            and self.settings.share_trusted_proxy_peer
            and peer
            and peer[0] == self.settings.share_trusted_proxy_peer
            and is_delivery_route(scope.get("method"), scope.get("path", ""))
        ):
            proof = headers.getlist("x-dewey-atlas-workload-assertion")
            secret = hmac.new(
                expected.encode("ascii"),
                b"dewey.private-workload.atlas-commercial-deliveries/v1",
                hashlib.sha256,
            ).hexdigest()
            workload = len(proof) == 1 and hmac.compare_digest(
                proof[0].encode("latin-1"), secret.encode("ascii")
            )
        scope.setdefault("state", {})["trusted_atlas_workload"] = workload
        scope["state"]["trusted_tailnet"] = trusted
        scope["state"]["public_recipient"] = public
        with share_context_context(
            {
                "trusted_tailnet": trusted,
                "public_recipient": public,
                "trusted_atlas_workload": workload,
                "managed_origin": managed_origin,
                "request_id": str(uuid4()),
            }
        ):
            await self.app(scope, receive, send)
