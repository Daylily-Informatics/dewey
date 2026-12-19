"""Access inventories and native, evidence-backed catalog relationships."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from dewey_service.registry_access import TOKEN_TEMPLATE
from dewey_service.services.catalog_provenance import (
    CONTROLLER_REPLACEMENT_RELATIONSHIP,
    SEQUENCING_INPUT_RELATIONSHIP,
)
from tests.support.sharing_v12_fakes import READER, Harness, Rows, actor, row


@pytest.fixture
def inventory():
    h = Harness()
    with actor():
        yield h


def test_access_inventory_requires_admin_and_valid_paging(inventory):
    access = inventory.service.access_administration
    with actor(READER), pytest.raises(HTTPException, match="admin"):
        access("tokens")
    with pytest.raises(ValueError, match="positive"):
        access("tokens", page=0)
    with pytest.raises(ValueError, match="1..100"):
        access("tokens", page_size=101)
    with pytest.raises(ValueError, match="Unknown"):
        access("unknown")
    with pytest.raises(HTTPException, match="not found"):
        access("usage", euid="missing")


def test_personal_token_request_is_typed_and_audited_without_secret(inventory):
    h = inventory
    member = replace(READER, token_euid="token")
    request = {"method": "POST", "route": "/records", "status_code": 201}
    with pytest.raises(HTTPException, match="unavailable"):
        h.service.record_token_request(member, **request)
    token = h.add(
        row(
            "token",
            member.token_euid,
            subject=member.subject,
            email=member.email,
            status="active",
            expires_at="2001-01-01T00:00:00Z",
            digest="private",
        )
    )
    h.service.record_token_request(member, **request)
    assert len(h.edges) == 1
    source, event, edge = h.edges[0]
    assert source is token and edge == "token_request"
    assert event.json_addl["actor"] == member.subject
    h.backend._template_query = lambda session, *, template_code: Rows(
        [token] if template_code == TOKEN_TEMPLATE else [event]
    )
    listing = h.service.access_administration("tokens")["items"][0]
    assert listing["status"] == "expired" and listing["request_count"] == 1
    assert listing["last_used_at"] == event.json_addl["created_at"]
    assert "digest" not in listing
    history = h.service.access_administration("usage", euid=member.token_euid)
    assert not history["has_more"]
    assert {key: history["items"][0][key] for key in request} == request


@pytest.mark.parametrize("expires,status", [("2001-01-01T00:00:00Z", "expired"), (None, "active")])
def test_share_inventory_exposes_counts_but_no_recipient_material(inventory, expires, status):
    h = inventory
    h.add(row("share", "selected", status="active", expires_at=expires, recipients=["private"]))
    h.add(row("share", "other", status="disabled"))
    event = row("event", "activity", created_at="2001-01-01T00:00:00Z")
    h.backend._template_query = lambda *args, **kwargs: Rows([event])
    page = h.service.access_administration("shares", page_size=1)
    assert page["has_more"] and len(page["items"]) == 1
    item = page["items"][0]
    assert item["euid"] == "selected" and item["status"] == status
    assert item["audit_event_count"] == 1 and item["last_event_at"] == event.json_addl["created_at"]
    assert "recipients" not in item


def test_user_inventory_is_a_projection_of_local_activity(inventory):
    h = inventory
    user = SimpleNamespace(subject=READER.subject, email=READER.email)
    h.add(row("share", "selected", owner_subject=user.subject))
    selections = Mock()
    columns = SimpleNamespace(c=SimpleNamespace(subject="subject", email="email"))
    selections.with_entities.return_value.union.return_value.subquery.return_value = columns
    browser = Mock()
    h.backend._template_query = Mock(
        side_effect=[selections, browser, Rows(["token"]), Rows(["allowed", "denied"]), Rows([])]
    )
    h.session.query = Mock(return_value=Rows([user]))
    listing = h.service.access_administration("users")
    assert listing["items"] == [
        {
            **vars(user),
            "tokens_issued": 1,
            "recorded_token_requests": 2,
            "share_events": 0,
            "shares_owned": 1,
        }
    ]
    assert "Login" in listing["scope"]


def prefix(h, label):
    target = h.add(
        row(
            "artifact",
            label,
            storage_kind="prefix",
            storage_backend="s3",
            storage_uri=f"s3://fixture/{label}/",
        )
    )
    target.issuer_app_code = "dewey"
    return target


@pytest.mark.parametrize(
    "field,change,error",
    [
        ("tenant_id", uuid4(), "same Dewey"),
        ("issuer_app_code", "other", "same Dewey"),
        ("storage_kind", "object", "S3 prefix"),
        ("storage_backend", "local", "S3 prefix"),
        ("storage_uri", "s3://fixture/controller/", "distinct"),
    ],
)
def test_controller_relationship_requires_independent_same_custody_prefixes(
    inventory, field, change, error
):
    h = inventory
    primary, related = prefix(h, "controller"), prefix(h, "related")
    if field in related.json_addl:
        related.json_addl[field] = change
    else:
        setattr(related, field, change)
    with pytest.raises(ValueError, match=error):
        h.service.record_controller_replacement(
            primary.euid, related.euid, "s3://fixture/receipt.json"
        )
    assert not h.edges


def test_controller_replays_preserve_native_relationship_and_append_distinct_evidence(inventory):
    h = inventory
    prior, replacement, source = [
        prefix(h, label) for label in ("controller", "replacement", "source")
    ]
    evidence = "s3://fixture/manifest.json"
    second = "s3://fixture/review.json"
    links = {}
    original = h.backend.create_lineage

    def native_link(session, *, parent, child, relationship_type, properties=None):
        if properties is None:
            return original(
                session, parent=parent, child=child, relationship_type=relationship_type
            )
        return links.setdefault(
            (parent.euid, child.euid, relationship_type),
            row("lineage", "edge", properties=properties),
        )

    h.backend.create_lineage = native_link
    with pytest.raises(ValueError, match="exact"):
        h.service.record_sequencing_input(prior.euid, source.euid, "s3://fixture/")
    response = h.service.record_sequencing_input(prior.euid, source.euid, evidence)
    assert response["evidence_uris"] == [evidence]
    assert (source.euid, prior.euid, SEQUENCING_INPUT_RELATIONSHIP) in links
    record = h.service.record_controller_replacement
    first = record(prior.euid, replacement.euid, evidence)
    assert first == record(prior.euid, replacement.euid, evidence)
    assert record(prior.euid, replacement.euid, second)["evidence_uris"] == [evidence, second]
    assert (prior.euid, replacement.euid, CONTROLLER_REPLACEMENT_RELATIONSHIP) in links
    assert len(h.edges) == 2 and all(parent is prior for parent, _, _ in h.edges)


@pytest.mark.parametrize("inputs", [True, False])
def test_both_directions_of_catalog_provenance_expose_only_the_selected_page(inventory, inputs):
    h = inventory
    root, target = prefix(h, "root"), prefix(h, "target")
    evidence = ["s3://fixture/manifest.json"]
    edge = row("lineage", "edge", properties={"evidence_uris": evidence})
    query = Mock()
    query.select_from.return_value = Rows([(target, edge), (prefix(h, "next"), edge)])
    h.session.query = Mock(return_value=query)
    result = h.service.catalog_provenance(root.euid, inputs=inputs, page=1, limit=1)
    assert result["has_more"] and result["page"] == 1
    assert result["items"] == [
        {
            "euid": target.euid,
            "name": target.name,
            "storage_uri": "s3://fixture/target/",
            "evidence_uris": evidence,
        }
    ]
