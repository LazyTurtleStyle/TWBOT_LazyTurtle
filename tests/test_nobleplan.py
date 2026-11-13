"""Plain-assert checks for nobles behind attacks: python3 tests/test_nobleplan.py"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from game import nobleplan as P  # noqa: E402

NOW = int(time.mktime((2026, 11, 13, 18, 0, 0, 0, 0, -1)) * 1000)


def row(icons, when, own=False, label="Player: Village"):
    imgs = "".join('<img src="https://x/graphic/command/%s.webp">' % i for i in icons)
    href = "/game.php?screen=info_command&amp;id=1&amp;type=%s" % ("own" if own else "other")
    return ('<tr><td>%s <a href="%s">%s</a></td><td>vandaag om %s:<span class="grey">%s</span></td>'
            '<td>1:00:00</td></tr>' % (imgs, href, label, when[:8], when[9:]))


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
