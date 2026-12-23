"""Every api call sends the security token of that moment (bug 7)."""
import pytest

from core.request import WebWrapper


class Recorder(WebWrapper):
    def __init__(self):
        super().__init__("https://test.invalid/", endpoint="https://test.invalid/game.php")
        self.posted = []

    def post_url(self, url, data, headers=None):
        self.posted.append(dict(data))


@pytest.mark.parametrize("call", ["get_api_action", "post_api_data"])
def test_each_call_without_data_sends_its_own_token(call):
    w = Recorder()
    for token in ("first", "second"):
        w.last_h = token
        getattr(w, call)("1", "quest_complete", params={"quest": 1})
    assert [p["h"] for p in w.posted] == ["first", "second"]


@pytest.mark.parametrize("call", ["get_api_action", "post_api_data"])
def test_the_callers_dictionary_is_left_alone(call):
    w, data = Recorder(), {"id": 5}
    w.last_h = "first"
    getattr(w, call)("1", "cancel", data=data)
    assert data == {"id": 5} and w.posted == [{"id": 5, "h": "first"}]


def test_a_token_given_by_the_caller_is_kept():
    w = Recorder()
    w.last_h = "live"
    w.get_api_action("1", "research", data={"h": "mine"})
    assert w.posted == [{"h": "mine"}]
