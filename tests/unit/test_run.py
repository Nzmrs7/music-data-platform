import pytest
import responses

from extractor.client import API_BASE
from extractor.http import ApiError
from extractor.listens import ListensConfig
from extractor.run import ALL_ENTITIES, RunContext, run_extraction
from extractor.state import StateStore

SITEWIDE_ARTISTS = f"{API_BASE}/1/stats/sitewide/artists"
METADATA = f"{API_BASE}/1/metadata/artist/"
NOW = 1_000_000_000


def listens_url(user):
    return f"{API_BASE}/1/user/{user}/listens"


def listens_page(user, *artist_mbids):
    return {
        "payload": {
            "count": len(artist_mbids),
            "user_id": user,
            "listens": [
                {
                    "listened_at": NOW - i,
                    "recording_msid": f"msid-{i}",
                    "user_name": user,
                    "track_metadata": {
                        "artist_name": "A",
                        "track_name": "T",
                        "mbid_mapping": {"artist_mbids": [mbid]},
                    },
                }
                for i, mbid in enumerate(artist_mbids)
            ],
        }
    }


def ctx(client, writer, state):
    return RunContext(client, writer, state, ListensConfig(extra_users=("me",), max_users=0))


def test_registry_order_is_users_then_listens_then_artists():
    assert ALL_ENTITIES == ("users", "user_listens", "artists")


@responses.activate
def test_artists_played_by_the_panel_are_enriched_in_the_same_run(client, writer, state):
    responses.get(listens_url("me"), json=listens_page("me", "m0", "m1", "m0"))
    responses.get(METADATA, json=[{"mbid": "m0"}, {"mbid": "m1"}])

    results = run_extraction(ctx(client, writer, state), tuple(reversed(ALL_ENTITIES)))

    assert [r.entity for r in results] == list(ALL_ENTITIES)
    saved = StateStore(state.path)
    assert saved.get("artists.fetched") == ["m0", "m1"]
    assert saved.get("artists.pending") == []
    assert saved.get("user_listens.me.watermark") == NOW


@responses.activate
def test_earlier_entity_state_survives_later_failure(client, writer, state):
    responses.get(listens_url("me"), json=listens_page("me", "m0"))
    responses.get(METADATA, status=400, json={"code": 400, "error": "bad"})
    with pytest.raises(ApiError):
        run_extraction(ctx(client, writer, state))
    saved = StateStore(state.path)
    assert saved.get("user_listens.me.watermark") == NOW
    assert saved.get("artists.pending") == ["m0"]  # still owed


@responses.activate
def test_failed_enrichment_is_retried_next_run_even_with_no_new_listens(client, writer, state):
    """Listens landed, enrichment failed. On the rerun there are no new listens, so nothing
    re-discovers those artists: the persistent queue is what makes enrichment finish."""
    responses.get(listens_url("me"), json=listens_page("me", "m0"))
    responses.get(METADATA, status=400, json={"code": 400, "error": "bad"})
    with pytest.raises(ApiError):
        run_extraction(ctx(client, writer, state))

    responses.reset()
    responses.get(listens_url("me"), json=listens_page("me"))  # nothing new
    responses.get(METADATA, json=[{"mbid": "m0"}])
    rerun_state = StateStore(state.path)
    results = run_extraction(ctx(client, writer, rerun_state))

    assert results[-1].entity == "artists" and results[-1].records == 1
    assert rerun_state.get("artists.pending") == []
