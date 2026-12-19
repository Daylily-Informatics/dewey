"""Detached catalog registration, asset authority and web share repair in memory."""

from io import BytesIO
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from dewey_service.multiqc_bundle import NotMultiQCReport
from dewey_service.storage import StorageObjectNotFoundError
from tests.support.sharing_v12_fakes import READER, Harness, actor
from tests.test_multiqc_bundle_registration import FILES, inspect, storage

KEY = "reports/report.html"
PAYLOAD = {
    "storage_kind": "object",
    "storage_backend": "s3",
    "bucket": "fixture-source",
    "key": KEY,
    "version_id": "pinned",
}


@pytest.fixture
def report():
    h = Harness()
    member = h.artifact(key=KEY, original_filename="report.html")
    h.query_rows = [member]
    storage(h)
    with actor():
        yield h, member


def test_detached_registration_retains_only_declared_dependencies(report):
    h, _ = report
    calls = storage(h)
    observations = {}
    prepared = h.service._prepare_multiqc_payload(None, PAYLOAD, observations=observations)
    assert prepared["report_bundle"] == inspect()
    assert set(observations) == set(FILES)
    assert calls[0] == (KEY, False, "pinned")
    assert all(not version for key, head, version in calls if key != KEY)
    h.service._revalidate_multiqc_inspection(h.session, PAYLOAD, prepared, observations)
    assert all(head for _, head, _ in calls[-len(observations) :])


def test_detached_registration_requires_observations_and_exact_authority(report):
    h, _ = report
    with pytest.raises(ValueError, match="observation inventory"):
        h.service._prepare_multiqc_payload(None, PAYLOAD)
    with pytest.raises(ValueError, match="every required"):
        h.service._revalidate_multiqc_inspection(
            h.session, PAYLOAD, {"report_bundle": inspect()}, {KEY: ("token", "pinned")}
        )
    allowed = h.service._report_batch_authorizer("fixture", [KEY])
    allowed("fixture", KEY, "download")
    for args in [
        ("other", KEY, "download"),
        ("fixture", "other", "download"),
        ("fixture", KEY, "edit"),
    ]:
        with pytest.raises(HTTPException, match="outside"):
            allowed(*args)
    with actor(READER):
        h.service._storage_access_batch = Mock(side_effect=[({KEY: True}, {}), ({}, {})])
        h.service._require_report_access_batch(None, "fixture", [KEY])
        with pytest.raises(HTTPException, match="independent"):
            h.service._require_report_access_batch(None, "fixture", [KEY])


@pytest.mark.parametrize(
    "previous,etag,error,reason",
    [
        ({}, None, ValueError, "ETag"),
        ({KEY: ("previous", None)}, "changed", HTTPException, "during inspection"),
    ],
)
def test_detached_observation_closes_failed_document(report, previous, etag, error, reason):
    h, _ = report
    stream = BytesIO(FILES[KEY])
    h.service.storage.object_response = Mock(return_value={"ETag": etag, "Body": stream})
    with pytest.raises(error, match=reason):
        h.service._prepare_multiqc_payload(None, PAYLOAD, observations=previous)
    assert stream.closed


@pytest.mark.parametrize(
    "latest,status",
    [
        (StorageObjectNotFoundError("removed"), 409),
        (HTTPException(412, "precondition"), 409),
        (HTTPException(403, "denied"), 403),
        ({"ETag": "other"}, 409),
        ({"ETag": "same", "VersionId": "another"}, 409),
    ],
)
def test_detached_revalidation_classifies_stale_storage_and_policy_denial(report, latest, status):
    h, _ = report
    h.service.storage.object_response = Mock(side_effect=[latest])
    with pytest.raises(HTTPException) as caught:
        h.service._revalidate_multiqc_inspection(h.session, PAYLOAD, {}, {KEY: ("same", "pinned")})
    assert caught.value.status_code == status


@pytest.mark.parametrize("asset", ["reports/report_files/app.js", "reports/report_files/site.css"])
def test_detached_dependent_asset_requires_stable_observation(report, asset):
    h, _ = report
    original = h.service.storage.object_response

    def response(**kwargs):
        value = original(**kwargs)
        if kwargs["key"] == asset:
            value.pop("ETag")
        return value

    h.service.storage.object_response = response
    with pytest.raises(ValueError, match="ETag"):
        h.service._prepare_multiqc_payload(None, PAYLOAD, observations={})


def test_detached_registered_section_follows_reciprocal_index_links(report):
    h, _ = report
    section = "reports/report_files/detail.html"
    storage(
        h,
        {
            KEY: b'<title>MultiQC</title><a href="report_files/detail.html">detail</a>',
            section: b'<title>MultiQC</title><a href="../report.html">index</a>',
        },
    )
    observations = {}
    data = h.service._prepare_multiqc_payload(
        None, {**PAYLOAD, "key": section}, observations=observations
    )
    assert set(observations) == {KEY, section}
    assert data["report_bundle"]["entrypoint"] == "report_files/detail.html"


def test_ordinary_html_has_no_bundle_and_declared_report_cannot_downgrade(report):
    h, member = report
    storage(h, {KEY: b"ordinary text"})
    plan = h.service.inspect_multiqc_registration(member.euid)
    assert plan["classification"] == "other_html" and plan["shares"] == []
    with pytest.raises(ValueError, match="needs no bundle"):
        h.service.repair_multiqc_registration(member.euid, expected_bundle_digest="not-applicable")
    with pytest.raises(NotMultiQCReport):
        h.service._prepare_multiqc_payload(h.session, {**PAYLOAD, "artifact_type": "multiqc"})
    member.json_addl["key"] = "reports/report.pdf"
    with pytest.raises(ValueError, match="S3 HTML"):
        h.service.inspect_multiqc_registration(member.euid)
    with pytest.raises(ValueError, match="S3 HTML"):
        h.service.repair_multiqc_registration(member.euid, expected_bundle_digest="not-applicable")


@pytest.mark.parametrize(
    "detail,status",
    [
        ({"can_manage": False}, "blocked_not_share_manager"),
        ({"content_mode": "download"}, "unchanged_inactive_or_download"),
        ({"status": "expired"}, "unchanged_inactive_or_download"),
        ({"report_entrypoint": "renamed.html"}, "blocked_entrypoint_migration"),
        ({"expiry_policy": {"requires_explicit_review": True}}, "blocked_expiry_policy_review"),
        ({"include_patterns": ["only.tsv"]}, "blocked_custom_file_selection"),
        (
            {
                "grants": [
                    {"status": "active", "include_patterns": ["**"], "exclude_patterns": ["*.js"]}
                ]
            },
            "blocked_custom_file_selection",
        ),
        ({}, "blocked"),
    ],
)
def test_bundle_repair_does_not_override_explicit_share_selections(report, detail, status):
    h, member = report
    share = {
        "euid": "share",
        "can_manage": True,
        "status": "active",
        "content_mode": "www",
        "report_entrypoint": "report.html",
        "targets": [member.euid],
        "include_patterns": ["**"],
        "exclude_patterns": [],
        "grants": [],
        "policy_revision": 1,
        **detail,
    }
    h.service.list_shares = Mock(return_value=[{"share_euid": "share"}])
    h.service.get_share = Mock(return_value=share)
    h.service.modify_registry_share = Mock(side_effect=HTTPException(409, "revision changed"))
    result = h.service.repair_multiqc_registration(
        member.euid, expected_bundle_digest=h.service._fingerprint(inspect()), repair_shares=True
    )
    assert result["shares"][0]["status"] == status
    if status == "blocked":
        assert result["shares"][0]["reason"] == "revision changed"
    else:
        h.service.modify_registry_share.assert_not_called()


def test_bundle_repair_never_silently_truncates_the_affected_shares(report):
    h, member = report
    h.service.list_shares = Mock(return_value=[{}] * 2000)
    with pytest.raises(ValueError, match="incomplete"):
        h.service.repair_multiqc_registration(
            member.euid,
            expected_bundle_digest=h.service._fingerprint(inspect()),
            repair_shares=True,
        )
