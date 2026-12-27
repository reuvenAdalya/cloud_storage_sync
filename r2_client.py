# -*- coding: utf-8 -*-
"""S3 / Cloudflare R2 client based on boto3.

This module is intentionally free of any Qt / QGIS imports so it can run
safely inside a background worker thread (QgsTask).

boto3 is not part of QGIS, so a pinned, trimmed copy ships inside the plugin's
vendor folder (see vendor_bootstrap.py). Nothing is downloaded at run time.
"""

import os
import time

from . import vendor_bootstrap


# Try to make boto3 importable on module load (cheap if already vendored).
vendor_bootstrap.ensure_loaded()


def boto3_available() -> bool:
    """Return True iff boto3 can be imported right now."""
    try:
        import boto3  # noqa: F401
        import botocore  # noqa: F401
        return True
    except Exception:
        return False


class PreconditionFailed(Exception):
    """A conditional write lost: the object already exists, or it changed."""


# A single PUT / CopyObject is limited to 5 GiB; above that S3 needs multipart.
_SINGLE_PUT_LIMIT = 64 * 1024 * 1024
_PART_SIZE = 64 * 1024 * 1024
_COPY_LIMIT = 5 * 1024 ** 3
_COPY_PART_SIZE = 512 * 1024 * 1024


class R2Client:
    """A small wrapper over a boto3 S3 client configured for R2/S3."""

    def __init__(self, settings: dict):
        from boto3.session import Session
        from botocore.config import Config

        endpoint = (settings.get("endpoint") or "").strip().rstrip("/")
        region = (settings.get("region") or "auto").strip() or "auto"

        self.bucket = (settings.get("bucket") or "").strip()
        self.prefix = (settings.get("folder") or "").strip().strip("/")

        session = Session()
        self._client = session.client(
            "s3",
            endpoint_url=endpoint or None,
            aws_access_key_id=(settings.get("access_key") or "").strip(),
            aws_secret_access_key=(settings.get("secret_key") or "").strip(),
            region_name=region,
            config=Config(
                signature_version="s3v4",
                # Path-style addressing is the safe choice for custom S3
                # endpoints such as R2's <account>.r2.cloudflarestorage.com.
                s3={"addressing_style": "path"},
                retries={"max_attempts": 5, "mode": "standard"},
            ),
        )

    # --- key helpers ------------------------------------------------------
    def full_key(self, key: str) -> str:
        """Add the folder this client works in and normalise separators."""
        key = key.replace("\\", "/").lstrip("/")
        if self.prefix:
            return f"{self.prefix}/{key}"
        return key

    # --- operations -------------------------------------------------------
    def test_connection(self):
        """Raises on failure. Used by the 'Test connection' button."""
        # head_bucket is the cheapest authenticated call that proves access.
        self._client.head_bucket(Bucket=self.bucket)
        return True

    def _pages(self, **kwargs):
        here = self.prefix + "/" if self.prefix else ""
        return self._client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=here, **kwargs)

    def list_objects(self):
        """[{key, size}, ...] of everything in this client's folder."""
        return [{"key": o["Key"], "size": int(o.get("Size") or 0)}
                for page in self._pages() for o in page.get("Contents") or []]

    def is_empty(self):
        page = next(iter(self._pages(PaginationConfig={"MaxItems": 1,
                                                       "PageSize": 1})), {})
        return not page.get("Contents")

    def folders(self):
        """Names of the folders directly below this client's folder."""
        start = len(self.prefix) + 1 if self.prefix else 0
        return [p["Prefix"][start:].rstrip("/")
                for page in self._pages(Delimiter="/")
                for p in page.get("CommonPrefixes") or []]

    def delete_keys(self, keys):
        """Delete a collection of *full* keys (already prefixed). Batched.

        delete_objects answers HTTP 200 even when individual keys fail, so the
        per-key errors are checked and raised.
        """
        keys = list(keys)
        deleted = []
        for i in range(0, len(keys), 1000):  # S3 delete_objects limit
            batch = keys[i:i + 1000]
            resp = self._client.delete_objects(
                Bucket=self.bucket,
                Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True},
            )
            failed = (resp or {}).get("Errors") or []
            if failed:
                raise RuntimeError(
                    f"{len(failed)} object(s) could not be deleted, e.g. "
                    f"{failed[0].get('Key')}: {failed[0].get('Message')}")
            deleted.extend(batch)
        return deleted

    # --- primitives used by catalog.py ----------------------------------
    # All keys here are RELATIVE; the configured prefix is applied inside.
    def _call(self, operation, **kwargs):
        """Run one boto3 call, retrying on HTTP 429.

        R2 allows one write per second to the same key and answers 429 beyond
        that. botocore only retries the throttling codes AWS uses, so the
        status is handled here. Raises PreconditionFailed on HTTP 412.
        """
        from botocore.exceptions import ClientError
        body = kwargs.get("Body")
        delay = 1.0
        for attempt in range(6):
            try:
                return getattr(self._client, operation)(
                    Bucket=self.bucket, **kwargs)
            except ClientError as exc:
                status = exc.response.get(
                    "ResponseMetadata", {}).get("HTTPStatusCode")
                if status == 412:
                    raise PreconditionFailed(
                        kwargs.get("Key", operation)) from exc
                if status != 429 or attempt == 5:
                    raise
            if hasattr(body, "seek"):
                body.seek(0)
            time.sleep(delay)
            delay = min(delay * 2, 8.0)

    @staticmethod
    def _headers(content_type, cache_control, content_disposition, metadata):
        extra = {
            "ContentType": content_type,
            "CacheControl": cache_control,
            "ContentDisposition": content_disposition,
            "Metadata": metadata,
        }
        return {k: v for k, v in extra.items() if v}

    def head(self, key: str):
        """{size, etag, metadata} of an object, or None if it is missing."""
        from botocore.exceptions import ClientError
        try:
            r = self._call("head_object", Key=self.full_key(key))
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code", "") in (
                    "404", "NoSuchKey", "NotFound"):
                return None
            raise
        return {"size": int(r.get("ContentLength") or 0),
                "etag": r.get("ETag"), "metadata": r.get("Metadata") or {}}

    def get_bytes(self, key: str):
        """(content, etag) of a small object, or (None, None) if missing."""
        from botocore.exceptions import ClientError
        try:
            r = self._call("get_object", Key=self.full_key(key))
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code", "") in (
                    "404", "NoSuchKey", "NotFound"):
                return None, None
            raise
        return r["Body"].read(), r.get("ETag")

    def put_bytes(self, key: str, data: bytes, content_type=None,
                  cache_control=None, content_disposition=None, metadata=None,
                  if_none_match=False, if_match=None):
        """Write a small object. Returns its new ETag."""
        kwargs = self._headers(content_type, cache_control,
                               content_disposition, metadata)
        if if_none_match:
            kwargs["IfNoneMatch"] = "*"
        if if_match:
            kwargs["IfMatch"] = if_match
        r = self._call("put_object", Key=self.full_key(key), Body=data,
                       **kwargs)
        return r.get("ETag")

    def create_file(self, local_path: str, key: str, content_type=None,
                    cache_control=None, metadata=None, is_canceled=None):
        """Upload a file to a key that must not exist yet.

        Raises PreconditionFailed if the key is taken. boto3's upload_file is
        not used because its transfer manager rejects IfNoneMatch.
        Returns False if cancelled part-way (nothing is left behind).
        """
        full = self.full_key(key)
        headers = self._headers(content_type, cache_control, None, metadata)
        size = os.path.getsize(local_path)
        if size <= _SINGLE_PUT_LIMIT:
            with open(local_path, "rb") as fh:
                self._call("put_object", Key=full, Body=fh, IfNoneMatch="*",
                           **headers)
            return True

        upload_id = self._call("create_multipart_upload", Key=full,
                               **headers)["UploadId"]
        try:
            parts = []
            with open(local_path, "rb") as fh:
                while True:
                    if is_canceled is not None and is_canceled():
                        self._call("abort_multipart_upload", Key=full,
                                   UploadId=upload_id)
                        return False
                    chunk = fh.read(_PART_SIZE)
                    if not chunk:
                        break
                    n = len(parts) + 1
                    r = self._call("upload_part", Key=full, UploadId=upload_id,
                                   PartNumber=n, Body=chunk)
                    parts.append({"PartNumber": n, "ETag": r["ETag"]})
            self._call("complete_multipart_upload", Key=full,
                       UploadId=upload_id, IfNoneMatch="*",
                       MultipartUpload={"Parts": parts})
            return True
        except Exception:
            try:
                self._call("abort_multipart_upload", Key=full,
                           UploadId=upload_id)
            except Exception as exc:
                # R2 drops unfinished uploads by itself after 7 days.
                print(f"Cloud Storage Sync: could not abort upload: {exc}")
            raise

    def copy(self, src_key: str, dst_key: str, content_type=None,
             cache_control=None, metadata=None):
        """Copy inside the bucket, replacing dst. No data passes through here."""
        src = {"Bucket": self.bucket, "Key": self.full_key(src_key)}
        dst = self.full_key(dst_key)
        headers = self._headers(content_type, cache_control, None, metadata)
        info = self.head(src_key)
        if info is None:
            raise FileNotFoundError(src_key)
        if info["size"] <= _COPY_LIMIT:
            self._call("copy_object", Key=dst, CopySource=src,
                       MetadataDirective="REPLACE", **headers)
            return

        upload_id = self._call("create_multipart_upload", Key=dst,
                               **headers)["UploadId"]
        parts = []
        for start in range(0, info["size"], _COPY_PART_SIZE):
            end = min(start + _COPY_PART_SIZE, info["size"]) - 1
            n = len(parts) + 1
            r = self._call("upload_part_copy", Key=dst, UploadId=upload_id,
                           PartNumber=n, CopySource=src,
                           CopySourceRange=f"bytes={start}-{end}")
            parts.append({"PartNumber": n,
                          "ETag": r["CopyPartResult"]["ETag"]})
        self._call("complete_multipart_upload", Key=dst, UploadId=upload_id,
                   MultipartUpload={"Parts": parts})


# Map of extension -> content type, so the static server serves them sensibly.
CONTENT_TYPES = {
    ".fgb": "application/octet-stream",
    ".parquet": "application/octet-stream",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    # QLR is intentionally served as octet-stream so browsers download it
    # rather than rendering the XML inline. The matching upload also sets
    # Content-Disposition: attachment to force the download dialog.
    ".qlr": "application/octet-stream",
    ".qml": "application/xml; charset=utf-8",
    # QGIS refuses a remote SVG that is not served with its real type and
    # silently draws a "?" placeholder instead.
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}


def guess_content_type(path: str):
    return CONTENT_TYPES.get(os.path.splitext(path)[1].lower())
