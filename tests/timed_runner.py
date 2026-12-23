"""Runs one of twb.py's own timed-command threads against the simulated game."""
import json

import twb
from core.filemanager import FileManager
from game import attack_scheduler
from game_sim import Game, Wrapper

CONFIG = {"bot": {}, "villages": {"1": {}}, "defence": {"dodge": True}}


def new_game(monkeypatch, tmp_path, **kwargs):
    monkeypatch.setattr(FileManager, "_data_dir", str(tmp_path))
    FileManager.create_directories(["cache/world", "cache/incomings", "cache/managed",
                                    "cache/villages"])
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    game = Game(monkeypatch, **kwargs)
    monkeypatch.setattr(attack_scheduler, "_reported_at", 0.0)
    monkeypatch.setattr(attack_scheduler, "_unreported", [])
    monkeypatch.setattr(attack_scheduler, "_step_times", [], raising=False)
    game.sent = []
    def send(message, category=None):
        game.sent.append(message)
        game.categories.append(category)
    game.categories = []
    monkeypatch.setattr(twb.Notification, "send", send)
    monkeypatch.setattr(twb.Notification, "alert",
                        lambda message: send(message, "timed"), raising=False)
    return game


def run_all(monkeypatch, game, runners, until, config=CONFIG):
    """The runners one after another, each `until` later than the one before:
    for a helper that picks up what another left behind."""
    for index, runner in enumerate(runners):
        run(monkeypatch, game, runner, until + 300 * index, config)


def run(monkeypatch, game, runner, until, config=CONFIG):
    """Let e.g. runner="scheduled_attack_runner" work until the given moment."""
    bot = twb.TWB()
    wrapper = Wrapper(game)
    monkeypatch.setattr(bot, "_make_poller_wrapper", lambda config: wrapper)
    game.at(until, lambda: setattr(bot, "should_run", False))
    getattr(bot, runner)(config)
    return wrapper
