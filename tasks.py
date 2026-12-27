# -*- coding: utf-8 -*-
"""Background work: the generic worker task and the conversion loop.

Worker threads only get plain data (paths, dicts, strings), never live layers
or widgets.
"""

import os
import traceback

from qgis.PyQt.QtCore import pyqtSignal
from qgis.core import QgsTask, QgsMessageLog, Qgis

from . import catalog
from . import conversion
from . import layer_collector


FGB_HINT = ("When some rows of a layer have no geometry, FlatGeobuf drops them "
            "and GeoParquet keeps them.")


def convert_job(job, work_dir, is_canceled):
    """Convert one job into work_dir, in the format and CRS it asks for.

    Returns (path, text), where text tells about features that were lost on
    the way and is empty when all are there. Typically that is FlatGeobuf,
    which cannot hold rows without geometry together with a spatial index.
    """
    dest = os.path.normpath(os.path.join(work_dir, job.rel_key))
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if job.kind != "vector":
        conversion.convert_raster_to_cog(job.src_path, dest, job.target_crs,
                                         is_canceled=is_canceled)
        return dest, ""
    source, name = job.src_path, job.layer_name
    encoding = job.encoding
    if encoding is None:              # an added file, not a project layer
        encoding = conversion.encoding_from_cpg(source, name)
    if not conversion.is_utf8(encoding):
        source, name = layer_collector.decoded_copy(job, work_dir)
    conversion.convert_vector(source, name, dest, job.vector_format,
                              job.target_crs, is_canceled)
    lost = conversion.lost_features(job.src_path, job.layer_name, dest)
    return dest, (f"{catalog.ltr(job.display_name)}: {lost[0]} features in the "
                  f"source, {lost[1]} after conversion" if lost else "")


class CallTask(QgsTask):
    """Run fn(task) on a worker thread and keep what it returns.

    fn must not touch layers or widgets. `on_done(task)` is called on the main
    thread when it ends: look at task.error / task.cancelled / task.result.
    """

    stageChanged = pyqtSignal(str)
    logLine = pyqtSignal(str)

    def __init__(self, title, fn, on_done):
        super().__init__(title, QgsTask.Flag.CanCancel)
        self._fn = fn
        self._on_done = on_done
        self.result = None
        self.error = ""
        self.cancelled = False

    def log(self, text):
        self.logLine.emit(text)
        QgsMessageLog.logMessage(text, "Cloud Storage Sync",
                                 Qgis.MessageLevel.Info)

    def stage(self, fraction, text):
        self.setProgress(min(99.0, fraction * 100.0))
        self.stageChanged.emit(text)

    def run(self):
        try:
            self.result = self._fn(self)
            return True
        except (catalog.Cancelled, conversion.ConversionCancelled):
            self.cancelled = True
        except catalog.CatalogError as exc:
            self.error = str(exc)
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            self.log("Error:\n" + traceback.format_exc())
        return False

    def finished(self, _success):
        if self.isCanceled() and self.result is None and not self.error:
            self.cancelled = True
        self._on_done(self)


def convert_jobs(task, jobs, work_dir, share=1.0):
    """Convert jobs into work_dir.

    Returns (converted jobs, error texts, texts about features that were lost).
    """
    conversion.apply_utf8_config()
    done, errors, lost = [], [], []
    for i, job in enumerate(jobs):
        if task.isCanceled():
            raise conversion.ConversionCancelled()
        task.stage(i / len(jobs) * share,
                   f"Converting ({i + 1}/{len(jobs)}): {job.display_name}")
        try:
            text = convert_job(job, work_dir, task.isCanceled)[1]
            if text:
                lost.append(text)
                task.log("  [!] " + text)
            done.append(job)
        except conversion.ConversionCancelled:
            raise
        except Exception as exc:
            errors.append(f"{job.display_name}: {exc}")
            task.log(f"  [X] Conversion failed: {job.display_name}: {exc}")
    return done, errors, lost
