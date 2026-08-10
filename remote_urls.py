# -*- coding: utf-8 -*-
"""Helpers to build the public / vsicurl URLs for uploaded objects."""

import urllib.parse


def _join_key(prefix, rel_key):
    rel_key = rel_key.replace("\\", "/").lstrip("/")
    prefix = (prefix or "").strip().strip("/")
    return f"{prefix}/{rel_key}" if prefix else rel_key


def public_url(base_public_url, prefix, rel_key):
    """Full HTTPS URL to the object, with each path segment percent-encoded."""
    base = (base_public_url or "").rstrip("/")
    key = _join_key(prefix, rel_key)
    encoded = urllib.parse.quote(key, safe="/")
    return f"{base}/{encoded}"


def vsicurl_url(base_public_url, prefix, rel_key):
    """A /vsicurl/ data source string usable directly inside QGIS / GDAL."""
    return "/vsicurl/" + public_url(base_public_url, prefix, rel_key)
