"""Authorized registry shares and version policy projections."""

from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from dewey_service import qeo_source
from dewey_service.share_context import share_context_context
from tests.support.sharing_v12_fakes import OWNER, READER, actor, row
from tests.test_sharing_policy_branch_coverage_v12 import harness


@pytest.fixture
def registry():
    h = harness()
    h.service.search_export_max_rows = 100
    target = h.artifact(version_id="first")
    with actor():
        yield h, target


@pytest.mark.parametrize(
    "fields,error",
    [
        ({"audience": "anonymous"}, "recipients"),
        ({"other": True}, "recipients"),
        ({"lifetime_days": 3, "expires_at": None}, "expires_at"),
        ({"lifetime_days": True}, "Invalid"),
        ({"lifetime_days": 0}, "Invalid"),
        ({"lifetime_days": 10**14}, "calendar"),
    ],
)
def test_registry_share_inputs_reject_ambiguous_lifetimes(registry, fields, error):
    h, item = registry
    with pytest.raises(ValueError, match=error):
        h.service.share_registry(item.euid, fields, idempotency_key="request")


def test_set_share_command_translates_deadline_and_type(registry):
    h, _ = registry
    group = h.add(row("artifact_set", "set"))
    h.service.create_share = Mock(side_effect=lambda **data: data)
    fields = {"lifetime_days": None, "read_mode": "warn"}
    request = h.service.share_registry(group.euid, fields, idempotency_key="request")
    assert request == {
        "target_euid": group.euid,
        "target_kind": "artifact_set",
        "idempotency_key": "request",
        "read_mode": "warn",
        "expires_at": None,
    }
    request = h.service.share_registry(group.euid, {"lifetime_days": 7}, idempotency_key="second")
    assert datetime.fromisoformat(request["expires_at"]) > datetime.now(timezone.utc)


@pytest.mark.parametrize("policy,expected", [("follow", None), ("warn", None), ("locked", "first")])
def test_share_version_policy_applies_to_authorized_target(registry, policy, expected):
    h, target = registry
    h.service._dispatch_share_notifications = Mock(return_value=[])
    args = {"allowed_users": [READER.email], "read_mode": policy}
    code, result = h.service.share_registry(target.euid, args, idempotency_key="request")
    assert code == 201 and result["read_mode"] == policy
    assert (
        h.service._artifact_member_from_instance(target, bundle_policy=result)["version_id"]
        == expected
    )
    assert (
        h.service.share_registry(target.euid, args, idempotency_key="request")[1]["euid"]
        == result["euid"]
    )


def test_locked_shares_require_exact_versions_for_every_file(registry):
    h, target = registry
    target.json_addl["version_id"] = None
    with pytest.raises(ValueError, match="explicit S3"):
        h.service._validate_report_selection({"read_mode": "locked"}, [target])
    with pytest.raises(HTTPException, match="pinned"):
        h.service._artifact_member_from_instance(target, bundle_policy={"read_mode": "locked"})
    target.json_addl.update(version_id="first", report_bundle={"mode": "bundle"})
    with pytest.raises(ValueError, match="every asset"):
        h.service._validate_report_selection({"read_mode": "locked"}, [target])
    with pytest.raises(HTTPException, match="authorized Atlas"):
        h.service._artifact_member_from_instance(
            target, bundle_policy={"atlas_commercial_release": {"files": {}}}
        )


def test_recipient_projection_filters_stale_grants_after_selection(registry):
    h, target = registry
    current = h.share([target])
    old = h.share([target])
    stale = h.share([target])
    old.json_addl["expires_at"] = "2001-01-01T00:00:00Z"
    stale.json_addl["policy_revision"] += 1
    with actor(READER):
        listed = h.service.list_recipient_shares(include_expired=True)
        assert [(item["euid"], item["status"]) for item in listed["items"]] == [
            (current.euid, "active"),
            (old.euid, "expired"),
        ]
        assert all("grants" not in item and "owner_email" not in item for item in listed["items"])
        assert h.service.list_recipient_shares(page_size=1)["has_more"]
        with pytest.raises(ValueError, match="positive"):
            h.service.list_recipient_shares(page=0)
        with pytest.raises(ValueError, match="boolean"):
            h.service.list_recipient_shares(include_expired=1)
    with (
        actor(replace(READER, email_verified=False)),
        pytest.raises(HTTPException, match="verified"),
    ):
        h.service.list_recipient_shares()


def test_manager_authority_is_never_inherited_by_public_recipient(registry):
    h, target = registry
    share = h.share([target])
    with share_context_context({"public_recipient": True}):
        assert not h.service._registry_share_manager(h.session, share)
    with actor(replace(OWNER, recipient_only=True)):
        assert not h.service._registry_share_manager(h.session, share)
    with (
        actor(replace(READER, service=True, subject=qeo_source.SUBJECT)),
        qeo_source.target_context(target.euid),
    ):
        assert h.service._registry_share_manager(h.session, share)
        with qeo_source.target_context("different"):
            assert not h.service._registry_share_manager(h.session, share)


def test_search_and_sharing_inputs_are_typed_before_paging(registry):
    h, _ = registry
    for fields in (
        {"include_totals": None},
        {"projection": "other"},
        {"sort_dir": "sideways"},
        {"include_fsx_access": 1},
    ):
        with pytest.raises(ValueError):
            h.service.search_registry(fields)
    for fields in ({"include_expired": None}, {"sort": "other"}, {"q": "x" * 201}):
        with pytest.raises(ValueError):
            h.service.list_registry_shares(**fields)
    assert (
        h.service.list_registry_shares(q="literal_%", sort="name", include_expired=False)["items"]
        == []
    )
