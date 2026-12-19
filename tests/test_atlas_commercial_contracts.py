"""Exercise Atlas result grant, exact registered membership and buyer evidence."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from uuid import UUID

import httpx
import pytest
from daylily_tapdb.euid import SPEC_VERSION
from fastapi.testclient import TestClient
from pydantic import ValidationError

from dewey_service import analysis_result_registration as registration
from dewey_service import atlas_commercial_delivery as delivery
from dewey_service.registry_access import principal
from dewey_service.services.base import DeweyConflictError, DeweyNotFoundError
from tests.support.sharing_v12_fakes import Rows, row
from tests.test_atlas_document_contracts import FIRST, HQ, capture_references, documents_session

GRANT = {
    "order_euid": "order",
    "customer_euid": "customer",
    "recipient_euid": "named-buyer",
    "recipient_email": "buyer@example.test",
    "command_id": "ordered-analysis",
}
BODY = {
    **GRANT,
    "tenant_id": HQ,
    "schema_version": "atlas.commercial-result-delivery/2",
    "audience": "recipients",
    "content_mode": "download",
    "delivery_modes": ["gateway"],
    "read_mode": "locked",
    "expires_at": (datetime.now(timezone.utc) + timedelta(days=7))
    .isoformat()
    .replace("+00:00", "Z"),
    "max_accesses": 3,
    "euid_spec_versions": {
        key: SPEC_VERSION
        for key in ("order", "customer", "named-buyer", "release", "terms", "test")
    },
    "test_euid": "test",
    "terms_euid": "terms",
    "release_euid": "release",
    "release_basis": "coverage_met",
    "execution_euid": "execution",
    "artifact_set_euid": "set",
    "registration_receipt_euid": "registration",
    "root_euid": "root",
    "root_revision": "2",
    "manifest_sha256": "f" * 64,
    "files": [
        {
            "artifact_euid": "sold-file",
            "version_id": "version-one",
            "revision": "version-one",
            "relative_path": "reports/qc.pdf",
        }
    ],
}
HEADERS = {"Idempotency-Key": "delivery-key", delivery.AUTHORIZATION_HEADER: "fixture-ticket"}


@pytest.fixture
def h(monkeypatch):
    with documents_session() as h:
        h.settings.atlas_commercial_delivery_grant = {"tenant_id": HQ, "tests": {"test": GRANT}}
        h.requests = []
        h.granted = {}
        h.status = 200
        h.body = deepcopy(BODY)
        h.headers = dict(HEADERS)
        h.calls = []
        h.outcome = None
        h.origin = True

        @h.app.middleware("http")
        async def workload(request, call_next):
            request.state.trusted_atlas_workload = h.origin
            return await call_next(request)

        def resolve(request):
            import json

            h.requests.append(request)
            assert str(request.url) == h.settings.atlas_preview_origin + delivery.RESOLVER
            assert request.headers[delivery.AUTHORIZATION_HEADER] == "fixture-ticket"
            if h.status == "offline":
                raise httpx.ConnectError("offline")
            return httpx.Response(
                h.status,
                json={
                    "issuer": "atlas",
                    "audience": "dewey-commercial-delivery",
                    "tenant_id": HQ,
                    "test_euid": "test",
                    "release_euid": "release",
                    "customer_euid": GRANT["customer_euid"],
                    "recipient_email": GRANT["recipient_email"],
                    "recipient_euid": GRANT["recipient_euid"],
                    **json.loads(request.content),
                    **h.granted,
                },
            )

        async_client = httpx.AsyncClient
        monkeypatch.setattr(
            delivery.httpx,
            "AsyncClient",
            lambda **kw: async_client(transport=httpx.MockTransport(resolve), **kw),
        )

        def create(**kw):
            h.calls.append((principal(), delivery.current_grant(), kw))
            if h.outcome:
                raise h.outcome("unavailable")
            return 201, {"share_euid": "buyer-share"}

        h.create_share = h.service.create_share
        h.service.create_share = create
        delivery.attach_atlas_commercial_delivery(h.app)
        h.http = TestClient(h.app)
        h.post = lambda: h.http.post(delivery.BASE, headers=h.headers, json=h.body)
        yield h


@pytest.mark.parametrize(
    "path", ["", "/absolute", "safe/../escape", "file\\copy", "bad\x00", "a//b", "./report"]
)
def test_sold_file_requires_unambiguous_relative_path(path):
    with pytest.raises(ValidationError) as error:
        delivery.ResultMember.model_validate(dict(BODY["files"][0], relative_path=path))
    assert [item["loc"] for item in error.value.errors()] == [("relative_path",)]


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": "atlas.commercial-result-delivery/1"},
        {"audience": "registered"},
        {"content_mode": "www"},
        {"delivery_modes": ["gateway", "gateway"]},
        {"delivery_modes": ["signed_url"]},
        {"read_mode": "unrestricted"},
        {"max_accesses": 0},
        {"max_accesses": True},
    ],
)
def test_unapproved_delivery_policy_fails_before_grant_resolution(h, change):
    h.body.update(change)
    result = h.post()
    assert result.status_code == 422
    assert result.json()["detail"][0]["loc"][:2] == ["body", next(iter(change))]
    assert not h.requests and not h.calls


@pytest.mark.parametrize("version", [None, "null", " version-one", "version-one\n"])
def test_locked_requires_exact_version_even_with_a_registered_revision(h, version):
    h.body["files"][0]["version_id"] = version
    result = h.post()
    assert result.status_code == 422
    assert "exact S3 version" in result.json()["detail"][0]["msg"]
    assert not h.requests and not h.calls


@pytest.mark.parametrize("field", ["version_id", "expires_at", "max_accesses"])
def test_nullable_policy_and_file_fields_must_be_explicit(h, field):
    h.body["read_mode"] = "warn"
    target = h.body["files"][0] if field == "version_id" else h.body
    del target[field]
    result = h.post()
    assert result.status_code == 422
    assert result.json()["detail"][0]["loc"][-1] == field
    assert not h.requests and not h.calls


@pytest.mark.parametrize("change", [{"artifact_euid": "different"}, {"relative_path": "other"}])
def test_cannot_sell_duplicate_file_or_path(h, change):
    h.body["files"].append(dict(h.body["files"][0], **change))
    result = h.post()
    assert result.status_code == 422
    assert "distinct files and paths" in result.json()["detail"][0]["msg"]
    assert not h.requests and not h.calls


@pytest.mark.parametrize("basis", ["coverage_met", "engineering_supervisor_exception"])
def test_dedicated_grant_creates_only_named_recipient_locked_share(h, basis):
    h.body["release_basis"] = basis
    assert delivery.is_delivery_route("POST", delivery.BASE)
    result = h.post()
    assert result.status_code == 200 and result.json() == {"share_euid": "buyer-share"}
    assert len(h.requests) == len(h.calls) == 1
    caller, (authority, files), share = h.calls[0]
    assert caller.subject == authority.subject() and caller.service and caller.tenant_ids == (HQ,)
    assert files == {"sold-file"} and authority.request_sha256 == delivery.request_digest(
        "issue", h.body, HEADERS["Idempotency-Key"]
    )
    assert share["read_mode"] == "locked" and share["audience"] == "recipients"
    assert share["content_mode"] == "download" and share["delivery_modes"] == ["gateway"]
    assert share["idempotency_key"] == HEADERS["Idempotency-Key"]
    assert share["expires_at"] == h.body["expires_at"]
    assert share["commercial_release"].model_dump(mode="json") == h.body
    assert share["grants"] == [
        {
            "recipient_type": "email",
            "recipient": GRANT["recipient_email"],
            "target_euids": ["sold-file"],
            "max_accesses": 3,
        }
    ]
    assert share["targets"] == [{"target_kind": "artifact_object", "target_euid": "sold-file"}]
    assert ("exception" in share["purpose"]) is (basis == "engineering_supervisor_exception")
    assert delivery.current_grant() is None


@pytest.mark.parametrize("header", [None, "Authorization", "Cookie", "duplicate"])
def test_rejects_ambient_identity_or_missing_dedicated_ticket(h, header):
    if header is None:
        h.headers.pop(delivery.AUTHORIZATION_HEADER)
    elif header == "duplicate":
        h.headers = [*h.headers.items(), (delivery.AUTHORIZATION_HEADER, "second")]
    else:
        h.headers[header] = "unrelated"
    assert h.post().status_code == 401
    assert not h.requests and not h.calls


@pytest.mark.parametrize("config", [None, {"tenant_id": "bad"}])
def test_unavailable_issuer_cannot_issue_share(h, config):
    h.settings.atlas_commercial_delivery_grant = config
    assert h.post().status_code == 503
    assert not h.requests and not h.calls


def test_dedicated_ticket_alone_does_not_establish_trusted_ingress(h):
    h.origin = False
    assert h.post().status_code == 403
    assert not h.requests and not h.calls


@pytest.mark.parametrize("status,code", [(401, 403), (403, 403), (500, 503), ("offline", 503)])
def test_owner_denial_or_transport_error_never_creates_share(h, status, code):
    h.status = status
    assert h.post().status_code == code
    assert len(h.requests) == 1 and not h.calls


@pytest.mark.parametrize(
    "change,code",
    [
        ({"issuer": "unknown"}, 503),
        ({"operation": "audit"}, 403),
        ({"request_sha256": "1" * 64}, 403),
        ({"tenant_id": FIRST}, 403),
        ({"test_euid": "unapproved"}, 403),
        ({"recipient_email": "another@example.test"}, 403),
        ({"release_euid": "another-release"}, 403),
    ],
)
def test_signed_release_must_match_configured_order_and_request(h, change, code):
    h.granted = change
    assert h.post().status_code == code
    assert not h.calls


@pytest.mark.parametrize(
    "change",
    [
        {"tenant_id": FIRST},
        {"test_euid": "another-test"},
        {"order_euid": "another-order"},
        {"command_id": "not-contracted"},
        {"recipient_euid": "another-buyer"},
    ],
)
def test_issued_terms_and_named_recipient_cannot_be_substituted(h, change):
    h.body.update(change)
    assert h.post().status_code == 403
    assert not h.calls


@pytest.mark.parametrize("failure,code", [(DeweyNotFoundError, 404), (DeweyConflictError, 409)])
def test_share_creation_failure_clears_scoped_grant(h, failure, code):
    h.outcome = failure
    assert h.post().status_code == code
    assert delivery.current_grant() is None


def test_delivery_audit_only_returns_verified_named_buyer_archive_completion(h):
    path = delivery.BASE + "/buyer-share/audit"
    assert delivery.is_delivery_route("GET", path)
    assert not delivery.is_delivery_route("GET", delivery.BASE + "//audit")
    assert not delivery.is_delivery_route("GET", delivery.BASE + "/buyer-share")
    assert not delivery.is_delivery_route("GET", "/other/share/audit")
    assert not delivery.is_delivery_route("POST", path)
    item = {
        "euid": "archive-event",
        "euid_spec_version": SPEC_VERSION,
        "tenant_id": HQ,
        "policy_revision": 2,
        "event_type": "archive_completed",
        "actor_email_verified": True,
        "actor_email": GRANT["recipient_email"].upper(),
        "actor_service": False,
        "decision": "completed",
        "private": "restricted",
        "details": {
            "download_completion_observed": True,
            "server_bytes_sent": 51,
            "other": "private",
        },
    }

    def audit(share, *, limit, continuation_token):
        assert (share, limit, continuation_token) == ("buyer-share", 5, "cursor")
        authority, files = delivery.current_grant()
        assert authority.operation == "audit" and not files
        assert authority.request_sha256 == delivery.request_digest(
            "audit",
            {
                "share_euid": share,
                "limit": limit,
                "continuation_token": continuation_token,
            },
            "",
        )
        return {
            "continuation_token": "next",
            "items": [
                item,
                dict(item, actor_email_verified=False),
                dict(item, actor_service=True),
                dict(item, actor_email="other@example.test"),
                dict(item, event_type="opened"),
            ],
        }

    h.service.list_share_audit = audit
    page = h.http.get(
        path, params={"limit": 5, "continuation_token": "cursor"}, headers=HEADERS
    ).json()
    assert page["continuation_token"] == "next" and len(page["items"]) == 1
    event = page["items"][0]
    assert event["euid_spec_version"] == SPEC_VERSION and "private" not in event
    assert event["tenant_id"] == HQ and event["policy_revision"] == 2
    assert event["actor_email"] == GRANT["recipient_email"].upper()
    assert event["details"] == {"download_completion_observed": True, "server_bytes_sent": 51}


@pytest.mark.parametrize("failure,code", [(DeweyNotFoundError, 404), (ValueError, 409)])
def test_unavailable_audit_has_no_events(h, failure, code):
    def unavailable(*a, **kw):
        raise failure("no such evidence")

    h.service.list_share_audit = unavailable
    result = h.http.get(delivery.BASE + "/buyer-share/audit", headers=HEADERS)
    assert result.status_code == code and "items" not in result.json()


@pytest.mark.parametrize("scope", [{}, {"tenant_id": FIRST}])
def test_audit_rejects_undeclared_or_unrelated_event_scope(h, scope):
    event = {
        "event_type": "gateway_response_completed",
        "decision": "completed",
        "actor_email_verified": True,
        "actor_email": GRANT["recipient_email"],
        "actor_service": False,
        **scope,
    }
    h.service.list_share_audit = lambda *a, **kw: {"items": [event]}
    result = h.http.get(delivery.BASE + "/buyer-share/audit", headers=HEADERS)
    assert result.status_code == 409 and "items" not in result.json()
    assert delivery.current_grant() is None


def test_global_audit_preserves_named_transfer_facts_and_redacts_share_failures(h):
    event = {
        "tenant_id": None,
        "event_type": "gateway_response_completed",
        "decision": "completed",
        "actor_email_verified": True,
        "actor_email": GRANT["recipient_email"],
        "actor_service": False,
        "details": {"method": "GET", "status_code": 206, "server_bytes_sent": 12, "key": "private"},
    }
    h.service.list_share_audit = lambda *a, **kw: {
        "items": [
            event,
            dict(event, event_type="recipient_signin_failed", decision="deny"),
            dict(
                event, event_type="authorization", decision="deny", actor_email="other@example.test"
            ),
        ]
    }
    result = h.http.get(delivery.BASE + "/buyer-share/audit", headers=HEADERS)
    assert result.status_code == 200
    transfer, signin, denial = result.json()["items"]
    assert transfer["tenant_id"] is None and transfer["actor_email"] == GRANT["recipient_email"]
    assert transfer["details"] == {"method": "GET", "status_code": 206, "server_bytes_sent": 12}
    for failure in (signin, denial):
        assert failure["actor_email"] is None and failure["actor_email_verified"] is False
        assert failure["details"] == {} and failure["decision"] == "deny"


class SelectedFiles(Rows):
    def with_for_update(self, *, of):
        self.locked = of
        return self


@pytest.fixture
def registered(h, monkeypatch):
    """Use the real registration projection and file checks with isolated persistence."""
    h.result = delivery.Delivery.model_validate(h.body)
    h.set = h.add(row("artifact_set", "set", artifact_set_type="analysis_results"))
    h.root = h.artifact(
        "root", prefix=True, key="", storage_uri="s3://fixture-source/", location_revision=2
    )
    h.file = h.artifact(
        "sold-file",
        key="reports/qc.pdf",
        storage_uri="s3://fixture-source/reports/qc.pdf",
        version_id="version-one",
    )
    h.receipt = h.add(
        row(
            "registration_receipt",
            "registration",
            receipt_sha256="d" * 64,
            registered_at=h.set.created_dt.isoformat(),
            registered_artifacts=[
                {"artifact_euid": r.euid, "storage_uri": r.json_addl["storage_uri"]}
                for r in (h.root, h.file)
            ],
            skipped_existing=[],
            outbox_event_euid="registration-event",
            analysis_snapshot={"schema": "dewey.analysis-registration/1"},
        )
    )
    edge = row("lineage", "root-membership")
    edge.parent_instance_uid = h.set.uid
    edge.child_instance_uid = h.root.uid
    edge.relationship_type = "artifact_set_member"
    h.query_rows = [edge]
    for record in (h.set, h.receipt, h.file):
        record.tenant_id = UUID(HQ)
    for record in (h.set, h.receipt, h.file, h.root, edge):
        record.euid_spec_version = SPEC_VERSION
    h.execution = {
        "target_tenant_id": HQ,
        "target_object_euid": "execution",
        "target_euid_spec_version": SPEC_VERSION,
    }
    h.event = {
        "analysis_euid": "execution",
        "command_id": GRANT["command_id"],
        "manifest_sha256": "f" * 64,
        "result_status": "succeeded",
    }
    h.original = h.service._artifact_response(h.file)
    h.snapshot = {
        "artifact_set": {
            "metadata": {
                "result_root_uri": "s3://fixture-source/",
                "euid_spec_versions": {"execution": SPEC_VERSION},
                "euid_tenant_ids": {"execution": HQ},
            },
            "members": [h.service._artifact_response(h.root), h.original],
        },
        "outbox_event": {"payload": h.event},
    }

    def receipt_for(service, session, *, field, value):
        assert service is h.service and session is h.session
        assert (field, value) == ("artifact_set_euid", "set")
        return h.receipt

    def original_registration(service, session, result_set, receipt):
        assert service is h.service and session is h.session
        assert result_set is h.set and receipt is h.receipt
        return h.snapshot

    def execution_relationship(session, source, execution_euid):
        assert session is h.session and source is h.set and execution_euid == "execution"
        return h.execution

    monkeypatch.setattr(registration, "receipt_for", receipt_for)
    monkeypatch.setattr(registration, "original_registration", original_registration)
    monkeypatch.setattr(registration, "_execution_relationship", execution_relationship)
    h.files = SelectedFiles([h.file])
    h.service._registry_query = lambda *a, **kw: h.files
    return h


def test_exact_registration_and_release_link_each_owner_version(registered, monkeypatch):
    h = registered
    result_set, files = delivery.bind_registration(h.service, h.session, h.result)
    assert result_set is h.set and files == [h.file] and h.files.locked is delivery.generic_instance
    share = row("share", "buyer-share")
    links = capture_references(delivery, monkeypatch)
    delivery.attach_release(h.service, h.session, share, result_set, h.result)
    assert h.edges[-1] == (result_set, share, "released_as_commercial_share")
    assert {spec.relationship_type for _, spec, _ in links} == {
        "authorized_by_atlas_release",
        "fulfills_atlas_test",
        "fulfills_atlas_order",
        "for_atlas_customer",
        "applies_atlas_terms",
        "released_to_atlas_recipient",
    }
    for linked, spec, call in links:
        assert linked is share and spec.assertion_provenance == h.result.manifest_sha256
        assert call.args[0] == "atlas" and call.args[2] == UUID(HQ)
        assert call.kwargs["target_euid_spec_version"] == h.result.euid_spec_versions[call.args[1]]


@pytest.fixture
def managed(registered, monkeypatch):
    h = registered
    h.service.create_share = h.create_share
    h.service._idempotency_replay = lambda session, **kw: None
    h.saved = []
    h.service._store_idempotency = lambda session, **kw: h.saved.append(kw)
    h.policy = row(
        "registry_policy", "file-policy", explicit_restriction=False, download={"scope": "internal"}
    )

    def policies(session, *, parents, relationship_type):
        assert session is h.session and parents == [h.file]
        assert relationship_type == "registry_policy"
        return {h.file.uid: [h.policy]}

    h.backend.list_children_many = policies
    h.links = capture_references(delivery, monkeypatch)
    return h


def test_service_persists_exact_immutable_release_and_targeted_grant(managed):
    h = managed
    result = h.post()
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["can_edit_policy"] is False and body["can_revive"] is False
    assert body["read_mode"] == "locked" and body["policy_revision"] == 1
    (grant,) = body["grants"]
    assert grant["recipient"] == GRANT["recipient_email"] and grant["target_euids"] == ["sold-file"]
    assert grant["max_accesses"] == grant["accesses_remaining"] == 3
    (share,) = [r for r in h.rows if r.type == "share"]
    assert (
        body["share_euid"] == share.euid
        and (h.set, share, "released_as_commercial_share") in h.edges
    )
    assert len(h.links) == 6
    assert share.json_addl["atlas_commercial_release"] == {
        "recipient": GRANT["recipient_email"],
        "files": {"sold-file": "version-one"},
        "version_ids": {"sold-file": "version-one"},
        "authorized_policy": {
            key: h.body[key]
            for key in (
                "schema_version",
                "audience",
                "content_mode",
                "delivery_modes",
                "read_mode",
                "expires_at",
                "max_accesses",
            )
        },
    }
    assert h.saved[0]["idempotency_key"] == HEADERS["Idempotency-Key"]
    assert delivery.current_grant() is None


def test_commercial_ticket_cannot_override_explicit_file_restriction(managed):
    h = managed
    h.policy.json_addl["explicit_restriction"] = True

    def query(model):
        if model is delivery.generic_instance_lineage:
            return Rows(h.query_rows)
        assert model is delivery.generic_instance.uid
        authority, files = delivery.current_grant()
        assert principal().subject == authority.subject() and files == {"sold-file"}
        return Rows([])  # No direct share permission for this principal.

    h.session.query = query
    result = h.post()
    assert (
        result.status_code == 403
        and result.json()["detail"] == "Dewey share permission is required"
    )
    assert not h.saved and not h.links and not any(r.type == "share" for r in h.rows)
    assert delivery.current_grant() is None


@pytest.mark.parametrize("expiry", [None, "2024-01-01T00:00:00Z", "2026-01-01"])
def test_service_issuance_needs_finite_future_zoned_expiry(managed, expiry):
    h = managed
    h.body["expires_at"] = expiry
    result = h.post()
    assert result.status_code == 409
    assert not h.saved and not h.links and not any(r.type == "share" for r in h.rows)


@pytest.mark.parametrize(
    "mismatch,reason",
    [
        ("digest", "registered manifest_sha256"),
        ("execution", "Ursa execution owner"),
        ("root", "registered root_tenant_id"),
        ("set", "registered tenant_id"),
        ("receipt", "registered receipt_tenant_id"),
        ("removed", "absent from the original or current"),
        ("not-original", "absent from the original or current"),
        ("prefix", "original registered path"),
        ("tenant", "invalid current tenant"),
        ("path", "current registered path"),
        ("version", "current registered path"),
        ("original-version", "original registered path"),
        ("missing-version", "original registered path"),
        ("non-success", "does not attest successful computation"),
    ],
)
def test_signed_package_cannot_substitute_execution_tenant_or_file(registered, mismatch, reason):
    h = registered
    if mismatch == "digest":
        h.event["manifest_sha256"] = "0" * 64
    elif mismatch == "execution":
        h.execution["target_tenant_id"] = FIRST
        h.snapshot["artifact_set"]["metadata"]["euid_tenant_ids"]["execution"] = FIRST
    elif mismatch in {"root", "set", "receipt"}:
        getattr(h, mismatch).tenant_id = UUID(FIRST)
    elif mismatch == "removed":
        h.files.rows.clear()
    elif mismatch == "not-original":
        h.snapshot["artifact_set"]["members"].remove(h.original)
    elif mismatch == "prefix":
        h.original["storage_kind"] = "prefix"
    elif mismatch == "tenant":
        h.file.tenant_id = UUID(FIRST)
    elif mismatch == "path":
        h.file.json_addl.update(key="new.pdf", storage_uri="s3://fixture-source/new.pdf")
    elif mismatch == "version":
        h.file.json_addl.update(version_id=None, location_revision=2)
    elif mismatch == "original-version":
        h.original["version_id"] = "version-two"
    elif mismatch == "missing-version":
        del h.original["version_id"]
    elif mismatch == "non-success":
        h.event["result_status"] = "failed"
    with pytest.raises(DeweyConflictError, match=reason):
        delivery.bind_registration(h.service, h.session, h.result)


def test_current_prefix_is_not_an_individual_sold_file(managed):
    h = managed
    h.file.json_addl["storage_kind"] = "prefix"
    result = h.post()
    assert result.status_code == 409 and "object-backed artifact" in result.json()["detail"]
    assert not h.saved and not h.links and not any(r.type == "share" for r in h.rows)


@pytest.mark.parametrize("mode", ["follow", "warn"])
def test_unversioned_release_requires_explicit_null_and_matching_location_revision(
    registered, mode
):
    h = registered
    h.body.update(read_mode=mode, max_accesses=None)
    h.body["files"][0].update(version_id=None, revision="2")
    h.file.json_addl.update(version_id=None, location_revision=2)
    h.original.update(version_id=None, location_revision=2)
    result = delivery.Delivery.model_validate(h.body)
    assert delivery.bind_registration(h.service, h.session, result) == (h.set, [h.file])
    assert h.post().status_code == 200
    _, (_, files), share = h.calls[0]
    assert files == {"sold-file"} and share["read_mode"] == mode
    assert share["grants"][0]["max_accesses"] is None
    # The same revision text cannot substitute a version for an unversioned object.
    h.file.json_addl["version_id"] = "2"
    with pytest.raises(DeweyConflictError, match="current registered path"):
        delivery.bind_registration(h.service, h.session, result)
    h.file.json_addl.update(version_id=None, location_revision=3)
    with pytest.raises(DeweyConflictError, match="current registered path"):
        delivery.bind_registration(h.service, h.session, result)


@pytest.mark.parametrize("revision", [None, 0, True])
def test_unversioned_file_requires_registered_location_revision(revision):
    with pytest.raises(DeweyConflictError):
        delivery.revision({"location_revision": revision})
