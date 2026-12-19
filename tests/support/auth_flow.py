"""Exercise Cognito 4 PKCE and a verified provider boundary in local route tests."""

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse


def complete_direct(monkeypatch, client, email, sub, name, groups):
    from daylily_auth_cognito.browser import Cognito
    from daylily_auth_cognito.runtime import VerifiedIdentity, VerifiedLogin

    from dewey_service.audit import human_issuer

    settings = client.app.state.settings
    login = client.get("/auth/login", follow_redirects=False)
    params = parse_qs(urlparse(login.headers["location"]).query)
    claims = {
        "email": email,
        "email_verified": True,
        "sub": sub,
        "name": name,
        "cognito:groups": groups,
        "nonce": params["nonce"][0],
    }
    expiry = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp())
    identity = VerifiedIdentity(
        human_issuer(settings), sub, settings.cognito_app_client_id, expiry, claims
    )
    monkeypatch.setattr(
        Cognito, "_redeem", lambda self, fields: {"id_token": "id", "access_token": "access"}
    )
    monkeypatch.setattr(
        Cognito, "_verify", lambda self, token, access: VerifiedLogin(identity, None)
    )
    return client.get(
        "/auth/callback",
        params={"code": "code-1", "state": params["state"][0]},
        follow_redirects=False,
    )
