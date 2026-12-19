"""Short-lived first-page representations of already authorized Atlas PDFs."""

from __future__ import annotations

import subprocess
import sys

from fastapi import HTTPException
from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import BaseModel, ConfigDict, Field

from dewey_service.storage import storage_authorization_context

LIFETIME_SECONDS = 300


class RasterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    capability: str = Field(min_length=1, max_length=16000)


def serializer(settings):
    secret = settings.session_secret_key
    if not secret or secret == "dewey-session-secret-change-me":
        raise HTTPException(503, "Dewey preview signing configuration is required")
    return URLSafeTimedSerializer(secret, salt="dewey-atlas-pdf-page-v1")


def raster(service, settings, euid, capability):
    try:
        grant = serializer(settings).loads(capability, max_age=LIFETIME_SECONDS)
    except BadData:
        raise HTTPException(403, "PDF preview expired or is invalid; request it again") from None
    if (
        not isinstance(grant, dict)
        or grant.get("artifact_euid") != euid
        or grant.get("origin") != settings.atlas_preview_origin
        or not grant.get("access_receipt_euid")
    ):
        raise HTTPException(403, "PDF preview capability does not authorize this artifact")

    def authorize(bucket, key, *, action):
        if (bucket, key, action) != (grant["bucket"], grant["key"], "download"):
            raise HTTPException(403, "PDF preview capability does not authorize this storage read")

    # Consume only this signed, version-bound download capability. No caller URL,
    # bucket selection, copied metadata authority or additional HEAD request.
    with storage_authorization_context(authorize):
        response = service._require_storage().object_response(
            bucket=grant["bucket"],
            key=grant["key"],
            version_id=grant["version_id"],
            if_match=grant["etag"],
        )
    return render_first_page(response["Body"])


def render_first_page(body):
    from dewey_service.atlas_documents import MAX_PREVIEW_BYTES

    try:
        document = body.read(MAX_PREVIEW_BYTES + 1)
    finally:
        body.close()
    if len(document) > MAX_PREVIEW_BYTES:
        raise HTTPException(413, "This document exceeds the 50 MiB inline preview limit")
    # PDFium must not run concurrently in multiple threads. A dedicated process
    # owns one document and releases its native state on exit; no file is written.
    rendered = subprocess.run(
        [sys.executable, "-m", "dewey_service.pdf_raster"],
        input=document,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if rendered.returncode:
        raise HTTPException(422, "Dewey could not render this PDF; open its original record")
    return rendered.stdout
