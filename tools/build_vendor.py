# -*- coding: utf-8 -*-
"""Rebuild the plugin's vendor folder (developer tool, not packaged).

    python tools/build_vendor.py OUTPUT_FOLDER

Downloads the exact wheels listed below from PyPI, checks their SHA-256,
unpacks them and drops what an S3 client never reads: botocore carries the API
descriptions of some 430 AWS services, of which only S3 is used.

To update: change VERSIONS, run with --print-hashes, review, paste the hashes,
rebuild, run tests/test_catalog.py.
"""

import argparse
import hashlib
import io
import json
import os
import shutil
import sys
import urllib.request
import zipfile

VERSIONS = {
    "boto3": ("1.43.59", 
        "58b9635deebf075c1c3d76df78df08eb2979c2a74283194676783a0bff3b4557"),
    "botocore": ("1.43.59", 
        "21393c35d23b19d7ba95cc4156b59f4013f80696d667997e1abd9d4e29651708"),
    "s3transfer": ("0.19.2", 
        "d8168eccca828cbb2cd573675333f3bddd254313a9c42494b84c76b539e8ba25"),
    "jmespath": ("1.1.0", 
        "a5663118de4908c91729bea0acadca56526eb2698e83de10cd116ae0f4e97c64"),
    "python-dateutil": ("2.9.0.post0", 
        "a8b2bc7bffae282281c8140a97d3aa9c14da0b136dfe83f850eea9a5f7470427"),
    "urllib3": ("2.7.0", 
        "9fb4c81ebbb1ce9531cce37674bbc6f1360472bc18ca9a553ede278ef7276897"),
    "six": ("1.17.0", 
        "4721f391ed90541fddacab5acf947aa0d3dc7d27b2e1e8eda2be8970586c3274"),
}

# Folders of botocore/data that stay (loose files there always stay).
KEEP_SERVICES = {"s3"}
DROP = ("boto3/data", "boto3/examples", "botocore/data/s3/2006-03-01/"
        "examples-1.json")


def fetch(url):
    with urllib.request.urlopen(url, timeout=120) as resp:
        return resp.read()


def wheel(name, ver):
    data = json.loads(fetch(f"https://pypi.org/pypi/{name}/{ver}/json"))
    for item in data["urls"]:
        if item["filename"].endswith("-none-any.whl"):
            return item["filename"], fetch(item["url"])
    raise SystemExit(f"{name} {ver}: no pure-python wheel")


def prune(folder):
    data = os.path.join(folder, "botocore", "data")
    for name in os.listdir(data):
        path = os.path.join(data, name)
        if os.path.isdir(path) and name not in KEEP_SERVICES:
            shutil.rmtree(path)
    for rel in DROP:
        path = os.path.join(folder, *rel.split("/"))
        if os.path.isdir(path):
            shutil.rmtree(path)
        elif os.path.exists(path):
            os.remove(path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("output")
    ap.add_argument("--print-hashes", action="store_true")
    args = ap.parse_args()
    if os.path.exists(args.output) and os.listdir(args.output):
        sys.exit(f"{args.output} is not empty")
    for name, (ver, expected) in VERSIONS.items():
        filename, raw = wheel(name, ver)
        digest = hashlib.sha256(raw).hexdigest()
        if args.print_hashes:
            print(name, ver, digest)
        elif digest != expected:
            sys.exit(f"{filename}: SHA-256 mismatch\n  got      {digest}\n"
                     f"  expected {expected}")
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            zf.extractall(args.output)
        print("unpacked", filename)
    prune(args.output)
    size = sum(os.path.getsize(os.path.join(r, f))
               for r, _d, fs in os.walk(args.output) for f in fs)
    print(f"done: {size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
