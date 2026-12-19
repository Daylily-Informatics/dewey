"""Evidence-backed Dewey lineage for sequencing inputs and controller replacements."""

from daylily_tapdb import generic_instance, generic_instance_lineage

from dewey_service.registry_access import record_clause
from dewey_service.services.registry_storage import parse_s3_uri
from dewey_service.tapdb_backend import normalize_instance_payload

SEQUENCING_INPUT_RELATIONSHIP = "sequencing_input_to_analysis"
CONTROLLER_REPLACEMENT_RELATIONSHIP = "analysis_replaced_by"


def _require_s3_prefix(record):
    data = record.json_addl
    if (
        record.type != "artifact"
        or data.get("storage_backend") != "s3"
        or data.get("storage_kind") != "prefix"
    ):
        raise ValueError("Analysis provenance requires a registered S3 prefix")


def _evidence_object_uri(uri):
    _, key, uri = parse_s3_uri(uri)
    if not key or key.endswith("/"):
        raise ValueError("evidence_uri must identify the exact S3 manifest or receipt object")
    return uri


class CatalogProvenanceMixin:
    def _catalog_provenance_pair(self, session, owner_euid, related_euid):
        # Serialize additions and replays on the edited record. Shared inputs
        # and replacements only require metadata visibility.
        owner = self._registry_record(session, owner_euid, action="edit", lock=True)
        related = self._registry_record(session, related_euid, action="metadata")
        _require_s3_prefix(owner)
        _require_s3_prefix(related)
        if owner.json_addl["storage_uri"] == related.json_addl["storage_uri"]:
            raise ValueError("Analysis provenance requires two distinct S3 prefixes")
        if (related.tenant_id, related.domain_code, related.issuer_app_code) != (
            owner.tenant_id,
            owner.domain_code,
            owner.issuer_app_code,
        ):
            raise ValueError("Both registrations must belong to the same Dewey tenant and issuer")
        return owner, related

    def _add_evidence(self, session, edge, evidence_uri):
        properties = edge.json_addl["properties"]
        evidence = properties.get("evidence_uris", [])
        if evidence_uri in evidence:
            return evidence, False
        evidence = [*evidence, evidence_uri]
        self.backend.update_instance_json(
            session, edge, {"properties": {**properties, "evidence_uris": evidence}}
        )
        return evidence, True

    def record_sequencing_input(self, controller_euid: str, input_euid: str, evidence_uri: str):
        evidence_uri = _evidence_object_uri(evidence_uri)
        with self.backend.session_scope(commit=True) as session:
            controller, raw = self._catalog_provenance_pair(session, controller_euid, input_euid)
            edge = self.backend.create_lineage(
                session,
                parent=raw,
                child=controller,
                relationship_type=SEQUENCING_INPUT_RELATIONSHIP,
                properties={"evidence_uris": [evidence_uri]},
            )
            evidence, _ = self._add_evidence(session, edge, evidence_uri)
            return {
                "relationship_type": SEQUENCING_INPUT_RELATIONSHIP,
                "controller_euid": controller.euid,
                "input_euid": raw.euid,
                "evidence_uris": evidence,
            }

    def record_controller_replacement(
        self, prior_euid: str, replacement_euid: str, evidence_uri: str
    ):
        evidence_uri = _evidence_object_uri(evidence_uri)
        with self.backend.session_scope(commit=True) as session:
            prior, replacement = self._catalog_provenance_pair(
                session, prior_euid, replacement_euid
            )
            edge = self.backend.create_lineage(
                session,
                parent=prior,
                child=replacement,
                relationship_type=CONTROLLER_REPLACEMENT_RELATIONSHIP,
                properties={"evidence_uris": []},
            )
            evidence, added = self._add_evidence(session, edge, evidence_uri)
            if added:
                self._registry_event(
                    session,
                    prior,
                    "controller_replacement_recorded",
                    details={
                        "lineage_euid": edge.euid,
                        "evidence_uri": evidence_uri,
                    },
                )
            return {
                "relationship_type": CONTROLLER_REPLACEMENT_RELATIONSHIP,
                "prior_euid": prior.euid,
                "replacement_euid": replacement.euid,
                "evidence_uris": evidence,
            }

    def catalog_provenance(
        self,
        euid: str,
        *,
        inputs: bool,
        page: int,
        limit: int,
        relationship_type=SEQUENCING_INPUT_RELATIONSHIP,
    ):
        edge = generic_instance_lineage
        root_side = edge.child_instance_uid if inputs else edge.parent_instance_uid
        related_side = edge.parent_instance_uid if inputs else edge.child_instance_uid
        with self.backend.session_scope(commit=False) as session:
            root = self._registry_record(session, euid, action="metadata")
            _require_s3_prefix(root)
            rows = (
                session.query(generic_instance, edge)
                .select_from(edge)
                .join(generic_instance, generic_instance.uid == related_side)
                .filter(
                    root_side == root.uid,
                    edge.relationship_type == relationship_type,
                    edge.is_deleted.is_(False),
                    generic_instance.type == "artifact",
                    generic_instance.is_deleted.is_(False),
                    generic_instance.bstatus != "archived",
                    generic_instance.json_addl["storage_backend"].astext == "s3",
                    generic_instance.json_addl["storage_kind"].astext == "prefix",
                    record_clause(session, generic_instance, "metadata"),
                )
                .order_by(generic_instance.euid)
                .offset((page - 1) * limit)
                .limit(limit + 1)
                .all()
            )
            items = []
            for related, lineage in rows[:limit]:
                items.append(
                    {
                        "euid": related.euid,
                        "name": related.name,
                        "storage_uri": normalize_instance_payload(related)["storage_uri"],
                        "evidence_uris": lineage.json_addl["properties"].get("evidence_uris", []),
                    }
                )
            return {"items": items, "page": page, "has_more": len(rows) > limit}
