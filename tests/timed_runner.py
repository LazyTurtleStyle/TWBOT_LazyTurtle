"""Runs one of twb.py's own timed-command threads against the simulated game."""
import json

import twb
from core.filemanager import FileManager
from game_sim import Game, Wrapper

CONFIG = {"bot": {}, "villages": {"1": {}}, "defence": {"dodge": True}}


def new_game(monkeypatch, tmp_path, **kwargs):
    monkeypatch.setattr(FileManager, "_data_dir", str(tmp_path))
    FileManager.create_directories(["cache/world", "cache/incomings", "cache/managed",
                                    "cache/villages"])
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    game = Game(monkeypatch, **kwargs)
    game.sent = []
    monkeypatch.setattr(twb.Notification, "send",
                        lambda message, category=None: game.sent.append(message))
    return game


def run(monkeypatch, game, runner, until, config=CONFIG):
    """Let e.g. runner="scheduled_attack_runner" work until the given moment."""
    bot = twb.TWB()
    wrapper = Wrapper(game)
    monkeypatch.setattr(bot, "_make_poller_wrapper", lambda config: wrapper)
    game.at(until, lambda: setattr(bot, "should_run", False))
    getattr(bot, runner)(config)
    return wrapper
