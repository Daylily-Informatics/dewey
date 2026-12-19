"""A fixed OWY software-replay registration. The caller selects no paths."""

from __future__ import annotations

import base64
import json
from contextlib import closing

from fastapi import Header, HTTPException
from pydantic import BaseModel, ConfigDict

from dewey_service.owy_prefix_auth import active_scope
from dewey_service.services.registry_storage import parse_s3_uri
from dewey_service.storage import storage_authorization_context

_PROVENANCE = "testing-run-provenance.json"
_ONT_SUMMARY = "sequencing_summary_testing.txt"
_OPERATION = "owy.member-handoff"


class MemberHandoffRequest(BaseModel):
    """Only the enrolled revision and its declared members are available."""

    model_config = ConfigDict(extra="forbid")


def _documents(scope):
    """Use the operator's instrument grant, never a caller-supplied path."""
    if scope.instrument.platform == "ILMN":
        return (
            _PROVENANCE,
            "RunInfo.xml",
            "Analysis/1/Data/BCLConvert/SampleSheet.csv",
            "Analysis/1/Data/BCLConvert/fastq/Reports/Demultiplex_Stats.csv",
        )
    if scope.instrument.platform == "ONT":
        return _PROVENANCE, "final_summary_testing.txt", _ONT_SUMMARY
    if scope.instrument.platform == "ULTIMA":
        # OWY's Ultima contract uses the numeric identifier of the enrolled run.
        run_id = scope.run_name.partition("-")[0]
        return (
            _PROVENANCE,
            f"{run_id}_LibraryInfo.xml",
            f"{run_id}_SequencingInfo.json",
            "merged_trimmer-stats.csv",
        )
    raise HTTPException(403, "This instrument has no member handoff")


def _document(service, session, bucket, key, version, *, metadata_only):
    def authorize(selected_bucket, selected_key, *, action):
        if action != "download" or (selected_bucket, selected_key) != (bucket, key):
            raise HTTPException(403, "Outside the authorized transfer metadata")
        service.require_storage_access(bucket, key, action=action, session=session)

    storage = service._require_storage()
    with storage_authorization_context(authorize):
        obj = storage.object_response(
            bucket=bucket,
            key=key,
            version_id=version,
            head=metadata_only,
            request_payer=service._request_payer_for_bucket(bucket),
        )
        data = None
        if not metadata_only:
            with closing(obj["Body"]) as stream:
                data = stream.read()
    version_id = obj.get("VersionId")
    return data, None if version_id == "null" else version_id, obj.get("ETag")


def _check_provenance(data, scope):
    try:
        evidence = json.loads(data)
        groups = {}
        for item in evidence["members"]:
            label = item["library_label"]
            if label in groups:
                raise ValueError("Duplicate library")
            groups[label] = item["exercise_files"]
        files = {row["file"]: row["library"] for row in evidence["files"]}
        authorized = {
            path: label for label, members in scope.handoff.groups.items() for path in members
        }
        if (
            evidence["schema"] == "owy.testing-instrument-run/1"
            and evidence["labcode"] == "testing"
            and evidence["platform"] == scope.instrument.provenance_platform
            and evidence["instrument"] == scope.instrument.instrument_id
            and evidence["software_replay"] is True
            and evidence["physical_acquisition_claimed"] is False
            and evidence["result_input_eligible"] is False
            and evidence["run_name"] == scope.run_name
            and evidence["workset_euid"] == scope.handoff.workset_euid
            and groups == scope.handoff.groups
            and len(files) == len(evidence["files"])
            and files == authorized
        ):
            return
    except (ValueError, KeyError, TypeError):
        pass
    raise HTTPException(409, "Testing evidence differs from the approved transfer")


def _register(service, session, grant, key, data):
    _, receipt = service.register_registry(
        {
            **data,
            "producer_system": "owy-pilot-intake",
            "metadata": {
                "usage": "test_record",
                "data_use": "testing",
                "eligible_for_product_analysis": False,
                "result_input_eligible": False,
            },
        },
        receipt_only=True,
        idempotency_key=key,
        registration_session=session,
    )
    if receipt["tenant_id"] != grant.tenant_id:
        raise HTTPException(409, "Unexpected registration tenant")
    return service._registry_record(session, receipt["euid"]), receipt


def _register_members(service, session, scope, revision, versions, key):
    grant = scope.handoff
    files = {}
    sets = {}
    paths = [path for members in grant.groups.values() for path in members]
    for path in [*versions, *paths]:
        uri = grant.s3_prefix + path
        data = {"kind": "object", "uri": uri, "name": path.rsplit("/", 1)[-1]}
        if versions.get(path):
            data["version_id"] = versions[path]
        row, receipt = _register(
            service, session, grant, key + "-file-" + service._fingerprint({"path": path}), data
        )
        item = service._artifact_response(row)
        if item["storage_uri"] != uri or item["version_id"] != versions.get(path):
            raise HTTPException(409, "Unexpected registration location")
        files[path] = {
            field: item[field]
            for field in (
                "artifact_euid",
                "euid_spec_version",
                "tenant_id",
                "storage_uri",
                "version_id",
                "location_revision",
            )
        }
        if path in versions:
            service.backend.create_lineage(
                session, parent=revision, child=row, relationship_type="revision_metadata"
            )

    for label, paths in grant.groups.items():
        members = [files[path]["artifact_euid"] for path in paths]
        row, receipt = _register(
            service,
            session,
            grant,
            key + "-set-" + service._fingerprint({"label": label}),
            {
                "kind": "set",
                "name": f"{label} observed {scope.instrument.group_name} read groups",
                "member_euids": members,
            },
        )
        service.backend.create_lineage(
            session, parent=revision, child=row, relationship_type="revision_member_set"
        )
        sets[label] = {
            **{k: receipt[k] for k in ("artifact_set_euid", "euid_spec_version", "tenant_id")},
            "artifact_euids": members,
        }
    return {**grant.model_dump(exclude={"s3_prefix", "groups"}), "files": files, "sets": sets}


def attach_handoff(router, service):
    from dewey_service.prefix_revisions import _snapshot

    @router.post("/prefix-revisions/{revision_euid}/member-handoff")
    def member_handoff(
        revision_euid: str,
        body: MemberHandoffRequest,
        key: str = Header(alias="Idempotency-Key"),
    ):
        """Register one software transfer's approved members and return its metadata."""
        scope = active_scope()
        grant = scope.handoff if scope and scope.service == "owy" else None
        if grant is None or grant.revision_euid != revision_euid:
            raise HTTPException(403, "Requires the enrolled OWY producer for this revision")
        if key != "owy-member-handoff-" + revision_euid:
            raise HTTPException(400, "Expected the revision-specific Idempotency-Key")
        replay_args = {
            "operation": _OPERATION,
            "idempotency_key": key,
            "fingerprint": service._fingerprint({"producer": scope.subject, **grant.model_dump()}),
        }
        with service.backend.session_scope(commit=True) as session:
            service.backend.lock_external_key(session, operation=_OPERATION, key=key)
            revision, snapshot = _snapshot(service, session, revision_euid, edit=True)
            if (
                snapshot["backend"] != "s3"
                or snapshot["storage_uri"] != grant.s3_prefix
                or snapshot["manifest"].get("dataset_revision") != grant.dataset_revision
                or any(
                    snapshot[k] != getattr(grant, k)
                    for k in ("prefix_euid", "revision_euid", "receipt_euid", "tenant_id")
                )
            ):
                raise HTTPException(409, "The registered transfer differs from the selected grant")
            replay = service._idempotency_replay(session, **replay_args)
            bucket, base, _ = parse_s3_uri(grant.s3_prefix, prefix=True)
            documents = {}
            versions = {}
            summary_etag = None
            for path in _documents(scope):
                # The data host streams the pinned ONT summary. Only its registered
                # version and ETag travel here. A retry returns the original pin.
                if replay and path == _ONT_SUMMARY:
                    continue
                version = replay.response["files"][path]["version_id"] if replay else None
                data, versions[path], etag = _document(
                    service,
                    session,
                    bucket,
                    base + path,
                    version,
                    metadata_only=path == _ONT_SUMMARY,
                )
                if path == _ONT_SUMMARY:
                    if not etag:
                        raise HTTPException(409, "An ONT summary requires its storage ETag")
                    summary_etag = etag.strip('"')
                    continue
                if path == _PROVENANCE:
                    _check_provenance(data, scope)
                documents[path] = base64.b64encode(data).decode("ascii")
            if replay:
                result = replay.response
            else:
                result = _register_members(service, session, scope, revision, versions, key)
                if summary_etag is not None:
                    result["files"][_ONT_SUMMARY]["etag"] = summary_etag
                service._store_idempotency(session, status_code=200, response=result, **replay_args)
            return {**result, "metadata_b64": documents}
