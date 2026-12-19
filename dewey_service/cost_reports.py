"""Private CUR, Storage Lens, and native Dewey delivery reports. All dates are UTC."""

import re
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from datetime import time as midnight
from string import Template
from typing import Literal

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from dewey_service.bucket_cache_job.financial import format_report
from dewey_service.registry_access import principal, require_internal_person

Report = Literal["buckets", "sharing", "prefixes"]
TITLES = {
    "buckets": "S3 bucket costs",
    "sharing": "Sharing cost by recipient",
    "prefixes": "S3 prefix activity",
}
ACTIVITY = {"GetRequests": "gets", "HeadRequests": "heads", "BytesDownloaded": "bytes_downloaded"}
TERMINAL = {
    "gateway_response_completed",
    "gateway_disconnect_or_failure",
    "archive_completed",
    "archive_interrupted",
}
START = {"gateway_response_started", "archive_started"}


def read_query_rows(settings, sql, parameters, consume_row):
    if not settings.cost_report_region or not settings.cost_report_account:
        raise HTTPException(503, "The billing region and account must be configured")
    try:
        athena = boto3.Session(profile_name=settings.aws_profile or None).client(
            "athena", region_name=settings.cost_report_region
        )
        execution = athena.start_query_execution(
            QueryString=sql,
            WorkGroup="dewey-cost-reports",
            ExecutionParameters=["'" + str(p).replace("'", "''") + "'" for p in parameters],
            ResultReuseConfiguration={
                "ResultReuseByAgeConfiguration": {"Enabled": True, "MaxAgeInMinutes": 60}
            },
        )["QueryExecutionId"]
        while True:
            state = athena.get_query_execution(QueryExecutionId=execution)["QueryExecution"][
                "Status"
            ]
            if state["State"] == "SUCCEEDED":
                break
            if state["State"] in {"FAILED", "CANCELLED"}:
                raise HTTPException(
                    503,
                    f"Billing query {execution} {state['State'].lower()}: "
                    + state.get("StateChangeReason", "No reason supplied by Athena"),
                )
            time.sleep(1)
        pages = athena.get_paginator("get_query_results").paginate(QueryExecutionId=execution)
        for index, page in enumerate(pages):
            result = page["ResultSet"]
            names = [c["Name"] for c in result["ResultSetMetadata"]["ColumnInfo"]]
            for row in result["Rows"][1 if index == 0 else 0 :]:
                consume_row(dict(zip(names, (v.get("VarCharValue") for v in row["Data"]))))
        return execution
    except (BotoCoreError, ClientError) as exc:
        raise HTTPException(
            503, "Reporting data source unavailable: " + type(exc).__name__
        ) from exc


def query(settings, sql, parameters):
    rows = []
    execution = read_query_rows(settings, sql, parameters, rows.append)
    return rows, execution


def prefix_roots(raw):
    roots = []
    for key in sorted(set(raw), key=lambda value: (len(value), value)):
        root = key if not key or key.endswith("/") else key + "/"
        if not any(root.startswith(prior) for prior in roots):
            roots.append(root)
    return roots


def prefix_report(settings, start, end, bucket, prefixes):
    if not bucket or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
        raise HTTPException(422, "Enter the exact S3 bucket name")
    roots = prefix_roots(prefixes.splitlines() or [""])
    # Whole buckets use the default BUCKET export. Expanded prefixes are recursive.
    whole = roots == [""]
    if whole:
        sql = """SELECT dt, '' AS root, metric_name, sum(metric_value) AS total
               FROM dewey_costs.bucket_activity
               WHERE dt BETWEEN ? AND ? AND aws_account_number=? AND bucket_name=?
               AND record_type='BUCKET'
               AND metric_name IN ('GetRequests','HeadRequests','BytesDownloaded')
               GROUP BY 1,2,3 ORDER BY 1,2,3"""
    else:
        sql = Template("""SELECT dt, concat(url_decode(record_value), '/') AS root,
               metric_name, sum(metric_value) AS total FROM dewey_costs.prefix_activity
               WHERE dt BETWEEN ? AND ? AND aws_account_number=? AND bucket_name=?
               AND record_type='PREFIX' AND concat(url_decode(record_value), '/') IN ($markers)
               AND metric_name IN ('GetRequests','HeadRequests','BytesDownloaded')
               GROUP BY 1,2,3 ORDER BY 1,2,3""").substitute(markers=",".join("?" for _ in roots))
    data, execution = query(
        settings, sql, [start, end, settings.cost_report_account, bucket, *([] if whole else roots)]
    )
    observed = {(r["dt"], r["root"], r["metric_name"]): int(r["total"]) for r in data}
    rows = []
    day = start
    while day <= end:
        values = {"date": str(day), "bucket": bucket}
        missing = []
        for metric, label in ACTIVITY.items():
            parts = [observed.get((str(day), root, metric)) for root in roots]
            values[label] = sum(parts) if all(v is not None for v in parts) else None
            missing.extend(
                f"{root or '/'} {label}" for root, value in zip(roots, parts) if value is None
            )
        rows.append({**values, "coverage": ", ".join(missing) if missing else "Complete"})
        day += timedelta(days=1)
    return {
        "rows": rows,
        "roots": roots,
        "query_id": execution,
        "note": "Coverage lists missing observations. Blank metrics have incomplete coverage. Parent prefixes include descendants.",
    }


def event_usage(service, start, end):
    from daylily_tapdb import generic_instance

    from dewey_service.services.share_policy import EVENT_TEMPLATE

    usage, requests, egress = defaultdict(Counter), defaultdict(Counter), defaultdict(Counter)
    with service.backend.session_scope(commit=False) as session:
        template = service.backend.templates.get_template(
            session, EVENT_TEMPLATE, domain_code=service.backend.domain_code
        )
        data = generic_instance.json_addl
        events = session.query(data).filter(
            generic_instance.template_uid == template.uid,
            generic_instance.is_deleted.is_(False),
            generic_instance.created_dt >= datetime.combine(start, midnight.min, timezone.utc),
            generic_instance.created_dt
            < datetime.combine(end + timedelta(days=1), midnight.min, timezone.utc),
            data["event_type"].astext.in_(
                TERMINAL
                | START
                | {"delivery_admitted", "gateway_condition_result", "gateway_setup_failed"}
            ),
        )
        for (event,) in events.yield_per(1000):
            email = str(event.get("actor_email") or "").lower()
            if (
                event.get("actor_email_verified") is not True
                or event.get("actor_service")
                or email.count("@") != 1
            ):
                email = "Unassigned"
            d = event.get("details") or {}
            kind = event["event_type"]
            day = event["created_at"][:10]
            if kind == "delivery_admitted":
                usage[email]["logical_accesses"] += 1
            if kind in START and d.get("method") == "GET":
                usage[email]["transfer_attempts"] += 1
            if kind in TERMINAL:
                count = int(d.get("server_bytes_sent") or 0)
                usage[email]["bytes_served"] += count
                if event.get("trusted_tailnet") is False and event.get("managed_origin"):
                    egress[day][email] += count
            if kind in {
                "gateway_response_started",
                "gateway_condition_result",
                "gateway_setup_failed",
            } and d.get("bucket"):
                for operation in d.get("origin_operations", []):
                    requests[day, d["bucket"], operation][email] += 1
            if kind in {"archive_started", "archive_completed", "archive_interrupted"}:
                for bucket, operations in (d.get("origin_request_counts") or {}).items():
                    for operation, count in operations.items():
                        requests[day, bucket, operation][email] += count
    return usage, requests, egress


def registered_storage(service):
    from daylily_tapdb import generic_instance

    d = generic_instance.json_addl
    with service.backend.session_scope(commit=False) as session:
        query = service._registry_query(session, scopes=("artifact",), authorize=False)
        result = {
            bucket: {}
            for (bucket,) in query.with_entities(d["bucket"].astext)
            .filter(d["storage_backend"].astext == "s3")
            .distinct()
            if bucket
        }
        records = query.with_entities(
            d["bucket"].astext,
            d["key"].astext,
            d["location_revision"].astext,
            generic_instance.created_dt,
        ).filter(d["storage_backend"].astext == "s3", d["storage_kind"].astext == "prefix")
        for bucket, key, revision, created in records.yield_per(1000):
            if bucket not in result:
                continue
            roots = result[bucket]
            # Historical locations have their own revisions. Only a stable registration
            # establishes prefix scope back to its creation date.
            if key is not None and revision in {None, "1"}:
                since = (
                    created.date() + timedelta(days=bool(created.time() != midnight.min))
                ).isoformat()
                if key and not key.endswith("/"):
                    key += "/"
                roots[key] = min(roots.get(key, since), since)
        return result


def counted_prefix(starts: dict[str, str], root: str | None, day: str) -> bool:
    """Count a registered root only until an enclosing registration takes effect."""
    if not root or root not in starts or starts[root] > day:
        return False
    ancestor = root
    while ancestor:
        # Each prefix ends in '/'. Its parent includes the previous slash.
        parent_end = ancestor.rfind("/", 0, -1) + 1
        ancestor = ancestor[:parent_end]
        if ancestor in starts and starts[ancestor] <= day:
            return False
    return True


def prefix_cost_weights(settings, start, end, scopes):
    last_day = end.isoformat()
    buckets = sorted(
        bucket
        for bucket, starts in scopes.items()
        if any(since <= last_day for since in starts.values())
    )
    if not buckets:
        return {}
    # Both Storage Lens exports are partitioned by date. Bind buckets once per
    # export and match prefix registrations locally as Athena pages arrive.
    placeholders = ",".join("?" for _ in buckets)
    sql = Template("""SELECT dt, bucket_name, aws_region, storage_class, metric_name,
               concat(url_decode(record_value), '/') AS root, sum(metric_value) AS amount, 'prefix' AS level
               FROM dewey_costs.prefix_activity WHERE dt BETWEEN ? AND ? AND aws_account_number=?
               AND metric_name IN ('StorageBytes','GetRequests','HeadRequests') AND record_type='PREFIX' AND bucket_name IN ($markers)
               GROUP BY 1,2,3,4,5,6
               UNION ALL SELECT dt,bucket_name,aws_region,storage_class,metric_name,'',sum(metric_value),'bucket'
               FROM dewey_costs.bucket_activity WHERE dt BETWEEN ? AND ? AND aws_account_number=?
               AND metric_name IN ('StorageBytes','GetRequests','HeadRequests') AND record_type='BUCKET'
               AND bucket_name IN ($markers) GROUP BY 1,2,3,4,5""").substitute(markers=placeholders)
    prefix_amounts = Counter()
    bucket_totals = {}

    def consume_metric(row):
        key = tuple(
            row[c] for c in ("dt", "bucket_name", "aws_region", "storage_class", "metric_name")
        )
        if row["level"] == "bucket":
            bucket_totals[key] = int(row["amount"])
        elif counted_prefix(scopes[row["bucket_name"]], row["root"], row["dt"]):
            prefix_amounts[key] += int(row["amount"])

    window = [start, end, settings.cost_report_account, *buckets]
    read_query_rows(settings, sql, [*window, *window], consume_metric)
    weights = {}
    for key, total in bucket_totals.items():
        day, bucket = key[:2]
        whole_bucket_since = scopes[bucket].get("")
        amount = prefix_amounts[key]
        if whole_bucket_since is not None and whole_bucket_since <= day:
            amount = total
        if 0 < amount <= total:
            weights[key] = (amount, total)
    return weights


def cur_rows(settings, start, end, buckets):
    alb = settings.cost_report_recipient_alb
    if not alb or not buckets or not settings.managed_storage_bucket:
        raise HTTPException(
            503, "Billing requires explicit owned storage and recipient load balancer identities"
        )
    sql = Template("""SELECT CAST(CAST(line_item_usage_start_date AS date) AS varchar) AS day,
          regexp_replace(line_item_resource_id, '^arn:aws:s3:::', '') AS resource, line_item_product_code AS service,
          product_region_code AS region, line_item_usage_type AS usage, line_item_operation AS operation,
          product_pricing_unit AS unit, line_item_currency_code AS currency, line_item_line_item_type AS item_type,
          sum(CAST(line_item_usage_amount AS decimal(38,12))) AS quantity,
          sum(CAST(line_item_unblended_cost AS decimal(38,12))) AS cost
          FROM dayec_cur.cur2_hourly WHERE billing_period BETWEEN ? AND ?
          AND CAST(line_item_usage_start_date AS date) BETWEEN CAST(? AS date) AND CAST(? AS date)
          AND line_item_usage_account_id=?
          AND ((line_item_product_code='AmazonS3' AND regexp_replace(line_item_resource_id, '^arn:aws:s3:::', '') IN ($markers))
                OR line_item_resource_id=?)
          GROUP BY 1,2,3,4,5,6,7,8,9 ORDER BY 1,2,3,4,5,6""").substitute(
        markers=",".join("?" for _ in buckets)
    )
    return query(
        settings,
        sql,
        [
            str(start)[:7],
            str(end)[:7],
            start,
            end,
            settings.cost_report_account,
            *sorted(buckets),
            alb,
        ],
    )


def financial_report(service, settings, start, end, report, domain):
    usage, requests, egress = event_usage(service, start, end)
    owned = {settings.managed_storage_bucket, *settings.cost_report_owned_buckets}
    scopes = registered_storage(service)
    shared = set(scopes) | {bucket for _, bucket, _ in requests}
    weights = prefix_cost_weights(
        settings, start, end, {b: v for b, v in scopes.items() if b not in owned and v}
    )
    rows, execution = cur_rows(settings, start, end, owned | shared)
    return format_report(
        report,
        domain,
        usage,
        requests,
        egress,
        owned,
        settings.cost_report_recipient_alb,
        weights,
        rows,
        execution,
    )


def attach_cost_reports(app, service, settings, templates, bucket_snapshot):
    @app.get("/api/v1/reports/{report}")
    @app.get("/reports/{report}", include_in_schema=False)
    def display(
        request: Request,
        report: Report,
        start: date | None = None,
        end: date | None = None,
        bucket: str = "",
        prefixes: str = "",
        domain: str = "",
        page: int = 1,
    ):
        actor = require_internal_person(request, principal(), session_only=True)
        today = datetime.now(timezone.utc).date()
        if report == "buckets" and end is None and bucket_snapshot.snapshot is not None:
            end = date.fromisoformat(bucket_snapshot.snapshot["end"])
        end = end or today
        start = start or end.replace(day=1)
        if start > end or end > today:
            raise HTTPException(422, "Use a UTC period from the past through today")
        api = request.url.path.startswith("/api/")
        if report == "buckets":
            if page < 1:
                raise HTTPException(422, "Page must be positive")
            payload = bucket_snapshot.view(start, end, page, api=api)
        elif report == "prefixes" and not bucket and not api:
            payload = {
                "rows": [],
                "note": "Enter a bucket and one recursive prefix per line. Leave prefixes empty for the whole bucket.",
            }
        elif report == "prefixes":
            payload = prefix_report(settings, start, end, bucket, prefixes)
        else:
            payload = financial_report(service, settings, start, end, report, domain)
        context = {
            "title": TITLES[report],
            "report": report,
            "titles": TITLES,
            "start": str(start),
            "end": str(end),
            "bucket": bucket,
            "prefixes": prefixes,
            "domain": domain,
            **payload,
        }
        if api:
            return JSONResponse(context, headers={"Cache-Control": "private, no-store"})
        context["actor"] = actor
        template = "bucket_cost_snapshot.html" if report == "buckets" else "cost_reports.html"
        return templates.TemplateResponse(
            request, template, context, headers={"Cache-Control": "private, no-store"}
        )
