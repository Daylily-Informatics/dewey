"""Isolated file history, policy and retention checks. No external storage access."""

import base64
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from daylily_tapdb.euid import SPEC_VERSION
from fastapi import HTTPException

from dewey_service.file_versions import (
    ProtectSelection,
    compare_file,
    link_file_version,
    protect_files,
    read_disposition,
    registered_versions,
)
from dewey_service.storage import S3StorageClient, StorageError, StorageObject
from dewey_service.tapdb_backend import ARTIFACT_TEMPLATE


def baseline(version=None):
    return {
        "storage_backend": "s3",
        "storage_kind": "object",
        "version_id": version,
        "bucket": "fixture",
        "key": "data",
        "storage_uri": "s3://fixture/data",
        "registration_evidence": {"size": 8, "full_object_sha256": "ab" * 32},
    }


def test_comparison_uses_exact_versions_or_full_evidence():
    original = baseline("version-old")
    observed = StorageObject("fixture", "data", version_id="version-new", size=8)
    assert read_disposition("follow", original, observed) == {"read_mode": "follow"}
    assert read_disposition("warn", original, observed)["change_status"] == "changed"
    assert (
        compare_file(original, StorageObject("fixture", "data", version_id="version-old"))
        == "unchanged"
    )
    assert compare_file(baseline(), StorageObject("fixture", "data", size=9)) == "changed"
    digest = base64.b64encode(bytes.fromhex("ab" * 32)).decode()
    for incomplete in (None, "COMPOSITE"):
        obj = StorageObject("fixture", "data", size=8, sha256=digest, checksum_type=incomplete)
        assert read_disposition("warn", baseline(), obj)["change_status"] == "unknown"
        with pytest.raises(HTTPException, match="cannot be established"):
            read_disposition("locked", baseline(), obj)
    exact = StorageObject("fixture", "data", size=8, sha256=digest, checksum_type="FULL_OBJECT")
    assert read_disposition("warn", baseline(), exact)["change_status"] == "unchanged"
    with pytest.raises(HTTPException, match="exact VersionId"):
        read_disposition("locked", baseline(), exact)


def test_retention_targets_an_exact_version_without_probes():
    requests = []
    adapter = object.__new__(S3StorageClient)
    actions = []
    adapter.authorization = lambda bucket, key, action: actions.append(action)
    adapter._client = SimpleNamespace(put_object_retention=lambda **data: requests.append(data))
    expiry = datetime.now(timezone.utc) + timedelta(days=1)
    request = dict(bucket="fixture", key="data", mode="GOVERNANCE", retain_until=expiry)
    with pytest.raises(ValueError, match="version"):
        adapter.set_retention(**request, version_id="null")
    assert not requests
    adapter.set_retention(**request, version_id="selected")
    assert actions == ["retention"]
    assert requests == [
        {
            "Bucket": "fixture",
            "Key": "data",
            "VersionId": "selected",
            "Retention": {"Mode": "GOVERNANCE", "RetainUntilDate": expiry},
        }
    ]


def test_history_and_partial_protection_recovery(service, backend, monkeypatch):
    backend.tenant_id = str(uuid4())
    records = {}
    for label in ("first", "second", "third"):
        item = backend.create_instance(
            backend, template_code=ARTIFACT_TEMPLATE, name=label, json_addl=baseline(label)
        )
        item.euid_spec_version = SPEC_VERSION
        link_file_version(service, backend, item)
        records[item.euid] = item
    first, second, third = records
    monkeypatch.setattr(service, "_registry_record", lambda session, euid, **kwargs: records[euid])

    def edit_record(db, session, record, action):
        assert action == "edit" and record.euid in records

    monkeypatch.setattr("dewey_service.tapdb_backend.require_record", edit_record)
    monkeypatch.setattr(service, "_authorize_receipt_records", lambda session, euids: None)
    versions = registered_versions(service, backend, first)
    assert set(versions) == set(records)
    assert versions[second]["euid_spec_version"] == SPEC_VERSION
    attempted = []

    def apply(**kwargs):
        label = kwargs["version_id"]
        attempted.append(label)
        if label == "third" and attempted.count(label) == 1:
            raise StorageError("declined")

    monkeypatch.setattr(service.storage, "set_retention", apply)
    selection = ProtectSelection(
        file_euids=[first, third],
        mode="GOVERNANCE",
        retain_until=datetime.now(timezone.utc) + timedelta(days=1),
    )
    initial = protect_files(service, first, selection, "request")
    assert initial["status"] == "partial"
    assert attempted == ["first", "third"]
    with pytest.raises(HTTPException, match="another selection"):
        protect_files(
            service, first, selection.model_copy(update={"file_euids": [second]}), "request"
        )
    result = protect_files(service, first, selection, "request")
    assert result["status"] == "protected"
    assert result["receipt_euid"] == initial["receipt_euid"]
    assert attempted == ["first", "third", "third"]


def test_policy_reference_preserves_original_version_and_actor(service, backend, monkeypatch):
    from dewey_service.file_versions import issue_view, read_view
    from dewey_service.registry_access import Principal, principal_context

    original = backend.create_instance(
        backend, template_code=ARTIFACT_TEMPLATE, name="file", json_addl=baseline("first")
    )
    monkeypatch.setattr(service, "_registry_record", lambda *a, **kw: original)
    monkeypatch.setattr(service, "registry_download", lambda **kw: kw)
    first = issue_view(service, original.euid, "warn")
    assert issue_view(service, original.euid, "warn") == first
    ref = first["read_reference_euid"]
    assert issue_view(service, original.euid, "locked")["read_reference_euid"] != ref
    result = read_view(service, ref, 120)
    assert result["euid"] == original.euid
    assert result["expected_location"] == ("s3://fixture/data", "first")
    assert result["read_mode"] == "warn"
    with principal_context(Principal("different-actor", roles=("ADMIN",))):
        with pytest.raises(HTTPException, match="Unknown file reference"):
            read_view(service, ref, 120)


def test_gateway_warn_uses_response_range_total_and_version():
    from dewey_service.file_versions import gateway_read_metadata

    original = {
        "bucket": "fixture",
        "key": "data",
        "read_mode": "warn",
        "registration_baseline": baseline("first"),
    }
    assert gateway_read_metadata(original, {"VersionId": "later"})["change_status"] == "changed"
    assert gateway_read_metadata(original, {"VersionId": "first"})["change_status"] == "unchanged"
    raw = original | {"registration_baseline": baseline()}
    data = {"ContentLength": 2, "ContentRange": "bytes 0-1/8"}
    assert gateway_read_metadata(raw, data)["change_status"] == "unknown"
