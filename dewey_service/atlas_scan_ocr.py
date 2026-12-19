"""Versioned, Dewey-owned OCR of scans registered through Atlas."""

import base64
import hashlib
import hmac
import json
import logging
import os
import subprocess
import sys
from functools import lru_cache
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from daylily_tapdb import generic_instance, generic_instance_lineage
from daylily_tapdb.euid import binding_spec_version
from fastapi import HTTPException
from sqlalchemy.orm import aliased

from dewey_service.atlas_custody import (
    StaffScope,
    associated_customers,
    authorize_operation,
    effective_custody,
    registered_source,
    require_file_scope,
)
from dewey_service.ocr_runtime import tesseract_executable
from dewey_service.registry_access import (
    OPERATION_TEMPLATE,
    Principal,
    principal_context,
    require_record,
)
from dewey_service.storage import storage_authorization_context
from dewey_service.tapdb_backend import normalize_instance_payload, utc_now_iso

log = logging.getLogger(__name__)
OCR_OPERATION = "dewey.atlas-tube-scan.ocr"
OCR_RELATION = "has_scan_ocr"
# Bump the profile when changing the language data, segmentation or command.
LEGACY_PROFILE = "tesseract-5-eng-sparse-v1"
PROFILE = "tesseract-5-eng-page-geometry-v2"


def eligible(data):
    media = (data.get("content_type") or "").lower().split(";", 1)[0].strip()
    return media == "application/pdf" or media.startswith("image/")


def source_context(service, session, artifact, settings):
    from dewey_service.atlas_documents import PROVENANCE_OPERATION

    origins = [
        row
        for row in service.backend.list_children(
            session, parent=artifact, relationship_type="has_storage_operation"
        )
        if row.type == "storage_operation"
        and normalize_instance_payload(row).get("operation") == PROVENANCE_OPERATION
    ]
    if origins:
        receipt = registered_source(service, session, artifact, settings)
        return normalize_instance_payload(receipt), effective_custody(artifact, receipt)
    # Existing native Dewey files retain their own registry scope. Attaching a file in
    # Atlas does not mint an Atlas registration receipt or change customer custody.
    data = normalize_instance_payload(artifact)
    custody = data.get("atlas_custody_tenant_id") or artifact.tenant_id
    return {}, UUID(str(custody)) if custody else None


def source_identity(data, registration):
    version = data.get("version_id")
    if version and version != "null":
        return f"version:{version}"
    etag = registration.get("source_etag")
    if etag:
        return f"etag:{etag}"
    digest = (data.get("checksums") or {}).get("sha256")
    if isinstance(digest, str) and len(digest) == 64:
        return f"sha256:{digest}"
    return None


def jobs(session, artifact):
    line = generic_instance_lineage
    return (
        session.query(generic_instance)
        .join(line, line.child_instance_uid == generic_instance.uid)
        .filter(
            line.parent_instance_uid == artifact.uid,
            line.relationship_type == OCR_RELATION,
            line.is_deleted.is_(False),
            generic_instance.is_deleted.is_(False),
            generic_instance.type == "storage_operation",
            generic_instance.json_addl["operation"].astext == OCR_OPERATION,
        )
    )


def current_job(session, artifact, provenance, profile=PROFILE):
    source = source_identity(normalize_instance_payload(artifact), provenance)
    return (
        jobs(session, artifact)
        .filter(
            generic_instance.json_addl["engine_profile"].astext == profile,
            generic_instance.json_addl["source_version"].astext.is_not_distinct_from(source),
        )
        .one_or_none()
    )


def enqueue(service, session, artifact, provenance, *, actor):
    source_data = normalize_instance_payload(artifact)
    if not eligible(source_data):
        raise HTTPException(422, "OCR requires a registered image or PDF")
    service.backend.lock_external_key(session, operation=OCR_OPERATION, key=artifact.euid)
    job = current_job(session, artifact, provenance)
    if job is not None:
        return job
    source = source_identity(source_data, provenance)
    job = service.backend.create_instance(
        session,
        template_code=OPERATION_TEMPLATE,
        name="Receiving evidence OCR",
        json_addl={
            "operation": OCR_OPERATION,
            "actor": actor,
            "requested_at": utc_now_iso(),
            "engine_profile": PROFILE,
            "source_version": source,
            "source_uri": source_data["storage_uri"],
            "status": "pending" if source else "retryable_failure",
            "failure_reason": None if source else "source_version_unavailable",
            "attempts": 0,
        },
    )
    service.backend.create_lineage(
        session, parent=artifact, child=job, relationship_type=OCR_RELATION
    )
    return job


def cipher(settings):
    # Generic database views can display operation JSON to metadata-only viewers.
    # Bind the protected content to the specific native receipt and deployment.
    secret = settings.session_secret_key
    if not secret or secret == "dewey-session-secret-change-me":
        raise RuntimeError("A configured Dewey secret is required to protect OCR content")
    key = hmac.digest(secret.encode(), b"dewey.atlas-scan-ocr/content/v1", "sha256")
    return AESGCM(key)


def seal(settings, receipt, text):
    nonce = os.urandom(12)
    encrypted = cipher(settings).encrypt(nonce, text.encode(), receipt.euid.encode())
    return base64.b64encode(nonce + encrypted).decode("ascii")


def plaintext(settings, receipt):
    encoded = normalize_instance_payload(receipt)["protected_text"]
    value = base64.b64decode(encoded)
    return cipher(settings).decrypt(value[:12], value[12:], receipt.euid.encode()).decode()


@lru_cache(maxsize=1)
def engine_version():
    version = subprocess.run(
        [tesseract_executable(), "--version"], capture_output=True, text=True, check=True
    ).stdout.splitlines()[0]
    if not version.startswith("tesseract 5."):
        raise RuntimeError("The selected OCR profile requires Tesseract 5")
    return version


def source_bytes(service, data, identity):
    bucket, key = data["bucket"], data["key"]

    def authorize(read_bucket, read_key, *, action):
        if (read_bucket, read_key, action) != (bucket, key, "download"):
            raise PermissionError("Scan OCR only authorizes this registered file")

    with storage_authorization_context(authorize):
        response = service._require_storage().object_response(
            bucket=bucket,
            key=key,
            version_id=data.get("version_id"),
            if_match=identity[5:] if identity.startswith("etag:") else None,
        )
    stream = response["Body"]
    try:
        image = stream.read()
    finally:
        stream.close()
    if identity.startswith("sha256:") and hashlib.sha256(image).hexdigest() != identity[7:]:
        # Historical, unversioned uploads only identified the approved bytes by their digest.
        raise ValueError("Registered scan version is no longer present")
    return image


def recognize(service, data, identity, profile):
    image = source_bytes(service, data, identity)
    if profile == PROFILE:
        result = subprocess.run(
            [sys.executable, "-m", "dewey_service.ocr_pages", "ocr", data["content_type"]],
            input=image,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        return json.loads(result.stdout)
    result = subprocess.run(
        [tesseract_executable(), "stdin", "stdout", "-l", "eng", "--psm", "11"],
        input=image,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
    )
    return result.stdout.decode("utf-8").strip()


def process_next(service, settings):
    """Claim only a committed scan job. Process death releases the native row lock."""
    artifact = aliased(generic_instance)
    line = generic_instance_lineage
    with service.backend.session_scope(commit=True) as session:
        item = (
            session.query(generic_instance, artifact)
            .select_from(generic_instance)
            .join(line, line.child_instance_uid == generic_instance.uid)
            .join(artifact, artifact.uid == line.parent_instance_uid)
            .filter(
                generic_instance.type == "storage_operation",
                generic_instance.is_deleted.is_(False),
                generic_instance.json_addl["operation"].astext == OCR_OPERATION,
                generic_instance.json_addl["status"].astext == "pending",
                generic_instance.json_addl["engine_profile"].astext.in_((LEGACY_PROFILE, PROFILE)),
                line.relationship_type == OCR_RELATION,
                line.is_deleted.is_(False),
                artifact.type == "artifact",
                artifact.is_deleted.is_(False),
            )
            .order_by(generic_instance.created_dt, generic_instance.uid)
            .with_for_update(of=generic_instance, skip_locked=True)
            .first()
        )
        if item is None:
            return False
        job, record = item
        entry = normalize_instance_payload(job)
        data = normalize_instance_payload(record)
        updates = {
            "attempts": entry["attempts"] + 1,
            "protected_text": None,
            "failure_reason": None,
        }
        try:
            if (
                record.bstatus == "archived"
                or not entry["source_version"]
                or data.get("storage_uri") != entry["source_uri"]
            ):
                raise ValueError("Ineligible OCR source")
            if entry["source_version"].startswith("version:") and (
                "version:" + str(data.get("version_id")) != entry["source_version"]
            ):
                raise ValueError("Changed file version")
            updates["engine_version"] = engine_version()
            result = recognize(service, data, entry["source_version"], entry["engine_profile"])
            if isinstance(result, dict):
                updates["status"] = "ready" if result["text"] else "no_text"
                updates["protected_text"] = seal(
                    settings, job, json.dumps(result, ensure_ascii=False)
                )
            else:
                updates["status"] = "ready" if result else "no_text"
                if result:
                    updates["protected_text"] = seal(settings, job, result)
        except Exception as exc:
            # A job failure must not roll back or disclose the source scan.
            updates.update(status="retryable_failure", failure_reason=type(exc).__name__)
            log.warning("Receiving OCR failed (%s)", type(exc).__name__)
        updates["completed_at"] = utc_now_iso()
        service.backend.update_instance_json(session, job, updates)
        return True


def drain(service, settings):
    with principal_context(Principal(subject="dewey:atlas-scan-ocr", service=True)):
        while process_next(service, settings):
            pass


def scan_result(service, settings, actor, claims, euid, *, key=None):
    from dewey_service.atlas_documents import registered_page

    scope = StaffScope.from_claims(claims, actor)
    if key is not None:
        authorize_operation(key, claims)
    with service.backend.session_scope(commit=key is not None) as session:
        artifact = service._registry_record(session, euid, action="download")
        require_record(service.backend, session, artifact, "metadata")
        provenance, custody = source_context(service, session, artifact, settings)
        require_file_scope(artifact, custody, scope)
        if not eligible(normalize_instance_payload(artifact)):
            raise HTTPException(422, "OCR is available for images and PDFs")
        job = None
        replay = None
        if key is not None:
            operation = "dewey.atlas-document.ocr.run"
            fingerprint = service._fingerprint(
                {"artifact_euid": euid, "actor": actor.subject, "profile": PROFILE}
            )
            service.backend.lock_external_key(session, operation=operation, key=key)
            replay = service._idempotency_replay(
                session, operation=operation, idempotency_key=key, fingerprint=fingerprint
            )
            job = enqueue(service, session, artifact, provenance, actor=actor.subject)
        else:
            job = current_job(session, artifact, provenance)
            if job is None:
                job = current_job(session, artifact, provenance, LEGACY_PROFILE)
        status, result, pages = "not_requested", None, []
        if job is not None:
            entry = normalize_instance_payload(job)
            status = entry["status"]
            if status in {"ready", "no_text"} and entry.get("protected_text"):
                try:
                    protected = plaintext(settings, job)
                    if entry["engine_profile"] == PROFILE:
                        content = json.loads(protected)
                        result, pages = content["text"] or None, content["pages"]
                    else:
                        result = protected
                except InvalidTag:
                    # On key rotation the source can be reprocessed under its original version.
                    status = "retryable_failure"
            if key is not None and replay is None:
                if status == "retryable_failure" and entry["source_version"]:
                    service.backend.update_instance_json(
                        session,
                        job,
                        {
                            "status": "pending",
                            "actor": actor.subject,
                            "requested_at": utc_now_iso(),
                            "failure_reason": None,
                            "protected_text": None,
                        },
                    )
                    status = "pending"
                service._store_idempotency(
                    session,
                    operation=operation,
                    idempotency_key=key,
                    fingerprint=fingerprint,
                    status_code=200,
                    response={"artifact_euid": euid, "receipt_euid": job.euid},
                )
        native_url = registered_page(settings, euid)
        highlight_url = None
        if pages and job:
            from dewey_service.ocr_preview import highlight_link

            highlight_url = highlight_link(settings, native_url, artifact, job, actor, scope)
        return {
            "artifact_euid": euid,
            "created_at": artifact.created_dt.isoformat(),
            "euid_spec_version": binding_spec_version(artifact.euid_spec_version),
            "receipt_euid_spec_version": binding_spec_version(job.euid_spec_version)
            if job
            else None,
            "tenant_id": str(artifact.tenant_id) if artifact.tenant_id else None,
            "custody_tenant_id": str(custody) if custody else None,
            "record_url": native_url,
            "customer_tenant_ids": sorted(str(t) for t in associated_customers(artifact)),
            "source_version": source_identity(normalize_instance_payload(artifact), provenance),
            "engine_profile": entry["engine_profile"] if job else PROFILE,
            "engine_version": entry.get("engine_version") if job else None,
            "receipt_euid": job.euid if job else None,
            "receipt_target_tenant_id": str(job.tenant_id) if job and job.tenant_id else None,
            "receipt_target_kind": job.type if job else None,
            "status": status,
            "text": result,
            "pages": pages,
            "highlight_url": highlight_url,
        }
