from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer

import dewey_service.cli.test as test_cli


def _proc(returncode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode)


def test_run_tests_defaults_to_quiet_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    def fake_run(
        cmd: list[str],
        *,
        cwd: Path,
        check: bool,
        env: dict[str, str] | None = None,
    ) -> SimpleNamespace:
        calls.append({"cmd": cmd, "cwd": cwd, "check": check, "env": env})
        return _proc()

    monkeypatch.setattr(test_cli.subprocess, "run", fake_run)

    with pytest.raises(typer.Exit) as exc:
        test_cli.run_tests(SimpleNamespace(args=[]))

    assert exc.value.exit_code == 0
    assert calls == [
        {
            "cmd": [sys.executable, "-m", "pytest", "-q"],
            "cwd": test_cli.PROJECT_ROOT,
            "check": False,
            "env": test_cli.project_subprocess_env(),
        }
    ]


def test_run_tests_passes_through_pytest_args(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(
        cmd: list[str],
        *,
        cwd: Path,
        check: bool,
        env: dict[str, str] | None = None,
    ) -> SimpleNamespace:
        assert cwd == test_cli.PROJECT_ROOT
        assert check is False
        assert env is not None
        assert env.get("DAYHOFF_PROJECT_ROOT") == os.environ.get("DAYHOFF_PROJECT_ROOT")
        calls.append(cmd)
        return _proc()

    monkeypatch.setattr(test_cli.subprocess, "run", fake_run)

    with pytest.raises(typer.Exit) as exc:
        test_cli.run_tests(SimpleNamespace(args=["tests/test_cli_boot.py", "-q"]))

    assert exc.value.exit_code == 0
    assert calls == [[sys.executable, "-m", "pytest", "tests/test_cli_boot.py", "-q"]]


def test_run_coverage_requires_pytest_cov(monkeypatch: pytest.MonkeyPatch) -> None:
    errors: list[str] = []

    monkeypatch.setattr(test_cli.importlib.util, "find_spec", lambda name: None)
    monkeypatch.setattr(test_cli.ccyo_out, "error", lambda message: errors.append(message))

    with pytest.raises(typer.Exit) as exc:
        test_cli.run_coverage(SimpleNamespace(args=[]), html=False)

    assert exc.value.exit_code == 1
    assert errors == ["pytest-cov is not installed; run `python -m pip install -e .`"]


def test_run_coverage_builds_pytest_cov_command(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    success_messages: list[str] = []

    monkeypatch.setattr(test_cli.importlib.util, "find_spec", lambda name: object())

    def fake_run(
        cmd: list[str],
        *,
        cwd: Path,
        check: bool,
        env: dict[str, str] | None = None,
    ) -> SimpleNamespace:
        assert cwd == test_cli.PROJECT_ROOT
        assert check is False
        assert env is not None
        assert env.get("DAYHOFF_PROJECT_ROOT") == os.environ.get("DAYHOFF_PROJECT_ROOT")
        calls.append(cmd)
        return _proc()

    monkeypatch.setattr(test_cli.subprocess, "run", fake_run)
    monkeypatch.setattr(
        test_cli.ccyo_out, "success", lambda message: success_messages.append(message)
    )

    with pytest.raises(typer.Exit) as exc:
        test_cli.run_coverage(
            SimpleNamespace(args=["tests/test_cli_boot.py", "-q"]),
            html=True,
        )

    assert exc.value.exit_code == 0
    assert calls == [
        [
            sys.executable,
            "-m",
            "pytest",
            "--cov=dewey_service",
            "--cov-report=term-missing",
            "--cov-report=html:htmlcov",
            "tests/test_cli_boot.py",
            "-q",
        ]
    ]
    assert success_messages == ["HTML report: htmlcov/index.html"]


@pytest.mark.parametrize(
    "command, arguments, expected",
    [
        ("run", ["tests/test_storage_unit.py"], ["tests/test_storage_unit.py"]),
        (
            "run",
            ["--", "tests/test_storage_unit.py", "-q", "-p", "no:cacheprovider"],
            ["tests/test_storage_unit.py", "-q", "-p", "no:cacheprovider"],
        ),
        (
            "cov",
            ["tests/test_storage_unit.py"],
            ["--cov=dewey_service", "--cov-report=term-missing", "tests/test_storage_unit.py"],
        ),
        (
            "cov",
            ["--html", "--", "tests/test_storage_unit.py", "-q"],
            [
                "--cov=dewey_service",
                "--cov-report=term-missing",
                "--cov-report=html:htmlcov",
                "tests/test_storage_unit.py",
                "-q",
            ],
        ),
    ],
)
def test_registered_cli_forwards_pytest_arguments_and_exit_code(
    monkeypatch, command, arguments, expected
):
    from cli_core_yo.registry import CommandRegistry
    from typer.testing import CliRunner

    registry = CommandRegistry()
    test_cli.register(registry, SimpleNamespace())
    app = typer.Typer()
    registry.freeze()
    registry.bind(app, lambda entry, context, invoke: invoke())
    calls = []
    monkeypatch.setattr(test_cli.importlib.util, "find_spec", lambda name: object())

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _proc(7)

    monkeypatch.setattr(test_cli.subprocess, "run", fake_run)
    result = CliRunner().invoke(app, ["test", command, *arguments])
    assert result.exit_code == 7, result.output
    assert calls == [[sys.executable, "-m", "pytest", *expected]]
