import pytest
from conftest import REPO

from collector.config import ConfigError, load_config

TEXT = (REPO / "config" / "collector.toml").read_text()


def test_shipped_config_loads():
    config = load_config(REPO / "config" / "collector.toml")
    assert len(config.series) == 12
    assert config.per_second == 1.0
    assert config.data_dir == REPO
    # One-minute snapshots from 3 hours before a close until 5 minutes after.
    assert (config.burst_before_minutes, config.burst_after_minutes) == (180, 5)


@pytest.mark.parametrize("old, new", [
    ("per_second = 1.0", "per_second = 0"),
    ("per_second = 1.0", "per_second = -1"),
    ("per_second = 1.0", 'per_second = "fast"'),
    ("per_second = 1.0", "per_second = inf"),
    ("per_second = 1.0", "per_second = true"),
    ("per_second = 1.0", ""),
    ("per_second = 1.0", "per_second = 1.0\nper_minute = 3"),
    ("max_attempts = 4", "max_attempts = 1.5"),
    ("full_interval_minutes = 15", "full_interval_minutes = 7"),
    ("external-api-read.kalshi.com", "external-api.kalshi.com"),
    ("external-api-read.kalshi.com", "example.com"),
    ('"KXCPI",', '"KXCPI", "KXCPI",'),
    ('"KXCPI",', '"../orders",'),
    ("[storage]", "[storage"),
])
def test_bad_values_are_rejected(tmp_path, old, new):
    assert old in TEXT
    path = tmp_path / "c.toml"
    path.write_text(TEXT.replace(old, new, 1))
    with pytest.raises(ConfigError):
        load_config(path)


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "none.toml")
