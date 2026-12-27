# -*- coding: utf-8 -*-
"""The Catalog tab: where to publish, what to publish, what is published.

Network and conversion work runs in CallTasks; layers and their styles are
read here, on the main thread, in between.
"""

import html
import os
import shutil
import tempfile
from datetime import datetime

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QGridLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QSplitter, QToolButton, QVBoxLayout, QWidget,
)
from qgis.core import (
    QgsApplication, QgsCoordinateReferenceSystem, QgsProject,
)
from qgis.gui import QgsProjectionSelectionWidget

from . import catalog
from . import conversion
from . import layer_prepare
from . import project_switch
from . import r2_client
from . import r2_settings
from .catalog import Catalog, CatalogError, ltr
from .draft import Draft
from .layer_collector import sanitize_name, split_duplicates
from .layer_picker import FORMATS, LayerPicker
from .published_tree import (
    MoveDialog, NumbersDialog, PublishedTree, clean_path,
)
from .tasks import FGB_HINT, CallTask, convert_jobs

_YES = QMessageBox.StandardButton.Yes
_NO = QMessageBox.StandardButton.No
_CANCEL = QMessageBox.StandardButton.Cancel
_DROPPED = ("Layers with waiting changes were changed on the server in the "
            "meantime, so the waiting changes were dropped. Look at the "
            "catalog and repeat what is still missing.")


def _set_data(combo, value):
    combo.setCurrentIndex(max(combo.findData(value), 0))


def _button(text, slot, tip=""):
    b = QPushButton(text)
    b.setAutoDefault(False)      # Enter in a field must not press it
    b.setToolTip(tip)
    b.clicked.connect(lambda _=False: slot())
    return b


class CatalogTab(QWidget):

    def __init__(self, dialog):
        super().__init__(dialog)
        self.dlg = dialog
        self.settings = dialog.settings
        self.catalog = None       # the open catalog.Catalog
        self.draft = None         # it, with the changes that wait for Publish
        self._task = None         # the running step; locks the tab
        self._looking = None      # background look at the server; locks nothing
        self._seen = None         # destination that look was about
        self._about_of = None     # (bucket, catalog) the description is of
        self._about_typed = False
        self._save_to = ""        # local path for the QLR of this publish
        self._temp_dirs = []
        self._build()
        self._fill_from_settings()
        self.picker.refresh()
        self._options_changed()
        self._show_catalog()

    def showEvent(self, event):
        super().showEvent(event)
        self._destination_changed()

    # ------------------------------------------------------------------ #
    #  UI
    # ------------------------------------------------------------------ #
    def _build(self):
        left = QWidget()
        lay = QVBoxLayout(left)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._build_destination())
        self.picker = LayerPicker(self)
        self.picker.changed.connect(self.update_buttons)
        lay.addWidget(self.picker, 1)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        split.addWidget(left)
        split.addWidget(self._build_right())
        split.setSizes([700, 560])
        split.setStretchFactor(0, 5)
        split.setStretchFactor(1, 4)

        root = QVBoxLayout(self)
        root.addWidget(split, 1)
        row = QHBoxLayout()
        self.lbl_status = QLabel("Ready.")
        self.lbl_status.setWordWrap(True)
        row.addWidget(self.lbl_status, 1)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setFixedWidth(220)
        self.progress.hide()
        row.addWidget(self.progress)
        self._add_publish_buttons(row)
        root.addLayout(row)

    def _build_destination(self):
        box = self.box_destination = QGroupBox("Destination")
        grid = QGridLayout(box)
        self.f_bucket = QLineEdit()
        self.f_bucket.setPlaceholderText("R2 bucket name")
        self.f_bucket.editingFinished.connect(self._bucket_changed)
        self.f_public = QLineEdit()
        self.f_public.setPlaceholderText("https://pub-xxxx.r2.dev")
        self.f_public.setToolTip(
            "Cloudflare → R2 → your bucket → Settings → Public access.\n"
            "Every bucket has its own address. It is not the S3 API endpoint.")
        self.f_public.editingFinished.connect(self._destination_changed)

        self.f_catalog = QComboBox()
        self.f_catalog.setEditable(True)
        self.f_catalog.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        # Auto-completion would turn a new name into an existing one.
        self.f_catalog.setCompleter(None)
        self.f_catalog.lineEdit().setPlaceholderText(
            "Choose a catalog of this bucket, or type a new name")
        self.f_catalog.setToolTip("A bucket can hold several catalogs. Each "
                                  "one is a folder in the bucket.")
        self.f_catalog.lineEdit().editingFinished.connect(
            self._destination_changed)
        self.f_catalog.activated.connect(
            lambda _index: self._destination_changed())
        self.b_reload = _button("Refresh", self.reload, "Read the bucket again.")

        self.f_about = QLineEdit()
        self.f_about.setPlaceholderText(
            "Optional: what this catalog contains, for its readers")
        self.f_about.textChanged.connect(lambda _text: self.update_buttons())

        self.f_prefix = QLineEdit()
        self.f_prefix.setPlaceholderText(
            "Optional: a folder in the catalog, e.g. transport/2026")
        self.f_prefix.setToolTip("The layers' own groups become folders "
                                 "inside this one.")
        self.f_prefix.textChanged.connect(lambda _text: self._show_target())

        self.f_format = QComboBox()
        _format_labels = {
            "fgb": "FlatGeobuf (.fgb): best for maps",
            "parquet": "GeoParquet (.parquet): smaller, best for analysis",
            "geojson": "GeoJSON (.geojson): interop only, not for web/heavy",
            "csv": "CSV (.csv): table only, geometry dropped",
        }
        for fmt in conversion.available_vector_formats():
            self.f_format.addItem(_format_labels.get(fmt, fmt), fmt)
        self.f_format.currentIndexChanged.connect(
            lambda _index: self._options_changed())
        self.f_crs = QgsProjectionSelectionWidget()
        self.f_crs.setOptionVisible(
            QgsProjectionSelectionWidget.CrsOption.CrsNotSet, True)
        self.f_crs.setNotSetText("Keep each layer's own CRS")
        self.f_crs.crsChanged.connect(lambda _crs: self._options_changed())
        self.f_versioning = QComboBox()
        self.f_versioning.addItem(
            "Manage versions (keep the previous version)", catalog.KEEP)
        self.f_versioning.addItem("Delete the previous version",
                                  catalog.REPLACE)
        self.f_versioning.currentIndexChanged.connect(
            lambda _index: self._options_changed())
        for field in (self.f_format, self.f_crs, self.f_versioning):
            field.setToolTip("Can be changed for each layer in the list below.")
        # Long choices must not hold the window wide: the help panel needs room.
        for combo in (self.f_catalog, self.f_format, self.f_versioning):
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(12)

        self.lbl_target = QLabel()
        self.lbl_target.setWordWrap(True)
        self.lbl_target.setStyleSheet("color:#666;")
        self.lbl_format_warn = QLabel()
        self.lbl_format_warn.setWordWrap(True)
        self.lbl_format_warn.setStyleSheet("color:#b36b00;")  # amber warning
        self.lbl_format_warn.setVisible(False)
        for i, (label, field) in enumerate((
                ("Bucket", self.f_bucket),
                ("Public URL (r2.dev or custom domain)", self.f_public),
                ("Catalog", self.f_catalog),
                ("Catalog description", self.f_about),
                ("Subfolder(s) (Prefix)", self.f_prefix),
                ("Default vector format (raster is always GeoTIFF)",
                 self.f_format),
                ("Default CRS", self.f_crs),
                ("Default Versioning - When a layer changed",
                 self.f_versioning))):
            grid.addWidget(QLabel(label), i, 0)
            grid.addWidget(field, i, 1, 1, 1 if field is self.f_catalog else 2)
        grid.addWidget(self.b_reload, 2, 2)
        grid.addWidget(self.lbl_target, 8, 0, 1, 3)
        grid.addWidget(self.lbl_format_warn, 9, 0, 1, 3)
        grid.setColumnStretch(1, 1)
        return box

    def _add_publish_buttons(self, row):
        """The arrow only chooses what a press on the button will do."""
        self.b_switch = _button("Export catalog to project...",
                                self._switch_project)
        self.b_copy = _button("Copy QLR URL", self._copy_qlr_url)
        self.b_publish = QToolButton()
        self.b_publish.clicked.connect(lambda _=False: self._publish_clicked())
        self._publish_menu = QMenu(self.b_publish)
        self.a_download = self._publish_menu.addAction(
            "Publish and download QLR")
        self.a_plain = self._publish_menu.addAction("Publish only")
        for action, download in ((self.a_download, True),
                                 (self.a_plain, False)):
            action.setCheckable(True)
            action.setChecked(self.settings.flag("download_qlr") == download)
            action.triggered.connect(
                lambda _=False, on=download: self._choose_download(on))
        font = self.b_publish.font()
        font.setBold(True)
        self.b_publish.setFont(font)
        self.b_cancel = _button("Cancel", self.cancel)
        self.b_publish.setMinimumSize(
            290, self.b_cancel.sizeHint().height() + 4)
        row.addWidget(self.b_switch)
        row.addWidget(self.b_copy)
        row.addWidget(self.b_publish)
        row.addWidget(self.b_cancel)

    def _build_right(self):
        right = QWidget()
        lay = QVBoxLayout(right)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._build_published(), 1)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setPlaceholderText("Details of the last action")
        self.log_view.setFixedHeight(110)
        lay.addWidget(self.log_view)
        return right

    def _build_published(self):
        box = QGroupBox("Published in this catalog")
        lay = QVBoxLayout(box)
        self.lbl_catalog = QLabel()
        self.lbl_catalog.setWordWrap(True)
        lay.addWidget(self.lbl_catalog)
        self.tree = PublishedTree(self)
        self.tree.itemSelectionChanged.connect(self.update_buttons)
        self.tree.moveAsked.connect(lambda moves: self._plan("move", moves))
        self.tree.renumberAsked.connect(
            lambda layer_id, numbers: self._plan("renumber", layer_id, numbers))
        self.tree.customContextMenuRequested.connect(self._tree_menu)
        lay.addWidget(self._build_waiting())
        lay.addWidget(self.tree, 1)
        self.b_move = _button(
            "Rename / move...", self._move_selected,
            "A layer, or a whole folder. Dragging in the list moves them too.")
        self.b_numbers = _button(
            "Version numbers...", self._edit_numbers, "Repair the version "
            "numbers of one layer. Dragging a version in the list does it too.")
        self.b_delete = _button(
            "Delete", self._delete_selected,
            "The selected versions, or whole layers with all their versions.")
        self.b_check = _button(
            "Check server", self._check, "Compare the catalog's list with the "
            "files that are really in the bucket.")
        row = QHBoxLayout()
        for b in (self.b_move, self.b_numbers, self.b_delete, self.b_check):
            row.addWidget(b)
        lay.addLayout(row)
        return box

    def _build_waiting(self):
        """The line that says how many changes wait for Publish."""
        self.waiting = QWidget()
        row = QHBoxLayout(self.waiting)
        row.setContentsMargins(0, 0, 0, 0)
        self.lbl_waiting = QLabel()
        self.lbl_waiting.setStyleSheet(
            "background:#fff1cc; color:#5c4400; padding:4px;")
        self.lbl_waiting.setToolTip("Until then, the bucket and the catalog "
                                    "cannot be switched.")
        row.addWidget(self.lbl_waiting, 1)
        self.b_undo = _button("Undo last", self._undo,
                              "Take back the last change.")
        self.b_discard = _button("Discard all", self._discard,
                                 "Back to what is on the server now.")
        row.addWidget(self.b_undo)
        row.addWidget(self.b_discard)
        self.waiting.hide()
        return self.waiting

    def log(self, text):
        self.log_view.appendPlainText("‎" + text)

    # ------------------------------------------------------------------ #
    #  destination
    # ------------------------------------------------------------------ #
    def _fill_from_settings(self):
        get = self.settings.get
        self.f_bucket.setText(str(get("bucket")))
        self.f_public.setText(str(get("public_url")))
        self.f_catalog.setEditText(str(get("catalog")))
        self.f_prefix.setText(str(get("prefix")))
        _set_data(self.f_format, get("vector_format"))
        self.f_crs.setCrs(QgsCoordinateReferenceSystem(str(get("crs"))))
        _set_data(self.f_versioning, get("versioning"))

    def values(self):
        """Everything in the Destination box, cleaned up, as settings."""
        name = self.f_catalog.currentText().strip()
        return {
            "bucket": self.f_bucket.text().strip(),
            "public_url": self.f_public.text().strip().rstrip("/"),
            "catalog": sanitize_name(name) if name else "",
            "prefix": "/".join(self._folders()),
            "vector_format": self.f_format.currentData(),
            "crs": self.f_crs.crs().authid(),
            "versioning": self.f_versioning.currentData(),
        }

    def _folders(self):
        return clean_path(self.f_prefix.text())

    def _where(self):
        """What R2Client and Catalog need to work on this catalog."""
        values = {**self.dlg.credentials(), **self.values()}
        values["folder"] = values["catalog"]
        values["make_qlr"] = self.dlg.f_qlr.isChecked()
        return values

    def _bucket_changed(self):
        """Every bucket has its own public address: bring back the known one."""
        bucket = self.f_bucket.text().strip()
        if self._seen and bucket != self._seen[0]:
            self.f_public.setText(self.settings.public_url_for_bucket(bucket))
        self._destination_changed()

    def _destination_changed(self):
        v = self.values()
        if self.f_catalog.currentText() != v["catalog"]:
            self.f_catalog.setEditText(v["catalog"])
        if self._task is None and self._seen != (
                v["bucket"], v["public_url"], v["catalog"]):
            self.reload()

    def _options_changed(self):
        self.picker.set_defaults(self.f_format.currentData(),
                                 self.f_crs.crs().authid(),
                                 self.f_versioning.currentData())
        self._show_format_warning()
        self.update_buttons()

    def _show_format_warning(self):
        """Warn when the default vector format is an interop-only one
        (GeoJSON / CSV). Per-layer overrides are labelled in the list below."""
        warning = conversion.INTEROP_FORMATS.get(self.f_format.currentData())
        self.lbl_format_warn.setText("\u26a0 " + warning if warning else "")
        self.lbl_format_warn.setVisible(bool(warning))

    def _details(self):
        """What the catalog itself remembers, besides its layers."""
        v = self.values()
        return {"name": v["catalog"], "retention": v["versioning"],
                "description": self.f_about.text().strip()}

    def _unsaved_details(self):
        """Is there something to save even if no layer is ticked?"""
        mine = self._details()
        del mine["name"]     # not something the user changed
        return bool(self.catalog and self.catalog.new_details(mine))

    def _other_catalog(self, where):
        """The description on screen may belong to the previous catalog."""
        place = (where["bucket"], where["catalog"])
        if place != self._about_of:
            self._about_of = place
            self._about_typed = self.f_about.isModified()
            self.f_about.setModified(False)

    def _show_about(self):
        """Show the open catalog's description, unless the user just typed
        another one. A description typed before a new name was chosen stays."""
        if self.f_about.isModified():
            return
        if self.catalog:
            self.f_about.setText(self.catalog.manifest.get("description") or "")
        elif self._about_typed:
            self.f_about.setModified(True)
        else:
            self.f_about.setText("")
        self._about_typed = False

    def _show_target(self):
        v = self.values()
        parts = [v["bucket"] or "bucket", v["catalog"] or "catalog",
                 *self._folders(), "layer groups", "layer"]
        self.lbl_target.setText(
            "Layers are stored in:  " + "  /  ".join(ltr(p) for p in parts))
        if self.catalog:
            self.picker.set_target(
                self.draft.planned, self._folders(),
                [rec["id"] for rec in self.draft.deleted_layers()])
        else:
            self.picker.set_target(None, self._folders())

    def reload(self):
        """Look at the bucket in the background. Never opens a message box."""
        where = self._where()
        self._seen = (where["bucket"], where["public_url"], where["catalog"])
        self._stop_looking()
        self._other_catalog(where)
        self.catalog = None
        self.lbl_status.setText("Ready.")
        self.log_view.clear()     # it was about another place or moment
        self._show_catalog()
        missing = r2_settings.missing(where, optional=("public_url", "catalog"))
        if missing:
            self.lbl_catalog.setText("Fill in: " + ", ".join(missing))
            return
        self.lbl_catalog.setText("Looking at the bucket...")

        def look(task):
            client = r2_client.R2Client(where)
            found, problem = None, ""
            if where["catalog"]:
                try:
                    found = Catalog.open(client, where["public_url"])
                    if found is None:
                        catalog.check_free(client)
                except CatalogError as exc:
                    problem = str(exc)
            return catalog.find_catalogs(client), found, problem

        def done(task):
            if task is not self._looking:
                return                    # the destination changed meanwhile
            self._looking = None
            if task.error:
                self.lbl_catalog.setText(
                    "The bucket could not be read. " + html.escape(task.error))
                return
            names, found, problem = task.result
            if not self._set_catalog(found):
                self.lbl_status.setText(_DROPPED)
            if self.catalog:      # every catalog has its own default
                _set_data(self.f_versioning, self.catalog.retention)
            self._list_catalogs(names)
            self._show_about()
            self._show_catalog(problem)

        self._looking = CallTask("R2 catalog - reading", look, done)
        QgsApplication.taskManager().addTask(self._looking)

    def _pending(self):
        """Do changes wait for Publish?"""
        return bool(self.draft and self.draft.pending)

    def _set_catalog(self, found):
        """The catalog was read. The waiting changes are put on it; returns
        False if that was impossible and they were dropped."""
        self.catalog = found
        had = self._pending()
        if found and had and self.draft.rebase(found):
            return True
        self.draft = Draft(found) if found else None
        return not had

    def may_close(self):
        """Ask before waiting changes get lost."""
        if self._pending():
            if not self._ask("Changes that were not published",
                             "These changes to the catalog were not published:",
                             self.draft.summary()[0],
                             "Close and discard them?"):
                return False
            self._discard()
        return True

    def _stop_looking(self):
        task, self._looking = self._looking, None
        if task is not None:
            task.cancel()

    def _list_catalogs(self, names):
        text = self.f_catalog.currentText()
        self.f_catalog.blockSignals(True)
        self.f_catalog.clear()
        self.f_catalog.addItems(sorted(names))
        self.f_catalog.setCurrentIndex(self.f_catalog.findText(text))
        self.f_catalog.setEditText(text)
        self.f_catalog.blockSignals(False)

    # ------------------------------------------------------------------ #
    #  running things in the background
    # ------------------------------------------------------------------ #
    def _start(self, title, fn, on_success):
        """Run fn(task) in a worker, then on_success(result) here."""
        def done(task):
            self._task = None
            self.progress.setValue(0)
            if task.cancelled:
                self.lbl_status.setText("Cancelled.")
            elif task.error:
                self.lbl_status.setText("Failed.")
                self.log("[X] " + task.error)
            else:
                self.lbl_status.setText("Ready.")
            self.update_buttons()
            if task.error:
                QMessageBox.warning(self, "Catalog", task.error)
            elif not task.cancelled:
                on_success(task.result)

        task = CallTask("R2 catalog - " + title, fn, done)
        task.logLine.connect(self.log)
        task.stageChanged.connect(self.lbl_status.setText)
        task.progressChanged.connect(lambda v: self.progress.setValue(int(v)))
        self._task = task
        self.lbl_status.setText(title + "...")
        self.update_buttons()
        QgsApplication.taskManager().addTask(task)

    def cancel(self):
        if self._task is not None:
            self.lbl_status.setText("Cancelling...")
            self._task.cancel()

    def close_down(self):
        """The window is closing."""
        self.cancel()
        self._stop_looking()
        self._seen = None         # look again when it is opened again
        self._clean_up()

    def _temp_dir(self):
        self._temp_dirs.append(tempfile.mkdtemp(prefix="r2catalog_"))
        return self._temp_dirs[-1]

    def _clean_up(self):
        while self._temp_dirs:
            shutil.rmtree(self._temp_dirs.pop(), ignore_errors=True)

    @staticmethod
    def _open_fresh(where, task):
        """Read the catalog again, to work on what is on the server now."""
        found = Catalog.open(r2_client.R2Client(where), where["public_url"],
                             task.log)
        if found is None:
            raise CatalogError("The catalog is no longer on the server.")
        found.make_qlr = where["make_qlr"]
        return found

    def _ask(self, title, text, lines=(), question=""):
        ok = QMessageBox.warning(
            self, title, "\n\n".join(
                x for x in (text, _preview(lines), question) if x),
            _YES | _CANCEL, _CANCEL) == _YES
        if not ok:
            self.lbl_status.setText("Cancelled.")
        return ok

    # ------------------------------------------------------------------ #
    #  publish
    # ------------------------------------------------------------------ #
    def _choose_download(self, on):
        self.a_download.setChecked(on)
        self.a_plain.setChecked(not on)
        self.settings.set("download_qlr", on)
        self.update_buttons()

    def _publish_clicked(self):
        if self.dlg.f_qlr.isChecked() and self.a_download.isChecked() \
                and (self.picker.checked() or self._pending()):
            self._publish_and_download()
        else:
            self.publish()

    def _publish_and_download(self):
        """Ask for the place first: the publish itself may take long."""
        if r2_settings.missing(self._where()):
            self.publish()            # it says what is missing
            return
        folder = str(self.settings.get("qlr_folder"))
        if not os.path.isdir(folder):
            folder = os.path.expanduser("~")
        path, _filter = QFileDialog.getSaveFileName(
            self, "Save the QLR of the whole catalog as",
            os.path.join(folder, self.values()["catalog"] + ".qlr"),
            "QGIS layer definition (*.qlr)")
        if not path:
            self.lbl_status.setText("Cancelled. Nothing was published.")
            return
        self.settings.set("qlr_folder", os.path.dirname(path))
        self.publish(path if path.lower().endswith(".qlr") else path + ".qlr")

    def publish(self, save_to=""):
        """save_to: where to save the catalog's QLR afterwards, if at all."""
        self._save_to = save_to
        where, folders = self._where(), self._folders()
        something = self.picker.checked() or self._pending()
        if not something and self._unsaved_details():
            self.log_view.clear()
            self._upload(where, [], self._details(), [])
            return
        missing = r2_settings.missing(where)
        reserved = [p for p in [where["catalog"], *folders]
                    if p in catalog.RESERVED]
        if missing or reserved or not something:
            QMessageBox.warning(
                self, "Catalog",
                "Fill in: " + ", ".join(missing) if missing else
                f"'{reserved[0]}' is a reserved name. Choose another one."
                if reserved else "Tick at least one layer.")
            return
        self._stop_looking()
        self.settings.update(where)
        self.settings.remember_public_url(where["bucket"], where["public_url"])
        self._seen = (where["bucket"], where["public_url"], where["catalog"])
        self.log_view.clear()
        self._clean_up()
        added, downloads = self.picker.added_sources(), self._temp_dir()

        def look(task):
            client = r2_client.R2Client(where)
            found = Catalog.open(client, where["public_url"], task.log)
            if found is None:
                catalog.check_free(client)
            return (found, *LayerPicker.collect_added(added, downloads, task))

        self._start("Looking at the catalog", look,
                    lambda r: self._confirm(where, folders, *r))

    def _confirm(self, where, folders, found, added, skipped):
        """Main thread: read the project layers and ask what has to be asked."""
        name, pending = where["catalog"], self._pending()
        if pending and not self._set_catalog(found):
            self._show_catalog()
            QMessageBox.warning(self, "Catalog", _DROPPED)
            return
        if pending and not self._confirm_changes():
            return
        if found is None and not self._ask(
                "New catalog", f"There is no catalog {ltr(name)} in the bucket "
                f"{ltr(where['bucket'])} yet.", question="Create it?"):
            return
        # The layers are published after the waiting changes were made.
        planned = self.draft.planned if pending else found
        details = self._details()
        retention = details["retention"]
        self.lbl_status.setText("Reading the project layers...")
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            jobs, unread = self.picker.collect_project(self._temp_dir())
        finally:
            QApplication.restoreOverrideCursor()
            self.lbl_status.setText("Ready.")
        jobs += added
        for job in jobs:
            job.put_under(folders)
        jobs, twice = split_duplicates(jobs)
        skipped = [f"{ltr(n)}: {why}" for n, why in skipped + unread + twice]
        for text in skipped:
            self.log("  [!] skipped: " + text)
        if not jobs and not pending:
            QMessageBox.warning(self, "Nothing to publish", _preview(skipped))
            return
        if skipped and not self._ask(
                "Some layers will be skipped", "These cannot be published:",
                skipped, f"Continue with the other {len(jobs)}?" if jobs else
                "Continue with the changes to the catalog only?"):
            return

        doomed, away = [], []
        deleted = [rec["id"] for rec in self.draft.deleted_layers()] \
            if pending else []
        for job in jobs:
            rec = planned.layer(job.layer_id_in_catalog) if planned else None
            if rec is None:
                continue
            if not rec.get("latest"):
                now = planned.layer(rec.get("moved_to"))
                if now and now.get("latest"):
                    away.append((job, f"{ltr(rec['id'])} → {ltr(now['id'])}"))
                elif rec["id"] in deleted:
                    away.append((job, f"{ltr(rec['id'])}: will be deleted"))
                continue
            if job.kind == rec["kind"] == "vector" \
                    and job.vector_format != rec["format"]:
                job.set_vector_format(rec["format"])
                self.log(f"{ltr(rec['id'])}: stays "
                         f"{FORMATS.get(rec['format'], rec['format'])}.")
            n = catalog.retired_by_publish(
                rec, catalog.retention_of(rec, retention, job.retention))
            if n:
                doomed.append(f"{ltr(rec['id'])}: version {n}")
        if away:
            as_new = self._ask_away([line for _job, line in away])
            if as_new is None:
                return
            if not as_new:
                left_out = [job for job, _line in away]
                jobs = [job for job in jobs if job not in left_out]
                if not jobs and not pending:
                    self.lbl_status.setText("Nothing was published.")
                    return
        if doomed and not self._ask(
                "Delete previous versions",
                "Layers that changed will be updated and the version they "
                "replace will be deleted:", doomed,
                "Projects that use these versions will not be able to load "
                "them. Continue?"):
            return

        def get_ready(task):
            b = found or Catalog.create(
                r2_client.R2Client(where), where["public_url"], log=task.log,
                **details)
            return b, b.public_problem()

        def ready(result):
            self._loaded(result[0])
            if result[1] and not self._ask(
                    "The public URL does not work",
                    "Readers cannot reach this catalog at its public URL "
                    f"({result[1]}).", question="Check that the URL belongs to "
                    "this bucket and that public access is enabled. The URL is "
                    "written into the published files, so a wrong one leaves "
                    "broken links.\n\nPublish anyway?"):
                return
            self._convert(where, jobs, details)

        self._start("Preparing the catalog", get_ready, ready)

    def _confirm_changes(self):
        """The one question about everything that was changed in the list."""
        lines, kinds = self.draft.summary()
        text = []
        if "move" in kinds:
            text.append(
                "Projects, maps and links that use the old address of a moved "
                "layer will stop loading it. To add versions to it later, give "
                "the layer in your project the same groups and name.")
        if "number" in kinds:
            text.append(
                "Projects and maps that use a version number that changed will "
                "get other data, or none, without any warning.")
        if "reuse" in kinds:
            text.append("Version numbers that were already used and deleted "
                        "will be used again.")
        if "delete" in kinds:
            text.append("What is deleted cannot be restored. Projects, maps "
                        "and links that use it will stop loading it.")
        return self._ask("Changes to the catalog",
                         "These changes will be made on the server:", lines,
                         "\n\n".join([*text, "Continue?"]))

    def _ask_away(self, lines):
        """Ticked layers whose barrel was moved, or will be deleted.
        True: start new ones, False: leave them out, None: stop."""
        answer = QMessageBox.question(
            self, "Layers that were moved or deleted",
            "These layers are ticked, but in the catalog they were moved or "
            "deleted:\n\n" + _preview(lines) + "\n\nTo add versions to a "
            "moved layer, give the layer in your project the same groups and "
            "name.\n\nPublish them again as new layers in their old place?\n"
            "No = leave them out this time.", _YES | _NO | _CANCEL, _NO)
        return None if answer == _CANCEL else answer == _YES

    def _convert(self, where, jobs, details):
        if not jobs:                  # only changes to the catalog
            self._upload(where, [], details, [])
            return
        work_dir = self._temp_dir()

        def converted(result):
            done, failed, lost = result
            if lost and not self._ask(
                    "Some features would be lost",
                    "The chosen format could not hold every feature. "
                    + FGB_HINT, lost, "Publish anyway?"):
                return
            prepared = []
            for job in done:
                try:
                    prepared.append(
                        layer_prepare.prepare_layer(job, work_dir, self.log))
                except Exception as exc:
                    failed.append(f"{ltr(job.display_name)}: {exc}")
                    self.log(f"  [X] {ltr(job.display_name)}: {exc}")
            if prepared or self._pending():
                self._upload(where, prepared, details, failed)
            else:
                self._report(None, failed)

        self._start("Converting",
                    lambda task: convert_jobs(task, jobs, work_dir, 0.4),
                    converted)

    def _upload(self, where, prepared, details, failed):
        """Make the waiting changes, then publish these layers."""
        save_to = self._save_to
        draft = self.draft if self._pending() else None

        def upload(task):
            b = self._open_fresh(where, task)
            done = {"catalog": b, "out": None, "left": [], "stopped": "",
                    "qlr": ""}
            start = 0.4 if prepared else 0.0
            if draft:
                done["left"] = draft.carry_out(
                    b, lambda f, text: task.stage(start + f * 0.2, text),
                    task.isCanceled)
            first = start + 0.2 if draft else start
            try:
                if prepared:
                    done["out"] = b.publish(
                        prepared, details, lambda f, text: task.stage(
                            first + f * (1 - first), text), task.isCanceled)
                else:
                    b.update_details(details)
            except Exception as exc:
                if not draft:
                    raise
                # The changes are on the server already, so this is not a
                # plain failure.
                done["stopped"] = "Cancelled." if isinstance(
                    exc, catalog.Cancelled) else str(exc)
            if save_to:
                done["qlr"] = _download_qlr(b, save_to)
            return done

        self._start("Publishing" if prepared or draft else "Saving", upload,
                    lambda done: self._published(done, draft, failed, save_to))

    def _published(self, done, draft, failed, save_to):
        made = draft.summary()[0] if draft else []
        if made:
            self.draft = None         # nothing waits any more
            self.log("Changes made in the catalog:")
            for line in made:
                self.log("  [~] " + line)
        self._loaded(done["catalog"])
        errors = failed + (done["out"]["errors"] if done["out"] else [])
        self._report(done["out"], errors, len(made))
        if done["stopped"]:
            self.log("  [X] " + done["stopped"])
            QMessageBox.warning(
                self, "Catalog", "The changes to the catalog were made, but "
                f"the rest was not published:\n{done['stopped']}")
        if done["left"]:
            QMessageBox.warning(
                self, "Catalog", "The changes were made, but not everything "
                "could be cleaned up. \"Check server\" shows what is left."
                "\n\n" + _preview(done["left"]))
        if done["qlr"]:
            self.log("  [X] QLR not saved: " + done["qlr"])
            QMessageBox.warning(
                self, "QLR file", "The catalog was updated, but the QLR file "
                f"could not be saved:\n{done['qlr']}")
        elif save_to:
            self.log("  [v] QLR saved: " + save_to)
            self.lbl_status.setText(
                f"{self.lbl_status.text()} · QLR saved: {ltr(save_to)}")

    def _report(self, out, errors, changes=0):
        parts = [f"Changes made: {changes}"] if changes else []
        if out or errors:
            parts += [f"{title}: {len((out or {}).get(key, []))}"
                      for title, key in (
                          ("New versions", "published"),
                          ("style only", "restyled"),
                          ("unchanged", "unchanged"), ("deleted", "deleted"))]
            parts.append(f"errors: {len(errors)}")
        text = " · ".join(parts) or "Catalog details saved."
        self.lbl_status.setText(text)
        self.log(text)
        if errors:
            QMessageBox.warning(self, "Catalog", "Some layers were not "
                                "published:\n\n" + _preview(errors))

    # ------------------------------------------------------------------ #
    #  what is published
    # ------------------------------------------------------------------ #
    def _loaded(self, found):
        """A catalog came back from the server: show it."""
        kept = self._set_catalog(found)
        if self.f_about.text().strip() == found.manifest.get("description"):
            self.f_about.setModified(False)     # it is saved now
        self._show_about()
        names = [self.f_catalog.itemText(i)
                 for i in range(self.f_catalog.count())]
        if found.client.prefix not in names:
            self._list_catalogs(names + [found.client.prefix])
        self._show_catalog()
        if not kept:
            QMessageBox.warning(self, "Catalog", _DROPPED)

    def _plan(self, action, *args):
        """Add a change to the draft. Publish carries it out."""
        if self._task is not None or self.catalog is None:
            return
        try:
            changed = getattr(self.draft, action)(*args)
        except CatalogError as exc:
            QMessageBox.warning(self, "Catalog", str(exc))
            return
        self._show_catalog()
        self.lbl_status.setText(
            "Nothing to change." if not changed else
            "Nothing has changed on the server yet. Publish makes the changes."
            if self._pending() else "Back to what is on the server.")

    def _undo(self):
        self.draft.undo()
        self._show_catalog()
        self.lbl_status.setText("The last change was taken back.")

    def _discard(self):
        self.draft.clear()
        self._show_catalog()
        self.lbl_status.setText("Back to what is on the server.")

    def _tree_menu(self, pos):
        menu = QMenu(self)
        action = menu.addAction("Copy URL")
        action.setEnabled(self._task is None
                          and len(self.tree.selectedItems()) == 1
                          and bool(self.tree.chosen_layer()))
        action.triggered.connect(lambda _=False: self._copy_url())
        for b in (self.b_move, self.b_numbers, self.b_delete):
            action = menu.addAction(b.text())
            action.setEnabled(b.isEnabled())
            action.triggered.connect(lambda _=False, b=b: b.click())
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _delete_selected(self):
        self._plan("delete", self.tree.chosen_versions())

    def _move_selected(self):
        nodes = self.tree.movable()
        layer_id = self.tree.chosen_layer()
        folders = self.tree.folders()
        if layer_id:
            rec = self.tree.catalog.layer(layer_id)
            dlg = MoveDialog(self, rec.get("name") or "",
                             "/".join(rec.get("group") or []), folders)
        elif len(nodes) == 1:
            dlg = MoveDialog(self, None, "/".join(nodes[0][1]), folders,
                             "Folder path")
        else:
            dlg = MoveDialog(self, None, "", folders, "Move into folder")
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        name, path = dlg.values()
        if layer_id:
            file_name = layer_id.rpartition("/")[2] \
                if name == rec.get("name") else sanitize_name(name)
            moves = {} if "/".join([*path, file_name]) == layer_id \
                else {layer_id: (path, name, file_name)}
        elif len(nodes) == 1:
            moves = self.tree.moves_of_folder(nodes[0][1], path)
        else:
            moves = self.tree.moves_to(nodes, path)
        self._plan("move", moves)

    def _edit_numbers(self):
        rec = self.tree.catalog.layer(self.tree.chosen_layer())
        dlg = NumbersDialog(self, rec)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._plan("renumber", rec["id"], *dlg.values())

    def _copy_qlr_url(self):
        url = self.catalog.url(catalog.CONNECTIONS_QLR)
        QApplication.clipboard().setText(url)
        self.lbl_status.setText("Copied: " + url)

    def _copy_url(self):
        """Of the selected layer (always its latest version) or version."""
        layer_id = self.tree.chosen_layer()
        rec = self.tree.catalog.layer(layer_id)
        if self.tree.selectedItems()[0] is not self.tree.row_of(layer_id):
            rec = catalog.version(rec, *self.tree.chosen_versions()[layer_id])
        url = self.catalog.url(rec["files"]["data"])
        QApplication.clipboard().setText(url)
        self.lbl_status.setText(
            ("Copied, as it will be after Publish: " if self._pending()
             else "Copied: ") + url)

    def _switch_project(self):
        """Point the project's layers at their copies in this catalog."""
        project = QgsProject.instance()
        original = project.fileName()
        where = "/".join([self.values()["catalog"], *self._folders()])
        dlg = project_switch.SwitchDialog(
            self, project_switch.matches(self.catalog, self._folders()),
            ltr(html.escape(where)), bool(original))
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        name = os.path.splitext(os.path.basename(original))[0] \
            or self.values()["catalog"]
        backup = copy = ""
        if dlg.action == "copy":
            copy = self._ask_project_path(
                "Save the switched project as", "copy_folder", name + "_R2")
            if not copy:
                return
        elif original:
            stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
            backup = self._ask_project_path(
                "Save a backup of the project as it is now", "backup_folder",
                f"{name}_לפני_R2_{stamp}")
            if not backup:
                return
            saved = project.write(backup)
            project.setFileName(original)
            if not saved:
                QMessageBox.warning(
                    self, "Export catalog to project", "The backup could not be saved, "
                    f"so nothing was switched.\n{project.error()}")
                return
        failed = project_switch.switch(dlg.chosen(), self)
        target = copy or (original if backup else "")
        saved = not target or project.write(target)
        self.picker.refresh()
        n = len(dlg.chosen()) - len(failed)
        text = f"{n} layer{'' if n == 1 else 's'} switched to the catalog."
        if copy:
            text += f" The open project is now the copy: {ltr(copy)}"
        elif backup:
            text += f" Backup: {ltr(backup)}"
        else:
            text += " The project has no file: save it yourself."
        self.log(text)
        for layer_name, why in failed:
            self.log(f"  [X] {layer_name}: {why}")
        self.lbl_status.setText(text)
        problems = [f"{a}: {b}" for a, b in failed]
        if not saved:
            problems.append(f"The project could not be saved as {target}: "
                            f"{project.error()}")
        if problems:
            QMessageBox.warning(self, "Export catalog to project",
                                "\n\n".join([text, _preview(problems)]))

    def _ask_project_path(self, title, key, name):
        """A path for a project file, never the open project's own file."""
        project = QgsProject.instance()
        folder = str(self.settings.get(key))
        if not os.path.isdir(folder):
            folder = project.absolutePath() or os.path.expanduser("~")
        ext = os.path.splitext(project.fileName())[1].lower()
        ext = ext if ext in (".qgz", ".qgs") else ".qgz"
        path, _filter = QFileDialog.getSaveFileName(
            self, title, os.path.join(folder, name + ext),
            "QGIS project (*.qgz *.qgs)")
        if not path:
            self.lbl_status.setText("Cancelled. Nothing was switched.")
            return ""
        if not path.lower().endswith((".qgz", ".qgs")):
            path += ext
        if project.fileName() and os.path.normcase(os.path.abspath(path)) \
                == os.path.normcase(os.path.abspath(project.fileName())):
            QMessageBox.warning(self, "Export catalog to project",
                                "That is the project file itself. Choose "
                                "another name. Nothing was switched.")
            return ""
        self.settings.set(key, os.path.dirname(path))
        return path

    def _check(self):
        where = self._where()

        def work(task):
            b = self._open_fresh(where, task)
            return b, b.audit(), b.public_problem()

        def done(result):
            self._loaded(result[0])
            found, unreachable = result[1:]
            text = "" if not unreachable else \
                f"Not reachable at its public URL:\n{unreachable}\n\n"
            for key, title in (
                    ("missing", "Listed in the catalog but not on the server"),
                    ("altered", "Changed on the server outside this plugin"),
                    ("stray", "Leftover version files that no list mentions")):
                if found[key]:
                    text += title + ":\n" + _preview(found[key]) + "\n\n"
            if not text:
                self.lbl_status.setText("The server matches the catalog.")
                return
            self.log(text.strip())
            if not found["stray"]:
                QMessageBox.warning(self, "Check server", text.strip())
            elif self._ask("Check server", text.strip(),
                           question="Delete the leftover files?"):
                self._start(
                    "Deleting leftovers",
                    lambda task: self._open_fresh(where, task).delete_strays(),
                    lambda r: self.log(f"Deleted {len(r[0])} file(s)."))

        self._start("Checking", work, done)

    # ------------------------------------------------------------------ #
    #  display
    # ------------------------------------------------------------------ #
    def _show_catalog(self, problem=""):
        b, v = self.catalog, self.values()
        name = f"<b>{ltr(html.escape(v['catalog']))}</b>"
        if b:
            count = len(self.draft.planned.layers())
            text = f"{name} · {count} layer{'' if count == 1 else 's'}"
        elif problem:
            text = f"<span style='color:#b00020'>{html.escape(problem)}</span>"
        elif v["catalog"]:
            text = (f"{name} does not exist yet. It will be created when you "
                    "publish.")
        elif self.f_catalog.count():
            text = ("Choose one of the catalogs of this bucket, or type a new "
                    "name.")
        else:
            text = "This bucket has no catalogs yet. Type a name for a new one."
        self.lbl_catalog.setText(text)

        self.tree.show_draft(self.draft if b else None)
        self._show_target()
        self.update_buttons()

    def update_buttons(self):
        idle = self._task is None
        self.progress.setVisible(not idle)
        ready = idle and self.catalog is not None
        count = len(self.picker.checked())
        changes = len(self.draft.summary()[0]) if self._pending() else 0
        some = f"{changes} change{'' if changes == 1 else 's'}"
        what = f"{count}" if not changes else some if not count else \
            f"{count} layer{'' if count == 1 else 's'}, {some}"
        details_only = not count and not changes and self._unsaved_details()
        qlr = self.dlg.f_qlr.isChecked()
        no_qlr = "The QLR file is turned off in the Settings tab."
        choice = qlr and not details_only       # there is something to choose
        mode = QToolButton.ToolButtonPopupMode
        self.b_publish.setPopupMode(
            mode.MenuButtonPopup if choice else mode.DelayedPopup)
        self.b_publish.setMenu(self._publish_menu if choice else None)
        chosen = self.a_download if self.a_download.isChecked() \
            else self.a_plain
        self.b_publish.setText(
            "Save catalog details" if details_only else
            f"{chosen.text() if qlr else 'Publish'} ({what})")
        self.b_publish.setToolTip(
            no_qlr if not qlr else "" if details_only else
            ("First choose where to save the QLR of the whole catalog."
             if chosen is self.a_download else "No file is saved.")
            + "\nThe arrow switches between the two ways to publish.")
        self.b_publish.setEnabled(
            idle and bool(count or changes or details_only))
        self.waiting.setVisible(bool(changes))
        self.lbl_waiting.setText(
            f"{some} wait{'s' if changes == 1 else ''} for Publish")
        for b in (self.b_undo, self.b_discard):
            b.setEnabled(idle)
        for field in (self.f_bucket, self.f_catalog):    # they belong here
            field.setEnabled(not changes)
        self.b_cancel.setEnabled(not idle)
        for w in (self.box_destination, self.picker):
            w.setEnabled(idle)
        self.b_check.setEnabled(ready)
        self.b_switch.setEnabled(ready and not changes)
        self.b_switch.setToolTip(
            "First publish or discard the changes that wait." if changes else
            "Point the project's layers at their copies in this catalog. "
            "Shows the list first.")
        self.b_copy.setEnabled(ready and qlr)
        self.b_copy.setToolTip(
            "The address of one QLR file with all the layers of the catalog."
            if qlr else no_qlr)
        self.b_delete.setEnabled(ready and bool(self.tree.chosen_versions()))
        self.b_move.setEnabled(ready and bool(self.tree.movable()))
        self.b_numbers.setEnabled(ready and bool(self.tree.chosen_layer()))
        self.tree.setDragEnabled(ready)


def _download_qlr(opened, path):
    """Save the catalog's QLR to a local file. Returns what went wrong.
    The layers are already published, so this must not look like a failure."""
    try:
        raw, _etag = opened.client.get_bytes(catalog.CONNECTIONS_QLR)
        if raw is None:
            return "it is not on the server."
        with open(path, "wb") as fh:
            fh.write(raw)
    except Exception as exc:
        return str(exc)
    return ""


def _preview(lines, limit=12):
    text = "\n".join("‎  • " + line for line in lines[:limit])
    if len(lines) > limit:
        text += f"\n  …and {len(lines) - limit} more"
    return text
