"""A server that cannot be reached says nothing about the session: it is tried
again at startup (bug 4) and not overwritten by a failed re-login (bug 5)."""
import json

import pytest
import requests

from core import request
from core.filemanager import FileManager
from core.request import WebWrapper

GAME = "https://test.invalid/game.php?screen=overview"
LOGIN = "https://www.invalid/login"


def page(url=GAME, status=200):
    res = requests.Response()
    res.url, res.status_code, res._content = url, status, b"<html></html>"
    return res


class StillWaiting(Exception):
    """The bot slept more often than the test lets it."""


class World:
    def __init__(self, monkeypatch, tmp_path, answers=(), good=None):
        """`answers`: one page or exception per GET. After that, or without
        any: logged in when the jar holds the cookie sid=`good`."""
        monkeypatch.setattr(FileManager, "_data_dir", str(tmp_path))
        (tmp_path / "cache").mkdir()
        self.cache, self.answers, self.good = tmp_path / "cache", list(answers), good
        self.tried, self.on_sleep, self.sleeps = [], {}, 0
        monkeypatch.setattr(request.time, "sleep", self.sleep)
        monkeypatch.setattr(request.Notification, "send", lambda *a, **k: None)
        self.wrapper = WebWrapper("https://test.invalid/game.php", server="xx1",
                                  endpoint="https://test.invalid/game.php")
        self.wrapper.priority_mode = True   # no delay before each request
        self.wrapper.web.get = self.get

    def sleep(self, _seconds):
        self.sleeps += 1
        self.on_sleep.get(self.sleeps, lambda: None)()
        if self.sleeps > 30:
            raise StillWaiting

    def get(self, url, headers=None, timeout=None):
        sid = [c.value for c in self.wrapper.web.cookies if c.name == "sid"]
        self.tried.append(sid[0] if sid else None)
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, Exception):
            raise answer
        if answer is not None:
            return answer
        return page(GAME if self.good in sid else LOGIN)

    def session(self, sid):
        (self.cache / "session.json").write_text(json.dumps({"cookies": {"sid": sid}}))

    def saved(self):
        return json.loads((self.cache / "session.json").read_text())["cookies"]["sid"]

    def paste(self, sid):
        (self.cache / "cookies.txt").write_text("sid=%s" % sid)


DOWN = requests.ConnectionError("no route")


@pytest.mark.parametrize("hiccup", [DOWN, page(status=503)])
def test_a_saved_session_is_tried_again_after_a_hiccup(monkeypatch, tmp_path, hiccup):
    world = World(monkeypatch, tmp_path, [hiccup, hiccup], good="good")
    world.session("good")
    assert world.wrapper.start() is True
    assert world.tried == ["good"] * 3 and world.sleeps == 2
    assert world.saved() == "good"


def test_cookies_txt_is_tried_again_after_a_hiccup(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path, [DOWN], good="good")
    world.paste("good")
    assert world.wrapper.start() is True
    assert world.tried == ["good", "good"]


def test_rejected_cookies_are_not_tried_over_and_over(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path, good="other")
    world.session("old")
    world.paste("stale")
    with pytest.raises(StillWaiting):
        world.wrapper.start()
    assert world.tried == ["old", "stale"]


def test_only_the_unreachable_one_is_tried_again(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path, [page(LOGIN), DOWN, DOWN], good="good")
    world.session("old")
    world.paste("good")
    assert world.wrapper.start() is True
    assert world.tried == ["old", "good", "good", "good"]


def test_a_paste_during_a_hiccup_is_tried_again(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path, [page(LOGIN), DOWN], good="good")
    world.session("old")
    world.on_sleep = {2: lambda: world.paste("good")}
    assert world.wrapper.start() is True
    assert world.tried == ["old", "good", "good"]


# -- re-login ------------------------------------------------------------------

def running(world):
    """A wrapper halfway a healthy run on the session 'good'."""
    world.session("good")
    assert world.wrapper.start() is True
    jar = world.wrapper.web.cookies
    jar.clear()
    jar.set("sid", "good", domain="test.invalid", path="/game")
    world.wrapper.persist_session()
    return jar


@pytest.mark.parametrize("answer", [page(status=503), page(LOGIN), DOWN])
def test_a_failed_relogin_keeps_the_good_session(monkeypatch, tmp_path, answer):
    world = World(monkeypatch, tmp_path, good="good")
    jar = running(world)
    before = world.wrapper._last_persisted_cookies
    world.paste("stale")
    world.answers = [answer]
    assert world.wrapper.reauth() is False
    assert world.wrapper._last_persisted_cookies == before
    world.wrapper.get_url("game.php?screen=overview")
    assert world.tried[-2:] == ["stale", "good"]
    assert world.saved() == "good"
    assert [(c.name, c.value, c.domain, c.path) for c in jar] == [
        ("sid", "good", "test.invalid", "/game")]


def test_a_relogin_that_works_is_saved(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path, good="good")
    running(world)
    world.good = "fresh"
    world.paste("fresh")
    assert world.wrapper.reauth() is True
    assert world.saved() == "fresh"
