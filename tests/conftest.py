from __future__ import annotations

import pytest
from responses import matchers

from extractor.client import ListenBrainzClient
from extractor.state import StateStore
from extractor.writer import LandingWriter


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def client(sleeps):
    return ListenBrainzClient("me@example.com", sleep=sleeps.append, min_interval=0)


@pytest.fixture
def writer(tmp_path):
    return LandingWriter(tmp_path / "landing", run_id="run1")


@pytest.fixture
def state(tmp_path):
    return StateStore(tmp_path / "state" / "watermarks.json")


def q(**params):
    return matchers.query_param_matcher({k: str(v) for k, v in params.items()})
