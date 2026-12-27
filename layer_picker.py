# -*- coding: utf-8 -*-
"""The "Layers to catalog" table: what to publish, and how, per layer.

Every row follows the defaults until the user gives it its own choice. A layer
that is already in the catalog keeps the format of its first version, and its
versioning choice is remembered in the catalog.
"""

import os
from contextlib import contextmanager

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QBrush, QColor, QCursor
from qgis.PyQt.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QGroupBox, QHBoxLayout,
    QHeaderView, QMenu, QMessageBox, QPushButton, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout,
)
from qgis.core import (
    QgsCoordinateReferenceSystem, QgsLayerTreeGroup, QgsLayerTreeLayer,
    QgsMapLayer, QgsProject,
)
from qgis.gui import QgsProjectionSelectionDialog

from . import layer_collector
from .catalog import KEEP, REPLACE, ltr
from .layer_collector import sanitize_name
from .urls_dialog import AddUrlsDialog

FORMATS = {"fgb": "FlatGeobuf", "parquet": "GeoParquet",
           "geojson": "GeoJSON (interop)", "csv": "CSV (table only)",
           "cog": "GeoTIFF"}
VERSIONING = {KEEP: "Manage versions", REPLACE: "Delete previous"}

_LAYER, _FORMAT, _CRS, _VERSIONING, _STATUS = range(5)
_ON, _OFF = Qt.CheckState.Checked, Qt.CheckState.Unchecked
_GREY, _AMBER = QColor("#777777"), QColor("#a05a00")


class _Row(QTreeWidgetItem):
    """A layer, or an added file / folder / URL."""

    def __init__(self, parent, text, key, kind, place=None, crs="",
                 remote=False):
        super().__init__(parent, [text])
        self.key = key          # layer id, or the added source itself
        self.kind = kind        # 'vector' | 'raster' | 'mixed'
        self.place = place      # [groups..., name] in the project, if known
        self.crs = crs          # the layer's own CRS; None = no geometry
        self.remote = remote
        self.setFlags(self.flags() | Qt.ItemFlag.ItemIsUserCheckable)


class LayerPicker(QGroupBox):

    changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__("Layers to catalog", parent)
        self._rows = []
        self._groups = []       # children before their parents
        self._added = []        # (what, path or url, folders)
        self._formats = {}      # row key -> format chosen by hand
        self._crs = {}          # row key -> CRS chosen by hand ("" = own CRS)
        self._versioning = {}   # row key -> KEEP, REPLACE or "" (= default)
        self._default_format = "fgb"
        self._default_crs = ""
        self._default_versioning = KEEP
        self._catalog = None
        self._doomed = set()
        self._folders = []
        self._quiet = False
        self._remote_ok = False

        lay = QVBoxLayout(self)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Layer", "Format", "CRS", "Versioning",
                                   "In catalog"])
        self.tree.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setToolTip(
            "Groups become folders in the catalog.\nClick a format, a "
            "CRS or a versioning to change it for one layer or a whole group.\nRight-click to change "
            "several selected layers.")
        head = self.tree.header()
        head.setStretchLastSection(False)
        head.setSectionResizeMode(_LAYER, QHeaderView.ResizeMode.Stretch)
        # Not ResizeToContents: it measures all rows after every single change,
        # which takes seconds in a project with a hundred layers.
        for col in (_FORMAT, _CRS, _VERSIONING, _STATUS):
            head.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        self.tree.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.itemChanged.connect(self._on_item_changed)
        self.tree.itemClicked.connect(self._on_item_clicked)
        self.tree.customContextMenuRequested.connect(self._on_context_menu)
        self.tree.itemSelectionChanged.connect(self._update_buttons)
        lay.addWidget(self.tree)

        row = QHBoxLayout()
        for text, slot in (("Refresh from project", self.refresh),
                           ("Add files...", self._add_files),
                           ("Add folder...", self._add_folder),
                           ("Add URLs...", self._add_urls)):
            b = QPushButton(text)
            b.setAutoDefault(False)     # Enter in a field must not press it
            b.clicked.connect(lambda _=False, slot=slot: slot())
            row.addWidget(b)
        self.b_remove = QPushButton("Remove added")
        self.b_remove.setAutoDefault(False)
        self.b_remove.setToolTip("Remove the selected added files, folders or "
                                 "URLs from this list.")
        self.b_remove.clicked.connect(self._remove_added)
        row.addWidget(self.b_remove)
        lay.addLayout(row)

    # ------------------------------------------------------------------ #
    #  what the dialog sets and asks
    # ------------------------------------------------------------------ #
    def set_defaults(self, fmt, crs, versioning):
        self._default_format, self._default_crs = fmt, crs
        self._default_versioning = versioning
        self._update_cells()

    def set_target(self, catalog, folders, doomed=()):
        """The open catalog (or None) and the prefix the layers go under.
        doomed: ids of layers that the next publish will delete."""
        self._catalog, self._folders = catalog, list(folders)
        self._doomed = set(doomed)
        self._update_cells()

    def checked(self):
        return [r for r in self._rows if r.checkState(_LAYER) == _ON]

    def collect_project(self, tmp_dir):
        """(jobs, skipped) of the ticked project layers. Main thread."""
        jobs, skipped = layer_collector.collect_from_tree_nodes(
            {r.key for r in self.checked() if r.kind != "mixed"}, tmp_dir)
        for job in jobs:
            self._apply_options(job, *self._options(job.layer_id))
        return jobs, skipped

    def added_sources(self):
        """The ticked added sources as plain data for collect_added()."""
        return [(*r.key, *self._options(r.key))
                for r in self.checked() if r.kind == "mixed"]

    @classmethod
    def collect_added(cls, sources, download_dir, task):
        """(jobs, skipped) of the added sources. Runs on a worker thread."""
        jobs, skipped = [], []
        for what, path, folders, *options in sources:
            task.stage(0, f"Reading {path}")
            errors = []
            if what == "url":
                found, errors = layer_collector.collect_from_urls(
                    [(path, list(folders))], download_dir,
                    lambda text: task.stage(0, text), task.isCanceled)
            elif what == "folder":
                found = layer_collector.collect_from_folder(path)
            else:
                found = layer_collector.collect_from_files([path])
            for job in found:
                cls._apply_options(job, *options)
            jobs += found
            skipped += errors
            if not found and not errors:
                skipped.append((path, "No GIS layers were found in it."))
        return jobs, skipped

    def _options(self, key):
        return (self._formats.get(key) or self._default_format,
                self._crs.get(key, self._default_crs),
                self._versioning.get(key))

    @staticmethod
    def _apply_options(job, fmt, crs, versioning):
        job.set_vector_format(fmt)
        job.target_crs = crs or None
        job.retention = versioning

    # ------------------------------------------------------------------ #
    #  rows
    # ------------------------------------------------------------------ #
    @contextmanager
    def _silently(self):
        before, self._quiet = self._quiet, True
        try:
            yield
        finally:
            self._quiet = before

    def refresh(self):
        """Read the project again. Ticks and choices made here are kept."""
        ticked = {r.key: r.checkState(_LAYER) for r in self._rows}
        with self._silently():
            self.tree.clear()
            self._rows, self._groups = [], []
            self._add_nodes(QgsProject.instance().layerTreeRoot(),
                            self.tree.invisibleRootItem(), [])
            if self._added:
                top = QTreeWidgetItem(self.tree,
                                      ["Added files, folders and URLs"])
                top.setFlags(top.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                for key in self._added:
                    what, path, folders = key
                    text = path if what == "url" else os.path.basename(path)
                    if folders:
                        text += f"  →  {'/'.join(folders)}"
                    row = _Row(top, text, key, "mixed")
                    row.setToolTip(_LAYER, f"{what}: {path}")
                    row.setCheckState(_LAYER, _ON)
                    self._rows.append(row)
                self._groups.append(top)
            for row in self._rows:
                if row.key in ticked:
                    row.setCheckState(_LAYER, ticked[row.key])
            self._update_groups()
            self.tree.expandAll()
        self._update_cells()
        self._update_buttons()
        self.changed.emit()

    def _add_nodes(self, node, parent, groups):
        for child in node.children():
            if isinstance(child, QgsLayerTreeGroup):
                item = QTreeWidgetItem(parent, [child.name()])
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                self._add_nodes(child, item, groups + [child.name()])
                self._groups.append(item)
            elif isinstance(child, QgsLayerTreeLayer) \
                    and child.layer() is not None:
                self._add_layer(child, parent, groups)

    def _add_layer(self, node, parent, groups):
        layer = node.layer()
        types = QgsMapLayer.LayerType
        if layer.type() not in (types.VectorLayer, types.RasterLayer):
            return
        vector = layer.type() == types.VectorLayer
        local = layer_collector._decode_source(layer)[0] is not None
        if not vector and not local:
            item = QTreeWidgetItem(parent, [layer.name()])
            item.setDisabled(True)
            item.setText(_STATUS, "cannot be published")
            item.setToolTip(
                _LAYER, "A remote raster (WMS, XYZ...) has no file to convert.")
            return
        row = _Row(parent, layer.name(), layer.id(),
                   "vector" if vector else "raster", groups + [layer.name()],
                   layer.crs().authid() if layer.isSpatial() else None,
                   remote=not local)
        # Start with what is visible on the map. Remote layers are only
        # published on request: all their features have to be downloaded.
        row.setCheckState(_LAYER, _ON if local and node.isVisible() else _OFF)
        if row.remote:
            row.setForeground(_LAYER, QBrush(_AMBER))
            row.setToolTip(
                _LAYER, "Not a local file (database, web service or memory "
                "layer). All its features are copied before converting, which "
                "can take long for a large layer.")
        self._rows.append(row)

    def _update_groups(self):
        for group in self._groups:
            states = {c.checkState(_LAYER) for c in self._children(group)}
            group.setCheckState(
                _LAYER, states.pop() if len(states) == 1 else
                Qt.CheckState.PartiallyChecked if states else _OFF)

    @staticmethod
    def _children(item):
        return [c for c in map(item.child, range(item.childCount()))
                if not c.isDisabled()]

    def _rows_below(self, item):
        if isinstance(item, _Row):
            return [item]
        return [r for c in self._children(item) for r in self._rows_below(c)]

    def _on_item_changed(self, item, column):
        if self._quiet or column != _LAYER:
            return
        state = item.checkState(_LAYER)
        rows = self._rows_below(item)
        with self._silently():
            for row in rows:
                row.setCheckState(_LAYER, state)
            remote = [r for r in rows if r.remote]
            if state == _ON and remote and not self._confirm_remote():
                for row in remote:
                    row.setCheckState(_LAYER, _OFF)
            self._update_groups()
        self.changed.emit()

    def _confirm_remote(self):
        """Asked once per session of the dialog."""
        if not self._remote_ok:
            self._remote_ok = QMessageBox.question(
                self, "Layers that are not local files",
                "Some of these layers come from a database, a web service or "
                "memory. All their features are copied to a temporary file "
                "before publishing, which can take long for large layers.\n\n"
                "Include them?",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes
            ) == QMessageBox.StandardButton.Yes
        return self._remote_ok

    # ------------------------------------------------------------------ #
    #  format / CRS / status cells
    # ------------------------------------------------------------------ #
    def _record(self, row):
        """The catalog's record of this layer (perhaps only a memory of a
        deleted or moved one), or None."""
        if self._catalog is None or row.place is None:
            return None
        return self._catalog.layer("/".join(
            self._folders + [sanitize_name(p) for p in row.place]))

    def _update_cells(self):
        with self._silently():
            for row in self._rows:
                rec = self._record(row)
                fmt, crs, _versioning = self._options(row.key)
                self._fill_format(row, rec, fmt)
                self._fill_crs(row, crs)
                self._fill_versioning(row)
                self._fill_status(row, rec, row.crs and (crs or row.crs))
            for group in self._groups:
                for col in (_FORMAT, _CRS, _VERSIONING):
                    group.setText(col, "set all ▾")
                    group.setForeground(col, QBrush(_GREY))
        for col in (_FORMAT, _CRS, _VERSIONING, _STATUS):
            self.tree.resizeColumnToContents(col)

    @staticmethod
    def _style(row, column, by_hand, tip):
        font = row.font(column)
        font.setBold(by_hand)
        row.setFont(column, font)
        row.setForeground(column, QBrush() if by_hand else QBrush(_GREY))
        row.setToolTip(column, tip)

    def _fill_format(self, row, rec, fmt):
        if row.kind == "raster":
            row.setText(_FORMAT, FORMATS["cog"])
            self._style(row, _FORMAT, False, "Rasters are always GeoTIFF.")
        elif rec and rec.get("latest"):
            row.setText(_FORMAT, FORMATS.get(rec["format"], rec["format"]))
            self._style(row, _FORMAT, False,
                        "Already in the catalog in this format. It stays the "
                        "same in every version.")
        else:
            by_hand = row.key in self._formats
            row.setText(_FORMAT, FORMATS[fmt] + " ▾")
            self._style(row, _FORMAT, by_hand, "Set for this layer."
                        if by_hand else "The default. Click to change.")

    def _fill_crs(self, row, crs):
        if row.crs is None:
            row.setText(_CRS, "no geometry")
            self._style(row, _CRS, False, "")
            return
        by_hand = row.key in self._crs
        own = f"{row.crs} (as is)" if row.crs else "as is"
        row.setText(_CRS, (crs or own) + " ▾")
        self._style(row, _CRS, by_hand, "Set for this layer."
                    if by_hand else "The default. Click to change.")

    def _own_versioning(self, row):
        """The layer's own choice, made now or at an earlier publish."""
        saved = (self._record(row) or {}).get("retention") or ""
        return self._versioning.get(row.key, saved)

    def _fill_versioning(self, row):
        own = self._own_versioning(row)
        row.setText(_VERSIONING,
                    VERSIONING[own or self._default_versioning] + " ▾")
        self._style(row, _VERSIONING, bool(own), "Set for this layer."
                    if own else "The default. Click to change.")

    def _fill_status(self, row, rec, crs):
        text, colour, tip = "", _GREY, ""
        moved = self._catalog.layer(rec["moved_to"]) \
            if rec and rec.get("moved_to") else None
        if rec and rec.get("latest"):
            text = f"version {rec['latest']}"
            published = next(v for v in rec["versions"]
                             if v["n"] == rec["latest"]).get("crs")
            if published and crs and published != crs:
                text += f" in {published}"
                colour = _AMBER
                tip = "The next version would have another CRS."
        elif moved and moved.get("latest"):
            text, colour = f"moved to {ltr(moved['id'])}", _AMBER
            tip = ("In the catalog this layer has another place or name now. "
                   "Publishing from here starts a new one.\nTo add versions to "
                   "the moved one, give this layer the same groups and name.")
        elif rec and rec["id"] in self._doomed:
            text, colour = "will be deleted", _AMBER
        elif self._catalog is not None and row.place:
            text = "new"
        row.setText(_STATUS, text)
        row.setForeground(_STATUS, QBrush(colour))
        row.setToolTip(_STATUS, tip)

    def _on_item_clicked(self, item, column):
        rows = self._rows_below(item)
        menu = QMenu(self)
        if column == _FORMAT:
            self._fill_format_menu(menu, rows)
        elif column == _CRS:
            self._fill_crs_menu(menu, rows)
        elif column == _VERSIONING:
            self._fill_versioning_menu(menu, rows)
        if menu.actions():
            menu.exec(QCursor.pos())

    def _on_context_menu(self, pos):
        rows = list(dict.fromkeys(
            r for item in self.tree.selectedItems()
            for r in self._rows_below(item)))
        if not rows:
            return
        menu = QMenu(self)
        self._fill_format_menu(menu.addMenu("Format"), rows)
        self._fill_crs_menu(menu.addMenu("CRS"), rows)
        self._fill_versioning_menu(menu.addMenu("Versioning"), rows)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _fill_format_menu(self, menu, rows):
        rows = [r for r in rows if r.kind != "raster"
                and not (self._record(r) or {}).get("latest")]
        menu.setEnabled(bool(rows))
        if not rows:
            return
        self._add_choice(menu, self._formats, rows, None,
                         f"Default ({FORMATS[self._default_format]})")
        menu.addSeparator()
        for fmt in layer_collector.conversion.available_vector_formats():
            self._add_choice(menu, self._formats, rows, fmt, FORMATS[fmt])

    def _fill_crs_menu(self, menu, rows):
        rows = [r for r in rows if r.crs is not None]
        menu.setEnabled(bool(rows))
        if not rows:
            return
        self._add_choice(menu, self._crs, rows, None,
                         f"Default ({self._default_crs or 'as is'})")
        menu.addSeparator()
        self._add_choice(menu, self._crs, rows, "", "Keep the layer's own CRS")
        known = {QgsProject.instance().crs().authid(), *self._crs.values()}
        for crs in sorted(c for c in known if c):
            self._add_choice(menu, self._crs, rows, crs, crs)
        menu.addSeparator()
        menu.addAction("Choose another CRS...").triggered.connect(
            lambda _=False: self._pick_crs(rows))

    def _fill_versioning_menu(self, menu, rows):
        # "" and not None: it also cancels a choice saved in the catalog.
        for value, text in (
                ("", f"Default ({VERSIONING[self._default_versioning]})"),
                *VERSIONING.items()):
            self._add_choice(menu, self._versioning, rows, value, text,
                             self._own_versioning)
            if not value:
                menu.addSeparator()

    def _add_choice(self, menu, choices, rows, value, text, current=None):
        current = current or (lambda row: choices.get(row.key))
        action = menu.addAction(text)
        action.setCheckable(True)
        action.setChecked(all(current(r) == value for r in rows))
        action.triggered.connect(
            lambda _=False: self._choose(choices, rows, value))

    def _choose(self, choices, rows, value):
        """Give these rows their own value, or the default again (None)."""
        for row in rows:
            if value is None:
                choices.pop(row.key, None)
            else:
                choices[row.key] = value
        self._update_cells()

    def _pick_crs(self, rows):
        dlg = QgsProjectionSelectionDialog(self)
        dlg.setCrs(QgsCoordinateReferenceSystem(
            self._crs.get(rows[0].key) or rows[0].crs))
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.crs().authid():
            self._choose(self._crs, rows, dlg.crs().authid())

    # ------------------------------------------------------------------ #
    #  files, folders and URLs
    # ------------------------------------------------------------------ #
    def add_sources(self, sources):
        self._added += [s for s in dict.fromkeys(sources)
                        if s not in self._added]
        self.refresh()

    def _add_files(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Choose GIS files",
            filter="GIS files (*.shp *.gpkg *.geojson *.json *.kml *.tif "
                   "*.tiff *.img *.vrt *.zip *.gml *.csv);;All files (*.*)")
        if paths:
            self.add_sources([("file", p, ()) for p in paths])

    def _add_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose folder")
        if folder:
            self.add_sources([("folder", folder, ())])

    def _add_urls(self):
        dlg = AddUrlsDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.add_sources([("url", url, tuple(parts))
                              for url, parts in dlg.entries])

    def _remove_added(self):
        gone = {r.key for r in self._rows
                if r.kind == "mixed" and r.isSelected()}
        self._added = [s for s in self._added if s not in gone]
        self.refresh()

    def _update_buttons(self):
        self.b_remove.setEnabled(any(
            r.kind == "mixed" and r.isSelected() for r in self._rows))
