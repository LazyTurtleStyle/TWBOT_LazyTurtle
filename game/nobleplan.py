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
        link = cells[0].find("a", href=re.compile(r"screen=info_command"))
        out.append({
            "arrival_ms": arrival,
            "size": size,
            "noble": "snob" in icons,
            "own": bool(link and "type=own" in link.get("href", "")),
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
        c["free"] = (not c["noble"]) and (nxt is None or nxt - c["arrival_ms"] > FOLLOW_MS)
    return commands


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
