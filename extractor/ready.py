"""Writes the "delivery complete" marker to the landing volume.

The marker tells the medallion framework that a delivery is finished. Its job
watches only <volume_path>/_ready/, which gets one small file per successful run.
That keeps the folder far below Databricks' file-arrival trigger limit, while the
entity folders can grow without limit. Bronze never reads _ready/.

Run this as the last step of a run, only after every upload (and the state push)
succeeded. A failed run writes no marker, so bronze never starts on half a delivery.
"""

from __future__ import annotations

import io
import json
import logging
from datetime import datetime, timezone

log = logging.getLogger(__name__)

READY_FOLDER = "_ready"
PRODUCER = "music-data-platform"


def write_ready_marker(volume_path: str, workspace_client=None, now: datetime | None = None) -> str:
    if workspace_client is None:
        from databricks.sdk import WorkspaceClient

        workspace_client = WorkspaceClient()

    now = now or datetime.now(timezone.utc)
    target = f"{volume_path.rstrip('/')}/{READY_FOLDER}/{now:%Y%m%dT%H%M%SZ}.json"
    body = json.dumps({"producer": PRODUCER, "ready_at": now.isoformat()}).encode()
    workspace_client.files.upload(target, io.BytesIO(body), overwrite=True)
    log.info("Wrote ready marker %s", target)
    return target
