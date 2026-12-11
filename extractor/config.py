"""Settings loaded from environment variables (and a local .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from .listens import ListensConfig

STATS_RANGES = (
    "this_week",
    "this_month",
    "this_year",
    "week",
    "month",
    "quarter",
    "year",
    "half_yearly",
    "all_time",
)


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    contact: str
    token: str | None
    landing_dir: Path
    state_dir: Path
    volume_path: str | None
    state_volume_path: str | None = None
    min_interval: float = 1.0  # seconds between API requests
    listens: ListensConfig = ListensConfig()

    @property
    def watermarks_path(self) -> Path:
        return self.state_dir / "watermarks.json"

    @classmethod
    def from_env(cls) -> Settings:
        load_dotenv()
        contact = os.getenv("LISTENBRAINZ_CONTACT")
        if not contact:
            raise ConfigError(
                "Missing LISTENBRAINZ_CONTACT: an email or URL ListenBrainz can reach you at "
                "(sent in the User-Agent, which ListenBrainz requires)"
            )
        return cls(
            contact=contact,
            token=os.getenv("LISTENBRAINZ_TOKEN") or None,
            landing_dir=Path(os.getenv("LANDING_DIR", "data/landing")),
            state_dir=Path(os.getenv("STATE_DIR", "state")),
            volume_path=os.getenv("DATABRICKS_VOLUME_PATH") or None,
            state_volume_path=os.getenv("DATABRICKS_STATE_PATH") or None,
            min_interval=_min_interval(),
            listens=_listens_config(),
        )


def _int(name: str, default: int) -> int:
    value = os.getenv(name) or str(default)
    try:
        return int(value)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, got {value!r}") from None


def _min_interval() -> float:
    """Seconds between API requests. ListenBrainz asks for at most ~1 call/second; a higher
    value makes runs slower but less likely to trip the site's bot protection."""
    value = os.getenv("LISTENBRAINZ_MIN_INTERVAL") or "1.0"
    try:
        seconds = float(value)
    except ValueError:
        raise ConfigError(f"LISTENBRAINZ_MIN_INTERVAL must be a number, got {value!r}") from None
    if seconds < 1.0:
        raise ConfigError("LISTENBRAINZ_MIN_INTERVAL must be at least 1 (ListenBrainz's limit)")
    return seconds


def _listens_config() -> ListensConfig:
    discovery_range = os.getenv("LISTENS_DISCOVERY_RANGE") or "month"
    if discovery_range not in STATS_RANGES:
        raise ConfigError(f"LISTENS_DISCOVERY_RANGE must be one of: {', '.join(STATS_RANGES)}")
    users = os.getenv("LISTENBRAINZ_USERS", "")
    return ListensConfig(
        seed_artists=_int("LISTENS_SEED_ARTISTS", 25),
        listeners_per_artist=_int("LISTENS_LISTENERS_PER_ARTIST", 4),
        max_users=_int("LISTENS_MAX_USERS", 50),
        extra_users=tuple(u.strip() for u in users.split(",") if u.strip()),
        discovery_range=discovery_range,
        backfill_days=_int("LISTENS_BACKFILL_DAYS", 30),
        max_pages_per_user=_int("LISTENS_MAX_PAGES_PER_USER", 10),
        overlap_seconds=_int("LISTENS_OVERLAP_SECONDS", 3600),
    )
