# -*- coding: utf-8 -*-
"""Build a QLR layer-definition file that points at the uploaded cloud copies.

Runs on the main thread (it needs live QgsMapLayer objects to capture symbology
and group structure). Strategy:

1. Reconstruct, in a detached layer tree, the group hierarchy of every job.
2. For project layers — add the original QgsMapLayer (keeps its symbology).
   For external/folder jobs — load the locally-converted file (FGB / COG) and
   add that fresh layer (it gets QGIS's default symbology).
3. Export that tree to a QLR with QgsLayerDefinition.
4. Post-process the XML: replace each maplayer's <datasource> with the
   /vsicurl/ remote URL, and force the provider to ogr (vector) / gdal (raster).

This must be called AFTER the local conversion has produced the FGB / COG
files, otherwise the external layers cannot be loaded.
"""

import os
import xml.etree.ElementTree as ET

try:
    from qgis.core import (
        QgsLayerDefinition,
        QgsLayerTreeGroup,
        QgsProject,
        QgsVectorLayer,
        QgsRasterLayer,
    )
    HAVE_QGIS = True
except ImportError:
    # Allows the pure-XML merge_qlr_files() function to be unit-tested
    # outside of a QGIS environment.
    HAVE_QGIS = False

from . import remote_urls


def _ensure_group(parent, name):
    for child in parent.children():
        if isinstance(child, QgsLayerTreeGroup) and child.name() == name:
            return child
    return parent.addGroup(name)


def _load_local_layer(job, work_dir):
    """Load the locally-converted file as a fresh QgsMapLayer (default style).

    Returns the layer or None if the file is missing / invalid. The caller is
    responsible for keeping a reference until export completes.
    """
    local_path = os.path.normpath(os.path.join(work_dir, job.rel_key))
    if not os.path.exists(local_path):
        return None
    if job.kind == "vector":
        layer = QgsVectorLayer(local_path, job.display_name, "ogr")
    else:
        layer = QgsRasterLayer(local_path, job.display_name, "gdal")
    return layer if layer.isValid() else None


def _copy_style(src_layer, dst_layer):
    """Copy symbology/labeling from src onto dst WITHOUT touching CRS/datasource.

    Used when a project layer was reprojected: the QLR entry is built from the
    converted file (which carries the correct NEW CRS), but we still want the
    user's original symbology. QgsMapLayerStyle captures only the render style,
    so dst keeps its own (correct) CRS and data source.
    """
    try:
        from qgis.core import QgsMapLayerStyle
        style = QgsMapLayerStyle()
        style.readFromLayer(src_layer)
        if style.isValid():
            style.writeToLayer(dst_layer)
    except Exception:
        # Styling is best-effort; a failure here must never abort the QLR.
        pass


def _extract_layer_records(xml_root):
    """Walk a QLR XML tree and return per-layer records keyed by datasource.

    Returns dict: datasource_url -> {
        "maplayer": <maplayer Element>,
        "layer_tree_layer": <layer-tree-layer Element or None>,
        "group_path": list[str]  # group names from the root downwards
    }
    """
    records = {}

    # First pass: index maplayer elements by their id, so we can find their
    # datasource quickly.
    maplayers_by_id = {}
    for ml in xml_root.iter("maplayer"):
        id_el = ml.find("id")
        if id_el is not None and id_el.text:
            maplayers_by_id[id_el.text] = ml

    # Walk the layer-tree-group hierarchy to recover each layer's group path.
    def walk(node, parents):
        for child in list(node):
            tag = child.tag.split("}")[-1]   # strip namespace if any
            if tag == "layer-tree-group":
                name = child.get("name", "")
                # The root <layer-tree-group> has name="" — don't include it.
                new_parents = parents + ([name] if name else [])
                walk(child, new_parents)
            elif tag == "layer-tree-layer":
                lid = child.get("id", "")
                ml = maplayers_by_id.get(lid)
                if ml is None:
                    continue
                ds_el = ml.find("datasource")
                ds = ds_el.text if ds_el is not None else ""
                if not ds:
                    continue
                records[ds] = {
                    "maplayer": ml,
                    "layer_tree_layer": child,
                    "group_path": list(parents),
                }

    # Find the top-level layer-tree-group (QGIS wraps the tree in one).
    for top in xml_root:
        if top.tag.split("}")[-1] == "layer-tree-group":
            walk(top, [])
            break

    return records


def _existing_server_keys_from_url_set(url_set, base_public_url, prefix):
    """Given a set of /vsicurl/<base>/<prefixed-key>, recover the bucket keys."""
    from . import remote_urls
    import urllib.parse
    base = (base_public_url or "").rstrip("/")
    full_prefix = (prefix or "").strip().strip("/")
    expected_prefix = "/vsicurl/" + base + "/"
    keys = set()
    for url in url_set:
        if not url.startswith(expected_prefix):
            continue
        rel = url[len(expected_prefix):]
        rel = urllib.parse.unquote(rel)
        keys.add(rel)
    return keys


def merge_qlr_files(existing_qlr_path, new_qlr_path, out_path,
                   existing_server_keys, base_public_url, prefix):
    """Merge a previously-uploaded QLR with the freshly built one.

    Strategy:
      - Layers in BOTH files (identified by /vsicurl/ datasource): the NEW
        version wins — that's how the user updates symbology.
      - Layers only in the EXISTING QLR: keep them, but DROP any whose
        underlying object is no longer in the bucket.
      - Layers only in the NEW QLR: add them.
      - Group structure: rebuilt from the union, merging groups by name.

    existing_server_keys: set of full bucket keys currently present. Used to
    decide which historical layers still have a backing file in the bucket.

    Returns the number of layers written to out_path.
    """
    # Parse both. Use the new tree as the base, then append historical layers.
    new_tree = ET.parse(new_qlr_path)
    new_root = new_tree.getroot()
    new_records = _extract_layer_records(new_root)

    try:
        old_tree = ET.parse(existing_qlr_path)
        old_root = old_tree.getroot()
        old_records = _extract_layer_records(old_root)
    except Exception:
        # If the existing file can't be parsed, just write the new one as-is.
        new_tree.write(out_path, encoding="utf-8", xml_declaration=True)
        return len(new_records)

    # Recover the bucket key implied by each historical datasource so we can
    # check whether the file still exists in the bucket.
    historical_urls = set(old_records.keys()) - set(new_records.keys())
    implied_keys = _existing_server_keys_from_url_set(
        historical_urls, base_public_url, prefix)
    # Map URL -> implied bucket key so we can filter per record.
    import urllib.parse
    base = (base_public_url or "").rstrip("/")
    expected_prefix = "/vsicurl/" + base + "/"

    def url_to_key(url):
        if not url.startswith(expected_prefix):
            return None
        return urllib.parse.unquote(url[len(expected_prefix):])

    # Layer identity that is STABLE across output format: the group path plus
    # the file's base name WITHOUT extension. This lets a re-sync in a
    # different vector format (e.g. .fgb -> .parquet) UPDATE the layer in place
    # instead of leaving the old entry behind as a duplicate. (The stale file
    # itself becomes an orphan on the server, cleaned by MIRROR.)
    def identity(url, group_path):
        tail = urllib.parse.unquote(url.rsplit("/", 1)[-1]) if url else ""
        base = tail.rsplit(".", 1)[0] if "." in tail else tail
        return (tuple(group_path), base)

    new_identities = {
        identity(url, rec["group_path"]) for url, rec in new_records.items()
    }

    # Build the merged tree by walking the existing tree first (preserves
    # historical group order) and then appending any new groups/layers that
    # weren't in the old file.

    # Build a working representation: tree-of-dicts whose leaves are urls.
    def empty_node():
        return {"groups": {}, "urls": []}

    merged = empty_node()
    used_urls = set()

    def insert(rec, url, source):
        # source: "new" or "old" — used only for diagnostics.
        node = merged
        for part in rec["group_path"]:
            if part not in node["groups"]:
                node["groups"][part] = empty_node()
            node = node["groups"][part]
        node["urls"].append((url, rec, source))

    # 1) Insert all historical layers that still exist on the server.
    for url, rec in old_records.items():
        if url in new_records:
            continue  # the new version wins; we'll insert it below
        if identity(url, rec["group_path"]) in new_identities:
            continue  # same layer re-synced (possibly a new format) — new wins
        key = url_to_key(url)
        if key is None:
            continue
        if key not in existing_server_keys:
            continue   # the underlying file is gone — drop it
        insert(rec, url, "old")
        used_urls.add(url)

    # 2) Insert all new layers (these may overlap with historical ones; the
    #    new <maplayer> Element replaces the old, and the group path may also
    #    have changed if the user moved the layer).
    for url, rec in new_records.items():
        insert(rec, url, "new")
        used_urls.add(url)

    # Now build the merged XML. Use the new file's <qlr> root + <maplayers>
    # container, then add a fresh <layer-tree-group> hierarchy.
    merged_root = ET.Element(new_root.tag, new_root.attrib)

    # Maplayers container (flat list of <maplayer> elements at top level).
    maplayers_container = ET.SubElement(merged_root, "maplayers")

    # Re-insert every <maplayer> in the order we collected them, walking the
    # merged tree depth-first.
    def walk_merged(node):
        for url, rec, _src in node["urls"]:
            maplayers_container.append(rec["maplayer"])
        for name, child in node["groups"].items():
            walk_merged(child)

    walk_merged(merged)

    # Build the layer-tree.
    root_group = ET.SubElement(merged_root, "layer-tree-group",
                               {"name": "", "expanded": "1", "checked": "Qt::Checked"})

    def build_tree(parent_el, node):
        for url, rec, _src in node["urls"]:
            ltl = rec["layer_tree_layer"]
            if ltl is None:
                continue
            parent_el.append(ltl)
        for name, child in node["groups"].items():
            g = ET.SubElement(parent_el, "layer-tree-group",
                              {"name": name, "expanded": "1",
                               "checked": "Qt::Checked"})
            build_tree(g, child)

    build_tree(root_group, merged)

    ET.ElementTree(merged_root).write(
        out_path, encoding="utf-8", xml_declaration=True)

    # Count = unique URLs in the merged result.
    return len(used_urls)


def build_qlr(jobs, base_public_url, prefix, out_path, work_dir,
              target_crs=None):
    """Create the QLR at out_path. Returns the number of layers written.

    work_dir: the folder where local converted files (FGB / COG) live; used to
    load layers for any job that has no live QgsMapLayer in the project.
    target_crs: when set (reprojection was applied), project layers are taken
    from the converted file — which carries the new CRS — with the project
    layer's symbology copied onto it, so the QLR declares the correct CRS
    instead of the layer's original one.
    """
    project = QgsProject.instance()

    # We need a stable mapping id -> job so we can rewrite the right datasource.
    # Project layers already have ids; for synthetic ones we'll capture the id
    # AFTER constructing the QgsVectorLayer / QgsRasterLayer below.
    id_to_job = {}
    # Hold references so layers don't get garbage-collected before export.
    keep_alive = []

    root = QgsLayerTreeGroup()  # detached container

    for job in jobs:
        layer = None
        proj_layer = project.mapLayer(job.layer_id) if job.layer_id else None

        if proj_layer is not None and target_crs:
            # Reprojection: the live project layer still carries its OLD CRS,
            # but the uploaded file was written in target_crs. Exporting the
            # live layer would declare the wrong CRS for the new data, so build
            # from the converted file (correct CRS) and copy the symbology over.
            converted = _load_local_layer(job, work_dir)
            if converted is not None:
                _copy_style(proj_layer, converted)
                layer = converted
                keep_alive.append(layer)

        if layer is None and proj_layer is not None:
            # No reprojection (or converted file missing): the live layer keeps
            # full native symbology and already has the correct CRS.
            layer = proj_layer

        if layer is None:
            # External / folder source — load the locally-converted file so it
            # gets a fresh default symbology.
            layer = _load_local_layer(job, work_dir)
            if layer is None:
                continue
            keep_alive.append(layer)

        id_to_job[layer.id()] = job

        node = root
        for part in job.group_parts:
            node = _ensure_group(node, part)
        node.addLayer(layer)

    if not root.children():
        return 0

    QgsLayerDefinition.exportLayerDefinition(out_path, root.children())

    # --- rewrite datasources to the cloud copies -------------------------
    tree = ET.parse(out_path)
    xml_root = tree.getroot()
    written = 0
    for maplayer in xml_root.iter("maplayer"):
        id_el = maplayer.find("id")
        if id_el is None or not id_el.text:
            continue
        job = id_to_job.get(id_el.text)
        if job is None:
            continue
        url = remote_urls.vsicurl_url(base_public_url, prefix, job.rel_key)
        ds = maplayer.find("datasource")
        if ds is None:
            ds = ET.SubElement(maplayer, "datasource")
        ds.text = url
        # Force the provider that matches the uploaded format.
        prov = maplayer.find("provider")
        if prov is None:
            prov = ET.SubElement(maplayer, "provider")
        prov.text = "ogr" if job.kind == "vector" else "gdal"
        written += 1

    tree.write(out_path, encoding="utf-8", xml_declaration=True)

    # keep_alive goes out of scope here — Qt has already serialised everything
    return written

