"""Plain-assert checks for the tower battle (event_hold_sectors):
python3 tests/test_events_tower.py"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from game import events as ev  # noqa: E402


def sector(sid, defense, quality, team, top=200):
    return {"id": sid, "defense": defense, "max_defense": top, "quality": quality,
            "team_id": team, "tile_id": str(sid)}


def poll(sectors, votes=None, energy=3.0):
    return ev._tower_shape({
        "player": {"group_id": 10, "currency_balance": 863, "energies": {"regiment": {
            "max_value": 10, "recharge_seconds": 3600,
            "snapshot_value": energy, "snapshot_time": int(time.time())}}},
        "battle": {"battle": {"teams": {"1": {"player_group_id": 12}, "2": {"player_group_id": 10}},
                              "sectors": {str(s["id"]): s for s in sectors}}},
        "votes": {str(k): {"sector_id": str(k), "number_votes": n} for k, n in (votes or {}).items()},
    })


def test_the_weakest_valuable_enemy_sector_comes_first():
    p = poll([sector(1, 59, 2, 1), sector(2, 200, 3, 1), sector(3, 30, 1, 1)])
    best = ev.tower_options(p)[0]
    assert best["sector"] == "1" and best["action"] == "attack"   # 100*2.5/59 > 50*2.5/30


def test_an_own_sector_about_to_fall_is_defended():
    p = poll([sector(1, 150, 2, 1), sector(2, 20, 2, 2)])
    best = ev.tower_options(p)[0]
    assert best["sector"] == "2" and best["action"] == "defend"


def test_an_own_sector_at_its_maximum_is_never_defended():
    p = poll([sector(1, 200, 1, 2)])
    assert ev.tower_options(p)[0]["worth"] == 0


def test_team_votes_tip_the_choice():
    p = poll([sector(1, 80, 2, 1), sector(2, 70, 2, 1)], votes={1: 9, 2: 1, 999: 5})
    assert ev.tower_options(p)[0]["sector"] == "1"


class Wrapper:
    def __init__(self):
        self.calls = []

    def get_api_action(self, village_id, action, params=None, data=None):
        self.calls.append((action, dict(data)))
        return {"response": {"battle": {"battle": {"sectors": {
            "1": {"id": 1, "defense": 55, "max_defense": 200, "quality": 2, "team_id": 1, "tile_id": "1"}}}}}}


def test_play_spends_the_whole_bar():
    p = poll([sector(1, 59, 2, 1)], energy=3.4)
    w = Wrapper()
    done = ev._tower_play(w, 1, "event_hold_sectors", {}, p)
    assert len(done) == 3 and w.calls[0] == ("attack_sector", {"sector_id": "1"})
    assert done[0]["before"] == 59 and done[0]["after"] == 55


def test_play_stops_on_a_refusal():
    p = poll([sector(1, 59, 2, 1)], energy=5)

    class Refusing(Wrapper):
        def get_api_action(self, *a, **k):
            return {"error": ["Niet genoeg regimenten"]}
    assert ev._tower_play(Refusing(), 1, "event_hold_sectors", {}, p) == []


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        fn()
        print("ok", name)
    print("%d passed" % len(tests))
