# -*- coding: utf-8 -*-
"""Cloud Storage Sync - QGIS plugin entry point."""

# Make the vendored boto3 importable as early as possible — cheap when the
# vendor folder doesn't exist yet (first run), and just prepends sys.path
# otherwise.
from . import vendor_bootstrap as _vb
_vb.activate()


def classFactory(iface):  # noqa: N802 (QGIS API name)
    from .plugin import CloudStorageSyncPlugin
    return CloudStorageSyncPlugin(iface)
