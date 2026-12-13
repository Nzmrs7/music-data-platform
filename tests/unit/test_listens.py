import pytest
import responses

from extractor.client import API_BASE
from extractor.http import ApiError
from extractor.listens import (
    LISTENS_PAGE_SIZE,
    ListensConfig,
    extract_user_listens,
    extract_users,
)
from tests.conftest import q

SITEWIDE_ARTISTS = f"{API_BASE}/1/stats/sitewide/artists"
NOW = 1_000_000_000
DAY = 86400


def listeners_url(mbid: str) -> str:
    return f"{API_BASE}/1/stats/artist/{mbid}/listeners"


def listens_url(user: str) -> str:
    return f"{API_BASE}/1/user/{user}/listens"


def top_artists(*mbids):
    return {"payload": {"artists": [{"artist_mbid": m, "artist_name": f"name-{m}"} for m in mbids]}}


def listeners(*names):
    return {
        "payload": {
            "artist_mbid": "x",
            "listeners": [{"user_name": n, "listen_count": 100 - i} for i, n in enumerate(names)],
        }
    }


def page(user: str, stamps):
    """A listens response shaped like the live API (newest first)."""
    return {
        "payload": {
            "count": len(stamps),
            "user_id": user,
            "listens": [
                {
                    "listened_at": ts,
                    "inserted_at": ts + 5,
                    "recording_msid": f"msid-{ts}",
                    "user_name": user,
                    "track_metadata": {"artist_name": "A", "track_name": "T"},
                }
                for ts in sorted(stamps, reverse=True)
            ],
        }
    }


def full_page(user: str, newest: int, step: int = 60):
    """A full page (LISTENS_PAGE_SIZE listens), `step` seconds apart, from `newest` down."""
    return page(user, [newest - i * step for i in range(LISTENS_PAGE_SIZE)])


def run_listens(client, writer, state, cfg=None):
    return extract_user_listens(client, writer, state, cfg or ListensConfig(), now=lambda: NOW)


# ---------- discovery ----------


@responses.activate
def test_discovery_takes_top_listeners_per_artist_and_lands_them(client, writer, state):
    responses.get(SITEWIDE_ARTISTS, match=[q(range="month", count=2)], json=top_artists("a", "b"))
    responses.get(listeners_url("a"), json=listeners("u1", "u2", "u3"))
    responses.get(listeners_url("b"), json=listeners("u2", "u4"))  # u2 already found

    cfg = ListensConfig(seed_artists=2, listeners_per_artist=2, max_users=10)
    result = extract_users(client, writer, state, cfg)

    tracked = state.get("users.tracked")
    assert sorted(tracked) == ["u1", "u2", "u4"]
    assert tracked["u4"]["found_via"] == "artist:b"
    assert result.records == 3 and result.pages == 2
    assert [p.parent.parent.name for p in writer.files_written] == ["artist_listeners"] * 2


@responses.activate
def test_discovery_stops_at_max_users(client, writer, state):
    responses.get(SITEWIDE_ARTISTS, json=top_artists("a", "b"))
    responses.get(listeners_url("a"), json=listeners("u1", "u2", "u3"))
    cfg = ListensConfig(listeners_per_artist=5, max_users=2)
    extract_users(client, writer, state, cfg)
    assert sorted(state.get("users.tracked")) == ["u1", "u2"]
    assert len(responses.calls) == 2  # artist b never requested


@responses.activate
def test_full_panel_makes_no_calls(client, writer, state):
    state.set("users.tracked", {"u1": {"found_via": "artist:a"}})
    result = extract_users(client, writer, state, ListensConfig(max_users=1))
    assert result.unchanged and len(responses.calls) == 0


@responses.activate
def test_configured_users_are_added_but_do_not_count_toward_the_panel(client, writer, state):
    responses.get(SITEWIDE_ARTISTS, json=top_artists("a"))
    responses.get(listeners_url("a"), json=listeners("u1"))
    cfg = ListensConfig(max_users=1, extra_users=("me",))
    extract_users(client, writer, state, cfg)
    tracked = state.get("users.tracked")
    assert tracked["me"]["found_via"] == "config" and "u1" in tracked


@responses.activate
def test_artists_without_mbid_or_listeners_are_skipped(client, writer, state):
    body = top_artists("a", "b")
    body["payload"]["artists"].insert(0, {"artist_mbid": None, "artist_name": "no mbid"})
    responses.get(SITEWIDE_ARTISTS, json=body)
    responses.get(listeners_url("a"), status=204)  # not calculated
    responses.get(listeners_url("b"), json=listeners("u1"))
    extract_users(client, writer, state, ListensConfig())
    assert list(state.get("users.tracked")) == ["u1"]
    assert len(writer.files_written) == 1


@responses.activate
def test_users_found_before_a_failure_are_kept(client, writer, state):
    responses.get(SITEWIDE_ARTISTS, json=top_artists("a", "b"))
    responses.get(listeners_url("a"), json=listeners("u1"))
    responses.get(listeners_url("b"), status=400, json={"code": 400, "error": "bad"})
    with pytest.raises(ApiError):
        extract_users(client, writer, state, ListensConfig())
    assert list(state.get("users.tracked")) == ["u1"]


# ---------- listens ----------


@responses.activate
def test_first_run_backfills_and_sets_watermark(client, writer, state):
    state.set("users.tracked", {"u1": {}})
    responses.get(listens_url("u1"), json=page("u1", [NOW - 100, NOW - 200, NOW - 300]))

    result = run_listens(client, writer, state)

    assert (result.pages, result.records) == (1, 3)
    assert state.get("user_listens.u1.watermark") == NOW - 100
    assert state.get("user_listens.u1.gap") is None
    assert writer.files_written[0].parent.parent.name == "user_listens"


@responses.activate
def test_backfill_pages_back_with_max_ts_until_the_window_is_covered(client, writer, state):
    state.set("users.tracked", {"u1": {}})
    first = full_page("u1", NOW, step=60)  # spans ~16.6 hours
    oldest = NOW - (LISTENS_PAGE_SIZE - 1) * 60
    responses.get(listens_url("u1"), match=[q(count=1000)], json=first)
    responses.get(
        listens_url("u1"),
        match=[q(count=1000, max_ts=oldest + 1)],  # +1 keeps same-second listens
        json=page("u1", [oldest, oldest - 30 * DAY]),  # reaches past the 30-day window
    )
    result = run_listens(client, writer, state)
    assert result.pages == 2
    assert state.get("user_listens.u1.watermark") == NOW


@responses.activate
def test_incremental_run_stops_at_watermark_minus_overlap(client, writer, state):
    state.set("users.tracked", {"u1": {}})
    state.set("user_listens.u1.watermark", NOW - 1000)
    # one page reaching below watermark - overlap: no second request
    responses.get(listens_url("u1"), json=page("u1", [NOW, NOW - 500, NOW - 5000]))
    result = run_listens(client, writer, state, ListensConfig(overlap_seconds=3600))
    assert result.pages == 1 and len(responses.calls) == 1
    assert state.get("user_listens.u1.watermark") == NOW


@responses.activate
def test_no_new_listens_keeps_the_watermark(client, writer, state):
    state.set("users.tracked", {"u1": {}})
    state.set("user_listens.u1.watermark", NOW)
    responses.get(listens_url("u1"), json=page("u1", [NOW, NOW - 10]))  # only the overlap
    run_listens(client, writer, state)
    assert state.get("user_listens.u1.watermark") == NOW


@responses.activate
def test_page_cap_leaves_a_gap_that_the_next_run_finishes(client, writer, state):
    state.set("users.tracked", {"u1": {}})
    cfg = ListensConfig(max_pages_per_user=1, backfill_days=30)
    first = full_page("u1", NOW, step=60)
    cursor = NOW - (LISTENS_PAGE_SIZE - 1) * 60 + 1
    responses.get(listens_url("u1"), match=[q(count=1000)], json=first)

    run_listens(client, writer, state, cfg)
    assert state.get("user_listens.u1.watermark") == NOW
    assert state.get("user_listens.u1.gap") == {"max_ts": cursor, "min_ts": NOW - 30 * DAY}

    # Next run: nothing new above the watermark, then the gap is finished.
    responses.reset()
    responses.get(listens_url("u1"), match=[q(count=1000)], json=page("u1", [NOW]))
    responses.get(
        listens_url("u1"),
        match=[q(count=1000, max_ts=cursor)],
        json=page("u1", [cursor - 60, NOW - 31 * DAY]),
    )
    cfg2 = ListensConfig(max_pages_per_user=2, backfill_days=30)
    result = run_listens(client, writer, state, cfg2)
    assert result.pages == 2
    assert state.get("user_listens.u1.gap") is None


@responses.activate
def test_capped_run_with_existing_gap_merges_into_one_gap(client, writer, state):
    state.set("users.tracked", {"u1": {}})
    state.set("user_listens.u1.watermark", NOW - 10 * DAY)
    state.set("user_listens.u1.gap", {"max_ts": NOW - 20 * DAY, "min_ts": NOW - 30 * DAY})
    responses.get(listens_url("u1"), json=full_page("u1", NOW, step=60))
    run_listens(client, writer, state, ListensConfig(max_pages_per_user=1))
    gap = state.get("user_listens.u1.gap")
    assert gap["min_ts"] == NOW - 30 * DAY  # the older gap's floor is kept
    assert gap["max_ts"] == NOW - (LISTENS_PAGE_SIZE - 1) * 60 + 1


@responses.activate
def test_whole_page_in_one_second_still_makes_progress(client, writer, state):
    state.set("users.tracked", {"u1": {}})
    same = page("u1", [NOW - 50] * LISTENS_PAGE_SIZE)
    responses.get(listens_url("u1"), match=[q(count=1000)], json=same)
    responses.get(listens_url("u1"), match=[q(count=1000, max_ts=NOW - 49)], json=same)
    responses.get(listens_url("u1"), match=[q(count=1000, max_ts=NOW - 50)], json=page("u1", []))
    result = run_listens(client, writer, state)
    assert result.pages == 2  # third call returned nothing: no infinite loop


@responses.activate
def test_missing_user_is_skipped_and_others_still_load(client, writer, state):
    state.set("users.tracked", {"gone": {}, "u1": {}})
    responses.get(listens_url("gone"), status=404, json={"code": 404, "error": "no user"})
    responses.get(listens_url("u1"), json=page("u1", [NOW - 5]))
    result = run_listens(client, writer, state)
    assert state.get("users.missing") == ["gone"]
    assert result.records == 1

    responses.reset()
    responses.get(listens_url("u1"), json=page("u1", [NOW - 5]))
    run_listens(client, writer, state)
    assert all("gone" not in c.request.url for c in responses.calls)


@responses.activate
def test_a_failing_user_is_skipped_and_the_others_still_load(client, writer, state):
    state.set("users.tracked", {"a": {}, "b": {}, "c": {}})
    responses.get(listens_url("a"), json=page("a", [NOW - 5]))
    responses.get(listens_url("b"), status=400, json={"code": 400, "error": "bad"})
    responses.get(listens_url("c"), json=page("c", [NOW - 7]))

    result = run_listens(client, writer, state)  # no exception: 2 of 3 users loaded

    assert result.records == 2
    assert state.get("user_listens.a.watermark") == NOW - 5
    assert state.get("user_listens.b.watermark") is None  # untouched: retried next run
    assert state.get("user_listens.c.watermark") == NOW - 7
    names = sorted(p.name for p in writer.files_written)
    assert len(names) == len(set(names)) == 2  # page numbers not reused


@responses.activate
def test_bot_protection_page_skips_only_that_user(client, writer, state):
    state.set("users.tracked", {"a": {}, "b": {}})
    for _ in range(10):  # every retry gets the challenge page
        responses.get(
            listens_url("a"),
            body="<html><title>Verifying your browser</title></html>",
            content_type="text/html",
        )
    responses.get(listens_url("b"), json=page("b", [NOW - 5]))

    result = run_listens(client, writer, state)

    assert result.records == 1
    assert state.get("user_listens.a.watermark") is None
    assert state.get("user_listens.b.watermark") == NOW - 5


@responses.activate
def test_run_fails_when_every_user_fails(client, writer, state):
    state.set("users.tracked", {"a": {}, "b": {}})
    responses.get(listens_url("a"), status=400, json={"code": 400, "error": "bad"})
    responses.get(listens_url("b"), status=400, json={"code": 400, "error": "bad"})
    with pytest.raises(ApiError):
        run_listens(client, writer, state)


@responses.activate
def test_listened_artists_are_queued_for_enrichment(client, writer, state):
    state.set("users.tracked", {"u1": {}})
    state.set("artists.fetched", ["already"])
    body = page("u1", [NOW - 1, NOW - 2, NOW - 3])
    l0, l1, l2 = body["payload"]["listens"]
    l0["track_metadata"]["mbid_mapping"] = {"artist_mbids": ["mapped", "already"]}
    l1["track_metadata"]["additional_info"] = {"artist_mbids": ["submitted"]}  # no mapping
    l2["track_metadata"]["mbid_mapping"] = {"artist_mbids": ["mapped2"]}
    l2["track_metadata"]["additional_info"] = {"artist_mbids": ["ignored"]}  # mapping wins
    responses.get(listens_url("u1"), json=body)

    run_listens(client, writer, state)

    assert state.get("artists.pending") == ["mapped", "mapped2", "submitted"]


@responses.activate
def test_no_artists_queued_for_a_user_that_failed(client, writer, state):
    state.set("users.tracked", {"u1": {}})
    responses.get(listens_url("u1"), status=400, json={"code": 400, "error": "bad"})
    with pytest.raises(ApiError):
        run_listens(client, writer, state)
    assert state.get("artists.pending") is None
