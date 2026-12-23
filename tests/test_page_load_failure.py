"""One failed page load is a hiccup, not a crash (bug 2)."""
import pytest

from bot_harness import FakeVillage, Page, Wrapper, make_bot, overview, row
import twb
from core.exceptions import VillageInitException

BOTH = overview(row("1"), row("2"))
LOGIN = Page("<html>please log in</html>")


def test_overview_that_did_not_load_is_not_a_logout(monkeypatch, tmp_path):
    wrapper = Wrapper([BOTH, None])
    bot = make_bot(monkeypatch, tmp_path, wrapper)
    bot.wrapper = wrapper
    config = bot.config()
    bot.get_overview(config)
    _page, after = bot.get_overview(config)
    assert bot.overview_failed is True
    assert bot.session_logged_out is False
    assert bot.found_villages == ["1", "2"] and after == config
    assert wrapper.reauths == 0 and bot.sent == []


def test_overview_lost_right_after_a_relogin_is_not_a_logout(monkeypatch, tmp_path):
    wrapper = Wrapper([BOTH, LOGIN, None])
    wrapper.reauth_result = True
    bot = make_bot(monkeypatch, tmp_path, wrapper)
    bot.wrapper = wrapper
    bot.get_overview(bot.config())
    bot.get_overview(bot.config())
    assert bot.overview_failed is True and bot.session_logged_out is False
    assert bot.sent == []


def test_the_loop_skips_that_cycle_and_goes_on(monkeypatch, tmp_path):
    bot = make_bot(monkeypatch, tmp_path, Wrapper([None, BOTH]))
    bot.run()
    assert FakeVillage.ran == ["1", "2"]
    assert len(bot.sleeps) == 1 and bot.sleeps[0] >= 600
    assert bot.overview_failed is False


def test_a_real_logout_is_still_reported(monkeypatch, tmp_path):
    wrapper = Wrapper([LOGIN])
    bot = make_bot(monkeypatch, tmp_path, wrapper)
    bot.wrapper = wrapper
    bot.get_overview(bot.config())
    assert bot.session_logged_out is True and wrapper.reauths == 1
    assert len(bot.sent) == 1


def test_one_failing_village_does_not_stop_the_next(monkeypatch, tmp_path):
    bot = make_bot(monkeypatch, tmp_path, Wrapper([BOTH]), cycles=2)
    FakeVillage.failing = {"1": VillageInitException()}
    bot.run()
    assert FakeVillage.ran == ["1", "2", "1", "2"]


def test_a_failing_village_keeps_its_number(monkeypatch, tmp_path):
    # Automatic names count by position: skipping one would rename the rest.
    bot = make_bot(monkeypatch, tmp_path, Wrapper([BOTH]))
    config = bot.config()
    config["bot"].update(auto_set_village_names=True, village_name_template="{num}",
                         village_name_number_length=3)
    monkeypatch.setattr(bot, "config", lambda: config)
    FakeVillage.failing = {"1": VillageInitException()}
    bot.run()
    assert [v.village_set_name for v in bot.villages] == ["001", "002"]


# -- main(): how often it may crash ------------------------------------------

def run_main(monkeypatch, runtimes):
    """main() with a bot that crashes after each of `runtimes` seconds.
    Returns (number of starts, waits)."""
    clock, starts, waits = {"now": 0.0}, [], []
    left = iter(runtimes)

    class Crashing:
        wrapper, should_run = None, True

        def start(self):
            starts.append(clock["now"])
            clock["now"] += next(left)
            raise RuntimeError("boom")

    def sleep(seconds):
        waits.append(seconds)
        clock["now"] += seconds
    monkeypatch.setattr(twb, "TWB", Crashing)
    monkeypatch.setattr(twb, "check_update", lambda: None)
    monkeypatch.setattr(twb.Notification, "send", lambda *a, **k: None)
    monkeypatch.setattr(twb.time, "sleep", sleep)
    monkeypatch.setattr(twb.time, "monotonic", lambda: clock["now"])
    try:
        twb.main()
    except StopIteration:
        pytest.fail("main() started the bot more often than expected")
    return len(starts), waits


def test_repeated_quick_crashes_still_give_up(monkeypatch):
    starts, waits = run_main(monkeypatch, [5, 5, 5])
    assert starts == 3
    assert len(waits) == 2 and min(waits) > 0


def test_a_long_healthy_run_resets_the_counter(monkeypatch):
    starts, _ = run_main(monkeypatch, [5, 5, 7200, 5, 5])
    assert starts == 5
