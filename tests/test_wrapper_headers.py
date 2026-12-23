"""Every wrapper has headers of its own (bug 9)."""
import requests

import twb
from bot_harness import FakeVillage, Wrapper, make_bot, overview, row
from core.request import WebWrapper

CONFIG = {"server": {"endpoint": "https://test.invalid/game.php", "server": "xx1"},
          "bot": {"user_agent": "my browser"}}
BUILT_IN = dict(WebWrapper.headers)


def wrapper():
    return WebWrapper("https://test.invalid/", endpoint="https://test.invalid/game.php")


def page(text="", url="https://test.invalid/game.php"):
    res = requests.Response()
    res.status_code, res.url, res._content = 200, url, text.encode()
    return res


TOKEN = page('<meta content="abc" name="csrf-token">')


def test_a_header_change_stays_in_its_own_wrapper():
    one, two = wrapper(), wrapper()
    one.headers["user-agent"] = "changed"
    one.post_process(TOKEN)
    assert one.headers["x-csrf-token"] == "abc"
    assert two.headers == BUILT_IN and WebWrapper.headers == BUILT_IN
    assert wrapper().headers == BUILT_IN


def test_one_wrapper_does_not_drop_the_token_of_another():
    one, two = wrapper(), wrapper()
    one.post_process(TOKEN)
    two.post_process(page())
    assert one.headers["x-csrf-token"] == "abc" and "x-csrf-token" not in two.headers


def test_a_token_removed_by_another_thread_does_not_lose_the_answer():
    class Racing(dict):
        """Another thread removes the token right after it was seen."""
        def __contains__(self, key):
            return True if key == "x-csrf-token" else super().__contains__(key)

    w = wrapper()
    w.headers, w.priority_mode = Racing(w.headers), True
    answer = page("{}")
    w.web.post = lambda **kwargs: answer
    assert w.post_url("game.php?screen=place", data={}) is answer


def test_a_background_wrapper_still_uses_the_configured_browser():
    poller = twb.TWB()._make_poller_wrapper(CONFIG)
    assert poller.headers["user-agent"] == "my browser"
    assert WebWrapper.headers == BUILT_IN


def started_with(monkeypatch, tmp_path, **attributes):
    """The user agent of the login check, and the one used after it."""
    fake, seen = Wrapper([overview(row("1"), row("2"))]), []
    fake.headers = dict(BUILT_IN)
    fake.start = lambda: seen.append(fake.headers["user-agent"])
    bot = make_bot(monkeypatch, tmp_path, fake)
    for name, value in attributes.items():
        setattr(bot, name, value)
    bot.run()
    assert FakeVillage.ran == ["1", "2"]
    return seen + [fake.headers["user-agent"]]


def test_the_login_check_keeps_the_user_agent_it_has_today(monkeypatch, tmp_path):
    # First start: the built-in one, the configured one right after. A retry
    # after a crash used to find the configured one in the shared headers.
    assert started_with(monkeypatch, tmp_path) == [BUILT_IN["user-agent"], "test"]


def test_the_login_check_of_a_retry_does_too(monkeypatch, tmp_path):
    assert started_with(monkeypatch, tmp_path, is_retry=True) == ["test", "test"]


def test_main_marks_a_retry(monkeypatch):
    made = []

    class Crashing:
        wrapper, should_run, is_retry = None, True, False

        def start(self):
            made.append(self.is_retry)
            raise RuntimeError("boom")
    monkeypatch.setattr(twb, "TWB", Crashing)
    monkeypatch.setattr(twb, "check_update", lambda: None)
    monkeypatch.setattr(twb.Notification, "send", lambda *a, **k: None)
    monkeypatch.setattr(twb.time, "sleep", lambda s: None)
    twb.main()
    assert made == [False, True, True]
