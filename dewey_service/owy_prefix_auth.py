"""Dedicated instrument revision producers and readers. Never general API credentials."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import PurePosixPath
from uuid import UUID

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, model_validator

from dewey_service.registry_access import Principal, current_principal

TOKEN_PREFIX = "dewey_owy_"
POST_PATHS = frozenset(
    {
        "/api/v1/prefix-revisions",
        "/api/v1/external-objects",
        "/api/v1/external-object-relations",
    }
)


@dataclass(frozen=True)
class _Instrument:
    instrument_id: str
    platform: str
    run_type: str
    bloom_subtype: str
    provenance_platform: str
    member_pattern: re.Pattern[str]
    group_name: str


# Select from the operator's S3 grant, never from the caller's manifest.
_NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
_DEMUX_MARKER = "__owy_revision_"
_FASTQ = _NAME + r"\.fastq\.gz"
_NAS = PurePosixPath("/mnt/seqdata")
_INSTRUMENTS = {
    item.instrument_id: item
    for item in (
        _Instrument(
            "TESTING-ONT",
            "ONT",
            "ont",
            "ont",
            "ont",
            re.compile(f"fastq_pass/{_NAME}/{_FASTQ}"),
            "ONT",
        ),
        _Instrument(
            "TESTING-ILMN",
            "ILMN",
            "illumina",
            "ilmn",
            "ILMN",
            re.compile("Analysis/1/Data/BCLConvert/fastq/" + _FASTQ),
            "Illumina",
        ),
        _Instrument(
            "TESTING-ULTIMA",
            "ULTIMA",
            "ultima",
            "ultima",
            "ultima",
            re.compile(f"{_NAME}/{_FASTQ}"),
            "Ultima",
        ),
    )
}


class MemberGrant(BaseModel):
    """One configured transfer. Only this producer can exercise the grant."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    tenant_id: str
    s3_prefix: str
    prefix_euid: str
    revision_euid: str
    receipt_euid: str
    dataset_revision: str
    workset_euid: str
    groups: dict[str, list[str]]

    @model_validator(mode="after")
    def validate_members(self):
        for field in (
            self.prefix_euid,
            self.receipt_euid,
            self.revision_euid,
            self.dataset_revision,
            self.workset_euid,
        ):
            if not _exact(field) or not re.fullmatch(r"[a-zA-Z0-9_-]+", field):
                raise ValueError("Select explicit transfer and workset identities")
        return self

    def authorize_members(self, instrument: _Instrument):
        paths = set()
        for label, keys in self.groups.items():
            if not re.fullmatch(_NAME, label) or not keys:
                raise ValueError("Supply exact, nonempty member groups")
            for key in keys:
                if key in paths or not instrument.member_pattern.fullmatch(key):
                    raise ValueError("Grant only distinct, declared files for this instrument")
                paths.add(key)
        if not paths:
            raise ValueError("A handoff requires declared member files")


@dataclass(frozen=True)
class _OrdinaryInstrument:
    instrument_id: str
    platform: str
    run_type: str
    bloom_subtype: str


@dataclass(frozen=True)
class Scope:
    service: str
    subject: str
    tenant_id: str
    bloom_tenant_id: str
    namespace: str | None
    producer_subject: str
    host: str | None
    root: str | None
    s3_prefix: str
    instrument: _Instrument | _OrdinaryInstrument
    run_name: str | None
    handoff: MemberGrant | None = None


def _exact(value):
    return isinstance(value, str) and value.strip() == value and value.isprintable() and bool(value)


def _tenant(value):
    if not _exact(value) or not UUID(value).int or str(UUID(value)) != value:
        raise ValueError("Expected an exact nonzero owner tenant UUID")
    return value


def _ordinary_producer(settings, grant):
    required = {
        "subject",
        "tenant_id",
        "bloom_tenant_id",
        "namespace",
        "s3_prefix",
        "platform",
        "instrument_id",
        "scope",
    }
    if set(grant) != required or not all(_exact(grant[k]) for k in required - {"namespace"}):
        raise ValueError("An ordinary grant requires an explicit instrument, platform and scope")
    tenant = _tenant(grant["tenant_id"])
    if _tenant(grant["bloom_tenant_id"]) != tenant:
        raise ValueError("Dewey and Bloom must use the same approved instrument tenant")
    platform, instrument = grant["platform"], grant["instrument_id"]
    platforms = {
        "ILMN": ("illumina", "ilmn"),
        "ONT": ("ont", "ont"),
        "ULTIMA": ("ultima", "ultima"),
    }
    prefix = grant["s3_prefix"]
    match = re.fullmatch(
        rf"s3://[a-z0-9][a-z0-9.-]*/basecalls/({_NAME})/({_NAME})/({_NAME})/", prefix
    )
    if (
        not match
        or match[1].casefold() == "testing"
        or match[3] != instrument
        or instrument.upper().startswith("TESTING-")
        or platform not in platforms
    ):
        raise ValueError("Use one ordinary lab, site and instrument S3 prefix")
    namespace = grant["namespace"]
    host, root = None, None
    if namespace is not None:
        if not _exact(namespace):
            raise ValueError("Select a local source namespace or explicit S3-only scope")
        source = settings.local_storage_namespaces.get(namespace)
        if (
            not source
            or set(source) != {"host", "root", "producer_subjects"}
            or source["producer_subjects"] != [grant["subject"]]
            or not _exact(source["host"])
            or not _exact(source["root"])
        ):
            raise ValueError(
                "The authorized OWY namespace must name its sole producer, host and root"
            )
        host, root = source["host"], source["root"]
        path = PurePosixPath(root)
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host)
            or path.anchor != "/"
            or str(path) != root
            or ".." in path.parts
            or root in {"/", "/mnt", "/mnt/seqdata"}
            or (
                settings.owy_replay_directory
                and path.is_relative_to(_NAS / settings.owy_replay_directory)
            )
            or any(part.upper().startswith("TESTING-") for part in path.parts)
        ):
            raise ValueError("Select the exact ordinary source directory on the approved host")
    return Scope(
        service="owy",
        subject=grant["subject"],
        producer_subject=grant["subject"],
        tenant_id=tenant,
        bloom_tenant_id=tenant,
        namespace=namespace,
        host=host,
        root=root,
        s3_prefix=prefix,
        run_name=None,
        instrument=_OrdinaryInstrument(instrument, platform, *platforms[platform]),
    )


def _producer(settings, grant):
    if grant.get("scope") == "ordinary":
        return _ordinary_producer(settings, grant)
    required = {"subject", "tenant_id", "bloom_tenant_id", "namespace", "s3_prefix"}
    if set(grant) != required or not all(map(_exact, grant.values())):
        raise ValueError("Declare the exact OWY subject, tenants, namespace and S3 prefix")
    source = settings.local_storage_namespaces.get(grant["namespace"])
    if (
        not source
        or set(source) != {"host", "root", "producer_subjects"}
        or source["producer_subjects"] != [grant["subject"]]
        or not _exact(source["host"])
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", source["host"])
        or not _exact(source["root"])
    ):
        raise ValueError("OWY registration requires one dedicated producer on its named host")
    root = PurePosixPath(source["root"])
    on_nas = root.is_relative_to(_NAS)
    if (
        not root.is_absolute()
        or root.anchor != "/"
        or str(root) != source["root"]
        or ".." in root.parts
        or _NAS.is_relative_to(root)
    ):
        raise ValueError("Select an isolated OWY testing root on its authorized host")
    prefix = grant["s3_prefix"]
    match = re.fullmatch(
        r"s3://[a-z0-9][a-z0-9.-]*/basecalls/testing/[A-Za-z0-9_.-]+/"
        r"(?P<instrument>[^/]+)/(?P<suffix>(?:[A-Za-z0-9_.-]+/)*)",
        prefix,
    )
    if (
        not match
        or match["instrument"] not in _INSTRUMENTS
        or {".", ".."}.intersection(prefix.split("/"))
    ):
        raise ValueError("OWY requires an explicit testing instrument S3 prefix")
    instrument = _INSTRUMENTS[match["instrument"]]
    run_name = None
    # A standalone ONT instrument grant is prefix-only and cannot enroll members.
    if on_nas or instrument.instrument_id != "TESTING-ONT" or match["suffix"]:
        run = re.fullmatch(r"[0-9]{4}/([A-Za-z0-9_.-]+)/", match["suffix"])
        if not run or root.name != instrument.instrument_id:
            raise ValueError("Use the selected testing instrument root and a year/run S3 prefix")
        run_name = run[1]
        if instrument.instrument_id == "TESTING-ULTIMA" and not re.fullmatch(
            r"[0-9]+-[0-9]{8}_[0-9]{4}", run_name
        ):
            raise ValueError("Ultima requires the registered numeric run, date and time")
        if on_nas:
            # The namespace selects one exercise. The run grant fixes its platform and instrument.
            exercise = root.parent.parent.name
            directory = settings.owy_replay_directory
            platform_root = _NAS / directory / instrument.run_type
            if (
                not re.fullmatch(_NAME, directory)
                or source["host"] != settings.owy_replay_host
                or not re.fullmatch(_NAME, exercise)
                or root != platform_root / exercise / "source" / instrument.instrument_id
            ):
                raise ValueError("Select the isolated exercise source for this testing instrument")
            date = (
                run_name.partition("-")[2]
                if instrument.platform == "ULTIMA"
                else run_name.removeprefix("LRSET-")
            )
            if not re.match(match["suffix"][:4] + r"[0-9]{4}", date):
                raise ValueError("The testing grant year must match the registered run date")
    return Scope(
        service="owy",
        subject=grant["subject"],
        tenant_id=_tenant(grant["tenant_id"]),
        bloom_tenant_id=_tenant(grant["bloom_tenant_id"]),
        namespace=grant["namespace"],
        producer_subject=grant["subject"],
        host=source["host"],
        root=source["root"],
        s3_prefix=prefix,
        instrument=instrument,
        run_name=run_name,
    )


def validate_settings(settings) -> dict[str, Scope]:
    """Resolve each reader through its exact producer and reject credential reuse."""
    if any(
        token.strip().startswith(TOKEN_PREFIX)
        for token in [settings.api_bearer_token, *settings.api_bearer_tokens.split(",")]
    ):
        raise ValueError("OWY tokens must stay outside general bearer credentials")
    scopes: dict[str, Scope] = {}
    subjects = {item.get("subject") for item in settings.registry_service_principals.values()}
    producer_keys: dict[str, str] = {}

    def add(key, scope):
        if (
            not re.fullmatch(r"[0-9a-f]{64}", key)
            or key in scopes
            or key in settings.registry_service_principals
            or not _exact(scope.subject)
            or scope.subject in subjects
        ):
            raise ValueError("OWY requires distinct dedicated fingerprints and subjects")
        scopes[key] = scope
        subjects.add(scope.subject)

    for key, grant in settings.owy_prefix_producers.items():
        producer = _producer(settings, grant)
        add(key, producer)
        producer_keys[producer.subject] = key
    prefixes = sorted(producer.s3_prefix for producer in scopes.values())
    if any(second.startswith(first) for first, second in zip(prefixes, prefixes[1:])):
        raise ValueError("OWY producer grants cannot overlap an instrument prefix")
    for key, grant in settings.owy_prefix_consumers.items():
        if set(grant) != {
            "service",
            "subject",
            "tenant_id",
            "producer_subject",
            "namespace",
        } or not all(_exact(v) for k, v in grant.items() if k != "namespace"):
            raise ValueError("Declare the exact OWY reader and its producer scope")
        producer = scopes.get(producer_keys.get(grant["producer_subject"]))
        if (
            grant["service"] not in {"bloom", "ursa"}
            or producer is None
            or grant["tenant_id"] != producer.tenant_id
            or grant["namespace"] != producer.namespace
        ):
            raise ValueError("OWY readers require the producer's tenant and namespace")
        add(key, replace(producer, subject=grant["subject"], service=grant["service"]))
    for subject, raw in settings.owy_member_handoffs.items():
        key = producer_keys.get(subject)
        producer = scopes.get(key)
        grant = MemberGrant.model_validate(raw)
        if (
            producer is None
            or producer.run_name is None
            or producer.tenant_id != grant.tenant_id
            or producer.bloom_tenant_id != grant.tenant_id
            or producer.s3_prefix != grant.s3_prefix
        ):
            raise ValueError("The handoff must use the selected producer, tenant and exact run")
        grant.authorize_members(producer.instrument)
        scopes[key] = replace(producer, handoff=grant)
    return scopes


def authenticate(request: Request, bearer: str) -> Principal:
    if not re.fullmatch(r"dewey_owy_[A-Za-z0-9_-]+", bearer) or request.headers.getlist(
        "authorization"
    ) != ["Bearer " + bearer]:
        raise HTTPException(401, "Invalid OWY credential")
    scope = validate_settings(request.app.state.settings).get(sha256(bearer.encode()).hexdigest())
    if scope is None:
        raise HTTPException(401, "Invalid OWY credential")
    if request.scope.get("query_string") or getattr(request.state, "public_recipient", False):
        raise HTTPException(403, "OWY requires the exact private operation")
    path = request.url.path
    service_ids = request.headers.getlist("X-DAYLILY-Service-ID")
    if scope.service == "owy":
        handoff = scope.handoff
        authorized_handoff = (
            handoff is not None
            and path == f"/api/v1/prefix-revisions/{handoff.revision_euid}/member-handoff"
        )
        allowed = (
            request.method == "POST"
            and (path in POST_PATHS or authorized_handoff)
            and service_ids in ([], ["offwithyou-seqnas-xfer"])
        )
    else:
        allowed = (
            request.method == "GET"
            and re.fullmatch(r"/api/v1/prefix-revisions/[A-Za-z0-9_-]+", path)
            and service_ids in ([], [scope.service])
        )
    if isinstance(scope.instrument, _OrdinaryInstrument):
        expected = "offwithyou-seqnas-xfer" if scope.service == "owy" else scope.service
        allowed = allowed and service_ids == [expected]
    if not allowed:
        raise HTTPException(403, "This credential cannot use that Dewey operation")
    return Principal(
        subject=scope.subject,
        roles=("READ_WRITE",) if scope.service == "owy" else ("READ_ONLY",),
        internal=True,
        service=True,
        tenant_ids=(scope.tenant_id,),
        registry_tenant=UUID(scope.tenant_id),
        owy_scope=scope,
    )


def active_scope() -> Scope | None:
    return getattr(current_principal(), "owy_scope", None)


def _within(uri, root):
    if not isinstance(uri, str) or not uri.startswith(root) or not uri.endswith("/"):
        return False
    parts = uri[len(root) : -1].split("/")
    return all(
        part not in ("", ".", "..") and re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in parts
    )


def _allowed_s3(scope, uri):
    if isinstance(scope.instrument, _OrdinaryInstrument):
        return bool(
            isinstance(uri, str)
            and re.fullmatch(re.escape(scope.s3_prefix) + r"[0-9]{4}/" + _NAME + "/", uri)
        )
    return uri == scope.s3_prefix or (scope.run_name is None and _within(uri, scope.s3_prefix))


def _physical_s3_uri(scope, uri, evidence):
    """Resolve only OWY's exact run directory or its digest-bound ILMN re-demux."""
    if not _allowed_s3(scope, uri):
        return None
    name = evidence.get("run_name")
    if not _exact(name):
        return None
    parent, _, directory = uri[:-1].rpartition("/")
    illumina = (
        isinstance(scope.instrument, _OrdinaryInstrument) and scope.instrument.platform == "ILMN"
    )
    if illumina and (not re.fullmatch(_NAME, name) or _DEMUX_MARKER in name):
        return None
    if directory == name:
        return uri
    revision = evidence.get("dataset_revision")
    if (
        illumina
        and _exact(revision)
        and re.fullmatch(r"[0-9a-f]{64}", revision)
        and directory == f"{name}{_DEMUX_MARKER}{revision}"
    ):
        return f"{parent}/{name}/"
    return None


def _same_physical_run(scope, observed, metadata):
    """Bloom and Dewey keep their first observation as later copies arrive."""
    if any(observed.get(key) != metadata[key] for key in ("run_name", "run_type")):
        return False
    original = _physical_s3_uri(scope, observed.get("storage_uri"), observed)
    return original is not None and original == _physical_s3_uri(
        scope, metadata["storage_uri"], metadata
    )


def _allowed_revision(scope, data):
    context = data.get("processing_context")
    manifest = data.get("manifest")
    if isinstance(scope.instrument, _OrdinaryInstrument):
        if (
            context != {"platform": scope.instrument.platform, "purpose": "sequencing_qc"}
            or not isinstance(manifest, dict)
            or manifest.get("source_system") != "offwithyou"
            or manifest.get("run_type") != scope.instrument.run_type
            or manifest.get("instrument_id") != scope.instrument.instrument_id
            or "data_use" in manifest
            or "result_input_eligible" in manifest
            or not _exact(manifest.get("dataset_revision"))
            or not _exact(manifest.get("run_name"))
            or not re.fullmatch(_NAME, manifest["run_name"])
        ):
            return False
        uri = data.get("storage_uri")
        if data.get("backend") == "s3":
            return (
                data.get("namespace") is None
                and manifest.get("destination_uri") == uri
                and _physical_s3_uri(scope, uri, manifest) is not None
            )
        return (
            data.get("backend") == "local"
            and scope.namespace is not None
            and data.get("namespace") == scope.namespace
            and uri == f"{scope.host}:{scope.root}/{manifest['run_name']}/"
            and "destination_uri" not in manifest
        )
    if not (
        isinstance(context, dict)
        and context.get("platform") == scope.instrument.platform
        and context.get("purpose") == "sequencing_qc"
        and context.get("data_use") == "testing"
        and context.get("result_input_eligible") is False
        and isinstance(manifest, dict)
        and manifest.get("source_system") == "offwithyou"
        and manifest.get("run_type") == scope.instrument.run_type
        and manifest.get("instrument_id") == scope.instrument.instrument_id
        and manifest.get("data_use") == "testing"
        and manifest.get("result_input_eligible") is False
        and _exact(manifest.get("dataset_revision"))
        and _exact(manifest.get("run_name"))
    ):
        return False
    uri = data.get("storage_uri")
    if not isinstance(uri, str) or uri.rstrip("/").rsplit("/", 1)[-1] != manifest["run_name"]:
        return False
    if data.get("backend") == "s3":
        return (
            data.get("namespace") is None
            and _allowed_s3(scope, uri)
            and manifest.get("destination_uri", uri) == uri
        )
    local_root = f"{scope.host}:{scope.root}/"
    return (
        data.get("backend") == "local"
        and data.get("namespace") == scope.namespace
        and (
            uri == f"{local_root}{scope.run_name}/"
            if scope.run_name is not None
            else _within(uri, local_root)
        )
        and "destination_uri" not in manifest
    )


def validate_registration(body):
    scope = active_scope()
    if scope is not None and (
        scope.service != "owy"
        or body.retention is not None
        or not _allowed_revision(scope, body.model_dump())
    ):
        raise HTTPException(403, "Outside the authorized OWY instrument scope")


def validate_revision(revision, prefix, receipt):
    scope = active_scope()
    if scope is None:
        return
    data = revision.json_addl
    registration = receipt.json_addl
    if (
        any(str(item.tenant_id) != scope.tenant_id for item in (revision, prefix, receipt))
        or data.get("producer_subject") != scope.producer_subject
        or registration.get("producer_subject") != scope.producer_subject
        or registration.get("registration_kind") != "prefix_revision"
        or prefix.json_addl.get("storage_kind") != "prefix"
        or prefix.json_addl.get("storage_uri") != data.get("storage_uri")
        or prefix.json_addl.get("namespace") != data.get("namespace")
        or not _allowed_revision(scope, data)
    ):
        raise HTTPException(404, "The prefix revision is unavailable")


def _check_metadata(scope, metadata):
    fields = {"source_system", "run_name", "run_type", "storage_uri", "dataset_revision"}
    if (
        scope.service != "owy"
        or set(metadata) != fields
        or not all(map(_exact, metadata.values()))
        or metadata["source_system"] != "offwithyou"
        or metadata["run_type"] != scope.instrument.run_type
        or _physical_s3_uri(scope, metadata["storage_uri"], metadata) is None
    ):
        raise HTTPException(403, "OWY requires its authorized transferred revision")


def _typed_target(scope, target):
    return (
        isinstance(target, dict)
        and set(target) == {"kind", "target_tenant_id", "target_euid_spec_version"}
        and target["kind"] == "tapdb_object"
        and target["target_tenant_id"] == scope.bloom_tenant_id
        and _exact(target["target_euid_spec_version"])
    )


def validate_external_request(body):
    scope = active_scope()
    if scope is None:
        return
    _check_metadata(scope, body.metadata)
    if (
        body.external_system != "bloom"
        or body.external_object_type != "sequencing_run"
        or not re.fullmatch(r"[A-Za-z0-9_-]+", body.external_object_id)
        or body.external_uri is not None
        or body.registration_owner is not None
        or not _typed_target(scope, body.reference_target)
    ):
        raise HTTPException(403, "OWY requires a typed Bloom sequencing run in its assigned tenant")


def validate_bloom_owner(body, owner):
    """The same physical run can have several revisions after its first observation."""
    scope = active_scope()
    if scope is None:
        return
    native = owner["source_payload"]
    evidence = native.get("properties")
    if (
        native.get("subtype") != scope.instrument.bloom_subtype
        or not isinstance(evidence, dict)
        or evidence.get("source_system") != "offwithyou-seqnas-xfer"
        or not _same_physical_run(scope, evidence, body.metadata)
    ):
        raise HTTPException(403, "The Bloom observation does not match the OWY run")


def validate_relation_request(body):
    scope = active_scope()
    if scope is None:
        return
    _check_metadata(scope, body.metadata)
    if (
        body.target_type != "artifact"
        or body.relation_type != "bloom_sequencing_run"
        or not _exact(body.target_euid)
        or not _exact(body.external_object_euid)
    ):
        raise HTTPException(403, "OWY can link only its registered prefix to its Bloom run")


def require_transferred_revision(service, session, metadata, *, target_euid=None):
    """Authorize inside the native write transaction, including idempotent replays."""
    from dewey_service.prefix_revisions import _project, revision_identity
    from dewey_service.tapdb_backend import ARTIFACT_TEMPLATE, PREFIX_REVISION_TEMPLATE

    scope = active_scope()
    if scope is None:
        return
    db = service.backend
    prefix = db.find_by_json_field(
        session, template_code=ARTIFACT_TEMPLATE, field="storage_uri", value=metadata["storage_uri"]
    )
    if (
        prefix is None
        or str(prefix.tenant_id) != scope.tenant_id
        or (target_euid is not None and prefix.euid != target_euid)
    ):
        raise HTTPException(404, "The transferred prefix is unavailable")
    revision = db.find_by_json_field(
        session,
        template_code=PREFIX_REVISION_TEMPLATE,
        field="revision_key",
        value=revision_identity(service, prefix, metadata["dataset_revision"]),
    )
    if revision is None:
        raise HTTPException(404, "The transferred revision is unavailable")
    selected = _project(service, session, revision)
    if (
        selected["backend"] != "s3"
        or selected["prefix_euid"] != prefix.euid
        or selected["storage_uri"] != metadata["storage_uri"]
        or any(
            selected["manifest"].get(field) != metadata[field]
            for field in ("dataset_revision", "source_system", "run_name", "run_type")
        )
    ):
        raise HTTPException(404, "The transferred revision is unavailable")


def require_bound_run(external, metadata):
    """A general or differently scoped reference cannot be linked with this token."""
    scope = active_scope()
    if scope is None:
        return
    if external is None:
        raise HTTPException(404, "The Bloom sequencing run is unavailable")
    data = external.json_addl
    observed = data.get("metadata")
    if (
        str(external.tenant_id) != scope.tenant_id
        or data.get("owy_producer_subject") != scope.subject
        or data.get("external_system") != "bloom"
        or data.get("external_object_type") != "sequencing_run"
        or not _typed_target(scope, data.get("reference_target"))
        or not isinstance(observed, dict)
        or not _same_physical_run(scope, observed, metadata)
    ):
        raise HTTPException(404, "The Bloom sequencing run is unavailable")
