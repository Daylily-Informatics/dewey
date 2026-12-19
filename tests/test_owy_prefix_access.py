"""Offline HTTP contracts for OWY prefix writers and Bloom/Ursa revision readers."""

import json
from base64 import b64decode
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
import yaml
from daylily_tapdb.euid import HISTORICAL_SPEC_VERSION
from daylily_tapdb.web import runtime
from daylily_tapdb.web.dag_v2 import DagV2Limits, _manifest_for
from fastapi import HTTPException
from fastapi.testclient import TestClient

from dewey_service import tapdb_backend
from dewey_service.app import create_app
from dewey_service.owy_prefix_auth import validate_settings
from dewey_service.registry_access import Principal, principal, principal_context
from dewey_service.tapdb_backend import (
    ARTIFACT_SET_TEMPLATE,
    ARTIFACT_TEMPLATE,
    EXTERNAL_OBJECT_RELATION_TEMPLATE,
    EXTERNAL_OBJECT_TEMPLATE,
    PREFIX_REVISION_TEMPLATE,
    REGISTRATION_RECEIPT_TEMPLATE,
)
from scripts.prepare_contract_db import fixture_issuance
from tests.test_atlas_document_contracts import OTHER

# Lexical fixtures minted by the public Bloom 5.0.37 API smoke exercise.
# The offline transport supplies all run metadata. No live owner is contacted.
BLOOM_RUN = "M-BGX-1C"
ILMN_BLOOM_RUN = "M-BDX-1K"
ILMN_S3 = "s3://fixture/basecalls/testing/site/TESTING-ILMN/2026/run/"
ILMN_WORKSET = "M-BRM-23"
ILMN_FASTQ = "Analysis/1/Data/BCLConvert/fastq/"
ILMN_PROVENANCE = "testing-run-provenance.json"
ILMN_DOCUMENTS = {
    "RunInfo.xml": b"<RunInfo/>",
    "Analysis/1/Data/BCLConvert/SampleSheet.csv": b"Sample_ID,Sample_Name\n",
    ILMN_FASTQ + "Reports/Demultiplex_Stats.csv": b"Lane,SampleID\n",
}
BLOOM_TENANT = str(uuid4())
PRODUCER = "fixture-service-operator"
BASE = "s3://fixture/basecalls/testing/site/TESTING-ONT/"
S3 = BASE + "2026/run/"
LOCAL = "test-host:/incoming/TESTING-ONT/run/"
REVISIONS = "/api/v1/prefix-revisions"
EXTERNALS = "/api/v1/external-objects"
RELATIONS = "/api/v1/external-object-relations"
METADATA = {
    "source_system": "offwithyou",
    "run_name": "run",
    "run_type": "ont",
    "storage_uri": S3,
    "dataset_revision": "first",
}


def digest(token):
    return sha256(token.encode()).hexdigest()


@pytest.fixture
def credentials():
    return {name: "dewey_owy_" + token_urlsafe(32) for name in ("owy", "bloom", "ursa")}


@pytest.fixture
def illumina(settings):
    """Add a second producer and two readers in the same tenant."""
    tokens = {name: "dewey_owy_" + token_urlsafe(32) for name in ("owy", "bloom", "ursa")}
    subject = "fixture-illumina-operator"
    settings.local_storage_namespaces["illumina"] = {
        "host": "test-host",
        "root": "/replay/TESTING-ILMN",
        "producer_subjects": [subject],
    }
    settings.owy_prefix_producers[digest(tokens["owy"])] = {
        "subject": subject,
        "tenant_id": BLOOM_TENANT,
        "bloom_tenant_id": BLOOM_TENANT,
        "namespace": "illumina",
        "s3_prefix": ILMN_S3,
    }
    for name in ("bloom", "ursa"):
        settings.owy_prefix_consumers[digest(tokens[name])] = {
            "subject": f"fixture-illumina-{name}-reader",
            "service": name,
            "tenant_id": BLOOM_TENANT,
            "producer_subject": subject,
            "namespace": "illumina",
        }
    return tokens


@pytest.fixture
def settings(test_settings, credentials):
    test_settings.owy_replay_host = _TRANSFER_HOST
    test_settings.owy_replay_directory = "fixture-replay"
    test_settings.local_storage_namespaces = {
        "test": {"host": "test-host", "root": "/incoming", "producer_subjects": [PRODUCER]}
    }
    test_settings.owy_prefix_producers = {
        digest(credentials["owy"]): {
            "subject": PRODUCER,
            "tenant_id": BLOOM_TENANT,
            "bloom_tenant_id": BLOOM_TENANT,
            "namespace": "test",
            "s3_prefix": BASE,
        }
    }
    test_settings.owy_prefix_consumers = {
        digest(credentials[name]): {
            "subject": f"fixture-{name}-reader",
            "service": name,
            "tenant_id": BLOOM_TENANT,
            "producer_subject": PRODUCER,
            "namespace": "test",
        }
        for name in ("bloom", "ursa")
    }
    test_settings.external_reference_targets = [
        {
            "service_id": "bloom",
            "base_url": "https://bloom.example.test",
            "object_path": "/api/dag/v2/object/{euid}",
            "detail_url_template": "https://bloom.example.test/object/{euid}",
            "verify_ssl": True,
            "dag_read_token": "native-read-token",
        }
    ]
    return test_settings


def headers(token):
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid4())}


@pytest.fixture
def scoped_db(settings, explicit_tapdb_test_config, monkeypatch, tmp_path):
    """Exercise TapDB's real file and pool selection without opening a database."""
    path = tmp_path.resolve() / "owy.yaml"
    settings.owy_prefix_tapdb_config = str(path)
    settings.pool_rule_evaluator_tapdb_config = str(tmp_path.resolve() / "evaluator.yaml")
    doc = yaml.safe_load(explicit_tapdb_test_config.read_text())
    doc["meta"].update(fixture_issuance(Path(__file__).resolve().parents[1]))
    explicit_tapdb_test_config.write_text(yaml.safe_dump(doc))
    doc["target"].update(
        user="dewey_fixture_writer",
        tenant_id=BLOOM_TENANT,
        additional_tenant_ids=[],
        allow_global_claims=False,
    )
    path.write_text(yaml.safe_dump(doc))
    path.chmod(0o600)
    calls = []

    @contextmanager
    def transaction(connection, *, commit=False, read_only=False):
        calls.append(
            (
                connection._bundle.config_path,
                connection.attribution.actor_subject,
                commit,
                read_only,
            )
        )
        yield SimpleNamespace(get_bind=lambda: None)

    monkeypatch.setattr(runtime, "_bundles", {})
    monkeypatch.setattr(runtime, "_build_engine_for_cfg", lambda *a, **kw: None)
    monkeypatch.setattr(runtime.RuntimeDBConnection, "session_scope", transaction)
    monkeypatch.setattr(tapdb_backend, "instrument_engine", lambda engine: None)
    monkeypatch.setattr(tapdb_backend, "get_settings", lambda: settings)
    return tapdb_backend.TapDBBackend(), path, calls


def scoped_actor(settings, service):
    scope = next(item for item in validate_settings(settings).values() if item.service == service)
    return Principal(
        subject=scope.subject,
        service=True,
        internal=True,
        tenant_ids=(scope.tenant_id,),
        registry_tenant=UUID(scope.tenant_id),
        roles=("READ_WRITE",) if service == "owy" else ("READ_ONLY",),
        owy_scope=scope,
    )


@pytest.mark.parametrize("service", ["owy", "bloom", "ursa"])
def test_native_scope_is_per_request_and_cannot_switch_ordinary_writers(
    settings, scoped_db, service
):
    backend, path, calls = scoped_db
    shared = backend.connection._bundle.config_path
    ordinary = Principal(subject="ordinary", service=True, internal=True, roles=("ADMIN",))
    actor = scoped_actor(settings, service)
    writer = service == "owy"
    with principal_context(ordinary):
        with backend.session_scope(commit=True):
            with principal_context(actor), backend.session_scope(commit=writer):
                assert principal() == actor
        with backend.session_scope(commit=True):
            assert principal() == ordinary
    assert calls == [
        (shared, ordinary.subject, True, False),
        (str(path), actor.subject, writer, not writer),
        (shared, ordinary.subject, True, False),
    ]


@pytest.mark.parametrize("service", ["bloom", "ursa"])
def test_scoped_reader_cannot_open_a_writable_transaction(settings, scoped_db, service):
    backend, _, calls = scoped_db
    with principal_context(scoped_actor(settings, service)), pytest.raises(HTTPException) as error:
        with backend.session_scope(commit=True):
            pytest.fail("reader opened a writable transaction")
    assert error.value.status_code == 403
    assert not calls


@pytest.mark.parametrize(
    "change",
    [
        {"roles": ("ADMIN",)},
        {"registry_tenant": UUID(OTHER)},
        {"tenant_ids": (BLOOM_TENANT, OTHER)},
        {"service": False},
        {"subject": "ordinary"},
        {"pool_rule_tenant": UUID(BLOOM_TENANT)},
    ],
)
def test_ambiguous_actor_has_no_native_runtime(settings, scoped_db, change):
    backend, _, calls = scoped_db
    actor = replace(scoped_actor(settings, "owy"), **change)
    with principal_context(actor), pytest.raises(HTTPException) as error:
        with backend.session_scope(commit=True):
            pytest.fail("invalid actor opened a transaction")
    assert error.value.status_code == 403
    assert not calls


def test_run_owner_must_match_runtime_tenant(settings, scoped_db):
    backend, _, calls = scoped_db
    next(iter(settings.owy_prefix_producers.values()))["bloom_tenant_id"] = OTHER
    with principal_context(scoped_actor(settings, "owy")), pytest.raises(HTTPException) as error:
        with backend.session_scope(commit=True):
            pytest.fail("cross-tenant grant opened a transaction")
    assert error.value.status_code == 403
    assert not calls


@pytest.mark.parametrize(
    "change",
    [
        {"tenant_id": ""},
        {"tenant_id": OTHER},
        {"additional_tenant_ids": [OTHER]},
        {"allow_global_claims": True},
        {"operator": {"user": "fixture_operator"}},
        {"user": "dewey_test_runtime"},
        {"database": "unrelated"},
        {"schema_name": "unrelated"},
        {"port": 2},
    ],
)
def test_unauthorized_database_target_has_no_shared_fallback(settings, scoped_db, change):
    backend, path, calls = scoped_db
    doc = yaml.safe_load(path.read_text())
    doc["target"].update(change)
    path.write_text(yaml.safe_dump(doc))
    with principal_context(scoped_actor(settings, "owy")), pytest.raises(HTTPException) as error:
        with backend.session_scope(commit=True):
            pytest.fail("invalid target opened a transaction")
    assert error.value.status_code == 503
    assert not calls


def test_owy_different_issuer_binding_cannot_reach_the_writer(settings, scoped_db):
    backend, path, calls = scoped_db
    doc = yaml.safe_load(path.read_text())
    doc["meta"]["issuance_profile"]["registry_revision"] = "unrelated-fixture-revision"
    path.write_text(yaml.safe_dump(doc))
    with principal_context(scoped_actor(settings, "owy")), pytest.raises(HTTPException) as error:
        with backend.session_scope(commit=True):
            pytest.fail("a different issuer opened a transaction")
    assert error.value.status_code == 503
    assert not calls


@pytest.mark.parametrize("case", ["blank", "relative", "main", "evaluator", "missing", "invalid"])
def test_unavailable_owy_file_only_denies_scoped_requests(settings, scoped_db, case):
    backend, path, calls = scoped_db
    if case == "invalid":
        path.write_text("private-fixture-value: [malformed")
    settings.owy_prefix_tapdb_config = {
        "blank": "",
        "relative": path.name,
        "main": settings.tapdb_config_path,
        "evaluator": settings.pool_rule_evaluator_tapdb_config,
        "missing": str(path.with_name("missing.yaml")),
        "invalid": str(path),
    }[case]
    with principal_context(scoped_actor(settings, "ursa")), pytest.raises(HTTPException) as error:
        with backend.session_scope():
            pytest.fail("unauthorized config opened a transaction")
    assert error.value.status_code == 503
    assert error.value.detail == "Dedicated OWY database runtime unavailable"
    with principal_context(Principal(subject="ordinary", service=True)), backend.session_scope():
        assert calls == [(backend.connection._bundle.config_path, "ordinary", False, False)]


def revision(backend):
    return {
        "backend": backend,
        **({"namespace": "test"} if backend == "local" else {}),
        "storage_uri": LOCAL if backend == "local" else S3,
        "processing_context": {
            "purpose": "sequencing_qc",
            "platform": "ONT",
            "data_use": "testing",
            "result_input_eligible": False,
        },
        "manifest": {
            "source_system": "offwithyou",
            "run_name": "run",
            "run_type": "ont",
            "instrument_id": "TESTING-ONT",
            "dataset_revision": "first",
            "data_use": "testing",
            "result_input_eligible": False,
        },
    }


def external_run():
    return {
        "external_system": "bloom",
        "external_object_type": "sequencing_run",
        "external_object_id": BLOOM_RUN,
        "metadata": METADATA.copy(),
        "reference_target": {
            "kind": "tapdb_object",
            "target_euid_spec_version": HISTORICAL_SPEC_VERSION,
            "target_tenant_id": BLOOM_TENANT,
        },
    }


def illumina_revision(storage):
    payload = revision(storage)
    payload["processing_context"]["platform"] = "ILMN"
    payload["manifest"].update(instrument_id="TESTING-ILMN", run_type="illumina")
    if storage == "local":
        payload.update(namespace="illumina", storage_uri="test-host:/replay/TESTING-ILMN/run/")
    else:
        payload["storage_uri"] = ILMN_S3
        payload["manifest"]["destination_uri"] = ILMN_S3
    return payload


@pytest.fixture
def readable_documents():
    return {ILMN_S3 + name for name in (*ILMN_DOCUMENTS, ILMN_PROVENANCE)}


@pytest.fixture
def api(settings, service, backend, monkeypatch, readable_documents):
    backend.settings = settings
    allocate_lineage = backend.create_lineage

    def allocate_scoped_lineage(session, *, parent, child, **fields):
        assert parent.tenant_id == child.tenant_id == UUID(BLOOM_TENANT)
        edge = allocate_lineage(session, parent=parent, child=child, **fields)
        edge.tenant_id = parent.tenant_id
        return edge

    # The in-memory backend has no PostgreSQL policy CTEs. Model the parent grant
    # for fixture records only. Exercise the real middleware, registry, native
    # allocation, lineage, revision and external-reference checks above that grant.
    def visible(session, model, action, **options):
        assert session is backend and action in {"edit", "metadata", "download"}
        assert not principal().admin
        granted = model.tenant_id == principal().registry_tenant
        if action == "download":
            granted &= model.json_addl["storage_uri"].astext.in_(readable_documents)
        return granted

    def locations(session, coordinates, *, action):
        assert session is backend and action in {"metadata", "download"}
        return {
            (bucket, key): action == "metadata" or f"s3://{bucket}/{key}" in readable_documents
            for bucket, key in coordinates
        }, {}

    def records(session, query, action, *, exact_target_key):
        assert session is backend and action == "metadata"
        return [(row, row.json_addl["key"] == exact_target_key) for row in query.all()]

    monkeypatch.setattr(backend, "create_lineage", allocate_scoped_lineage)
    monkeypatch.setattr("dewey_service.registry_access.record_clause", visible)
    monkeypatch.setattr("dewey_service.services.registry.record_clause", visible)
    monkeypatch.setattr(service, "_storage_locations_batch", locations)
    monkeypatch.setattr(service, "_storage_record_access_batch", records)
    app = create_app(settings=settings, service=service)
    with TestClient(
        app,
        base_url=settings.share_application_origin,
        client=(settings.share_trusted_proxy_peer, 4300),
        headers={settings.share_ingress_assertion_header: settings.share_ingress_assertion},
        follow_redirects=False,
    ) as client:
        yield client


def register(api, token, storage):
    result = api.post(REVISIONS, json=revision(storage), headers=headers(token))
    assert result.status_code == 201, result.text
    return result.json()


@pytest.mark.parametrize("storage", ["local", "s3"])
def test_registration_receipt_replays_and_only_scoped_readers_can_fetch(
    api, credentials, backend, storage
):
    receipt = register(api, credentials["owy"], storage)
    assert receipt["tenant_id"] == BLOOM_TENANT
    assert receipt["storage_uri"] == revision(storage)["storage_uri"]
    repeated = api.post(REVISIONS, json=revision(storage), headers=headers(credentials["owy"]))
    assert repeated.status_code == 200 and repeated.json() == receipt
    for template in (ARTIFACT_TEMPLATE, PREFIX_REVISION_TEMPLATE, REGISTRATION_RECEIPT_TEMPLATE):
        assert len(backend.instances[template]) == 1
    assert backend.instances[PREFIX_REVISION_TEMPLATE][0].json_addl["producer_subject"] == PRODUCER
    path = f"{REVISIONS}/{receipt['revision_euid']}"
    for reader in ("bloom", "ursa"):
        result = api.get(path, headers=headers(credentials[reader]))
        assert result.status_code == 200 and result.json() == receipt
        denied = api.post(REVISIONS, json=revision(storage), headers=headers(credentials[reader]))
        assert denied.status_code == 403
    assert api.get(path, headers=headers(credentials["owy"])).status_code == 403


@pytest.mark.parametrize("role", ["owy", "bloom", "ursa"])
def test_no_general_registry_dag_sharing_or_storage_access(api, credentials, role):
    auth = headers(credentials[role])
    for method, path in [
        ("GET", "/api/v1/artifacts"),
        ("GET", "/api/dag/manifest"),
        ("POST", "/api/v1/records"),
        ("POST", "/api/v1/shares"),
        ("POST", f"{REVISIONS}/fixture-revision/retention"),
        ("POST", f"{REVISIONS}/fixture-revision/access"),
    ]:
        assert api.request(method, path, headers=auth).status_code == 403, (method, path)
    if role != "owy":
        for path in (EXTERNALS, RELATIONS):
            assert api.post(path, headers=auth, json={}).status_code == 403


@pytest.mark.parametrize("storage", ["local", "s3"])
def test_instrument_grants_are_disjoint_in_one_tenant(illumina, api, credentials, storage):
    for owner, other, payload in (
        (illumina, credentials, illumina_revision(storage)),
        (credentials, illumina, revision(storage)),
    ):
        denied = api.post(REVISIONS, json=payload, headers=headers(other["owy"]))
        assert denied.status_code == 403
        created = api.post(REVISIONS, json=payload, headers=headers(owner["owy"]))
        assert created.status_code == 201, created.text
        receipt = created.json()
        path = f"{REVISIONS}/{receipt['revision_euid']}"
        for reader in ("bloom", "ursa"):
            assert api.get(path, headers=headers(owner[reader])).json() == receipt
            assert api.get(path, headers=headers(other[reader])).status_code == 404


@pytest.fixture
def handoff(illumina, api, settings, storage):
    payload = illumina_revision("s3")
    groups = {
        label: [f"{ILMN_FASTQ}{label}_R{read}.fastq.gz" for read in (1, 2)]
        for label in ("library", "control", "blank")
    }
    return _enroll_handoff(
        api, settings, storage, illumina, payload, groups, ILMN_DOCUMENTS, "ILMN", ILMN_WORKSET
    )


def _enroll_handoff(api, settings, storage, tokens, payload, groups, reports, platform, workset):
    producer = settings.owy_prefix_producers[digest(tokens["owy"])]
    created = api.post(REVISIONS, json=payload, headers=headers(tokens["owy"]))
    assert created.status_code == 201, created.text
    receipt = created.json()
    grant = {
        **{k: receipt[k] for k in ("tenant_id", "prefix_euid", "revision_euid", "receipt_euid")},
        "s3_prefix": receipt["storage_uri"],
        "dataset_revision": receipt["manifest"]["dataset_revision"],
        "workset_euid": workset,
        "groups": groups,
    }
    settings.owy_member_handoffs[producer["subject"]] = grant
    evidence = {
        "schema": "owy.testing-instrument-run/1",
        "labcode": "testing",
        "instrument": payload["manifest"]["instrument_id"],
        "platform": platform,
        "software_replay": True,
        "physical_acquisition_claimed": False,
        "result_input_eligible": False,
        "run_name": receipt["manifest"]["run_name"],
        "workset_euid": workset,
        "members": [
            {"library_label": label, "exercise_files": paths} for label, paths in groups.items()
        ],
        "files": [
            {"file": path, "library": label} for label, paths in groups.items() for path in paths
        ],
    }
    documents = {**reports, ILMN_PROVENANCE: json.dumps(evidence).encode()}
    root = receipt["storage_uri"].removeprefix("s3://fixture/")
    for name, data in documents.items():
        storage.put_bytes(bucket="fixture", key=root + name, body=data)
    # The storage fixture has no downloadable body for any data member.
    for paths in groups.values():
        for path in paths:
            storage.seed_object(bucket="fixture", key=root + path, version_id=str(uuid4()))
    return grant, documents


def submit_handoff(api, token, revision_euid, *, body=None):
    auth = headers(token) | {"Idempotency-Key": f"owy-member-handoff-{revision_euid}"}
    return api.post(
        f"{REVISIONS}/{revision_euid}/member-handoff",
        headers=auth,
        json={} if body is None else body,
    )


def test_handoff_replays_exact_file_set_and_metadata_receipts(illumina, api, handoff, backend):
    grant, documents = handoff
    revision_euid = grant["revision_euid"]
    result = submit_handoff(api, illumina["owy"], revision_euid)
    assert result.status_code == 200, result.text
    body = result.json()
    for key in (
        "tenant_id",
        "prefix_euid",
        "revision_euid",
        "receipt_euid",
        "dataset_revision",
        "workset_euid",
    ):
        assert body[key] == grant[key]
    assert {k: b64decode(v, validate=True) for k, v in body["metadata_b64"].items()} == documents
    paths = {path for members in grant["groups"].values() for path in members}
    assert set(body["files"]) == paths | set(documents)
    assert set(body["sets"]) == set(grant["groups"])
    for path, file in body["files"].items():
        assert file["storage_uri"] == ILMN_S3 + path
        assert file["tenant_id"] == BLOOM_TENANT and file["euid_spec_version"]
    for label, members in grant["groups"].items():
        group = body["sets"][label]
        assert group["tenant_id"] == BLOOM_TENANT and group["euid_spec_version"]
        expected = {body["files"][path]["artifact_euid"] for path in members}
        assert set(group["artifact_euids"]) == expected
        record = backend.find_by_euid(
            backend, template_code=ARTIFACT_SET_TEMPLATE, euid=group["artifact_set_euid"]
        )
        children = backend.list_children(
            backend, parent=record, relationship_type="artifact_set_member"
        )
        assert {child.euid for child in children} == expected
    edges = len(backend.lineages)
    repeated = submit_handoff(api, illumina["owy"], revision_euid)
    assert repeated.status_code == 200 and repeated.json() == body
    assert len(backend.instances[ARTIFACT_TEMPLATE]) == 1 + len(body["files"])
    assert len(backend.instances[ARTIFACT_SET_TEMPLATE]) == len(grant["groups"])
    assert len(backend.lineages) == edges


def test_handoff_requires_the_specific_illumina_writer_and_revision(
    illumina, api, handoff, credentials, backend, settings
):
    grant, _ = handoff
    revision_euid = grant["revision_euid"]
    other = register(api, credentials["owy"], "s3")
    for token in (*credentials.values(), illumina["bloom"], illumina["ursa"], "token-123"):
        assert submit_handoff(api, token, revision_euid).status_code == 403
    assert submit_handoff(api, illumina["owy"], other["revision_euid"]).status_code == 403
    settings.owy_member_handoffs = {}
    assert submit_handoff(api, illumina["owy"], revision_euid).status_code == 403
    assert not backend.instances.get(ARTIFACT_SET_TEMPLATE)


@pytest.mark.parametrize(
    "platform,run,path,reports",
    [
        (
            "ONT",
            "20261214_test",
            "fastq_pass/barcode01/member.fastq.gz",
            {"final_summary_testing.txt": b"run_id=20261214_test\ninstrument=TESTING-ONT\n"},
        ),
        (
            "ULTIMA",
            "123-20261214_1415",
            "TESTING-member-123-QC/member.fastq.gz",
            {
                "123_LibraryInfo.xml": b"<SampleInfo/>",
                "123_SequencingInfo.json": b'{"run":"123-20261214_1415","instrument":"TESTING-ULTIMA"}',
                "merged_trimmer-stats.csv": b"read group\n",
            },
        ),
    ],
)
def test_exact_transfer_isolated_per_platform_and_run(
    platform,
    run,
    path,
    reports,
    api,
    settings,
    storage,
    credentials,
    illumina,
    handoff,
    readable_documents,
):
    producer = settings.owy_prefix_producers[digest(credentials["owy"])]
    instrument = f"TESTING-{platform}"
    root = "/incoming/" + instrument
    settings.local_storage_namespaces["test"]["root"] = root
    s3 = f"s3://fixture/basecalls/testing/site/{instrument}/2026/{run}/"
    producer["s3_prefix"] = s3
    readable_documents.update(s3 + name for name in (*reports, ILMN_PROVENANCE))
    if platform == "ONT":
        summary = "sequencing_summary_testing.txt"
        readable_documents.add(s3 + summary)
        # No downloadable body. Registration must use a metadata-only request.
        summary_key = s3.removeprefix("s3://fixture/") + summary
        storage.seed_object(bucket="fixture", key=summary_key, version_id="issued-version")
    for backend, uri in (("local", f"test-host:{root}/{run}/"), ("s3", s3)):
        payload = revision(backend)
        payload["processing_context"]["platform"] = platform
        payload["storage_uri"] = uri
        payload["manifest"].update(
            instrument_id=instrument, run_type=platform.lower(), run_name=run
        )
        bad = {**payload, "storage_uri": uri + run + "/"}
        assert api.post(REVISIONS, json=bad, headers=headers(credentials["owy"])).status_code == 403
        if backend == "local":
            created = api.post(REVISIONS, json=payload, headers=headers(credentials["owy"]))
            assert created.status_code == 201, created.text
            revision_id = created.json()["revision_euid"]
        else:
            grant, documents = _enroll_handoff(
                api,
                settings,
                storage,
                credentials,
                payload,
                {"library": [path]},
                reports,
                platform.lower(),
                "exercise-workset",
            )
            revision_id = grant["revision_euid"]
        for reader in ("ursa", "bloom"):
            endpoint = f"{REVISIONS}/{revision_id}"
            assert api.get(endpoint, headers=headers(credentials[reader])).status_code == 200
            assert api.get(endpoint, headers=headers(illumina[reader])).status_code == 404
    first = submit_handoff(api, credentials["owy"], revision_id)
    assert first.status_code == 200, first.text
    result = first.json()
    expected_files = set(documents) | {path}
    if platform == "ONT":
        expected_files.add(summary)
        assert result["files"][summary]["etag"] == "etag-1"
        assert result["files"][summary]["version_id"] == "issued-version"
        storage.seed_object(bucket="fixture", key=summary_key, version_id="later-version")
    assert set(result["files"]) == expected_files
    assert result["sets"]["library"]["artifact_euids"] == [result["files"][path]["artifact_euid"]]
    assert {k: b64decode(v) for k, v in result["metadata_b64"].items()} == documents
    assert submit_handoff(api, credentials["owy"], revision_id).json() == result
    assert submit_handoff(api, illumina["owy"], revision_id).status_code == 403
    assert submit_handoff(api, illumina["owy"], handoff[0]["revision_euid"]).status_code == 200
    grant["groups"] = {"library": [ILMN_FASTQ + "member.fastq.gz"]}
    with pytest.raises(ValueError, match="declared files"):
        validate_settings(settings)


def test_same_instrument_grants_are_bound_to_one_named_run(illumina, credentials, settings, api):
    producer = settings.owy_prefix_producers[digest(credentials["owy"])]
    settings.local_storage_namespaces["test"]["root"] = "/other/TESTING-ILMN"
    producer["s3_prefix"] = ILMN_S3
    with pytest.raises(ValueError, match="overlap"):
        validate_settings(settings)
    producer["s3_prefix"] = ILMN_S3.removesuffix("run/") + "second/"
    for selected, other, run in ((illumina, credentials, "run"), (credentials, illumina, "second")):
        payload = illumina_revision("s3")
        uri = settings.owy_prefix_producers[digest(selected["owy"])]["s3_prefix"]
        payload["storage_uri"] = uri
        payload["manifest"].update(run_name=run, destination_uri=uri)
        assert api.post(REVISIONS, json=payload, headers=headers(other["owy"])).status_code == 403
        created = api.post(REVISIONS, json=payload, headers=headers(selected["owy"]))
        assert created.status_code == 201, created.text
        endpoint = f"{REVISIONS}/{created.json()['revision_euid']}"
        for role in ("bloom", "ursa"):
            assert api.get(endpoint, headers=headers(other[role])).status_code == 404
            assert api.get(endpoint, headers=headers(selected[role])).status_code == 200


def test_handoff_rejects_arbitrary_request_keys_and_member_selection(
    illumina, api, handoff, backend
):
    grant, _ = handoff
    revision_euid = grant["revision_euid"]
    token = illumina["owy"]
    path = f"{REVISIONS}/{revision_euid}/member-handoff"
    assert api.post(path, headers=headers(token), json={}).status_code == 400
    override = {"groups": {"extra": [ILMN_FASTQ + "sibling.fastq.gz"]}}
    denied = submit_handoff(api, token, revision_euid, body=override)
    assert denied.status_code == 422, denied.text
    assert len(backend.instances[ARTIFACT_TEMPLATE]) == 1
    assert not backend.instances.get(ARTIFACT_SET_TEMPLATE)


@pytest.mark.parametrize(
    "change",
    [
        {"tenant_id": OTHER},
        {"s3_prefix": S3},
        {"groups": {}},
        {"groups": {"only": []}},
        {"groups": {"a": [ILMN_FASTQ + "../sibling.fastq.gz"]}},
        {"groups": {"a": ["RunInfo.xml"]}},
        {"groups": {"a": [ILMN_FASTQ + "a.fastq.gz"], "b": [ILMN_FASTQ + "a.fastq.gz"]}},
    ],
)
def test_handoff_config_requires_exact_disjoint_members(handoff, settings, change):
    grant, _ = handoff
    grant.update(change)
    with pytest.raises(ValueError):
        validate_settings(settings)


@pytest.mark.parametrize(
    "change",
    [
        {"software_replay": False},
        {"schema": "unrelated"},
        {"platform": "ont"},
        {"instrument": "TESTING-ONT"},
        {"labcode": "production"},
        {"files": [{"file": "wrong.fastq.gz", "library": "other"}]},
        {"physical_acquisition_claimed": True},
        {"result_input_eligible": True},
        {"run_name": "sibling"},
        {"workset_euid": ILMN_BLOOM_RUN},
        {"members": []},
    ],
)
def test_handoff_requires_matching_test_provenance(illumina, api, handoff, storage, change):
    grant, documents = handoff
    mismatched = json.loads(documents[ILMN_PROVENANCE]) | change
    storage.put_bytes(
        bucket="fixture",
        key=ILMN_S3.removeprefix("s3://fixture/") + ILMN_PROVENANCE,
        body=json.dumps(mismatched).encode(),
    )
    response = submit_handoff(api, illumina["owy"], grant["revision_euid"])
    assert response.status_code == 409, response.text
    assert "metadata_b64" not in response.json()


@pytest.mark.parametrize("suffix", ["", "2026/", "year/run/", "2026/run/nested/"])
def test_illumina_grant_requires_one_year_and_run(illumina, settings, suffix):
    producer = settings.owy_prefix_producers[digest(illumina["owy"])]
    producer["s3_prefix"] = ILMN_S3.removesuffix("2026/run/") + suffix
    with pytest.raises(ValueError, match="year/run"):
        validate_settings(settings)


@pytest.mark.parametrize("storage", ["local", "s3"])
@pytest.mark.parametrize("suffix", ["sibling/", "run/nested/", "run/nested/run/"])
def test_illumina_run_grant_rejects_siblings_and_descendants(illumina, api, storage, suffix):
    request = illumina_revision(storage)
    uri = request["storage_uri"].removesuffix("run/") + suffix
    request["storage_uri"] = uri
    request["manifest"]["run_name"] = suffix.rstrip("/").split("/")[-1]
    if storage == "s3":
        request["manifest"]["destination_uri"] = uri
    denied = api.post(REVISIONS, json=request, headers=headers(illumina["owy"]))
    assert denied.status_code == 403


@pytest.mark.parametrize(
    "field,change",
    [
        ("processing_context", {"platform": "ONT"}),
        ("processing_context", {"result_input_eligible": True}),
        ("manifest", {"instrument_id": "TESTING-ONT"}),
        ("manifest", {"run_type": "ont"}),
        ("manifest", {"run_name": "sibling"}),
        ("manifest", {"result_input_eligible": True}),
    ],
)
def test_illumina_scope_rejects_mixed_or_result_eligible_evidence(illumina, api, field, change):
    payload = illumina_revision("local")
    payload[field].update(change)
    result = api.post(REVISIONS, json=payload, headers=headers(illumina["owy"]))
    assert result.status_code == 403


def test_dedicated_and_general_auth_do_not_substitute_for_each_other(settings, client, credentials):
    assert not settings.api_tokens().intersection(credentials.values())
    assert client.get("/api/v1/artifacts", headers=headers("token-123")).status_code == 200
    assert client.get("/api/v1/artifacts").status_code == 401
    unknown = headers("dewey_owy_" + token_urlsafe(32))
    assert client.post(REVISIONS, json=revision("local"), headers=unknown).status_code == 401
    unscoped = client.post(REVISIONS, json=revision("local"), headers=headers("token-123"))
    assert unscoped.status_code == 403
    spoof = headers(credentials["owy"]) | {"X-DAYLILY-Service-ID": "ursa"}
    assert client.post(REVISIONS, json=revision("s3"), headers=spoof).status_code == 403


@pytest.mark.parametrize(
    "storage,change",
    [
        ("local", {"namespace": "elsewhere"}),
        ("local", {"storage_uri": "other:/incoming/TESTING-ONT/run/"}),
        ("local", {"storage_uri": "test-host:/incoming-other/TESTING-ONT/run/"}),
        ("s3", {"storage_uri": S3.replace("site/", "site-elsewhere/")}),
        ("s3", {"storage_uri": S3.replace("fixture/", "another-bucket/")}),
        ("s3", {"storage_uri": BASE + "../outside/TESTING-ONT/2026/run/"}),
        ("s3", {"retention": {"mode": "GOVERNANCE", "retain_until": "2040-01-01T00:00:00Z"}}),
    ],
)
def test_storage_escape_rejected_before_registration(api, credentials, backend, storage, change):
    result = api.post(
        REVISIONS, json=revision(storage) | change, headers=headers(credentials["owy"])
    )
    assert result.status_code == 403, result.text
    assert not backend.instances.get(ARTIFACT_TEMPLATE)
    assert not backend.instances.get(PREFIX_REVISION_TEMPLATE)


@pytest.mark.parametrize("field", ["processing_context", "manifest"])
def test_qc_data_cannot_be_made_result_eligible(api, credentials, backend, field):
    request = revision("s3")
    request[field]["result_input_eligible"] = True
    result = api.post(REVISIONS, json=request, headers=headers(credentials["owy"]))
    assert result.status_code == 403
    assert not backend.instances.get(PREFIX_REVISION_TEMPLATE)


@pytest.mark.parametrize(
    "change",
    [
        {"service": "other"},
        {"tenant_id": OTHER},
        {"namespace": "other"},
        {"producer_subject": "other"},
        {"subject": PRODUCER},
        {"roles": ["ADMIN"]},
    ],
)
def test_reader_cannot_be_configured_outside_exact_producer_grant(settings, credentials, change):
    settings.owy_prefix_consumers[digest(credentials["bloom"])].update(change)
    with pytest.raises(ValueError):
        validate_settings(settings)


def test_credentials_cannot_double_as_generic_bearers_or_registry_subjects(settings, credentials):
    settings.api_bearer_tokens = credentials["owy"]
    assert credentials["owy"] not in settings.api_tokens()
    with pytest.raises(ValueError, match="general bearer"):
        validate_settings(settings)
    settings.api_bearer_tokens = ""
    settings.registry_service_principals[digest(credentials["ursa"])] = {
        "subject": "another-service",
        "roles": ["READ_WRITE"],
    }
    with pytest.raises(ValueError, match="distinct"):
        validate_settings(settings)


@pytest.mark.parametrize(
    "root,reason",
    [
        ("/", "isolated OWY testing root"),
        ("/mnt", "isolated OWY testing root"),
        ("/mnt/seqdata", "isolated OWY testing root"),
        ("/mnt/seqdata/testing", "selected testing instrument root and a year/run S3 prefix"),
    ],
)
def test_producer_must_have_an_isolated_storage_root(settings, root, reason):
    settings.local_storage_namespaces["test"]["root"] = root
    with pytest.raises(ValueError, match=reason):
        validate_settings(settings)


_TRANSFER_HOST = "transfer.site.example.invalid"
_REPLAY_ROOT = "/mnt/seqdata/fixture-replay"


@pytest.mark.parametrize(
    "slot,platform,run",
    [
        ("illumina/fixture-a", "ILMN", "20261214_TESTINGILMN_0002_TEST"),
        ("illumina/fixture-b", "ILMN", "20261214_TESTINGILMN_0003_TEST"),
        ("ultima/fixture-c", "ULTIMA", "123-20261214_0001"),
        ("ont/fixture-d", "ONT", "LRSET-20261214-TESTING-ONT-SCREEN"),
        ("ont/fixture-e", "ONT", "LRSET-20261214-TESTING-ONT-PROD"),
    ],
)
def test_issued_nas_run_keeps_one_local_source_and_same_year(
    slot, platform, run, settings, credentials, api
):
    instrument = f"TESTING-{platform}"
    root = f"{_REPLAY_ROOT}/{slot}/source/{instrument}"
    settings.local_storage_namespaces["test"].update(host=_TRANSFER_HOST, root=root)
    grant = settings.owy_prefix_producers[digest(credentials["owy"])]
    grant["s3_prefix"] = f"s3://fixture/basecalls/testing/site/{instrument}/2026/{run}/"
    payload = revision("local")
    payload["processing_context"]["platform"] = platform
    payload["manifest"].update(
        instrument_id=instrument,
        run_type="illumina" if platform == "ILMN" else platform.lower(),
        run_name=run,
    )
    payload["storage_uri"] = f"{_TRANSFER_HOST}:{root}/{run}/"
    response = api.post(REVISIONS, json=payload, headers=headers(credentials["owy"]))
    assert response.status_code == 201, response.text
    for path in ("sibling", f"{run}/nested", f"nested/{run}"):
        payload["storage_uri"] = f"{_TRANSFER_HOST}:{root}/{path}/"
        payload["manifest"]["run_name"] = path.rsplit("/", 1)[-1]
        assert (
            api.post(REVISIONS, json=payload, headers=headers(credentials["owy"])).status_code
            == 403
        )
    grant["s3_prefix"] = grant["s3_prefix"].replace("/2026/", "/2025/")
    with pytest.raises(ValueError, match="grant year"):
        validate_settings(settings)


@pytest.mark.parametrize(
    "host,slot",
    [
        ("another-host", "ont/fixture-e/source/TESTING-ONT"),
        (_TRANSFER_HOST, "ont/fixture-e"),
        (_TRANSFER_HOST, "ont/fixture-e/source/TESTING-ONT/nested"),
        (_TRANSFER_HOST, "ultima/fixture-c/source/TESTING-ONT"),
        (_TRANSFER_HOST, "ont/other/source/TESTING-ONT"),
        (_TRANSFER_HOST, "ont/fixture-d/source/TESTING-ONT"),
    ],
)
def test_nas_denies_wrong_host_slot_and_instrument_wide_grants(settings, host, slot):
    settings.local_storage_namespaces["test"].update(host=host, root=f"{_REPLAY_ROOT}/{slot}")
    with pytest.raises(ValueError):
        validate_settings(settings)


@pytest.mark.parametrize(
    "root",
    [
        "/mnt/seqdata/unapproved/fixture/source/TESTING-ONT",
        f"{_REPLAY_ROOT}/illumina/fixture-d/source/TESTING-ONT",
        f"{_REPLAY_ROOT}/fixture-d/source/TESTING-ONT",
    ],
)
def test_nas_denies_unlisted_paths_even_for_an_exact_run(settings, credentials, root):
    settings.local_storage_namespaces["test"].update(host=_TRANSFER_HOST, root=root)
    grant = settings.owy_prefix_producers[digest(credentials["owy"])]
    grant["s3_prefix"] = "s3://fixture/basecalls/testing/site/TESTING-ONT/2026/LRSET-20261214-TEST/"
    with pytest.raises(ValueError, match="isolated"):
        validate_settings(settings)


@pytest.mark.parametrize(
    "template,field,value",
    [
        (PREFIX_REVISION_TEMPLATE, "producer_subject", "another-writer"),
        (REGISTRATION_RECEIPT_TEMPLATE, "producer_subject", "another-writer"),
        (REGISTRATION_RECEIPT_TEMPLATE, "registration_kind", "unrelated"),
        (ARTIFACT_TEMPLATE, "storage_uri", LOCAL),
        (ARTIFACT_TEMPLATE, "storage_kind", "object"),
    ],
)
def test_mismatched_revision_or_registration_is_not_disclosed(
    api, credentials, backend, template, field, value
):
    registration = register(api, credentials["owy"], "s3")
    backend.instances[template][0].json_addl[field] = value
    path = f"{REVISIONS}/{registration['revision_euid']}"
    denied = api.get(path, headers=headers(credentials["bloom"]))
    assert denied.status_code == 404
    assert "storage_uri" not in denied.json()


def test_cross_tenant_and_query_override_reads_fail_closed(api, credentials, backend):
    registration = register(api, credentials["owy"], "local")
    path = f"{REVISIONS}/{registration['revision_euid']}"
    auth = headers(credentials["ursa"])
    assert api.get(path, headers=auth, params={"tenant_id": OTHER}).status_code == 403
    assert api.get(path, headers=auth | {"X-DAYLILY-Service-ID": "bloom"}).status_code == 403
    backend.instances[PREFIX_REVISION_TEMPLATE][0].tenant_id = UUID(OTHER)
    assert api.get(path, headers=auth).status_code == 404


@pytest.fixture
def bloom_owner(monkeypatch):
    properties = {
        "source_system": "offwithyou-seqnas-xfer",
        "run_name": METADATA["run_name"],
        "run_type": METADATA["run_type"],
        "storage_uri": S3,
    }
    owner = {
        "service_id": "bloom",
        "record_type": "instance",
        "category": "data",
        "type": "sequencing-run",
        "subtype": "ont",
        "version": "2.1",
        "euid": BLOOM_RUN,
        "tenant_id": BLOOM_TENANT,
        "euid_spec_version": HISTORICAL_SPEC_VERSION,
        "properties": properties,
    }
    manifest = _manifest_for(
        service_id="bloom", display_name="Bloom", limits=DagV2Limits(2, 100, 10)
    ).to_dict()

    def respond(request):
        assert request.method == "GET" and request.url.host == "bloom.example.test"
        assert request.headers["Authorization"] == "Bearer native-read-token"
        if request.url.path == "/api/dag/manifest":
            return httpx.Response(200, json=manifest)
        assert request.url.path == f"/api/dag/v2/object/{owner['euid']}"
        return httpx.Response(200, json=owner)

    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        "dewey_service.app.httpx.AsyncClient",
        lambda **options: async_client(transport=httpx.MockTransport(respond), **options),
    )
    return owner


def link(prefix, external):
    return {
        "target_type": "artifact",
        "target_euid": prefix["prefix_euid"],
        "external_object_euid": external["external_object_euid"],
        "relation_type": "bloom_sequencing_run",
        "metadata": METADATA.copy(),
    }


def test_illumina_link_requires_matching_run_type_and_bloom_subtype(illumina, api, bloom_owner):
    token = illumina["owy"]
    result = api.post(REVISIONS, json=illumina_revision("s3"), headers=headers(token))
    assert result.status_code == 201, result.text
    metadata = dict(METADATA, storage_uri=ILMN_S3, run_type="illumina")
    body = dict(external_run(), external_object_id=ILMN_BLOOM_RUN, metadata=metadata)
    bloom_owner["euid"] = ILMN_BLOOM_RUN
    bloom_owner["properties"].update(storage_uri=ILMN_S3, run_type="illumina")
    assert api.post(EXTERNALS, json=body, headers=headers(token)).status_code == 403
    bloom_owner["subtype"] = "ilmn"
    created = api.post(EXTERNALS, json=body, headers=headers(token))
    assert created.status_code == 200, created.text
    relation = link(result.json(), created.json())
    relation["metadata"]["storage_uri"] = ILMN_S3
    assert api.post(RELATIONS, json=relation, headers=headers(token)).status_code == 403
    relation["metadata"] = dict(metadata, storage_uri=ILMN_S3 + "nested/run/")
    assert api.post(RELATIONS, json=relation, headers=headers(token)).status_code == 403
    relation["metadata"] = metadata
    attached = api.post(RELATIONS, json=relation, headers=headers(token))
    assert attached.status_code == 200, attached.text
    assert attached.json()["external_object_id"] == ILMN_BLOOM_RUN


def test_only_transferred_prefix_links_to_its_typed_bloom_run(
    api, credentials, backend, bloom_owner
):
    token = credentials["owy"]
    local = register(api, token, "local")
    transferred = register(api, token, "s3")
    created = api.post(EXTERNALS, json=external_run(), headers=headers(token))
    assert created.status_code == 200, created.text
    external = created.json()
    assert external["external_object_id"] == BLOOM_RUN
    relation = link(transferred, external)
    unknown = {**METADATA, "dataset_revision": "not-registered"}
    for wrong, status in (
        (link(local, external), 404),
        ({**relation, "relation_type": "linked"}, 403),
        ({**relation, "target_type": "artifact_set"}, 403),
        ({**relation, "metadata": unknown}, 404),
    ):
        result = api.post(RELATIONS, json=wrong, headers=headers(token))
        assert result.status_code == status, result.text
    assert not backend.instances.get(EXTERNAL_OBJECT_RELATION_TEMPLATE)
    attached = api.post(RELATIONS, json=relation, headers=headers(token))
    assert attached.status_code == 200, attached.text
    assert attached.json()["target_euid"] == transferred["prefix_euid"]
    assert attached.json()["external_object_id"] == BLOOM_RUN
    (assertion,) = backend.native_assertions.values()
    assert assertion.target.target_service_id == "bloom"
    assert assertion.target.target_tenant_id == UUID(BLOOM_TENANT)
    assert assertion.target.target_object_euid == BLOOM_RUN


@pytest.mark.parametrize(
    "change",
    [
        {"external_system": "ursa"},
        {"external_object_type": "sequencer"},
        {"reference_target": None},
        {"reference_target": {**external_run()["reference_target"], "target_tenant_id": OTHER}},
        {"metadata": {**METADATA, "storage_uri": LOCAL}},
    ],
)
def test_producer_cannot_register_other_native_targets(
    api, credentials, backend, bloom_owner, change
):
    register(api, credentials["owy"], "s3")
    denied = api.post(EXTERNALS, json=external_run() | change, headers=headers(credentials["owy"]))
    assert denied.status_code == 403, denied.text
    assert not backend.instances.get(EXTERNAL_OBJECT_TEMPLATE)


def test_bloom_claim_needs_an_issued_transfer_and_matching_observation(
    api, credentials, backend, bloom_owner
):
    token = credentials["owy"]
    missing = api.post(EXTERNALS, json=external_run(), headers=headers(token))
    assert missing.status_code == 404, missing.text
    register(api, token, "s3")
    bloom_owner["properties"]["run_name"] = "another-run"
    denied = api.post(EXTERNALS, json=external_run(), headers=headers(token))
    assert denied.status_code == 403, denied.text
    assert not backend.instances.get(EXTERNAL_OBJECT_TEMPLATE)
