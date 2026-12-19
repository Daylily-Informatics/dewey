"""Resolve a Dewey S3 registration's FSx access requirement from its current location."""

from typing import Literal

from daylily_tapdb import generic_instance
from sqlalchemy import and_, case, func, or_, select, true
from sqlalchemy.orm import aliased

from dewey_service.registry_access import record_clause

FSxRequirement = Literal["immediate", "restore_allowed"]
REQUIREMENT_FIELD = "fsx_access_requirement"
SEARCH_PATHS = {"fsx_access.explicit", "fsx_access.effective"}


def s3_registration(record):
    return and_(
        record.type == "artifact",
        record.json_addl["storage_backend"].astext == "s3",
        record.json_addl["storage_kind"].astext.in_(("object", "prefix")),
    )


def _nearest_prefix_decision(member, *, include_source=False):
    """Return the decision at the longest enclosing S3 key, within the same issuer and tenant."""
    record = aliased(generic_instance)
    key = record.json_addl["key"].astext
    prefix_key = case((or_(key == "", func.right(key, 1) == "/"), key), else_=key + "/")
    requirement = record.json_addl[REQUIREMENT_FIELD].astext
    prefixes = (
        select(
            record.uid,
            record.euid,
            record.tenant_id,
            record.domain_code,
            record.issuer_app_code,
            record.template_uid,
            record.json_addl["bucket"].astext.label("bucket"),
            prefix_key.label("prefix_key"),
            requirement.label("requirement"),
        )
        .where(
            record.type == "artifact",
            record.is_deleted.is_(False),
            record.bstatus != "archived",
            record.json_addl["storage_backend"].astext == "s3",
            record.json_addl["storage_kind"].astext == "prefix",
            or_(
                record.json_addl.contains({REQUIREMENT_FIELD: "immediate"}),
                record.json_addl.contains({REQUIREMENT_FIELD: "restore_allowed"}),
            ),
        )
        .cte()
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )
    # Historic producers can have multiple registrations for one physical prefix.
    # Conflicting decisions at the same depth leave the inherited choice unreviewed.
    minimum = func.min(prefixes.c.requirement)
    agreed = minimum == func.max(prefixes.c.requirement)
    columns = [case((agreed, minimum), else_="unreviewed").label("requirement")]
    if include_source:
        columns.append(func.min(prefixes.c.euid).label("source_euid"))
    return (
        select(*columns)
        .select_from(prefixes)
        .where(
            prefixes.c.uid != member.uid,
            prefixes.c.tenant_id.is_not_distinct_from(member.tenant_id),
            prefixes.c.domain_code == member.domain_code,
            prefixes.c.issuer_app_code == member.issuer_app_code,
            prefixes.c.template_uid == member.template_uid,
            prefixes.c.bucket == member.json_addl["bucket"].astext,
            func.starts_with(member.json_addl["key"].astext, prefixes.c.prefix_key),
        )
        .group_by(prefixes.c.prefix_key)
        .order_by(func.length(prefixes.c.prefix_key).desc())
        .limit(1)
        .correlate(member)
    )


def search_column(record, path):
    explicit = record.json_addl[REQUIREMENT_FIELD].astext
    if path == "fsx_access.explicit":
        return explicit
    return func.coalesce(explicit, _nearest_prefix_decision(record).scalar_subquery(), "unreviewed")


def include_access_decisions(session, records, items):
    """Add decisions for this authorized page, and disclose only readable source registrations."""
    inherited = {}
    for record, item in zip(records, items):
        data = record.json_addl
        if record.type != "artifact" or data.get("storage_backend") != "s3":
            continue
        if data.get("storage_kind") not in {"object", "prefix"}:
            continue
        explicit = data.get(REQUIREMENT_FIELD)
        item["fsx_access"] = {
            "explicit": explicit,
            "effective": explicit or "unreviewed",
            "source": "record" if explicit else None,
            "source_euid": record.euid if explicit else None,
            "source_uri": data["storage_uri"] if explicit else None,
        }
        if explicit is None:
            inherited[record.uid] = item["fsx_access"]

    if not inherited:
        return
    source = _nearest_prefix_decision(generic_instance, include_source=True).lateral()
    parents = session.execute(
        select(generic_instance.uid, source.c.requirement, source.c.source_euid)
        .select_from(generic_instance)
        .join(source, true())
        .where(generic_instance.uid.in_(inherited))
    ).all()
    if not parents:
        return
    visible_sources = dict(
        session.execute(
            select(generic_instance.euid, generic_instance.json_addl["storage_uri"].astext).where(
                generic_instance.euid.in_({parent.source_euid for parent in parents}),
                record_clause(session, generic_instance, "metadata", batch_ancestors=True),
            )
        ).all()
    )
    for parent in parents:
        decision = inherited[parent.uid]
        if parent.requirement == "unreviewed":
            decision["source"] = "conflicting_prefixes"
            continue
        decision.update(effective=parent.requirement, source="prefix")
        if parent.source_euid in visible_sources:
            decision.update(
                source_euid=parent.source_euid, source_uri=visible_sources[parent.source_euid]
            )
