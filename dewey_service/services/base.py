"""Shared helpers and public facade primitives for Dewey service mixins."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from itertools import batched
from typing import Any
from urllib.parse import quote

from daylily_tapdb.euid import binding_spec_version
from itsdangerous import URLSafeTimedSerializer

from dewey_service.literature import LiteratureUnavailableError
from dewey_service.settings import get_settings
from dewey_service.storage import S3StorageClient
from dewey_service.tapdb_backend import (
    ANOMALY_TEMPLATE,
    BOOT_TEMPLATE_DEFINITIONS,
    IDEMPOTENCY_TEMPLATE,
    TapDBBackend,
    normalize_instance_payload,
    utc_now_iso,
)


class DeweyNotFoundError(KeyError):
    """Raised when an entity is missing."""


class DeweyConflictError(RuntimeError):
    """Raised when a conflict occurs."""


@dataclass(frozen=True)
class IdempotencyReplay:
    status_code: int
    response: dict[str, Any]


class BaseDeweyService:
    """Shared state and helpers for Dewey domain mixins."""

    def __init__(
        self,
        backend: TapDBBackend,
        *,
        default_share_ttl_seconds: int = 3600,
        storage_client: S3StorageClient | None = None,
        managed_storage_bucket: str = "",
        managed_storage_prefix: str = "artifacts",
        upload_session_ttl_seconds: int = 900,
        upload_token_secret: str = "",
        search_export_max_rows: int = 1000,
        literature_adapter: Any | None = None,
        literature_allowed_domains: set[str] | None = None,
        literature_request_timeout_seconds: int = 10,
        cloudfront_signer: Any | None = None,
        requester_pays_buckets: set[str] | None = None,
        share_approved_origins: list[str] | None = None,
        share_default_signed_ttl_seconds: int = 900,
        share_max_lifetime_days: int = 3650,
    ):
        self.backend = backend
        self.default_share_ttl_seconds = max(60, int(default_share_ttl_seconds))
        self.storage = storage_client
        self.managed_storage_bucket = str(managed_storage_bucket or "").strip()
        self.managed_storage_prefix = str(managed_storage_prefix or "artifacts").strip().strip("/")
        self.upload_session_ttl_seconds = max(60, int(upload_session_ttl_seconds))
        self.search_export_max_rows = max(100, int(search_export_max_rows))
        self.literature = literature_adapter
        self.literature_allowed_domains = {
            str(item or "").strip().lower()
            for item in (literature_allowed_domains or set())
            if str(item or "").strip()
        }
        self.literature_request_timeout_seconds = max(1, int(literature_request_timeout_seconds))
        self.cloudfront_signer = cloudfront_signer
        self.requester_pays_buckets = {
            str(item or "").strip()
            for item in (requester_pays_buckets or set())
            if str(item or "").strip()
        }
        self.share_approved_origins = [
            str(item or "").strip().rstrip("/")
            for item in (share_approved_origins or [])
            if str(item or "").strip()
        ]
        self.share_default_signed_ttl_seconds = max(60, int(share_default_signed_ttl_seconds))
        self.share_max_lifetime_days = max(1, int(share_max_lifetime_days))
        self._upload_serializer = URLSafeTimedSerializer(
            str(upload_token_secret or "dewey-upload-secret"),
            salt="dewey-upload-session-v1",
        )

    def verify_existing(self) -> None:
        with self.backend.session_scope(commit=False) as session:
            self.backend.ensure_templates(session, BOOT_TEMPLATE_DEFINITIONS)

    @staticmethod
    def _fingerprint(payload: dict[str, Any]) -> str:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _normalize_storage(
        *,
        storage_backend: str,
        bucket: str,
        key: str,
        version_id: str | None,
    ) -> tuple[str, str, str, str | None, str]:
        backend = str(storage_backend or "s3").strip().lower() or "s3"
        bucket_value = str(bucket or "").strip()
        key_value = str(key or "")
        version_value = str(version_id or "").strip() or None
        if not bucket_value:
            raise ValueError("bucket is required")
        if not key_value:
            raise ValueError("key is required")
        storage_uri = f"{backend}://{bucket_value}/{key_value}"
        return backend, bucket_value, key_value, version_value, storage_uri

    def _require_storage(self) -> S3StorageClient:
        if self.storage is None:
            raise RuntimeError("Storage operations are not configured for Dewey")
        from dewey_service import atlas_manifests, atlas_session_records

        self.storage.private_manifest_location = (
            self.managed_storage_bucket,
            atlas_manifests.prefix(self),
        )
        self.storage.private_session_record_location = (
            self.managed_storage_bucket,
            atlas_session_records.prefix(self),
        )
        self.storage.authorization = self.require_storage_access
        return self.storage

    def _require_literature(self):
        if self.literature is None:
            raise LiteratureUnavailableError(
                "Literature endpoints require metapub to be installed from the forked source repo."
            )
        return self.literature

    @staticmethod
    def _safe_filename(value: str | None) -> str:
        candidate = str(value or "").strip()
        if not candidate:
            raise ValueError("artifact filename is required")
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", candidate).strip("-.")
        if not cleaned:
            raise ValueError(f"artifact filename {value!r} has no safe characters")
        return cleaned

    def list_anomalies(self, *, limit: int = 200) -> list[dict[str, Any]]:
        items, _ = self.anomaly_inventory(limit=limit)
        return items

    def anomaly_inventory(self, *, limit: int) -> tuple[list[dict[str, Any]], bool]:
        """Return a bounded page and whether more authorized rows remain."""
        limit = max(1, min(limit, 2000))
        with self.backend.session_scope(commit=False) as session:
            rows = self.backend.list_by_template(
                session,
                template_code=ANOMALY_TEMPLATE,
                limit=limit + 1,
            )
            payloads = [self._anomaly_response(item) for item in rows[:limit]]
            severity_rank = {
                "critical": 0,
                "high": 1,
                "medium": 2,
                "low": 3,
                "info": 4,
            }
            payloads.sort(
                key=lambda item: (
                    severity_rank.get(str(item.get("severity") or "").lower(), 99),
                    str(item.get("title") or ""),
                    str(item.get("anomaly_id") or ""),
                )
            )
            return payloads, len(rows) > limit

    def get_anomaly(self, anomaly_id: str) -> dict[str, Any]:
        clean_id = str(anomaly_id or "").strip()
        with self.backend.session_scope(commit=False) as session:
            anomaly = self.backend.find_by_euid(
                session,
                template_code=ANOMALY_TEMPLATE,
                euid=clean_id,
            )
            if anomaly is None:
                raise DeweyNotFoundError(f"Anomaly not found: {anomaly_id}")
            return self._anomaly_response(anomaly)

    @staticmethod
    def _parse_iso8601(value: str | None, *, field_name: str) -> datetime:
        clean = str(value or "").strip()
        if not clean:
            raise ValueError(f"{field_name} is required")
        try:
            parsed = datetime.fromisoformat(clean.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{field_name} must be ISO8601") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def _artifact_identity_key(self, payload: dict[str, Any]) -> str:
        checksum_value = ""
        checksums = payload.get("checksums") or {}
        if isinstance(checksums, dict):
            checksum_value = str(checksums.get("sha256") or checksums.get("md5") or "").strip()
        return ":".join(
            [
                str(payload.get("producer_system") or ""),
                str(payload.get("producer_object_euid") or ""),
                str(payload.get("artifact_type") or ""),
                str(payload.get("storage_kind") or "object"),
                str(payload.get("node_kind") or "file"),
                str(payload.get("storage_backend") or ""),
                str(payload.get("bucket") or ""),
                str(payload.get("key") or ""),
                str(payload.get("version_id") or ""),
                checksum_value,
            ]
        )

    def _artifact_storage_console_url(self, payload: dict[str, Any]) -> str | None:
        if str(payload.get("storage_backend") or "").strip().lower() != "s3":
            return None
        bucket = str(payload.get("bucket") or "").strip()
        key = str(payload.get("key") or "").strip()
        if not bucket or not key:
            return None
        return (
            "https://s3.console.aws.amazon.com/s3/buckets/"
            f"{quote(bucket, safe='')}"
            f"?prefix={quote(key, safe='/')}&showversions=false"
        )

    def _artifact_response(self, artifact_instance) -> dict[str, Any]:
        payload = normalize_instance_payload(artifact_instance)
        storage_kind = str(payload.get("storage_kind") or "object").strip().lower() or "object"
        node_kind = "folder" if storage_kind == "prefix" else "file"
        is_terminal_raw = payload.get("is_terminal")
        is_terminal = bool(is_terminal_raw) if storage_kind == "prefix" else True
        return {
            "artifact_euid": artifact_instance.euid,
            "kind": storage_kind,
            "euid_spec_version": binding_spec_version(artifact_instance.euid_spec_version),
            "artifact_type": str(payload.get("artifact_type") or ""),
            "tenant_id": str(artifact_instance.tenant_id)
            if artifact_instance.tenant_id is not None
            else None,
            "storage_kind": storage_kind,
            "node_kind": node_kind,
            "storage_backend": str(payload.get("storage_backend") or ""),
            "bucket": str(payload.get("bucket") or ""),
            "key": str(payload.get("key") or ""),
            "version_id": payload.get("version_id"),
            "namespace": payload.get("namespace"),
            "registration_evidence": payload.get("registration_evidence", {}),
            "location_revision": int(payload.get("location_revision", 1)),
            "size": payload.get("size"),
            "checksums": dict(payload.get("checksums") or {}),
            "content_type": payload.get("content_type"),
            "original_filename": payload.get("original_filename"),
            "producer_system": payload.get("producer_system"),
            "producer_object_euid": payload.get("producer_object_euid"),
            "storage_class": payload.get("storage_class"),
            "availability_status": payload.get("availability_status"),
            "metadata": dict(payload.get("metadata") or {}),
            "storage_uri": str(payload.get("storage_uri") or ""),
            "storage_console_url": self._artifact_storage_console_url(payload),
            "source_uri": payload.get("source_uri"),
            "import_mode": payload.get("import_mode"),
            "storage_status": payload.get("storage_status"),
            "storage_verified_at": payload.get("storage_verified_at"),
            "is_terminal": is_terminal,
            "retention_mode": payload.get("retention_mode"),
            "retain_until": payload.get("retain_until"),
            "share_status": payload.get("share_status"),
            "share_last_issued_at": payload.get("share_last_issued_at"),
            "created_at": str(payload.get("created_at") or utc_now_iso()),
        }

    def _anomaly_response(self, instance) -> dict[str, Any]:
        payload = normalize_instance_payload(instance)
        environment = str(
            payload.get("environment")
            or get_settings().deployment_name
            or get_settings().environment
            or "unknown"
        )
        fingerprint = str(
            payload.get("fingerprint") or payload.get("anomaly_identity_key") or instance.euid
        )
        summary = str(payload.get("summary") or payload.get("title") or "")
        return {
            "id": instance.euid,
            "service": str(payload.get("service") or "dewey"),
            "environment": environment,
            "fingerprint": fingerprint,
            "summary": summary,
            "anomaly_id": instance.euid,
            "anomaly_identity_key": payload.get("anomaly_identity_key"),
            "category": payload.get("category"),
            "severity": payload.get("severity"),
            "status": payload.get("status"),
            "title": payload.get("title"),
            "source": payload.get("source"),
            "first_seen_at": payload.get("first_seen_at"),
            "last_seen_at": payload.get("last_seen_at"),
            "occurrence_count": int(payload.get("occurrence_count") or 0),
            "redacted_context": dict(payload.get("redacted_context") or {}),
            "recommended_action": payload.get("recommended_action"),
            "source_view_url": f"/ui/anomalies/{instance.euid}",
            "created_at": payload.get("created_at", instance.created_dt.isoformat()),
        }

    def _artifact_set_response(self, session, artifact_set_instance) -> dict[str, Any]:
        members = self.backend.list_children(
            session,
            parent=artifact_set_instance,
            relationship_type="artifact_set_member",
        )
        return self._artifact_set_response_with_members(artifact_set_instance, members)

    def _artifact_set_response_with_members(self, artifact_set_instance, members) -> dict[str, Any]:
        payload = normalize_instance_payload(artifact_set_instance)
        artifact_euids = [member.euid for member in members]
        return {
            "artifact_set_euid": artifact_set_instance.euid,
            "kind": "set",
            "euid_spec_version": binding_spec_version(artifact_set_instance.euid_spec_version),
            "tenant_id": str(artifact_set_instance.tenant_id)
            if artifact_set_instance.tenant_id
            else None,
            "artifact_set_type": str(payload.get("artifact_set_type") or ""),
            "label": payload.get("label"),
            "description": payload.get("description"),
            "metadata": dict(payload.get("metadata") or {}),
            "artifact_euids": artifact_euids,
            "member_count": len(artifact_euids),
            "members": [self._artifact_response(member) for member in members],
            "created_at": str(payload.get("created_at") or utc_now_iso()),
        }

    def _share_response(self, instance) -> dict[str, Any]:
        payload = normalize_instance_payload(instance)
        result = {
            "share_euid": instance.euid,
            "euid_spec_version": binding_spec_version(instance.euid_spec_version),
            "tenant_id": str(instance.tenant_id) if instance.tenant_id else None,
            "audience": payload.get("audience"),
            "target_kind": payload.get("target_kind"),
            "target_euid": payload.get("target_euid"),
            "targets": list(payload.get("targets") or []),
            "name": payload.get("name") or getattr(instance, "name", instance.euid),
            "purpose": payload.get("purpose"),
            "owner_email": payload.get("owner_email"),
            "allowed_users": list(payload.get("allowed_users") or []),
            "allowed_domains": list(payload.get("allowed_domains") or []),
            "allowed_groups": list(payload.get("allowed_groups") or []),
            "delivery_modes": list(payload.get("delivery_modes") or []),
            "status": payload.get("status"),
            "starts_at": payload.get("starts_at"),
            "expires_at": payload.get("expires_at"),
            "default_signed_ttl_seconds": int(payload.get("default_signed_ttl_seconds") or 0),
            "cloudfront": dict(payload.get("cloudfront") or {}),
            "member_count": int(payload.get("member_count") or 0),
            "created_at": payload.get("created_at"),
            "revoked_at": payload.get("revoked_at"),
            "revoked_by": payload.get("revoked_by"),
            "revocation_reason": payload.get("revocation_reason"),
            "last_accessed_at": payload.get("last_accessed_at"),
            "last_accessed_by": payload.get("last_accessed_by"),
            "access_count": int(payload.get("access_count") or 0),
        }
        from dewey_service.registry_access import principal

        actor = principal()
        manager = (
            actor.admin
            or payload.get("owner_subject") == actor.subject
            or bool(actor.email and payload.get("owner_email") == actor.email)
        )
        if not manager:
            with self.backend.session_scope(commit=False) as session:
                manager = self._registry_share_manager(session, instance)
        if not manager:
            for field in ("allowed_users", "allowed_domains", "allowed_groups"):
                result[field] = []
            for field in ("last_accessed_by", "revoked_by", "revocation_reason"):
                result[field] = None
            result["cloudfront"] = {}
        return result

    def _share_root_response(self, instance) -> dict[str, Any]:
        payload = normalize_instance_payload(instance)
        return {
            "share_root_euid": instance.euid,
            "root_uri": payload.get("root_uri"),
            "bucket": payload.get("bucket"),
            "prefix": payload.get("prefix"),
            "name": payload.get("name") or getattr(instance, "name", instance.euid),
            "purpose": payload.get("purpose"),
            "owner_email": payload.get("owner_email"),
            "allowed_delivery_modes": list(payload.get("allowed_delivery_modes") or []),
            "status": payload.get("status"),
            "created_at": payload.get("created_at"),
        }

    def _external_object_response(self, instance) -> dict[str, Any]:
        payload = normalize_instance_payload(instance)
        return {
            "external_object_euid": instance.euid,
            "external_system": payload.get("external_system"),
            "external_object_type": payload.get("external_object_type"),
            "external_object_id": payload.get("external_object_id"),
            "external_uri": payload.get("external_uri"),
            "metadata": dict(payload.get("metadata") or {}),
            "created_at": payload.get("created_at"),
        }

    def _idempotency_replay(
        self,
        session,
        *,
        operation: str,
        idempotency_key: str,
        fingerprint: str,
    ) -> IdempotencyReplay | None:
        from dewey_service.tapdb_backend import (
            EXTERNAL_OBJECT_RELATION_TEMPLATE,
            EXTERNAL_OBJECT_TEMPLATE,
            SHARE_TEMPLATE,
        )

        clean_key = str(idempotency_key or "").strip()
        if not clean_key:
            raise ValueError("Idempotency-Key is required")
        lookup = f"{operation}:{clean_key}"
        existing = self.backend.find_by_json_field(
            session,
            template_code=IDEMPOTENCY_TEMPLATE,
            field="idempotency_lookup_key",
            value=lookup,
        )
        if existing is None:
            return None
        payload = normalize_instance_payload(existing)
        stored_fingerprint = str(payload.get("request_fingerprint") or "")
        if stored_fingerprint != fingerprint:
            raise DeweyConflictError("Idempotency-Key reuse with different request payload")
        status_code = int(payload.get("status_code") or 200)
        response = payload.get("response")
        if not isinstance(response, dict):
            raise DeweyConflictError("Invalid stored idempotent response payload")

        # Collect each typed reference once, preserving the native alias/share
        # authorization for any artifact without direct registry visibility.
        record_ids = {}
        typed = {}
        templates = {
            "share_euid": SHARE_TEMPLATE,
            "external_object_euid": EXTERNAL_OBJECT_TEMPLATE,
            "external_object_relation_euid": EXTERNAL_OBJECT_RELATION_TEMPLATE,
        }

        def collect(value):
            if isinstance(value, list):
                for item in value:
                    collect(item)
            elif isinstance(value, dict):
                for key, item in value.items():
                    if isinstance(item, str) and key in {"artifact_euid", "artifact_set_euid"}:
                        record_ids[item] = None
                    elif isinstance(item, str) and key in templates:
                        typed.setdefault(templates[key], set()).add(item)
                    elif isinstance(item, (dict, list)):
                        collect(item)

        collect(response)
        if record_ids:
            self._authorize_receipt_records(session, record_ids)
        from daylily_tapdb import generic_instance

        for code, ids in typed.items():
            query = self.backend._template_query(session, template_code=code, batch_ancestors=True)
            visible = set()
            if query is not None:
                for batch in batched(ids, 500):
                    visible.update(
                        row[0]
                        for row in query.with_entities(generic_instance.euid).filter(
                            generic_instance.euid.in_(batch)
                        )
                    )
            if visible != ids:
                message = (
                    "Receipt target is not visible"
                    if code == SHARE_TEMPLATE
                    else "Receipt external reference is not visible"
                )
                raise DeweyNotFoundError(message)
        return IdempotencyReplay(status_code=status_code, response=dict(response))

    def _store_idempotency(
        self,
        session,
        *,
        operation: str,
        idempotency_key: str,
        fingerprint: str,
        status_code: int,
        response: dict[str, Any],
    ) -> None:
        clean_key = str(idempotency_key or "").strip()
        if not clean_key:
            raise ValueError("Idempotency-Key is required")
        lookup = f"{operation}:{clean_key}"
        existing = self.backend.find_by_json_field(
            session,
            template_code=IDEMPOTENCY_TEMPLATE,
            field="idempotency_lookup_key",
            value=lookup,
        )
        if existing is not None:
            return
        from dewey_service import atlas_session_records
        from dewey_service.atlas_documents import registration_context_value
        from dewey_service.atlas_manifests import record_fields

        self.backend.create_instance(
            session,
            template_code=IDEMPOTENCY_TEMPLATE,
            name=lookup,
            json_addl={
                **record_fields(registration_context_value()),
                **atlas_session_records.record_fields(registration_context_value()),
                "operation": operation,
                "idempotency_key": clean_key,
                "idempotency_lookup_key": lookup,
                "request_fingerprint": fingerprint,
                "status_code": int(status_code),
                "response": dict(response),
                "created_at": utc_now_iso(),
            },
        )
