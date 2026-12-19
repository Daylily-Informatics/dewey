"""Exercise actual Login handoff parsing with an in-memory HTTP client."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from dewey_service import annotation_api, atlas_session_records, auth
from dewey_service.registry_access import principal


@pytest.fixture
def broker(monkeypatch):
    tenant = str(uuid4())
    user = {
        "canonical_user_id": "operator",
        "email": "operator@staff.example.invalid",
        "email_verified": True,
        "verification_state": "verified",
        "tenant_ids": [tenant],
        "primary_tenant_id": tenant,
        "groups": ["daylily:internal-user"],
    }
    claims = {"user": user, "calling_service": "atlas"}
    settings = SimpleNamespace(
        external_broker_service_token="fixture-credential",
        external_broker_service_id="dewey",
        external_broker_handoff_exchange_url="https://broker.invalid/introspect",
        external_broker_ca_bundle=None,
        validate_cognito_email_domain=lambda email: (True, None),
        cognito_group_role_map={},
        registry_internal_domains=["staff.example.invalid"],
    )
    backend = SimpleNamespace(tenant_id=None)
    request = SimpleNamespace(
        headers={"X-DAYLILY-Delegation": "fixture-delegation"},
        app=SimpleNamespace(
            state=SimpleNamespace(settings=settings, service=SimpleNamespace(backend=backend))
        ),
    )
    response = Mock(status_code=200)
    response.json.return_value = claims
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post.return_value = response
    monkeypatch.setattr(annotation_api.httpx, "AsyncClient", lambda **kwargs: client)
    return SimpleNamespace(
        settings=settings,
        request=request,
        response=response,
        client=client,
        claims=claims,
        backend=backend,
        user=user,
        tenant=tenant,
    )


def delegate(broker, calling_service="atlas", operation="dewey.atlas-document.preview"):
    async def enter():
        async with annotation_api.delegated(
            broker.request, operation, "fixture", calling_service=calling_service
        ) as (user, claims):
            assert principal() is user
            return user, claims

    return asyncio.run(enter())


def test_global_catalog_binds_explicit_primary_or_runtime_tenant(broker):
    actor, claims = delegate(broker)
    assert actor.subject == "operator" and actor.tenant_ids == (broker.tenant,)
    assert claims["delegated_tenant_id"] == broker.tenant
    assert broker.client.post.call_args.kwargs["json"]["delegation"] == {
        "action": "introspect",
        "credential": "fixture-delegation",
        "operation": "dewey.atlas-document.preview",
        "resource": "fixture",
    }
    secondary = str(uuid4())
    broker.backend.tenant_id = secondary
    broker.user["tenant_ids"].append(secondary)
    assert delegate(broker)[1]["delegated_tenant_id"] == secondary


def test_a_delegated_identity_cannot_establish_a_staff_browser_session(broker):
    with pytest.raises(auth.LoginError, match="current Dewey staff session"):
        auth.resolve_external_broker_principal(broker.user, broker.request)


def test_session_record_upload_requests_current_permission_before_reservation(broker):
    resource = "atlas-session-record:print:create"
    broker.claims.update(subject=broker.user["canonical_user_id"], hipaa=True)

    async def create():
        async with annotation_api.delegated(
            broker.request, "dewey.atlas-document.upload", resource, calling_service="atlas"
        ) as (person, claims):
            atlas_session_records.require_permission(person)

    asyncio.run(create())
    assert broker.client.post.call_args.kwargs["json"]["delegation"] == {
        "action": "hipaa_permission",
        "credential": "fixture-delegation",
        "operation": "dewey.atlas-document.upload",
        "resource": resource,
    }
    broker.claims.pop("hipaa")
    with pytest.raises(HTTPException) as denied:
        asyncio.run(create())
    assert denied.value.status_code == 403


def test_session_record_preview_checks_permission_for_original_resource(broker, monkeypatch):
    operation = "dewey.atlas-document.preview"
    broker.claims.update(operation=operation, operation_id="preview", resource="file")
    decision = {**broker.claims, "subject": broker.user["canonical_user_id"], "hipaa": True}
    lookup = Mock(return_value=Mock(status_code=200, json=lambda: decision))
    monkeypatch.setattr(annotation_api, "registered_request", lookup)

    async def authorize():
        async with annotation_api.delegated(
            broker.request, operation, "file", calling_service="atlas"
        ) as (person, claims):
            assert not atlas_session_records.authorized(person)
            atlas_session_records.require_permission(person)

    asyncio.run(authorize())
    assert lookup.call_args.args[2]["delegation"] == {
        "credential": "fixture-delegation",
        "operation": operation,
        "resource": "file",
        "action": "hipaa_permission",
    }
    decision["resource"] = "different"
    with pytest.raises(HTTPException) as denied:
        asyncio.run(authorize())
    assert denied.value.status_code == 403


def test_recipient_grant_cannot_be_used_for_delegation(broker):
    broker.user["recipient_identity"] = {"recipient_only": True}
    with pytest.raises(HTTPException, match="Recipient credentials") as denied:
        delegate(broker)
    assert denied.value.status_code == 403


def test_atlas_staff_uses_approved_custody_and_customer_subset(broker):
    customer = str(uuid4())
    scope = {
        "custody_tenant_id": broker.tenant,
        "all_customers": False,
        "customer_tenant_ids": [customer],
    }
    broker.claims["accession_staff_scope"] = scope
    actor, claims = delegate(broker)
    assert actor.atlas_staff_custody_tenant_id == claims["delegated_tenant_id"] == broker.tenant
    assert actor.atlas_staff_customers == (customer,) and not actor.atlas_all_customers


def test_kahlo_annotations_only_accept_internal_calling_service(broker):
    broker.claims["calling_service"] = "kahlo"
    with pytest.raises(HTTPException, match="required service"):
        delegate(broker)
    actor, _ = delegate(broker, "kahlo", "dewey.annotation.create")
    assert actor.annotation_upload
    broker.user["groups"] = ["dewey-readonly"]
    with pytest.raises(HTTPException, match="Internal human"):
        delegate(broker, "kahlo", "dewey.annotation.create")


@pytest.mark.parametrize(
    "changes,status",
    [
        ({"email_verified": False}, 401),
        ({"verification_state": "pending"}, 401),
        ({"email": "operator@outside.invalid"}, 403),
        # A selected tenant outside the membership list invalidates the identity.
        ({"tenant_ids": []}, 401),
        ({"tenant_id": str(uuid4())}, 401),
        # A well-formed identity with no tenant to authorize lacks access.
        ({"tenant_ids": [], "primary_tenant_id": None}, 403),
        ({"primary_tenant_id": None}, 403),
        ({"tenant_ids": "not-a-list"}, 401),
        ({"tenant_ids": ["bad-value"]}, 401),
        ({"groups": []}, 403),
        ({"canonical_user_id": None}, 401),
    ],
)
def test_invalid_or_unauthorized_handoffs_preserve_denial_status(broker, changes, status):
    broker.user.update(changes)
    with pytest.raises(HTTPException) as denied:
        delegate(broker)
    assert denied.value.status_code == status


def test_valid_identity_without_runtime_tenant_access_is_forbidden(broker):
    broker.backend.tenant_id = str(uuid4())
    with pytest.raises(HTTPException, match="not entitled to this Dewey tenant") as denied:
        delegate(broker)
    assert denied.value.status_code == 403


def test_explicit_delegation_and_broker_configuration_are_required(broker):
    broker.request.headers["authorization"] = "conflicting"
    with pytest.raises(HTTPException, match="single human"):
        delegate(broker)
    broker.request.headers.pop("authorization")
    broker.settings.external_broker_handoff_exchange_url = ""
    with pytest.raises(HTTPException, match="configuration"):
        delegate(broker)
    broker.client.post.assert_not_called()


@pytest.mark.parametrize("status,expected", [(401, 401), (403, 403), (500, 503)])
def test_delegation_broker_rejections(broker, status, expected):
    broker.response.status_code = status
    with pytest.raises(HTTPException) as denied:
        delegate(broker)
    assert denied.value.status_code == expected


@pytest.mark.parametrize(
    "failure", [httpx.ConnectError("unavailable"), ValueError("bad JSON"), {}, {"user": None}]
)
def test_delegation_transport_and_protocol_failures_are_unavailable(broker, failure):
    if isinstance(failure, httpx.RequestError):
        broker.client.post.side_effect = failure
    elif isinstance(failure, ValueError):
        broker.response.json.side_effect = failure
    else:
        broker.response.json.return_value = failure
    with pytest.raises(HTTPException) as denied:
        delegate(broker)
    assert denied.value.status_code == 503
