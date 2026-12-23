"""Sharing attack states must survive a village without a def_man (bug 6)."""
from types import SimpleNamespace

from bot_harness import FakeVillage, Wrapper, make_bot, overview, row
import twb


def test_a_village_without_def_man_is_skipped(monkeypatch, tmp_path):
    managers = {"1": SimpleNamespace(under_attack=True, allow_support_recv=True)}

    class Village(FakeVillage):
        def __init__(self, wrapper=None, village_id=None):
            super().__init__(wrapper, village_id)
            self.def_man = managers.get(village_id)

        def get_config(self, section, parameter, default=None):
            return True if parameter == "manage_defence" else default

    bot = make_bot(monkeypatch, tmp_path,
                   Wrapper([overview(row("1"), row("2"), row("3"))]), ("2", "1", "3"))
    monkeypatch.setattr(twb, "Village", Village)
    bot.run()
    assert managers["1"].my_other_villages == {"1": True}
    assert bot.cycles == 1
