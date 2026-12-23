"""Commands that still have to be called back.

A sender that wants one of its commands home cancels it itself (csnipe.recall).
When that does not get through - a captcha, a lost session, no connection - it
is written down here, and the recall runner in twb.py keeps trying until the
game's cancel window closes. The list is a file, so a restart does not lose it.
"""
import logging
import time

from core.filemanager import FileManager
from core.notification import Notification
from game import attack_scheduler, csnipe

RECALLS_FILE = "cache/recalls.json"
RETRY_SECONDS = 5

logger = logging.getLogger("Recalls")


def _path():
    return FileManager.get_path(RECALLS_FILE)


def load():
    return attack_scheduler.load_schedule(path=_path())


def add(village_id, command_id, cancel_url, send_ms, what):
    """Keep trying to recall a command. `send_ms` is when it left (the cancel
    window counts from there), `what` names it in the messages."""
    until = send_ms / 1000.0 + csnipe._cancel_window_ms() / 1000.0
    attack_scheduler.add_command(
        {"village_id": str(village_id), "command_id": command_id,
         "cancel_url": cancel_url, "until": until, "what": what}, path=_path())
    Notification.alert("TWB: could not recall %s yet. Trying until %s." % (
        what, time.strftime("%H:%M:%S", time.localtime(until))))


def pending():
    return [r for r in load() if r.get("status") == "pending"]


def run_due(wrapper):
    """One try for everything on the list."""
    for item in pending():
        late = time.time() > float(item.get("until") or 0)
        if not late and csnipe.recall(
                wrapper, item["village_id"], item.get("command_id"),
                item.get("cancel_url"), tries=1):
            status, result = "done", "recalled"
            Notification.send("TWB: %s was recalled after all." % item["what"],
                              category="attack")
        elif late:
            status, result = "failed", "the cancel window closed"
            Notification.alert(
                "TWB: %s could NOT be recalled in time and is still walking. "
                "Look at it by hand." % item["what"])
        else:
            continue
        logger.info("%s: %s", item["what"], result)
        attack_scheduler._set_status(item["id"], status, path=_path(), result=result)


def prune():
    attack_scheduler.prune(path=_path())
