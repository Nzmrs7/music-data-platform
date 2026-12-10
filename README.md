# Music Data Platform: ListenBrainz extractor

Extracts listening data from the [ListenBrainz API](https://listenbrainz.readthedocs.io/en/latest/users/api/index.html) and uploads it, untouched, to a landing volume in Databricks. **That's all this repo does.**

Everything after landing (bronze, silver, gold, dashboards) lives in the separate [medallion-framework](https://github.com/Nzmrs7/medallion-framework) repo. The two meet only at the landing volume, whose layout is defined by the framework's landing contract.

```
ListenBrainz API ──► this repo (extract + upload) ──► landing volume ──► medallion-framework
```

The earlier all-in-one version (v1: bronze, silver, gold and a dashboard in one repo) was retired in favour of this split.

---

## What it does

A small Python package (`extractor/`) that pulls raw JSON from the [ListenBrainz API](https://listenbrainz.readthedocs.io/en/latest/users/api/index.html) and lands it as files, ready for the medallion framework to ingest. ListenBrainz is an open, non-profit listening-data service run by MetaBrainz. Its public statistics need no API key.

### What it extracts

All nine public sitewide statistics, plus artist enrichment. Each is described once in `STATS` (`extract.py`), and one function loads them all.

**Ranked lists**, paged with `count`/`offset` up to `LISTENBRAINZ_TOP_N`. Their artist MBIDs are queued for enrichment.

| Entity | Endpoint (`/1/stats/sitewide/...`) | One row is |
|---|---|---|
| `top_artists` | `artists` | an artist and its listen count |
| `top_recordings` | `recordings` | a track |
| `top_release_groups` | `release-groups` | an album, across all its editions |
| `top_releases` | `releases` | a specific edition of an album |

**Single responses**, where one request returns the whole result:

| Entity | Endpoint | One row is |
|---|---|---|
| `listening_activity` | `listening-activity` | total listens in one day (for week ranges) |
| `era_activity` | `era-activity` | listens to music released in one year |
| `artist_activity` | `artist-activity` | an artist's listens, with per-album counts nested |
| `artist_evolution_activity` | `artist-evolution-activity` | an artist's listens in one time unit (e.g. weekday) |
| `artist_map` | `artist-map` | a country: artist count, listens, and its artists |

**Enrichment:**

| Entity | Endpoint | Load pattern |
|---|---|---|
| `artists` | `GET /1/metadata/artist/` | Batched enrichment (area, type, begin year, tags) for artist MBIDs queued by the ranked charts |

Every statistic is landed only when ListenBrainz has recalculated it (`last_updated` moved), with its own watermark per entity and range.

**Individual listens** (`extractor/listens.py`): event-level data, one row per song a user played.

| Entity | Endpoint | Load pattern |
|---|---|---|
| `users` | `GET /1/stats/sitewide/artists` → `GET /1/stats/artist/{mbid}/listeners` | Builds a stable panel of users: the top few listeners of each sitewide top artist. Each listeners response is landed as `artist_listeners`, so how every user joined the panel is traceable |
| `user_listens` | `GET /1/user/{user}/listens` | Incremental per user: backfill on the first run, then only listens newer than the user's watermark |

How the listens load works:
- **Why seed from artists, not from one user's "similar users":** a panel grown from one person's neighbours shares one person's taste. Taking the top listeners of 25 different top artists spreads the panel across genres. Users in `LISTENBRAINZ_USERS` (e.g. your own account) are always added.
- **A stable panel:** once `LISTENS_MAX_USERS` users are found, discovery makes no more calls, so "listens per user over time" compares like with like.
- **Timestamp pagination:** the endpoint returns up to 1000 listens, newest first, and pages backwards with `max_ts` ("strictly older than"). The next page uses the oldest timestamp + 1, so listens sharing the boundary second are re-fetched rather than skipped; a page that sits entirely in one second still moves on.
- **Watermark per user:** the newest `listened_at` loaded. Each run stops paging once it reaches the watermark minus an overlap (`LISTENS_OVERLAP_SECONDS`, default 1 hour), which catches listens that reach ListenBrainz a little late.
- **Polite by design:** ListenBrainz asks clients not to scrape whole histories through this endpoint, so each user gets at most `LISTENS_MAX_PAGES_PER_USER` pages a run and the first run backfills only `LISTENS_BACKFILL_DAYS` (default 30).
- **Nothing lost at the cap:** if a user hits the page cap before the lower bound, the unfinished range is saved as a `gap` in state and the next run finishes it. A capped run that already had a gap merges the two into one.
- **Deleted or renamed users:** a 404 records the user in `users.missing`; they're skipped from then on, and the other users still load.

### Why ListenBrainz

The source changed three times while this project was being built, and the design kept each change contained to two files:
- **Spotify** cut new apps off from charts and many endpoints in 2024, then restricted Development Mode further in 2026.
- **Last.fm** began requiring a paid Pro subscription for API keys from 1 December 2026.
- **ListenBrainz** is open data with no key for public statistics.

Only `client.py`, `extract.py` and `listens.py` are source-specific.

### Engineering features

All retry, backoff and throttling logic lives once in `http.py` (`ApiClient`). The ListenBrainz client only defines its headers, how it reports errors, and how it signals rate limits.

- **Rate limiting, both proactive and reactive.** ListenBrainz advertises its limits on every response (`X-RateLimit-Remaining`, `X-RateLimit-Reset-In`).
  - When the window is used up, the client pauses before the next call instead of waiting to be rejected.
  - On a 429 it waits exactly `Reset-In` seconds, plus a 1-second margin.
  - Baseline pacing is one call per second, as ListenBrainz asks.
- **Identification:** every request sends a `User-Agent` with the app name and your contact address, which ListenBrainz requires. An optional user token (`LISTENBRAINZ_TOKEN`) is sent for higher limits.
- **Retries:**
  - 5xx and network errors use exponential backoff with jitter, up to a maximum number of retries.
  - Other 4xx errors fail fast, using the message from ListenBrainz's `{"code", "error"}` body.
- **204 handling:** a 204 means "statistics not calculated yet". It's treated as an empty result, not an error.
- **Non-JSON 200s:** a 200 whose body isn't JSON is usually a proxy, maintenance or bot-protection page. It's retried, and if it persists, the error reports the content type and the start of the body. The first real run hit exactly this.
- **Watermark from the source:** each stats response carries `last_updated`. If it hasn't moved since the last run, the snapshot is unchanged and nothing is landed.
- **Consistent snapshots:** all pages of a chart are fetched first and must share the same `last_updated`. If the stats were recalculated mid-paging, nothing is written and the next run retries. This prevents landing a snapshot stitched together from two different charts.
- **Incremental enrichment through a persistent queue:**
  - When a chart is landed, its artist MBIDs go into `artists.pending` in state. This happens in the same step that moves the chart's watermark, so one is never saved without the other.
  - Enrichment works through that queue in batches of 50, moving each batch to `artists.fetched` as it completes.
  - If enrichment fails, the queue survives. The next run finishes it even though the charts are now "unchanged" and won't be re-landed. That was a real bug, found on the first live run, and a regression test now covers it.
  - MBIDs with no metadata are marked fetched, so they aren't requested forever. Entries without an MBID are skipped.
- **State:** written atomically and saved after every entity, including one that fails partway, so data already landed is never fetched again.
- **Delivery semantics:** at-least-once. Downstream deduplicates on natural keys, e.g. chart + range + `last_updated` + rank, or user + `listened_at` + `recording_msid` for listens.
- **Raw landing format:** one file per API page, wrapped in an envelope with lineage metadata:
  ```
  data/landing/<entity>/ingest_date=YYYY-MM-DD/<run_id>_<page>.json
  {"_meta": {"run_id", "entity", "page", "extracted_at"}, "payload": <raw API response>}
  ```
- **Upload:** an outbox pattern. Pending files are uploaded to a Unity Catalog volume, then moved to `data/uploaded/`. Interrupted uploads simply resume on the next run.

### Known limitations

- Sitewide stats only change when ListenBrainz recalculates them, so most runs will correctly land nothing.
- `artist_mbid` can be null, and ListenBrainz may list the same name both with and without an MBID. Downstream must handle both cases.
- Data-quality issues seen in live data, for downstream to handle:
  - `era_activity` includes future release years (e.g. 2027, 2029).
  - The same artist MBID can appear under different spellings (e.g. "Jin" / "JIN", "j‐hope" / "j-hope"), so downstream must aggregate by MBID, not by name.
  - `artist_activity` returns `artist_mbid: null`, so it joins to artists by name only.
- If a response ever lacks `last_updated`, it's landed anyway (without change detection) and a warning is logged.
- The latest `listening_activity` bucket can still be filling up. Downstream should treat it as provisional until a later snapshot supersedes it.
- ListenBrainz's user base differs from the big streaming services. Present these as ListenBrainz listening trends, not global charts.
- `ingest_date` partitions use UTC.
- A listen submitted long after it was played (e.g. a bulk import with old timestamps) lands below that user's watermark and isn't picked up. ListenBrainz's export API is the tool for full-history imports.
- The listener panel is drawn from heavy listeners of popular artists, so it over-represents very active users. Present per-user results as "this panel", not as typical ListenBrainz users.
- Usernames are public on ListenBrainz, but they're still people. Aggregate or hash them before publishing anything per user.

### Setup

```bash
python -m venv .venv
source .venv/Scripts/activate    # Git Bash on Windows; macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env             # then set LISTENBRAINZ_CONTACT (your email or a URL)
python -m extractor run
```

No account or key is needed. Optionally, create a ListenBrainz account and put its user token in `LISTENBRAINZ_TOKEN` for higher rate limits.

```bash
python -m extractor run                          # all entities
python -m extractor run --entities top_artists   # just one
python -m extractor run --entities users user_listens   # individual listens only
python -m extractor run --upload                 # extract + upload to Databricks
```

### Tests

```bash
pytest -q        # HTTP mocked with `responses`, no network needed
ruff check .
```

The tests cover:
- retry, backoff and give-up behaviour;
- 4xx errors failing fast;
- ListenBrainz rate-limit headers, both the proactive pause and the 429 wait;
- 204 handling, the User-Agent and the token;
- non-JSON and empty 200 responses;
- the watermark skip and the mid-paging consistency check;
- batched enrichment from the persistent queue, including recovery after a failed run;
- partial-failure state handling, atomic state writes and upload resumption;
- listener-panel discovery (per-artist and panel caps, configured users, progress kept on failure);
- listens backfill, `max_ts` paging, watermark + overlap, the page cap and its gap being finished next run, one-second pages, and 404 users.

### Project layout

```
extractor/
  http.py      shared ApiClient: retries, backoff, throttling, pauses
  client.py    ListenBrainz client: headers, rate-limit signals, 204, error body
  extract.py   sitewide chart snapshots + incremental artist enrichment
  listens.py   user panel discovery + incremental individual listens
  writer.py    raw landing files with lineage envelope
  state.py     atomic state store
  upload.py    Unity Catalog volume upload (outbox pattern)
  run.py       entity registry + one run
  __main__.py  CLI
tests/unit/    pytest suite
```

---

## Scheduling

A daily GitHub Actions workflow (`.github/workflows/pipeline.yml`) runs the extraction with no laptop involved:

```
GitHub Actions (06:05 UTC daily, or "Run workflow")
 └─ extract: state pull → extract from ListenBrainz → upload to landing volume → state push
```

- **State lives in a volume** (`/Volumes/music/raw/state/watermarks.json`), because GitHub runners are thrown away after each run. State is pushed only after a successful upload: a failed run leaves the watermarks where they were, so the next run fetches the same data again (at-least-once; downstream dedupes).
- **No overlapping runs:** a `concurrency` group, since two runs would race on the watermark file.
- **Secrets** (`DATABRICKS_HOST`, `DATABRICKS_TOKEN`, `LISTENBRAINZ_CONTACT`, optional `LISTENBRAINZ_TOKEN`) are GitHub repository secrets, never in the repo. `LISTENBRAINZ_USERS` is an optional repository variable.
- **Monitoring:** a failed step fails the workflow, and GitHub emails you.

This repo doesn't start any downstream processing. The medallion framework picks up new files from the landing volume on its own.

## CI

`.github/workflows/ci.yml` runs on every push and pull request:

| Check | What it catches |
|---|---|
| `lint` | Style problems and common bugs (`ruff check`, `ruff format --check`) |
| `test` | The unit tests (HTTP mocked, no network) |
| `secret-scan` | Tokens or keys committed by accident, across the whole git history (gitleaks) |
