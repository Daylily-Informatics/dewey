"""Dewey external-reference assertions from persisted local lineage."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from typing import Any
from uuid import UUID

from daylily_tapdb import generic_instance, generic_instance_lineage
from daylily_tapdb.external_references import (
    ExternalIdentifierTarget,
    ExternalLinkSpec,
    ExternalLinkWrite,
    ExternalReferenceService,
    TapDBObjectTarget,
)
from sqlalchemy import tuple_

ASSERTION_AUTHORITY = "dewey.external_object_relation"
EXPLICIT_TARGET_TYPES = {
    ("kahlo", "seqnas_annotation"): {
        "kind": "opaque",
        "namespace": "kahlo",
        "identifier_kind": "seqnas_annotation",
        "scope": "public_global",
    },
    ("labcore", "sequencing_run"): {
        "kind": "opaque",
        "namespace": "labcore",
        "identifier_kind": "sequencing_run",
        "scope": "public_global",
    },
    ("atlas", "patient"): {"kind": "tapdb_object"},
    ("bloom", "sequencer"): {"kind": "tapdb_object"},
    ("bloom", "sequencing_run"): {"kind": "tapdb_object"},
    ("bloom", "seq_data_xfer"): {"kind": "tapdb_object"},
    **{
        ("bloom", kind): {"kind": "tapdb_object"}
        for kind in (
            "specimen",
            "sample",
            "library",
            "sequencing_pool",
            "reagent",
            "tube",
            "well",
            "plate",
            "rack_slot",
            "rack",
            "flowcell",
            "workset",
            "qc_result",
            "lab_action_receipt",
        )
    },
    ("ursa", "analysis"): {"kind": "tapdb_object"},
    ("ursa", "analysis_job"): {"kind": "tapdb_object"},
    ("ursa", "analysis_execution"): {"kind": "tapdb_object"},
    ("ursa", "analysis_unit"): {"kind": "tapdb_object"},
    ("ursa", "compute_cluster"): {"kind": "tapdb_object"},
    ("dyec", "dayoa_analysis_directory"): {"kind": "non_federated"},
    ("ursa", "run_directory_analysis_trigger"): {"kind": "non_federated"},
    ("pubmed", "pmid"): {
        "kind": "opaque",
        "namespace": "pmid",
        "identifier_kind": "article",
        "scope": "public_global",
    },
    ("pubmedcentral", "pmcid"): {
        "kind": "opaque",
        "namespace": "pmcid",
        "identifier_kind": "article",
        "scope": "public_global",
    },
    ("doi", "doi"): {
        "kind": "opaque",
        "namespace": "doi",
        "identifier_kind": "article",
        "scope": "public_global",
    },
}

# Exact owner templates for the business kinds that Dewey can create from a
# native peer object receipt. A DAG record_type of "instance" is only the
# persistence class; it does not establish one of these domain kinds.
OWNER_KIND_COORDINATES = {
    ("atlas", "patient"): frozenset({("subjects", "subject-ref", "generic", "1.0")}),
    ("bloom", "sequencer"): frozenset(
        ("equipment", "sequencer", subtype, "2.1") for subtype in ("ilmn", "ont", "ultima")
    ),
    ("bloom", "sequencing_run"): frozenset(
        ("data", "sequencing-run", subtype, "2.1") for subtype in ("ilmn", "ont", "ultima")
    ),
    ("bloom", "seq_data_xfer"): frozenset({("data", "seq-data-xfer", "owy", "1.0")}),
    ("bloom", "specimen"): frozenset(
        {
            *(
                ("material", "specimen", subtype, "2.1")
                for subtype in ("blood", "saliva", "buccal")
            ),
            ("material", "sample", "gdna", "2.1"),
        }
    ),
    ("bloom", "sample"): frozenset({("material", "sample", "gdna", "2.1")}),
    ("bloom", "library"): frozenset(
        ("material", "library", subtype, "2.1") for subtype in ("ilmn", "ont")
    ),
    ("bloom", "sequencing_pool"): frozenset(
        ("material", "pool", subtype, "2.1") for subtype in ("ilmn-library", "ont-library")
    ),
    ("bloom", "reagent"): frozenset(
        ("material", "reagent", subtype, "2.1") for subtype in ("ilmn-dual-index", "ont-barcode")
    ),
    ("bloom", "tube"): frozenset(
        ("container", "tube", subtype, "2.1")
        for subtype in ("generic", "mawi-isd-t-250-iswab-dna-collection-tube-buccal")
    ),
    ("bloom", "well"): frozenset({("container", "well", "fixed-plate-well", "2.1")}),
    ("bloom", "plate"): frozenset({("container", "plate", "fixed-plate-96", "2.1")}),
    ("bloom", "rack_slot"): frozenset(
        ("container", "rack-slot", subtype, "2.1")
        for subtype in ("single-occupant-rack-slot", "multiple-occupant-rack-slot")
    ),
    ("bloom", "rack"): frozenset(
        ("container", "rack", subtype, "2.1") for subtype in ("assigned-rack-96", "unassigned-rack")
    ),
    ("bloom", "flowcell"): frozenset(
        ("container", "flowcell", subtype, "2.1") for subtype in ("ilmn", "ont", "ultima")
    ),
    ("bloom", "workset"): frozenset(
        ("subject", "workset", subtype, "2.1")
        for subtype in ("accession", "extraction", "library-preparation", "sequencing")
    ),
    ("bloom", "qc_result"): frozenset(
        ("data", "qc", subtype, "2.1") for subtype in ("dna-quantification", "library-qc")
    ),
    ("bloom", "lab_action_receipt"): frozenset({("data", "operation", "lab-action", "2.1")}),
    ("ursa", "analysis"): frozenset(
        {
            ("analysis", "run-linked", "generic", "1.0"),
            ("analysis", "run", "generic", "1.0"),
        }
    ),
    ("ursa", "analysis_job"): frozenset({("analysis", "submission-request", "generic", "1.0")}),
    ("ursa", "analysis_execution"): frozenset({("analysis", "execution", "generic", "2.0")}),
    ("ursa", "analysis_unit"): frozenset({("analysis", "unit", "generic", "1.0")}),
    ("ursa", "compute_cluster"): frozenset({("compute", "cluster", "generic", "1.0")}),
}


class DeweyExternalReferenceError(ValueError):
    """The persisted Dewey relationship cannot establish a native assertion."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise DeweyExternalReferenceError(message)


def owner_business_kind(
    service_id: str, owner: dict[str, Any], *, expected_kind: str | None = None
) -> str:
    """Classify only reviewed owner-issued native template coordinates."""
    coordinates = tuple(owner.get(field) for field in ("category", "type", "subtype", "version"))
    _require(
        all(isinstance(value, str) and value for value in coordinates),
        f"Native {service_id} owner template coordinates are missing or invalid",
    )
    if expected_kind is not None:
        _require(
            coordinates in OWNER_KIND_COORDINATES.get((service_id, expected_kind), frozenset()),
            f"Native {service_id} owner template does not support declared kind {expected_kind}",
        )
        return expected_kind
    matches = [
        kind
        for (service, kind), allowed in OWNER_KIND_COORDINATES.items()
        if service == service_id and coordinates in allowed
    ]
    _require(
        len(matches) == 1,
        f"Native {service_id} template {coordinates} requires an explicit supported business kind",
    )
    return matches[0]


def _coordinates(instance) -> tuple[str, str, str, str]:
    return (instance.category, instance.type, instance.subtype, instance.version)


def _payload(instance) -> dict[str, Any]:
    payload = instance.json_addl
    _require(isinstance(payload, dict), "Dewey external object metadata must be an object")
    return payload


@dataclass(frozen=True)
class NonFederatedTarget:
    """An explicitly local DGX external identity with no canonical remote EUID."""

    system: str
    object_type: str
    value: str


@dataclass(frozen=True)
class NonFederatedOutcome:
    status: str = "non_federated"
    reference: None = None
    lineage: None = None


def owner_version(declarations: dict[str, str], euid: str) -> str:
    """A wire identity must name its owning codec, even for historical identifiers."""
    if not isinstance(declarations, dict) or not isinstance(declarations.get(euid), str):
        raise DeweyExternalReferenceError("Missing owner EUID specification for linked object")
    return declarations[euid]


def owner_tenant(declarations: dict[str, str | None], euid: str) -> UUID | None:
    """Omission is an error. Only the owner may declare a target global."""
    if not isinstance(declarations, dict) or euid not in declarations:
        raise DeweyExternalReferenceError("Missing owner tenant for linked object")
    raw = declarations[euid]
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            tenant = UUID(raw)
        except ValueError as exc:
            raise DeweyExternalReferenceError("Invalid owner tenant for linked object") from exc
        if tenant.int and str(tenant) == raw:
            return tenant
    raise DeweyExternalReferenceError("Invalid owner tenant for linked object")


def build_external_target(payload: dict[str, Any]):
    """Use an explicit semantic type, never the apparent shape of an identifier."""
    system, kind, value = (
        payload.get("external_system"),
        payload.get("external_object_type"),
        payload.get("external_object_id"),
    )
    _require(
        all(isinstance(item, str) and item for item in (system, kind, value)),
        "External system, object type and exact identifier are required",
    )
    descriptor = payload.get("reference_target")
    binding = EXPLICIT_TARGET_TYPES.get((system, kind))
    if binding is not None:
        if descriptor is not None:
            _require(
                isinstance(descriptor, dict)
                and all(descriptor.get(key) == item for key, item in binding.items()),
                "reference_target contradicts the declared external object type",
            )
        else:
            descriptor = binding
    else:
        _require(
            descriptor is not None,
            "Unknown external object type requires an explicit reference_target",
        )
    _require(isinstance(descriptor, dict), "reference_target must be an object")
    if descriptor.get("kind") == "non_federated":
        _require(set(descriptor) == {"kind"}, "Unexpected non-federated descriptor fields")
        return NonFederatedTarget(system, kind, value)
    if descriptor.get("kind") == "tapdb_object":
        _require(
            set(descriptor) <= {"kind", "target_tenant_id", "target_euid_spec_version"},
            "Unexpected TapDB target descriptor fields",
        )
        version = descriptor.get("target_euid_spec_version")
        _require(
            isinstance(version, str) and bool(version),
            "TapDB reference requires target_euid_spec_version",
        )
        tenant = descriptor.get("target_tenant_id")
        _require(tenant is None or isinstance(tenant, str), "Target tenant must be a UUID string")
        return TapDBObjectTarget(
            target_service_id=system,
            target_object_euid=value,
            target_euid_spec_version=version,
            target_tenant_id=UUID(tenant) if tenant is not None else None,
            target_object_kind=kind,
        )
    _require(descriptor.get("kind") == "opaque", "Unknown external reference target kind")
    _require(
        set(descriptor) <= {"kind", "namespace", "identifier_kind", "scope", "tenant_id"},
        "Unexpected opaque target descriptor fields",
    )
    tenant = descriptor.get("tenant_id")
    _require(tenant is None or isinstance(tenant, str), "Identifier tenant must be a UUID string")
    return ExternalIdentifierTarget(
        namespace=descriptor.get("namespace"),
        kind=descriptor.get("identifier_kind"),
        value=value,
        scope=descriptor.get("scope"),
        tenant_id=UUID(tenant) if tenant is not None else None,
    )


@dataclass(frozen=True)
class RelationEndpoints:
    source: generic_instance
    external_object: generic_instance
    source_lineage: generic_instance_lineage
    external_lineage: generic_instance_lineage


def resolve_relation_endpoints(session, relation) -> RelationEndpoints:
    """Resolve exact active endpoints from their two authoritative local lineages."""
    return resolve_relation_endpoints_many(session, [relation])[relation.uid]


def resolve_relation_endpoints_many(session, relations) -> dict[Any, RelationEndpoints]:
    """Batch authoritative endpoints; apply the same strict checks to every relation."""
    if not relations:
        return {}
    grouped = {relation.uid: {} for relation in relations}
    rows = (
        session.query(generic_instance_lineage)
        .filter(
            generic_instance_lineage.child_instance_uid.in_(list(grouped)),
            generic_instance_lineage.relationship_type.in_(
                ["has_external_relation", "is_external_relation_for"]
            ),
            generic_instance_lineage.is_deleted.is_(False),
        )
        .all()
    )
    parent_uids = {lineage.parent_instance_uid for lineage in rows}
    parents = (
        {
            node.uid: node
            for node in session.query(generic_instance)
            .filter(generic_instance.uid.in_(parent_uids))
            .all()
        }
        if parent_uids
        else {}
    )
    for lineage in rows:
        grouped[lineage.child_instance_uid].setdefault(lineage.relationship_type, []).append(
            lineage
        )
    return {
        relation.uid: _validated_relation_endpoints(relation, grouped[relation.uid], parents)
        for relation in relations
    }


def _validated_relation_endpoints(relation, grouped, parents) -> RelationEndpoints:
    _require(
        _coordinates(relation) == ("integration", "external_object_relation", "generic", "1.0"),
        "Expected a Dewey external-object relation",
    )
    _require(
        relation.uid is not None and not relation.is_deleted,
        "External relation must be persisted and active",
    )
    _require(relation.issuer_app_code == "dewey", "Dewey must own the external relation")
    endpoints = []
    for relationship in ("has_external_relation", "is_external_relation_for"):
        rows = grouped.get(relationship, [])
        _require(len(rows) == 1, f"Expected exactly one active {relationship} lineage")
        lineage = rows[0]
        _require(
            lineage.domain_code == relation.domain_code
            and lineage.issuer_app_code == relation.issuer_app_code
            and lineage.tenant_id == relation.tenant_id,
            "Dewey relation lineage scope mismatch",
        )
        node = parents.get(lineage.parent_instance_uid)
        _require(
            node is not None and not node.is_deleted, "Relation endpoint is not visible and active"
        )
        _require(
            node.domain_code == relation.domain_code
            and node.issuer_app_code == relation.issuer_app_code
            and node.tenant_id == relation.tenant_id,
            "Dewey relation endpoint scope mismatch",
        )
        endpoints.append((node, lineage))
    (source, source_lineage), (external, external_lineage) = endpoints
    _require(
        _coordinates(source)
        in {
            ("data", "artifact", "generic", "1.0"),
            ("data", "artifact_set", "generic", "1.0"),
        },
        "External relation source must be a Dewey artifact or artifact set",
    )
    _require(
        _coordinates(external) == ("integration", "external_object", "generic", "1.0"),
        "External relation endpoint must be a Dewey external object",
    )
    return RelationEndpoints(source, external, source_lineage, external_lineage)


def lock_external_relation_source(session, source):
    """Serialize Dewey relation lookup/creation before the native XRF source lock."""
    locked = (
        session.query(generic_instance)
        .filter_by(uid=source.uid, is_deleted=False)
        .with_for_update()
        .one_or_none()
    )
    _require(locked is not None and locked.euid == source.euid, "Relation source is not visible")
    return locked


def build_external_link_spec(relation, endpoints: RelationEndpoints) -> ExternalLinkSpec | None:
    """Use stable persisted assertion evidence so an attach replay is immutable."""
    target = build_external_target(_payload(endpoints.external_object))
    if isinstance(target, NonFederatedTarget):
        return None
    asserted_at = relation.created_dt
    _require(
        isinstance(asserted_at, datetime)
        and asserted_at.tzinfo is not None
        and asserted_at.utcoffset() is not None,
        "External relation requires its persisted timezone-aware creation timestamp",
    )
    evidence = {
        "contract": "dewey.external_object_relation/v1",
        "relation_uid": relation.uid,
        "source_lineage_uid": endpoints.source_lineage.uid,
        "external_lineage_uid": endpoints.external_lineage.uid,
    }
    _require(
        all(
            isinstance(evidence[key], int) and evidence[key] > 0
            for key in ("relation_uid", "source_lineage_uid", "external_lineage_uid")
        ),
        "External assertion requires persisted relation and lineage UIDs",
    )
    return ExternalLinkSpec(
        target=target,
        relationship_type=_payload(relation).get("relation_type"),
        assertion_authority=ASSERTION_AUTHORITY,
        asserted_at=asserted_at,
        assertion_provenance=json.dumps(evidence, sort_keys=True, separators=(",", ":")),
    )


def attach_observed_reference(session, source, spec):
    """Observe an exact native edge before attach acquires and checks its locks."""
    source_revision = source.record_revision
    edge = (
        session.query(generic_instance_lineage)
        .join(generic_instance, generic_instance.uid == generic_instance_lineage.child_instance_uid)
        .filter(
            generic_instance_lineage.parent_instance_uid == source.uid,
            generic_instance_lineage.relationship_type == spec.relationship_type,
            generic_instance.identity_key == spec.target.identity_key,
            generic_instance.category == "reference",
        )
        .one_or_none()
    )
    return ExternalReferenceService(session).attach(
        source,
        spec,
        expected_source_revision=source_revision,
        expected_lineage_revision=None if edge is None else edge.record_revision,
    )


def attach_external_relation(session, relation):
    """Attach native XRF lineage without committing or changing historical DGX rows."""
    endpoints = resolve_relation_endpoints(session, relation)
    spec = build_external_link_spec(relation, endpoints)
    if spec is None:
        return NonFederatedOutcome()
    return attach_observed_reference(session, endpoints.source, spec)


def analysis_result_owner_spec(
    *,
    source,
    owner_system: str,
    owner_object_type: str,
    owner_object_euid: str,
    owner_euid_spec_version: str,
    owner_tenant_id: UUID | None,
    relationship_type: str,
    assertion_provenance: str,
):
    """Build the exact native assertion from its persisted source."""
    asserted_at = source.created_dt
    _require(
        isinstance(asserted_at, datetime)
        and asserted_at.tzinfo is not None
        and asserted_at.utcoffset() is not None,
        "Analysis-result owner assertion requires a timezone-aware source creation time",
    )
    return ExternalLinkSpec(
        target=TapDBObjectTarget(
            target_service_id=owner_system,
            target_object_euid=owner_object_euid,
            target_euid_spec_version=owner_euid_spec_version,
            target_tenant_id=owner_tenant_id,
            target_object_kind=owner_object_type,
        ),
        relationship_type=relationship_type,
        assertion_authority="dewey.analysis_results.register",
        asserted_at=asserted_at,
        assertion_provenance=assertion_provenance,
    )


def attach_analysis_result_owner_references(session, assertions):
    """Observe source and edge revisions together, then let TapDB own each typed attachment."""
    if not assertions:
        return
    lineage = generic_instance_lineage
    requested = {
        (source.uid, spec.relationship_type, spec.target.identity_key)
        for source, spec in assertions
    }
    observations = {}
    for batch in batched(requested, 500):
        existing = (
            session.query(lineage, generic_instance.identity_key)
            .select_from(lineage)
            .join(generic_instance, generic_instance.uid == lineage.child_instance_uid)
            .filter(
                generic_instance.category == "reference",
                tuple_(
                    lineage.parent_instance_uid,
                    lineage.relationship_type,
                    generic_instance.identity_key,
                ).in_(batch),
            )
        )
        for edge, target_key in existing:
            key = (edge.parent_instance_uid, edge.relationship_type, target_key)
            _require(key not in observations, "Ambiguous native analysis-result lineage history")
            observations[key] = edge
    writes = []
    for source, spec in assertions:
        observed = observations.get((source.uid, spec.relationship_type, spec.target.identity_key))
        writes.append(
            ExternalLinkWrite(
                source,
                spec,
                expected_source_revision=source.record_revision,
                expected_lineage_revision=observed.record_revision
                if observed is not None
                else None,
            )
        )
    ExternalReferenceService(session).attach_many(writes)
