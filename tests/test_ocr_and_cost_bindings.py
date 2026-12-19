"""Exercise launch and Athena parameter contracts without a process or cloud session."""

from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from PIL import Image

from dewey_service import atlas_scan_ocr, cost_reports, ocr_pages
from dewey_service.bucket_cache_job.queries import statements
from dewey_service.ocr_runtime import tesseract_executable


def test_missing_or_relative_ocr_executable_is_rejected(monkeypatch):
    monkeypatch.delenv("DEWEY_TESSERACT_EXECUTABLE", raising=False)
    with pytest.raises(ValueError, match="absolute"):
        tesseract_executable()
    monkeypatch.setenv("DEWEY_TESSERACT_EXECUTABLE", "tesseract")
    with pytest.raises(ValueError, match="absolute"):
        tesseract_executable()


def test_ocr_profiles_use_explicit_binary(monkeypatch):
    binary = "/opt/ocr tools/bin/tesseract"
    monkeypatch.setenv("DEWEY_TESSERACT_EXECUTABLE", binary)
    calls = []

    def run(args, **kwargs):
        assert kwargs["check"] is True and "shell" not in kwargs
        calls.append(args)
        return SimpleNamespace(stdout="tesseract 5.0" if kwargs.get("text") else b"")

    monkeypatch.setattr(atlas_scan_ocr.subprocess, "run", run)
    monkeypatch.setattr(atlas_scan_ocr, "source_bytes", lambda *args: b"scan")
    assert atlas_scan_ocr.engine_version.__wrapped__() == "tesseract 5.0"
    atlas_scan_ocr.recognize(None, {}, "fixture", atlas_scan_ocr.LEGACY_PROFILE)
    with Image.new("RGB", (8, 8)) as image:
        ocr_pages.recognize_page(image, 1)
    assert [args[0] for args in calls] == [binary] * 3
    assert calls[-1][-1] == "tsv"


def test_bucket_cache_statements_keep_values_separate():
    slot = datetime(2026, 12, 1, 6, tzinfo=UTC)
    start, end = date(2026, 11, 15), date(2026, 12, 1)
    account = "account'example"
    result = statements(slot, account, start, end)
    assert result["weights"][1] == [
        "06",
        slot.isoformat(),
        start,
        end,
        account,
        start,
        end,
        account,
    ]
    assert result["cur"][1] == ["06", slot.isoformat(), "2026-11", "2026-12", start, end, account]
    for sql, parameters in result.values():
        assert sql.count("?") == len(parameters)
        assert account not in sql and slot.isoformat() not in sql


def test_interactive_billing_uses_only_parameter_markers(monkeypatch):
    settings = SimpleNamespace(
        cost_report_account="fixture-account",
        cost_report_recipient_alb="fixture-load-balancer",
        managed_storage_bucket="fixture-bucket",
    )
    calls = []

    def read(settings, sql, parameters, consume):
        assert sql.count("?") == len(parameters)
        assert all(str(value) not in sql for value in parameters)
        calls.append((sql, parameters))
        return "fixture-query"

    monkeypatch.setattr(cost_reports, "read_query_rows", read)
    day = date(2026, 12, 1)
    cost_reports.prefix_report(settings, day, day, "fixture-bucket", "")
    cost_reports.prefix_report(settings, day, day, "fixture-bucket", "a'b/\nsecond/")
    scopes = {"fixture-bucket": {"": str(day)}, "other-bucket": {"enrolled/": str(day)}}
    cost_reports.prefix_cost_weights(settings, day, day, scopes)
    cost_reports.cur_rows(settings, day, day, set(scopes))
    assert len(calls) == 4
    assert "dewey_costs.bucket_activity" in calls[0][0]
    assert calls[1][1][-2:] == ["a'b/", "second/"]
    assert calls[2][1][:5] == calls[2][1][5:]
    assert calls[3][1][-3:] == ["fixture-bucket", "other-bucket", "fixture-load-balancer"]
