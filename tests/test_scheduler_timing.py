"""Plain-assert checks for the attack scheduler's timing: python3 tests/test_scheduler_timing.py"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from game import attack_scheduler as A  # noqa: E402


def test_calibration_takes_the_median_of_recent_landings():
    now = 10_000
    assert A.calibration_lead_ms([], now) == 0.0
    samples = [{"when": now - 60, "raw_ms": r} for r in (10, 20, 30)]
    assert A.calibration_lead_ms(samples, now) == 20
    # the configured lead is already part of the total
    assert A.calibration_lead_ms(samples, now, network_lead=0.005) == 15


def test_calibration_ignores_old_and_absurd_landings():
    now = 100_000
    samples = [{"when": now - A.CALIBRATION_MAX_AGE - 1, "raw_ms": 50},
               {"when": now - 10, "raw_ms": A.CALIBRATION_CAP_MS + 1},
               {"when": now - 5, "raw_ms": -8}]
    assert A.calibration_lead_ms(samples, now) == -8


def test_send_conflicts_flags_sends_closer_than_the_spacing():
    assert A.send_conflicts(1000, [1100, 1200, 800, None]) == [1100]
    assert A.send_conflicts(1000, [1150, 850]) == []


def test_run_due_prepares_everything_before_firing_in_launch_order():
    events = []
    now = time.time()
    # three commands: claimed in the wrong order, launch moments 0.2s/0.3s/0.25s
    # from now, the last one only 50ms after another
    cmds = [{"id": "c", "origin_id": "3", "target_x": 1, "target_y": 1,
             "units": {"axe": 1}, "arrival_ts": now + 100.30, "send_ts": now},
            {"id": "a", "origin_id": "1", "target_x": 1, "target_y": 1,
             "units": {"axe": 1}, "arrival_ts": now + 100.20, "send_ts": now},
            {"id": "b", "origin_id": "2", "target_x": 1, "target_y": 1,
             "units": {"axe": 1}, "arrival_ts": now + 100.25, "send_ts": now}]
    saved = (A.claim_due, A.prepare_command, A.fire_command, A._set_status,
             A.readback_due, A._calibration)
    try:
        A.claim_due = lambda path=None, lead=0: list(cmds)
        A.readback_due = lambda now: False
        A._calibration = lambda: ([], 0)

        def prep(wrapper, origin, x, y, units, support=False, clock=None, keep=None,
                 building=None):
            events.append(("prepare", origin))
            return {"x": x}, 100, None

        def fire(wrapper, origin, confirm, expect=None):
            events.append(("fire", origin))
            return True, "sent"

        statuses = {}
        A.prepare_command = prep
        A.fire_command = fire
        A._set_status = lambda cid, status, path=None, **kw: statuses.update({cid: kw.get("result")})
        assert A.run_due(None) == 3
    finally:
        (A.claim_due, A.prepare_command, A.fire_command, A._set_status,
         A.readback_due, A._calibration) = saved
    kinds = [k for k, _ in events]
    assert kinds == ["prepare"] * 3 + ["fire"] * 3, events
    assert [o for k, o in events if k == "fire"] == ["1", "2", "3"], events
    assert "spaces sends 100ms" in statuses["b"], statuses


def test_guard_keeps_a_noble_inside_its_window():
    g = {"after_ms": 1000, "max_ms": 40, "miss": "cancel"}
    assert A.guard_verdict(g, 1008)[0] is True
    assert A.guard_verdict(g, 1040)[0] is True
    assert A.guard_verdict(g, 1041)[0] is False      # too far behind
    assert A.guard_verdict(g, 999)[0] is False       # in front of its attack
    assert A.guard_verdict(g, 1000)[0] is False      # same ms: a coin flip
    assert A.guard_verdict(g, None)[0] is True       # unread: never recall blind
    assert A.guard_verdict(dict(g, miss="keep"), 990)[0] is True


def test_anti_snipe_stays_only_when_it_shrinks_the_gap():
    g = {"before_ms": 1000, "max_ms": 30}
    assert A.guard_before_verdict(g, 990)[0] is True          # 10ms in front
    assert A.guard_before_verdict(g, 971)[0] is True          # 29ms: still better
    assert A.guard_before_verdict(g, 970)[0] is False         # 30ms: no better
    assert A.guard_before_verdict(g, 1000)[0] is False        # same ms as the noble
    assert A.guard_before_verdict(g, 1005)[0] is False        # behind it
    assert A.guard_before_verdict(g, None)[0] is False        # unread: recall


def test_a_kept_anti_snipe_tightens_or_closes_its_group():
    import json
    import tempfile
    path = os.path.join(tempfile.mkdtemp(), "q.json")
    mk = lambda cid, group, max_ms: {"id": cid, "status": "pending",
                                     "guard": {"before_ms": 1, "max_ms": max_ms, "group": group, "done_ms": 10}}
    with open(path, "w") as fh:
        json.dump({"commands": [mk("a", "n1", 30), mk("b", "n1", 30), mk("c", "n2", 30)]}, fh)
    A._tighten_group(mk("a", "n1", 30), 18, path=path)
    q = {c["id"]: c for c in A.load_schedule(path=path)}
    assert q["b"]["guard"]["max_ms"] == 18 and q["b"]["status"] == "pending"
    assert q["c"]["guard"]["max_ms"] == 30
    A._tighten_group(mk("a", "n1", 30), 6, path=path)
    q = {c["id"]: c for c in A.load_schedule(path=path)}
    assert q["b"]["status"] == "cancelled" and q["c"]["status"] == "pending"


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok  ", name)
            except AssertionError as exc:
                failures += 1
                print("FAIL", name, exc)
    sys.exit(1 if failures else 0)
