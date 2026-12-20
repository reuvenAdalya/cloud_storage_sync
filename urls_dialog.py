# -*- coding: utf-8 -*-
"""The "Add URLs" window."""

from qgis.PyQt.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
    QPushButton, QVBoxLayout,
)

from . import layer_collector


class AddUrlsDialog(QDialog):
    """A small modal for pasting a list of URLs (one per line).

    Layout per line:  <url>  <TAB or 2+ spaces>  <group/subgroup>
    The second column is optional — leave it blank to place the layer at
    the top of the catalog. Lines starting with '#' are treated as comments.
    Validation happens on OK; invalid lines are reported and the dialog
    stays open so the user can fix them.
    """

    def __init__(self, parent, initial_text=""):
        super().__init__(parent)
        self.setWindowTitle("Add URLs")
        self.resize(680, 420)
        self.entries = []   # populated on accept

        lay = QVBoxLayout(self)

        hint = QLabel(
            "Paste one URL per line. Each line may be followed by a "
            "TAB (or 2+ spaces) and a group path. Leave the second "
            "column blank to place the layer without a group.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#666;")
        lay.addWidget(hint)

        example = QLabel(
            "Examples:\n"
            "    https://example.com/roads.zip\\ttransport/main\n"
            "    https://example.com/parks.geojson\n"
            "    https://example.com/towers.kml\\tutilities")
        example.setStyleSheet(
            "color:#444; font-family: 'Courier New', monospace; "
            "font-size: 12px; background:#f5f1e6; "
            "padding: 6px 10px; border-radius: 2px;")
        example.setWordWrap(False)
        lay.addWidget(example)

        self.text = QPlainTextEdit()
        self.text.setPlaceholderText(
            "https://example.com/layer.zip\tgroup/subgroup\n"
            "https://example.com/another.geojson")
        if initial_text:
            self.text.setPlainText(initial_text)
        lay.addWidget(self.text, 1)

        btn_row = QHBoxLayout()
        b_load = QPushButton("Load from file...")
        b_load.clicked.connect(self._load_from_file)
        b_ok = QPushButton("OK")
        b_ok.setDefault(True)
        b_ok.clicked.connect(self._on_ok)
        b_cancel = QPushButton("Cancel")
        b_cancel.clicked.connect(self.reject)
        btn_row.addWidget(b_load)
        btn_row.addStretch(1)
        btn_row.addWidget(b_ok)
        btn_row.addWidget(b_cancel)
        lay.addLayout(btn_row)

    def _load_from_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Load URL list",
            filter="Text files (*.txt *.csv *.tsv);;All files (*.*)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                self.text.setPlainText(fh.read())
        except Exception as exc:
            QMessageBox.warning(self, "Could not read file",
                                f"{exc}")

    def _on_ok(self):
        entries, errors = layer_collector.parse_url_entries(
            self.text.toPlainText())
        if not entries and not errors:
            QMessageBox.warning(self, "Nothing to add",
                                "Paste at least one URL.")
            return
        if errors:
            preview = "\n".join(
                f"  Line {ln}: {msg}\n    {raw}"
                for ln, raw, msg in errors[:10])
            if len(errors) > 10:
                preview += f"\n  …and {len(errors) - 10} more issues."
            ans = QMessageBox.warning(
                self, "Some lines were skipped",
                f"{len(errors)} line(s) couldn't be parsed:\n\n{preview}\n\n"
                f"Continue with the {len(entries)} valid URL(s)?",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes)
            if ans != QMessageBox.StandardButton.Yes:
                return
        if not entries:
            return
        self.entries = entries
        self.accept()
