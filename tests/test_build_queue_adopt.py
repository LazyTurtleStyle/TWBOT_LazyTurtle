"""Plain-assert checks for taking over the in-game build queue: python3 tests/test_build_queue_adopt.py"""
import logging
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from game.buildingmanager import BuildingManager  # noqa: E402

logging.disable(logging.CRITICAL)


def builder(jobs, levels=None):
    bm = BuildingManager.__new__(BuildingManager)
    bm.logger = logging.getLogger("Builder")
    bm.queue_ingame = jobs
    bm.levels = levels or {"stone": 15, "iron": 13}
    bm.waits = []
    bm.max_queue_len = 2
    return bm


def test_queued_jobs_become_waits_in_finish_order():
    now = time.time()
    bm = builder([{"building": "stone", "level": 16, "ready_at": now + 600},
                  {"building": "iron", "level": 14, "ready_at": now + 3600}])
    bm.adopt_ingame_queue()
    assert bm.waits == [now + 600, now + 3600]
    assert bm.is_queued()


def test_a_free_slot_opens_when_the_first_job_is_done():
    now = time.time()
    bm = builder([{"building": "stone", "level": 16, "ready_at": now - 1},
                  {"building": "iron", "level": 14, "ready_at": now + 3600}])
    bm.adopt_ingame_queue()
    assert not bm.is_queued()
    assert len(bm.waits) == 1


def test_without_finish_times_nothing_is_adopted():
    bm = builder([{"building": "stone", "level": 16, "ready_at": None}])
    bm.adopt_ingame_queue()
    assert bm.waits == []


def test_queued_levels_count_as_reached():
    bm = builder([{"building": "iron", "level": 14, "ready_at": time.time() + 60}])
    assert bm.queued_level("iron") == 14
    assert bm.queued_level("stone") == 15
    assert bm.queued_level("wall") == 0


class Res:
    def in_need_of(self, kind):
        return kind == "pop"


def test_low_pop_with_the_farm_already_queued_does_not_loop():
    """The farm bump used the built level while the queued one dropped it again."""
    bm = builder([{"building": "farm", "level": 16, "ready_at": time.time() + 600}],
                 levels={"farm": 15, "wood": 18})
    bm.hold_for_scavenge = False
    bm.max_lookahead = 2
    bm.farm_priority_pop_pct = -1
    bm.resman = Res()
    bm.game_state = {"village": {"pop": 2200, "pop_max": 2216}}
    bm.costs = {}
    bm.queue = ["wood:19", "stone:16"]
    assert bm.get_next_building_action() is False
    assert bm.queue[0] == "farm:17"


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
