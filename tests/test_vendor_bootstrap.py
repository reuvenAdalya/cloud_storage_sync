# -*- coding: utf-8 -*-
"""The boto3 download, against a fake PyPI."""

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
from cloud_storage_sync import vendor_bootstrap as vb  # noqa: E402


def wheel(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


class Download(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.vendor = os.path.join(self.root, "vendor")
        os.mkdir(self.vendor)
        with open(os.path.join(self.vendor, "old.py"), "w") as fh:
            fh.write("old")
        self.raw = wheel({"boto3/__init__.py": "new",
                          "botocore/data/s3/a.json": "{}",
                          "botocore/data/ec2/a.json": "{}",
                          "botocore/data/endpoints.json": "{}"})
        self.sha = hashlib.sha256(self.raw).hexdigest()

    def install(self, get=None):
        def fake(url, timeout=0):
            if url.endswith("/json"):
                return json.dumps({"urls": [
                    {"filename": "boto3-1.tar.gz", "url": "https://x/sdist"},
                    {"filename": "boto3-1-py3-none-any.whl",
                     "url": "https://x/wheel"}]}).encode()
            return self.raw
        with mock.patch.object(vb, "vendor_dir", lambda: self.vendor), \
                mock.patch.object(vb, "requirements",
                                  lambda: [("boto3", "1", self.sha)]), \
                mock.patch.object(vb, "_http_get", get or fake):
            return vb.install_vendor()

    def assert_old_kept(self):
        self.assertEqual(os.listdir(self.root), ["vendor"])
        self.assertEqual(os.listdir(self.vendor), ["old.py"])

    def test_replaces_the_old_folder(self):
        ok, log = self.install()
        self.assertTrue(ok, log)
        self.assertEqual(os.listdir(self.root), ["vendor"])
        self.assertEqual(sorted(os.listdir(self.vendor)), ["boto3", "botocore"])
        self.assertEqual(sorted(os.listdir(os.path.join(
            self.vendor, "botocore", "data"))), ["endpoints.json", "s3"])

    def test_first_install(self):
        os.remove(os.path.join(self.vendor, "old.py"))
        os.rmdir(self.vendor)
        self.assertTrue(self.install()[0])
        self.assertEqual(os.listdir(self.root), ["vendor"])

    def test_wrong_hash_is_refused(self):
        self.sha = "0" * 64
        ok, log = self.install()
        self.assertFalse(ok)
        self.assertIn("SHA-256 mismatch", log[-1])
        self.assert_old_kept()

    def test_no_network_keeps_the_old_folder(self):
        def fail(url, timeout=0):
            raise OSError("no network")
        self.assertFalse(self.install(fail)[0])
        self.assert_old_kept()

    def test_unsafe_path_is_refused(self):
        self.raw = wheel({"../evil.py": "x"})
        self.sha = hashlib.sha256(self.raw).hexdigest()
        self.assertFalse(self.install()[0])
        self.assert_old_kept()

    def test_failed_swap_restores_the_old_folder(self):
        real = os.rename

        def rename(src, dst):
            if os.path.basename(src) == "new":
                raise OSError("locked")
            real(src, dst)
        with mock.patch.object(vb.os, "rename", rename):
            self.assertFalse(self.install()[0])
        self.assert_old_kept()

    def test_only_https(self):
        with self.assertRaises(ValueError):
            vb._http_get("file:///etc/passwd")

    def test_the_real_list(self):
        names = [name for name, _version, _sha in vb.requirements()]
        self.assertIn("boto3", names)
        self.assertIn("botocore", names)


if __name__ == "__main__":
    unittest.main(verbosity=1)
