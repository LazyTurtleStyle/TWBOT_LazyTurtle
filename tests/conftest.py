"""Puts back what a test replaced for good.

Several test files are also plain scripts and overwrite FileManager's methods
or the clock without restoring them, which every later test would inherit.
"""
import time

import pytest

from core.filemanager import FileManager
from game import balancer
from webmanager import auth


@pytest.fixture(autouse=True)
def no_password(monkeypatch, tmp_path_factory):
    """The dashboard as after "Go on without a password", and never the real file."""
    path = tmp_path_factory.mktemp("dashboard") / "dashboard.json"
    path.write_text('{"open": true}')
    monkeypatch.setattr(auth, "FILE", str(path))
    monkeypatch.setattr(auth, "_said_no", False)


@pytest.fixture(autouse=True)
def restore_globals():
    files = {k: v for k, v in vars(FileManager).items() if not k.startswith("__")}
    clock = {k: getattr(time, k) for k in ("time", "sleep", "monotonic")}
    balancing = {k: v for k, v in vars(balancer).items() if not k.startswith("__")}
    yield
    for name, value in balancing.items():
        setattr(balancer, name, value)
    for name, value in files.items():
        setattr(FileManager, name, value)
    for name, value in clock.items():
        setattr(time, name, value)
