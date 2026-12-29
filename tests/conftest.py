from dataclasses import replace
from pathlib import Path

import pytest
from fake_kalshi import FakeClock, FakeKalshi, market

from collector.client import KalshiClient
from collector.config import load_config
from collector.snapshot import run_snapshot

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def config(tmp_path):
    real = load_config(REPO / "config" / "collector.toml")
    return replace(real, series=("KXAAA", "KXBBB"), data_dir=tmp_path / "data")


@pytest.fixture
def api(clock):
    return FakeKalshi(clock, {"KXAAA": [market("KXAAA-30JAN03-T1")],
                              "KXBBB": [market("KXBBB-30JAN03-T1")]})


@pytest.fixture
def client(config, clock, api):
    with KalshiClient(config, clock, api.transport) as value:
        yield value


@pytest.fixture
def run(config, clock, api):
    """Do one run with a fresh client, as each real process does."""
    def go(only=None, cfg=config):
        with KalshiClient(cfg, clock, api.transport) as value:
            return run_snapshot(cfg, value, clock, only)
    return go
