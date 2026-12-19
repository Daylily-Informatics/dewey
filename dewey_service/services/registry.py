"""EUID-first registry operations shared by HTTP, browser, and CLI clients."""

from __future__ import annotations

import json
import secrets
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Any

from daylily_tapdb import generic_instance, generic_instance_lineage
from daylily_tapdb.euid import binding_spec_version
from fastapi import HTTPException
from sqlalchemy import String, and_, cast, exists, func, literal, or_, select, text
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.orm import aliased

from dewey_service import atlas_session_records as session_records
from dewey_service.deletion_policy import reject_deletion
from dewey_service.registry_access import (
    OPERATION_TEMPLATE,
    POLICY_TEMPLATE,
    TOKEN_TEMPLATE,
    Principal,
    access_settings,
    is_staff_email,
    personal_token_status,
    principal,
    record_clause,
    require_record,
    validate_policy,
    visibility_clause,
)
from dewey_service.services import fsx_access
from dewey_service.services.access_administration import AccessAdministrationMixin
from dewey_service.services.base import DeweyNotFoundError
from dewey_service.services.catalog_provenance import CatalogProvenanceMixin
from dewey_service.services.report_bundles import ReportBundleServiceMixin
from dewey_service.services.share_notifications import ShareNotificationMixin
from dewey_service.tapdb_backend import (
    ARTIFACT_SET_TEMPLATE,
    ARTIFACT_TEMPLATE,
    SHARE_TEMPLATE,
    normalize_instance_payload,
    utc_now_iso,
)

STUDY_SEARCH_PATHS = frozenset(
    {
        "metadata.experiment_id",
        "metadata.sample_id",
        "metadata.assay",
        "metadata.assay_version",
        "metadata.series",
        "metadata.controller_role",
        "metadata.benchmark_footprints",
        "metadata.condition_keys",
        "metadata.controller_id",
        "metadata.tags",
        "metadata.budget_name",
        "metadata.cost_center",
        "metadata.cluster",
        "metadata.genome_build",
        "metadata.dayoa_release",
        "metadata.comparison_role",
        "metadata.platform_arm",
        "metadata.analysis_units",
        "metadata.run_status",
        "metadata.run_started_at",
        "metadata.run_finished_at",
    }
)


class RegistryServiceMixin(
    CatalogProvenanceMixin,
    ReportBundleServiceMixin,
    AccessAdministrationMixin,
    ShareNotificationMixin,
):
    def _registry_event(self, session, record, action, *, details=None):
        receipt = self.backend.create_instance(
            session,
            template_code=OPERATION_TEMPLATE,
            name=action,
            json_addl={
                **(details or {}),
                "operation": action,
                "actor": principal().subject,
                "created_at": utc_now_iso(),
                "status": "complete",
            },
        )
        self.backend.create_lineage(
            session, parent=record, child=receipt, relationship_type="has_storage_operation"
        )

    def registry_defaults(self):
        with self.backend.session_scope(commit=False) as session:
            row = self.backend.find_by_json_field(
                session,
                template_code=POLICY_TEMPLATE,
                field="policy_kind",
                value="service_defaults",
            )
            if row is None:
                raise HTTPException(
                    503,
                    "Run dewey db initialize-performance-settings with the explicit service configuration",
                )
            data = normalize_instance_payload(row)
            keys = ("share_lifetime_days", "delivery_lifetime_seconds", "listing_cache_ttl_seconds")
            if any(key not in data for key in keys):
                raise HTTPException(
                    503, "Dewey performance settings have not been explicitly initialized"
                )
            if data["share_lifetime_days"] is not None and (
                type(data["share_lifetime_days"]) is not int
                or not 1 <= data["share_lifetime_days"] <= self.share_max_lifetime_days
            ):
                raise HTTPException(503, "Invalid persisted share lifetime default")
            if (
                type(data["listing_cache_ttl_seconds"]) is not int
                or not 0 <= data["listing_cache_ttl_seconds"] <= 300
            ):
                raise HTTPException(503, "Invalid persisted listing cache TTL")
            return {
                **{key: data[key] for key in keys},
                "share_expiry_policy": {
                    "scope": "original_creator_and_entire_audience",
                    "internal_domains": access_settings().share_internal_domains,
                    "internal_default_lifetime_days": None,
                    "bounded_default_lifetime_days": 14,
                    "bounded_max_lifetime_days": 365,
                    "configured_share_lifetime_is_scoped_override": False,
                    "share_lifetime_days_field_scope": "historical_persisted_setting_not_used_for_creation",
                    "description": "Persisted legacy lifetime is not a global authorization. Creator/audience policy determines defaults and no-expiry eligibility.",
                },
            }

    def update_registry_defaults(self, changes):
        if not principal().admin:
            raise HTTPException(403, "Admin access required")
        if "share_lifetime_days" in changes:
            raise ValueError(
                "Global share lifetime edits are unsupported; creator/audience scoped rules are fixed"
            )
        if not changes or set(changes) - {
            "delivery_lifetime_seconds",
            "listing_cache_ttl_seconds",
        }:
            raise ValueError(
                "Only delivery lifetime and listing cache TTL may be changed; share expiry follows fixed creator/audience rules"
            )
        with self.backend.session_scope(commit=True) as session:
            self.backend.lock_external_key(
                session, operation="registry.defaults", key="service_defaults"
            )
            row = self.backend.find_by_json_field(
                session,
                template_code=POLICY_TEMPLATE,
                field="policy_kind",
                value="service_defaults",
                for_update=True,
            )
            if row is None or "listing_cache_ttl_seconds" not in normalize_instance_payload(row):
                raise HTTPException(
                    503, "Dewey performance settings have not been explicitly initialized"
                )
            data = {**normalize_instance_payload(row), **changes}
            if data["share_lifetime_days"] is not None and (
                type(data["share_lifetime_days"]) is not int
                or not 1 <= data["share_lifetime_days"] <= self.share_max_lifetime_days
            ):
                raise ValueError("Share lifetime exceeds the configured range")
            if (
                type(data["delivery_lifetime_seconds"]) is not int
                or not 1 <= data["delivery_lifetime_seconds"] <= 3600
            ):
                raise ValueError("Delivery lifetime must be 1..3600 seconds")
            if (
                type(data["listing_cache_ttl_seconds"]) is not int
                or not 0 <= data["listing_cache_ttl_seconds"] <= 300
            ):
                raise ValueError("Listing cache TTL must be 0..300 seconds; zero disables caching")
            self.backend.update_instance_json(session, row, changes)
            self._registry_event(session, row, "registry.defaults.updated")
            result = {
                key: data[key]
                for key in (
                    "share_lifetime_days",
                    "delivery_lifetime_seconds",
                    "listing_cache_ttl_seconds",
                )
            }
        if self.storage is not None:
            self.storage.listing_cache.invalidate()
        return result

    def register_registry(
        self,
        data: dict[str, Any],
        *,
        idempotency_key: str,
        token_request=None,
        receipt_only=False,
        registration_session=None,
    ):
        """Register one explicit object, prefix, or set; never discover members."""
        from urllib.parse import urlsplit

        from dewey_service.services.registry_storage import parse_s3_uri

        actor = principal()
        if not actor.writable:
            raise HTTPException(403, "Registration requires write access")
        allowed = {
            "kind",
            "uri",
            "name",
            "description",
            "metadata",
            "member_euids",
            "namespace",
            "registration_evidence",
            "producer_system",
            "version_id",
            "artifact_type",
        }
        if set(data) - allowed:
            raise ValueError(
                "Unknown registration fields: " + ", ".join(sorted(set(data) - allowed))
            )
        kind = data.get("kind")
        if kind not in {"object", "prefix", "set"}:
            raise ValueError("kind must explicitly be object, prefix, or set")
        if "registration_evidence" in data and (not actor.service or kind != "object"):
            raise HTTPException(403, "Only an authorized service can attest file evidence")
        if data.get("namespace") is not None and kind == "set":
            raise ValueError("A set selects its local or cloud members by EUID")
        if data.get("version_id") is not None and (
            kind != "object" or not str(data["version_id"]).strip() or data["version_id"] == "null"
        ):
            raise ValueError("Only files can specify an immutable version ID")
        metadata = data.get("metadata", {})
        if not isinstance(metadata, dict):
            raise ValueError("metadata must be a JSON object")
        name = str(data.get("name") or "").strip()
        # Historical full receipts use the original fingerprint. A key always
        # replays its original result and status, including the chosen projection.
        fingerprint = self._fingerprint(
            {"data": data, "projection": "receipt"} if receipt_only else data
        )
        payload = None
        inspected_payload = None
        observations = None
        if kind != "set":
            if data.get("member_euids"):
                raise ValueError("Only sets accept member_euids")
            uri = data.get("uri")
            if not isinstance(uri, str):
                raise ValueError("An explicit S3 or HTTP(S) URI is required")
            if data.get("namespace") is not None:
                from dewey_service.prefix_revisions import local_coordinate

                bucket, key = local_coordinate(
                    self.backend.settings, data["namespace"], uri, prefix=kind == "prefix"
                )
                backend = "local"
            elif uri.startswith("s3://"):
                bucket, key, uri = parse_s3_uri(uri, prefix=kind == "prefix")
                if kind == "object" and not key:
                    raise ValueError("An object requires an exact S3 key")
                backend = "s3"
            else:
                parsed = urlsplit(uri)
                if (
                    kind != "object"
                    or parsed.scheme not in {"http", "https"}
                    or not parsed.netloc
                    or parsed.username
                    or parsed.password
                ):
                    raise ValueError(
                        "URL references require an HTTP(S) object URL without embedded credentials"
                    )
                backend, bucket, key = (
                    parsed.scheme,
                    parsed.netloc,
                    parsed.path + ("?" + parsed.query if parsed.query else ""),
                )
            if backend != "s3" and data.get("version_id") is not None:
                raise ValueError("Only S3 files accept an AWS VersionId")
            payload = {
                "storage_kind": kind,
                "node_kind": "folder" if kind == "prefix" else "file",
                "is_terminal": kind == "object",
                "artifact_type": data.get("artifact_type") or kind,
                "storage_backend": backend,
                "bucket": bucket,
                "key": key,
                "storage_uri": uri,
                "source_uri": uri,
                "version_id": data.get("version_id"),
                "metadata": metadata,
                "description": data.get("description"),
                "original_filename": name or key.rstrip("/").rpartition("/")[2] or bucket,
                "producer_system": data.get("producer_system") or "dewey",
                "checksums": {},
                "storage_status": "registered",
                "import_mode": "register",
            }
            if "registration_evidence" in data:
                payload["registration_evidence"] = data["registration_evidence"]
            if backend == "local":
                payload["namespace"] = data["namespace"]
            payload["artifact_identity_key"] = self._artifact_identity_key(payload)
        from dewey_service.multiqc_bundle import html_candidate

        def audit_success(session, code):
            if token_request is not None and actor.token_euid:
                self.record_token_request(actor, **token_request, status_code=code, session=session)

        def replay_registration(session):
            # Serialize the receipt as well as the storage identity, including
            # concurrent requests that reuse a key for different coordinates.
            self.backend.lock_external_key(
                session, operation="registry.register", key=str(idempotency_key or "").strip()
            )
            return self._idempotency_replay(
                session,
                operation="registry.register",
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
            )

        if (
            payload is not None
            and payload["storage_backend"] != "local"
            and html_candidate(payload)
        ):
            # A completed retry must not re-download a report or require its
            # original bytes to remain available. No session survives this block.
            with self.backend.session_scope(commit=True) as session:
                replay = replay_registration(session)
                if replay is not None:
                    audit_success(session, replay.status_code)
                    return replay.status_code, replay.response
                self.require_storage_access(
                    payload["bucket"], payload["key"], action="metadata", session=session
                )
            observations = {}
            inspected_payload = self._prepare_multiqc_payload(
                None, payload, observations=observations
            )
        context = (
            self.backend.session_scope(commit=True)
            if registration_session is None
            else nullcontext(registration_session)
        )
        with context as session:
            replay = replay_registration(session)
            if replay is not None:
                audit_success(session, replay.status_code)
                return replay.status_code, replay.response
            if kind == "set":
                if data.get("uri") or not name:
                    raise ValueError("A set requires a name and explicitly selected member EUIDs")
                euids = data.get("member_euids", [])
                if not isinstance(euids, list) or any(not isinstance(euid, str) for euid in euids):
                    raise ValueError("member_euids must be a list of Object or Prefix EUIDs")
                members = [self._registry_record(session, euid) for euid in dict.fromkeys(euids)]
                if any(member.type != "artifact" for member in members):
                    raise ValueError(
                        "Sets can contain objects and prefixes; nested sets are not supported"
                    )
                record = self.backend.create_instance(
                    session,
                    template_code=ARTIFACT_SET_TEMPLATE,
                    name=name,
                    json_addl={
                        "artifact_set_type": "artifact_set",
                        "label": name,
                        "description": data.get("description"),
                        "metadata": metadata,
                        "created_at": utc_now_iso(),
                    },
                )
                for member in members:
                    self.backend.create_lineage(
                        session,
                        parent=record,
                        child=member,
                        relationship_type="artifact_set_member",
                    )
                code = 201
            else:
                if payload["storage_backend"] == "s3":
                    self.require_storage_access(
                        payload["bucket"], payload["key"], action="metadata", session=session
                    )
                uri = payload["storage_uri"]
                lock_key = int.from_bytes(
                    sha256((uri + "\0" + str(data.get("version_id") or "")).encode()).digest()[:8],
                    "big",
                    signed=True,
                )
                session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
                existing = (
                    self._registry_query(session, scopes=("artifact",), authorize=False)
                    .filter(
                        generic_instance.json_addl["storage_uri"].astext == uri,
                        generic_instance.json_addl["storage_kind"].astext == kind,
                        generic_instance.json_addl["namespace"].astext == data.get("namespace"),
                        func.coalesce(generic_instance.json_addl["version_id"].astext, "")
                        == str(data.get("version_id") or ""),
                    )
                    .order_by(generic_instance.created_dt, generic_instance.euid)
                    .all()
                )
                for match in existing:
                    require_record(self.backend, session, match, "metadata")
                if len(existing) > 1:
                    raise HTTPException(
                        409,
                        "Multiple registered identities share this coordinate. Reconcile them in Dewey.",
                    )
                if payload["storage_backend"] == "local":
                    inspected_payload = payload
                elif inspected_payload is not None:
                    self._revalidate_multiqc_inspection(
                        session, payload, inspected_payload, observations
                    )
                if existing:
                    record, code = existing[0], 200
                    from dewey_service.file_versions import link_file_version

                    link_file_version(self, session, record)
                    prepared = (
                        inspected_payload
                        if inspected_payload is not None
                        else self._prepare_multiqc_payload(session, payload)
                    )
                    if prepared.get("report_bundle") != normalize_instance_payload(record).get(
                        "report_bundle"
                    ):
                        require_record(self.backend, session, record, "edit")
                        self.backend.update_instance_json(
                            session, record, {"report_bundle": prepared.get("report_bundle")}
                        )
                else:
                    code, result = self._upsert_artifact_record(
                        session,
                        payload=inspected_payload if inspected_payload is not None else payload,
                        created_at=utc_now_iso(),
                        inspect_report=inspected_payload is None,
                    )
                    if (
                        receipt_only
                        and code == 201
                        and kind == "prefix"
                        and payload["storage_backend"] == "s3"
                    ):
                        record = self._created_prefix_for_receipt(session, result)
                    else:
                        record = self._registry_record(session, result["artifact_euid"])
            body = self._registry_write_response(session, record, receipt_only=receipt_only)
            self._store_idempotency(
                session,
                operation="registry.register",
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
                status_code=code,
                response=body,
            )
            audit_success(session, code)
            return code, body

    def _registry_query(self, session, *, scopes=("artifact", "artifact_set"), authorize=True):
        codes = {
            "artifact": ARTIFACT_TEMPLATE,
            "artifact_set": ARTIFACT_SET_TEMPLATE,
            "share": SHARE_TEMPLATE,
        }
        if not scopes or set(scopes) - set(codes):
            raise ValueError("Invalid registry scopes")
        templates = [
            self.backend.templates.get_template(
                session, codes[s], domain_code=self.backend.domain_code
            )
            for s in scopes
        ]
        if any(t is None for t in templates):
            raise RuntimeError("Required registry templates are missing")
        query = session.query(generic_instance).filter(
            generic_instance.template_uid.in_([t.uid for t in templates]),
            generic_instance.type.in_(scopes),
            generic_instance.is_deleted.is_(False),
        )
        from dewey_service.registry_access import current_principal

        actor = current_principal()
        if actor is not None and actor.registry_tenant is not None:
            query = query.filter(generic_instance.tenant_id == actor.registry_tenant)
        return (
            query.filter(
                generic_instance.bstatus != "archived",
                visibility_clause(session, generic_instance, types=scopes),
            )
            if authorize
            else query
        )

    def _created_prefix_for_receipt(self, session, artifact):
        # The insert and receipt share this transaction. Use the coordinates
        # returned by the persisted artifact. Prefix metadata always requires
        # native record visibility, including inherited restrictions.
        key = artifact["key"]
        target = self._registry_query(session, authorize=False).filter(
            generic_instance.euid == artifact["artifact_euid"],
            generic_instance.bstatus != "archived",
        )
        for record, allowed in self._storage_record_access_batch(
            session, target, "metadata", exact_target_key=key
        ):
            if allowed:
                return record
        raise DeweyNotFoundError("Dewey record not found or not visible")

    def _authorize_receipt_records(self, session, record_ids):
        from itertools import batched

        directly_visible = (
            self._registry_query(session, authorize=False)
            .with_entities(generic_instance.euid)
            .filter(
                generic_instance.bstatus != "archived",
                record_clause(session, generic_instance, "metadata", batch_ancestors=True),
            )
        )
        for batch in batched(record_ids, 500):
            seen = {row[0] for row in directly_visible.filter(generic_instance.euid.in_(batch))}
            for euid in batch:
                if euid not in seen:
                    self._registry_record(session, euid)

    def _registry_record(self, session, euid: str, *, action="metadata", lock=False):
        query = self._registry_query(session, authorize=False).filter(
            generic_instance.euid == euid,
            generic_instance.bstatus != "archived",
            record_clause(session, generic_instance, action),
        )
        record = (query.with_for_update() if lock else query).first()
        if record is None and action in {"metadata", "download"}:
            candidate = (
                self._registry_query(session, scopes=("artifact",), authorize=False)
                .filter(generic_instance.euid == euid, generic_instance.bstatus != "archived")
                .first()
            )
            if candidate is not None:
                data = normalize_instance_payload(candidate)
                if data.get(session_records.MARKER):
                    # The protected record is invisible until Login admits this exact
                    # request. It can never be authorized by a share or an alias.
                    session_records.require_permission(principal())
                    require_record(self.backend, session, candidate, action)
                    return candidate
                # Prefix/set metadata contains broad membership. Recipients use the filtered share browser.
                if data.get("storage_backend") == "s3" and data.get("storage_kind") == "object":
                    authorization = self.authorize_shared_storage(
                        data["bucket"],
                        data["key"],
                        action="metadata" if action == "metadata" else "gateway",
                    )
                    if data.get("version_id") != authorization.get("version_id"):
                        raise HTTPException(403, "Alias version differs from the shared target")
                    record = candidate
        if record is None:
            raise DeweyNotFoundError("Dewey record not found or not visible")
        return record

    def _registry_policy(self, session, record):
        rows = self.backend.list_children(
            session, parent=record, relationship_type="registry_policy"
        )
        if len(rows) != 1:
            raise RuntimeError(
                f"Record {record.euid} requires exactly one initialized registry policy"
            )
        return rows[0]

    def _registry_write_response(self, session, record, *, receipt_only):
        if not receipt_only:
            return self._registry_payload(session, record)
        data = normalize_instance_payload(record)
        # Native idempotency replay uses the typed identity to check current
        # record visibility before returning any historical receipt metadata.
        typed_identity = "artifact_set_euid" if record.type == "artifact_set" else "artifact_euid"
        return {
            "euid": record.euid,
            typed_identity: record.euid,
            "euid_spec_version": binding_spec_version(record.euid_spec_version),
            "tenant_id": str(record.tenant_id) if record.tenant_id else None,
            "kind": "set" if record.type == "artifact_set" else data["storage_kind"],
            "dewey_path": f"/records/{record.euid}",
            "storage_uri": data.get("storage_uri"),
            "metadata": dict(data.get("metadata") or {}),
        }

    def _registry_payload(self, session, record, *, details=True, summary=False):
        if summary:
            data = normalize_instance_payload(record)
            value = {
                key: data[key]
                for key in (
                    "storage_kind",
                    "storage_uri",
                    "storage_backend",
                    "storage_class",
                    "version_id",
                    "namespace",
                    "key",
                    "size",
                    "content_type",
                    "artifact_type",
                    "producer_system",
                    "created_at",
                    "original_filename",
                    "label",
                )
                if key in data
            }
            kind = "set" if record.type == "artifact_set" else data["storage_kind"]
            value["created_at"] = data.get("created_at") or record.created_dt.isoformat()
        elif record.type == "artifact":
            value = self._artifact_response(record)
            kind = value["storage_kind"]
        elif record.type == "artifact_set":
            value = self._artifact_set_response(session, record)
            kind = "set"
        elif record.type == "share":
            value = self._share_response(record)
            kind = "share"
        else:
            raise ValueError("Unsupported registry record")
        if (
            record.type == "artifact"
            and normalize_instance_payload(record).get("report_bundle") is not None
        ):
            value["report_bundle"] = normalize_instance_payload(record)["report_bundle"]
        value.update(
            {
                "euid": record.euid,
                "kind": kind,
                "euid_spec_version": binding_spec_version(record.euid_spec_version),
                "tenant_id": str(record.tenant_id) if record.tenant_id else None,
                "record_type": record.type,
                "source_kind": f"dewey.{record.type}",
                "name": record.name,
                "modified_at": record.modified_dt.isoformat() if record.modified_dt else None,
                "status": record.bstatus if record.type != "share" else value["status"],
                "dewey_path": f"/records/{record.euid}",
                "description": normalize_instance_payload(record).get("description"),
            }
        )
        if details and record.type in {"artifact", "artifact_set"}:
            actions = ("metadata", "download", "edit", "share")
            allowed = (
                session.query(
                    *(record_clause(session, generic_instance, action) for action in actions)
                )
                .select_from(generic_instance)
                .filter(generic_instance.uid == record.uid)
                .one()
            )
            capabilities = dict(zip(actions, map(bool, allowed)))
            value["capabilities"] = capabilities
            policy = normalize_instance_payload(self._registry_policy(session, record))
            value["owner"] = policy.get("owner_email") or policy["owner_subject"]
            actor = principal()
            restricted = normalize_instance_payload(record).get(session_records.MARKER)
            if restricted:
                value["custody_policy"] = session_records.POLICY
            capabilities["owner"] = (
                not restricted
                and actor.writable
                and (
                    actor.admin
                    or policy["owner_subject"] == actor.subject
                    or bool(actor.email and policy.get("owner_email") == actor.email)
                )
            )
            if capabilities["edit"] or capabilities["share"]:
                value["permissions"] = {
                    k: policy[k] for k in ("metadata", "download", "edit_users", "share_users")
                }
            value["links"] = {
                "self": f"/api/v1/records/{record.euid}",
                "contents": f"/api/v1/records/{record.euid}/contents",
                "access": f"/api/v1/records/{record.euid}/access",
                "share": f"/api/v1/records/{record.euid}/shares",
                "web": value["dewey_path"],
            }
            if not summary:
                operations = (
                    session.query(generic_instance)
                    .join(
                        generic_instance_lineage,
                        generic_instance_lineage.child_instance_uid == generic_instance.uid,
                    )
                    .filter(
                        generic_instance_lineage.parent_instance_uid == record.uid,
                        generic_instance_lineage.relationship_type == "has_storage_operation",
                        generic_instance_lineage.is_deleted.is_(False),
                        generic_instance.is_deleted.is_(False),
                    )
                    .order_by(generic_instance.created_dt.desc())
                    .limit(50)
                    .all()
                )
                value["activity"] = [
                    {
                        "euid": op.euid,
                        **{
                            key: normalize_instance_payload(op).get(key)
                            for key in ("operation", "created_at", "status")
                        },
                    }
                    for op in operations
                ]
        return value

    def resolve_registry(self, euid: str, *, projection="full"):
        if projection not in {"full", "summary"}:
            raise ValueError("Record projection must be full or summary")
        with self.backend.session_scope(commit=False) as session:
            record = self._registry_record(session, euid)
            item = self._registry_payload(session, record, summary=projection == "summary")
            fsx_access.include_access_decisions(session, [record], [item])
            return item

    def registry_section(self, euid, section, *, page=1, limit=25):
        if section not in {"metadata", "activity", "members"}:
            raise ValueError("Unknown record section")
        with self.backend.session_scope(commit=False) as session:
            record = self._registry_record(session, euid)
            if section == "metadata":
                data = normalize_instance_payload(record)
                return {"euid": euid, "metadata": data.get("metadata", {})}
            relation = "artifact_set_member" if section == "members" else "has_storage_operation"
            if section == "members" and record.type != "artifact_set":
                raise ValueError("Only sets have members")
            query = (
                session.query(generic_instance)
                .join(
                    generic_instance_lineage,
                    generic_instance_lineage.child_instance_uid == generic_instance.uid,
                )
                .filter(
                    generic_instance_lineage.parent_instance_uid == record.uid,
                    generic_instance_lineage.relationship_type == relation,
                    generic_instance_lineage.is_deleted.is_(False),
                    generic_instance.is_deleted.is_(False),
                )
            )
            if section == "members":
                query = query.filter(
                    generic_instance.type == "artifact", record_clause(session, generic_instance)
                )
            rows = (
                query.distinct()
                .order_by(generic_instance.created_dt.desc(), generic_instance.euid)
                .offset((page - 1) * limit)
                .limit(limit + 1)
                .all()
            )
            more = len(rows) > limit
            if section == "members":
                items = self._registry_summary_items(session, rows[:limit])
            else:
                items = [
                    {
                        "euid": op.euid,
                        **{
                            key: normalize_instance_payload(op).get(key)
                            for key in ("operation", "created_at", "status")
                        },
                    }
                    for op in rows[:limit]
                ]
            return {"items": items, "page": page, "has_more": more}

    def _registry_summary_items(self, session, records):
        """Project the visible page without hydrating set members or external detail."""
        set_uids = [record.uid for record in records if record.type == "artifact_set"]
        member_counts = dict.fromkeys(set_uids, 0)
        if set_uids:
            counts = (
                session.query(
                    generic_instance_lineage.parent_instance_uid,
                    func.count(func.distinct(generic_instance.uid)),
                )
                .select_from(generic_instance_lineage)
                .join(
                    generic_instance,
                    generic_instance_lineage.child_instance_uid == generic_instance.uid,
                )
                .filter(
                    generic_instance_lineage.parent_instance_uid.in_(set_uids),
                    generic_instance.type == "artifact",
                    generic_instance_lineage.relationship_type == "artifact_set_member",
                    generic_instance_lineage.is_deleted.is_(False),
                    generic_instance.is_deleted.is_(False),
                    visibility_clause(session, generic_instance, types=("artifact",)),
                )
                .group_by(generic_instance_lineage.parent_instance_uid)
                .all()
            )
            member_counts.update(counts)
        fields = (
            "euid",
            "euid_spec_version",
            "tenant_id",
            "kind",
            "record_type",
            "source_kind",
            "name",
            "label",
            "original_filename",
            "producer_system",
            "created_at",
            "modified_at",
            "status",
            "dewey_path",
            "member_count",
            "audience",
            "allowed_users",
            "allowed_domains",
            "allowed_groups",
            "expires_at",
            "owner_email",
            "last_accessed_at",
        )
        items = []
        for record in records:
            payload = normalize_instance_payload(record)
            created_at = payload.get("created_at")
            if not created_at and record.created_dt is not None:
                created_at = record.created_dt.isoformat()
            if not isinstance(created_at, str) or not created_at.strip():
                raise RuntimeError(f"Record {record.euid} has no recorded creation timestamp")
            if record.type == "artifact_set":
                value = {
                    "euid": record.euid,
                    "euid_spec_version": binding_spec_version(record.euid_spec_version),
                    "tenant_id": str(record.tenant_id) if record.tenant_id else None,
                    "kind": "set",
                    "record_type": record.type,
                    "source_kind": "dewey.artifact_set",
                    "name": record.name,
                    "label": payload.get("label"),
                    "status": record.bstatus,
                    "created_at": created_at,
                    "modified_at": record.modified_dt.isoformat() if record.modified_dt else None,
                    "dewey_path": f"/records/{record.euid}",
                    "member_count": member_counts[record.uid],
                }
            else:
                value = self._registry_payload(session, record, details=False)
                value["created_at"] = created_at
            item = {key: value[key] for key in fields if key in value}
            if record.type in {"artifact", "artifact_set"}:
                metadata = payload.get("metadata")
                if isinstance(metadata, dict):
                    for key in ("run_started_at", "run_finished_at", "run_status"):
                        if isinstance(metadata.get(key), str):
                            item[key] = metadata[key]
            items.append(item)
        return items

    def share_registry(self, euid, data, *, idempotency_key):
        allowed = {
            "name",
            "purpose",
            "audience",
            "allowed_users",
            "allowed_domains",
            "expires_at",
            "lifetime_days",
            "grants",
            "include_patterns",
            "exclude_patterns",
            "denied_emails",
            "delivery_modes",
            "content_mode",
            "read_mode",
            "report_entrypoint",
            "report_bundle_root",
        }
        if set(data) - allowed or data.get("audience", "recipients") not in {
            "recipients",
            "public_registered",
        }:
            raise ValueError("Choose recipients or public_registered with registered access")
        self._require_sharing()
        with self.backend.session_scope(commit=False) as session:
            target = self._registry_record(session, euid, action="share")
            kind = (
                "artifact_set"
                if target.type == "artifact_set"
                else "artifact_" + normalize_instance_payload(target)["storage_kind"]
            )
        args = {k: v for k, v in data.items() if k != "lifetime_days"}
        if "expires_at" in data and "lifetime_days" in data:
            raise ValueError("Supply expires_at or lifetime_days, not both")
        if "lifetime_days" in data:
            days = data["lifetime_days"]
            if days is None:
                args["expires_at"] = None
            else:
                if type(days) is not int or days < 1:
                    raise ValueError("Invalid share lifetime")
                try:
                    args["expires_at"] = (
                        datetime.now(timezone.utc) + timedelta(days=days)
                    ).isoformat()
                except OverflowError as exc:
                    raise ValueError("Share lifetime exceeds the supported calendar") from exc
        return self.create_share(
            target_kind=kind, target_euid=euid, idempotency_key=idempotency_key, **args
        )

    def registry_share_detail(self, euid):
        return self.get_share(euid)

    def _registry_share_manager(self, session, share):
        actor = principal()
        data = normalize_instance_payload(share)
        from dewey_service.share_context import current_share_audit_context

        if current_share_audit_context().get("public_recipient") or actor.recipient_only:
            return False
        if not actor.service and (not actor.email_verified or not is_staff_email(actor.email)):
            return False
        from dewey_service.qeo_source import current_target

        target = current_target()
        if target:
            members = self._share_members(session, share)
            if len(members) == 1 and members[0].euid == target:
                return True
        if (
            actor.admin
            or data.get("owner_subject") == actor.subject
            or actor.email
            and data.get("owner_email") == actor.email
        ):
            return True
        return False

    def invite_registry_recipient(self, euid: str, email: str):
        self._require_sharing()
        import os
        from urllib.parse import urlsplit

        import requests

        from dewey_service.settings import get_settings

        settings = get_settings()
        email = str(email).strip().lower()
        if email.count("@") != 1 or any(c.isspace() for c in email) or not principal().writable:
            raise ValueError("An explicit recipient email and write access are required")
        endpoint = os.environ.get("DAYLILY_AUTH_BROKER_SHARE_RECIPIENT_PREPARE_URL", "")
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or not settings.external_broker_service_token
        ):
            raise HTTPException(503, "Registered Dewey broker invitation configuration is required")
        with self.backend.session_scope(commit=True) as session:
            share = self.backend.find_by_euid(session, template_code=SHARE_TEMPLATE, euid=euid)
            if share is None or not self._registry_share_manager(session, share):
                raise HTTPException(403, "Share management permission is required")
            data = normalize_instance_payload(share)
            if data["status"] != "active" or (
                data["expires_at"] is not None
                and datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
                <= datetime.now(timezone.utc)
            ):
                raise ValueError("Only active, unexpired shares can send invitations")
            from dewey_service.services.share_policy import expiry, recipient_matches

            allowed = email not in data["denied_emails"] and (
                data["audience"] == "public_registered"
                or any(
                    normalize_instance_payload(g).get("status") == "active"
                    and normalize_instance_payload(g).get("policy_revision")
                    == data["policy_revision"]
                    and (
                        normalize_instance_payload(g)["expires_at"] is None
                        or expiry(normalize_instance_payload(g)["expires_at"])
                        > datetime.now(timezone.utc)
                    )
                    and recipient_matches(normalize_instance_payload(g), email)
                    for g in self._share_grants(session, share)
                )
            )
            if not allowed:
                raise ValueError("This email is not included in a current recipient grant")
            origin = urlsplit(settings.external_broker_callback_url)
            share_url = f"{origin.scheme}://{origin.netloc}/fetch/{euid}"
            receipt = self.backend.create_instance(
                session,
                template_code=OPERATION_TEMPLATE,
                name="Share invitation",
                json_addl={
                    "operation": "share_invitation",
                    "actor": principal().subject,
                    "created_at": utc_now_iso(),
                    "status": "sending",
                    "recipient_email": email,
                },
            )
            self.backend.create_lineage(
                session, parent=share, child=receipt, relationship_type="has_storage_operation"
            )
            operation_euid = receipt.euid
        state = "uncertain"
        try:
            response = requests.post(
                endpoint,
                json={
                    "recipient_email": email,
                    "share_ref_euid": euid,
                    "share_url": share_url,
                    "expires_at": data["expires_at"],
                },
                headers={
                    "Authorization": "Bearer " + settings.external_broker_service_token,
                    "x-daylily-service-id": "dewey",
                },
                timeout=(10, 30),
                allow_redirects=False,
                verify=settings.external_broker_ca_bundle or True,
            )
            if 400 <= response.status_code < 500:
                state = "failed"
            result = response.json()
            delivery = result.get("invite_email", {}) if isinstance(result, dict) else {}
            if 200 <= response.status_code < 300 and delivery.get("status") == "accepted":
                state = "accepted"
            elif delivery.get("status") in {"failed", "uncertain"}:
                state = delivery["status"]
            elif 400 <= response.status_code < 500:
                state = "failed"
        except (requests.RequestException, ValueError, AttributeError):
            pass
        with self.backend.session_scope(commit=True) as session:
            row, _ = self._storage_operation(session, operation_euid, lock=True)
            self.backend.update_instance_json(
                session, row, {"status": state, "completed_at": utc_now_iso()}
            )
        if state != "accepted":
            raise HTTPException(
                502,
                f"Invitation was not confirmed; inspect operation {operation_euid} before retrying",
            )
        return {"share_euid": euid, "operation_euid": operation_euid, "status": state}

    def update_registry(self, euid: str, changes: dict[str, Any], *, receipt_only=False):
        if not changes or set(changes) - {
            "name",
            "description",
            "metadata",
            "metadata_updates",
            "add_tags",
        }:
            raise ValueError(
                "Editable fields are name, description, metadata, metadata_updates and add_tags"
            )
        if "metadata" in changes and not isinstance(changes["metadata"], dict):
            raise ValueError("metadata must be a JSON object")
        merge_metadata = "metadata_updates" in changes or "add_tags" in changes
        if merge_metadata and "metadata" in changes:
            raise ValueError("Choose either full metadata replacement or metadata_updates/add_tags")
        with self.backend.session_scope(commit=True) as session:
            record = self._registry_record(session, euid, action="edit", lock=True)
            updates = {k: v for k, v in changes.items() if k in {"metadata", "description"}}
            if merge_metadata:
                updates["metadata"] = self._merge_registry_metadata(record, changes)
            if "metadata" in updates:
                from dewey_service.analysis_snapshot import protect_owner_metadata

                protect_owner_metadata(record, updates["metadata"])
            if "name" in changes:
                name = str(changes["name"]).strip()
                if not name:
                    raise ValueError("name cannot be empty")
                self.backend.update_persisted_fields(session, record, {"name": name})
                updates["label" if record.type == "artifact_set" else "original_filename"] = name
            self.backend.update_instance_json(session, record, updates)
            self._registry_event(session, record, "metadata_updated")
            return self._registry_write_response(session, record, receipt_only=receipt_only)

    @staticmethod
    def _merge_registry_metadata(record, changes):
        existing = normalize_instance_payload(record).get("metadata", {})
        fields = changes.get("metadata_updates", {})
        if not isinstance(existing, dict) or not isinstance(fields, dict):
            raise ValueError("Existing metadata and metadata_updates must be JSON objects")
        if "tags" in fields:
            raise ValueError("Use add_tags to preserve existing tags")
        merged = {**existing, **fields}
        if "add_tags" in changes:
            current = existing.get("tags", [])
            added = changes["add_tags"]
            if not isinstance(current, list) or not isinstance(added, list):
                raise ValueError("Existing tags and add_tags must be arrays")
            if not all(isinstance(tag, str) for tag in current):
                raise ValueError("Existing tags must be strings")
            if not all(isinstance(tag, str) and tag.strip() for tag in added):
                raise ValueError("add_tags must contain nonempty strings")
            existing_tags = set(current)
            new_tags = [tag for tag in dict.fromkeys(added) if tag not in existing_tags]
            merged["tags"] = [*current, *new_tags]
        return merged

    def update_fsx_access(self, euid: str, requirement: fsx_access.FSxRequirement | None):
        if requirement not in {None, "immediate", "restore_allowed"}:
            raise ValueError("requirement must be immediate, restore_allowed or null")
        with self.backend.session_scope(commit=True) as session:
            record = self._registry_record(session, euid, action="edit", lock=True)
            data = normalize_instance_payload(record)
            if (
                record.type != "artifact"
                or data.get("storage_backend") != "s3"
                or data.get("storage_kind") not in {"object", "prefix"}
            ):
                raise ValueError(
                    "FSx access requirements apply to S3 object and prefix registrations"
                )
            previous = data.get(fsx_access.REQUIREMENT_FIELD)
            if previous != requirement:
                self.backend.update_instance_json(
                    session, record, {fsx_access.REQUIREMENT_FIELD: requirement}
                )
                self._registry_event(
                    session,
                    record,
                    "fsx_access_updated",
                    details={
                        "previous_requirement": previous,
                        "requirement": requirement,
                    },
                )
            item = {"euid": euid}
            fsx_access.include_access_decisions(session, [record], [item])
            return item

    def archive_registry(self, euid: str):
        reject_deletion()

    def update_registry_permissions(self, euid: str, changes: dict[str, Any]):
        normalized = validate_policy(changes)
        with self.backend.session_scope(commit=True) as session:
            record = self._registry_record(session, euid, action="share", lock=True)
            policy = self._registry_policy(session, record)
            self.backend.update_instance_json(
                session,
                policy,
                {
                    **normalized,
                    "explicit_restriction": True,
                    "changed_by": principal().subject,
                    "changed_at": utc_now_iso(),
                },
            )
            self._registry_event(session, record, "permissions_updated")
            return self._registry_payload(session, record)

    def transfer_registry_owner(self, euid: str, email: str):
        email = str(email).strip().lower()
        if email.count("@") != 1 or not all(email.split("@")) or any(c.isspace() for c in email):
            raise ValueError("An explicit owner email is required")
        actor = principal()
        if not actor.writable:
            raise HTTPException(403, "Ownership changes require write access")
        with self.backend.session_scope(commit=True) as session:
            record = self._registry_record(session, euid, lock=True)
            if normalize_instance_payload(record).get(session_records.MARKER):
                raise HTTPException(403, "Session record ownership is fixed")
            policy = self._registry_policy(session, record)
            prior = normalize_instance_payload(policy)
            if not (
                actor.admin
                or prior["owner_subject"] == actor.subject
                or actor.email
                and prior.get("owner_email") == actor.email
            ):
                raise HTTPException(
                    403, "Only the owner or an administrator may transfer ownership"
                )
            self.backend.update_instance_json(
                session,
                policy,
                {
                    "owner_subject": "email:" + email,
                    "owner_email": email,
                    "changed_by": actor.subject,
                    "changed_at": utc_now_iso(),
                },
            )
            self._registry_event(session, record, "ownership_transferred")
            return {"euid": euid, "owner": email, "changed_by": actor.subject}

    def search_registry(self, request: dict[str, Any] | None, *, counts_only=False):
        from time import perf_counter

        started = perf_counter()
        data = dict(request or {})
        include_totals = data.get("include_totals", True)
        if type(include_totals) is not bool:
            raise ValueError("include_totals must be a boolean")
        projection = data.get("projection", "full")
        if projection not in ("full", "summary"):
            raise ValueError("Registry projection must be full or summary")
        scopes = data.get("scopes")
        if scopes is None:
            scopes = ["artifact", "artifact_set"]
        self._validate_property_filters(data.get("property_filters"))
        page = max(1, int(data.get("page") or 1))
        page_size = max(1, min(int(data.get("page_size") or 25), self.search_export_max_rows))
        sort = data.get("sort_field", "created_at")
        direction = data.get("sort_dir", "desc")
        columns = {
            "created_at": generic_instance.created_dt,
            "modified_at": generic_instance.modified_dt,
            "name": generic_instance.name,
            "euid": generic_instance.euid,
        }
        if sort not in columns or direction not in {"asc", "desc"}:
            raise ValueError("Invalid registry sort")
        property_filters = data.get("property_filters") or []
        include_fsx = data.get("include_fsx_access", False)
        if type(include_fsx) is not bool:
            raise ValueError("include_fsx_access must be a boolean")
        include_fsx = include_fsx or any(
            str(rule["path"]).strip() in fsx_access.SEARCH_PATHS for rule in property_filters
        )
        study_query = bool(
            set(scopes) <= {"artifact", "artifact_set"}
            and any(str(rule["path"]).strip() in STUDY_SEARCH_PATHS for rule in property_filters)
        )
        with self.backend.session_scope(commit=False) as session:
            query = self._registry_query(session, scopes=scopes, authorize=not study_query)
            if data.get("owner") or data.get("owned_by_me"):
                from dewey_service.registry_access import owner_clause

                policy = aliased(generic_instance)
                policy_edge = aliased(generic_instance_lineage)
                criterion = (
                    owner_clause(policy.json_addl, principal())
                    if data.get("owned_by_me")
                    else or_(
                        policy.json_addl["owner_email"].astext == str(data["owner"]).lower(),
                        policy.json_addl["owner_subject"].astext == str(data["owner"]),
                    )
                )
                query = query.filter(
                    exists(
                        select(literal(1))
                        .select_from(policy_edge)
                        .join(policy, policy.uid == policy_edge.child_instance_uid)
                        .where(
                            policy_edge.parent_instance_uid == generic_instance.uid,
                            policy_edge.relationship_type == "registry_policy",
                            policy_edge.is_deleted.is_(False),
                            policy.is_deleted.is_(False),
                            criterion,
                        )
                    ).correlate(generic_instance)
                )
            needle = str(data.get("q") or "").strip()
            if needle:
                external = aliased(generic_instance)
                relation_edge = aliased(generic_instance_lineage)
                external_edge = aliased(generic_instance_lineage)
                external_match = exists(
                    select(literal(1))
                    .select_from(relation_edge)
                    .join(
                        external_edge,
                        external_edge.child_instance_uid == relation_edge.child_instance_uid,
                    )
                    .join(external, external.uid == external_edge.parent_instance_uid)
                    .where(
                        relation_edge.parent_instance_uid == generic_instance.uid,
                        relation_edge.relationship_type == "has_external_relation",
                        external_edge.relationship_type == "is_external_relation_for",
                        relation_edge.is_deleted.is_(False),
                        external_edge.is_deleted.is_(False),
                        external.is_deleted.is_(False),
                        func.lower(cast(external.json_addl, String)).contains(
                            needle.lower(), autoescape=True
                        ),
                    )
                ).correlate(generic_instance)
                query = query.filter(
                    or_(
                        func.lower(generic_instance.euid).contains(needle.lower(), autoescape=True),
                        func.lower(generic_instance.name).contains(needle.lower(), autoescape=True),
                        and_(
                            literal(principal().admin) | (generic_instance.type != "share"),
                            func.lower(cast(generic_instance.json_addl, String)).contains(
                                needle.lower(), autoescape=True
                            ),
                        ),
                        and_(
                            generic_instance.type == "share",
                            func.lower(generic_instance.json_addl["purpose"].astext).contains(
                                needle.lower(), autoescape=True
                            ),
                        ),
                        external_match,
                    )
                )
            for key, op in (("created_at_start", "gte"), ("created_at_end", "lte")):
                if data.get(key):
                    value = self._parse_iso8601(data[key], field_name=key)
                    query = query.filter(
                        generic_instance.created_dt >= value
                        if op == "gte"
                        else generic_instance.created_dt <= value
                    )
            for rule in property_filters:
                path = str(rule["path"]).strip()
                op = str(rule.get("op", "eq")).strip().lower()
                value = rule.get("value")
                if (
                    "share" in scopes
                    and not principal().admin
                    and path
                    not in {
                        "euid",
                        "share_euid",
                        "name",
                        "record_type",
                        "status",
                        "created_at",
                        "expires_at",
                        "audience",
                        "owner_email",
                    }
                ):
                    raise ValueError("This share filter is restricted to administrators")
                direct = {
                    "euid": generic_instance.euid,
                    "artifact_euid": generic_instance.euid,
                    "artifact_set_euid": generic_instance.euid,
                    "share_euid": generic_instance.euid,
                    "name": generic_instance.name,
                    "record_type": generic_instance.type,
                }
                if path in fsx_access.SEARCH_PATHS:
                    query = query.filter(fsx_access.s3_registration(generic_instance))
                    direct[path] = fsx_access.search_column(generic_instance, path)
                if path in direct:
                    column = direct[path]
                    if op == "eq":
                        condition = column == value
                    elif op == "neq":
                        condition = column != value
                    elif op == "in":
                        condition = column.in_(value if isinstance(value, list) else [value])
                    elif op == "contains":
                        condition = func.lower(column).contains(str(value).lower(), autoescape=True)
                    elif op == "exists":
                        condition = column.is_not(None) if value is not False else column.is_(None)
                    else:
                        condition = column >= value if op == "gte" else column <= value
                else:
                    external_path = path.startswith("external_objects.")
                    if external_path:
                        path = path.removeprefix("external_objects.")
                    elif path in {
                        "title",
                        "pmid",
                        "doi",
                        "pmcid",
                        "storage_mode",
                        "fulltext_status",
                        "authors",
                        "journal",
                        "year",
                        "abstract_snippet",
                    }:
                        path = "metadata." + path
                    json_path = "$" + "".join("." + json.dumps(part) for part in path.split("."))
                    operators = {"eq": "==", "neq": "!=", "gte": ">=", "lte": "<="}
                    if op in operators:
                        expression = f"{json_path} ? (@ {operators[op]} $value)"
                    elif op == "in":
                        expression = f"{json_path} ? (@ == $value[*])"
                        value = value if isinstance(value, list) else [value]
                    elif op == "contains":
                        import re

                        expression = f'{json_path} ? (@ like_regex {json.dumps(re.escape(str(value or "")))} flag "i")'
                    else:
                        expression = json_path
                    filter_external = aliased(generic_instance) if external_path else None
                    if (
                        study_query
                        and rule["path"] in STUDY_SEARCH_PATHS
                        and op in operators
                        and isinstance(value, str)
                    ):
                        # PostgreSQL can use a JSONB GIN index for @? equality. JSON
                        # literals preserve exact string and array-member semantics.
                        predicate = f"{json_path} ? (@ {operators[op]} {json.dumps(value)})"
                        condition = generic_instance.json_addl.bool_op("@?")(
                            cast(literal(predicate), JSONPATH)
                        )
                    else:
                        condition = func.jsonb_path_exists(
                            filter_external.json_addl
                            if external_path
                            else generic_instance.json_addl,
                            cast(literal(expression), JSONPATH),
                            literal({"value": value}, type_=JSONB),
                        )
                    if external_path:
                        relation_link = aliased(generic_instance_lineage)
                        external_link = aliased(generic_instance_lineage)
                        condition = exists(
                            select(literal(1))
                            .select_from(relation_link)
                            .join(
                                external_link,
                                external_link.child_instance_uid
                                == relation_link.child_instance_uid,
                            )
                            .join(
                                filter_external,
                                filter_external.uid == external_link.parent_instance_uid,
                            )
                            .where(
                                relation_link.parent_instance_uid == generic_instance.uid,
                                relation_link.relationship_type == "has_external_relation",
                                external_link.relationship_type == "is_external_relation_for",
                                relation_link.is_deleted.is_(False),
                                external_link.is_deleted.is_(False),
                                filter_external.is_deleted.is_(False),
                                condition,
                            )
                        ).correlate(generic_instance)
                    if op == "exists" and value is False:
                        condition = ~condition
                query = query.filter(condition)
            if study_query:
                # Resolve matching catalog IDs before the correlated per-record
                # access predicates. Both pagination and totals use authorized rows.
                candidates = query.with_entities(generic_instance.uid).cte("study_candidates")
                candidates = candidates.prefix_with("MATERIALIZED", dialect="postgresql")
                query = (
                    session.query(generic_instance)
                    .join(candidates, candidates.c.uid == generic_instance.uid)
                    .filter(
                        generic_instance.bstatus != "archived",
                        visibility_clause(
                            session, generic_instance, types=scopes, batch_ancestors=True
                        ),
                    )
                )
            facets = total = None
            if include_totals or counts_only:
                facets = {key: 0 for key in ("artifact", "artifact_set", "share")}
                for kind, count in (
                    query.with_entities(generic_instance.type, func.count())
                    .group_by(generic_instance.type)
                    .all()
                ):
                    facets[kind] = count
                total = sum(facets.values())
            if counts_only:
                return {
                    "total": total,
                    "facets": facets,
                    "timing_ms": int((perf_counter() - started) * 1000),
                }
            order = columns[sort].asc() if direction == "asc" else columns[sort].desc()
            records = (
                query.order_by(order, generic_instance.euid)
                .offset((page - 1) * page_size)
                .limit(page_size if include_totals else page_size + 1)
                .all()
            )
            has_more = page * page_size < total if include_totals else len(records) > page_size
            records = records[:page_size]
            if projection == "summary":
                items = self._registry_summary_items(session, records)
                if include_fsx:
                    fsx_access.include_access_decisions(session, records, items)
                return {
                    "items": items,
                    "facets": facets,
                    "total": total,
                    "page": page,
                    "page_size": page_size,
                    "has_more": has_more,
                    "projection": projection,
                    "timing_ms": int((perf_counter() - started) * 1000),
                }
            items = [self._registry_payload(session, record, details=False) for record in records]
            if include_fsx:
                fsx_access.include_access_decisions(session, records, items)
            for item, record in zip(items, records):
                if record.type == "artifact":
                    item["external_objects"] = self._artifact_external_objects(session, record)
                    if item.get("artifact_type") == "literature":
                        from dewey_service.literature import ViewerContext

                        actor = principal()
                        item.update(
                            self._visible_literature_save_summary(
                                session,
                                record,
                                ViewerContext(
                                    subject=actor.subject, email=actor.email, groups=actor.groups
                                ),
                            )
                        )
                        metadata = item.get("metadata", {})
                        for key in (
                            "title",
                            "pmid",
                            "doi",
                            "pmcid",
                            "storage_mode",
                            "fulltext_status",
                            "authors",
                            "journal",
                            "year",
                            "abstract_snippet",
                        ):
                            item[key] = metadata.get(key)
            return {
                "items": items,
                "facets": facets,
                "total": total,
                "page": page,
                "page_size": page_size,
                "has_more": has_more,
                "timing_ms": int((perf_counter() - started) * 1000),
            }

    def issue_registry_token(
        self,
        *,
        name: str,
        lifetime_days: int = 30,
        role: str | None = None,
        recipient_only: bool = False,
    ):
        actor = principal()
        if actor.service or not actor.email or not name.strip() or not 1 <= lifetime_days <= 365:
            raise ValueError(
                "A signed-in user, token name, and lifetime of 1..365 days are required"
            )
        permitted = {"READ_ONLY"}
        if actor.writable:
            permitted.add("READ_WRITE")
        if actor.admin:
            permitted.add("ADMIN")
        if role is not None and role not in permitted:
            raise HTTPException(403, "Token role exceeds the issuing user's access")
        if not actor.email_verified or not actor.identity_grant_id:
            raise HTTPException(
                401, "Sign in through the sharing login before issuing a personal token"
            )
        from dewey_service.recipient_identity import mint_personal_identity
        from dewey_service.settings import get_settings

        binding = mint_personal_identity(
            get_settings(),
            grant_id=actor.identity_grant_id,
            revision=actor.identity_revision,
            lifetime_days=lifetime_days,
        )
        if binding["email"] != actor.email or binding["canonical_user_id"] != actor.subject:
            raise HTTPException(401, "Recipient identity changed; sign in again")
        recipient_only = recipient_only or actor.recipient_only
        roles = (
            ["READ_ONLY"] if recipient_only else ([role] if role is not None else list(actor.roles))
        )
        token = "dewey_user_" + secrets.token_urlsafe(48)
        expires = min(
            datetime.now(timezone.utc) + timedelta(days=lifetime_days),
            datetime.fromisoformat(binding["expires_at"].replace("Z", "+00:00")),
        ).isoformat()
        with self.backend.session_scope(commit=True) as session:
            row = self.backend.create_instance(
                session,
                template_code=TOKEN_TEMPLATE,
                name=name.strip(),
                json_addl={
                    "token_sha256": sha256(token.encode()).hexdigest(),
                    "subject": actor.subject,
                    "email": actor.email,
                    "roles": roles,
                    "groups": list(actor.groups),
                    "internal": actor.internal,
                    "expires_at": expires,
                    "status": "active",
                    "identity_grant_id": binding["grant_id"],
                    "identity_revision": binding["revision"],
                    "identity_expires_at": binding["expires_at"],
                    "recipient_only": recipient_only,
                },
            )
            self._registry_event(session, row, "personal_token_issued")
            return {
                "euid": row.euid,
                "token": token,
                "expires_at": expires,
                "roles": roles,
                "display_once": True,
            }

    def authenticate_registry_token(self, token: str):
        with self.backend.session_scope(commit=False) as session:
            template = self.backend.templates.get_template(
                session, TOKEN_TEMPLATE, domain_code=self.backend.domain_code
            )
            if template is None:
                raise HTTPException(503, "User token template is not installed")
            row = (
                session.query(generic_instance)
                .filter(
                    generic_instance.template_uid == template.uid,
                    generic_instance.is_deleted.is_(False),
                    generic_instance.json_addl["token_sha256"].astext
                    == sha256(token.encode()).hexdigest(),
                )
                .first()
            )
            if row is None:
                raise HTTPException(401, "Invalid Dewey user token")
            token_euid = row.euid
            data = normalize_instance_payload(row)
            if personal_token_status(data, datetime.now(timezone.utc)) != "active":
                raise HTTPException(401, "Dewey user token is revoked or expired")
        binding = {}
        if data.get("identity_grant_id"):
            from dewey_service.recipient_identity import verify_recipient_binding
            from dewey_service.settings import get_settings

            binding = verify_recipient_binding(
                get_settings(),
                grant_id=data["identity_grant_id"],
                revision=data["identity_revision"],
            )
            if binding["email"] != data["email"] or binding["canonical_user_id"] != data["subject"]:
                raise HTTPException(401, "Recipient identity changed; renew the personal token")
        recipient_only = data.get("recipient_only", False)
        return Principal(
            token_euid=token_euid,
            subject=data["subject"],
            email=data["email"],
            roles=("READ_ONLY",) if recipient_only else tuple(data["roles"]),
            groups=tuple(data["groups"]),
            internal=data["internal"],
            recipient_only=recipient_only,
            identity_grant_id=binding.get("grant_id", ""),
            identity_revision=binding.get("revision", 0),
            identity_expires_at=binding.get("expires_at", ""),
            email_verified=binding.get("email_verified") is True,
        )

    def registry_tokens(self, *, own_only: bool = False):
        actor = principal()
        with self.backend.session_scope(commit=False) as session:
            query = self.backend._template_query(session, template_code=TOKEN_TEMPLATE)
            if own_only or not actor.admin:
                query = query.filter(generic_instance.json_addl["subject"].astext == actor.subject)
            now = datetime.now(timezone.utc)
            items = []
            for row in query.order_by(generic_instance.created_dt.desc()).all():
                data = normalize_instance_payload(row)
                items.append(
                    {
                        "euid": row.euid,
                        "name": row.name,
                        "email": data["email"],
                        "status": personal_token_status(data, now),
                        "expires_at": data["expires_at"],
                    }
                )
            return items

    def revoke_registry_token(self, euid: str, *, own_only: bool = False):
        actor = principal()
        with self.backend.session_scope(commit=True) as session:
            row = self.backend.find_by_euid(
                session, template_code=TOKEN_TEMPLATE, euid=euid, for_update=True
            )
            if row is None or (
                (own_only or not actor.admin)
                and normalize_instance_payload(row)["subject"] != actor.subject
            ):
                raise DeweyNotFoundError("Token not found")
            data = normalize_instance_payload(row)
            self.backend.update_instance_json(
                session,
                row,
                {
                    "status": "revoked",
                    "revoked_at": utc_now_iso(),
                    "revoked_by": actor.subject,
                    "revoked_by_email": actor.email,
                },
            )
            self._registry_event(session, row, "personal_token_revoked")
        # Local revocation takes effect even if the identity service is unavailable.
        if data.get("identity_grant_id"):
            from dewey_service.recipient_identity import revoke_recipient_identity
            from dewey_service.settings import get_settings

            revoke_recipient_identity(
                get_settings(),
                grant_id=data["identity_grant_id"],
                revision=data["identity_revision"],
            )
        return {"euid": euid, "status": "revoked"}
