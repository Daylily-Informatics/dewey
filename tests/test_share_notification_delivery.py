"""Notification operations tested with an isolated broker transport."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from fastapi import HTTPException

from tests.support.sharing_v12_fakes import READER, Harness, actor


@pytest.fixture
def notification(monkeypatch):
    h = Harness()
    share = h.share([h.artifact()], content_mode="www", report_entrypoint="summary file.html")
    recipient = {"recipient_type": "email", "recipient": READER.email}
    settings = SimpleNamespace(
        external_broker_callback_url="https://shares.invalid/callback",
        external_broker_service_token="fixture-token",
        external_broker_ca_bundle=None,
    )
    monkeypatch.setattr("dewey_service.settings.get_settings", lambda: settings)
    monkeypatch.setenv(
        "DAYLILY_AUTH_BROKER_SHARE_NOTIFICATION_URL", "https://broker.invalid/notify"
    )
    post = Mock()
    monkeypatch.setattr("dewey_service.services.share_notifications.requests.post", post)
    with actor():
        h.service._prepare_share_notifications(h.session, share, [recipient])
        assert len(h.service._notification_rows(h.session, share)) == 1
        yield h, share, post


def test_pending_intent_cancelled_when_grant_removed(notification):
    h, share, post = notification
    h.service._prepare_share_notifications(h.session, share, [])
    assert h.service._dispatch_share_notifications(share.euid)[0]["status"] == "cancelled"
    post.assert_not_called()


@pytest.mark.parametrize(
    "updates",
    [
        {"status": "disabled"},
        {"expires_at": "2001-01-01T00:00:00Z"},
        {"denied_emails": [READER.email]},
    ],
)
def test_current_policy_wins_over_old_intent(notification, updates):
    h, share, post = notification
    share.json_addl.update(updates)
    assert h.service._dispatch_share_notifications(share.euid)[0]["status"] == "cancelled"
    post.assert_not_called()


def test_delivery_requires_explicit_configuration_and_manager(notification, monkeypatch):
    h, share, post = notification
    monkeypatch.delenv("DAYLILY_AUTH_BROKER_SHARE_NOTIFICATION_URL")
    with actor(READER), pytest.raises(HTTPException, match="management"):
        h.service._dispatch_share_notifications(share.euid)
    item = h.service._dispatch_share_notifications(share.euid)[0]
    assert item["status"] == "pending" and "Explicit broker" in item["last_error"]
    post.assert_not_called()


def test_capture_acknowledges_only_linked_operation_and_earliest_deadline(notification):
    h, share, post = notification
    share.json_addl["expires_at"] = "2099-07-01T00:00:00Z"
    grant = h.service._share_grants(h.session, share)[0]
    grant.json_addl["expires_at"] = "2099-06-01T00:00:00Z"

    def capture(endpoint, *, json, **kwargs):
        assert endpoint == "https://broker.invalid/notify"
        assert json["recipient_email"] == READER.email
        assert json["expires_at"] == grant.json_addl["expires_at"]
        assert json["share_url"] == f"https://shares.invalid/fetch/{share.euid}/summary%20file.html"
        assert kwargs["allow_redirects"] is False
        pending = h.service._notification_rows(h.session, share)[0]
        assert pending.json_addl["status"] == "uncertain"
        assert pending.euid == json["notification_id"]
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "notification": {
                    "status": "captured",
                    "notification_id": pending.euid,
                    "delivery": "fixture",
                }
            },
        )

    post.side_effect = capture
    item = h.service._dispatch_share_notifications(share.euid)[0]
    assert item["status"] == "captured" and item["delivery"] == "fixture"
    assert h.service._dispatch_share_notifications(share.euid) == [item]
    post.assert_called_once()


@pytest.mark.parametrize(
    "outcome,status",
    [
        (requests.Timeout("disconnected"), "uncertain"),
        (SimpleNamespace(status_code=401, json=lambda: {}), "failed"),
        (SimpleNamespace(status_code=500, json=lambda: {}), "uncertain"),
        (
            SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "notification": {"notification_id": "different", "status": "accepted"}
                },
            ),
            "uncertain",
        ),
    ],
)
def test_ambiguous_dispatch_is_never_resent_automatically(notification, outcome, status):
    h, share, post = notification
    post.side_effect = [outcome]
    item = h.service._dispatch_share_notifications(share.euid)[0]
    assert item["status"] == status and item["completed_at"]
    assert h.service._dispatch_share_notifications(share.euid) == [item]
    post.assert_called_once()
