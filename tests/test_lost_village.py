"""A village is only removed when it is certainly lost (bug 3).

Asked for a village that is not yours, the game shows no error: it opens one of
your own villages instead (checked live on nl120, 2026-12-23).
"""
import json

import pytest

from bot_harness import Page, Wrapper, game_data, make_bot, overview, row

BOTH = overview(row("1"), row("2"))
ONLY_1 = overview(row("1"))
MINE = Page(game_data("2"))         # village 2's own page: still ours
OTHER = Page(game_data("1"))        # asked for 2, the game opened 1


class Account:
    def __init__(self, monkeypatch, tmp_path, overviews, village_page=OTHER):
        self.path = tmp_path
        self.wrapper = Wrapper(overviews, {"2": village_page})
        self.bot = make_bot(monkeypatch, tmp_path, self.wrapper)
        self.bot.wrapper = self.wrapper

    def cycles(self, count):
        for _ in range(count):
            self.bot.get_overview(self.bot.config())
        return self

    @property
    def kept(self):
        config = "2" in self.bot.config()["villages"]
        cached = (self.path / "cache" / "managed" / "2.json").exists()
        assert config == cached
        return config

    @property
    def page_checks(self):
        return sum("village=2&" in url for url in self.wrapper.urls)


def test_the_overview_asks_for_all_pages(monkeypatch, tmp_path):
    account = Account(monkeypatch, tmp_path, [BOTH]).cycles(1)
    assert "page=-1" in account.wrapper.urls[0]


@pytest.mark.parametrize("bad", [
    row("2", farm="?"), row("2").replace("<td>100</td><td>1</td>", "")])
def test_an_unreadable_row_removes_nothing(monkeypatch, tmp_path, bad):
    account = Account(monkeypatch, tmp_path, [overview(row("1"), bad)]).cycles(6)
    assert account.kept and account.page_checks == 0


def test_an_unreadable_row_does_not_count_as_missing(monkeypatch, tmp_path):
    bad = overview(row("1"), row("2", farm="?"))
    account = Account(monkeypatch, tmp_path, [ONLY_1, ONLY_1, bad]).cycles(5)
    assert account.kept


def test_missing_once_or_twice_removes_nothing(monkeypatch, tmp_path):
    account = Account(monkeypatch, tmp_path, [ONLY_1]).cycles(2)
    assert account.kept and account.page_checks == 0


@pytest.mark.parametrize("answer", [
    MINE, None, Page("<html>log in</html>"), Page("", status_code=503),
    Page('<script>TribalWars.updateGameData({"village":);</script>'),
    Page(game_data("99"))])          # not one of the villages on the overview
def test_missing_but_not_confirmed_lost_removes_nothing(monkeypatch, tmp_path, answer):
    account = Account(monkeypatch, tmp_path, [ONLY_1], answer).cycles(8)
    assert account.kept and account.page_checks >= 1


def test_missing_and_confirmed_lost_is_removed(monkeypatch, tmp_path):
    account = Account(monkeypatch, tmp_path, [ONLY_1]).cycles(3)
    assert not account.kept
    assert list(account.bot.config()["villages"]) == ["1"]
    assert sum("was lost" in message for message in account.bot.sent) == 1


def test_a_village_that_comes_back_starts_over(monkeypatch, tmp_path):
    account = Account(monkeypatch, tmp_path,
                      [ONLY_1, ONLY_1, BOTH, ONLY_1]).cycles(5)
    assert account.kept
    assert not account.cycles(1).kept


def test_the_removed_entry_is_kept_for_good(monkeypatch, tmp_path):
    account = Account(monkeypatch, tmp_path, [ONLY_1]).cycles(3)
    (tmp_path / "config.bak").write_text("{}")     # overwritten by a later change
    kept = json.loads((tmp_path / "cache" / "removed_villages.json").read_text())
    assert [(e["village_id"], e["config"]["building"]) for e in kept] == [("2", "tpl_2")]
    assert not account.kept


def test_nothing_is_removed_when_the_entry_cannot_be_kept(monkeypatch, tmp_path):
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "removed_villages.json").write_text("{broken")
    assert Account(monkeypatch, tmp_path, [ONLY_1]).cycles(4).kept
