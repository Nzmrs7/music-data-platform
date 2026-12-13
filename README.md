# Music Data Platform: ListenBrainz extractor

Extracts individual listens and artist details from the [ListenBrainz API](https://listenbrainz.readthedocs.io/en/latest/users/api/index.html) and uploads them, untouched, to a landing volume in Databricks. **That's all this repo does.**

Everything after landing (bronze, silver, gold, dashboards) lives in the separate [medallion-framework](https://github.com/Nzmrs7/medallion-framework) repo. The two meet only at the landing volume, whose layout is defined by the framework's landing contract.

```
ListenBrainz API ──► this repo (extract + upload) ──► landing volume ──► medallion-framework
```

The earlier all-in-one version (v1: bronze, silver, gold and a dashboard in one repo) was retired in favour of this split.

---

## What it does

A small Python package (`extractor/`) that pulls raw JSON from the [ListenBrainz API](https://listenbrainz.readthedocs.io/en/latest/users/api/index.html) and lands it as files, ready for the medallion framework to ingest. ListenBrainz is an open, non-profit listening-data service run by MetaBrainz. Its public endpoints need no API key.

### What it extracts

Event-level listening data for a panel of users, plus details of the artists they played. Every run goes through three entities, in this order:

| Entity | Endpoint | What it lands |
|---|---|---|
| `users` | `GET /1/stats/sitewide/artists` → `GET /1/stats/artist/{mbid}/listeners` | Builds a stable panel of users: the top few listeners of each sitewide top artist. Each listeners response is landed as `artist_listeners`, so how every user joined the panel is traceable |
| `user_listens` | `GET /1/user/{user}/listens` | One record per song a panel user played. Incremental per user: backfill on the first run, then only listens newer than the user's watermark |
| `artists` | `GET /1/metadata/artist/` | Details of every artist the panel played: type, area, begin/end year, gender, tags/genres. Batched, 50 per request, each artist fetched once |

How the listens load works:
- **Why seed from artists, not from one user's "similar users":** a panel grown from one person's neighbours shares one person's taste. Taking the top listeners of 25 different top artists spreads the panel across genres. Users in `LISTENBRAINZ_USERS` (e.g. your own account) are always added.
- **A stable panel:** once `LISTENS_MAX_USERS` users are found, discovery makes no more calls, so "listens per user over time" compares like with like.
- **Timestamp pagination:** the endpoint returns up to 1000 listens, newest first, and pages backwards with `max_ts` ("strictly older than"). The next page uses the oldest timestamp + 1, so listens sharing the boundary second are re-fetched rather than skipped; a page that sits entirely in one second still moves on.
- **Watermark per user:** the newest `listened_at` loaded. Each run stops paging once it reaches the watermark minus an overlap (`LISTENS_OVERLAP_SECONDS`, default 1 hour), which catches listens that reach ListenBrainz a little late.
- **Polite by design:** ListenBrainz asks clients not to scrape whole histories through this endpoint, so each user gets at most `LISTENS_MAX_PAGES_PER_USER` pages a run and the first run backfills only `LISTENS_BACKFILL_DAYS` (default 30).
- **Nothing lost at the cap:** if a user hits the page cap before the lower bound, the unfinished range is saved as a `gap` in state and the next run finishes it. A capped run that already had a gap merges the two into one.
- **Deleted or renamed users:** a 404 records the user in `users.missing`; they're skipped from then on, and the other users still load.

How artist enrichment works:
- **Fed by the listens:** the artist MBIDs in each user's listens go into a persistent queue (`artists.pending` in state), in the same step that moves that user's watermark. ListenBrainz's own MusicBrainz match (`mbid_mapping`) is preferred; the IDs the user's app submitted are the fallback.
- **Batched:** the queue is worked through 50 artists per request, and each batch moves to `artists.fetched` as it completes, so every artist is fetched once.
- **Survives failures:** if enrichment fails, the queue remains and the next run finishes it, even if there are no new listens to re-discover those artists.
- MBIDs with no metadata are marked fetched, so they aren't requested forever.

### Why ListenBrainz

The source changed three times while this project was being built, and the design kept each change contained to the source-specific files:
- **Spotify** cut new apps off from charts and many endpoints in 2024, then restricted Development Mode further in 2026.
- **Last.fm** began requiring a paid Pro subscription for API keys from 1 December 2026.
- **ListenBrainz** is open data; its public endpoints need no key.

Only `client.py`, `extract.py` and `listens.py` are source-specific.

### Engineering features

All retry, backoff and throttling logic lives once in `http.py` (`ApiClient`). The ListenBrainz client only defines its headers, how it reports errors, and how it signals rate limits.

- **Rate limiting, both proactive and reactive.** ListenBrainz advertises its limits on every response (`X-RateLimit-Remaining`, `X-RateLimit-Reset-In`).
  - When the window is used up, the client pauses before the next call instead of waiting to be rejected.
  - On a 429 it waits exactly `Reset-In` seconds, plus a 1-second margin.
  - Baseline pacing is one call per second, as ListenBrainz asks. `LISTENBRAINZ_MIN_INTERVAL` slows it down (e.g. `3`), without code changes.
- **Bot protection is a separate layer.** Even within the published rate limits, the site can answer with a "Verifying your browser" HTML page, more often for requests from cloud servers such as GitHub Actions runners. It's not a rate limit (no 429, nothing to wait out), so the extractor reports it clearly instead of mistaking it for data. Slower pacing and a smaller first run make it less likely.
- **Identification:** every request sends a `User-Agent` with the app name and your contact address, which ListenBrainz requires. An optional user token (`LISTENBRAINZ_TOKEN`) is sent for higher limits.
- **Retries:**
  - 5xx and network errors use exponential backoff with jitter, up to a maximum number of retries.
  - Other 4xx errors fail fast, using the message from ListenBrainz's `{"code", "error"}` body.
- **204 handling:** a 204 means "statistics not calculated yet" (e.g. an artist's listeners). It's treated as an empty result, not an error.
- **Non-JSON 200s:** a 200 whose body isn't JSON is usually a proxy, maintenance or bot-protection page. It's retried, and if it persists, the error reports the content type and the start of the body. The first real run hit exactly this.
- **Incremental everywhere:** listens by per-user watermark, artists through a persistent queue, and the user panel stops growing once full.
- **State:** written atomically and saved after every entity, including one that fails partway, so data already landed is never fetched again.
- **Delivery semantics:** at-least-once. Downstream deduplicates on natural keys: user + `listened_at` + `recording_msid` for listens, the artist MBID for artists.
- **Raw landing format:** one file per API page, wrapped in an envelope with lineage metadata:
  ```
  data/landing/<entity>/ingest_date=YYYY-MM-DD/<run_id>_<page>.json
  {"_meta": {"run_id", "entity", "page", "extracted_at"}, "payload": <raw API response>}
  ```
- **Upload:** an outbox pattern. Pending files are uploaded to a Unity Catalog volume, then moved to `data/uploaded/`. Interrupted uploads simply resume on the next run.

### Known limitations

- Listens without a MusicBrainz artist match have no artist MBID, so their artists aren't enriched. Downstream keeps them, keyed by artist name.
- The same artist MBID can appear under different spellings (e.g. "Jin" / "JIN"), so downstream must aggregate by MBID, not by name.
- ListenBrainz's user base differs from the big streaming services. Present results as this panel's listening, not global trends.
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

In GitHub Actions, every setting in `.env.example` except the secrets can be set as a **repository variable** (Settings → Secrets and variables → Actions → Variables), e.g. `LISTENBRAINZ_MIN_INTERVAL=3`, `LISTENS_MAX_USERS=10`, `LISTENS_BACKFILL_DAYS=7`. Unset variables use the defaults.

```bash
python -m extractor run                          # all entities
python -m extractor run --entities users user_listens   # skip artist enrichment
python -m extractor run --upload                 # extract + upload to Databricks
python -m extractor ready                        # write the delivery-complete marker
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
- artists queued from listens (mapped IDs preferred), batched enrichment, and recovery after a failed run;
- partial-failure state handling, atomic state writes and upload resumption;
- listener-panel discovery (per-artist and panel caps, configured users, progress kept on failure);
- listens backfill, `max_ts` paging, watermark + overlap, the page cap and its gap being finished next run, one-second pages, and 404 users.

### Project layout

```
extractor/
  http.py      shared ApiClient: retries, backoff, throttling, pauses
  client.py    ListenBrainz client: headers, rate-limit signals, 204, error body
  extract.py   artist enrichment from a persistent queue
  listens.py   user panel discovery + incremental individual listens
  writer.py    raw landing files with lineage envelope
  state.py     atomic state store
  upload.py    Unity Catalog volume upload (outbox pattern)
  ready.py     delivery-complete marker in <landing>/_ready/
  run.py       entity registry + one run
  __main__.py  CLI
tests/unit/    pytest suite
```

---

## Scheduling

A daily GitHub Actions workflow (`.github/workflows/pipeline.yml`) runs the extraction with no laptop involved:

```
GitHub Actions (06:05 UTC daily, or "Run workflow")
 └─ extract: state pull → extract from ListenBrainz → upload to landing volume → state push → ready marker
```

- **State lives in a volume** (`/Volumes/music/raw/state/watermarks.json`), because GitHub runners are thrown away after each run. State is pushed only after a successful upload: a failed run leaves the watermarks where they were, so the next run fetches the same data again (at-least-once; downstream dedupes).
- **No overlapping runs:** a `concurrency` group, since two runs would race on the watermark file.
- **Secrets** (`DATABRICKS_HOST`, `DATABRICKS_CLIENT_SECRET`, `LISTENBRAINZ_CONTACT`, optional `LISTENBRAINZ_TOKEN`) are GitHub repository secrets, never in the repo. `DATABRICKS_CLIENT_ID` and the optional `LISTENBRAINZ_USERS` / `LISTENS_*` settings are repository variables.
- **Authentication to Databricks: a service principal, not a personal token.** The workflow signs in as the `github-deploy` service principal with OAuth M2M: its client ID (variable `DATABRICKS_CLIENT_ID`) and OAuth secret (secret `DATABRICKS_CLIENT_SECRET`) are exchanged for a Databricks token that lasts an hour. GitHub OIDC (no stored secret at all) needs account-level federation policies, which Databricks Free Edition doesn't offer. Local runs still use `DATABRICKS_TOKEN` from `.env`.
- **Monitoring:** a failed step fails the workflow, and GitHub emails you.

- **Ready marker:** the last step writes one small file to `/Volumes/music/raw/landing/_ready/<UTC time>.json`. The medallion framework's bronze job has a file-arrival trigger on that folder only, so it starts as soon as a complete delivery has landed. A failed run writes no marker. One file per run keeps `_ready/` far below Databricks' 10,000-file trigger limit, while the entity folders keep every file.

This repo doesn't run any downstream processing; the marker is its only signal to the framework.

## CI

`.github/workflows/ci.yml` runs on every push and pull request:

| Check | What it catches |
|---|---|
| `lint` | Style problems and common bugs (`ruff check`, `ruff format --check`) |
| `test` | The unit tests (HTTP mocked, no network) |
| `secret-scan` | Tokens or keys committed by accident, across the whole git history (gitleaks) |
