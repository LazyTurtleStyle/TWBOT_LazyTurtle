"""The trip takes longer or shorter than planned: a unit that is slower than
thought, a seal or a tribe skill that speeds up support, or one that ended."""
import pytest

from game import attack_scheduler as sched
from game import csnipe, snipe
from game_sim import START
from test_timing_restart import alerts, one_attack
from test_timing_sanity import attack
from timed_runner import new_game, run

THERE = (510, 510)
LAND = START + 9000


def queued(game, villages, planned, real, support=True, **extra):
    """One command per village to the same target, planned on `planned` seconds."""
    for i in range(1, villages + 1):
        game.village(i, 500 + i, 500, spear=100, axe=100, snob=1)
        attack(game, i, THERE, LAND + 20 * i, planned, support=support,
               units={"spear": 100} if support else {"axe": 100},
               travel_seconds=planned, **extra)
        game.travel[(str(i), THERE)] = real


def errors(game):
    return [c.arrive_ms - (LAND + 20 * int(c.origin)) * 1000 for c in game.commands]


ON_TIME = pytest.approx(0, abs=10)


def test_a_travel_time_that_cannot_be_read_is_not_sent_at_once(monkeypatch, tmp_path):
    game = one_attack(monkeypatch, tmp_path)
    real = game.confirm_page
    monkeypatch.setattr(game, "confirm_page", lambda vid, data: real(vid, data)
                        .replace("data-duration", "data-other"))
    run(monkeypatch, game, "scheduled_attack_runner", START + 400)
    assert [c.arrive_ms - (START + 2000) * 1000 for c in game.commands] == [ON_TIME]


def test_a_bit_late_is_sent_with_a_warning(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    queued(game, 1, 3000, 3060, support=False)
    run(monkeypatch, game, "scheduled_attack_runner", LAND)
    late, = errors(game)
    assert 40_000 < late < 60_000
    text, = alerts(game)
    assert "late" in text and "noble" not in text


def test_the_warning_says_when_nobles_go_there_too(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    queued(game, 1, 3000, 3060, support=False)
    game.village(9, 520, 520, snob=1, axe=1)
    attack(game, 9, THERE, LAND + 20.1, 2000, units={"snob": 1})
    run(monkeypatch, game, "scheduled_attack_runner", LAND)
    assert "Nobles" in alerts(game)[0] and len(alerts(game)) == 1


def test_more_than_two_minutes_late_is_not_sent(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    queued(game, 1, 3000, 3000 + 900, support=False)
    run(monkeypatch, game, "scheduled_attack_runner", LAND)
    assert game.commands == [] and sched.load_schedule()[0]["status"] == "failed"
    assert len(alerts(game)) == 1


def test_an_attack_that_was_too_slow_moves_the_others_forward(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 501, 500, axe=100)
    game.village(2, 502, 500, axe=100)
    attack(game, 1, THERE, LAND, 3000)
    attack(game, 2, THERE, LAND + 1200, 3000)
    for i in "12":
        game.travel[(i, THERE)] = 3500
    run(monkeypatch, game, "scheduled_attack_runner", LAND)
    assert [(c.origin, c.arrive_ms - (LAND + 1200) * 1000) for c in game.commands] \
        == [("2", ON_TIME)]


# -- a boost nobody counted on: the trip is shorter ----------------------------------

def test_a_boost_that_is_active_sends_at_the_right_moment(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    queued(game, 4, 3600, 3077)
    run(monkeypatch, game, "scheduled_attack_runner", LAND)
    assert errors(game) == [ON_TIME] * 4
    text, = alerts(game)
    assert "boost" in text and "510|510" in text


# -- a boost that was counted on and is over: the trip is longer ----------------------

def test_a_boost_that_ended_is_noticed_in_time(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    queued(game, 4, 3077, 3600)
    run(monkeypatch, game, "scheduled_attack_runner", LAND)
    assert errors(game) == [ON_TIME] * 4
    assert len(alerts(game)) == 1 and "boost" in alerts(game)[0]
    # One look for the whole village, not one per send.
    assert sum("try=confirm" in url for _, _, url in game.log) == 4 + 1


def test_every_target_village_is_looked_at_once(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    for i in range(1, 7):
        game.village(i, 500 + i, 500, spear=100)
        attack(game, i, (510 + i % 2, 510), LAND + 20 * i, 3000, support=True,
               units={"spear": 100})
    run(monkeypatch, game, "scheduled_attack_runner", LAND)
    assert len(game.commands) == 6 and alerts(game) == []
    assert sum("try=confirm" in url for _, _, url in game.log) == 6 + 2


def test_attacks_cost_no_extra_requests(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    queued(game, 4, 3000, 3000, support=False)
    run(monkeypatch, game, "scheduled_attack_runner", LAND)
    assert sum("try=confirm" in url for _, _, url in game.log) == 4


def test_a_look_that_is_not_possible_is_given_up(monkeypatch, tmp_path):
    # The troops are still out farming when it is time to look.
    game = new_game(monkeypatch, tmp_path)
    queued(game, 1, 3000, 3000)
    game.villages["1"]["troops"]["spear"] = 0
    game.at(LAND - 3000 - 60, lambda: game.villages["1"]["troops"].update(spear=100))
    run(monkeypatch, game, "scheduled_attack_runner", LAND)
    assert errors(game) == [ON_TIME] and alerts(game) == []
    looks = sum("target_type=coord" in url for _, _, url in game.log)
    assert looks <= 1 + 3


# -- the same for snipes ------------------------------------------------------------------

def snipes(monkeypatch, tmp_path, planned, real, count=3):
    game = new_game(monkeypatch, tmp_path)
    for i in range(1, count + 1):
        game.village(i, 500 + i, 500, spear=100)
        game.travel[(str(i), THERE)] = real
        land = int((LAND + 30 * i) * 1000) + 250
        send = land / 1000 - planned
        snipe.arm({"village_id": str(i), "target_x": 510, "target_y": 510,
                   "units": {"spear": 100}, "land_ms": land, "hit_ms": land + 30,
                   "send_est_ts": int(send), "start_ts": int(send) - 90})
    run(monkeypatch, game, "snipe_runner", LAND)
    return game, [c.arrive_ms - (LAND + 30 * int(c.origin)) * 1000 - 250
                  for c in game.commands]


@pytest.mark.parametrize("planned, real", [(3600, 3077), (3077, 3600)],
                         ids=["boost active", "boost ended"])
def test_snipes_follow_the_boost(monkeypatch, tmp_path, planned, real):
    game, off = snipes(monkeypatch, tmp_path, planned, real)
    assert off == [ON_TIME] * 3
    assert len(alerts(game)) == 1 and "boost" in alerts(game)[0]


def test_snipes_without_a_boost_are_looked_at_once_and_quietly(monkeypatch, tmp_path):
    game, off = snipes(monkeypatch, tmp_path, 3000, 3000)
    assert off == [ON_TIME] * 3 and alerts(game) == []
    assert sum("try=confirm" in url for _, _, url in game.log) == 3 + 1
