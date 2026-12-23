"""Renaming a kept snipe looks like the bot's own browser."""
from core.request import WebWrapper
from game import snipe


def test_the_rename_goes_out_with_the_bots_user_agent(monkeypatch):
    seen = []
    monkeypatch.setattr(snipe, "load_label_endpoint",
                        lambda: {"screen": "info_command", "params": {}})
    monkeypatch.setattr(snipe, "rename_command_ingame",
                        lambda *args, **kwargs: seen.append(args[4]) or {"ok": True})
    monkeypatch.setattr(snipe, "_event", lambda *a, **k: None)
    wrapper = WebWrapper("https://test.invalid/", endpoint="https://test.invalid/game.php")
    wrapper.headers["user-agent"] = "my browser"     # the way twb.py sets it
    snipe._rename_kept(wrapper, "x", 1, "name")
    assert seen == ["my browser"]
