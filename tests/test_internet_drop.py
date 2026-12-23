"""A short internet drop must not stop the bot (bug 1)."""
import pytest
import requests

from bot_harness import FakeVillage, Wrapper, make_bot, overview, row
import twb


@pytest.mark.parametrize("error", [
    requests.ConnectionError("dns failure"), requests.Timeout("slow")])
def test_no_connection_reads_as_offline(monkeypatch, error):
    def get(*args, **kwargs):
        raise error
    monkeypatch.setattr(twb.requests, "get", get)
    assert twb.TWB.internet_online() is False


def test_offline_at_startup_waits_until_it_is_back(monkeypatch, tmp_path):
    bot = make_bot(monkeypatch, tmp_path, Wrapper([overview(row("1"), row("2"))]))
    checks = iter([False] * 5)
    monkeypatch.setattr(bot, "internet_online", lambda: next(checks, True))
    bot.run()
    assert FakeVillage.ran == ["1", "2"]
    assert len(bot.sleeps) == 5 and min(bot.sleeps) >= 20
