"""Plain-assert checks for the overnight farm template: python3 tests/test_farm_night_template.py"""
import logging
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from core.extractors import Extractor  # noqa: E402
from core.filemanager import FileManager  # noqa: E402
from game.attack import AttackManager  # noqa: E402

logging.disable(logging.CRITICAL)
UNITS = ("spear", "sword", "axe", "spy", "light", "heavy", "ram", "catapult", "knight")
NIGHT = {"enabled": True, "start": 22, "end": 7, "minimal": {"light": 5, "spy": 1}, "wait_factor": 3}


def page(a, b):
    html = ""
    for tid, units in ((153, a), (530, b)):
        html += f'<input type="hidden" name="template[{tid}][id]" value="{tid}" />'
        for u in UNITS:
            html += f'<input type="text" name="{u}[{tid}]" value="{units.get(u, 0)}" />'
    return html


class Wrapper:
    last_h = "abc"

    def __init__(self):
        self.posts = []

    def post_url(self, url, data, headers=None):
        self.posts.append((url, data))
        return True


def manager(b):
    FileManager.set_data_dir(tempfile.mkdtemp(prefix="twb-night-test-"))
    FileManager.create_directories(["cache"])
    am = AttackManager.__new__(AttackManager)
    am.logger = logging.getLogger("Farm")
    am.wrapper = Wrapper()
    am.village_id = "2589"
    am.template_id_minimal = 530
    am.template_minimal_troops = {"light": 1, "spy": 1}
    am.night_farm = dict(NIGHT)
    load(am, b)
    return am


def load(am, b):
    am._farm_page = page({"spy": 1}, b)
    am._template_units = Extractor.farm_assistant_templates(am._farm_page)


def at(hour):
    return time.mktime((2026, 11, 30, hour, 15, 0, 0, 0, -1))


def test_the_window_wraps_past_midnight():
    am = manager({"light": 1, "spy": 1})
    assert am.in_night_window(at(23)) and am.in_night_window(at(3))
    assert not am.in_night_window(at(7)) and not am.in_night_window(at(21))


def test_night_sets_b_and_keeps_the_day_set():
    am = manager({"light": 1, "spy": 1})
    assert am.apply_night_template(at(23)) is True
    url, data = am.wrapper.posts[0]
    assert "action=edit_all" in url and "h=abc" in url
    assert data["light[530]"] == "5" and data["spy[530]"] == "1"
    assert data["spy[153]"] == "1" and data["light[153]"] == "0"
    assert data["template[153][id]"] == "153" and data["template[530][new]"] == "0"
    assert am.template_minimal_troops == {"light": 5, "spy": 1}
    assert FileManager.load_json_file("cache/farm_day_template.json")["units"] == {"light": 1, "spy": 1}


def test_nothing_is_posted_once_the_night_set_is_on():
    am = manager({"light": 5, "spy": 1})
    assert am.apply_night_template(at(2)) is False
    assert am.wrapper.posts == [] and am._night_active


def test_morning_brings_the_day_set_back():
    am = manager({"light": 1, "spy": 1})
    am.apply_night_template(at(23))
    load(am, {"light": 5, "spy": 1})
    assert am.apply_night_template(at(8)) is True
    assert am.wrapper.posts[-1][1]["light[530]"] == "1"
    assert not am._night_active
    assert not FileManager.load_json_file("cache/farm_day_template.json")


def test_day_without_a_saved_set_leaves_b_alone():
    am = manager({"light": 3, "spy": 1})
    assert am.apply_night_template(at(12)) is False
    assert am.wrapper.posts == []


def test_troops_that_are_not_json_switch_it_off():
    am = manager({"light": 1, "spy": 1})
    am.night_farm = dict(NIGHT, minimal="3 light")
    assert am.apply_night_template(at(23)) is False and am.wrapper.posts == []


def test_off_does_nothing():
    am = manager({"light": 1, "spy": 1})
    am.night_farm = None
    assert am.apply_night_template(at(23)) is False and am.wrapper.posts == []


def test_farms_wait_longer_at_night():
    import game.attack as attack
    am = manager({"light": 5, "spy": 1})
    am.farm_default_wait, am.farm_high_prio_wait, am.scout_wait = 1000, 500, 2000
    am.repman = None
    sent = int(time.time()) - 2000
    orig = attack.AttackCache.get_cache
    attack.AttackCache.get_cache = staticmethod(lambda vid: {"kind": "minimal", "last_attack": sent})
    try:
        am._night_active = False
        assert am.due_for_attack("7")
        am._night_active = True
        assert not am.due_for_attack("7")
    finally:
        attack.AttackCache.get_cache = orig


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
