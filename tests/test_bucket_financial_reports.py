"""Keep measured shares, unassigned activity, and whole-bucket charges distinct."""

from collections import Counter, defaultdict
from decimal import Decimal

import pytest

from dewey_service.bucket_cache_job.financial import charge_category, format_report, storage_class

DAY = "2026-11-29"
PERSON = "reader@example.test"
GIB = 1024**3


def charge(
    resource="private",
    *,
    usage="Requests-Tier2",
    operation="GetObject",
    quantity="10",
    cost="2",
    **fields,
):
    return {
        "day": DAY,
        "resource": resource,
        "currency": "USD",
        "service": "AmazonS3",
        "region": "region",
        "usage": usage,
        "operation": operation,
        "item_type": "Usage",
        "unit": "Requests",
        "quantity": quantity,
        "cost": cost,
        **fields,
    }


def report(
    rows, *, view="sharing", domain="", requests=None, egress=None, weights=None, usage=None
):
    return format_report(
        view,
        domain,
        defaultdict(Counter, usage or {}),
        defaultdict(Counter, requests or {}),
        defaultdict(Counter, {DAY: egress or {}}),
        {"private"},
        "delivery",
        weights or {},
        rows,
        "fixture-query",
    )


@pytest.mark.parametrize(
    ("usage", "operation", "category", "tier"),
    [
        ("TimedStorage-ByteHrs", "StandardStorage", "Storage", "Standard"),
        ("TimedStorage-SIA-ByteHrs", "", "Storage", "Standard-IA"),
        ("TimedStorage-ZIA-ByteHrs", "", "Storage", "One Zone-IA"),
        ("TimedStorage-INT-ByteHrs", "", "Storage", "Intelligent-Tiering"),
        ("Requests", "GlacierDeepArchiveRestore", "Retrieval", "Deep Archive"),
        ("EarlyDelete-DeepArchive", "", "Lifecycle", "Deep Archive"),
        ("", "GlacierTransition", "Lifecycle", "Glacier"),
        ("GIR-Retrieval", "GetObject", "Retrieval", "Glacier Instant Retrieval"),
        ("DataTransfer-Out-Bytes", "", "Transfer", "Unspecified"),
        ("Requests", "HeadObject", "Requests", "Unspecified"),
        ("", "Inventory", "Other", "Unspecified"),
    ],
)
def test_cur_charge_classification_has_specific_precedence(usage, operation, category, tier):
    assert charge_category(usage, operation) == category
    assert storage_class(usage, operation) == tier


def test_only_comparable_public_bytes_and_requests_are_allocated():
    result = report(
        [
            charge(item_type="DiscountedUsage"),
            charge(
                "delivery",
                usage="DataTransfer-Out-Bytes",
                operation="LoadBalancing",
                service="AWSELB",
                unit="GB",
                quantity="2",
                cost="8",
            ),
            charge(
                "delivery",
                usage="DataTransfer-In-Bytes",
                operation="LoadBalancing",
                service="AWSELB",
                unit="GB",
                cost="1",
            ),
            charge("unrelated", cost="40"),
        ],
        usage={PERSON: Counter(logical_accesses=1, transfer_attempts=2, bytes_served=GIB)},
        requests={(DAY, "private", "GetObject"): {PERSON: 3, "Unassigned": 4}},
        egress={PERSON: GIB, "Unassigned": GIB // 2},
    )
    summary, *residual = result["rows"]
    assert summary == {
        "domain": "example.test",
        "recipient": "All recipients",
        "currency": "USD",
        "logical_accesses": 1,
        "transfer_attempts": 2,
        "bytes_served": GIB,
        "request_cost": "0.6",
        "delivery_cost": "4",
    }
    assert sum(Decimal(row["unassigned"]) for row in residual) == Decimal("6.4")
    assert result["reconciliation"]["USD"] == {
        "in_scope_billed_or_allocated": "11",
        "recipient_allocated": "4.6",
        "unassigned": "6.4",
    }
    assert result["billing_observations"] == [DAY]


@pytest.mark.parametrize(
    ("rows", "reason", "cost"),
    [
        ([charge(), charge(region="other")], "Ambiguous billing rates or regions", 4),
        ([charge(quantity="0")], "Incompatible or missing billed quantity", 2),
        ([charge(quantity="1")], "Incompatible or missing billed quantity", 2),
        ([charge(item_type="Tax")], "No matching usage class or recipient measurements", 2),
        ([charge(unit="GB")], "No matching usage class or recipient measurements", 2),
        ([charge(operation="PutObject")], "No matching usage class or recipient measurements", 2),
    ],
)
def test_conflicting_rates_and_unusable_units_stay_unassigned(rows, reason, cost):
    result = report(rows, requests={(DAY, "private", "GetObject"): {PERSON: 2}})
    assert result["rows"] == [
        {
            "domain": "Unassigned",
            "recipient": "",
            "currency": "USD",
            "unassigned": str(cost),
            "reason": reason,
        }
    ]
    assert result["reconciliation"]["USD"]["recipient_allocated"] == "0"


def test_recipient_drill_down_handles_absent_billing_and_unverified_identity():
    usage = {PERSON: Counter(logical_accesses=1), "Unassigned": Counter(transfer_attempts=2)}
    drilldown = report([], domain="EXAMPLE.TEST", usage=usage)
    [row] = drilldown["rows"]
    assert row["currency"] == "" and row["recipient"] == PERSON
    assert row["logical_accesses"] == 1 and row["request_cost"] == "0"
    unknown = report([charge()], domain="unassigned", usage=usage)
    activity, charge_row = unknown["rows"]
    assert activity["reason"] == "Identity unavailable"
    assert activity["transfer_attempts"] == 2
    assert charge_row["unassigned"] == "2"


def test_shared_lens_usage_is_not_added_twice_to_measured_requests():
    result = report(
        [charge("shared", quantity="10", cost="10")],
        requests={(DAY, "shared", "GetObject"): {PERSON: 4}},
        weights={
            (DAY, "shared", "region", "STANDARD", "GetRequests"): (4, 6),
            (DAY, "shared", "region", "GLACIER", "GetRequests"): (2, 4),
            (DAY, "shared", "other", "STANDARD", "GetRequests"): (2, 3),
        },
    )
    assert result["reconciliation"]["USD"] == {
        "in_scope_billed_or_allocated": "6",
        "recipient_allocated": "4",
        "unassigned": "2",
    }


def test_bucket_view_separates_owned_partial_measured_and_whole_charges():
    result = report(
        [
            charge("private", usage=None, operation=None, region=None, cost="1"),
            charge("delivery", usage="DataTransfer-Out-Bytes", unit="GB"),
            charge("shared", usage="TimedStorage-ByteHrs", cost="20"),
            charge("shared", usage="TimedStorage-GIR-ByteHrs", cost="11"),
            charge("shared", operation="HeadObject", cost="10"),
            charge("shared", operation="PutObject", cost="5"),
            charge("other", cost="0"),
        ],
        view="buckets",
        weights={
            (DAY, "shared", "region", "STANDARD", "StorageBytes"): (1, 4),
            (DAY, "shared", "region", "STANDARD", "HeadRequests"): (2, 10),
        },
    )
    assert result["bucket_charge_basis"] == "cur_whole_bucket_and_attributed"
    assert result["reconciliation"] == {}
    by_coverage = {row["allocation_coverage"]: row for row in result["rows"]}
    assert len(result["rows"]) == len(by_coverage) == 5
    assert all(row["bucket"] != "delivery" for row in result["rows"])
    assert by_coverage["Owned"]["unassigned"] == "1"
    assert by_coverage["Owned"]["region"] == "Unspecified"
    assert by_coverage["Partial evidence"]["whole_bucket_billed"] == "15"
    assert by_coverage["Partial evidence"]["in_scope"] == "2"
    assert by_coverage["Measured share"]["allocated"] == "5"
    assert by_coverage["Unmeasured"]["whole_bucket_billed"] == "11"
    assert by_coverage["Unmeasured"]["in_scope"] == "0"
    assert by_coverage["No charge"]["bucket"] == "other"


def test_full_allocation_omits_empty_residual():
    result = report([charge()], requests={(DAY, "private", "GetObject"): {PERSON: 10}})
    [row] = result["rows"]
    assert row["domain"] == "example.test" and row["request_cost"] == "2"
    assert result["reconciliation"]["USD"]["unassigned"] == "0"
