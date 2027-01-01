import json

import pytest
from fake_kalshi import market
from stage2_files import fingerprint, row, write_run

from collector import state, storage


def test_checkpoints_round_trip(tmp_path):
    assert state.read_checkpoints(tmp_path) == {}
    state.save_checkpoints(tmp_path, {"lifecycle": {"through": "x"}})
    assert state.read_checkpoints(tmp_path) == {"lifecycle": {"through": "x"}}
    assert sorted(p.name for p in (tmp_path / "state").iterdir()) == ["records.json"]


@pytest.mark.parametrize("damage", ["", "[]", "{", "\xff"])
def test_unreadable_checkpoints_start_again(tmp_path, damage, caplog):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "records.json").write_text(damage, encoding="latin-1")
    assert state.read_checkpoints(tmp_path) == {}
    assert "starting the records again" in caplog.text


def test_hand_built_stage2_files_match_what_stage2_writes(run, api, tmp_path):
    """The stage 2 layout used by the stage 3 tests is the real one."""
    real = list(storage.read_records(run().path))
    made = list(storage.read_records(write_run(tmp_path, "12:00", "full",
                                               [row("KXAAA-30JAN03-T1")])))
    # Headers gained the burst window after stage 2; the old files don't have it.
    assert real[0].keys() - made[0].keys() == {"burst_before_minutes", "burst_after_minutes"}
    assert made[0].keys() <= real[0].keys()
    assert made[1].keys() == real[1].keys()
    assert made[0]["series"]["KXAAA-30JAN03-T1".split("-")[0]].keys() == \
        real[0]["series"]["KXAAA"].keys()


def test_refresh_events_is_the_schedulers_rule(tmp_path):
    first = write_run(tmp_path, "12:00", "full", [row("KXAAA-E1-T1"), row("KXBBB-E2-T1")])
    events = state.refresh_events({}, first)["events"]
    assert events == {"KXAAA-E1": {"series": "KXAAA", "close_times": ["2030-01-02T13:29:00Z"]},
                      "KXBBB-E2": {"series": "KXBBB", "close_times": ["2030-01-02T13:29:00Z"]}}
    # A series that failed to list keeps what was known about it.
    second = write_run(tmp_path, "12:15", "full", [row("KXAAA-E1-T1")], failed_series=["KXBBB"])
    assert state.refresh_events(events, second)["events"].keys() == {"KXAAA-E1", "KXBBB-E2"}


def test_fingerprint_sees_every_change(tmp_path):
    path = write_run(tmp_path, "12:00", "full", [row("KXAAA-E1-T1")])
    before = fingerprint(tmp_path)
    assert json.dumps(before) and fingerprint(tmp_path) == before
    path.chmod(0o644)
    assert fingerprint(tmp_path) != before
