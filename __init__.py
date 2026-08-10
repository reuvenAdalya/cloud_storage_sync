# -*- coding: utf-8 -*-
"""R2 Spatial Sync - QGIS plugin entry point."""

# Make the vendored boto3 importable as early as possible — cheap when the
# vendor folder doesn't exist yet (first run), and just prepends sys.path
# otherwise.
from . import vendor_bootstrap as _vb
_vb.activate()


def classFactory(iface):  # noqa: N802 (QGIS API name)
    from .plugin import R2SpatialSyncPlugin
    return R2SpatialSyncPlugin(iface)
