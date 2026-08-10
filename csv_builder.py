# -*- coding: utf-8 -*-
"""Build a CSV manifest of uploaded layers and their server URLs.

Written as UTF-8 *with BOM* (utf-8-sig) so Excel opens Hebrew correctly.
No QGIS imports -> safe to run anywhere.
"""

import csv
import os
import urllib.parse
import xml.etree.ElementTree as ET

from . import remote_urls


def build_csv(jobs, base_public_url, prefix, out_path):
    """Write the manifest from a list of SyncJob. Returns the number of rows."""
    rows = 0
    with open(out_path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["layer_name", "type", "group_path", "server_url",
                         "vsicurl"])
        for job in jobs:
            group_path = "/".join(job.group_parts)
            url = remote_urls.public_url(base_public_url, prefix, job.rel_key)
            vurl = remote_urls.vsicurl_url(base_public_url, prefix, job.rel_key)
            writer.writerow([job.display_name, job.kind, group_path, url, vurl])
            rows += 1
    return rows


def build_csv_from_qlr(qlr_path, base_public_url, prefix, out_path):
    """Write a manifest from every layer present in a QLR file.

    Used to mirror the contents of the merged QLR — so the CSV lists every
    connection the QLR knows about, not just the layers that happened to
    be re-synced in the current run.

    Returns the number of rows written.
    """
    base = (base_public_url or "").rstrip("/")
    expected = "/vsicurl/" + base + "/"

    try:
        tree = ET.parse(qlr_path)
    except Exception:
        return 0
    root = tree.getroot()

    # id -> maplayer Element, plus name/kind extracted from it.
    maplayers_by_id = {}
    for ml in root.iter("maplayer"):
        id_el = ml.find("id")
        if id_el is None or not id_el.text:
            continue
        ds_el = ml.find("datasource")
        if ds_el is None or not ds_el.text:
            continue
        prov_el = ml.find("provider")
        kind = "vector" if (prov_el is not None
                            and prov_el.text == "ogr") else "raster"
        maplayers_by_id[id_el.text] = {
            "datasource": ds_el.text,
            "kind": kind,
        }

    rows = []

    def walk(node, group_parts):
        for child in list(node):
            tag = child.tag.split("}")[-1]
            if tag == "layer-tree-group":
                name = child.get("name", "")
                new_parts = group_parts + ([name] if name else [])
                walk(child, new_parts)
            elif tag == "layer-tree-layer":
                lid = child.get("id", "")
                ml = maplayers_by_id.get(lid)
                if ml is None:
                    continue
                display_name = child.get("name", "") or "layer"
                ds = ml["datasource"]
                # Strip the /vsicurl/<base>/ to get back the bucket key.
                if ds.startswith(expected):
                    rel_key = urllib.parse.unquote(ds[len(expected):])
                else:
                    rel_key = ds
                # Strip the configured prefix if present, so the CSV's
                # group_path / file name match what users see in the UI.
                full_prefix = (prefix or "").strip().strip("/")
                if full_prefix and rel_key.startswith(full_prefix + "/"):
                    rel_key = rel_key[len(full_prefix) + 1:]

                # group path inside the QLR (authoritative) — fall back to
                # the rel_key's folder if the tree happens to be flat.
                if group_parts:
                    grp = "/".join(group_parts)
                else:
                    grp = os.path.dirname(rel_key).replace("\\", "/")

                public = remote_urls.public_url(
                    base_public_url, prefix, rel_key)
                vurl = remote_urls.vsicurl_url(
                    base_public_url, prefix, rel_key)
                rows.append([display_name, ml["kind"], grp, public, vurl])

    # Find the top-level layer-tree-group (QGIS wraps the tree in one).
    for top in root:
        if top.tag.split("}")[-1] == "layer-tree-group":
            walk(top, [])
            break

    with open(out_path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["layer_name", "type", "group_path", "server_url",
                         "vsicurl"])
        for r in rows:
            writer.writerow(r)
    return len(rows)
