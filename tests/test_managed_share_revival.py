"""A new access package must be tied to the reauthorized share generation."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from starlette.datastructures import QueryParams

from dewey_service.services.share_expiry import (
    lifetime_policy,
    normalize_lifetime,
    validate_access_package,
    validate_activation_generation,
)
from dewey_service.services.share_policy import UNSET
from tests.support.sharing_v12_fakes import OWNER, READER, Harness, actor, row


@pytest.fixture
def inactive():
    h = Harness()
    member = h.artifact()
    h.query_rows = [member]
    share = h.share([member])
    share.json_addl["status"] = "revoked"
    [grant] = h.service._share_grants(h.session, share)
    kwargs = dict(
        policy_revision=1,
        expires_at=(datetime.now(UTC) + timedelta(days=6)).isoformat(),
        grant_euids=[grant.euid],
        reason="Recipient access reviewed",
    )
    return h, share, grant, kwargs


def test_revive_requires_new_policy_and_invalidates_old_alias_notification_and_preview(inactive):
    h, share, grant, kwargs = inactive
    alias = h.add(row("share_alias", "share-alias", slug="scope", status="active"))
    h.link(h.session, parent=alias, child=share, relationship_type="share_alias_target")

    def operation(name, status):
        item = h.add(row("storage_operation", name, operation=name, status=status))
        h.link(h.session, parent=share, child=item, relationship_type="has_storage_operation")
        return item

    notification = operation("share_notification", "pending")
    context = operation("isolated_report_context", "active")
    with actor():
        revived = h.service.revive_share(share.euid, **kwargs)
    assert revived["activation_generation"] == 1
    assert revived["policy_revision"] == 2 and revived["status"] == "active"
    assert grant.json_addl["status"] == "superseded"
    assert alias.json_addl["status"] == "retired"
    assert notification.json_addl["status"] == "cancelled"
    assert context.json_addl["status"] == "revoked"
    assert h.related(share, "share_event", "share_event")[-1].json_addl["event_type"] == "revived"
    with pytest.raises(HTTPException, match="revived"):
        validate_activation_generation({"share_activation_generation": 0}, revived)
    validate_activation_generation({"share_activation_generation": 1}, revived)
    with pytest.raises(HTTPException, match="stale"):
        validate_access_package(QueryParams("policy_revision=1&activation_generation=0"), revived)
    pins = {"policy_revision": 2, "activation_generation": 1}
    assert validate_access_package(QueryParams(pins), revived) == pins


@pytest.mark.parametrize(
    "query",
    [
        "policy_revision=1",
        "activation_generation=1",
        "policy_revision=x&activation_generation=1",
        "policy_revision=1&policy_revision=2&activation_generation=1",
    ],
)
def test_partial_duplicate_and_non_numeric_access_pins_fail(query):
    with pytest.raises(HTTPException) as error:
        validate_access_package(QueryParams(query), {})
    assert error.value.status_code == 400


@pytest.mark.parametrize(
    "change,reason",
    [
        (dict(expires_at=None), "explicit new finite"),
        (dict(expires_at=UNSET), "explicit new finite"),
        (dict(reason=" "), "reason"),
        (dict(grant_euids=["same", "same"]), "distinct"),
        (dict(grant_euids=["unrelated"]), "previously active"),
        (dict(grant_euids=[]), "at least one"),
        (dict(reauthorize_public_registered=True), "cannot expand"),
    ],
)
def test_revival_cannot_broaden_audience_or_use_an_indefinite_deadline(inactive, change, reason):
    h, share, grant, kwargs = inactive
    with actor(), pytest.raises(ValueError, match=reason):
        h.service.revive_share(share.euid, **(kwargs | change))
    assert share.json_addl["status"] == "revoked"
    assert grant.json_addl["status"] == "active"


@pytest.mark.parametrize("invalid", ["archived", "active", "wrong-target", "public", "removed"])
def test_revival_cannot_restore_invalid_targets_or_public_shares_implicitly(inactive, invalid):
    h, share, grant, kwargs = inactive
    if invalid == "archived":
        share.bstatus = "archived"
        with actor(), pytest.raises(HTTPException) as archived:
            h.service.revive_share(share.euid, **kwargs)
        assert archived.value.status_code == 410
        return
    if invalid == "active":
        share.json_addl["status"] = "active"
    if invalid == "wrong-target":
        h.edges = [edge for edge in h.edges if edge[2] != "share_grant_target"]
    if invalid == "public":
        share.json_addl["audience"] = "public_registered"
    if invalid == "removed":
        grant.json_addl["policy_revision"] = 2
    with actor(), pytest.raises(ValueError):
        h.service.revive_share(share.euid, **kwargs)


def test_only_current_share_manager_may_review_and_reauthorize(inactive):
    h, share, _, kwargs = inactive
    with actor(READER), pytest.raises(HTTPException) as error:
        h.service.revive_share(share.euid, **kwargs)
    assert error.value.status_code == 403
    with actor(), pytest.raises(HTTPException) as conflict:
        h.service.revive_share(share.euid, **(kwargs | {"policy_revision": 5}))
    assert conflict.value.status_code == 409


def test_native_creation_event_establishes_creator_identity(inactive):
    h, share, _, _ = inactive
    created = h.add(
        row(
            "share_event",
            "original",
            event_type="created",
            actor=OWNER.subject,
            actor_email_verified=True,
            actor_service=False,
        )
    )
    h.link(h.session, parent=share, child=created, relationship_type="share_event")
    creator = h.service._share_creator(h.session, share)
    assert creator["proof_event_euid"] == created.euid
    policy = lifetime_policy(creator, {"allowed_users": [OWNER.email]})
    assert normalize_lifetime(UNSET, policy) is None
    assert normalize_lifetime(None, policy) is None
    with actor():
        assert h.service.share_expiry_policy()["default_lifetime_days"] == 14
    with actor(READER), pytest.raises(HTTPException):
        h.service.share_expiry_policy()
    with pytest.raises(ValueError, match="grants"):
        lifetime_policy(creator, {"grants": [None]})
    policy = lifetime_policy(creator, {"allowed_domains": ["outside.invalid"]})
    now = datetime.now(UTC)
    assert normalize_lifetime(UNSET, policy, now=now) == (now + timedelta(days=14)).isoformat()
    for value in (None, now.isoformat(), (now + timedelta(days=366)).isoformat()):
        with pytest.raises(ValueError):
            normalize_lifetime(value, policy, now=now)
