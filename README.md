# Cloud Storage Sync: a QGIS plugin

Publishes QGIS layers to a catalog in S3-compatible storage (Cloudflare R2 and
more), keeps the versions of every layer, and gives readers addresses that QGIS opens
straight from the cloud. Readers need only QGIS, not the plugin.

**Full guide**, including the Cloudflare setup:
[English](docs/guide_en.html) · [עברית](docs/guide_he.html). GitHub shows the
source of these pages; to read them, open the files from the `docs` folder in a
browser, or use the links in the plugin's Help panel.

## What it does

- **Catalogs.** Layers are published into a catalog, which is a top-level folder
  of the bucket. The layer groups of the project become folders in it.
- **Formats.** Vector layers become FlatGeobuf or GeoParquet, rasters become
  cloud optimized GeoTIFF. A layer can be converted to another CRS.
- **Versions.** Changed data creates a new version. Unchanged layers are not
  uploaded again, and a change of style alone only updates the style. Every layer
  has a permanent address that always gives the latest version, and every version
  has an address of its own.
- **Styles.** Symbols, labels, icons and all the saved styles of a layer are
  published with it. Actions, forms, notes and local paths are left out.
- **Managing a catalog.** Rename, move, renumber and delete layers and versions.
  These changes wait until Publish is pressed.
- **Sharing.** One QLR file opens the whole catalog in QGIS. A CSV lists all the
  addresses.
- **Export catalog to project.** Switches the layers of the open project to the
  catalog, with a backup or as a copy.

Names can be in any language, including Hebrew.

## Requirements

QGIS 3.44 or later. The code supports Qt5 and Qt6; so far it was tested with QGIS
3.44 (Qt5) on Windows. Publishing needs the `boto3` library. It is **not** shipped
inside the plugin (that trips the plugin repository's security scanners); instead
the plugin downloads it once from PyPI on first use, via the **Download boto3**
button on the Settings tab. The download goes into a `vendor` folder next to the
code and is reused afterwards, so it happens only once. Only the exact versions
in `vendor-requirements.txt` are accepted, and their SHA-256 is checked. Readers who merely open a
published catalog do not need boto3.

## Installation

1. Put the `cloud_storage_sync` folder in a ZIP file. The folders `.git`, `tests`,
   `tools` and `vendor` are not needed in it (`vendor` is created at runtime when
   you download boto3).
2. In QGIS: Plugins > Manage and Install Plugins > Install from ZIP.
3. Open the plugin from the toolbar or from the Web menu, go to the Settings tab
   and press **Download boto3 (one-time setup)**; then fill in the server values.
   The guide explains where every value comes from.

## Good to know

- The bucket must have public access (an r2.dev address or a custom domain).
  Everything that is published can be downloaded by anyone who has the address.
- The Secret Access Key is stored in the QGIS settings as plain text.

## Files in the bucket

```
<catalog>/_barrel/manifest.json        list of layers and versions
<catalog>/_connections.qlr, .csv       all the layers, all the addresses
<catalog>/<folders>/<layer>.fgb        latest version, permanent address
<catalog>/<folders>/<layer>.qml, .qlr  its style, and a QLR of this layer
<catalog>/<folders>/_history/          every version: <layer>_v2.fgb, .qml, .qlr
```

Vector layers are `.fgb` or `.parquet` (map-ready, streamable), or — for
non-QGIS interop only — `.geojson` (no spatial index, whole file downloaded on
use) or `.csv` (attribute table only, geometry dropped). Rasters are `.tif`.

## Development

| File | Role |
|---|---|
| `catalog.py`, `draft.py` | The catalog on the server, and the changes that wait for Publish |
| `r2_client.py` | S3 requests |
| `layer_collector.py`, `conversion.py`, `layer_prepare.py`, `layer_xml.py` | From a QGIS layer to the files that are uploaded |
| `dialog.py`, `catalog_tab.py`, `layer_picker.py`, `published_tree.py`, `project_switch.py`, `urls_dialog.py`, `help_text.py` | The window |
| `tasks.py` | Background work |
| `docs/` | The guide, in two languages |
| `vendor_bootstrap.py`, `vendor-requirements.txt` | The one-time download of boto3: the code, and the exact versions with their SHA-256 |
| `tools/build_vendor.py` | Prints the hashes after a version change, and builds a `vendor` folder |

The tests need no server and no QGIS window. Run them from the folder that
contains `cloud_storage_sync`, with the Python of QGIS:

```
python cloud_storage_sync/tests/test_catalog.py
python cloud_storage_sync/tests/test_layer_xml.py
python cloud_storage_sync/tests/test_vendor_bootstrap.py
```
