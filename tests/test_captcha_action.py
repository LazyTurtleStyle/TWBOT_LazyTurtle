"""An action that ran into a captcha did not happen: it is reported as failed,
so the next cycle tries it again."""
import logging
import time
from unittest import mock

import pytest
import requests

from core import request
from core.filemanager import FileManager
from core.request import WebWrapper
from game.attack import AttackManager
from game.buildingmanager import BuildingManager
from game import resources
from game.resources import ResourceManager
from game.troopmanager import TroopManager

BLOCKED = '<body data-bot-protect="forced"></body>'
FINE = "<html>an ordinary page</html>"


def page(text):
    res = requests.Response()
    res.status_code, res.url, res._content = 200, "https://test.invalid/game.php", text.encode()
    return res


@pytest.fixture
def wrapper(monkeypatch, tmp_path):
    """The real wrapper; `answers` are what the game says, one per request."""
    monkeypatch.setattr(FileManager, "_data_dir", str(tmp_path))
    (tmp_path / "cache").mkdir()
    monkeypatch.setattr(request.time, "sleep", lambda s: None)
    monkeypatch.setattr(request.Notification, "send", lambda *a, **k: None)
    monkeypatch.setattr(WebWrapper, "_track_write", classmethod(lambda cls, row: None))
    w = WebWrapper("https://test.invalid/", endpoint="https://test.invalid/game.php")
    w.priority_mode, w.answers, w.asked = True, [], []

    def answer(url=None, **kwargs):
        w.asked.append(url)
        return page(w.answers.pop(0))
    w.web.get = w.web.post = answer
    return w


def test_a_post_that_hit_a_captcha_failed(wrapper):
    wrapper.answers = [BLOCKED, BLOCKED, FINE]
    assert wrapper.post_url("game.php?screen=x", data={}) is None
    assert wrapper.answers == []            # it did wait for the solve
    wrapper.answers = [BLOCKED, FINE]
    assert wrapper.get_api_action("1", "farm", data={"target": 2}) is None


def test_a_page_read_through_a_captcha_is_still_returned(wrapper):
    wrapper.answers = [BLOCKED, FINE]
    assert wrapper.get_url("game.php?screen=overview").text == FINE


def test_without_a_captcha_nothing_changes(wrapper):
    wrapper.answers = [FINE, '{"response": 1}', FINE]
    assert wrapper.post_url("game.php?screen=x", data={}).text == FINE
    assert wrapper.get_api_action("1", "farm") == {"response": 1}
    assert wrapper.get_url("game.php?screen=main", action=True).text == FINE


def test_a_background_wrapper_does_not_wait(wrapper):
    wrapper.block_on_captcha = False
    wrapper.answers = [BLOCKED]
    assert wrapper.post_url("game.php?screen=x", data={}).text == BLOCKED


# -- building --------------------------------------------------------------------

def builder(wrapper):
    bm = BuildingManager(wrapper, "1")
    bm.logger = logging.getLogger("Builder")
    bm.resman = mock.Mock(storage=10000, requested={})
    bm.resman.in_need_of.return_value = False
    bm.levels, bm.queue, bm.waits = {"wood": 5}, ["wood:7"], []
    bm.game_state = {"village": {"wood": 999, "stone": 999, "iron": 999,
                                 "pop": 1, "pop_max": 99}}
    bm.costs = {"wood": {"wood": 1, "stone": 1, "iron": 1, "pop": 1, "can_build": True,
                         "build_time": 600, "build_link": "game.php?action=upgrade_building"}}
    return bm


@pytest.mark.parametrize("three_minutes", [False, True])
def test_a_build_that_hit_a_captcha_is_not_counted(wrapper, three_minutes):
    bm = builder(wrapper)
    bm.can_build_three_min = three_minutes
    wrapper.answers = [BLOCKED, FINE]
    assert not bm.get_next_building_action()
    assert bm.levels == {"wood": 5} and bm.waits == [] and bm.queue == ["wood:7"]
    # The next cycle can simply build it.
    wrapper.answers = [FINE]
    with mock.patch.object(bm, "create_update_links"), \
            mock.patch.object(bm, "complete_actions", return_value=False):
        assert bm.get_next_building_action() is True
    assert bm.levels == {"wood": 6} and len(bm.waits) == 1


def test_a_failed_build_leaves_the_job_already_running(wrapper):
    bm = builder(wrapper)
    running = time.time() + 300
    bm.waits = [running]
    wrapper.answers = [BLOCKED, FINE]
    assert not bm.get_next_building_action()
    assert bm.waits == [running]


# -- the others -------------------------------------------------------------------

def test_a_recruitment_that_hit_a_captcha_is_not_counted(wrapper):
    tm = TroopManager(wrapper, "1")
    tm.logger, tm.resman = logging.getLogger("Recruit"), mock.Mock(requested={})
    tm.wait_for = {"1": {"barracks": 0}}
    tm.game_data = {"village": {"wood": 9999, "stone": 9999, "iron": 9999,
                                "pop": 1, "pop_max": 9999}}
    unit = {"wood": 1, "stone": 1, "iron": 1, "pop": 1, "build_time": 10,
            "requirements_met": True}
    wrapper.answers = [FINE, BLOCKED, FINE]
    with mock.patch("game.troopmanager.Extractor") as extractor:
        extractor.active_recruit_queue.return_value = []
        extractor.recruit_data.return_value = {"spear": unit}
        extractor.game_state.return_value = tm.game_data
        assert not tm.recruit("spear", 5)
    assert wrapper.answers == []
    assert tm.wait_for["1"]["barracks"] == 0


def test_a_farm_that_hit_a_captcha_is_not_marked_as_farmed(wrapper):
    am = AttackManager(wrapper, "1")
    am.logger = logging.getLogger("Attacks")
    am.attacked = mock.Mock()
    am._out_of_troops = lambda kind: False
    am._exhausted_kinds, am._kind_refusals, am._units_home = set(), {}, None
    wrapper.answers = [BLOCKED, FINE]
    assert not am._send("2", "minimal")
    assert not am.attacked.called


def test_an_attack_whose_confirm_page_failed_is_not_sent(wrapper):
    am = AttackManager(wrapper, "1")
    am.logger, am.map = logging.getLogger("Attacks"), mock.Mock(map_pos={"2": (5, 5)})
    wrapper.answers = [FINE, BLOCKED, FINE]
    assert am.attack("2", troops={"light": 1}) is False
    assert wrapper.answers == []


@pytest.mark.parametrize("options", [
    {"advanced_gather": True}, {"advanced_gather": False},
    {"advanced_gather": False, "consolidate": 7200}])
def test_a_scavenge_run_that_hit_a_captcha_is_not_logged(monkeypatch, wrapper, options):
    from game import troopmanager
    logged = []
    monkeypatch.setattr(troopmanager, "log_scavenge_run",
                        lambda village, haul: logged.append(haul))
    tm = TroopManager(wrapper, "1")
    tm.logger, tm.can_gather, tm.last_gather = logging.getLogger("Recruit"), True, 0
    tm.total_troops = {"spear": "500"}
    monkeypatch.setattr(troopmanager.Extractor, "units_in_village",
                        staticmethod(lambda res: [("spear", "500")]))
    free = {"is_locked": False, "scavenging_squad": None}
    monkeypatch.setattr(troopmanager.Extractor, "village_data", staticmethod(
        lambda res: {"options": {n: dict(free) for n in "1234"}}))
    # The scavenge page, the troops at home, then the send.
    wrapper.answers = [FINE, FINE, BLOCKED, FINE]
    assert not tm.gather(selection=2, **options)
    assert wrapper.answers == []            # and no second squad was tried
    assert not any(logged) and tm.last_gather == 0


def test_an_offer_whose_removal_hit_a_captcha_is_not_forgotten(monkeypatch, wrapper):
    ledger, saved = {"77": {"village": "1", "created": 0}}, []
    monkeypatch.setattr(resources, "_load_bot_offers", lambda: dict(ledger))
    monkeypatch.setattr(resources, "_save_bot_offers", saved.append)
    rm = ResourceManager(wrapper, "1")
    rm.logger, rm.trade_max_duration = logging.getLogger("Resources"), 1
    offers = 'TribalWars.updateGameData({"player":{"id":1}});<tr data-id="77" x data-village="1">'
    wrapper.answers = [offers, BLOCKED, FINE]
    rm.drop_existing_trades()
    assert wrapper.answers == [] and saved == []
    wrapper.answers = [offers, FINE]
    rm.drop_existing_trades()
    assert saved == [{}]
