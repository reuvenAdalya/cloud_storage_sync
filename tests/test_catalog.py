# -*- coding: utf-8 -*-
"""Catalog engine tests: real R2Client + boto3 against tests/fake_r2.py.

No QGIS needed:
    python tests/test_catalog.py
"""

import copy
import csv
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)
sys.path[:0] = [HERE, os.path.dirname(PKG)]

from fake_r2 import FakeR2  # noqa: E402
from cloud_storage_sync import catalog as B  # noqa: E402
from cloud_storage_sync import r2_client  # noqa: E402
from cloud_storage_sync.draft import Draft  # noqa: E402

QLR = ('<qlr><layer-tree-group name="" checked="Qt::Checked">'
       '<layer-tree-layer id="{i}" name="{n}" source="' + B.QLR_SOURCE + '"/>'
       '</layer-tree-group><maplayers><maplayer><id>{i}</id><datasource>'
       + B.QLR_SOURCE + '</datasource></maplayer></maplayers></qlr>')


def do(bar, action, *args, **kw):
    """Draft one change and carry it out at once."""
    draft = Draft(bar)
    getattr(draft, action)(*args)
    return bar.rearrange(draft.wanted, **kw)


class Case(unittest.TestCase):
    options = {}
    prefix = "חבית"

    def setUp(self):
        self.srv = FakeR2(**self.options)
        self.dir = tempfile.mkdtemp()
        self.log = []
        self._shared = None

    def tearDown(self):
        self.srv.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def client(self, prefix=None):
        # Building a boto3 client takes ~0.4 s, so one is shared per server.
        if self._shared is None:
            self._shared = r2_client.R2Client(self.srv.settings())
        c = copy.copy(self._shared)
        c.prefix = self.prefix if prefix is None else prefix
        return c

    def create(self, **kw):
        return B.Catalog.create(self.client(), self.srv.public_url,
                               "חבית ניסיון", log=self.log.append, **kw)

    def open(self):
        return B.Catalog.open(self.client(), self.srv.public_url,
                             self.log.append)

    def prep(self, data, style="s1", name="דרכים", group=("תשתיות",),
             ext=".fgb", fmt="fgb", kind="vector", others=(), retention=None):
        folder = tempfile.mkdtemp(dir=self.dir)
        path = os.path.join(folder, name + ext)
        with open(path, "wb") as fh:
            fh.write(data if isinstance(data, bytes) else data.encode())
        return B.PreparedLayer(name, group, kind, fmt, path,
                               [(title, f"<qgis>{text}</qgis>".encode())
                                for title, text in
                                [("default", style)] + list(others)],
                               QLR.format(i="id_" + name, n=name),
                               {"features": len(data)}, retention=retention)

    def fetch(self, url):
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.read(), dict(r.headers)

    def get(self, bar, key):
        return self.fetch(bar.url(key))[0].decode("utf-8")

    def rel(self, prefix=None):
        p = (self.prefix if prefix is None else prefix) + "/"
        return {k[len(p):] for k in self.srv.store.keys("test")
                if k.startswith(p)}

    def publish(self, count, **kw):
        self.create()
        for i in range(1, count + 1):
            self.open().publish([self.prep(f"d{i}", f"s{i}", **kw)])

    def delete(self, numbers):
        """(the latest afterwards, errors)"""
        bar = self.open()
        errors = do(bar, "delete", {LID: set(numbers)})
        return bar.layer(LID)["latest"], errors

    def numbers(self, layer_id=None):
        rec = self.open().layer(layer_id or LID)
        return [v["n"] for v in B.live_versions(rec)]

    def check_invariants(self):
        """What must hold at any moment, also right after a crash."""
        bar = self.open()
        keys = self.rel()
        for rec in bar.manifest["layers"]:
            for v in B.live_versions(rec):
                for part in ("data", "style", "qlr"):
                    self.assertIn(v["files"][part], keys)
                data = self.get(bar, v["files"]["data"]).encode()
                self.assertEqual(B.sha256_bytes(data), v["sha256"])
                self.assertLess(v["n"], rec["next"])
            if rec["latest"]:
                for part in ("data", "style", "qlr"):
                    self.assertIn(rec["files"][part], keys)
        return bar


LID = "תשתיות/דרכים"


class Publishing(Case):

    def test_stable_url_and_numbered_versions(self):
        bar = self.create()
        stable = bar.url(LID + ".fgb")
        for i in (1, 2, 3):
            out = self.open().publish([self.prep(f"data{i}", f"s{i}")])
            self.assertEqual(out["published"], [(LID, i)])
            self.assertEqual(out["errors"], [])
            self.assertEqual(self.fetch(stable)[0], f"data{i}".encode())
        bar = self.check_invariants()
        for i in (1, 2, 3):
            k = B.version_keys(LID, ".fgb", i)
            self.assertEqual(self.get(bar, k["data"]), f"data{i}")
            self.assertEqual(self.get(bar, k["style"]), f"<qgis>s{i}</qgis>")
            self.assertIn(bar.url(k["data"]), self.get(bar, k["qlr"]))
        self.assertEqual(self.get(bar, LID + ".qml"), "<qgis>s3</qgis>")
        self.assertIn(stable + "<", self.get(bar, LID + ".qlr"))

    def test_headers(self):
        bar = self.create()
        bar.publish([self.prep("x")])
        _b, h = self.fetch(bar.url(B.version_keys(LID, ".fgb", 1)["data"]))
        self.assertEqual(h["Cache-Control"], B.NO_CACHE)
        _b, h = self.fetch(bar.url(LID + ".fgb"))
        self.assertEqual(h["Cache-Control"], "no-cache")
        _b, h = self.fetch(bar.url(B.MANIFEST_KEY))
        self.assertIn("application/json", h["Content-Type"])
        self.assertEqual(h["Cache-Control"], "no-cache")

    def test_unchanged_and_restyled(self):
        self.create().publish([self.prep("same", "a")])
        before = self.rel()
        out = self.open().publish([self.prep("same", "a")])
        self.assertEqual(out["unchanged"], [LID])
        out = self.open().publish([self.prep("same", "b")])
        self.assertEqual(out["restyled"], [LID])
        self.assertEqual(self.rel(), before)
        bar = self.check_invariants()
        self.assertEqual(self.get(bar, LID + ".qml"), "<qgis>b</qgis>")
        self.assertEqual(
            self.get(bar, B.version_keys(LID, ".fgb", 1)["style"]),
            "<qgis>b</qgis>")

    def test_replace_removes_only_the_replaced_version(self):
        self.create()
        for i in (1, 2, 3):
            self.open().publish([self.prep(f"d{i}")])
        out = self.open().publish([self.prep("d4", retention=B.REPLACE)])
        self.assertEqual(out["deleted"], [(LID, 3)])
        bar = self.check_invariants()
        rec = bar.layer(LID)
        self.assertEqual([v["n"] for v in B.live_versions(rec)], [4, 2, 1])
        self.assertEqual(bar.retention, B.KEEP)   # the default did not move

    def test_versioning_of_one_layer_is_remembered(self):
        self.create()
        self.open().publish([self.prep("a1", retention=B.REPLACE),
                             self.prep("b1", name="ב")])
        self.assertEqual(self.open().layer(LID)["retention"], B.REPLACE)
        # None: nobody chose anything in this run
        self.open().publish([self.prep("a2"), self.prep("b2", name="ב")])
        self.assertEqual(self.numbers(), [2])
        self.assertEqual(self.numbers("תשתיות/ב"), [2, 1])
        # back to the default, even if the layer itself did not change
        out = self.open().publish([self.prep("a2", retention="")])
        self.assertEqual(out["unchanged"], [LID])
        self.assertNotIn("retention", self.open().layer(LID))
        self.open().publish([self.prep("a3")])
        self.assertEqual(self.numbers(), [3, 2])

    def test_new_default_is_stored_in_the_catalog(self):
        self.create()
        self.open().publish([self.prep("a1")])
        self.open().publish([self.prep("a1")], {"retention": B.REPLACE})
        self.assertEqual(self.open().retention, B.REPLACE)
        self.open().publish([self.prep("a2")])
        self.assertEqual(self.numbers(), [2])
        self.open().publish([self.prep("a3", retention=B.KEEP)])
        self.assertEqual(self.numbers(), [3, 2])

    def test_details_are_stored_with_a_publish(self):
        self.create()
        self.open().publish([self.prep("a1")], {"description": "תיאור"})
        self.assertEqual(self.open().manifest["description"], "תיאור")
        etag = self.open().etag
        self.open().publish([self.prep("a1")], {"description": "תיאור"})
        self.assertEqual(self.open().etag, etag)     # nothing to write
        self.open().update_details({"description": "", "name": "חדש"})
        m = self.check_invariants().manifest
        self.assertEqual((m["description"], m["name"], m["retention"]),
                         ("", "חדש", B.KEEP))

    def test_catalog_without_a_qlr(self):
        self.create()
        self.open().publish([self.prep("a1")])
        self.assertIn(B.CONNECTIONS_QLR, self.rel())

        def publish(make_qlr, data):
            bar = self.open()
            bar.make_qlr = make_qlr
            self.assertEqual(bar.publish([self.prep(data)])["errors"], [])
            return B.CONNECTIONS_QLR in self.rel()
        # also when the layers themselves did not change
        self.assertFalse(publish(False, "a1"))
        self.assertFalse(publish(False, "a2"))
        self.assertIn(B.CONNECTIONS_CSV, self.rel())
        self.assertTrue(publish(True, "a2"))
        bar = self.check_invariants()
        self.assertIn(bar.url(LID + ".fgb"), self.get(bar, B.CONNECTIONS_QLR))

    def test_default_retention_from_the_catalog(self):
        self.create(retention=B.REPLACE)
        self.open().publish([self.prep("d1")])
        out = self.open().publish([self.prep("d2")])
        self.assertEqual(out["deleted"], [(LID, 1)])
        out = self.open().publish([self.prep("d3")], {"retention": B.KEEP})
        self.assertEqual(out["deleted"], [])

    def test_format_is_locked(self):
        self.create().publish([self.prep("x")])
        out = self.open().publish(
            [self.prep("x", ext=".parquet", fmt="parquet")])
        self.assertEqual(out["published"], [])
        self.assertIn("fixed", out["errors"][0])

    def test_one_bad_layer_does_not_stop_the_others(self):
        bar = self.create()
        bad = self.prep("x", name="bad", group=("_history",))
        out = bar.publish([bad, self.prep("y")])
        self.assertEqual(out["published"], [(LID, 1)])
        self.assertEqual(len(out["errors"]), 1)

    def test_same_name_twice_in_one_run(self):
        out = self.create().publish([self.prep("a"), self.prep("b")])
        self.assertEqual(out["published"], [(LID, 1)])
        self.assertEqual(len(out["errors"]), 1)

    def test_layer_in_catalog_root(self):
        bar = self.create()
        bar.publish([self.prep("a", name="root", group=())])
        self.assertIn("root.fgb", self.rel())
        self.assertIn("_history/root_v1.fgb", self.rel())

    def test_unknown_manifest_fields_survive(self):
        bar = self.create()
        bar.publish([self.prep("a")])
        raw, _e = bar.client.get_bytes(B.MANIFEST_KEY)
        m = json.loads(raw)
        m["x_tool"] = {"a": 1}
        m["layers"][0]["x_note"] = "הערה"
        bar.client.put_bytes(B.MANIFEST_KEY, json.dumps(m).encode())
        self.open().publish([self.prep("b")])
        m = self.open().manifest
        self.assertEqual(m["x_tool"], {"a": 1})
        self.assertEqual(m["layers"][0]["x_note"], "הערה")

    def test_connection_files(self):
        bar = self.create()
        bar.publish([self.prep("a"), self.prep("b", name="מבנים"),
                     self.prep("c", name="גבול", group=("א", "ב"))])
        root = ET.fromstring(self.fetch(bar.url(B.CONNECTIONS_QLR))[0])
        self.assertEqual(
            {e.text for e in root.iter("datasource")},
            {"/vsicurl/" + bar.url(k) for k in
             (LID + ".fgb", "תשתיות/מבנים.fgb", "א/ב/גבול.fgb")})
        self.assertEqual([g.get("name") for g in
                          root.iter("layer-tree-group")],
                         ["", "תשתיות", "א", "ב"])
        raw, _h = self.fetch(bar.url(B.CONNECTIONS_CSV))
        rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
        self.assertEqual([r["layer_name"] for r in rows],
                         ["דרכים", "מבנים", "גבול"])
        self.assertEqual({r["version"] for r in rows}, {"1"})


    def test_file_without_a_style_keeps_the_published_one(self):
        self.create().publish([self.prep("d1", "chosen")])
        p = self.prep("d2", "random colour")
        p.own_style = False
        self.assertEqual(self.open().publish([p])["published"], [(LID, 2)])
        bar = self.check_invariants()
        for key in (LID + ".qml", B.version_keys(LID, ".fgb", 2)["style"]):
            self.assertEqual(self.get(bar, key), "<qgis>chosen</qgis>")
        self.assertIn(bar.url(B.version_keys(LID, ".fgb", 2)["data"]) + "<",
                      self.get(bar, B.version_keys(LID, ".fgb", 2)["qlr"]))
        p = self.prep("d2", "another random colour")
        p.own_style = False
        self.assertEqual(self.open().publish([p])["unchanged"], [LID])

    def test_removed_fields_are_reported(self):
        p = self.prep("d1")
        p.stats["fields"] = ["שם", "סוג"]
        self.create().publish([p])
        p = self.prep("d2")
        p.stats["fields"] = ["שם"]
        self.open().publish([p])
        self.assertTrue(any("missing now: סוג" in t for t in self.log))


    def test_several_styles(self):
        bar = self.create()
        two = [("לפי שנה", "y1")]
        bar.publish([self.prep("d1", "s1", others=two)])
        v = lambda n: B.version(self.open().layer(LID), n)  # noqa: E731
        self.assertEqual(v(1)["styles"], ["default", "לפי שנה"])
        self.assertEqual(self.get(bar, LID + ".qml"), "<qgis>s1</qgis>")
        again = self.open().publish([self.prep("d1", "s1", others=two)])
        self.assertEqual(again["unchanged"], [LID])
        # A change in, or of, a style that is not the default one counts too.
        for others in ([("לפי שנה", "y2")], [("שם אחר", "y2")], []):
            out = self.open().publish([self.prep("d1", "s1", others=others)])
            self.assertEqual(out["restyled"], [LID])
            self.assertEqual(v(1)["styles"],
                             ["default"] + [t for t, _s in others])

    def test_kept_style_keeps_its_names(self):
        self.create().publish([self.prep("d1", others=[("לפי שנה", "y")])])
        p = self.prep("d2", "random colour")
        p.own_style = False
        self.open().publish([p])
        old, new = (B.version(self.open().layer(LID), n) for n in (1, 2))
        self.assertEqual(new["styles"], ["default", "לפי שנה"])
        self.assertEqual(new["styles_sha256"], old["styles_sha256"])


class Deleting(Case):

    def test_middle_version_keeps_the_other_numbers(self):
        self.publish(4)
        latest, errors = self.delete([2])
        self.assertEqual((latest, errors), (4, []))
        bar = self.check_invariants()
        self.assertEqual(
            [v["n"] for v in B.live_versions(bar.layer(LID))], [4, 3, 1])
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.fetch(bar.url(B.version_keys(LID, ".fgb", 2)["data"]))
        self.assertEqual(ctx.exception.code, 404)
        out = self.open().publish([self.prep("d5")])
        self.assertEqual(out["published"], [(LID, 5)])

    def test_deleting_latest_promotes_the_previous(self):
        self.publish(3)
        latest, errors = self.delete([3])
        self.assertEqual((latest, errors), (2, []))
        bar = self.check_invariants()
        self.assertEqual(self.get(bar, LID + ".fgb"), "d2")
        self.assertEqual(self.get(bar, LID + ".qml"), "<qgis>s2</qgis>")
        self.assertIn(bar.url(LID + ".fgb") + "<",
                      self.get(bar, LID + ".qlr"))
        # 3 was used, so it is gone for good
        self.assertEqual(self.open().publish([self.prep("d4")])["published"],
                         [(LID, 4)])

    def test_promotion_skips_deleted_versions(self):
        self.publish(3)
        self.assertEqual(self.delete([3, 2])[0], 1)
        self.assertEqual(self.get(self.check_invariants(), LID + ".fgb"), "d1")

    def test_deleting_everything_removes_the_layer(self):
        self.publish(2)
        self.assertEqual(self.delete([1, 2]), (None, []))
        bar = self.check_invariants()
        self.assertEqual(bar.layers(), [])
        self.assertEqual(self.rel(), {B.MANIFEST_KEY, B.CONNECTIONS_QLR,
                                      B.CONNECTIONS_CSV})
        self.assertEqual(self.open().publish([self.prep("n")])["published"],
                         [(LID, 3)])


    def test_a_deleted_layer_may_come_back_in_another_format(self):
        self.publish(1)
        self.delete([1])
        out = self.open().publish([self.prep("p", ext=".parquet",
                                             fmt="parquet")])
        self.assertEqual((out["published"], out["errors"]), ([(LID, 2)], []))
        rec = self.check_invariants().layer(LID)
        self.assertEqual((rec["format"], rec["files"]["data"]),
                         ("parquet", LID + ".parquet"))

    def test_several_layers_at_once(self):
        self.create()
        self.open().publish([self.prep("a"), self.prep("b", name="ב"),
                             self.prep("c", name="ג")])
        self.assertEqual(do(self.open(), "delete", {LID: {1}, "תשתיות/ב": {1}}), [])
        self.assertEqual([r["id"] for r in self.check_invariants().layers()],
                         ["תשתיות/ג"])


class Moving(Case):
    """Move, rename and renumber."""

    OTHER = "כבישים/ראשיים/דרך 1"

    def move(self, new_id, old_id=LID, **kw):
        *group, name = new_id.split("/")
        return do(self.open(), "move", {old_id: (group, name, name)},
                  **kw)

    def test_move_takes_all_versions_along(self):
        self.publish(4)
        self.delete([2])
        self.assertEqual(self.move(self.OTHER), [])
        bar = self.check_invariants()
        self.assertEqual([r["id"] for r in bar.layers()], [self.OTHER])
        rec = bar.layer(self.OTHER)
        self.assertEqual((rec["name"], rec["group"], rec["latest"]),
                         ("דרך 1", ["כבישים", "ראשיים"], 4))
        self.assertEqual(self.numbers(self.OTHER), [4, 3, 1])
        for n in (1, 3, 4):
            k = B.version_keys(self.OTHER, ".fgb", n)
            self.assertEqual(self.get(bar, k["data"]), f"d{n}")
            self.assertEqual(self.get(bar, k["style"]), f"<qgis>s{n}</qgis>")
            qlr = self.get(bar, k["qlr"])
            self.assertIn(bar.url(k["data"]) + "<", qlr)
            self.assertIn('name="דרך 1"', qlr)
        self.assertEqual(self.get(bar, self.OTHER + ".fgb"), "d4")
        # nothing is left behind
        self.assertFalse([k for k in self.rel() if k.startswith("תשתיות/")])
        self.assertEqual(bar.audit(),
                         {"missing": [], "stray": [], "altered": []})
        both = self.get(bar, B.CONNECTIONS_QLR)
        self.assertIn(bar.url(self.OTHER + ".fgb"), both)
        self.assertNotIn(bar.url(LID + ".fgb"), both)

    def test_old_place_remembers(self):
        self.publish(2)
        self.move(self.OTHER)
        self.move("שלישי", self.OTHER)
        bar = self.open()
        self.assertEqual(bar.layer(LID)["moved_to"], "שלישי")
        self.assertEqual(bar.layer(self.OTHER)["moved_to"], "שלישי")
        # publishing there starts a separate barrel, with a fresh number
        self.assertEqual(self.open().publish([self.prep("x")])["published"],
                         [(LID, 3)])
        self.assertNotIn("moved_to", self.open().layer(LID))
        self.check_invariants()

    def test_there_and_back(self):
        self.publish(2)
        self.move(self.OTHER)
        self.assertEqual(self.move(LID, self.OTHER), [])
        bar = self.check_invariants()
        self.assertEqual(self.numbers(), [2, 1])
        self.assertNotIn("moved_to", bar.layer(LID))
        self.assertEqual(
            [r["id"] for r in bar.manifest["layers"]].count(LID), 1)

    def test_refused_places(self):
        self.publish(1)
        self.open().publish([self.prep("m", name="מבנים")])
        before = self.rel()
        for target in ("תשתיות/מבנים", "_history/א", "א/_barrel"):
            with self.assertRaises(B.CatalogError):
                self.move(target)
        with self.assertRaises(B.CatalogError):      # both to one place
            do(self.open(), "move", {LID: ([], "א", "א"),
                              "תשתיות/מבנים": ([], "א", "א")})
        self.assertEqual(self.rel(), before)

    def test_cancel_leaves_everything(self):
        self.publish(3)
        before = self.rel()
        calls = []
        with self.assertRaises(B.Cancelled):
            self.move(self.OTHER,
                      is_canceled=lambda: calls.append(1) or len(calls) > 2)
        self.assertEqual(self.rel(), before)
        self.check_invariants()

    def test_address_of_another_public_url_is_replaced(self):
        """The bucket got a custom domain after the layer was published."""
        self.publish(1)
        bar = B.Catalog.open(self.client(), "https://data.example.org")
        do(bar, "move", {LID: (["א"], "ב", "ב")})
        raw, _etag = bar.client.get_bytes("א/ב.qlr")
        self.assertNotIn(self.srv.public_url, raw.decode())
        self.assertIn("https://data.example.org/", raw.decode())

    def test_renumber_to_free_numbers(self):
        self.publish(3)
        self.assertEqual(do(self.open(), "renumber", LID, {3: 7}), [])
        bar = self.check_invariants()
        rec = bar.layer(LID)
        self.assertEqual((self.numbers(), rec["latest"], rec["next"]),
                         ([7, 2, 1], 7, 8))
        self.assertEqual(
            self.get(bar, B.version_keys(LID, ".fgb", 7)["data"]), "d3")
        self.assertEqual(self.open().publish([self.prep("d4")])["published"],
                         [(LID, 8)])

    def test_trading_numbers(self):
        self.publish(3)
        self.assertEqual(do(self.open(), "renumber", LID, {1: 3, 3: 2, 2: 1}), [])
        bar = self.check_invariants()
        for n, data in ((3, 1), (2, 3), (1, 2)):
            k = B.version_keys(LID, ".fgb", n)
            self.assertEqual(B.version(bar.layer(LID), n)["files"], k)
            self.assertEqual(self.get(bar, k["data"]), f"d{data}")
            self.assertEqual(self.get(bar, k["style"]),
                             f"<qgis>s{data}</qgis>")
            self.assertIn(bar.url(k["data"]) + "<", self.get(bar, k["qlr"]))
        self.assertEqual(self.get(bar, LID + ".fgb"), "d1")
        self.assertEqual(self.get(bar, LID + ".qml"), "<qgis>s1</qgis>")
        self.assertEqual(bar.audit(),
                         {"missing": [], "stray": [], "altered": []})

    def test_clean_restart_of_the_numbers(self):
        """Versions 2 and 3 were a mistake: the next one is 2 again."""
        self.publish(3)
        self.delete([2, 3])
        self.assertEqual(do(self.open(), "renumber", LID, {}, 2), [])
        self.assertEqual(self.open().publish([self.prep("n")])["published"],
                         [(LID, 2)])
        bar = self.check_invariants()
        self.assertEqual(self.numbers(), [2, 1])
        self.assertEqual(self.get(bar, LID + ".fgb"), "n")

    def test_bad_numbers_are_refused(self):
        self.publish(2)
        for numbers in ({1: 2}, {1: 0}, {1: 5, 2: 5}):
            with self.assertRaises(B.CatalogError):
                do(self.open(), "renumber", LID, numbers)
        self.assertEqual(self.numbers(), [2, 1])

    def test_someone_else_publishes_meanwhile(self):
        self.publish(2)
        for i, action in enumerate((
                lambda b: do(b, "renumber", LID, {1: 2, 2: 1}),
                lambda b: do(b, "move", {LID: ([], "א", "א")}),
                lambda b: do(b, "delete", {LID: {b.layer(LID)["latest"]}}))):
            bar = self.open()
            self.open().publish([self.prep(f"new{i}")])
            before = self.numbers()
            with self.assertRaises(B.CatalogError):
                action(bar)
            now = self.check_invariants()
            self.assertEqual(self.numbers(), before)
            self.assertEqual(self.get(now, LID + ".fgb"), f"new{i}")
            self.assertEqual(now.audit()["stray"], [])

    def test_crash_at_every_write(self):
        actions = {
            "move": lambda b: do(b, "move", {LID: (["א"], "ב", "ב")}),
            "trade": lambda b: do(b, "renumber", LID, {1: 3, 3: 2, 2: 1}),
            "free": lambda b: do(b, "renumber", LID, {3: 9}),
            "delete": lambda b: do(b, "delete", {LID: {3}}),
        }
        for title, action in actions.items():
            for n in range(60):
                self.srv.store.objects.clear()
                self.publish(3)
                self.srv.store.fail_after = n
                try:
                    complete = not action(self.open())
                except Exception:
                    complete = False
                self.srv.store.fail_after = None
                with self.subTest(action=title, writes=n):
                    bar = self.check_invariants()
                    # every version survives somewhere (one was to be deleted)
                    kept = {v["sha256"] for r in bar.layers()
                            for v in B.live_versions(r)}
                    self.assertGreaterEqual(
                        len(kept), 2 if title == "delete" else 3)
                    if title != "delete" and not complete:
                        # and the same action can simply be repeated
                        if bar.layer(LID)["latest"]:
                            self.assertEqual(action(self.open()), [])
                            self.check_invariants()
                if complete:
                    break
            else:
                self.fail("the sweep never reached a complete run")

    def test_one_failed_write_is_undone(self):
        """The connection recovers: nothing may be left of the attempt."""
        for title, action in {
                "move": lambda b: do(b, "move", {LID: (["א"], "ב", "ב")}),
                "trade": lambda b: do(b, "renumber", LID, {1: 3, 3: 2, 2: 1}),
                "delete": lambda b: do(b, "delete", {LID: {3}})}.items():
            for n in range(60):
                self.srv.store.objects.clear()
                self.publish(3)
                before = self.rel()
                self.srv.store.fail_after = n
                self.srv.store.fail_times = 1
                failed, errors = False, []
                try:
                    errors = action(self.open())
                except Exception:
                    failed = True
                reached = self.srv.store.fail_after is None
                self.srv.store.fail_after = self.srv.store.fail_times = None
                with self.subTest(action=title, writes=n):
                    bar = self.check_invariants()
                    if failed:
                        self.assertEqual(self.rel(), before)
                        self.assertEqual(self.get(bar, LID + ".fgb"), "d3")
                        self.assertEqual(self.numbers(), [3, 2, 1])
                    else:
                        self.assertEqual(bool(errors), reached)
                if not reached:
                    break
            else:
                self.fail("the sweep never reached a complete run")

    def test_lost_answer(self):
        """The manifest was written, but the answer never arrived."""
        for error in (B.PreconditionFailed("x"), ConnectionError("cut")):
            self.srv.store.objects.clear()
            self.publish(2)
            bar = self.open()
            real, done = bar.client.put_bytes, []

            def put(key, *a, **kw):
                etag = real(key, *a, **kw)
                if key == B.MANIFEST_KEY and not done:
                    done.append(1)
                    raise error
                return etag
            bar.client.put_bytes = put
            try:
                do(bar, "move", {LID: (["א"], "ב", "ב")})
            except ConnectionError:
                pass
            now = self.check_invariants()
            self.assertEqual([r["id"] for r in now.layers()], ["א/ב"])
            self.assertEqual(self.get(now, "א/ב.fgb"), "d2")

    def test_dragging_versions(self):
        self.assertEqual(B.reorder([3, 2, 1], {1}, 0), {1: 3, 3: 2, 2: 1})
        self.assertEqual(B.reorder([3, 2, 1], {3}, 3), {2: 3, 1: 2, 3: 1})
        self.assertEqual(B.reorder([7, 4, 1], {4}, 0), {4: 7, 7: 4})
        self.assertEqual(B.reorder([3, 2, 1], {2}, 1), {})
        self.assertEqual(B.reorder([3, 2, 1], {2}, 2), {})
        self.assertEqual(B.reorder([4, 3, 2, 1], {2, 1}, 1),
                         {2: 3, 1: 2, 3: 1})


class Drafting(Case):
    """Several changes that are carried out together."""

    M = "תשתיות/מבנים"

    def two(self):
        self.create()
        for i in (1, 2, 3):
            self.open().publish([self.prep(f"d{i}", f"s{i}"),
                                 self.prep(f"m{i}", f"t{i}", name="מבנים")])
        return Draft(self.open())

    def check(self, bar):
        """Files, addresses and the two connection files all agree."""
        bar = self.check_invariants()
        self.assertEqual(bar.audit(),
                         {"missing": [], "stray": [], "altered": []})
        for rec in bar.layers():
            top = B.version(rec, rec["latest"])
            data = self.get(bar, rec["files"]["data"]).encode()
            self.assertEqual(B.sha256_bytes(data), top["sha256"])
            for holder in (rec, *B.live_versions(rec)):
                qlr = self.get(bar, holder["files"]["qlr"])
                self.assertIn(bar.url(holder["files"]["data"]) + "<", qlr)
        files = {k for k in self.rel() if not k.startswith("_")}
        self.assertEqual(files, B.listed_keys(bar.manifest))
        return bar

    def test_nothing_happens_before_publish(self):
        draft = self.two()
        before = dict(self.srv.store.objects)
        draft.move({LID: (["א"], "ב", "ב")})
        draft.renumber("א/ב", {3: 1, 1: 3})
        draft.delete({self.M: {1, 2, 3}, "א/ב": {2}})
        self.assertEqual(self.srv.store.objects, before)
        self.assertEqual([r["id"] for r in draft.planned.layers()], ["א/ב"])
        self.assertEqual([r["id"] for r in draft.base.layers()], [LID, self.M])
        self.assertEqual(draft.note("א/ב", 3), "was version 1")

    def test_everything_at_once(self):
        draft = self.two()
        draft.move({LID: (["א"], "ב", "ב")})
        draft.renumber("א/ב", {3: 1, 1: 3})
        draft.delete({self.M: {1, 2, 3}, "א/ב": {2}})
        bar = self.open()
        del self.srv.store.log[:]
        self.assertEqual(bar.rearrange(draft.wanted), [])
        bar = self.check(bar)
        self.assertEqual([r["id"] for r in bar.layers()], ["א/ב"])
        self.assertEqual(self.numbers("א/ב"), [3, 1])
        self.assertEqual(self.get(bar, "א/ב.fgb"), "d1")
        # what was shown is what came out
        self.assertEqual(
            [(r["id"], r["latest"], r["next"], [v["n"] for v in r["versions"]])
             for r in draft.planned.manifest["layers"]],
            [(r["id"], r["latest"], r["next"], [v["n"] for v in r["versions"]])
             for r in bar.manifest["layers"]])
        # one single write makes all of it official
        self.assertEqual(len([1 for row in self.srv.store.log
                              if row[1] == "PUT"
                              and row[2].endswith(B.MANIFEST_KEY)]), 1)

    def test_two_layers_trade_places(self):
        draft = self.two()
        draft.move({LID: ([], "זמני", "זמני")})
        draft.move({self.M: (["תשתיות"], "דרכים", "דרכים")})
        draft.move({"זמני": (["תשתיות"], "מבנים", "מבנים")})
        self.assertEqual(self.open().rearrange(draft.wanted), [])
        bar = self.check(None)
        self.assertEqual(self.get(bar, LID + ".fgb"), "m3")
        self.assertEqual(self.get(bar, self.M + ".fgb"), "d3")
        self.assertEqual(len(bar.manifest["layers"]), 2)

    def test_changes_that_cancel_out(self):
        draft = self.two()
        draft.move({LID: ([], "א", "א")})
        draft.renumber("א", {3: 9})
        self.assertTrue(draft.pending)
        draft.renumber("א", {9: 3})
        draft.move({"א": (["תשתיות"], "דרכים", "דרכים")})
        self.assertFalse(draft.pending)
        self.assertEqual(draft.planned.manifest, draft.base.manifest)
        self.assertFalse(draft.renumber(LID, {}))

    def test_undo(self):
        draft = self.two()
        draft.move({LID: ([], "א", "א")})
        one = draft.wanted
        draft.delete({"א": {1, 2, 3}})
        self.assertEqual([r["id"] for r in draft.deleted_layers()], [LID])
        draft.undo()
        self.assertEqual(draft.wanted, one)
        with self.assertRaises(B.CatalogError):
            draft.move({"א": (["תשתיות"], "מבנים", "מבנים")})
        self.assertEqual(draft.wanted, one)      # a refusal changes nothing
        draft.undo()
        self.assertFalse(draft.pending)

    def test_a_place_that_becomes_free(self):
        draft = self.two()
        draft.delete({self.M: {1, 2, 3}})
        draft.move({LID: (["תשתיות"], "מבנים", "מבנים")})
        self.assertEqual(self.open().rearrange(draft.wanted), [])
        bar = self.check(None)
        self.assertEqual([r["id"] for r in bar.layers()], [self.M])
        self.assertEqual(self.get(bar, self.M + ".fgb"), "d3")
        self.assertEqual(bar.layer(LID)["moved_to"], self.M)

    def test_read_again_in_between(self):
        draft = self.two()
        draft.renumber(LID, {3: 5})
        self.open().publish([self.prep("m4", name="מבנים")])
        self.assertTrue(draft.rebase(self.open()))       # another layer
        self.assertEqual(draft.planned.layer(LID)["latest"], 5)
        self.assertEqual(draft.planned.layer(self.M)["latest"], 4)
        self.open().publish([self.prep("d4")])
        before = self.rel()
        with self.assertRaises(B.CatalogError):     # version 4 must survive
            draft.carry_out(self.open())
        self.assertEqual(self.rel(), before)
        self.assertFalse(draft.rebase(self.open()))      # the same layer
        self.assertFalse(draft.pending)

    def test_summary(self):
        draft = self.two()
        draft.move({LID: (["א"], "ב", "ב")})
        draft.renumber("א/ב", {3: 1, 1: 3})
        draft.delete({"א/ב": {2}, self.M: {1, 2, 3}})
        lines, kinds = draft.summary()
        text = "\n".join(lines).replace("\u200e", "")
        self.assertEqual(text, f"""{LID} → א/ב
א/ב: version 2 is deleted
א/ב: version numbers 3 → 1, 1 → 3
א/ב: what is now version 1 becomes the latest
{self.M}: the whole layer is deleted, 3 versions""")
        self.assertEqual(kinds, {"move", "delete", "number"})
        draft.clear()
        draft.delete({LID: {2, 3}})
        draft.renumber(LID, {}, 2)
        self.assertIn("reuse", draft.summary()[1])

    def test_crash_during_a_mixed_change(self):
        def draft_on(bar):
            draft = Draft(bar)
            draft.move({LID: ([], "זמני", "זמני")})
            draft.move({self.M: (["תשתיות"], "דרכים", "דרכים")})
            draft.move({"זמני": (["תשתיות"], "מבנים", "מבנים")})
            draft.renumber(LID, {3: 1, 1: 3})
            draft.delete({self.M: {1}})
            return draft.wanted

        for times in (None, 1):      # the server stays away, or comes back
            for n in range(0, 90, 1 if times else 3):
                self.srv.store.objects.clear()
                self.two()
                before = self.rel()
                wanted = draft_on(self.open())
                self.srv.store.fail_after = n
                self.srv.store.fail_times = times
                failed = False
                try:
                    errors = self.open().rearrange(wanted)
                except Exception:
                    failed = True
                reached = times and self.srv.store.fail_after is None
                self.srv.store.fail_after = self.srv.store.fail_times = None
                with self.subTest(times=times, writes=n):
                    bar = self.check_invariants()
                    kept = {v["sha256"] for r in bar.layers()
                            for v in B.live_versions(r)}
                    self.assertGreaterEqual(len(kept), 5)
                    if failed and times:
                        self.assertEqual(self.rel(), before)
                        self.assertEqual(self.get(bar, LID + ".fgb"), "d3")
                        self.assertEqual(self.get(bar, self.M + ".fgb"), "m3")
                if not failed and not errors and not reached:
                    break
            else:
                self.fail("the sweep never reached a complete run")


class RepairsOnAStrictServer(Case):
    """R2 accepts one write per second to the same key."""
    options = {"writes_per_second": 1}

    def test_trade_and_move(self):
        self.publish(2)
        self.assertEqual(do(self.open(), "renumber", LID, {1: 2, 2: 1}), [])
        self.assertEqual(do(self.open(), "move", {LID: (["א"], "ב", "ב")}), [])
        bar = self.check_invariants()
        self.assertEqual(self.get(bar, "א/ב.fgb"), "d1")


class Robustness(Case):

    def test_crash_at_every_write(self):
        """Cut the connection after each possible write, then run again."""
        for retention in (B.KEEP, B.REPLACE):
            for n in range(0, 40):
                self.srv.store.objects.clear()
                self.create()
                self.open().publish([self.prep("d1"),
                                     self.prep("m1", name="מבנים")])
                self.srv.store.fail_after = n
                try:
                    out = self.open().publish(
                        [self.prep("d2", "s2"),
                         self.prep("m2", "s2", name="מבנים")],
                        {"retention": retention})
                    complete = not out["errors"]
                except Exception:
                    complete = False
                self.srv.store.fail_after = None
                with self.subTest(retention=retention, writes=n):
                    self.check_invariants()
                    out = self.open().publish(
                        [self.prep("d2", "s2"),
                         self.prep("m2", "s2", name="מבנים")],
                        {"retention": retention})
                    self.assertEqual(out["errors"], [])
                    bar = self.check_invariants()
                    self.assertEqual(self.get(bar, LID + ".fgb"), "d2")
                    self.assertEqual(self.get(bar, "תשתיות/מבנים.fgb"), "m2")
                    self.assertEqual(self.get(bar, LID + ".qml"),
                                     "<qgis>s2</qgis>")
                    self.assertEqual(bar.layer(LID)["latest"], 2)
                    self.assertEqual(bar.audit()["missing"], [])
                if complete:
                    break
            else:
                self.fail("the sweep never reached a complete run")

    def test_stray_version_is_never_overwritten(self):
        bar = self.create()
        bar.publish([self.prep("d1")])
        k2 = B.version_keys(LID, ".fgb", 2)["data"]
        bar.client.put_bytes(k2, b"someone else")
        out = self.open().publish([self.prep("d2")])
        self.assertEqual(out["published"], [(LID, 3)])
        bar = self.check_invariants()
        self.assertEqual(self.get(bar, k2), "someone else")
        self.assertEqual(bar.audit()["stray"], [k2])
        self.assertEqual(bar.delete_strays(), ([k2], []))
        self.assertEqual(bar.audit(),
                         {"missing": [], "stray": [], "altered": []})

    def test_two_publishers(self):
        self.create()
        a, b = self.open(), self.open()
        a.publish([self.prep("from a", name="A")])
        b.publish([self.prep("from b", name="B")])
        bar = self.check_invariants()
        self.assertEqual([r["name"] for r in bar.layers()], ["A", "B"])

    def test_two_publishers_same_layer_at_once(self):
        self.create().publish([self.prep("d1")])
        bars = [self.open() for _ in range(4)]
        layers = [self.prep(f"p{i}", f"p{i}") for i in range(4)]
        outs = [None] * 4

        def work(i):
            outs[i] = bars[i].publish([layers[i]])
        threads = [threading.Thread(target=work, args=(i,)) for i in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual([o["errors"] for o in outs], [[]] * 4)
        numbers = sorted(o["published"][0][1] for o in outs)
        self.assertEqual(numbers, [2, 3, 4, 5])
        bar = self.check_invariants()
        self.assertEqual(bar.layer(LID)["latest"], 5)
        top = B.version(bar.layer(LID), 5)
        self.assertEqual(
            B.sha256_bytes(self.get(bar, LID + ".fgb").encode()),
            top["sha256"])

    def test_cancel_leaves_nothing(self):
        self.create().publish([self.prep("d1")])
        before = self.rel()
        calls = []
        with self.assertRaises(B.Cancelled):
            self.open().publish(
                [self.prep("d2"), self.prep("m", name="מבנים")],
                is_canceled=lambda: calls.append(1) or len(calls) > 1)
        self.assertEqual(self.rel(), before)
        self.check_invariants()

    def test_refuses_a_location_with_files(self):
        self.client("ישן").put_bytes("a.fgb", b"x")
        with self.assertRaises(B.CatalogError):
            B.Catalog.create(self.client("ישן"), self.srv.public_url, "x")
        with self.assertRaises(B.CatalogError):
            B.Catalog.create(self.client(""), self.srv.public_url, "x")

    def test_create_twice(self):
        self.create()
        with self.assertRaises(B.CatalogError):
            self.create()

    def test_newer_schema_is_refused(self):
        bar = self.create()
        bar.manifest["schema"] = 99
        bar.client.put_bytes(B.MANIFEST_KEY, B.Catalog._dump(bar.manifest))
        with self.assertRaises(B.CatalogError):
            self.open()

    def test_altered_outside_the_plugin(self):
        bar = self.create()
        bar.publish([self.prep("d1")])
        bar.client.put_bytes(LID + ".fgb", b"edited elsewhere")
        bar.client.delete_keys(
            [bar.client.full_key(B.version_keys(LID, ".fgb", 1)["style"])])
        a = self.open().audit()
        self.assertEqual(a["altered"], [LID + ".fgb"])
        self.assertEqual(a["missing"],
                         [B.version_keys(LID, ".fgb", 1)["style"]])

    def test_neighbouring_prefix_is_not_listed(self):
        self.client("data").put_bytes("a.fgb", b"x")
        self.client("data2").put_bytes("b.fgb", b"x")
        self.assertEqual([o["key"] for o in self.client("data").list_objects()],
                         ["data/a.fgb"])

    def test_find_catalogs(self):
        for name in ("תחבורה", "a&b c", "z"):
            B.Catalog.create(self.client(name), self.srv.public_url, name)
        self.client("old").put_bytes("sub/x.fgb", b"x")
        self.client("").put_bytes("root.txt", b"x")
        self.assertEqual(
            sorted(B.find_catalogs(self.client("z"))),
            sorted(["תחבורה", "a&b c", "z"]))
        self.assertEqual(self.client("old").folders(), ["sub"])

    def test_folder_with_other_files_is_refused(self):
        self.client("old").put_bytes("sub/x.fgb", b"x")
        self.client("old2").put_bytes("x", b"x")
        B.check_free(self.client("ol"))
        self.assertTrue(self.client("ol").is_empty())
        with self.assertRaises(B.CatalogError):
            B.Catalog.create(self.client("old"), self.srv.public_url, "o")
        self.assertEqual(self.rel("old"), {"sub/x.fgb"})

    def test_public_address_is_checked(self):
        bar = self.create()
        self.assertEqual(bar.public_problem(), "")
        bar.public_url += "/elsewhere"
        self.assertIn("HTTP 404", bar.public_problem())
        bar.public_url = "pub-x.r2.dev"
        self.assertIn("https://", bar.public_problem())
        bar.public_url = "http://127.0.0.1:1"      # cannot tell: not a refusal
        self.assertEqual(bar.public_problem(), "")

    def test_no_catalog_inside_a_catalog(self):
        B.Catalog.create(self.client("out"), self.srv.public_url, "o")
        for prefix, found in (("out", "out"), ("out/in/x", "out"),
                              ("outer", None), ("", None)):
            self.assertEqual(B.enclosing_catalog(self.client(prefix)), found)
        with self.assertRaises(B.CatalogError):
            B.Catalog.create(self.client("out/in"), self.srv.public_url, "i")

    def test_slower_publisher_does_not_win(self):
        """A got number 2 but reaches the stable URL after B published 3."""
        self.create().publish([self.prep("d1")])
        a, b = self.open(), self.open()
        original = a._make_latest

        def late(*args):
            if b is not None and not done:
                done.append(b.publish([self.prep("from b", "sb")]))
            return original(*args)
        done = []
        a._make_latest = late
        out = a.publish([self.prep("from a", "sa")])
        self.assertEqual(out["published"], [(LID, 2)])
        self.assertEqual(done[0]["published"], [(LID, 3)])
        bar = self.check_invariants()
        self.assertEqual(bar.layer(LID)["latest"], 3)
        self.assertEqual(self.get(bar, LID + ".fgb"), "from b")
        self.assertEqual(self.get(bar, LID + ".qml"), "<qgis>sb</qgis>")

    def test_newest_version_is_at_the_stable_url(self):
        """B has the higher number, but A wrote the stable URL after B did and
        its manifest before B did."""
        self.create().publish([self.prep("d1")])
        a, b = self.open(), self.open()
        from_a, from_b = self.prep("from a"), self.prep("from b")
        b_is_ready, a_is_done = threading.Event(), threading.Event()
        commit, make_latest, started = b._commit, a._make_latest, []

        def b_commit(change):
            b_is_ready.set()
            a_is_done.wait(20)
            return commit(change)

        def a_make_latest(*args):
            if not started:
                started.append(threading.Thread(
                    target=lambda: b.publish([from_b])))
                started[0].start()
                b_is_ready.wait(20)
            return make_latest(*args)
        b._commit, a._make_latest = b_commit, a_make_latest
        self.assertEqual(a.publish([from_a])["published"], [(LID, 2)])
        a_is_done.set()
        started[0].join()
        bar = self.check_invariants()
        self.assertEqual(bar.layer(LID)["latest"], 3)
        self.assertEqual(self.get(bar, LID + ".fgb"), "from b")

    def test_large_files_use_multipart(self):
        saved = (r2_client._SINGLE_PUT_LIMIT, r2_client._PART_SIZE,
                 r2_client._COPY_LIMIT, r2_client._COPY_PART_SIZE)
        (r2_client._SINGLE_PUT_LIMIT, r2_client._PART_SIZE,
         r2_client._COPY_LIMIT, r2_client._COPY_PART_SIZE) = \
            (1000, 1000, 1000, 700)
        try:
            data = bytes(range(256)) * 20
            bar = self.create()
            self.assertEqual(bar.publish([self.prep(data)])["errors"], [])
            k = B.version_keys(LID, ".fgb", 1)["data"]
            self.assertEqual(self.fetch(bar.url(k))[0], data)
            body, h = self.fetch(bar.url(LID + ".fgb"))
            self.assertEqual(body, data)
            self.assertEqual(h["Cache-Control"], "no-cache")
            path = self.prep(b"z" * 5000).data_path
            with self.assertRaises(r2_client.PreconditionFailed):
                bar.client.create_file(path, k)
            self.assertEqual(self.fetch(bar.url(k))[0], data)
            self.assertEqual(self.srv.store.uploads, {})
        finally:
            (r2_client._SINGLE_PUT_LIMIT, r2_client._PART_SIZE,
             r2_client._COPY_LIMIT, r2_client._COPY_PART_SIZE) = saved


class Pagination(Case):
    options = {"page_size": 3}

    def test_listing_crosses_pages(self):
        bar = self.create()
        bar.publish([self.prep(f"d{i}", name=f"שכבה {i}") for i in range(5)])
        self.assertEqual(len(bar.client.list_objects()), len(self.rel()))
        self.assertEqual(bar.audit(),
                         {"missing": [], "stray": [], "altered": []})


class RateLimit(Case):
    options = {"writes_per_second": 1}

    def test_429_is_retried(self):
        bar = self.create()
        out = bar.publish([self.prep("d1")])
        self.assertEqual(out["errors"], [])
        self.assertIn(429, [row[3] for row in self.srv.store.log])
        self.check_invariants()


if __name__ == "__main__":
    unittest.main(verbosity=1)
