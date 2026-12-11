import pytest

from extractor import config as config_module
from extractor.config import ConfigError, Settings
from extractor.http import ApiClient

LISTENS_VARS = [
    "LISTENBRAINZ_MIN_INTERVAL",
    "LISTENS_SEED_ARTISTS",
    "LISTENS_LISTENERS_PER_ARTIST",
    "LISTENS_MAX_USERS",
    "LISTENS_DISCOVERY_RANGE",
    "LISTENS_BACKFILL_DAYS",
    "LISTENS_MAX_PAGES_PER_USER",
    "LISTENS_OVERLAP_SECONDS",
    "LISTENBRAINZ_USERS",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.setattr(config_module, "load_dotenv", lambda *a, **k: None)  # ignore a local .env
    for name in LISTENS_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LISTENBRAINZ_CONTACT", "me@example.com")


def test_defaults():
    s = Settings.from_env()
    assert s.min_interval == 1.0
    assert s.listens.max_users == 50 and s.listens.discovery_range == "month"


def test_empty_values_mean_defaults(monkeypatch):
    """GitHub passes an unset repository variable as an empty string."""
    for name in LISTENS_VARS:
        monkeypatch.setenv(name, "")
    s = Settings.from_env()
    assert s.min_interval == 1.0
    assert s.listens.max_users == 50 and s.listens.discovery_range == "month"
    assert s.listens.extra_users == ()


def test_values_are_read(monkeypatch):
    monkeypatch.setenv("LISTENBRAINZ_MIN_INTERVAL", "3")
    monkeypatch.setenv("LISTENS_MAX_USERS", "10")
    monkeypatch.setenv("LISTENS_BACKFILL_DAYS", "7")
    monkeypatch.setenv("LISTENBRAINZ_USERS", "me, you ")
    s = Settings.from_env()
    assert s.min_interval == 3.0
    assert (s.listens.max_users, s.listens.backfill_days) == (10, 7)
    assert s.listens.extra_users == ("me", "you")


@pytest.mark.parametrize("value", ["fast", "0.5"])
def test_invalid_interval_is_rejected(monkeypatch, value):
    monkeypatch.setenv("LISTENBRAINZ_MIN_INTERVAL", value)
    with pytest.raises(ConfigError, match="LISTENBRAINZ_MIN_INTERVAL"):
        Settings.from_env()


def test_interval_reaches_the_client(monkeypatch, tmp_path):
    monkeypatch.setenv("LISTENBRAINZ_MIN_INTERVAL", "3")
    monkeypatch.setenv("LANDING_DIR", str(tmp_path / "landing"))
    monkeypatch.setenv("STATE_DIR", str(tmp_path / "state"))
    seen = {}
    original = ApiClient.__init__

    def spy(self, *args, **kwargs):
        seen["min_interval"] = kwargs.get("min_interval")
        original(self, *args, **kwargs)

    monkeypatch.setattr(ApiClient, "__init__", spy)
    monkeypatch.setattr("extractor.run.run_extraction", lambda ctx, entities: [])
    from extractor.run import main

    main(Settings.from_env(), ())
    assert seen["min_interval"] == 3.0
