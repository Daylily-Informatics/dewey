"""Publish native scope once per UTC slot and serve one shared, read-only report snapshot."""

import asyncio
import gzip
import json
import logging
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError

from dewey_service.bucket_cache_job.contract import (
    SNAPSHOT_KEY,
    manifest_key,
    report_window,
    slot_for,
)

log = logging.getLogger(__name__)


def scope_records(service, settings, slot):
    from dewey_service.cost_reports import event_usage, registered_storage

    start, end = report_window(slot)
    start_day, stop_day = str(start), str(end + timedelta(days=1))
    registrations = registered_storage(service)
    _, requests, _ = event_usage(service, start, end)
    owned = {settings.managed_storage_bucket, *settings.cost_report_owned_buckets}
    if not settings.managed_storage_bucket:
        raise ValueError("The managed storage bucket must be configured for cost reports")
    for bucket in sorted(owned | set(registrations) | {b for _, b, _ in requests}):
        yield {"kind": "bucket", "bucket_name": bucket, "owned": bucket in owned}
        if bucket in owned:
            continue
        roots = registrations.get(bucket, {})
        for root, since in roots.items():
            # Count a child up to (excluding) the first day that any ancestor is registered.
            first, stop = max(since, start_day), stop_day
            ancestor = root
            while ancestor and first < stop:
                ancestor = ancestor[: ancestor.rfind("/", 0, -1) + 1]
                if ancestor in roots:
                    stop = min(stop, roots[ancestor])
            if first < stop:
                yield {
                    "kind": "prefix",
                    "bucket_name": bucket,
                    "root": root,
                    "first_day": first,
                    "stop_day": stop,
                }
    for (day, bucket, operation), counts in requests.items():
        yield {
            "kind": "request",
            "day": day,
            "bucket_name": bucket,
            "operation": operation,
            "count": sum(counts.values()),
        }


class BucketSnapshot:
    def __init__(self, service, settings):
        self.service = service
        self.settings = settings
        self.bucket = settings.bucket_report_cache_bucket
        self.snapshot = None
        self.etag = None
        self.published_slot = None
        self.client = None

    def load_snapshot(self):
        args = {"IfNoneMatch": self.etag} if self.etag else {}
        try:
            obj = self.client.get_object(Bucket=self.bucket, Key=SNAPSHOT_KEY, **args)
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] in {304, 404}:
                return
            raise
        with obj["Body"] as stream:
            snapshot = json.loads(gzip.decompress(stream.read()))
        self.snapshot, self.etag = snapshot, obj["ETag"]

    def publish_scope(self, slot):
        if self.published_slot == slot:
            return
        key = manifest_key(slot)
        # Compare-and-swap one of four rotating keys. Replicas and restarts share the slot.
        try:
            existing = self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise
            condition = {"IfNoneMatch": "*"}
        else:
            if existing["Metadata"]["generation"] >= slot.isoformat():
                self.published_slot = slot
                return
            condition = {"IfMatch": existing["ETag"]}
        generation = slot.isoformat()
        data = b"".join(
            (json.dumps(dict(row, generation=generation), separators=(",", ":")) + "\n").encode()
            for row in scope_records(self.service, self.settings, slot)
        )
        if slot_for(datetime.now(timezone.utc)) != slot:
            return
        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=gzip.compress(data, mtime=0),
                ContentType="application/x-ndjson",
                ContentEncoding="gzip",
                Metadata={"generation": generation},
                **condition,
            )
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
        self.published_slot = slot

    def synchronize(self):
        if self.client is None:
            if not self.settings.cost_report_region:
                raise ValueError("The bucket reporting region must be configured")
            self.client = boto3.Session(profile_name=self.settings.aws_profile or None).client(
                "s3", region_name=self.settings.cost_report_region
            )
        self.load_snapshot()
        self.publish_scope(slot_for(datetime.now(timezone.utc)))

    async def maintain(self):
        while True:
            try:
                await asyncio.to_thread(self.synchronize)
            except Exception:
                log.exception("Bucket report snapshot synchronization failed")
            await asyncio.sleep(300)

    def view(self, start, end, page, *, api):
        snapshot = self.snapshot
        if snapshot is None:
            return {
                "rows": [],
                "billing_observations": [],
                "snapshot": None,
                "reconciliation": {},
                "note": (
                    "The first cost snapshot is pending."
                    if self.bucket
                    else "Bucket cost snapshots have not been configured for this deployment."
                ),
            }
        first, last = str(start), str(end)
        rows = [row for row in snapshot["rows"] if first <= row["date"] <= last]
        dates = [day for day in snapshot["billing_observations"] if first <= day <= last]
        refresh = datetime.fromisoformat(snapshot["refreshed_at"])
        meta = {
            k: snapshot[k]
            for k in ("start", "end", "refreshed_at", "slot", "scanned_bytes", "executions")
        }
        meta["stale"] = datetime.now(timezone.utc) >= datetime.fromisoformat(
            snapshot["slot"]
        ) + timedelta(hours=7)
        meta["latest_billing_day"] = max(snapshot["billing_observations"], default=None)
        meta["partial"] = first < snapshot["start"] or last > snapshot["end"]
        meta["includes_whole_buckets"] = (
            snapshot.get("bucket_charge_basis") == "cur_whole_bucket_and_attributed"
        )
        result = {
            "rows": rows,
            "billing_observations": dates,
            "snapshot": meta,
            "reconciliation": {},
            "note": snapshot["note"],
            "query_id": snapshot["query_id"],
        }
        if api:
            return result
        totals = defaultdict(Counter)
        metrics = ["billed", "allocated", "in_scope"]
        if meta["includes_whole_buckets"]:
            metrics.append("whole_bucket_billed")
        for row in rows:
            for metric in metrics:
                totals[row["currency"]][metric] += Decimal(row[metric])
        page_size = 100
        pages = max(1, (len(rows) + page_size - 1) // page_size)
        page = min(page, pages)
        result.update(
            totals=dict(sorted(totals.items())),
            page=page,
            pages=pages,
            row_count=len(rows),
            rows=rows[(page - 1) * page_size : page * page_size],
            refreshed_display=refresh.strftime("%Y-%m-%d %H:%M UTC"),
        )
        return result
