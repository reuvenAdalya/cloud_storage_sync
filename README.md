# R2 Spatial Sync — QGIS plugin

Sync local layers to an S3-compatible static file server (Cloudflare R2 / AWS /
etc.) and turn them into live, streamable QGIS layers via `/vsicurl/`.

Compatible with **QGIS 3.44+ and QGIS 4** (Qt5/Qt6, marked `supportsQt6=True`).

## What it does
1. Pick the layers to sync — from the project tree (groups become folders on
   the server), from individual files, or from a whole folder.
2. Optionally reproject everything to a chosen CRS (default: keep as-is).
3. Convert vectors to **FlatGeobuf** (with `SPATIAL_INDEX`) and rasters to
   **COG (GeoTIFF)** using the bundled GDAL Python bindings.
4. Upload to the bucket, preserving the folder structure.
5. Optional **MIRROR** mode — delete server objects that are not part of the
   current upload (with a confirmation dialog).
6. Build a **QLR** layer-definition file that keeps the original symbology of
   project layers (default symbology for external sources) but points every
   `<datasource>` at the cloud copy via `/vsicurl/`.
7. Build a **CSV** manifest of layer names and server URLs
   (UTF-8 with BOM, so Excel opens Hebrew / other non-ASCII names correctly).
8. Stage indicator (convert / upload / mirror), live log, and a cancel button.

Folder, layer and group names can be in any language (Hebrew is fully
supported in file/folder names, QLR group labels and the CSV).

## Requirements
- QGIS 3.44+ (GDAL 3.1+ — bundled with QGIS).
- The **boto3** Python library — but you don't need to install it yourself.
  The first time you open the plugin's Settings tab, click "Download boto3";
  the plugin will fetch the wheels directly from PyPI into its own folder
  (no pip, no admin rights, no changes to your QGIS Python environment).

  An internet connection is needed only for this one-time setup. If the
  download is blocked by a firewall/proxy, the dialog will show exactly
  which step failed. After the first successful run, boto3 is loaded
  automatically every time QGIS starts.

  **Important:** while the wheels are downloading the QGIS window may appear
  frozen for one to two minutes. This is normal — do not close QGIS or
  click anything until the dialog reports completion.

## Installation
1. Zip the `r2_spatial_sync` folder (or use the provided ZIP).
2. In QGIS: Plugins → Manage and Install Plugins → Install from ZIP.
3. Enable the plugin. An icon appears in the toolbar and under the Web menu.

## Server settings (Settings tab)
- `R2_BUCKET` — bucket name.
- `R2_ENDPOINT` — for R2: `https://<account-id>.r2.cloudflarestorage.com`.
- `R2_PUBLIC_URL` — the public address objects are served from
  (for example `https://pub-xxxx.r2.dev`, or a custom domain).
- `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` — from an R2 API Token
  (write permission required for uploads / mirror delete).
- `AWS_DEFAULT_REGION` — leave `auto` for R2.
- Prefix — optional sub-folder inside the bucket.

## Notes and limitations
- The Secret Access Key is stored in QSettings as plain text (same as most
  S3 GUI tools). For higher security you can later migrate credentials to
  the QGIS authentication database (`QgsAuthManager`).
- The QLR includes every layer that was synced. Project layers keep their
  current symbology; external file / folder sources get QGIS's default
  symbology (loaded from the locally-converted FGB / COG file).
- Groups with the same name from different sources (project tree, files,
  folders) are merged into a single QLR group.
- Conversion runs on the layer's data source. Memory / filtered vector
  layers are materialised first to a temporary GeoPackage (honouring the
  subset filter) and then converted to FGB.
- For QGIS to stream from `/vsicurl/`, the bucket must allow anonymous read
  access (in R2 that means the `pub-*.r2.dev` public dev URL, or a custom
  domain with R2 public access enabled).
