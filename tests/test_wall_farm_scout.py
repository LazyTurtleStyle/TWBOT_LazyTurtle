"""Plain-assert checks for scouting wall barbs for a C farm: python3 tests/test_wall_farm_scout.py"""
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from game.attack import AttackManager  # noqa: E402

logging.disable(logging.CRITICAL)
HOUR = 3600


class Reports:
    def __init__(self, age, wall, resources):
        self.age, self.wall, self.resources = age, wall, resources

    def latest_for(self, vid, report_type=None):
        return "r1", {"buildings": {"wall": self.wall}, "resources": self.resources}, self.age

    def safe_to_engage(self, vid):
        return 1


def route(age, wall, max_wall=2, resources=None, refuse=None):
    am = AttackManager.__new__(AttackManager)
    am.logger = logging.getLogger("Attacks")
    am.repman = Reports(age, wall, {"wood": "900"} if resources is None else resources)
    am.farm_icons = {}
    am._template_units = {}
    am.template_id_scout, am.template_id_minimal = 10, 11
    am.template_minimal_troops = {"light": 1, "spy": 1}
    am.stale_report_minimal = True
    am.wall_farm_max_wall = max_wall
    am.due_for_attack = lambda vid: True
    sent = []

    def send(vid, kind, report_id=None):
        sent.append(kind)
        return "invalid" if kind == refuse else True
    am._send = send
    am.send_farm(({"id": "5"}, 0))
    return sent if refuse else (sent[0] if sent else None)


def test_a_wall_barb_is_scouted_once_the_report_is_old():
    assert route(8 * HOUR, wall=1) == "scout"
    assert route(30 * HOUR, wall=2) == "scout"


def test_a_wall_too_high_is_left_alone():
    assert route(8 * HOUR, wall=5) is None


def test_off_by_default():
    assert route(8 * HOUR, wall=1, max_wall=0) is None


def test_an_emptied_barb_gets_b_instead_of_an_invalid_c():
    assert route(1 * HOUR, wall=0) == "report"
    assert route(1 * HOUR, wall=0, resources={}) == "minimal"
    assert route(1 * HOUR, wall=0, resources={"wood": "0", "stone": "0", "iron": "0"}) == "minimal"


def test_an_invalid_c_falls_back_to_b_or_a_wall_scout():
    assert route(1 * HOUR, wall=0, refuse="report") == ["report", "minimal"]
    assert route(1 * HOUR, wall=1, refuse="report") == ["report", "scout"]


def test_invalid_report_refusals_are_told_apart():
    assert AttackManager._invalid_report({"error": ["ongeldige bericht"]})
    assert not AttackManager._invalid_report({"error": ["Niet genoeg eenheden beschikbaar"]})


def test_a_newer_report_sends_b_without_trying_c():
    am = AttackManager.__new__(AttackManager)
    am.repman = Reports(HOUR, 0, {"wood": "900"})
    am.repman.latest_for = lambda vid, report_type=None: (
        ("r1", {"buildings": {"wall": 0}, "resources": {"wood": "900"}}, HOUR)
        if report_type == "scout" else ("r2", {}, 60))
    assert not am._report_is_latest("5", "r1")
    assert am._report_is_latest("5", "r2")


def test_no_wall_still_gets_the_b_farm():
    assert route(8 * HOUR, wall=0) == "minimal"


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
