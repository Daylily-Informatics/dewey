"""Financial attribution shared by the interactive reports and the bucket snapshot job."""

from collections import Counter, defaultdict
from decimal import Decimal

ZERO = Decimal(0)


def charge_category(usage, operation):
    text = (usage + " " + operation).lower()
    for category, matches in (
        ("Lifecycle", ("transition", "earlydelete", "lifecycle")),
        ("Retrieval", ("retrieval", "restore", "expedited")),
        ("Transfer", ("transfer", "out-bytes", "in-bytes")),
        ("Requests", ("request",)),
        ("Storage", ("storage", "bytehrs")),
    ):
        if any(term in text for term in matches):
            return category
    return "Other"


def storage_class(usage, operation):
    for token, name in (
        ("GlacierDeepArchive", "Deep Archive"),
        ("Glacier", "Glacier"),
        ("DeepArchive", "Deep Archive"),
        ("GIR", "Glacier Instant Retrieval"),
        ("SIA", "Standard-IA"),
        ("ZIA", "One Zone-IA"),
        ("INT", "Intelligent-Tiering"),
    ):
        if token in usage or token in operation:
            return name
    if usage.endswith("TimedStorage-ByteHrs") or operation == "StandardStorage":
        return "Standard"
    return "Unspecified"


def format_report(
    report, domain, usage, requests, egress, owned, recipient_alb, weights, rows, execution
):
    pools = defaultdict(list)
    for r in rows:
        r["category"] = charge_category(r["usage"] or "", r["operation"] or "")
        r["class"] = storage_class(r["usage"] or "", r["operation"] or "")
        pool = None
        if r["item_type"] in {"Usage", "DiscountedUsage"}:
            if (
                r["service"] == "AmazonS3"
                and r["category"] == "Requests"
                and (r["unit"] or "").lower() == "requests"
                and r["operation"] in {"GetObject", "HeadObject"}
            ):
                pool = (r["day"], r["resource"], r["operation"])
            elif (
                r["resource"] == recipient_alb
                and r["category"] == "Transfer"
                and (r["usage"] or "").endswith("DataTransfer-Out-Bytes")
                and r["unit"] == "GB"
            ):
                pool = (r["day"], r["resource"], "egress")
        if pool:
            pools[pool].append(r)
    bucket_totals, recipient_costs, residual = (
        defaultdict(Counter),
        defaultdict(Counter),
        defaultdict(Counter),
    )
    reconciliation = defaultdict(Counter)
    for r in rows:
        resource, currency, day = r["resource"], r["currency"], r["day"]
        billed = Decimal(r["cost"])
        dedicated = resource == recipient_alb
        ownership = "Delivery" if dedicated else "Owned" if resource in owned else "Shared"
        operation = "egress" if dedicated else r["operation"]
        pool = (day, resource, operation)
        candidates = pools.get(pool, [])
        measured = egress[day] if dedicated else requests[pool]
        attributed = known = ZERO
        # Multiple rate or coverage classes cannot consume the same observations twice.
        reason = "No matching usage class or recipient measurements"
        if len(candidates) == 1 and candidates[0] is r:
            denominator = Decimal(r["quantity"]) * (1024**3 if dedicated else 1)
            total = sum(measured.values())
            if denominator > 0 and total <= denominator:
                for email, count in measured.items():
                    cost = billed * count / denominator
                    known += cost
                    if email != "Unassigned":
                        category = "delivery_cost" if dedicated else "request_cost"
                        recipient_costs[email, currency][category] += cost
                        attributed += cost
                reason = "Direct, unverified, or unmeasured activity"
            else:
                reason = "Incompatible or missing billed quantity"
        elif len(candidates) > 1:
            reason = "Ambiguous billing rates or regions"
        if ownership == "Shared":
            if r["category"] == "Storage":
                lens_class = {
                    "Standard": "STANDARD",
                    "Standard-IA": "STANDARD_IA",
                    "One Zone-IA": "ONEZONE_IA",
                    "Glacier": "GLACIER",
                    "Glacier Instant Retrieval": "GLACIER_IR",
                    "Deep Archive": "DEEP_ARCHIVE",
                }.get(r["class"])
                weight = weights.get((day, resource, r["region"], lens_class, "StorageBytes"))
                if weight:
                    known = billed * weight[0] / weight[1]
            elif len(candidates) == 1 and candidates[0] is r and r["service"] == "AmazonS3":
                metric = {"GetObject": "GetRequests", "HeadObject": "HeadRequests"}.get(operation)
                observed = sum(
                    val[0]
                    for (d, b, reg, _, m), val in weights.items()
                    if (d, b, reg, m) == (day, resource, r["region"], metric)
                )
                units = Decimal(r["quantity"])
                if 0 < observed <= units and billed >= 0:
                    known = max(known, billed * observed / units)
        scope = known if ownership == "Shared" else billed
        if report != "buckets" and ownership == "Shared" and not known:
            continue
        if report == "buckets" and dedicated:
            continue
        key = (
            day,
            resource,
            ownership,
            r["region"] or "Unspecified",
            r["class"],
            r["category"],
            currency,
        )
        if report == "buckets":
            bucket_totals[key]["whole_bucket_billed"] += billed
            if ownership == "Shared" and billed:
                bucket_totals[key]["measured" if known else "unmeasured"] += 1
        bucket_totals[key]["in_scope"] += scope
        bucket_totals[key]["billed"] += billed if ownership != "Shared" else ZERO
        bucket_totals[key]["allocated"] += known if ownership == "Shared" else ZERO
        if dedicated or r["category"] in {"Requests", "Transfer"}:
            residual[currency, reason]["amount"] += scope - attributed
            reconciliation[currency]["in_scope_billed_or_allocated"] += scope
            reconciliation[currency]["recipient_allocated"] += attributed
            reconciliation[currency]["unassigned"] += scope - attributed
        if ownership == "Owned" and r["category"] == "Other":
            bucket_totals[key]["unassigned"] += scope
    if report == "buckets":
        columns = (
            "date",
            "bucket",
            "ownership",
            "region",
            "storage_class",
            "charge_category",
            "currency",
        )
        out = []
        for key, amounts in sorted(bucket_totals.items()):
            row = dict(zip(columns, key))
            for field in ("whole_bucket_billed", "billed", "allocated", "unassigned", "in_scope"):
                row[field] = str(amounts[field])
            if row["ownership"] == "Owned":
                coverage = "Owned"
            elif amounts["measured"]:
                coverage = "Partial evidence" if amounts["unmeasured"] else "Measured share"
            else:
                coverage = "Unmeasured" if amounts["unmeasured"] else "No charge"
            out.append(dict(row, allocation_coverage=coverage))
        note = (
            "Whole-bucket amounts are AWS CUR unblended charges for the listed buckets. "
            "Dewey attribution includes owned buckets and the measured share of registered prefixes and requests. "
            "Unmeasured shared charges have no attributable amount. Account-level credits and taxes are outside this report."
        )
    else:
        out = []
        currencies = {row["currency"] for row in rows}
        for email in sorted(usage.keys() | {e for e, _ in recipient_costs}):
            who = email.rpartition("@")[2] if "@" in email else "Unassigned"
            if domain and domain.lower() != who.lower():
                continue
            for currency in sorted(currencies or {""}):
                c = recipient_costs[email, currency]
                out.append(
                    {
                        "domain": who,
                        "recipient": email,
                        "logical_accesses": usage[email]["logical_accesses"],
                        "transfer_attempts": usage[email]["transfer_attempts"],
                        "bytes_served": usage[email]["bytes_served"],
                        "currency": currency,
                        "request_cost": str(c["request_cost"]),
                        "delivery_cost": str(c["delivery_cost"]),
                        "unassigned": "",
                        "reason": "Identity unavailable" if email == "Unassigned" else "",
                    }
                )
        if not domain:
            totals = defaultdict(Counter)
            for row in out:
                value = totals[row["domain"], row["currency"]]
                for col in ("logical_accesses", "transfer_attempts", "bytes_served"):
                    value[col] += row[col]
                for col in ("request_cost", "delivery_cost"):
                    value[col] += Decimal(row[col])
            out = [
                {
                    "domain": who,
                    "recipient": "All recipients",
                    "currency": curr,
                    "logical_accesses": value["logical_accesses"],
                    "transfer_attempts": value["transfer_attempts"],
                    "bytes_served": value["bytes_served"],
                    "request_cost": str(value["request_cost"]),
                    "delivery_cost": str(value["delivery_cost"]),
                }
                for (who, curr), value in sorted(totals.items())
            ]
        if not domain or domain.lower() == "unassigned":
            for (currency, reason), v in sorted(residual.items()):
                if v["amount"]:
                    out.append(
                        {
                            "domain": "Unassigned",
                            "recipient": "",
                            "currency": currency,
                            "unassigned": str(v["amount"]),
                            "reason": reason,
                        }
                    )
        note = "Costs allocate compatible CUR units by measured S3 operations or public delivery bytes. Unassigned includes direct reads, shared delivery overhead and missing observations. Zero allocated cost can reflect missing comparable billing evidence. Earlier events may lack logical admissions and origin counts."
    return {
        "rows": out,
        "query_id": execution,
        **(
            {"bucket_charge_basis": "cur_whole_bucket_and_attributed"}
            if report == "buckets"
            else {}
        ),
        "reconciliation": {
            c: {k: str(v) for k, v in amounts.items()} for c, amounts in reconciliation.items()
        }
        if report == "sharing"
        else {},
        "billing_observations": sorted({r["day"] for r in rows}),
        "note": note,
    }
