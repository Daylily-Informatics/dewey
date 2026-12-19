"""Typed, tenant-bound file history, exact-version retention and batched relationships."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from dewey_service.file_versions import (
    FileView,
    ProtectSelection,
    compare_file,
    gateway_read_metadata,
    issue_view,
    link_file_version,
    protect_coordinate,
    protect_files,
    read_view,
    registered_versions,
)
from dewey_service.registry_access import principal, principal_context
from dewey_service.services.base import DeweyNotFoundError
from dewey_service.storage import StorageObject
from dewey_service.tapdb_backend import ARTIFACT_SET_TEMPLATE, ARTIFACT_TEMPLATE, TapDBBackend
from tests.support.sharing_v12_fakes import READER, actor
from tests.test_file_versions import baseline


def file(backend, version, **changes):
    return backend.create_instance(
        backend,
        template_code=ARTIFACT_TEMPLATE,
        name="entry",
        json_addl={**baseline(version), **changes},
    )


def group(backend):
    return backend.create_instance(
        backend, template_code=ARTIFACT_SET_TEMPLATE, name="group", json_addl={"label": "fixture"}
    )


def test_history_requires_exact_native_identity_and_filters_archived_entries(service, backend):
    item = file(backend, None)
    with pytest.raises(HTTPException, match="VersionId"):
        registered_versions(service, backend, item.euid)
    item = file(backend, "first")
    with pytest.raises(HTTPException, match="native file location"):
        registered_versions(service, backend, item.euid)
    old = file(backend, "old")
    for entry in [item, old]:
        link_file_version(service, backend, entry)
    old.bstatus = "archived"
    assert list(registered_versions(service, backend, item.euid)) == [item.euid]


def test_working_references_require_a_visible_native_s3_target(service, backend):
    with pytest.raises(HTTPException, match="S3 object"):
        issue_view(service, file(backend, None, storage_backend="local").euid, "follow")
    with pytest.raises(HTTPException, match="VersionId"):
        issue_view(service, file(backend, None).euid, "locked")
    with pytest.raises(HTTPException, match="Unknown"):
        read_view(service, "missing", 30)
    item = file(backend, "first")
    view = issue_view(service, item.euid, "follow")
    reference = view["read_reference_euid"]
    edge = next(edge for edge in backend.lineages if edge.relationship_type == "view_of")
    backend.delete_lineage(
        backend, parent=edge.parent_instance, child=item, relationship_type="view_of"
    )
    with pytest.raises(HTTPException, match="unavailable"):
        read_view(service, reference, 30)


def test_warn_rejects_invalid_digest_and_an_unselected_policy_does_not_claim_change():
    observed = StorageObject("fixture", "data", size=8, sha256="!!!", checksum_type="FULL_OBJECT")
    assert compare_file(baseline(), observed) == "unknown"
    assert gateway_read_metadata({"read_mode": "locked"}, {}) == {"read_mode": "locked"}
    with pytest.raises(ValueError, match="mode"):
        FileView(read_mode="invalid")


def test_exact_coordinate_retention_keeps_the_stronger_unexpired_protection(
    service, backend, storage, monkeypatch
):
    item = file(backend, "first")
    adapter = Mock()
    monkeypatch.setattr(storage, "set_retention", adapter)
    now = datetime.now(timezone.utc)

    def protect(mode, days):
        return protect_coordinate(
            service, backend, item, item.json_addl, mode, now + timedelta(days=days)
        )

    with pytest.raises(ValueError, match="stable"):
        protect_coordinate(service, backend, item, baseline(None), "GOVERNANCE", now)
    with pytest.raises(ValueError, match="future"):
        protect("GOVERNANCE", -1)
    first = protect("COMPLIANCE", 2)
    assert protect("GOVERNANCE", 1) == first
    assert adapter.call_count == 1
    extension = protect("GOVERNANCE", 3)
    assert adapter.call_count == 2 and extension["retention_mode"] == "COMPLIANCE"
    assert adapter.call_args.kwargs["version_id"] == "first"
    assert adapter.call_args.kwargs["retain_until"] == now + timedelta(days=3)
    assert len([edge for edge in backend.lineages if edge.relationship_type == "retention_of"]) == 1


def test_set_retention_rejects_invalid_selections_before_storage(
    service, backend, storage, monkeypatch
):
    scope = group(backend)
    item = file(backend, "first")
    missing = file(backend, None)
    for member in [item, missing]:
        backend.create_lineage(
            backend, parent=scope, child=member, relationship_type="artifact_set_member"
        )
    adapter = Mock()
    monkeypatch.setattr(storage, "set_retention", adapter)

    def protect(targets, days=1):
        selection = ProtectSelection(
            file_euids=targets,
            mode="GOVERNANCE",
            retain_until=datetime.now(timezone.utc) + timedelta(days=days),
        )
        return protect_files(service, scope.euid, selection, "request")

    with actor(READER), pytest.raises(HTTPException, match="write"):
        protect([item.euid])
    with pytest.raises(ValueError, match="distinct"):
        protect([item.euid, item.euid])
    with pytest.raises(HTTPException, match="visible"):
        protect(["outside"])
    with pytest.raises(ValueError, match="exact"):
        protect([missing.euid])
    with pytest.raises(ValueError, match="future"):
        protect([item.euid], -1)
    adapter.assert_not_called()
    assert protect([item.euid])["status"] == "protected"
    adapter.assert_called_once()


@pytest.mark.parametrize(
    "updates,reason",
    [
        ({"storage_kind": "prefix"}, "object-backed"),
        ({"storage_backend": "local"}, "s3-backed"),
        ({"version_id": None}, "exact registered"),
    ],
)
def test_storage_lock_requires_the_exact_object(service, updates, reason):
    with pytest.raises(ValueError, match=reason):
        service._lock_artifact_payload(
            artifact_payload=baseline("first") | updates,
            mode="GOVERNANCE",
            retain_until=datetime.now(timezone.utc),
        )


@pytest.fixture
def native(backend, service):
    db = object.__new__(TapDBBackend)
    db._template_query = lambda session, **params: backend._template_query(backend, **params)
    return db


def test_bulk_lineage_skips_existing_relationships_and_duplicates(native, service, backend):
    source, first, second = [file(backend, version) for version in ("source", "first", "second")]
    session = Mock()
    session.query.return_value.filter.return_value = [(source.uid, first.uid)]
    native.add_artifact_hierarchy(session, [])
    session.add_all.assert_not_called()
    with pytest.raises(DeweyNotFoundError):
        native.add_artifact_hierarchy(session, [(source.euid, "missing")])
    tenant = uuid4()
    with principal_context(replace(principal(), registry_tenant=tenant)):
        native.add_artifact_hierarchy(
            session, [(source.euid, entry.euid) for entry in (first, second, second)]
        )
    (edge,) = session.add_all.call_args.args[0]
    assert edge.parent_instance_uid == source.uid and edge.child_instance_uid == second.uid
    assert edge.tenant_id == tenant


def test_new_sets_only_link_visible_active_artifacts(native, service, backend):
    target = group(backend)
    item = file(backend, "version")
    session = Mock()
    native.populate_new_artifact_set(session, target, [])
    session.add_all.assert_not_called()
    with pytest.raises(DeweyNotFoundError):
        native.populate_new_artifact_set(session, target, ["missing"])
    item.bstatus = "archived"
    with pytest.raises(HTTPException, match="archived"):
        native.populate_new_artifact_set(session, target, [item.euid])
    item.bstatus = "active"
    native.populate_new_artifact_set(session, target, [item.euid, item.euid])
    (edge,) = session.add_all.call_args.args[0]
    assert edge.relationship_type == "artifact_set_member"
    assert edge.parent_instance_uid == target.uid and edge.child_instance_uid == item.uid
    native._template_query = Mock(return_value=None)
    assert native.visible_artifacts(session, euids=[item.euid]) == {}
