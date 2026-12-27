# -*- coding: utf-8 -*-
"""The plugin window: the Catalog tab and the server settings."""

import os

from qgis.PyQt.QtCore import Qt, QTimer, QUrl
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFrame, QGridLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton,
    QSplitter, QTabWidget, QTextBrowser, QToolButton, QVBoxLayout, QWidget,
)

from . import help_text
from . import r2_client
from . import vendor_bootstrap
from .catalog_tab import CatalogTab
from .r2_settings import R2Settings


class CloudStorageSyncDialog(QDialog):

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.settings = R2Settings()
        self.setWindowTitle("Cloud Storage Sync")
        self.setMinimumSize(760, 520)

        tabs = self.tabs = QTabWidget()
        settings_tab = self._build_settings_tab()
        self.catalog_tab = CatalogTab(self)
        tabs.addTab(self.catalog_tab, "Catalog")
        tabs.addTab(settings_tab, "Settings")
        self.split = QSplitter(Qt.Orientation.Horizontal)
        self.split.setChildrenCollapsible(False)
        self.split.addWidget(self._build_help())
        self.split.addWidget(tabs)
        self.split.setStretchFactor(0, 0)
        self.split.setStretchFactor(1, 1)
        QVBoxLayout(self).addWidget(self.split)
        self._fit_to_screen()
        self.b_help.setChecked(self.settings.flag("help_visible"))
        self._show_help(self.b_help.isChecked())
        self._update_boto3_status()
        self._apply_boto3_gate()

    # ------------------------------------------------------------------ #
    #  help panel
    # ------------------------------------------------------------------ #
    def _build_help(self):
        """Short instructions beside the tabs. Its own width, and can be
        closed; the Help button at the corner of the tabs opens it again."""
        self.help = QWidget()
        self.help.setMinimumWidth(180)
        lay = QVBoxLayout(self.help)
        lay.setContentsMargins(0, 0, 0, 0)
        head = QHBoxLayout()
        head.addWidget(QLabel("<b>Help</b>"), 1)
        close = QToolButton()
        close.setText("✕")
        close.setAutoRaise(True)
        close.setToolTip("Close the help. The Help button opens it again.")
        close.clicked.connect(lambda _=False: self.b_help.setChecked(False))
        head.addWidget(close)
        lay.addLayout(head)
        guide = QLabel('Full guide: <a href="guide_en.html">English</a> · '
                       '<a href="guide_he.html">עברית</a>')
        guide.setToolTip("Opens in the browser.")
        guide.linkActivated.connect(self._open_guide)
        lay.addWidget(guide)
        self.help_view = QTextBrowser()
        self.help_view.setOpenExternalLinks(True)
        self.help_view.document().setDefaultStyleSheet(help_text.STYLE)
        lay.addWidget(self.help_view, 1)

        self.b_help = QToolButton()
        self.b_help.setText("Help")
        self.b_help.setCheckable(True)
        self.b_help.setToolTip("Show or hide short instructions.")
        self.b_help.toggled.connect(self._show_help)
        self.tabs.setCornerWidget(self.b_help, Qt.Corner.TopLeftCorner)
        self.tabs.currentChanged.connect(lambda _index: self._help_page())
        self._help_page()
        return self.help

    def _open_guide(self, name):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "docs", name)
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            QMessageBox.warning(self, "Guide",
                                f"The guide could not be opened:\n{path}")

    def _help_page(self):
        self.help_view.setHtml(help_text.PAGES[self.tabs.currentIndex()])

    def _show_help(self, on):
        if not on and self.help.isVisible():
            self.settings.set("help_width", self.split.sizes()[0])
        self.help.setVisible(on)
        if on:      # after the splitter has made room for it
            QTimer.singleShot(0, self._help_width)

    def _help_width(self):
        """Give the panel its width. The tabs cannot become narrower than
        their contents, so the window grows if the screen has room."""
        if not self.b_help.isChecked():
            return                # closed again meanwhile
        width = max(180, int(self.settings.get("help_width") or 300))
        short = (width + self.split.handleWidth()
                 + self.tabs.minimumSizeHint().width() - self.split.width())
        if short > 0 and self.isVisible() and not self.isMaximized():
            screen = self.screen().availableGeometry()
            frame = self.frameGeometry()
            grow = min(short, screen.width() - frame.width())
            if grow > 0:
                self.resize(self.width() + grow, self.height())
                self.move(max(screen.left(), min(
                    frame.left(), screen.right() + 1 - frame.width() - grow)),
                    frame.top())
        QTimer.singleShot(0, lambda: self.split.setSizes(
            [width, max(1, self.split.width() - width)]))

    def refresh(self):
        """The window is opened again: the project may have changed."""
        self.catalog_tab.picker.refresh()

    def _fit_to_screen(self):
        """As the user left it. The first time: 80% of the screen, or more if
        a small screen would cut something off."""
        saved = self.settings.get("window")
        if saved and self.restoreGeometry(saved):
            return
        screen = (self.parentWidget() or self).screen().availableGeometry()
        needed = self.minimumSizeHint()
        self.resize(
            min(screen.width(), max(screen.width() * 4 // 5, needed.width())),
            min(screen.height(), max(screen.height() * 4 // 5,
                                     needed.height())))
        self.move(screen.center() - self.rect().center())

    def done(self, result):
        """Every way of closing the window ends here, Esc included."""
        if not self.catalog_tab.may_close():
            return
        self.settings.set("window", self.saveGeometry())
        self.settings.set("help_visible", self.b_help.isChecked())
        if self.b_help.isChecked():
            self.settings.set("help_width", self.split.sizes()[0])
        self.catalog_tab.close_down()
        super().done(result)

    # ------------------------------------------------------------------ #
    #  server settings
    # ------------------------------------------------------------------ #
    def _build_settings_tab(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        box = QGroupBox("R2 / S3 server parameters")
        grid = QGridLayout(box)
        self._fields = {}
        for i, (key, label) in enumerate((
                ("endpoint", "R2_ENDPOINT"),
                ("access_key", "AWS_ACCESS_KEY_ID"),
                ("secret_key", "AWS_SECRET_ACCESS_KEY"),
                ("region", "AWS_DEFAULT_REGION"))):
            field = self._fields[key] = QLineEdit(str(self.settings.get(key)))
            grid.addWidget(QLabel(label), i, 0)
            grid.addWidget(field, i, 1)
        self._fields["endpoint"].setPlaceholderText(
            "https://<account-id>.r2.cloudflarestorage.com")
        self._fields["secret_key"].setEchoMode(QLineEdit.EchoMode.Password)
        lay.addWidget(box)

        note = QLabel("Note: the Secret Access Key is stored in QSettings as "
                      "plain text. For R2, set the Endpoint with your account "
                      "ID; Region is usually \"auto\".")
        note.setWordWrap(True)
        note.setStyleSheet("color:#666;")
        lay.addWidget(note)

        box = QGroupBox("QLR file of the catalog")
        inner = QVBoxLayout(box)
        self.f_qlr = QCheckBox(
            "Create one QLR file with all the layers of the catalog")
        self.f_qlr.setChecked(self.settings.flag("make_qlr"))
        self.f_qlr.toggled.connect(
            lambda _on: self.catalog_tab.update_buttons())
        inner.addWidget(self.f_qlr)
        note = QLabel("It is stored in the catalog, updated with every change, "
                      "and can be saved to your computer with \"Publish and "
                      "download QLR\".\nWhen this is off, a file that is already "
                      "in the catalog is removed with the next change.")
        note.setWordWrap(True)
        note.setStyleSheet("color:#666;")
        inner.addWidget(note)
        lay.addWidget(box)

        row = QHBoxLayout()
        for text, slot in (("Save settings", self._save_settings),
                           ("Test connection", self._test_connection)):
            b = QPushButton(text)
            b.setAutoDefault(False)
            b.clicked.connect(lambda _=False, slot=slot: slot())
            row.addWidget(b)
        lay.addLayout(row)

        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        lay.addWidget(line)

        box = QGroupBox("boto3 library (required)")
        inner = QVBoxLayout(box)
        info = QLabel(
            "This plugin needs the boto3 library to talk to the bucket. Because "
            "pip is often blocked inside QGIS, the plugin downloads boto3's "
            "pure-Python wheels straight from PyPI (one-time, ~15 MB). An "
            "internet connection is needed only for this one-time download.\n\n"
            "While the download runs the QGIS window may look frozen — please "
            "wait for it to finish.")
        info.setWordWrap(True)
        info.setStyleSheet("color:#666;")
        inner.addWidget(info)

        self.boto3_lbl = QLabel()
        self.boto3_lbl.setWordWrap(True)
        inner.addWidget(self.boto3_lbl)

        btns = QHBoxLayout()
        self.b_install_boto3 = QPushButton("Download boto3 (one-time setup)")
        self.b_install_boto3.setAutoDefault(False)
        self.b_install_boto3.clicked.connect(lambda _=False: self._install_boto3())
        self.b_reinstall_boto3 = QPushButton("Reinstall / clear cache")
        self.b_reinstall_boto3.setAutoDefault(False)
        self.b_reinstall_boto3.clicked.connect(
            lambda _=False: self._reinstall_boto3())
        btns.addWidget(self.b_install_boto3)
        btns.addWidget(self.b_reinstall_boto3)
        inner.addLayout(btns)

        self.boto3_progress = QProgressBar()
        self.boto3_progress.setRange(0, 100)
        self.boto3_progress.setValue(0)
        self.boto3_progress.setVisible(False)
        inner.addWidget(self.boto3_progress)
        lay.addWidget(box)

        lay.addStretch(1)
        return page

    def credentials(self):
        values = {k: f.text().strip() for k, f in self._fields.items()}
        values["region"] = values["region"] or "auto"
        return values

    def _save_settings(self):
        self.settings.update(
            {**self.credentials(), "make_qlr": self.f_qlr.isChecked()})
        QMessageBox.information(self, "Saved", "Settings saved successfully.")
        self.catalog_tab.reload()

    def _test_connection(self):
        bucket = self.catalog_tab.values()["bucket"]
        if not bucket:
            QMessageBox.warning(self, "Test connection",
                                "Enter the bucket on the Catalog tab first.")
            return
        try:
            r2_client.R2Client(
                {**self.credentials(), "bucket": bucket}).test_connection()
        except Exception as exc:
            QMessageBox.critical(self, "Connection failed",
                                 f"The connection failed:\n{exc}")
            return
        QMessageBox.information(
            self, "Success", f"The bucket '{bucket}' can be reached.")

    # ------------------------------------------------------------------ #
    #  boto3 one-time install (downloaded at runtime, not shipped)
    # ------------------------------------------------------------------ #
    def _apply_boto3_gate(self):
        """The Catalog tab only works once boto3 is available."""
        ready = r2_client.boto3_available()
        idx = self.tabs.indexOf(self.catalog_tab)
        self.tabs.setTabEnabled(idx, ready)
        if ready:
            self.tabs.setTabToolTip(idx, "")
            return
        self.tabs.setTabToolTip(idx, "Download boto3 on the Settings tab first.")
        # land the user on Settings, where the download button lives
        for i in range(self.tabs.count()):
            if i != idx:
                self.tabs.setCurrentIndex(i)
                break

    def _update_boto3_status(self):
        ready = r2_client.boto3_available()
        if ready:
            self.boto3_lbl.setText("\u2713 boto3 is ready.")
            self.boto3_lbl.setStyleSheet("color:#0a0;")
            self.b_install_boto3.setText("boto3 is installed")
            self.b_install_boto3.setEnabled(False)
        else:
            self.boto3_lbl.setText(
                "\u2717 boto3 is not installed yet. Click the button below to "
                "fetch it from PyPI (one-time, ~15 MB).")
            self.boto3_lbl.setStyleSheet("color:#b00020;")
            self.b_install_boto3.setText("Download boto3 (one-time setup)")
            self.b_install_boto3.setEnabled(True)

    def _install_boto3(self):
        """Run the bootstrap downloader, showing live progress in the dialog."""
        self.b_install_boto3.setEnabled(False)
        self.b_reinstall_boto3.setEnabled(False)
        self.boto3_progress.setVisible(True)
        self.boto3_progress.setValue(0)
        QApplication.processEvents()

        def progress(text, fraction):
            self.boto3_lbl.setText(text)
            if fraction is not None:
                self.boto3_progress.setValue(int(fraction * 100))
            QApplication.processEvents()

        try:
            ok, out = vendor_bootstrap.install_vendor(progress=progress)
        except Exception as exc:
            ok, out = False, [f"Unexpected error: {exc}"]
        if ok:
            vendor_bootstrap.ensure_loaded()

        self.boto3_progress.setVisible(False)
        self.b_reinstall_boto3.setEnabled(True)
        self._update_boto3_status()
        self._apply_boto3_gate()

        detail = "\n".join(out) if isinstance(out, list) else str(out)
        if ok:
            self.catalog_tab.reload()
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Information)
            box.setWindowTitle("boto3 ready")
            box.setText("boto3 was downloaded and is ready. The Catalog tab is "
                        "now enabled.")
            box.setDetailedText(detail)
            box.exec()
        else:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Critical)
            box.setWindowTitle("Download failed")
            box.setText(
                "Could not download boto3 from PyPI.\n\n"
                "Most likely causes:\n"
                "  - no internet connection from this machine\n"
                "  - PyPI is blocked by a firewall or proxy\n\n"
                "See the details below, then try 'Reinstall / clear cache'.")
            box.setDetailedText(detail)
            box.exec()

    def _reinstall_boto3(self):
        """Wipe the vendor folder and re-trigger the download."""
        ans = QMessageBox.question(
            self, "Reinstall boto3",
            "This will delete the plugin's downloaded boto3 and fetch it again "
            "from PyPI. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes)
        if ans != QMessageBox.StandardButton.Yes:
            return
        try:
            vendor_bootstrap.clear_vendor()
        except Exception as exc:
            QMessageBox.warning(self, "Could not clear the folder", f"{exc}")
            return
        self._update_boto3_status()
        self._install_boto3()
