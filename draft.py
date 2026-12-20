# -*- coding: utf-8 -*-
"""Changes to published barrels that wait for Publish.

Moving, renaming, renumbering and deleting only change the draft. `planned` is
the catalog as it will be, `wanted` is what Catalog.rearrange() has to do to
get there. Changes that cancel each other out leave nothing to do.

No Qt and no network in here.
"""

import copy

from .catalog import (
    Catalog, CatalogError, live_versions, ltr, rearranged, version,
)


class Draft:

    def __init__(self, opened):
        self.base = opened        # the catalog as it is on the server
        self.wanted = {}          # see catalog.rearranged()
        self.planned = opened     # a Catalog object to look at, not to change
        self._steps = []          # earlier states of `wanted`

    # ------------------------------------------------------------------ #
    #  what the user does; layer ids and numbers are those of `planned`
    # ------------------------------------------------------------------ #
    def move(self, moves):
        """{layer id: (group, name, file name)}"""
        wanted = dict(self.wanted)
        for layer_id, (group, name, file_name) in moves.items():
            origin, want = self._want(layer_id)
            want.update(id="/".join([*group, file_name]), name=name,
                        group=list(group))
            wanted[origin] = want
        return self._set(wanted)

    def renumber(self, layer_id, numbers, following=None):
        """{old: new}; following: the number of the next publish."""
        origin, want = self._want(layer_id)
        want["numbers"] = {first: numbers.get(now, now)
                           for first, now in want["numbers"].items()}
        want["next"] = following or want["next"]
        return self._set({**self.wanted, origin: want})

    def delete(self, chosen):
        """{layer id: numbers}"""
        wanted = dict(self.wanted)
        for layer_id, numbers in chosen.items():
            origin, want = self._want(layer_id)
            want["numbers"] = {first: now
                               for first, now in want["numbers"].items()
                               if now not in numbers}
            if not want["numbers"]:
                want = {**self._as_it_is(origin), "numbers": {}}
            wanted[origin] = want
        return self._set(wanted)

    def undo(self):
        if self._steps:
            self._plan(self._steps.pop())

    def clear(self):
        self._steps = []
        self._plan({})

    @property
    def pending(self):
        return bool(self.wanted)

    def rebase(self, opened):
        """The catalog was read again: put the same changes on it.

        Returns False if that is impossible, because someone else changed the
        same layers meanwhile. The waiting changes are dropped then.
        """
        same = self._unchanged(opened)
        self.base = opened
        if same:
            try:
                self._plan(self.wanted)
                return True
            except CatalogError:
                pass
        self.clear()
        return False

    def carry_out(self, opened, progress=None, is_canceled=None):
        """Do it on the server, on a catalog that was just read. Returns error
        texts, like Catalog.rearrange()."""
        if not self._unchanged(opened):     # would delete what is new there
            raise CatalogError(
                "Layers with waiting changes were changed on the server in "
                "the meantime. Nothing was published. Press Refresh and look "
                "at the catalog again.")
        return opened.rearrange(self.wanted, progress, is_canceled)

    # ------------------------------------------------------------------ #
    #  inside
    # ------------------------------------------------------------------ #
    def _unchanged(self, opened):
        """Do the layers of this draft still have the same versions?"""
        return all(live_versions(opened.layer(i) or {})
                   == live_versions(self.base.layer(i)) for i in self.wanted)

    def _as_it_is(self, origin):
        rec = self.base.layer(origin)
        return {"id": origin, "name": rec.get("name"),
                "group": list(rec.get("group") or []), "next": None,
                "numbers": {v["n"]: v["n"] for v in live_versions(rec)}}

    def _want(self, layer_id):
        """(id on the server, a copy of its plan) of a planned layer."""
        for origin, want in self.wanted.items():
            if want["numbers"] and want["id"] == layer_id:
                return origin, copy.deepcopy(want)
        return layer_id, self._as_it_is(layer_id)

    def _changes_something(self, origin, want):
        rec, now = self.base.layer(origin), self._as_it_is(origin)
        return want["id"] != origin or want["numbers"] != now["numbers"] \
            or want["next"] not in (None, rec.get("next"))

    def _plan(self, wanted):
        base = self.base
        planned = Catalog(base.client, base.public_url,
                          rearranged(base.manifest, wanted), base.etag)
        self.wanted, self.planned = wanted, planned

    def _set(self, wanted):
        """Returns whether anything changed. Raises CatalogError, and keeps
        the draft as it was, if this is not possible."""
        wanted = {origin: want for origin, want in wanted.items()
                  if self._changes_something(origin, want)}
        before = self.wanted
        if wanted == before:
            return False
        self._plan(wanted)
        self._steps = self._steps + [before] if wanted else []
        return True

    # ------------------------------------------------------------------ #
    #  for display
    # ------------------------------------------------------------------ #
    def origin(self, layer_id):
        return self._want(layer_id)[0]

    def note(self, layer_id, n=None):
        """What will change in this layer, or in one version of it."""
        origin, want = self._want(layer_id)
        if n is not None:
            first = next(f for f, now in want["numbers"].items() if now == n)
            return "" if first == n else f"was version {first}"
        rec, notes = self.base.layer(origin), []
        if origin != layer_id:
            notes.append(f"moved from {ltr(origin)}")
        if len(want["numbers"]) < len(live_versions(rec)):
            notes.append("versions deleted")
        if any(first != now for first, now in want["numbers"].items()):
            notes.append("versions renumbered")
        if want["next"] not in (None, rec.get("next")):
            notes.append("next version number")
        return ", ".join(notes)

    def deleted_layers(self):
        return [self.base.layer(origin)
                for origin, want in self.wanted.items() if not want["numbers"]]

    def deleted_versions(self, layer_id):
        origin, want = self._want(layer_id)
        return [v for v in live_versions(self.base.layer(origin))
                if v["n"] not in want["numbers"]]

    def summary(self):
        """(lines, kinds): every change in words, and which of "move",
        "number", "delete", "reuse" there are."""
        lines, kinds = [], set()
        for origin, want in self.wanted.items():
            rec, where = self.base.layer(origin), ltr(want["id"])
            live = [v["n"] for v in live_versions(rec)]
            if not want["numbers"]:
                kinds.add("delete")
                lines.append(
                    f"{ltr(origin)}: the whole layer is deleted, {len(live)} "
                    f"version{'' if len(live) == 1 else 's'}")
                continue
            if want["id"] != origin:
                kinds.add("move")
                lines.append(f"{ltr(origin)} → {where}")
            gone = [n for n in live if n not in want["numbers"]]
            if gone:
                kinds.add("delete")
                lines.append(f"{where}: version "
                             f"{', '.join(map(str, sorted(gone)))} is deleted"
                             if len(gone) == 1 else f"{where}: versions "
                             f"{', '.join(map(str, sorted(gone)))} are deleted")
            changed = [f"{n} → {want['numbers'][n]}" for n in live
                       if want["numbers"].get(n, n) != n]
            if changed:
                kinds.add("number")
                lines.append(f"{where}: version numbers {', '.join(changed)}")
            latest = max(want["numbers"], key=want["numbers"].get)
            if latest != rec["latest"]:
                lines.append(f"{where}: what is now version {latest} becomes "
                             "the latest")
            if want["next"] not in (None, rec.get("next")):
                planned = self.planned.layer(want["id"])
                lines.append(f"{where}: the next publish will be version "
                             f"{planned['next']}")
                if version(rec, planned["next"]) \
                        or planned["next"] < (rec.get("next") or 1):
                    kinds.add("reuse")
        return lines, kinds
