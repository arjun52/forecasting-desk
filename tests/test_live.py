"""Opt-in check that the real API still has the shape we rely on: pytest -m live"""

import pytest

from collector.client import KalshiClient
from collector.clock import Clock
from collector.snapshot import run_snapshot


@pytest.mark.live
def test_one_real_series(config, tmp_path):
    with KalshiClient(config) as client:
        result = run_snapshot(config, client, Clock(), ("KXJOBLESSCLAIMS",))
    assert result.header["errors"] == []
    assert result.header["row_count"] > 0
    assert abs(result.header["clock_offset_seconds"]) < 60
