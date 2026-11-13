"""
Noble spam (alpha): fire several attacks from one village at nearly the same
moment, read back where each one landed, keep the ones inside a window and
cancel the rest.

The use is a noble landing a few milliseconds behind our own clear. One send
lands somewhere within the network scatter (about +-20 ms on nl116), so a
single try rarely hits a 10-50 ms window. Firing a burst of nobles from the
same village, each aimed at a slightly different millisecond, puts several of
them around the target; the read-back then tells which one landed where. The
best one stays, the others are cancelled at once and are home again within
seconds.

Why the sends go out in parallel: one launch request takes a round trip
(150-250 ms here), so launches fired one after another land that far apart and
only one of them can fall in a 50 ms window. Each send in a burst therefore
gets its own connection (a clone of the bot's session) and its own thread,
and sleeps until its own send moment.

A cancelled command cannot be sent again for the same moment - leaving later
means arriving later - so every attempt is a separate command, and a burst is
limited by what the village has at home.

Pure helpers (aims, choose_keepers) are separate from the network code so they
can be tested without a game. `python3 -m game.noblespam test ...` runs a
harmless burst (e.g. one scout each at a barbarian village), reports the
landings and cancels everything.
"""
import copy
import json
import logging
import math
import re
import sys
import threading
import time

import requests
from bs4 import BeautifulSoup

from core.server_clock import GameClock
from game import attack_scheduler, csnipe

logger = logging.getLogger("NobleSpam")

# Prepared confirms must not wait long before they are fired: the token the
# rally point hands out goes stale (see snipe.REQUEUE_AFTER_SECONDS).
PREPARE_BEFORE_MS = 45_000
# Each clone opens its connection a little before its send, so the launch
# itself does not pay for the TLS handshake (a cold connection shifts a
# landing by 60-90 ms; measured for the snipe engine on 2026-10-05).
WARM_BEFORE_MS = 2_500


# -- pure helpers --------------------------------------------------------------

def aims(target_ms, count, spread_ms):
    """Arrival aims for a burst: count values spread evenly over
    [target_ms, target_ms + spread_ms]. spread 0 puts every send on the target,
    which is how the network scatter itself is measured."""
    if count <= 1 or spread_ms <= 0:
        return [int(target_ms)] * max(1, count)
    step = spread_ms / float(count - 1)
    return [int(round(target_ms + i * step)) for i in range(count)]


def choose_keepers(landings, after_ms, window_ms, keep=1):
    """Which landed commands stay.

    landings: [(command_id, arrival_ms or None)]. A command stays when it lands
    strictly after after_ms (the clear) and at most window_ms behind it; of
    those, the `keep` earliest stay. An arrival on the clear's own millisecond
    is a coin flip on which is processed first, so it never counts. A command
    whose arrival could not be read is cancelled - a noble of unknown position
    is worth less than a noble at home.

    Returns (keep_ids, cancel_ids)."""
    inside = sorted((a, cid) for cid, a in landings
                    if a is not None and after_ms < a <= after_ms + window_ms)
    keep_ids = [cid for _, cid in inside[:max(0, keep)]]
    cancel_ids = [cid for cid, _ in landings if cid not in keep_ids]
    return keep_ids, cancel_ids


# -- session clones --------------------------------------------------------------

def clone_wrapper(wrapper):
    """A copy of the bot's wrapper on its own HTTP session (own connection),
    with the same cookies and headers. Threads must not share one session."""
    w = copy.copy(wrapper)
    w.headers = dict(wrapper.headers)
    session = requests.Session()
    session.headers.update(wrapper.web.headers)
    session.cookies.update(wrapper.web.cookies)
    session.proxies = dict(getattr(wrapper.web, "proxies", {}) or {})
    w.web = session
    w.priority_mode = True      # no human-pace sleep inside post_url
    w.block_on_captcha = False  # never wait for input from a worker thread
    return w


# -- reading our own outgoing commands -------------------------------------------

_ROW_CLOCK = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})(?::|\.)(\d{3})")


def outgoing_ids(wrapper, clock, village_id, x, y):
    """Command ids of our outgoing commands from village_id to x|y, read from
    the village overview."""
    res = clock.sync(wrapper, "game.php?village=%s&screen=overview" % village_id)
    if res is None:
        return set()
    coords = "(%s|%s)" % (x, y)
    ids = set()
    soup = BeautifulSoup(res.text, "html.parser")
    for link in soup.find_all("a", href=re.compile(r"screen=info_command")):
        row = link.find_parent("tr")
        if not row or coords not in row.get_text():
            continue
        cid = re.search(r"id=(\d+)", link.get("href", ""))
        if cid:
            ids.add(int(cid.group(1)))
    return ids


def read_command(wrapper, clock, village_id, command_id, expected_ms):
    """(arrival_ms, cancel_url) of one of our commands, from its info page."""
    page = clock.sync(wrapper, "game.php?village=%s&screen=info_command&id=%d&type=own"
                      % (village_id, command_id))
    if page is None:
        return None, None
    arrival = csnipe._match_clock_ms(csnipe._page_text(page.text), expected_ms)
    return arrival, csnipe._extract_cancel_url(page.text)


# -- the burst -------------------------------------------------------------------

def fire_parallel(wrapper, clock, x, y, shots, network_lead=0.0, log=print):
    # A shot may carry its own "x"/"y"; x, y are the default target.
    """Prepare one command per shot, fire them all in parallel (each on its own
    connection, at its own send moment), then read every new command back.

    shots: [{"village_id", "units", "aim_ms"}]. Returns {"sent": [...],
    "landings": [(village_id, command_id, arrival_ms)], "cancel_urls":
    {command_id: url}, "errors": [...]}. Nothing is cancelled here."""
    out = {"sent": [], "landings": [], "cancel_urls": {}, "errors": []}
    for shot in shots:
        shot.setdefault("x", x)
        shot.setdefault("y", y)
    pairs = sorted({(str(s["village_id"]), s["x"], s["y"]) for s in shots})
    before = {p: outgoing_ids(wrapper, clock, *p) for p in pairs}

    prepared = []
    for shot in shots:
        vid = str(shot["village_id"])
        confirm, duration, err = attack_scheduler.prepare_command(
            wrapper, vid, shot["x"], shot["y"], dict(shot["units"]), clock=clock)
        if err:
            out["errors"].append("prepare %s: %s" % (vid, err))
            continue
        prepared.append((vid, int(shot["aim_ms"]), confirm, duration,
                         shot["x"], shot["y"]))
    if not prepared:
        return out
    # Every shot on its own: a send too close cannot be made, and one too far
    # out would wait with a stale token (and outlive the join below).
    now = clock.server_now_ms()
    usable = []
    for p in prepared:
        lead = p[1] - p[3] * 1000 - now
        if lead < 1500:
            out["errors"].append("%s too late: its send was due %.1fs ago"
                                 % (p[0], -lead / 1000.0))
        elif lead > PREPARE_BEFORE_MS:
            out["errors"].append("%s left out: its send is %.0fs away, the token "
                                 "would go stale" % (p[0], lead / 1000.0))
        else:
            usable.append(p)
    prepared = usable
    if not prepared:
        return out
    first_send = min(p[1] - p[3] * 1000 for p in prepared)
    log("prepared %d command(s), first send in %.1fs"
        % (len(prepared), (first_send - now) / 1000.0))

    results = [None] * len(prepared)
    clones = [clone_wrapper(wrapper) for _ in prepared]

    def worker(i, vid, aim, confirm, dur, _x=None, _y=None):
        w = clones[i]
        send_at = aim - dur * 1000
        try:
            clock.sleep_until(send_at - WARM_BEFORE_MS, 0)
            w.web.get(w.endpoint, timeout=10)   # open this clone's connection
            clock.sleep_until(send_at, network_lead)
            ok, msg = attack_scheduler.fire_command(w, vid, confirm, expect="attack")
            results[i] = (ok, msg)
        except Exception as exc:  # one failed thread must not lose the others
            results[i] = (False, "crashed: %s" % exc)

    threads = [threading.Thread(target=worker, args=(i,) + p, daemon=True)
               for i, p in enumerate(prepared)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=PREPARE_BEFORE_MS / 1000.0 + 30)

    for (vid, aim, _, _, tx, ty), res in zip(prepared, results):
        ok, msg = res or (False, "no result")
        out["sent"].append({"village_id": vid, "aim_ms": aim, "x": tx, "y": ty,
                            "ok": ok, "msg": msg})
        if not ok:
            out["errors"].append("send %s: %s" % (vid, msg))

    for (vid, tx, ty) in pairs:
        aims_v = [p[1] for p in prepared if (p[0], p[4], p[5]) == (vid, tx, ty)]
        if not aims_v:
            continue
        expected = sum(aims_v) // len(aims_v)
        for cid in sorted(outgoing_ids(wrapper, clock, vid, tx, ty) - before[(vid, tx, ty)]):
            arrival, cancel_url = read_command(wrapper, clock, vid, cid, expected)
            out["landings"].append((vid, cid, arrival))
            if cancel_url:
                out["cancel_urls"][cid] = cancel_url
    return out


def burst(wrapper, clock, village_id, x, y, units, aim_list, network_lead=0.0,
          log=print):
    """Several shots from one village (they land 100 ms apart: the game spaces
    commands from one village, measured 2026-11-12)."""
    res = fire_parallel(wrapper, clock, x, y,
                        [{"village_id": village_id, "units": units, "aim_ms": a}
                         for a in aim_list], network_lead, log)
    res["landings"] = [(cid, a) for _, cid, a in res["landings"]]
    return res


def cancel(wrapper, cancel_urls, ids):
    """Cancel our commands by id. Returns the ids whose cancel request went out."""
    done = []
    for cid in ids:
        url = cancel_urls.get(cid)
        if url and wrapper.get_url(url) is not None:
            done.append(cid)
    return done


def spam_behind_clear(wrapper, village_id, x, y, units, clear_ms, count,
                      window_ms=50, first_after_ms=5, keep=1, network_lead=0.0,
                      log=print):
    """One noble behind a clear: fire `count` attacks aimed over
    [clear + first_after_ms, clear + window_ms - 5], keep the earliest one that
    lands inside (clear, clear + window_ms], cancel the rest."""
    clock = GameClock()
    clock.sync(wrapper, "game.php?village=%s&screen=overview" % village_id)
    spread = max(0, window_ms - 5 - first_after_ms)
    res = burst(wrapper, clock, village_id, x, y, units,
                aims(clear_ms + first_after_ms, count, spread), network_lead, log)
    keep_ids, cancel_ids = choose_keepers(res["landings"], clear_ms, window_ms, keep)
    res["kept"] = keep_ids
    res["cancelled"] = cancel(wrapper, res["cancel_urls"], cancel_ids)
    return res


# -- reading our own attacks (the clears) -----------------------------------------

_COORD = re.compile(r"\((\d{1,3})\|(\d{1,3})\)|(\d{1,3})\|(\d{1,3})")
_ARRIVAL = re.compile(r"(vandaag|morgen|op\s+(\d{1,2})\.(\d{1,2})\.?)\s*om\s*(\d{1,2}):(\d{2}):(\d{2}):?(\d{3})?")


def parse_arrival(text, now_ms):
    """'vandaag om 21:46:52:872' / 'morgen om ...' / 'op 14.11. om ...' as epoch
    ms, on the server's (local) calendar. None when it does not parse."""
    # the ms sits in its own <span>, so get_text leaves a space after the colon
    m = _ARRIVAL.search(re.sub(r"\s*:\s*", ":", " ".join(text.split())))
    if not m:
        return None
    day = time.localtime(now_ms / 1000.0)
    if m.group(1).startswith("vandaag"):
        y, mo, d = day.tm_year, day.tm_mon, day.tm_mday
    elif m.group(1).startswith("morgen"):
        t = time.localtime(now_ms / 1000.0 + 86400)
        y, mo, d = t.tm_year, t.tm_mon, t.tm_mday
    else:
        d, mo = int(m.group(2)), int(m.group(3))
        y = day.tm_year + (1 if mo < day.tm_mon else 0)
    h, mi, sec = int(m.group(4)), int(m.group(5)), int(m.group(6))
    ms = int(m.group(7) or 0)
    return int(time.mktime((y, mo, d, h, mi, sec, 0, 0, -1)) * 1000) + ms


def read_attacks(wrapper, clock, village_id, max_pages=10):
    """All our outgoing attacks from the commands overview (every village):
    [{"id", "origin_id", "target": (x, y), "arrival_ms", "units": {...}}].
    The overview shows at most 1000 rows per page, even on "all", so the
    pages are read until one adds nothing new."""
    out, seen = [], set()
    for page in range(max_pages):
        rows = _read_attacks_page(wrapper, clock, village_id, page)
        fresh = [r for r in rows if r["id"] not in seen]
        if not fresh:
            break
        seen.update(r["id"] for r in fresh)
        out += fresh
    return out


def _read_attacks_page(wrapper, clock, village_id, page):
    res = clock.sync(wrapper, "game.php?village=%s&screen=overview_villages"
                     "&mode=commands&type=attack&page=%d&group=0" % (village_id, page))
    if res is None:
        return []
    # A logged-out session answers with a page that has no game state.
    now_ms = clock.server_now_ms() if clock.offset_ms is not None else time.time() * 1000
    soup = BeautifulSoup(res.text, "html.parser")
    table = soup.find("table", id="commands_table")
    if not table:
        return []
    header = table.find("tr")
    units = []
    for img in header.find_all("img"):
        u = re.search(r"unit_(\w+)\.", img.get("src", ""))
        if u:
            units.append(u.group(1))
    out = []
    for row in table.find_all("tr")[1:]:
        cells = row.find_all("td", recursive=False)
        if len(cells) < 3 + len(units):
            continue
        link = cells[0].find("a", href=re.compile(r"screen=info_command"))
        origin = cells[1].find("a", href=re.compile(r"id=\d+"))
        label = cells[0].get_text(" ", strip=True)
        coord = _COORD.search(label)
        arrival = parse_arrival(cells[2].get_text(" ", strip=True), now_ms)
        if not (link and origin and arrival):
            continue
        # A renamed command may not name its target ("LIER 293 [15 ms]"); it
        # is kept with target None and resolve_targets() fills it in.
        x, y = ((int(coord.group(1) or coord.group(3)), int(coord.group(2) or coord.group(4)))
                if coord else (None, None))
        counts = {}
        for u, cell in zip(units, cells[3:3 + len(units)]):
            try:
                counts[u] = int(cell.get_text(strip=True) or 0)
            except ValueError:
                counts[u] = 0
        out.append({
            "id": int(re.search(r"id=(\d+)", link["href"]).group(1)),
            "origin_id": re.search(r"id=(\d+)", origin["href"]).group(1),
            "target": (x, y) if x is not None else None,
            "arrival_ms": arrival,
            "units": counts,
        })
    return out


def resolve_targets(wrapper, clock, attacks, only=None):
    """Fill in the target of attacks whose label does not name it, from the
    command's own page (one request each). only: a predicate on the attack."""
    for a in attacks:
        if a.get("target") or (only and not only(a)):
            continue
        page = clock.sync(wrapper, "game.php?village=%s&screen=info_command&id=%d&type=own"
                          % (a["origin_id"], a["id"]))
        if page is None:
            continue
        coords = re.findall(r"screen=info_village&amp;id=\d+\"\s*>[^<]*?\((\d{1,3})\|(\d{1,3})\)", page.text)
        # the first village link is the origin, the second the target
        if len(coords) >= 2:
            a["target"] = (int(coords[1][0]), int(coords[1][1]))
    return attacks


def clears_on(attacks, target, min_axe=4000):
    """The clears on one target, soonest first: our attacks with at least
    min_axe axes (fakes run 125 axe, real nukes 4000+)."""
    return sorted((a for a in attacks if a.get("target") and tuple(a["target"]) == tuple(target)
                   and a["units"].get("axe", 0) >= min_axe),
                  key=lambda a: a["arrival_ms"])


# -- planning ------------------------------------------------------------------------

SEND_GAP_MS = 150          # the game spaces one player's sends 100 ms apart
VILLAGE_GAP_MS = 60_000    # fire, read back, cancel and walk home in between


def plan_attempts(targets, villages, seconds_per_field, settings, now_ms,
                  busy_sends_ms=()):
    """Attempts to put a noble behind each clear.

    targets: {(x, y): [clear, ...]} (clears soonest first); villages:
    {village_id: (x, y)}; seconds_per_field: {village_id: noble pace}.
    Each attempt aims at clear + settings["aim_after_ms"]. An attempt is
    dropped when its send would fall within SEND_GAP_MS of another send (ours
    or busy_sends_ms) or within VILLAGE_GAP_MS of the same village's other
    attempt. Returns attempts sorted by send moment."""
    after = int(settings.get("aim_after_ms", 6))
    lead = int(settings.get("min_lead_ms", 90_000))
    last_n = int(settings.get("last_clears", 0))
    sends = sorted(int(b) for b in busy_sends_ms)
    by_village = {}
    out = []
    for target, clears in targets.items():
        use = clears[-last_n:] if last_n else clears
        for clear in use:
            for vid, (vx, vy) in villages.items():
                pace = seconds_per_field.get(vid)
                if not pace:
                    continue
                travel = int(round(math.hypot(vx - target[0], vy - target[1]) * pace))
                aim = clear["arrival_ms"] + after
                send = aim - travel * 1000
                if send < now_ms + lead:
                    continue
                if any(abs(send - x) < SEND_GAP_MS for x in sends):
                    continue
                if any(abs(send - x) < VILLAGE_GAP_MS for x in by_village.get(vid, [])):
                    continue
                sends.append(send)
                by_village.setdefault(vid, []).append(send)
                out.append({"village_id": vid, "target": target, "clear_id": clear["id"],
                            "clear_ms": clear["arrival_ms"], "aim_ms": aim,
                            "send_est_ms": send, "travel_est": travel})
    return sorted(out, key=lambda a: a["send_est_ms"])


# -- the run --------------------------------------------------------------------------

def run(wrapper, attempts, units, settings, log=print, state_path=None):
    """Work through planned attempts in send order, in batches of what is due
    within the token window. After each batch: per clear, keep the earliest
    noble inside (clear, clear + window]; cancel everything else. A clear that
    has its noble and a target that has `needed` nobles get no more attempts."""
    window = int(settings.get("window_ms", 12))
    needed = int(settings.get("needed", 6))
    clock = GameClock()
    kept_per_target = {}
    covered_clears = set()
    results = []
    pending = list(attempts)
    while pending:
        pending = [a for a in pending if a["clear_id"] not in covered_clears
                   and kept_per_target.get(tuple(a["target"]), 0) < needed]
        if not pending:
            break
        first = pending[0]["send_est_ms"]
        clock.sync(wrapper, "game.php?village=%s&screen=overview" % pending[0]["village_id"])
        wait = (first - 35_000) - clock.server_now_ms()
        if wait > 0:
            time.sleep(wait / 1000.0)
        batch = [a for a in pending if a["send_est_ms"] - first <= 5_000]
        pending = pending[len(batch):]
        shots = [{"village_id": a["village_id"], "units": dict(units),
                  "x": a["target"][0], "y": a["target"][1], "aim_ms": a["aim_ms"]}
                 for a in batch]
        clock.sync(wrapper, "game.php?village=%s&screen=overview" % batch[0]["village_id"])
        res = fire_parallel(wrapper, clock, batch[0]["target"][0], batch[0]["target"][1],
                            shots, log=log)
        # match landings to attempts by village (one shot per village per batch)
        landed = {vid: (cid, a) for vid, cid, a in res["landings"]}
        keep, cancel_ids = [], []
        by_clear = {}
        for a in batch:
            hit = landed.get(a["village_id"])
            if not hit:
                continue
            by_clear.setdefault(a["clear_id"], []).append((a, hit))
        for clear_id, tries in by_clear.items():
            clear_ms = tries[0][0]["clear_ms"]
            target = tuple(tries[0][0]["target"])
            room = needed - kept_per_target.get(target, 0)
            ids, cancels = choose_keepers([hit for _, hit in tries], clear_ms, window,
                                          keep=1 if room > 0 else 0)
            keep += ids
            cancel_ids += cancels
            if ids:
                covered_clears.add(clear_id)
                kept_per_target[target] = kept_per_target.get(target, 0) + 1
        gone = cancel(wrapper, res["cancel_urls"], cancel_ids)
        for a in batch:
            hit = landed.get(a["village_id"])
            r = dict(a, command_id=hit[0] if hit else None,
                     arrival_ms=hit[1] if hit else None,
                     kept=bool(hit and hit[0] in keep),
                     cancelled=bool(hit and hit[0] in gone))
            if r["arrival_ms"]:
                r["delta_ms"] = r["arrival_ms"] - a["clear_ms"]
            results.append(r)
            log("%s -> %s|%s behind clear %s: %s" % (
                a["village_id"], a["target"][0], a["target"][1], a["clear_id"],
                ("KEPT %+d ms" % r["delta_ms"]) if r["kept"] else
                ("%+d ms, cancelled" % r["delta_ms"]) if r.get("delta_ms") is not None else
                "not sent"))
        for e in res["errors"]:
            log("  note: %s" % e)
        if state_path:
            with open(state_path, "w") as fh:
                json.dump({"results": results, "kept_per_target":
                           {"%s|%s" % t: n for t, n in kept_per_target.items()}}, fh, indent=1)
    return results, kept_per_target


# -- command line test -------------------------------------------------------------

def _wrapper_for_world(world):
    """The bot's own session for a world, the way the bot builds it."""
    from core.request import WebWrapper
    base = "/root/TWB/worlds/%s/" % world
    cfg = json.load(open(base + "config.json"))
    sess = json.load(open(base + "cache/session.json"))
    w = WebWrapper(cfg["server"]["endpoint"], server=cfg["server"]["server"],
                   endpoint=cfg["server"]["endpoint"])
    w.block_on_captcha = False
    w.priority_mode = True
    if cfg["bot"].get("user_agent"):
        w.headers["user-agent"] = cfg["bot"]["user_agent"]
    w.web.cookies.update(sess["cookies"])
    return w


def _test(argv):
    """python3 -m game.noblespam test WORLD VID[,VID...] X|Y UNIT=N COUNT_PER_VILLAGE
    [SPREAD_MS] [IN_SECONDS]

    Fires COUNT attacks of UNIT=N from each village at X|Y, all aimed at the
    same millisecond (or spread over SPREAD_MS), reports each landing and
    cancels every one of them. Use scouts at a barbarian village."""
    world, vids, coord, unit, count = argv[:5]
    spread = int(argv[5]) if len(argv) > 5 else 0
    lead_s = float(argv[6]) if len(argv) > 6 else 25.0
    x, y = (int(v) for v in coord.split("|"))
    name, n = unit.split("=")
    vids = vids.split(",")
    w = _wrapper_for_world(world)
    clock = GameClock()
    clock.sync(w, "game.php?village=%s&screen=overview" % vids[0])
    longest = 0
    for vid in vids:
        _, duration, err = attack_scheduler.prepare_command(w, vid, x, y, {name: int(n)},
                                                             clock=clock)
        if err:
            print("cannot prepare from %s: %s" % (vid, err))
            return 1
        longest = max(longest, duration)
    target = clock.server_now_ms() + int(lead_s * 1000) + longest * 1000
    target = target - target % 1000 + 500    # aim at .500 of a second
    shots = [{"village_id": vid, "units": {name: int(n)}, "aim_ms": a}
             for vid in vids for a in aims(target, int(count), spread)]
    res = fire_parallel(w, clock, x, y, shots, log=print)
    print("aim .%03d" % (target % 1000), "spread", spread, "ms")
    for s in res["sent"]:
        print("  %s send aimed .%03d: %s" % (s["village_id"], s["aim_ms"] % 1000, s["msg"]))
    arrivals = sorted(a for _, _, a in res["landings"] if a is not None)
    for vid, cid, a in sorted(res["landings"], key=lambda r: r[2] or 0):
        print("  %s command %s lands %s" % (vid, cid, ("%+d ms vs aim" % (a - target)) if a else "?"))
    if arrivals:
        print("  scatter: %d ms between first and last" % (arrivals[-1] - arrivals[0]))
    gone = cancel(w, res["cancel_urls"], [cid for _, cid, _ in res["landings"]])
    print("cancelled %d of %d" % (len(gone), len(res["landings"])))
    for e in res["errors"]:
        print("  note:", e)
    return 0


def _pace(wrapper, clock, villages, target, units):
    """Seconds per field for each village's noble command, measured once on
    the rally point (it knows paladin effects the world config does not)."""
    pace = {}
    for vid, (x, y) in villages.items():
        _, duration, err = attack_scheduler.prepare_command(
            wrapper, vid, target[0], target[1], dict(units), clock=clock)
        dist = math.hypot(x - target[0], y - target[1])
        if err or not dist:
            print("  %s: cannot measure (%s)" % (vid, err or "zero distance"))
            continue
        pace[vid] = duration / dist
    return pace


def _cli(argv):
    """python3 -m game.noblespam plan|run WORLD X|Y[,X|Y...] VID[,VID...]
        [escort=UNIT:N[+UNIT:N]] [needed=6] [window=12] [after=6] [last=0] [minaxe=4000]

    plan: read our clears on each target and print the attempts.
    run:  the same, then work through them (keep/cancel, stop at `needed`)."""
    mode, world, targets, vids = argv[:4]
    opts = dict(a.split("=", 1) for a in argv[4:])
    targets = [tuple(int(v) for v in t.split("|")) for t in targets.split(",")]
    units = {"snob": 1}
    for part in (opts.get("escort") or "").split("+"):
        if part:
            u, n = part.split(":")
            units[u] = int(n)
    settings = {"needed": int(opts.get("needed", 6)), "window_ms": int(opts.get("window", 12)),
                "aim_after_ms": int(opts.get("after", 6)), "last_clears": int(opts.get("last", 0))}
    w = _wrapper_for_world(world)
    clock = GameClock()
    vids = vids.split(",")
    clock.sync(w, "game.php?village=%s&screen=overview" % vids[0])
    attacks = read_attacks(w, clock, vids[0])
    own = {}
    for vid in vids:
        page = clock.sync(w, "game.php?village=%s&screen=overview" % vid)
        m = re.search(r'"coord":"(\d+)\|(\d+)"', page.text if page is not None else "")
        if m:
            own[vid] = (int(m.group(1)), int(m.group(2)))
    pace = _pace(w, clock, own, targets[0], units)
    clears = {t: clears_on(attacks, t, int(opts.get("minaxe", 4000))) for t in targets}
    for t, cl in clears.items():
        print("%s|%s: %d clear(s) %s" % (t[0], t[1], len(cl), ", ".join(
            time.strftime("%H:%M:%S", time.localtime(c["arrival_ms"] / 1000)) +
            ".%03d" % (c["arrival_ms"] % 1000) for c in cl)))
    attempts = plan_attempts(clears, own, pace, settings, clock.server_now_ms())
    for a in attempts:
        print("  %s -> %s|%s send ~%s  behind clear %s" % (
            a["village_id"], a["target"][0], a["target"][1],
            time.strftime("%H:%M:%S", time.localtime(a["send_est_ms"] / 1000)), a["clear_id"]))
    print("%d attempt(s), units %s, settings %s" % (len(attempts), units, settings))
    if mode == "run":
        state = "/root/TWB/worlds/%s/cache/noblespam.json" % world
        run(w, attempts, units, settings, log=lambda m: print(time.strftime("%T"), m, flush=True),
            state_path=state)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        sys.exit(_test(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] in ("plan", "run"):
        sys.exit(_cli(sys.argv[1:]))
    print(__doc__)
