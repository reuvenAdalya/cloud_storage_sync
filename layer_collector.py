# -*- coding: utf-8 -*-
"""Collect the layers to be processed (runs on the main thread).

Walks the QGIS layer tree (preserving group structure -> folder paths),
external files, or a whole folder, and produces a flat list of ``LayerJob``s
that the background task can convert and upload without touching any QGIS or
Qt object.

Memory / heavily-customised vector layers are materialised to a temporary
GeoPackage here (main thread) so the worker only ever deals with plain files.
"""

import os
import re

from . import conversion

from qgis.core import (
    QgsProject,
    QgsMapLayer,
    QgsVectorFileWriter,
    QgsCoordinateTransformContext,
    QgsProviderRegistry,
    QgsVectorLayer,
    QgsLayerTreeLayer,
    QgsLayerTreeGroup,
)

# Extensions that are sidecars, not standalone spatial sources.
_IGNORED_EXT = (
    '.shx', '.dbf', '.prj', '.cpg', '.qpj', '.qmd', '.fgb',
    '.xml', '.sbn', '.sbx', '.lock', '.wal', '.shm', '.txt', '.qlr', '.aux',
)

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_name(name: str) -> str:
    """Make a layer/group name safe for use as a file/folder/key segment.

    Hebrew and other Unicode letters are preserved; only characters that are
    illegal in object keys / Windows file names are replaced.
    """
    name = (name or "").strip()
    name = _ILLEGAL.sub("_", name)
    name = name.strip(". ")
    return name or "layer"


class LayerJob:
    """A single unit of work: one layer -> one remote object."""

    def __init__(self, display_name, kind, src_path, layer_name,
                 group_parts, layer_id=None, vector_format="fgb"):
        self.display_name = display_name      # original layer name (for CSV)
        self.kind = kind                      # 'vector' | 'raster'
        self.src_path = src_path              # GDAL/OGR-openable path
        self.layer_name = layer_name          # sub-layer name (vector) or None
        self.group_parts = group_parts        # list[str] of group folders
        self.layer_id = layer_id              # original QgsMapLayer id or None
        self.temp_to_cleanup = None           # temp source to delete afterwards
        self.vector_format = vector_format    # 'fgb' | 'parquet' (vectors only)
        self.encoding = None                  # of the text; None = look it up
        self.target_crs = None                # 'EPSG:2039', None = as it is
        self.retention = None                 # see catalog.PreparedLayer

        self._recompute_key()

    def _recompute_key(self):
        fname = sanitize_name(self.display_name) + self.output_ext()
        parts = [sanitize_name(p) for p in self.group_parts] + [fname]
        # Relative key inside the bucket, forward-slashed, Hebrew preserved.
        self.rel_key = "/".join(parts)
        self.filename = fname

    @property
    def layer_id_in_catalog(self):
        return os.path.splitext(self.rel_key)[0]

    def put_under(self, folders):
        """Place the layer (with its groups) below these folders."""
        self.group_parts = list(folders) + list(self.group_parts)
        self._recompute_key()

    def set_vector_format(self, fmt):
        """Choose the vector output format and recompute the bucket key/name.

        No-op for rasters (they are always COG/.tif).
        """
        if self.kind != "vector" or not fmt:
            return
        self.vector_format = fmt
        self._recompute_key()

    def output_ext(self):
        if self.kind != "vector":
            return ".tif"
        return conversion.vector_format_ext(self.vector_format)


# --------------------------------------------------------------------------
# Helpers for resolving a QGIS layer to a plain GDAL source path
# --------------------------------------------------------------------------
def _decode_source(layer):
    """Return (path, sublayer_name) for a file-backed layer, else (None, None)."""
    try:
        provider = layer.dataProvider().name()
        uri = layer.dataProvider().dataSourceUri()
        parts = QgsProviderRegistry.instance().decodeUri(provider, uri)
    except Exception:
        return None, None
    path = parts.get("path")
    sub = parts.get("layerName") or parts.get("layerId")
    if path and os.path.exists(path):
        # A file in an archive: "/vsizip/" + the archive + "/file inside it".
        return (parts.get("vsiPrefix") or "") + path \
            + (parts.get("vsiSuffix") or ""), sub
    return None, None


class LayerUnavailable(Exception):
    """A layer could not be read / exported (invalid or offline source)."""


def _materialize_vector(layer, tmp_dir):
    """Write a non file-based vector layer (PostGIS / WFS / memory / virtual /
    filtered) to a temporary GeoPackage that GDAL can then translate to FGB.

    Honours the layer's current feature subset filter and field setup.
    Returns (path, sublayer_name).

    Raises LayerUnavailable with a human-readable reason if the layer is
    invalid or the export produces no file — e.g. when the data source lives
    on a cloud / network drive that is offline. This prevents handing a
    non-existent path to the converter, which would otherwise fail later with
    a cryptic "No such file or directory".
    """
    if not layer.isValid():
        raise LayerUnavailable(
            "its data source could not be read — the layer is invalid "
            "(often a cloud/network drive, e.g. Google Shared Drive, that is "
            "offline or not synced locally). Open the source file so it is "
            "available, then publish again.")

    safe = sanitize_name(layer.name())
    out = os.path.join(tmp_dir, f"{safe}_{layer.id()[:8]}.gpkg")
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG"
    options.layerName = safe
    options.fileEncoding = "UTF-8"
    # GeoPackage wants a numbering column, "fid" by default. With a field of
    # that name in the layer, the values would move to the wrong fields.
    options.layerOptions = ["FID=_r2_row"]
    ctx = (QgsProject.instance().transformContext()
           if QgsProject.instance() else QgsCoordinateTransformContext())
    res = QgsVectorFileWriter.writeAsVectorFormatV3(layer, out, ctx, options)

    # writeAsVectorFormatV3 returns (errorCode, errorMessage, newFile, newLayer)
    # and does NOT raise on failure — the code must be checked explicitly.
    err_code = res[0] if isinstance(res, (tuple, list)) else res
    err_msg = (res[1] if isinstance(res, (tuple, list)) and len(res) > 1
               else "") or ""
    if err_code != QgsVectorFileWriter.WriterError.NoError or not os.path.exists(out):
        detail = f" (writer error {err_code}" + (
            f": {err_msg}" if err_msg else "") + ")"
        raise LayerUnavailable(
            "it could not be exported to a temporary file" + detail +
            ". The data source may be offline (e.g. a Google Shared Drive "
            "that is not synced locally) or otherwise unreadable. Open the "
            "source so it is available, then publish again.")
    return out, safe


def decoded_copy(job, tmp_dir):
    """(path, sublayer_name) of a copy of a vector source with UTF-8 text.

    QGIS does the reading, so the text is what its attribute table shows. GDAL
    alone loses the last letter of every Hebrew text in Windows-1255. Runs on
    the worker thread, with a layer of its own.
    """
    uri = job.src_path
    if job.layer_name:
        uri += f"|layername={job.layer_name}"
    layer = QgsVectorLayer(uri, job.display_name, "ogr")
    if job.encoding and layer.isValid():
        layer.setProviderEncoding(job.encoding)     # else QGIS reads the .cpg
    return _materialize_vector(layer, tmp_dir)


def _job_for_map_layer(layer, group_parts, tmp_dir):
    """Build a LayerJob for a QgsMapLayer.

    File-based layers (shapefile, GPKG on disk, GeoTIFF, etc.) are converted
    directly from their source path.

    Non file-based **vector** layers (PostGIS, WFS, memory, virtual, filtered)
    are first materialized to a temporary GeoPackage via QgsVectorFileWriter
    so GDAL can then translate them to FlatGeobuf. This pulls all features
    from the remote source — the caller should warn the user that the layer
    is remote and may be large.

    Non file-based **raster** layers (WMS, WMTS, XYZ, ArcGIS MapServer, ...)
    cannot be exported to COG without a bounding-box / resolution choice,
    which is beyond the plugin's scope — they are still rejected.
    """
    if layer.type() == QgsMapLayer.LayerType.VectorLayer:
        path, sub = _decode_source(layer)
        if path is None or layer.subsetString():
            # Non file-based vector — materialize to a temp GPKG first. Also
            # for a filtered file: converting the file itself would publish
            # the features that the filter hides.
            try:
                path, sub = _materialize_vector(layer, tmp_dir)
            except LayerUnavailable as exc:
                return None, f"Skipped — {exc}"
            except Exception as exc:
                return None, f"Skipped — could not export layer ({exc})."
            job = LayerJob(layer.name(), "vector", path, sub, group_parts,
                          layer.id())
            job.temp_to_cleanup = path
            job.encoding = "UTF-8"
            return job, None
        job = LayerJob(layer.name(), "vector", path, sub, group_parts,
                       layer.id())
        job.encoding = layer.dataProvider().encoding()
        return job, None

    if layer.type() == QgsMapLayer.LayerType.RasterLayer:
        path, _ = _decode_source(layer)
        if path is None:
            # WMS / WMTS / XYZ rasters — exporting needs explicit extent &
            # resolution, which this plugin does not collect. Skip.
            return None, _skip_reason(layer)
        return LayerJob(layer.name(), "raster", path, None, group_parts,
                       layer.id()), None

    return None, None


# --------------------------------------------------------------------------
# Project layer-tree traversal
# --------------------------------------------------------------------------
def _skip_reason(layer):
    """Build a precise reason string for skipping a non file-based layer.

    Reached only for raster layers from web sources (WMS / WMTS / XYZ / ...),
    because vector layers from any source are now materialized and published
    (with a user warning issued earlier on the main thread).
    """
    try:
        provider = layer.dataProvider().name().lower()
    except Exception:
        provider = ""
    return ("Skipped — remote raster source (" + (provider or "unknown") +
            "). Exporting to COG needs an explicit extent and resolution, "
            "which this plugin does not collect. Only locally-stored "
            "rasters can be published.")


def collect_from_tree_nodes(checked_layer_ids, tmp_dir):
    """Collect jobs for the given layer ids, computing group folder paths.

    Returns (jobs, skipped) where skipped is a list of (name, reason).
    """
    jobs, skipped = [], []
    root = QgsProject.instance().layerTreeRoot()

    def walk(node, parents):
        if isinstance(node, QgsLayerTreeGroup):
            new_parents = parents if node is root else parents + [node.name()]
            for child in node.children():
                walk(child, new_parents)
        elif isinstance(node, QgsLayerTreeLayer):
            layer = node.layer()
            if layer is None or layer.id() not in checked_layer_ids:
                return
            job, reason = _job_for_map_layer(layer, list(parents), tmp_dir)
            if job is None:
                skipped.append((layer.name(), reason or _skip_reason(layer)))
            else:
                jobs.append(job)

    walk(root, [])
    return jobs, skipped


# --------------------------------------------------------------------------
# External files / folders
# --------------------------------------------------------------------------
def _analyze_one_path(open_path, display_basename):
    """Return (vectors, rasters) for a single GDAL/OGR-openable connection string.

    open_path is something GDAL can open directly (a plain disk path or a
    ``/vsizip/`` path inside a ZIP).
    """
    from osgeo import ogr, gdal
    ogr.UseExceptions()
    gdal.UseExceptions()

    vectors, rasters = [], []
    try:
        ds = ogr.Open(open_path, 0)
        if ds is not None:
            for i in range(ds.GetLayerCount()):
                vectors.append(ds.GetLayerByIndex(i).GetName())
            ds = None
    except Exception:
        pass  # nosec B110 - best-effort probe; a non-OGR source is expected
    try:
        ds = gdal.Open(open_path, gdal.GA_ReadOnly)
        if ds is not None:
            subs = ds.GetSubDatasets()
            if subs:
                for sub in subs:
                    conn = sub[0]
                    nm = conn.split(":")[-1].strip('"') or "raster"
                    rasters.append((conn, nm))
            elif ds.RasterCount > 0:
                rasters.append((open_path, display_basename))
            ds = None
    except Exception:
        pass  # nosec B110 - best-effort probe; a non-GDAL source is expected
    return vectors, rasters


def _zip_member_is_candidate(name):
    """Decide whether a file inside a ZIP archive should be opened by GDAL.

    We open: ".shp", ".gpkg", ".geojson", ".json", ".kml", ".gml",
              ".tif", ".tiff", ".img", ".vrt".
    We skip shapefile sidecars and other non-primary files — listed in
    _IGNORED_EXT — to avoid opening every dbf/shx/prj as a separate "layer".
    """
    lower = name.lower()
    if lower.endswith(_IGNORED_EXT):
        return False
    return lower.endswith((
        ".shp", ".gpkg", ".geojson", ".json", ".kml", ".gml",
        ".tif", ".tiff", ".img", ".vrt",
    ))


def analyze_zip(path):
    """List all GIS files inside a ZIP archive and analyze each one.

    Returns a list of dicts:
        {
            "vsi_path": "/vsizip/<zip>/<inner>",
            "display":  inner file stem (without extension),
            "group_parts": [folders inside the zip leading to the file],
            "vectors":  [layer names],
            "rasters":  [(connection_string, layer_name), ...],
        }
    """
    import zipfile

    entries = []
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = [n for n in zf.namelist() if not n.endswith("/")]
    except Exception:
        return entries

    forward_zip = path.replace("\\", "/")
    for inner in names:
        if not _zip_member_is_candidate(inner):
            continue
        # GDAL syntax: /vsizip/{archive}/{member}
        vsi = f"/vsizip/{forward_zip}/{inner}"
        display = os.path.splitext(os.path.basename(inner))[0]

        # Folders inside the ZIP -> group_parts on the server.
        inner_dir = os.path.dirname(inner).replace("\\", "/")
        group_parts = [p for p in inner_dir.split("/") if p]

        vectors, rasters = _analyze_one_path(vsi, display)
        if not (vectors or rasters):
            continue
        entries.append({
            "vsi_path": vsi,
            "display": display,
            "group_parts": group_parts,
            "vectors": vectors,
            "rasters": rasters,
        })
    return entries


def analyze_spatial_file(path):
    """Return (vector_layer_names, raster_entries, open_path) for a plain file.

    For ZIP archives prefer ``analyze_zip`` — this function only returns the
    first openable view of the archive (kept for backward compatibility).
    """
    open_path = path
    if path.lower().endswith(".zip"):
        open_path = "/vsizip/" + path.replace("\\", "/")
    display = os.path.splitext(os.path.basename(path))[0]
    vectors, rasters = _analyze_one_path(open_path, display)
    return vectors, rasters, open_path


def _jobs_from_zip(zip_path, parent_group_parts):
    """Build jobs for every supported GIS file inside a ZIP archive."""
    jobs = []
    entries = analyze_zip(zip_path)
    for entry in entries:
        # full group path = parent groups + folders inside the ZIP
        parts = list(parent_group_parts) + list(entry["group_parts"])
        # display name disambiguation: if a single inner file produced more
        # than one layer (e.g. multi-layer GPKG), tag with the layer name.
        multi = (len(entry["vectors"]) + len(entry["rasters"])) > 1
        base = entry["display"]
        for lname in entry["vectors"]:
            disp = f"{base}_{lname}" if multi else base
            jobs.append(LayerJob(disp, "vector", entry["vsi_path"], lname,
                                list(parts)))
        for conn, lname in entry["rasters"]:
            disp = f"{base}_{lname}" if multi else base
            jobs.append(LayerJob(disp, "raster", conn, None, list(parts)))
    return jobs


def collect_from_files(paths, base_group=None):
    """Build jobs from explicit file paths (placed under optional base group)."""
    jobs = []
    for path in paths:
        if path.lower().endswith(_IGNORED_EXT):
            continue
        parts = [base_group] if base_group else []

        # ZIP archives may carry many files at once — walk them properly.
        if path.lower().endswith(".zip"):
            # Make the ZIP itself a top-level group so its contents stay grouped.
            zip_group = os.path.splitext(os.path.basename(path))[0]
            jobs += _jobs_from_zip(path, parts + [zip_group])
            continue

        base = os.path.splitext(os.path.basename(path))[0]
        vectors, rasters, open_path = analyze_spatial_file(path)
        multi = (len(vectors) + len(rasters)) > 1
        for lname in vectors:
            disp = f"{base}_{lname}" if multi else base
            jobs.append(LayerJob(disp, "vector", open_path, lname, parts))
        for conn, lname in rasters:
            disp = f"{base}_{lname}" if multi else base
            jobs.append(LayerJob(disp, "raster", conn, None, parts))
    return jobs


def collect_from_folder(folder):
    """Walk a folder; subfolders become group folders on the server."""
    jobs = []
    folder = os.path.abspath(folder)
    for root, dirs, files in os.walk(folder):
        rel = os.path.relpath(root, folder)
        group_parts = [] if rel == "." else rel.replace("\\", "/").split("/")
        for fname in files:
            if fname.lower().endswith(_IGNORED_EXT):
                continue
            full = os.path.join(root, fname)

            # ZIP — walk its contents instead of opening the archive as a single file.
            if fname.lower().endswith(".zip"):
                zip_group = os.path.splitext(fname)[0]
                jobs += _jobs_from_zip(full, list(group_parts) + [zip_group])
                continue

            base = os.path.splitext(fname)[0]
            vectors, rasters, open_path = analyze_spatial_file(full)
            multi = (len(vectors) + len(rasters)) > 1
            for lname in vectors:
                disp = f"{base}_{lname}" if multi else base
                jobs.append(LayerJob(disp, "vector", open_path, lname,
                                    list(group_parts)))
            for conn, lname in rasters:
                disp = f"{base}_{lname}" if multi else base
                jobs.append(LayerJob(disp, "raster", conn, None,
                                    list(group_parts)))
    return jobs


def split_duplicates(jobs):
    """(jobs, skipped): two layers cannot share one place in the catalog.

    Compared without case, because the converted files meet in one Windows
    folder first.
    """
    seen, out, skipped = set(), [], []
    for job in jobs:
        place = job.layer_id_in_catalog.casefold()
        if place in seen:
            skipped.append((job.display_name,
                            "Another selected layer has the same folder and "
                            "name. Rename one of them."))
        else:
            seen.add(place)
            out.append(job)
    return out, skipped


# --------------------------------------------------------------------------
# URL input ("Add URLs..." button)
# --------------------------------------------------------------------------
import re as _re_urls

_URL_LINE_SPLIT = _re_urls.compile(r"[\t]| {2,}")


def parse_url_entries(text):
    """Parse the URL-list textarea into [(url, group_parts), ...].

    Accepted layout per line:
        <url>           [TAB or 2+ spaces]   <group/subgroup>
    Both 'group/subgroup' (slash-separated) and a single segment are fine.
    A blank second column (or no second column at all) means "place this
    layer directly under the bucket root, no group".
    Lines that don't look like URLs (no http:// or https://) are skipped.

    Returns: (entries, errors) where errors is a list of (line_no, line, msg)
    describing entries that were dropped.
    """
    entries, errors = [], []
    if not text:
        return entries, errors

    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = _URL_LINE_SPLIT.split(line, maxsplit=1)
        url = parts[0].strip()
        group_str = parts[1].strip() if len(parts) > 1 else ""
        if not (url.startswith("http://") or url.startswith("https://")):
            errors.append((line_no, raw,
                           "Not a valid http(s) URL — skipped."))
            continue
        group_parts = [sanitize_name(p) for p in group_str.split("/")
                       if p.strip()]
        entries.append((url, group_parts))
    return entries, errors


def _safe_filename_from_url(url):
    """Best-effort filename derived from the URL path."""
    import urllib.parse
    parsed = urllib.parse.urlparse(url)
    name = os.path.basename(parsed.path) or "download"
    # URL-decode so Hebrew/escaped chars become readable.
    return urllib.parse.unquote(name)


def download_url(url, dest_dir, progress_cb=None, timeout=120):
    """Download a single URL into dest_dir. Returns the local path.

    progress_cb(stage_text) — optional, called once per phase.
    Raises on HTTP errors / network failures — the exception message is
    formatted to be user-facing (e.g. "HTTP 403 Forbidden — server blocked
    the request; try downloading manually and using Add files...").
    """
    import urllib.request
    import urllib.error

    fname = _safe_filename_from_url(url)
    out_path = os.path.join(dest_dir, fname)
    if progress_cb:
        progress_cb(f"Downloading {fname}...")

    # A convincing browser User-Agent — many public data servers
    # (Cloudflare-fronted portals like data.gov.il, ArcGIS Hub, etc.)
    # reject anything that looks like a script / crawler.
    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/120.0.0.0 Safari/537.36"),
        "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                   "application/zip,application/octet-stream,*/*;q=0.8"),
        "Accept-Language": "en-US,en;q=0.5",
    }
    if not str(url).lower().startswith(("http://", "https://")):
        raise ValueError("only http(s) URLs can be downloaded")
    req = urllib.request.Request(url, headers=headers)

    try:
        # Scheme restricted to http/https just above.
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
            with open(out_path, "wb") as fh:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    fh.write(chunk)
    except urllib.error.HTTPError as exc:
        # Wrap with a friendlier hint for the two common cases.
        if exc.code == 403:
            raise RuntimeError(
                f"HTTP 403 Forbidden — the server rejected the download. "
                f"Some portals (data.gov.il, ArcGIS Hub) block direct "
                f"downloads from scripts. Try downloading the file "
                f"manually in a browser and using 'Add files...' instead."
            )
        if exc.code == 404:
            raise RuntimeError(f"HTTP 404 Not Found — the URL is broken.")
        raise RuntimeError(f"HTTP {exc.code} {exc.reason}")
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error: {exc.reason}")

    return out_path


def collect_from_urls(entries, download_dir, progress_cb=None,
                      is_canceled=None):
    """Download each URL and turn it into LayerJobs.

    entries: list of (url, group_parts) from parse_url_entries().
    download_dir: a writable folder for the downloaded originals.
    progress_cb(stage_text) — optional progress callback.
    is_canceled() — optional callable; if it returns True we stop early.

    Returns (jobs, errors) where errors is a list of (url, reason).
    """
    jobs, errors = [], []
    for url, group_parts in entries:
        if is_canceled and is_canceled():
            break
        try:
            local_path = download_url(url, download_dir, progress_cb)
        except Exception as exc:
            errors.append((url, f"Download failed: {exc}"))
            continue

        if progress_cb:
            progress_cb(f"Analysing {os.path.basename(local_path)}...")

        # Re-use the existing file-handling logic — URLs are now
        # indistinguishable from files we collected from disk.
        if local_path.lower().endswith(".zip"):
            zip_group = os.path.splitext(os.path.basename(local_path))[0]
            zip_jobs = _jobs_from_zip(
                local_path, list(group_parts) + [zip_group])
            if not zip_jobs:
                errors.append(
                    (url, "Downloaded ZIP contained no recognised GIS files "
                          "(nothing matching .shp / .gpkg / .geojson / .kml "
                          "/ .tif / .vrt inside)."))
                continue
            jobs += zip_jobs
        else:
            base = os.path.splitext(os.path.basename(local_path))[0]
            vectors, rasters, open_path = analyze_spatial_file(local_path)
            if not (vectors or rasters):
                errors.append(
                    (url, "Downloaded file is not a recognised GIS format."))
                continue
            multi = (len(vectors) + len(rasters)) > 1
            for lname in vectors:
                disp = f"{base}_{lname}" if multi else base
                jobs.append(LayerJob(disp, "vector", open_path, lname,
                                    list(group_parts)))
            for conn, lname in rasters:
                disp = f"{base}_{lname}" if multi else base
                jobs.append(LayerJob(disp, "raster", conn, None,
                                    list(group_parts)))
    return jobs, errors
