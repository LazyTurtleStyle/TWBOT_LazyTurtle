"""Plain-assert checks for stale_report_minimal routing: python3 tests/test_farm_stale_minimal.py"""
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from game.attack import AttackManager  # noqa: E402

logging.disable(logging.CRITICAL)
HOUR = 3600


class Reports:
    """A report manager holding one scout report for every target."""

    def __init__(self, age, safe=1, wall=0):
        self.age, self.safe, self.wall = age, safe, wall

    def latest_for(self, vid, report_type=None):
        if self.age is None:
            return None, None, None
        return "r1", {"buildings": {"wall": self.wall}, "resources": {"wood": "500"}}, self.age

    def safe_to_engage(self, vid):
        return self.safe


def route(age, safe=1, stale_minimal=True, minimal_troops=None):
    """The kind of send the farm pass picks for one target."""
    am = AttackManager.__new__(AttackManager)
    am.logger = logging.getLogger("Attacks")
    am.repman = Reports(age, safe)
    am.farm_icons = {}
    am._template_units = {}
    am.template_id_scout, am.template_id_minimal = 10, 11
    am.template_minimal_troops = minimal_troops if minimal_troops is not None else {"light": 2, "spy": 1}
    am.stale_report_minimal = stale_minimal
    am.due_for_attack = lambda vid: True
    am.minimal_farm_too_risky = lambda vid, extra: False
    am.report_farm_too_risky = lambda vid, extra: False
    sent = []
    am._send = lambda vid, kind, report_id=None: sent.append(kind)
    am.send_farm(({"id": "5"}, 0))
    return sent[0] if sent else None


def test_never_scouted_targets_are_scouted_first():
    assert route(None) == "scout"


def test_a_stale_safe_target_gets_a_minimal_farm_with_its_spy():
    assert route(30 * HOUR) == "minimal"


def test_stale_targets_are_rescouted_with_the_setting_off():
    assert route(30 * HOUR, stale_minimal=False) == "scout"


def test_stale_without_a_spy_in_b_is_rescouted():
    assert route(30 * HOUR, minimal_troops={"light": 2}) == "scout"


def test_stale_targets_that_showed_defenders_are_skipped():
    assert route(30 * HOUR, safe=0) is None


def test_fresh_reports_still_use_the_report_farm():
    assert route(2 * HOUR) == "report"


def test_middle_aged_reports_still_use_minimal():
    assert route(10 * HOUR) == "minimal"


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
