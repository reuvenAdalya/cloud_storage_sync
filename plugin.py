# -*- coding: utf-8 -*-
"""Cloud Storage Sync - main plugin class (toolbar + menu registration)."""

import os

try:
    # Qt5 (QGIS 3.x): QAction lives in QtWidgets
    from qgis.PyQt.QtWidgets import QAction
except ImportError:
    # Qt6 (QGIS 4.x): QAction moved to QtGui
    from qgis.PyQt.QtGui import QAction
from qgis.PyQt.QtGui import QIcon

from .dialog import CloudStorageSyncDialog

MENU = "&Cloud Storage Sync"


class CloudStorageSyncPlugin:

    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.dialog = None
        self._icon_path = os.path.join(os.path.dirname(__file__), "icon.svg")

    def initGui(self):  # noqa: N802 (QGIS API name)
        icon = QIcon(self._icon_path)
        self.action = QAction(icon, "Publish layers to an R2 catalog", self.iface.mainWindow())
        self.action.triggered.connect(self.run)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToWebMenu(MENU, self.action)

    def unload(self):
        if self.action is not None:
            self.iface.removePluginWebMenu(MENU, self.action)
            self.iface.removeToolBarIcon(self.action)
            self.action = None
        if self.dialog is not None:
            if self.dialog.catalog_tab.draft is not None:
                self.dialog.catalog_tab.draft.clear()    # too late to ask
            self.dialog.close()
            self.dialog = None

    def run(self):
        # Reuse a single dialog instance; refresh its layer tree each time.
        if self.dialog is None:
            self.dialog = CloudStorageSyncDialog(self.iface,
                                                 self.iface.mainWindow())
        else:
            self.dialog.refresh()
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
