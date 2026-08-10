# -*- coding: utf-8 -*-
"""Persistent settings for the R2 Spatial Sync plugin.

Stored with QSettings under the "R2SpatialSync" group. Note that the secret
access key is stored in QSettings as plain text (same as most S3 GUI tools).
For higher security you may later migrate credentials to the QGIS
authentication database (QgsAuthManager); the rest of the plugin only reads
the resolved values from here.
"""

from qgis.PyQt.QtCore import QSettings

GROUP = "R2SpatialSync"

# key -> default value
_DEFAULTS = {
    "bucket": "",
    "endpoint": "",          # e.g. https://<accountid>.r2.cloudflarestorage.com
    "public_url": "",        # e.g. https://pub-xxxx.r2.dev  or a custom domain
    "access_key": "",
    "secret_key": "",
    "region": "auto",        # R2 ignores regions; "auto" is the safe default
    "extra_prefix": "",      # optional key prefix (sub-folder) inside the bucket
}


class R2Settings:
    """Thin typed wrapper around QSettings for this plugin."""

    def __init__(self):
        self._s = QSettings()

    def get(self, key):
        self._s.beginGroup(GROUP)
        try:
            return self._s.value(key, _DEFAULTS.get(key, ""))
        finally:
            self._s.endGroup()

    def set(self, key, value):
        self._s.beginGroup(GROUP)
        try:
            self._s.setValue(key, value)
        finally:
            self._s.endGroup()

    def as_dict(self):
        return {k: self.get(k) for k in _DEFAULTS}

    # --- per-bucket Public URL memory -------------------------------------
    # Cloudflare assigns a distinct pub-<hash>.r2.dev to every bucket and it
    # cannot be derived, so we cache bucket -> public_url. Stored in a nested
    # sub-group so it never collides with the flat settings keys above.
    _BUCKET_URLS = GROUP + "/bucketUrls"

    def public_url_for_bucket(self, bucket):
        bucket = str(bucket or "").strip()
        if not bucket:
            return ""
        self._s.beginGroup(self._BUCKET_URLS)
        try:
            return str(self._s.value(bucket, "") or "")
        finally:
            self._s.endGroup()

    def remember_public_url(self, bucket, url):
        bucket = str(bucket or "").strip()
        url = str(url or "").strip()
        if not bucket or not url:
            return
        self._s.beginGroup(self._BUCKET_URLS)
        try:
            self._s.setValue(bucket, url)
        finally:
            self._s.endGroup()

    def update(self, values: dict):
        for k, v in values.items():
            if k in _DEFAULTS:
                self.set(k, v)

    # --- validation -------------------------------------------------------
    def missing_required(self):
        """Return a list of human-readable names of missing required fields."""
        required = {
            "bucket": "Bucket name",
            "endpoint": "Endpoint URL",
            "public_url": "Public URL",
            "access_key": "Access Key ID",
            "secret_key": "Secret Access Key",
        }
        missing = []
        for key, label in required.items():
            if not str(self.get(key)).strip():
                missing.append(label)
        return missing
