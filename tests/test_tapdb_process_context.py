"""Exercise the released TapDB context with a real Dewey CLI context present."""

from contextlib import nullcontext
from pathlib import Path

import pytest
from cli_core_yo import runtime as cli_runtime
from cli_core_yo.errors import ContextNotInitializedError
from daylily_tapdb.cli.context import (
    active_context_overrides,
    clear_cli_context,
)
from daylily_tapdb.cli.db_config import get_admin_settings
from daylily_tapdb.web.runtime import dispose_all_runtime_engines

from dewey_service.cli import spec
from dewey_service.integrations import tapdb_runtime
from dewey_service.tapdb_backend import TapDBBackend


@pytest.fixture(autouse=True)
def isolated_process_context():
    clear_cli_context()
    yield
    dispose_all_runtime_engines()
    clear_cli_context()


@pytest.mark.parametrize("entrypoint", ["container", "qeo-package-cli"])
def test_backend_keeps_dewey_context_and_binds_released_tapdb_metrics(
    entrypoint, monkeypatch, test_settings, explicit_config_file
):
    context = None
    if entrypoint == "qeo-package-cli":
        context = cli_runtime.RuntimeContext(
            spec=spec,
            settings=cli_runtime.service_settings(spec, config=explicit_config_file),
            command_path=("qeo", "package", "register"),
            invocation={},
            backend=None,
            runtime_guard_mode="required",
            runtime_check_skipped=False,
            json_mode=False,
            jsonl_mode=False,
            debug=False,
            no_color=False,
            dry_run=False,
        )
    monkeypatch.setattr("dewey_service.tapdb_backend.get_settings", lambda: test_settings)
    with cli_runtime.invocation_context(context) if context else nullcontext():
        backend = TapDBBackend()
        tapdb_path = Path(test_settings.tapdb_config_path)
        assert backend.domain_code == test_settings.tapdb_domain_code
        assert active_context_overrides() == {
            "client_id": test_settings.tapdb_client_id,
            "database_name": test_settings.tapdb_database_name,
            "config_path": tapdb_path,
        }
        assert get_admin_settings() == get_admin_settings(config_path=tapdb_path)
        if context:
            assert cli_runtime.get_context() is context
            assert context.config_path == explicit_config_file
        else:
            with pytest.raises(ContextNotInitializedError):
                cli_runtime.get_context()


@pytest.mark.parametrize(
    "field,value",
    [
        ("tapdb_domain_code", "M"),
        ("tapdb_owner_repo_name", "another"),
        ("database_target", "aurora"),
    ],
)
def test_invalid_target_does_not_bind_tapdb_context(
    field, value, test_settings, explicit_config_file
):
    before = active_context_overrides()
    setattr(test_settings, field, value)
    with pytest.raises(tapdb_runtime.TapDBRuntimeError, match="disagrees"):
        tapdb_runtime.load_runtime_config(test_settings)
    assert active_context_overrides() == before
    with pytest.raises(ContextNotInitializedError):
        cli_runtime.get_context()
