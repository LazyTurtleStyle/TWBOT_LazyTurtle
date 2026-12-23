"""Repeated attacks on player villages: how often, and when they stop."""
import json
import time

import pytest

from core.filemanager import FileManager
from game import playerfarm
from game.playerfarm import PlayerFarmManager, classify_report

UNITS = {"light": 100, "spy": 5}     # carry 8000


def report(loot=100, losses=None, defenders=None, when=None, **more):
    extra = {"units_sent": dict(UNITS), "loot": {"wood": str(loot)}, "defence_units": defenders or {},
             "when": when or int(time.time())}
    extra.update(more)
    return {"type": "attack", "origin": "1", "dest": "9", "losses": losses or {}, "extra": extra}


@pytest.fixture
def game(monkeypatch, tmp_path):
    FileManager.set_data_dir(str(tmp_path))
    for folder in ("cache/reports", "cache/managed", "cache/world"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "cache/managed/1.json").write_text(json.dumps({"available_troops": {"light": 500, "spy": 50}}))
    clock = [1_800_000_000.0]
    monkeypatch.setattr(playerfarm.time, "time", lambda: clock[0])
    sent, told = [], []
    monkeypatch.setattr(PlayerFarmManager, "send", lambda self, farm: (sent.append((clock[0], dict(farm["units"]))) or True, None))
    monkeypatch.setattr(playerfarm.Notification, "send", lambda *a, **k: told.append(a[0]))
    config = {"farms": {"player_farm_night_skip": False, "player_farm_jitter": 0}}

    class Game:
        def add(self, **more):
            self.id = playerfarm.add_farm(dict({"target_id": "9", "source_id": "1", "target_name": "Empty",
                                                "target_x": 5, "target_y": 5, "units": dict(UNITS),
                                                "interval_min": 120}, **more))["id"]

        def report(self, number, **more):
            (tmp_path / ("cache/reports/%d.json" % number)).write_text(json.dumps(report(when=int(clock[0]), **more)))

        def minutes(self, n):
            """The bot looks every five minutes."""
            for _ in range(n // 5):
                clock[0] += 300
                PlayerFarmManager(config=config).run()

        farm = property(lambda self: playerfarm.load_farms()[0])
    g = Game()
    g.sent, g.told, g.clock = sent, told, clock
    g.gaps = lambda: [round((b[0] - a[0]) / 60) for a, b in zip(sent, sent[1:])]
    yield g
    FileManager.set_data_dir(None)


# -- how often ----------------------------------------------------------------------

def test_a_fixed_interval_stays_the_same(game):
    game.add()
    game.minutes(5)
    game.report(1, loot=8000)
    game.minutes(365)
    assert game.gaps() == [120, 120, 120]


def test_sooner_again_after_a_full_haul(game):
    game.add(full_interval_min=60)
    game.minutes(5)
    game.minutes(20)
    game.report(1, loot=8000)
    game.minutes(45)
    assert game.gaps() == [60]


def test_back_to_the_normal_interval_when_it_was_not_full(game):
    game.add(full_interval_min=60)
    game.minutes(5)
    game.report(1, loot=8000)
    game.minutes(60)
    game.report(2, loot=500)
    game.minutes(125)
    assert game.gaps() == [60, 120]


def test_without_a_new_report_it_keeps_the_last_pace(game):
    game.add(full_interval_min=60)
    game.minutes(5)
    game.report(1, loot=8000)
    game.minutes(125)
    assert game.gaps() == [60, 60]


def test_a_late_report_of_a_full_haul_sends_right_away(game):
    game.add(full_interval_min=60)
    game.minutes(5)
    game.minutes(85)
    game.report(1, loot=8000)
    game.minutes(5)
    assert game.gaps() == [90]


@pytest.mark.parametrize("loot,losses,full", [
    (8000, {}, True), (7700, {}, True), (7000, {}, False),
    (4000, {"light": 50}, True),            # what came back was full
    (0, {"light": 100}, False),
])
def test_full_means_the_troops_that_came_back_could_carry_no_more(game, loot, losses, full):
    assert playerfarm.is_full(report(loot=loot, losses=losses), UNITS) is full


def test_a_report_from_the_list_counts_with_the_troops_of_the_target(game):
    entry = {"type": "attack", "losses": {}, "extra": {"loot": {"wood": "8000"}, "from_list": True}}
    assert playerfarm.is_full(entry, UNITS) and not playerfarm.is_full(entry, {"light": 200})


def test_the_world_decides_what_a_unit_carries(game):
    FileManager.save_json_file({"carry": {"light": 40}}, "cache/world/unit_info.json")
    assert playerfarm.is_full(report(loot=4000), UNITS)


# -- when it stops ------------------------------------------------------------------

GREEN = report(loot=5000)
ORANGE_FINE = report(loot=8000, losses={"light": 1})
ORANGE_BAD = report(loot=100, losses={"light": 30})
SCOUTS_GONE = report(loot=8000, losses={"spy": 5})
SOMEBODY_HOME = report(loot=5000, defenders={"spear": 10})
RED = report(loot=0, losses=dict(UNITS))


@pytest.mark.parametrize("rule,stops_on", [
    ("loss", [ORANGE_FINE, ORANGE_BAD, SCOUTS_GONE, SOMEBODY_HOME, RED]),
    ("worth", [ORANGE_BAD, SCOUTS_GONE, SOMEBODY_HOME, RED]),
    ("red", [RED]),
])
def test_the_stop_rules(rule, stops_on):
    for entry in (GREEN, ORANGE_FINE, ORANGE_BAD, SCOUTS_GONE, SOMEBODY_HOME, RED):
        verdict, why = classify_report(entry, rule)
        assert verdict == ("stop" if entry in stops_on else "ok")
        assert bool(why) == (verdict == "stop")


def test_a_target_from_before_the_rules_stops_as_it_did():
    assert classify_report(ORANGE_FINE)[0] == "ok" and classify_report(ORANGE_BAD)[0] == "stop"


def test_an_orange_report_stops_it_and_tells_you(game):
    game.add(stop_on="loss")
    game.minutes(5)
    game.report(1, loot=8000, losses={"light": 1})
    game.minutes(300)
    assert len(game.sent) == 1
    assert game.farm["status"] == "stopped" and "light 1" in game.farm["stop_reason"]
    assert len(game.told) == 1


def test_only_red_goes_on_after_orange(game):
    game.add(stop_on="red")
    game.minutes(5)
    game.report(1, loot=100, losses={"light": 30})
    game.minutes(120)
    assert len(game.sent) == 2
    game.report(2, loot=0, losses=dict(UNITS))
    game.minutes(300)
    assert len(game.sent) == 2 and game.farm["status"] == "stopped"


# -- changing a target ---------------------------------------------------------------

def test_a_change_counts_from_the_last_attack(game):
    game.add()
    game.minutes(5)
    game.minutes(30)
    playerfarm.change_farm(game.id, {"interval_min": 60, "units": {"light": 40}, "status": "stopped"})
    assert game.farm["status"] == "active"      # only what may be changed
    game.minutes(30)
    assert game.gaps() == [60] and game.sent[-1][1] == {"light": 40}
    assert playerfarm.change_farm("nope", {"interval_min": 60}) is None
