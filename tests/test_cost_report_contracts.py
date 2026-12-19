"""Offline contracts for billing observations, registry scope and authenticated views."""

from collections import Counter
from contextlib import nullcontext
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI, HTTPException
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from dewey_service import cost_reports as costs
from dewey_service.bucket_snapshot import BucketSnapshot
from dewey_service.registry_access import Principal, principal_context

DAY = date(2026, 11, 29)
NEXT = date(2026, 11, 30)
EMAIL = "reader@example.test"


@pytest.fixture
def settings():
    return SimpleNamespace(
        aws_profile="offline",
        cost_report_region="region",
        cost_report_account="test-account",
        cost_report_owned_buckets=["managed"],
        managed_storage_bucket="private",
        cost_report_recipient_alb="delivery",
        bucket_report_cache_bucket="cache",
        share_trusted_proxy_peer="testclient",
        share_ingress_assertion="test-assertion",
        share_ingress_assertion_header="X-Private-Test",
    )


@pytest.fixture
def athena(monkeypatch):
    client = Mock()
    client.start_query_execution.return_value = {"QueryExecutionId": "fixture-query"}
    client.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
    session = Mock()
    session.client.return_value = client
    monkeypatch.setattr(costs.boto3, "Session", lambda *, profile_name: session)
    return client


def test_athena_pagination_preserves_nulls_and_only_skips_first_header(
    settings, athena, monkeypatch
):
    sleeps = []
    monkeypatch.setattr(costs, "time", SimpleNamespace(sleep=sleeps.append))
    athena.get_query_execution.side_effect = [
        {"QueryExecution": {"Status": {"State": value}}} for value in ("RUNNING", "SUCCEEDED")
    ]

    def page(*rows):
        return {
            "ResultSet": {
                "ResultSetMetadata": {"ColumnInfo": [{"Name": "name"}, {"Name": "amount"}]},
                "Rows": [
                    {"Data": [{"VarCharValue": v} if v is not None else {} for v in row]}
                    for row in rows
                ],
            }
        }

    athena.get_paginator.return_value.paginate.return_value = [
        page(("name", "amount"), ("first", "2")),
        page(("second", None)),
    ]
    rows, execution = costs.query(settings, "SELECT name, amount WHERE root=?", ["a'b"])
    assert execution == "fixture-query"
    assert sleeps == [1]
    assert rows == [{"name": "first", "amount": "2"}, {"name": "second", "amount": None}]
    request = athena.start_query_execution.call_args.kwargs
    assert request["ExecutionParameters"] == ["'a''b'"]
    assert request["WorkGroup"] == "dewey-cost-reports"


@pytest.mark.parametrize("state", ["FAILED", "CANCELLED"])
def test_unsuccessful_query_never_reads_results(athena, settings, state):
    athena.get_query_execution.return_value = {
        "QueryExecution": {"Status": {"State": state, "StateChangeReason": "fixture failure"}}
    }
    with pytest.raises(HTTPException) as error:
        costs.query(settings, "SELECT 1", [])
    assert error.value.status_code == 503
    assert state.lower() in error.value.detail
    athena.get_paginator.assert_not_called()


def test_provider_failure_omits_internal_error_message(athena, settings):
    athena.start_query_execution.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "secret fixture"}}, "StartQueryExecution"
    )
    with pytest.raises(HTTPException) as error:
        costs.query(settings, "SELECT 1", [])
    assert error.value.status_code == 503
    assert "secret fixture" not in error.value.detail


def test_missing_billing_scope_rejected_before_query(athena, settings):
    settings.cost_report_account = ""
    with pytest.raises(HTTPException, match="billing region"):
        costs.query(settings, "SELECT 1", [])
    with pytest.raises(HTTPException, match="owned storage"):
        costs.cur_rows(settings, DAY, DAY, set())
    assert costs.prefix_cost_weights(settings, DAY, DAY, {"shared": {"future/": str(NEXT)}}) == {}
    athena.start_query_execution.assert_not_called()


def test_prefix_activity_distinguishes_missing_from_zero(monkeypatch, settings):
    def select(_, sql, parameters):
        assert parameters[-2:] == ["a/", "b/"]
        return [
            {"dt": str(day), "metric_name": metric, "root": root, "total": value}
            for day in (DAY, NEXT)
            for metric, value in (
                ("GetRequests", "2"),
                ("HeadRequests", "0"),
                ("BytesDownloaded", "128"),
            )
            for root in ("a/", "b/")
            if (day, metric, root) != (NEXT, "BytesDownloaded", "b/")
        ], "activity-query"

    monkeypatch.setattr(costs, "query", select)
    result = costs.prefix_report(settings, DAY, NEXT, "shared", "a/lane\na\nb/\nb/\na/")
    assert result["roots"] == ["a/", "b/"]
    first, second = result["rows"]
    assert first["coverage"] == "Complete"
    assert (first["gets"], first["heads"], first["bytes_downloaded"]) == (4, 0, 256)
    assert second["bytes_downloaded"] is None
    assert second["coverage"] == "b/ bytes_downloaded"


def test_weight_scope_obeys_registration_day_and_rejects_incompatible_totals(monkeypatch, settings):
    def read(_, sql, parameters, consume):
        for day in (DAY, NEXT):
            for root, amount in (("parent/", 5), ("parent/part/", 3), ("other/", 2), ("", 10)):
                consume(
                    {
                        "dt": str(day),
                        "bucket_name": "shared",
                        "aws_region": "region",
                        "storage_class": "STANDARD",
                        "metric_name": "StorageBytes",
                        "level": "prefix" if root else "bucket",
                        "root": root,
                        "amount": str(amount),
                    }
                )
        for bucket in ("whole", "incompatible"):
            for root, amount in (("", 8), ("part/", 9)):
                consume(
                    {
                        "dt": str(DAY),
                        "bucket_name": bucket,
                        "aws_region": "region",
                        "storage_class": "STANDARD",
                        "metric_name": "GetRequests",
                        "level": "prefix" if root else "bucket",
                        "root": root,
                        "amount": str(amount),
                    }
                )

    monkeypatch.setattr(costs, "read_query_rows", read)
    weights = costs.prefix_cost_weights(
        settings,
        DAY,
        NEXT,
        {
            "shared": {"parent/": str(NEXT), "parent/part/": str(DAY), "other/": str(DAY)},
            "whole": {"": str(DAY)},
            "incompatible": {"part/": str(DAY)},
        },
    )
    assert weights == {
        (str(DAY), "shared", "region", "STANDARD", "StorageBytes"): (5, 10),
        (str(NEXT), "shared", "region", "STANDARD", "StorageBytes"): (7, 10),
        (str(DAY), "whole", "region", "STANDARD", "GetRequests"): (8, 8),
    }


def registry_service(*events, locations=()):
    # TapDB owns the expression types. The fake replaces only the result cursors.
    session = Mock()
    session.query.return_value.filter.return_value.yield_per.return_value = [(e,) for e in events]
    backend = Mock(domain_code="fixture")
    backend.session_scope.side_effect = lambda *, commit: nullcontext(session)
    backend.templates.get_template.return_value = SimpleNamespace(uid="delivery-template")
    buckets, prefixes = Mock(), Mock()
    buckets.filter.return_value.distinct.return_value = [(None,), ("shared",), ("managed",)]
    prefixes.filter.return_value.yield_per.return_value = list(locations)
    service = Mock(backend=backend)
    service._registry_query.return_value.with_entities.side_effect = [buckets, prefixes]
    return service


def event(kind, **details):
    return {
        "event_type": kind,
        "actor_email": EMAIL.upper(),
        "actor_email_verified": True,
        "created_at": "2026-11-29T00:00:00Z",
        "details": details,
        "managed_origin": True,
        "trusted_tailnet": False,
    }


def test_events_distinguish_admissions_retries_origin_reads_and_public_delivery():
    service = registry_service(
        event("delivery_admitted"),
        event(
            "gateway_response_started",
            method="GET",
            bucket="objects",
            origin_operations=["GetObject"],
        ),
        event(
            "gateway_condition_result",
            method="HEAD",
            bucket="objects",
            origin_operations=["HeadObject"],
        ),
        event("gateway_disconnect_or_failure", server_bytes_sent="3"),
        event("gateway_response_completed", server_bytes_sent=7),
        event("archive_started", method="GET", origin_request_counts={"objects": {"GetObject": 2}}),
        dict(event("archive_completed", server_bytes_sent=11), trusted_tailnet=True),
        dict(
            event(
                "archive_interrupted",
                server_bytes_sent=2,
                origin_request_counts={"copies": {"GetObject": 1}},
            ),
            managed_origin=False,
        ),
        dict(event("delivery_admitted"), actor_email_verified=False),
        dict(
            event("gateway_setup_failed", bucket="objects", origin_operations=["HeadObject"]),
            actor_service="reader",
        ),
        dict(event("gateway_response_completed", server_bytes_sent=4), actor_email="invalid"),
    )
    usage, requests, egress = costs.event_usage(service, DAY, DAY)
    assert usage[EMAIL] == Counter(logical_accesses=1, transfer_attempts=2, bytes_served=23)
    assert usage["Unassigned"] == Counter(logical_accesses=1, bytes_served=4)
    assert requests[str(DAY), "objects", "GetObject"] == {EMAIL: 3}
    assert requests[str(DAY), "objects", "HeadObject"] == {EMAIL: 1, "Unassigned": 1}
    assert requests[str(DAY), "copies", "GetObject"] == {EMAIL: 1}
    assert egress[str(DAY)] == {EMAIL: 10, "Unassigned": 4}
    service.backend.session_scope.assert_called_once_with(commit=False)


def test_prefix_registration_uses_first_complete_utc_day_and_stable_locations():
    midnight = datetime(2026, 11, 29, tzinfo=UTC)
    later = midnight.replace(hour=9)
    service = registry_service(
        locations=[
            ("shared", "parent", None, later),
            ("shared", "parent/", "1", midnight),
            ("shared", "another", "1", later),
            ("shared", "moved", "2", midnight),
            ("shared", None, "1", midnight),
            ("other", "unregistered", None, midnight),
        ]
    )
    assert costs.registered_storage(service) == {
        "shared": {"parent/": str(DAY), "another/": str(NEXT)},
        "managed": {},
    }


@pytest.fixture
def reports(settings):
    app = FastAPI()
    app.state.settings = settings
    templates = Jinja2Templates(directory=Path(costs.__file__).parent / "templates")
    templates.env.globals["static_url"] = lambda file: "/static/" + file
    snapshot = BucketSnapshot(None, settings)
    snapshot.snapshot = {
        "slot": "2026-11-29T06:00:00+00:00",
        "refreshed_at": "2026-11-29T06:12:00+00:00",
        "scanned_bytes": 20,
        "executions": {},
        "start": "2026-11-01",
        "end": str(DAY),
        "billing_observations": [str(DAY)],
        "note": "Published charges",
        "query_id": "buckets",
        "bucket_charge_basis": "cur_whole_bucket_and_attributed",
        "rows": [],
    }
    service = registry_service(event("delivery_admitted"))
    costs.attach_cost_reports(app, service, settings, templates, snapshot)
    actor = Principal(
        subject="operator",
        email="operator@staff.example.invalid",
        internal=True,
        email_verified=True,
        identity_grant_id="fixture-session",
    )
    with (
        principal_context(actor),
        TestClient(app, headers={"X-Private-Test": "test-assertion"}) as client,
    ):
        yield client


def test_private_api_and_html_use_same_snapshot_date_and_cache_policy(reports):
    api = reports.get("/api/v1/reports/buckets")
    html = reports.get("/reports/buckets")
    assert api.status_code == html.status_code == 200
    assert api.headers["cache-control"] == html.headers["cache-control"] == "private, no-store"
    assert api.json()["end"] == str(DAY) and api.json()["start"] == "2026-11-01"
    assert api.json()["rows"] == html.context["rows"]
    assert "actor" not in api.json()
    assert ">operator@staff.example.invalid</a>" in html.text
    assert 'method="post" action="/auth/logout"' in html.text
    assert "S3 bucket costs" in html.text


def test_report_access_requires_private_ingress_and_a_human_session(reports):
    assert (
        reports.get("/api/v1/reports/buckets", headers={"X-Private-Test": "bad"}).status_code == 403
    )
    with principal_context(Principal(subject="service", service=True)):
        assert reports.get("/reports/buckets").status_code == 403


def test_prefix_landing_and_invalid_inputs_do_not_query_billing(reports, athena):
    assert "one recursive prefix" in reports.get("/reports/prefixes").text
    for path in (
        "prefixes",
        "prefixes?bucket=bad%2Fkey",
        "buckets?page=0",
        "sharing?start=2024-11-01&end=2024-10-01",
        "buckets?end=2999-01-01",
    ):
        assert reports.get("/api/v1/reports/" + path).status_code == 422
    athena.start_query_execution.assert_not_called()


def test_sharing_route_reports_usage_when_no_billing_observations(reports, athena):
    athena.get_paginator.return_value.paginate.return_value = []
    result = reports.get(
        "/api/v1/reports/sharing",
        params={"start": str(DAY), "end": str(DAY), "domain": "example.test"},
    )
    assert result.status_code == 200
    [row] = result.json()["rows"]
    assert row["logical_accesses"] == 1 and row["recipient"] == EMAIL
    assert row["request_cost"] == "0" and row["currency"] == ""
    assert result.json()["query_id"] == "fixture-query"


def test_empty_selection_requests_one_whole_bucket_without_prefix_filter(monkeypatch, settings):
    def select(_, sql, parameters):
        assert "dewey_costs.bucket_activity" in sql and "prefix_activity" not in sql
        assert parameters == [DAY, DAY, settings.cost_report_account, "shared"]
        return [], "bucket-query"

    monkeypatch.setattr(costs, "query", select)
    result = costs.prefix_report(settings, DAY, DAY, "shared", "")
    assert result["roots"] == [""]
    assert result["rows"][0]["coverage"] == "/ gets, / heads, / bytes_downloaded"
