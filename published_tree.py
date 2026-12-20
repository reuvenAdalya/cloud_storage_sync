# -*- coding: utf-8 -*-
"""The tree of published barrels and their versions, and its small dialogs.

Dragging a barrel or a folder moves it. Dragging a version inside its barrel
changes the version numbers. The tree itself changes nothing: it shows a draft
(draft.py) and says what was asked for, and the Catalog tab adds that to the
draft.
"""

from qgis.PyQt.QtCore import Qt, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QBrush, QColor, QDrag
from qgis.PyQt.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
    QHeaderView, QLabel, QLineEdit, QSpinBox, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout,
)

from . import catalog
from .layer_collector import sanitize_name
from .layer_picker import FORMATS, VERSIONING

_ROLE = Qt.ItemDataRole.UserRole
_GROUP, _LAYER, _VERSION = "group", "layer", "version"
_GONE = "gone"                # will be deleted
_CHANGE = 7                   # column: what will change. Shown second
_CHANGED, _DELETED = QColor("#b36b00"), QColor("#b00020")
_WHERE = QAbstractItemView.DropIndicatorPosition
_MAX_NUMBER = 999999


class PublishedTree(QTreeWidget):

    moveAsked = pyqtSignal(object)            # {id: (group, name, file name)}
    renumberAsked = pyqtSignal(str, object)   # layer id, {old: new}

    def __init__(self, parent=None):
        super().__init__(parent)
        self.catalog = None       # as it will be after Publish
        self._rows = {}           # layer id -> its row
        self._origins = {}        # layer id -> its id on the server
        self._dragging = False
        self._plan = None         # what dropping here would do
        self.setHeaderLabels(["Layer / version", "Published", "Size",
                              "Features", "Styles", "Format", "Versioning",
                              "Change"])
        self.header().moveSection(_CHANGE, 1)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setIndentation(14)
        self.header().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents)
        self.header().setStretchLastSection(False)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.setToolTip(
            "Drag a layer or a folder to move it to another folder.\n"
            "Drag a version up or down inside its layer to change the version "
            "numbers.\nRight-click for more.\n\n"
            "Nothing changes on the server before you publish.")

    # ------------------------------------------------------------------ #
    #  contents
    # ------------------------------------------------------------------ #
    def show_draft(self, draft):
        """The catalog with the changes that wait; None = no catalog."""
        unfolded = {self._origins[layer_id]
                    for layer_id, item in self._rows.items()
                    if item.isExpanded()}
        self.catalog = draft.planned if draft else None
        self._rows, self._origins, self._plan = {}, {}, None
        self.clear()
        self.setColumnHidden(_CHANGE, not (draft and draft.pending))
        flags = Qt.ItemFlag
        groups = {(): self.invisibleRootItem()}

        def folder(rec):
            path = tuple(rec.get("group") or [])
            for depth in range(1, len(path) + 1):
                if path[:depth] not in groups:
                    item = QTreeWidgetItem(groups[path[:depth - 1]],
                                           [path[depth - 1]])
                    item.setData(0, _ROLE, (_GROUP, path[:depth]))
                    groups[path[:depth]] = item
            return groups[path]

        for rec in (self.catalog.layers() if draft else []):
            own = rec.get("retention")
            item = QTreeWidgetItem(folder(rec), _cells(
                rec.get("name"), catalog.version(rec, rec["latest"]),
                FORMATS.get(rec.get("format"), rec.get("format")),
                VERSIONING[own] if own in VERSIONING else ""))
            item.setData(0, _ROLE, (_LAYER, rec["id"]))
            _mark(item, draft.note(rec["id"]))
            self._rows[rec["id"]] = item
            self._origins[rec["id"]] = draft.origin(rec["id"])
            for ver in catalog.live_versions(rec):
                label = f"Version {ver['n']}"
                if ver["n"] == rec["latest"]:
                    label += " (latest)"
                child = QTreeWidgetItem(item, _cells(label, ver))
                child.setData(0, _ROLE, (_VERSION, rec["id"], ver["n"]))
                child.setFlags(child.flags() & ~flags.ItemIsDropEnabled)
                child.setToolTip(4, "\n".join(ver.get("styles") or []))
                _mark(child, draft.note(rec["id"], ver["n"]))
            for ver in draft.deleted_versions(rec["id"]):
                _mark_deleted(QTreeWidgetItem(
                    item, _cells(f"Version {ver['n']}", ver)))
        for rec in (draft.deleted_layers() if draft else []):
            _mark_deleted(QTreeWidgetItem(folder(rec), _cells(
                rec.get("name"), catalog.version(rec, rec["latest"]))))
        for group in groups.values():      # folders open, versions folded
            group.setExpanded(True)
        for layer_id, origin in self._origins.items():
            if origin in unfolded:
                self._rows[layer_id].setExpanded(True)

    def row_of(self, layer_id):
        return self._rows.get(layer_id)

    def _below(self, path):
        """Layers in this folder, at any depth."""
        return [r for r in self.catalog.layers()
                if tuple(r.get("group") or [])[:len(path)] == path]

    def _nodes(self):
        """What the selected rows stand for, without rows below other
        selected rows."""
        nodes = [i.data(0, _ROLE) for i in self.selectedItems()]
        folders = [n[1] for n in nodes if n[0] == _GROUP]
        layers = {n[1] for n in nodes if n[0] == _LAYER}

        def covered(node):
            if node[0] == _VERSION and node[1] in layers:
                return True
            path = node[1] if node[0] == _GROUP else \
                tuple(self.catalog.layer(node[1]).get("group") or [])
            return any(path[:len(f)] == f for f in folders
                       if node[0] != _GROUP or f != path)
        return [n for n in nodes if not covered(n)]

    def chosen_versions(self):
        """{layer id: numbers} of everything that is selected."""
        out = {}
        for node in self._nodes() if self.catalog else []:
            if node[0] == _VERSION:
                out.setdefault(node[1], set()).add(node[2])
                continue
            for rec in (self._below(node[1]) if node[0] == _GROUP
                        else [self.catalog.layer(node[1])]):
                out[rec["id"]] = {v["n"] for v in catalog.live_versions(rec)}
        return out

    def chosen_layer(self):
        """The id of the one layer the selection is about, or None."""
        nodes = [i.data(0, _ROLE) for i in self.selectedItems()]
        ids = {n[1] for n in nodes}
        return ids.pop() if len(ids) == 1 and nodes[0][0] != _GROUP else None

    def movable(self):
        """Selected layers and folders, or [] if versions are among them."""
        nodes = self._nodes() if self.catalog else []
        return [] if any(n[0] == _VERSION for n in nodes) else nodes

    def folders(self):
        """Every folder in the catalog, as a path."""
        found = {tuple(r.get("group") or [])[:n]
                 for r in (self.catalog.layers() if self.catalog else [])
                 for n in range(1, len(r.get("group") or []) + 1)}
        return ["/".join(p) for p in sorted(found)]

    def moves_to(self, nodes, target):
        """Put these layers and folders inside the folder `target`."""
        out = {}
        for node in nodes:
            if node[0] == _GROUP:
                out.update(self.moves_of_folder(
                    node[1], (*target, node[1][-1])))
            else:
                rec = self.catalog.layer(node[1])
                out[rec["id"]] = (list(target), rec.get("name"),
                                  rec["id"].rpartition("/")[2])
        return self._real(out)

    def moves_of_folder(self, path, new_path):
        """Give a folder another path."""
        return self._real({
            rec["id"]: ([*new_path, *rec["group"][len(path):]],
                        rec.get("name"), rec["id"].rpartition("/")[2])
            for rec in self._below(path)})

    @staticmethod
    def _real(moves):
        return {i: m for i, m in moves.items() if i != "/".join([*m[0], m[2]])}

    # ------------------------------------------------------------------ #
    #  drag and drop
    # ------------------------------------------------------------------ #
    def supportedDropActions(self):
        return Qt.DropAction.MoveAction

    def startDrag(self, _actions):
        """Qt's own version would remove the rows after the drop."""
        if not self.movable() and not self._dragged_versions():
            return                    # a mix that cannot go anywhere
        drag = QDrag(self)
        drag.setMimeData(self.model().mimeData(self.selectedIndexes()))
        self._dragging = True
        try:
            drag.exec(Qt.DropAction.MoveAction)
        finally:
            self._dragging = False

    def dragEnterEvent(self, event):
        super().dragEnterEvent(event)
        if self._dragging:        # also when it enters at a useless place
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        self._plan = None
        if not self._dragging:
            event.ignore()
            return
        super().dragMoveEvent(event)       # scrolls, and draws the indicator
        pos = event.position().toPoint() if hasattr(event, "position") \
            else event.pos()
        self._plan = self.plan_drop(self.itemAt(pos),
                                    self.dropIndicatorPosition())
        if self._plan:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        plan, self._plan = self._plan, None
        self.setState(QAbstractItemView.State.NoState)
        self.viewport().update()
        if not plan:
            event.ignore()
            return
        event.acceptProposedAction()
        # A message box must not open before the drag itself is over.
        QTimer.singleShot(0, lambda: plan[0].emit(*plan[1:]))

    def _dragged_versions(self):
        """(layer id, numbers) if only versions of one layer are selected."""
        nodes = self._nodes() if self.catalog else []
        if nodes and all(n[0] == _VERSION for n in nodes) \
                and len({n[1] for n in nodes}) == 1:
            return nodes[0][1], {n[2] for n in nodes}
        return None

    def plan_drop(self, item, where):
        """(signal, *arguments) for dropping the selection here, or None."""
        node = item.data(0, _ROLE) if item is not None else None
        if node and node[0] == _GONE:
            return None
        nodes = self.movable()
        if nodes:
            moves = self._plan_move(nodes, node, where)
            return (self.moveAsked, moves) if moves else None
        dragged = self._dragged_versions()
        if not dragged or node is None or node[0] == _GROUP \
                or node[1] != dragged[0]:
            return None
        layer_id, numbers = dragged
        shown = [v["n"] for v in catalog.live_versions(
            self.catalog.layer(layer_id))]
        if node[0] == _LAYER:           # on the layer itself: make it latest
            position = 0
        else:
            position = shown.index(node[2]) + (where == _WHERE.BelowItem)
        changes = catalog.reorder(shown, numbers, position)
        return (self.renumberAsked, layer_id, changes) if changes else None

    def _plan_move(self, nodes, node, where):
        if node is None:
            target = ()
        elif node[0] == _GROUP:
            target = node[1] if where == _WHERE.OnItem else node[1][:-1]
        elif node[0] == _LAYER and where != _WHERE.OnItem:
            target = tuple(self.catalog.layer(node[1]).get("group") or [])
        else:
            return None
        if any(n[0] == _GROUP and target[:len(n[1])] == n[1] for n in nodes):
            return None                 # a folder into itself
        return self.moves_to(nodes, target)


def _mark(item, change):
    """Show what will change in this row."""
    if change:
        item.setText(_CHANGE, change)
        item.setForeground(_CHANGE, QBrush(_CHANGED))


def _mark_deleted(item):
    item.setData(0, _ROLE, (_GONE,))
    item.setFlags(Qt.ItemFlag.ItemIsEnabled)        # not to be selected
    font = item.font(0)
    font.setStrikeOut(True)
    for column in range(_CHANGE):
        item.setFont(column, font)
        item.setForeground(column, QBrush(_DELETED))
    _mark(item, "will be deleted")
    item.setForeground(_CHANGE, QBrush(_DELETED))


def _cells(label, v, fmt="", versioning=""):
    size = v.get("bytes")
    features = v.get("features")
    return [label or "", (v.get("published") or "")[:10],
            "" if size is None else
            f"{size / 1e6:.1f} MB" if size >= 1e5 else f"{size / 1e3:.1f} KB",
            "" if features is None else f"{features:,}",
            str(len(v.get("styles") or [])), fmt or "", versioning]


def clean_path(text):
    """'a / b' -> ['a', 'b'], usable as folder names."""
    return [sanitize_name(p) for p in text.replace("\\", "/").split("/")
            if p.strip()]


class _Form(QDialog):

    def __init__(self, parent, title):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(460)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)


class MoveDialog(_Form):
    """name=None: several layers or a folder, only the place can change."""

    def __init__(self, parent, name, folder, folders, label="Folder"):
        super().__init__(parent, "Rename or move")
        form = QFormLayout(self)
        self.f_name = None
        if name is not None:
            self.f_name = QLineEdit(name)
            self.f_name.textChanged.connect(self._check)
            form.addRow("Layer name", self.f_name)
        self.f_folder = QComboBox()
        self.f_folder.setEditable(True)
        self.f_folder.setCompleter(None)
        self.f_folder.addItems(folders)
        self.f_folder.setEditText(folder)
        self.f_folder.lineEdit().setPlaceholderText(
            "Empty = directly in the catalog")
        form.addRow(label, self.f_folder)
        form.addRow(self.buttons)

    def _check(self):
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(
            bool(self.f_name.text().strip()))

    def values(self):
        """(name or None, folder names)"""
        return (self.f_name.text().strip() if self.f_name else None,
                clean_path(self.f_folder.currentText()))


class NumbersDialog(_Form):
    """Type other numbers for the versions of one layer."""

    def __init__(self, parent, rec):
        super().__init__(parent, f"Version numbers: {rec.get('name')}")
        self.setMinimumSize(520, 360)
        lay = QVBoxLayout(self)
        self.table = QTreeWidget()
        self.table.setRootIsDecorated(False)
        self.table.setHeaderLabels(["Now", "Published", "Features",
                                    "New number"])
        self._spins = {}
        for v in catalog.live_versions(rec):
            cells = _cells("", v)
            item = QTreeWidgetItem(self.table, [
                f"Version {v['n']}", cells[1], cells[3]])
            spin = self._spins[v["n"]] = QSpinBox()
            spin.setRange(1, _MAX_NUMBER)
            spin.setValue(v["n"])
            spin.setKeyboardTracking(False)
            spin.valueChanged.connect(lambda _value: self._check())
            self.table.setItemWidget(item, 3, spin)
        lay.addWidget(self.table, 1)

        form = QFormLayout()
        self._next = rec.get("next") or 1
        self.f_next = QSpinBox()
        self.f_next.setRange(1, _MAX_NUMBER + 1)
        self.f_next.setKeyboardTracking(False)
        self._typed = None        # the next number, if the user chose it
        self.f_next.valueChanged.connect(self._next_typed)
        form.addRow("The next publish will be version", self.f_next)
        lay.addLayout(form)
        self.lbl_problem = QLabel()
        self.lbl_problem.setStyleSheet("color:#b00020;")
        lay.addWidget(self.lbl_problem)
        lay.addWidget(self.buttons)
        self._check()

    def _next_typed(self, value):
        self._typed = value

    def _check(self):
        numbers = [s.value() for s in self._spins.values()]
        # The next one is always higher than all the others.
        self.f_next.blockSignals(True)
        self.f_next.setMinimum(max(numbers) + 1)
        self.f_next.setValue(self._typed or self._next)
        self.f_next.blockSignals(False)
        clash = len(set(numbers)) < len(numbers)
        self.lbl_problem.setText(
            "Two versions cannot have the same number." if clash else "")
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(
            not clash)

    def values(self):
        """({old: new} of the changed ones, next number or None)"""
        following = self.f_next.value()
        return ({n: s.value() for n, s in self._spins.items()
                 if s.value() != n},
                None if following == self._next else following)
