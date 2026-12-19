"""Dewey's child of a staff browser session owned by DAYLILY Login."""

from __future__ import annotations

from time import time
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from dewey_service.recipient_identity import registered_request


class StaffSessionEnded(HTTPException):
    """A stale local binding or an explicit end-of-session result from Login."""

    def __init__(self):
        super().__init__(401, "staff_session_ended")


class StaffSession(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    child_id: str = Field(min_length=1, max_length=128)
    subject: str = Field(min_length=1, max_length=512)
    service: Literal["dewey"]
    expires_at: int = Field(gt=0)

    @classmethod
    def for_subject(cls, value, subject: str) -> StaffSession:
        try:
            child = cls.model_validate(value)
        except ValidationError as exc:
            raise StaffSessionEnded() from exc
        if (
            child.subject != subject
            or child.subject.strip() != child.subject
            or child.child_id.strip() != child.child_id
            or child.expires_at <= time()
        ):
            raise StaffSessionEnded()
        return child


def _operate(
    settings, child: StaffSession, action: Literal["introspect", "revoke", "hipaa_permission"]
) -> dict:
    response = registered_request(
        settings,
        "external_broker_handoff_exchange_url",
        {"session": {"action": action, "child_id": child.child_id, "subject": child.subject}},
    )
    return login_response(response)


def login_response(response) -> dict:
    try:
        result = response.json()
    except ValueError as exc:
        raise HTTPException(503, "Invalid Login session response") from exc
    if not isinstance(result, dict):
        raise HTTPException(503, "Invalid Login session response")
    if response.status_code == 401 and result.get("detail") == "staff_session_ended":
        raise StaffSessionEnded()
    if response.status_code == 403 and result.get("detail") == "staff_access_denied":
        raise HTTPException(403, "staff_access_denied")
    if response.status_code != 200:
        # Rejection of the service credential is not an end to the user's session.
        raise HTTPException(503, "Login could not establish the Dewey session status")
    return result


def require_staff_session(settings, value, *, subject: str, hipaa: bool = False) -> dict:
    child = StaffSession.for_subject(value, subject)
    result = _operate(settings, child, "hipaa_permission" if hipaa else "introspect")
    # Never adopt a replacement child or extend the deadline from an introspection.
    try:
        active = StaffSession.model_validate(result.get("staff_session"))
    except ValidationError as exc:
        raise HTTPException(503, "Invalid Login staff session") from exc
    if active != child:
        raise HTTPException(503, "Login returned a different staff session")
    return result


def revoke_staff_session(settings, value, *, subject: str) -> None:
    try:
        child = StaffSession.for_subject(value, subject)
        result = _operate(settings, child, "revoke")
    except StaffSessionEnded:
        # A retired or pre-cutover cookie has no live child to revoke.
        return
    if result.get("status") != "revoked" or result.get("child_id") != child.child_id:
        raise HTTPException(503, "Login did not confirm Dewey session revocation")
