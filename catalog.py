# -*- coding: utf-8 -*-
"""Catalogs: versioned layer collections inside a bucket.

A bucket holds catalogs, one folder each. A catalog holds barrels: one layer
with all its versions. A barrel has a stable "latest" copy plus numbered
versions:

    <catalog>/_barrel/manifest.json                  lists everything below
    <catalog>/<folders>/<layer>.fgb                  latest (stable URL)
    <catalog>/<folders>/<layer>.qml / .qlr
    <catalog>/<folders>/_history/<layer>_v3.fgb      version 3
    <catalog>/<folders>/_history/<layer>_v3.qml / .qlr
    <catalog>/_connections.qlr / _connections.csv    derived, all latest layers

<folders> is the prefix the publisher typed, then the layer's groups.

A layer may have several styles. The .qml holds the default one (a QML cannot
hold more), the .qlr holds all of them, the manifest lists their names.

Rules the code below relies on:

* Publishing never reuses a version number, so a project pinned to a deleted
  version gets a 404 and never other data. Only rearrange(), a repair tool the
  user has to confirm, can give a number to other data.
* Creating the version's data object (If-None-Match: *) is what claims the
  number when publishing.
* The latest version is always the one with the highest number.
* The manifest is replaced with If-Match, so two publishers cannot silently
  overwrite each other. Fields this code does not know are kept.
* A file that the manifest lists is never overwritten with other data, and it
  is deleted only after the manifest stopped listing it. A crash can leave
  extra files behind, never a listed version without its file.

No Qt / QGIS imports: everything here runs in a worker thread and is unit
tested without QGIS.
"""

import copy
import csv
import hashlib
import io
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
# The only XML this module parses is QLR/QML that the plugin itself produced
# (or re-reads from its own bucket) — not attacker-controlled input.
import xml.etree.ElementTree as ET  # nosec B405
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from .r2_client import PreconditionFailed, guess_content_type

SCHEMA = 1
KIND = "r2-spatial-barrel"
MANIFEST_KEY = "_barrel/manifest.json"
HISTORY = "_history"
CONNECTIONS_QLR = "_connections.qlr"
CONNECTIONS_CSV = "_connections.csv"
RESERVED = (HISTORY, "_barrel")

KEEP = "keep"
REPLACE = "replace"

# Every address can get other content one day, versions included: rearrange().
NO_CACHE = "no-cache"

# Stands in for the layer's URL inside a prepared QLR until the key is known.
QLR_SOURCE = "@@R2_CATALOG_SOURCE@@"


class CatalogError(Exception):
    """A problem to show to the user as-is."""


class Cancelled(Exception):
    pass


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ltr(name):
    """A name to put inside an English message.

    Without the marks, a Hebrew name pulls the numbers next to it to its other
    side, so "X: version 2" can be misread.
    """
    return f"\u200e{name}\u200e"


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class PreparedLayer:
    """One converted layer, ready to publish. Plain data only."""

    def __init__(self, name, group, kind, fmt, data_path, styles, qlr="",
                 stats=None, own_style=True, retention=None):
        self.name = name              # display name
        self.group = list(group)      # folder names, already sanitised
        self.kind = kind              # 'vector' | 'raster'
        self.fmt = fmt                # 'fgb' | 'parquet' | 'cog'
        self.data_path = data_path    # local converted file
        # styles: [(name, QML bytes)], the default one first
        self.style = styles[0][1]
        self.style_info = {
            "styles": [title for title, _qml in styles],
            "styles_sha256": sha256_bytes(json.dumps(
                [(title, sha256_bytes(qml)) for title, qml in styles]
            ).encode("ascii")),
        }
        self.qlr = qlr or ""          # QLR text with QLR_SOURCE as datasource
        self.stats = stats or {}      # features / geometry / crs / bbox
        # False = nobody chose this style (a file added without one). It is
        # used for the first version only, then the published style is kept.
        self.own_style = own_style
        # KEEP / REPLACE for this layer, "" = the catalog's default,
        # None = whatever the barrel already has.
        self.retention = retention
        self.file_name = os.path.splitext(os.path.basename(data_path))[0]
        self.ext = os.path.splitext(data_path)[1].lower()

    @property
    def layer_id(self):
        return "/".join(self.group + [self.file_name])


def latest_keys(layer_id, ext):
    return {"data": layer_id + ext, "style": layer_id + ".qml",
            "qlr": layer_id + ".qlr"}


def version_keys(layer_id, ext, n):
    folder, _, name = layer_id.rpartition("/")
    base = f"{folder}/{HISTORY}/{name}_v{n}" if folder \
        else f"{HISTORY}/{name}_v{n}"
    return {"data": base + ext, "style": base + ".qml", "qlr": base + ".qlr"}


def enclosing_catalog(client):
    """Root ("" or "a/b") of the catalog this location is in, or None."""
    c = copy.copy(client)
    parts = client.prefix.split("/") if client.prefix else []
    for depth in range(len(parts), -1, -1):
        c.prefix = "/".join(parts[:depth])
        if c.head(MANIFEST_KEY) is not None:
            return c.prefix
    return None


def find_catalogs(client):
    """Names of the catalogs (top-level folders) in the client's bucket."""
    c = copy.copy(client)
    c.prefix = ""
    folders = c.folders()
    with ThreadPoolExecutor(8) as pool:
        found = list(pool.map(
            lambda f: c.head(f"{f}/{MANIFEST_KEY}") is not None, folders))
    return [f for f, yes in zip(folders, found) if yes]


def check_free(client):
    """Raise CatalogError if no catalog can be created in this folder."""
    outer = enclosing_catalog(client)
    if outer is not None:
        raise CatalogError(
            f"There is already a catalog at '{outer or '(bucket root)'}', and "
            "a catalog cannot be placed inside another one.")
    if not client.is_empty():
        raise CatalogError(
            f"The folder {ltr(client.prefix)} in this bucket already holds "
            "other files, so it cannot become a catalog. Those files were not "
            "touched. Choose another catalog name.")


def live_versions(rec):
    """Versions that still exist, newest first."""
    return sorted((v for v in rec.get("versions", []) if not v.get("deleted")),
                  key=lambda v: v["n"], reverse=True)


def version(rec, n):
    for v in rec.get("versions", []):
        if v["n"] == n:
            return v
    return None


def retention_of(rec, default, chosen=None):
    """KEEP or REPLACE for one layer; `chosen` as in PreparedLayer."""
    own = (rec or {}).get("retention") if chosen is None else chosen
    return own or default


def retired_by_publish(rec, retention):
    """The version number a new publish would delete, or None."""
    return rec.get("latest") if rec and retention == REPLACE else None


def reorder(numbers, dragged, position):
    """Versions were dragged to another place in the list: their new numbers.

    The numbers stay where they are and the versions move between them.
    numbers: the list as shown, newest first. position: 0 = above the first.
    Returns {old number: new number} of the versions that change.
    """
    taken = [n for n in numbers if n in dragged]
    rest = [n for n in numbers if n not in dragged]
    at = sum(1 for n in numbers[:position] if n not in dragged)
    order = rest[:at] + taken + rest[at:]
    return {old: new for old, new in zip(order, numbers) if old != new}


def rearranged(manifest, wanted):
    """A copy of the manifest in which barrels were moved, renamed, renumbered
    or deleted. Raises CatalogError if that is impossible.

    wanted: {layer id: {"id", "name", "group": its place afterwards,
                        "numbers": {old: new} of the versions that stay,
                        "next": number of the next publish, None = automatic}}

    No versions left means that the layer is deleted. The old place of a moved
    or deleted layer keeps a record of its used numbers and of where it went.
    """
    m = json.loads(json.dumps(manifest))
    old = {rec["id"]: rec for rec in m.get("layers", [])}
    moved = {origin: w["id"] for origin, w in wanted.items() if w["numbers"]}
    for origin, w in wanted.items():
        if not old.get(origin, {}).get("latest"):
            raise CatalogError(f"{ltr(origin)} is not in the catalog.")
        if not w["numbers"]:
            continue
        numbers = list(w["numbers"].values())
        if len(set(numbers)) < len(numbers) or min(numbers) < 1:
            raise CatalogError("Every version needs a number of its own.")
        for part in w["id"].split("/"):
            if part in RESERVED:
                raise CatalogError(f"'{part}' is a reserved name.")
        if list(moved.values()).count(w["id"]) > 1 or (
                w["id"] not in wanted
                and old.get(w["id"], {}).get("latest")):
            raise CatalogError(f"There is already a layer at {ltr(w['id'])}. "
                              "Choose another name or folder.")

    out = []
    for rec in m.get("layers", []):
        origin, w = rec["id"], wanted.get(rec["id"])
        if w is None:
            if rec.get("moved_to") in moved:
                rec["moved_to"] = moved[rec["moved_to"]]
            if origin not in moved.values():   # else a layer comes back here
                out.append(rec)
            continue
        ext = os.path.splitext(rec["files"]["data"])[1]
        live = live_versions(rec)
        stones = [v for v in rec["versions"] if v.get("deleted")]
        stays = w["id"] == origin and bool(w["numbers"])
        if w["numbers"]:
            entries = [v if stays and n == v["n"] else
                       {**v, "n": n, "files": version_keys(w["id"], ext, n)}
                       for v in live for n in [w["numbers"].get(v["n"])] if n]
            used = {v["n"] for v in entries}
            following = max(w["next"] or rec.get("next") or 1, max(used) + 1)
            if stays:
                entries += [v for v in stones + [_stone(v) for v in live]
                            if v["n"] not in used and v["n"] < following]
            elif w["id"] in old:
                following = max(following, old[w["id"]].get("next") or 1)
            out.append({**rec, "id": w["id"], "name": w["name"],
                        "group": list(w["group"]),
                        "files": latest_keys(w["id"], ext),
                        "latest": max(used), "next": following,
                        "versions": sorted(entries, key=lambda v: v["n"])})
            out[-1].pop("moved_to", None)
        if not stays and origin not in moved.values():
            rest = {**rec, "latest": None,
                    "versions": sorted(stones + [_stone(v) for v in live],
                                       key=lambda v: v["n"])}
            rest.pop("retention", None)
            rest.pop("moved_to", None)
            if w["numbers"]:
                rest["moved_to"] = w["id"]
            out.append(rest)
    m["layers"] = out
    return m


def _stone(v):
    """What is left in the manifest of a version that is gone."""
    return {"n": v["n"], "published": v.get("published"), "deleted": _now(),
            "files": v["files"]}


def listed_keys(manifest):
    """Every file that the manifest says exists."""
    out = set()
    for rec in manifest.get("layers", []):
        for v in live_versions(rec):
            out.update(v["files"].values())
        if rec.get("latest"):
            out.update(rec["files"].values())
    return out


def rename_in_qlr(qlr, name):
    """The QLR of a layer, with another layer name in it."""
    if not qlr:
        return qlr
    root = ET.fromstring(qlr)  # nosec B314 - our own QLR, not untrusted input
    for el in root.iter("layer-tree-layer"):
        el.set("name", name)
    for el in root.iter("layername"):
        el.text = name
    return ET.tostring(root, encoding="unicode")


class Catalog:
    """An open catalog. `client` is an R2Client already set to its prefix."""

    make_qlr = True     # keep one QLR with all the layers in the catalog

    def __init__(self, client, public_url, manifest, etag, log=None):
        self.client = client
        self.public_url = (public_url or "").rstrip("/")
        self.manifest = manifest
        self.etag = etag
        self._log = log or (lambda text: None)

    # ------------------------------------------------------------------ #
    #  open / create
    # ------------------------------------------------------------------ #
    @staticmethod
    def _parse(raw):
        try:
            m = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise CatalogError(f"The catalog manifest is not valid JSON: {exc}")
        if not isinstance(m, dict) or m.get("kind") != KIND:
            raise CatalogError("The manifest at this address is not a catalog.")
        if int(m.get("schema") or 0) > SCHEMA:
            raise CatalogError(
                "This catalog was written by a newer version of the plugin. "
                "Update Cloud Storage Sync before changing it.")
        return m

    @classmethod
    def open(cls, client, public_url, log=None):
        """Open the catalog at the client's prefix, or return None."""
        raw, etag = client.get_bytes(MANIFEST_KEY)
        if raw is None:
            return None
        return cls(client, public_url, cls._parse(raw), etag, log)

    @classmethod
    def create(cls, client, public_url, name, description="", retention=KEEP,
               log=None):
        """Create an empty catalog. Refuses a folder that already has files."""
        check_free(client)
        manifest = {
            "schema": SCHEMA, "kind": KIND, "name": name,
            "description": description, "retention": retention,
            "created": _now(), "updated": _now(), "layers": [],
        }
        try:
            etag = client.put_bytes(
                MANIFEST_KEY, cls._dump(manifest),
                guess_content_type(MANIFEST_KEY), NO_CACHE, if_none_match=True)
        except PreconditionFailed:
            raise CatalogError("A catalog already exists at this location.")
        return cls(client, public_url, manifest, etag, log)

    # ------------------------------------------------------------------ #
    #  manifest
    # ------------------------------------------------------------------ #
    @staticmethod
    def _dump(manifest):
        return json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8")

    def layer(self, layer_id, manifest=None):
        for rec in (manifest or self.manifest).get("layers", []):
            if rec.get("id") == layer_id:
                return rec
        return None

    def layers(self):
        """Layers that currently have a latest version."""
        return [r for r in self.manifest.get("layers", []) if r.get("latest")]

    @property
    def retention(self):
        return REPLACE if self.manifest.get("retention") == REPLACE else KEEP

    def _commit(self, change):
        """Apply change(manifest) and write it, re-reading if it moved.

        `change` may run more than once, on a fresher manifest each time, so it
        must be idempotent. Returns whether someone else wrote in between.
        """
        for attempt in range(5):
            draft = json.loads(json.dumps(self.manifest))
            change(draft)
            draft["updated"] = _now()
            try:
                self.etag = self.client.put_bytes(
                    MANIFEST_KEY, self._dump(draft),
                    guess_content_type(MANIFEST_KEY), NO_CACHE,
                    if_match=self.etag)
                self.manifest = draft
                return attempt > 0
            except PreconditionFailed:
                self._log("  Manifest changed on the server — merging.")
                raw, etag = self.client.get_bytes(MANIFEST_KEY)
                if raw is None:
                    raise CatalogError("The catalog manifest was deleted.")
                self.manifest, self.etag = self._parse(raw), etag
                if self.manifest == draft:
                    return True   # it was written, only the answer got lost
        raise CatalogError("The manifest keeps changing on the server. "
                          "Nobody else should publish at the same time.")

    def new_details(self, details):
        """Those of {name, description, retention} that are not stored yet."""
        return {k: v for k, v in (details or {}).items()
                if v != self.manifest.get(k)}

    def update_details(self, details):
        """Change what publish() calls details, without publishing."""
        details = self.new_details(details)
        if details:
            self._commit(lambda m: m.update(details))
        if details or self._qlr_misplaced():
            self._write_connections()

    # ------------------------------------------------------------------ #
    #  publish
    # ------------------------------------------------------------------ #
    def check_publishable(self, prepared):
        """Raise CatalogError if this layer cannot go into the catalog."""
        bad = [g for g in prepared.group if g in RESERVED]
        if bad:
            raise CatalogError(f"'{bad[0]}' is a reserved folder name.")
        rec = self.layer(prepared.layer_id)
        if rec is None or not rec.get("latest"):
            return rec      # nothing is left of it: any format will do
        if rec.get("kind") != prepared.kind or rec.get("format") != prepared.fmt:
            raise CatalogError(
                f"the layer is stored as {rec.get('kind')} / "
                f"{rec.get('format')}; its format is fixed. Publish it under "
                "another name to change it.")
        return rec

    def publish(self, layers, details=None, progress=None, is_canceled=None):
        """Publish prepared layers as one update.

        details: the catalog's own name / description / retention to store.
        Returns {published, restyled, unchanged, errors, deleted}. If cancelled
        before the new versions go live, nothing in the catalog changes.
        """
        details = self.new_details(details)
        retention = details.get("retention") or self.retention
        progress = progress or (lambda done, text: None)
        cancelled = is_canceled or (lambda: False)
        out = {"published": [], "restyled": [], "unchanged": [],
               "errors": [], "deleted": []}
        plan = []      # (prepared, n, version entry)
        restyle = []   # (prepared, n)
        policy = []    # prepared layers that were accepted
        total = max(len(layers), 1)
        seen = set()

        # 1. Upload every new version. Invisible until the manifest lists it.
        for i, p in enumerate(layers):
            if cancelled():
                self._discard(plan)
                raise Cancelled()
            progress(i / total * 0.8, f"Uploading ({i + 1}/{len(layers)}): "
                                      f"{p.name}")
            try:
                if p.layer_id in seen:
                    raise CatalogError("another layer in this run has the same "
                                      "folder and name.")
                seen.add(p.layer_id)
                rec = self.check_publishable(p)
                policy.append(p)
                cur = version(rec, rec["latest"]) \
                    if rec and rec.get("latest") else None
                if cur and not p.own_style:
                    self._adopt_style(p, cur)
                data_sha = sha256_file(p.data_path)
                if cur and cur.get("sha256") == data_sha:
                    if cur.get("styles_sha256") \
                            == p.style_info["styles_sha256"]:
                        out["unchanged"].append(p.layer_id)
                        self._log(f"  [=] unchanged: {ltr(p.layer_id)} "
                                  f"(v{cur['n']})")
                    else:
                        restyle.append((p, cur["n"]))
                    continue
                gone = [f for f in (cur or {}).get("fields") or []
                        if f not in (p.stats.get("fields") or [])]
                if gone:
                    self._log(f"  [!] {ltr(p.layer_id)}: fields that existed in "
                              f"v{cur['n']} are missing now: "
                              + ", ".join(gone))
                n = self._upload_version(p, rec, data_sha, cancelled)
                entry = {"n": n, "published": _now(),
                         "bytes": os.path.getsize(p.data_path),
                         "sha256": data_sha, **p.style_info,
                         "files": version_keys(p.layer_id, p.ext, n)}
                entry.update(p.stats)
                plan.append((p, n, entry))
                self._log(f"  [^] uploaded: {ltr(p.layer_id)} v{n}")
            except Cancelled:
                self._discard(plan)
                raise
            except Exception as exc:
                out["errors"].append(f"{ltr(p.layer_id)}: {exc}")
                self._log(f"  [X] {ltr(p.layer_id)}: {exc}")

        # 2. Point the stable URLs at the new content.
        progress(0.82, "Updating the latest copies...")
        live = []
        for p, n, entry in plan:
            try:
                self._make_latest(p.layer_id, p.ext, entry, p.style, p.qlr)
                live.append((p, n, entry))
            except Exception as exc:
                out["errors"].append(f"{ltr(p.layer_id)}: {exc}")
                self._log(f"  [X] {ltr(p.layer_id)}: {exc}")
        for p, n in restyle:
            self._put_sidecars(version_keys(p.layer_id, p.ext, n), p.style,
                               p.qlr, NO_CACHE)
            self._put_sidecars(latest_keys(p.layer_id, p.ext), p.style,
                               p.qlr, NO_CACHE)
            out["restyled"].append(p.layer_id)
            self._log(f"  [~] new style: {ltr(p.layer_id)} (v{n})")

        # 3. Make it official.
        retired = []

        def change(m):
            del retired[:]
            for p, n, entry in live:
                rec = self.layer(p.layer_id, m)
                if rec is None:
                    rec = {"id": p.layer_id, "name": p.name, "group": p.group,
                           "latest": None, "next": 1, "versions": []}
                    m.setdefault("layers", []).append(rec)
                previous = rec.get("latest")
                if not previous:      # new, or coming back after a deletion
                    rec.update(kind=p.kind, format=p.fmt,
                               files=latest_keys(p.layer_id, p.ext))
                    rec.pop("moved_to", None)
                if (version(rec, n) or {"deleted": True}).get("deleted"):
                    rec["versions"] = [v for v in rec["versions"]
                                       if v["n"] != n] + [entry]
                rec["name"] = p.name
                rec["latest"] = max(n, previous or 0)
                rec["next"] = max(rec.get("next") or 1, n + 1)
                if previous and previous != n and REPLACE == \
                        retention_of(rec, retention, p.retention):
                    retired.append(self._tombstone(rec, min(previous, n)))
            for p, n in restyle:
                v = version(self.layer(p.layer_id, m) or {}, n)
                if v:
                    v.update(p.style_info, restyled=_now())
            m.update(details)
            for p in policy:
                rec = self.layer(p.layer_id, m)
                if rec and p.retention:
                    rec["retention"] = p.retention
                elif rec and p.retention == "":
                    rec.pop("retention", None)

        changed = live or restyle or details or any(
            p.retention not in (None, (self.layer(p.layer_id) or {})
                                .get("retention", "")) for p in policy)
        if changed:
            progress(0.88, "Writing the manifest...")
            merged = self._commit(change)
            out["published"] = [(p.layer_id, n) for p, n, _e in live]
            if merged:
                self._settle([p.layer_id for p, _n, _e in live])

            # 4. Only now remove what the manifest no longer lists.
            progress(0.92, "Removing replaced versions...")
            for layer_id, n, keys in retired:
                self._delete(keys, out["errors"])
                out["deleted"].append((layer_id, n))
                self._log(f"  [-] deleted: {ltr(layer_id)} v{n}")

        try:
            if changed or self._qlr_misplaced():
                progress(0.95, "Updating the connection files...")
                self._write_connections()
        except Exception as exc:
            out["errors"].append(f"connection files: {exc}")
        progress(1.0, "Done.")
        return out

    def _upload_version(self, p, rec, data_sha, cancelled):
        """Create the version's files under a fresh number; returns it."""
        n = (rec or {}).get("next") or 1
        while True:
            keys = version_keys(p.layer_id, p.ext, n)
            try:
                if self.client.head(keys["data"]) is not None:
                    raise PreconditionFailed(keys["data"])
                if not self.client.create_file(
                        p.data_path, keys["data"],
                        guess_content_type(p.data_path), NO_CACHE,
                        {"sha256": data_sha}, cancelled):
                    raise Cancelled()
                break
            except PreconditionFailed:
                # Left by an interrupted run (same content: finish that run),
                # or someone else's (take the next number, never overwrite).
                found = self.client.head(keys["data"]) or {"metadata": {}}
                if found["metadata"].get("sha256") == data_sha:
                    self._log(f"  Resuming an interrupted upload of v{n}.")
                    break
                self._log(f"  v{n} is already taken on the server, "
                          f"using v{n + 1}.")
                n += 1
        # The number is ours now, so plain writes are enough.
        self._put_sidecars(keys, p.style, p.qlr, NO_CACHE)
        return n

    def _put_sidecars(self, keys, style, qlr, cache):
        if style:
            self.client.put_bytes(keys["style"], style,
                                  guess_content_type(keys["style"]), cache)
        if qlr:
            url = "/vsicurl/" + self.url(keys["data"])
            self.client.put_bytes(
                keys["qlr"], qlr.replace(QLR_SOURCE, url).encode("utf-8"),
                guess_content_type(keys["qlr"]), cache,
                _attachment(os.path.basename(keys["qlr"])))

    def _make_latest(self, layer_id, ext, entry, style, qlr):
        keys = latest_keys(layer_id, ext)
        self.client.copy(entry["files"]["data"], keys["data"],
                         guess_content_type(keys["data"]), NO_CACHE,
                         {"sha256": entry["sha256"], "version": str(entry["n"])})
        self._put_sidecars(keys, style, qlr, NO_CACHE)

    def _stored_style(self, entry):
        """(QML bytes, QLR text with QLR_SOURCE) of a published version."""
        style, _etag = self.client.get_bytes(entry["files"]["style"])
        qlr, _etag = self.client.get_bytes(entry["files"]["qlr"])
        # By the end of the address only: the public URL may have changed.
        key = urllib.parse.quote(
            self.client.full_key(entry["files"]["data"]), safe="/")
        return style or b"", re.sub(
            r"/vsicurl/https?://[^\s\"'<>|]*?/" + re.escape(key), QLR_SOURCE,
            (qlr or b"").decode("utf-8"))

    def _adopt_style(self, p, entry):
        style, qlr = self._stored_style(entry)
        if style:
            p.style, p.qlr = style, qlr or p.qlr
            p.style_info = {k: entry.get(k) for k in p.style_info}

    def _promote(self, rec, target):
        """Make an existing version the content of the stable URLs."""
        self._make_latest(rec["id"], os.path.splitext(rec["files"]["data"])[1],
                          target, *self._stored_style(target))

    def _discard(self, plan):
        """Cancelled: drop uploads no manifest refers to."""
        keys = [k for _p, _n, e in plan for k in e["files"].values()]
        if keys:
            self._delete(keys, [])

    # ------------------------------------------------------------------ #
    #  move, rename, renumber, delete
    # ------------------------------------------------------------------ #
    @staticmethod
    def _tombstone(rec, n):
        """Mark version n deleted; returns (layer_id, n, keys to delete)."""
        v = version(rec, n)
        rec["versions"][rec["versions"].index(v)] = _stone(v)
        return rec["id"], n, list(v["files"].values())

    def _delete(self, rel_keys, errors):
        try:
            self.client.delete_keys(
                [self.client.full_key(k) for k in rel_keys])
        except Exception as exc:
            errors.append(f"delete: {exc}")
            self._log(f"  [X] delete failed: {exc}")

    def _settle(self, layer_ids):
        """Someone else published at the same time, and may have written to the
        stable URLs after us: let them serve the latest versions. The others do
        the same, so look again until nothing moved meanwhile."""
        for _attempt in range(5):
            latest = {}
            for layer_id in layer_ids:
                rec = self.layer(layer_id)
                if rec and rec.get("latest"):
                    self._promote(rec, version(rec, rec["latest"]))
                    latest[layer_id] = rec["latest"]
            raw, etag = self.client.get_bytes(MANIFEST_KEY)
            self.manifest, self.etag = self._parse(raw), etag
            if all((self.layer(i) or {}).get("latest") == n
                   for i, n in latest.items()):
                return

    def _live(self, layer_id):
        rec = self.layer(layer_id)
        if rec is None or not rec.get("latest"):
            raise CatalogError(f"{ltr(layer_id)} is not in the catalog.")
        return rec

    def _same(self, rec, manifest):
        """The record in a fresher manifest, if its versions did not change."""
        now = self.layer(rec["id"], manifest)
        if now is None or live_versions(now) != live_versions(rec):
            raise CatalogError(f"{ltr(rec['id'])} was changed by someone else "
                              "at the same time. Please try again.")
        return now

    def _undo(self, written, layer_ids=()):
        """After a failure: make the bucket match the manifest again.

        The manifest is read again, because a write may have succeeded even
        though its answer never arrived. What cannot be undone now is only
        extra files, and the next "Check server" finds them.
        """
        try:
            raw, _etag = self.client.get_bytes(MANIFEST_KEY)
            m = self._parse(raw)
            listed = listed_keys(m)
            self._delete([k for k in written if k not in listed], [])
            for layer_id in layer_ids:
                rec = self.layer(layer_id, m)
                if rec and rec.get("latest"):
                    self._promote(rec, version(rec, rec["latest"]))
        except Exception as exc:
            self._log(f"  [!] could not clean up: {exc}")

    def _finish(self, obsolete):
        """After the manifest is written. Returns error texts."""
        errors = []
        self._delete(sorted(set(obsolete) - listed_keys(self.manifest)), errors)
        try:
            self._write_connections()
        except Exception as exc:
            errors.append(f"connection files: {exc}")
        return errors

    def _copy_version(self, entry, keys, n, written, name=None):
        """Copy a version's files to `keys`; returns its entry as version n."""
        written += keys.values()
        try:
            self.client.copy(entry["files"]["data"], keys["data"],
                             guess_content_type(keys["data"]), NO_CACHE,
                             {"sha256": entry["sha256"]})
        except FileNotFoundError:
            raise CatalogError(f"{ltr(entry['files']['data'])} is missing on "
                               "the server. Delete that version first.")
        style, qlr = self._stored_style(entry)
        self._put_sidecars(
            keys, style, rename_in_qlr(qlr, name) if name else qlr, NO_CACHE)
        return {**entry, "n": n, "files": keys}

    def rearrange(self, wanted, progress=None, is_canceled=None):
        """Move, rename, renumber and delete, all at once. See rearranged().

        One write of the manifest makes everything official, so either all of
        it happens or, if this fails or is cancelled, nothing. Returns error
        texts about what could not be cleaned up afterwards.
        """
        tell = progress or (lambda done, text: None)
        if not wanted:
            return []
        before = {origin: self._live(origin) for origin in wanted}
        after = rearranged(self.manifest, wanted)
        listed = listed_keys(self.manifest)
        jobs = []       # (entry now, entry afterwards, new layer name or None)
        for origin, want in wanted.items():
            new = self.layer(want["id"], after) if want["numbers"] else None
            for v in live_versions(before[origin]):
                if v["n"] not in want["numbers"]:
                    continue
                goal = version(new, want["numbers"][v["n"]])
                if goal["files"] != v["files"]:
                    jobs.append((v, goal, want["name"]
                                 if want["id"] != origin else None))
        # Where a file that is still listed is in the way (versions that trade
        # numbers), the new one waits under a temporary name.
        token = secrets.token_hex(3)
        waiting = {
            goal["files"]["data"]: {
                part: f"_{token}".join(os.path.splitext(key))
                for part, key in goal["files"].items()}
            for _v, goal, _name in jobs if goal["files"]["data"] in listed}
        written, copies = [], {}       # copies: final data key -> entry

        def change(m):
            for rec in before.values():
                self._same(rec, m)
            new = rearranged(m, wanted)
            for rec in new["layers"]:
                for v in live_versions(rec):
                    v["files"] = waiting.get(v["files"]["data"], v["files"])
            m.clear()
            m.update(new)

        try:
            for i, (v, goal, name) in enumerate(jobs):
                if is_canceled and is_canceled():
                    raise Cancelled()
                tell(i / len(jobs) * 0.7,
                     f"Changing the catalog ({i + 1}/{len(jobs)})")
                key = goal["files"]["data"]
                copies[key] = self._copy_version(
                    v, waiting.get(key, goal["files"]), goal["n"], written,
                    name)
            for origin, want in wanted.items():
                if not want["numbers"]:
                    continue
                new = self.layer(want["id"], after)
                top = version(new, new["latest"])
                if want["id"] != origin or top["files"]["data"] in copies \
                        or top["n"] != before[origin]["latest"]:
                    written += new["files"].values()
                    self._promote(new, copies.get(top["files"]["data"], top))
            tell(0.75, "Writing the manifest...")
            self._commit(change)
        except Exception:
            self._undo(written, {*wanted, *(w["id"] for w in wanted.values())})
            raise

        errors = []
        if waiting:
            final = {goal["files"]["data"]: goal["files"]
                     for _v, goal, _name in jobs}

            def settle(m):
                for rec in m["layers"]:
                    for v in live_versions(rec):
                        for key, files in waiting.items():
                            if v["files"] == files:
                                v["files"] = final[key]

            tell(0.8, "Giving the files their final names...")
            try:
                for key in waiting:
                    self._copy_version(copies[key], final[key],
                                       copies[key]["n"], written)
                self._commit(settle)
            except Exception as exc:      # valid as it is, only odd names
                errors.append(f"some files kept temporary names: {exc}")
        tell(0.9, "Removing the old files...")
        return errors + self._finish(
            written + [key for rec in before.values()
                       for holder in (rec, *live_versions(rec))
                       for key in holder["files"].values()])

    # ------------------------------------------------------------------ #
    #  derived files: everything in them comes from the manifest
    # ------------------------------------------------------------------ #
    def url(self, rel_key):
        return (self.public_url + "/"
                + urllib.parse.quote(self.client.full_key(rel_key), safe="/"))

    def public_problem(self):
        """Why readers cannot reach this catalog, or "" if they can.

        The public address is written into every QLR, so a wrong one has to be
        noticed before publishing. Only a clear refusal counts: if the check
        itself cannot run (proxy, no internet) it says nothing.
        """
        url = self.url(MANIFEST_KEY)
        if not url.startswith(("http://", "https://")):
            return "it does not start with https://"
        req = urllib.request.Request(url, headers={
            "Range": "bytes=0-0", "User-Agent": "cloud-storage-sync/1.0"})
        try:
            # Scheme restricted to http/https just above.
            with urllib.request.urlopen(req, timeout=15):  # nosec B310
                return ""
        except urllib.error.HTTPError as exc:
            return f"HTTP {exc.code} for {url}"
        except Exception as exc:
            self._log(f"  The public address could not be checked: {exc}")
            return ""

    def _qlr_misplaced(self):
        """There is no QLR but there should be one, or the other way round."""
        return self.make_qlr \
            != (self.client.head(CONNECTIONS_QLR) is not None)

    def _write_connections(self):
        if self.make_qlr:
            with ThreadPoolExecutor(8) as pool:
                found = list(pool.map(
                    lambda rec: self.client.get_bytes(rec["files"]["qlr"])[0],
                    self.layers()))
            parts = [(rec.get("group") or [], raw)
                     for rec, raw in zip(self.layers(), found) if raw]
            self.client.put_bytes(
                CONNECTIONS_QLR, combine_qlrs(parts),
                guess_content_type(CONNECTIONS_QLR), NO_CACHE,
                _attachment(f"{self.manifest.get('name') or 'catalog'}.qlr"))
        else:     # an old one would keep pointing at moved or deleted layers
            self.client.delete_keys([self.client.full_key(CONNECTIONS_QLR)])

        buf = io.StringIO(newline="")
        w = csv.writer(buf)
        w.writerow(["layer_name", "type", "group_path", "version", "published",
                    "server_url", "vsicurl"])
        for rec in self.layers():
            v = version(rec, rec["latest"]) or {}
            url = self.url(rec["files"]["data"])
            w.writerow([rec.get("name"), rec.get("kind"),
                        "/".join(rec.get("group") or []), rec["latest"],
                        v.get("published"), url, "/vsicurl/" + url])
        self.client.put_bytes(
            CONNECTIONS_CSV, buf.getvalue().encode("utf-8-sig"),
            guess_content_type(CONNECTIONS_CSV), NO_CACHE)

    # ------------------------------------------------------------------ #
    #  audit: what changed behind the manifest's back
    # ------------------------------------------------------------------ #
    def audit(self):
        """Compare the manifest with the bucket.

        Returns {missing, stray, altered} — lists of relative keys:
          missing  listed in the manifest, not in the bucket
          stray    version files the manifest does not list (leftovers)
          altered  listed files whose size differs from what was published
        """
        prefix = self.client.full_key("")
        found = {o["key"][len(prefix):]: o["size"]
                 for o in self.client.list_objects()}
        expected, sizes = listed_keys(self.manifest), {}
        for rec in self.manifest.get("layers", []):
            for v in live_versions(rec):
                sizes[v["files"]["data"]] = v.get("bytes")
                if v["n"] == rec.get("latest"):
                    sizes[rec["files"]["data"]] = v.get("bytes")
        return {
            "missing": sorted(expected - set(found)),
            "stray": sorted(k for k in found
                            if HISTORY in k.split("/")[:-1]
                            and k not in expected),
            "altered": sorted(k for k, size in sizes.items()
                              if size is not None and k in found
                              and found[k] != size),
        }

    def delete_strays(self):
        stray = self.audit()["stray"]
        errors = []
        if stray:
            self._delete(stray, errors)
        return stray, errors


def _attachment(filename):
    """Content-Disposition that keeps a non-ASCII file name."""
    plain = filename.encode("ascii", "ignore").decode().replace('"', "").strip()
    if not plain or plain.startswith("."):
        plain = "layers" + os.path.splitext(filename)[1]
    return (f'attachment; filename="{plain}"; '
            f"filename*=UTF-8''{urllib.parse.quote(filename, safe='')}")


def combine_qlrs(parts):
    """Merge single-layer QLRs into one. parts: [(group path, qlr bytes)]."""
    root = ET.Element("qlr")
    tree = ET.SubElement(root, "layer-tree-group",
                         {"name": "", "expanded": "1", "checked": "Qt::Checked"})
    maplayers = ET.SubElement(root, "maplayers")
    groups = {(): tree}
    for path, raw in parts:
        doc = ET.fromstring(raw)  # nosec B314 - our own QLR parts, not untrusted
        node = groups[()]
        for depth in range(1, len(path) + 1):
            key = tuple(path[:depth])
            if key not in groups:
                groups[key] = ET.SubElement(
                    node, "layer-tree-group",
                    {"name": path[depth - 1], "expanded": "1",
                     "checked": "Qt::Checked"})
            node = groups[key]
        for el in doc.iter("layer-tree-layer"):
            node.append(el)
        for el in doc.iter("maplayer"):
            maplayers.append(el)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
