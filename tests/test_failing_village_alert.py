"""One Telegram message when a village fails three cycles in a row."""
import pytest

from bot_harness import FakeVillage, Wrapper, make_bot, overview, row
import twb

BOTH = overview(row("1"), row("2"))


def run(monkeypatch, tmp_path, cycles, failing_in):
    """Run `cycles` cycles; `failing_in(village_id, cycle)` says who fails when."""
    bot = make_bot(monkeypatch, tmp_path, Wrapper([BOTH]), cycles=cycles)

    def village_run(self, config=None):
        if failing_in(self.village_id, bot.cycles + 1):
            raise RuntimeError("no barracks page")
    monkeypatch.setattr(FakeVillage, "run", village_run)
    bot.run()
    return [message for message in bot.sent if "failed" in message]


def test_two_cycles_stay_quiet(monkeypatch, tmp_path):
    assert run(monkeypatch, tmp_path, 2, lambda v, c: True) == []


def test_the_third_cycle_sends_one_message_and_no_more(monkeypatch, tmp_path):
    messages = run(monkeypatch, tmp_path, 8, lambda v, c: v == "1")
    assert len(messages) == 1
    assert "1" in messages[0] and "no barracks page" in messages[0]


def test_villages_failing_together_share_one_message(monkeypatch, tmp_path):
    messages = run(monkeypatch, tmp_path, 5, lambda v, c: True)
    assert len(messages) == 1
    assert "village 1" in messages[0] and "village 2" in messages[0]


def test_a_good_cycle_starts_the_count_over(monkeypatch, tmp_path):
    assert run(monkeypatch, tmp_path, 5, lambda v, c: c != 3) == []


def test_failing_again_after_recovering_is_told_again(monkeypatch, tmp_path):
    messages = run(monkeypatch, tmp_path, 7, lambda v, c: v == "1" and c != 4)
    assert len(messages) == 2


def test_it_is_sent_as_a_crash_message(monkeypatch):
    # The switch for errors, not the one for conquered villages.
    sent = []
    monkeypatch.setattr(twb.Notification, "send",
                        lambda message, category=None: sent.append(category))
    bot = twb.TWB()
    for _ in range(4):
        bot.report_failing_villages({"1": "error"})
    assert sent == ["crash"]


@pytest.mark.parametrize("skipped", [2, 3])
def test_a_cycle_that_did_not_open_the_village_does_not_count(monkeypatch, tmp_path, skipped):
    # Light villages: passed over, so it neither failed nor worked.
    monkeypatch.setattr(twb.TWB, "light_handle", lambda self, village, *a:
                        None if self.cycles + 1 == skipped else "building")
    assert run(monkeypatch, tmp_path, 3, lambda v, c: True) == []
    assert len(run(monkeypatch, tmp_path, 4, lambda v, c: True)) == 1


# -- the overview: without it no village gets a turn at all ----------------------

def overview_messages(monkeypatch, tmp_path, pages):
    """Run until the overview loads for the last time in `pages`."""
    good = sum(page is not None for page in pages)
    bot = make_bot(monkeypatch, tmp_path, Wrapper(pages), cycles=good)
    sent = []
    monkeypatch.setattr(twb.Notification, "send",
                        lambda message, category=None: sent.append((category, message)))
    bot.run()
    return [(c, m) for c, m in sent if "overview" in m.lower()]


def test_two_failed_overviews_stay_quiet(monkeypatch, tmp_path):
    assert overview_messages(monkeypatch, tmp_path, [None, None, BOTH]) == []


def test_the_third_failed_overview_sends_one_crash_message(monkeypatch, tmp_path):
    messages = overview_messages(monkeypatch, tmp_path, [None] * 7 + [BOTH])
    assert [category for category, _ in messages] == ["crash"]


def test_an_overview_that_loads_starts_the_count_over(monkeypatch, tmp_path):
    pages = [None, None, BOTH, None, None, BOTH]
    assert overview_messages(monkeypatch, tmp_path, pages) == []
    pages = [None] * 3 + [BOTH] + [None] * 3 + [BOTH]
    monkeypatch.undo()
    again = tmp_path / "again"
    again.mkdir()
    assert len(overview_messages(monkeypatch, again, pages)) == 2
