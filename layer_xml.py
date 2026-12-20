# -*- coding: utf-8 -*-
"""Clean QGIS layer XML (QLR / QML) before it is published.

A layer saved by QGIS carries much more than its look: Python code of actions
and forms, notes, plugin data, other saved styles, paths of the files on the
user's disk and database connection strings. A bucket is public, so:

  inline_images()  embeds the icons (needs QGIS, only for the user's own layers)
  strip_private()  removes the rest (plain XML, also used on downloaded QLRs)
"""

import base64
import ntpath
import os
import re
from itertools import chain

# Symbol layer class -> name of the option that holds an image path.
_IMAGE_OPTIONS = {
    "SvgMarker": "name",
    "SVGFill": "svgFile",
    "RasterMarker": "imageFile",
    "RasterFill": "imageFile",
    "RasterLine": "imageFile",
}

# Elements dropped wherever they appear, also inside saved styles.
_PRIVATE = {
    "userNotes", "attributeactions", "editform", "editforminit",
    "editforminitcodesource", "editforminitfilepath", "editforminitcode",
    "attributeEditorQmlElement", "attributeEditorHtmlElement",
    "attributeEditorAction",
}
# Custom properties that a style may depend on; all others are dropped.
_KEPT_PROPERTIES = ("variableNames", "variableValues", "embeddedWidgets/")

_IS_LOCAL = re.compile(r"[A-Za-z]:[\\/]|\\\\|file:|\.{1,2}[\\/]|/(?!vsi)")
_HAS_LOCAL = re.compile(r"\b[A-Za-z]:[\\/]|file:///|\\\\\w")


def _image_holders(root):
    """(element, attribute) of every image path in the symbology."""
    for el in root.iter("layer"):
        wanted = _IMAGE_OPTIONS.get(el.get("class"))
        if wanted:
            for opt in el.findall("Option/Option"):
                if opt.get("name") == wanted:
                    yield opt, "value"
    for el in root.iter("background"):
        if el.get("shapeSVGFile"):
            yield el, "shapeSVGFile"


def _inline_image(path, warn):
    """Return the image itself as 'base64:...' so readers need no extra file.

    Images that ship with QGIS stay as they are — every QGIS has them.
    """
    from qgis.core import (
        QgsApplication, QgsPathResolver, QgsSymbolLayerUtils)

    if not path or path.startswith(("base64:", "http://", "https://")):
        return path
    shipped = os.path.join(QgsApplication.pkgDataPath(), "svg", path)
    if not os.path.isabs(path) and os.path.isfile(shipped):
        return path
    full = QgsSymbolLayerUtils.svgSymbolNameToPath(path, QgsPathResolver())
    for candidate in (full, path):
        if candidate and os.path.isfile(candidate):
            with open(candidate, "rb") as fh:
                return "base64:" + base64.b64encode(fh.read()).decode("ascii")
    warn(f"icon file not found: {path}")
    return path


def inline_images(root, warn):
    """Embed the icons of the user's own layers.

    Never call this on XML that came from a server: it would read whatever
    local file the XML names and publish it.
    """
    for el, attribute in _image_holders(root):
        el.set(attribute, _inline_image(el.get(attribute), warn))


def strip_private(root):
    """Remove everything that does not belong in a public file, in place."""
    for parent in list(root.iter()):
        for child in list(parent):
            if child.tag in _PRIVATE:
                parent.remove(child)

    for holder in chain(root.iter("maplayer"), root.iter("qgis")):
        for props in holder.findall("customproperties"):
            for box in [props] + props.findall("Option"):
                for item in list(box):
                    name = item.get("name") or item.get("key")
                    if name and not name.startswith(_KEPT_PROPERTIES):
                        box.remove(item)
        for config in holder.findall("fieldConfiguration"):
            for opt in config.iter("Option"):
                # LayerSource may also be a database connection string.
                if opt.get("name") == "LayerSource" \
                        or _IS_LOCAL.match(opt.get("value") or ""):
                    opt.set("value", "")

    for relation in root.iter("relation"):
        relation.attrib.pop("dataSource", None)

    # An icon that could not be embedded: its name is enough.
    for el, attribute in _image_holders(root):
        if _IS_LOCAL.match(el.get(attribute) or ""):
            el.set(attribute, ntpath.basename(el.get(attribute)))

    sources = {ml.findtext("id"): ml.findtext("datasource")
               for ml in root.iter("maplayer")}
    for el in root.iter("layer-tree-layer"):
        if el.get("source"):
            el.set("source", sources.get(el.get("id")) or "")


def leftover_paths(root):
    """Names of elements that still mention a local path (e.g. a map tip)."""
    return sorted({el.tag for el in root.iter()
                   for text in chain([el.text or ""], el.attrib.values())
                   if not text.startswith("base64:") and _HAS_LOCAL.search(text)})
