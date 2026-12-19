"""Sequencer run and analysis-result registration workflows."""

from __future__ import annotations

import json
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from daylily_tapdb import generic_instance
from daylily_tapdb.euid import binding_spec_version

from dewey_service.analysis_snapshot import SCHEMA, bind_snapshot, registration_replay
from dewey_service.artifact_ui import resolve_artifact_type
from dewey_service.integrations.tapdb_external_references import (
    analysis_result_owner_spec,
    attach_analysis_result_owner_references,
    owner_tenant,
    owner_version,
)
from dewey_service.sequencer_run_contracts import (
    AnalysisResultArtifact,
    AnalysisResultsRegistrationRequest,
    FileEvidence,
    OutboxEventEnvelope,
    RegistrationReceipt,
    SequencerRunRegistrationRequest,
    canonical_sha256,
    deterministic_idempotency_key,
    parse_pipeline_order_tsv,
)
from dewey_service.services.base import DeweyConflictError, DeweyNotFoundError
from dewey_service.storage import StorageObject, storage_authorization_context
from dewey_service.tapdb_backend import (
    ARTIFACT_SET_TEMPLATE,
    ARTIFACT_TEMPLATE,
    OUTBOX_EVENT_TEMPLATE,
    REGISTRATION_RECEIPT_TEMPLATE,
    normalize_instance_payload,
    utc_now_iso,
)

RUN_REGISTRATION_EVENT_TYPE = "daylily.dewey.sequencer-run.registered.v1"
ANALYSIS_RESULTS_EVENT_TYPE = "daylily.dewey.analysis-results.registered.v1"
SEQUENCER_RUN_ARTIFACT_SET_TYPE = "sequencer_run"
ANALYSIS_RESULTS_ARTIFACT_SET_TYPE = "analysis_results"

SIMPLE_QC_COMMAND_BY_PLATFORM = {
    "ILMN": "illumina_run_qc",
    "ONT": "ont_run_qc",
    "ULTIMA": "ultima_run_qc",
    "HYBRID_ILMN_ONT": "illumina_run_qc",
}
CATALOG_COMMAND_IDS = {
    "illumina_run_qc",
    "ont_run_qc",
    "ultima_run_qc",
    "illumina_snv_alignstats_relatedness_vep_multiqc",
    "ultima_snv_alignstats_kitchensink",
    "ont_snv_alignstats_kitchensink",
    "hybrid_ilmn_ont_snv_kitchensink",
}
RAW_RUN_SUFFIXES = {
    ".bcl",
    ".cbcl",
    ".filter",
    ".locs",
    ".clocs",
    ".tif",
    ".tiff",
    ".jpg",
    ".jpeg",
    ".png",
    ".fast5",
    ".pod5",
    ".blow5",
}
PHI_EVENT_KEYS = {
    "patient",
    "patient_id",
    "patient_name",
    "name",
    "dob",
    "date_of_birth",
    "mrn",
    "email",
    "sample_name",
    "subject_name",
}


@dataclass(frozen=True)
class _NativeArtifactAssociation:
    path: str
    entity_type: str
    entity_euid: str
    relationship: str
    source: str
    owner_system: str


class SequencerRunRegistrationServiceMixin:
    @staticmethod
    def _exact_native_text(value: Any, field_name: str) -> str:
        if (
            not isinstance(value, str)
            or not value
            or value != value.strip()
            or any(ord(char) < 32 for char in value)
        ):
            raise ValueError(f"{field_name} must be explicit exact text")
        return value

    @classmethod
    def _native_artifact_associations(
        cls,
        request_body: AnalysisResultsRegistrationRequest,
    ) -> list[_NativeArtifactAssociation]:
        metadata = request_body.metadata
        contract_fields = {
            "artifact_lineage",
            "entity_owner_systems",
            "artifact_manifest_rows",
        }
        if not contract_fields.issubset(metadata):
            raise ValueError(
                "New analysis registrations require the complete native scoped manifest and owner contract"
            )
        if metadata.get("registration_contract") != "analysis_results.v1":
            raise ValueError("Native artifact metadata requires analysis_results.v1")
        rows = metadata.get("artifact_manifest_rows")
        edges = metadata.get("artifact_lineage")
        owners = metadata.get("entity_owner_systems")
        if not isinstance(rows, list) or not rows:
            raise ValueError("artifact_manifest_rows must be a nonempty list")
        if not isinstance(edges, list):
            raise ValueError("artifact_lineage must be a list")
        if not isinstance(owners, dict):
            raise ValueError("entity_owner_systems must be an object")

        rows_by_path: dict[str, dict[str, Any]] = {}
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("artifact_manifest_rows entries must be objects")
            path = cls._exact_native_text(row.get("relative_path"), "manifest relative_path")
            storage_kind = row.get("storage_kind", "object")
            if storage_kind not in {"object", "prefix"}:
                raise ValueError("manifest storage_kind must be object or prefix")
            member_path = path[:-1] if storage_kind == "prefix" and path.endswith("/") else path
            if (
                path.startswith("/")
                or "\\" in path
                or (storage_kind == "prefix" and not path.endswith("/"))
                or any(part in {"", ".", ".."} for part in member_path.split("/"))
            ):
                raise ValueError("manifest relative_path must be a safe exact member path")
            if path in rows_by_path:
                raise ValueError("artifact_manifest_rows paths must be unique")
            if not isinstance(row.get("importable"), bool):
                raise ValueError("manifest importable must be an explicit boolean")
            if row.get("size_bytes") is not None and (
                isinstance(row["size_bytes"], bool)
                or not isinstance(row["size_bytes"], int)
                or row["size_bytes"] < 0
            ):
                raise ValueError("manifest size_bytes must be an exact nonnegative integer")
            rows_by_path[path] = row

        artifacts_by_path: dict[str, AnalysisResultArtifact] = {}
        for artifact in request_body.artifacts:
            path = cls._exact_native_text(artifact.relative_path, "artifact relative_path")
            if path in artifacts_by_path:
                raise ValueError("request artifact paths must be unique")
            artifacts_by_path[path] = artifact
        importable_paths = {path for path, row in rows_by_path.items() if row["importable"] is True}
        if set(artifacts_by_path) != importable_paths:
            raise ValueError(
                "request artifacts must match all and only importable artifact_manifest_rows"
            )

        normalized_edges: list[_NativeArtifactAssociation] = []
        association_claims: dict[tuple[str, str, str], tuple[str, str, str]] = {}
        for edge in edges:
            if not isinstance(edge, dict) or set(edge) != {
                "path",
                "entity_type",
                "entity_euid",
                "relationship",
                "source",
            }:
                raise ValueError("artifact_lineage entries must use the exact native edge schema")
            path = cls._exact_native_text(edge.get("path"), "artifact lineage path")
            if path not in rows_by_path:
                raise ValueError("artifact lineage path is not declared in artifact_manifest_rows")
            entity_type = cls._exact_native_text(
                edge.get("entity_type"), "artifact lineage entity_type"
            )
            entity_euid = cls._exact_native_text(
                edge.get("entity_euid"), "artifact lineage entity_euid"
            )
            relationship = cls._exact_native_text(
                edge.get("relationship"), "artifact lineage relationship"
            )
            source = cls._exact_native_text(edge.get("source"), "artifact lineage source")
            owner_system = cls._exact_native_text(
                owners.get(entity_type), f"owner of {entity_type}"
            )
            target_key = (path, owner_system, entity_euid)
            claim = (entity_type, relationship, source)
            prior = association_claims.get(target_key)
            if prior is not None and prior != claim:
                raise ValueError("conflicting artifact lineage association assertions")
            association_claims[target_key] = claim
            association = _NativeArtifactAssociation(
                path=path,
                entity_type=entity_type,
                entity_euid=entity_euid,
                relationship=relationship,
                source=source,
                owner_system=owner_system,
            )
            if rows_by_path[path]["importable"] is True and association not in normalized_edges:
                normalized_edges.append(association)

        for path, artifact in artifacts_by_path.items():
            row = rows_by_path[path]
            if artifact.storage_kind != row.get("storage_kind", "object"):
                raise ValueError(
                    f"request artifact storage_kind disagrees with its manifest row: {path}"
                )
            artifact_payload = artifact.model_dump(mode="json")
            expected = {
                "logical_name": path,
                "artifact_role": row.get("artifact_role"),
                "relative_path": path,
                "storage_uri": row.get("result_s3_uri"),
                "required": True,
            }
            for key in ("sha256", "size_bytes", "version_id", "mime_type", "parser_hint"):
                expected[key] = row.get(key)
            if any(artifact_payload.get(key) != value for key, value in expected.items()):
                raise ValueError(
                    f"request artifact does not match its manifest row exactly: {path}"
                )
            expected_identifiers = []
            for edge in normalized_edges:
                if edge.path == path and edge.entity_type in {"sample", "library"}:
                    identifier = {f"{edge.entity_type}_euid": edge.entity_euid}
                    if identifier not in expected_identifiers:
                        expected_identifiers.append(identifier)
            actual_identifiers = [
                item.model_dump(mode="json", exclude_none=True)
                for item in artifact.sample_identifiers
            ]

            def canonical(value):
                return json.dumps(value, sort_keys=True, separators=(",", ":"))

            if sorted(actual_identifiers, key=canonical) != sorted(
                expected_identifiers, key=canonical
            ):
                raise ValueError(
                    f"request artifact biological identifiers disagree with lineage: {path}"
                )
        expected_run_identifiers = []
        for edge in normalized_edges:
            if edge.entity_type in {"sample", "library"}:
                identifier = {f"{edge.entity_type}_euid": edge.entity_euid}
                if identifier not in expected_run_identifiers:
                    expected_run_identifiers.append(identifier)
        actual_run_identifiers = [
            item.model_dump(mode="json", exclude_none=True)
            for item in request_body.sample_identifiers
        ]

        def canonical(value):
            return json.dumps(value, sort_keys=True, separators=(",", ":"))

        if sorted(actual_run_identifiers, key=canonical) != sorted(
            expected_run_identifiers, key=canonical
        ):
            raise ValueError(
                "request biological identifiers disagree with the declared plural lineage"
            )
        directory_paths = {
            "/".join(path.split("/")[:index])
            for path in importable_paths
            for index in range(1, len(path.split("/")))
        }
        file_paths = {
            path
            for path, artifact in artifacts_by_path.items()
            if artifact.storage_kind == "object"
        }
        if file_paths.intersection(directory_paths):
            raise ValueError("a declared file cannot also be an artifact hierarchy directory")
        return normalized_edges

    @staticmethod
    def _native_owner_assertion(
        *,
        artifact_instance,
        path: str,
        owner_system: str,
        entity_type: str,
        entity_euid: str,
        owner_bindings: dict[str, tuple[str, UUID | None]],
        relationship: str,
        source: str,
    ):
        provenance = json.dumps(
            {
                "contract": "analysis_results.v1",
                "path": path,
                "source": source,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        version, tenant = owner_bindings[entity_euid]
        return artifact_instance, analysis_result_owner_spec(
            source=artifact_instance,
            owner_system=owner_system,
            owner_object_type=entity_type,
            owner_object_euid=entity_euid,
            owner_euid_spec_version=version,
            owner_tenant_id=tenant,
            relationship_type=relationship,
            assertion_provenance=provenance,
        )

    @staticmethod
    def sequencer_run_idempotency_key(
        request_body: SequencerRunRegistrationRequest | dict[str, Any],
    ) -> str:
        return deterministic_idempotency_key("sequencer_run.register", request_body)

    @staticmethod
    def analysis_results_idempotency_key(
        request_body: AnalysisResultsRegistrationRequest | dict[str, Any],
    ) -> str:
        return deterministic_idempotency_key("analysis_results.register", request_body)

    @staticmethod
    def _parse_s3_uri_strict(uri: str, *, field_name: str) -> tuple[str, str, str]:
        parsed = urlparse(str(uri or "").strip())
        if parsed.scheme.lower() != "s3":
            raise ValueError(f"{field_name} must use s3://")
        bucket = str(parsed.netloc or "").strip()
        key = str(parsed.path or "").strip().lstrip("/")
        if not bucket or not key:
            raise ValueError(f"{field_name} must include bucket and key")
        return bucket, key, f"s3://{bucket}/{key}"

    @staticmethod
    def _run_relative_path(root_prefix: str, object_key: str) -> str:
        if not object_key.startswith(root_prefix):
            raise ValueError("selected object is outside the run root")
        return object_key[len(root_prefix) :].lstrip("/")

    @staticmethod
    def _run_label(root_prefix: str) -> str:
        return str(root_prefix or "").strip().rstrip("/").split("/")[-1]

    @staticmethod
    def _is_raw_run_file(relative_path: str) -> bool:
        lower = relative_path.lower()
        return any(lower.endswith(suffix) for suffix in RAW_RUN_SUFFIXES)

    @staticmethod
    def _artifact_role_for_relative_path(platform: str, relative_path: str) -> str | None:
        lower = relative_path.lower()
        name = Path(lower).name
        if SequencerRunRegistrationServiceMixin._is_raw_run_file(relative_path):
            return None
        if name == "runinfo.xml":
            return "run_info"
        if name in {"runparameters.xml", "runparameters.json"}:
            return "run_parameters"
        if name == "samplesheet.csv":
            return "sample_sheet"
        if lower.startswith("interop/"):
            return "interop_metrics"
        if "demux" in lower or "bclconvert" in lower or "reports/" in lower:
            return "demux_report"
        if lower.endswith((".fastq.gz", ".fq.gz", ".fastq", ".fq")):
            return "fastq"
        if lower.endswith(".bam"):
            return "bam"
        if lower.endswith(".cram"):
            return "cram"
        if lower.endswith(".cram.crai") or lower.endswith(".crai"):
            return "cram_index"
        if lower.endswith((".json", ".csv", ".tsv", ".txt", ".html", ".xml", ".h5")):
            if platform == "ONT" and "sequencing_summary" in lower:
                return "sequencing_summary"
            return "data_file"
        return None

    @classmethod
    def _select_run_objects(
        cls,
        *,
        platform: str,
        root_prefix: str,
        objects: list[StorageObject],
        sidecar_key: str,
        expected_files: list[FileEvidence],
    ) -> dict[str, tuple[StorageObject, str]]:
        expected_paths = {item.relative_path for item in expected_files}
        selected: dict[str, tuple[StorageObject, str]] = {}
        for obj in objects:
            relative_path = cls._run_relative_path(root_prefix, obj.key)
            if not relative_path:
                continue
            if obj.key == sidecar_key:
                selected[relative_path] = (obj, "analysis_pipeline_order_sidecar")
                continue
            if relative_path in expected_paths:
                role = next(
                    item.artifact_role
                    for item in expected_files
                    if item.relative_path == relative_path
                )
                selected[relative_path] = (obj, role)
                continue
            role = cls._artifact_role_for_relative_path(platform, relative_path)
            if role:
                selected[relative_path] = (obj, role)
        return selected

    def _validate_expected_files(
        self,
        *,
        selected: dict[str, tuple[StorageObject, str]],
        expected_files: list[FileEvidence],
    ) -> None:
        for expected in expected_files:
            row = selected.get(expected.relative_path)
            if row is None:
                if expected.required:
                    raise DeweyNotFoundError(
                        f"required run artifact missing: {expected.relative_path}"
                    )
                continue
            obj, _role = row
            if expected.size_bytes is not None and int(obj.size or -1) != expected.size_bytes:
                raise ValueError(f"size mismatch for {expected.relative_path}")
            observed_sha = str(getattr(obj, "sha256", "") or "").strip().lower()
            if expected.sha256 and observed_sha and observed_sha != expected.sha256:
                raise ValueError(f"checksum mismatch for {expected.relative_path}")

    @staticmethod
    def _event_has_phi(value: Any) -> bool:
        if isinstance(value, dict):
            for key, item in value.items():
                if str(key or "").strip().lower() in PHI_EVENT_KEYS:
                    return True
                if SequencerRunRegistrationServiceMixin._event_has_phi(item):
                    return True
        elif isinstance(value, list):
            return any(SequencerRunRegistrationServiceMixin._event_has_phi(item) for item in value)
        return False

    @staticmethod
    def _registration_owners(receipt, event, artifact_set, members) -> dict[str, dict]:
        """Use each native owner's scope, including explicit null for a global object."""
        objects = {**members, artifact_set["artifact_set_euid"]: artifact_set}
        versions = {euid: item["euid_spec_version"] for euid, item in objects.items()}
        tenants = {euid: item["tenant_id"] for euid, item in objects.items()}
        for row in (receipt, event):
            versions[row.euid] = binding_spec_version(row.euid_spec_version)
            tenants[row.euid] = str(row.tenant_id) if row.tenant_id is not None else None
        return {"euid_spec_versions": versions, "euid_tenant_ids": tenants}

    def _create_outbox_event(
        self,
        session,
        *,
        event_type: str,
        payload: dict[str, Any],
        correlation_id: str,
        causation_id: str | None = None,
    ) -> tuple[generic_instance, dict[str, Any]]:
        if self._event_has_phi(payload):
            raise ValueError("outbox event payload contains disallowed PHI-like keys")
        occurred_at = utc_now_iso()
        envelope = OutboxEventEnvelope(
            event_id=f"dewey-event-{canonical_sha256({'event_type': event_type, 'payload': payload, 'occurred_at': occurred_at})}",
            event_type=event_type,
            occurred_at=occurred_at,
            payload=payload,
            correlation_id=correlation_id,
            causation_id=causation_id,
        ).model_dump(mode="json", exclude_none=True)
        event = self.backend.create_instance(
            session,
            template_code=OUTBOX_EVENT_TEMPLATE,
            name=f"outbox:{event_type}",
            json_addl={
                **envelope,
                "status": "pending",
                "created_at": occurred_at,
            },
        )
        return event, envelope

    def _create_receipt(
        self,
        session,
        *,
        receipt: RegistrationReceipt,
    ) -> tuple[generic_instance, dict[str, Any]]:
        payload = receipt.model_dump(mode="json", exclude_none=True)
        instance = self.backend.create_instance(
            session,
            template_code=REGISTRATION_RECEIPT_TEMPLATE,
            name=f"receipt:{receipt.registration_kind}:{receipt.artifact_set_euid}",
            json_addl={
                **payload,
                "receipt_sha256": canonical_sha256(payload),
            },
        )
        return instance, payload

    def _assert_no_conflicting_artifact(
        self,
        session,
        *,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        visible = self.backend._template_query(session, template_code=ARTIFACT_TEMPLATE)
        if visible is None:
            raise RuntimeError(f"Missing template: {ARTIFACT_TEMPLATE}")
        matches = (
            visible.filter(
                generic_instance.json_addl["storage_uri"].astext == payload["storage_uri"],
                generic_instance.json_addl["storage_kind"].astext == payload["storage_kind"],
                generic_instance.json_addl["version_id"].astext == payload.get("version_id"),
            )
            .limit(2)
            .all()
        )
        if not matches:
            return None
        if len(matches) > 1:
            raise DeweyConflictError("Multiple registered identities share this storage coordinate")
        self._assert_artifact_matches(matches[0], payload)
        return self._artifact_response(matches[0])

    @staticmethod
    def _assert_artifact_matches(existing, payload):
        existing_payload = normalize_instance_payload(existing)
        existing_role = str(existing_payload.get("metadata", {}).get("artifact_role") or "")
        incoming_role = str(payload.get("metadata", {}).get("artifact_role") or "")
        existing_sha = str((existing_payload.get("checksums") or {}).get("sha256") or "")
        incoming_sha = str((payload.get("checksums") or {}).get("sha256") or "")
        # An original declaration without a digest still identifies its file after a
        # later native collection measured it. A supplied digest must always match.
        from dewey_service.registered_multiqc_digest import SOURCE

        if (
            not incoming_sha
            and existing_payload.get("metadata", {}).get("sha256_evidence") == SOURCE
        ):
            incoming_sha = existing_sha
        comparable = {
            "storage_uri": str(payload.get("storage_uri") or ""),
            "version_id": payload.get("version_id"),
            "size": payload.get("size"),
            "sha256": incoming_sha,
            "artifact_role": incoming_role,
            "storage_kind": str(payload.get("storage_kind") or ""),
        }
        current = {
            "storage_uri": str(existing_payload.get("storage_uri") or ""),
            "version_id": existing_payload.get("version_id"),
            "size": existing_payload.get("size"),
            "sha256": existing_sha,
            "artifact_role": existing_role,
            "storage_kind": str(existing_payload.get("storage_kind") or ""),
        }
        if comparable != current:
            raise DeweyConflictError(
                f"artifact already exists with conflicting immutable metadata: {payload.get('storage_uri')}"
            )

    def _register_analysis_files(self, session, payloads):
        """Resolve the declared file coordinates within the registration's owning transaction."""
        from dewey_service.services.share_rebind import lock_storage_coordinates

        if not payloads:
            return
        lock_storage_coordinates(
            session, [(item["storage_uri"], item["version_id"]) for item in payloads]
        )
        self.backend.lock_external_keys(
            session,
            operation="artifact.identity",
            keys=[item["artifact_identity_key"] for item in payloads],
        )
        for batch in batched(payloads, 200):
            yield from self._register_analysis_file_batch(session, batch)

    def _register_analysis_file_batch(self, session, payloads):
        visible = self.backend._template_query(
            session, template_code=ARTIFACT_TEMPLATE, batch_ancestors=True
        )
        if visible is None:
            raise RuntimeError(f"Missing template: {ARTIFACT_TEMPLATE}")

        def coordinate(data):
            return data["storage_uri"], data.get("version_id")

        requested = {coordinate(item) for item in payloads}
        by_coordinate = {}
        for row in visible.filter(
            generic_instance.json_addl["storage_uri"].astext.in_(
                [item["storage_uri"] for item in payloads]
            )
        ):
            data = normalize_instance_payload(row)
            if data.get("storage_kind") == "object" and coordinate(data) in requested:
                location = coordinate(data)
                if location in by_coordinate and by_coordinate[location].euid != row.euid:
                    raise DeweyConflictError(
                        "Multiple registered identities share this storage coordinate"
                    )
                by_coordinate[location] = row
        missing = [item for item in payloads if coordinate(item) not in by_coordinate]
        by_identity = {}
        if missing:
            self.require_storage_metadata_many(
                session, [(item["bucket"], item["key"]) for item in missing]
            )
            identities = self._registry_query(
                session, scopes=("artifact",), authorize=False
            ).filter(
                generic_instance.json_addl["artifact_identity_key"].astext.in_(
                    [item["artifact_identity_key"] for item in missing]
                )
            )
            for row in identities:
                by_identity.setdefault(
                    normalize_instance_payload(row)["artifact_identity_key"], row
                )
        for payload in payloads:
            location = coordinate(payload)
            if location in by_coordinate:
                row = by_coordinate[location]
                self._assert_artifact_matches(row, payload)
                yield payload["metadata"]["relative_path"], row, True
            else:
                payload = self._prepare_multiqc_payload(
                    session, self._normalized_artifact_payload(payload)
                )
                identity = payload["artifact_identity_key"]
                _, row = self._persist_artifact(session, payload, by_identity.get(identity))
                by_coordinate[location] = by_identity[identity] = row
                yield payload["metadata"]["relative_path"], row, False

    def _create_artifact_set_with_members(
        self,
        session,
        *,
        artifact_set_type: str,
        label: str,
        description: str | None,
        metadata: dict[str, Any],
        members: list[dict[str, Any]],
    ) -> tuple[generic_instance, dict[str, Any]]:
        artifact_set = self.backend.create_instance(
            session,
            template_code=ARTIFACT_SET_TEMPLATE,
            name=label,
            json_addl={
                "artifact_set_type": artifact_set_type,
                "label": label,
                "description": description,
                "metadata": dict(metadata),
                "created_at": utc_now_iso(),
            },
        )
        self.backend.populate_new_artifact_set(
            session, artifact_set, [str(member.get("artifact_euid") or "") for member in members]
        )
        return artifact_set, self._artifact_set_response(session, artifact_set)

    def _manifest_rows(self, artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = []
        for artifact in artifacts:
            rows.append(
                {
                    "artifact_euid": artifact.get("artifact_euid"),
                    "artifact_role": artifact.get("metadata", {}).get("artifact_role"),
                    "checksums": dict(artifact.get("checksums") or {}),
                    "relative_path": artifact.get("metadata", {}).get("relative_path"),
                    "size": artifact.get("size"),
                    "storage_kind": artifact.get("storage_kind"),
                    "storage_status": artifact.get("storage_status"),
                    "storage_uri": artifact.get("storage_uri"),
                    "version_id": artifact.get("version_id"),
                }
            )
        rows.sort(
            key=lambda item: (
                str(item.get("relative_path") or ""),
                str(item.get("storage_uri") or ""),
                str(item.get("artifact_role") or ""),
            )
        )
        return rows

    def register_sequencer_run(
        self,
        *,
        request_body: SequencerRunRegistrationRequest,
        idempotency_key: str | None,
        request_id: str,
        correlation_id: str,
    ) -> tuple[int, dict[str, Any]]:
        computed_key = self.sequencer_run_idempotency_key(request_body)
        clean_idempotency_key = str(idempotency_key or computed_key).strip()
        if clean_idempotency_key != computed_key:
            raise DeweyConflictError("Idempotency-Key does not match deterministic request key")

        bucket, root_prefix, normalized_root_uri = self._normalize_s3_prefix_uri(
            request_body.run_root_uri
        )
        platform = request_body.platform
        run_label = self._run_label(root_prefix)
        sidecar_key = f"{root_prefix}{run_label}.analysis_pipeline_order.tsv"
        storage = self._require_storage()
        objects = storage.list_objects(bucket=bucket, prefix=root_prefix, limit=250000)
        if not objects:
            raise DeweyNotFoundError(f"No S3 objects found for prefix: {normalized_root_uri}")
        object_map = {item.key: item for item in objects}
        expected_files = list(request_body.expected_files)
        selected = self._select_run_objects(
            platform=platform,
            root_prefix=root_prefix,
            objects=objects,
            sidecar_key=sidecar_key,
            expected_files=expected_files,
        )
        self._validate_expected_files(selected=selected, expected_files=expected_files)
        sidecar_object = object_map.get(sidecar_key)
        if request_body.sidecar_required and sidecar_object is None:
            raise DeweyNotFoundError(f"required sidecar missing: s3://{bucket}/{sidecar_key}")

        pipeline_plan = [
            {
                "source": "simple_qc",
                "pipeline_code": SIMPLE_QC_COMMAND_BY_PLATFORM[platform],
                "params": {},
            }
        ]
        sidecar_artifact_relative_path: str | None = None
        if sidecar_object is not None:
            sidecar_artifact_relative_path = self._run_relative_path(root_prefix, sidecar_key)
            sidecar_bytes = storage.get_object_bytes(
                bucket=bucket,
                key=sidecar_key,
                version_id=sidecar_object.version_id,
            )
            for entry in parse_pipeline_order_tsv(sidecar_bytes.decode("utf-8")):
                if entry.pipeline_code not in CATALOG_COMMAND_IDS:
                    raise ValueError(f"unsupported catalog pipeline_code: {entry.pipeline_code}")
                pipeline_plan.append(
                    {
                        "source": "sidecar",
                        "pipeline_code": entry.pipeline_code,
                        "params": entry.params,
                        "dewey_status": entry.dewey_status,
                        "dewey_date": entry.dewey_date,
                        "pipeline_attempts": entry.pipeline_attempts,
                    }
                )

        manifest_preview = [
            {
                "relative_path": relative_path,
                "storage_uri": f"s3://{bucket}/{obj.key}",
                "size": obj.size,
                "version_id": obj.version_id,
                "artifact_role": role,
                "storage_status": "observed",
            }
            for relative_path, (obj, role) in sorted(selected.items())
        ]
        manifest_sha256 = canonical_sha256(
            {
                "schema_version": request_body.schema_version,
                "run_root_uri": normalized_root_uri,
                "platform": platform,
                "files": manifest_preview,
                "pipeline_plan": pipeline_plan,
            }
        )
        if (
            request_body.expected_manifest_sha256
            and request_body.expected_manifest_sha256 != manifest_sha256
        ):
            raise ValueError("manifest_sha256 mismatch")

        fingerprint = canonical_sha256(request_body)
        with self.backend.session_scope(commit=True) as session:
            self.backend.ensure_templates(session)
            replay = self._idempotency_replay(
                session,
                operation="sequencer_run.register",
                idempotency_key=clean_idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return replay.status_code, replay.response

            observed_total_bytes = sum(int(item.size or 0) for item in objects)
            run_payload = self._artifact_payload(
                artifact_type="folder",
                storage_backend="s3",
                bucket=bucket,
                key=root_prefix,
                version_id=None,
                size=observed_total_bytes,
                checksums={},
                content_type=None,
                original_filename=run_label,
                producer_system="sequencer",
                producer_object_euid=request_body.run_euid,
                storage_class=None,
                availability_status="available",
                metadata={
                    "artifact_role": "sequencer_run_root",
                    "relative_path": "",
                    "platform": platform,
                    "run_root_uri": normalized_root_uri,
                    "run_euid": request_body.run_euid,
                    "run_xid": request_body.run_xid,
                    "bloom_run_euid": request_body.bloom_run_euid,
                    "atlas_order_euid": request_body.atlas_order_euid,
                    "observed_object_count": len(objects),
                    "observed_total_bytes": observed_total_bytes,
                    "registration_contract": "sequencer_run.v1",
                    **dict(request_body.metadata),
                },
                source_uri=normalized_root_uri,
                import_mode="register",
                storage_status="registered",
                storage_kind="prefix",
                node_kind="run_folder",
                is_terminal=False,
            )
            registered: list[dict[str, Any]] = []
            skipped: list[dict[str, Any]] = []
            artifact_members: dict[str, dict[str, Any]] = {}
            existing_run = self._assert_no_conflicting_artifact(session, payload=run_payload)
            if existing_run is not None:
                run_artifact = existing_run
                skipped.append(existing_run)
            else:
                _status, run_artifact = self._upsert_artifact_record(
                    session,
                    payload=run_payload,
                    created_at=utc_now_iso(),
                    refresh_existing=False,
                )
                registered.append(run_artifact)
            artifact_members[run_artifact["artifact_euid"]] = run_artifact

            for relative_path, (obj, role) in sorted(selected.items()):
                expected = next(
                    (item for item in expected_files if item.relative_path == relative_path),
                    None,
                )
                checksums = {"sha256": expected.sha256} if expected and expected.sha256 else {}
                file_payload = self._artifact_payload(
                    artifact_type=resolve_artifact_type(None, obj.key),
                    storage_backend="s3",
                    bucket=bucket,
                    key=obj.key,
                    version_id=obj.version_id,
                    size=obj.size,
                    checksums=checksums,
                    content_type=obj.content_type,
                    original_filename=Path(obj.key).name,
                    producer_system="sequencer",
                    producer_object_euid=request_body.run_euid,
                    storage_class=obj.storage_class,
                    availability_status="available",
                    metadata={
                        "artifact_role": role,
                        "relative_path": relative_path,
                        "platform": platform,
                        "run_root_uri": normalized_root_uri,
                        "run_euid": request_body.run_euid,
                        "parser_hint": expected.parser_hint if expected else None,
                    },
                    source_uri=f"s3://{bucket}/{obj.key}",
                    import_mode="reference",
                    storage_status="observed",
                    storage_verified_at=None,
                    storage_kind="object",
                    node_kind="file",
                    is_terminal=True,
                )
                existing = self._assert_no_conflicting_artifact(session, payload=file_payload)
                if existing is not None:
                    file_artifact = existing
                    skipped.append(existing)
                else:
                    _status, file_artifact = self._upsert_artifact_record(
                        session,
                        payload=file_payload,
                        created_at=utc_now_iso(),
                        refresh_existing=False,
                    )
                    registered.append(file_artifact)
                artifact_members[file_artifact["artifact_euid"]] = file_artifact
                self._create_artifact_lineage(
                    session,
                    parent_euid=run_artifact["artifact_euid"],
                    child_euid=file_artifact["artifact_euid"],
                )

            manifest_rows = self._manifest_rows(list(artifact_members.values()))
            _run_set, artifact_set = self._create_artifact_set_with_members(
                session,
                artifact_set_type=SEQUENCER_RUN_ARTIFACT_SET_TYPE,
                label=f"sequencer-run:{run_label}",
                description="Sequencer run registration artifact set",
                metadata={
                    "schema_version": request_body.schema_version,
                    "run_root_uri": normalized_root_uri,
                    "platform": platform,
                    "run_euid": request_body.run_euid,
                    "run_xid": request_body.run_xid,
                    "bloom_run_euid": request_body.bloom_run_euid,
                    "atlas_order_euid": request_body.atlas_order_euid,
                    "manifest_sha256": manifest_sha256,
                    "pipeline_plan": pipeline_plan,
                    "sidecar_relative_path": sidecar_artifact_relative_path,
                    "trigger_policy": request_body.trigger_policy,
                    "registration_contract": "sequencer_run.v1",
                },
                members=list(artifact_members.values()),
            )
            event_payload = {
                "artifact_set_euid": artifact_set["artifact_set_euid"],
                "run_euid": request_body.run_euid,
                "platform": platform,
                "manifest_sha256": manifest_sha256,
                "trigger_policy": request_body.trigger_policy,
                "pipeline_codes": [item["pipeline_code"] for item in pipeline_plan],
            }
            outbox_row, outbox = self._create_outbox_event(
                session,
                event_type=RUN_REGISTRATION_EVENT_TYPE,
                payload=event_payload,
                correlation_id=correlation_id,
                causation_id=request_id,
            )
            receipt = RegistrationReceipt(
                request_id=request_id,
                idempotency_key=clean_idempotency_key,
                registration_kind="sequencer_run",
                artifact_set_euid=artifact_set["artifact_set_euid"],
                registered_artifacts=[
                    {"artifact_euid": item["artifact_euid"], "storage_uri": item["storage_uri"]}
                    for item in registered
                ],
                skipped_existing=[
                    {"artifact_euid": item["artifact_euid"], "storage_uri": item["storage_uri"]}
                    for item in skipped
                ],
                failed=[],
                registered_at=utc_now_iso(),
                status="local_only"
                if request_body.trigger_policy == "register_only"
                else "registered_trigger_pending",
                local_only=request_body.trigger_policy == "register_only",
                outbox_event_euid=outbox_row.euid,
            )
            receipt_row, receipt_payload = self._create_receipt(session, receipt=receipt)
            response = {
                "receipt_euid": receipt_row.euid,
                **self._registration_owners(
                    receipt_row, outbox_row, artifact_set, artifact_members
                ),
                "receipt": receipt_payload,
                "artifact_set": artifact_set,
                "manifest": manifest_rows,
                "manifest_sha256": manifest_sha256,
                "pipeline_plan": pipeline_plan,
                "outbox_event": outbox,
            }
            self._store_idempotency(
                session,
                operation="sequencer_run.register",
                idempotency_key=clean_idempotency_key,
                fingerprint=fingerprint,
                status_code=201,
                response=response,
            )
            return 201, response

    def _preflight_result_artifacts(self, artifacts):
        storage = self._require_storage()
        preflight = []
        for offset in range(0, len(artifacts), 100):
            entries = [
                (
                    artifact,
                    *self._parse_s3_uri_strict(artifact.storage_uri, field_name="storage_uri"),
                )
                for artifact in artifacts[offset : offset + 100]
            ]
            locations = {
                (bucket, key)
                for artifact, bucket, key, _uri in entries
                if artifact.storage_kind == "object"
            }
            if locations:
                with self.backend.session_scope(commit=False) as session:
                    self.require_storage_metadata_many(session, locations)

            def authorize(bucket, key, action):
                if action != "metadata" or (bucket, key) not in locations:
                    raise PermissionError(
                        "Storage access is outside the declared result metadata request"
                    )

            with storage_authorization_context(authorize):
                for artifact, item_bucket, item_key, normalized_uri in entries:
                    if artifact.storage_kind == "prefix":
                        # The manifest declares a directory, not an S3 marker object.
                        # Register that exact prefix without HEAD or listing its contents.
                        preflight.append((artifact, None, normalized_uri, artifact.relative_path))
                        continue
                    obj = storage.head_object(
                        bucket=item_bucket, key=item_key, version_id=artifact.version_id
                    )
                    if artifact.size_bytes is not None and (
                        obj.size is None or int(obj.size) != artifact.size_bytes
                    ):
                        raise ValueError(f"size mismatch for {artifact.logical_name}")
                    if obj.bucket != item_bucket or obj.key != item_key:
                        raise ValueError(
                            f"storage returned a different object identity for {artifact.logical_name}"
                        )
                    if artifact.version_id is not None and obj.version_id != artifact.version_id:
                        raise ValueError(
                            f"storage returned a different object version for {artifact.logical_name}"
                        )
                    if obj.version_id is not None:
                        self._exact_native_text(obj.version_id, "observed S3 version_id")
                    if isinstance(obj.size, bool) or not isinstance(obj.size, int) or obj.size < 0:
                        raise ValueError(
                            f"storage omitted an exact nonnegative object size for {artifact.logical_name}"
                        )
                    observed_sha = str(getattr(obj, "sha256", "") or "").strip().lower()
                    if artifact.sha256 and observed_sha and observed_sha != artifact.sha256:
                        raise ValueError(f"checksum mismatch for {artifact.logical_name}")
                    relative_path = artifact.relative_path
                    preflight.append((artifact, obj, normalized_uri, relative_path))
        return preflight

    def register_analysis_results(
        self,
        *,
        request_body: AnalysisResultsRegistrationRequest,
        idempotency_key: str | None,
        request_id: str,
        correlation_id: str,
    ) -> tuple[int, dict[str, Any]]:
        computed_key = self.analysis_results_idempotency_key(request_body)
        clean_idempotency_key = str(idempotency_key or computed_key).strip()
        if clean_idempotency_key != computed_key:
            raise DeweyConflictError("Idempotency-Key does not match deterministic request key")
        fingerprint = canonical_sha256(request_body)
        # Successful replays own their original exact object-version receipt and
        # do not depend on current S3 visibility or storage availability.
        with self.backend.session_scope(commit=True) as session:
            self.backend.lock_external_key(
                session, operation="analysis_results.register", key=clean_idempotency_key
            )
            replay = self._idempotency_replay(
                session,
                operation="analysis_results.register",
                idempotency_key=clean_idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return replay.status_code, replay.response
            original = registration_replay(self, session, clean_idempotency_key, fingerprint)
            if original is not None:
                return 201, original
        owned = {
            "schema_version",
            "analysis_euid",
            "run_artifact_set_euid",
            "run_euid",
            "sidecar_artifact_euid",
            "command_id",
            "result_status",
            "result_root_uri",
            "sample_identifiers",
            "manifest_sha256",
            "artifact_set_euid",
            "receipt_euid",
            "outbox_event_euid",
            "execution_relationship",
            "manifest",
            "original_files",
        }
        overlap = owned.intersection(request_body.metadata)
        if overlap:
            raise DeweyConflictError(
                "Metadata cannot supply native registration fields: " + ", ".join(sorted(overlap))
            )
        native_associations = self._native_artifact_associations(request_body)
        owner_bindings = {
            euid: (
                owner_version(request_body.metadata.get("euid_spec_versions"), euid),
                owner_tenant(request_body.metadata.get("euid_tenant_ids"), euid),
            )
            for euid in {
                request_body.analysis_euid,
                *(edge.entity_euid for edge in native_associations),
            }
        }
        bucket, root_prefix, normalized_root_uri = self._normalize_s3_prefix_uri(
            request_body.result_root_uri
        )
        for artifact in request_body.artifacts:
            if artifact.storage_uri != normalized_root_uri + artifact.relative_path:
                raise ValueError(
                    "native artifact must name its exact member path under the result root"
                )
        preflight = self._preflight_result_artifacts(request_body.artifacts)

        with self.backend.session_scope(commit=True) as session:
            self.backend.lock_external_key(
                session, operation="analysis_results.register", key=clean_idempotency_key
            )
            self.backend.ensure_templates(session)
            replay = self._idempotency_replay(
                session,
                operation="analysis_results.register",
                idempotency_key=clean_idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return replay.status_code, replay.response
            original = registration_replay(self, session, clean_idempotency_key, fingerprint)
            if original is not None:
                return 201, original

            root_payload = self._artifact_payload(
                artifact_type="folder",
                storage_backend="s3",
                bucket=bucket,
                key=root_prefix,
                version_id=None,
                size=None,
                checksums={},
                content_type=None,
                original_filename=self._run_label(root_prefix),
                producer_system="ursa",
                producer_object_euid=None,
                storage_class=None,
                availability_status="available",
                metadata={
                    "artifact_role": "analysis_result_root",
                    "relative_path": "",
                    "registration_contract": "analysis_results.v1",
                },
                source_uri=normalized_root_uri,
                import_mode="register",
                storage_status="registered",
                storage_kind="prefix",
                node_kind="analysis_result_folder",
                is_terminal=False,
            )
            registered: list[dict[str, Any]] = []
            skipped: list[dict[str, Any]] = []
            artifact_members: dict[str, dict[str, Any]] = {}
            from dewey_service.services.share_rebind import lock_storage_coordinates

            lock_storage_coordinates(session, [(normalized_root_uri, None)])
            existing_root = self._assert_no_conflicting_artifact(session, payload=root_payload)
            if existing_root is not None:
                root_artifact = existing_root
                skipped.append(existing_root)
            else:
                _status, root_artifact = self._upsert_artifact_record(
                    session,
                    payload=root_payload,
                    created_at=utc_now_iso(),
                    refresh_existing=False,
                )
                registered.append(root_artifact)
            artifact_members[root_artifact["artifact_euid"]] = root_artifact
            root_instance = self.backend.find_by_euid(
                session,
                template_code=ARTIFACT_TEMPLATE,
                euid=root_artifact["artifact_euid"],
            )
            if root_instance is None:
                raise DeweyNotFoundError("Analysis result root disappeared during registration")
            # Prefixes are catalog locations. Every registration creates its own
            # result set and binds that set to exactly one Ursa execution.
            artifact_instances_by_path: dict[str, Any] = {}
            owner_assertions = []
            # Prefix records preserve hierarchy; explicitly declared prefixes also
            # belong to the receipt, artifact set and declared biological lineage.
            directory_artifacts = {"": root_artifact}
            declared_directories = {
                relative[:-1]: artifact
                for artifact, _obj, _uri, relative in preflight
                if artifact.storage_kind == "prefix"
            }
            directory_paths = sorted(
                {
                    "/".join(relative.split("/")[:index])
                    for _artifact, _obj, _uri, relative in preflight
                    for index in range(1, len(relative.split("/")))
                },
                key=lambda path: (path.count("/"), path),
            )
            for relative in directory_paths:
                prefix_key = root_prefix + relative + "/"
                declared = declared_directories.get(relative)
                directory_metadata = {
                    "artifact_role": declared.artifact_role
                    if declared
                    else "analysis_result_directory",
                    "relative_path": relative + "/",
                    "registration_contract": "analysis_results.v1",
                }
                if declared is not None:
                    directory_metadata["logical_name"] = declared.logical_name
                directory_payload = self._artifact_payload(
                    artifact_type="folder",
                    storage_backend="s3",
                    bucket=bucket,
                    key=prefix_key,
                    version_id=None,
                    size=None,
                    checksums={},
                    content_type=None,
                    original_filename=relative.rsplit("/", 1)[-1],
                    producer_system="ursa",
                    producer_object_euid=None,
                    storage_class=None,
                    availability_status="available",
                    metadata=directory_metadata,
                    source_uri=f"s3://{bucket}/{prefix_key}",
                    import_mode="register",
                    storage_status="registered",
                    storage_kind="prefix",
                    node_kind="folder",
                    is_terminal=False,
                )
                directory_artifact = self._assert_no_conflicting_artifact(
                    session, payload=directory_payload
                )
                directory_existed = directory_artifact is not None
                if directory_artifact is None:
                    _status, directory_artifact = self._upsert_artifact_record(
                        session,
                        payload=directory_payload,
                        created_at=utc_now_iso(),
                        refresh_existing=False,
                    )
                directory_artifacts[relative] = directory_artifact
                parent = relative.rpartition("/")[0]
                self._create_artifact_lineage(
                    session,
                    parent_euid=directory_artifacts[parent]["artifact_euid"],
                    child_euid=directory_artifact["artifact_euid"],
                )
                directory_instance = self.backend.find_by_euid(
                    session,
                    template_code=ARTIFACT_TEMPLATE,
                    euid=directory_artifact["artifact_euid"],
                )
                if directory_instance is None:
                    raise DeweyNotFoundError(
                        "Analysis result directory disappeared during registration"
                    )
                if declared is not None:
                    (skipped if directory_existed else registered).append(directory_artifact)
                    artifact_members[directory_artifact["artifact_euid"]] = directory_artifact
                    artifact_instances_by_path[relative + "/"] = directory_instance

            file_payloads = []
            for artifact, obj, _normalized_uri, relative_path in preflight:
                if artifact.storage_kind == "prefix":
                    continue
                checksums = {"sha256": artifact.sha256} if artifact.sha256 else {}
                storage_status = (
                    "verified"
                    if artifact.sha256
                    and obj.sha256 == artifact.sha256
                    and obj.version_id is not None
                    else "observed"
                )
                payload = self._artifact_payload(
                    artifact_type=resolve_artifact_type(None, obj.key),
                    storage_backend="s3",
                    bucket=obj.bucket,
                    key=obj.key,
                    version_id=artifact.version_id or obj.version_id,
                    size=obj.size,
                    checksums=checksums,
                    content_type=artifact.mime_type or obj.content_type,
                    original_filename=Path(obj.key).name,
                    producer_system="ursa",
                    producer_object_euid=request_body.analysis_euid,
                    storage_class=obj.storage_class,
                    availability_status="available",
                    metadata={
                        "artifact_role": artifact.artifact_role,
                        "logical_name": artifact.logical_name,
                        "relative_path": relative_path,
                        "analysis_euid": request_body.analysis_euid,
                        "run_artifact_set_euid": request_body.run_artifact_set_euid,
                        "run_euid": request_body.run_euid,
                        "command_id": request_body.command_id,
                        "result_status": request_body.result_status,
                        "parser_hint": artifact.parser_hint,
                        "sha256_evidence": "s3_head_matches_request"
                        if artifact.sha256 and obj.sha256 == artifact.sha256
                        else "request_only"
                        if artifact.sha256
                        else "unavailable",
                        "sample_identifiers": [
                            item.model_dump(mode="json", exclude_none=True)
                            for item in artifact.sample_identifiers
                        ],
                    },
                    source_uri=f"s3://{obj.bucket}/{obj.key}",
                    import_mode="reference",
                    storage_status=storage_status,
                    storage_verified_at=utc_now_iso() if storage_status == "verified" else None,
                    storage_kind="object",
                    node_kind="file",
                    is_terminal=True,
                )
                file_payloads.append(payload)

            file_hierarchy = []
            for relative_path, result_instance, existed in self._register_analysis_files(
                session, file_payloads
            ):
                result_artifact = self._artifact_response(result_instance)
                (skipped if existed else registered).append(result_artifact)
                artifact_members[result_instance.euid] = result_artifact
                artifact_instances_by_path[relative_path] = result_instance
                parent = directory_artifacts[relative_path.rpartition("/")[0]]
                file_hierarchy.append((parent["artifact_euid"], result_instance.euid))
            self.backend.add_artifact_hierarchy(session, file_hierarchy)

            for path, artifact_instance in sorted(artifact_instances_by_path.items()):
                if path.endswith("/"):
                    continue
                owner_assertions.append(
                    self._native_owner_assertion(
                        owner_bindings=owner_bindings,
                        artifact_instance=artifact_instance,
                        path=path,
                        owner_system="ursa",
                        entity_type="analysis_execution",
                        entity_euid=request_body.analysis_euid,
                        relationship="produced_by_analysis_execution",
                        source="native_analysis_results_request",
                    )
                )
            for association in native_associations:
                artifact_instance = artifact_instances_by_path.get(association.path)
                if artifact_instance is None:
                    raise DeweyConflictError(
                        f"Importable lineage artifact was not registered: {association.path}"
                    )
                owner_assertions.append(
                    self._native_owner_assertion(
                        owner_bindings=owner_bindings,
                        artifact_instance=artifact_instance,
                        path=association.path,
                        owner_system=association.owner_system,
                        entity_type=association.entity_type,
                        entity_euid=association.entity_euid,
                        relationship=association.relationship,
                        source=association.source,
                    )
                )

            manifest_rows = self._manifest_rows(list(artifact_members.values()))
            manifest_sha256 = canonical_sha256(
                {
                    "schema_version": request_body.schema_version,
                    "analysis_euid": request_body.analysis_euid,
                    "result_root_uri": normalized_root_uri,
                    "result_status": request_body.result_status,
                    "artifacts": manifest_rows,
                }
            )
            result_set, artifact_set = self._create_artifact_set_with_members(
                session,
                artifact_set_type=ANALYSIS_RESULTS_ARTIFACT_SET_TYPE,
                label=f"analysis-results:{request_body.analysis_euid}",
                description="Analysis terminal result artifact set",
                metadata={
                    **dict(request_body.metadata),
                    "schema_version": request_body.schema_version,
                    "analysis_euid": request_body.analysis_euid,
                    "run_artifact_set_euid": request_body.run_artifact_set_euid,
                    "run_euid": request_body.run_euid,
                    "sidecar_artifact_euid": request_body.sidecar_artifact_euid,
                    "command_id": request_body.command_id,
                    "result_status": request_body.result_status,
                    "result_root_uri": normalized_root_uri,
                    "manifest_sha256": manifest_sha256,
                    "sample_identifiers": [
                        item.model_dump(mode="json", exclude_none=True)
                        for item in request_body.sample_identifiers
                    ],
                    "registration_contract": "analysis_results.v1",
                },
                members=list(artifact_members.values()),
            )
            owner_assertions.append(
                self._native_owner_assertion(
                    owner_bindings=owner_bindings,
                    artifact_instance=result_set,
                    path="",
                    owner_system="ursa",
                    entity_type="analysis_execution",
                    entity_euid=request_body.analysis_euid,
                    relationship="produced_by_analysis_execution",
                    source="native_analysis_results_request",
                )
            )
            attach_analysis_result_owner_references(session, owner_assertions)
            event_payload = {
                "artifact_set_euid": artifact_set["artifact_set_euid"],
                "analysis_euid": request_body.analysis_euid,
                "manifest_sha256": manifest_sha256,
                "command_id": request_body.command_id,
                "result_status": request_body.result_status,
            }
            outbox_row, outbox = self._create_outbox_event(
                session,
                event_type=ANALYSIS_RESULTS_EVENT_TYPE,
                payload=event_payload,
                correlation_id=correlation_id,
                causation_id=request_id,
            )
            receipt = RegistrationReceipt(
                request_id=request_id,
                idempotency_key=clean_idempotency_key,
                registration_kind="analysis_results",
                artifact_set_euid=artifact_set["artifact_set_euid"],
                registered_artifacts=[
                    {"artifact_euid": item["artifact_euid"], "storage_uri": item["storage_uri"]}
                    for item in registered
                ],
                skipped_existing=[
                    {"artifact_euid": item["artifact_euid"], "storage_uri": item["storage_uri"]}
                    for item in skipped
                ],
                failed=[],
                registered_at=utc_now_iso(),
                status="registered",
                outbox_event_euid=outbox_row.euid,
            )
            receipt_row, receipt_payload = self._create_receipt(session, receipt=receipt)
            response = {
                "receipt_euid": receipt_row.euid,
                **self._registration_owners(
                    receipt_row, outbox_row, artifact_set, artifact_members
                ),
                "receipt": receipt_payload,
                "artifact_set": artifact_set,
                "manifest": manifest_rows,
                "manifest_sha256": manifest_sha256,
                "outbox_event": outbox,
            }
            self.backend.update_instance_json(
                session,
                receipt_row,
                {
                    "analysis_snapshot": {
                        "schema": SCHEMA,
                        "request_fingerprint": fingerprint,
                        "submitted_artifacts": [
                            artifact.model_dump(mode="json") for artifact in request_body.artifacts
                        ],
                        **{
                            field: response[field]
                            for field in (
                                "manifest",
                                "artifact_set",
                                "euid_spec_versions",
                                "euid_tenant_ids",
                            )
                        },
                    }
                },
            )
            bind_snapshot(
                self,
                session,
                result_set,
                receipt_row,
                outbox_row,
                [root_instance, *artifact_instances_by_path.values()],
            )
            self._store_idempotency(
                session,
                operation="analysis_results.register",
                idempotency_key=clean_idempotency_key,
                fingerprint=fingerprint,
                status_code=201,
                response=response,
            )
            from dewey_service.registered_multiqc_digest import bind_collection_digests

            bind_collection_digests(self, session, response)
            return 201, response
