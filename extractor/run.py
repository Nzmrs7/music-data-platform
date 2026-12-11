"""Orchestrates one extraction run across the selected entities."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .client import ListenBrainzClient
from .config import Settings
from .extract import ExtractResult, extract_artists
from .listens import ListensConfig, extract_user_listens, extract_users
from .state import StateStore
from .writer import LandingWriter

log = logging.getLogger(__name__)


@dataclass
class RunContext:
    client: ListenBrainzClient
    writer: LandingWriter
    state: StateStore
    listens: ListensConfig = field(default_factory=ListensConfig)


# `users` first so newly discovered users are loaded in the same run; then their listens,
# which queue the artists they played; then `artists`, which enriches that queue.
STEPS: dict[str, Callable[[RunContext], ExtractResult]] = {
    "users": lambda c: extract_users(c.client, c.writer, c.state, c.listens),
    "user_listens": lambda c: extract_user_listens(c.client, c.writer, c.state, c.listens),
    "artists": lambda c: extract_artists(c.client, c.writer, c.state),
}
ALL_ENTITIES = tuple(STEPS)


def run_extraction(
    ctx: RunContext, entities: tuple[str, ...] = ALL_ENTITIES
) -> list[ExtractResult]:
    """Run entities in registry order. State is saved after each entity, including one that
    fails, so progress already landed is never fetched again."""
    results: list[ExtractResult] = []
    for entity in (e for e in ALL_ENTITIES if e in entities):
        try:
            result = STEPS[entity](ctx)
        finally:
            ctx.state.save()
        results.append(result)
    return results


def main(settings: Settings, entities: tuple[str, ...]) -> None:
    run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}_{uuid.uuid4().hex[:6]}"
    ctx = RunContext(
        client=ListenBrainzClient(
            settings.contact, settings.token, min_interval=settings.min_interval
        ),
        writer=LandingWriter(settings.landing_dir, run_id),
        state=StateStore(settings.watermarks_path),
        listens=settings.listens,
    )
    log.info("Run %s starting: %s", run_id, ", ".join(entities))
    for r in run_extraction(ctx, entities):
        note = "  (unchanged, skipped)" if r.unchanged else ""
        log.info("  %-26s pages=%-4d records=%d%s", r.entity, r.pages, r.records, note)
    log.info(
        "Run %s done: %d files, %d API calls",
        run_id,
        len(ctx.writer.files_written),
        ctx.client.request_count,
    )
