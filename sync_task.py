# -*- coding: utf-8 -*-
"""Background tasks for R2 Spatial Sync.

The pipeline is split between the worker thread (this file) and the main
thread (dialog.py) so that QLR / CSV construction — which needs live QGIS
layer objects — runs at the right time:

    SyncTask  (worker):  convert layers -> upload them
    main:                build QLR + CSV (with newly-uploaded files present)
                         and upload them synchronously
    MirrorTask (worker): list bucket and delete keys not in the active set

Both tasks only receive plain data (paths, dicts, strings) — never live QGIS
layer objects — so they are safe on a non-GUI thread.
"""

import os
import traceback

from qgis.PyQt.QtCore import pyqtSignal
from qgis.core import QgsTask, QgsMessageLog, Qgis

from . import conversion
from . import r2_client


class SyncTask(QgsTask):
    """Convert every job to FGB/COG and upload it to the bucket."""

    # status / log signals (delivered to the GUI thread automatically)
    stageChanged = pyqtSignal(str)
    logLine = pyqtSignal(str)

    def __init__(self, jobs, settings_dict, work_dir, target_crs):
        super().__init__("R2 Spatial Sync - convert & upload", QgsTask.CanCancel)
        self.jobs = jobs
        self.settings_dict = settings_dict
        self.work_dir = work_dir
        self.target_crs = target_crs or None

        # results, read by the dialog after the task finishes
        self.uploaded = []           # list of rel_keys uploaded
        self.active_full_keys = set()  # full bucket keys (prefixed)
        self.errors = []
        self._message = ""

    # ------------------------------------------------------------------ #
    def _log(self, text):
        self.logLine.emit(text)
        QgsMessageLog.logMessage(text, "R2 Spatial Sync", Qgis.Info)

    def _stage(self, text):
        self.stageChanged.emit(text)
        self._log(text)

    def _canceled(self):
        return self.isCanceled()

    # ------------------------------------------------------------------ #
    def run(self):
        try:
            return self._run_inner()
        except conversion.ConversionCancelled:
            self._message = "Process cancelled by the user."
            return False
        except Exception as exc:  # pragma: no cover
            self._message = str(exc)
            self._log("Critical error:\n" + traceback.format_exc())
            return False

    def _run_inner(self):
        conversion.apply_utf8_config()

        if not r2_client.boto3_available():
            self._message = ("boto3 is not installed in the QGIS Python environment. "
                             "Install it from the Settings tab and retry.")
            return False

        client = r2_client.R2Client(self.settings_dict)

        # 2 units per job (convert + upload)
        total_units = max(len(self.jobs) * 2, 1)
        done = 0

        def bump(n=1):
            nonlocal done
            done += n
            self.setProgress(min(99.0, done / total_units * 100.0))

        for idx, job in enumerate(self.jobs, start=1):
            if self._canceled():
                raise conversion.ConversionCancelled()

            dest = os.path.normpath(os.path.join(self.work_dir, job.rel_key))
            os.makedirs(os.path.dirname(dest), exist_ok=True)

            self._stage(f"Converting ({idx}/{len(self.jobs)}): {job.display_name}")
            try:
                if job.kind == "vector":
                    conversion.convert_vector(
                        job.src_path, job.layer_name, dest,
                        getattr(job, "vector_format", "fgb"),
                        self.target_crs, self._canceled)
                else:
                    conversion.convert_raster_to_cog(
                        job.src_path, dest, self.target_crs,
                        is_canceled=self._canceled)
            except conversion.ConversionCancelled:
                raise
            except Exception as exc:
                self.errors.append(f"Conversion failed - {job.display_name}: {exc}")
                self._log(f"  [X] Conversion failed: {job.display_name}: {exc}")
                bump(2)
                continue
            bump(1)

            if self._canceled():
                raise conversion.ConversionCancelled()

            self._stage(f"Uploading ({idx}/{len(self.jobs)}): {job.display_name}")
            try:
                client.upload_file(dest, job.rel_key,
                                   r2_client.guess_content_type(dest))
                self.active_full_keys.add(client.full_key(job.rel_key))
                self.uploaded.append(job.rel_key)
                self._log(f"  [^] uploaded: {job.rel_key}")
            except Exception as exc:
                self.errors.append(f"Upload failed - {job.rel_key}: {exc}")
                self._log(f"  [X] Upload failed: {job.rel_key}: {exc}")
            bump(1)

        self.setProgress(100.0)
        if self.errors:
            self._message = (f"Convert/upload stage finished with {len(self.errors)} "
                             f"error(s). {len(self.uploaded)} layer(s) uploaded.")
        else:
            self._message = (f"Convert/upload stage finished. "
                             f"{len(self.uploaded)} layer(s) uploaded.")
        return True

    def message(self):
        return self._message


# ====================================================================== #
class MirrorTask(QgsTask):
    """Delete bucket keys that are not in the 'active' set from this run."""

    stageChanged = pyqtSignal(str)
    logLine = pyqtSignal(str)

    def __init__(self, settings_dict, active_full_keys):
        super().__init__("R2 Spatial Sync - MIRROR mode", QgsTask.CanCancel)
        self.settings_dict = settings_dict
        self.active_full_keys = set(active_full_keys)
        self.deleted = []
        self.errors = []
        self._message = ""

    def _log(self, text):
        self.logLine.emit(text)
        QgsMessageLog.logMessage(text, "R2 Spatial Sync", Qgis.Info)

    def _stage(self, text):
        self.stageChanged.emit(text)
        self._log(text)

    def run(self):
        try:
            self._stage("MIRROR mode: checking for orphaned objects on the server...")
            client = r2_client.R2Client(self.settings_dict)
            self.setProgress(20)
            remote = client.list_keys()
            self.setProgress(60)

            # MIRROR only touches files the plugin produces (FGB / COG / QLR /
            # CSV). Anything else on the server is left alone, no matter what.
            orphans = sorted(remote - self.active_full_keys)
            to_delete = [k for k in orphans if r2_client.is_plugin_managed_key(k)]
            kept_foreign = [k for k in orphans if not r2_client.is_plugin_managed_key(k)]

            if kept_foreign:
                self._log(f"  Kept {len(kept_foreign)} non-managed file(s) "
                          f"(not .fgb / .parquet / .tif / .qlr / .csv):")
                for k in kept_foreign[:20]:
                    self._log(f"      [keep] {k}")
                if len(kept_foreign) > 20:
                    self._log(f"      ...and {len(kept_foreign) - 20} more.")

            if not to_delete:
                self._log("  No managed objects to delete on the server.")
                self._message = "MIRROR finished — no orphaned plugin files."
            else:
                client.delete_keys(to_delete)
                self.deleted.extend(to_delete)
                for k in to_delete:
                    self._log(f"  [-] deleted from server: {k}")
                self._message = f"{len(self.deleted)} managed object(s) deleted."
            self.setProgress(100)
            return True
        except Exception as exc:
            self.errors.append(str(exc))
            self._message = f"MIRROR delete failed: {exc}"
            self._log("MIRROR error:\n" + traceback.format_exc())
            return False

    def message(self):
        return self._message
