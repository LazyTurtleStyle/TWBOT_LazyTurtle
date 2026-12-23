"""The web dashboard on a made-up world: what it saves, what it shows, and what
it leaves alone. Nothing here talks to the game."""
import json
import os
import sys
import time

import flask
import pytest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webmanager"))

from webmanager import utils  # noqa: E402
from webmanager.utils import (BotManager, BuildingTemplateManager,  # noqa: E402
                              DataReader)

BROWSER = {"User-Agent": "Mozilla/5.0"}
SAME = dict(BROWSER, Referer="http://localhost/config")


def load_server():
    """server.py starts serving as soon as it is imported; not here."""
    run, argv = flask.Flask.run, sys.argv
    flask.Flask.run, sys.argv = (lambda *a, **k: None), ["server.py"]
    try:
        from webmanager import server
    finally:
        flask.Flask.run, sys.argv = run, argv
    return server


server = load_server()


class World:
    def __init__(self, path):
        self.path = path
        self.web = server.app.test_client()

    def config(self):
        return json.loads((self.path / "config.json").read_text())

    def write(self, name, data):
        path = self.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        return path

    def get(self, url, headers=SAME, **query):
        return self.web.get(url, query_string=query or None, headers=headers)

    def save(self, parameter, value, **more):
        return self.get("/app/config/set", parameter=parameter, value=value, **more)


@pytest.fixture
def world(monkeypatch, tmp_path):
    monkeypatch.setattr(DataReader, "data_path",
                        staticmethod(lambda *parts: os.path.join(str(tmp_path), *parts)))
    monkeypatch.setattr(DataReader, "_grab_memo", {})
    monkeypatch.setattr(server.bm, "is_running", lambda world=None: False)
    w = World(tmp_path)
    with open(os.path.join(ROOT, "config.example.json")) as handle:
        config = json.load(handle)
    config["villages"] = {"1": dict(config["village_template"])}
    w.write("config.json", config)
    w.write("cache/managed/1.json", {"name": "One", "public": {"location": [500, 500], "owner": "7"}})
    w.write("cache/villages/1.json", {"name": "One", "location": [500, 500], "owner": "7",
                                      "tribe": "3", "points": 100})
    return w


PAGES = ["/", "/logs", "/villages", "/village?id=1", "/village?id=9", "/village", "/attacks",
         "/defense", "/farms", "/map", "/market", "/balancer", "/account_manager", "/flags",
         "/events", "/minting", "/building", "/building?t=basic.txt", "/recruitment",
         "/recruitment?t=basic.txt", "/report_analysis", "/settings", "/session"]


@pytest.mark.parametrize("page", PAGES)
def test_pages_open_with_and_without_a_configured_world(world, page):
    assert world.get(page).status_code == 200
    (world.path / "config.json").unlink()
    assert world.get(page).status_code == 200


# -- settings are saved as what they are ----------------------------------------

@pytest.mark.parametrize("parameter,typed,saved", [
    ("farms.minimal_loss_tolerance", "0.4", 0.4),
    ("bot.active_delay", "250", 250),
    ("farms.farm", "true", True),
    ("notifications.label", "120", "120"),          # digits, but still a text
    ("report_analysis.note_prefix", "true", "true"),
    ("bot.active_hours", "5-23:30", "5-23:30"),
    ("farms.template_id_scout", "", None),
    ("farms.template_id_scout", "153", 153),
    ("farms.forced_peace_times", "", []),
    ("farms.forced_peace_times",
     '[{"start": "24.12.26 00:00:00", "end": "26.12.26 00:00:00"}]',
     [{"start": "24.12.26 00:00:00", "end": "26.12.26 00:00:00"}]),
    ("village_template.gather_exclude_units", "light, heavy", ["light", "heavy"]),
    ("village_template.additional_farms", "[12, 34]", ["12", "34"]),
    ("village_template.building", "false", False),
    ("farms.night_farm.minimal", "{'light': 3}", {"light": 3}),
    ("farms.mass_scavenge.options", "[1, 2]", [1, 2]),
])
def test_a_setting_keeps_its_type(world, parameter, typed, saved):
    assert world.save(parameter, typed).status_code == 200
    node = world.config()
    for step in parameter.split("."):
        node = node[step]
    assert node == saved and type(node) is type(saved)


@pytest.mark.parametrize("parameter,typed", [
    ("bot.active_delay", "NaN"), ("bot.active_delay", ""), ("bot.active_delay", "soon"),
    ("bot.active_delay", "1e999"), ("bot.active_delay", "true"),
    ("farms.template_id_scout", "NaN"),
    ("farms.farm", "maybe"),
    ("bot.active_hours", "8"), ("bot.active_hours", ""),
    ("farms.forced_peace_times", "christmas"),
    ("farms.forced_peace_times", '[{"start": "24-12"}]'),
    ("farms.night_farm.minimal", "lots"),
    ("farms.mass_scavenge", "7"),
])
def test_a_value_the_bot_cannot_use_is_refused(world, parameter, typed):
    before = world.config()
    answer = world.save(parameter, typed)
    assert answer.status_code == 400
    assert answer.get_json()["error"]
    assert world.config() == before


def test_village_and_account_wide_settings_are_checked_too(world):
    assert world.save("village.gather_selection", "NaN", village_id="1").status_code == 400
    assert world.get("/app/scavenge/set", parameter="gather_selection", value="").status_code == 400
    assert world.save("village.gather_selection", "2", village_id="1").status_code == 200
    assert world.config()["villages"]["1"]["gather_selection"] == 2


def test_saving_for_a_village_without_settings_says_so(world):
    answer = world.save("village.gather_selection", "2", village_id="9")
    assert answer.status_code == 400 and "9" in answer.get_json()["error"]
    assert "9" not in world.config()["villages"]


# -- names from the game are text, never markup ---------------------------------

EVIL = '</script><b id="evil">"\'>'


def test_a_village_name_cannot_break_out_of_the_map(world):
    world.write("cache/villages/2.json", {"name": EVIL, "location": [501, 500], "owner": "8",
                                          "tribe": "0", "points": 1})
    page = world.get("/map").get_data(as_text=True)
    assert EVIL not in page and "</script><b" not in page


def test_a_setting_with_a_quote_is_shown_whole(world):
    config = world.config()
    config["notifications"]["label"] = 'my "bot" <b>'
    world.write("config.json", config)
    page = world.get("/settings").get_data(as_text=True)
    assert 'my &#34;bot&#34; &lt;b&gt;' in page


def test_the_village_id_in_the_address_is_not_markup(world):
    page = world.get("/village", id='1"><script>x()</script>').get_data(as_text=True)
    assert "<script>x()" not in page


# -- the bot's files ------------------------------------------------------------

def test_a_file_the_bot_is_still_writing_is_left_alone(world):
    path = world.write("cache/managed/2.json", '{"name": "Tw')
    assert set(DataReader.cache_grab("managed")) == {"1"}
    assert path.exists()
    path.write_text('{"name": "Two"}')
    assert set(DataReader.cache_grab("managed")) == {"1", "2"}


def test_a_village_stays_on_the_page_while_its_file_is_rewritten(world):
    path = world.write("cache/managed/2.json", {"name": "Two"})
    os.utime(path, (time.time() - 60,) * 2)
    DataReader.cache_grab("managed")
    path.write_text('{"name": "Tw')
    assert DataReader.cache_grab("managed")["2"] == {"name": "Two"}


def test_a_file_that_stays_broken_does_not_cost_a_full_read_each_time(world, monkeypatch):
    path = world.write("cache/managed/2.json", "{")
    for name in ("1", "2"):
        os.utime(world.path / "cache/managed" / (name + ".json"), (time.time() - 60,) * 2)
    DataReader.cache_grab("managed")
    monkeypatch.setattr(utils.json, "load", lambda *a, **k: pytest.fail("read again"))
    assert set(DataReader.cache_grab("managed")) == {"1"}
    assert path.exists()


def test_a_file_that_vanishes_while_reading_is_skipped(world, monkeypatch):
    real = os.listdir
    monkeypatch.setattr(utils.os, "listdir", lambda p: real(p) + ["gone.json"])
    assert set(DataReader.cache_grab("managed")) == {"1"}


def test_the_session_is_never_half_written(world, monkeypatch):
    world.write("cache/session.json", {"endpoint": "https://xx1.example/game.php", "server": "xx1",
                                       "cookies": {"sid": "old"}})

    def broken(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(json, "dump", broken)
    with pytest.raises(OSError):
        DataReader.session_set("sid=new")
    monkeypatch.undo()
    saved = json.loads((world.path / "cache/session.json").read_text())
    assert saved["cookies"] == {"sid": "old"}


def test_a_broken_session_file_does_not_take_the_overview_down(world):
    world.write("cache/session.json", '{"cook')
    assert world.get("/").status_code == 200


def test_a_bad_line_in_a_building_template_is_skipped():
    rows = BuildingTemplateManager.template_to_dict(["main:3", "wood:x", "a:b:c", "# note", "farm:2"])
    assert [(r["building"], r["to"]) for r in rows] == [("main", 3), ("farm", 2)]


@pytest.mark.parametrize("n", ["abc", "-5", "0", "", "99999"])
def test_the_log_page_survives_any_line_count(world, n):
    assert world.get("/bot/log", n=n).status_code == 200


# -- only the dashboard itself changes things -------------------------------------

CHANGE = "/app/config/set?parameter=bot.active_delay&value=999"


@pytest.mark.parametrize("url", [CHANGE, "/bot/stop", "/bot/start", "/app/quick/set?key=farm&value=false",
                                 "/app/noble/remove?id=1"])
@pytest.mark.parametrize("headers", [
    dict(BROWSER, Referer="https://evil.example/page"),
    dict(BROWSER, Origin="https://evil.example"),
    dict(BROWSER, Origin="null"),
    BROWSER,                                        # an https page sends no referer
])
def test_another_website_cannot_change_anything(world, monkeypatch, url, headers):
    for name in ("start", "stop"):
        monkeypatch.setattr(server.bm, name, lambda world=None: pytest.fail("reached the bot"))
    before = world.config()
    assert world.get(url, headers=headers).status_code == 403
    assert world.config() == before


def test_another_website_cannot_post_either(world):
    answer = world.web.post("/app/session/set", data={"session": "sid=theirs"},
                            headers=dict(BROWSER, Origin="https://evil.example"))
    assert answer.status_code == 403
    assert not (world.path / "cache/session.json").exists()


@pytest.mark.parametrize("headers", [
    SAME, dict(BROWSER, Origin="http://localhost"),
    {"User-Agent": "curl/8"},                       # scripts on the machine
    dict(BROWSER, Origin="http://panel.home", **{"X-Forwarded-Host": "panel.home"}),
])
def test_the_dashboard_and_scripts_still_can(world, headers):
    assert world.get(CHANGE, headers=headers).status_code == 200
    assert world.config()["bot"]["active_delay"] == 999


@pytest.mark.parametrize("origin", ["chrome-extension://abc", "moz-extension://abc"])
def test_the_browser_extension_can_still_hand_over_a_session(world, origin):
    answer = world.web.post("/app/session/set", data={"session": "sid=mine"},
                            headers=dict(BROWSER, Origin=origin))
    assert answer.get_json() == {"ok": True}
    assert world.get("/app/tw-cookies-export", headers=BROWSER).status_code == 200


# -- start and stop ---------------------------------------------------------------

def test_a_recycled_process_id_is_not_taken_for_the_bot(monkeypatch):
    """The bot is gone and the system gave its number to something else."""
    manager = BotManager()
    manager._pids[""] = os.getpid()
    monkeypatch.setattr(BotManager, "find_bot_pid", staticmethod(lambda world=None: None))
    monkeypatch.setattr(utils.os, "kill", lambda *a: pytest.fail("killed a stranger"))
    manager.stop()
    assert manager.is_running() is False


# -- player farms ------------------------------------------------------------------

TERMS = {"units": {"light": "100", "spy": 5, "axe": 0}, "interval_min": "120", "full_interval_min": "60",
         "stop_on": "loss"}


def post_farm(world, action, **more):
    return world.web.post("/app/playerfarm/" + action, json=dict(TERMS, **more), headers=SAME).get_json()


def test_a_player_farm_can_be_added_and_changed(world):
    world.write("cache/villages/2.json", {"id": "2", "name": "Quiet", "location": [505, 500], "owner": "8",
                                          "tribe": "0", "points": 1})
    where = {"target_x": "505", "target_y": "500", "source_id": "1"}
    entry = post_farm(world, "add", **where)["entry"]
    assert entry["units"] == {"light": 100, "spy": 5} and entry["stop_on"] == "loss"
    assert (entry["interval_min"], entry["full_interval_min"]) == (120, 60)
    page = world.get("/farms").get_data(as_text=True)
    assert "60 min after a full haul" in page and "stops on orange or red" in page
    changed = post_farm(world, "change", id=entry["id"], full_interval_min="", stop_on="red")["entry"]
    assert changed["full_interval_min"] is None and changed["stop_on"] == "red"
    assert changed["target_id"] == "2"
    assert "not on the list" in post_farm(world, "change", id="nope")["error"]
    for wrong in ({"full_interval_min": "120"}, {"interval_min": "soon"}, {"stop_on": "blue"}, {"units": {}}):
        assert post_farm(world, "change", **dict({"id": entry["id"]}, **wrong))["ok"] is False


def test_a_player_farm_from_before_the_rules_is_shown(world):
    world.write("cache/player_farms.json", {"commands": [{
        "id": "old", "status": "active", "target_id": "2", "target_name": "Old", "target_x": 1, "target_y": 1,
        "source_id": "1", "source_name": "One", "units": {"light": 35}, "interval_min": 60,
        "totals": {"sends": 0, "loot": 0, "loss_cost": 0}}]})
    page = world.get("/farms").get_data(as_text=True)
    assert "every 60 min" in page and "stops on red or not worth it" in page
