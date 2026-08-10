# -*- coding: utf-8 -*-
"""Compute the relationship between the current plan and what's on the server.

Given the layer-tree selection (and any external files / folders) the user has
chosen, this builds the set of bucket keys the next sync run *would* produce,
and classifies every object on the server into one of four statuses for the
"Server contents" panel:

    NEW           — will be created by the next run (no object with this key yet)
    OVERWRITE     — already on the server; the next run will replace it
    ORPHAN        — managed file on the server that the next run won't touch
                    (deleted by MIRROR if MIRROR is on)
    FOREIGN       — non-managed file (other extension); never touched, even by MIRROR

The module is pure logic — no Qt, no QGIS API calls — so it can be unit-tested
and is safe to call from either thread.
"""

from . import r2_client


# Status constants — used as opaque strings in the UI table.
NEW = "new"
OVERWRITE = "overwrite"
ORPHAN = "orphan"
FOREIGN = "foreign"


def planned_keys_from_jobs(jobs, full_key_fn, include_qlr_csv=True,
                           bucket_name=None):
    """Return the set of full bucket keys the next sync run would write.

    Args:
        jobs: list of SyncJob built by layer_collector.
        full_key_fn: callable that turns a relative key into a full bucket key
                     (typically the bound method R2Client.full_key).
        include_qlr_csv: whether to also include the QLR / CSV manifest keys
                        (because their filenames depend on the bucket name).
        bucket_name: the bucket name — used to derive the QLR filename.

    Returns:
        set[str] — full bucket keys.
    """
    keys = set()
    for job in jobs:
        keys.add(full_key_fn(job.rel_key))

    if include_qlr_csv:
        # match the names dialog.py uses when it builds these
        from . import layer_collector
        safe = layer_collector.sanitize_name(str(bucket_name) or "bucket")
        keys.add(full_key_fn(f"{safe}_lastUpload.qlr"))
        keys.add(full_key_fn(f"{safe}_connections.qlr"))
        keys.add(full_key_fn(f"{safe}_connectionsList.csv"))

    return keys


def classify(server_objects, planned_keys):
    """Annotate every server object with a status. Returns a new list of dicts.

    server_objects: list returned by R2Client.list_objects() — each is
        {key, size, last_modified}.
    planned_keys: set of full bucket keys that the next run would write.

    The returned dicts keep the original fields and add:
        status: one of NEW / OVERWRITE / ORPHAN / FOREIGN  (NEW never appears
                here — it's listed separately by planned_only_keys).
    """
    classified = []
    for obj in server_objects:
        key = obj["key"]
        managed = r2_client.is_plugin_managed_key(key)
        if key in planned_keys:
            status = OVERWRITE
        elif managed:
            status = ORPHAN
        else:
            status = FOREIGN
        classified.append({**obj, "status": status})
    return classified


def planned_only_keys(server_objects, planned_keys):
    """Return the planned keys that are NOT yet on the server (i.e. NEW)."""
    existing = {obj["key"] for obj in server_objects}
    return sorted(planned_keys - existing)
