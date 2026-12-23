"""Runs the real TWB.run() loop with everything around it faked.

No request leaves the machine: the wrapper hands out canned pages, the threads
never start, sleeping is instant and all files live in a temporary folder.
"""
import json
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import twb  # noqa: E402
from core.filemanager import FileManager  # noqa: E402


class Page:
    def __init__(self, text, status_code=200, url="https://test.invalid/game.php"):
        self.text, self.status_code, self.url = text, status_code, url


def game_data(village_id="1"):
    """The part of a page that says 'logged in, looking at this village'."""
    return ('<script>TribalWars.updateGameData({"player":{"id":1},'
            '"village":{"id":%s,"name":"v%s"}});</script>' % (village_id, village_id))


def row(village_id, farm="10/240"):
    return ('<tr><td><span data-id="%s">v%s (5%s|500) K55</span></td><td>100</td>'
            '<td>1</td><td>2</td><td>3</td><td>1000</td><td>%s</td></tr>'
            % (village_id, village_id, str(village_id).zfill(2), farm))


def overview(*rows):
    return Page(game_data() + '<table id="combined_table">%s</table>' % "".join(rows))


class Wrapper:
    """Answers the overview from a list (the last one repeats); a village's own
    page from `village_pages`."""
    CAPTCHA_BLOCK_FILE = "cache/captcha_block.json"

    def __init__(self, overviews=(), village_pages=None):
        self.overviews = list(overviews)
        self.village_pages = village_pages or {}
        self.urls, self.reauths = [], 0
        self.reauth_result = False
        self.headers, self.last_h, self.reporter = {}, "h", mock.Mock()

    def __call__(self, *args, **kwargs):   # stands in for the WebWrapper class
        return self

    def start(self):
        return True

    def reauth(self):
        self.reauths += 1
        return self.reauth_result

    def get_url(self, url, headers=None):
        self.urls.append(url)
        if "screen=overview_villages" in url:
            return self.overviews.pop(0) if len(self.overviews) > 1 else self.overviews[0]
        village_id = url.split("village=")[1].split("&")[0]
        return self.village_pages.get(village_id)


class FakeVillage:
    """A village whose run() is recorded, and raises when told to."""
    failing = {}
    ran = []

    def __init__(self, wrapper=None, village_id=None):
        self.village_id, self.rep_man, self.def_man = village_id, None, None
        self.village_set_name, self.troop_reserve = None, {}

    def get_config(self, section, parameter, default=None):
        return default

    def run(self, config=None):
        FakeVillage.ran.append(self.village_id)
        if self.village_id in FakeVillage.failing:
            raise FakeVillage.failing[self.village_id]


def make_bot(monkeypatch, tmp_path, wrapper, villages=("1", "2"), cycles=1):
    """A TWB ready to run(), stopping by itself after `cycles` full cycles."""
    monkeypatch.setattr(FileManager, "_data_dir", str(tmp_path))
    FileManager.create_directories(["cache/managed"])
    config = {
        "build": {"version": "test"},
        "server": {"server": "xx1", "endpoint": "https://test.invalid/game.php"},
        "bot": {"user_agent": "test", "active_delay": 600, "inactive_delay": 600,
                "inactive_still_active": True, "active_hours": "0-23",
                "add_new_villages": False},
        "reporting": {"enabled": False, "connection_string": None},
        "world": {"flags_enabled": False, "knight_enabled": False,
                  "boosters_enabled": False, "quests_enabled": False},
        "farms": {"farm": True},
        "villages": {v: {"managed": True, "building": "tpl_%s" % v} for v in villages},
    }
    (tmp_path / "config.json").write_text(json.dumps(config))
    for v in villages:
        (tmp_path / "cache" / "managed" / ("%s.json" % v)).write_text("{}")

    FakeVillage.failing, FakeVillage.ran = {}, []
    sent = []
    monkeypatch.setattr(twb.Notification, "send",
                        lambda message, category=None: sent.append(message))
    monkeypatch.setattr(twb.InstanceLock, "acquire", lambda *a, **k: None)
    monkeypatch.setattr(twb, "WebWrapper", wrapper)
    monkeypatch.setattr(twb, "Village", FakeVillage)
    monkeypatch.setattr(twb.threading, "Thread", mock.Mock())
    for name in ("events", "reportanalysis", "accountmanager", "flags", "markings",
                 "ReportManager", "VillageManager", "cap_redirected_output"):
        monkeypatch.setattr(twb, name, mock.Mock())
    sleeps = []
    monkeypatch.setattr(twb.time, "sleep", sleeps.append)

    # config() merges with the real example file; the plain file is enough here.
    monkeypatch.setattr(twb.TWB, "config",
                        lambda self: json.loads((tmp_path / "config.json").read_text()))
    bot = twb.TWB()
    bot.sent, bot.sleeps, bot.cycles = sent, sleeps, 0
    for name in ("update_troop_movements", "update_troop_templates",
                 "check_server_clock", "run_noble_barbs", "run_player_farms"):
        monkeypatch.setattr(bot, name, lambda *a, **k: None)
    monkeypatch.setattr(bot, "noble_escort_reserve", lambda config: {})
    monkeypatch.setattr(bot, "internet_online", lambda: True)
    monkeypatch.setattr(bot, "in_quiet_hours", lambda config=None: False)

    def idle(seconds):
        bot.cycles += 1
        if bot.cycles >= cycles:
            bot.should_run = False
    monkeypatch.setattr(bot, "idle", idle)
    return bot
