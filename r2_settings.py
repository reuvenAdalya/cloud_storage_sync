# -*- coding: utf-8 -*-
"""Persistent settings for the Cloud Storage Sync plugin.

Stored with QSettings under the "CloudStorageSync" group (settings from the
plugin's former name, "R2SpatialSync", are migrated on first use). Note that
the secret
access key is stored in QSettings as plain text (same as most S3 GUI tools).
For higher security you may later migrate credentials to the QGIS
authentication database (QgsAuthManager); the rest of the plugin only reads
the resolved values from here.
"""

from qgis.PyQt.QtCore import QSettings

GROUP = "CloudStorageSync"
_LEGACY_GROUP = "R2SpatialSync"   # the plugin's former name; settings migrate

# key -> default value
_DEFAULTS = dict.fromkeys((
    "bucket",
    "endpoint",          # e.g. https://<accountid>.r2.cloudflarestorage.com
    "public_url",        # e.g. https://pub-xxxx.r2.dev  or a custom domain
    "access_key",
    "secret_key",
    "region",
    "catalog",           # name of the catalog = its folder in the bucket
    "prefix",            # optional folders inside the catalog
    "vector_format",     # default for new layers: "fgb" / "parquet"
    "crs",               # default target CRS, "" = keep each layer's own
    "versioning",        # default for a new catalog: "keep" / "replace"
    "window",            # size and place of the window
    "make_qlr",          # keep one QLR with all the layers in the catalog
    "download_qlr",      # the publish button also saves that QLR locally
    "qlr_folder",        # where such a QLR was last saved on this computer
    "backup_folder",     # where the last backup of a switched project went
    "copy_folder",       # where the last switched copy of a project went
    "help_visible",      # the help panel is open
    "help_width",        # and this wide
), "")
_DEFAULTS["region"] = "auto"   # R2 ignores regions; "auto" is the safe default
_DEFAULTS["make_qlr"] = True
_DEFAULTS["download_qlr"] = True
_DEFAULTS["help_visible"] = True
_DEFAULTS["help_width"] = 300


class R2Settings:
    """Thin typed wrapper around QSettings for this plugin."""

    def __init__(self):
        self._s = QSettings()
        self._migrate_legacy_group()

    def _migrate_legacy_group(self):
        """Copy settings saved under the plugin's former name, once.

        Runs only when the new group is empty and the old one has data, so the
        user keeps their bucket, keys and per-bucket URLs after the rename.
        allKeys() recurses, so the bucketUrls sub-group comes along too.
        """
        s = self._s
        s.beginGroup(GROUP)
        has_new = bool(s.allKeys())
        s.endGroup()
        if has_new:
            return
        s.beginGroup(_LEGACY_GROUP)
        legacy = {k: s.value(k) for k in s.allKeys()}
        s.endGroup()
        if not legacy:
            return
        s.beginGroup(GROUP)
        for key, value in legacy.items():
            s.setValue(key, value)
        s.endGroup()

    def get(self, key):
        self._s.beginGroup(GROUP)
        try:
            return self._s.value(key, _DEFAULTS.get(key, ""))
        finally:
            self._s.endGroup()

    def flag(self, key):
        """A yes/no setting; an INI file gives it back as text."""
        return str(self.get(key)).lower() in ("true", "1")

    def set(self, key, value):
        self._s.beginGroup(GROUP)
        try:
            self._s.setValue(key, value)
        finally:
            self._s.endGroup()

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


# What publishing needs, and how the fields are called in the dialog.
REQUIRED = (
    ("bucket", "Bucket"),
    ("public_url", "Public URL"),
    ("catalog", "Catalog"),
    ("endpoint", "R2_ENDPOINT (Settings tab)"),
    ("access_key", "AWS_ACCESS_KEY_ID (Settings tab)"),
    ("secret_key", "AWS_SECRET_ACCESS_KEY (Settings tab)"),
)


def missing(values, optional=()):
    """Labels of the required fields that are empty in `values`."""
    return [label for key, label in REQUIRED
            if key not in optional and not str(values.get(key) or "").strip()]
