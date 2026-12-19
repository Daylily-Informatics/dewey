"""TapDB backend wiring for Dewey artifact persistence."""

from __future__ import annotations

import datetime as dt
import inspect
from contextlib import contextmanager
from hashlib import sha256
from itertools import batched
from pathlib import Path
from time import monotonic
from typing import Any, Generator, Optional, cast

from daylily_tapdb import (
    InstanceFactory,
    TemplateManager,
    generic_instance,
    generic_instance_lineage,
)
from daylily_tapdb.euid import HISTORICAL_SPEC_VERSION, binding_spec_version
from daylily_tapdb.issuance import profile_from_config
from daylily_tapdb.revisions import RevisionConflict
from daylily_tapdb.services.object_operations import (
    ObjectSelector,
    soft_delete_object,
    update_object,
)
from daylily_tapdb.web.runtime import RuntimeDBConnection, get_db
from fastapi import HTTPException
from sqlalchemy import and_, func, text, tuple_
from sqlalchemy.orm import Session

from dewey_service.audit import creation_audit_fields, transaction_attribution, update_audit_fields
from dewey_service.integrations.tapdb_runtime import ensure_tapdb_version, load_runtime_config
from dewey_service.performance import instrument_engine, measure
from dewey_service.registry_access import (
    OPERATION_TEMPLATE,
    POLICY_TEMPLATE,
    TOKEN_TEMPLATE,
    Principal,
    default_policy,
    maintenance_mode,
    principal,
    require_record,
    visibility_clause,
)
from dewey_service.settings import get_settings
from dewey_service.ui_metadata import resolve_package_version

SERVICE_VERSION = resolve_package_version()

# A second login on Dewey's existing target. Never change the process-wide
# TapDB context, which also serves ordinary requests and background work.
_OWY_SHARED_TARGET_FIELDS = (
    "client_id",
    "database_name",
    "engine_type",
    "host",
    "hostaddr",
    "port",
    "server_port",
    "region",
    "cluster_identifier",
    "ssl",
    "sslrootcert",
    "database",
    "schema_name",
    "domain_code",
    "owner_repo_name",
    "issuance_profile",
)


def lock_advisory_keys(session, keys):
    """Acquire the existing transaction locks in the caller's stable coordinate order."""
    if keys:
        session.execute(
            text(
                "SELECT pg_advisory_xact_lock(k) FROM "
                "(SELECT k FROM unnest(CAST(:keys AS bigint[])) WITH ORDINALITY AS locks(k,n) ORDER BY n) ordered"
            ),
            {"keys": keys},
        )


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def sha256_json(value: Any) -> str:
    payload = str(value).encode("utf-8")
    return sha256(payload).hexdigest()


def validate_instance_envelope(payload: Any) -> dict[str, Any]:
    """Require TapDB's object properties while retaining Dewey's flat app fields."""
    if not isinstance(payload, dict) or not isinstance(payload.get("properties"), dict):
        raise ValueError("Dewey instances require json_addl.properties to be an object")
    properties = payload["properties"]
    if any(
        key in {"object_euid", "target_object_euid"} or key.endswith("_object_euid")
        for key in properties
    ):
        raise ValueError("External relationships require canonical TapDB XRF lineage")
    external_payload = properties.get("external_payload")
    if isinstance(external_payload, dict) and "tapdb_graph" in external_payload:
        raise ValueError("Metadata tapdb_graph is unsupported; use canonical TapDB XRF lineage")
    return dict(payload)


def _artifact_storage_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Separate submitted producer attribution from TapDB relationships.

    The API accepts opaque identifiers including PubMed IDs. Only an owning
    registration with a typed target can assert a relationship through XRF
    lineage. TapDB reserves *_object_euid even when its value is null.
    """
    payload = dict(data)
    identifier = payload.pop("producer_object_euid")
    if identifier is None:
        payload.pop("producer_attribution", None)
    else:
        payload["producer_attribution"] = {"identifier": identifier}
    return payload


def _parse_template_code(template_code: str) -> tuple[str, str, str, str]:
    parts = template_code.strip("/").split("/")
    if len(parts) != 4:
        raise ValueError(f"Invalid template code: {template_code}")
    return parts[0], parts[1], parts[2], parts[3]


HISTORICAL_TEMPLATE_PREFIX = "DGX"
ARTIFACT_TEMPLATE = "data/artifact/generic/1.0/"
ARTIFACT_SET_TEMPLATE = "data/artifact_set/generic/1.0/"
SHARE_TEMPLATE = "access/share/generic/1.0/"
SHARE_GRANT_TEMPLATE = "access/share_grant/generic/1.0/"
SHARE_EVENT_TEMPLATE = "operational/share_event/generic/1.0/"
SHARE_ROOT_TEMPLATE = "access/share_root/generic/1.0/"
SHARE_REVISION_TEMPLATE = "access/share_revision/generic/1.0/"
SHARE_ALIAS_TEMPLATE = "access/share_alias/generic/1.0/"
PREFIX_REVISION_TEMPLATE = "data/prefix_revision/generic/1.0/"
ARTIFACT_LOCATION_REVISION_TEMPLATE = "data/artifact_location_revision/generic/1.0/"
EXTERNAL_OBJECT_TEMPLATE = "integration/external_object/generic/1.0/"
EXTERNAL_OBJECT_RELATION_TEMPLATE = "integration/external_object_relation/generic/1.0/"
LITERATURE_SAVE_TEMPLATE = "access/literature_save/generic/1.0/"
ANOMALY_TEMPLATE = "operational/anomaly/generic/1.0/"
IDEMPOTENCY_TEMPLATE = "system/idempotency_request/generic/1.0/"
REGISTRATION_RECEIPT_TEMPLATE = "system/registration_receipt/generic/1.0/"
OUTBOX_EVENT_TEMPLATE = "system/outbox_event/generic/1.0/"


TEMPLATE_DEFINITIONS: tuple[str, ...] = (
    POLICY_TEMPLATE,
    TOKEN_TEMPLATE,
    OPERATION_TEMPLATE,
    ARTIFACT_TEMPLATE,
    ARTIFACT_SET_TEMPLATE,
    SHARE_TEMPLATE,
    SHARE_GRANT_TEMPLATE,
    SHARE_EVENT_TEMPLATE,
    SHARE_ROOT_TEMPLATE,
    SHARE_REVISION_TEMPLATE,
    SHARE_ALIAS_TEMPLATE,
    ARTIFACT_LOCATION_REVISION_TEMPLATE,
    PREFIX_REVISION_TEMPLATE,
    EXTERNAL_OBJECT_TEMPLATE,
    EXTERNAL_OBJECT_RELATION_TEMPLATE,
    LITERATURE_SAVE_TEMPLATE,
    ANOMALY_TEMPLATE,
    IDEMPOTENCY_TEMPLATE,
    REGISTRATION_RECEIPT_TEMPLATE,
    OUTBOX_EVENT_TEMPLATE,
)
BOOT_TEMPLATE_DEFINITIONS: tuple[str, ...] = (
    POLICY_TEMPLATE,
    TOKEN_TEMPLATE,
    OPERATION_TEMPLATE,
    ARTIFACT_TEMPLATE,
    ARTIFACT_SET_TEMPLATE,
    SHARE_TEMPLATE,
    SHARE_GRANT_TEMPLATE,
    SHARE_EVENT_TEMPLATE,
    SHARE_ROOT_TEMPLATE,
    SHARE_REVISION_TEMPLATE,
    SHARE_ALIAS_TEMPLATE,
    ARTIFACT_LOCATION_REVISION_TEMPLATE,
    PREFIX_REVISION_TEMPLATE,
    EXTERNAL_OBJECT_TEMPLATE,
    EXTERNAL_OBJECT_RELATION_TEMPLATE,
    LITERATURE_SAVE_TEMPLATE,
    ANOMALY_TEMPLATE,
    IDEMPOTENCY_TEMPLATE,
    REGISTRATION_RECEIPT_TEMPLATE,
    OUTBOX_EVENT_TEMPLATE,
)


class TapDBBackend:
    """TapDB-backed repository for Dewey domain entities."""

    def __init__(self, app_username: str = "dewey"):
        settings = get_settings()

        ensure_tapdb_version()
        cfg = load_runtime_config(settings)
        self.issuance_profile = profile_from_config(cfg)
        self.config_path = settings.tapdb_config_path
        self.settings = settings
        self.connection = get_db(settings.tapdb_config_path)
        self.connection.app_username = app_username
        self.domain_code = cfg["domain_code"]
        self.tenant_id = str(cfg.get("tenant_id") or "")
        self.templates = TemplateManager()
        self.factory = InstanceFactory(self.templates, domain_code=self.domain_code)
        self.observability = None

    def _owy_connection(self, actor: Principal, *, commit: bool) -> RuntimeDBConnection:
        scope = actor.owy_scope
        if (
            scope is None
            or scope.service not in {"owy", "bloom", "ursa"}
            or not actor.service
            or not actor.internal
            or actor.subject != scope.subject
            or actor.pool_rule_tenant is not None
            or actor.roles != (("READ_WRITE",) if scope.service == "owy" else ("READ_ONLY",))
            or actor.tenant_ids != (scope.tenant_id,)
            or str(actor.registry_tenant) != scope.tenant_id
            or scope.tenant_id != scope.bloom_tenant_id
            or (commit and scope.service != "owy")
        ):
            raise HTTPException(403, "Invalid OWY revision transaction scope")

        try:
            path = self.settings.owy_prefix_tapdb_config
            evaluator = self.settings.pool_rule_evaluator_tapdb_config
            if (
                not path
                or str(Path(path).resolve()) != path
                or Path(path) == Path(self.config_path).resolve()
                or (evaluator and Path(path) == Path(evaluator).resolve())
            ):
                raise ValueError("Invalid OWY runtime path")
            connection = get_db(path)
            # TapDB keeps the effective configuration on the connection
            # bundle. Inspect that exact binding, without reopening its file.
            main = self.connection._bundle.cfg
            cfg = connection._bundle.cfg
            if (
                connection._bundle.config_path != path
                or any(cfg.get(key) != main.get(key) for key in _OWY_SHARED_TARGET_FIELDS)
                or not cfg["user"]
                or cfg["user"] == main["user"]
                or cfg["operator_configured"] is not False
                or cfg["tenant_id"] != scope.tenant_id
                or cfg["additional_tenant_ids"] != []
                or cfg["allow_global_claims"] is not False
            ):
                raise ValueError("Invalid OWY runtime binding")
            return connection
        except Exception:
            # Parser diagnostics can contain the private YAML or credential.
            raise HTTPException(503, "Dedicated OWY database runtime unavailable") from None

    @contextmanager
    def session_scope(self, commit: bool = False) -> Generator[Session, None, None]:
        started = monotonic()
        success = False
        operation = self._operation_label()
        try:
            from dewey_service.registry_access import current_principal

            actor = current_principal()
            read_only = False
            if actor and actor.owy_scope is not None:
                connection = self._owy_connection(actor, commit=commit)
                read_only = actor.owy_scope.service != "owy"
            elif actor and actor.pool_rule_tenant:
                path = self.settings.pool_rule_evaluator_tapdb_config
                if not path or not Path(path).is_absolute() or path == self.config_path:
                    raise HTTPException(
                        503, "A dedicated tenant-scoped evaluator database runtime is required"
                    )
                connection = get_db(path)
            else:
                connection = get_db(self.config_path)
            connection.app_username = self.connection.app_username
            connection.attribution = transaction_attribution(
                self.settings, operation, commit=commit
            )
            transaction = (
                connection.session_scope(commit=False, read_only=True)
                if read_only
                else connection.session_scope(commit=commit)
            )
            with measure("db_session_ms"), transaction as session:
                instrument_engine(session.get_bind())
                yield session
            success = True
        except RevisionConflict as exc:
            raise HTTPException(
                409, "TapDB revision conflict; reread and explicitly reconcile the change"
            ) from exc
        finally:
            if self.observability is not None:
                self.observability.record_db_operation(
                    label=operation,
                    duration_ms=(monotonic() - started) * 1000,
                    success=success,
                )

    @staticmethod
    def _external_lock_key(operation, key):
        return int.from_bytes(
            sha256(f"{operation}:{key}".encode()).digest()[:8], "big", signed=True
        )

    def lock_external_key(self, session: Session, *, operation: str, key: str) -> None:
        """Serialize one canonical operation key across service processes."""
        value = self._external_lock_key(operation, key)
        session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": value})

    def lock_external_keys(self, session, *, operation, keys):
        lock_advisory_keys(
            session, [self._external_lock_key(operation, key) for key in sorted(set(keys))]
        )

    def _operation_label(self) -> str:
        frame = inspect.currentframe()
        try:
            while frame is not None:
                code = frame.f_code
                filename = code.co_filename
                if (
                    "/dewey_service/services/" in filename and filename.endswith(".py")
                ) or filename.endswith("/dewey_service/service.py"):
                    return f"service:{code.co_name}"
                if filename.endswith("/dewey_service/app.py"):
                    return f"app:{code.co_name}"
                frame = frame.f_back
        finally:
            del frame
        return "tapdb_session"

    def ensure_templates(
        self,
        session: Session,
        template_codes: tuple[str, ...] = TEMPLATE_DEFINITIONS,
    ) -> None:
        missing = []
        for code in template_codes:
            template = self.templates.get_template(session, code, domain_code=self.domain_code)
            if template is None:
                missing.append(code)
            elif binding_spec_version(template.euid_spec_version) == HISTORICAL_SPEC_VERSION:
                # The allocator can change while an immutable v1 template remains active.
                if template.instance_prefix != HISTORICAL_TEMPLATE_PREFIX:
                    raise RuntimeError(f"Dewey template {code} must retain its DGX instance prefix")
            elif (
                self.issuance_profile.version != 2
                or not self.issuance_profile.accepts_template_prefix(
                    template.instance_prefix, coordinate=_parse_template_code(code)[:3]
                )
            ):
                raise RuntimeError(f"Dewey template {code} conflicts with its Meridian 2 role")
        if missing:
            joined = ", ".join(missing)
            raise RuntimeError(
                "Missing Dewey templates. Complete the reviewed external TapDB lifecycle "
                f"and preservation checks before starting Dewey: {joined}"
            )

    def create_instance(
        self,
        session: Session,
        *,
        template_code: str,
        name: str,
        json_addl: dict[str, Any],
        status: str = "active",
    ) -> generic_instance:
        if not isinstance(json_addl, dict):
            raise ValueError("Dewey instance payload must be an object")
        supplied_properties = json_addl.get("properties", {})
        if not isinstance(supplied_properties, dict):
            raise ValueError("Dewey instances require json_addl.properties to be an object")
        if {"action_groups", "audit_log"}.intersection(json_addl):
            raise ValueError("TapDB owns instance action_groups and audit_log")
        validate_instance_envelope({"properties": supplied_properties})
        template = self.templates.get_template(session, template_code, domain_code=self.domain_code)
        if template is None:
            raise RuntimeError(f"Missing template: {template_code}")

        from dewey_service.registry_access import current_principal

        current = current_principal()
        # The native allocator reads the owning registration's storage kind
        # on INSERT. Other metadata can still be finalized after allocation.
        allocation_properties = self._allocation_properties(template_code, json_addl)
        instance = self.factory.create_instance(
            session=session,
            template_code=template_code,
            name=name,
            properties=allocation_properties,
            create_children=False,
            tenant_id=(current.registry_tenant or current.pool_rule_tenant) if current else None,
        )
        envelope = validate_instance_envelope(instance.json_addl)
        for key in tuple(allocation_properties):
            envelope["properties"].pop(key, None)
        payload = {
            **envelope,
            **json_addl,
            **creation_audit_fields(),
            "properties": {**envelope["properties"], **supplied_properties},
        }
        self.update_persisted_fields(session, instance, {"json_addl": payload, "bstatus": status})
        if template_code in {ARTIFACT_TEMPLATE, ARTIFACT_SET_TEMPLATE} and not maintenance_mode():
            actor = principal()
            managed_annotation = (
                actor.annotation_upload
                and template_code == ARTIFACT_TEMPLATE
                and json_addl.get("metadata", {}).get("annotation_owner_subject") == actor.subject
                and json_addl.get("producer_system") == "kahlo"
            )
            if not actor.writable and not managed_annotation:
                raise PermissionError("Registry write permission is required")
            policy = self.create_instance(
                session,
                template_code=POLICY_TEMPLATE,
                name=f"Access for {instance.euid}",
                json_addl=default_policy(actor),
            )
            self.create_lineage(
                session, parent=instance, child=policy, relationship_type="registry_policy"
            )
        return instance

    @staticmethod
    def _allocation_properties(template_code: str, data: dict[str, Any]) -> dict[str, str]:
        if template_code == ARTIFACT_TEMPLATE and "storage_kind" in data:
            kind = data["storage_kind"]
            if kind not in {"prefix", "object"}:
                raise ValueError("An artifact registration requires storage_kind object or prefix")
            return {"storage_kind": kind}
        return {}

    def claim_global_instance(
        self, session, *, template_code, identity_key, name, json_addl, command_evidence
    ):
        """Claim through TapDB without committing the caller's transaction."""
        from daylily_tapdb import IdentityScope
        from daylily_tapdb.factory.instance import IdentityClaimOutcome

        claim = self.factory.claim_instance_by_identity(
            session,
            template_code=template_code,
            identity_key=identity_key,
            name=name,
            scope=IdentityScope.GLOBAL,
            properties=self._allocation_properties(template_code, json_addl),
            command_evidence=command_evidence,
            create_children=False,
        )
        created = claim.outcome is IdentityClaimOutcome.CREATED
        if created:
            self.update_instance_json(
                session,
                claim.instance,
                {
                    **json_addl,
                    **creation_audit_fields(),
                },
            )
            self.update_persisted_fields(session, claim.instance, {"bstatus": "active"})
        return claim.instance, created

    def update_instance_json(
        self,
        session: Session,
        instance: generic_instance,
        updates: dict[str, Any],
        *,
        expected_revision: int | None = None,
    ) -> None:
        if instance.type in {"artifact", "artifact_set"} and not maintenance_mode():
            derived = {"share_status", "share_last_issued_at"}
            require_record(
                self, session, instance, "metadata" if set(updates) <= derived else "edit"
            )
        payload = validate_instance_envelope(instance.json_addl)
        payload.update(updates)
        payload.update(update_audit_fields())
        self.update_persisted_fields(
            session,
            instance,
            {"json_addl": validate_instance_envelope(payload)},
            expected_revision=expected_revision,
        )

    def update_persisted_fields(
        self, session, instance, changes, *, expected_revision: int | None = None
    ):
        """Apply the proposal against the revision observed before native locking."""
        # This is the common write boundary for new registrations, claims and
        # subsequent edits. Preserve the storage shape of historical records.
        if (
            "json_addl" in changes
            and instance.type == "artifact"
            and "producer_object_euid" in changes["json_addl"]
            and "producer_object_euid" not in instance.json_addl
        ):
            changes = {**changes, "json_addl": _artifact_storage_payload(changes["json_addl"])}
        expected = instance.record_revision if expected_revision is None else expected_revision
        update_object(
            session,
            ObjectSelector(
                euid=instance.euid,
                record_type="lineage"
                if isinstance(instance, generic_instance_lineage)
                else "instance",
            ),
            changes,
            actor=self.connection.app_username,
            dry_run=False,
            expected_revision=expected,
        )

    def delete_persisted(self, session, instance):
        expected = instance.record_revision
        soft_delete_object(
            session,
            ObjectSelector(
                euid=instance.euid,
                record_type="lineage"
                if isinstance(instance, generic_instance_lineage)
                else "instance",
            ),
            actor=self.connection.app_username,
            dry_run=False,
            expected_revision=expected,
        )

    def _template_query(
        self,
        session: Session,
        *,
        template_code: str,
        for_update: bool = False,
        batch_ancestors: bool = False,
    ):
        template = self.templates.get_template(session, template_code, domain_code=self.domain_code)
        if template is None:
            return None
        query = session.query(generic_instance).filter(
            generic_instance.template_uid == template.uid,
            generic_instance.type == template.type,
            generic_instance.is_deleted.is_(False),
            visibility_clause(
                session, generic_instance, types=(template.type,), batch_ancestors=batch_ancestors
            ),
        )
        if for_update:
            query = query.with_for_update()
        return query

    def find_by_euid(
        self,
        session: Session,
        *,
        template_code: str,
        euid: str,
        for_update: bool = False,
    ) -> Optional[generic_instance]:
        if not euid:
            return None
        query = self._template_query(session, template_code=template_code, for_update=for_update)
        if query is None:
            return None
        return query.filter(generic_instance.euid == euid).first()

    def find_by_json_field(
        self,
        session: Session,
        *,
        template_code: str,
        field: str,
        value: str,
        for_update: bool = False,
    ) -> Optional[generic_instance]:
        query = self._template_query(session, template_code=template_code, for_update=for_update)
        if query is None:
            return None
        return query.filter(generic_instance.json_addl[field].as_string() == value).first()

    def list_by_template(
        self,
        session: Session,
        *,
        template_code: str,
        limit: int = 200,
        text_filters: dict[str, str] | None = None,
    ) -> list[generic_instance]:
        query = self._template_query(session, template_code=template_code, batch_ancestors=True)
        if query is None:
            if template_code == ANOMALY_TEMPLATE:
                raise HTTPException(503, "Dewey anomaly inventory is unavailable")
            return []
        for field, value in (text_filters or {}).items():
            if value:
                query = query.filter(func.lower(generic_instance.json_addl[field].astext) == value)
        return cast(
            list[generic_instance],
            query.order_by(generic_instance.created_dt.desc(), generic_instance.uid.desc())
            .limit(limit)
            .all(),
        )

    def create_lineage(
        self,
        session: Session,
        *,
        parent: generic_instance,
        child: generic_instance,
        relationship_type: str,
        name: str | None = None,
        properties: dict[str, Any] | None = None,
    ) -> generic_instance_lineage:
        if relationship_type == "artifact_set_member" and not maintenance_mode():
            require_record(self, session, parent, "edit")
            if child.type != "artifact":
                raise ValueError("Sets may contain Object and Prefix artifacts only")
            require_record(self, session, child, "metadata")
        existing = (
            session.query(generic_instance_lineage)
            .filter(
                generic_instance_lineage.parent_instance_uid == parent.uid,
                generic_instance_lineage.child_instance_uid == child.uid,
                generic_instance_lineage.relationship_type == relationship_type,
                generic_instance_lineage.is_deleted.is_(False),
            )
            .first()
        )
        if existing is not None:
            return existing

        lineage = self._new_lineage(
            parent, child, relationship_type, name=name, properties=properties
        )
        session.add(lineage)
        session.flush()
        return lineage

    @staticmethod
    def _new_lineage(parent, child, relationship_type, *, name=None, properties=None):
        from dewey_service.registry_access import current_principal

        actor = current_principal()
        return generic_instance_lineage(
            tenant_id=(actor.registry_tenant or actor.pool_rule_tenant) if actor else None,
            name=name or f"{parent.euid}->{child.euid}:{relationship_type}",
            polymorphic_discriminator="generic_instance_lineage",
            category="generic",
            type="lineage",
            subtype="instance_lineage",
            version=SERVICE_VERSION,
            bstatus="active",
            json_addl={"properties": dict(properties or {})},
            is_singleton=False,
            parent_type=parent.polymorphic_discriminator,
            child_type=child.polymorphic_discriminator,
            relationship_type=relationship_type,
            parent_instance_uid=parent.uid,
            child_instance_uid=child.uid,
        )

    def visible_artifacts(self, session, *, euids):
        query = self._template_query(session, template_code=ARTIFACT_TEMPLATE, batch_ancestors=True)
        if query is None:
            return {}
        return {
            row.euid: row
            for batch in batched(euids, 500)
            for row in query.filter(generic_instance.euid.in_(batch))
        }

    def add_artifact_hierarchy(self, session, pairs):
        if not pairs:
            return
        pairs = list(dict.fromkeys(pairs))
        records = self.visible_artifacts(session, euids={euid for pair in pairs for euid in pair})
        from dewey_service.services.artifacts import ARTIFACT_HIERARCHY_RELATIONSHIP
        from dewey_service.services.base import DeweyNotFoundError

        edges = {}
        for parent_euid, child_euid in pairs:
            parent, child = records.get(parent_euid), records.get(child_euid)
            if parent is None or child is None:
                raise DeweyNotFoundError(
                    f"Artifact not found: {parent_euid if parent is None else child_euid}"
                )
            edges[(parent.uid, child.uid)] = parent, child
        lineage = generic_instance_lineage
        present = set()
        for batch in batched(edges, 500):
            rows = session.query(lineage.parent_instance_uid, lineage.child_instance_uid).filter(
                lineage.relationship_type == ARTIFACT_HIERARCHY_RELATIONSHIP,
                lineage.is_deleted.is_(False),
                tuple_(lineage.parent_instance_uid, lineage.child_instance_uid).in_(batch),
            )
            present.update(rows)
        session.add_all(
            [
                self._new_lineage(parent, child, ARTIFACT_HIERARCHY_RELATIONSHIP)
                for edge, (parent, child) in edges.items()
                if edge not in present
            ]
        )
        session.flush()

    def populate_new_artifact_set(self, session, artifact_set, member_euids):
        """Populate the set just allocated by this transaction through its native access policy."""
        from dewey_service.services.base import DeweyNotFoundError

        keys = list(dict.fromkeys(member_euids))
        if not keys:
            return
        children = self.visible_artifacts(session, euids=keys)
        for euid in keys:
            if euid not in children:
                raise DeweyNotFoundError(f"Artifact not found: {euid}")
        if not maintenance_mode():
            require_record(self, session, artifact_set, "edit")
            if any(child.bstatus == "archived" for child in children.values()):
                raise HTTPException(410, "This Dewey registration is archived")
        session.add_all(
            [
                self._new_lineage(artifact_set, children[euid], "artifact_set_member")
                for euid in keys
            ]
        )
        session.flush()

    def delete_lineage(
        self,
        session: Session,
        *,
        parent: generic_instance,
        child: generic_instance,
        relationship_type: str,
    ) -> bool:
        if relationship_type == "artifact_set_member" and not maintenance_mode():
            require_record(self, session, parent, "edit")
        lineage = (
            session.query(generic_instance_lineage)
            .filter(
                generic_instance_lineage.parent_instance_uid == parent.uid,
                generic_instance_lineage.child_instance_uid == child.uid,
                generic_instance_lineage.relationship_type == relationship_type,
                generic_instance_lineage.is_deleted.is_(False),
            )
            .first()
        )
        if lineage is None:
            return False
        self.update_persisted_fields(session, lineage, {"bstatus": "deleted"})
        self.delete_persisted(session, lineage)
        return True

    def list_children(
        self,
        session: Session,
        *,
        parent: generic_instance,
        relationship_type: str | None = None,
    ) -> list[generic_instance]:
        if relationship_type == "artifact_set_member":
            return self.list_children_many(
                session, parents=[parent], relationship_type=relationship_type
            )[parent.uid]
        query = (
            session.query(generic_instance)
            .join(
                generic_instance_lineage,
                generic_instance_lineage.child_instance_uid == generic_instance.uid,
            )
            .filter(
                generic_instance_lineage.parent_instance_uid == parent.uid,
                generic_instance_lineage.is_deleted.is_(False),
                generic_instance.is_deleted.is_(False),
                visibility_clause(session, generic_instance),
            )
        )
        if relationship_type:
            query = query.filter(generic_instance_lineage.relationship_type == relationship_type)
        return cast(list[generic_instance], query.all())

    def list_children_many(
        self, session: Session, *, parents, relationship_type: str
    ) -> dict[Any, list[generic_instance]]:
        """Load children for a result set in one scoped, read-only query."""
        grouped = {parent.uid: [] for parent in parents}
        if not grouped:
            return grouped
        query = (
            session.query(generic_instance_lineage.parent_instance_uid, generic_instance)
            .join(
                generic_instance,
                generic_instance_lineage.child_instance_uid == generic_instance.uid,
            )
            .filter(
                generic_instance_lineage.parent_instance_uid.in_(list(grouped)),
                generic_instance_lineage.relationship_type == relationship_type,
                generic_instance_lineage.is_deleted.is_(False),
                generic_instance.is_deleted.is_(False),
            )
        )
        if relationship_type == "artifact_set_member":
            query = query.filter(
                generic_instance.type == "artifact",
                visibility_clause(
                    session, generic_instance, types=("artifact",), batch_ancestors=True
                ),
            )
        else:
            query = query.filter(visibility_clause(session, generic_instance))
        seen = set()
        for parent_uid, child in query.all():
            # Match ORM entity-query deduplication when duplicate edges exist.
            identity = (parent_uid, child.uid)
            if identity not in seen:
                seen.add(identity)
                grouped[parent_uid].append(child)
        return grouped

    def list_parents(
        self,
        session: Session,
        *,
        child: generic_instance,
        relationship_type: str | None = None,
    ) -> list[generic_instance]:
        query = (
            session.query(generic_instance)
            .join(
                generic_instance_lineage,
                generic_instance_lineage.parent_instance_uid == generic_instance.uid,
            )
            .filter(
                generic_instance_lineage.child_instance_uid == child.uid,
                generic_instance_lineage.is_deleted.is_(False),
                generic_instance.is_deleted.is_(False),
                visibility_clause(session, generic_instance),
            )
        )
        if relationship_type:
            query = query.filter(generic_instance_lineage.relationship_type == relationship_type)
        return cast(list[generic_instance], query.all())

    def find_lineage_instance(
        self,
        session: Session,
        *,
        source: generic_instance,
        relation_template_code: str,
        parent_relationship_type: str,
        child_relationship_type: str,
    ) -> Optional[generic_instance]:
        # Resolve relation instances by traversing lineages through the relation object.
        relation_template = self.templates.get_template(
            session, relation_template_code, domain_code=self.domain_code
        )
        if relation_template is None:
            return None

        candidates = (
            session.query(generic_instance)
            .join(
                generic_instance_lineage,
                and_(
                    generic_instance_lineage.parent_instance_uid == source.uid,
                    generic_instance_lineage.child_instance_uid == generic_instance.uid,
                    generic_instance_lineage.relationship_type == parent_relationship_type,
                    generic_instance_lineage.is_deleted.is_(False),
                ),
            )
            .filter(
                generic_instance.template_uid == relation_template.uid,
                generic_instance.is_deleted.is_(False),
            )
            .all()
        )
        for candidate in candidates:
            parents = self.list_parents(
                session,
                child=candidate,
                relationship_type=child_relationship_type,
            )
            if parents:
                return candidate
        return None


def normalize_instance_payload(instance: generic_instance) -> dict[str, Any]:
    payload = validate_instance_envelope(instance.json_addl)
    if "producer_attribution" in payload and instance.type == "artifact":
        payload["producer_object_euid"] = payload.pop("producer_attribution")["identifier"]
    if not payload.get("euid"):
        payload["euid"] = instance.euid
    if not payload.get("name"):
        payload["name"] = instance.name
    if not payload.get("created_at"):
        payload["created_at"] = (
            instance.created_dt.isoformat().replace("+00:00", "Z")
            if instance.created_dt
            else utc_now_iso()
        )
    if not payload.get("updated_at"):
        payload["updated_at"] = (
            instance.modified_dt.isoformat().replace("+00:00", "Z")
            if instance.modified_dt
            else payload["created_at"]
        )
    return payload
