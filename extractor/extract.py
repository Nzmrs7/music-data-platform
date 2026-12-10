"""Shared extraction pieces and artist enrichment.

Delivery is at-least-once: a page may be landed twice (e.g. a rerun after a crash
before state was saved). Downstream deduplicates on natural keys, so this is safe.

Artist enrichment works from a persistent queue in state ("artists.pending"). The
individual-listens loader (`listens.py`) adds the artist MBIDs found in each user's listens
to that queue in the same step that moves the user's watermark, so the artists actually
played by the panel are the ones enriched. If enrichment fails, the queue survives and the
next run finishes it, even though those listens won't be landed again.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass

from .client import ListenBrainzClient
from .state import StateStore
from .writer import LandingWriter

log = logging.getLogger(__name__)

METADATA_BATCH = 50


@dataclass
class ExtractResult:
    entity: str
    pages: int = 0
    records: int = 0
    unchanged: bool = False


def queue_artists(state: StateStore, mbids: Iterable[str]) -> None:
    """Add artist MBIDs to the enrichment queue, skipping ones already fetched."""
    fetched = set(state.get("artists.fetched", []))
    pending = set(state.get("artists.pending", [])) | ({m for m in mbids if m} - fetched)
    state.set("artists.pending", sorted(pending))


def extract_artists(
    client: ListenBrainzClient, writer: LandingWriter, state: StateStore
) -> ExtractResult:
    """Enrich every queued artist, METADATA_BATCH MBIDs per request.

    After each batch, its MBIDs move from "artists.pending" to "artists.fetched", so a
    failure part-way only leaves the unfinished batches queued for the next run. MBIDs
    the API has no data for are marked fetched too, so they aren't requested forever.
    """
    result = ExtractResult("artists")
    fetched = set(state.get("artists.fetched", []))
    pending = sorted(set(state.get("artists.pending", [])) - fetched)
    total = len(pending)
    while pending:
        batch, pending = pending[:METADATA_BATCH], pending[METADATA_BATCH:]
        body = client.get("/1/metadata/artist/", {"artist_mbids": ",".join(batch), "inc": "tag"})
        items = body if isinstance(body, list) else []
        if items:
            result.pages += 1
            result.records += len(items)
            writer.write_page(result.entity, result.pages, items)
        fetched.update(batch)
        state.set("artists.fetched", sorted(fetched))
        state.set("artists.pending", pending)
    log.info("artists: enriched %d of %d queued", result.records, total)
    return result
