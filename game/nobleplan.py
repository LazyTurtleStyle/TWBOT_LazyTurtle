"""
Nobles behind attacks (alpha): read a target's commands, find the attacks a
noble can follow, and plan nobles from our villages to land just behind them.

Built from the evening of 2026-11-13 on nl116: tribemates' clears and fakes
land on a target, and a noble timed a few ms behind one of them is hard to
snipe. The target's village page lists every command the tribe has on it, ours
and theirs; an attack with nothing landing in the 100 ms after it is free to
follow. Sending is left to the attack scheduler, which reads each noble back
and keeps or recalls it by where it landed behind its attack (the command's
guard).

Pure functions only; the web process does the requests.
"""
import math
import re
import time

from bs4 import BeautifulSoup

_ARRIVAL = re.compile(r"(vandaag|morgen|today|tomorrow|op\s+(\d{1,2})\.(\d{1,2})\.?|on\s+(\d{1,2})\.(\d{1,2})\.?)"
                      r"\s*(?:om|at)\s*(\d{1,2}):(\d{2}):(\d{2}):?(\d{3})?")
# Whatever follows within this many ms of an attack is "behind" it.
FOLLOW_MS = 100
# A noble's escort: the cheapest way to reach the attack minimum, in order of
# preference (population per unit).
ESCORT_ORDER = [("spear", 1), ("sword", 1), ("archer", 1), ("axe", 1),
                ("light", 4), ("marcher", 5), ("heavy", 6)]
NOBLE_POP = 100


def parse_arrival(text, now_ms):
    """'vandaag om 21:46:52:872' (or tomorrow / a date) as epoch ms on the
    local calendar; None when it does not parse."""
    text = re.sub(r"\s*:\s*", ":", " ".join((text or "").split()))
    m = _ARRIVAL.search(text)
    if not m:
        return None
    day = time.localtime(now_ms / 1000.0)
    word = m.group(1)
    if word.startswith(("vandaag", "today")):
        y, mo, d = day.tm_year, day.tm_mon, day.tm_mday
    elif word.startswith(("morgen", "tomorrow")):
        t = time.localtime(now_ms / 1000.0 + 86400)
        y, mo, d = t.tm_year, t.tm_mon, t.tm_mday
    else:
        d, mo = int(m.group(2) or m.group(4)), int(m.group(3) or m.group(5))
        y = day.tm_year + (1 if mo < day.tm_mon else 0)
    h, mi, s = int(m.group(6)), int(m.group(7)), int(m.group(8))
    return int(time.mktime((y, mo, d, h, mi, s, 0, 0, -1)) * 1000) + int(m.group(9) or 0)


def parse_target_page(html, now_ms):
    """The commands on a village's info page, soonest first:
    [{"arrival_ms", "size", "noble", "own", "label"}]. Returning troops and
    supports are left out; size is small/medium/large (the game's icon)."""
    out = []
    soup = BeautifulSoup(html or "", "html.parser")
    for row in soup.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 2:
            continue
        icons = [m.group(1) for img in cells[0].find_all("img")
                 for m in [re.search(r"command/(\w+)\.", img.get("src", ""))] if m]
        if not icons or any(i.startswith("return") for i in icons):
            continue
        attack = [i for i in icons if i.startswith("attack")]
        if not attack:
            continue
        arrival = parse_arrival(cells[1].get_text(" ", strip=True), now_ms)
        if not arrival:
            continue
        size = attack[0].replace("attack_", "") if "_" in attack[0] else "small"
        # only our own commands carry the rename (quickedit) control
        own = bool(cells[0].find(class_=re.compile(r"quickedit")))
        cid = cells[0].find(attrs={"data-command-id": True})
        out.append({
            "arrival_ms": arrival,
            "size": size,
            "noble": "snob" in icons,
            "own": own,
            "id": int(cid["data-command-id"]) if cid else None,
            "label": cells[0].get_text(" ", strip=True)[:80],
        })
    return sorted(out, key=lambda c: c["arrival_ms"])


def annotate(commands):
    """Add gap_ms (since the command before) and `free` (an attack nothing
    lands behind within FOLLOW_MS) to each command, in place; returns them."""
    for i, c in enumerate(commands):
        prev = commands[i - 1]["arrival_ms"] if i else None
        nxt = commands[i + 1]["arrival_ms"] if i + 1 < len(commands) else None
        c["gap_ms"] = c["arrival_ms"] - prev if prev is not None else None
        # another command on the very same ms: a coin flip, so the gap is 0
        if nxt == c["arrival_ms"]:
            c["gap_ms"] = 0
        c["free"] = (not c["noble"]) and (nxt is None or nxt - c["arrival_ms"] > FOLLOW_MS)
    return commands


def ms_label(target, gap_ms):
    """The name a noble gets: 'x|y [n ms]' (just 'x|y' with nothing in front)."""
    if gap_ms is None:
        return "%d|%d" % tuple(target)
    return "%d|%d [%d ms]" % (target[0], target[1], gap_ms)


def in_window(ts_ms, window):
    """Whether ts_ms falls in a daily 'HH:MM-HH:MM' window (it may wrap past
    midnight, like a night bonus 23:00-07:00). Pure."""
    try:
        start, end = window.split("-")
        sh, sm = (int(x) for x in start.strip().split(":"))
        eh, em = (int(x) for x in end.strip().split(":"))
    except (AttributeError, ValueError):
        return False
    t = time.localtime(ts_ms / 1000.0)
    now_min = t.tm_hour * 60 + t.tm_min
    a, b = sh * 60 + sm, eh * 60 + em
    return a <= now_min < b if a < b else (now_min >= a or now_min < b)


def minimal_escort(stock, min_pop):
    """The smallest escort that lifts a noble to min_pop, from one unit type,
    cheapest first; None when nothing at home is enough."""
    need = max(0, min_pop - NOBLE_POP)
    if not need:
        return {}
    for unit, pop in ESCORT_ORDER:
        n = -(-need // pop)
        if int(stock.get(unit) or 0) >= n:
            return {unit: n}
    return None


def plan(anchors, sources, travel_seconds, now_ms, settings, busy_sends=()):
    """Nobles behind free attacks.

    anchors: [{"target": (x, y), "arrival_ms", "clear": bool, "nobles_on_target"}]
    sources: {village_id: {"xy": (x, y), "nobles": n_free, "stock": {unit: n}}}
    travel_seconds(village_id, target) -> a noble's travel time in seconds.
    settings: after_ms (aim behind the attack), min_pop, escort ("min" or a
    units dict), lead_ms (earliest send from now), latest_ms (no landing after,
    e.g. a night bonus), village_gap_ms, spacing_ms.

    Clears first, then targets with the fewest nobles, the latest attacks
    first within those (most time to send). Each noble goes to the source
    whose send is latest (shortest walk) that keeps the 100 ms send spacing
    and the per-village gap. Returns [row] sorted by send moment."""
    after = int(settings.get("after_ms", 8))
    min_pop = int(settings.get("min_pop", 307))
    lead = int(settings.get("lead_ms", 120_000))
    latest = settings.get("latest_ms")
    vgap = int(settings.get("village_gap_ms", 60_000))
    spacing = int(settings.get("spacing_ms", 150))
    escort_fixed = settings.get("escort") if isinstance(settings.get("escort"), dict) else None
    left = {v: dict(s, stock=dict(s.get("stock") or {})) for v, s in sources.items()}
    sends = [int(b) for b in busy_sends]
    by_village = {}
    rows = []
    order = sorted(anchors, key=lambda a: (not a.get("clear"), a.get("nobles_on_target", 0),
                                           -a["arrival_ms"]))
    for an in order:
        if latest and an["arrival_ms"] > latest:
            continue
        if an.get("night") and in_window(an["arrival_ms"] + after, an["night"]):
            continue
        aim = an["arrival_ms"] + after
        best = None
        for vid, src in left.items():
            if src["nobles"] < 1:
                continue
            send = aim - int(travel_seconds(vid, an["target"])) * 1000
            if send < now_ms + lead:
                continue
            if any(abs(send - s) < spacing for s in sends):
                continue
            if any(abs(send - s) < vgap for s in by_village.get(vid, [])):
                continue
            escort = dict(escort_fixed) if escort_fixed is not None else minimal_escort(src["stock"], min_pop)
            if escort is None or any(int(src["stock"].get(u) or 0) < n for u, n in escort.items()):
                continue
            if best is None or send > best[0]:
                best = (send, vid, escort)
        if not best:
            continue
        send, vid, escort = best
        src = left[vid]
        src["nobles"] -= 1
        for u, n in escort.items():
            src["stock"][u] = int(src["stock"].get(u) or 0) - n
        sends.append(send)
        by_village.setdefault(vid, []).append(send)
        rows.append({"village_id": vid, "target": list(an["target"]),
                     "after_ms": an["arrival_ms"], "arrival_ms": aim, "send_ms": send,
                     "clear": bool(an.get("clear")), "units": dict(escort, snob=1)})
    return sorted(rows, key=lambda r: r["send_ms"])


def noble_travel(distance, base_minutes, world_speed, unit_speed):
    """A noble's travel time in whole seconds (the game rounds the same way)."""
    return int(round(distance * base_minutes * 60 / (world_speed * unit_speed)))


def distance(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


# -- anti-snipes ---------------------------------------------------------------

# Never defensive units: an anti-snipe is an attack, and the def stays home.
ANTI_MAX = {"axe": 500, "light": 200, "marcher": 100, "heavy": 100}
POP = {"axe": 1, "light": 4, "marcher": 5, "heavy": 6}


def anti_options(stock, maxima, min_pop, pace_units=()):
    """The anti-snipe sets a village can send, slowest first: everything it
    may send (capped by maxima), then LC alone and heavy alone - each faster,
    so a village too far for the full set may still make it with one of them."""
    full = {u: min(int(maxima.get(u) or 0), int(stock.get(u) or 0)) for u in maxima}
    full = {u: n for u, n in full.items() if n > 0}
    out = []
    if sum(POP.get(u, 1) * n for u, n in full.items()) >= min_pop:
        out.append(full)
    for unit in ("light", "heavy"):
        need = -(-min_pop // POP[unit])
        have = min(int(maxima.get(unit) or 0), int(stock.get(unit) or 0))
        if have >= need and set(full) != {unit}:
            out.append({unit: have})
    # One slow unit riding along sets a slower pace (a sword 22 min/field, a
    # ram 30), so the same village lands at other moments too.
    if out and pace_units:
        base = out[0]
        for unit in pace_units:
            if int(stock.get(unit) or 0) >= 1 and unit not in base:
                out.append(dict(base, **{unit: 1}))
    return out


def anti_plan(nobles, sources, travel_seconds, now_ms, settings, busy_sends=()):
    """Anti-snipe tries in front of nobles, the largest gap first.

    nobles: [{"key", "target": (x, y), "arrival_ms", "gap_ms"}]
    sources: {village_id: {"xy": (x, y), "stock": {unit: n}}}
    travel_seconds(village_id, target, units) -> seconds at that set's pace.
    settings: aim_before_ms (default 5), tries (per noble), min_gap_ms (skip
    nobles already this tight), min_pop, maxima, lead_ms, per_minute (sends),
    village_gap_ms, spacing_ms.

    Each try aims aim_before_ms in front of its noble; the scheduler keeps it
    only when it shrinks the gap. Returns rows sorted by send moment."""
    before = int(settings.get("aim_before_ms", 5))
    tries = int(settings.get("tries", 4))
    min_gap = int(settings.get("min_gap_ms", 11))
    min_pop = int(settings.get("min_pop", 307))
    maxima = settings.get("maxima") or ANTI_MAX
    lead = int(settings.get("lead_ms", 90_000))
    spacing = int(settings.get("spacing_ms", 150))
    vgap = int(settings.get("village_gap_ms", 60_000))
    per_minute = int(settings.get("per_minute") or 0)
    rate_gap = 60_000 // per_minute if per_minute else 0
    pace_units = tuple(settings.get("pace_units") or ())
    every_pace = bool(settings.get("every_pace"))
    options = {v: anti_options(s.get("stock") or {}, maxima, min_pop, pace_units)
               for v, s in sources.items()}
    sends = [int(b) for b in busy_sends]
    mine = []
    by_village = {}
    rows = []
    for nb in sorted(nobles, key=lambda n: -(n.get("gap_ms") or 0)):
        gap = nb.get("gap_ms")
        if gap is not None and gap < min_gap:
            continue
        aim = nb["arrival_ms"] - before
        cands = []
        for vid, sets in options.items():
            for units in sets:
                send = aim - int(travel_seconds(vid, nb["target"], units)) * 1000
                if send >= now_ms + lead:
                    cands.append((send, vid, units))
                    if not every_pace:
                        break
        n = 0
        for send, vid, units in sorted(cands, key=lambda c: -c[0]):
            if n >= tries:
                break
            if any(abs(send - s) < spacing for s in sends):
                continue
            if rate_gap and any(abs(send - s) < rate_gap for s in mine):
                continue
            if any(abs(send - s) < vgap for s in by_village.get(vid, [])):
                continue
            sends.append(send)
            mine.append(send)
            by_village.setdefault(vid, []).append(send)
            n += 1
            rows.append({"village_id": vid, "target": list(nb["target"]), "group": nb["key"],
                         "before_ms": nb["arrival_ms"], "arrival_ms": aim, "send_ms": send,
                         "gap_ms": gap if gap is not None else 1_000_000, "units": dict(units)})
    return sorted(rows, key=lambda r: r["send_ms"])
