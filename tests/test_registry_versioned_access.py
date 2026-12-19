"""Exercise Dewey's registry and delivery contracts without external storage."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from daylily_tapdb import generic_instance
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from dewey_service.registry_access import principal, principal_context
from dewey_service.services import fsx_access
from dewey_service.storage import StorageObject
from dewey_service.tapdb_backend import ARTIFACT_TEMPLATE, PREFIX_REVISION_TEMPLATE
from tests.support.sharing_v12_fakes import READER, actor


def register(service, data, key="request"):
    return service.register_registry(data, idempotency_key=key, receipt_only=True)


@pytest.mark.parametrize(
    "data,reason",
    [
        ({"extra": "value"}, "Unknown"),
        ({"kind": "link"}, "kind must"),
        ({"kind": "prefix", "version_id": "version"}, "Only files"),
        ({"kind": "object", "version_id": "null"}, "Only files"),
        ({"kind": "object", "metadata": []}, "metadata must"),
        ({"kind": "object", "member_euids": ["item"]}, "Only sets"),
        ({"kind": "object", "uri": None}, "explicit"),
        ({"kind": "object", "uri": "s3://fixture/"}, "exact S3"),
        ({"kind": "object", "uri": "http://user@fixture.invalid/file"}, "without embedded"),
        ({"kind": "object", "uri": "file:///tmp/fixture"}, "HTTP"),
        ({"kind": "prefix", "uri": "https://fixture.invalid/"}, "HTTP"),
        ({"kind": "object", "uri": "https://fixture.invalid/file", "version_id": "v1"}, "Only S3"),
        ({"kind": "set", "namespace": "office"}, "selects"),
        ({"kind": "set", "name": ""}, "requires a name"),
        ({"kind": "set", "name": "files", "uri": "s3://fixture/files/"}, "requires a name"),
        ({"kind": "set", "name": "files", "member_euids": [1]}, "must be a list"),
    ],
)
def test_reject_ambiguous_registry_coordinates(service, data, reason):
    with pytest.raises(ValueError, match=reason):
        register(service, data)


def test_write_and_storage_attestation_are_distinct_rights(service):
    data = {"kind": "object", "uri": "s3://fixture/report", "registration_evidence": {"size": 5}}
    with actor(READER), pytest.raises(HTTPException, match="requires write"):
        register(service, data)
    with actor(), pytest.raises(HTTPException, match="Only an authorized service"):
        register(service, data)


def test_file_version_identity_and_receipt_replay(service):
    data = {
        "kind": "object",
        "uri": "s3://fixture/report",
        "version_id": "first",
        "registration_evidence": {"size": 5},
    }
    status, first = register(service, data)
    assert status == 201 and first["artifact_euid"] == first["euid"]
    assert "tenant_id" in first and first["euid_spec_version"]
    assert register(service, data) == (201, first)
    assert register(service, data, "again") == (200, first)
    status, second = register(service, {**data, "version_id": "second"}, "second")
    assert status == 201 and second["euid"] != first["euid"]


@pytest.fixture
def local_producer(service, backend):
    tenant = uuid4()
    backend.tenant_id = tenant
    with principal_context(replace(principal(), registry_tenant=tenant, tenant_ids=(str(tenant),))):
        yield


def test_local_members_and_sets_use_native_identities(service, backend, local_producer):
    backend.settings = SimpleNamespace(
        local_storage_namespaces={
            "office": {
                "host": "test-host",
                "root": "/incoming",
                "producer_subjects": ["fixture-service-operator"],
            }
        }
    )
    data = {"kind": "prefix", "namespace": "office", "uri": "test-host:/incoming/test/"}
    first = register(service, data)[1]
    assert register(service, data, "again") == (200, first)
    one = register(service, {**data, "kind": "object", "uri": data["uri"] + "report"}, "one")[1]
    status, group = register(
        service,
        {"kind": "set", "name": "test", "member_euids": [first["euid"], one["euid"], one["euid"]]},
        "set",
    )
    assert status == 201 and group["euid"] == group["artifact_set_euid"]
    assert group["kind"] == "set" and group["storage_uri"] is None
    assert (
        len([edge for edge in backend.lineages if edge.relationship_type == "artifact_set_member"])
        == 2
    )
    with pytest.raises(ValueError, match="nested sets"):
        register(service, {"kind": "set", "name": "bad", "member_euids": [group["euid"]]}, "nested")


def test_summary_retains_namespace_and_leaf_name(service, backend):
    record = artifact(
        backend, storage_backend="local", namespace="office", original_filename="selected"
    )
    summary = service._registry_payload(backend, record, details=False, summary=True)
    assert summary["namespace"] == "office" and summary["original_filename"] == "selected"
    assert "activity" not in summary
    with pytest.raises(ValueError, match="projection"):
        service.resolve_registry(record.euid, projection="unknown")


def artifact(backend, **changes):
    data = {
        "storage_kind": "object",
        "storage_backend": "s3",
        "bucket": "fixture",
        "key": "report",
        "storage_uri": "s3://fixture/report",
        "version_id": "first",
        "metadata": {"tags": ["keep"], "old": True},
        **changes,
    }
    return backend.create_instance(
        backend, template_code=ARTIFACT_TEMPLATE, name="item", json_addl=data
    )


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({}, "Editable"),
        ({"version_id": "second"}, "Editable"),
        ({"metadata": []}, "metadata must"),
        ({"metadata": {}, "add_tags": ["a"]}, "either"),
        ({"metadata_updates": None}, "JSON objects"),
        ({"metadata_updates": {"tags": []}}, "Use add_tags"),
        ({"add_tags": "bad"}, "arrays"),
        ({"add_tags": [" "]}, "nonempty"),
        ({"name": " "}, "empty"),
    ],
)
def test_metadata_rejects_identity_or_tag_replacement(service, backend, changes, reason):
    item = artifact(backend)
    with pytest.raises(ValueError, match=reason):
        service.update_registry(item.euid, changes, receipt_only=True)


def test_metadata_merge_preserves_order_and_issues_audit(service, backend):
    item = artifact(backend)
    receipt = service.update_registry(
        item.euid,
        {
            "metadata_updates": {"new": 1},
            "add_tags": ["keep", "new", "new", "other"],
            "name": "renamed",
        },
        receipt_only=True,
    )
    assert receipt["metadata"] == {"old": True, "new": 1, "tags": ["keep", "new", "other"]}
    assert item.name == "renamed" and item.json_addl["original_filename"] == "renamed"
    assert service.registry_section(item.euid, "metadata")["metadata"] == receipt["metadata"]
    assert any(edge.relationship_type == "has_storage_operation" for edge in backend.lineages)
    item.json_addl["metadata"]["tags"] = [1]
    with pytest.raises(ValueError, match="must be strings"):
        service.update_registry(item.euid, {"add_tags": ["no"]}, receipt_only=True)


def test_fsx_requirements_only_on_s3_and_audited_when_changed(service, backend, monkeypatch):
    item = artifact(backend)
    with pytest.raises(ValueError, match="immediate"):
        service.update_fsx_access(item.euid, "later")
    with pytest.raises(ValueError, match="apply to S3"):
        service.update_fsx_access(artifact(backend, storage_backend="local").euid, "immediate")
    decision = service.update_fsx_access(item.euid, "restore_allowed")
    assert decision["fsx_access"] == {
        "explicit": "restore_allowed",
        "effective": "restore_allowed",
        "source": "record",
        "source_euid": item.euid,
        "source_uri": "s3://fixture/report",
    }
    assert service.update_fsx_access(item.euid, "restore_allowed") == decision
    assert (
        len(
            [edge for edge in backend.lineages if edge.relationship_type == "has_storage_operation"]
        )
        == 1
    )
    monkeypatch.setattr(backend, "execute", Mock(return_value=SimpleNamespace(all=lambda: [])))
    cleared = service.update_fsx_access(item.euid, None)
    assert cleared["fsx_access"]["effective"] == "unreviewed"


def test_inherited_requirement_discloses_only_authorized_sources(service, backend, monkeypatch):
    visible, hidden, conflict = [artifact(backend) for _ in range(3)]
    local = artifact(backend, storage_backend="local")
    other = SimpleNamespace(
        type="artifact", json_addl={"storage_backend": "s3", "storage_kind": "unrelated"}
    )
    records = [visible, hidden, conflict, local, other]
    items = [{} for _ in records]
    decisions = [
        SimpleNamespace(uid=visible.uid, source_euid="visible", requirement="immediate"),
        SimpleNamespace(uid=hidden.uid, source_euid="hidden", requirement="restore_allowed"),
        SimpleNamespace(uid=conflict.uid, source_euid="other", requirement="unreviewed"),
    ]
    monkeypatch.setattr(
        backend,
        "execute",
        Mock(
            side_effect=[
                SimpleNamespace(all=lambda: decisions),
                SimpleNamespace(all=lambda: [("visible", "s3://fixture/")]),
            ]
        ),
    )
    fsx_access.include_access_decisions(backend, records, items)
    assert items[0]["fsx_access"]["source_uri"] == "s3://fixture/"
    assert items[1]["fsx_access"]["effective"] == "restore_allowed"
    assert items[1]["fsx_access"]["source_euid"] is None
    assert items[2]["fsx_access"]["source"] == "conflicting_prefixes"
    assert items[3:] == [{}, {}]


def test_fsx_query_scopes_inheritance_to_issuer_and_tenant():
    def sql(path):
        return str(
            fsx_access.search_column(generic_instance, path).compile(dialect=postgresql.dialect())
        )

    assert "starts_with" not in sql("fsx_access.explicit")
    effective = sql("fsx_access.effective")
    assert "starts_with" in effective and "IS NOT DISTINCT FROM" in effective
    assert "issuer_app_code" in effective and "domain_code" in effective


@pytest.fixture
def gateway(service, backend, storage, monkeypatch):
    """Scope this boundary to retrieval decisions and the actual issued receipts."""
    service.private_download_origin = "https://gateway.invalid"
    monkeypatch.setattr(
        service,
        "_registry_payload",
        lambda session, record: {**record.json_addl, "kind": record.json_addl["storage_kind"]},
    )
    monkeypatch.setattr(
        storage,
        "head_object",
        Mock(
            return_value=StorageObject(
                "fixture",
                "report",
                version_id="first",
                size=8,
                etag="etag",
                content_type="Application/PDF; binary",
            )
        ),
    )

    def download(**arguments):
        arguments.setdefault("ttl_seconds", 60)
        return service.registry_download(**arguments)

    return download


@pytest.mark.parametrize(
    "mode,requested", [("follow", None), ("warn", None), ("locked", "first"), (None, "first")]
)
def test_delivery_policy_and_issued_version(gateway, backend, storage, mode, requested):
    item = artifact(backend, registration_evidence={"full_object_sha256": "ab" * 32})
    result = gateway(euid=item.euid, read_mode=mode)
    assert result["delivery"] == "private_gateway" and result["expires_in"] == 60
    assert result["receipt_euid_spec_version"] and result["url"].endswith(result["receipt_euid"])
    assert result["download_completion_observed"] is False
    assert storage.head_object.call_args.kwargs["version_id"] == requested
    if mode == "warn":
        assert storage.head_object.call_args.kwargs["checksum_mode"] is True
        assert result["change_status"] == "unchanged"
    assert any(edge.relationship_type == "has_storage_operation" for edge in backend.lineages)


@pytest.mark.parametrize(
    "arguments,error,reason",
    [
        ({"read_mode": "old"}, ValueError, "Follow"),
        ({"relative_key": "outside"}, ValueError, "relative_key"),
        ({"expected_revision": "second"}, HTTPException, "revision changed"),
        ({"expected_location": ("s3://fixture/other", "first")}, HTTPException, "location changed"),
        ({"ttl_seconds": 0}, ValueError, "lifetime"),
        ({"ttl_seconds": 3601}, ValueError, "lifetime"),
        ({"frozen_revision": "revision", "read_mode": "locked"}, HTTPException, "exact S3"),
    ],
)
def test_delivery_rejects_wrong_file_constraints(gateway, backend, arguments, error, reason):
    with pytest.raises(error, match=reason):
        gateway(euid=artifact(backend).euid, **arguments)


def test_delivery_previews_pin_metadata(gateway, backend):
    result = gateway(
        euid=artifact(backend).euid,
        inline_preview=True,
        expected_revision="first",
        expected_location=("s3://fixture/report", "first"),
    )
    assert result["content_type"] == "application/pdf"
    assert result["etag"] == "etag" and result["size"] == 8 and result["version_id"] == "first"


@pytest.mark.parametrize(
    "fields,status",
    [
        ({"etag": None}, 503),
        ({"content_type": "text/html"}, 415),
        ({"size": None}, 413),
        ({"size": 52428801}, 413),
    ],
)
def test_delivery_preview_requires_allowed_type_size_and_validator(
    gateway, backend, storage, fields, status
):
    storage.head_object.return_value = replace(storage.head_object.return_value, **fields)
    with pytest.raises(HTTPException) as denied:
        gateway(euid=artifact(backend).euid, inline_preview=True)
    assert denied.value.status_code == status


def test_delivery_registered_prefix_and_frozen_revision(gateway, backend, storage):
    item = artifact(
        backend,
        storage_kind="prefix",
        key="reports/",
        storage_uri="s3://fixture/reports/",
        version_id=None,
    )
    revision = backend.create_instance(
        backend,
        template_code=PREFIX_REVISION_TEMPLATE,
        name="issued",
        json_addl={"manifest": {"dataset_revision": "first"}},
    )
    assert gateway(euid=item.euid)["delivery"] == "folder_browser"
    with pytest.raises(HTTPException, match="direct file policy"):
        gateway(euid=item.euid, read_mode="follow")
    args = {
        "euid": item.euid,
        "read_mode": "locked",
        "relative_key": "report",
        "frozen_revision": revision.euid,
    }
    with pytest.raises(HTTPException, match="exact S3"):
        gateway(**args)
    assert gateway(**args, version_id="first")["version_id"] == "first"
    assert storage.head_object.call_args.kwargs["key"] == "reports/report"
    assert any(
        edge.relationship_type == "frozen_access" and edge.parent_instance_uid == revision.uid
        for edge in backend.lineages
    )


def test_delivery_external_references_are_never_storage_reads(gateway, backend, storage):
    local = artifact(backend, storage_backend="local", storage_uri="test-host:/incoming/item")
    remote = artifact(
        backend, storage_backend="https", storage_uri="https://fixture.invalid/report"
    )
    with pytest.raises(HTTPException, match="transferred data"):
        gateway(euid=local.euid)
    with pytest.raises(ValueError, match="relative_key"):
        gateway(euid=remote.euid, relative_key="child")
    result = gateway(euid=remote.euid)
    assert result["delivery"] == "external_reference"
    assert result["url"] == "https://fixture.invalid/report"
    remote.json_addl["source_uri"] = "file:///tmp/fixture"
    with pytest.raises(ValueError, match="Unsupported"):
        gateway(euid=remote.euid)
    storage.head_object.assert_not_called()


def test_delivery_raw_uri_has_no_record_lineage(gateway, backend):
    with pytest.raises(ValueError, match="explicit S3"):
        gateway()
    with pytest.raises(ValueError, match="registered file"):
        gateway(uri="s3://fixture/report", read_mode="warn")
    result = gateway(uri="s3://fixture/report")
    assert result["delivery"] == "private_gateway" and result["euid"] is None
    assert not any(edge.relationship_type == "has_storage_operation" for edge in backend.lineages)


def test_delivery_shared_alias_honors_share_version_and_presign(
    gateway, backend, service, storage, monkeypatch
):
    item = artifact(backend)
    monkeypatch.setattr(
        service, "_storage_locations_batch", Mock(return_value=({("fixture", "report"): False}, {}))
    )
    monkeypatch.setattr(
        service,
        "authorize_shared_storage",
        Mock(
            return_value={
                "share_euid": "share",
                "target_euid": "target",
                "version_id": "first",
                "relative_key": "report",
            }
        ),
    )
    sign = Mock(return_value={"delivery": "share"})
    monkeypatch.setattr(service, "presign_share_object", sign)
    with pytest.raises(HTTPException, match="share controls"):
        gateway(euid=item.euid, read_mode="follow")
    with pytest.raises(HTTPException, match="direct Dewey"):
        gateway(euid=item.euid, inline_preview=True)
    with pytest.raises(ValueError, match="shared target"):
        gateway(uri="s3://fixture/report", version_id="second")
    assert gateway(euid=item.euid) == {"delivery": "share"}
    sign.assert_called_once_with("share", "target", relative_key="report", ttl_seconds=60)
    storage.head_object.assert_not_called()
