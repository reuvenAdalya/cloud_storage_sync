# -*- coding: utf-8 -*-
"""Make the bundled boto3 importable.

QGIS does not include boto3, and pip is unreliable inside QGIS, so the plugin
ships a copy in its ``vendor`` folder. The versions are pinned and the folder
is produced by tools/build_vendor.py; nothing is downloaded at run time.
"""

import os
import sys


def vendor_dir():
    """Return the absolute path to the vendor folder next to this module."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")


def activate():
    """Prepend the vendor folder to sys.path so ``import boto3`` succeeds."""
    vd = vendor_dir()
    if os.path.isdir(vd) and vd not in sys.path:
        sys.path.insert(0, vd)


def ensure_loaded() -> bool:
    """Make boto3 importable if possible. Returns True iff successful."""
    activate()
    try:
        import boto3  # noqa: F401
        return True
    except Exception:
        return False
