"""Exercise Atlas receipt ownership and access with isolated Dewey persistence."""

from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import create_autospec
from uuid import UUID

import pytest
from daylily_tapdb import generic_instance
from daylily_tapdb.euid import HISTORICAL_SPEC_VERSION, SPEC_VERSION
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from dewey_service import atlas_custody as custody
from dewey_service import atlas_documents as documents
from dewey_service import atlas_manifests as manifests
from dewey_service import atlas_session_records as records
from dewey_service import share_context
from tests.support.sharing_v12_fakes import OWNER, Harness, Rows, actor, row

HQ, FIRST, SECOND, OTHER = [str(UUID(int=i)) for i in range(1, 5)]
STAFF = replace(
    OWNER,
    groups=("daylily:internal-user",),
    tenant_ids=(HQ,),
    atlas_staff_customers=(FIRST, SECOND),
    atlas_staff_custody_tenant_id=HQ,
)
SCOPE = {
    "custody_tenant_id": HQ,
    "customer_tenant_ids": [FIRST, SECOND],
    "all_customers": False,
}
OP = "atlas-bulk-manifest:receipt:create"
META = {
    "atlas_document_role": "bulk_manifest",
    "registration_source": "atlas_bulk_receiving",
    "atlas_manifest_customer_tenant_ids": [FIRST, SECOND],
}
UPLOAD = "/api/v1/atlas/artifacts/upload-sessions"


@contextmanager
def documents_session():
    h = Harness()
    h.art = h.artifact(
        content_type="image/png",
        producer_system="atlas",
        original_filename="scan.png",
        version_id="version-one",
        key="scan.png",
        storage_uri="s3://fixture-source/scan.png",
    )
    h.art.euid_spec_version = SPEC_VERSION
    h.art.tenant_id = UUID(HQ)
    h.query_rows = [h.art]
    h.settings = SimpleNamespace(
        external_broker_handoff_exchange_url="https://login.example.test/delegate",
        share_application_origin="https://dewey.example.test",
        session_secret_key="fixture-only-signing-key",
        atlas_preview_origin="https://atlas.example.test",
        share_trusted_proxy_peer="testclient",
        share_ingress_assertion="private",
        share_public_ingress_assertion="public",
        share_public_ingress_assertion_header="X-Public",
        share_ingress_assertion_header="X-Private",
    )
    h.app = FastAPI()
    h.app.state.service = h.service
    h.app.state.settings = h.settings
    h.request = SimpleNamespace(app=h.app)
    h.actor = STAFF
    h.claims = {"delegated_tenant_id": HQ, "operation_id": OP, "accession_staff_scope": dict(SCOPE)}
    h.scope = custody.StaffScope.from_claims(h.claims, h.actor)
    h.receipt = h.add(
        row(
            "storage_operation",
            "registration-receipt",
            operation=documents.PROVENANCE_OPERATION,
            contract="dewey.atlas-registration/v1",
            calling_service="atlas",
            issuer=h.settings.external_broker_handoff_exchange_url,
            subject=STAFF.subject,
            email_verified=True,
            internal=True,
            email=STAFF.email,
            tenant_id=HQ,
            storage_uri=h.art.json_addl["storage_uri"],
            version_id=h.art.json_addl["version_id"],
        )
    )
    h.link(h.session, parent=h.art, child=h.receipt, relationship_type="has_storage_operation")
    with actor(STAFF):
        yield h


@pytest.fixture
def h():
    with documents_session() as session:
        yield session


def client(h, monkeypatch, check=None):
    h.delegations = []

    @asynccontextmanager
    async def delegated(request, operation, resource, *, calling_service):
        h.delegations.append((operation, resource, calling_service))
        with actor(h.actor), records.permission_request(h.actor, check):
            yield h.actor, h.claims

    monkeypatch.setattr(documents, "delegated", delegated)
    documents.attach_atlas_documents(h.app)
    return TestClient(h.app)


SESSION_OPERATION = "atlas-session-record:print-operation"
SESSION_META = {
    "atlas_document_role": "session_record",
    "registration_source": "atlas_receiving",
    "receiving_operation": SESSION_OPERATION,
}
SESSION_PDF = {
    "artifact_type": "other",
    "original_filename": "accessioning-session-record.pdf",
    "producer_system": "atlas",
    "content_type": "application/pdf",
    "lock_after_import": False,
    "metadata": SESSION_META,
}


def test_session_record_binds_permission_custody_and_original_reservation(h, monkeypatch):
    policy = h.add(row("registry_policy", "file-policy"))
    h.service._registry_policy = lambda *a: policy
    checks = []
    reservation = {}

    def verify():
        checks.append(h.claims["operation_id"])
        return {"hipaa": True, "subject": h.actor.subject}

    def create(**kwargs):
        provenance = documents.registration_context_value()
        reservation.update(atlas_registration=provenance, metadata=SESSION_META)
        key = records.key_for(h.service, provenance)
        bucket = h.service.managed_storage_bucket
        assert records.reserved(h.service, bucket, key)
        assert records.allowed_storage(h.service, h.actor, bucket, key, "upload", None)
        assert not records.allowed_storage(h.service, h.actor, bucket, key, "download", None)
        assert not records.allowed_storage(
            h.service, h.actor, bucket, key + "/other", "upload", None
        )
        return 201, {"upload_token": "test-reservation"}

    def complete(**kwargs):
        original = documents.require_upload_registrant(reservation)
        documents.retain_registration(
            h.service,
            h.session,
            artifact=h.art,
            provenance=original,
            payload=h.art.json_addl,
            document_role="session_record",
        )
        return 201, {"artifact_euid": h.art.euid, "metadata": SESSION_META}

    h.service.create_upload_session = create
    h.service.complete_upload_session = complete
    http = client(h, monkeypatch, verify)
    h.claims["operation_id"] = SESSION_OPERATION + ":create"
    opened = http.post(
        UPLOAD, headers={"Idempotency-Key": h.claims["operation_id"]}, json=SESSION_PDF
    )
    assert opened.json()["custody_policy"] == "dewey.atlas-session-record/1"
    assert not records.authorized(h.actor)
    h.claims["operation_id"] = SESSION_OPERATION + ":complete"
    saved = http.post(
        UPLOAD + "/complete",
        headers={"Idempotency-Key": h.claims["operation_id"]},
        json={"metadata": SESSION_META, "upload_token": opened.json()["upload_token"]},
    )
    assert saved.json()["custody_policy"] == "dewey.atlas-session-record/1"
    assert checks == [SESSION_OPERATION + ":create", SESSION_OPERATION + ":complete"]
    assert policy.json_addl["explicit_restriction"] is True
    for item in (h.art, h.edges[-1][1]):
        assert item.json_addl[records.MARKER] is True
        assert item.json_addl[records.TENANT] == HQ
    assert not records.authorized(h.actor)


@pytest.mark.parametrize("grant", [{}, {"hipaa": False}, {"hipaa": "true"}, {"subject": "other"}])
def test_missing_or_changed_hipaa_permission_blocks_reservation(h, monkeypatch, grant):
    h.claims["operation_id"] = SESSION_OPERATION + ":create"
    h.service.create_upload_session = lambda **kwargs: pytest.fail("No PUT may be issued")
    decision = {"subject": STAFF.subject, "hipaa": True, **grant} if grant else {}
    result = client(h, monkeypatch, lambda: decision).post(
        UPLOAD, headers={"Idempotency-Key": h.claims["operation_id"]}, json=SESSION_PDF
    )
    assert result.status_code == 403


@pytest.mark.parametrize(
    "changes",
    [
        {"service": True},
        {"recipient_only": True},
        {"token_euid": "personal-token"},
        {"email": "staff@elsewhere.invalid"},
        {"email_verified": False},
    ],
)
def test_hipaa_decision_does_not_replace_verified_human_requirements(changes):
    person = replace(STAFF, **changes)
    with records.permission_request(person, lambda: {"subject": person.subject, "hipaa": True}):
        assert_status(403, records.require_permission, person)
        assert not records.authorized(person)


def test_authorization_is_bound_to_actor_not_inherited_by_admin_or_share(h):
    with records.permission_request(STAFF, lambda: {"subject": STAFF.subject, "hipaa": True}):
        records.require_permission(STAFF)
        for person, action, allowed in (
            (STAFF, "metadata", True),
            (STAFF, "download", True),
            (STAFF, "edit", False),
            (STAFF, "share", False),
            (replace(STAFF, subject="other"), "download", False),
        ):
            clause = records.record_access(generic_instance, person, action)
            values = clause.compile(dialect=postgresql.dialect()).params.values()
            assert records.MARKER in values and (records.TENANT in values) is allowed
        path = records.prefix(h.service) + "file/original.pdf"
        bucket = h.service.managed_storage_bucket
        assert not records.allowed_storage(h.service, STAFF, bucket, path, "download", None)
        assert not records.allowed_storage(h.service, STAFF, bucket, path, "download", h.art)
        h.art.json_addl.update({records.MARKER: True, "bucket": bucket, "key": path})
        assert records.allowed_storage(h.service, STAFF, bucket, path, "download", h.art)
        assert_status(
            403, h.service._protected_share_path, h.session, bucket, path, action="metadata"
        )


def test_protected_record_requires_both_login_and_registry_access(h, monkeypatch):
    from dewey_service.services import registry

    h.art.json_addl.update({records.MARKER: True, records.TENANT: HQ})
    del h.service._registry_record
    h.service.authorize_shared_storage = lambda *a, **k: pytest.fail("A share cannot grant access")

    def resolve():
        rows = iter((Rows([]), Rows([h.art])))
        h.service._registry_query = lambda *a, **kw: next(rows)
        return h.service._registry_record(h.session, h.art.euid, action="download")

    assert_status(403, resolve)
    admissions = []

    def registry_acl(backend, session, item, action):
        assert records.authorized(STAFF)
        admissions.append((item, action))
        if len(admissions) == 1:
            raise HTTPException(403, "Dewey permission denied")

    monkeypatch.setattr(registry, "require_record", registry_acl)
    with records.permission_request(STAFF, lambda: {"subject": STAFF.subject, "hipaa": True}):
        assert_status(403, resolve)
    with records.permission_request(STAFF, lambda: {"subject": STAFF.subject, "hipaa": True}):
        assert resolve() is h.art
    assert admissions == [(h.art, "download"), (h.art, "download")]


def test_session_record_token_cannot_be_completed_as_another_file(h):
    stage = SESSION_OPERATION + ":complete"
    h.claims["operation_id"] = stage
    with (
        records.permission_request(STAFF, lambda: {"subject": STAFF.subject, "hipaa": True}),
        documents.registration_context(h.request, STAFF, h.claims, SESSION_META, stage),
    ):
        original = dict(documents.registration_context_value())
        for change in ({"session_record_slot": None}, {"session_record_slot": "other"}):
            token = {"atlas_registration": {**original, **change}, "metadata": SESSION_META}
            assert_status(403, documents.require_upload_registrant, token)


def capture_references(module, monkeypatch):
    # TapDB owns parsing and persistence. Fixture labels never claim to be real EUIDs.
    links = []
    target = create_autospec(module.TapDBObjectTarget)

    def persist(session, record, spec):
        links.append((record, spec, target.call_args))

    monkeypatch.setattr(module, "TapDBObjectTarget", target)
    monkeypatch.setattr(module, "attach_observed_reference", persist)
    return links


def assert_status(code, call, *args, **kwargs):
    with pytest.raises(HTTPException) as exc:
        call(*args, **kwargs)
    assert exc.value.status_code == code


@pytest.mark.parametrize("media", ["text/csv", "text/tab-separated-values"])
@pytest.mark.parametrize("include_hq", [False, True])
def test_manifest_upload_pins_original_actor_slot_and_all_customers(
    h, monkeypatch, media, include_hq
):
    customers = [HQ, FIRST] if include_hq else [FIRST, SECOND]
    metadata = dict(META, atlas_manifest_customer_tenant_ids=customers)
    h.claims["accession_staff_scope"]["customer_tenant_ids"] = customers
    token = {}

    def create(**kwargs):
        assert kwargs["idempotency_key"] == OP
        token["atlas_registration"] = initial = documents.registration_context_value()
        assert initial["manifest_customers"] == customers
        key = manifests.key_for(h.service, initial)
        bucket = h.service.managed_storage_bucket
        assert manifests.reserved(h.service, bucket, key)
        assert not manifests.reserved(h.service, "other", key)
        assert manifests.uploading(h.service, bucket, key, "upload")
        assert not manifests.uploading(h.service, bucket, key + "/changed", "metadata")
        assert not manifests.uploading(h.service, bucket, key, "download")
        return 201, {"upload_token": "fixture"}

    policy = h.add(row("registry_policy", "file-policy"))
    h.service._registry_policy = lambda *a: policy

    def complete(**kwargs):
        retained = documents.require_upload_registrant(token)
        assert retained["operation_id"] == OP
        assert manifests.uploading(
            h.service,
            h.service.managed_storage_bucket,
            manifests.key_for(h.service, retained),
            "metadata",
        )
        documents.retain_registration(
            h.service,
            h.session,
            artifact=h.art,
            provenance=retained,
            payload=h.art.json_addl,
            document_role="bulk_manifest",
        )
        return 200, {"metadata": metadata, "artifact_euid": h.art.euid}

    h.service.create_upload_session = create
    h.service.complete_upload_session = complete
    http = client(h, monkeypatch)
    response = http.post(
        UPLOAD,
        headers={"Idempotency-Key": OP},
        json={
            "artifact_type": "document",
            "original_filename": "orders.csv",
            "content_type": media,
            "metadata": metadata,
        },
    )
    assert response.json()["custody_policy"] == "dewey.daylily-bulk-manifest/1"
    h.claims["operation_id"] = OP.replace(":create", ":complete")
    saved = http.post(
        UPLOAD + "/complete",
        headers={"Idempotency-Key": h.claims["operation_id"]},
        json={"metadata": metadata, "upload_token": response.json()["upload_token"]},
    )
    assert saved.json()["record_url"].endswith("/records/" + h.art.euid)
    assert h.art.json_addl["atlas_bulk_manifest"] and policy.json_addl["explicit_restriction"]
    assert h.art.json_addl["atlas_shared_customer_tenant_ids"] == [t for t in customers if t != HQ]
    assert (h.art.json_addl.get("atlas_manifest_shared_custody_tenant_id") == HQ) is include_hq
    assert h.edges[-1][2] == "has_storage_operation"
    assert h.edges[-1][1].json_addl["manifest_slot"] == token["atlas_registration"]["manifest_slot"]
    assert documents.registration_context_value() is None


@pytest.mark.parametrize(
    "ids,code",
    [
        (None, 422),
        ([], 422),
        (["invalid"], 422),
        ([SECOND, FIRST], 422),
        ([FIRST, FIRST], 422),
        ([str(UUID(int=0))], 403),
        ([FIRST, OTHER], 403),
    ],
)
def test_manifest_rejects_incomplete_or_noncanonical_customer_set(h, ids, code):
    assert_status(
        code,
        manifests.binding,
        dict(META, atlas_manifest_customer_tenant_ids=ids),
        h.scope,
        OP,
        OP,
        STAFF,
    )


@pytest.mark.parametrize(
    "scope,operation,key,source",
    [
        (False, OP, OP, "atlas_bulk_receiving"),
        (True, "other", OP, "atlas_bulk_receiving"),
        (True, "unsafe:create", "unsafe:create", "atlas_bulk_receiving"),
        (True, OP + ":wrong", OP + ":wrong", "atlas_bulk_receiving"),
        (True, OP, OP, "other"),
    ],
)
def test_manifest_binds_only_signed_receiving_operation(h, scope, operation, key, source):
    assert_status(
        403,
        manifests.binding,
        dict(META, registration_source=source),
        h.scope if scope else None,
        operation,
        key,
        STAFF,
    )


@pytest.mark.parametrize(
    "change",
    [
        {"subject": "other"},
        {"email": "new@staff.example.invalid"},
        {"tenant_id": OTHER},
        {"initial_custody_tenant_id": OTHER},
        {"manifest_slot": "another-slot"},
        {"manifest_customers": [FIRST]},
    ],
)
def test_manifest_completion_requires_original_human_and_binding(h, change):
    assert documents.require_upload_registrant({}) is None
    with documents.registration_context(h.request, STAFF, h.claims, META, OP):
        token = {"atlas_registration": dict(documents.registration_context_value(), **change)}
        assert_status(403, documents.require_upload_registrant, token)
        assert_status(403, documents.require_upload_registrant, {})
    assert_status(403, documents.require_upload_registrant, token)


@pytest.mark.parametrize(
    "action,person,restrictions,include_hq",
    [
        ("metadata", STAFF, True, False),
        ("download", replace(STAFF, atlas_staff_customers=(HQ, SECOND)), True, True),
        ("metadata", replace(STAFF, atlas_all_customers=True), False, True),
        ("edit", STAFF, False, False),
        ("metadata", None, False, False),
        ("download", OWNER, False, False),
    ],
)
def test_manifest_registry_clause_restricts_mixed_evidence(
    action, person, restrictions, include_hq
):
    clause = manifests.record_access(generic_instance, person, action)
    query = clause.compile(dialect=postgresql.dialect())
    assert ("<@" in str(query)) is restrictions
    assert (HQ in query.params.values()) is include_hq
    assert "atlas_bulk_manifest" in query.params.values()


@pytest.mark.parametrize(
    "role,content,status",
    [
        ("tube_scan", "text/csv", 422),
        ("bulk_manifest", "application/pdf", 422),
        ("paperwork", "application/pdf", 403),
    ],
)
def test_upload_checks_media_and_write_access_before_issuing_session(
    h, monkeypatch, role, content, status
):
    h.actor = replace(STAFF, roles=("READ_ONLY",))
    result = client(h, monkeypatch).post(
        UPLOAD,
        headers={"Idempotency-Key": OP},
        json={
            "artifact_type": "document",
            "original_filename": "receipt",
            "content_type": content,
            "metadata": {"atlas_document_role": role},
        },
    )
    assert result.status_code == status
    assert not h.commits


@pytest.mark.parametrize(
    "actor_change,claims",
    [
        ({"service": True}, {}),
        ({"email_verified": False}, {}),
        ({"groups": ()}, {}),
        ({}, {}),
        ({}, {"accession_staff_scope": dict(SCOPE, all_customers="yes")}),
    ],
)
def test_staff_claims_reject_service_unverified_and_incomplete_grants(actor_change, claims):
    assert_status(403, custody.StaffScope.from_claims, claims, replace(STAFF, **actor_change))


@pytest.mark.parametrize("value", ["unknown", [None], ["unknown"]])
def test_malformed_file_association_fails_closed(h, value):
    h.art.json_addl["atlas_shared_customer_tenant_ids"] = value
    assert_status(409, custody.associated_customers, h.art)


@pytest.mark.parametrize("ids", [[FIRST, FIRST], [FIRST, str(UUID(int=0))]])
def test_shared_assignment_rejects_duplicate_and_nil_tenants(ids):
    with pytest.raises(ValidationError):
        custody.SharedCustody(
            customer_tenant_ids=ids,
            verification_euid="verification",
            verification_euid_spec_version=SPEC_VERSION,
        )


def assignment(shared):
    subject = {"verification_euid": "verification", "verification_euid_spec_version": SPEC_VERSION}
    if shared:
        return custody.SharedCustody(customer_tenant_ids=[SECOND, FIRST], **subject)
    return custody.ChangeCustody(source_tenant_id=HQ, destination_tenant_id=FIRST, **subject)


@pytest.mark.parametrize("shared", [False, True])
def test_custody_transfer_receipt_links_verified_decision_and_replays(h, monkeypatch, shared):
    links = capture_references(custody, monkeypatch)
    request = assignment(shared)
    endpoint = (
        "/api/v1/atlas/artifacts/" + h.art.euid + ("/shared-custody" if shared else "/custody")
    )
    http = client(h, monkeypatch)
    saved = {}
    h.service._idempotency_replay = lambda session, **kw: saved.get(kw["fingerprint"])

    def store(session, fingerprint, response, **kw):
        saved[fingerprint] = SimpleNamespace(response=response)

    h.service._store_idempotency = store
    h.claims["operation_id"] = key = "verification-key"
    for _ in range(2):
        response = http.post(
            endpoint, json=request.model_dump(mode="json"), headers={"Idempotency-Key": key}
        )
        result = response.json()
        assert result["artifact_euid"] == h.art.euid
        assert result["destination_tenant_id"] == (HQ if shared else FIRST)
        assert result["euid_spec_version"] == SPEC_VERSION
        assert result["receipt_euid_spec_version"] == HISTORICAL_SPEC_VERSION
        assert h.delegations[-1][1] == request.resource(h.art.euid)
    assert len(saved) == len(links) == 1
    receipt, spec, target = links[0]
    assert receipt.euid == result["receipt_euid"]
    assert spec.relationship_type == "authorized_by_verification"
    assert target.args == ("atlas", "verification", UUID(HQ), "verification")
    assert target.kwargs == {"target_euid_spec_version": SPEC_VERSION}
    if shared:
        assert result["customer_tenant_ids"] == [FIRST, SECOND]
        assert_status(403, custody.require_file_scope, h.art, UUID(HQ), None)
    assert h.commits == 2


@pytest.mark.parametrize(
    "variant,code",
    [
        ("wrong_key", 403),
        ("readonly", 403),
        ("unknown_customer", 403),
        ("unauthorized_share", 403),
        ("same", 422),
        ("missing", 409),
        ("removed_customer", 409),
        ("omitted_current", 409),
        ("shared_to_single", 409),
        ("stale_custody", 409),
        ("outside", 403),
        ("missing_receipt", 409),
    ],
)
def test_transfer_rejects_loss_of_custody_or_scope(h, variant, code):
    h.service._idempotency_replay = lambda *a, **kw: None
    request = assignment(variant in {"unauthorized_share", "removed_customer", "omitted_current"})
    if variant == "wrong_key":
        h.claims["operation_id"] = "different"
    if variant == "readonly":
        h.actor = replace(STAFF, roles=("READ_ONLY",))
    if variant == "unknown_customer":
        request.destination_tenant_id = UUID(OTHER)
    if variant == "unauthorized_share":
        h.claims["accession_staff_scope"]["customer_tenant_ids"] = [FIRST]
    if variant == "same":
        request.source_tenant_id = UUID(FIRST)
    if variant == "missing":
        h.art.json_addl["producer_system"] = "dewey"
        h.art.tenant_id = None
    if variant in {"removed_customer", "omitted_current"}:
        h.claims["accession_staff_scope"]["all_customers"] = True
        if variant == "removed_customer":
            h.art.json_addl["atlas_shared_customer_tenant_ids"] = [OTHER]
        else:
            h.art.json_addl["atlas_custody_tenant_id"] = OTHER
    if variant == "shared_to_single":
        h.art.json_addl["atlas_shared_customer_tenant_ids"] = [FIRST, SECOND]
    if variant in {"stale_custody", "outside"}:
        h.art.json_addl["atlas_custody_tenant_id"] = OTHER if variant == "outside" else SECOND
    if variant == "missing_receipt":
        h.edges.clear()
    assert_status(
        code, custody.transfer, h.service, h.settings, h.actor, h.claims, h.art.euid, request, OP
    )
    assert h.commits == 0


def install_preview(h, media="application/pdf", delivery="private_gateway"):
    def access(**kw):
        assert kw["euid"] == h.art.euid and kw["inline_preview"]
        assert kw["expected_location"] == (h.art.json_addl["storage_uri"], "version-one")
        return {
            "delivery": delivery,
            "url": "https://dewey.example.test/access",
            "content_type": media,
            "size": 43,
            "expires_in": kw["ttl_seconds"],
            "receipt_euid": "file-access",
            "receipt_euid_spec_version": SPEC_VERSION,
        }

    h.service.registry_download = access


@pytest.mark.parametrize(
    "change",
    [
        {"contract": "unrecognized"},
        {"issuer": "other"},
        {"subject": ""},
        {"calling_service": "other"},
        {"email_verified": False},
        {"storage_uri": "changed"},
        {"version_id": "replaced"},
        {"tenant_id": None},
    ],
)
def test_preview_and_transfer_require_original_signed_provenance(h, change):
    h.receipt.json_addl.update(change)
    assert_status(403, documents.preview, h.service, h.settings, h.art.euid)
    assert_status(409, custody.registered_source, h.service, h.session, h.art, h.settings)


@pytest.mark.parametrize(
    "change",
    [
        {"email": "recipient@outside.example"},
        {"internal": False},
        {"tenant_id": OTHER},
    ],
)
def test_preview_without_staff_scope_excludes_other_registrations(h, change):
    h.receipt.json_addl.update(change)
    assert_status(403, documents.preview, h.service, h.settings, h.art.euid)


@pytest.mark.parametrize(
    "variant,code",
    [
        ("missing", 403),
        ("multiple", 403),
        ("foreign", 403),
        ("direct", 403),
        ("prefix", 415),
        ("local", 415),
        ("set", 415),
        ("no-origin", 503),
    ],
)
def test_file_preview_rejects_unavailable_or_ambiguous_original(h, variant, code):
    if variant == "missing":
        h.edges.clear()
    if variant == "multiple":
        h.edges.extend(list(h.edges))
    if variant == "foreign":
        h.art.json_addl["atlas_custody_tenant_id"] = OTHER
    if variant == "direct":
        install_preview(h, delivery="url")
    if variant == "prefix":
        h.art.json_addl["storage_kind"] = "prefix"
    if variant == "local":
        h.art.json_addl["storage_backend"] = "local"
    if variant == "set":
        h.art.type = "artifact_set"
    if variant == "no-origin":
        h.settings.share_application_origin = None
    assert_status(code, documents.preview, h.service, h.settings, h.art.euid)


@pytest.mark.parametrize("media,scope", [("application/pdf", True), ("image/png", False)])
def test_preview_details_return_exact_access_receipt(h, monkeypatch, media, scope):
    install_preview(h, media)
    if not scope:
        h.claims.pop("accession_staff_scope")
    response = client(h, monkeypatch).post(f"/api/v1/records/{h.art.euid}/atlas-preview")
    assert response.status_code == 200
    preview = response.json()
    assert preview["access_receipt_euid"] == "file-access"
    assert preview["access_receipt_euid_spec_version"] == SPEC_VERSION
    assert preview["original_filename"] == "scan.png"
    assert ("raster" in preview) is (media == "application/pdf")
    if "raster" in preview:
        assert preview["raster"]["url"] == preview["download_url"] + "/pdf-page-1.png"


@pytest.mark.parametrize(
    "variant,code",
    [
        ("private", 200),
        ("public", 403),
        ("public-header", 403),
        ("untrusted", 403),
        ("peer", 403),
        ("unmanaged", 403),
        ("pdf", 415),
    ],
)
def test_scan_thumbnail_only_streams_approved_private_receipt(h, monkeypatch, variant, code):
    from fastapi import Response

    from dewey_service import private_download

    install_preview(h, media="application/pdf" if variant == "pdf" else "image/png")
    monkeypatch.setattr(
        share_context,
        "current_share_audit_context",
        lambda: {
            "trusted_tailnet": variant != "untrusted",
            "managed_origin": variant != "unmanaged",
            "public_recipient": variant == "public",
        },
    )
    if variant == "peer":
        h.settings.share_trusted_proxy_peer = "different-peer"
    streamed = []

    def stream(receipt, request, service):
        streamed.append(receipt)
        return Response(b"scan", media_type="image/png")

    monkeypatch.setattr(private_download, "stream_current_receipt", stream)
    header = "X-Public" if variant == "public-header" else "X-Private"
    response = client(h, monkeypatch).post(
        f"/api/v1/records/{h.art.euid}/atlas-preview?representation=image",
        headers={header: "fixture"},
    )
    assert response.status_code == code
    assert streamed == (["file-access"] if code == 200 else [])


class FileRows(Rows):
    def __init__(self, rows):
        super().__init__(rows)
        self.criteria = []

    def filter(self, *criteria):
        self.criteria.extend(criteria)
        return self

    def add_columns(self, expression):
        self.custody_sql = expression.compile(dialect=postgresql.dialect())
        return self


@pytest.mark.parametrize("scope", ["none", "restricted", "all"])
def test_existing_file_search_preserves_owner_scope_and_paginates(h, monkeypatch, scope):
    if scope == "none":
        h.claims.pop("accession_staff_scope")
    if scope == "all":
        h.claims["accession_staff_scope"]["all_customers"] = True
    matches = FileRows([(h.art, HQ), (h.art, FIRST)])
    h.service._registry_query = lambda *a, **kw: matches
    http = client(h, monkeypatch)
    response = http.post("/api/v1/atlas/artifacts/search", json={"text": "SCAN%", "page_size": 1})
    assert response.status_code == 200
    result = response.json()
    assert result["has_more"] and len(result["items"]) == 1
    assert result["items"][0]["custody_tenant_id"] == HQ
    compiled = [c.compile(dialect=postgresql.dialect()) for c in matches.criteria]
    assert any("scan/%" in c.params.values() for c in compiled)
    # The registry clause also enforces the current principal's grants. The
    # additional filter on the selected association must reflect the delegation.
    explicit = [
        c
        for c in compiled
        if "atlas_shared_customer_tenant_ids" in c.params.values()
        and "atlas_bulk_manifest" not in c.params.values()
    ]
    assert (any([FIRST, SECOND] in c.params.values() for c in explicit)) is (scope == "restricted")
    assert h.settings.external_broker_handoff_exchange_url in matches.custody_sql.params.values()
    matches.rows = []
    assert http.get("/api/v1/atlas/artifacts/missing").status_code == 404
    h.art.tenant_id = None
    matches.rows = [(h.art, FIRST)]
    record = http.get("/api/v1/atlas/artifacts/" + h.art.euid).json()
    assert record["tenant_id"] is None and record["custody_tenant_id"] == FIRST
    assert record["euid_spec_version"] == SPEC_VERSION


def test_malformed_custodian_reports_evidence_conflict(h):
    h.art.json_addl["atlas_custody_tenant_id"] = "unreadable"
    assert_status(409, documents.preview, h.service, h.settings, h.art.euid, scope=h.scope)
    assert_status(409, custody.effective_custody, h.art, h.receipt)
