"""Plain-assert checks for never sending a long-overdue command: python3 tests/test_scheduler_late.py"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from game import attack_scheduler as a  # noqa: E402


def queue(commands):
    path = os.path.join(tempfile.mkdtemp(prefix="twb-late-"), "scheduled_attacks.json")
    with open(path, "w") as handle:
        json.dump({"commands": commands}, handle)
    return path


def test_a_command_days_late_is_dropped_not_sent():
    now = 1_800_000_000
    path = queue([{"id": "old", "status": "pending", "send_ts": now - 10 * 86400},
                  {"id": "due", "status": "pending", "send_ts": now - 5},
                  {"id": "later", "status": "pending", "send_ts": now + 3600}])
    claimed = a.claim_due(path=path, now=now)
    assert [c["id"] for c in claimed] == ["due"]
    by_id = {c["id"]: c for c in a.load_schedule(path=path)}
    assert by_id["old"]["status"] == "failed" and "not sent" in by_id["old"]["result"]
    assert by_id["later"]["status"] == "pending"


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok  ", name)
            except Exception as e:  # noqa: BLE001
                failed += 1
                print("FAIL", name, repr(e))
    sys.exit(1 if failed else 0)
