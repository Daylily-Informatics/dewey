"""Private Login recipient credential contract. No OAuth credentials leave Login."""

from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi import HTTPException


class IdentityRequestRejected(HTTPException):
    """Keep the broker result available without changing recipient API errors."""

    def __init__(self, broker_status: int):
        self.broker_status = broker_status
        super().__init__(401, "Recipient identity is revoked, changed or expired; sign in again")


def close_recipient_client(settings):
    with settings._recipient_http_lock:
        if settings._recipient_http_client is not None:
            settings._recipient_http_client.close()
            settings._recipient_http_client = None


def _client(settings):
    with settings._recipient_http_lock:
        if settings._recipient_http_client is None:
            settings._recipient_http_client = httpx.Client(
                timeout=10,
                follow_redirects=False,
                verify=settings.external_broker_ca_bundle or True,
            )
        return settings._recipient_http_client


def registered_request(settings, field, body, *, method="POST", path=None, extra_headers=None):
    """Send a registered Dewey request to Login without any browser credentials."""
    endpoint = str(getattr(settings, field, "") or "").strip()
    if path and endpoint:
        endpoint = urljoin(endpoint, path)
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or not settings.external_broker_service_token
        or settings.external_broker_service_id != "dewey"
    ):
        raise HTTPException(503, "Registered Dewey Login endpoint is not configured")
    try:
        client = _client(settings)
        request = client.build_request(
            method,
            endpoint,
            json=body,
            headers={
                "Authorization": "Bearer " + settings.external_broker_service_token,
                "X-DAYLILY-Service-ID": "dewey",
                **(extra_headers or {}),
            },
        )
        # These are independent service-authenticated identity checks. Never
        # carry a previous recipient's broker cookie into another request.
        request.headers.pop("cookie", None)
        return client.send(request)
    except httpx.HTTPError as exc:
        raise HTTPException(503, "Login is unavailable") from exc


def _request(settings, field, body, *, method="POST", path=None, extra_headers=None):
    response = registered_request(
        settings, field, body, method=method, path=path, extra_headers=extra_headers
    )
    if response.status_code in (400, 401, 403, 404, 409, 422):
        raise IdentityRequestRejected(response.status_code)
    if response.status_code != 200:
        raise HTTPException(503, "Current recipient identity is unavailable")
    try:
        result = response.json()
    except ValueError as exc:
        raise HTTPException(503, "Recipient identity response is invalid") from exc
    if not isinstance(result, dict):
        raise HTTPException(503, "Recipient identity response is invalid")
    return result


def _binding(result):
    try:
        expiry = datetime.fromisoformat(result["expires_at"])
        valid = (
            result["email_verified"] is True
            and result["active"] is True
            and result["audience"] == "dewey"
            and result["kind"] in {"browser", "personal"}
            and isinstance(result["recipient_only"], bool)
            and isinstance(result["revision"], int)
            and result["revision"] > 0
            and bool(result["grant_id"])
            and bool(result["canonical_user_id"])
            and bool(result["provider_subject"])
            and "@" in result["email"]
            and result["email"] == result["email"].strip().lower()
            and expiry.tzinfo is not None
            and expiry > datetime.now(timezone.utc)
        )
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise HTTPException(401, "Verified active recipient identity is required")
    return result


def recipient_font_size(settings, actor, *, new_offset: int | None = None) -> int:
    if (
        actor.service
        or actor.token_euid
        or not actor.email_verified
        or not actor.identity_grant_id
        or actor.identity_revision < 1
    ):
        raise HTTPException(403, "Sign in as the recipient to manage text size")
    result = _request(
        settings,
        "external_broker_identity_url",
        None if new_offset is None else {"font_size_offset_px": new_offset},
        method="GET" if new_offset is None else "PUT",
        path="/api/v1/dewey/recipient/preferences",
        extra_headers={
            "X-DAYLILY-Recipient-Grant": actor.identity_grant_id,
            "X-DAYLILY-Recipient-Revision": str(actor.identity_revision),
        },
    )
    offset = result["preferences"]["font_size_offset_px"]
    if type(offset) is not int:
        raise HTTPException(502, "Login returned an invalid font size")
    return offset


def verify_recipient_binding(settings, *, grant_id: str, revision: int) -> dict:
    if not grant_id or not isinstance(revision, int) or revision < 1:
        raise HTTPException(401, "Verified recipient identity is required; sign in again")
    result = _binding(
        _request(
            settings, "external_broker_identity_url", {"grant_id": grant_id, "revision": revision}
        )
    )
    if result["grant_id"] != grant_id or result["revision"] != revision:
        raise HTTPException(401, "Recipient identity binding changed; sign in again")
    return result


def verify_browser_binding(settings, *, grant_id: str, revision: int, recipient_only: bool) -> dict:
    """Preserve recipient errors without misclassifying a live staff session."""
    try:
        return verify_recipient_binding(settings, grant_id=grant_id, revision=revision)
    except HTTPException as exc:
        if recipient_only or exc.status_code != 401:
            raise
        # A rejected recipient grant can't establish that a staff child ended.
        denied = isinstance(exc, IdentityRequestRejected) and exc.broker_status == 403
        raise HTTPException(
            403 if denied else 503, "Login could not verify access to Dewey."
        ) from exc


def mint_personal_identity(settings, *, grant_id: str, revision: int, lifetime_days: int) -> dict:
    result = _binding(
        _request(
            settings,
            "external_broker_identity_mint_url",
            {"grant_id": grant_id, "revision": revision, "lifetime_days": lifetime_days},
        )
    )
    if result["kind"] != "personal":
        raise HTTPException(503, "Login did not issue a personal recipient credential")
    return result


def revoke_recipient_identity(settings, *, grant_id: str, revision: int) -> dict:
    result = _request(
        settings,
        "external_broker_identity_revoke_url",
        {"grant_id": grant_id, "revision": revision},
    )
    if result.get("grant_id") != grant_id or result.get("status") != "revoked":
        raise HTTPException(503, "Recipient credential revocation is unconfirmed")
    return result
