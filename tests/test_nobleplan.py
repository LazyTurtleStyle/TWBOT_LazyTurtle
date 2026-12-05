"""Plain-assert checks for nobles behind attacks: python3 tests/test_nobleplan.py"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from game import nobleplan as P  # noqa: E402

NOW = int(time.mktime((2026, 11, 13, 18, 0, 0, 0, 0, -1)) * 1000)


def row(icons, when, own=False, label="Player: Village"):
    imgs = "".join('<img src="https://x/graphic/command/%s.webp">' % i for i in icons)
    lab = '<span class="quickedit-label">%s</span>' % label if own else label
    return ('<tr><td>%s <a href="/game.php?screen=info_command&amp;id=1">%s</a></td>'
            '<td>vandaag om %s:<span class="grey">%s</span></td><td>1:00:00</td></tr>'
            % (imgs, lab, when[:8], when[9:]))


PAGE = "<table>%s</table>" % "".join([
    row(["attack_large"], "21:00:00.100"),                       # a clear, followed by a noble 8ms later
    row(["attack_small", "snob"], "21:00:00.108", own=True),
    row(["attack_small"], "21:10:00.500"),                       # a free fake
    row(["attack_medium"], "21:20:00.000"),                      # a free attack
    row(["return_attack_small"], "21:30:00.000"),                # coming home: ignored
])


def test_parse_and_annotate_find_the_free_attacks():
    cmds = P.annotate(P.parse_target_page(PAGE, NOW))
    assert [c["size"] for c in cmds] == ["large", "small", "small", "medium"], cmds
    assert [c["noble"] for c in cmds] == [False, True, False, False]
    assert cmds[1]["own"] and cmds[1]["gap_ms"] == 8
    assert [c["free"] for c in cmds] == [False, False, True, True]


def test_minimal_escort_reaches_the_attack_minimum_cheapest_first():
    assert P.minimal_escort({"spear": 500}, 307) == {"spear": 207}
    assert P.minimal_escort({"spear": 10, "light": 100}, 307) == {"light": 52}
    assert P.minimal_escort({"heavy": 30}, 307) is None


def test_plan_prefers_clears_and_keeps_sends_apart():
    t1, t2 = (500, 500), (510, 500)
    anchors = [{"target": t1, "arrival_ms": NOW + 5 * 3600_000, "clear": False, "nobles_on_target": 0},
               {"target": t2, "arrival_ms": NOW + 5 * 3600_000 + 30_000, "clear": True, "nobles_on_target": 6}]
    sources = {"A": {"xy": (500, 505), "nobles": 1, "stock": {"spear": 300}},
               "B": {"xy": (505, 505), "nobles": 1, "stock": {"light": 100}}}
    travel = lambda vid, t: int(P.distance(sources[vid]["xy"], t) * 1800)
    rows = P.plan(anchors, sources, travel, NOW, {"after_ms": 8})
    assert len(rows) == 2, rows
    clear_row = [r for r in rows if r["clear"]][0]
    assert clear_row["arrival_ms"] == anchors[1]["arrival_ms"] + 8
    # each village used once, escort minimal for what it has
    assert sorted(r["village_id"] for r in rows) == ["A", "B"]
    assert {tuple(sorted(r["units"].items())) for r in rows} == {
        (("snob", 1), ("spear", 207)), (("light", 52), ("snob", 1))}


def test_plan_respects_the_send_spacing_and_the_latest_landing():
    t = (500, 500)
    a = NOW + 4 * 3600_000
    anchors = [{"target": t, "arrival_ms": a, "clear": False},
               {"target": t, "arrival_ms": a + 50, "clear": False}]     # sends 50ms apart
    sources = {"A": {"xy": (500, 505), "nobles": 1, "stock": {"spear": 300}},
               "B": {"xy": (500, 505), "nobles": 1, "stock": {"spear": 300}}}
    travel = lambda vid, tt: 3600
    assert len(P.plan(anchors, sources, travel, NOW, {})) == 1
    assert P.plan(anchors, sources, travel, NOW, {"latest_ms": a - 1}) == []


def test_anti_options_never_offer_defence_and_fall_back_to_fast_sets():
    opts = P.anti_options({"spear": 5000, "axe": 100, "light": 150, "heavy": 60}, P.ANTI_MAX, 307)
    assert all("spear" not in o for o in opts)
    assert opts[0] == {"axe": 100, "light": 150, "heavy": 60}
    assert {"light": 150} in opts and {"heavy": 60} in opts
    assert P.anti_options({"light": 50}, P.ANTI_MAX, 307) == []


def test_anti_plan_biggest_gap_first_with_a_rate_limit():
    t = (500, 500)
    a = NOW + 3 * 3600_000
    nobles = [{"key": "small", "target": t, "arrival_ms": a, "gap_ms": 12},
              {"key": "big", "target": t, "arrival_ms": a + 600_000, "gap_ms": 95},
              {"key": "tight", "target": t, "arrival_ms": a + 900_000, "gap_ms": 4}]
    sources = {str(i): {"xy": (500, 500 + i), "stock": {"light": 200}} for i in range(1, 6)}
    travel = lambda vid, tt, units: int(P.distance(sources[vid]["xy"], tt) * 600)
    rows = P.anti_plan(nobles, sources, travel, NOW, {"tries": 2, "per_minute": 2})
    groups = [r["group"] for r in rows]
    assert "tight" not in groups                       # already under the minimum gap
    assert groups.count("big") == 2 and groups.count("small") == 2, groups
    sends = sorted(r["send_ms"] for r in rows)
    assert all(b - a >= 30_000 for a, b in zip(sends, sends[1:])), sends
    assert all(r["arrival_ms"] == r["before_ms"] - 5 for r in rows)


def test_same_ms_counts_as_zero_and_the_label():
    page = "<table>%s</table>" % "".join([
        row(["attack_small", "snob"], "21:00:00.100", own=True),
        row(["attack_large"], "21:00:00.100")])
    cmds = P.annotate(P.parse_target_page(page, NOW))
    noble = [c for c in cmds if c["noble"]][0]
    assert noble["gap_ms"] == 0, cmds
    assert P.ms_label((528, 504), 0) == "528|504 [0 ms]"
    assert P.ms_label((528, 504), None) == "528|504"


def test_night_bonus_window_wraps_midnight_and_skips_anchors():
    at = lambda h, m: int(time.mktime((2026, 11, 13, h, m, 0, 0, 0, -1)) * 1000)
    assert P.in_window(at(23, 30), "23:00-07:00") and P.in_window(at(6, 59), "23:00-07:00")
    assert not P.in_window(at(22, 59), "23:00-07:00") and not P.in_window(at(7, 0), "23:00-07:00")
    assert P.in_window(at(21, 0), "21:00-05:00")
    anchors = [{"target": (500, 500), "arrival_ms": at(23, 10), "clear": True, "night": "23:00-07:00"},
               {"target": (500, 500), "arrival_ms": at(22, 50), "clear": True, "night": "23:00-07:00"}]
    sources = {"A": {"xy": (500, 501), "nobles": 2, "stock": {"spear": 999}}}
    rows = P.plan(anchors, sources, lambda v, t: 60, at(20, 0), {"village_gap_ms": 0})
    assert [r["after_ms"] for r in rows] == [at(22, 50)], rows



def test_pace_units_add_slower_variants_of_the_anti_set():
    opts = P.anti_options({"axe": 800, "light": 100, "sword": 3, "ram": 50},
                                  {"axe": 500, "light": 200}, 307, ("sword", "ram"))
    assert opts[0] == {"axe": 500, "light": 100}
    assert {"axe": 500, "light": 100, "sword": 1} in opts
    assert {"axe": 500, "light": 100, "ram": 1} in opts
    assert P.anti_options({"axe": 800}, {"axe": 500}, 307) == [{"axe": 500}]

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
