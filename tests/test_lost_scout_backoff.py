"""Plain-assert checks for leaving villages alone after a lost scout: python3 tests/test_lost_scout_backoff.py"""
import logging
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from game.attack import AttackManager  # noqa: E402
from game.reports import ReportManager  # noqa: E402

logging.disable(logging.CRITICAL)


def scout(when, lost=1):
    return {"type": "scout", "origin": "1", "dest": "551", "losses": {},
            "extra": {"when": when, "units_sent": {"spy": 1},
                      "units_losses": {"spy": lost} if lost else {}, "resources": {}}}


def reports(*entries):
    rm = ReportManager.__new__(ReportManager)
    rm.last_reports = {str(i): e for i, e in enumerate(entries)}
    return rm


def manager(rm):
    am = AttackManager.__new__(AttackManager)
    am.logger = logging.getLogger("Farm")
    am.repman = rm
    am.lost_scout_retry_hours = 24
    am.sent = []
    am.due_for_attack = lambda vid: True
    am.farm_icons = {}
    am._send = lambda vid, kind, report_id=None: am.sent.append(kind)
    am.report_max_age_hours = 24
    return am


def test_a_dead_scout_is_seen():
    now = int(time.time())
    assert reports(scout(now - 600)).lost_scout_age("551") >= 600
    assert reports(scout(now - 600, lost=0)).lost_scout_age("551") is None


def test_only_the_latest_report_counts():
    now = int(time.time())
    farm = {"type": "attack", "origin": "1", "dest": "551", "losses": {},
            "extra": {"when": now - 60, "loot": {"wood": "5"}}}
    assert reports(scout(now - 3600), farm).lost_scout_age("551") is None


def test_no_new_scout_within_a_day():
    am = manager(reports(scout(int(time.time()) - 3600)))
    am.send_farm(({"id": "551"}, 5))
    assert am.sent == []


def test_scouted_again_after_a_day():
    am = manager(reports(scout(int(time.time()) - 25 * 3600)))
    am.send_farm(({"id": "551"}, 5))
    assert am.sent == ["scout"]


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
