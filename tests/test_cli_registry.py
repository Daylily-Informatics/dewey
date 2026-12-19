from __future__ import annotations

import json

from cli_core_yo.runtime_checks import evaluate_prereq
from typer.testing import CliRunner

from dewey_service.cli import app, spec

runner = CliRunner()


def _runtime_prereq(key: str):
    assert spec.runtime is not None
    for prereq in spec.runtime.prereqs:
        if prereq.key == key:
            return prereq
    raise AssertionError(f"missing prereq {key}")


def test_cli_spec_requires_runtime_validation() -> None:
    assert app.spec is spec
    assert spec.runtime.guard_mode == "enforced"
    assert spec.runtime is not None
    assert spec.runtime.default_backend == "dewey-conda"
    assert spec.runtime.allow_skip_check is False
    assert {prereq.key for prereq in spec.runtime.prereqs} == {
        "dewey-conda-active-env",
        "dewey-conda-env-name",
        "dewey-daylily-tapdb",
        "dewey-daylily-auth-cognito",
    }


def test_cli_runtime_requires_active_conda_env() -> None:
    result = evaluate_prereq(
        _runtime_prereq("dewey-conda-active-env"),
        env={"CONDA_DEFAULT_ENV": ""},
    )

    assert result.status == "fail"
    assert "active deployment-scoped conda environment" in result.summary


def test_cli_runtime_requires_hyphenated_conda_env_name() -> None:
    result = evaluate_prereq(
        _runtime_prereq("dewey-conda-env-name"),
        env={"CONDA_DEFAULT_ENV": "DEWEY"},
    )

    assert result.status == "fail"
    assert "deployment-scoped conda environment name with '-'" in result.summary


def test_cli_registry_exposes_command_tree_and_policies() -> None:
    registry = app.registry

    for path in (
        "version",
        "server/status",
        "db/verify-templates",
        "db/registry-templates",
        "test/run",
        "tapdb/run",
        "cognito/status",
        "artifacts/versions",
        "sets/retention",
        "artifacts/register-revision",
        "artifacts/revision",
        "artifacts/revision-access",
        "artifacts/revision-retention",
    ):
        assert registry.get_command(path) is not None, path

    version_cmd = registry.get_command(("version",))
    server_status_cmd = registry.get_command(("server", "status"))
    db_verify_cmd = registry.get_command(("db", "verify-templates"))
    config_status_cmd = registry.get_command(("config", "status"))
    tapdb_run_cmd = registry.get_command(("tapdb", "run"))
    cognito_status_cmd = registry.get_command(("cognito", "status"))

    assert version_cmd is not None
    assert version_cmd.policy.runtime_guard == "exempt"

    assert server_status_cmd is not None
    assert server_status_cmd.policy.supports_json is True
    assert server_status_cmd.policy.prereq_tags == {"dewey-runtime"}

    assert db_verify_cmd is not None
    assert db_verify_cmd.policy.mutates_state is False
    assert db_verify_cmd.policy.interactive is False

    assert config_status_cmd is not None
    assert config_status_cmd.policy.prereq_tags == {"dewey-runtime"}

    assert tapdb_run_cmd is not None
    assert tapdb_run_cmd.policy.mutates_state is True

    assert cognito_status_cmd is not None
    assert cognito_status_cmd.policy.supports_json is True


def test_root_json_is_global_for_version() -> None:
    result = runner.invoke(app, ["--json", "version"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["app"] == "Dewey"


def test_json_rejected_for_non_json_command() -> None:
    result = runner.invoke(app, ["--json", "config", "status"])

    assert result.exit_code == 2
    payload = json.loads(result.stderr)
    assert payload["error"]["code"] == "contract_violation"
    assert payload["error"]["details"]["command"] == "config status"


def test_runtime_exempt_command_bypasses_runtime_guard(monkeypatch) -> None:
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    monkeypatch.delenv("CONDA_DEFAULT_ENV", raising=False)

    result = runner.invoke(app, ["--json", "version"])

    assert result.exit_code == 0
    assert json.loads(result.stdout)["app"] == "Dewey"


def test_runtime_required_command_fails_without_active_env(monkeypatch) -> None:
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    monkeypatch.delenv("CONDA_DEFAULT_ENV", raising=False)

    result = runner.invoke(app, ["--json", "server", "status"])

    assert result.exit_code == 3
    payload = json.loads(result.stderr)
    assert payload["error"]["code"] == "runtime_validation_failed"
    assert payload["error"]["details"]["summary"]["blocking_failures"] >= 1
