"""Show an OCR word on its exact source page under current native file permissions."""

import json
import subprocess
import sys
from urllib.parse import urlencode

from fastapi import HTTPException
from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import BaseModel, ConfigDict, Field

from dewey_service.atlas_custody import StaffScope, require_file_scope
from dewey_service.atlas_pdf_preview import LIFETIME_SECONDS
from dewey_service.atlas_scan_ocr import (
    current_job,
    plaintext,
    source_bytes,
    source_context,
    source_identity,
)
from dewey_service.registry_access import principal, require_record
from dewey_service.tapdb_backend import normalize_instance_payload


class Highlight(BaseModel):
    model_config = ConfigDict(extra="forbid")
    grant: str = Field(min_length=1, max_length=16000)
    receipt_euid: str = Field(min_length=1, max_length=128)
    page: int = Field(ge=1)
    word: int = Field(ge=0)


def signer(settings):
    if (
        not settings.session_secret_key
        or settings.session_secret_key == "dewey-session-secret-change-me"
    ):
        raise HTTPException(503, "Dewey preview signing configuration is required")
    return URLSafeTimedSerializer(settings.session_secret_key, salt="dewey-ocr-word-preview-v1")


def highlight_link(settings, record_url, artifact, job, actor, scope):
    grant = signer(settings).dumps(
        {
            "artifact": artifact.euid,
            "receipt": job.euid,
            "subject": actor.subject,
            "scope": scope.model_dump(mode="json"),
        }
    )
    return record_url + "#" + urlencode({"ocr-grant": grant, "ocr-receipt": job.euid})


def highlighted_page(service, settings, euid, body):
    actor = principal()
    try:
        permit = signer(settings).loads(body.grant, max_age=LIFETIME_SECONDS)
    except BadData:
        raise HTTPException(
            403, "Open the evidence again from Atlas to renew this preview"
        ) from None
    if (
        actor.service
        or not actor.internal
        or actor.subject != permit["subject"]
        or permit["artifact"] != euid
        or permit["receipt"] != body.receipt_euid
    ):
        raise HTTPException(
            403, "This evidence preview belongs to a different record or signed-in viewer"
        )
    scope = StaffScope.model_validate(permit["scope"])
    with service.backend.session_scope(commit=False) as session:
        artifact = service._registry_record(session, euid, action="download")
        require_record(service.backend, session, artifact, "metadata")
        provenance, custody = source_context(service, session, artifact, settings)
        require_file_scope(artifact, custody, scope)
        job = current_job(session, artifact, provenance)
        if job is None or job.euid != body.receipt_euid:
            raise HTTPException(409, "The source or OCR has changed. Reopen the current evidence")
        payload = json.loads(plaintext(settings, job))
        try:
            page = payload["pages"][body.page - 1]
            word = page["words"][body.word]
            if page["page"] != body.page or word["index"] != body.word:
                raise IndexError
        except (IndexError, KeyError):
            raise HTTPException(404, "The selected word is unavailable on that page") from None
        source = normalize_instance_payload(artifact)
        version = source_identity(source, provenance)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "dewey_service.ocr_pages",
            "render",
            source["content_type"],
            str(body.page),
            *[str(value) for value in word["box"]],
        ],
        input=source_bytes(service, source, version),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode:
        raise HTTPException(422, "Dewey could not render the requested source page")
    return result.stdout
