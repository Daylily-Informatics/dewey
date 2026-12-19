"""A summary result carries an owner's identity without exposing the whole record."""

from unittest.mock import Mock
from uuid import uuid4

import pytest
from daylily_tapdb.euid import HISTORICAL_SPEC_VERSION, SPEC_VERSION
from fastapi import HTTPException

from dewey_service.tapdb_backend import ARTIFACT_SET_TEMPLATE, ARTIFACT_TEMPLATE


def test_summary_reports_independent_owner_versions_and_visible_count(service, backend):
    scope = backend.create_instance(
        backend,
        template_code=ARTIFACT_SET_TEMPLATE,
        name="collection",
        json_addl={"label": "results"},
    )
    scope.euid_spec_version = None
    item = backend.create_instance(
        backend,
        template_code=ARTIFACT_TEMPLATE,
        name="item",
        json_addl={
            "storage_kind": "object",
            "storage_backend": "s3",
            "bucket": "fixture",
            "key": "result",
            "storage_uri": "s3://fixture/result",
            "metadata": {"run_status": "processed", "private": "omitted"},
        },
    )
    item.euid_spec_version = SPEC_VERSION
    item.tenant_id = uuid4()
    session = Mock()
    counts = session.query.return_value.select_from.return_value.join.return_value
    counts.filter.return_value.group_by.return_value.all.return_value = [(scope.uid, 1)]
    collection, file = service._registry_summary_items(session, [scope, item])
    assert (
        collection["euid_spec_version"] == HISTORICAL_SPEC_VERSION
        and collection["tenant_id"] is None
    )
    assert collection["member_count"] == 1 and "members" not in collection
    assert file["euid_spec_version"] == SPEC_VERSION and file["tenant_id"] == str(item.tenant_id)
    assert file["run_status"] == "processed" and "metadata" not in file


@pytest.mark.parametrize("path", ["fsx_access.explicit", "fsx_access.effective"])
def test_fsx_summary_search_does_not_require_total_count(service, path):
    data = {
        "projection": "summary",
        "include_totals": False,
        "scopes": ["artifact"],
        "property_filters": [{"path": path, "op": "eq", "value": "immediate"}],
    }
    result = service.search_registry(data)
    assert result["items"] == [] and result["total"] is None and not result["has_more"]
    assert service.search_registry(data, counts_only=True)["total"] == 0


def test_browsing_respects_local_namespace_and_exact_storage_keys(service, monkeypatch):
    lookup = Mock(return_value={"kind": "prefix", "storage_backend": "local"})
    monkeypatch.setattr(service, "resolve_registry", lookup)
    browse = Mock(return_value={"items": []})
    monkeypatch.setattr(service, "registry_browse", browse)
    with pytest.raises(HTTPException, match="Local"):
        service.registry_contents("local")
    lookup.return_value = {"kind": "object"}
    with pytest.raises(ValueError, match="access action"):
        service.registry_contents("file")
    lookup.return_value = {"kind": "set", "members": [{"euid": "member"}]}
    assert service.registry_contents("group")["items"] == [{"euid": "member"}]
    browse.assert_not_called()
    lookup.return_value = {
        "kind": "prefix",
        "storage_backend": "s3",
        "storage_uri": "s3://fixture/root/",
    }
    service.registry_contents("prefix", relative_prefix="nested//name with spaces/")
    assert browse.call_args.args == ("s3://fixture/root/nested//name with spaces/",)
