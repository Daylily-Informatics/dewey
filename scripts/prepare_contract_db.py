#!/usr/bin/env python3
"""Prepare a new, isolated Dewey sharing contract database for CI."""

import argparse
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path

import yaml

PORT = 54389
DOMAIN = "Z"


def fixture_issuance(repo: Path) -> dict:
    """Exercise Dewey’s role selectors with independent Z-only fixture grants."""
    registry = repo / "tests/support/meridian"
    profile = json.loads((registry / "issuance_profile.json").read_text())
    return {
        "governance_authorization": {"deployment_environment": "test"},
        "issuance_profile": profile,
        "domain_registry_path": str(registry / "domain_code_registry.json"),
        "prefix_ownership_registry_path": str(registry / "prefix_ownership_registry.json"),
    }


def write_config(root: Path, repo: Path) -> Path:
    config = {
        "meta": {
            "config_version": 4,
            "client_id": "dewey12test",
            "database_name": "dewey12_contract",
            "owner_repo_name": "dewey",
            **fixture_issuance(repo),
        },
        "target": {
            "domain_code": DOMAIN,
            "engine_type": "local",
            "host": "localhost",
            "port": PORT,
            "ui_port": 54390,
            "database": "dewey12_contract",
            "schema_name": "tapdb_dewey",
            "user": "dewey12_runtime",
            "password": "",
            "operator": {"user": "dewey12_operator", "password": ""},
            "unix_socket_dir": str(root / "socket"),
            "region": "us-west-2",
            "allow_global_claims": True,
        },
        "safety": {"safety_tier": "local", "destructive_operations": "confirm_required"},
    }
    path = root / "tapdb.yaml"
    path.write_text(yaml.safe_dump(config))
    path.chmod(0o600)
    return path


def stage_templates(root: Path, repo: Path) -> Path:
    """The TapDB loader scans every JSON file. Installation packs are separate manifests."""
    templates = root / "templates"
    target = templates / "dewey" / "templates.json"
    target.parent.mkdir(parents=True)
    shutil.copyfile(repo / "config/tapdb_templates/dewey/templates.json", target)
    return templates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    args = parser.parse_args()
    if not all(p.is_absolute() for p in (args.root, args.repo, args.postgres_bin)):
        parser.error("Use explicit absolute paths and a new isolated root")
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", PORT)) == 0:
            parser.error("Dedicated contract port is occupied")
    args.root.mkdir(mode=0o700)
    config = write_config(args.root, args.repo)
    env = dict(
        os.environ,
        PATH=str(args.postgres_bin) + os.pathsep + os.environ["PATH"],
        XDG_STATE_HOME=str(args.root / "state"),
    )
    base = [str(args.repo / ".venv/bin/tapdb"), "--config", str(config)]
    templates = stage_templates(args.root, args.repo)
    for command in (
        ["pg", "init"],
        ["pg", "start-local"],
        ["db", "create"],
        ["db", "schema", "apply"],
        ["db", "data", "seed", "--config", str(templates), "--include-workflow", "--skip-existing"],
    ):
        # Leave TapDB's own disposition on CI stdout/stderr, including failures.
        subprocess.run(base + command, env=env, check=True)


if __name__ == "__main__":
    main()
