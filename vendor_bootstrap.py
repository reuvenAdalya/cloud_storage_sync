# -*- coding: utf-8 -*-
"""Download boto3 once, and make it importable.

QGIS does not include boto3, pip is unreliable inside QGIS, and the plugin
repository does not accept a bundled copy. So the Settings tab downloads the
official wheels from PyPI with the standard library only, into the ``vendor``
folder next to this module.

vendor-requirements.txt lists the exact versions and their SHA-256. A file that
does not match is refused, and the previous vendor folder is replaced only after
everything was downloaded, checked and unpacked.
"""

import hashlib
import importlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
REQUIREMENTS = os.path.join(HERE, "vendor-requirements.txt")
PYPI = "https://pypi.org/pypi/{name}/{version}/json"

# botocore carries the API descriptions of some 430 AWS services; only S3 is
# used. Loose files in botocore/data always stay.
KEEP_SERVICES = {"s3"}
DROP = ("boto3/data", "boto3/examples",
        "botocore/data/s3/2006-03-01/examples-1.json")


def vendor_dir():
    """Return the absolute path to the vendor folder next to this module."""
    return os.path.join(HERE, "vendor")


def activate():
    """Prepend the vendor folder to sys.path so ``import boto3`` succeeds."""
    vd = vendor_dir()
    if os.path.isdir(vd) and vd not in sys.path:
        sys.path.insert(0, vd)
    importlib.invalidate_caches()


def ensure_loaded() -> bool:
    """Make boto3 importable if possible (never downloads). True if it is."""
    activate()
    try:
        import boto3  # noqa: F401
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------
# download
# --------------------------------------------------------------------------
def requirements():
    """[(name, version, sha256)] of vendor-requirements.txt."""
    out = []
    with open(REQUIREMENTS, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            m = re.fullmatch(r"(\S+)==(\S+)\s+--hash=sha256:([0-9a-f]{64})", line)
            if not m:
                raise ValueError(f"bad line in vendor-requirements.txt: {line}")
            out.append(m.groups())
    return out


def _http_get(url, timeout=120):
    if not url.lower().startswith("https://"):
        raise ValueError(f"not an https address: {url}")
    req = urllib.request.Request(
        url, headers={"User-Agent": "cloud-storage-sync-qgis/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - https only
        return resp.read()


def fetch_wheel(name, version):
    """(file name, content) of the pure-Python wheel of one exact version."""
    data = json.loads(_http_get(PYPI.format(name=name, version=version)))
    for item in data["urls"]:
        if item["filename"].endswith("-none-any.whl"):
            return item["filename"], _http_get(item["url"])
    raise ValueError(f"{name} {version}: no pure-Python wheel on PyPI")


def _unpack(raw, dest):
    dest = os.path.abspath(dest)
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        for member in zf.namelist():
            target = os.path.abspath(os.path.join(dest, member))
            if not target.startswith(dest + os.sep):
                raise ValueError(f"unsafe path in wheel: {member}")
        zf.extractall(dest)


def _prune(folder):
    data = os.path.join(folder, "botocore", "data")
    for name in os.listdir(data) if os.path.isdir(data) else ():
        path = os.path.join(data, name)
        if os.path.isdir(path) and name not in KEEP_SERVICES:
            shutil.rmtree(path)
    for rel in DROP:
        path = os.path.join(folder, *rel.split("/"))
        if os.path.isdir(path):
            shutil.rmtree(path)
        elif os.path.exists(path):
            os.remove(path)


def build(dest, emit=lambda text, fraction=None: None):
    """Download, check and unpack everything into the folder dest."""
    reqs = requirements()
    for i, (name, version, expected) in enumerate(reqs):
        emit(f"Downloading {name} {version}...", i / len(reqs))
        filename, raw = fetch_wheel(name, version)
        digest = hashlib.sha256(raw).hexdigest()
        if digest != expected:
            raise ValueError(f"{filename}: SHA-256 mismatch, the file was refused"
                             f"\n  got      {digest}\n  expected {expected}")
        _unpack(raw, dest)
        emit(f"  {filename}: checked and unpacked", (i + 1) / len(reqs))
    _prune(dest)


def _rename(src, dst):
    """os.rename, patient with a virus scanner that still reads new files."""
    for wait in (0.2, 0.5, 1, 2):
        try:
            return os.rename(src, dst)
        except PermissionError:
            time.sleep(wait)
    os.rename(src, dst)


def install_vendor(progress=None):
    """Download boto3 into the vendor folder. Returns (success, log lines).

    progress(text, fraction) is called for the UI; fraction may be None.
    When anything fails, the previous vendor folder is still in place.
    """
    log = []

    def emit(text, fraction=None):
        log.append(text)
        if progress is not None:
            progress(text, fraction)

    vd = vendor_dir()
    # Next to the vendor folder, so that the swap is only two renames.
    tmp = tempfile.mkdtemp(prefix="vendor_tmp_", dir=os.path.dirname(vd))
    try:
        new, old = os.path.join(tmp, "new"), os.path.join(tmp, "old")
        os.mkdir(new)
        build(new, emit)
        if os.path.isdir(vd):
            _rename(vd, old)
        try:
            _rename(new, vd)
        except OSError:
            if os.path.isdir(old):
                _rename(old, vd)
            raise
        emit(f"Ready: {vd}", 1.0)
        return True, log
    except Exception as exc:
        emit(f"Failed: {type(exc).__name__}: {exc}")
        return False, log
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
