"""A cancel that did not get through is noticed, retried and reported."""
import pytest
import requests

from game import attack_scheduler as sched
from game import csnipe, dodge, snipe
from game_sim import CAPTCHA, LOGIN, START
from test_timing_sanity import attack, dodge_world, poll
from timed_runner import new_game, run, run_all

THERE = (510, 510)
DOWN = requests.ConnectionError("down")
BLOCKS = pytest.mark.parametrize("answer", [CAPTCHA, LOGIN, DOWN],
                                 ids=["captcha", "logged out", "no connection"])


def block(game, answer, start, end):
    """Every request between two moments gets `answer`."""
    game.faults.append(lambda how, url: answer if start <= game.now < end else None)


def alerts(game):
    return [m for m, category in zip(game.sent, game.categories) if category == "timed"]


# -- dodge ----------------------------------------------------------------------

def dodging(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    dodge_world(game, tmp_path, {1: (500, 500, {"spear": 1000}),
                                 2: (560, 500, {"spear": 1})})
    game.hit = int((START + 600) * 1000)
    game.incoming(77, (400, 400), 1, game.hit, "DODGE THIS")
    game.at(START + 5, lambda: poll(game))
    return game


@BLOCKS
def test_a_dodge_is_brought_home_once_the_block_is_over(monkeypatch, tmp_path, answer):
    game = dodging(monkeypatch, tmp_path)
    block(game, answer, START + 540, START + 700)
    run(monkeypatch, game, "dodge_runner", START + 1500)
    trip, = game.commands
    assert trip.cancelled and trip.return_ms > game.hit
    entry, = dodge.load_dodges()
    assert entry["status"] == "done"
    assert abs(entry["return_actual_ms"] - trip.return_ms) < 1000
    assert len(alerts(game)) == 1


@BLOCKS
def test_a_dodge_that_cannot_be_recalled_says_so(monkeypatch, tmp_path, answer):
    game = dodging(monkeypatch, tmp_path)
    block(game, answer, START + 540, START + 5000)
    run(monkeypatch, game, "dodge_runner", START + 2500)
    trip, = game.commands
    entry, = dodge.load_dodges()
    assert not trip.cancelled and entry["status"] == "failed"
    assert len(alerts(game)) == 2 and "560|500" in alerts(game)[-1]


def test_one_blocked_dodge_does_not_hold_up_the_others(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    world = {i: (400 + i, 500, {"spear": 1000}) for i in range(1, 5)}
    world[9] = (300, 300, {"spear": 1})
    dodge_world(game, tmp_path, world)
    hit = int((START + 600) * 1000)
    for i in range(1, 5):
        game.incoming(70 + i, (100, 100), i, hit, "DODGE THIS")
    game.at(START + 5, lambda: poll(game))
    game.faults.append(lambda how, url: DOWN if "action=cancel" in url
                       and "village=1&" in url and game.now < START + 800 else None)
    run(monkeypatch, game, "dodge_runner", START + 1500)
    back = {c.origin: c.return_ms - hit for c in game.commands}
    assert all(0 < back[v] < 15_000 for v in "234") and back["1"] > 200_000


# -- cancel-snipe -----------------------------------------------------------------

@BLOCKS
def test_a_cancel_snipe_keeps_trying_to_come_home(monkeypatch, tmp_path, answer):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, spear=1000)
    game.travel[("1", THERE)] = 7200
    csnipe.arm({"village_id": "1", "target_x": 510, "target_y": 510,
                "units": {"spear": 500}, "return_ms": int((START + 900) * 1000),
                "start_ts": START + 20})
    block(game, answer, START + 400, START + 560)
    run(monkeypatch, game, "csnipe_runner", START + 1300)
    trip = next(c for c in game.commands if c.units == {"spear": 500})
    entry, = csnipe.load_snipes()
    assert trip.cancelled and entry["status"] == "done"
    assert abs(entry["return_actual_ms"] - trip.return_ms) < 50
    assert len(alerts(game)) == 1


# -- a miss that has to be recalled --------------------------------------------------

@BLOCKS
def test_a_missed_snipe_is_recalled_after_the_block(monkeypatch, tmp_path, answer):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, spear=1000)
    game.travel[("1", THERE)] = 1200
    land = int((START + 1500) * 1000)
    snipe.arm({"village_id": "1", "target_x": 510, "target_y": 510, "units": {"spear": 500},
               "land_ms": land, "hit_ms": land + 20, "max_delta_ms": 15,
               "start_ts": land / 1000 - 1290})
    game.at(START + 299, lambda: setattr(game, "latency", 0.3))
    until = START + 420
    game.faults.append(lambda how, url: answer if "action=cancel" in url
                       and game.now < until else None)
    run_all(monkeypatch, game, ["snipe_runner", "recall_runner"], START + 700)
    trip, = game.commands
    assert trip.cancelled
    assert snipe.load_snipes()[0]["status"] == "missed"
    assert "still trying" in snipe.load_snipes()[0]["result"]
    assert len(alerts(game)) == 1


def test_a_guarded_noble_is_recalled_after_the_block(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, axe=10, snob=1)
    land = START + 2000.0
    attack(game, 1, THERE, land, 1800, units={"snob": 1},
           guard={"after_ms": int(land * 1000) - 5, "max_ms": 10, "miss": "cancel"})
    game.at(land - 1800.2, lambda: setattr(game, "latency", 0.3))
    game.faults.append(lambda how, url: CAPTCHA if "action=cancel" in url
                       and game.now < START + 400 else None)
    run_all(monkeypatch, game, ["scheduled_attack_runner", "recall_runner"], START + 700)
    noble, = game.commands
    assert noble.cancelled and sched.load_schedule()[0]["status"] == "failed"


def test_a_recall_that_is_too_late_says_so(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, axe=10)
    from game import recalls
    trip = game.send("1", THERE, {"axe": 10}, travel=3000)
    game.faults.append(lambda how, url: CAPTCHA)
    recalls.add("1", trip.id, None, trip.send_ms, "the snipe to 510|510")
    run(monkeypatch, game, "recall_runner", START + 900)
    assert not trip.cancelled
    assert len(alerts(game)) == 2 and "by hand" in alerts(game)[-1]
    assert recalls.load()[0]["status"] == "failed"


def test_a_page_that_keeps_its_cancel_link_is_no_false_alarm(monkeypatch, tmp_path):
    # Should the game go on offering a cancel on a command that is walking home.
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, axe=10)
    trip = game.send("1", THERE, {"axe": 10})
    link = "game.php?village=1&screen=place&action=cancel&id=%d&h=tok" % trip.id
    real = game.info_page
    monkeypatch.setattr(game, "info_page", lambda vid, cid: real(vid, cid)
                        + '<a href="%s">cancel</a>' % link)
    from game_sim import Wrapper
    asked = len(game.log)
    assert csnipe.recall(Wrapper(game), "1", trip.id, link, tries=1)
    assert trip.cancelled and len(game.log) - asked == 4


def test_the_alert_has_its_own_switch(monkeypatch):
    from core import notification
    sent = []
    bell = notification._Notification()
    monkeypatch.setattr(bell, "send", lambda message, category=None: sent.append(category))
    monkeypatch.setattr(notification.threading, "Thread", lambda target, args, kwargs, daemon:
                        type("Now", (), {"start": lambda self: target(*args, **kwargs)})())
    bell.alert("x")
    assert sent == ["timed"] and "timed" in bell.CATEGORIES
