"""Result registration must bind explicitly declared paths and immutable storage versions."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dewey_service.registered_multiqc_digest import SOURCE
from dewey_service.sequencer_run_contracts import AnalysisResultArtifact
from dewey_service.services.base import DeweyConflictError
from dewey_service.storage import S3StorageClient, StorageObject
from dewey_service.tapdb_backend import ARTIFACT_TEMPLATE


def declaration(key="report", **fields):
    return AnalysisResultArtifact(
        logical_name=key,
        artifact_role="report",
        relative_path=key,
        storage_uri="s3://fixture/" + key,
        **fields,
    )


def request(*artifacts):
    entries = [
        {
            "relative_path": item.relative_path,
            "result_s3_uri": item.storage_uri,
            "artifact_role": item.artifact_role,
            "storage_kind": item.storage_kind,
            "importable": True,
        }
        for item in artifacts
    ]
    return SimpleNamespace(
        metadata={
            "artifact_manifest_rows": entries,
            "artifact_lineage": [],
            "entity_owner_systems": {},
            "registration_contract": "analysis_results.v1",
        },
        artifacts=artifacts,
        sample_identifiers=[],
    )


def test_prefix_result_retains_the_exact_boundary_without_object_lookup(
    service, storage, monkeypatch
):
    probe = Mock()
    monkeypatch.setattr(storage, "head_object", probe)
    prefix = declaration("reports/", storage_kind="prefix")
    assert service._native_artifact_associations(request(prefix)) == []
    assert service._preflight_result_artifacts([prefix]) == [
        (prefix, None, prefix.storage_uri, "reports/")
    ]
    probe.assert_not_called()


@pytest.mark.parametrize(
    "row,reason",
    [
        ({"storage_kind": "other"}, "object or prefix"),
        ({"storage_kind": "prefix"}, "safe exact"),
        ({"relative_path": "report/", "storage_kind": "prefix"}, "match all"),
        ({"relative_path": "../report"}, "safe exact"),
    ],
)
def test_malformed_result_paths_are_not_normalized(service, row, reason):
    data = request(declaration())
    data.metadata["artifact_manifest_rows"][0].update(row)
    with pytest.raises(ValueError, match=reason):
        service._native_artifact_associations(data)


def test_result_authority_rejects_file_directory_conflicts(service):
    with pytest.raises(ValueError, match="hierarchy directory"):
        service._native_artifact_associations(request(declaration(), declaration("report/nested")))
    prefix = declaration("report/", storage_kind="prefix")
    data = request(prefix)
    data.artifacts = [declaration("report/")]
    with pytest.raises(ValueError, match="disagrees"):
        service._native_artifact_associations(data)


@pytest.mark.parametrize(
    "observation,reason",
    [
        ({"bucket": "different"}, "identity"),
        ({"key": "other"}, "identity"),
        ({"version_id": "later"}, "version"),
        ({"size": 3}, "size mismatch"),
        ({"sha256": "b" * 64}, "checksum"),
    ],
)
def test_preflight_keeps_registered_file_evidence_exact(
    service, storage, monkeypatch, observation, reason
):
    base = StorageObject("fixture", "report", version_id="first", size=2, sha256="a" * 64)
    monkeypatch.setattr(storage, "head_object", Mock(return_value=replace(base, **observation)))
    with pytest.raises(ValueError, match=reason):
        service._preflight_result_artifacts(
            [declaration(version_id="first", size_bytes=2, sha256="a" * 64)]
        )


def test_result_batch_authority_only_permits_declared_metadata(service, storage, monkeypatch):
    adapter = object.__new__(S3StorageClient)

    def response(*, bucket, key, version_id):
        adapter._check(bucket, key, "metadata")
        with pytest.raises(PermissionError):
            adapter._check(bucket, key, "download")
        with pytest.raises(PermissionError):
            adapter._check(bucket, "another", "metadata")
        return StorageObject(bucket, key, version_id=version_id, size=-1)

    monkeypatch.setattr(storage, "head_object", response)
    with pytest.raises(ValueError, match="nonnegative"):
        service._preflight_result_artifacts([declaration()])


def payload(service, version):
    data = {
        "storage_uri": "s3://fixture/report",
        "storage_kind": "object",
        "storage_backend": "s3",
        "bucket": "fixture",
        "key": "report",
        "version_id": version,
        "size": 2,
        "metadata": {"relative_path": "report", "artifact_role": "report"},
    }
    data["artifact_identity_key"] = service._artifact_identity_key(data)
    return data


def test_reuse_is_exact_per_version_and_does_not_choose_between_ambiguous_euids(service, backend):
    first = payload(service, "first")
    entries = [
        backend.create_instance(
            backend, template_code=ARTIFACT_TEMPLATE, name="existing", json_addl=first
        )
        for _ in range(2)
    ]
    assert entries[0].euid != entries[1].euid
    with pytest.raises(DeweyConflictError, match="Multiple"):
        service._assert_no_conflicting_artifact(backend, payload=first)
    with pytest.raises(DeweyConflictError, match="Multiple"):
        list(service._register_analysis_files(backend, [first]))
    second = payload(service, "second")
    created, reused = list(service._register_analysis_files(backend, [second, second]))
    assert created[1] is reused[1] and not created[2] and reused[2]
    assert list(service._register_analysis_files(backend, [second])) == [reused]
    assert list(service._register_analysis_files(backend, [])) == []


def test_supplemental_digest_preserves_original_declaration(service, backend):
    data = payload(service, "first")
    enriched = {
        **data,
        "metadata": {**data["metadata"], "sha256_evidence": SOURCE},
        "checksums": {"sha256": "a" * 64},
    }
    row = backend.create_instance(
        backend, template_code=ARTIFACT_TEMPLATE, name="retained", json_addl=enriched
    )
    service._assert_artifact_matches(row, data)
    with pytest.raises(DeweyConflictError, match="immutable"):
        service._assert_artifact_matches(row, {**data, "checksums": {"sha256": "b" * 64}})


def test_missing_registration_template_stops_lookup_and_batch(service, backend, monkeypatch):
    data = payload(service, "first")
    monkeypatch.setattr(backend, "_template_query", Mock(return_value=None))
    with pytest.raises(RuntimeError, match="Missing template"):
        service._assert_no_conflicting_artifact(backend, payload=data)
    with pytest.raises(RuntimeError, match="Missing template"):
        list(service._register_analysis_files(backend, [data]))
