"""Everything going wrong at random. Checks what must never happen."""
import random

import pytest
import requests

from game import attack_scheduler as sched
from game import csnipe, dodge, snipe
from game_sim import CAPTCHA, START
from test_timing_restart import Killed, alerts, kill_at
from test_timing_sanity import attack, dodge_world, poll
from timed_runner import new_game, run

SEEDS = range(12)          # 300 of each passed on 2026-12-23


def trouble(game, luck, rate=0.05):
    """Lost requests, lost answers, slow ones, and now and then a captcha."""
    base = game.latency
    captcha = START + luck.uniform(100, 2500)
    real = game.answer

    def answer(url, data):
        game.latency = max(0.03, base + luck.uniform(-0.05, 0.15))
        result = real(url, data)
        return requests.ConnectionError("lost") if luck.random() < rate / 2 else result
    game.answer = answer
    game.faults.append(lambda how, url: CAPTCHA if captcha < game.now < captcha + 45
                       else requests.ConnectionError("lost") if luck.random() < rate else None)


def with_restarts(monkeypatch, game, luck, runner, until, restarts=2):
    """Let a runner work until `until`, with the bot killed and started again."""
    for number in range(restarts):
        kill_at(game, game.now + luck.uniform(5, (until - game.now) / 2))
        with pytest.raises(Killed):
            run(monkeypatch, game, runner, until)
        game.events[:] = [e for e in game.events if e[1].__name__ == "<lambda>"
                          and "poll" in e[1].__code__.co_names]
        game.advance(luck.uniform(1, 40))
        monkeypatch.setattr(sched, "RUN_ID", "process %d" % number)
    run(monkeypatch, game, runner, until)
    if runner != "recall_runner":
        game.faults.clear()
        run(monkeypatch, game, "recall_runner", game.now + 900)


@pytest.mark.parametrize("seed", SEEDS)
def test_attacks(monkeypatch, tmp_path, seed):
    luck = random.Random(seed)
    random.seed(seed)
    game = new_game(monkeypatch, tmp_path, latency=0.15, seed=seed)
    trouble(game, luck)
    land = START + 3000
    for i in range(1, 11):
        game.village(i, 500 + i, 500, axe=100)
        land += luck.choice([0.4, 2, 8, 30, 90])
        attack(game, i, (600 + i, 500), land, 2000, id=str(i))
    plan = {c["origin_id"]: c["arrival_ts"] * 1000 for c in sched.load_schedule()}
    with_restarts(monkeypatch, game, luck, "scheduled_attack_runner", land - 1700)
    sent = {}
    for c in game.commands:
        assert c.origin not in sent, "sent twice"
        sent[c.origin] = c
        assert -300 <= c.arrive_ms - plan[c.origin] <= 121_000, "far off its moment"
    for c in sched.load_schedule():
        assert c["status"] in ("sent", "failed"), c
        # said to be sent means that it was; not sent has been said
        assert c["status"] != "sent" or c["origin_id"] in sent
        assert c["origin_id"] in sent or alerts(game)


@pytest.mark.parametrize("seed", SEEDS)
def test_cancel_snipes(monkeypatch, tmp_path, seed):
    luck = random.Random(seed)
    random.seed(seed)
    game = new_game(monkeypatch, tmp_path, latency=0.12, skew=luck.uniform(-1, 1), seed=seed)
    trouble(game, luck)
    game.village(1, 500, 500, spear=1000)
    game.travel[("1", (540, 540))] = 7200
    back = int((START + luck.uniform(700, 1100)) * 1000)
    csnipe.arm({"village_id": "1", "target_x": 540, "target_y": 540,
                "units": {"spear": 500}, "return_ms": back, "start_ts": START + 5,
                "window_ms": luck.choice([0, 100, 1900])})
    with_restarts(monkeypatch, game, luck, "csnipe_runner", START + 2200)
    entry, = csnipe.load_snipes()
    big = [c for c in game.commands if c.units == {"spear": 500}]
    for c in big:
        assert c.cancelled or alerts(game), "left walking without a word"
    if entry["status"] == "done" and big:
        assert big[-1].return_ms >= back, "home before the hit"
    assert entry["status"] in ("done", "failed", "missed")


@pytest.mark.parametrize("seed", SEEDS)
def test_dodges(monkeypatch, tmp_path, seed):
    luck = random.Random(seed)
    random.seed(seed)
    game = new_game(monkeypatch, tmp_path, latency=0.12, seed=seed)
    world = {i: (400 + 3 * i, 500, {"spear": 1000}) for i in range(1, 6)}
    world[99] = (300, 300, {"spear": 1})
    dodge_world(game, tmp_path, world)
    for i in range(1, 6):
        game.incoming(70 + i, (100, 100), i,
                      int((START + luck.uniform(400, 1500)) * 1000), "DODGE THIS")
    poll(game)
    trouble(game, luck)
    with_restarts(monkeypatch, game, luck, "dodge_runner", START + 3200)
    for c in game.commands:
        assert c.cancelled or alerts(game), "left walking without a word"
    for hit in game.incomings:
        out = any(c.origin == hit["target"] and c.send_ms < hit["arrive_ms"]
                  and (not c.cancelled or c.return_ms > hit["arrive_ms"])
                  for c in game.commands)
        entry = [d for d in dodge.load_dodges() if str(hit["id"]) in d["incoming_ids"]]
        assert out or entry[0]["status"] == "failed", (hit, entry)


@pytest.mark.parametrize("seed", SEEDS)
def test_snipes(monkeypatch, tmp_path, seed):
    luck = random.Random(seed)
    random.seed(seed)
    game = new_game(monkeypatch, tmp_path, latency=0.12, seed=seed)
    trouble(game, luck)
    land = int((START + 3000) * 1000)
    for i in range(1, 6):
        game.village(i, 500 + i, 500, spear=100)
        game.travel[(str(i), (510, 510))] = 1200 + 100 * i
        snipe.arm({"village_id": str(i), "target_x": 510, "target_y": 510,
                   "units": {"spear": 100}, "land_ms": land, "hit_ms": land + 60,
                   "max_delta_ms": 50, "send_est_ts": int(land / 1000) - 1200 - 100 * i,
                   "start_ts": int(land / 1000) - 1290 - 100 * i})
    with_restarts(monkeypatch, game, luck, "snipe_runner", START + 2000)
    by_village = {}
    for c in game.commands:
        assert c.origin not in by_village, "sent twice"
        by_village[c.origin] = c
    for s in snipe.load_snipes():
        assert s["status"] in ("done", "failed", "missed"), s
        c = by_village.get(s["village_id"])
        if s["status"] == "done" and s.get("arrival_actual_ms"):
            # on the hit's own millisecond is kept on purpose: a coin flip
            assert c and not c.cancelled
            assert abs(c.arrive_ms - land) <= 50 or c.arrive_ms == s["hit_ms"]
        elif s["status"] == "missed":
            assert c.cancelled or alerts(game)
