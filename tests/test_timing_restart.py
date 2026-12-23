"""The bot is stopped at the worst moment and started again."""
import json

import pytest

from game import attack_scheduler as sched
from game import csnipe, dodge, snipe
from game_sim import START
from test_timing_recall import dodging
from test_timing_sanity import attack
from timed_runner import new_game, run

THERE = (510, 510)


class Killed(BaseException):
    """The process is gone: nothing catches this."""


def kill_at(game, moment):
    def die():
        raise Killed
    game.at(moment, die)


def restart(monkeypatch, game, runner, kill, start, until):
    """Run `runner`, kill the process, and start a new one at `start`."""
    kill_at(game, kill)
    with pytest.raises(Killed):
        run(monkeypatch, game, runner, until)
    game.events.clear()
    game.advance(start - game.now)
    monkeypatch.setattr(sched, "RUN_ID", "the next process", raising=False)
    run(monkeypatch, game, runner, until)


def alerts(game):
    return [m for m, category in zip(game.sent, game.categories) if category == "timed"]


# -- scheduler ---------------------------------------------------------------------

def one_attack(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, axe=100, snob=1)
    attack(game, 1, THERE, START + 2000, 1800, units={"snob": 1})    # leaves at +200
    return game


def test_killed_while_preparing_and_back_in_time_still_sends(monkeypatch, tmp_path):
    game = one_attack(monkeypatch, tmp_path)
    restart(monkeypatch, game, "scheduled_attack_runner", START + 188, START + 192, START + 300)
    assert [c.arrive_ms for c in game.commands] == [pytest.approx((START + 2000) * 1000, abs=2)]


@pytest.mark.parametrize("other_command", [True, False])
def test_killed_while_preparing_and_back_too_late_is_never_sent(
        monkeypatch, tmp_path, other_command):
    game = one_attack(monkeypatch, tmp_path)
    if other_command:
        game.village(2, 501, 500, axe=100)
        attack(game, 2, (511, 510), START + 9000, 1000, id="other")
    restart(monkeypatch, game, "scheduled_attack_runner", START + 188, START + 7400,
            START + 8100)
    assert not [c for c in game.commands if c.origin == "1"]
    entry = next(c for c in sched.load_schedule() if c.get("id") != "other")
    assert entry["status"] == "failed" and len(alerts(game)) == 1


def test_killed_around_the_launch_is_never_sent_twice(monkeypatch, tmp_path):
    game = one_attack(monkeypatch, tmp_path)
    restart(monkeypatch, game, "scheduled_attack_runner", START + 200.05, START + 203,
            START + 400)
    assert len(game.commands) <= 1
    entry, = sched.load_schedule()
    assert entry["status"] == "failed" and "may have left" in entry["result"]
    assert len(alerts(game)) == 1


def test_a_leftover_of_before_this_version_is_not_sent(monkeypatch, tmp_path):
    game = one_attack(monkeypatch, tmp_path)
    sched._set_status(sched.load_schedule()[0]["id"], "sending", claimed_at=int(START - 60))
    run(monkeypatch, game, "scheduled_attack_runner", START + 400)
    assert game.commands == [] and sched.load_schedule()[0]["status"] == "failed"


# -- snipe ------------------------------------------------------------------------

def one_snipe(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, spear=1000)
    game.travel[("1", THERE)] = 1200
    game.land = int((START + 1500) * 1000)                              # leaves at +300
    snipe.arm({"village_id": "1", "target_x": 510, "target_y": 510, "units": {"spear": 500},
               "land_ms": game.land, "start_ts": START + 210})
    return game


def test_a_waiting_snipe_survives_a_restart(monkeypatch, tmp_path):
    game = one_snipe(monkeypatch, tmp_path)
    restart(monkeypatch, game, "snipe_runner", START + 240, START + 260, START + 400)
    assert [c.arrive_ms - game.land for c in game.commands] == [pytest.approx(0, abs=2)]


def test_a_snipe_missed_by_a_restart_says_so(monkeypatch, tmp_path):
    game = one_snipe(monkeypatch, tmp_path)
    restart(monkeypatch, game, "snipe_runner", START + 240, START + 600, START + 700)
    assert game.commands == [] and snipe.load_snipes()[0]["status"] == "failed"
    assert len(alerts(game)) == 1


def test_a_snipe_killed_around_its_launch_is_not_sent_twice(monkeypatch, tmp_path):
    game = one_snipe(monkeypatch, tmp_path)
    restart(monkeypatch, game, "snipe_runner", START + 300.05, START + 305, START + 400)
    assert len(game.commands) == 1
    assert snipe.load_snipes()[0]["status"] == "failed" and len(alerts(game)) == 1


# -- cancel-snipe --------------------------------------------------------------------

def one_csnipe(monkeypatch, tmp_path, window=0):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, spear=1000)
    game.travel[("1", THERE)] = 7200
    game.back = int((START + 900) * 1000)
    monkeypatch.setattr(csnipe, "PROBE_MIN_LEAD_MS", 10 ** 12)
    csnipe.arm({"village_id": "1", "target_x": 510, "target_y": 510, "window_ms": window,
                "units": {"spear": 500}, "return_ms": game.back, "start_ts": START + 20})
    return game


@pytest.mark.parametrize("window", [0, 1900])
@pytest.mark.parametrize("kill", [200, 455])
def test_a_cancel_snipe_that_is_out_comes_home_in_time(monkeypatch, tmp_path, kill, window):
    game = one_csnipe(monkeypatch, tmp_path, window)
    restart(monkeypatch, game, "csnipe_runner", START + kill, START + kill + 2, START + 1300)
    trip, = game.commands
    assert 0 <= trip.return_ms - game.back <= 2300
    assert csnipe.load_snipes()[0]["status"] == "done"


def test_a_cancel_snipe_is_brought_home_late_rather_than_never(monkeypatch, tmp_path):
    game = one_csnipe(monkeypatch, tmp_path)
    restart(monkeypatch, game, "csnipe_runner", START + 200, START + 560, START + 1500)
    trip, = game.commands
    assert trip.cancelled and csnipe.load_snipes()[0]["status"] == "done"


@pytest.mark.parametrize("moment", [0.01, 0.05, 0.09, 0.2])
def test_a_cancel_snipe_killed_around_its_launch(monkeypatch, tmp_path, moment):
    game = one_csnipe(monkeypatch, tmp_path)
    launch = []
    real = game.send
    monkeypatch.setattr(game, "send", lambda *a, **k: (launch.append(game.now), real(*a, **k))[1])
    # First find the launch moment, then do it again and kill it there.
    run(monkeypatch, game, "csnipe_runner", START + 1300)
    (tmp_path / "again").mkdir()
    game = one_csnipe(monkeypatch, tmp_path / "again")
    restart(monkeypatch, game, "csnipe_runner", launch[0] - 0.03 + moment,
            launch[0] + 5, START + 1300)
    trips = game.commands
    assert len(trips) == 1 and trips[0].return_ms >= game.back


def test_a_cancel_snipe_not_sent_yet_still_goes(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, spear=1000)
    game.travel[("1", THERE)] = 7200
    back = int((START + 1500) * 1000)
    csnipe.arm({"village_id": "1", "target_x": 510, "target_y": 510,
                "units": {"spear": 500}, "return_ms": back, "start_ts": START + 20})
    # Waiting for the gate: 2 x 600 s before the return at the earliest.
    restart(monkeypatch, game, "csnipe_runner", START + 100, START + 110, START + 1700)
    trip = [c for c in game.commands if c.units == {"spear": 500}]
    assert len(trip) == 1 and 0 <= trip[0].return_ms - back <= 300


# -- dodge ----------------------------------------------------------------------------

@pytest.mark.parametrize("after_launch", [-0.02, 0.0, 0.02, 0.05, 0.15, 60])
def test_a_dodge_comes_home_after_a_restart(monkeypatch, tmp_path, after_launch):
    game = dodging(monkeypatch, tmp_path)
    moment = []
    real = game.send
    monkeypatch.setattr(game, "send", lambda *a, **k: (moment.append(game.now), real(*a, **k))[1])
    import random
    random.seed(1)
    run(monkeypatch, game, "dodge_runner", START + 1500)
    (tmp_path / "again").mkdir()
    game = dodging(monkeypatch, tmp_path / "again")
    random.seed(1)
    kill = moment[0] + after_launch
    restart(monkeypatch, game, "dodge_runner", kill, kill + 4, START + 1500)
    trip, = game.commands
    assert trip.cancelled and trip.send_ms < game.hit < trip.return_ms
    assert dodge.load_dodges()[0]["status"] == "done"


def test_a_wave_does_not_report_every_attempt_it_misses(monkeypatch, tmp_path):
    game = one_snipe(monkeypatch, tmp_path)
    csnipe._patch(snipe.load_snipes()[0]["id"], path=snipe._path(), wave=True)
    restart(monkeypatch, game, "snipe_runner", START + 240, START + 600, START + 700)
    assert snipe.load_snipes()[0]["status"] == "failed" and alerts(game) == []


def test_a_queue_that_cannot_be_sorted_out_does_not_stop_the_runner(monkeypatch, tmp_path):
    game = one_attack(monkeypatch, tmp_path)
    monkeypatch.setattr(sched, "recover", lambda: 1 / 0)
    run(monkeypatch, game, "scheduled_attack_runner", START + 300)
    assert len(game.commands) == 1
