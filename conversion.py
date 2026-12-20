# -*- coding: utf-8 -*-
"""GIS format conversion using the GDAL/OGR Python bindings.

No Qt / QGIS imports here so the functions are safe to call from a worker
thread. The bindings (osgeo) are always shipped with QGIS, so unlike calling
the ogr2ogr / gdalwarp executables there is no PATH dependency.
"""

from osgeo import gdal, ogr

gdal.UseExceptions()
ogr.UseExceptions()


class ConversionCancelled(Exception):
    pass


def apply_utf8_config():
    """Make GDAL/OGR friendly to non-ASCII (e.g. Hebrew) names and data."""
    gdal.SetConfigOption("GDAL_FILENAME_IS_UTF8", "YES")
    gdal.SetConfigOption("SHAPE_ENCODING", "UTF-8")


def _progress_callback(is_canceled):
    """Return a GDAL progress callback that aborts when cancellation is set."""
    if is_canceled is None:
        return None

    def cb(complete, message, user_data):  # noqa: ARG001
        # Returning 0 aborts the GDAL operation.
        return 0 if is_canceled() else 1

    return cb


# Supported streamable vector output formats. Each entry drives one
# gdal.VectorTranslate call. Both drivers support /vsicurl/ virtual IO.
#   fgb     — FlatGeobuf: packed R-tree spatial index, best for interactive
#             map streaming (fetch only the current bbox via HTTP range reads).
#   parquet — (Geo)Parquet: columnar + ZSTD (much smaller / cheaper storage,
#             great for analytics/interop); a covering-bbox column gives GDAL
#             a spatial filter for /vsicurl/ reads.
VECTOR_FORMATS = {
    "fgb": {
        "driver": "FlatGeobuf",
        "ext": ".fgb",
        "lco": ["SPATIAL_INDEX=YES"],
    },
    "parquet": {
        "driver": "Parquet",
        "ext": ".parquet",
        "lco": ["COMPRESSION=ZSTD", "WRITE_COVERING_BBOX=YES"],
    },
}
DEFAULT_VECTOR_FORMAT = "fgb"


def vector_format_ext(fmt):
    """File extension for a vector format key (falls back to the default)."""
    spec = VECTOR_FORMATS.get(fmt) or VECTOR_FORMATS[DEFAULT_VECTOR_FORMAT]
    return spec["ext"]


def parquet_driver_available():
    """True if this GDAL build can actually write (Geo)Parquet.

    QGIS/OSGeo4W ships the Arrow/Parquet driver on Windows 3.44+, but other
    builds may not — so the UI must gate the GeoParquet option on this.
    """
    try:
        return gdal.GetDriverByName("Parquet") is not None
    except Exception:
        return False


def available_vector_formats():
    return [f for f in VECTOR_FORMATS
            if f != "parquet" or parquet_driver_available()]


def _open_layer(path, layer_name=None):
    """(dataset, layer). Keep the dataset: the layer dies with it."""
    ds = ogr.Open(path, 0)
    layer = ds.GetLayerByName(layer_name) if layer_name else None
    return ds, layer or ds.GetLayer(0)


def is_utf8(encoding):
    """No name counts as UTF-8 too: that is what GDAL is told to expect."""
    return encoding.upper().replace("-", "") in ("", "UTF8")


def encoding_from_cpg(path, layer_name):
    """The encoding that a shapefile's .cpg file names, or ""."""
    _ds, layer = _open_layer(path, layer_name)
    return layer.GetMetadataItem("ENCODING_FROM_CPG", "SHAPEFILE") or ""


def _is_plain_table(path, layer_name):
    _ds, layer = _open_layer(path, layer_name)
    return layer.GetGeomType() == ogr.wkbNone


def convert_vector(src_path, layer_name, dest_path, fmt=DEFAULT_VECTOR_FORMAT,
                   target_crs=None, is_canceled=None):
    """Convert one OGR layer to the chosen streamable vector format.

    fmt: a key of VECTOR_FORMATS ('fgb' or 'parquet').
    target_crs: an authority string like 'EPSG:6991', or None to keep the CRS.
    Raises ConversionCancelled if aborted, or RuntimeError on GDAL failure.
    """
    spec = VECTOR_FORMATS.get(fmt) or VECTOR_FORMATS[DEFAULT_VECTOR_FORMAT]
    layers = [layer_name] if layer_name else None
    creation = list(spec["lco"])
    if spec["driver"] == "FlatGeobuf" and _is_plain_table(src_path, layer_name):
        # FlatGeobuf rejects rows without geometry while it builds a spatial
        # index, so a table would come out empty. It has nothing to index.
        creation = ["SPATIAL_INDEX=NO"]
    opts = dict(
        format=spec["driver"],
        geometryType="PROMOTE_TO_MULTI",
        layerCreationOptions=creation,
        skipFailures=True,
        layers=layers,
        callback=_progress_callback(is_canceled),
    )
    if target_crs:
        opts["dstSRS"] = target_crs

    try:
        result = gdal.VectorTranslate(
            dest_path, src_path, options=gdal.VectorTranslateOptions(**opts)
        )
    except RuntimeError as exc:
        if is_canceled and is_canceled():
            raise ConversionCancelled()
        raise RuntimeError(str(exc))

    if result is None:
        if is_canceled and is_canceled():
            raise ConversionCancelled()
        raise RuntimeError(f"{spec['driver']} conversion produced no output for "
                           f"'{layer_name or src_path}'")
    result = None  # flush/close


def lost_features(src_path, layer_name, dest_path):
    """(source count, result count) if they differ, else None.

    Also None when the source cannot tell how many features it has.
    """
    try:
        src_ds, src = _open_layer(src_path, layer_name)
        dest_ds, dest = _open_layer(dest_path)
        before, after = src.GetFeatureCount(), dest.GetFeatureCount()
        del src, dest, src_ds, dest_ds
    except RuntimeError:
        return None
    return (before, after) if 0 <= before != after else None


def convert_raster_to_cog(src_path, dest_path, target_crs=None,
                          compression="DEFLATE", is_canceled=None):
    """Convert a raster (or raster subdataset connection string) to COG.

    Uses gdal.Translate when no reprojection is required, otherwise gdal.Warp
    (both can emit the COG driver in GDAL >= 3.1, shipped with QGIS 3.44+).
    """
    creation = [f"COMPRESS={compression}", "OVERVIEWS=AUTO", "BIGTIFF=IF_SAFER"]
    cb = _progress_callback(is_canceled)

    try:
        if target_crs:
            result = gdal.Warp(
                dest_path, src_path,
                options=gdal.WarpOptions(
                    format="COG",
                    dstSRS=target_crs,
                    creationOptions=creation,
                    callback=cb,
                ),
            )
        else:
            result = gdal.Translate(
                dest_path, src_path,
                options=gdal.TranslateOptions(
                    format="COG",
                    creationOptions=creation,
                    callback=cb,
                ),
            )
    except RuntimeError as exc:
        if is_canceled and is_canceled():
            raise ConversionCancelled()
        raise RuntimeError(str(exc))

    if result is None:
        if is_canceled and is_canceled():
            raise ConversionCancelled()
        raise RuntimeError(f"COG conversion produced no output for '{src_path}'")
    result = None  # flush/close
