"""Plain-assert checks for recruiting a building's units in order: python3 tests/test_troops_in_order.py"""
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from game.troopmanager import TroopManager  # noqa: E402

logging.disable(logging.CRITICAL)


def manager(total, affordable, in_order=("barracks",)):
    tm = TroopManager.__new__(TroopManager)
    tm.logger = logging.getLogger("Recruitment")
    tm.village_id = "1"
    tm.wait_for = {"1": {"barracks": 0}}
    tm.wanted = {"barracks": {"spear": 1500, "sword": 1500}}
    tm.total_troops = total
    tm.randomize_unit_queue = True
    tm.in_order = in_order
    tm.recruited = []

    def recruit(unit, amount, building="barracks"):
        if unit in affordable:
            tm.recruited.append(unit)
            return True
        return False
    tm.recruit = recruit
    return tm


def test_spears_come_first():
    for _ in range(20):
        tm = manager({"spear": 800, "sword": 30}, {"spear", "sword"})
        tm.start_update("barracks")
        assert tm.recruited == ["spear"]


def test_swords_wait_while_spears_are_short_of_resources():
    tm = manager({"spear": 800, "sword": 30}, {"sword"})
    assert tm.start_update("barracks") is False
    assert tm.recruited == []


def test_swords_follow_once_spears_are_done():
    tm = manager({"spear": 1500, "sword": 30}, {"spear", "sword"})
    tm.start_update("barracks")
    assert tm.recruited == ["sword"]


def test_without_in_order_a_short_unit_is_skipped():
    tm = manager({"spear": 800, "sword": 30}, {"sword"}, in_order=())
    assert tm.start_update("barracks") is True
    assert tm.recruited == ["sword"]


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok  ", name)
            except Exception as e:  # noqa: BLE001
                failed += 1
                print("FAIL", name, repr(e))
    sys.exit(1 if failed else 0)
