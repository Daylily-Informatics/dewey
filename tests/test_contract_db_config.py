"""Check the CI fixture against the installed TapDB configuration contract offline."""

from pathlib import Path

from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.governance import GovernanceContext
from daylily_tapdb.issuance import profile_from_config
from daylily_tapdb.templates.loader import resolve_seed_config_dirs, validate_template_configs

from scripts.prepare_contract_db import stage_templates, write_config


def test_isolated_postgres_fixture_declares_native_and_dewey_allocators(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    cfg = get_db_config(config_path=write_config(tmp_path, repo))
    profile = profile_from_config(cfg)
    assert profile.version == 2 and profile.site == "Z"
    assert profile.registry_revision == "dewey-fixture-1"
    assert cfg["domain_code"] == "Z" and cfg["owner_repo_name"] == "dewey"
    assert cfg["engine_type"] == "local" and cfg["host"] == "localhost"
    assert cfg["operator_user"] != cfg["user"]
    GovernanceContext.for_config(cfg, profile).require_profile(profile)

    definitions, issues = validate_template_configs(
        resolve_seed_config_dirs(stage_templates(tmp_path, repo)),
        strict=True,
        issuance_profile=profile,
    )
    assert not [issue for issue in issues if issue.level == "error"]
    assert any(item["type"] == "prefix_revision" for item in definitions)
