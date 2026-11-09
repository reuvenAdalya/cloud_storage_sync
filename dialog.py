# -*- coding: utf-8 -*-
"""Main plugin dialog (two tabs) built entirely in code (no .ui file).

Tab 1 (Sync): choose layers, CRS, local copy / mirror / outputs, run + progress.
Tab 2 (Settings): R2 / S3 server parameters, connection test, install boto3.

Non-ASCII (e.g. Hebrew) names of folders, files, layers and groups are fully
supported in the produced QLR / CSV / object keys. The UI itself is English.
"""

import os
import shutil
import tempfile

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QBrush, QColor
from qgis.PyQt.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QTabWidget, QWidget,
    QLabel, QLineEdit, QPushButton, QCheckBox, QTreeWidget, QTreeWidgetItem,
    QListWidget, QListWidgetItem, QPlainTextEdit, QProgressBar, QGroupBox,
    QFileDialog, QMessageBox, QFrame, QTableWidget, QTableWidgetItem,
    QHeaderView, QAbstractItemView, QComboBox,
)
from qgis.core import (
    QgsProject, QgsApplication, QgsMapLayer,
    QgsLayerTreeGroup, QgsLayerTreeLayer,
    QgsProviderRegistry,
)
from qgis.gui import QgsProjectionSelectionWidget

from .r2_settings import R2Settings
from . import r2_client
from . import conversion
from . import layer_collector
from . import qlr_builder
from . import csv_builder
from . import server_view
from .sync_task import SyncTask, MirrorTask

_USER_ROLE = Qt.ItemDataRole.UserRole


class R2SyncDialog(QDialog):

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.settings = R2Settings()
        self._task = None
        self._mirror_task = None
        self._work_dir = None
        self._cleanup_dirs = []
        self._cleanup_files = []
        self._external_paths = []   # list of (path, is_folder)
        self._url_entries = []      # list of (url, group_parts)

        # results captured across stages (sync -> qlr/csv -> mirror)
        self._jobs = []
        self._uploaded = []
        self._deleted = []
        self._errors = []
        self._active_full_keys = set()
        self._mirror_requested = False
        self._qlr_remote_url = None

        # Tracks the bucket name last seen by _on_bucket_changed, so per-bucket
        # Public URL auto-fill fires only on a real bucket change — never on a
        # plain focus-out, which would otherwise clobber a URL you just typed.
        self._last_seen_bucket = None

        # When True, _on_tree_item_changed skips the remote-layer warning.
        # Used during programmatic tree refreshes so we don't pop a dialog
        # while the UI is still being built.
        self._suppress_remote_warning = False

        # Set once the user has acknowledged the "you're syncing remote
        # layers" warning for this dialog session. Prevents 90 pop-ups on
        # projects with 90 remote layers — the warning is generic anyway,
        # not per-layer.
        self._remote_warning_acknowledged = False

        self.setWindowTitle("R2 Spatial Sync")
        self.resize(1040, 680)
        self.setMinimumSize(640, 480)

        tabs = QTabWidget()
        tabs.addTab(self._build_main_tab(), "Sync")
        tabs.addTab(self._build_settings_tab(), "Settings")

        root = QVBoxLayout(self)
        root.addWidget(tabs)

        self._refresh_layer_tree()
        self._load_settings_into_fields()
        self._update_boto3_status()

    # ================================================================= #
    #  MAIN TAB
    # ================================================================= #
    def _build_main_tab(self):
        """Two-column scrollable tab: form on the left, Server contents on the right."""
        from qgis.PyQt.QtWidgets import QScrollArea, QSplitter

        # The form column (everything that used to be the whole tab).
        form_widget = QWidget()
        lay = QVBoxLayout(form_widget)

        # --- destination (bucket / sub-folder) ------------------------
        # Bucket and Prefix live here on the Sync tab (not Settings) because
        # they are per-run choices: you routinely switch bucket or sub-folder
        # between syncs. The rest of the server credentials stay on Settings.
        dest_box = QGroupBox("Destination")
        dest_grid = QGridLayout(dest_box)
        self.f_bucket = QLineEdit()
        self.f_bucket.setPlaceholderText("R2 bucket name")
        # Public URL lives next to the bucket on purpose: Cloudflare assigns a
        # distinct pub-<hash>.r2.dev to each bucket and it can't be derived, so
        # a bucket and its public URL are a matched pair the user must keep in
        # sync. Keeping them apart (on Settings) is what caused stale-URL links.
        self.f_public = QLineEdit()
        self.f_public.setPlaceholderText("https://pub-xxxx.r2.dev  or a custom domain")
        self.f_public.setToolTip(
            "Cloudflare → R2 → your bucket → Settings → Public access → "
            "R2.dev subdomain. This is NOT the S3 API endpoint, and it is "
            "unique per bucket.")
        self.f_prefix = QLineEdit()
        self.f_prefix.setPlaceholderText("Optional — sub-folder inside the bucket")
        dest_grid.addWidget(QLabel("Bucket"), 0, 0)
        dest_grid.addWidget(self.f_bucket, 0, 1)
        dest_grid.addWidget(QLabel("Public URL (r2.dev)"), 1, 0)
        dest_grid.addWidget(self.f_public, 1, 1)
        dest_grid.addWidget(QLabel("Prefix (subfolder)"), 2, 0)
        dest_grid.addWidget(self.f_prefix, 2, 1)

        # Vector output format. FlatGeobuf streams best for interactive maps;
        # GeoParquet is compact (ZSTD) and great for analytics/interop. Rasters
        # are always COG regardless. The GeoParquet option is disabled when
        # this GDAL build lacks the Arrow/Parquet driver.
        self.cmb_vformat = QComboBox()
        self.cmb_vformat.addItem(
            "FlatGeobuf (.fgb) — best for map streaming", "fgb")
        self.cmb_vformat.addItem(
            "GeoParquet (.parquet) — compact, analytics-friendly", "parquet")
        if not conversion.parquet_driver_available():
            pidx = self.cmb_vformat.findData("parquet")
            if pidx >= 0:
                self.cmb_vformat.setItemText(
                    pidx, "GeoParquet — unavailable (no Parquet driver in "
                          "this GDAL build)")
                item = self.cmb_vformat.model().item(pidx)
                if item is not None:
                    item.setEnabled(False)
            self.cmb_vformat.setCurrentIndex(self.cmb_vformat.findData("fgb"))
        self.cmb_vformat.setToolTip(
            "Vector layers only. FlatGeobuf = spatial index, ideal for "
            "streaming map layers over /vsicurl/. GeoParquet = columnar + "
            "ZSTD, smaller files and direct analytics (DuckDB/GeoPandas).")
        dest_grid.addWidget(QLabel("Vector format"), 3, 0)
        dest_grid.addWidget(self.cmb_vformat, 3, 1)
        lay.addWidget(dest_box)
        # Per-bucket memory: when the bucket name changes, restore the Public
        # URL we cached for that bucket so you never look it up twice.
        self.f_bucket.editingFinished.connect(self._on_bucket_changed)

        # --- layer selection ------------------------------------------
        sel_box = QGroupBox("Layers to sync")
        sel_lay = QVBoxLayout(sel_box)

        self.layer_tree = QTreeWidget()
        self.layer_tree.setHeaderHidden(True)
        self.layer_tree.itemChanged.connect(self._on_tree_item_changed)
        sel_lay.addWidget(QLabel("Project layers (check the ones to include; "
                                 "groups become folders on the server):"))
        sel_lay.addWidget(self.layer_tree)

        btn_row = QHBoxLayout()
        b_refresh = QPushButton("Refresh from project")
        b_refresh.clicked.connect(self._refresh_layer_tree)
        b_files = QPushButton("Add files...")
        b_files.clicked.connect(self._add_files)
        b_folder = QPushButton("Add folder...")
        b_folder.clicked.connect(self._add_folder)
        b_urls = QPushButton("Add URLs...")
        b_urls.setToolTip("Paste a list of https:// links to GIS files "
                          "(ZIP, KML, GeoJSON, ...) and queue them for sync.")
        b_urls.clicked.connect(self._add_urls)
        for b in (b_refresh, b_files, b_folder, b_urls):
            btn_row.addWidget(b)
        sel_lay.addLayout(btn_row)

        # --- "Other layers" panel: files, folders, and URLs queued for sync
        # in addition to the ticked project layers.
        sel_lay.addWidget(QLabel("Other layers added (files / folders / URLs):"))
        self.lst_externals = QListWidget()
        self.lst_externals.setMaximumHeight(110)
        sel_lay.addWidget(self.lst_externals)

        ext_btn_row = QHBoxLayout()
        b_rm_one = QPushButton("Remove selected")
        b_rm_one.clicked.connect(self._remove_selected_external)
        b_clear_ext = QPushButton("Clear all")
        b_clear_ext.setToolTip("Forget every entry in the 'Other layers' list.")
        b_clear_ext.clicked.connect(self._clear_externals)
        ext_btn_row.addWidget(b_rm_one)
        ext_btn_row.addWidget(b_clear_ext)
        ext_btn_row.addStretch(1)
        sel_lay.addLayout(ext_btn_row)

        lay.addWidget(sel_box)

        # --- options --------------------------------------------------
        opt_box = QGroupBox("Options")
        opt = QGridLayout(opt_box)

        self.cb_reproject = QCheckBox("Reproject to a target CRS "
                                      "(default: keep as-is)")
        self.cb_reproject.toggled.connect(
            lambda c: self.crs_widget.setEnabled(c))
        self.crs_widget = QgsProjectionSelectionWidget()
        self.crs_widget.setEnabled(False)
        opt.addWidget(self.cb_reproject, 0, 0)
        opt.addWidget(self.crs_widget, 0, 1)

        self.cb_keep_local = QCheckBox("Keep a local copy of the converted layers")
        self.cb_keep_local.toggled.connect(
            lambda c: self.local_dir_edit.setEnabled(c) or
            self.b_local_dir.setEnabled(c))
        self.local_dir_edit = QLineEdit()
        self.local_dir_edit.setPlaceholderText("Local destination folder...")
        self.local_dir_edit.setEnabled(False)
        self.b_local_dir = QPushButton("Browse...")
        self.b_local_dir.setEnabled(False)
        self.b_local_dir.clicked.connect(self._pick_local_dir)
        opt.addWidget(self.cb_keep_local, 1, 0)
        loc_row = QHBoxLayout()
        loc_row.addWidget(self.local_dir_edit)
        loc_row.addWidget(self.b_local_dir)
        loc_w = QWidget()
        loc_w.setLayout(loc_row)
        opt.addWidget(loc_w, 1, 1)

        self.cb_qlr = QCheckBox(
            "Create QLR — this run only (just the layers in this upload)")
        self.cb_qlr.setChecked(True)
        self.cb_csv = QCheckBox("Create and upload a CSV (layer names + URLs)")
        self.cb_csv.setChecked(True)
        opt.addWidget(self.cb_qlr, 2, 0)
        opt.addWidget(self.cb_csv, 2, 1)

        self.cb_qlr_merged = QCheckBox(
            "Create MERGED QLR — accumulates every layer ever uploaded "
            "(updates symbology for re-synced layers)")
        self.cb_qlr_merged.setChecked(True)
        opt.addWidget(self.cb_qlr_merged, 3, 0, 1, 2)

        # Open the uploaded QLR in the system browser after a successful sync,
        # so the user sees the server's download dialog and can confirm the
        # file is reachable end-to-end. Defaults to the MERGED QLR when both
        # are produced, since that's usually the more useful artefact.
        self.cb_open_qlr = QCheckBox(
            "Open the uploaded QLR in the system browser when done "
            "(prefers MERGED if available)")
        self.cb_open_qlr.setChecked(True)
        opt.addWidget(self.cb_open_qlr, 4, 0, 1, 2)
        # Disable + uncheck "open" automatically when no QLR is produced.
        self.cb_qlr.toggled.connect(self._on_qlr_toggle)
        self.cb_qlr_merged.toggled.connect(self._on_qlr_toggle)
        self._on_qlr_toggle(True)

        # "Symbology only" — for updating the QLR without re-uploading data.
        # Skips FGB/COG conversion & upload, keeps QLR/CSV rebuild + merge.
        # Also implicitly disables MIRROR (nothing was uploaded, so we
        # can't tell what would be an orphan).
        self.cb_symbology_only = QCheckBox(
            "Skip data conversion & upload — refresh QLR / CSV only "
            "(use when the layer data hasn't changed, only its symbology)")
        self.cb_symbology_only.setStyleSheet("color:#2b5d8a;")
        self.cb_symbology_only.toggled.connect(self._on_symbology_only_toggle)
        opt.addWidget(self.cb_symbology_only, 5, 0, 1, 2)

        # MIRROR sits at the bottom because it is destructive. Confirmed
        # again on Run, and shows a warning the moment the user enables it.
        self.cb_mirror = QCheckBox("MIRROR mode — delete server objects "
                                   "not in this upload")
        self.cb_mirror.setStyleSheet("color:#b00020; font-weight:bold;")
        self.cb_mirror.toggled.connect(self._on_mirror_toggle)
        opt.addWidget(self.cb_mirror, 6, 0, 1, 2)

        lay.addWidget(opt_box)

        # --- run / progress ------------------------------------------
        run_row = QHBoxLayout()
        self.b_run = QPushButton("Start sync")
        self.b_run.clicked.connect(self._on_run)
        self.b_cancel = QPushButton("Cancel")
        self.b_cancel.setEnabled(False)
        self.b_cancel.clicked.connect(self._on_cancel)
        run_row.addWidget(self.b_run)
        run_row.addWidget(self.b_cancel)
        lay.addLayout(run_row)

        self.status_lbl = QLabel("Ready.")
        lay.addWidget(self.status_lbl)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        lay.addWidget(self.progress)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumHeight(140)
        lay.addWidget(self.log_view)

        lay.addStretch(1)

        # Right column: Server contents panel.
        server_panel = self._build_server_panel()

        # Wrap the form column in a scroll area so nothing gets clipped when
        # the dialog is shorter than the form (typical on small screens).
        form_scroll = QScrollArea()
        form_scroll.setWidgetResizable(True)
        form_scroll.setFrameShape(QFrame.Shape.NoFrame)
        form_scroll.setWidget(form_widget)

        # Two-column layout. QSplitter lets the user resize the divider.
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(form_scroll)
        splitter.addWidget(server_panel)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([520, 360])

        # Tab container wraps the splitter so the splitter itself respects
        # the tab's available space.
        container = QWidget()
        outer = QVBoxLayout(container)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(splitter)
        return container

    def _build_server_panel(self):
        """Right-hand column: 'Server contents' table + refresh button.

        Always visible (no longer collapsible). Manual refresh only — no
        network calls until the user clicks the button.
        """
        srv_box = QGroupBox("Server contents")
        srv_lay = QVBoxLayout(srv_box)

        srv_hint = QLabel(
            "Inspect what is currently in the bucket. The Status column "
            "shows how each object relates to the layers you selected. "
            "Foreign files (non-managed extensions) are never touched by "
            "sync or MIRROR.")
        srv_hint.setWordWrap(True)
        srv_hint.setStyleSheet("color:#666;")
        srv_lay.addWidget(srv_hint)

        srv_btn_row = QHBoxLayout()
        self.b_srv_refresh = QPushButton("Refresh from server")
        self.b_srv_refresh.clicked.connect(self._refresh_server_view)
        srv_btn_row.addWidget(self.b_srv_refresh)
        srv_lay.addLayout(srv_btn_row)

        self.lbl_srv_summary = QLabel("Not loaded.")
        self.lbl_srv_summary.setWordWrap(True)
        self.lbl_srv_summary.setStyleSheet("color:#666;")
        srv_lay.addWidget(self.lbl_srv_summary)

        self.tbl_server = QTableWidget(0, 4)
        self.tbl_server.setHorizontalHeaderLabels(
            ["Path", "Size", "Last modified", "Status"])
        self.tbl_server.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_server.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_server.setAlternatingRowColors(True)
        self.tbl_server.verticalHeader().setVisible(False)
        hdr = self.tbl_server.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        srv_lay.addWidget(self.tbl_server, 1)   # table takes the remaining space

        return srv_box


    # ================================================================= #
    #  SETTINGS TAB
    # ================================================================= #
    def _build_settings_tab(self):
        from qgis.PyQt.QtWidgets import QScrollArea
        inner = QWidget()
        lay = QVBoxLayout(inner)

        box = QGroupBox("R2 / S3 server parameters")
        grid = QGridLayout(box)

        self.f_endpoint = QLineEdit()
        self.f_endpoint.setPlaceholderText(
            "https://<account-id>.r2.cloudflarestorage.com")
        self.f_access = QLineEdit()
        self.f_secret = QLineEdit()
        self.f_secret.setEchoMode(QLineEdit.EchoMode.Password)
        self.f_region = QLineEdit()

        rows = [
            ("R2_ENDPOINT", self.f_endpoint),
            ("AWS_ACCESS_KEY_ID", self.f_access),
            ("AWS_SECRET_ACCESS_KEY", self.f_secret),
            ("AWS_DEFAULT_REGION", self.f_region),
        ]
        for i, (label, field) in enumerate(rows):
            grid.addWidget(QLabel(label), i, 0)
            grid.addWidget(field, i, 1)
        lay.addWidget(box)

        warn = QLabel("Note: the Secret Access Key is stored in QSettings as "
                      "plain text. For R2, set the Endpoint with your account "
                      "ID; Region is usually \"auto\".")
        warn.setWordWrap(True)
        warn.setStyleSheet("color:#666;")
        lay.addWidget(warn)

        btn_row = QHBoxLayout()
        b_save = QPushButton("Save settings")
        b_save.clicked.connect(self._save_settings)
        b_test = QPushButton("Test connection")
        b_test.clicked.connect(self._test_connection)
        btn_row.addWidget(b_save)
        btn_row.addWidget(b_test)
        lay.addLayout(btn_row)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        lay.addWidget(sep)

        boto3_info = QLabel(
            "This plugin needs the boto3 library to talk to R2. Because pip is "
            "often blocked inside QGIS, the plugin downloads boto3's wheels "
            "directly from PyPI into its own folder (no pip, no admin rights, "
            "no changes to your QGIS Python). An internet connection is "
            "required only for this one-time download.\n\n"
            "Important: while the download runs, the QGIS window may appear "
            "frozen for one to two minutes. This is normal — do not close "
            "QGIS or click anything until the dialog reports completion.")
        boto3_info.setWordWrap(True)
        boto3_info.setStyleSheet("color:#666;")
        lay.addWidget(boto3_info)

        self.boto3_lbl = QLabel()
        self.boto3_lbl.setWordWrap(True)
        lay.addWidget(self.boto3_lbl)

        boto3_btns = QHBoxLayout()
        self.b_install_boto3 = QPushButton("Download boto3 (one-time setup)")
        self.b_install_boto3.clicked.connect(self._install_boto3)
        self.b_reinstall_boto3 = QPushButton("Reinstall / clear cache")
        self.b_reinstall_boto3.clicked.connect(self._reinstall_boto3)
        boto3_btns.addWidget(self.b_install_boto3)
        boto3_btns.addWidget(self.b_reinstall_boto3)
        lay.addLayout(boto3_btns)

        # small progress strip used only by the bootstrap downloader
        self.boto3_progress = QProgressBar()
        self.boto3_progress.setRange(0, 100)
        self.boto3_progress.setValue(0)
        self.boto3_progress.setVisible(False)
        lay.addWidget(self.boto3_progress)

        lay.addStretch(1)

        # Wrap in a scroll area so smaller dialog heights still expose every field.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(inner)
        return scroll

    # ================================================================= #
    #  Layer tree handling
    # ================================================================= #
    def _refresh_layer_tree(self):
        self._suppress_remote_warning = True
        try:
            self.layer_tree.blockSignals(True)
            self.layer_tree.clear()
            root = QgsProject.instance().layerTreeRoot()
            self._populate_tree(root, self.layer_tree.invisibleRootItem())
            # Group items use ItemIsAutoTristate, but that flag only reacts
            # to user clicks. Compute the correct group state from the
            # leaves we just created.
            self._recompute_group_tristate(
                self.layer_tree.invisibleRootItem())
            self.layer_tree.expandAll()
            self.layer_tree.blockSignals(False)
        finally:
            self._suppress_remote_warning = False

        # If any leaves were created already-checked (future-proofing for
        # state restoration), warn once for the lot.
        pre_checked = self._collect_remote_vector_leaves(
            self.layer_tree.invisibleRootItem())
        pre_checked = [it for it in pre_checked
                       if it.checkState(0) == Qt.CheckState.Checked]
        if pre_checked:
            names = [it.text(0) for it in pre_checked]
            if not self._confirm_remote_layers_bulk(names):
                # Uncheck them — user declined.
                self.layer_tree.blockSignals(True)
                for it in pre_checked:
                    it.setCheckState(0, Qt.CheckState.Unchecked)
                self.layer_tree.blockSignals(False)

    def _populate_tree(self, node, parent_item):
        for child in node.children():
            if isinstance(child, QgsLayerTreeGroup):
                item = QTreeWidgetItem(parent_item, [child.name()])
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable
                              | Qt.ItemFlag.ItemIsAutoTristate)
                item.setCheckState(0, Qt.CheckState.Unchecked)
                self._populate_tree(child, item)
            elif isinstance(child, QgsLayerTreeLayer):
                layer = child.layer()
                if layer is None:
                    continue
                if layer.type() not in (QgsMapLayer.VectorLayer,
                                        QgsMapLayer.RasterLayer):
                    continue

                is_file_based = self._layer_is_file_based(layer)
                is_vector = (layer.type() == QgsMapLayer.VectorLayer)

                # Vector layers: file-based and remote both selectable
                # (remote ones get a "remote" tag + warning on select).
                # Raster layers: only file-based are selectable; remote
                # rasters are disabled because COG export needs explicit
                # extent / resolution we don't collect.
                if is_file_based:
                    label = layer.name()
                elif is_vector:
                    label = f"{layer.name()}  [remote — needs confirmation]"
                else:
                    label = f"{layer.name()}  (remote raster — cannot convert)"

                item = QTreeWidgetItem(parent_item, [label])

                if is_file_based or is_vector:
                    item.setFlags(item.flags()
                                  | Qt.ItemFlag.ItemIsUserCheckable)
                    # Default: match the layer's current visibility in the
                    # QGIS layer tree, so layers the user is actively working
                    # with are pre-selected for sync.
                    initial_state = (Qt.CheckState.Checked
                                     if child.isVisible()
                                     else Qt.CheckState.Unchecked)
                    item.setCheckState(0, initial_state)
                    item.setData(0, _USER_ROLE, layer.id())
                    if not is_file_based:
                        # Tag remote vectors so we can spot them later
                        # without re-checking the provider.
                        item.setData(0, _USER_ROLE + 1, "remote_vector")
                        item.setForeground(0, QBrush(QColor("#a05a00")))
                        item.setToolTip(
                            0, "This vector layer lives on a remote source "
                            "(database / web service / memory). The plugin "
                            "will download all features into a temporary "
                            "GeoPackage before converting to FlatGeobuf. "
                            "Large layers may take a long time.")
                else:
                    # Non file-based raster — disabled.
                    flags = item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable
                    flags &= ~Qt.ItemFlag.ItemIsSelectable
                    item.setFlags(flags)
                    item.setForeground(0, QBrush(QColor("#888888")))
                    item.setToolTip(
                        0, "Remote raster sources (WMS / XYZ / etc.) cannot "
                        "be exported to COG without an explicit extent and "
                        "resolution, which this plugin does not collect.")

    def _layer_is_file_based(self, layer):
        """True iff the layer's data source resolves to an existing local file."""
        try:
            provider = layer.dataProvider().name()
            uri = layer.dataProvider().dataSourceUri()
            parts = QgsProviderRegistry.instance().decodeUri(provider, uri)
        except Exception:
            return False
        path = parts.get("path")
        return bool(path) and os.path.exists(path)

    def _on_tree_item_changed(self, item, column):
        # Leaf item (an individual layer): check if it's a remote vector
        # being turned on, and confirm with the user.
        if item.childCount() == 0:
            if (item.checkState(0) == Qt.CheckState.Checked
                    and self._is_remote_vector_item(item)
                    and not self._suppress_remote_warning):
                if not self._confirm_remote_layer(item.text(0)):
                    # User declined — revert silently.
                    self.layer_tree.blockSignals(True)
                    item.setCheckState(0, Qt.CheckState.Unchecked)
                    self.layer_tree.blockSignals(False)
            return

        # Group item: propagate to children, but if turning a group ON would
        # tick remote-vector leaves, ask once for the lot.
        self.layer_tree.blockSignals(True)
        state = item.checkState(0)
        if state == Qt.CheckState.Checked:
            remote_children = self._collect_remote_vector_leaves(item)
            if remote_children and not self._suppress_remote_warning:
                if not self._confirm_remote_layers_bulk(
                        [c.text(0) for c in remote_children]):
                    # User declined — set children that ARE remote back to
                    # unchecked while still ticking the file-based ones.
                    self._set_children_state(item, state, skip=remote_children)
                    self.layer_tree.blockSignals(False)
                    return
        if state != Qt.CheckState.PartiallyChecked:
            self._set_children_state(item, state)
        self.layer_tree.blockSignals(False)

    def _is_remote_vector_item(self, item):
        """True iff the tree item was tagged 'remote_vector' during populate."""
        return item.data(0, _USER_ROLE + 1) == "remote_vector"

    def _collect_remote_vector_leaves(self, item):
        """Walk descendants of a group item and return remote-vector leaves."""
        out = []

        def walk(node):
            for i in range(node.childCount()):
                child = node.child(i)
                if child.childCount() == 0:
                    if self._is_remote_vector_item(child):
                        out.append(child)
                else:
                    walk(child)

        walk(item)
        return out

    def _confirm_remote_layer(self, layer_name):
        """Called when a single remote-vector row is ticked.

        Shows the generic remote-layer warning at most once per dialog
        session. `layer_name` is accepted for API compatibility but is
        no longer surfaced — one warning covers every remote layer the
        user ticks in this session.
        """
        return self._confirm_remote_generic()

    def _confirm_remote_layers_bulk(self, names):
        """Called when a group with remote-vector children is ticked.

        Same generic one-shot warning as _confirm_remote_layer. Argument
        kept for API compatibility.
        """
        return self._confirm_remote_generic()

    def _confirm_remote_generic(self):
        """Show the remote-layer warning at most once per dialog session.

        Returns True once acknowledged. This is the single point every
        per-layer / per-group check funnels through — 90 remote layers
        get one dialog, not 90.
        """
        if self._remote_warning_acknowledged:
            return True
        ans = QMessageBox.warning(
            self, "Remote layers selected",
            "Some of the selected layers are not local files — they live "
            "on remote sources (databases, web services, or in-memory). "
            "For each such layer the plugin will download all its features "
            "into a temporary GeoPackage before converting to FlatGeobuf.\n\n"
            "Large remote layers can significantly slow the sync process "
            "down.\n\n"
            "This warning will not be shown again for this dialog session — "
            "click OK to continue including remote layers in the sync.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Ok)
        acknowledged = (ans == QMessageBox.StandardButton.Ok)
        if acknowledged:
            self._remote_warning_acknowledged = True
        return acknowledged

    def _set_children_state(self, item, state, skip=None):
        skip_set = set(id(c) for c in (skip or []))
        for i in range(item.childCount()):
            child = item.child(i)
            if id(child) in skip_set:
                continue
            child.setCheckState(0, state)
            if child.childCount():
                self._set_children_state(child, state, skip=skip)

    def _recompute_group_tristate(self, item):
        """Bottom-up: set each group's check state from its children's.

        ItemIsAutoTristate handles this in response to user clicks, but
        not when we set the leaves programmatically. Returns the resulting
        state of `item` so callers can use it.
        """
        if item.childCount() == 0:
            return item.checkState(0) if item.data(0, _USER_ROLE) else None

        has_checked = False
        has_unchecked = False
        for i in range(item.childCount()):
            child = item.child(i)
            child_state = self._recompute_group_tristate(child)
            if child_state is None:
                continue
            if child_state == Qt.CheckState.PartiallyChecked:
                has_checked = True
                has_unchecked = True
            elif child_state == Qt.CheckState.Checked:
                has_checked = True
            else:
                has_unchecked = True

        # The top-level invisible root has no checkbox of its own.
        if item is self.layer_tree.invisibleRootItem():
            return None

        if has_checked and has_unchecked:
            state = Qt.CheckState.PartiallyChecked
        elif has_checked:
            state = Qt.CheckState.Checked
        else:
            state = Qt.CheckState.Unchecked
        item.setCheckState(0, state)
        return state

    def _checked_layer_ids(self):
        ids = set()

        def walk(item):
            for i in range(item.childCount()):
                child = item.child(i)
                lid = child.data(0, _USER_ROLE)
                if lid and child.checkState(0) == Qt.CheckState.Checked:
                    ids.add(lid)
                walk(child)

        walk(self.layer_tree.invisibleRootItem())
        return ids

    # ================================================================= #
    #  External sources
    # ================================================================= #
    def _add_files(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Choose GIS files",
            filter="GIS files (*.shp *.gpkg *.geojson *.json *.kml *.tif "
                   "*.tiff *.img *.vrt *.zip *.gml);;All files (*.*)")
        for p in paths:
            self._external_paths.append((p, False))
        self._update_externals_label()

    def _add_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose folder")
        if folder:
            self._external_paths.append((folder, True))
        self._update_externals_label()

    def _add_urls(self):
        """Open a dialog where the user can paste / load a list of URLs."""
        existing_text = "\n".join(
            f"{url}\t{'/'.join(parts) if parts else ''}"
            for url, parts in self._url_entries)
        dlg = _AddUrlsDialog(self, existing_text)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self._url_entries = list(dlg.entries)
        self._update_externals_label()

    def _clear_externals(self):
        """Forget every file/folder/URL queued under 'Other layers'."""
        if not (self._external_paths or self._url_entries):
            return
        self._external_paths = []
        self._url_entries = []
        self._refresh_externals_list()

    def _remove_selected_external(self):
        """Remove just the highlighted entry from the 'Other layers' list."""
        row = self.lst_externals.currentRow()
        if row < 0:
            return
        item = self.lst_externals.item(row)
        if item is None:
            return
        kind = item.data(Qt.ItemDataRole.UserRole)        # 'file' / 'folder' / 'url'
        index = item.data(Qt.ItemDataRole.UserRole + 1)   # position in source list
        if kind == "url":
            try:
                del self._url_entries[index]
            except IndexError:
                pass
        else:
            try:
                del self._external_paths[index]
            except IndexError:
                pass
        self._refresh_externals_list()

    def _refresh_externals_list(self):
        """Re-render the 'Other layers' list widget from the in-memory state."""
        self.lst_externals.clear()
        # Files & folders first, in insertion order.
        for idx, (path, is_folder) in enumerate(self._external_paths):
            tag = "FOLDER" if is_folder else "FILE  "
            item = QListWidgetItem(f"{tag}   {path}")
            item.setData(Qt.ItemDataRole.UserRole,
                         "folder" if is_folder else "file")
            item.setData(Qt.ItemDataRole.UserRole + 1, idx)
            self.lst_externals.addItem(item)
        # Then URLs.
        for idx, (url, group_parts) in enumerate(self._url_entries):
            grp = "/".join(group_parts) if group_parts else "(bucket root)"
            item = QListWidgetItem(f"URL    {url}   →   {grp}")
            item.setData(Qt.ItemDataRole.UserRole, "url")
            item.setData(Qt.ItemDataRole.UserRole + 1, idx)
            self.lst_externals.addItem(item)

    # Backwards-compatible alias: old code calls _update_externals_label;
    # we now refresh the actual list widget instead.
    def _update_externals_label(self):
        self._refresh_externals_list()

    def _pick_local_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Choose local destination folder")
        if d:
            self.local_dir_edit.setText(d)

    # ================================================================= #
    #  Settings tab logic
    # ================================================================= #
    def _load_settings_into_fields(self):
        s = self.settings
        self.f_bucket.setText(str(s.get("bucket")))
        # Seed the guard so the initial focus-out on the (unchanged) bucket
        # doesn't trigger an auto-fill over the value we just loaded.
        self._last_seen_bucket = str(s.get("bucket")).strip()
        self.f_endpoint.setText(str(s.get("endpoint")))
        self.f_public.setText(str(s.get("public_url")))
        self.f_access.setText(str(s.get("access_key")))
        self.f_secret.setText(str(s.get("secret_key")))
        self.f_region.setText(str(s.get("region")))
        self.f_prefix.setText(str(s.get("extra_prefix")))

    def _collect_settings_from_fields(self):
        return {
            "bucket": self.f_bucket.text().strip(),
            "endpoint": self.f_endpoint.text().strip(),
            "public_url": self.f_public.text().strip(),
            "access_key": self.f_access.text().strip(),
            "secret_key": self.f_secret.text(),
            "region": self.f_region.text().strip() or "auto",
            "extra_prefix": self.f_prefix.text().strip(),
        }

    def _save_settings(self):
        self.settings.update(self._collect_settings_from_fields())
        self._remember_current_public_url()
        QMessageBox.information(self, "Saved", "Settings saved successfully.")

    def _selected_vector_format(self):
        """The vector output format chosen in the UI ('fgb' or 'parquet')."""
        data = self.cmb_vformat.currentData()
        return data if data in ("fgb", "parquet") else "fgb"

    def _apply_vector_format(self, jobs):
        """Stamp the chosen vector format onto every vector job (in place)."""
        fmt = self._selected_vector_format()
        for job in jobs:
            job.set_vector_format(fmt)
        return jobs

    def _remember_current_public_url(self):
        """Cache the current bucket -> Public URL pair for later auto-fill."""
        self.settings.remember_public_url(
            self.f_bucket.text().strip(), self.f_public.text().strip())

    def _on_bucket_changed(self):
        """Auto-fill the Public URL remembered for the just-entered bucket.

        Cloudflare gives every bucket its own pub-<hash>.r2.dev that can't be
        derived, so we cache bucket -> public_url and restore it here. Only
        overwrite when we actually have a remembered value, so a URL the user
        is mid-typing for a brand-new bucket is never clobbered.
        """
        bucket = self.f_bucket.text().strip()
        # Only react to a genuine change of bucket name. A plain focus-out
        # (same bucket) must never overwrite a Public URL the user just typed.
        if bucket == self._last_seen_bucket:
            return
        self._last_seen_bucket = bucket
        if not bucket:
            return
        remembered = str(self.settings.public_url_for_bucket(bucket)).strip()
        if remembered:
            # Known bucket: restore its cached Public URL.
            if remembered != self.f_public.text().strip():
                self.f_public.setText(remembered)
                self._append_log(
                    f"Public URL auto-filled from memory for bucket '{bucket}'.")
        elif self.f_public.text().strip():
            # Unknown bucket: clear the URL carried over from the previous
            # bucket so the field starts empty (the URL is per-bucket and must
            # be looked up once). Prevents a stale host slipping through.
            self.f_public.clear()
            self._append_log(
                f"New bucket '{bucket}': enter its Public URL "
                f"(Cloudflare → R2 → {bucket} → Settings → Public access).")

    def _test_connection(self):
        if not r2_client.boto3_available():
            ans = QMessageBox.question(
                self, "boto3 missing",
                "boto3 is not installed yet. Download it now? (one-time, "
                "needs an internet connection.\n\nThe QGIS window may "
                "appear frozen for 1-2 minutes while wheels download — "
                "this is normal, please wait until it completes.)",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes)
            if ans == QMessageBox.StandardButton.Yes:
                self._install_boto3()
            if not r2_client.boto3_available():
                return
        try:
            client = r2_client.R2Client(self._collect_settings_from_fields())
            client.test_connection()
            QMessageBox.information(self, "Success",
                                    "Bucket connection OK and access verified.")
        except Exception as exc:
            QMessageBox.critical(self, "Connection failed",
                                 f"The connection failed:\n{exc}")

    def _update_boto3_status(self):
        if r2_client.boto3_available():
            self.boto3_lbl.setText(
                "\u2713 boto3 is ready (loaded from the plugin's vendor folder).")
            self.boto3_lbl.setStyleSheet("color:#0a0;")
            if hasattr(self, "b_install_boto3"):
                self.b_install_boto3.setText("boto3 is installed")
                self.b_install_boto3.setEnabled(False)
        else:
            self.boto3_lbl.setText(
                "\u2717 boto3 is not installed yet. Click the button below to "
                "fetch it from PyPI (one-time, ~15 MB).")
            self.boto3_lbl.setStyleSheet("color:#b00020;")
            if hasattr(self, "b_install_boto3"):
                self.b_install_boto3.setText("Download boto3 (one-time setup)")
                self.b_install_boto3.setEnabled(True)

    def _install_boto3(self):
        """Run the bootstrap downloader, showing live progress in the dialog."""
        from qgis.PyQt.QtWidgets import QApplication

        self.b_install_boto3.setEnabled(False)
        self.b_reinstall_boto3.setEnabled(False)
        self.boto3_progress.setVisible(True)
        self.boto3_progress.setValue(0)
        self.status_lbl.setText(
            "Downloading boto3 — window may appear frozen, please wait...")
        QApplication.processEvents()

        log_lines = []

        def progress(text, fraction):
            log_lines.append(text)
            self.status_lbl.setText(text)
            if fraction is not None:
                self.boto3_progress.setValue(int(fraction * 100))
            QApplication.processEvents()

        try:
            ok, out = r2_client.install_boto3(progress=progress)
        except Exception as exc:
            ok, out = False, f"Unexpected error: {exc}"

        self.boto3_progress.setVisible(False)
        self.b_reinstall_boto3.setEnabled(True)
        self._update_boto3_status()
        self.status_lbl.setText("Ready." if ok else "boto3 download failed.")

        if ok:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Information)
            box.setWindowTitle("boto3 ready")
            box.setText("boto3 was downloaded and is ready to use. You can "
                        "now configure your server and start syncing.")
            box.setDetailedText(out)
            box.exec()
        else:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Critical)
            box.setWindowTitle("Download failed")
            box.setText(
                "Could not download boto3 from PyPI.\n\n"
                "Most likely causes:\n"
                "  - no internet connection from this machine\n"
                "  - PyPI / GitHub is blocked by a firewall or proxy\n"
                "  - QGIS is running with an unusual Python version\n\n"
                "Check the details below for the exact step that failed, "
                "then try again with 'Reinstall / clear cache'.")
            box.setDetailedText(out)
            box.exec()

    def _reinstall_boto3(self):
        """Wipe the vendor folder and re-trigger the download."""
        ans = QMessageBox.question(
            self, "Reinstall boto3",
            "This will delete the plugin's vendor folder and re-download boto3 "
            "from PyPI. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes)
        if ans != QMessageBox.StandardButton.Yes:
            return
        try:
            r2_client.clear_vendor()
        except Exception as exc:
            QMessageBox.warning(self, "Could not clear vendor folder",
                                f"{exc}")
            return
        self._update_boto3_status()
        self._install_boto3()

    # ================================================================= #
    #  RUN
    # ================================================================= #
    def _append_log(self, line):
        self.log_view.appendPlainText(line)

    # --- toggle handlers for the new option checkboxes -----------------
    def _on_qlr_toggle(self, checked):
        """Disable 'open QLR after sync' when NEITHER QLR option is enabled."""
        if not hasattr(self, "cb_open_qlr"):
            return
        any_qlr = (getattr(self, "cb_qlr", None) and self.cb_qlr.isChecked()) \
            or (getattr(self, "cb_qlr_merged", None)
                and self.cb_qlr_merged.isChecked())
        self.cb_open_qlr.setEnabled(bool(any_qlr))
        if not any_qlr:
            self.cb_open_qlr.setChecked(False)

    def _on_symbology_only_toggle(self, checked):
        """When 'symbology only' is on:
        - MIRROR is meaningless (we don't upload anything, so 'orphan'
          detection is undefined) — force it off and disable the checkbox.
        - The MERGED QLR is what actually stores the new symbology
          alongside the historical entries — make sure it's ticked.
        """
        if not hasattr(self, "cb_mirror"):
            return
        self.cb_mirror.setEnabled(not checked)
        if checked:
            if self.cb_mirror.isChecked():
                self.cb_mirror.blockSignals(True)
                self.cb_mirror.setChecked(False)
                self.cb_mirror.blockSignals(False)
            if hasattr(self, "cb_qlr_merged") and not self.cb_qlr_merged.isChecked():
                self.cb_qlr_merged.setChecked(True)

    def _on_mirror_toggle(self, checked):
        """Show a destructive-action warning the moment MIRROR is enabled."""
        if not checked:
            return
        ans = QMessageBox.warning(
            self, "MIRROR mode — destructive",
            "MIRROR mode will DELETE every plugin-managed object on the server "
            "that is not part of the next upload.\n\n"
            "Only files in formats this plugin produces are touched:\n"
            "    .fgb  .parquet  .tif / .tiff  .qlr  .csv\n\n"
            "Any other content in the bucket (e.g. files you uploaded "
            "manually) is left alone.\n\n"
            "This is still irreversible for the managed files. Enable "
            "MIRROR mode?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ans != QMessageBox.StandardButton.Yes:
            # Revert silently — block signals so this doesn't re-trigger.
            self.cb_mirror.blockSignals(True)
            self.cb_mirror.setChecked(False)
            self.cb_mirror.blockSignals(False)

    # --- "Server contents" panel ---------------------------------------
    def _gather_planned_jobs(self, tmp_dir):
        """Collect SyncJob objects matching the *current* selection in the UI.

        Identical to the collection done at the start of _on_run, but does NOT
        validate settings, does NOT show a mirror warning, and does NOT
        materialise temp files for live layers (it just simulates the keys).
        Used by the server-view panel to decide which planned keys would be
        produced by 'Start sync' right now.
        """
        ids = self._checked_layer_ids()
        jobs, _skipped = layer_collector.collect_from_tree_nodes(ids, tmp_dir)
        for path, is_folder in self._external_paths:
            if is_folder:
                jobs += layer_collector.collect_from_folder(path)
            else:
                jobs += layer_collector.collect_from_files([path])
        # For URLs, build placeholder jobs based on the filename in the URL
        # alone — we don't want to actually download anything just to
        # populate the Server contents table.
        jobs += self._placeholder_jobs_for_urls()
        return self._apply_vector_format(layer_collector.dedupe_jobs(jobs))

    def _placeholder_jobs_for_urls(self):
        """Cheap, no-download estimate of the jobs a URL list will produce.

        Used by the server-view panel; the real download/conversion happens
        only on Start sync.
        """
        jobs = []
        for url, group_parts in self._url_entries:
            fname = layer_collector._safe_filename_from_url(url)
            if not fname:
                continue
            base, ext = os.path.splitext(fname)
            ext = ext.lower()
            # ZIP archives may contain many GIS files — we can't predict
            # the keys without downloading. Show a single placeholder job
            # for the archive's base folder so the user at least sees it.
            if ext == ".zip":
                jobs.append(layer_collector.SyncJob(
                    base, "vector", url, None,
                    list(group_parts) + [base]))
                continue
            kind = "raster" if ext in (".tif", ".tiff", ".img", ".vrt") \
                else "vector"
            jobs.append(layer_collector.SyncJob(
                base, kind, url, None, list(group_parts)))
        return jobs

    def _refresh_server_view(self):
        """Pull the current bucket contents and populate the server table."""
        from qgis.PyQt.QtWidgets import QApplication
        # 1) sanity-check settings & boto3
        self.settings.update(self._collect_settings_from_fields())
        missing = self.settings.missing_required()
        if missing:
            QMessageBox.warning(
                self, "Missing server settings",
                "Please fill in on the Settings tab: " + ", ".join(missing))
            return
        if not r2_client.boto3_available():
            ans = QMessageBox.question(
                self, "boto3 missing",
                "boto3 is not installed yet. Download it now? (one-time, "
                "needs an internet connection.\n\nThe QGIS window may "
                "appear frozen for 1-2 minutes while wheels download — "
                "this is normal, please wait until it completes.)",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes)
            if ans == QMessageBox.StandardButton.Yes:
                self._install_boto3()
            if not r2_client.boto3_available():
                return

        self.b_srv_refresh.setEnabled(False)
        self.lbl_srv_summary.setText("Listing bucket...")
        QApplication.processEvents()

        # 2) list bucket contents
        try:
            client = r2_client.R2Client(self.settings.as_dict())
            server_objs = client.list_objects()
        except Exception as exc:
            self.b_srv_refresh.setEnabled(True)
            self.lbl_srv_summary.setText("Failed to list bucket.")
            QMessageBox.critical(self, "Could not list bucket",
                                 f"Listing the bucket failed:\n{exc}")
            return

        # 3) build the set of planned keys for the current selection
        import tempfile
        tmp_dir = tempfile.mkdtemp(prefix="r2sync_planned_")
        try:
            planned_jobs = self._gather_planned_jobs(tmp_dir)
            planned_keys = server_view.planned_keys_from_jobs(
                planned_jobs, client.full_key,
                include_qlr_csv=(self.cb_qlr.isChecked()
                                 or self.cb_qlr_merged.isChecked()
                                 or self.cb_csv.isChecked()),
                bucket_name=self.settings.get("bucket"))
        finally:
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)
            # planned_jobs may hold paths to temp files that no longer exist,
            # but we never use those paths — only the rel_keys.

        # 4) classify and render
        rows = server_view.classify(server_objs, planned_keys)
        new_keys = server_view.planned_only_keys(server_objs, planned_keys)
        self._fill_server_table(rows, new_keys, client.prefix)

        # 5) summary line
        from collections import Counter
        c = Counter(r["status"] for r in rows)
        summary = (f"{len(rows)} object(s) on server  ·  "
                   f"new: {len(new_keys)}  ·  "
                   f"overwrite: {c.get(server_view.OVERWRITE, 0)}  ·  "
                   f"in server: {c.get(server_view.ORPHAN, 0)}  ·  "
                   f"foreign: {c.get(server_view.FOREIGN, 0)}")
        self.lbl_srv_summary.setText(summary)
        self.b_srv_refresh.setEnabled(True)

    def _fill_server_table(self, rows, new_keys, prefix):
        """Render the rows + 'new' planned keys into self.tbl_server."""
        # Display path: strip the configured bucket prefix so the table is
        # readable when the user has set a sub-folder.
        prefix = (prefix or "").strip("/")

        def display_key(k):
            if prefix and k.startswith(prefix + "/"):
                return k[len(prefix) + 1:]
            return k

        # Combine: existing rows (with status) + new keys (planned but absent).
        combined = []
        for r in rows:
            combined.append({
                "path": display_key(r["key"]),
                "size": _human_size(r["size"]),
                "modified": _human_date(r["last_modified"]),
                "status": r["status"],
            })
        for k in new_keys:
            combined.append({
                "path": display_key(k),
                "size": "—",
                "modified": "—",
                "status": server_view.NEW,
            })

        # Sort by folder structure: files in the same folder stay together,
        # regardless of status. Within a folder, sort alphabetically by the
        # filename. This makes the table easy to scan as a directory listing.
        def sort_key(r):
            path = r["path"]
            folder, _, fname = path.rpartition("/")
            # Folders come before files at any given level by sorting on the
            # path components individually.
            return (folder.split("/") if folder else [""], fname.lower())

        combined.sort(key=sort_key)

        self.tbl_server.setRowCount(0)
        self.tbl_server.setRowCount(len(combined))
        for row, data in enumerate(combined):
            self.tbl_server.setItem(row, 0, QTableWidgetItem(data["path"]))
            self.tbl_server.setItem(row, 1, QTableWidgetItem(data["size"]))
            self.tbl_server.setItem(row, 2, QTableWidgetItem(data["modified"]))
            status_item = QTableWidgetItem(_status_label(data["status"]))
            status_item.setForeground(QBrush(_status_color(data["status"])))
            self.tbl_server.setItem(row, 3, status_item)

    def _on_run(self):
        # 1) save current settings & validate
        self.settings.update(self._collect_settings_from_fields())
        self._remember_current_public_url()
        missing = self.settings.missing_required()
        if missing:
            QMessageBox.warning(
                self, "Missing server settings",
                "Please fill in the missing fields (Bucket / Public URL are on "
                "the Sync tab; credentials on the Settings tab): "
                + ", ".join(missing))
            return
        if not r2_client.boto3_available():
            ans = QMessageBox.question(
                self, "boto3 missing",
                "boto3 is not installed yet. Download it now? (one-time, "
                "needs an internet connection.\n\nThe QGIS window may "
                "appear frozen for 1-2 minutes while wheels download — "
                "this is normal, please wait until it completes.)",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes)
            if ans == QMessageBox.StandardButton.Yes:
                self._install_boto3()
            if not r2_client.boto3_available():
                return

        # 2) gather jobs (main thread)
        tmp_materialize = tempfile.mkdtemp(prefix="r2sync_src_")
        self._cleanup_dirs.append(tmp_materialize)

        jobs, skipped = layer_collector.collect_from_tree_nodes(
            self._checked_layer_ids(), tmp_materialize)
        for path, is_folder in self._external_paths:
            if is_folder:
                jobs += layer_collector.collect_from_folder(path)
            else:
                jobs += layer_collector.collect_from_files([path])

        # URL list — download each item, then treat as a regular file.
        url_errors = []
        if self._url_entries:
            from qgis.PyQt.QtWidgets import QApplication
            url_dl_dir = tempfile.mkdtemp(prefix="r2sync_urls_")
            self._cleanup_dirs.append(url_dl_dir)

            def url_progress(text):
                self.status_lbl.setText(text)
                self._append_log(text)
                QApplication.processEvents()

            self._append_log(f"Fetching {len(self._url_entries)} URL(s)...")
            url_jobs, url_errors = layer_collector.collect_from_urls(
                self._url_entries, url_dl_dir, progress_cb=url_progress)
            jobs += url_jobs
            for u, msg in url_errors:
                self._append_log(f"  [X] URL skipped: {u} — {msg}")
            self.status_lbl.setText("URL fetching done.")

        jobs = self._apply_vector_format(layer_collector.dedupe_jobs(jobs))

        # If some URLs failed but at least some jobs survived, surface a
        # warning so the user can decide whether to continue.
        if url_errors and jobs:
            preview = "\n".join(f"  • {u}\n      {m}" for u, m in url_errors[:10])
            if len(url_errors) > 10:
                preview += f"\n  …and {len(url_errors) - 10} more."
            ans = QMessageBox.warning(
                self, "Some URLs could not be added",
                f"{len(url_errors)} URL(s) failed to download or were not "
                f"recognised as GIS data:\n\n{preview}\n\nContinue with the "
                f"remaining {len(jobs)} job(s)?",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes)
            if ans != QMessageBox.StandardButton.Yes:
                return

        if skipped:
            self._append_log(f"Skipped {len(skipped)} layer(s):")
            for name, reason in skipped:
                self._append_log(f"  · {name}: {reason}")
            if jobs:
                msg = ("Some selected layers cannot be converted and will "
                       "be skipped:\n\n")
                preview = "\n".join(f"  • {n}\n      {r}"
                                    for n, r in skipped[:10])
                if len(skipped) > 10:
                    preview += f"\n  …and {len(skipped) - 10} more."
                msg += preview + (f"\n\nContinue with the remaining "
                                  f"{len(jobs)} layer(s)?")
                ans = QMessageBox.warning(
                    self, "Some layers will be skipped", msg,
                    QMessageBox.StandardButton.Yes
                    | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Yes)
                if ans != QMessageBox.StandardButton.Yes:
                    return

        if not jobs:
            if url_errors and not skipped:
                msg = ("None of the URLs you provided could be added.\n\n"
                       "Details:\n")
                msg += "\n".join(f"  • {u}: {m}" for u, m in url_errors[:15])
                QMessageBox.warning(self, "No layers from URLs", msg)
            elif skipped:
                msg = ("None of the selected layers can be synced.\n\n"
                       "Details:\n")
                msg += "\n".join(f"  • {n}: {r}" for n, r in skipped[:15])
                QMessageBox.warning(self, "No convertible layers", msg)
            else:
                QMessageBox.warning(self, "No layers",
                                    "No valid layers were selected for sync.")
            return

        # 3) final MIRROR confirmation (already warned on toggle)
        if self.cb_mirror.isChecked():
            ans = QMessageBox.warning(
                self, "Confirm MIRROR before starting",
                "MIRROR mode is ON. This run will DELETE any object on the "
                "server that is not part of this upload.\n\nStart now?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if ans != QMessageBox.StandardButton.Yes:
                return

        # 4) work dir (persistent if keep-local)
        if self.cb_keep_local.isChecked():
            base = self.local_dir_edit.text().strip()
            if not base or not os.path.isdir(base):
                QMessageBox.warning(self, "Local folder",
                                    "Choose a valid local destination folder.")
                return
            self._work_dir = os.path.join(base, "r2_converted")
            os.makedirs(self._work_dir, exist_ok=True)
        else:
            self._work_dir = tempfile.mkdtemp(prefix="r2sync_out_")
            self._cleanup_dirs.append(self._work_dir)

        # 5) target CRS
        target_crs = None
        if self.cb_reproject.isChecked():
            crs = self.crs_widget.crs()
            if crs.isValid():
                target_crs = crs.authid()

        # keep state for later stages
        self._jobs = jobs
        self._target_crs = target_crs   # used when rebuilding the QLR (CRS fix)
        self._mirror_requested = self.cb_mirror.isChecked()
        self._uploaded = []
        self._deleted = []
        self._errors = []
        self._active_full_keys = set()
        self._qlr_remote_url = None    # set if a QLR was uploaded successfully

        # keep materialized temp sources alive until everything finishes
        self._cleanup_files += [j.temp_to_cleanup for j in jobs
                                if j.temp_to_cleanup]

        # 6) launch the conversion + upload task —
        # unless the user picked "symbology only", in which case we skip
        # data conversion / upload entirely and jump straight to rebuilding
        # the QLR / CSV. Handy when only the symbology has changed.
        self.log_view.clear()
        self._append_log(f"Starting: {len(jobs)} layer(s).")

        if self.cb_symbology_only.isChecked():
            self._append_log(
                "Symbology-only run — skipping data conversion & upload.")
            # jobs still populate self._jobs (used by qlr_builder to
            # compute the /vsicurl/ URLs); no SyncTask is created.
            self._on_sync_finished(True, skipped_upload=True)
            return

        task = SyncTask(jobs, self.settings.as_dict(), self._work_dir,
                        target_crs)
        task.stageChanged.connect(self.status_lbl.setText)
        task.logLine.connect(self._append_log)
        task.progressChanged.connect(
            lambda v: self.progress.setValue(int(v)))
        task.taskCompleted.connect(lambda: self._on_sync_finished(True))
        task.taskTerminated.connect(lambda: self._on_sync_finished(False))

        self._task = task
        self.b_run.setEnabled(False)
        self.b_cancel.setEnabled(True)
        QgsApplication.taskManager().addTask(task)

    def _on_cancel(self):
        if self._task is not None and self._task.status() < 3:
            self.status_lbl.setText("Cancelling...")
            self._task.cancel()
        elif self._mirror_task is not None and self._mirror_task.status() < 3:
            self.status_lbl.setText("Cancelling...")
            self._mirror_task.cancel()

    # ----- stage 1 finished: conversion + upload done ------------------ #
    def _on_sync_finished(self, success, skipped_upload=False):
        if not skipped_upload:
            if self._task is None:
                return
            # capture results from the sync task
            self._uploaded.extend(self._task.uploaded)
            self._active_full_keys |= set(self._task.active_full_keys)
            self._errors.extend(self._task.errors)
            sync_msg = self._task.message()
            self._task = None
        else:
            # No task ran — synthesize a benign summary.
            sync_msg = "Symbology-only run — no data upload."

        if not success:
            self._finish_all(False, sync_msg)
            return

        # ----- stage 2 (main thread): build QLR / CSV --------------------
        self._build_and_upload_extras()

        # ----- stage 3: mirror, if requested -----------------------------
        if self._mirror_requested:
            self._launch_mirror()
        else:
            self._finish_all(True, sync_msg)

    def _build_and_upload_extras(self):
        """Build QLR(s) + CSV (now that converted files exist) and upload them."""
        prefix = self.settings.get("extra_prefix")
        public = self.settings.get("public_url")
        bucket_safe = layer_collector.sanitize_name(
            str(self.settings.get("bucket")) or "bucket")

        try:
            client = r2_client.R2Client(self.settings.as_dict())
        except Exception as exc:
            self._errors.append(f"Could not open R2 client for QLR/CSV: {exc}")
            return

        # Always build the "this run" QLR locally — we need it as the new
        # input even when the user only wants the MERGED file. It will only
        # be uploaded if cb_qlr is ticked.
        this_run_qlr_filename = f"{bucket_safe}_lastUpload.qlr"
        this_run_qlr_path = os.path.join(self._work_dir, this_run_qlr_filename)
        this_run_qlr_built = False
        try:
            self.status_lbl.setText("Building this-run QLR...")
            n = qlr_builder.build_qlr(
                self._jobs, public, prefix,
                this_run_qlr_path, self._work_dir,
                target_crs=getattr(self, "_target_crs", None))
            if n > 0:
                this_run_qlr_built = True
                self._append_log(f"This-run QLR built with {n} layer(s).")
            else:
                self._append_log("This-run QLR not built (no valid layers).")
        except Exception as exc:
            self._errors.append(f"QLR build failed: {exc}")
            self._append_log(f"  [X] QLR build failed: {exc}")

        # Upload the per-run QLR if requested.
        if self.cb_qlr.isChecked() and this_run_qlr_built:
            try:
                self._upload_qlr(client, this_run_qlr_path,
                                 this_run_qlr_filename, public, prefix,
                                 stage_text="Uploading this-run QLR...")
            except Exception as exc:
                self._errors.append(f"QLR upload failed: {exc}")
                self._append_log(f"  [X] QLR upload failed: {exc}")

        # Build and upload the merged QLR if requested.
        merged_path = None  # set below if successfully built
        if self.cb_qlr_merged.isChecked() and this_run_qlr_built:
            merged_filename = f"{bucket_safe}_connections.qlr"
            merged_path_candidate = os.path.join(self._work_dir, merged_filename)
            try:
                self.status_lbl.setText(
                    "Building merged QLR (downloading previous)...")
                # Download the existing merged QLR if it's already on the
                # server. The local file is purely temporary — it's not
                # uploaded anywhere; we just need it to feed into the
                # merge step.
                existing_local = os.path.join(
                    self._work_dir, ".previous_merged.qlr")
                had_existing = False
                try:
                    had_existing = client.download_file(
                        merged_filename, existing_local)
                except Exception as exc:
                    self._append_log(
                        f"  (could not check for previous merged QLR: {exc})")

                if had_existing:
                    # List the server to know which historical files still exist.
                    self.status_lbl.setText("Building merged QLR (merging)...")
                    existing_keys = client.list_keys()
                    written = qlr_builder.merge_qlr_files(
                        existing_local, this_run_qlr_path,
                        merged_path_candidate, existing_keys, public, prefix)
                    self._append_log(
                        f"Merged QLR built with {written} layer(s) "
                        f"(historical + this run).")
                else:
                    # No previous merged file — the merged QLR is just a copy
                    # of the this-run QLR.
                    import shutil
                    shutil.copyfile(this_run_qlr_path, merged_path_candidate)
                    self._append_log(
                        "Merged QLR created (no previous version found; "
                        "seeded from this run).")

                self._upload_qlr(client, merged_path_candidate, merged_filename,
                                 public, prefix,
                                 stage_text="Uploading merged QLR...",
                                 is_merged=True)
                merged_path = merged_path_candidate
            except Exception as exc:
                self._errors.append(f"Merged QLR stage failed: {exc}")
                self._append_log(f"  [X] Merged QLR stage failed: {exc}")

        if self.cb_csv.isChecked():
            csv_filename = f"{bucket_safe}_connectionsList.csv"
            csv_path = os.path.join(self._work_dir, csv_filename)
            try:
                self.status_lbl.setText("Building CSV...")
                # When the merged QLR is available, the CSV mirrors its full
                # contents (every cloud connection that QLR knows about).
                # Otherwise fall back to the layers of this run.
                if merged_path is not None and os.path.exists(merged_path):
                    n_rows = csv_builder.build_csv_from_qlr(
                        merged_path, public, prefix, csv_path)
                    self._append_log(
                        f"CSV created with {n_rows} row(s) "
                        f"(mirrors the merged QLR).")
                else:
                    csv_builder.build_csv(self._jobs, public, prefix, csv_path)
                    self._append_log("CSV created (this run only).")
                self.status_lbl.setText("Uploading CSV...")
                client.upload_file(csv_path, csv_filename,
                                   r2_client.guess_content_type(csv_path))
                self._active_full_keys.add(client.full_key(csv_filename))
                self._uploaded.append(csv_filename)
                self._append_log(f"  [^] uploaded: {csv_filename}")
            except Exception as exc:
                self._errors.append(f"CSV stage failed: {exc}")
                self._append_log(f"  [X] CSV stage failed: {exc}")

    def _upload_qlr(self, client, local_path, filename, public, prefix,
                    stage_text, is_merged=False):
        """Upload a QLR file with the right Content-Disposition / Content-Type.

        Sets self._qlr_remote_url so the 'open in browser' step at the end
        knows what to open. The MERGED QLR takes precedence when both are
        uploaded, so the user is directed to the cumulative file by default.
        """
        self.status_lbl.setText(stage_text)
        import urllib.parse as _u
        ascii_name = filename.encode("ascii", "ignore").decode() or "layers.qlr"
        utf8_name = _u.quote(filename, safe="")
        disp = (f'attachment; filename="{ascii_name}"; '
                f"filename*=UTF-8''{utf8_name}")
        client.upload_file(
            local_path, filename,
            content_type=r2_client.guess_content_type(local_path),
            content_disposition=disp,
        )
        self._active_full_keys.add(client.full_key(filename))
        self._uploaded.append(filename)
        self._append_log(f"  [^] uploaded: {filename}")

        from . import remote_urls
        url = remote_urls.public_url(public, prefix, filename)
        # MERGED takes precedence for "open at end" because it's the more
        # useful artefact when both are produced.
        if is_merged or self._qlr_remote_url is None:
            self._qlr_remote_url = url

    def _launch_mirror(self):
        self.progress.setValue(0)
        task = MirrorTask(self.settings.as_dict(), self._active_full_keys)
        task.stageChanged.connect(self.status_lbl.setText)
        task.logLine.connect(self._append_log)
        task.progressChanged.connect(
            lambda v: self.progress.setValue(int(v)))
        task.taskCompleted.connect(lambda: self._on_mirror_finished(True))
        task.taskTerminated.connect(lambda: self._on_mirror_finished(False))

        self._mirror_task = task
        self.b_cancel.setEnabled(True)
        QgsApplication.taskManager().addTask(task)

    def _on_mirror_finished(self, success):
        if self._mirror_task is None:
            return
        self._deleted.extend(self._mirror_task.deleted)
        self._errors.extend(self._mirror_task.errors)
        msg = self._mirror_task.message()
        self._mirror_task = None
        self._finish_all(success, msg)

    def _finish_all(self, success, last_message):
        """Common finalisation path: report, cleanup, user feedback."""
        self.b_run.setEnabled(True)
        self.b_cancel.setEnabled(False)

        total_msg = (f"Finished. Uploaded {len(self._uploaded)} file(s)"
                     + (f", deleted {len(self._deleted)}." if self._deleted
                        else "."))
        if self._errors:
            total_msg += f" Errors: {len(self._errors)}."
        self.status_lbl.setText(total_msg or last_message)

        try:
            if self._work_dir:
                self._write_report()
        except Exception:
            pass

        self._cleanup_temps()

        if success and not self._errors:
            self.iface.messageBar().pushSuccess("R2 Spatial Sync", total_msg)
        elif self._errors:
            QMessageBox.warning(self, "Finished with errors",
                                total_msg + "\n\n" +
                                "\n".join(self._errors[:15]))
        else:
            QMessageBox.critical(self, "Task failed / cancelled",
                                 last_message or "Process was cancelled.")

        # Verify the Public URL actually serves what we just uploaded. The
        # r2.dev domain is per-bucket and can't be derived, so a stale/wrong
        # Public URL (or public access left disabled) yields broken /vsicurl/
        # links while the upload itself "succeeds". A quick request catches it.
        if self._qlr_remote_url:
            self._verify_public_url(self._qlr_remote_url)

        # Open the uploaded QLR in the system browser if requested. We open
        # whether or not there were minor errors during sync — as long as
        # some QLR was uploaded (the merged one is preferred via the logic
        # in _upload_qlr that overwrites _qlr_remote_url with the merged URL).
        if (self.cb_open_qlr.isChecked()
                and (self.cb_qlr.isChecked() or self.cb_qlr_merged.isChecked())
                and self._qlr_remote_url):
            self._open_url_in_browser(self._qlr_remote_url)

    def _open_url_in_browser(self, url):
        """Open a URL in the user's default browser.

        Uses QDesktopServices which works on every platform without spawning
        subprocesses. Falls back to webbrowser if Qt's helper fails.
        """
        try:
            from qgis.PyQt.QtCore import QUrl
            from qgis.PyQt.QtGui import QDesktopServices
            if QDesktopServices.openUrl(QUrl(url)):
                self._append_log(f"Opened in browser: {url}")
                return
        except Exception:
            pass
        try:
            import webbrowser
            webbrowser.open(url, new=2)
            self._append_log(f"Opened in browser: {url}")
        except Exception as exc:
            self._append_log(f"Could not open browser: {exc}")

    def _verify_public_url(self, url):
        """Confirm the just-uploaded QLR is reachable at the Public URL.

        Warns (never blocks) when it isn't. The usual cause is a Public URL
        left over from a different bucket, or public access not enabled on the
        bucket — both leave the data uploaded but the /vsicurl/ links dead.
        Uses a 1-byte ranged GET so it works even where HEAD is disallowed and
        never downloads the whole file.
        """
        import urllib.request
        import urllib.error
        req = urllib.request.Request(url, method="GET")
        req.add_header("Range", "bytes=0-0")
        req.add_header("User-Agent", "r2-spatial-sync/1.0")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                code = resp.status
        except urllib.error.HTTPError as exc:
            code = exc.code
        except Exception as exc:
            self._append_log(f"Public URL check skipped ({exc}).")
            return
        if code in (200, 206):
            self._append_log(f"Public URL verified (HTTP {code}).")
            return
        self._append_log(f"Public URL check failed: HTTP {code} for {url}")
        bucket = self.f_bucket.text().strip() or "your bucket"
        QMessageBox.warning(
            self, "Public URL may be wrong",
            "The file uploaded successfully, but it is NOT reachable at the "
            f"configured Public URL (HTTP {code}):\n\n{url}\n\n"
            "Likely causes:\n"
            "• The Public URL belongs to a different bucket. Each R2 bucket "
            f"has its own pub-<hash>.r2.dev — check it in Cloudflare → R2 → "
            f"{bucket} → Settings → Public access → R2.dev subdomain.\n"
            "• Public access (the R2.dev subdomain) is not enabled on the "
            "bucket.\n\n"
            "The /vsicurl/ links in the QLR/CSV will not load until the "
            "Public URL is corrected.")

    def _write_report(self):
        from datetime import datetime
        lines = ["--- R2 Spatial Sync Report ---",
                 f"date: {datetime.now():%Y-%m-%d %H:%M:%S}",
                 f"public_url: {self.settings.get('public_url')}",
                 f"uploaded: {len(self._uploaded)}",
                 f"deleted: {len(self._deleted)}",
                 f"errors: {len(self._errors)}", ""]
        lines += [f"[^] {k}" for k in self._uploaded]
        lines += [f"[-] {k}" for k in self._deleted]
        lines += [f"[X] {e}" for e in self._errors]
        path = os.path.join(self._work_dir, "sync_report.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))

    # ================================================================= #
    def _cleanup_temps(self):
        for f in self._cleanup_files:
            try:
                if f and os.path.exists(f):
                    os.remove(f)
            except Exception:
                pass
        for d in self._cleanup_dirs:
            try:
                shutil.rmtree(d, ignore_errors=True)
            except Exception:
                pass
        self._cleanup_files = []
        self._cleanup_dirs = []

    def closeEvent(self, event):
        if self._task is not None:
            self._task.cancel()
        if self._mirror_task is not None:
            self._mirror_task.cancel()
        self._cleanup_temps()
        super().closeEvent(event)


# --------------------------------------------------------------------------
# Helpers for the Server Contents table
# --------------------------------------------------------------------------
def _human_size(num_bytes):
    """1234567 -> '1.2 MB'. Plain ASCII for compatibility with all locales."""
    n = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(n)} {unit}"
            return f"{n:.1f} {unit}"
        n /= 1024.0


def _human_date(dt):
    """Render an S3 LastModified value as YYYY-MM-DD HH:MM (local-naive)."""
    if dt is None:
        return "—"
    try:
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(dt)


def _status_label(status):
    return {
        server_view.NEW:       "NEW",
        server_view.OVERWRITE: "OVERWRITE",
        server_view.ORPHAN:    "IN SERVER",
        server_view.FOREIGN:   "FOREIGN",
    }.get(status, status)


def _status_color(status):
    """Color foreground per status — readable on both light and dark themes."""
    return {
        server_view.NEW:       QColor("#0a7a2c"),  # green
        server_view.OVERWRITE: QColor("#b67500"),  # amber
        server_view.ORPHAN:    QColor("#2b5d8a"),  # blue-grey ("in server")
        server_view.FOREIGN:   QColor("#777777"),  # neutral grey
    }.get(status, QColor("#000000"))


# --------------------------------------------------------------------------
# "Add URLs..." dialog
# --------------------------------------------------------------------------
class _AddUrlsDialog(QDialog):
    """A small modal for pasting a list of URLs (one per line).

    Layout per line:  <url>  <TAB or 2+ spaces>  <group/subgroup>
    The second column is optional — leave it blank to place the layer at
    the bucket root. Lines starting with '#' are treated as comments.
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
            "column blank to drop the layer at the bucket root.")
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
