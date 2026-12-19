"""Authenticated, bounded S3 delivery with immutable outcome evidence."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import zlib
from collections import Counter
from datetime import timezone
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from dewey_service.audit import authenticated_user_email_context
from dewey_service.registry_access import principal, principal_context
from dewey_service.share_context import require_share_context, share_context_context
from dewey_service.storage import (
    StorageObjectNotFoundError,
    StoragePermissionError,
    storage_authorization_context,
)

_LOCK = threading.Lock()
_ACTIVE: Counter = Counter()
_REPORT_WAITERS: dict[asyncio.Future, asyncio.AbstractEventLoop] = {}
_CHUNK = 256 * 1024
_LOG = logging.getLogger(__name__)


class PresignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_euid: str
    relative_key: str = ""
    ttl_seconds: int = Field(default=900, ge=1, le=3600)


def exact_relative_key(value: str, *, allow_empty: bool = True) -> str:
    """Starlette already decoded URL input once. Never normalize/decode it again."""
    if (
        not isinstance(value, str)
        or (not value and not allow_empty)
        or value.startswith("/")
        or "\\" in value
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
        or any(part in {".", ".."} for part in value.split("/"))
    ):
        raise HTTPException(400, "Invalid exact relative key")
    return value


def exact_read_authorizer(receipt: dict):
    def authorize(bucket, key, *, action):
        require_share_context()
        if (
            bucket != receipt["bucket"]
            or key != receipt["key"]
            or action not in {"download", "metadata"}
        ):
            raise HTTPException(403, "Storage request exceeds the canonical authorization receipt")

    return authorize


def _date(value):
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(400, "Invalid HTTP conditional date")


def _wake_report(waiter):
    if not waiter.done():
        waiter.set_result(None)


def _admit_locked(subject):
    if sum(_ACTIVE.values()) >= 12 or _ACTIVE[subject] >= 3:
        return None
    _ACTIVE[subject] += 1
    released = False

    def release():
        nonlocal released
        with _LOCK:
            if released:
                return
            released = True
            _ACTIVE[subject] -= 1
            if not _ACTIVE[subject]:
                del _ACTIVE[subject]
            waiters = tuple(_REPORT_WAITERS.items())
        for waiter, loop in waiters:
            if not loop.is_closed():
                loop.call_soon_threadsafe(_wake_report, waiter)

    return release


def _reserve(subject):
    with _LOCK:
        release = _admit_locked(subject)
    if release is None:
        raise HTTPException(429, "Download capacity reached", headers={"Retry-After": "5"})
    return release


async def reserve_report_delivery(subject):
    """Queue browser assets within the existing download capacity, without tying up workers."""
    loop = asyncio.get_running_loop()
    while True:
        with _LOCK:
            release = _admit_locked(subject)
            if release is not None:
                return release
            waiter = loop.create_future()
            _REPORT_WAITERS[waiter] = loop
        try:
            await waiter
        finally:
            with _LOCK:
                _REPORT_WAITERS.pop(waiter, None)


class AuditedObjectResponse(StreamingResponse):
    """Close resources even if response headers or the stream fail to send."""

    def __init__(
        self,
        *,
        body,
        metadata,
        headers,
        status_code,
        service,
        receipt,
        actor,
        context,
        release,
        method,
        gzip_body=False,
        suffix=b"",
    ):
        self.body_stream, self.release = body, release
        self.service, self.receipt, self.actor, self.context = service, receipt, actor, context
        self.bytes_served, self.completed = 0, False
        self.method = method

        async def chunks():
            if body is not None:
                compressor = zlib.compressobj(wbits=31) if gzip_body else None
                while True:
                    chunk = await run_in_threadpool(body.read, _CHUNK)
                    if not chunk:
                        break
                    output = compressor.compress(chunk) if compressor else chunk
                    if output:
                        yield output
                if suffix:
                    output = compressor.compress(suffix) if compressor else suffix
                    if output:
                        yield output
                if compressor:
                    yield compressor.flush()

        super().__init__(chunks(), status_code=status_code, headers=headers)

    async def __call__(self, scope, receive, send):
        async def observed_send(message):
            await send(message)
            if message["type"] == "http.response.body":
                self.bytes_served += len(message.get("body", b""))
                if not message.get("more_body", False):
                    self.completed = True

        try:
            await super().__call__(scope, receive, observed_send)
        finally:
            close_failed = False
            try:
                if self.body_stream is not None:
                    self.body_stream.close()
            except Exception:
                close_failed = True
                _LOG.error("Object response close failed")
            finally:
                self.release()
            success = self.completed and not close_failed
            event = "gateway_response_completed" if success else "gateway_disconnect_or_failure"
            try:
                # The receipt fixes admission for this response; event append is
                # independent of any policy change while bytes were in flight.
                with (
                    principal_context(self.actor),
                    share_context_context(self.context),
                    authenticated_user_email_context(self.actor.email),
                ):
                    if self.receipt.get("file_admission"):
                        from dewey_service.grant_admissions import finish_file

                        await run_in_threadpool(
                            finish_file,
                            self.service,
                            *self.receipt["file_admission"],
                            self.bytes_served,
                            success,
                        )
                    self.service.append_share_event(
                        self.receipt["share_euid"],
                        event_type=event,
                        decision="completed" if success else "unknown",
                        grant_euid=self.receipt["grant_euid"],
                        target_euid=self.receipt["target_euid"],
                        details={
                            "bucket": self.receipt["bucket"],
                            "server_bytes_sent": self.bytes_served,
                            "download_completion_observed": False,
                            "response_completion_observed": self.completed,
                            "outcome": "close_failure"
                            if close_failed
                            else "completed"
                            if self.completed
                            else "disconnect_or_failure",
                            "key": self.receipt["key"],
                            "version_id": self.receipt.get("version_id"),
                            "policy_revision": self.receipt["policy_revision"],
                            "method": self.method,
                            "status_code": self.status_code,
                            "read_mode": self.receipt.get("read_mode"),
                            "change_status": self.receipt.get("change_status"),
                            "inline_report": self.receipt.get("inline_report", False),
                            "location_revision": self.receipt.get("location_revision"),
                        },
                    )
            except Exception:
                _LOG.exception("Could not persist gateway outcome event")


def object_delivery(
    request: Request,
    service,
    receipt: dict,
    *,
    inline: bool = False,
    extra_headers: dict | None = None,
    reservation=None,
    preview=False,
    preview_context=None,
):
    context = require_share_context()
    actor = principal()
    release = reservation
    origin_operations = []
    started_event = False
    body = None
    try:
        if release is None:
            release = _reserve(actor.subject)
        storage = service._require_storage()
        request_payer = service._request_payer_for_bucket(receipt["bucket"])
        # HTTP Range applies to GET; HEAD reports the full selected object's
        # metadata without opening a body or returning a partial length.
        ranges = request.headers.getlist("range") if request.method == "GET" else []
        range_value = ranges[0] if ranges else None
        if len(ranges) > 1 or (
            range_value and not re.fullmatch(r"bytes=(?:\d+-\d*|-\d+)", range_value)
        ):
            raise HTTPException(416, "Only one bytes range is supported")
        if range_value and range_value.startswith("bytes=-") and int(range_value[7:]) == 0:
            raise HTTPException(416, "Invalid byte range")
        if range_value and "-" in range_value[6:] and not range_value.startswith("bytes=-"):
            first, last = range_value[6:].split("-")
            if last and int(first) > int(last):
                raise HTTPException(416, "Invalid byte range")
        if_match = request.headers.get("if-match")
        if_none_match = request.headers.get("if-none-match")
        representation = preview and not range_value
        if representation:
            from dewey_service.report_delivery import provider_validator

            if_none_match = provider_validator(if_none_match)
        modified = _date(request.headers.get("if-modified-since")) if not if_none_match else None
        if representation:
            modified = None  # The renderer revision is part of its ETag.
        unmodified = _date(request.headers.get("if-unmodified-since")) if not if_match else None
        with storage_authorization_context(exact_read_authorizer(receipt)):
            if range_value and request.headers.get("if-range"):
                origin_operations.append("HeadObject")
                head = storage.object_response(
                    bucket=receipt["bucket"],
                    key=receipt["key"],
                    version_id=receipt.get("version_id"),
                    head=True,
                    if_match=if_match,
                    if_none_match=if_none_match,
                    if_modified_since=modified,
                    if_unmodified_since=unmodified,
                    request_payer=request_payer,
                )
                validator = request.headers["if-range"]
                if validator.startswith('"'):
                    matched = validator == head.get("ETag")
                elif validator.startswith("W/"):
                    matched = False
                else:
                    matched = head.get("LastModified") is not None and head[
                        "LastModified"
                    ] <= _date(validator)
                if not matched:
                    range_value = None
                # Pin the object seen by HEAD, even when If-Range chooses full bytes.
                receipt = {
                    **receipt,
                    "version_id": head.get("VersionId") or receipt.get("version_id"),
                }
                if not head.get("ETag"):
                    raise HTTPException(503, "S3 did not supply a validator for the resumed object")
                if_match = head["ETag"]
            origin_operations.append("HeadObject" if request.method == "HEAD" else "GetObject")
            metadata = storage.object_response(
                bucket=receipt["bucket"],
                key=receipt["key"],
                version_id=receipt.get("version_id"),
                head=request.method == "HEAD",
                byte_range=range_value,
                if_match=if_match,
                if_none_match=if_none_match,
                if_modified_since=modified,
                if_unmodified_since=unmodified,
                request_payer=request_payer,
            )
        body = metadata.get("Body")
        from dewey_service.file_versions import gateway_read_metadata

        read_decision = gateway_read_metadata(receipt, metadata)
        receipt = {
            **receipt,
            **read_decision,
            "version_id": metadata.get("VersionId") or receipt.get("version_id"),
            "inline_report": inline,
        }
        filename = receipt["key"].rsplit("/", 1)[-1]
        ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", filename)[:180] or "download"
        headers = {
            "Cache-Control": "no-store",
            "Accept-Ranges": "bytes",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Type": metadata.get("ContentType") or "application/octet-stream",
            "Content-Length": str(metadata["ContentLength"]),
        }
        if "read_mode" in read_decision:
            headers["X-Dewey-Read-Mode"] = read_decision["read_mode"]
        if "change_status" in read_decision:
            headers["X-Dewey-Change-Status"] = read_decision["change_status"]
        if not inline:
            headers["Content-Disposition"] = (
                f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"
            )
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        if metadata.get("ETag"):
            headers["ETag"] = metadata["ETag"]
        if metadata.get("LastModified"):
            headers["Last-Modified"] = format_datetime(
                metadata["LastModified"].astimezone(timezone.utc), usegmt=True
            )
        if metadata.get("ContentRange"):
            headers["Content-Range"] = metadata["ContentRange"]
        headers.update(extra_headers or {})
        gzip_body, suffix = False, b""
        if representation:
            from dewey_service.report_delivery import accepts_gzip, preview_etag, section_bridge

            media = headers["Content-Type"].split(";", 1)[0]
            if metadata.get("ETag"):
                headers["ETag"] = preview_etag(metadata["ETag"])
            headers["Vary"] = "Accept-Encoding"
            # Range requests retain the original stored representation. A full
            # preview is streamed with weak validators because its bytes differ.
            headers.pop("Accept-Ranges", None)
            if media == "text/html" and metadata.get("ETag"):
                suffix = section_bridge(
                    headers["ETag"], request.app.state.settings.share_application_origin
                )
            gzip_body = accepts_gzip(request.headers.get("accept-encoding", "")) and (
                media.startswith("text/")
                or media in {"application/javascript", "application/json", "image/svg+xml"}
            )
            if suffix or gzip_body:
                headers.pop("Content-Length", None)
            if gzip_body:
                headers["Content-Encoding"] = "gzip"
        status = 206 if metadata.get("ContentRange") else 200
        service.append_share_event(
            receipt["share_euid"],
            event_type="gateway_response_started",
            decision="allow",
            grant_euid=receipt["grant_euid"],
            target_euid=receipt["target_euid"],
            details={
                "bucket": receipt["bucket"],
                "origin_operations": origin_operations,
                **read_decision,
                "key": receipt["key"],
                "version_id": receipt.get("version_id"),
                "etag": metadata.get("ETag"),
                "method": request.method,
                "status_code": status,
                "range": range_value,
                "policy_revision": receipt["policy_revision"],
                "inline_report": inline,
            },
        )
        started_event = True
        response = AuditedObjectResponse(
            body=body,
            metadata=metadata,
            headers=headers,
            status_code=status,
            service=service,
            receipt=receipt,
            actor=actor,
            context=context,
            release=release,
            method=request.method,
            gzip_body=gzip_body,
            suffix=suffix,
        )
        if request.method == "GET":
            from hashlib import sha256

            from dewey_service.grant_admissions import admit
            from dewey_service.preview_sessions import operation_row

            content_range = metadata.get("ContentRange")
            start, size = 0, int(metadata["ContentLength"])
            if content_range:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", content_range)
                if not match:
                    raise HTTPException(502, "Invalid storage content range")
                start, size = int(match[1]), int(match[3])
            cookie = "dewey_resume_" + sha256(request.url.path.encode()).hexdigest()[:20]
            identity = [
                receipt["bucket"],
                receipt["key"],
                receipt.get("version_id"),
                metadata.get("ETag"),
            ]
            with service.backend.session_scope(commit=True) as session:
                share = service._canonical_share(session, receipt["share_euid"], lock=True)
                ctx = (
                    operation_row(service, session, preview_context, lock=True) if preview else None
                )
                eligible = receipt["eligible_grants"]
                if share.json_addl["policy_revision"] != receipt["policy_revision"]:
                    raise HTTPException(409, "Share changed during delivery setup")
                if ctx is None or not ctx.json_addl.get("delivery_admitted"):
                    target = next(
                        t
                        for t in service._share_members(session, share)
                        if t.euid == receipt["target_euid"]
                    )
                    continuation = None
                    if not preview and content_range:
                        continuation = request.headers.get("X-Dewey-Resume") or request.cookies.get(
                            cookie
                        )
                    admission, admitted_grant = admit(
                        service,
                        session,
                        share.euid,
                        receipt["policy_revision"],
                        eligible,
                        "report" if preview else "file",
                        target=target,
                        file_identity=identity,
                        continuation=continuation,
                        start=start,
                    )
                    response.receipt["grant_euid"] = admitted_grant
                    if ctx is not None:
                        service.backend.update_instance_json(
                            session, ctx, {"delivery_admitted": True}
                        )
                    else:
                        response.receipt["file_admission"] = (admission, start, size)
                        response.headers["X-Dewey-Resume"] = admission
                        response.set_cookie(
                            cookie,
                            admission,
                            secure=True,
                            httponly=True,
                            samesite="strict",
                            path=request.url.path,
                        )
        return response
    except Exception as exc:
        close_failed = False
        try:
            if body is not None:
                body.close()
        except Exception:
            close_failed = True
            _LOG.error("Object setup close failed")
        finally:
            if release is not None:
                release()
        status = (
            exc.status_code
            if isinstance(exc, HTTPException)
            else 404
            if isinstance(exc, StorageObjectNotFoundError)
            else 403
            if isinstance(exc, StoragePermissionError)
            else 502
        )
        if started_event and isinstance(exc, HTTPException) and status == 403:
            # The final grant admission denied this request after setup. Its
            # transaction has rolled back. Persist the decision separately.
            event, decision = "authorization", "deny"
        elif status == 304:
            event, decision = "gateway_condition_result", "not_modified"
        else:
            event, decision = "gateway_setup_failed", "failed"
        service.append_share_event(
            receipt["share_euid"],
            event_type=event,
            decision=decision,
            grant_euid=receipt["grant_euid"],
            target_euid=receipt["target_euid"],
            details={
                "key": receipt["key"],
                "version_id": receipt.get("version_id"),
                "status_code": status,
                "method": request.method,
                "server_bytes_sent": 0,
                "bucket": receipt["bucket"],
                "origin_operations": [] if started_event else origin_operations,
                **({"read_mode": receipt["read_mode"]} if receipt.get("read_mode") else {}),
                **(
                    {"change_status": receipt.get("change_status", "unknown")}
                    if receipt.get("read_mode") == "warn"
                    else {}
                ),
                "outcome": "close_failure"
                if close_failed
                else "not_modified"
                if status == 304
                else "denied"
                if decision == "deny"
                else "setup_failed",
                "policy_revision": receipt["policy_revision"],
            },
        )
        if isinstance(exc, StorageObjectNotFoundError):
            raise HTTPException(404, "Object not available") from exc
        if isinstance(exc, StoragePermissionError):
            raise HTTPException(403, "Object storage access denied") from exc
        if isinstance(exc, HTTPException) and exc.status_code == 304:
            headers = {"Cache-Control": "no-store", **(extra_headers or {}), **(exc.headers or {})}
            if representation:
                from dewey_service.report_delivery import preview_etag

                headers["Vary"] = "Accept-Encoding"
                # Provider condition metadata includes the stored validator.
                for name in list(headers):
                    if name.lower() == "etag":
                        headers[name] = preview_etag(headers[name])
            return Response(
                status_code=304,
                headers=headers,
            )
        raise


def attach_share_gateway(app, router, service):
    @app.api_route(
        "/shares/{share_euid}/files/{target_euid}",
        methods=["GET", "HEAD"],
        tags=["Managed sharing"],
    )
    def share_file(share_euid: str, target_euid: str, request: Request, relative_key: str = ""):
        require_share_context()
        exact_relative_key(relative_key)
        receipt = service.authorize_share_object(
            share_euid, target_euid, relative_key, action="gateway"
        )
        return object_delivery(request, service, receipt)

    @router.post("/registry/shares/{share_euid}/presign", tags=["Managed sharing"])
    def share_presign(share_euid: str, body: PresignRequest):
        require_share_context()
        raise HTTPException(410, "Raw S3 links are retired; use the authenticated /fetch URL")
