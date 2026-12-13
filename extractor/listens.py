"""Individual listens: discover a panel of users, then load each user's listens incrementally.

Two entities:

`users` (discovery)
    Builds a panel of up to MAX_USERS public users. Seeding from one person's "similar users"
    would give a panel with one person's taste, so instead we take the sitewide top artists
    and, for each, the top few listeners (`/1/stats/artist/{mbid}/listeners`). Users found
    this way span many artists and genres.
    - The panel is stable: once it is full, discovery makes no calls. A changing panel would
      make "listens per user over time" meaningless.
    - Users named in LISTENBRAINZ_USERS (e.g. your own account) are always included.
    - Every listeners response is landed as `artist_listeners`, so how each user entered the
      panel is traceable downstream.
    - The panel is saved after each artist, so a failure part-way keeps what was found.

`user_listens` (incremental listens)
    `GET /1/user/{user}/listens` returns listens newest first, up to 1000 per call, paged
    backwards with `max_ts` (strictly older than). For each user:
    - first run: backfill the last BACKFILL_DAYS
    - later runs: everything newer than the user's watermark (newest `listened_at` loaded),
      minus an OVERLAP so listens that reach ListenBrainz a little late are still caught
    - at most MAX_PAGES_PER_USER pages per run, as ListenBrainz asks clients not to scrape
      whole histories through this endpoint. If the cap is hit before the lower bound, the
      unfinished range is saved as a "gap" and the next run finishes it. Nothing is skipped.
    - a user that no longer exists (404) is recorded in `users.missing` and skipped from then on.
    - the artist MBIDs in each user's listens are queued for `artists` enrichment.

Pages are landed untouched, so the last page of a user can include listens below the lower
bound, and the overlap re-lands a few listens. Delivery is at-least-once; downstream deduplicates
on (user_name, listened_at, recording_msid).

Known limitation: a listen submitted much later than it was played (e.g. a bulk import with
old timestamps) falls below the watermark and is missed. The export API is the tool for full
historical imports.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .client import ListenBrainzClient
from .extract import ExtractResult, queue_artists
from .http import ApiError
from .state import StateStore
from .writer import LandingWriter

log = logging.getLogger(__name__)

LISTENS_PAGE_SIZE = 1000  # ListenBrainz MAX_ITEMS_PER_GET


@dataclass(frozen=True)
class ListensConfig:
    seed_artists: int = 25  # sitewide top artists to take listeners from
    listeners_per_artist: int = 4  # top listeners taken per artist
    max_users: int = 50  # size of the discovered panel
    extra_users: tuple[str, ...] = ()  # always tracked (e.g. your own account)
    discovery_range: str = "month"
    backfill_days: int = 30
    max_pages_per_user: int = 10
    overlap_seconds: int = 3600


# ---- discovery --------------------------------------------------------------------------


def extract_users(
    client: ListenBrainzClient,
    writer: LandingWriter,
    state: StateStore,
    cfg: ListensConfig,
) -> ExtractResult:
    """Fill the user panel from the top listeners of the sitewide top artists."""
    result = ExtractResult("users")
    now = datetime.now(timezone.utc).isoformat()
    tracked: dict[str, dict] = dict(state.get("users.tracked", {}))
    missing = set(state.get("users.missing", []))

    for user in cfg.extra_users:
        if user not in tracked:
            tracked[user] = {"found_via": "config", "added_at": now}
            result.records += 1
    state.set("users.tracked", tracked)

    def discovered() -> int:
        return sum(1 for u in tracked.values() if u["found_via"] != "config")

    if discovered() >= cfg.max_users:
        result.unchanged = True
        log.info("users: panel full (%d discovered users); no discovery needed", discovered())
        return result

    body = client.get(
        "/1/stats/sitewide/artists", {"range": cfg.discovery_range, "count": cfg.seed_artists}
    )
    artists = (body.get("payload") or {}).get("artists", [])
    for artist in artists:
        if discovered() >= cfg.max_users:
            break
        mbid = artist.get("artist_mbid")
        if not mbid:
            continue  # charts can list artists without an MBID
        body = client.get(f"/1/stats/artist/{mbid}/listeners", {"range": cfg.discovery_range})
        listeners = (body.get("payload") or {}).get("listeners", [])
        if not listeners:
            continue  # 204: not calculated yet
        result.pages += 1
        writer.write_page("artist_listeners", result.pages, body)
        added = 0
        for listener in listeners:
            name = listener.get("user_name")
            if not name or name in tracked or name in missing:
                continue
            tracked[name] = {
                "found_via": f"artist:{mbid}",
                "found_via_name": artist.get("artist_name"),
                "added_at": now,
            }
            added += 1
            result.records += 1
            if added >= cfg.listeners_per_artist or discovered() >= cfg.max_users:
                break
        state.set("users.tracked", tracked)  # keep progress if a later artist fails

    log.info("users: %d added, %d tracked in total", result.records, len(tracked))
    return result


# ---- listens ----------------------------------------------------------------------------


def _artist_mbids(listens: list[dict]) -> set[str]:
    """Artist MBIDs of a page of listens, for enrichment.

    Prefers ListenBrainz's own MusicBrainz match (`mbid_mapping`); falls back to the IDs the
    user's client submitted (`additional_info`), which are unvalidated. An ID with no
    metadata is simply marked fetched by the enrichment step.
    """
    found: set[str] = set()
    for listen in listens:
        meta = listen.get("track_metadata") or {}
        mapped = (meta.get("mbid_mapping") or {}).get("artist_mbids")
        submitted = (meta.get("additional_info") or {}).get("artist_mbids")
        ids = mapped or submitted
        if isinstance(ids, list):
            found.update(m for m in ids if isinstance(m, str) and m)
    return found


@dataclass
class _PageDown:
    pages: int = 0
    records: int = 0
    newest: int | None = None
    reached: bool = False  # got down to the lower bound (or the user's oldest listen)
    cursor: int | None = None  # max_ts for the next page, if not reached
    artist_mbids: set[str] = field(default_factory=set)


def _page_down(
    client: ListenBrainzClient,
    writer: LandingWriter,
    user: str,
    start_max_ts: int | None,
    lower: int,
    budget: int,
    first_page_no: int,
) -> _PageDown:
    """Land pages of `user`'s listens, newest first, from `start_max_ts` down to `lower`."""
    out = _PageDown(cursor=start_max_ts)
    max_ts = start_max_ts
    while out.pages < budget:
        params = {"count": LISTENS_PAGE_SIZE}
        if max_ts is not None:
            params["max_ts"] = max_ts
        body = client.get(f"/1/user/{user}/listens", params)
        listens = (body.get("payload") or {}).get("listens", [])
        if not listens:
            out.reached = True
            return out
        out.pages += 1
        out.records += len(listens)
        writer.write_page("user_listens", first_page_no + out.pages - 1, body)

        out.artist_mbids |= _artist_mbids(listens)
        stamps = [li["listened_at"] for li in listens]
        out.newest = max(stamps) if out.newest is None else max(out.newest, max(stamps))
        oldest = min(stamps)
        if oldest <= lower or len(listens) < LISTENS_PAGE_SIZE:
            out.reached = True
            return out
        # max_ts is "strictly older than", so oldest + 1 re-fetches listens sharing the
        # boundary second instead of skipping them (downstream dedupes). If that wouldn't move
        # the cursor (a whole page in one second), step past it.
        next_max = oldest + 1
        max_ts = next_max if max_ts is None or next_max < max_ts else oldest
        out.cursor = max_ts
    return out


def extract_user_listens(
    client: ListenBrainzClient,
    writer: LandingWriter,
    state: StateStore,
    cfg: ListensConfig,
    now: Callable[[], float] = time.time,
) -> ExtractResult:
    """Land new listens for every tracked user, finishing any gap left by an earlier run.

    A user whose requests keep failing (e.g. a bot-protection page) is skipped for this run:
    their watermark and gap stay as they were, so the next run retries them, and the other
    users still load. The run fails only if every user failed.
    """
    result = ExtractResult("user_listens")
    tracked = sorted(state.get("users.tracked", {}))
    missing = set(state.get("users.missing", []))
    capped = 0
    failed: list[str] = []
    last_error: ApiError | None = None

    for user in tracked:
        if user in missing:
            continue
        try:
            capped += _extract_one_user(client, writer, state, cfg, now, user, result, missing)
        except ApiError as exc:
            failed.append(user)
            last_error = exc
            # Pages this user wrote before failing still get uploaded (silver dedupes the
            # re-fetch); count them so later page numbers don't reuse their file names.
            result.pages = _pages_written(writer)
            log.warning("user_listens: skipping %r this run, retried next run: %s", user, exc)

    attempted = len(set(tracked) - missing)
    if failed and len(failed) == attempted:
        raise last_error  # nothing loaded at all: fail the run
    if failed:
        log.warning(
            "user_listens: %d of %d user(s) skipped this run: %s",
            len(failed), attempted, ", ".join(failed),
        )  # fmt: skip
    if capped:
        log.info("user_listens: %d user(s) hit the page cap; the rest loads next run", capped)
    log.info("user_listens: %d listens from %d user(s)", result.records, attempted - len(failed))
    return result


def _pages_written(writer: LandingWriter) -> int:
    return sum(1 for p in writer.files_written if p.parent.parent.name == "user_listens")


def _extract_one_user(
    client: ListenBrainzClient,
    writer: LandingWriter,
    state: StateStore,
    cfg: ListensConfig,
    now: Callable[[], float],
    user: str,
    result: ExtractResult,
    missing: set[str],
) -> int:
    """Land one user's new listens; returns 1 if the page cap left a gap, else 0."""
    wm_key, gap_key = f"user_listens.{user}.watermark", f"user_listens.{user}.gap"
    watermark = state.get(wm_key)
    gap = state.get(gap_key)
    if watermark is None:
        lower = int(now()) - cfg.backfill_days * 86400
    else:
        lower = watermark - cfg.overlap_seconds

    try:
        new = _page_down(
            client, writer, user, None, lower, cfg.max_pages_per_user, result.pages + 1
        )
    except ApiError as exc:
        if exc.status == 404:
            log.warning("user_listens: user %r not found; skipping from now on", user)
            missing.add(user)
            state.set("users.missing", sorted(missing))
            return 0
        raise
    result.pages += new.pages
    result.records += new.records
    artist_mbids = set(new.artist_mbids)

    if not new.reached:
        # Cap hit before the lower bound: the unfinished range joins any older gap.
        gap = {"max_ts": new.cursor, "min_ts": gap["min_ts"] if gap else lower}
    elif gap:
        older = _page_down(
            client,
            writer,
            user,
            gap["max_ts"],
            gap["min_ts"],
            cfg.max_pages_per_user - new.pages,
            result.pages + 1,
        )
        result.pages += older.pages
        result.records += older.records
        artist_mbids |= older.artist_mbids
        gap = None if older.reached else {"max_ts": older.cursor, "min_ts": gap["min_ts"]}

    # Only after this user's pages are written: move the watermark, record the gap and
    # queue the artists for enrichment together, so none is saved without the others.
    if new.newest is not None and (watermark is None or new.newest > watermark):
        state.set(wm_key, new.newest)
    state.set(gap_key, gap)
    if artist_mbids:
        queue_artists(state, artist_mbids)
    return 1 if gap else 0
