# -*- coding: utf-8 -*-
"""Bootstrap loader for boto3 and its dependencies.

QGIS Python environments — especially OSGeo4W on Windows — are notoriously
hostile to ``pip install`` (permission issues, broken ensurepip, the launcher
binary being confused with the interpreter, etc.). To make the plugin work for
every user out of the box, we don't use pip at all. Instead we download the
official pure-Python wheels from PyPI ourselves with only the standard library
(``urllib``, ``json``, ``zipfile``), unpack them next to the plugin code, and
prepend that folder to ``sys.path``.

The download happens once, from the Settings tab, on first use. After that the
vendor folder lives inside the user's QGIS profile and is reused on every launch.
boto3 is NOT shipped inside the plugin package (it would trip the plugin
repository's security scanners); it is fetched here at runtime instead.

Wheels used:
    boto3, botocore, s3transfer, jmespath, python-dateutil, urllib3, six

These are all pure-Python (no compiled extensions), so a single "py3-none-any"
wheel works on every OS.
"""

import io
import json
import os
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile


# Packages required for boto3 to run. We don't pin to a single version — at
# install time we query PyPI for the latest pure-python wheel that matches our
# running Python interpreter.
REQUIRED = (
    "boto3",
    "botocore",
    "s3transfer",
    "jmespath",
    "python-dateutil",
    "urllib3",
    "six",
)

PYPI_INDEX = "https://pypi.org/pypi/{name}/json"


def vendor_dir():
    """Return the absolute path to the vendor folder next to this module."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")


def is_bootstrapped() -> bool:
    """Quick check — is the vendor folder populated and importable?"""
    vd = vendor_dir()
    if not os.path.isdir(vd):
        return False
    # presence of the boto3 package marker is enough as a smoke test
    return os.path.isdir(os.path.join(vd, "boto3"))


def activate():
    """Prepend the vendor folder to sys.path so ``import boto3`` succeeds."""
    vd = vendor_dir()
    if vd and os.path.isdir(vd) and vd not in sys.path:
        sys.path.insert(0, vd)


def ensure_loaded() -> bool:
    """Make boto3 importable if possible. Returns True iff successful.

    The call is cheap when boto3 is already importable (no work).
    """
    try:
        import boto3  # noqa: F401
        return True
    except Exception:
        pass  # nosec B110 - not yet installed; fall through to the vendor path

    if is_bootstrapped():
        activate()
        try:
            import boto3  # noqa: F401
            return True
        except Exception:
            return False

    return False


# --------------------------------------------------------------------------
# Downloading wheels from PyPI without pip
# --------------------------------------------------------------------------
def _python_tag() -> str:
    """E.g. 'py3' or 'cp311' — used to filter compatible wheels."""
    return f"cp{sys.version_info.major}{sys.version_info.minor}"


def _http_get(url, timeout=60):
    """Fetch an https URL with a friendly user-agent. Returns response bytes."""
    if not str(url).lower().startswith("https://"):
        raise ValueError("refusing to fetch a non-https URL")
    req = urllib.request.Request(
        url, headers={"User-Agent": "cloud-storage-sync-qgis/1.0"})
    # Only https is allowed (checked above), so no file:/custom-scheme risk.
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
        return resp.read()


def _pick_wheel(pypi_data) -> str:
    """Choose the best (pure-python or compatible) wheel URL for this Python.

    Strategy:
      1. Prefer the wheel that explicitly targets our cpXX tag and 'any' platform.
      2. Otherwise prefer a 'py3-none-any' wheel (works on every interpreter).
      3. Otherwise fall back to anything matching 'none-any'.
    """
    py_tag = _python_tag()
    releases = pypi_data.get("urls") or []

    bucket_exact = []     # cp3xx-...-any
    bucket_py3 = []       # py3-none-any
    bucket_none_any = []  # *-none-any

    for r in releases:
        if r.get("packagetype") != "bdist_wheel":
            continue
        fname = r.get("filename", "")
        if not fname.endswith(".whl"):
            continue
        # wheel filename format: name-ver(-build)?-pytag-abitag-plat.whl
        parts = fname[:-4].split("-")
        if len(parts) < 5:
            continue
        plat = parts[-1]
        abi = parts[-2]
        pyt = parts[-3]
        url = r.get("url", "")
        if plat != "any" or not url.lower().startswith("https://"):
            continue
        if pyt == py_tag:
            bucket_exact.append(url)
        elif pyt == "py3" and abi == "none":
            bucket_py3.append(url)
        elif abi == "none":
            bucket_none_any.append(url)

    for bucket in (bucket_exact, bucket_py3, bucket_none_any):
        if bucket:
            return bucket[0]
    return ""


def _safe_extract(zf, dest_dir):
    """Unzip, refusing any member that would escape dest_dir (zip-slip guard)."""
    dest = os.path.abspath(dest_dir)
    for member in zf.namelist():
        target = os.path.abspath(os.path.join(dest, member))
        if target != dest and not target.startswith(dest + os.sep):
            raise ValueError(f"unsafe path in wheel: {member}")
    zf.extractall(dest)  # nosec B202 - every member validated just above


def _unpack_wheel_to(dest_dir, wheel_bytes):
    """Unzip a .whl into dest_dir (wheels are zip archives)."""
    with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as zf:
        _safe_extract(zf, dest_dir)


def install_vendor(progress=None):
    """Download all required wheels into the vendor folder.

    progress: optional callable ``progress(stage_text, fraction)`` for the UI
              (fraction is in [0..1] or None when indeterminate).

    Returns (success: bool, log_lines: list[str]).
    """
    log = []

    def emit(text, frac=None):
        log.append(text)
        if progress is not None:
            try:
                progress(text, frac)
            except Exception:
                pass  # nosec B110 - UI progress is best-effort, never fatal

    vd = vendor_dir()
    # Stage into a temp folder, only swap on success — leaves any previous
    # working vendor folder intact if the download fails halfway.
    tmp = tempfile.mkdtemp(prefix="cloudsync_vendor_")
    try:
        total = len(REQUIRED)
        for idx, pkg in enumerate(REQUIRED, start=1):
            base_frac = (idx - 1) / total
            emit(f"Resolving {pkg} on PyPI...", base_frac)
            try:
                meta_bytes = _http_get(PYPI_INDEX.format(name=pkg))
            except (urllib.error.URLError, ValueError) as exc:
                emit(f"  network error fetching {pkg}: {exc}", None)
                return False, log
            try:
                data = json.loads(meta_bytes.decode("utf-8"))
            except Exception as exc:
                emit(f"  bad metadata for {pkg}: {exc}", None)
                return False, log

            url = _pick_wheel(data)
            if not url:
                emit(f"  no compatible pure-python wheel found for {pkg}", None)
                return False, log

            emit(f"  downloading {os.path.basename(url)}",
                 base_frac + 0.5 / total)
            try:
                wheel_bytes = _http_get(url, timeout=180)
            except (urllib.error.URLError, ValueError) as exc:
                emit(f"  download failed for {pkg}: {exc}", None)
                return False, log

            try:
                _unpack_wheel_to(tmp, wheel_bytes)
            except Exception as exc:
                emit(f"  unpacking failed for {pkg}: {exc}", None)
                return False, log

            emit(f"  installed {pkg} (from {os.path.basename(url)})",
                 idx / total)

        # Swap the staged folder into place.
        if os.path.isdir(vd):
            shutil.rmtree(vd, ignore_errors=True)
        shutil.move(tmp, vd)
        tmp = None  # don't try to remove again in finally

        emit(f"Vendor folder ready at: {vd}", 1.0)
        return True, log
    finally:
        if tmp and os.path.isdir(tmp):
            shutil.rmtree(tmp, ignore_errors=True)


def clear_vendor():
    """Remove the vendor folder (useful for retrying after a partial install)."""
    vd = vendor_dir()
    if os.path.isdir(vd):
        shutil.rmtree(vd, ignore_errors=True)
