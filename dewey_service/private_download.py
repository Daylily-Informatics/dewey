"""Authenticated streaming for internal download receipts."""

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from dewey_service import atlas_session_records as session_records
from dewey_service.registry_access import principal, require_internal_person
from dewey_service.services.registry_storage import parse_s3_uri


def attach_private_download(app, service):
    @app.api_route("/api/v1/storage/downloads/{receipt_euid}", methods=["GET", "HEAD"])
    def download(receipt_euid: str, request: Request):
        return serve_private_download(receipt_euid, request, service)

    @app.get("/api/v1/storage/downloads/{receipt_euid}/pdf-page-1.png")
    def pdf_page_one(receipt_euid: str, request: Request):
        return serve_private_download(receipt_euid, request, service, pdf_page=True)


def serve_private_download(receipt_euid, request, service, *, pinned_record=None, pdf_page=False):
    actor = principal()
    if pdf_page or not actor.service:
        require_internal_person(request, actor)
    return stream_current_receipt(
        receipt_euid, request, service, pinned_record=pinned_record, pdf_page=pdf_page
    )


def stream_current_receipt(receipt_euid, request, service, *, pinned_record=None, pdf_page=False):
    """Stream only an unexpired issued receipt bound to the currently authorized principal."""
    actor = principal()
    with service.backend.session_scope(commit=False) as session:
        row, data = service._storage_operation(session, receipt_euid)
        if (
            data.get("operation") != "download_issued"
            or data.get("actor") != actor.subject
            or "version_id" not in data
        ):
            raise HTTPException(403, "Download receipt unavailable")
        if datetime.fromisoformat(data["created_at"]) + timedelta(
            seconds=data["expires_in"]
        ) <= datetime.now(timezone.utc):
            raise HTTPException(410, "Download receipt expired")
        if pinned_record is not None and (data["uri"], data["version_id"]) != (
            pinned_record["storage_uri"],
            pinned_record["version_id"],
        ):
            raise HTTPException(403, "Receipt is outside the evaluator's pinned approval")
        if pdf_page and data.get("inline_type") != "application/pdf":
            raise HTTPException(
                415, "First-page rendering requires an authorized inline PDF receipt"
            )
        bucket, key, _ = parse_s3_uri(data["uri"])
        if session_records.reserved(service, bucket, key):
            # The receipt only identifies the bytes and initial human. Check
            # current Login permission again for every GET, HEAD and page read.
            session_records.require_permission(actor)
        service.require_storage_access(bucket, key, action="download", session=session)
    ranges = request.headers.getlist("range")
    if pdf_page and ranges:
        raise HTTPException(416, "A PDF first page requires the complete source document")
    if ranges and (len(ranges) != 1 or not re.fullmatch(r"bytes=(?:\d+-\d*|-\d+)", ranges[0])):
        raise HTTPException(416, "A single byte range is required")
    result = service._require_storage().object_response(
        bucket=bucket,
        key=key,
        version_id=data["version_id"],
        head=request.method == "HEAD",
        byte_range=ranges[0] if ranges and request.method == "GET" else None,
        request_payer=service._request_payer_for_bucket(bucket),
        if_match=data["etag"],
        if_none_match=None if pdf_page else request.headers.get("if-none-match"),
    )
    if pdf_page:
        from dewey_service.atlas_pdf_preview import render_first_page

        return Response(
            render_first_page(result["Body"]),
            media_type="image/png",
            headers={
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "sandbox",
            },
        )
    headers = {
        "Cache-Control": "private, no-store",
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
        "Content-Type": data["inline_type"] or "application/octet-stream",
        "Content-Length": str(result["ContentLength"]),
        "ETag": result["ETag"],
    }
    disposition = "inline" if data["inline_type"] else "attachment"
    headers["Content-Disposition"] = (
        disposition + "; filename*=UTF-8''" + quote(key.rsplit("/", 1)[-1], safe="")
    )
    if result.get("ContentRange"):
        headers["Content-Range"] = result["ContentRange"]
    status = 206 if result.get("ContentRange") else 200
    if request.method == "HEAD":
        return Response(headers=headers, status_code=status)
    body = result["Body"]

    async def stream():
        from starlette.concurrency import run_in_threadpool

        try:
            while chunk := await run_in_threadpool(body.read, 1024 * 1024):
                yield chunk
        finally:
            body.close()

    return StreamingResponse(stream(), status_code=status, headers=headers)
