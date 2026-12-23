"""The command read back after a send is the one just sent, never another one
of the same village to the same target (and never the player's own)."""
import pytest

from game import attack_scheduler as sched
from game import csnipe, dodge, snipe
from game_sim import START
from test_timing_sanity import attack, dodge_world, poll
from timed_runner import new_game, run

HERE, THERE = (500, 500), (510, 510)


def slow_launch(game, moment, latency):
    """Everything asked from `moment` on takes `latency`: a late launch."""
    game.at(moment, lambda: setattr(game, "latency", latency))


def test_a_guard_judges_its_own_command(monkeypatch, tmp_path):
    # A noble and its clear from one village. The clear leaves late and lands
    # behind the noble; reading the noble instead recalled the noble.
    game = new_game(monkeypatch, tmp_path)
    game.village(1, *HERE, axe=5000, snob=1)
    game.travel[("1", THERE)] = lambda units: 1800 if units.get("snob") else 1500
    land = START + 2000.0
    attack(game, 1, THERE, land + 0.012, 1800, id="noble", units={"snob": 1})
    game.travel[("1", THERE)] = lambda units: 1800 if units.get("snob") else 1500
    sched.add_command({"id": "clear", "origin_id": "1", "target_x": 510, "target_y": 510,
                       "units": {"axe": 5000}, "arrival_ts": land + 0.010,
                       "send_ts": land - 1500,
                       "guard": {"after_ms": int(land * 1000) - 5, "max_ms": 15,
                                 "miss": "cancel"}})
    monkeypatch.setattr(sched, "_calibration", lambda: ([], 0))
    slow_launch(game, land - 1500 - 0.2, 0.16)
    run(monkeypatch, game, "scheduled_attack_runner", land - 1400)
    noble = next(c for c in game.commands if "snob" in c.units)
    clear = next(c for c in game.commands if "axe" in c.units)
    assert not noble.cancelled and clear.cancelled


def test_a_missed_snipe_is_not_mistaken_for_the_one_that_hit(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, *HERE, spear=2000)
    game.travel[("1", THERE)] = lambda units: 1200 if units["spear"] == 500 else 1230
    land = int((START + 1500) * 1000)
    for name, spears, travel in (("hit", 501, 1230), ("late", 500, 1200)):
        snipe.arm({"id": name, "village_id": "1", "target_x": 510, "target_y": 510,
                   "units": {"spear": spears}, "land_ms": land, "hit_ms": land + 20,
                   "max_delta_ms": 15, "start_ts": land / 1000 - travel - 20})
    slow_launch(game, land / 1000 - 1200 - 0.05, 0.3)
    run(monkeypatch, game, "snipe_runner", START + 500)
    status = {s["id"]: s["status"] for s in snipe.load_snipes()}
    assert status == {"hit": "done", "late": "missed"}
    assert [c.units["spear"] for c in game.commands if c.cancelled] == [500]


REFUSED = '{"error":["Niet genoeg troepen"]}'


def test_a_refused_cancel_snipe_leaves_the_players_noble_alone(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, *HERE, spear=1000, snob=1)
    game.travel[("1", THERE)] = 7200
    game.at(START + 10, lambda: game.send("1", THERE, {"snob": 1}))
    game.fail_once("popup_command", REFUSED)
    monkeypatch.setattr(csnipe, "PROBE_MIN_LEAD_MS", 10 ** 12)
    csnipe.arm({"village_id": "1", "target_x": 510, "target_y": 510,
                "units": {"spear": 500}, "return_ms": int((START + 1100) * 1000),
                "start_ts": START + 20})
    run(monkeypatch, game, "csnipe_runner", START + 1200)
    noble, = game.commands
    assert not noble.cancelled
    assert csnipe.load_snipes()[0]["status"] == "failed"


def test_a_refused_dodge_leaves_the_players_support_alone(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    dodge_world(game, tmp_path, {1: (500, 500, {"spear": 1000, "heavy": 10}),
                                 2: (560, 500, {"spear": 1})})
    hit = int((START + 600) * 1000)
    game.incoming(77, (400, 400), 1, hit, "DODGE THIS")
    game.at(START + 5, lambda: poll(game))
    game.at(START + 300, lambda: game.send("1", (560, 500), {"heavy": 10}, "support"))
    for _ in range(3):
        game.fail_once("popup_command", REFUSED)
    run(monkeypatch, game, "dodge_runner", START + 700)
    mine = next(c for c in game.commands if c.units == {"heavy": 10})
    assert not mine.cancelled


@pytest.mark.parametrize("other_minutes", [1, 7, 31, 97])
def test_the_minutes_of_a_clock_count_too(other_minutes):
    # Same second, other minute: another command. Half-hour and quarter-hour
    # time zones still read fine.
    expected = 1_800_000_123_250
    def text(ms):
        import time
        return time.strftime("%H:%M:%S", time.gmtime(ms // 1000)) + ":%03d" % (ms % 1000)
    assert csnipe._match_clock_ms(text(expected + other_minutes * 60_000), expected) is None
    for zone in (0, 3600, 5.5 * 3600, 5.75 * 3600):
        assert csnipe._match_clock_ms(text(expected + int(zone * 1000) + 40), expected) \
            == expected + 40


def test_wave_one_of_a_train_is_the_first_to_land(monkeypatch, tmp_path):
    # Landing 60 ms early, wave 2 is closer to the aim than wave 1.
    game = new_game(monkeypatch, tmp_path)
    game.village(1, *HERE, axe=100, snob=4)
    waves, _ = sched.split_train({"axe": 100, "snob": 4}, mode="even")
    attack(game, 1, THERE, START + 2000, 1800, waves=waves)
    monkeypatch.setattr(sched, "_calibration",
                        lambda: ([{"when": START, "raw_ms": 60}], 0))
    seen = []
    monkeypatch.setattr(sched, "_record_landing", lambda raw, now: seen.append(raw))
    run(monkeypatch, game, "scheduled_attack_runner", START + 300)
    assert seen == [pytest.approx(0, abs=3)]
