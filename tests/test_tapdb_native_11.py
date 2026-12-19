"""Focused 11.0.2 transaction and optimistic concurrency contracts."""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from daylily_tapdb.revisions import RevisionConflict
from fastapi import HTTPException

from dewey_service.audit import (
    explicit_attribution_context,
    request_audit_context,
    transaction_attribution,
)
from dewey_service.integrations.tapdb_external_references import attach_observed_reference
from dewey_service.registry_access import Principal, principal_context
from dewey_service.tapdb_backend import TapDBBackend

SETTINGS = SimpleNamespace(
    auth_mode="external_broker",
    external_broker_handoff_exchange_url="https://login.example.test/handoff",
)


def test_human_subject_and_service_are_distinct_and_fresh():
    with (
        request_audit_context(),
        principal_context(Principal(subject="canonical-subject", email="display@example.test")),
    ):
        first = transaction_attribution(SETTINGS, "update", commit=True)
        second = transaction_attribution(SETTINGS, "update", commit=True)
    assert first.actor_kind == "human"
    assert first.actor_subject == "canonical-subject"
    assert first.request_id == second.request_id
    assert first.operation_id != second.operation_id
    with pytest.raises(ValueError, match="verified"):
        transaction_attribution(SETTINGS, "registration", commit=True)
    assert transaction_attribution(SETTINGS, "read", commit=False) is None
    with principal_context(Principal(subject="fixture-service-operator", service=True)):
        background = transaction_attribution(SETTINGS, "registration", commit=True)
    assert background.actor_kind == "service"
    assert background.actor_subject == "fixture-service-operator"
    with request_audit_context(), pytest.raises(ValueError, match="verified"):
        transaction_attribution(SETTINGS, "update", commit=True)


def test_observed_revision_is_forwarded_without_retry(monkeypatch):
    calls = []

    def update(*args, **kwargs):
        calls.append(kwargs)
        raise RevisionConflict("stale revision")

    monkeypatch.setattr("dewey_service.tapdb_backend.update_object", update)
    backend = object.__new__(TapDBBackend)
    backend.connection = SimpleNamespace(app_username="display-only")
    obj = SimpleNamespace(euid="owner-returned-object", record_revision=6)
    with pytest.raises(RevisionConflict):
        backend.update_persisted_fields(None, obj, {"name": "proposal"})
    assert len(calls) == 1
    assert calls[0]["expected_revision"] == 6


def test_pooled_transactions_have_separate_wrappers_and_conflicts_are_409(monkeypatch):
    connections = []

    @contextmanager
    def scope(**kwargs):
        yield SimpleNamespace(get_bind=lambda: None)

    def connect(path):
        conn = SimpleNamespace(session_scope=scope)
        connections.append(conn)
        return conn

    monkeypatch.setattr("dewey_service.tapdb_backend.get_db", connect)
    monkeypatch.setattr("dewey_service.tapdb_backend.instrument_engine", lambda engine: None)
    backend = object.__new__(TapDBBackend)
    backend.config_path = "/explicit/config.yaml"
    backend.settings = SETTINGS
    backend.connection = SimpleNamespace(app_username="dewey")
    backend.observability = None
    with (
        principal_context(Principal(subject="fixture-service-operator", service=True)),
        pytest.raises(HTTPException) as caught,
    ):
        with backend.session_scope(commit=True):
            raise RevisionConflict("stale revision")
    assert caught.value.status_code == 409
    with principal_context(Principal(subject="fixture-service-operator", service=True)):
        with backend.session_scope(commit=True):
            pass
    assert len(connections) == 2
    assert connections[0] is not connections[1]
    assert connections[0].attribution.request_id != connections[1].attribution.request_id


@pytest.mark.parametrize("revision", [None, 12])
def test_reference_attach_uses_observed_lineage(monkeypatch, revision):
    class Query:
        def join(self, *args):
            return self

        def filter(self, *args):
            return self

        def one_or_none(self):
            return None if revision is None else SimpleNamespace(record_revision=revision)

    captured = {}

    def attach(source, spec, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        "dewey_service.integrations.tapdb_external_references.ExternalReferenceService",
        lambda session: SimpleNamespace(attach=attach),
    )
    source = SimpleNamespace(uid=4, record_revision=8)
    spec = SimpleNamespace(
        relationship_type="evidence", target=SimpleNamespace(identity_key="fixture-identity")
    )
    attach_observed_reference(SimpleNamespace(query=lambda *args: Query()), source, spec)
    assert captured == {"expected_source_revision": 8, "expected_lineage_revision": revision}


def test_explicit_native_envelope_has_fresh_operations_and_is_reset(tmp_path):
    from daylily_tapdb.security_context import Attribution

    path = tmp_path / "attribution.json"
    envelope = Attribution(
        actor_kind="human",
        actor_issuer="https://login.example.test",
        actor_subject="canonical-subject",
        service_identity="dewey",
        request_id="explicit-invocation",
        operation_id="incoming-operation",
    )
    path.write_text(envelope.to_json())
    with explicit_attribution_context(path):
        first = transaction_attribution(SETTINGS, "write", commit=True)
        second = transaction_attribution(SETTINGS, "write", commit=True)
    assert first.actor_subject == second.actor_subject == envelope.actor_subject
    assert first.request_id == second.request_id == envelope.request_id
    assert first.operation_id != second.operation_id
    with pytest.raises(ValueError, match="verified"):
        transaction_attribution(SETTINGS, "write", commit=True)
