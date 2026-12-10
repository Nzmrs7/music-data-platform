import json

import pytest
import responses

from extractor.client import API_BASE
from extractor.extract import extract_artists, queue_artists
from extractor.http import ApiError
from tests.conftest import q

METADATA = f"{API_BASE}/1/metadata/artist/"


# ---------- queue ----------


def test_queue_skips_already_fetched_and_empty_ids(state):
    state.set("artists.fetched", ["a"])
    state.set("artists.pending", ["b"])
    queue_artists(state, ["a", "b", "c", "", None])
    assert state.get("artists.pending") == ["b", "c"]


# ---------- artist enrichment ----------


def meta(*mbids):
    return [{"mbid": m, "artist_mbid": m, "name": m.upper(), "tag": {"artist": []}} for m in mbids]


@responses.activate
def test_artists_enrich_queue_skipping_already_fetched(client, writer, state):
    state.set("artists.fetched", ["a"])
    state.set("artists.pending", ["a", "b", "c"])
    responses.get(METADATA, match=[q(artist_mbids="b,c", inc="tag")], json=meta("b", "c"))
    result = extract_artists(client, writer, state)

    assert result.records == 2 and len(responses.calls) == 1
    assert state.get("artists.fetched") == ["a", "b", "c"]
    assert state.get("artists.pending") == []
    assert json.loads(writer.files_written[0].read_text())["payload"][0]["name"] == "B"


@responses.activate
def test_artists_are_batched(client, writer, state, monkeypatch):
    monkeypatch.setattr("extractor.extract.METADATA_BATCH", 2)
    state.set("artists.pending", ["a", "b", "c"])
    responses.get(METADATA, match=[q(artist_mbids="a,b", inc="tag")], json=meta("a", "b"))
    responses.get(METADATA, match=[q(artist_mbids="c", inc="tag")], json=meta("c"))
    result = extract_artists(client, writer, state)
    assert result.pages == 2 and result.records == 3


@responses.activate
def test_unknown_mbids_are_recorded_so_not_requested_again(client, writer, state):
    state.set("artists.pending", ["a", "ghost"])
    responses.get(METADATA, json=meta("a"))  # "ghost" has no metadata
    result = extract_artists(client, writer, state)
    assert result.records == 1
    assert state.get("artists.fetched") == ["a", "ghost"]


def test_empty_queue_makes_no_calls(client, writer, state):
    assert extract_artists(client, writer, state).records == 0
    assert client.request_count == 0


@responses.activate
def test_artists_keep_progress_on_failure(client, writer, state, monkeypatch):
    monkeypatch.setattr("extractor.extract.METADATA_BATCH", 1)
    state.set("artists.pending", ["a", "b"])
    responses.get(METADATA, match=[q(artist_mbids="a", inc="tag")], json=meta("a"))
    responses.get(
        METADATA,
        match=[q(artist_mbids="b", inc="tag")],
        status=400,
        json={"code": 400, "error": "bad"},
    )
    with pytest.raises(ApiError, match="bad"):
        extract_artists(client, writer, state)
    assert state.get("artists.fetched") == ["a"]
    assert state.get("artists.pending") == ["b"]  # still owed
