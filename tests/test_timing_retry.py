"""One lost request before a launch does not cost the attack or the snipe."""
import json

import pytest
import requests

from game import attack_scheduler as sched
from game import csnipe, snipe
from game_sim import CAPTCHA, START
from test_timing_restart import alerts, one_attack, one_snipe
from test_timing_sanity import attack
from timed_runner import new_game, run

THERE = (510, 510)
BEFORE = ["screen=place&target_type", "try=confirm"]


def lose_answer(game, needle="popup_command"):
    """The game carries the request out, but its answer never arrives."""
    real = game.answer

    def answer(url, data):
        result = real(url, data)
        if needle in url:
            game.answer = real
            return requests.ConnectionError("dropped")
        return result
    game.answer = answer


@pytest.mark.parametrize("needle", BEFORE)
@pytest.mark.parametrize("answer", [None, CAPTCHA], ids=["dropped", "captcha"])
def test_an_attack_is_prepared_again(monkeypatch, tmp_path, needle, answer):
    game = one_attack(monkeypatch, tmp_path)
    game.fail_once(needle, answer)
    run(monkeypatch, game, "scheduled_attack_runner", START + 300)
    assert [c.arrive_ms for c in game.commands] == [pytest.approx((START + 2000) * 1000, abs=2)]


@pytest.mark.parametrize("needle", BEFORE)
def test_a_wave_of_a_train_is_prepared_again(monkeypatch, tmp_path, needle):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, axe=400, snob=4)
    waves, _ = sched.split_train({"axe": 400, "snob": 4}, mode="even")
    attack(game, 1, THERE, START + 2000, 1800, waves=waves)
    game.fail_once(needle)
    game.at(START + 165, lambda: game.fail_once(needle))
    run(monkeypatch, game, "scheduled_attack_runner", START + 300)
    assert len(game.commands) == 4


def test_a_refusal_is_not_asked_again(monkeypatch, tmp_path):
    game = one_attack(monkeypatch, tmp_path)
    game.faults.append(lambda how, url: '<div class="error_box">Beginnersbescherming</div>'
                       if "try=confirm" in url else None)
    run(monkeypatch, game, "scheduled_attack_runner", START + 300)
    assert sum("try=confirm" in url for _, _, url in game.log) == 1
    assert "Beginnersbescherming" in sched.load_schedule()[0]["result"]
    assert len(alerts(game)) == 1 and "Beginnersbescherming" in alerts(game)[0]


def test_a_dead_connection_gives_up_in_time_and_says_so(monkeypatch, tmp_path):
    game = one_attack(monkeypatch, tmp_path)
    game.faults.append(lambda how, url: requests.ConnectionError("down"))
    run(monkeypatch, game, "scheduled_attack_runner", START + 500)
    assert game.commands == [] and sched.load_schedule()[0]["status"] == "failed"
    assert len(alerts(game)) == 1
    assert len(game.log) < 30


@pytest.mark.parametrize("needle", ["mode=units"] + BEFORE)
def test_a_snipe_is_prepared_again(monkeypatch, tmp_path, needle):
    game = one_snipe(monkeypatch, tmp_path)
    game.fail_once(needle)
    run(monkeypatch, game, "snipe_runner", START + 400)
    assert [c.arrive_ms - game.land for c in game.commands] == [pytest.approx(0, abs=2)]


@pytest.mark.parametrize("needle", ["screen=overview"] + BEFORE)
def test_a_cancel_snipe_is_prepared_again(monkeypatch, tmp_path, needle):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, spear=1000)
    game.travel[("1", THERE)] = 7200
    monkeypatch.setattr(csnipe, "PROBE_MIN_LEAD_MS", 10 ** 12)
    back = int((START + 900) * 1000)
    csnipe.arm({"village_id": "1", "target_x": 510, "target_y": 510,
                "units": {"spear": 500}, "return_ms": back, "start_ts": START + 20})
    game.fail_once(needle)
    run(monkeypatch, game, "csnipe_runner", START + 1000)
    trip, = game.commands
    assert 0 <= trip.return_ms - back <= 300


def test_an_attack_whose_answer_got_lost_counts_as_sent(monkeypatch, tmp_path):
    game = one_attack(monkeypatch, tmp_path)
    lose_answer(game)
    run(monkeypatch, game, "scheduled_attack_runner", START + 300)
    assert len(game.commands) == 1 and sched.load_schedule()[0]["status"] == "sent"


def test_a_snipe_whose_answer_got_lost_is_still_judged(monkeypatch, tmp_path):
    game = one_snipe(monkeypatch, tmp_path)
    csnipe._patch(snipe.load_snipes()[0]["id"], path=snipe._path(),
                  hit_ms=game.land + 20, max_delta_ms=15)
    lose_answer(game)
    game.at(START + 299, lambda: setattr(game, "latency", 0.3))
    run(monkeypatch, game, "snipe_runner", START + 400)
    assert game.commands[0].cancelled and snipe.load_snipes()[0]["status"] == "missed"


def test_an_attack_that_really_did_not_leave_is_failed(monkeypatch, tmp_path):
    game = one_attack(monkeypatch, tmp_path)
    game.fail_once("popup_command")
    run(monkeypatch, game, "scheduled_attack_runner", START + 300)
    assert game.commands == [] and sched.load_schedule()[0]["status"] == "failed"
    assert len(alerts(game)) == 1


def test_many_failures_are_not_as_many_messages(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, axe=1000)
    for i in range(20):
        attack(game, 1, (510 + i, 510), START + 2000 + 5 * i, 1800, id="c%d" % i)
    game.faults.append(lambda how, url: '<div class="error_box">nee</div>'
                       if "try=confirm" in url else None)
    run(monkeypatch, game, "scheduled_attack_runner", START + 1000)
    assert 1 <= len(alerts(game)) <= 3
    assert sum(c["status"] == "failed" for c in sched.load_schedule()) == 20


def test_an_anti_snipe_try_that_missed_is_no_alarm(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, axe=10, snob=1)
    land = START + 2000.0
    attack(game, 1, THERE, land, 1800, units={"snob": 1},
           guard={"before_ms": int(land * 1000) - 50, "max_ms": 30, "group": "n"})
    run(monkeypatch, game, "scheduled_attack_runner", START + 300)
    assert game.commands[0].cancelled and alerts(game) == []


def outage_at_launch(game, seconds):
    """The launch gets through, its answer and everything after it do not."""
    lose_answer(game)
    def fault(how, url):
        if game.commands and game.now - game.commands[-1].send_ms / 1000 < seconds:
            return requests.ConnectionError("down")
        return None
    game.faults.append(fault)


def test_a_cancel_snipe_out_during_an_outage_comes_home(monkeypatch, tmp_path):
    game = new_game(monkeypatch, tmp_path)
    game.village(1, 500, 500, spear=1000)
    game.travel[("1", THERE)] = 7200
    monkeypatch.setattr(csnipe, "PROBE_MIN_LEAD_MS", 10 ** 12)
    back = int((START + 900) * 1000)
    csnipe.arm({"village_id": "1", "target_x": 510, "target_y": 510,
                "units": {"spear": 500}, "return_ms": back, "start_ts": START + 20})
    outage_at_launch(game, 30)
    run(monkeypatch, game, "csnipe_runner", START + 1000)
    trip, = game.commands
    assert 0 <= trip.return_ms - back <= 2500


@pytest.mark.parametrize("kind", ["attack", "snipe"])
def test_what_could_not_be_checked_is_not_called_unsent(monkeypatch, tmp_path, kind):
    game = (one_attack if kind == "attack" else one_snipe)(monkeypatch, tmp_path)
    outage_at_launch(game, 60)
    run(monkeypatch, game, "scheduled_attack_runner" if kind == "attack"
        else "snipe_runner", START + 420)
    result = (sched.load_schedule() if kind == "attack" else snipe.load_snipes())[0]["result"]
    assert "may have left" in result and len(alerts(game)) == 1
