# -*- coding: utf-8 -*-
"""Switch the layers of the open project to their copies in the catalog.

A project layer matches the catalog layer at the place where Publish would put
it: the same prefix, groups and name. Only its data source changes, so its
style, labels, forms and joins stay. Layers from the server are read-only, so
the project is kept aside first: as a backup when its file is replaced, or the
switched project is saved as a copy and the file stays as it was.
"""

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QBrush, QColor
from qgis.PyQt.QtWidgets import (
    QDialog, QHBoxLayout, QHeaderView, QLabel, QProgressDialog, QPushButton,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout,
)
from qgis.core import (
    QgsDataProvider, QgsLayerTreeGroup, QgsLayerTreeLayer, QgsMapLayer,
    QgsProject,
)

from .catalog import ltr
from .layer_collector import sanitize_name

_GREY = QColor("#777777")
_KINDS = {QgsMapLayer.LayerType.VectorLayer: ("vector", "ogr"),
          QgsMapLayer.LayerType.RasterLayer: ("raster", "gdal")}


class Match:
    """A project layer, and what switching would do to it."""

    def __init__(self, layer, place):
        self.layer = layer
        self.place = place      # [groups..., name] in the project
        self.id = ""            # its place in the catalog
        self.source = ""        # its new source, if it can be switched
        self.provider = ""
        self.version = None
        self.why = ""           # why it cannot, otherwise


def matches(opened, folders):
    """A Match for every layer in the project's layer tree, in tree order.

    opened: the catalog as it is on the server; folders: the prefix."""
    project = QgsProject.instance()
    found = []

    def walk(group, groups):
        for node in group.children():
            if isinstance(node, QgsLayerTreeGroup):
                walk(node, groups + [node.name()])
            elif isinstance(node, QgsLayerTreeLayer) and node.layer():
                found.append(_match(opened, folders, node.layer(),
                                    groups + [node.layer().name()], project))

    walk(project.layerTreeRoot(), [])
    places = [m.id.casefold() for m in found]
    for m in found:
        if m.source and places.count(m.id.casefold()) > 1:
            m.source, m.why = "", ("Another layer in the project has the same "
                                   "groups and name")
    return found


def _match(opened, folders, layer, place, project):
    m = Match(layer, place)
    kind, m.provider = _KINDS.get(layer.type(), (None, ""))
    m.id = "/".join(list(folders) + [sanitize_name(p) for p in place])
    rec = opened.layer(m.id)
    moved = opened.layer((rec or {}).get("moved_to") or "")
    if kind is None:
        m.why = "Not a kind of layer that a catalog holds"
    elif not rec or not rec.get("latest"):
        m.why = (f"Moved in the catalog to {ltr(moved['id'])}"
                 if moved and moved.get("latest") else "Not in the catalog")
    elif rec.get("kind") != kind:
        m.why = f"In the catalog it is a {rec.get('kind')}"
    elif project.layerIsEmbedded(layer.id()):
        m.why = "Embedded from another project"
    elif kind == "vector" and layer.isEditable():
        m.why = "In edit mode"
    else:
        m.source = "/vsicurl/" + opened.url(rec["files"]["data"])
        m.version = rec["latest"]
        if layer.source() == m.source:
            m.source, m.why = "", "Already from the catalog"
    return m


def switch(chosen, parent=None):
    """Point the layers at the server. A layer that the server does not give
    gets its own source back. Returns [(name, reason)] of those."""
    options = QgsDataProvider.ProviderOptions()
    options.transformContext = QgsProject.instance().transformContext()
    progress = QProgressDialog("Switching the layers...", "", 0, len(chosen),
                               parent)
    progress.setCancelButton(None)
    progress.setWindowModality(Qt.WindowModality.WindowModal)
    progress.setMinimumDuration(500)
    failed = []
    for i, m in enumerate(chosen):
        progress.setValue(i)
        layer = m.layer
        vector = m.provider == "ogr"
        before = (layer.source(), layer.providerType(),
                  layer.dataProvider().encoding() if vector else "",
                  layer.subsetString() if vector else "")
        layer.setDataSource(m.source, layer.name(), m.provider, options)
        if layer.isValid():
            continue
        layer.setDataSource(before[0], layer.name(), before[1], options)
        if vector:
            layer.setProviderEncoding(before[2])
            if layer.subsetString() != before[3]:
                layer.setSubsetString(before[3])
        failed.append((layer.name(), "The server did not give the layer, so "
                       "it kept its own source."))
    progress.setValue(len(chosen))
    return failed


class SwitchDialog(QDialog):
    """The list of what will be switched and what will not, and why."""

    def __init__(self, parent, found, where, has_file):
        super().__init__(parent)
        self.setWindowTitle("Export catalog to project")
        self.resize(760, 520)
        self.found = found
        self.action = ""            # "replace" or "copy"
        lay = QVBoxLayout(self)
        about = QLabel(
            f"Layers whose groups and name match a layer in <b>{where}</b> "
            "get its permanent address on the server, which always shows the "
            "latest version. Their style, labels and forms stay as they are."
            "<br>Layers from the server are read-only.")
        about.setWordWrap(True)
        lay.addWidget(about)

        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(False)
        self.tree.setHeaderLabels(["Layer", "In the catalog"])
        self.tree.header().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch)
        self._rows = []
        for m in found:
            row = QTreeWidgetItem(self.tree, [" / ".join(m.place)])
            if m.source:
                row.setText(1, f"{ltr(m.id)} · version {m.version}")
                row.setToolTip(1, m.source[len("/vsicurl/"):])
                row.setFlags(row.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                row.setCheckState(0, Qt.CheckState.Checked)
            else:
                row.setText(1, m.why)
                for col in (0, 1):
                    row.setForeground(col, QBrush(_GREY))
            self._rows.append(row)
        self.tree.resizeColumnToContents(1)
        self.tree.itemChanged.connect(lambda _item, _col: self._count())
        lay.addWidget(self.tree, 1)
        self.summary = QLabel()
        lay.addWidget(self.summary)

        row = QHBoxLayout()
        row.addStretch(1)
        self.b_replace = QPushButton("Replace..." if has_file else "Replace")
        self.b_replace.setToolTip(
            "First save a backup of the project as it is now, then switch the "
            "layers and save the project file." if has_file else
            "The project has no file yet: only the open project is switched. "
            "Nothing is saved.")
        self.b_copy = QPushButton("Save as copy...")
        self.b_copy.setToolTip(
            "Save the switched project as a new file. The project file stays "
            "as it is, and the open project becomes the copy.")
        b_cancel = QPushButton("Cancel")
        for b, slot in ((self.b_replace, lambda: self._finish("replace")),
                        (self.b_copy, lambda: self._finish("copy")),
                        (b_cancel, self.reject)):
            b.setAutoDefault(False)
            b.clicked.connect(lambda _=False, slot=slot: slot())
            row.addWidget(b)
        lay.addLayout(row)
        self._count()

    def chosen(self):
        return [m for m, row in zip(self.found, self._rows)
                if m.source and row.checkState(0) == Qt.CheckState.Checked]

    def _count(self):
        n = len(self.chosen())
        rest = len(self.found) - n
        self.summary.setText(
            f"{n} layer{'' if n == 1 else 's'} will be switched, "
            f"{rest} will not.")
        for b in (self.b_replace, self.b_copy):
            b.setEnabled(bool(n))

    def _finish(self, action):
        self.action = action
        self.accept()
