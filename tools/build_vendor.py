# -*- coding: utf-8 -*-
"""Developer tool (not packaged) for the boto3 download of the plugin.

    python tools/build_vendor.py OUTPUT_FOLDER     build a vendor folder
    python tools/build_vendor.py --print-hashes    new hashes, after changing
                                                   vendor-requirements.txt

Uses the code of vendor_bootstrap.py, so the result is what users get.
"""

import argparse
import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import vendor_bootstrap  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("output", nargs="?")
    ap.add_argument("--print-hashes", action="store_true")
    args = ap.parse_args()
    if args.print_hashes:
        for name, version, _old in vendor_bootstrap.requirements():
            _file, raw = vendor_bootstrap.fetch_wheel(name, version)
            print(f"{name}=={version} "
                  f"--hash=sha256:{hashlib.sha256(raw).hexdigest()}")
        return
    if not args.output:
        ap.error("OUTPUT_FOLDER or --print-hashes is needed")
    if os.path.exists(args.output) and os.listdir(args.output):
        sys.exit(f"{args.output} is not empty")
    vendor_bootstrap.build(args.output, lambda text, fraction=None: print(text))


if __name__ == "__main__":
    main()
