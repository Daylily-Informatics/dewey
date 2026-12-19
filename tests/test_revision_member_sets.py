"""Tenant and version boundaries for sequencing assignments."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from dewey_service import revision_member_sets as members


def request(**changes):
    return members.MemberAssignment.model_validate(
        {
            "row_key": "demux-row",
            "sheet_member_key": "sheet-row",
            "dataset_revision": "one",
            "files": [
                {
                    "artifact_euid": "reads",
                    "revision": "current",
                    "kind": "read_1",
                    "scope": "single_library",
                    **changes,
                }
            ],
        }
    )


def selection():
    file = SimpleNamespace(type="artifact", euid="reads", tenant_id="tenant")
    record = {
        "artifact_euid": "reads",
        "storage_kind": "object",
        "version_id": "current",
        "storage_uri": "s3://example/run/path",
        "metadata": {},
    }
    service = SimpleNamespace(
        backend=SimpleNamespace(list_children=lambda *a, **kw: [file]),
        _registry_record=lambda *a: file,
        _artifact_response=lambda obj: record,
    )
    snapshot = {
        "backend": "s3",
        "tenant_id": "tenant",
        "processing_context": {"platform": "ONT"},
        "storage_uri": "s3://example/run/",
        "manifest": {"dataset_revision": "one"},
    }
    return service, snapshot, record


def test_registered_set_and_immutable_member_pin():
    service, snapshot, record = selection()
    selected = members._selected(service, None, snapshot, "set", request())
    assert [item[1].euid for item in selected] == ["reads"]
    for change in (
        {"version_id": "other"},
        {"storage_uri": "s3://example/run-peer/path"},
        {"metadata": {"result_input_eligible": False}},
    ):
        service, snapshot, record = selection()
        record.update(change)
        with pytest.raises(HTTPException) as error:
            members._selected(service, None, snapshot, "set", request())
        assert error.value.status_code == 409


def test_mixed_member_requires_a_distinct_registered_subset():
    with pytest.raises(ValidationError):
        request(scope="registered_subset")
    with pytest.raises(ValidationError):
        request(
            scope="registered_subset", subset_of={"artifact_euid": "reads", "revision": "current"}
        )
    assert request(
        scope="registered_subset", subset_of={"artifact_euid": "parent", "revision": "v"}
    )


@pytest.mark.parametrize(
    ("service", "scope", "writable"),
    [(False, None, True), (True, object(), True), (True, None, False)],
)
def test_recipient_testing_and_read_only_principals_cannot_assign(
    monkeypatch, service, scope, writable
):
    actor = SimpleNamespace(
        service=service, owy_scope=scope, registry_tenant="tenant", writable=writable
    )
    monkeypatch.setattr(members, "principal", lambda: actor)
    with pytest.raises(HTTPException) as error:
        members.resolve(None, "revision", "set", request())
    assert error.value.status_code == 403
