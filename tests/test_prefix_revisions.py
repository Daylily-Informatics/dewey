"""Exercise the registered local namespace and revision/receipt graph without storage I/O."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from daylily_tapdb.euid import HISTORICAL_SPEC_VERSION, SPEC_VERSION
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from dewey_service.prefix_revisions import (
    PrefixRevision,
    attach_prefix_revisions,
    local_coordinate,
    register_revision,
)
from dewey_service.registry_access import Principal, principal, principal_context
from dewey_service.tapdb_backend import (
    ARTIFACT_TEMPLATE,
    PREFIX_REVISION_TEMPLATE,
    REGISTRATION_RECEIPT_TEMPLATE,
)


@pytest.fixture(autouse=True)
def scoped_principal(service):
    tenant = uuid4()
    with principal_context(
        Principal(
            "fixture-service-operator",
            roles=("ADMIN",),
            service=True,
            registry_tenant=tenant,
            tenant_ids=(str(tenant),),
        )
    ):
        yield


@pytest.fixture()
def namespaces():
    return SimpleNamespace(
        local_storage_namespaces={
            "test": {
                "host": "test-host",
                "root": "/incoming",
                "producer_subjects": ["fixture-service-operator"],
            }
        }
    )


def sample():
    return dict(
        backend="local",
        namespace="test",
        storage_uri="test-host:/incoming/flow/",
        processing_context={
            "case_id": "CASE-5",
            "purpose": "sequencing_qc",
            "platform": "ONT",
            "data_use": "testing",
            "result_input_eligible": False,
        },
        manifest={"dataset_revision": "first", "members": []},
    )


def test_local_file_and_prefix_are_catalog_only(service, namespaces):
    assert local_coordinate(namespaces, "test", "test-host:/incoming/file", prefix=False) == (
        "test-host",
        "/incoming/file",
    )
    assert local_coordinate(namespaces, "test", "test-host:/incoming/flow/", prefix=True) == (
        "test-host",
        "/incoming/flow/",
    )
    with principal_context(Principal("other", roles=("READ_WRITE",), service=True)):
        with pytest.raises(HTTPException, match="authorized"):
            local_coordinate(namespaces, "test", "test-host:/incoming/file", prefix=False)


@pytest.mark.parametrize(
    "location",
    [
        "other:/incoming/",
        "test-host:/incoming/../root/",
        "test-host:/incoming-ish/",
        "test-host:/incoming/missing-slash",
        "test-host:/incoming//",
        "test-host:/incoming/./",
    ],
)
def test_reject_unregistered_coordinates(service, namespaces, location):
    with pytest.raises(ValueError):
        local_coordinate(namespaces, "test", location, prefix=True)


def test_revision_requires_supported_backend_and_identity():
    body = sample()
    for changes in (
        {"backend": "s3"},
        {"namespace": None},
        {"manifest": {}},
        {"processing_context": {}},
        {"manifest": {"dataset_revision": 1}},
    ):
        with pytest.raises(ValidationError):
            PrefixRevision.model_validate(body | changes)
    s3 = body | dict(backend="s3", namespace=None, storage_uri="s3://fixture/transfer/")
    assert PrefixRevision.model_validate(s3).backend == "s3"


def test_identity_is_per_prefix_and_revision_with_owner_labels(
    service, backend, monkeypatch, namespaces
):
    backend.tenant_id = str(principal().registry_tenant)
    backend.settings = namespaces
    body = sample()
    prefix = backend.create_instance(
        backend,
        template_code=ARTIFACT_TEMPLATE,
        name="test-prefix",
        json_addl={
            "storage_kind": "prefix",
            "namespace": "test",
            "storage_uri": body["storage_uri"],
        },
    )
    allocate = backend.create_instance

    def allocate_current(*args, **kwargs):
        row = allocate(*args, **kwargs)
        row.euid_spec_version = SPEC_VERSION
        return row

    def register(data, *, idempotency_key, receipt_only, registration_session):
        assert registration_session is backend and receipt_only
        assert data == {"kind": "prefix", "namespace": "test", "uri": body["storage_uri"]}
        return 200, {"euid": prefix.euid}

    def require(session, euid, *, action="metadata", lock=False):
        assert euid == prefix.euid
        assert (action, lock) in {("edit", True), ("metadata", False)}
        return prefix

    monkeypatch.setattr(service, "register_registry", register)
    monkeypatch.setattr(service, "_registry_record", require)
    monkeypatch.setattr(backend, "create_instance", allocate_current)
    app = FastAPI()
    router = APIRouter(prefix="/api/v1")
    attach_prefix_revisions(router, service)
    app.include_router(router)
    client = TestClient(app)
    path = "/api/v1/prefix-revisions"
    initial = client.post(path, json=body)
    assert initial.status_code == 201, initial.text
    response = initial.json()
    assert response["prefix_euid_spec_version"] == HISTORICAL_SPEC_VERSION
    assert response["euid_spec_version"] == SPEC_VERSION
    assert response["tenant_id"] == backend.tenant_id
    assert response["manifest"] == body["manifest"]
    assert client.get(path + "/" + response["revision_euid"]).json() == response
    assert register_revision(service, PrefixRevision(**body)) == (200, response)
    assert len(backend.instances[REGISTRATION_RECEIPT_TEMPLATE]) == 1
    assert len(backend.instances[PREFIX_REVISION_TEMPLATE]) == 1
    changed = body | {"processing_context": {"platform": "other"}}
    assert client.post(path, json=changed).status_code == 409
    revised = body | {"manifest": {"dataset_revision": "second"}}
    second = client.post(path, json=revised).json()
    assert second["prefix_euid"] == prefix.euid
    assert second["revision_euid"] != response["revision_euid"]
    assert second["receipt_euid"] != response["receipt_euid"]
    with principal_context(Principal("read-only", service=True, roles=("READ_ONLY",))):
        assert client.post(path, json=revised).status_code == 403
        assert client.get(path + "/" + response["revision_euid"]).status_code == 404


def test_frozen_prefix_requires_complete_exact_member_versions():
    from dewey_service.prefix_revisions import frozen_members

    with pytest.raises(HTTPException, match="local"):
        frozen_members(sample())
    s3 = {"backend": "s3", "storage_uri": "s3://fixture/transfer/"}
    exact = {"relative_key": "sub/one", "version_id": "first"}
    for members in (
        [],
        [exact, exact],
        [{"relative_key": "one"}],
        [exact | {"version_id": "null"}],
        [exact | {"relative_key": "../secret"}],
        [exact | {"relative_key": "/outside"}],
    ):
        with pytest.raises(HTTPException):
            frozen_members(s3 | {"manifest": {"members": members}})


def test_frozen_registration_and_partial_retention_resume(service, backend, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from dewey_service.storage import StorageError

    backend.tenant_id = str(principal().registry_tenant)
    uri = "s3://fixture/transfer/"
    prefix = backend.create_instance(
        backend,
        template_code=ARTIFACT_TEMPLATE,
        name="prefix",
        json_addl={"storage_kind": "prefix", "storage_uri": uri, "storage_backend": "s3"},
    )
    monkeypatch.setattr(service, "register_registry", lambda *a, **kw: (200, {"euid": prefix.euid}))
    monkeypatch.setattr(service, "_registry_record", lambda *a, **kw: prefix)
    monkeypatch.setattr(service, "registry_download", lambda **kw: kw)
    attempted = []

    def apply(**kwargs):
        attempted.append((kwargs["key"], kwargs["version_id"]))
        if kwargs["version_id"] == "later" and len(attempted) == 2:
            raise StorageError("declined")

    monkeypatch.setattr(service.storage, "set_retention", apply)
    app = FastAPI()
    router = APIRouter(prefix="/api/v1")
    attach_prefix_revisions(router, service)
    app.include_router(router)
    client = TestClient(app)
    path = "/api/v1/prefix-revisions"
    headers = {"Idempotency-Key": "registration"}
    members = [
        {"relative_key": "sub/one", "version_id": "first"},
        {"relative_key": "two", "version_id": "later"},
    ]
    manifest = {"dataset_revision": "frozen", "members": members}
    retention = {
        "mode": "GOVERNANCE",
        "retain_until": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
    }
    body = dict(
        backend="s3",
        storage_uri=uri,
        manifest=manifest,
        processing_context={"purpose": "sequencing_qc"},
        retention=retention,
    )
    created = client.post(path, json=body, headers=headers)
    assert created.status_code == 201, created.text
    first = created.json()
    assert first["retention"]["status"] == "partial"
    selected = path + "/" + first["revision_euid"]
    assert "retention" not in client.get(selected).json()
    resumed = client.post(path, json=body, headers=headers)
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["retention"]["status"] == "protected"
    assert resumed.json()["retention"]["receipt_euid"] == first["retention"]["receipt_euid"]
    assert attempted == [
        ("transfer/sub/one", "first"),
        ("transfer/two", "later"),
        ("transfer/two", "later"),
    ]
    assert client.post(selected + "/access", params={"relative_key": "added"}).status_code == 404
    result = client.post(selected + "/access", params={"relative_key": "sub/one"}).json()
    assert result["version_id"] == "first" and result["frozen_revision"] == first["revision_euid"]
    # Shared S3 versions across two selected revisions receive one retention call each.
    other = body | {"manifest": {**manifest, "dataset_revision": "frozen-again"}}
    issued = client.post(path, json=other, headers={"Idempotency-Key": "second"}).json()
    assert issued["retention"]["status"] == "protected"
    assert len(attempted) == 3


def test_registry_creates_a_local_file_and_set_without_storage_access(
    service, backend, namespaces, monkeypatch
):
    from unittest.mock import MagicMock

    from dewey_service.tapdb_backend import ARTIFACT_SET_TEMPLATE, normalize_instance_payload

    backend.settings = namespaces
    query = MagicMock()
    query.filter.return_value = query.order_by.return_value = query.limit.return_value = query
    query.all.return_value = []
    monkeypatch.setattr(service, "_registry_query", lambda *args, **kwargs: query)
    monkeypatch.setattr(
        service,
        "_registry_record",
        lambda session, euid, **kw: backend.find_by_euid(
            session, template_code=ARTIFACT_TEMPLATE, euid=euid
        ),
    )
    monkeypatch.setattr(
        service, "_require_storage", lambda: pytest.fail("Catalog-only registration used storage")
    )
    file = {"kind": "object", "uri": "test-host:/incoming/one", "namespace": "test"}
    status, registered = service.register_registry(
        file, idempotency_key="local-file", receipt_only=True
    )
    assert status == 201 and registered["kind"] == "object"
    with pytest.raises(ValueError, match="Only S3"):
        service.register_registry({**file, "version_id": "foreign"}, idempotency_key="foreign")
    status, group = service.register_registry(
        {"kind": "set", "name": "local members", "member_euids": [registered["euid"]]},
        idempotency_key="local-set",
        receipt_only=True,
    )
    assert status == 201 and group["kind"] == "set"
    row = backend.find_by_euid(backend, template_code=ARTIFACT_SET_TEMPLATE, euid=group["euid"])
    members = backend.list_children(backend, parent=row, relationship_type="artifact_set_member")
    assert len(members) == 1 and members[0].euid == registered["euid"]
    assert normalize_instance_payload(members[0])["storage_backend"] == "local"


def test_managed_config_preserves_the_exact_login_tenant_and_namespace(tmp_path):
    from dewey_service.settings import load_settings

    tenant = uuid4()
    path = tmp_path / "inputs.yaml"
    fingerprint = "a" * 64
    path.write_text(f"""
registry_service_principals:
  "{fingerprint}":
    tenant_id: "{tenant}"
    roles: [READ_WRITE]
    subject: fixture-service-operator
local_storage_namespaces:
  test:
    host: test-host
    root: /incoming
    producer_subjects: [fixture-service-operator]
""")
    settings = load_settings(path)
    assert settings.registry_service_principals[fingerprint]["tenant_id"] == str(tenant)
    assert (
        local_coordinate(settings, "test", "test-host:/incoming/file", prefix=False)[1]
        == "/incoming/file"
    )
    path.write_text(path.read_text().replace(str(tenant), "not-a-tenant"))
    with pytest.raises(ValidationError):
        load_settings(path)
