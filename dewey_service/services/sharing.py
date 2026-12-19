"""Dewey managed share workflows."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any

from daylily_tapdb.euid import binding_spec_version
from fastapi import HTTPException

from dewey_service.registry_access import is_staff_email, principal, require_record
from dewey_service.services.base import DeweyNotFoundError
from dewey_service.services.share_expiry import (
    ShareExpiryMixin,
    lifetime_policy,
    normalize_lifetime,
)
from dewey_service.services.share_policy import UNSET
from dewey_service.services.share_rebind import ShareRebindMixin
from dewey_service.services.share_reports import ShareReportMixin
from dewey_service.services.share_revisions import ShareRevisionMixin
from dewey_service.tapdb_backend import (
    ARTIFACT_SET_TEMPLATE,
    ARTIFACT_TEMPLATE,
    SHARE_ROOT_TEMPLATE,
    SHARE_TEMPLATE,
    normalize_instance_payload,
    utc_now_iso,
)

SHARE_TARGET_KINDS = {"artifact_object", "artifact_prefix", "artifact_set", "mixed_set"}
SHARE_DELIVERY_MODES = {
    "gateway",
}
_GRANT_POLICY_FIELDS = (
    "recipient_type",
    "recipient",
    "include_subdomains",
    "include_patterns",
    "exclude_patterns",
    "expires_at",
    "recipient_status",
    "max_accesses",
)


def _grant_policy_payload(data):
    """Copy grant predicates, never a prior instance's native envelope or identity."""
    return {key: deepcopy(data[key]) for key in _GRANT_POLICY_FIELDS if key in data}


def _clean_list(values: list[Any] | tuple[Any, ...] | set[Any] | None) -> list[str]:
    return [str(item or "").strip() for item in (values or []) if str(item or "").strip()]


class SharingServiceMixin(ShareExpiryMixin, ShareRevisionMixin, ShareRebindMixin, ShareReportMixin):
    @staticmethod
    def _parse_share_s3_uri(value: str, *, require_prefix: bool = False) -> tuple[str, str, str]:
        raw = str(value or "")
        if not raw.startswith("s3://"):
            raise ValueError("root_uri must use s3://")
        body = raw[5:]
        bucket, sep, key = body.partition("/")
        if not bucket or any(c.isspace() for c in bucket):
            raise ValueError("S3 bucket is required")
        if require_prefix:
            key = key.rstrip("/") + "/" if key else ""
        normalized = f"s3://{bucket}/{key}" if key else f"s3://{bucket}/"
        return bucket, key, normalized

    def _request_payer_for_bucket(self, bucket: str) -> str | None:
        return "requester" if str(bucket or "").strip() in self.requester_pays_buckets else None

    def _normalize_share_expiry(self, expires_at=UNSET, ttl_seconds=None, *, policy=None):
        if ttl_seconds is not None:
            raise ValueError("Raw signed URL lifetimes are no longer supported")
        # Missing creator/audience proof is deliberately bounded. A persisted
        # global null cannot authorize indefinite external or unknown shares.
        scope = policy or lifetime_policy(self._new_share_creator(), {})
        return normalize_lifetime(expires_at, scope)

    def _artifact_member_from_instance(
        self,
        artifact_instance,
        *,
        expected_kind: str | None = None,
        bundle_policy: dict | None = None,
    ) -> dict[str, Any]:
        payload = normalize_instance_payload(artifact_instance)
        storage_kind = str(payload.get("storage_kind") or "object").strip().lower()
        if expected_kind == "artifact_object" and storage_kind != "object":
            raise ValueError("artifact_object target requires an object-backed artifact")
        if expected_kind == "artifact_prefix" and storage_kind != "prefix":
            raise ValueError("artifact_prefix target requires a prefix artifact")
        if str(payload.get("storage_backend") or "").strip().lower() != "s3":
            raise ValueError("share targets must be s3-backed")
        bucket = str(payload.get("bucket") or "").strip()
        key = str(payload.get("key") or "")
        if not bucket or not key and storage_kind != "prefix":
            raise ValueError("share target artifact is missing bucket/key")
        target_kind = "artifact_prefix" if storage_kind == "prefix" else "artifact_object"
        member = {
            "target_kind": target_kind,
            "artifact_euid": artifact_instance.euid,
            "bucket": bucket,
            "key": key + "/"
            if target_kind == "artifact_prefix" and key and not key.endswith("/")
            else key,
            "version_id": str(payload.get("version_id") or "").strip() or None,
            "filename": str(payload.get("original_filename") or artifact_instance.euid),
            "storage_uri": str(payload.get("storage_uri") or f"s3://{bucket}/{key}"),
            "content_type": payload.get("content_type"),
            "size": payload.get("size"),
            "location_revision": int(payload.get("location_revision", 1)),
        }

        mode = (bundle_policy or {}).get("read_mode")
        if mode == "locked":
            from dewey_service.file_versions import versioned

            if not versioned(payload):
                raise HTTPException(409, "A locked member has no pinned version")
        commercial = (bundle_policy or {}).get("atlas_commercial_release")
        if commercial:
            from dewey_service.atlas_commercial_delivery import revision

            if commercial["files"].get(artifact_instance.euid) != revision(member) or (
                "version_ids" in commercial
                and (
                    artifact_instance.euid not in commercial["version_ids"]
                    or commercial["version_ids"][artifact_instance.euid]
                    != payload.get("version_id")
                )
            ):
                raise HTTPException(
                    409, "The file revision differs from the authorized Atlas release"
                )
        if mode in {"follow", "warn"}:
            # Match the authorized registration before selecting the current object.
            member["version_id"] = None
        snapshot = (bundle_policy or {}).get("report_bundles", {}).get(artifact_instance.euid)
        if snapshot is not None:
            from dewey_service.multiqc_bundle import saved_bundle

            bundle = saved_bundle({"key": payload["key"], "report_bundle": snapshot})
            member["filename"] = bundle["entrypoint"]
            if bundle["mode"] == "bundle":
                # Preserve the policy-selected HTML version before expanding the
                # member into a prefix. Its sidecars have separate S3 versions.
                report_version = member["version_id"]
                member.update(
                    target_kind="artifact_prefix",
                    key=bundle["root_key"],
                    version_id=None,
                    report_bundle=bundle,
                    report_version_id=report_version,
                )
        return member

    def _expand_share_targets(
        self,
        session,
        *,
        target_kind: str,
        target_euid: str | None = None,
        targets: list[dict[str, Any]] | None = None,
        depth: int = 0,
        visited: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        if depth > 8:
            raise ValueError("mixed_set expansion exceeded maximum depth")
        visited = visited or set()
        clean_kind = str(target_kind or "").strip().lower()
        if clean_kind not in SHARE_TARGET_KINDS:
            raise ValueError(
                "target_kind must be artifact_object, artifact_prefix, artifact_set, or mixed_set"
            )
        clean_euid = str(target_euid or "").strip()
        if clean_kind in {"artifact_object", "artifact_prefix"}:
            target = self.backend.find_by_euid(
                session,
                template_code=ARTIFACT_TEMPLATE,
                euid=clean_euid,
            )
            if target is None:
                raise DeweyNotFoundError(f"Artifact not found: {clean_euid}")
            return [self._artifact_member_from_instance(target, expected_kind=clean_kind)]
        if clean_kind == "artifact_set":
            artifact_set = self.backend.find_by_euid(
                session,
                template_code=ARTIFACT_SET_TEMPLATE,
                euid=clean_euid,
            )
            if artifact_set is None:
                raise DeweyNotFoundError(f"Artifact set not found: {clean_euid}")
            from daylily_tapdb import generic_instance, generic_instance_lineage

            members = (
                session.query(generic_instance)
                .join(
                    generic_instance_lineage,
                    generic_instance_lineage.child_instance_uid == generic_instance.uid,
                )
                .filter(
                    generic_instance_lineage.parent_instance_uid == artifact_set.uid,
                    generic_instance_lineage.relationship_type == "artifact_set_member",
                    generic_instance_lineage.is_deleted.is_(False),
                    generic_instance.is_deleted.is_(False),
                )
                .all()
            )
            for member in members:
                require_record(self.backend, session, member, "share")
            return [self._artifact_member_from_instance(member) for member in members]

        if clean_euid:
            share = self._canonical_share(session, clean_euid)
            if not self._registry_share_manager(session, share):
                raise HTTPException(403, "Share management permission required")
            members = self._share_members(session, share)
            for member in members:
                require_record(self.backend, session, member, "share")
            return [self._artifact_member_from_instance(member) for member in members]
        raw_targets = list(targets or [])

        expanded: list[dict[str, Any]] = []
        for raw_target in raw_targets:
            if not isinstance(raw_target, dict):
                raise ValueError("mixed_set targets must be objects")
            expanded.extend(
                self._expand_share_targets(
                    session,
                    target_kind=str(raw_target.get("target_kind") or ""),
                    target_euid=str(raw_target.get("target_euid") or ""),
                    depth=depth + 1,
                    visited=set(visited),
                )
            )
        deduped: dict[tuple[str, str, str | None], dict[str, Any]] = {}
        for item in expanded:
            deduped[(str(item["bucket"]), str(item["key"]), item.get("version_id"))] = item
        return list(deduped.values())

    def _share_query(self, session):
        from daylily_tapdb import generic_instance

        template = self.backend.templates.get_template(
            session, SHARE_TEMPLATE, domain_code=self.backend.domain_code
        )
        if template is None:
            raise HTTPException(503, "Canonical share template is missing")
        return session.query(generic_instance).filter(
            generic_instance.template_uid == template.uid,
            generic_instance.type == "share",
            generic_instance.is_deleted.is_(False),
        )

    def _share_members(self, session, share):
        scope = self._share_revision(session, share)
        members = self._share_related(
            session, scope, relationship="share_revision_target", kind="artifact"
        )
        if any(t.type != "artifact" or t.domain_code != self.backend.domain_code for t in members):
            raise HTTPException(503, "Share revision contains invalid target lineage")
        return members

    def _historical_share_members(self, session, share):
        from daylily_tapdb import generic_instance, generic_instance_lineage

        return (
            session.query(generic_instance)
            .join(
                generic_instance_lineage,
                generic_instance_lineage.parent_instance_uid == generic_instance.uid,
            )
            .filter(
                generic_instance_lineage.child_instance_uid == share.uid,
                generic_instance_lineage.relationship_type == "has_share",
                generic_instance_lineage.is_deleted.is_(False),
                generic_instance.is_deleted.is_(False),
                generic_instance.type == "artifact",
                generic_instance.domain_code == self.backend.domain_code,
            )
            .all()
        )

    def _grant_targets(self, session, grant):
        from daylily_tapdb import generic_instance, generic_instance_lineage

        return (
            session.query(generic_instance)
            .join(
                generic_instance_lineage,
                generic_instance_lineage.child_instance_uid == generic_instance.uid,
            )
            .filter(
                generic_instance_lineage.parent_instance_uid == grant.uid,
                generic_instance_lineage.relationship_type == "share_grant_target",
                generic_instance_lineage.is_deleted.is_(False),
                generic_instance.is_deleted.is_(False),
                generic_instance.type == "artifact",
                generic_instance.domain_code == self.backend.domain_code,
            )
            .all()
        )

    def _share_related(self, session, share, *, relationship, kind):
        from daylily_tapdb import generic_instance, generic_instance_lineage

        return (
            session.query(generic_instance)
            .join(
                generic_instance_lineage,
                generic_instance_lineage.child_instance_uid == generic_instance.uid,
            )
            .filter(
                generic_instance_lineage.parent_instance_uid == share.uid,
                generic_instance_lineage.relationship_type == relationship,
                generic_instance_lineage.is_deleted.is_(False),
                generic_instance.is_deleted.is_(False),
                generic_instance.type == kind,
                generic_instance.domain_code == self.backend.domain_code,
            )
            .all()
        )

    def _share_grants(self, session, share):
        return self._share_related(session, share, relationship="share_grant", kind="share_grant")

    def sharing_upgrade_ready(self):
        from daylily_tapdb import generic_instance

        from dewey_service.registry_access import POLICY_TEMPLATE
        from dewey_service.services.share_policy import SCHEMA_VERSION

        with self.backend.session_scope(commit=False) as session:
            template = self.backend.templates.get_template(
                session, POLICY_TEMPLATE, domain_code=self.backend.domain_code
            )
            if template is None or template.type != "registry_policy":
                return False
            # Operational readiness is independent of recipient visibility. This
            # exact typed marker read exposes only a boolean and grants no access.
            markers = (
                session.query(generic_instance)
                .filter(
                    generic_instance.template_uid == template.uid,
                    generic_instance.type == "registry_policy",
                    generic_instance.domain_code == self.backend.domain_code,
                    generic_instance.is_deleted.is_(False),
                    generic_instance.json_addl["policy_kind"].as_string() == "sharing_schema",
                )
                .limit(2)
                .all()
            )
            if len(markers) != 1 or markers[0].bstatus != "active":
                return False
            data = normalize_instance_payload(markers[0])
            return (
                type(data.get("schema_version")) is int
                and data["schema_version"] == SCHEMA_VERSION
                and data.get("status") == "verified"
            )

    def _require_sharing(self):
        from dewey_service.share_context import require_share_context

        require_share_context()
        if not self.sharing_upgrade_ready():
            raise HTTPException(
                503, "Canonical sharing upgrade must be explicitly applied and verified"
            )

    def _canonical_share(self, session, euid, *, lock=False):
        query = self._share_query(session).filter_by(euid=euid)
        share = (query.with_for_update() if lock else query).first()
        if share is None:
            raise DeweyNotFoundError("Share not found")
        if share.bstatus == "archived":
            raise HTTPException(410, "Share is archived")
        if normalize_instance_payload(share).get("schema_version") != 3:
            raise HTTPException(503, "Share requires explicit canonical upgrade")
        return share

    def _write_grants(self, session, share, grants, members, revision, predecessors=()):
        from dewey_service.services.share_policy import GRANT_TEMPLATE

        targets = {member.euid: member for member in members}
        previous = {g.euid: g for g in predecessors}
        for data in grants:
            old = None
            if data.get("grant_euid"):
                old = previous.pop(data["grant_euid"], None)
                if old is None:
                    raise ValueError("The grant being edited is not current")
            else:
                matches = [
                    g
                    for g in previous.values()
                    if (g.json_addl["recipient_type"], g.json_addl["recipient"])
                    == (data["recipient_type"], data["recipient"])
                ]
                if len(matches) > 1:
                    raise ValueError("Supply grant_euid to edit overlapping recipient grants")
                if matches:
                    old = previous.pop(matches[0].euid)
            if old is not None and (
                old.json_addl["recipient_type"],
                old.json_addl["recipient"],
            ) != (data["recipient_type"], data["recipient"]):
                raise ValueError("Remove and add a grant to change its recipient")
            used = old.json_addl.get("accesses_used", 0) if old is not None else 0
            limit = data.get(
                "max_accesses", old.json_addl.get("max_accesses") if old is not None else None
            )
            grant = self.backend.create_instance(
                session,
                template_code=GRANT_TEMPLATE,
                name="Share recipient grant",
                json_addl={
                    **_grant_policy_payload(data),
                    "max_accesses": limit,
                    "accesses_used": used,
                    "status": "active",
                    "policy_revision": revision,
                    "created_at": utc_now_iso(),
                },
            )
            self.backend.create_lineage(
                session, parent=share, child=grant, relationship_type="share_grant"
            )
            if old is not None:
                self.backend.create_lineage(
                    session, parent=old, child=grant, relationship_type="grant_revision"
                )
            for euid in data["target_euids"]:
                self.backend.create_lineage(
                    session,
                    parent=grant,
                    child=targets[euid],
                    relationship_type="share_grant_target",
                )

    def _event(
        self, session, share, *, event_type, decision, grant=None, target=None, details=None
    ):
        from dewey_service.services.share_policy import EVENT_TEMPLATE

        allowed = {
            "action",
            "reason",
            "policy_revision",
            "relative_key",
            "bytes_sent",
            "status_code",
            "outcome",
            "expires_in",
            "request_method",
            "range",
            "network",
            "source_event_index",
            "key",
            "version_id",
            "etag",
            "method",
            "read_mode",
            "change_status",
            "server_bytes_sent",
            "bucket",
            "origin_operations",
            "origin_request_counts",
            "response_completion_observed",
            "download_completion_observed",
            "inline_report",
            "expires_at",
            "ttl_seconds",
            "bearer_url_forwardable",
            "bundle_root",
            "context_euid",
            "historical_timestamp",
            "historical_actor",
            "historical_route",
            "slug",
            "location_revision",
            "manifest_sha256",
            "object_count",
            "total_bytes",
            "archive_members_completed",
            "format",
            "inventory_complete",
            "method",
            "previous_status",
            "previous_expires_at",
            "previous_policy_revision",
            "reauthorized_grant_euids",
            "retired_aliases",
            "activation_generation",
        }
        clean = {k: v for k, v in (details or {}).items() if k in allowed}
        from dewey_service.registry_access import maintenance_mode
        from dewey_service.share_context import current_share_audit_context

        context = current_share_audit_context()
        request_id = context.get("request_id")
        trusted_tailnet = context.get("trusted_tailnet")
        managed_origin = context.get("managed_origin")
        if maintenance_mode():
            from dewey_service.audit import current_explicit_attribution

            attribution = current_explicit_attribution()
            if attribution is None or not attribution.request_id:
                raise ValueError("Native sharing conversion requires explicit request attribution")
            request_id = attribution.request_id
            # Native lifecycle work does not assert a web ingress observation.
            trusted_tailnet = None
            managed_origin = None
        elif not request_id:
            raise ValueError("Managed-share audit requires server request correlation")
        revision = clean.get(
            "policy_revision", normalize_instance_payload(share).get("policy_revision")
        )
        if type(revision) is not int or revision < 1:
            raise ValueError("Managed-share audit requires the observed policy revision")
        row = self.backend.create_instance(
            session,
            template_code=EVENT_TEMPLATE,
            name=str(event_type),
            json_addl={
                "event_type": str(event_type),
                "decision": str(decision),
                "actor": principal().subject,
                "actor_email_verified": bool(principal().email_verified),
                "actor_email": principal().email,
                "actor_service": bool(principal().service),
                "created_at": utc_now_iso(),
                "details": clean,
                "request_id": request_id,
                "trusted_tailnet": trusted_tailnet,
                "trusted_atlas_workload": context.get("trusted_atlas_workload") is True,
                "managed_origin": managed_origin,
                "policy_revision": revision,
            },
        )
        self.backend.create_lineage(
            session, parent=share, child=row, relationship_type="share_event"
        )
        if principal().token_euid:
            from dewey_service.registry_access import TOKEN_TEMPLATE

            token = self.backend.find_by_euid(
                session, template_code=TOKEN_TEMPLATE, euid=principal().token_euid
            )
            if token is None:
                raise HTTPException(401, "Token record unavailable")
            self.backend.create_lineage(
                session, parent=token, child=row, relationship_type="token_share_event"
            )
        if grant is not None:
            self.backend.create_lineage(
                session, parent=grant, child=row, relationship_type="grant_event"
            )
        if target is not None:
            self.backend.create_lineage(
                session, parent=target, child=row, relationship_type="share_target_event"
            )
        return row.euid

    def record_share_signin_failure(self, destination):
        """Record only a validated broker attempt for one exact, already issued share."""
        import re
        from urllib.parse import urlsplit

        from dewey_service.audit import authenticated_user_email_context
        from dewey_service.registry_access import Principal, principal_context
        from dewey_service.share_context import current_share_audit_context
        from dewey_service.share_routing import public_recipient_route

        origin = current_share_audit_context()
        path = urlsplit(destination).path
        if not public_recipient_route("GET", path):
            return
        match = re.fullmatch(
            r"/(?:fetch|shares|api/v2/recipient/shares)/([A-Za-z0-9_-]{1,128})(?:/.*)?",
            path,
        )
        if not (
            match
            and origin.get("managed_origin")
            and (origin.get("trusted_tailnet") or origin.get("public_recipient"))
        ):
            return
        # This internal authentication event has no verified buyer. Do not record
        # a previous session's actor, the return path, credentials or claims.
        issuer = Principal(subject="dewey:recipient-sign-in", service=True)
        with (
            principal_context(issuer),
            authenticated_user_email_context(None),
            self.backend.session_scope(commit=True) as session,
        ):
            share = self._share_query(session).filter_by(euid=match[1]).one_or_none()
            if share is None:
                alias = self._find_share_alias(session, match[1])
                if alias is None or normalize_instance_payload(alias).get("status") != "active":
                    return
                links = self._share_related(
                    session, alias, relationship="share_alias_target", kind="share"
                )
                if len(links) != 1:
                    return
                share = links[0]
            if normalize_instance_payload(share).get("schema_version") == 3:
                self._event(session, share, event_type="recipient_signin_failed", decision="deny")

    def append_share_event(
        self, share_euid, *, event_type, decision, grant_euid=None, target_euid=None, details=None
    ):
        # Gateway calls this after authorization, including stream termination. No credentials are accepted.
        with self.backend.session_scope(commit=True) as session:
            share = self._share_query(session).filter_by(euid=share_euid).one()
            grant = next(
                (g for g in self._share_grants(session, share) if g.euid == grant_euid), None
            )
            target = next(
                (
                    t
                    for t in self._historical_share_members(session, share)
                    if t.euid == target_euid
                ),
                None,
            )
            if grant_euid and grant is None or target_euid and target is None:
                raise ValueError("Audit relationship is outside this share")
            return self._event(
                session,
                share,
                event_type=event_type,
                decision=decision,
                grant=grant,
                target=target,
                details=details,
            )

    def _protected_share_path(self, session, bucket, key, *, action):
        from dewey_service import atlas_session_records
        from dewey_service.atlas_manifests import reserved

        if atlas_session_records.reserved(self, bucket, key):
            raise HTTPException(403, "Atlas session records cannot be shared")
        if reserved(self, bucket, key):
            raise HTTPException(403, "Bulk manifest originals require direct staff access")

        from daylily_tapdb import generic_instance
        from sqlalchemy import and_, func, literal, or_

        from dewey_service.registry_access import direct_record_clause

        records = (
            self._registry_query(session, scopes=("artifact",), authorize=False)
            .filter(
                generic_instance.json_addl["storage_backend"].astext == "s3",
                generic_instance.json_addl["bucket"].astext == bucket,
                or_(
                    generic_instance.json_addl["key"].astext == key,
                    and_(
                        generic_instance.json_addl["storage_kind"].astext == "prefix",
                        func.left(
                            literal(key), func.length(generic_instance.json_addl["key"].astext)
                        )
                        == generic_instance.json_addl["key"].astext,
                    ),
                ),
            )
            .all()
        )
        for row in records:
            if row.bstatus == "archived":
                raise HTTPException(403, "A registered ancestor is archived")
            policies = self.backend.list_children(
                session, parent=row, relationship_type="registry_policy"
            )
            if len(policies) != 1:
                raise HTTPException(503, "A registered ancestor lacks a unique policy")
            if normalize_instance_payload(policies[0]).get("explicit_restriction"):
                allowed = (
                    session.query(generic_instance.uid)
                    .filter(
                        generic_instance.uid == row.uid,
                        direct_record_clause(
                            session,
                            generic_instance,
                            "metadata" if action == "metadata" else "download",
                        ),
                    )
                    .first()
                )
                if not allowed:
                    raise HTTPException(403, "A registered ancestor restricts this path")

    def _evaluate_share(
        self, session, share, target_euid, relative_key, action, *, collect_grants=None
    ):
        from dewey_service.services.share_policy import expiry, recipient_matches, selected

        self._require_recipient(session, share)
        data = normalize_instance_payload(share)
        actor = principal()
        now = datetime.now(timezone.utc)
        if (
            data.get("status") != "active"
            or share.bstatus == "archived"
            or expiry(data["expires_at"]) <= now
        ):
            raise HTTPException(410, "Share is inactive or expired")
        commercial = data.get("atlas_commercial_release")
        if commercial and actor.email.casefold() != commercial["recipient"].casefold():
            raise HTTPException(403, "This Atlas release belongs to a different recipient")
        if not actor.email or actor.service or actor.email.lower() in data["denied_emails"]:
            raise HTTPException(403, "Share access denied")
        mode = "presigned" if action == "presign" else "gateway"
        if action not in {"metadata", "gateway", "report"}:
            raise ValueError("Unsupported share action")
        if action != "metadata" and mode not in data["delivery_modes"]:
            raise HTTPException(403, "Delivery mode is not enabled")
        target = next(
            (t for t in self._share_members(session, share) if t.euid == target_euid), None
        )
        if target is None or target.bstatus == "archived":
            raise HTTPException(403, "Target is not a current available share member")
        member = self._artifact_member_from_instance(target, bundle_policy=data)
        if member["target_kind"] == "artifact_object":
            if relative_key:
                raise ValueError("An object target does not accept relative_key")
            path, key = member["filename"], member["key"]
        else:
            if not isinstance(relative_key, str) or "\x00" in relative_key:
                raise ValueError("relative_key must be a literal root-relative S3 key")
            path, key = relative_key, member["key"] + relative_key
        if member.get("report_bundle") and not selected(
            path, member["report_bundle"]["include_patterns"], []
        ):
            raise HTTPException(403, "Path is outside this report bundle")
        if not selected(path, data["include_patterns"], data["exclude_patterns"]):
            raise HTTPException(403, "Path is excluded from this share")
        candidates = []
        for grant in self._share_grants(session, share):
            rule = normalize_instance_payload(grant)
            if (
                grant.type != "share_grant"
                or rule.get("status") != "active"
                or rule.get("policy_revision") != data["policy_revision"]
            ):
                continue
            if expiry(rule["expires_at"]) <= now or not recipient_matches(rule, actor.email):
                continue
            if not any(t.euid == target_euid for t in self._grant_targets(session, grant)):
                continue
            if selected(path, rule["include_patterns"], rule["exclude_patterns"]):
                candidates.append((expiry(rule["expires_at"]), grant))
        if not candidates:
            raise HTTPException(403, "No current recipient grant permits this path")

        def priority(pair):
            deadline, candidate = pair
            rule = candidate.json_addl
            available = (
                rule.get("max_accesses") is None
                or rule.get("accesses_used", 0) < rule["max_accesses"]
            )
            return available, deadline, candidate.euid

        candidates.sort(key=priority, reverse=True)
        if collect_grants is not None:
            collect_grants.extend(candidate.euid for _, candidate in candidates)
        deadline, grant = candidates[0]
        bundle = member.get("report_bundle")
        is_entrypoint = bundle is not None and path == bundle["entrypoint"]
        response_policy = {}
        if data.get("read_mode"):
            response_policy["read_mode"] = data["read_mode"]
            if data["read_mode"] == "warn":
                # A sidecar has no individual baseline. Comparing its version
                # with the HTML report would falsely indicate a changed file.
                original = normalize_instance_payload(target) if not bundle or is_entrypoint else {}
                response_policy["registration_baseline"] = {
                    field: original.get(field)
                    for field in ("storage_kind", "storage_backend", "version_id")
                }
                response_policy["registration_baseline"]["registration_evidence"] = original.get(
                    "registration_evidence", {}
                )
        return {
            **response_policy,
            "bucket": member["bucket"],
            "key": key,
            "version_id": (
                member.get("report_version_id") if is_entrypoint else member.get("version_id")
            ),
            "share_euid": share.euid,
            "target_euid": target.euid,
            "grant_euid": grant.euid,
            "policy_revision": data["policy_revision"],
            "expires_at": None
            if min(deadline, expiry(data["expires_at"])) == expiry(None)
            else min(deadline, expiry(data["expires_at"])).isoformat(),
            "location_revision": member["location_revision"],
            "content_mode": data["content_mode"],
            "relative_key": relative_key,
            "filename": member["filename"]
            if member["target_kind"] == "artifact_object"
            else key.rsplit("/", 1)[-1],
        }

    def authorize_share_object(self, share_euid, target_euid, relative_key="", action="gateway"):
        self._require_sharing()
        denied = None
        with self.backend.session_scope(commit=True) as session:
            share = self._canonical_share(session, share_euid)
            try:
                eligible = []
                result = self._evaluate_share(
                    session, share, target_euid, relative_key, action, collect_grants=eligible
                )
                result["eligible_grants"] = eligible
            except HTTPException as exc:
                self._event(
                    session,
                    share,
                    event_type="authorization",
                    decision="deny",
                    details={
                        "action": action,
                        "reason": str(exc.detail),
                        "status_code": exc.status_code,
                    },
                )
                denied = exc
            else:
                grant = next(
                    g for g in self._share_grants(session, share) if g.euid == result["grant_euid"]
                )
                target = next(
                    t for t in self._share_members(session, share) if t.euid == target_euid
                )
                self._event(
                    session,
                    share,
                    event_type="authorization",
                    decision="allow",
                    grant=grant,
                    target=target,
                    details={
                        "action": action,
                        "relative_key": relative_key,
                        "policy_revision": result["policy_revision"],
                    },
                )
        if denied:
            raise denied
        return result

    def authorize_shared_storage(self, bucket, key, *, action="metadata"):
        self._require_sharing()
        with self.backend.session_scope(commit=False) as session:
            for share in self._share_query(session).filter_by(bstatus="active").all():
                if normalize_instance_payload(share).get("schema_version") != 3:
                    continue
                for target in self._share_members(session, share):
                    member = self._artifact_member_from_instance(
                        target, bundle_policy=normalize_instance_payload(share)
                    )
                    if member["bucket"] != bucket:
                        continue
                    relative = (
                        key[len(member["key"]) :]
                        if member["target_kind"] == "artifact_prefix"
                        and key.startswith(member["key"])
                        else ""
                    )
                    if key != member["key"] and not relative:
                        continue
                    try:
                        self._evaluate_share(session, share, target.euid, relative, action)
                        return self.authorize_share_object(
                            share.euid, target.euid, relative, action
                        )
                    except HTTPException as exc:
                        if exc.status_code not in {403, 410}:
                            raise
        raise HTTPException(403, "No current share permits this S3 path")

    def create_share(self, **kwargs):
        code, body = self._create_share(**kwargs)
        body["notifications"] = self._dispatch_share_notifications(body["euid"])
        return code, body

    def _create_share(
        self,
        *,
        target_kind,
        target_euid=None,
        targets=None,
        name=None,
        purpose=None,
        owner_email=None,
        allowed_users=None,
        allowed_domains=None,
        allowed_groups=None,
        delivery_modes=None,
        expires_at=UNSET,
        ttl_seconds=None,
        idempotency_key,
        audience="recipients",
        content_mode="download",
        read_mode=None,
        report_entrypoint=None,
        report_bundle_root="",
        grants=None,
        include_patterns=None,
        exclude_patterns=None,
        denied_emails=None,
        commercial_release=None,
    ):
        from dewey_service.services.share_policy import normalized_policy

        self._require_sharing()
        actor = principal()
        if not actor.writable:
            raise HTTPException(403, "Sharing requires write access")
        if ttl_seconds is not None:
            raise ValueError("Raw signed URL lifetimes are no longer supported")
        source = {
            "audience": audience,
            "content_mode": content_mode,
            "report_entrypoint": report_entrypoint,
            "report_bundle_root": report_bundle_root,
            "allowed_users": allowed_users or [],
            "allowed_domains": allowed_domains or [],
            "allowed_groups": allowed_groups or [],
            "include_patterns": include_patterns,
            "exclude_patterns": exclude_patterns,
            "denied_emails": denied_emails or [],
        }
        if read_mode is not None:
            source["read_mode"] = read_mode
        if grants is not None:
            source["grants"] = grants
        if delivery_modes is not None:
            source["delivery_modes"] = delivery_modes
        release_declaration = (
            {"atlas_commercial_delivery": commercial_release.model_dump(mode="json")}
            if commercial_release
            else {}
        )
        fingerprint = self._fingerprint(
            {
                **source,
                **release_declaration,
                "actor_subject": actor.subject,
                "target_kind": target_kind,
                "target_euid": target_euid,
                "targets": targets,
                # Opaque persisted idempotency spelling; duration is resolved only
                # by _normalize_share_expiry from the native defaults record.
                "expires_at": "default_30_days" if expires_at is UNSET else expires_at,
                "name": name,
                "purpose": purpose,
            }
        )
        with self.backend.session_scope(commit=True) as session:
            if commercial_release:
                self.backend.lock_external_key(
                    session, operation="share.create", key=idempotency_key
                )
            replay = self._idempotency_replay(
                session,
                operation="share.create",
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                share = self._canonical_share(session, replay.response["share_euid"])
                if not self._registry_share_manager(session, share):
                    raise HTTPException(
                        403, "Current share management permission is required for creation replay"
                    )
                # A replay reports current lifecycle state, including revocation/expiry.
                # It cannot reactivate a share or disclose an old privileged snapshot.
                return replay.status_code, self._canonical_response(session, share, manager=True)
            if commercial_release:
                from dewey_service.atlas_commercial_delivery import bind_registration

                # The signed manifest identifies only individual objects. Its locked membership
                # query has already applied metadata and share authorization to each selected row.
                result_set, records = bind_registration(self, session, commercial_release)
            else:
                members = self._expand_share_targets(
                    session, target_kind=target_kind, target_euid=target_euid, targets=targets
                )
                records = [
                    self._registry_record(session, m["artifact_euid"], action="share")
                    for m in members
                ]
            scope = lifetime_policy(self._new_share_creator(), source)
            deadline = self._normalize_share_expiry(expires_at, policy=scope)
            if not records:
                raise ValueError("Share requires selected S3 targets")
            if content_mode == "www":
                from dewey_service.multiqc_bundle import multiqc_candidate, saved_bundle

                snapshots = {}
                for record in records:
                    payload = normalize_instance_payload(record)
                    if multiqc_candidate(payload) or payload.get("report_bundle"):
                        bundle = saved_bundle(payload)
                        if bundle is None:
                            raise ValueError(
                                "Register or repair the complete MultiQC bundle before creating a web share"
                            )
                        snapshots[record.euid] = bundle
                source["report_bundles"] = snapshots
                if len(records) == 1 and snapshots and not source["report_entrypoint"]:
                    source["report_entrypoint"] = snapshots[records[0].euid]["entrypoint"]
            if commercial_release:
                self._assert_commercial_file_delegation(session, records)
            else:
                self._assert_share_delegation(session, records)
            root = (
                self._registry_record(session, target_euid, action="share")
                if target_euid and target_kind != "mixed_set"
                else None
            )
            policy = normalized_policy(
                source, share_expiry=deadline, member_euids=[r.euid for r in records]
            )
            self._validate_report_selection(policy, records, session=session)
            grant_values = policy.pop("grants")
            if commercial_release:
                policy["atlas_commercial_release"] = {
                    "recipient": commercial_release.recipient_email,
                    "files": {f.artifact_euid: f.revision for f in commercial_release.files},
                    "version_ids": {
                        f.artifact_euid: f.version_id for f in commercial_release.files
                    },
                    "authorized_policy": commercial_release.model_dump(
                        mode="json",
                        include={
                            "schema_version",
                            "audience",
                            "content_mode",
                            "delivery_modes",
                            "read_mode",
                            "expires_at",
                            "max_accesses",
                        },
                    ),
                }
            share = self.backend.create_instance(
                session,
                template_code=SHARE_TEMPLATE,
                name=name or "Managed share",
                json_addl={
                    **policy,
                    "policy_revision": 1,
                    "target_kind": target_kind,
                    "target_euid": target_euid,
                    "targets": targets or [],
                    "name": name,
                    "purpose": purpose,
                    "owner_subject": actor.subject,
                    "owner_email": actor.email,
                    "creator_email_verified": bool(actor.email_verified),
                    "creator_service": bool(actor.service),
                    "activation_generation": 0,
                    "expires_at": deadline,
                    "status": "active",
                    "starts_at": utc_now_iso(),
                    "created_at": utc_now_iso(),
                    "member_count": len(records),
                },
            )
            for record in records + (
                [root] if root is not None and root.euid not in {r.euid for r in records} else []
            ):
                self.backend.create_lineage(
                    session, parent=record, child=share, relationship_type="has_share"
                )
            if commercial_release:
                from dewey_service.atlas_commercial_delivery import attach_release

                attach_release(self, session, share, result_set, commercial_release)
            self._write_share_revision(
                session, share, records, 1, policy={**policy, "expires_at": deadline}
            )
            self._write_grants(session, share, grant_values, records, 1)
            self._event(
                session,
                share,
                event_type="created",
                decision="change",
                details={"policy_revision": 1},
            )
            self._prepare_share_notifications(session, share, grant_values)
            body = self._canonical_response(session, share, manager=True)
            self._store_idempotency(
                session,
                operation="share.create",
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
                status_code=201,
                response=body,
            )
            return 201, body

    def _canonical_response(self, session, share, *, manager):
        from dewey_service.services.share_policy import expiry

        data = normalize_instance_payload(share)
        value = {
            **self._share_response(share),
            "euid": share.euid,
            "web_path": f"/shares/{share.euid}",
            "read_mode": data.get("read_mode"),
            "content_mode": data["content_mode"],
            "report_entrypoint": data.get("report_entrypoint"),
            "report_bundle_root": data.get("report_bundle_root", ""),
            "report_bundles": data.get("report_bundles", {}),
            "fetch_path": f"/fetch/{share.euid}",
            "policy_revision": data["policy_revision"],
            "activation_generation": data.get("activation_generation", 0),
            "include_patterns": data["include_patterns"],
            "exclude_patterns": data["exclude_patterns"],
            "can_manage": manager,
            "schema_version": 3,
        }
        if manager:
            value["notifications"] = self._share_notification_status(session, share)
            creator = self._share_creator(session, share)
            live_grants = [
                normalize_instance_payload(g)
                for g in self._share_grants(session, share)
                if normalize_instance_payload(g).get("policy_revision") == data["policy_revision"]
                and normalize_instance_payload(g).get("status") == "active"
            ]
            value["expiry_policy"] = lifetime_policy(creator, {**data, "grants": live_grants})
            value["expiry_policy"]["current_expiry_compliant"] = (
                data["expires_at"] is not None or value["expiry_policy"]["indefinite_allowed"]
            )
            value["expiry_policy"]["requires_explicit_review"] = (
                data["status"] == "active"
                and not value["expiry_policy"]["current_expiry_compliant"]
            )
            mutable = share.bstatus != "archived" and not data.get("atlas_commercial_release")
            active = data["status"] == "active" and expiry(data["expires_at"]) > datetime.now(
                timezone.utc
            )
            value["can_edit_policy"] = mutable and active
            value["can_revive"] = mutable and not active
            value["revivable_grants"] = (
                [
                    {
                        **normalize_instance_payload(g),
                        "grant_euid": g.euid,
                        "target_euids": [t.euid for t in self._grant_targets(session, g)],
                    }
                    for g in self._revivable_grants(session, share)
                ]
                if value["can_revive"]
                else []
            )
            value["aliases"] = self._share_aliases(session, share)
            value["denied_emails"] = data["denied_emails"]
            value["grants"] = [
                {
                    **normalize_instance_payload(g),
                    "accesses_used": g.json_addl.get("accesses_used", 0),
                    "accesses_remaining": (
                        max(0, g.json_addl["max_accesses"] - g.json_addl.get("accesses_used", 0))
                        if g.json_addl.get("max_accesses") is not None
                        else None
                    ),
                    "grant_euid": g.euid,
                    "target_euids": [t.euid for t in self._grant_targets(session, g)],
                }
                for g in self._share_grants(session, share)
                if normalize_instance_payload(g).get("policy_revision") == data["policy_revision"]
            ]
            value["members"] = [
                self._artifact_member_from_instance(t, bundle_policy=data)
                for t in self._share_members(session, share)
            ]
            value["targets"] = [
                {
                    "euid": t.euid,
                    "name": t.name,
                    "kind": normalize_instance_payload(t)["storage_kind"],
                }
                for t in self._share_members(session, share)
            ]
        else:
            for name in (
                "target_euid",
                "targets",
                "member_count",
                "owner_email",
                "allowed_users",
                "allowed_domains",
                "allowed_groups",
                "include_patterns",
                "exclude_patterns",
            ):
                value.pop(name, None)
        return value

    def _require_recipient(self, session, share):
        from dewey_service.services.share_policy import expiry, recipient_matches

        data, actor = normalize_instance_payload(share), principal()
        now = datetime.now(timezone.utc)
        from dewey_service.share_context import current_share_audit_context

        if (
            current_share_audit_context().get("public_recipient")
            and data.get("audience") != "recipients"
        ):
            raise HTTPException(403, "No current recipient grant")
        if not actor.email or not getattr(actor, "email_verified", False) or actor.service:
            raise HTTPException(403, "A current verified email identity is required")
        if (
            share.bstatus == "archived"
            or data["status"] != "active"
            or expiry(data["expires_at"]) <= now
            or actor.email.lower() in data["denied_emails"]
        ):
            raise HTTPException(403, "Share is not available")
        if not any(
            normalize_instance_payload(g).get("status") == "active"
            and normalize_instance_payload(g).get("policy_revision") == data["policy_revision"]
            and expiry(normalize_instance_payload(g)["expires_at"]) > now
            and recipient_matches(normalize_instance_payload(g), actor.email)
            for g in self._share_grants(session, share)
        ):
            raise HTTPException(403, "No current recipient grant")

    def get_share(self, share_euid):
        self._require_sharing()
        with self.backend.session_scope(commit=False) as session:
            share = self._canonical_share(session, share_euid)
            manager = self._registry_share_manager(session, share)
            if not manager:
                self._require_recipient(session, share)
            return self._canonical_response(session, share, manager=manager)

    def _authorized_share_index_query(
        self, session, *, recipient_index=False, include_expired=False
    ):
        """Native recipient predicates precede search, ordering and pagination.

        This discovers share containers only. Every disclosed file still passes
        the canonical recipient, current-scope and selection evaluator separately.
        """
        from daylily_tapdb import generic_instance, generic_instance_lineage
        from sqlalchemy import DateTime, and_, cast, exists, literal, or_, select
        from sqlalchemy.orm import aliased

        from dewey_service.registry_access import owner_clause

        actor = principal()
        data = generic_instance.json_addl
        grant = aliased(generic_instance)
        edge = aliased(generic_instance_lineage)
        rule = grant.json_addl
        email = actor.email.lower()
        domain = email.rpartition("@")[2]
        suffixes = [".".join(domain.split(".")[index:]) for index in range(len(domain.split(".")))]
        from dewey_service.share_context import current_share_audit_context

        public = current_share_audit_context().get("public_recipient") is True
        if public:
            include_expired = False
        recipient = or_(
            and_(
                literal(
                    not public
                    and not actor.recipient_only
                    and actor.email_verified
                    and is_staff_email(email)
                ),
                rule["recipient_type"].astext == "registered",
            ),
            and_(rule["recipient_type"].astext == "email", rule["recipient"].astext == email),
            and_(
                rule["recipient_type"].astext == "domain",
                or_(
                    rule["recipient"].astext == domain,
                    and_(
                        rule["include_subdomains"].astext == "true",
                        rule["recipient"].astext.in_(suffixes),
                    ),
                ),
            ),
        )
        now = datetime.now(timezone.utc)
        recipient_grant = exists(
            select(literal(1))
            .select_from(edge)
            .join(grant, grant.uid == edge.child_instance_uid)
            .where(
                edge.parent_instance_uid == generic_instance.uid,
                edge.relationship_type == "share_grant",
                edge.is_deleted.is_(False),
                grant.is_deleted.is_(False),
                grant.type == "share_grant",
                grant.domain_code == generic_instance.domain_code,
                rule["status"].astext == "active",
                rule["policy_revision"].astext == data["policy_revision"].astext,
                literal(True)
                if include_expired
                else or_(
                    rule["expires_at"].astext.is_(None),
                    cast(rule["expires_at"].astext, DateTime(timezone=True)) > now,
                ),
                recipient,
            )
        ).correlate(generic_instance)
        manage = (
            literal(False)
            if recipient_index or public
            else (literal(True) if actor.admin else owner_clause(data, actor))
        )
        if not recipient_index and not public:
            from dewey_service.qeo_source import share_target_clause

            manage = or_(manage, share_target_clause(generic_instance))
        current_recipient = and_(
            data["audience"].astext == "recipients" if public else literal(True),
            generic_instance.bstatus != "archived",
            data["status"].astext == "active",
            literal(True)
            if include_expired
            else or_(
                data["expires_at"].astext.is_(None),
                cast(data["expires_at"].astext, DateTime(timezone=True)) > now,
            ),
            literal(
                bool(actor.email and getattr(actor, "email_verified", False) and not actor.service)
            ),
            ~data["denied_emails"].contains([email]),
            recipient_grant,
        )
        return self._share_query(session).filter(
            data["schema_version"].astext == "3", or_(manage, current_recipient)
        )

    def list_recipient_shares(self, *, page=1, page_size=50, include_expired=False):
        """Recipient metadata only; expired visibility never authorizes content."""
        from daylily_tapdb import generic_instance

        from dewey_service.services.share_policy import expiry, recipient_matches

        self._require_sharing()
        actor = principal()
        if actor.service or not actor.email or not actor.email_verified:
            raise HTTPException(403, "A current verified recipient identity is required")
        if (
            type(page) is not int
            or page < 1
            or type(page_size) is not int
            or not 1 <= page_size <= 100
        ):
            raise ValueError("Recipient share page must be positive and page_size must be 1..100")
        if type(include_expired) is not bool:
            raise ValueError("include_expired must be a boolean")
        now = datetime.now(timezone.utc)
        with self.backend.session_scope(commit=False) as session:
            query = self._authorized_share_index_query(
                session, recipient_index=True, include_expired=include_expired
            ).order_by(generic_instance.created_dt.desc(), generic_instance.euid)
            rows = query.offset((page - 1) * page_size).limit(page_size + 1).all()
            items = []
            for share in rows[:page_size]:
                data = normalize_instance_payload(share)
                grants = [
                    g
                    for g in self._share_grants(session, share)
                    if normalize_instance_payload(g).get("status") == "active"
                    and normalize_instance_payload(g).get("policy_revision")
                    == data["policy_revision"]
                    and recipient_matches(normalize_instance_payload(g), actor.email)
                ]
                # SQL filters the same verified audience before pagination. Do
                # not disclose a container if its grant changed during this read.
                if not grants:
                    continue
                deadline = max(
                    min(
                        expiry(data["expires_at"]),
                        expiry(normalize_instance_payload(g)["expires_at"]),
                    )
                    for g in grants
                )
                items.append(
                    {
                        "euid": share.euid,
                        "name": share.name,
                        "shared_at": min(g.created_dt for g in grants).isoformat(),
                        "expires_at": None if deadline == expiry(None) else deadline.isoformat(),
                        "status": "expired" if deadline <= now else "active",
                        "web_path": f"/shares/{share.euid}",
                        "read_mode": data.get("read_mode"),
                    }
                )
            return {
                "items": items,
                "has_more": len(rows) > page_size,
                "page": page,
                "page_size": page_size,
                "include_expired": include_expired,
            }

    def list_registry_shares(
        self, *, page=1, page_size=25, q="", sort="created_at", include_expired=True
    ):
        from daylily_tapdb import generic_instance
        from sqlalchemy import DateTime, cast, or_

        self._require_sharing()
        if (
            type(page) is not int
            or page < 1
            or type(page_size) is not int
            or not 1 <= page_size <= 100
        ):
            raise ValueError("Share page must be positive and page_size must be 1..100")
        if not isinstance(q, str) or len(q) > 200:
            raise ValueError("Share search must contain at most 200 characters")
        if type(include_expired) is not bool:
            raise ValueError("include_expired must be a boolean")
        columns = {
            "created_at": generic_instance.created_dt,
            "modified_at": generic_instance.modified_dt,
            "name": generic_instance.name,
            "expires_at": generic_instance.json_addl["expires_at"].astext,
        }
        descending = sort.startswith("-") or sort in {"created_at", "modified_at"}
        key = sort.removeprefix("-")
        if key not in columns:
            raise ValueError("Unsupported share sort")
        with self.backend.session_scope(commit=False) as session:
            query = self._authorized_share_index_query(session)
            if not include_expired:
                data = generic_instance.json_addl
                query = query.filter(
                    data["status"].astext == "active",
                    or_(
                        data["expires_at"].astext.is_(None),
                        cast(data["expires_at"].astext, DateTime(timezone=True))
                        > datetime.now(timezone.utc),
                    ),
                )
            if q:
                literal_query = (
                    "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                )
                query = query.filter(
                    or_(
                        generic_instance.name.ilike(literal_query, escape="\\"),
                        generic_instance.json_addl["purpose"].astext.ilike(
                            literal_query, escape="\\"
                        ),
                    )
                )
            column = columns[key]
            query = query.order_by(
                column.desc() if descending else column.asc(), generic_instance.euid
            )
            rows = query.offset((page - 1) * page_size).limit(page_size + 1).all()
            items = [
                self._canonical_response(
                    session, share, manager=self._registry_share_manager(session, share)
                )
                for share in rows[:page_size]
            ]
            return {
                "items": items,
                "has_more": len(rows) > page_size,
                "page": page,
                "page_size": page_size,
                "incomplete": False,
            }

    def list_shares(self, *, limit=200, target_kind=None, target_euid=None):
        from daylily_tapdb import generic_instance, generic_instance_lineage
        from sqlalchemy import exists, literal, select

        self._require_sharing()
        with self.backend.session_scope(commit=False) as session:
            query = self._authorized_share_index_query(session)
            if target_kind:
                query = query.filter(
                    generic_instance.json_addl["target_kind"].astext == target_kind
                )
            if target_euid:
                from sqlalchemy.orm import aliased

                scope, member = aliased(generic_instance), aliased(generic_instance)
                scope_edge, target_edge = (
                    aliased(generic_instance_lineage),
                    aliased(generic_instance_lineage),
                )
                query = query.filter(
                    exists(
                        select(literal(1))
                        .select_from(scope_edge)
                        .join(scope, scope.uid == scope_edge.child_instance_uid)
                        .join(target_edge, target_edge.parent_instance_uid == scope.uid)
                        .join(member, member.uid == target_edge.child_instance_uid)
                        .where(
                            scope_edge.parent_instance_uid == generic_instance.uid,
                            scope_edge.relationship_type == "share_revision",
                            scope_edge.is_deleted.is_(False),
                            scope.is_deleted.is_(False),
                            scope.type == "share_revision",
                            scope.json_addl["policy_revision"].astext
                            == generic_instance.json_addl["policy_revision"].astext,
                            target_edge.relationship_type == "share_revision_target",
                            target_edge.is_deleted.is_(False),
                            member.is_deleted.is_(False),
                            member.euid == target_euid,
                        )
                    ).correlate(generic_instance)
                )
            rows = (
                query.order_by(generic_instance.created_dt.desc(), generic_instance.euid)
                .limit(max(1, min(int(limit), 2000)))
                .all()
            )
            return [
                self._canonical_response(
                    session, share, manager=self._registry_share_manager(session, share)
                )
                for share in rows
            ]

    def modify_registry_share(self, euid, changes):
        body = self._modify_registry_share(euid, changes)
        body["notifications"] = self._dispatch_share_notifications(euid)
        return body

    def _modify_registry_share(self, euid, changes):
        from dewey_service.services.share_policy import expiry, normalized_policy

        self._require_sharing()
        allowed = {
            "report_bundles",
            "name",
            "purpose",
            "grants",
            "include_patterns",
            "exclude_patterns",
            "denied_emails",
            "delivery_modes",
            "expires_at",
            "policy_revision",
            "allowed_users",
            "allowed_domains",
            "target_kind",
            "target_euid",
            "targets",
            "audience",
            "content_mode",
            "read_mode",
            "report_entrypoint",
            "report_bundle_root",
        }
        if set(changes) - allowed or type(changes.get("policy_revision")) is not int:
            raise ValueError("Supported changes and the reviewed policy_revision are required")
        with self.backend.session_scope(commit=True) as session:
            share = self._canonical_share(session, euid, lock=True)
            if not self._registry_share_manager(session, share):
                raise HTTPException(403, "Share management permission required")
            data = normalize_instance_payload(share)
            if changes["policy_revision"] != data["policy_revision"]:
                raise HTTPException(409, "Share policy changed; reload before editing")
            if data["status"] != "active" or expiry(data["expires_at"]) <= datetime.now(
                timezone.utc
            ):
                raise ValueError(
                    "Inactive shares require the explicit revive action with new expiration and recipient reauthorization"
                )
            old_emails = self._explicit_notification_emails(
                [
                    normalize_instance_payload(g)
                    for g in self._share_grants(session, share)
                    if normalize_instance_payload(g).get("policy_revision")
                    == data["policy_revision"]
                ],
                data["denied_emails"],
            )
            old_members = self._share_members(session, share)
            merged = {**data, **changes}
            target_change = bool({"targets", "target_kind", "target_euid"} & changes.keys())
            if data.get("atlas_commercial_release"):
                raise HTTPException(
                    409, "Use revocation or a new signed Atlas release to change this policy"
                )
            if data.get("read_mode") == "locked" and merged.get("read_mode") != "locked":
                raise HTTPException(409, "Issue a separate working view to follow current content")
            if target_change:
                if "targets" in changes and "target_kind" not in changes:
                    merged.update(target_kind="mixed_set", target_euid=None)
                expanded = self._expand_share_targets(
                    session,
                    target_kind=merged["target_kind"],
                    target_euid=merged.get("target_euid"),
                    targets=merged.get("targets"),
                )
                members = [
                    self._registry_record(session, m["artifact_euid"], action="share")
                    for m in expanded
                ]
                if not members:
                    raise ValueError(
                        "Share must retain at least one target; revoke it to remove all access"
                    )
            else:
                members = old_members
            self._assert_share_delegation(session, members)
            if "grants" not in changes and not (
                {"allowed_users", "allowed_domains"} & changes.keys()
            ):
                grant_data = []
                old_ids, new_ids = {m.euid for m in old_members}, {m.euid for m in members}
                for grant in self._share_grants(session, share):
                    rule = normalize_instance_payload(grant)
                    if (
                        rule.get("status") != "active"
                        or rule.get("policy_revision") != data["policy_revision"]
                        or rule["recipient_type"] == "registered"
                    ):
                        continue
                    ids = {t.euid for t in self._grant_targets(session, grant)}
                    ids = new_ids if ids == old_ids else ids & new_ids
                    if not ids:
                        continue
                    value = _grant_policy_payload(rule)
                    value["grant_euid"] = grant.euid
                    value["target_euids"] = sorted(ids)
                    grant_data.append(value)
                merged["grants"] = grant_data
            # Replacing convenience recipient lists must not retain stale grants.
            elif "grants" not in changes:
                merged.pop("grants", None)
                merged["allowed_users"] = changes.get("allowed_users", [])
                merged["allowed_domains"] = changes.get("allowed_domains", [])
            creator = self._share_creator(session, share)
            scope = lifetime_policy(creator, merged)
            raw_deadline = changes.get("expires_at", data["expires_at"])
            if (
                "expires_at" not in changes
                and raw_deadline is None
                and not scope["indefinite_allowed"]
            ):
                raw_deadline = UNSET
            deadline = self._normalize_share_expiry(raw_deadline, policy=scope)
            if "grants" not in changes and merged.get("grants") is not None:
                for value in merged["grants"]:
                    if value["expires_at"] == data["expires_at"] or expiry(
                        value["expires_at"]
                    ) > expiry(deadline):
                        value["expires_at"] = deadline
            policy = normalized_policy(
                merged, share_expiry=deadline, member_euids=[m.euid for m in members]
            )
            self._validate_report_selection(policy, members, session=session)
            grants = policy.pop("grants")
            revision = data["policy_revision"] + 1
            previous = [
                g
                for g in self._share_grants(session, share)
                if g.json_addl.get("status") == "active"
                and g.json_addl.get("policy_revision") == data["policy_revision"]
            ]
            for grant in previous:
                if normalize_instance_payload(grant).get("status") == "active":
                    self.backend.update_instance_json(session, grant, {"status": "superseded"})
            self._write_share_revision(
                session, share, members, revision, policy={**policy, "expires_at": deadline}
            )
            self._write_grants(session, share, grants, members, revision, previous)
            for member in members:
                self.backend.create_lineage(
                    session, parent=member, child=share, relationship_type="has_share"
                )
            self.backend.update_instance_json(
                session,
                share,
                {
                    **policy,
                    "policy_revision": revision,
                    "expires_at": deadline,
                    "name": merged.get("name"),
                    "purpose": merged.get("purpose"),
                    "target_kind": merged["target_kind"],
                    "target_euid": merged.get("target_euid"),
                    "targets": merged.get("targets", []),
                    "member_count": len(members),
                    "creator_email_verified": creator["email_verified"],
                    "creator_service": creator["service"],
                },
            )
            self._event(
                session,
                share,
                event_type="policy_updated",
                decision="change",
                details={"policy_revision": revision},
            )
            session.refresh(share)
            self._prepare_share_notifications(session, share, grants, old_emails)
            return self._canonical_response(session, share, manager=True)

    def revoke_share_grant(self, share_euid, grant_euid, *, policy_revision, reason=None):
        self._require_sharing()
        with self.backend.session_scope(commit=True) as session:
            share = self._canonical_share(session, share_euid, lock=True)
            if not self._registry_share_manager(session, share):
                raise HTTPException(403, "Share management permission required")
            data = normalize_instance_payload(share)
            if data["policy_revision"] != policy_revision:
                raise HTTPException(409, "Share policy changed; reload")
            grants = self._share_grants(session, share)
            selected_grant = next(
                (
                    g
                    for g in grants
                    if g.euid == grant_euid
                    and normalize_instance_payload(g).get("status") == "active"
                    and normalize_instance_payload(g).get("policy_revision") == policy_revision
                ),
                None,
            )
            if selected_grant is None:
                raise DeweyNotFoundError("Current grant not found")
            if normalize_instance_payload(selected_grant)["recipient_type"] == "registered":
                raise ValueError(
                    "Change audience to recipients to remove public-with-registration access"
                )
            revision, members = policy_revision + 1, self._share_members(session, share)
            remaining = []
            for grant in grants:
                rule = normalize_instance_payload(grant)
                if rule.get("status") != "active" or rule.get("policy_revision") != policy_revision:
                    continue
                self.backend.update_instance_json(
                    session,
                    grant,
                    {
                        "status": "revoked" if grant.euid == grant_euid else "superseded",
                        "revoked_at": utc_now_iso() if grant.euid == grant_euid else None,
                    },
                )
                if grant.euid != grant_euid:
                    remaining.append(
                        {
                            **_grant_policy_payload(rule),
                            "grant_euid": grant.euid,
                            "target_euids": [t.euid for t in self._grant_targets(session, grant)],
                        }
                    )
            self._write_share_revision(
                session,
                share,
                members,
                revision,
                policy=normalize_instance_payload(self._share_revision(session, share))["policy"],
            )
            self._write_grants(session, share, remaining, members, revision, grants)
            self.backend.update_instance_json(session, share, {"policy_revision": revision})
            self._event(
                session,
                share,
                event_type="recipient_revoked",
                decision="revoke",
                grant=selected_grant,
                details={"reason": reason, "policy_revision": revision},
            )
            session.refresh(share)
            return self._canonical_response(session, share, manager=True)

    def revoke_share(self, share_euid, *, revoked_by=None, reason=None, policy_revision=None):
        self._require_sharing()
        with self.backend.session_scope(commit=True) as session:
            share = self._canonical_share(session, share_euid, lock=True)
            if not self._registry_share_manager(session, share):
                raise HTTPException(403, "Share management permission required")
            data = normalize_instance_payload(share)
            if policy_revision is None or data["policy_revision"] != policy_revision:
                raise HTTPException(409, "The current policy_revision is required")
            members = self._share_members(session, share)
            self._write_share_revision(
                session,
                share,
                members,
                policy_revision + 1,
                policy={
                    **normalize_instance_payload(self._share_revision(session, share))["policy"],
                    "status": "revoked",
                },
            )
            self.backend.update_instance_json(
                session,
                share,
                {
                    "status": "revoked",
                    "policy_revision": policy_revision + 1,
                    "revoked_at": utc_now_iso(),
                    "revoked_by": principal().subject,
                    "revocation_reason": reason,
                },
            )
            self._event(
                session,
                share,
                event_type="revoked",
                decision="revoke",
                details={"reason": reason, "policy_revision": policy_revision + 1},
            )
            session.refresh(share)
            return self._canonical_response(session, share, manager=True)

    def list_share_audit(self, share_euid, *, limit=200, continuation_token=None):
        from daylily_tapdb import generic_instance, generic_instance_lineage
        from sqlalchemy import and_, or_

        self._require_sharing()
        with self.backend.session_scope(commit=False) as session:
            share = self._canonical_share(session, share_euid)
            if not self._registry_share_manager(session, share):
                raise HTTPException(403, "Share management permission required")
            query = (
                session.query(generic_instance)
                .join(
                    generic_instance_lineage,
                    generic_instance_lineage.child_instance_uid == generic_instance.uid,
                )
                .filter(
                    generic_instance_lineage.parent_instance_uid == share.uid,
                    generic_instance_lineage.relationship_type == "share_event",
                    generic_instance_lineage.is_deleted.is_(False),
                    generic_instance.is_deleted.is_(False),
                    generic_instance.type == "share_event",
                )
            )
            if continuation_token:
                cursor = query.filter(generic_instance.euid == continuation_token).first()
                if cursor is None:
                    raise ValueError("Unknown audit continuation token")
                query = query.filter(
                    or_(
                        generic_instance.created_dt > cursor.created_dt,
                        and_(
                            generic_instance.created_dt == cursor.created_dt,
                            generic_instance.euid > cursor.euid,
                        ),
                    )
                )
            limit = max(1, min(int(limit), 200))
            rows = (
                query.order_by(generic_instance.created_dt, generic_instance.euid)
                .limit(limit + 1)
                .all()
            )
            more = len(rows) > limit
            page = [
                {
                    **normalize_instance_payload(e),
                    "euid": e.euid,
                    "euid_spec_version": binding_spec_version(e.euid_spec_version),
                    "tenant_id": str(e.tenant_id) if e.tenant_id else None,
                }
                for e in rows[:limit]
            ]
            return {
                "share_euid": share.euid,
                "euid_spec_version": binding_spec_version(share.euid_spec_version),
                "items": page,
                "continuation_token": page[-1]["euid"] if more and page else None,
                "incomplete": more,
            }

    def _listing_cursor(self, session, share, continuation_token, context):
        from dewey_service.registry_access import OPERATION_TEMPLATE

        if not continuation_token:
            return {"member_index": 0, "s3_token": None}
        row = self.backend.find_by_euid(
            session, template_code=OPERATION_TEMPLATE, euid=continuation_token
        )
        if row is None:
            raise ValueError("Unknown continuation token")
        data = normalize_instance_payload(row)
        if (
            data.get("operation") != "share_listing_cursor"
            or data.get("actor") != principal().subject
            or data.get("context") != context
        ):
            raise HTTPException(
                409, "Listing cursor differs from current viewer, policy or selection"
            )
        from dewey_service.services.share_policy import expiry

        if expiry(data["expires_at"]) <= datetime.now(timezone.utc):
            raise HTTPException(410, "Listing cursor expired")
        parents = self.backend.list_parents(
            session, child=row, relationship_type="share_listing_cursor"
        )
        if not any(p.euid == share.euid for p in parents):
            # Parent visibility is independent of grant authority; check the exact native lineage.
            from daylily_tapdb import generic_instance_lineage

            if (
                not session.query(generic_instance_lineage.uid)
                .filter_by(
                    parent_instance_uid=share.uid,
                    child_instance_uid=row.uid,
                    relationship_type="share_listing_cursor",
                    is_deleted=False,
                )
                .first()
            ):
                raise ValueError("Cursor does not belong to this share")
        return data["position"]

    def _save_listing_cursor(self, session, share, context, position):
        from dewey_service.registry_access import OPERATION_TEMPLATE

        row = self.backend.create_instance(
            session,
            template_code=OPERATION_TEMPLATE,
            name="Share listing cursor",
            json_addl={
                "operation": "share_listing_cursor",
                "actor": principal().subject,
                "context": context,
                "position": position,
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
            },
        )
        self.backend.create_lineage(
            session, parent=share, child=row, relationship_type="share_listing_cursor"
        )
        return row.euid

    def list_share_contents(
        self, share_euid, *, target_euid=None, prefix="", limit=200, continuation_token=None
    ):
        from dewey_service.storage import storage_authorization_context

        self.get_share(share_euid)
        limit = max(1, min(int(limit), 200))
        if not isinstance(prefix, str) or "\x00" in prefix:
            raise ValueError("prefix must be literal root-relative S3 text")
        with self.backend.session_scope(commit=True) as session:
            share = self._canonical_share(session, share_euid)
            data = normalize_instance_payload(share)
            members = sorted(self._share_members(session, share), key=lambda m: m.euid)
            if target_euid:
                members = [m for m in members if m.euid == target_euid]
                if not members:
                    raise HTTPException(403, "Target is outside this share")
            context = self._fingerprint(
                {
                    "share": share.euid,
                    "revision": data["policy_revision"],
                    "target": target_euid,
                    "prefix": prefix,
                    "limit": limit,
                    "locations": [
                        {
                            key: value
                            for key, value in self._artifact_member_from_instance(
                                member, bundle_policy=data
                            ).items()
                            if key
                            in {"artifact_euid", "location_revision", "bucket", "key", "version_id"}
                        }
                        for member in members
                    ],
                }
            )
            position = self._listing_cursor(session, share, continuation_token, context)
            index, s3_token = position["member_index"], position["s3_token"]
            items = []
            scanned = 0
            while index < len(members) and len(items) < limit and scanned < 1000:
                member = self._artifact_member_from_instance(members[index], bundle_policy=data)
                if member["target_kind"] == "artifact_object":
                    candidates = [
                        {"key": member["key"], "size": member.get("size"), "relative_key": ""}
                    ]
                    next_s3 = None
                else:
                    root = member["key"] + prefix

                    def scope(bucket, key, action):
                        if bucket != member["bucket"] or key != root or action != "metadata":
                            raise HTTPException(403, "Storage request exceeds share listing scope")

                    with storage_authorization_context(scope):
                        page = self._require_storage().list_share_candidates(
                            bucket=member["bucket"],
                            prefix=root,
                            limit=min(limit - len(items), 1000 - scanned),
                            continuation_token=s3_token,
                            request_payer=self._request_payer_for_bucket(member["bucket"]),
                        )
                    candidates = [
                        {
                            "key": obj.key,
                            "size": obj.size,
                            "relative_key": obj.key[len(member["key"]) :],
                        }
                        for obj in page["objects"]
                    ]
                    next_s3 = page["next_continuation_token"]
                for candidate in candidates:
                    scanned += 1
                    if (
                        member["target_kind"] == "artifact_prefix"
                        and candidate["relative_key"] == ""
                        and candidate["size"] == 0
                    ):
                        continue
                    if (
                        prefix
                        and member["target_kind"] == "artifact_object"
                        and not member["filename"].startswith(prefix)
                    ):
                        continue
                    try:
                        receipt = self._evaluate_share(
                            session,
                            share,
                            members[index].euid,
                            candidate["relative_key"],
                            "metadata",
                        )
                    except HTTPException as exc:
                        if exc.status_code in {403, 410}:
                            continue
                        raise
                    items.append(
                        {
                            "target_euid": members[index].euid,
                            "kind": "object",
                            "name": candidate["relative_key"] or receipt["filename"],
                            "relative_key": candidate["relative_key"],
                            "size": candidate["size"],
                            "grant_euid": receipt["grant_euid"],
                            "location_revision": receipt["location_revision"],
                        }
                    )
                if next_s3:
                    s3_token = next_s3
                else:
                    index += 1
                    s3_token = None
            more = index < len(members)
            token = (
                self._save_listing_cursor(
                    session, share, context, {"member_index": index, "s3_token": s3_token}
                )
                if more
                else None
            )
            self._event(
                session,
                share,
                event_type="contents",
                decision="allow",
                details={"policy_revision": data["policy_revision"]},
            )
            return {
                "share_euid": share.euid,
                "items": items,
                "continuation_token": token,
                "incomplete": more,
            }

    def preview_share_selection(self, euid, payload):
        from dewey_service.services.share_policy import expiry, normalized_policy, selected

        self._require_sharing()
        with self.backend.session_scope(commit=False) as session:
            target = self._registry_record(session, euid, action="share")
            kind = (
                "artifact_set"
                if target.type == "artifact_set"
                else "artifact_" + normalize_instance_payload(target)["storage_kind"]
            )
            members = self._expand_share_targets(session, target_kind=kind, target_euid=euid)
            deadline = self._normalize_share_expiry(
                payload.get("expires_at", UNSET),
                policy=lifetime_policy(self._new_share_creator(), payload),
            )
            policy = normalized_policy(
                payload, share_expiry=deadline, member_euids=[m["artifact_euid"] for m in members]
            )
            items = []
            incomplete = False
            for member in members:
                self._registry_record(session, member["artifact_euid"], action="share")
                if member["target_kind"] == "artifact_object":
                    candidates = [("", member["filename"], member.get("size"))]
                else:
                    # Preview uses the manager's independent storage authorization.
                    page = self._require_storage().list_share_candidates(
                        bucket=member["bucket"], prefix=member["key"], limit=200
                    )
                    candidates = [
                        (o.key[len(member["key"]) :], o.key[len(member["key"]) :], o.size)
                        for o in page["objects"]
                    ]
                    incomplete = incomplete or bool(page["next_continuation_token"])
                for relative, path, size in candidates:
                    if not selected(path, policy["include_patterns"], policy["exclude_patterns"]):
                        continue
                    matching = [
                        g
                        for g in policy["grants"]
                        if member["artifact_euid"] in g["target_euids"]
                        and expiry(g["expires_at"]) > datetime.now(timezone.utc)
                        and selected(path, g["include_patterns"], g["exclude_patterns"])
                    ]
                    if not matching:
                        continue
                    try:
                        self._protected_share_path(
                            session,
                            member["bucket"],
                            member["key"] + relative if relative else member["key"],
                            action="metadata",
                        )
                    except HTTPException as exc:
                        if exc.status_code == 403:
                            continue
                        raise
                    items.append(
                        {
                            "target_euid": member["artifact_euid"],
                            "kind": "object",
                            "name": path,
                            "relative_key": relative,
                            "size": size,
                        }
                    )
                    if len(items) >= 200:
                        incomplete = True
                        break
                if len(items) >= 200:
                    break
            return {"items": items, "continuation_token": None, "incomplete": incomplete}

    def create_share_access_package(self, share_euid, *, delivery_mode="gateway", **kwargs):
        if delivery_mode != "gateway":
            raise HTTPException(410, "Raw S3 delivery was removed; use authenticated /fetch URLs")
        from dewey_service.services.share_policy import expiry

        data = self.get_share(share_euid)
        if data["status"] != "active" or expiry(data["expires_at"]) <= datetime.now(timezone.utc):
            raise HTTPException(410, "Inactive shares cannot issue access packages")
        pins = f"policy_revision={data['policy_revision']}&activation_generation={data.get('activation_generation', 0)}"
        return {
            "share_euid": share_euid,
            "delivery_mode": "gateway",
            "policy_revision": data["policy_revision"],
            "activation_generation": data.get("activation_generation", 0),
            "browser_path": f"/fetch/{share_euid}?{pins}",
            "manifest_path": f"/fetch/{share_euid}?format=manifest&{pins}",
            "archive_path": f"/fetch/{share_euid}?format=tar&{pins}",
            "authority": "Current verified identity and current recipient grants are required on every request; these paths are not bearer credentials",
        }

    def presign_share_object(self, *args, **kwargs):
        raise HTTPException(410, "Raw S3 presigns were removed; use authenticated /fetch URLs")

    def create_share_root(
        self,
        *,
        root_uri: str,
        name: str | None,
        purpose: str | None,
        owner_email: str | None,
        allowed_delivery_modes: list[str] | None,
        idempotency_key: str,
    ) -> tuple[int, dict[str, Any]]:
        bucket, prefix, normalized_uri = self._parse_share_s3_uri(
            root_uri,
            require_prefix=True,
        )
        self._require_sharing()
        if not principal().writable:
            raise HTTPException(403, "Share root creation requires write access")
        modes = _clean_list(allowed_delivery_modes) or ["gateway"]
        invalid_modes = sorted(set(modes) - SHARE_DELIVERY_MODES)
        if invalid_modes:
            raise ValueError("unsupported delivery modes: " + ", ".join(invalid_modes))
        payload = {
            "root_uri": normalized_uri,
            "bucket": bucket,
            "prefix": prefix,
            "name": str(name or "").strip() or None,
            "purpose": str(purpose or "").strip() or None,
            "owner_email": str(owner_email or "").strip().lower() or None,
            "allowed_delivery_modes": modes,
        }
        fingerprint = self._fingerprint(payload)
        with self.backend.session_scope(commit=True) as session:
            replay = self._idempotency_replay(
                session,
                operation="share_root.create",
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return replay.status_code, replay.response
            root = self.backend.create_instance(
                session,
                template_code=SHARE_ROOT_TEMPLATE,
                name=payload["name"] or f"share_root:{normalized_uri}",
                json_addl={
                    **payload,
                    "status": "active",
                    "created_at": utc_now_iso(),
                    "auto_register_children": False,
                },
            )
            body = self._share_root_response(root)
            self._store_idempotency(
                session,
                operation="share_root.create",
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
                status_code=201,
                response=body,
            )
            return 201, body

    def list_share_roots(self, *, limit: int = 200) -> list[dict[str, Any]]:
        self._require_sharing()
        if not principal().writable:
            raise HTTPException(403, "Share root management requires write access")
        with self.backend.session_scope(commit=False) as session:
            rows = self.backend.list_by_template(
                session,
                template_code=SHARE_ROOT_TEMPLATE,
                limit=max(1, min(limit, 2000)),
            )
            return [self._share_root_response(row) for row in rows]

    def create_share_root_subset(
        self,
        share_root_euid: str,
        *,
        targets: list[dict[str, Any]],
        name: str | None,
        purpose: str | None,
        owner_email: str | None,
        allowed_users: list[str] | None,
        allowed_domains: list[str] | None,
        allowed_groups: list[str] | None,
        delivery_modes: list[str] | None,
        expires_at=UNSET,
        ttl_seconds: int | None = None,
        idempotency_key: str,
        grants: list[dict[str, Any]] | None = None,
        include_patterns: list[str] | None = None,
        exclude_patterns: list[str] | None = None,
        denied_emails: list[str] | None = None,
        audience="recipients",
        content_mode="download",
        read_mode=None,
        report_entrypoint=None,
        report_bundle_root="",
    ) -> tuple[int, dict[str, Any]]:
        self._require_sharing()
        with self.backend.session_scope(commit=False) as session:
            root = self.backend.find_by_euid(
                session,
                template_code=SHARE_ROOT_TEMPLATE,
                euid=str(share_root_euid or "").strip(),
            )
            if root is None:
                raise DeweyNotFoundError(f"Share root not found: {share_root_euid}")
            root_payload = normalize_instance_payload(root)
            requested_modes = delivery_modes if delivery_modes is not None else ["gateway"]
            if set(requested_modes) - set(root_payload.get("allowed_delivery_modes", [])):
                raise ValueError("Delivery mode exceeds this share root permission")
            root_bucket = str(root_payload.get("bucket") or "")
            root_prefix = str(root_payload.get("prefix") or "")
            members = self._expand_share_targets(
                session,
                target_kind="mixed_set",
                targets=targets,
            )
            for member in members:
                if str(member["bucket"]) != root_bucket or not str(member["key"]).startswith(
                    root_prefix
                ):
                    raise ValueError("subset target is outside the registered share root")
        return self.create_share(
            target_kind="mixed_set",
            target_euid=None,
            targets=targets,
            name=name,
            purpose=purpose,
            owner_email=owner_email,
            allowed_users=allowed_users,
            allowed_domains=allowed_domains,
            allowed_groups=allowed_groups,
            delivery_modes=delivery_modes,
            expires_at=expires_at,
            ttl_seconds=ttl_seconds,
            idempotency_key=idempotency_key,
            grants=grants,
            include_patterns=include_patterns,
            exclude_patterns=exclude_patterns,
            denied_emails=denied_emails,
            audience=audience,
            content_mode=content_mode,
            read_mode=read_mode,
            report_entrypoint=report_entrypoint,
            report_bundle_root=report_bundle_root,
        )

    def _normalize_expiry(self, expires_at: str | None, ttl_seconds: int | None = None) -> str:
        clean = str(expires_at or "").strip()
        if clean:
            try:
                parsed = datetime.fromisoformat(clean.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("expires_at must be ISO8601") from exc
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise ValueError("expires_at must include a timezone")
            return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

        ttl_value = (
            self.default_share_ttl_seconds if ttl_seconds is None else max(60, int(ttl_seconds))
        )
        auto = datetime.now(timezone.utc) + timedelta(seconds=ttl_value)
        return auto.isoformat().replace("+00:00", "Z")
