"""Many timed commands close together all leave on time."""
import random

import pytest

from game import attack_scheduler as sched
from game import csnipe
from game_sim import START
from test_timing_restart import alerts
from test_timing_sanity import attack
from timed_runner import new_game, run

LAND = START + 3000


def errors(game):
    """How far (ms) each command landed from its plan, by village."""
    plan = {}
    for c in sched.load_schedule():
        plan.setdefault(c["origin_id"], []).append(c["arrival_ts"] * 1000)
    out = []
    for c in game.commands:
        out.append(min((c.arrive_ms - p for p in plan[c.origin]), key=abs))
    return out


def world(monkeypatch, folder, count, latency=0.2, seed=1):
    random.seed(seed)
    game = new_game(monkeypatch, folder, latency=latency, seed=seed)
    for i in range(1, count + 1):
        game.village(i, 500 + i, 500, axe=1000, light=200, snob=5)
    return game


@pytest.mark.parametrize("gap", [0.2, 0.5, 1, 2, 3, 5])
def test_two_attacks_close_together(monkeypatch, tmp_path, gap):
    game = world(monkeypatch, tmp_path, 2)
    attack(game, 1, (600, 500), LAND, 2000)
    attack(game, 2, (601, 500), LAND + gap, 2000)
    run(monkeypatch, game, "scheduled_attack_runner", START + 1200)
    assert len(game.commands) == 2 and max(map(abs, errors(game))) <= 10


@pytest.mark.parametrize("before", [2, 5, 10, 20, 40, 55])
def test_an_attack_while_a_train_is_prepared(monkeypatch, tmp_path, before):
    game = world(monkeypatch, tmp_path, 2)
    waves, _ = sched.split_train({"axe": 1000, "light": 200, "snob": 5}, escort={"light": 50})
    attack(game, 1, (600, 500), LAND, 2000, waves=waves)
    attack(game, 2, (601, 500), LAND - before, 2000)
    run(monkeypatch, game, "scheduled_attack_runner", START + 1200)
    single = [c.arrive_ms - (LAND - before) * 1000 for c in game.commands if c.origin == "2"]
    train = [c.arrive_ms - LAND * 1000 for c in game.commands if c.origin == "1"]
    assert single == [pytest.approx(0, abs=10)]
    assert train == [pytest.approx(200 * i, abs=30) for i in range(5)]


# One launch takes a round trip, so they cannot leave closer together than that.
@pytest.mark.parametrize("latency", [0.05, 0.2, 0.3])
@pytest.mark.parametrize("spacing", [0.4, 1, 2, 3])
def test_a_whole_operation(monkeypatch, tmp_path, spacing, latency):
    # 25 villages sending one after another
    game = world(monkeypatch, tmp_path, 25, latency)
    for i in range(1, 26):
        attack(game, i, (600 + i, 500), LAND + spacing * i, 2000)
    run(monkeypatch, game, "scheduled_attack_runner", START + 1400)
    assert len(game.commands) == 25
    assert max(map(abs, errors(game))) <= 60


def test_random_operations(monkeypatch, tmp_path):
    luck = random.Random(5)
    worst = []
    for seed in range(40):
        folder = tmp_path / str(seed)
        folder.mkdir()
        game = world(monkeypatch, folder, 8, luck.choice([.05, .15, .3]), seed)
        moment = LAND
        for i in range(1, 9):
            moment += luck.choice([0.35, 0.6, 1.5, 2.5, 4, 8, 20, 60])
            attack(game, i, (600 + i, 500), moment, 2000)
        run(monkeypatch, game, "scheduled_attack_runner", moment - 1700)
        assert len(game.commands) == 8, (seed, sched.load_schedule())
        worst.append(max(map(abs, errors(game))))
    assert max(worst) <= 60, worst


def test_the_second_command_of_a_village_counts_what_is_left(monkeypatch, tmp_path):
    # Both ask for everything; the second must not be prepared on troops the
    # first is about to take.
    game = world(monkeypatch, tmp_path, 1)
    attack(game, 1, (600, 500), LAND, 2000, units={"axe": 1000})
    attack(game, 1, (601, 500), LAND + 30, 2000, units={"axe": "all", "light": "all"})
    run(monkeypatch, game, "scheduled_attack_runner", START + 1200)
    assert [c.units for c in game.commands] == [{"axe": 1000}, {"light": 200}]


def test_a_quiet_command_still_gets_its_fresh_clock(monkeypatch, tmp_path):
    # Nothing else going on: the clock is read 3 s before the launch, on the
    # page it always was - that is what the calibration was measured with.
    game = world(monkeypatch, tmp_path, 1)
    attack(game, 1, (600, 500), LAND, 2000)
    run(monkeypatch, game, "scheduled_attack_runner", START + 1200)
    launch = next(t for t, _, url in game.log if "popup_command" in url)
    sync = [t for t, _, url in game.log if "screen=overview" in url and t < launch]
    assert launch - sync[-1] == pytest.approx(3.0, abs=0.3)


def test_a_guard_is_judged_while_others_leave(monkeypatch, tmp_path):
    game = world(monkeypatch, tmp_path, 12)
    for i in range(1, 12):
        attack(game, i, (600 + i, 500), LAND + i * 3, 2000)
    # Meant to land behind LAND+15, planned well outside its window.
    attack(game, 12, (650, 500), LAND + 15.5, 2000, id="guarded",
           guard={"after_ms": int((LAND + 15) * 1000), "max_ms": 50, "miss": "cancel"})
    run(monkeypatch, game, "scheduled_attack_runner", START + 1400)
    guarded = next(c for c in game.commands if c.origin == "12")
    assert guarded.cancelled and max(map(abs, errors(game))) <= 60
    entry = next(c for c in sched.load_schedule() if c["id"] == "guarded")
    assert entry["status"] == "failed" and alerts(game) == []


def test_tries_on_one_noble_wait_for_each_others_verdict(monkeypatch, tmp_path):
    # Need one: the first that stays makes the others unnecessary.
    game = world(monkeypatch, tmp_path, 4)
    for i in range(1, 5):
        attack(game, i, (600, 500), LAND + 0.010, 2000 - 20 * i, id="t%d" % i,
               guard={"after_ms": int(LAND * 1000), "max_ms": 40, "miss": "cancel",
                      "group": "g", "need": 1})
    run(monkeypatch, game, "scheduled_attack_runner", START + 1200)
    assert len([c for c in game.commands if not c.cancelled]) == 1
    status = [c["status"] for c in sched.load_schedule()]
    assert status.count("sent") == 1 and status.count("cancelled") == 3


def test_when_preparing_has_to_begin():
    def begin(sends, launches=()):
        queue = [{"id": i, "send_ts": 1000 + s} for i, s in enumerate(sends)]
        found = sched.start_moments(queue, lead=15, step=2.0,
                                    launches=[1000 + s for s in launches])
        return [round(found[i] - 1000, 1) for i in range(len(sends))]
    # far apart: simply the pre-stage
    assert begin([0]) == [-15]
    assert begin([0, 60]) == [-15, 45]
    # a tight group: one after another, all done 3 s before the first launch
    assert begin([0, 1, 2, 3, 4, 5, 6, 7]) == [-21.4, -19.1, -16.8, -14.5, -12.2,
                                               -10, -9, -8]
    # never longer than two minutes before its own launch
    assert min(b - s for b, s in zip(begin(range(100)), range(100))) == -120
    # room behind a command that is already on its way does count
    assert begin([1], launches=[0]) == [-14]


def test_forty_attacks_at_almost_the_same_moment(monkeypatch, tmp_path):
    game = world(monkeypatch, tmp_path, 40, 0.15)
    for i in range(1, 41):
        attack(game, i, (600 + i, 500), LAND + 0.4 * i, 2000)
    run(monkeypatch, game, "scheduled_attack_runner", START + 1400)
    assert len(game.commands) == 40 and max(map(abs, errors(game))) <= 60
