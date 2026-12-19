"""Reserve a logical delivery under the same share lock as policy edits."""

from datetime import datetime, timezone

from fastapi import HTTPException

from dewey_service.preview_sessions import operation_row
from dewey_service.registry_access import OPERATION_TEMPLATE, principal
from dewey_service.services.share_policy import expiry, recipient_matches
from dewey_service.tapdb_backend import normalize_instance_payload


def bound_grant(session, row, relationship):
    from daylily_tapdb import generic_instance
    from daylily_tapdb import generic_instance_lineage as edge

    grant = (
        session.query(generic_instance)
        .join(edge, edge.parent_instance_uid == generic_instance.uid)
        .filter(
            edge.child_instance_uid == row.uid,
            edge.relationship_type == relationship,
            edge.is_deleted.is_(False),
            generic_instance.type == "share_grant",
            generic_instance.is_deleted.is_(False),
        )
        .one_or_none()
    )
    if grant is None:
        raise HTTPException(409, "Delivery grant binding unavailable; reopen the item")
    return grant


def admit(
    service,
    session,
    share_id,
    revision,
    grant_ids,
    kind,
    *,
    target=None,
    file_identity=None,
    continuation=None,
    start=0,
):
    share = service._canonical_share(session, share_id, lock=True)
    service._require_recipient(session, share)
    if share.json_addl["policy_revision"] != revision:
        raise HTTPException(409, "Share changed during delivery setup")
    actor = principal()
    now = datetime.now(timezone.utc)
    current = {g.euid: g for g in service._share_grants(session, share)}
    eligible = {}
    for euid in grant_ids:
        if euid not in current:
            continue
        grant = current[euid]
        rule = normalize_instance_payload(grant)
        if (
            rule["status"] == "active"
            and rule["policy_revision"] == revision
            and expiry(rule["expires_at"]) > now
            and recipient_matches(rule, actor.email)
        ):
            eligible[euid] = grant
    if not eligible:
        raise HTTPException(403, "No eligible grant for this delivery")
    if continuation:
        row = operation_row(service, session, continuation, lock=True)
        prior = normalize_instance_payload(row)
        grant = bound_grant(session, row, "grant_admission")
        from daylily_tapdb import generic_instance_lineage as edge

        linked_target = (
            session.query(edge.uid)
            .filter(
                edge.parent_instance_uid == target.uid,
                edge.child_instance_uid == row.uid,
                edge.relationship_type == "target_admission",
                edge.is_deleted.is_(False),
            )
            .first()
        )
        if (
            linked_target is None
            or grant.euid not in eligible
            or prior.get("operation") != "file_admission"
            or prior["subject"] != actor.subject
            or prior["email"] != actor.email
            or prior["file_identity"] != file_identity
            or prior["revision"] != revision
            or prior["state"] not in {"partial", "complete"}
            or not prior["start"] <= start <= prior["sent_through"]
            or start == prior["start"]
            and prior["sent_through"] > start
        ):
            raise HTTPException(
                409, "Download continuation does not match the interrupted transfer"
            )
        service.backend.update_instance_json(session, row, {"state": "streaming", "start": start})
        return row.euid, grant.euid
    for grant in eligible.values():
        rule = normalize_instance_payload(grant)
        used, limit = rule.get("accesses_used", 0), rule.get("max_accesses")
        if limit is None or used < limit:
            service.backend.update_instance_json(session, grant, {"accesses_used": used + 1})
            break
    else:
        raise HTTPException(403, "Recipient grant has used its access allowance")
    row = service.backend.create_instance(
        session,
        template_code=OPERATION_TEMPLATE,
        name="Share delivery admission",
        json_addl={
            "operation": kind + "_admission",
            "subject": actor.subject,
            "email": actor.email,
            "revision": revision,
            "file_identity": file_identity,
            "start": start,
            "state": "streaming" if kind == "file" else "admitted",
        },
    )
    service.backend.create_lineage(
        session, parent=grant, child=row, relationship_type="grant_admission"
    )
    if target is not None:
        service.backend.create_lineage(
            session, parent=target, child=row, relationship_type="target_admission"
        )
    service._event(
        session,
        share,
        event_type="delivery_admitted",
        decision="allow",
        grant=grant,
        target=target,
        details={"action": kind, "policy_revision": revision},
    )
    return row.euid, grant.euid


def finish_file(service, admission, start, size, sent, completed):
    with service.backend.session_scope(commit=True) as session:
        row = operation_row(service, session, admission, lock=True)
        end = start + sent
        service.backend.update_instance_json(
            session,
            row,
            {
                "state": "complete" if completed and end == size else "partial",
                "sent_through": end,
            },
        )
