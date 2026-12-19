"""UTC publisher, offline Lambda entrypoint and snapshot reader contracts."""

import asyncio
import gzip
import io
import json
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from botocore.exceptions import ClientError

from dewey_service import bucket_snapshot, cost_reports
from dewey_service.bucket_cache_job import contract, financial, queries
from dewey_service.bucket_snapshot import BucketSnapshot, scope_records

SLOT = datetime(2026, 11, 29, 6, tzinfo=UTC)
DAY = SLOT.date()
FIRST = DAY - timedelta(days=30)
KEY = contract.manifest_key(SLOT)


class Clock(datetime):
    current = SLOT + timedelta(minutes=30)

    @classmethod
    def now(cls, tz):
        return cls.current.astimezone(tz)


@pytest.fixture
def cache(monkeypatch):
    monkeypatch.setattr(bucket_snapshot, "datetime", Clock)
    settings = SimpleNamespace(
        aws_profile="offline",
        bucket_report_cache_bucket="cache",
        cost_report_region="region",
        managed_storage_bucket="owned",
        cost_report_owned_buckets=["second-owned"],
    )
    snapshot = BucketSnapshot(object(), settings)
    snapshot.client = Mock()
    return snapshot


def error(code):
    return ClientError(
        {"ResponseMetadata": {"HTTPStatusCode": code}, "Error": {"Code": str(code)}},
        "fixture-storage",
    )


def scope(monkeypatch):
    registrations = {
        "owned": {"not-shared/": str(FIRST)},
        "shared": {
            "family/subtree/child/": "2026-10-01",
            "family/": "2026-11-07",
            "family/child/unneeded/": "2026-11-09",
            "": "2026-11-12",
            "future/": "2027-01-01",
        },
    }
    counts = {(str(DAY), "request-only", "GetObject"): Counter({"recipient": 2, "Unassigned": 3})}
    monkeypatch.setattr(cost_reports, "registered_storage", lambda service: registrations)
    monkeypatch.setattr(cost_reports, "event_usage", lambda service, start, end: ({}, counts, {}))


def test_scope_publishes_only_disjoint_registration_windows_and_no_recipients(monkeypatch, cache):
    scope(monkeypatch)
    rows = list(scope_records(cache.service, cache.settings, SLOT))
    assert [(r["bucket_name"], r["owned"]) for r in rows if r["kind"] == "bucket"] == [
        ("owned", True),
        ("request-only", False),
        ("second-owned", True),
        ("shared", False),
    ]
    assert [(r["root"], r["first_day"], r["stop_day"]) for r in rows if r["kind"] == "prefix"] == [
        ("family/subtree/child/", str(FIRST), "2026-11-07"),
        ("family/", "2026-11-07", "2026-11-12"),
        ("", "2026-11-12", "2026-11-30"),
    ]
    assert rows[-1] == {
        "kind": "request",
        "day": str(DAY),
        "bucket_name": "request-only",
        "operation": "GetObject",
        "count": 5,
    }
    assert "recipient" not in json.dumps(rows)
    cache.settings.managed_storage_bucket = ""
    with pytest.raises(ValueError, match="managed storage"):
        list(scope_records(cache.service, cache.settings, SLOT))


@pytest.mark.parametrize("empty", [True, False])
def test_publisher_writes_once_per_slot_with_generation_condition(monkeypatch, cache, empty):
    scope(monkeypatch)
    if empty:
        cache.client.head_object.side_effect = error(404)
    else:
        cache.client.head_object.return_value = {
            "Metadata": {"generation": (SLOT - timedelta(days=1)).isoformat()},
            "ETag": "old",
        }
    cache.publish_scope(SLOT)
    cache.publish_scope(SLOT)
    cache.client.head_object.assert_called_once_with(Bucket="cache", Key=KEY)
    cache.client.put_object.assert_called_once()
    request = cache.client.put_object.call_args.kwargs
    assert request["Key"] == "scope/06/manifest.jsonl.gz"
    assert request["Metadata"] == {"generation": SLOT.isoformat()}
    assert request["ContentEncoding"] == "gzip"
    assert request["ContentType"] == "application/x-ndjson"
    if empty:
        assert request["IfNoneMatch"] == "*" and "IfMatch" not in request
    else:
        assert request["IfMatch"] == "old" and "IfNoneMatch" not in request
    rows = [json.loads(line) for line in gzip.decompress(request["Body"]).splitlines()]
    assert rows and all(r["generation"] == SLOT.isoformat() for r in rows)
    assert rows[-1]["count"] == 5


def test_existing_generation_and_stale_writer_do_not_overwrite(cache, monkeypatch):
    cache.client.head_object.return_value = {"Metadata": {"generation": SLOT.isoformat()}}
    cache.publish_scope(SLOT)
    assert cache.published_slot == SLOT
    scope(monkeypatch)
    cache.client.head_object.side_effect = error(404)
    cache.publish_scope(SLOT - timedelta(hours=6))
    cache.client.put_object.assert_not_called()
    assert cache.published_slot == SLOT


def test_publisher_recognizes_condition_race_and_propagates_provider_errors(cache, monkeypatch):
    scope(monkeypatch)
    cache.client.head_object.side_effect = error(403)
    with pytest.raises(ClientError):
        cache.publish_scope(SLOT)
    cache.client.head_object.side_effect = error(404)
    cache.client.put_object.side_effect = [error(503), error(412)]
    with pytest.raises(ClientError):
        cache.publish_scope(SLOT)
    assert cache.published_slot is None
    cache.publish_scope(SLOT)
    assert cache.published_slot == SLOT


def test_refresh_connects_to_declared_cache_and_respects_etag(cache, monkeypatch):
    client = cache.client
    cache.client = None
    session = Mock()
    session.return_value.client.return_value = client
    monkeypatch.setattr(bucket_snapshot.boto3, "Session", session)
    cache.settings.cost_report_region = ""
    with pytest.raises(ValueError, match="region"):
        cache.synchronize()
    session.assert_not_called()
    cache.settings.cost_report_region = "region"
    client.head_object.return_value = {"Metadata": {"generation": SLOT.isoformat()}}
    client.get_object.side_effect = [
        error(404),
        {"Body": io.BytesIO(gzip.compress(b'{"rows":[]}')), "ETag": "active"},
        error(304),
        error(403),
    ]
    cache.synchronize()
    assert cache.snapshot is None
    cache.synchronize()
    assert cache.snapshot == {"rows": []}
    cache.synchronize()
    assert cache.etag == "active" and cache.snapshot == {"rows": []}
    client.get_object.assert_called_with(
        Bucket="cache", Key=contract.SNAPSHOT_KEY, IfNoneMatch="active"
    )
    with pytest.raises(ClientError):
        cache.synchronize()
    session.assert_called_once_with(profile_name="offline")
    session.return_value.client.assert_called_once_with("s3", region_name="region")


@pytest.mark.parametrize("failure", [True, False])
def test_maintenance_waits_after_success_or_transient_failure(cache, monkeypatch, failure, caplog):
    intervals = []

    async def tick(operation):
        assert operation == cache.synchronize
        if failure:
            raise RuntimeError("temporary")

    async def stop_after_first_cycle(seconds):
        intervals.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr(
        bucket_snapshot, "asyncio", SimpleNamespace(to_thread=tick, sleep=stop_after_first_cycle)
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cache.maintain())
    assert intervals == [300]
    assert ("synchronization failed" in caplog.text) is failure


def test_pending_and_unconfigured_are_distinct(cache):
    assert "pending" in cache.view(DAY, DAY, 1, api=True)["note"]
    cache.bucket = ""
    assert "not been configured" in cache.view(DAY, DAY, 1, api=True)["note"]


@pytest.mark.parametrize("whole", [True, False])
def test_browser_totals_cover_every_filtered_page_separately_by_currency(cache, whole):
    amounts = dict(billed="0.25", allocated="0.75", in_scope="1")
    if whole:
        amounts["whole_bucket_billed"] = "3"
    today = [dict(amounts, date=str(DAY), currency="USD", bucket=f"test-{i}") for i in range(101)]
    today.append(dict(amounts, date=str(DAY), currency="EUR", bucket="euro"))
    cache.snapshot = {
        "rows": [dict(amounts, date=str(FIRST), currency="USD"), *today],
        "billing_observations": [str(FIRST), str(DAY)],
        "refreshed_at": SLOT.isoformat(),
        "slot": (SLOT - timedelta(hours=12)).isoformat(),
        "start": str(FIRST),
        "end": str(DAY),
        "executions": {},
        "scanned_bytes": 0,
        "note": "report",
        "query_id": "fixture",
    }
    if whole:
        cache.snapshot["bucket_charge_basis"] = "cur_whole_bucket_and_attributed"
    response = cache.view(DAY, DAY + timedelta(days=1), 9, api=False)
    assert response["row_count"] == 102
    assert response["page"] == response["pages"] == 2
    assert response["rows"] == today[100:]
    assert response["totals"]["USD"]["in_scope"] == 101
    assert response["totals"]["EUR"]["in_scope"] == 1
    assert ("whole_bucket_billed" in response["totals"]["USD"]) is whole
    assert response["snapshot"]["partial"] and response["snapshot"]["stale"]
    assert response["billing_observations"] == [str(DAY)]
    assert response["snapshot"]["latest_billing_day"] == str(DAY)


@pytest.fixture
def job(monkeypatch):
    # The Lambda bundle has a flat import layout. Supply the exact packaged modules.
    for dependency in (contract, queries, financial):
        monkeypatch.setitem(sys.modules, dependency.__name__.split(".")[-1], dependency)
    module = import_module("dewey_service.bucket_cache_job.handler")
    storage, athena = Mock(), Mock()
    monkeypatch.setattr(module, "datetime", Clock)
    clients = SimpleNamespace(client={"s3": storage, "athena": athena}.__getitem__)
    monkeypatch.setattr(module, "boto3", clients)
    monkeypatch.setattr(module, "time", SimpleNamespace(sleep=Mock()))
    monkeypatch.setenv("CACHE_BUCKET", "cache")
    monkeypatch.setenv("REPORT_ACCOUNT", "fixture-account")
    monkeypatch.setenv("WORKGROUP", "billing-group")
    return module, storage, athena


def notification(slot=SLOT, bucket="cache", key=KEY):
    return {
        "eventTime": slot.isoformat().replace("+00:00", "Z"),
        "s3": {"bucket": {"name": bucket}, "object": {"key": key}},
    }


def test_job_ignores_unrelated_or_stale_notifications_and_rejects_wrong_manifest(job):
    handler, storage, athena = job
    handler.run(
        {
            "Records": [
                notification(bucket="other"),
                notification(key="unrelated"),
                notification(slot=SLOT - timedelta(days=1)),
            ]
        },
        None,
    )
    storage.get_object.assert_not_called()
    storage.get_object.return_value = {
        "Metadata": {"generation": (SLOT - timedelta(days=1)).isoformat()}
    }
    with pytest.raises(ValueError, match="different refresh slot"):
        handler.refresh(notification())
    athena.start_query_execution.assert_not_called()
    storage.put_object.assert_not_called()


@pytest.mark.parametrize("state", ["FAILED", "CANCELLED"])
def test_cache_query_failure_is_terminal(job, state):
    handler, _, athena = job
    athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": state}}}
    with pytest.raises(RuntimeError, match=state):
        handler.result_rows(athena, "job-query")
    athena.get_paginator.assert_not_called()


def test_manifest_to_published_report_and_redelivery_use_same_query_tokens(job, cache, monkeypatch):
    handler, storage, athena = job
    scope(monkeypatch)
    cache.client.head_object.side_effect = error(404)
    cache.publish_scope(SLOT)
    manifest = cache.client.put_object.call_args.kwargs
    storage.get_object.side_effect = lambda **kwargs: {
        "Metadata": manifest["Metadata"],
        "Body": io.BytesIO(manifest["Body"]),
    }
    athena.start_query_execution.side_effect = [
        {"QueryExecutionId": name} for name in ("weights", "charges") * 2
    ]
    running = {"QueryExecution": {"Status": {"State": "RUNNING"}}}
    done = {
        "QueryExecution": {
            "Status": {"State": "SUCCEEDED"},
            "Statistics": {"DataScannedInBytes": 100},
        }
    }
    athena.get_query_execution.side_effect = [running, done, done] * 2
    weights = {
        "dt": str(DAY),
        "bucket_name": "shared",
        "aws_region": "region",
        "storage_class": "STANDARD",
        "metric_name": "StorageBytes",
        "amount": "1",
        "total": "4",
    }
    charges = {
        "day": str(DAY),
        "resource": "owned",
        "service": "AmazonS3",
        "region": "region",
        "usage": "TimedStorage-ByteHrs",
        "operation": "StandardStorage",
        "unit": "GB-Mo",
        "currency": "USD",
        "item_type": "Usage",
        "quantity": "10",
        "cost": "8",
    }

    def pages(*, QueryExecutionId):
        rows = (
            [weights]
            if QueryExecutionId == "weights"
            else [
                charges,
                dict(charges, resource="shared"),
                dict(
                    charges,
                    resource="request-only",
                    operation="GetObject",
                    usage="Requests",
                    unit="Requests",
                ),
            ]
        )
        names = list(rows[0])
        metadata = {"ColumnInfo": [{"Name": name} for name in names]}

        def row(values):
            return {"Data": [{"VarCharValue": value} for value in values]}

        yield {
            "ResultSet": {
                "ResultSetMetadata": metadata,
                "Rows": [row(names), row(rows[0].values())],
            }
        }
        if len(rows) > 1:
            yield {
                "ResultSet": {
                    "ResultSetMetadata": metadata,
                    "Rows": [row(r.values()) for r in rows[1:]],
                }
            }

    athena.get_paginator.return_value.paginate.side_effect = pages
    handler.run({"Records": [notification(), notification()]}, None)
    assert handler.time.sleep.call_args_list == [call(2), call(2)]
    requests = [c.kwargs for c in athena.start_query_execution.call_args_list]
    assert requests[:2] == requests[2:]
    assert requests[0]["ClientRequestToken"] != requests[1]["ClientRequestToken"]
    assert all(r["WorkGroup"] == "billing-group" for r in requests)
    assert storage.put_object.call_count == 2
    published = storage.put_object.call_args.kwargs
    assert published["Bucket"] == "cache" and published["Key"] == contract.SNAPSHOT_KEY
    assert published["ContentType"] == "application/json" and published["ContentEncoding"] == "gzip"
    cache.client.get_object.return_value = {
        "Body": io.BytesIO(published["Body"]),
        "ETag": "fixture",
    }
    cache.load_snapshot()
    view = cache.view(DAY, DAY, 1, api=True)
    meta = view["snapshot"]
    assert meta["scanned_bytes"] == 200
    assert meta["start"] == str(FIRST) and meta["end"] == str(DAY)
    assert not meta["stale"] and not meta["partial"] and meta["includes_whole_buckets"]
    assert view["query_id"] == "charges"
    assert {r["bucket"]: r["in_scope"] for r in view["rows"]} == {
        "owned": "8",
        "shared": "2",
        "request-only": "4",
    }
