from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from daylily_tapdb.issuance import IssuanceProfile

from dewey_service.integrations import tapdb_runtime


def test_ensure_tapdb_version_requires_exact_tapdb_release(monkeypatch):
    versions = {"daylily-tapdb": "19.0.3"}
    monkeypatch.setattr(tapdb_runtime.importlib.metadata, "version", versions.__getitem__)
    assert tapdb_runtime.ensure_tapdb_version() == "19.0.3"
    versions["daylily-tapdb"] = "15.0.2"
    with pytest.raises(tapdb_runtime.TapDBRuntimeError, match="must be exactly 19.0.3"):
        tapdb_runtime.ensure_tapdb_version()


def test_ensure_tapdb_version_requires_install(monkeypatch):
    def missing(name):
        raise tapdb_runtime.importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(tapdb_runtime.importlib.metadata, "version", missing)
    with pytest.raises(tapdb_runtime.TapDBRuntimeError, match="required but not installed"):
        tapdb_runtime.ensure_tapdb_version()


@pytest.mark.parametrize("path", ["", "relative.yaml", "/missing/config.yaml"])
def test_tapdb_path_has_no_environment_or_discovery_fallback(path):
    with pytest.raises(tapdb_runtime.TapDBRuntimeError, match="config"):
        tapdb_runtime._resolve_tapdb_config_path(
            namespace="dewey", client_id="dewey", config_path=path
        )


def test_fixture_profile_covers_all_roles_and_fresh_definitions():
    root = Path(__file__).resolve().parents[1]
    profile = IssuanceProfile.from_mapping(
        json.loads((root / "tests/support/meridian/issuance_profile.json").read_text())
    )
    assert profile.version == 2 and profile.mode == "canonical"
    assert profile.site == "Z" and profile.spec_version == "2.0.0"
    assert profile.registry_revision == "dewey-fixture-1"
    assert profile.euid_format()["hyphens"] == 2
    assert profile.role_prefixes.to_dict() == {
        "generic": "DG",
        "template": "DX",
        "lineage": "DE",
        "instances": {
            "data/artifact/generic": {
                "property": "storage_kind",
                "values": {"object": "DF", "prefix": "DP"},
            },
            "data/artifact_set": "DFS",
            "access/share": "DS",
        },
    }
    for pack in (root / "config/tapdb_templates/dewey").glob("*.json"):
        for item in json.loads(pack.read_text())["templates"]:
            coordinate = tuple(item[field] for field in ("category", "type", "subtype"))
            assert profile.accepts_template_prefix(item["instance_prefix"], coordinate=coordinate)


@pytest.mark.parametrize(
    "variant", ["approved", "historical", "different_storage_kind", "different_registry"]
)
def test_reserved_site_binds_exact_issuer_profile(monkeypatch, test_settings, variant, tmp_path):
    from daylily_tapdb.cli import db_config

    test_settings.tapdb_domain_code = "M"
    root = Path(__file__).resolve().parents[1]
    profile = json.loads((root / "tests/support/meridian/issuance_profile.json").read_text())
    profile["site"] = "M"
    approved = tmp_path / "approved-profile.json"
    approved.write_text(json.dumps(profile))
    test_settings.tapdb_issuance_profile_path = str(approved)
    if variant == "historical":
        profile = tapdb_runtime.ISSUANCE_PROFILE
    elif variant == "different_storage_kind":
        profile["role_prefixes"]["instances"]["data/artifact/generic"]["values"] = {
            "object": "DP",
            "prefix": "DF",
        }
    elif variant == "different_registry":
        profile["registry_revision"] = "different-revision"
    cfg = {
        "domain_code": "M",
        "owner_repo_name": "dewey",
        "engine_type": test_settings.database_target,
        "issuance_profile": profile,
    }
    monkeypatch.setattr(db_config, "get_db_config", lambda **kwargs: cfg)
    if variant == "approved":
        assert tapdb_runtime.load_runtime_config(test_settings) == cfg
    else:
        with pytest.raises(tapdb_runtime.TapDBRuntimeError, match="published Meridian 2"):
            tapdb_runtime.load_runtime_config(test_settings)


def test_runtime_config_resolves_declared_scope(test_settings):
    cfg = tapdb_runtime.load_runtime_config(test_settings)
    assert cfg["domain_code"] == "Z"
    assert cfg["owner_repo_name"] == "dewey"
    assert cfg["database"] == "dewey_test"


@pytest.mark.parametrize(
    "field,value",
    [
        ("tapdb_domain_code", "M"),
        ("tapdb_owner_repo_name", "another"),
        ("database_target", "aurora"),
    ],
)
def test_runtime_config_rejects_scope_disagreement(test_settings, field, value):
    setattr(test_settings, field, value)
    with pytest.raises(tapdb_runtime.TapDBRuntimeError, match="disagrees"):
        tapdb_runtime.load_runtime_config(test_settings)


def test_run_tapdb_cli_preserves_exact_config_and_argv(monkeypatch, explicit_tapdb_test_config):
    seen = {}
    monkeypatch.setattr(tapdb_runtime, "_resolve_tapdb_cli_executable", lambda: "/test/bin/tapdb")
    monkeypatch.setenv("MERIDIAN_DOMAIN_CODE", "Z")
    monkeypatch.setenv("TAPDB_OWNER_REPO", "dewey")

    def run(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(tapdb_runtime.subprocess, "run", run)
    tapdb_runtime.run_tapdb_cli(
        ["db", "schema", "drift-check", "--json", "--strict"],
        target="local",
        client_id="dewey",
        profile="test-profile",
        region="us-west-2",
        namespace="dewey",
        config_path=str(explicit_tapdb_test_config),
    )
    assert seen["argv"] == [
        "/test/bin/tapdb",
        "--config",
        str(explicit_tapdb_test_config),
        "db",
        "schema",
        "drift-check",
        "--json",
        "--strict",
    ]
    assert seen["env"]["AWS_PROFILE"] == "test-profile"
    assert "MERIDIAN_DOMAIN_CODE" not in seen["env"]
    assert "TAPDB_OWNER_REPO" not in seen["env"]
    assert "shell" not in seen


@pytest.mark.parametrize("stdout", ["", "not-json", "[]"])
def test_drift_check_rejects_invalid_success_receipts(
    monkeypatch, explicit_tapdb_test_config, stdout
):
    monkeypatch.setattr(
        tapdb_runtime,
        "run_tapdb_cli",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=stdout, stderr=""),
    )
    with pytest.raises(tapdb_runtime.TapDBRuntimeError, match="JSON"):
        tapdb_runtime.run_schema_drift_check(
            target="local",
            client_id="dewey",
            profile="test",
            region="us-west-2",
            namespace="dewey",
            config_path=str(explicit_tapdb_test_config),
        )


@pytest.mark.parametrize("returncode,status", [(0, "clean"), (1, "drift"), (2, "error")])
def test_drift_receipt_preserves_native_status_and_command_local_json(
    monkeypatch, explicit_tapdb_test_config, returncode, status
):
    payload = {
        "status": status,
        "strict": True,
        "counts": {"expected": {"tables": 2}, "live": {"tables": 2}},
    }
    seen = []

    def run(args, **kwargs):
        seen.append(args)
        assert kwargs["config_path"] == str(explicit_tapdb_test_config)
        assert kwargs["check"] is False
        return SimpleNamespace(returncode=returncode, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(tapdb_runtime, "run_tapdb_cli", run)
    result = tapdb_runtime.run_schema_drift_check(
        target="local",
        client_id="dewey",
        profile="test",
        region="us-west-2",
        namespace="dewey",
        config_path=str(explicit_tapdb_test_config),
    )
    assert seen == [["db", "schema", "drift-check", "--json", "--strict"]]
    assert result["status"] == (status if returncode < 2 else "check_failed")
    assert result["report"] == payload


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"status": "error"},
        {"status": "clean", "strict": False},
        {"status": "clean", "strict": True, "counts": {"expected": 1, "live": 1}},
    ],
)
def test_drift_does_not_treat_incomplete_success_as_clean(
    monkeypatch, explicit_tapdb_test_config, payload
):
    monkeypatch.setattr(
        tapdb_runtime,
        "run_tapdb_cli",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr=""),
    )
    with pytest.raises(tapdb_runtime.TapDBRuntimeError, match="incomplete or inconsistent"):
        tapdb_runtime.run_schema_drift_check(
            target="local",
            client_id="dewey",
            profile="test",
            region="us-west-2",
            namespace="dewey",
            config_path=str(explicit_tapdb_test_config),
        )


def test_cli_target_mismatch_fails_before_subprocess(monkeypatch, explicit_tapdb_test_config):
    monkeypatch.setattr(
        tapdb_runtime.subprocess,
        "run",
        lambda *a, **k: pytest.fail("must not invoke mismatched target"),
    )
    with pytest.raises(tapdb_runtime.TapDBRuntimeError, match="target disagrees"):
        tapdb_runtime.run_tapdb_cli(
            ["db", "status"],
            target="aurora",
            client_id="dewey",
            profile="test",
            region="us-west-2",
            namespace="dewey",
            config_path=str(explicit_tapdb_test_config),
        )
