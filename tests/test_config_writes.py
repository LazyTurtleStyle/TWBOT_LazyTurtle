"""The bot and the dashboard both write config.json (bug 8): a reader never sees
half a file, and two writers never undo each other's change."""
import json
import multiprocessing
import os
import signal
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "webmanager"))
from bot_harness import Page, Wrapper, game_data, make_bot, overview, row  # noqa: E402
import twb  # noqa: E402
from core.filemanager import FileManager  # noqa: E402
from webmanager.utils import DataReader  # noqa: E402

FORK = multiprocessing.get_context("fork") if hasattr(os, "fork") else None
needs_fork = pytest.mark.skipif(FORK is None, reason="needs fork")


@pytest.fixture
def world(monkeypatch, tmp_path):
    """One world folder that the bot and the dashboard both point at."""
    monkeypatch.setattr(DataReader, "data_path",
                        staticmethod(lambda *parts: os.path.join(str(tmp_path), *parts)))
    bot = make_bot(monkeypatch, tmp_path, Wrapper([overview(row("1"), row("2"))],
                                                  {"2": Page(game_data("1"))}))
    bot.wrapper = Wrapper([overview(row("1"), row("2"))], {"2": Page(game_data("1"))})
    bot.found_villages = ["1", "2"]
    bot.path = tmp_path / "config.json"
    bot.read = lambda: json.loads(bot.path.read_text())
    config = bot.read()
    config["village_template"] = {"managed": False, "building": "new"}
    bot.path.write_text(json.dumps(config))
    return bot


# -- the bot changes only its own part ----------------------------------------
# In each of these the bot read the config, then the user saved a setting on the
# dashboard, then the bot wrote.

def test_adding_a_village_keeps_a_setting_saved_meanwhile(monkeypatch, world):
    stale = world.read()
    monkeypatch.setattr(world, "config", lambda: json.loads(json.dumps(stale)))
    DataReader.config_set("bot.active_delay", "1234")
    after = world.add_village("3")
    for config in (world.read(), after):
        assert config["bot"]["active_delay"] == 1234
        assert config["villages"]["3"]["building"] == "new"


def test_adding_a_village_somebody_else_added_keeps_its_settings(monkeypatch, world):
    stale = world.read()
    monkeypatch.setattr(world, "config", lambda: json.loads(json.dumps(stale)))
    config = world.read()
    config["villages"]["3"] = {"building": "mine"}
    world.path.write_text(json.dumps(config))
    world.add_village("3")
    assert world.read()["villages"]["3"] == {"building": "mine"}


def test_removing_a_village_keeps_a_setting_saved_meanwhile(world):
    stale = world.read()
    DataReader.config_set("bot.active_delay", "1234")
    DataReader.village_config_set("2", "building", "edited")
    world.found_villages = ["1"]
    world.missing_villages = {"2": 5}
    after = world.prune_lost_villages(stale)
    for config in (world.read(), after):
        assert config["bot"]["active_delay"] == 1234
        assert list(config["villages"]) == ["1"]
    kept = json.loads((world.path.parent / "cache" / "removed_villages.json").read_text())
    assert kept[0]["config"]["building"] == "edited"


def test_world_options_keep_a_setting_saved_meanwhile(monkeypatch, world):
    config = world.read()
    config["world"]["flags_enabled"] = config["world"]["knight_enabled"] = None
    world.path.write_text(json.dumps(config))
    real = world.get_overview

    def overview_while_the_user_saves(config):
        result = real(config)
        DataReader.config_set("bot.active_delay", "1234")
        DataReader.config_set("world.knight_enabled", "true")
        return result
    monkeypatch.setattr(world, "get_overview", overview_while_the_user_saves)
    world.run()
    saved = world.read()
    assert saved["bot"]["active_delay"] == 1234
    assert saved["world"]["flags_enabled"] is False    # detected by the bot
    assert saved["world"]["knight_enabled"] is True    # set by the user


def test_a_version_merge_keeps_a_setting_saved_meanwhile(monkeypatch, tmp_path, world):
    monkeypatch.undo()
    monkeypatch.setattr(FileManager, "_data_dir", str(tmp_path))
    monkeypatch.setattr(DataReader, "data_path",
                        staticmethod(lambda *parts: os.path.join(str(tmp_path), *parts)))
    example = FileManager.load_json_file("config.example.json")
    example["build"]["version"] = "older"
    example["villages"] = {"1": {"building": "mine"}}
    world.path.write_text(json.dumps(example))
    real, calls = FileManager.load_json_file, []

    def load(path, **kwargs):
        data = real(path, **kwargs)
        if str(path).endswith("config.json"):
            calls.append(path)
            if len(calls) == 1:        # right after the bot's first look
                DataReader.config_set("bot.active_delay", "1234")
        return data
    monkeypatch.setattr(FileManager, "load_json_file", staticmethod(load))
    merged = twb.TWB().config()
    for config in (world.read(), merged):
        assert config["build"]["version"] != "older"
        assert config["bot"]["active_delay"] == 1234
        assert config["villages"]["1"]["building"] == "mine"


# -- the dashboard's own writers ----------------------------------------------

def test_every_dashboard_writer_saves(world):
    DataReader.config_set("farms.mass_scavenge.enabled", "true")
    assert DataReader.village_config_set("1", "units", "plain text") is True
    assert DataReader.village_config_set("9", "units", "x") is False
    assert DataReader.broadcast_village_set("gather_enabled", "true") is True
    assert DataReader.apply_opening_strategy("2") is True
    assert DataReader.apply_opening_strategy("9") is False
    config = world.read()
    assert config["farms"]["mass_scavenge"]["enabled"] is True
    assert config["villages"]["1"]["units"] == "plain text"
    assert config["villages"]["1"]["gather_enabled"] is True
    assert config["village_template"]["gather_enabled"] is True
    assert config["villages"]["2"]["building"] == "opening_into_off"
    assert "9" not in config["villages"]
    assert DataReader.apply_village_template() == 2
    assert world.read()["villages"]["2"]["building"] == "new"


def test_a_broken_file_is_reported_and_left_alone(world):
    world.path.write_text('{"bot": ')
    with pytest.raises(Exception):
        DataReader.config_set("bot.active_delay", "1")
    assert world.path.read_text() == '{"bot": '


def test_the_file_keeps_its_permissions(world):
    os.chmod(world.path, 0o600)
    DataReader.config_set("bot.active_delay", "1")
    if os.name == "posix":
        assert os.stat(world.path).st_mode & 0o777 == 0o600


# -- many at once --------------------------------------------------------------

def in_processes(*jobs):
    """Run each job in a process of its own; every one must succeed."""
    running = [FORK.Process(target=job) for job in jobs]
    for process in running:
        process.start()
    for process in running:
        process.join(60)
    assert [process.exitcode for process in running] == [0] * len(jobs)


@needs_fork
def test_reading_during_writes_never_sees_half_a_file(world):
    config = world.read()
    config["filler"] = ["x" * 50] * 4000      # big enough to be caught halfway
    world.path.write_text(json.dumps(config))

    def write():
        for number in range(60):
            DataReader.config_set("bot.active_delay", str(number))

    def read():
        end = time.monotonic() + 2
        while time.monotonic() < end:
            assert json.loads(world.path.read_text())["filler"]
    in_processes(write, write, read, read)


@needs_fork
def test_two_writers_changing_different_settings_keep_both(world):
    def dashboard():
        for number in range(80):
            DataReader.config_set("dashboard.k%d" % number, "1")

    def bot():
        for number in range(100, 180):
            world.add_village(str(number))
    in_processes(dashboard, bot)
    config = world.read()
    assert len(config["dashboard"]) == 80
    assert len(config["villages"]) == 2 + 80


def test_threads_of_one_process_do_not_share_a_temporary_file(tmp_path):
    path, errors = str(tmp_path / "state.json"), []

    def write(name):
        try:
            for _ in range(200):
                FileManager.save_json_file_atomic({"who": name, "x": ["y"] * 200}, path)
        except Exception as exc:
            errors.append(exc)
    threads = [threading.Thread(target=write, args=(n,)) for n in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    assert os.listdir(tmp_path) == ["state.json"]


def test_a_failed_save_leaves_the_old_file_and_no_litter(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"a": 1}')
    with pytest.raises(TypeError):
        FileManager.save_json_file_atomic({"a": object()}, str(path))
    assert json.loads(path.read_text()) == {"a": 1}
    assert os.listdir(tmp_path) == ["state.json"]


# -- the lock --------------------------------------------------------------------

@needs_fork
def test_a_killed_process_does_not_leave_it_locked(world):
    from core.file_lock import FileLock
    ready = FORK.Event()

    def hold():
        with FileLock(str(world.path) + ".lock"):
            ready.set()
            signal.pause()             # not sleep: the harness makes that instant
    holder = FORK.Process(target=hold)
    holder.start()
    assert ready.wait(10)
    writer = FORK.Process(target=lambda: DataReader.config_set("bot.active_delay", "1"))
    writer.start()
    writer.join(0.5)
    assert writer.is_alive()           # really locked
    os.kill(holder.pid, signal.SIGKILL)
    writer.join(10)
    assert writer.exitcode == 0
    holder.join(10)
    assert world.read()["bot"]["active_delay"] == 1


def test_the_windows_lock_waits_and_releases(monkeypatch, tmp_path):
    # No Windows here: its locking module is played by a fake that is busy twice.
    from core import file_lock

    class Msvcrt:
        LK_NBLCK, LK_UNLCK = 2, 0
        calls = []

        @classmethod
        def locking(cls, fd, mode, count):
            assert os.lseek(fd, 0, os.SEEK_CUR) == 0 and count == 1
            cls.calls.append(mode)
            if mode == cls.LK_NBLCK and cls.calls.count(mode) <= 2:
                raise OSError("busy")
    monkeypatch.setattr(file_lock, "fcntl", None)
    monkeypatch.setattr(file_lock, "msvcrt", Msvcrt, raising=False)
    with file_lock.FileLock(str(tmp_path / "x.lock")):
        assert Msvcrt.calls == [2, 2, 2]
    assert Msvcrt.calls == [2, 2, 2, 0]


def test_replacing_a_file_somebody_is_reading_is_retried(monkeypatch, tmp_path):
    # Windows refuses to replace a file while a reader has it open.
    real, tries = os.replace, []

    def replace(src, dst):
        tries.append(src)
        if len(tries) < 3:
            raise PermissionError("in use")
        real(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    FileManager.save_json_file_atomic({"a": 1}, str(tmp_path / "state.json"))
    assert len(tries) == 3 and os.listdir(tmp_path) == ["state.json"]
