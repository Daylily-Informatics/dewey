"""Storage helpers for Dewey artifact lifecycle operations."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from dewey_service.performance import measure

_STORAGE_AUTHORIZATION: ContextVar[Any] = ContextVar("dewey_storage_authorization", default=None)


@contextmanager
def storage_authorization_context(authorization):
    """Use a fresh canonical evaluator for one scoped storage operation.

    The callable must authorize every exact bucket/key/action it receives.
    Listing callers must filter every returned candidate before disclosure.
    """
    if not callable(authorization):
        raise ValueError("Scoped storage authorization requires a callable")
    token = _STORAGE_AUTHORIZATION.set(authorization)
    try:
        yield
    finally:
        _STORAGE_AUTHORIZATION.reset(token)


class StorageError(RuntimeError):
    """Base storage operation failure."""


class StorageObjectNotFoundError(StorageError):
    """Raised when a referenced storage object does not exist."""


class StoragePermissionError(StorageError):
    """Raised when Dewey lacks permission for a storage operation."""


@dataclass(frozen=True)
class StorageObject:
    bucket: str
    key: str
    version_id: str | None = None
    size: int | None = None
    content_type: str | None = None
    storage_class: str | None = None
    etag: str | None = None
    sha256: str | None = None
    checksum_type: str | None = None
    metadata: dict[str, str] | None = None
    last_modified: str | None = None


@dataclass(frozen=True)
class StoragePrefix:
    bucket: str
    prefix: str
    marker_last_modified: str | None = None


class S3StorageClient:
    """Small S3 adapter kept intentionally narrow for Dewey flows."""

    def _reject_session_record_export(self, bucket: str, key: str) -> None:
        location = getattr(self, "private_session_record_location", None)
        if location and bucket == location[0] and key.startswith(location[1]):
            raise StoragePermissionError(
                "Session records require the private Dewey download gateway"
            )

    def _check(self, bucket: str, key: str, action: str) -> None:
        scoped = _STORAGE_AUTHORIZATION.get()
        if scoped:
            self._reject_session_record_export(bucket, key)
        location = getattr(self, "private_manifest_location", None)
        if scoped and location and bucket == location[0] and key.startswith(location[1]):
            self.authorization(bucket, key, action=action)
        authorization = scoped or getattr(self, "authorization", None)
        if authorization is None:
            raise RuntimeError("Storage requires an explicit Dewey authorization provider")
        authorization(bucket, key, action=action)

    def __init__(self, *, profile: str | None = None, region: str | None = None) -> None:
        try:
            import boto3
            from botocore.config import Config
            from botocore.exceptions import ClientError
        except ImportError as exc:  # pragma: no cover - runtime guard
            raise RuntimeError("boto3 is required for Dewey storage operations") from exc

        session_kwargs: dict[str, Any] = {}
        if str(profile or "").strip():
            session_kwargs["profile_name"] = str(profile).strip()
        if str(region or "").strip():
            session_kwargs["region_name"] = str(region).strip()

        session = boto3.session.Session(**session_kwargs)
        self._client = session.client(
            "s3",
            config=Config(signature_version="s3v4", s3={"use_accelerate_endpoint": False}),
        )
        self._client_error = ClientError
        # Separate interactive listing client keeps upload/download timeout contracts intact.
        self._listing_client = session.client(
            "s3",
            config=Config(
                s3={"use_accelerate_endpoint": False},
                connect_timeout=2,
                read_timeout=5,
                retries={"total_max_attempts": 1},
            ),
        )
        from dewey_service.listing_cache import ListingCache

        self.listing_cache = ListingCache()

    def head_object(
        self,
        *,
        bucket: str,
        key: str,
        version_id: str | None = None,
        request_payer: str | None = None,
        permission: str = "metadata",
        checksum_mode: bool = False,
    ) -> StorageObject:
        if permission not in {"metadata", "download", "upload"}:
            raise ValueError("Invalid object inspection permission")
        self._check(bucket, key, permission)
        params: dict[str, Any] = {"Bucket": bucket, "Key": key}
        if checksum_mode:
            params["ChecksumMode"] = "ENABLED"
        if version_id:
            params["VersionId"] = version_id
        if str(request_payer or "").strip():
            params["RequestPayer"] = str(request_payer).strip()
        try:
            with measure("s3_ms"):
                response = self._listing_client.head_object(**params)
        except self._client_error as exc:
            raise self._translate_error(exc, bucket=bucket, key=key) from exc
        return self._to_storage_object(bucket=bucket, key=key, response=response)

    def list_buckets(
        self, *, continuation_token: str | None = None, cache_ttl: int, refresh: bool = False
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"MaxBuckets": 100}
        if continuation_token:
            params["ContinuationToken"] = continuation_token
        response = self.listing_cache.get(
            ("buckets", tuple(sorted(params.items()))),
            ttl=cache_ttl,
            refresh=refresh,
            fetch=lambda: self._listing_client.list_buckets(**params),
        )
        return {
            "items": [
                {
                    "name": item["Name"],
                    "region": item.get("BucketRegion"),
                    "created_at": item["CreationDate"].isoformat(),
                }
                for item in response.get("Buckets", [])
            ],
            "next_continuation_token": response.get("ContinuationToken"),
        }

    def open_object(self, *, bucket: str, key: str, version_id: str | None = None):
        self._check(bucket, key, "download")
        params = {"Bucket": bucket, "Key": key}
        if version_id:
            params["VersionId"] = version_id
        try:
            result = self._client.get_object(**params)
        except self._client_error as exc:
            raise self._translate_error(exc, bucket=bucket, key=key) from exc
        return result["Body"], result.get("ContentType")

    def object_response(
        self,
        *,
        bucket: str,
        key: str,
        version_id: str | None = None,
        head: bool = False,
        byte_range: str | None = None,
        request_payer: str | None = None,
        if_match: str | None = None,
        if_none_match: str | None = None,
        if_modified_since: datetime | None = None,
        if_unmodified_since: datetime | None = None,
    ) -> dict[str, Any]:
        """Return S3 response metadata and its bounded-readable body.

        GET supplies validators atomically to S3; callers do not race a HEAD
        against an unconditional GET. Storage authorization remains mandatory.
        """
        self._check(bucket, key, "download")
        params: dict[str, Any] = {"Bucket": bucket, "Key": key}
        if version_id:
            params["VersionId"] = version_id
        if request_payer:
            params["RequestPayer"] = request_payer
        if byte_range:
            params["Range"] = byte_range
        for name, value in (
            ("IfMatch", if_match),
            ("IfNoneMatch", if_none_match),
            ("IfModifiedSince", if_modified_since),
            ("IfUnmodifiedSince", if_unmodified_since),
        ):
            if value is not None:
                params[name] = value
        try:
            with measure("s3_ms"):
                return (self._client.head_object if head else self._client.get_object)(**params)
        except self._client_error as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            from fastapi import HTTPException

            http = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))
            if http in {304, 412, 416} or code in {
                "NotModified",
                "PreconditionFailed",
                "InvalidRange",
            }:
                raise HTTPException(
                    http
                    if http in {304, 412, 416}
                    else {"NotModified": 304, "PreconditionFailed": 412, "InvalidRange": 416}[code],
                    "Object condition was not satisfied",
                    headers={
                        name: value
                        for name, value in exc.response.get("ResponseMetadata", {})
                        .get("HTTPHeaders", {})
                        .items()
                        if name.lower() in {"etag", "last-modified"}
                    },
                ) from exc
            raise self._translate_error(exc, bucket=bucket, key=key) from exc

    def begin_multipart(
        self, *, bucket: str, key: str, content_type: str, metadata: dict | None = None
    ) -> str:
        self._check(bucket, key, "upload")
        return self._client.create_multipart_upload(
            Bucket=bucket, Key=key, ContentType=content_type, Metadata=metadata or {}
        )["UploadId"]

    def upload_part(
        self, *, bucket: str, key: str, upload_id: str, part_number: int, body: bytes
    ) -> str:
        self._check(bucket, key, "upload")
        return self._client.upload_part(
            Bucket=bucket, Key=key, UploadId=upload_id, PartNumber=part_number, Body=body
        )["ETag"]

    def complete_multipart(
        self,
        *,
        bucket: str,
        key: str,
        upload_id: str,
        parts: list[dict],
        replace_etag: str | None = None,
    ):
        self._check(bucket, key, "upload")
        condition = {"IfMatch": replace_etag} if replace_etag else {"IfNoneMatch": "*"}
        try:
            return self._client.complete_multipart_upload(
                Bucket=bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
                **condition,
            )
        finally:
            self.listing_cache.invalidate()

    def abort_multipart(self, *, bucket: str, key: str, upload_id: str):
        self._check(bucket, key, "upload")
        return self._client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)

    def delete_reviewed_objects(self, *, bucket: str, objects: list[dict]):
        for item in objects:
            self._check(bucket, item["Key"], "delete")
        if (
            not objects
            or len(objects) > 1000
            or any(not o.get("Key") or not o.get("ETag") for o in objects)
        ):
            raise ValueError("Deletion requires 1..1000 exact keys with reviewed ETags")
        try:
            return self._client.delete_objects(
                Bucket=bucket, Delete={"Objects": objects, "Quiet": False}
            )
        finally:
            self.listing_cache.invalidate()

    def bucket_versioning(self, bucket: str) -> str:
        return self._client.get_bucket_versioning(Bucket=bucket).get("Status", "Unversioned")

    def list_objects(
        self,
        *,
        bucket: str,
        prefix: str,
        limit: int = 1000,
        request_payer: str | None = None,
    ) -> list[StorageObject]:
        self._check(bucket, prefix, "metadata")
        paginator = self._client.get_paginator("list_objects_v2")
        rows: list[StorageObject] = []
        try:
            params: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
            if str(request_payer or "").strip():
                params["RequestPayer"] = str(request_payer).strip()
            pages = paginator.paginate(**params)
            for page in pages:
                for item in page.get("Contents", []):
                    from fastapi import HTTPException

                    try:
                        self._check(bucket, str(item.get("Key") or ""), "metadata")
                    except HTTPException as exc:
                        if exc.status_code == 403:
                            continue
                        raise
                    rows.append(
                        StorageObject(
                            bucket=bucket,
                            key=str(item.get("Key") or ""),
                            version_id=None,
                            size=item.get("Size"),
                            content_type=None,
                            storage_class=item.get("StorageClass"),
                            etag=str(item.get("ETag") or "").strip('"') or None,
                        )
                    )
                    if len(rows) >= max(1, int(limit)):
                        return rows
        except self._client_error as exc:
            raise self._translate_error(exc, bucket=bucket, key=prefix) from exc
        return rows

    def list_share_candidates(
        self,
        *,
        bucket: str,
        prefix: str,
        limit: int = 1000,
        continuation_token: str | None = None,
        request_payer: str | None = None,
    ):
        """Bounded raw candidates; the canonical caller must filter disclosure."""
        self._check(bucket, prefix, "metadata")
        params = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": max(1, min(int(limit), 1000))}
        if continuation_token:
            params["ContinuationToken"] = continuation_token
        if request_payer:
            params["RequestPayer"] = request_payer
        try:
            response = self._listing_client.list_objects_v2(**params)
        except self._client_error as exc:
            raise self._translate_error(exc, bucket=bucket, key=prefix) from exc
        return {
            "objects": [
                StorageObject(
                    bucket=bucket,
                    key=item["Key"],
                    size=item.get("Size"),
                    etag=item.get("ETag"),
                    storage_class=item.get("StorageClass"),
                    last_modified=item["LastModified"].isoformat()
                    if item.get("LastModified")
                    else None,
                )
                for item in response.get("Contents", ())
            ],
            "next_continuation_token": response.get("NextContinuationToken"),
        }

    def browse_prefix(
        self,
        *,
        bucket: str,
        prefix: str = "",
        limit: int = 200,
        continuation_token: str | None = None,
        request_payer: str | None = None,
        cache_ttl: int,
        refresh: bool = False,
    ) -> dict[str, Any]:
        self._check(bucket, prefix, "metadata")
        params: dict[str, Any] = {
            "Bucket": bucket,
            "Prefix": str(prefix or ""),
            "Delimiter": "/",
            "MaxKeys": max(1, min(int(limit), 1000)),
        }
        if str(continuation_token or "").strip():
            params["ContinuationToken"] = str(continuation_token).strip()
        if str(request_payer or "").strip():
            params["RequestPayer"] = str(request_payer).strip()
        try:
            response = self.listing_cache.get(
                ("objects", tuple(sorted(params.items()))),
                ttl=cache_ttl,
                refresh=refresh,
                fetch=lambda: self._listing_client.list_objects_v2(**params),
            )
        except self._client_error as exc:
            raise self._translate_error(exc, bucket=bucket, key=prefix) from exc
        # Reuse only exact, zero-byte directory markers in this listing page.
        # CommonPrefixes alone has no timestamp; never inspect descendants or HEAD markers.
        marker_dates = {
            str(item["Key"]): item["LastModified"].isoformat()
            for item in response.get("Contents", [])
            if str(item.get("Key") or "").endswith("/")
            and item.get("Size") == 0
            and item.get("LastModified") is not None
        }
        prefixes = [
            StoragePrefix(
                bucket=bucket,
                prefix=str(item.get("Prefix") or ""),
                marker_last_modified=marker_dates.get(str(item.get("Prefix") or "")),
            )
            for item in response.get("CommonPrefixes", [])
            if item.get("Prefix") is not None
        ]
        prefix_keys = {item.prefix for item in prefixes}
        objects = [
            StorageObject(
                bucket=bucket,
                key=str(item.get("Key") or ""),
                version_id=None,
                size=item.get("Size"),
                content_type=None,
                storage_class=item.get("StorageClass"),
                etag=str(item.get("ETag") or "").strip('"') or None,
                last_modified=item["LastModified"].isoformat()
                if item.get("LastModified") is not None
                else None,
            )
            for item in response.get("Contents", [])
            if item.get("Key") is not None
            and str(item["Key"]) != prefix
            and str(item["Key"]) not in prefix_keys
        ]
        return {
            "prefixes": prefixes,
            "objects": objects,
            "is_truncated": bool(response.get("IsTruncated")),
            "next_continuation_token": (
                str(response.get("NextContinuationToken") or "").strip() or None
            ),
        }

    def get_object_bytes(
        self,
        *,
        bucket: str,
        key: str,
        version_id: str | None = None,
        request_payer: str | None = None,
    ) -> bytes:
        self._check(bucket, key, "download")
        params: dict[str, Any] = {"Bucket": bucket, "Key": key}
        if version_id:
            params["VersionId"] = version_id
        if str(request_payer or "").strip():
            params["RequestPayer"] = str(request_payer).strip()
        try:
            response = self._client.get_object(**params)
        except self._client_error as exc:
            raise self._translate_error(exc, bucket=bucket, key=key) from exc
        return bytes(response["Body"].read())

    def copy_object(
        self,
        *,
        source_bucket: str,
        source_key: str,
        dest_bucket: str,
        dest_key: str,
    ) -> StorageObject:
        self._reject_session_record_export(source_bucket, source_key)
        self._check(source_bucket, source_key, "download")
        self._check(dest_bucket, dest_key, "upload")
        source = self.head_object(bucket=source_bucket, key=source_key)
        if source.size == 0:
            return self.put_bytes(
                bucket=dest_bucket, key=dest_key, body=b"", content_type=source.content_type
            )
        if source.size is None or not source.etag:
            raise StorageError("Copy requires an observed source size and ETag")
        copy_source = {"Bucket": source_bucket, "Key": source_key}
        if source.version_id:
            copy_source["VersionId"] = source.version_id
        upload_id = self.begin_multipart(
            bucket=dest_bucket,
            key=dest_key,
            content_type=source.content_type or "application/octet-stream",
            metadata=source.metadata,
        )
        parts = []
        try:
            chunk_size = max(512 * 1024**2, (source.size + 9999) // 10000)
            for number, offset in enumerate(range(0, source.size, chunk_size), 1):
                response = self._client.upload_part_copy(
                    Bucket=dest_bucket,
                    Key=dest_key,
                    UploadId=upload_id,
                    PartNumber=number,
                    CopySource=copy_source,
                    CopySourceIfMatch=source.etag,
                    **(
                        {
                            "CopySourceRange": f"bytes={offset}-{min(offset + chunk_size, source.size) - 1}"
                        }
                        if source.size > chunk_size
                        else {}
                    ),
                )
                parts.append({"PartNumber": number, "ETag": response["CopyPartResult"]["ETag"]})
            self.complete_multipart(
                bucket=dest_bucket, key=dest_key, upload_id=upload_id, parts=parts
            )
        except self._client_error as exc:
            # Abort only this operation's incomplete upload; never retry an overwrite.
            self.abort_multipart(bucket=dest_bucket, key=dest_key, upload_id=upload_id)
            raise self._translate_error(exc, bucket=dest_bucket, key=dest_key) from exc
        return self.head_object(bucket=dest_bucket, key=dest_key)

    def put_bytes(
        self,
        *,
        bucket: str,
        key: str,
        body: bytes,
        content_type: str | None = None,
    ) -> StorageObject:
        self._check(bucket, key, "upload")
        params: dict[str, Any] = {
            "Bucket": bucket,
            "Key": key,
            "Body": body,
            "IfNoneMatch": "*",
        }
        if content_type:
            params["ContentType"] = content_type
        try:
            self._client.put_object(**params)
            self.listing_cache.invalidate()
        except self._client_error as exc:
            raise self._translate_error(exc, bucket=bucket, key=key) from exc
        return self.head_object(bucket=bucket, key=key)

    def put_object_tags(self, *, bucket: str, key: str, tags: dict[str, str]) -> None:
        self._check(bucket, key, "upload")
        merged = dict(self.get_object_tags(bucket=bucket, key=key))
        merged.update({str(k): str(v) for k, v in tags.items() if str(v).strip()})
        try:
            self._client.put_object_tagging(
                Bucket=bucket,
                Key=key,
                Tagging={
                    "TagSet": [
                        {"Key": tag_key, "Value": tag_value}
                        for tag_key, tag_value in sorted(merged.items())
                    ]
                },
            )
        except self._client_error as exc:
            raise self._translate_error(exc, bucket=bucket, key=key) from exc

    def get_object_tags(self, *, bucket: str, key: str) -> dict[str, str]:
        self._check(bucket, key, "metadata")
        try:
            response = self._client.get_object_tagging(Bucket=bucket, Key=key)
        except self._client_error as exc:
            raise self._translate_error(exc, bucket=bucket, key=key) from exc
        tags: dict[str, str] = {}
        for item in response.get("TagSet", []):
            tag_key = str(item.get("Key") or "").strip()
            if tag_key:
                tags[tag_key] = str(item.get("Value") or "")
        return tags

    def set_retention(
        self,
        *,
        bucket: str,
        key: str,
        mode: str,
        retain_until: datetime,
        version_id: str,
    ) -> None:
        if not version_id or version_id == "null":
            raise ValueError("AWS retention requires a non-null version")
        self._check(bucket, key, "retention")
        try:
            self._client.put_object_retention(
                Bucket=bucket,
                VersionId=version_id,
                Key=key,
                Retention={
                    "Mode": str(mode or "GOVERNANCE").strip().upper(),
                    "RetainUntilDate": retain_until,
                },
            )
        except self._client_error as exc:
            raise self._translate_error(exc, bucket=bucket, key=key) from exc

    def generate_presigned_get_url(
        self,
        *,
        bucket: str,
        key: str,
        expires_in: int,
        version_id: str | None = None,
        request_payer: str | None = None,
        inline_content_type: str | None = None,
    ) -> str:
        self._reject_session_record_export(bucket, key)
        self._check(bucket, key, "download")
        params: dict[str, Any] = {
            "Bucket": bucket,
            "Key": key,
            "ResponseContentDisposition": "attachment",
        }
        if inline_content_type is not None:
            from dewey_service.atlas_documents import PREVIEW_CONTENT_TYPES

            if inline_content_type not in PREVIEW_CONTENT_TYPES:
                raise ValueError("Unsupported inline preview content type")
            params["ResponseContentDisposition"] = "inline"
            params["ResponseContentType"] = inline_content_type
            params["ResponseCacheControl"] = "private, no-store"
        if version_id:
            params["VersionId"] = version_id
        if str(request_payer or "").strip():
            params["RequestPayer"] = str(request_payer).strip()
        try:
            return str(
                self._client.generate_presigned_url(
                    "get_object",
                    Params=params,
                    ExpiresIn=max(1, int(expires_in)),
                )
            )
        except self._client_error as exc:
            raise self._translate_error(exc, bucket=bucket, key=key) from exc

    def generate_presigned_upload(
        self,
        *,
        bucket: str,
        key: str,
        expires_in: int,
        content_type: str | None = None,
    ) -> dict[str, Any]:
        self._check(bucket, key, "upload")
        params: dict[str, Any] = {"Bucket": bucket, "Key": key, "IfNoneMatch": "*"}
        headers: dict[str, str] = {"If-None-Match": "*"}
        if content_type:
            params["ContentType"] = content_type
            headers["Content-Type"] = content_type
        try:
            url = self._client.generate_presigned_url(
                "put_object",
                Params=params,
                ExpiresIn=max(1, int(expires_in)),
            )
        except self._client_error as exc:
            raise self._translate_error(exc, bucket=bucket, key=key) from exc
        return {
            "method": "PUT",
            "url": str(url),
            "headers": headers,
        }

    def _to_storage_object(
        self,
        *,
        bucket: str,
        key: str,
        response: dict[str, Any],
    ) -> StorageObject:
        return StorageObject(
            bucket=bucket,
            key=key,
            version_id=response.get("VersionId"),
            size=response.get("ContentLength"),
            content_type=response.get("ContentType"),
            storage_class=response.get("StorageClass"),
            etag=str(response.get("ETag") or "").strip('"') or None,
            sha256=str(response.get("ChecksumSHA256") or "").strip() or None,
            checksum_type=str(response.get("ChecksumType") or "").strip() or None,
            metadata=dict(response.get("Metadata") or {}),
            last_modified=response["LastModified"].isoformat()
            if response.get("LastModified")
            else None,
        )

    def _translate_error(self, exc: Exception, *, bucket: str, key: str) -> StorageError:
        error = getattr(exc, "response", {}).get("Error", {})
        code = str(error.get("Code") or "").strip()
        message = str(error.get("Message") or f"{bucket}/{key}").strip()
        if code in {"404", "NoSuchKey", "NotFound"}:
            return StorageObjectNotFoundError(message)
        if code in {"403", "AccessDenied"}:
            return StoragePermissionError(message)
        return StorageError(message)
