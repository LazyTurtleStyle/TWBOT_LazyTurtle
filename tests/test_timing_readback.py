"""Requests that get lost right after a send do not cost the troops."""
import random

import pytest
import requests

from game import csnipe, dodge, snipe
from game_sim import START
from test_timing_recall import dodging
from test_timing_sanity import dodge_world, poll
from timed_runner import new_game, run

THERE = (510, 510)
DOWN = requests.ConnectionError("down")


def lose_after_launch(game, seconds, needle=""):
    """Nothing gets through for a while once a command has been launched."""
    def fault(how, url):
        sent = [c.send_ms / 1000 - game.skew for c in game.commands if c.units != {"spear": 1}]
        if sent and needle in url and game.now - sent[-1] < seconds \
                and "popup_command" not in url:
            return DOWN
        return None
    game.faults.append(fault)


# One lost request, all quick retries lost, and nothing at all until the cancel.
@pytest.mark.parametrize("seconds", [0.2, 8, 40])
def test_a_dodge_comes_home(monkeypatch, tmp_path, seconds):
    game = dodging(monkeypatch, tmp_path)
    lose_after_launch(game, seconds)
    run(monkeypatch, game, "dodge_runner", START + 1500)
    trip, = game.commands
    assert 0 < trip.return_ms - game.hit < 12_000
    assert dodge.load_dodges()[0]["status"] == "done"


@pytest.mark.parametrize("window", [0, 100])
@pytest.mark.parametrize("seconds", [0.2, 8, 40])
def test_a_cancel_snipe_comes_home(monkeypatch, tmp_path, seconds, window):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, spear=1000)
    game.travel[("1", THERE)] = 7200
    back = int((START + 900) * 1000)
    csnipe.arm({"village_id": "1", "target_x": 510, "target_y": 510, "window_ms": window,
                "units": {"spear": 500}, "return_ms": back, "start_ts": START + 20})
    lose_after_launch(game, seconds)
    run(monkeypatch, game, "csnipe_runner", START + 1300)
    trips = [c for c in game.commands if c.units == {"spear": 500}]
    assert all(c.cancelled for c in trips)
    # never early; without a reading at most one 2-second slot late
    assert 0 <= trips[-1].return_ms - back <= 2500
    assert csnipe.load_snipes()[0]["status"] == "done"


def test_a_missed_snipe_is_still_recognised(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, spear=1000)
    game.travel[("1", THERE)] = 1200
    land = int((START + 1500) * 1000)
    snipe.arm({"village_id": "1", "target_x": 510, "target_y": 510, "units": {"spear": 500},
               "land_ms": land, "hit_ms": land + 20, "max_delta_ms": 15,
               "start_ts": land / 1000 - 1290})
    game.at(START + 299, lambda: setattr(game, "latency", 0.3))
    lose_after_launch(game, 0.5)
    run(monkeypatch, game, "snipe_runner", START + 400)
    assert game.commands[0].cancelled and snipe.load_snipes()[0]["status"] == "missed"


def test_a_dodge_the_game_never_made_is_not_waited_for(monkeypatch, tmp_path):
    # The launch got no answer and made nothing: the troops are still home, so
    # it is simply tried again.
    game = dodging(monkeypatch, tmp_path)
    game.fail_once("popup_command")
    run(monkeypatch, game, "dodge_runner", START + 1500)
    trip, = game.commands
    assert trip.send_ms < game.hit - 20_000 and trip.return_ms > game.hit


def test_a_bad_connection_leaves_no_dodge_behind(monkeypatch, tmp_path):
    luck = random.Random(11)
    for seed in range(12):
        random.seed(seed)
        folder = tmp_path / str(seed)
        folder.mkdir()
        game = new_game(monkeypatch, folder, latency=0.2, seed=seed)
        world = {i: (400 + i * 3, 500, {"spear": 1000}) for i in range(1, 7)}
        world[99] = (300, 300, {"spear": 1})
        dodge_world(game, folder, world)
        for i in range(1, 7):
            game.incoming(70 + i, (100, 100), i,
                          int((START + luck.uniform(300, 900)) * 1000), "DODGE THIS")
        game.at(START + 5, lambda: poll(game))
        game.at(START + 12, lambda: game.faults.append(
            lambda how, url: DOWN if luck.random() < 0.08 else None))
        run(monkeypatch, game, "dodge_runner", START + 2500)
        for c in game.commands:
            assert c.cancelled, (seed, c.origin, dodge.load_dodges())
        for hit in game.incomings:
            assert any(c.origin == hit["target"] and c.send_ms < hit["arrive_ms"] < c.return_ms
                       for c in game.commands), (seed, hit)


def test_a_dodge_whose_answer_and_read_back_got_lost_comes_home(monkeypatch, tmp_path):
    from test_timing_retry import outage_at_launch
    game = dodging(monkeypatch, tmp_path)
    outage_at_launch(game, 6)
    run(monkeypatch, game, "dodge_runner", START + 1500)
    trip, = game.commands
    assert 0 < trip.return_ms - game.hit < 12_000
