"""Materialize a private, bounded bucket snapshot from Dewey's four rotating scope manifests."""

import gzip
import hashlib
import json
import os
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone

import boto3
from contract import SNAPSHOT_KEY, manifest_key, report_window, slot_for
from financial import format_report
from queries import statements


def result_rows(athena, execution):
    while True:
        result = athena.get_query_execution(QueryExecutionId=execution)["QueryExecution"]
        status = result["Status"]
        if status["State"] == "SUCCEEDED":
            break
        if status["State"] in {"FAILED", "CANCELLED"}:
            raise RuntimeError(
                f"Athena {execution}: {status.get('StateChangeReason', status['State'])}"
            )
        time.sleep(2)
    rows = []
    for index, page in enumerate(
        athena.get_paginator("get_query_results").paginate(QueryExecutionId=execution)
    ):
        data = page["ResultSet"]
        names = [col["Name"] for col in data["ResultSetMetadata"]["ColumnInfo"]]
        for row in data.get("Rows", [])[1 if index == 0 else 0 :]:
            rows.append(dict(zip(names, (cell.get("VarCharValue") for cell in row["Data"]))))
    return rows, result["Statistics"]["DataScannedInBytes"]


def refresh(record):
    bucket = os.environ["CACHE_BUCKET"]
    slot = slot_for(datetime.fromisoformat(record["eventTime"].replace("Z", "+00:00")))
    key = manifest_key(slot)
    if (
        record["s3"]["bucket"]["name"] != bucket
        or record["s3"]["object"]["key"] != key
        or slot != slot_for(datetime.now(timezone.utc))
    ):
        return
    s3 = boto3.client("s3")
    manifest = s3.get_object(Bucket=bucket, Key=key)
    if manifest["Metadata"]["generation"] != slot.isoformat():
        raise ValueError("The scope manifest belongs to a different refresh slot")
    owned, requests = set(), defaultdict(Counter)
    with manifest["Body"] as stream, gzip.GzipFile(fileobj=stream) as zipped:
        for line in zipped:
            row = json.loads(line)
            if row["kind"] == "bucket" and row["owned"]:
                owned.add(row["bucket_name"])
            elif row["kind"] == "request":
                requests[row["day"], row["bucket_name"], row["operation"]]["Unassigned"] = row[
                    "count"
                ]
    start, end = report_window(slot)
    account, group = os.environ["REPORT_ACCOUNT"], os.environ["WORKGROUP"]
    athena = boto3.client("athena")
    executions = {}
    for name, (sql, parameters) in statements(slot, account, start, end).items():
        # The Athena idempotency token belongs to the UTC slot, including across S3 redelivery.
        token = hashlib.sha256(f"{account}/{group}/{slot.isoformat()}/{name}".encode()).hexdigest()
        executions[name] = athena.start_query_execution(
            QueryString=sql,
            WorkGroup=group,
            ClientRequestToken=token,
            ExecutionParameters=["'" + str(p).replace("'", "''") + "'" for p in parameters],
        )["QueryExecutionId"]
    weights_data, lens_bytes = result_rows(athena, executions["weights"])
    cur, cur_bytes = result_rows(athena, executions["cur"])
    weights = {
        tuple(r[k] for k in ("dt", "bucket_name", "aws_region", "storage_class", "metric_name")): (
            int(r["amount"]),
            int(r["total"]),
        )
        for r in weights_data
    }
    report = format_report(
        "buckets",
        "",
        {},
        requests,
        defaultdict(Counter),
        owned,
        None,
        weights,
        cur,
        executions["cur"],
    )
    report.update(
        slot=slot.isoformat(),
        refreshed_at=datetime.now(timezone.utc).isoformat(),
        start=str(start),
        end=str(end),
        scanned_bytes=lens_bytes + cur_bytes,
        executions=executions,
    )
    payload = gzip.compress(json.dumps(report, separators=(",", ":")).encode(), mtime=0)
    s3.put_object(
        Bucket=bucket,
        Key=SNAPSHOT_KEY,
        Body=payload,
        ContentType="application/json",
        ContentEncoding="gzip",
        Metadata={"generation": slot.isoformat()},
    )
    print(
        json.dumps(
            {
                "slot": report["slot"],
                "rows": len(report["rows"]),
                "scanned_bytes": report["scanned_bytes"],
                "snapshot_bytes": len(payload),
                "executions": executions,
            }
        )
    )


def run(event, context):
    for record in event["Records"]:
        refresh(record)
