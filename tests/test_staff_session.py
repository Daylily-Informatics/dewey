"""Dewey only trusts a current child for this precise Login subject and service."""

from time import time

import pytest
from fastapi import HTTPException

from dewey_service.staff_session import (
    StaffSessionEnded,
    require_staff_session,
    revoke_staff_session,
)
from tests.test_recipient_client_boundaries import settings, transport

EXCHANGE = "https://login.example.test/auth/handoff/consume"
SUBJECT = "fixture-user"


def child(**changes):
    return {
        "child_id": "fixture-child",
        "service": "dewey",
        "subject": SUBJECT,
        "expires_at": int(time()) + 1800,
        **changes,
    }


@pytest.mark.parametrize(
    "value",
    [
        None,
        {},
        child(subject="another-user"),
        child(service="atlas"),
        child(child_id=""),
        child(expires_at=1),
        child(expires_at="12345678900"),
    ],
)
def test_pre_cutover_expired_and_invalid_cookies_do_not_request_a_new_child(value):
    with pytest.raises(StaffSessionEnded):
        require_staff_session(None, value, subject=SUBJECT)


@pytest.mark.parametrize("operation", ["introspect", "revoke"])
def test_login_request_is_service_authenticated_and_bound_to_one_child(monkeypatch, operation):
    session = child()
    response = (
        {"staff_session": session}
        if operation == "introspect"
        else {"child_id": session["child_id"], "status": "revoked"}
    )
    calls = transport(monkeypatch, result=response)
    check = require_staff_session if operation == "introspect" else revoke_staff_session
    check(settings(external_broker_handoff_exchange_url=EXCHANGE), session, subject=SUBJECT)
    ((url, sent),) = calls
    assert url == EXCHANGE
    assert sent["headers"]["Authorization"] == "Bearer fixture-service-credential"
    assert sent["headers"]["X-DAYLILY-Service-ID"] == "dewey"
    assert sent["json"] == {
        "session": {"action": operation, "child_id": session["child_id"], "subject": SUBJECT}
    }


@pytest.mark.parametrize(
    "code,result,expected",
    [
        (401, {"detail": "staff_session_ended"}, 401),
        (403, {"detail": "staff_access_denied"}, 403),
        (401, {"detail": "service_unauthorized"}, 503),
        (403, {"detail": "staff_session_ended"}, 503),
        (503, {"detail": "unavailable"}, 503),
        (200, {"staff_session": child(child_id="different")}, 503),
        (200, {"staff_session": child(service="atlas")}, 503),
        (200, {"staff_session": child(subject="another-user")}, 503),
        (200, {}, 503),
    ],
)
def test_login_errors_preserve_staff_expiry_denial_and_unavailability(
    monkeypatch, code, result, expected
):
    transport(monkeypatch, status=code, result=result)
    config = settings(external_broker_handoff_exchange_url=EXCHANGE)
    with pytest.raises(HTTPException) as failure:
        require_staff_session(config, child(), subject=SUBJECT)
    assert failure.value.status_code == expected
    assert isinstance(failure.value, StaffSessionEnded) is (expected == 401)


def test_a_different_child_revocation_is_unconfirmed(monkeypatch):
    transport(monkeypatch, result={"child_id": "different", "status": "revoked"})
    config = settings(external_broker_handoff_exchange_url=EXCHANGE)
    with pytest.raises(HTTPException) as failure:
        revoke_staff_session(config, child(), subject=SUBJECT)
    assert failure.value.status_code == 503


def test_protected_session_checks_live_child_and_canonical_subject(monkeypatch):
    from dewey_service import atlas_session_records as records
    from dewey_service.registry_access import Principal

    session = child()
    actor = Principal(
        subject=SUBJECT, email="workforce@staff.example.invalid", email_verified=True, internal=True
    )
    decision = {"staff_session": session, "subject": SUBJECT, "hipaa": True}
    calls = transport(monkeypatch, result=decision)
    config = settings(external_broker_handoff_exchange_url=EXCHANGE)

    def check():
        return require_staff_session(config, session, subject=SUBJECT, hipaa=True)

    with records.permission_request(actor, check):
        records.require_permission(actor)
        records.require_permission(actor)
    assert len(calls) == 1
    assert calls[0][1]["json"]["session"] == {
        "action": "hipaa_permission",
        "child_id": session["child_id"],
        "subject": SUBJECT,
    }
    decision["hipaa"] = False
    with records.permission_request(actor, check), pytest.raises(HTTPException) as denied:
        records.require_permission(actor)
    assert denied.value.status_code == 403 and len(calls) == 2
