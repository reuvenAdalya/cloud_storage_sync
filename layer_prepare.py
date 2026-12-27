# -*- coding: utf-8 -*-
"""Turn a converted layer into a catalog.PreparedLayer (style, QLR, stats).

Runs on the main thread: it reads the live project layer's symbology.

Everything published is taken from a fresh layer opened on the CONVERTED file,
with only the visual style copied onto it. So nothing else from the user's
project (local paths, notes, forms, actions, Python code) can end up in a
public bucket, and the published style is exactly what a reader will get.
"""

import os
# The XML parsed here is QML/QLR exported by QGIS for the current project's own
# layers — produced locally, not attacker-controlled input.
import xml.etree.ElementTree as ET  # nosec B405

from qgis.PyQt.QtXml import QDomDocument
from qgis.core import (
    QgsLayerDefinition,
    QgsLayerTreeGroup,
    QgsMapLayer,
    QgsMapLayerStyle,
    QgsProject,
    QgsRasterLayer,
    QgsReadWriteContext,
    QgsVectorLayer,
    QgsWkbTypes,
)

from . import catalog
from . import layer_xml


def _open_converted(job, work_dir):
    path = os.path.normpath(os.path.join(work_dir, job.rel_key))
    layer = QgsVectorLayer(path, job.display_name, "ogr") \
        if job.kind == "vector" else QgsRasterLayer(path, job.display_name)
    if not layer.isValid():
        raise catalog.CatalogError("the converted file could not be opened.")
    return layer


def style_categories():
    """What is published, and what a reader should import. No code in here:
    actions, forms and map tips are separate categories and stay out."""
    c = QgsMapLayer.StyleCategory
    return (c.Symbology | c.Labeling | c.Fields | c.Rendering | c.Legend
            | c.Diagrams)


def _export_style(layer):
    doc = QDomDocument()
    layer.exportNamedStyle(doc, QgsReadWriteContext(), style_categories())
    if doc.documentElement().isNull():
        raise catalog.CatalogError("its style could not be exported.")
    return doc


def _canonical(root):
    """Stable bytes: Qt writes attributes in a random order on every run,
    which would make an untouched style look modified."""
    return ET.canonicalize(
        ET.tostring(root, encoding="unicode")).encode("utf-8")


def _take_styles(source, layer):
    """Give `layer` all the styles of `source`, limited to style_categories().

    Returns [(name, exported style)], the active style first. The source layer
    is only read: its active style is not switched.
    """
    manager = source.styleManager()
    active = manager.currentStyle()
    out = []
    # The active one last, so that it is the one that stays on the layer.
    for name in sorted(manager.styles(), key=lambda n: (n == active, n)):
        doc = QDomDocument()
        doc.setContent(manager.style(name).xmlData())
        layer.importNamedStyle(doc, style_categories())
        out.append((name, _export_style(layer)))
    target = layer.styleManager()
    if target.currentStyle() != active:
        target.renameStyle(target.currentStyle(), active)
    for name, doc in out[:-1]:
        target.addStyle(name, QgsMapLayerStyle(doc.toString()))
    return out[-1:] + out[:-1]


def _qml_bytes(doc, warn):
    root = ET.fromstring(doc.toString())  # nosec B314 - locally exported XML
    layer_xml.inline_images(root, warn)
    layer_xml.strip_private(root)
    return _canonical(root)


def _qlr_text(layer, warn):
    group = QgsLayerTreeGroup()
    node = group.addLayer(layer)
    # The document is passed by value in C++: an empty QDomDocument() would
    # stay empty (and still report success), one with a doctype is shared.
    doc = QDomDocument("qgis-layer-definition")
    ok, message = QgsLayerDefinition.exportLayerDefinition(
        doc, [node], QgsReadWriteContext())
    if not ok or doc.documentElement().isNull():
        raise catalog.CatalogError(f"its QLR could not be created. {message}")
    root = ET.fromstring(doc.toString())  # nosec B314 - locally exported XML
    layer_xml.inline_images(root, warn)
    for el in root.iter("datasource"):
        el.text = catalog.QLR_SOURCE
    layer_xml.strip_private(root)
    return ET.tostring(root, encoding="unicode")


def _stats(layer):
    e = layer.extent()
    out = {"crs": layer.crs().authid() or None,
           "bbox": None if e.isNull()
           else [e.xMinimum(), e.yMinimum(), e.xMaximum(), e.yMaximum()]}
    if layer.type() == QgsMapLayer.LayerType.VectorLayer:
        out["features"] = layer.featureCount()
        out["geometry"] = QgsWkbTypes.displayString(layer.wkbType())
        out["fields"] = [f.name() for f in layer.fields()]
    else:
        out["size"] = [layer.width(), layer.height()]
        out["bands"] = layer.bandCount()
    return out


def prepare_layer(job, work_dir, log=None):
    """Build a PreparedLayer for one converted LayerJob."""
    warnings = []
    layer = _open_converted(job, work_dir)

    source = QgsProject.instance().mapLayer(job.layer_id) \
        if job.layer_id else None
    sidecar = os.path.splitext(job.src_path)[0] + ".qml"
    own_style = True
    styles = None
    if source is not None:
        styles = _take_styles(source, layer)
    elif os.path.isfile(sidecar):
        layer.loadNamedStyle(sidecar, False, style_categories())
    else:
        own_style = False    # QGIS just picked a random colour

    if styles is None:
        styles = [(layer.styleManager().currentStyle(), _export_style(layer))]
    prepared = catalog.PreparedLayer(
        job.display_name, job.rel_key.split("/")[:-1], job.kind,
        "cog" if job.kind == "raster" else job.vector_format,
        os.path.normpath(os.path.join(work_dir, job.rel_key)),
        [(name, _qml_bytes(doc, warnings.append)) for name, doc in styles],
        _qlr_text(layer, warnings.append), _stats(layer), own_style,
        job.retention)
    if log:
        for text in dict.fromkeys(warnings):
            log(f"  [!] {job.display_name}: {text}")
    return prepared
