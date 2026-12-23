"""With nothing going wrong every timed sender does what it promises. Also what
shows the simulated game is a fair one."""
import pytest

from game import attack_scheduler as sched
from game import csnipe, dodge, snipe
from game_sim import START
from timed_runner import new_game, run
from core.filemanager import FileManager


def attack(game, origin, target, land, travel, **extra):
    game.travel[(str(origin), target)] = travel
    return sched.add_command(dict({"origin_id": str(origin), "target_x": target[0],
                                   "target_y": target[1], "units": {"axe": 10},
                                   "arrival_ts": land, "send_ts": land - travel}, **extra))


@pytest.mark.parametrize("latency", [0.02, 0.06, 0.4])
@pytest.mark.parametrize("skew", [0.0, 0.7, -1.4])
def test_an_attack_lands_on_its_millisecond(monkeypatch, tmp_path, latency, skew):
    game = new_game(monkeypatch, tmp_path, latency=latency, skew=skew)
    game.village(1, 500, 500, axe=1000)
    land = START + 2000.250
    attack(game, 1, (510, 510), land, 1800)
    run(monkeypatch, game, "scheduled_attack_runner", START + 260)
    assert [c.arrive_ms - round(land * 1000) for c in game.commands] == [pytest.approx(0, abs=2)]
    assert sched.load_schedule()[0]["status"] == "sent"


def test_a_noble_train_leaves_back_to_back(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, axe=4000, light=400, snob=4)
    waves, _ = sched.split_train({"axe": 4000, "light": 400, "snob": 4}, escort={"light": 50})
    land = START + 2000
    attack(game, 1, (510, 510), land, 1800, waves=waves)
    run(monkeypatch, game, "scheduled_attack_runner", START + 260)
    offsets = [c.arrive_ms - land * 1000 for c in game.commands]
    assert offsets == [pytest.approx(100 * i, abs=5) for i in range(4)]


def test_a_snipe_lands_on_its_millisecond(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, spear=1000)
    game.travel[("1", (505, 505))] = 1200
    land = int((START + 1500) * 1000) + 437
    snipe.arm({"village_id": "1", "target_x": 505, "target_y": 505, "units": {"spear": 500},
               "land_ms": land, "hit_ms": land + 20, "max_delta_ms": 15,
               "start_ts": land / 1000 - 1200 - 90})
    run(monkeypatch, game, "snipe_runner", START + 400)
    assert [c.arrive_ms - land for c in game.commands] == [pytest.approx(0, abs=2)]
    assert snipe.load_snipes()[0]["status"] == "done"


@pytest.mark.parametrize("ms", [0, 130, 611, 950])
def test_a_cancel_snipe_is_home_right_behind_its_moment(monkeypatch, tmp_path, ms):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, spear=1000)
    game.travel[("1", (540, 540))] = 7200
    back = int((START + 1100) * 1000) + ms
    csnipe.arm({"village_id": "1", "target_x": 540, "target_y": 540,
                "units": {"spear": 500}, "return_ms": back, "start_ts": START + 20})
    run(monkeypatch, game, "csnipe_runner", START + 1200)
    real = [c for c in game.commands if c.units == {"spear": 500}]
    assert len(real) == 1 and 0 <= real[0].return_ms - back <= 200
    assert csnipe.load_snipes()[0]["status"] == "done"


def dodge_world(game, tmp_path, villages):
    for vid, (x, y, troops) in villages.items():
        game.village(vid, x, y, **troops)
        FileManager.save_json_file({"public": {"location": [x, y]}, "troops": troops},
                                   "cache/managed/%s.json" % vid)
    for a in villages:
        for b, (x, y, _t) in villages.items():
            if a != b:
                game.travel[(str(a), (x, y))] = 5400


def test_a_dodge_is_out_for_the_hit_and_home_after_it(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    dodge_world(game, tmp_path, {1: (500, 500, {"spear": 1000}), 2: (560, 500, {"spear": 1})})
    hit = int((START + 600) * 1000) + 123
    game.incoming(77, (400, 400), 1, hit, "Ram DODGE THIS")
    game.at(START + 5, lambda: poll(game))
    run(monkeypatch, game, "dodge_runner", START + 700)
    trip, = game.commands
    assert trip.send_ms < hit - 60_000
    assert 1000 <= trip.return_ms - hit <= 9000
    assert dodge.load_dodges()[0]["status"] == "done"


def poll(game):
    """One pass of the incoming-attack poller."""
    from game.incomings import IncomingManager
    from game_sim import Wrapper
    return IncomingManager(village_id="1", wrapper=Wrapper(game)).update_incomings()
