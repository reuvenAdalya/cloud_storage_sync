# -*- coding: utf-8 -*-
"""S3 / Cloudflare R2 client based on boto3.

This module is intentionally free of any Qt / QGIS imports so it can run
safely inside a background worker thread (QgsTask).

boto3 is not bundled with QGIS by default, but the plugin includes a vendor
bootstrap that downloads the required wheels from PyPI on first use (without
calling pip — see vendor_bootstrap.py). The bootstrap requires nothing more
than the standard library and a working internet connection at install time.
"""

import os
import sys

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


def install_boto3(progress=None):
    """Download boto3 + dependencies into the plugin's vendor folder.

    progress: optional callable ``progress(stage_text, fraction)`` invoked from
              vendor_bootstrap while wheels are being fetched.

    Returns (success: bool, output: str). On success boto3 is importable for
    the rest of the running QGIS session and on every subsequent launch.
    """
    ok, log = vendor_bootstrap.install_vendor(progress=progress)
    if ok:
        vendor_bootstrap.activate()
        # final smoke test
        if not boto3_available():
            return False, "\n".join(log + [
                "",
                "Wheels were downloaded but boto3 still cannot be imported. "
                "Try restarting QGIS — the vendor folder is at:",
                f"  {vendor_bootstrap.vendor_dir()}"])
        return True, "\n".join(log)
    return False, "\n".join(log)


def clear_vendor():
    """Wipe the vendor folder (used by the 'Reinstall' / retry button)."""
    vendor_bootstrap.clear_vendor()


class R2Client:
    """A small wrapper over a boto3 S3 client configured for R2/S3."""

    def __init__(self, settings: dict):
        from boto3.session import Session
        from botocore.config import Config

        endpoint = (settings.get("endpoint") or "").strip().rstrip("/")
        region = (settings.get("region") or "auto").strip() or "auto"

        self.bucket = (settings.get("bucket") or "").strip()
        self.prefix = (settings.get("extra_prefix") or "").strip().strip("/")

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
        """Apply the optional bucket prefix and normalise separators."""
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

    def upload_file(self, local_path: str, key: str, content_type: str = None,
                    content_disposition: str = None):
        """Upload a single file. Sends ContentType / ContentDisposition headers
        when provided so the static server can return them on download.
        """
        extra = {}
        if content_type:
            extra["ContentType"] = content_type
        if content_disposition:
            extra["ContentDisposition"] = content_disposition
        # upload_file transparently uses multipart for large files (rasters).
        self._client.upload_file(
            Filename=local_path,
            Bucket=self.bucket,
            Key=self.full_key(key),
            ExtraArgs=extra or None,
        )

    def download_file(self, key: str, local_path: str) -> bool:
        """Download an object to a local path. Returns True on success, False
        if the object doesn't exist. Re-raises other errors.
        """
        from botocore.exceptions import ClientError
        try:
            self._client.download_file(
                Bucket=self.bucket,
                Key=self.full_key(key),
                Filename=local_path,
            )
            return True
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    def object_exists(self, key: str) -> bool:
        """Return True if the object exists in the bucket."""
        from botocore.exceptions import ClientError
        try:
            self._client.head_object(Bucket=self.bucket, Key=self.full_key(key))
            return True
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    def list_keys(self, prefix: str = None):
        """Return the set of object keys under the (prefixed) namespace."""
        keys = set()
        paginator = self._client.get_paginator("list_objects_v2")
        list_prefix = self.full_key(prefix) if prefix else (self.prefix or "")
        kwargs = {"Bucket": self.bucket}
        if list_prefix:
            kwargs["Prefix"] = list_prefix
        for page in paginator.paginate(**kwargs):
            for obj in page.get("Contents", []) or []:
                keys.add(obj["Key"])
        return keys

    def list_objects(self, prefix: str = None):
        """Return [{key, size, last_modified}, ...] for every object in the
        bucket under the configured prefix. Used by the "Server contents"
        panel; richer than list_keys.
        """
        rows = []
        paginator = self._client.get_paginator("list_objects_v2")
        list_prefix = self.full_key(prefix) if prefix else (self.prefix or "")
        kwargs = {"Bucket": self.bucket}
        if list_prefix:
            kwargs["Prefix"] = list_prefix
        for page in paginator.paginate(**kwargs):
            for obj in page.get("Contents", []) or []:
                rows.append({
                    "key": obj["Key"],
                    "size": int(obj.get("Size") or 0),
                    "last_modified": obj.get("LastModified"),
                })
        return rows

    def delete_keys(self, keys):
        """Delete a collection of *full* keys (already prefixed). Batched."""
        keys = list(keys)
        deleted = []
        for i in range(0, len(keys), 1000):  # S3 delete_objects limit
            batch = keys[i:i + 1000]
            self._client.delete_objects(
                Bucket=self.bucket,
                Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True},
            )
            deleted.extend(batch)
        return deleted


# Extensions that the plugin produces and is therefore allowed to delete in
# MIRROR mode. Any other extension found on the server is treated as "foreign"
# content and is left alone, even when MIRROR is on.
MANAGED_EXTENSIONS = (".fgb", ".parquet", ".tif", ".tiff", ".qlr", ".csv")


def is_plugin_managed_key(key: str) -> bool:
    """Return True if a bucket key looks like something this plugin created."""
    lower = key.lower()
    return lower.endswith(MANAGED_EXTENSIONS)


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
    ".csv": "text/csv; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}


def guess_content_type(path: str):
    return CONTENT_TYPES.get(os.path.splitext(path)[1].lower())
