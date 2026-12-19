"""Startup reads existing records and cannot invoke allocators or bootstrap paths."""

from contextlib import contextmanager
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace

import pytest
from daylily_tapdb.issuance import profile_from_config
from daylily_tapdb.templates.manager import TemplateManager

from dewey_service.service import DeweyService
from dewey_service.tapdb_backend import BOOT_TEMPLATE_DEFINITIONS, TapDBBackend
from scripts.prepare_contract_db import fixture_issuance


class ReadOnlyTemplateSession:
    def __init__(self, *, missing=False, prefix="DGX", spec=None):
        self.spec = spec
        self.reads = []
        self.missing = missing
        self.prefix = prefix

    def query(self, model):
        self.reads.append(model.__tablename__)
        return self

    def populate_existing(self):
        return self

    def filter(self, *criteria):
        return self

    def one_or_none(self):
        return self.first()

    def first(self):
        if self.missing:
            return None
        return SimpleNamespace(
            uid="persisted-template-test",
            euid="persisted-template-test",
            instance_prefix=self.prefix,
            euid_spec_version=self.spec,
            is_deleted=False,
        )

    def get(self, model, uid):
        self.reads.append(model.__tablename__)
        return self.first()

    def __getattr__(self, name):
        raise AssertionError(f"Startup attempted forbidden session operation: {name}")


@pytest.mark.parametrize(
    "missing,prefix,spec,error",
    [
        (False, "DGX", None, None),
        (True, "DGX", None, "Missing Dewey templates"),
        (False, "DG", None, "retain its DGX"),
        (False, "DG", "2.0.0", None),
        (False, "DGX", "2.0.0", "Meridian 2 role"),
        (False, "DP", "2.0.0", "Meridian 2 role"),
    ],
)
def test_verify_existing_uses_only_template_reads(missing, prefix, spec, error):
    session = ReadOnlyTemplateSession(missing=missing, prefix=prefix, spec=spec)
    commits = []

    @contextmanager
    def session_scope(*, commit=False):
        commits.append(commit)
        yield session

    backend = object.__new__(TapDBBackend)
    backend.domain_code = "Z"
    backend.issuance_profile = profile_from_config(
        fixture_issuance(Path(__file__).resolve().parents[1])
    )
    backend.templates = TemplateManager()
    backend.session_scope = session_scope
    service = DeweyService(backend)
    if error:
        with pytest.raises(RuntimeError, match=error):
            service.verify_existing()
    else:
        service.verify_existing()
        assert len(session.reads) == len(BOOT_TEMPLATE_DEFINITIONS)
    assert commits == [False]
    assert set(session.reads) == {"generic_template"}


def test_seed_module_and_mutating_shortcuts_are_absent():
    assert find_spec("dewey_service.db_seed") is None
    import dewey_service.cli.db as db

    for name in ("build", "seed", "repair_templates", "reset", "nuke"):
        assert not hasattr(db, name)
    assert not hasattr(DeweyService, "bootstrap")


def test_native_lifecycle_guidance_does_not_connect(monkeypatch):
    import dewey_service.cli.db as db

    seen = []
    monkeypatch.setattr(db.ccyo_out, "print_text", seen.append)
    monkeypatch.setattr(
        TapDBBackend, "__init__", lambda self, **kwargs: pytest.fail("must not connect")
    )
    db.lifecycle()
    assert "tapdb --config /absolute/operator-config.yaml" in seen[0]
    assert "Do not seed or overwrite historical Dewey templates" in seen[0]
