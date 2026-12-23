"""
Auto-dodge (alpha): keep a village's troops alive through the attacks you tag.

Rename an incoming attack so its name carries the trigger text (default
"DODGE THIS" - "Ram >>>> DODGE THIS <<<<" works, the unit in front is only the
speed tag) and the bot takes everything standing in that village out just
before the hit and brings it back seconds after. Nothing to arm per attack: the
tag is the arming, done in game or from the dashboard.

This is not a snipe. There is no millisecond to hit; the troops only have to be
out while the tagged attacks land and home soon afterwards, so the troops are
still there to snipe with when the nobles come later that day.

How one dodge runs:

- Tagged attacks on the same village that land close together are one dodge:
  out before the first, back after the last. Whether two attacks are "close"
  is `merge_seconds` apart, and never more than one trip can cover.
- The troops leave `leave_before_seconds` before the first hit (they may leave
  a little earlier when many villages dodge at once - out early is harmless,
  still home at the hit is not), as support to the nearest village of your own
  that is far enough away and not under attack itself.
- The command is cancelled halfway, so the troops walk back in as long as they
  walked out and arrive `return_after_seconds` after the last hit. A cancelled
  command returns at S + 2k whole seconds (see game/csnipe.py for the live
  measurements); the cancel moment is planned with the c-snipe engine's own
  arithmetic, which never brings troops back early.
- The names are read once more in the minute the troops leave. A name is the
  arming and tactics change, so the name as it stands then is the one that
  counts: an attack renamed out of the trigger is dropped (and with nothing
  tagged left, the troops stay home to block after all), and one renamed from
  the dodge trigger into the keep trigger leaves the blocker behind.
- A cancel that fails leaves the troops standing as support in your own
  village: alive, just not home. That is why the target is always one of your
  villages and never a barbarian one, where a failed cancel is a fight.

Limits the game sets:

- A command can only be cancelled within the world's command_cancel_time
  (usually 10 minutes) of sending, and the cancel is the halfway point, so one
  trip lasts at most about twice that. Tagged attacks spread over longer than
  that get separate dodges, and the troops come home in between.
- The destination has to be far enough away that the troops are still walking
  at the cancel; a nearer one would take the support before it can be pulled.

State lives in cache/dodges.json (attack_scheduler's locked, atomic queue file),
shared between the bot (plans and executes) and the dashboard (shows, cancels).
One runner thread interleaves every dodge on one timeline: many villages can be
under attack in the same minute, and one blocking dodge at a time would leave
most of them standing in the hit.
"""

import logging
import time

from core import ownership
from core.filemanager import FileManager
from core.notification import Notification
from core.server_clock import GameClock
from game import attack_scheduler, csnipe
from game.incomings import (IncomingManager, field_distance,
                            incoming_tag_warning, load_world_speeds,
                            unit_travel_seconds)

DODGE_FILE = "cache/dodges.json"

DEFAULTS = {
    "enabled": False,
    "trigger": "DODGE THIS",
    "leave_before_seconds": 90,
    "return_after_seconds": 5,
    "merge_seconds": 300,
    # The second kind: dodge, but keep a small blocker home so fakes hit
    # something instead of an empty village.
    "keep_trigger": "DODGE KEEP",
    "keep_spear": 100,
    "keep_sword": 100,
    "keep_spy": 10,
}
KEEP_UNITS = ("spear", "sword", "spy")

# The send has to have happened this long before the hit, or it is too late to
# try: a send takes a few requests, and a dodge that leaves as the attack lands
# is worse than none (the confirm may still go through after the hit).
MIN_SEND_BEFORE_HIT_MS = 20_000
# Keep this much of the cancel window unused on each side of the halfway point.
# A cancel is never fired early, but it can fire late when many dodges are due
# at once, and a cancel that lands outside the window is refused by the game -
# the troops then arrive as support instead of coming home.
CANCEL_WINDOW_SLACK_MS = 90_000
# The destination must still be this far away at the cancel moment, so a cancel
# that fires late still catches the troops walking.
CANCEL_ARRIVAL_MARGIN_MS = 120_000
# How long a re-read of the attack names stays good. A send that is retried
# seconds later goes with what the page just said instead of asking again.
TAG_RECHECK_TTL_MS = 30_000
# Time the troops need at home between two dodges before they can leave again.
TURNAROUND_MS = 5_000
# Sends start this early by default, plus this much per other send due first:
# one send is ~4-8s of requests, and a queue of them must all be out in time.
SEND_EARLY_MS = 8_000
SEND_EARLY_PER_BACKLOG_MS = 6_000
MAX_SEND_ATTEMPTS = 3
RETRY_SPACING_MS = 6_000
CANCEL_RETRY_MS = 4_000
REPLAN_SECONDS = 10
# The destinations tried per send before giving up on this attempt.
MAX_TARGET_TRIES = 3

ACTIVE = ("planned", "out")

logger = logging.getLogger("Dodge")


# -- settings -----------------------------------------------------------------

# Where each setting lives in config.json: the "defence" section, next to
# whatever else defends a village, with the dodge's keys prefixed.
CONFIG_SECTION = "defence"
CONFIG_KEYS = {
    "enabled": "dodge",
    "trigger": "dodge_trigger",
    "leave_before_seconds": "dodge_leave_before_seconds",
    "return_after_seconds": "dodge_return_after_seconds",
    "merge_seconds": "dodge_merge_seconds",
    "keep_trigger": "dodge_keep_trigger",
    "keep_spear": "dodge_keep_spear",
    "keep_sword": "dodge_keep_sword",
    "keep_spy": "dodge_keep_spy",
}


def settings_from(config):
    """The dodge settings from a config dict, with defaults filled in."""
    raw = (config or {}).get(CONFIG_SECTION) or {}
    out = dict(DEFAULTS)
    for key, config_key in CONFIG_KEYS.items():
        if raw.get(config_key) is not None:
            out[key] = raw[config_key]
    out["enabled"] = bool(out["enabled"])
    out["trigger"] = str(out["trigger"] or "").strip()
    out["keep_trigger"] = str(out["keep_trigger"] or "").strip()
    for key in ("leave_before_seconds", "return_after_seconds", "merge_seconds",
                "keep_spear", "keep_sword", "keep_spy"):
        try:
            out[key] = max(0, int(float(out[key])))
        except (TypeError, ValueError):
            out[key] = DEFAULTS[key]
    # Leaving later than this is not a dodge any more, see MIN_SEND_BEFORE_HIT_MS.
    out["leave_before_seconds"] = max(out["leave_before_seconds"],
                                      MIN_SEND_BEFORE_HIT_MS // 1000 + 10)
    out["return_after_seconds"] = max(out["return_after_seconds"], 1)
    return out


def is_tagged(incoming, trigger):
    """True when the incoming's in-game name or dashboard tag has the trigger."""
    if not trigger:
        return False
    needle = trigger.lower()
    for field in ("game_label", "tag"):
        if needle in str(incoming.get(field) or "").lower():
            return True
    return False


def dodge_mode(incoming, settings):
    """Which dodge a name asks for: "full" (everything leaves), "keep" (a
    blocker stays for fakes) or None. A name matching both triggers takes the
    longer one - it is the more specific, and one trigger may well contain the
    other ("DODGE" and "DODGE KEEP")."""
    hits = [(len(settings.get(key) or ""), mode)
            for key, mode in (("trigger", "full"), ("keep_trigger", "keep"))
            if is_tagged(incoming, settings.get(key))]
    return max(hits)[1] if hits else None


def keep_units(settings):
    """The blocker a "keep" dodge leaves home, without the zeros."""
    return {u: settings["keep_" + u] for u in KEEP_UNITS if settings.get("keep_" + u)}


def max_trip_ms(cancel_window_ms):
    """Longest a single dodge can keep the troops out: the cancel is the
    halfway point and has to fall inside the cancel window, with slack."""
    return max(0, 2 * (cancel_window_ms - CANCEL_WINDOW_SLACK_MS))


# -- planning (pure) -------------------------------------------------------------

def _hit_ms(incoming):
    if incoming.get("arrival_ms"):
        return int(incoming["arrival_ms"])
    if incoming.get("arrival"):
        return int(incoming["arrival"]) * 1000
    return None


def plan(incomings, settings, now_ms, cancel_window_ms, busy_until=None,
         covered=None):
    """Work out the dodges the tagged incomings need. Pure: no I/O.

    incomings   - cached incoming commands (cache/incomings/*.json contents)
    busy_until  - {village_id: ms} troops of that village are out until then
                  (a dodge already under way); attacks landing before that
                  moment are already covered by it
    covered     - incoming ids an earlier dodge has already dealt with (sent,
                  finished, failed or cancelled by you) - never planned again

    Returns a list of dicts: village_id, incoming_ids, hits_ms, modes (the
    dodge each name asks for, by attack), send_at_ms, return_ms, and status
    "planned" or "skipped" with a reason.
    """
    busy_until = busy_until or {}
    covered = set(covered or ())
    lead = settings["leave_before_seconds"] * 1000
    ret = settings["return_after_seconds"] * 1000
    trip_max = max_trip_ms(cancel_window_ms)
    split_gap = max(settings["merge_seconds"] * 1000,
                    lead + ret + TURNAROUND_MS + MIN_SEND_BEFORE_HIT_MS)

    by_village = {}
    for inc in incomings:
        mode = dodge_mode(inc, settings)
        if not mode:
            continue
        hit = _hit_ms(inc)
        vid = inc.get("target_id")
        cid = str(inc.get("command_id") or "")
        if not hit or not vid or not cid or cid in covered or hit <= now_ms:
            continue
        if hit <= busy_until.get(str(vid), 0):
            continue  # the troops are already out for this one
        by_village.setdefault(str(vid), []).append((hit, cid, mode))

    out = []
    for vid, hits in sorted(by_village.items()):
        hits.sort()
        clusters = [[hits[0]]]
        for hit, cid, mode in hits[1:]:
            cur = clusters[-1]
            first = cur[0][0]
            if hit - cur[-1][0] <= split_gap \
                    and hit + ret - (first - lead) <= trip_max:
                cur.append((hit, cid, mode))
            else:
                clusters.append([(hit, cid, mode)])
        busy = busy_until.get(vid, 0)
        for cluster in clusters:
            first, last = cluster[0][0], cluster[-1][0]
            send_at = max(first - lead, busy + TURNAROUND_MS if busy else 0)
            # A blocker only stays when every hit in the trip asked for one:
            # a "keep" hit sharing a trip with a full dodge's nuke would leave
            # the blocker standing in the nuke.
            keep = keep_units(settings) \
                if all(m == "keep" for _, _, m in cluster) else None
            entry = {
                "village_id": vid,
                "incoming_ids": [cid for _, cid, _ in cluster],
                "hits_ms": [hit for hit, _, _ in cluster],
                "modes": {cid: mode for _, cid, mode in cluster},
                "send_at_ms": int(send_at),
                "return_ms": int(last + ret),
                "status": "planned",
                "keep": keep,
            }
            if send_at > first - MIN_SEND_BEFORE_HIT_MS:
                entry["status"] = "skipped"
                entry["result"] = (
                    "the troops are still out from the dodge before and only "
                    "get home %ds before this hit - too late to leave again"
                    % max(0, (first - busy) // 1000))
            elif last + ret - send_at > trip_max:
                # Only when the send was pushed later by a previous trip - the
                # cluster itself was built to fit.
                entry["status"] = "skipped"
                entry["result"] = "longer than one cancellable trip"
            else:
                busy = last + ret
            out.append(entry)
    return out


def needed_travel_ms(send_ms, return_ms):
    """How long the trip to the destination must take for the halfway cancel
    to still catch the troops walking."""
    return (return_ms - send_ms) // 2 + CANCEL_ARRIVAL_MARGIN_MS


def pick_destinations(village_id, locations, attacked, slowest_base, speeds,
                      need_ms):
    """Own villages to dodge to, best first: not under attack themselves (a
    failed cancel parks the troops there), nearest first, and far enough that
    the slowest unit going is still walking at the cancel. Villages under
    attack are only offered when nothing else qualifies."""
    here = locations.get(str(village_id))
    if not here:
        return []
    world_speed, unit_speed = speeds
    fits = []
    for vid, loc in locations.items():
        if vid == str(village_id):
            continue
        distance = field_distance(here, loc)
        travel = unit_travel_seconds(distance, slowest_base, world_speed,
                                     unit_speed) * 1000
        if travel < need_ms:
            continue
        fits.append((vid in attacked, distance, vid, loc))
    fits.sort()
    return [(vid, loc) for _, _, vid, loc in fits]


# -- storage --------------------------------------------------------------------

def _path(path=None):
    return path or FileManager.get_path(DODGE_FILE)


def load_dodges(path=None):
    return attack_scheduler.load_schedule(path=_path(path))


def _update(mutator, path=None):
    return attack_scheduler.update(mutator, path=_path(path))


def _patch(dodge_id, path=None, **fields):
    def mut(entries):
        for e in entries:
            if e.get("id") == dodge_id:
                e.update(fields)
    _update(mut, path)


def _get(dodge_id, path=None):
    for e in load_dodges(path):
        if e.get("id") == dodge_id:
            return e
    return None


def _event(dodge_id, message, path=None):
    logger.info("[%s] %s", dodge_id, message)
    stamp = time.strftime("%H:%M:%S")

    def mut(entries):
        for e in entries:
            if e.get("id") == dodge_id:
                events = e.setdefault("events", [])
                events.append("%s %s" % (stamp, message))
                del events[:-30]
    _update(mut, path)


def _finish(dodge_id, status, result, path=None, notify=True, **fields):
    _patch(dodge_id, path=path, status=status, result=result,
           finished=int(time.time()), **fields)
    _event(dodge_id, "%s: %s" % (status, result), path=path)
    if notify:
        entry = _get(dodge_id, path) or {}
        Notification.send("TWB dodge %s (village %s): %s"
                          % (status, entry.get("village_id", "?"), result),
                          category="attack")


def cancel(dodge_id, path=None):
    """The dashboard's cancel button. A planned dodge is dropped (and its
    attacks are not planned again, until restore() takes the entry back); one
    that is out is brought home now - which may be before the hit, and the
    page says so."""
    def mut(entries):
        for e in entries:
            if e.get("id") != dodge_id:
                continue
            if e.get("status") == "planned":
                e["status"] = "cancelled"
                e["result"] = "cancelled from the dashboard before it left"
                e["finished"] = int(time.time())
                return "cancelled"
            if e.get("status") == "out":
                e["recall_now"] = True
                return "recall_requested"
        return None
    return _update(mut, path)


def restorable(entry, now_ms=None):
    """Can this cancelled dodge still be planned again?

    A cancel is not an undo button by itself: the entry stays in the queue and
    keeps its attacks on replan's covered list, so nothing is dodged again
    until the entry is gone. It is only worth taking back while at least one of
    its attacks has not landed yet, with enough left of it to get the troops
    out (MIN_SEND_BEFORE_HIT_MS) - once they have all hit there is nothing to
    dodge, and the row stays as the record of what happened."""
    if entry.get("status") != "cancelled":
        return False
    hits = [h for h in entry.get("hits_ms") or [] if h]
    now = time.time() * 1000 if now_ms is None else now_ms
    return bool(hits) and max(hits) > now + MIN_SEND_BEFORE_HIT_MS


def restore(dodge_id, path=None):
    """Undo a cancel: drop the cancelled entry so its attacks are free again.

    Nothing is planned here. The entry simply stops covering its attacks, and
    the runner's next replan (REPLAN_SECONDS) builds the dodge from the names
    as they stand at that moment - an attack renamed or recalled meanwhile is
    not dodged, and one that has landed is left out. Returns "restored", or
    None when the id is unknown or too late to be worth planning again."""
    def mut(entries):
        for i, e in enumerate(entries):
            if e.get("id") != dodge_id:
                continue
            if not restorable(e):
                return None
            del entries[i]
            return "restored"
        return None
    return _update(mut, path)


def prune(max_age=86400, path=None):
    now = int(time.time())

    def mut(entries):
        entries[:] = [
            e for e in entries
            if e.get("status") in ACTIVE
            or now - int(e.get("finished", e.get("created", now))) < max_age
        ]
    _update(mut, path)


# -- cache readers ------------------------------------------------------------------

def _load_incomings():
    out = []
    try:
        names = FileManager.list_directory("cache/incomings", ends_with=".json")
    except Exception:
        return out
    for name in names:
        entry = FileManager.load_json_file("cache/incomings/%s" % name)
        if isinstance(entry, dict):
            out.append(entry)
    return out


def _managed():
    """{village_id: (location, troops)} for every managed village."""
    out = {}
    try:
        names = FileManager.list_directory("cache/managed", ends_with=".json")
    except Exception:
        return out
    for name in names:
        entry = FileManager.load_json_file("cache/managed/%s" % name) or {}
        loc = (entry.get("public") or {}).get("location")
        if isinstance(loc, list) and len(loc) == 2:
            out[name[:-len(".json")]] = (
                [int(loc[0]), int(loc[1])], entry.get("troops") or {})
    return ownership.present(out)


# -- the runner -------------------------------------------------------------------

def replan(settings, now_ms, path=None):
    """Bring the stored plan in line with the tagged incomings as they stand.

    Dodges that already left are never touched. Planned ones are rebuilt from
    scratch each time - an attack can be tagged, untagged or recalled at any
    moment - keeping each one's id when its first attack is unchanged, so the
    dashboard's rows stay put."""
    incomings = _load_incomings()
    cancel_window = csnipe._cancel_window_ms()
    by_id = {str(i.get("command_id")): i for i in incomings}
    speeds = load_world_speeds()
    fresh_warnings = []   # (village, text) for dodges planned this pass

    def mut(entries):
        busy, covered, planned = {}, set(), {}
        for e in entries:
            status = e.get("status")
            if status == "planned":
                planned[(e["village_id"], e["incoming_ids"][0])] = e
                continue
            if status != "untagged":
                # "untagged" is the one finished status that leaves its attacks
                # free to be planned again: the name was taken away, and
                # putting it back has to arm the dodge once more.
                covered.update(e.get("incoming_ids") or [])
            if status == "out":
                vid = str(e["village_id"])
                busy[vid] = max(busy.get(vid, 0), int(e.get("return_ms", 0)))
        fresh = plan(incomings, settings, now_ms, cancel_window,
                     busy_until=busy, covered=covered)
        keep = [e for e in entries if e.get("status") != "planned"]
        for f in fresh:
            old = planned.get((f["village_id"], f["incoming_ids"][0]))
            # A name the flight time rules out - above all the "Ram" that can
            # only be a noble, where dodging hands the noble an empty village.
            # Not refused (it may be meant), but said, once, where it is seen.
            warnings = []
            for cid in f["incoming_ids"]:
                w = incoming_tag_warning(by_id.get(cid) or {}, speeds)
                if w:
                    warnings.append(w["text"])
            f["warnings"] = warnings
            if old:
                # Same dodge, possibly with an attack added or dropped: keep
                # its id, attempts and log, take the new timing.
                new_warnings = [w for w in warnings
                                if w not in (old.get("warnings") or [])]
                old.update(f)
                f = old
            else:
                f["id"] = "dg%x%s" % (int(time.time() * 1000) & 0xffffffff,
                                      f["incoming_ids"][0][-4:])
                f["created"] = int(time.time())
                new_warnings = warnings
            if f["status"] == "planned":
                fresh_warnings.extend((f["village_id"], w) for w in new_warnings)
            if f["status"] == "skipped":
                # A skip is final: recorded once, with its reason.
                f["finished"] = int(time.time())
                if not any(e.get("status") == "skipped"
                           and e.get("incoming_ids") == f["incoming_ids"]
                           for e in keep):
                    keep.append(f)
                    Notification.send(
                        "TWB dodge skipped (village %s): %s"
                        % (f["village_id"], f["result"]), category="attack")
                continue
            keep.append(f)
        entries[:] = keep
        return len([f for f in fresh if f["status"] == "planned"])

    # Recalled or untagged attacks simply drop out of `incomings`, and with
    # them the planned dodge that was waiting for them.
    planned = _update(mut, path)
    # Sent after the file lock is released: a slow Telegram call must not hold
    # up the dashboard.
    for vid, text in fresh_warnings:
        Notification.send("TWB dodge warning (village %s): the attack %s. "
                          "Dodging it lets it land on an empty village - "
                          "cancel the dodge on the Defense page if that is "
                          "not what you want." % (vid, text), category="attack")
    return planned


def _check_tags(wrapper, entry, settings, path):
    """Read the attack names once more, just before the troops leave.

    The cached names are up to a poll cycle old (5-10 minutes), and the name is
    the arming: tactics change, and a "DODGE THIS" that has meanwhile become a
    "DODGE KEEP" - or a name with no trigger at all, because this one should be
    blocked after all - has to reach the dodge before it leaves, not after. So
    the incomings page is read once more here and the names as they now stand
    decide what goes out.

    An attack that lost its trigger drops out of the dodge, and when none is
    left the dodge does not go at all. An attack the page does not list
    (recalled, already landed, or simply on a page this read did not cover)
    keeps the name it was planned with: a dodge too many costs a walk, a dodge
    too few costs the troops.

    This is the incoming poller's own page read, so the refreshed names land
    in the shared cache for the dashboard and the next replan too. It leaves
    the villages overview on the incomings view until the poller's next pass
    puts it back - one cosmetic screen, not worth a second request while an
    attack is landing.

    Returns (go, reason). The entry is patched - in the file and in the
    caller's dict - with the names as they now are.
    """
    did = entry["id"]
    ids = [str(c) for c in entry.get("incoming_ids") or []]
    hits = dict(zip(ids, entry.get("hits_ms") or []))
    planned = dict(entry.get("modes") or {})
    try:
        commands = IncomingManager(village_id=entry["village_id"],
                                   wrapper=wrapper).update_incomings()
    except Exception as exc:
        logger.debug("[%s] tag re-read crashed: %s", did, exc)
        commands = None
    if commands is None:
        # Logged out, captcha, or the request failed. This dodge was armed by a
        # name that really was there; a page we cannot read is no reason to
        # leave the troops standing in the hit.
        _event(did, "could not re-read the attack names - going with the "
               "names as they were", path=path)
        return True, None

    on_page = {str(c.get("command_id")) for c in commands}
    # The refreshed cache, not the parsed page: it carries the dashboard tag
    # too, which arms a dodge just as the in-game name does.
    fresh = {str(i.get("command_id")): i for i in _load_incomings()}
    modes, dropped, missing = {}, [], []
    for cid in ids:
        if cid not in on_page:
            missing.append(cid)
            modes[cid] = planned.get(cid) or "full"
            continue
        mode = dodge_mode(fresh.get(cid) or {}, settings)
        if mode:
            modes[cid] = mode
        else:
            dropped.append(cid)
    if missing:
        _event(did, "%d attack%s of this dodge %s no longer on the incomings "
               "page (recalled, or already landed) - dodging for %s anyway"
               % (len(missing), "" if len(missing) == 1 else "s",
                  "is" if len(missing) == 1 else "are",
                  "it" if len(missing) == 1 else "them"), path=path)
    if not modes:
        return False, ("renamed since it was planned: %s, so the troops stay "
                       "home" % ("the attack no longer carries the trigger"
                                 if len(ids) == 1 else
                                 "none of the %d attacks carries the trigger"
                                 % len(ids)))

    surviving = [cid for cid in ids if cid in modes]
    keep = keep_units(settings) \
        if all(m == "keep" for m in modes.values()) else None
    fields = {
        "incoming_ids": surviving,
        "hits_ms": [hits[cid] for cid in surviving if cid in hits]
                   or list(entry.get("hits_ms") or []),
        "modes": modes,
        "keep": keep,
        "tags_checked_at": int(time.time() * 1000),
    }
    if dropped:
        # The trip keeps the timing it was planned with: it was built around
        # the whole cluster, and coming home later than strictly needed is the
        # harmless half of being wrong.
        _event(did, "%d attack%s renamed out of the trigger and dropped from "
               "this dodge" % (len(dropped), "" if len(dropped) == 1 else "s"),
               path=path)
    if keep != (entry.get("keep") or None):
        _event(did, "renamed since it was planned: %s" % (
            "a blocker stays home (%s)" % ", ".join(
                "%d %s" % (n, u) for u, n in keep.items()) if keep
            else "no blocker stays home, everything leaves"), path=path)
    entry.update(fields)
    _patch(did, path=path, **fields)
    return True, None


def _send(wrapper, clock, entry, settings, path):
    """Take the village's troops out as support to one of our own villages.
    Returns True when the dodge is out (and its cancel planned)."""
    did = entry["id"]
    vid = str(entry["village_id"])
    if time.time() * 1000 - int(entry.get("tags_checked_at") or 0) \
            > TAG_RECHECK_TTL_MS:
        go, reason = _check_tags(wrapper, entry, settings, path)
        if not go:
            # Your own rename did this, so the row says it and Telegram does
            # not. The attacks stay uncovered: rename one back and the next
            # poll plans a new dodge for it.
            _finish(did, "untagged", reason, path=path, notify=False)
            return False
    managed = _managed()
    if vid not in managed:
        _finish(did, "failed", "the village is not in the bot's cache yet - "
                "let the bot run it once", path=path)
        return False
    here, troops = managed[vid]
    world_speed, unit_speed, base_speeds = load_world_speeds()
    # The slowest unit standing at home sets the pace. The snapshot can be a
    # few minutes old; the server's own travel time is checked again below.
    home_units = [u for u, n in troops.items()
                  if u in base_speeds and _int(n) > 0 and u != "militia"]
    slowest = max((base_speeds[u] for u in home_units),
                  default=base_speeds.get("spear", 18))
    now = clock.server_now_ms() if clock.offset_ms is not None else time.time() * 1000
    return_ms = int(entry["return_ms"])
    need = needed_travel_ms(max(now, entry["send_at_ms"] - SEND_EARLY_MS), return_ms)
    attacked = {str(i.get("target_id")) for i in _load_incomings()
                if (_hit_ms(i) or 0) > now}
    locations = {v: loc for v, (loc, _) in managed.items()}
    targets = pick_destinations(vid, locations, attacked, slowest,
                                (world_speed, unit_speed), need)
    if not targets:
        _event(did, "no village of yours is far enough away for the cancel "
               "to catch the troops walking (needs %d min at the slowest "
               "unit's pace)" % (need // 60000 + 1), path=path)
        return False

    units = {u: "all" for u in attack_scheduler.UNIT_KEYS}
    keep = entry.get("keep") or None
    last_err = None
    for tvid, (tx, ty) in targets[:MAX_TARGET_TRIES]:
        confirm, duration, err = attack_scheduler.prepare_command(
            wrapper, vid, tx, ty, units, support=True, clock=clock, keep=keep)
        if err and "only scouts" in err:
            confirm, duration, err = attack_scheduler.prepare_command(
                wrapper, vid, tx, ty, {"spy": "all"}, support=True, clock=clock,
                keep=keep)
        if err and "no troops at home" in err and entry.get("was_out"):
            # Taken for never having left, but they are not home either: the
            # list we looked in was incomplete. They are out after all.
            _patch(did, path=path, was_out=None, **entry["was_out"])
            _event(did, "the troops are out after all", path=path)
            return True
        if err and "no troops at home" in err:
            _finish(did, "done", "nothing at home to dodge with", path=path,
                    notify=False)
            return False
        if err and "nothing the command asks for" in err:
            # Nothing sendable is standing here. With a blocker configured that
            # is the blocker holding everything back; without one it is a unit
            # the dodge cannot move anyway (militia). Either way the troops are
            # not going anywhere, so retrying only spends rally-point requests
            # on a village that has nothing to give.
            _finish(did, "done",
                    "only the blocker is home - nothing left to dodge with, "
                    "it all stays" if keep else "nothing at home to dodge with",
                    path=path, notify=False)
            return False
        if err:
            # Usually the destination is the problem, not the troops: the
            # nearest village fell minutes ago and the game refuses support to
            # another tribe (2026-11-04, a full off died because all three
            # retries went to the same lost village). Try the next one.
            _event(did, "could not prepare the send to %s|%s: %s - trying the "
                   "next village" % (tx, ty, err), path=path)
            last_err = err
            continue
        now = clock.server_now_ms()
        if duration * 1000 < needed_travel_ms(now, return_ms):
            _event(did, "%s|%s is only %ds away for the troops at home - "
                   "trying the next village" % (tx, ty, duration), path=path)
            continue
        latest = get_first_hit(entry) - MIN_SEND_BEFORE_HIT_MS
        if now > latest:
            _finish(did, "failed", "too late to leave before the hit - the "
                    "troops are still home", path=path)
            return False
        fired_at = clock.server_now_ms()
        # Until the command has been read back this is all there is to go on:
        # enough to plan the cancel, and to look the command up again for it.
        send_low = fired_at - 1000
        send_high = fired_at + int(clock.rtt * 1000) + 1000
        # Written down before the launch: should the bot be stopped right now,
        # the next one finds the troops out and brings them home.
        out = {"status": "out", "launching": True, "missing": 0, "outgoing_id": None,
               "cancel_url": None, "cancel_retry_at_ms": 0,
               "send_ms": int(send_low), "travel_seconds": int(duration),
               "cancel_at_ms": int(csnipe._plan_cancel(send_low, send_high, return_ms)[0]),
               "target": {"id": tvid, "x": tx, "y": ty}}
        _patch(did, path=path, **out)
        ok, msg = attack_scheduler.fire_command(wrapper, vid, confirm,
                                                expect="support")
        if not ok and msg == attack_scheduler.NO_ANSWER:
            # It may well have left. It stays "out" until the rally point says
            # otherwise (_find_launched), which is a matter of seconds.
            _event(did, "the launch to %s|%s got no answer - looking whether it left"
                   % (tx, ty), path=path)
            return True
        if not ok:
            # The game may have made a command anyway; never leave the troops
            # walking without a planned cancel.
            stray_id, _, stray = csnipe._locate_outgoing(
                wrapper, clock, vid, tx, ty, fired_at + duration * 1000,
                known=csnipe.recorded_ids())
            done = csnipe.recall_or_keep_trying(
                wrapper, vid, stray_id, stray, fired_at,
                "the dodge of village %s to %s|%s" % (vid, tx, ty)) if stray else ""
            _patch(did, path=path, status="planned", launching=False)
            _event(did, "send refused: %s%s" % (
                msg, " (the command it made: %s)" % done if stray else ""),
                path=path)
            return False
        command_id, arrival_ms, cancel_url = csnipe.locate_sent(
            wrapper, clock, vid, tx, ty, fired_at + duration * 1000,
            known=csnipe.recorded_ids())
        if arrival_ms is not None:
            send_low = send_high = arrival_ms - duration * 1000
        if not cancel_url:
            _event(did, "could not find the command yet - looking again for the "
                   "cancel", path=path)
        cancel_at, _, k = csnipe._plan_cancel(send_low, send_high, return_ms)
        _patch(did, path=path, status="out", launching=command_id is None,
               send_ms=int(send_low),
               outgoing_id=command_id, cancel_url=cancel_url,
               cancel_at_ms=int(cancel_at),
               return_planned_ms=int(send_low + 2000 * k),
               travel_seconds=int(duration),
               target={"id": tvid, "x": tx, "y": ty})
        _event(did, "out: everything at home%s left as support to %s|%s "
               "(%d min walk) - cancel in %ds, back at %s"
               % (" except the blocker (%s)" % ", ".join(
                   "%d %s" % (n, u) for u, n in keep.items()) if keep else "",
                  tx, ty, duration // 60, (cancel_at - clock.server_now_ms()) // 1000,
                  _clock_text(send_low + 2000 * k)), path=path)
        return True
    if last_err:
        _event(did, "none of the nearest villages took the troops (last: %s)"
               % last_err, path=path)
        return False
    _event(did, "none of the nearest villages is far enough away for the "
           "troops at home", path=path)
    return False


def _find_launched(wrapper, clock, entry, path):
    """Look up a dodge whose launch was never read back (a lost request, or the
    bot was stopped in between). Not there three times running means that it
    never left, and the dodge is planned again."""
    did, target = entry["id"], entry["target"]
    page = clock.sync(wrapper, "game.php?village=%s&screen=overview" % entry["village_id"])
    if not csnipe._is_game_page(page):
        return _patch(did, path=path, find_at_ms=int(time.time() * 1000 + CANCEL_RETRY_MS))
    travel = int(entry["travel_seconds"]) * 1000
    command_id, arrival_ms, cancel_url = csnipe._locate_outgoing(
        wrapper, clock, entry["village_id"], target["x"], target["y"],
        int(entry["send_ms"]) + 1000 + travel, known=csnipe.recorded_ids())
    if command_id:
        found = {"launching": False, "outgoing_id": command_id, "cancel_url": cancel_url}
        if arrival_ms is not None:
            sent = arrival_ms - travel
            found["send_ms"] = int(sent)
            found["cancel_at_ms"] = int(csnipe._plan_cancel(
                sent, sent, int(entry["return_ms"]))[0])
        _event(did, "found the command that is out", path=path)
        return _patch(did, path=path, **found)
    missing = int(entry.get("missing") or 0) + 1
    if missing < 3:
        return _patch(did, path=path, missing=missing,
                      find_at_ms=int(time.time() * 1000 + 1500))
    _event(did, "the troops never left - planning it again", path=path)
    was_out = {k: entry.get(k) for k in ("status", "send_ms", "cancel_at_ms", "target",
                                         "travel_seconds")}
    return _patch(did, path=path, status="planned", launching=False, missing=0,
                  retry_at_ms=0, was_out=was_out)


def _cancel_failed(entry, path, why="it did not get through"):
    """The cancel did not work this time. The troops are only lost to the other
    village once the game's cancel window closes, so until then the dodge stays
    out and is tried again in a moment - without holding up the other dodges."""
    did, target = entry["id"], entry.get("target") or {}
    where = "%s|%s" % (target.get("x"), target.get("y"))
    until = int(entry.get("send_ms") or 0) + csnipe._cancel_window_ms()
    if time.time() * 1000 > until:
        Notification.alert(
            "TWB dodge: village %s could NOT be recalled - its troops will arrive "
            "as support in %s and stay there until you recall them by hand."
            % (entry["village_id"], where))
        return _finish(did, "failed", "the cancel failed until its window closed - the "
                       "troops will arrive as support in %s and stay there until "
                       "you recall them" % where, path=path, notify=False)
    if not entry.get("cancel_retry_at_ms"):
        _event(did, "could not cancel (%s) - trying again until %s"
               % (why, _clock_text(until)), path=path)
        Notification.alert("TWB dodge: could not recall village %s from %s yet. "
                           "Trying until %s." % (entry["village_id"], where,
                                                 _clock_text(until)))
    _patch(did, path=path, cancel_retry_at_ms=int(time.time() * 1000 + CANCEL_RETRY_MS))


def _cancel(wrapper, clock, entry, path):
    did = entry["id"]
    recall = bool(entry.get("recall_now"))
    if not recall and clock.offset_ms is not None:
        clock.sleep_until(int(entry["cancel_at_ms"]), lead=False)
    elif not recall:
        # No server clock to wait by (the sync above failed too). The runner
        # only gets here once the moment is due by the host clock, and a cancel
        # a second early costs a couple of seconds of the trip - a cancel that
        # never fires costs the troops a walk to the far end of the map.
        _event(did, "cancelling on the host clock: the server clock could "
               "not be read", path=path)
    target = entry.get("target") or {}
    send = int(entry.get("send_ms") or 0)

    def find():
        if target.get("x") is None:
            return None, None
        cid, _, url = csnipe._locate_outgoing(
            wrapper, clock, entry["village_id"], target["x"], target["y"],
            send + int(entry.get("travel_seconds") or 0) * 1000,
            known=csnipe.recorded_ids())
        return cid, url

    cancelled = csnipe.recall(wrapper, entry["village_id"], entry.get("outgoing_id"),
                              entry.get("cancel_url"), tries=1, find=find)
    if not cancelled:
        return _cancel_failed(entry, path)
    back = send + 2000 * max(0, int(cancelled) // 1000 - send // 1000)
    # The cancel page is not proof (it renders a return the real event does
    # not follow - see csnipe); the returning command in the village's list is.
    confirmed = False
    if target.get("x") is not None:
        _, back_ms, _ = csnipe._locate_outgoing(
            wrapper, clock, entry["village_id"], target["x"], target["y"], back)
        if back_ms is not None:
            back, confirmed = back_ms, True
    if not confirmed:
        _event(did, "could not read the returning command back; the return "
               "time below is worked out, not read", path=path)
    if recall:
        return _finish(did, "done", "recalled from the dashboard - back at %s"
                       % _clock_text(back), path=path, notify=False,
                       return_actual_ms=int(back))
    late = back - int(entry["return_ms"])
    note = "" if late < 5000 else " (%ds later than planned - the runner was busy)" \
        % (late // 1000)
    _finish(did, "done", "cancelled - the troops are back at %s, %ds after "
            "the last hit%s" % (_clock_text(back),
                               (back - max(entry["hits_ms"])) // 1000, note),
            path=path, notify=False, return_actual_ms=int(back))


def get_first_hit(entry):
    return min(int(h) for h in entry.get("hits_ms") or [0])


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _clock_text(ms):
    return time.strftime("%H:%M:%S", time.localtime(ms / 1000.0))


class Runner:
    """One timeline for every dodge on the account. tick() does at most one
    action and says how long it may sleep; the thread in twb.py loops it."""

    def __init__(self, wrapper):
        self.wrapper = wrapper
        self.clock = GameClock()
        self.last_plan = 0.0
        self.last_prune = 0.0

    def now_ms(self):
        if self.clock.offset_ms is None:
            return time.time() * 1000
        return self.clock.server_now_ms()

    def tick(self, settings, path=None):
        now_wall = time.time()
        if now_wall - self.last_prune > 3600:
            prune(path=path)
            self.last_prune = now_wall
        if settings["enabled"] and now_wall - self.last_plan >= REPLAN_SECONDS:
            replan(settings, self.now_ms(), path=path)
            self.last_plan = now_wall
        entries = load_dodges(path)
        now = self.now_ms()

        # Cancels first when due: a dodge that is out has to come home no
        # matter what, and it is also the one thing that still runs with the
        # switch turned off.
        outs = [e for e in entries if e.get("status") == "out"
                and int(e.get("cancel_retry_at_ms") or 0) <= time.time() * 1000]
        for e in sorted(outs, key=lambda e: e.get("cancel_at_ms", 0)):
            if e.get("recall_now") or e.get("cancel_at_ms", 0) <= now + 1500:
                # A dodge that was out when the bot restarted meets a runner
                # whose clock has never been read - the sync belongs to the
                # send, and this dodge was sent by the process before. Read it
                # here too, or the cancel cannot be timed at all.
                if self.clock.offset_ms is None:
                    try:
                        self.clock.sync(
                            self.wrapper, "game.php?village=%s&screen=overview"
                            % e["village_id"])
                    except Exception as exc:
                        logger.debug("clock sync before cancel failed: %s", exc)
                    if self.clock.offset_ms is None:
                        # Keep trying: the cancel is due for minutes, and the
                        # troops only come home if it goes out at all.
                        _cancel_failed(e, path, "the server clock could not be read")
                        return 0.2
                try:
                    _cancel(self.wrapper, self.clock, e, path)
                except Exception as exc:
                    logger.exception("dodge %s cancel crashed", e.get("id"))
                    _cancel_failed(e, path, str(exc) or type(exc).__name__)
                return 0.2

        for e in outs:
            if e.get("launching") and e.get("target") \
                    and int(e.get("find_at_ms") or 0) <= time.time() * 1000:
                try:
                    _find_launched(self.wrapper, self.clock, e, path)
                except Exception as exc:
                    logger.exception("dodge %s lookup crashed", e.get("id"))
                    _patch(e["id"], path=path,
                           find_at_ms=int(time.time() * 1000 + CANCEL_RETRY_MS))
                    _event(e["id"], "could not look the command up: %s" % exc, path=path)
                return 0.2

        if not settings["enabled"]:
            # Switched off: nothing new leaves. Planned dodges are dropped so
            # the page does not promise what will not happen.
            if any(e.get("status") == "planned" for e in entries):
                def mut(items):
                    items[:] = [x for x in items if x.get("status") != "planned"]
                _update(mut, path)
            return 2.0

        planned = sorted((e for e in entries if e.get("status") == "planned"),
                         key=lambda e: e["send_at_ms"])
        for backlog, e in enumerate(planned):
            due = e["send_at_ms"] - SEND_EARLY_MS - SEND_EARLY_PER_BACKLOG_MS * backlog
            due = max(due, int(e.get("retry_at_ms") or 0))
            if due > now:
                continue
            attempts = int(e.get("attempts", 0)) + 1
            _patch(e["id"], path=path, attempts=attempts,
                   retry_at_ms=int(now + RETRY_SPACING_MS))
            try:
                if self.clock.offset_ms is None:
                    self.clock.sync(self.wrapper, "game.php?village=%s&screen=overview"
                                    % e["village_id"])
                sent = _send(self.wrapper, self.clock, e, settings, path)
            except Exception as exc:
                logger.exception("dodge %s send crashed", e.get("id"))
                _event(e["id"], "send crashed: %s" % exc, path=path)
                sent = False
            if not sent:
                current = _get(e["id"], path) or {}
                if current.get("status") == "planned" and (
                        attempts >= MAX_SEND_ATTEMPTS
                        or self.now_ms() > get_first_hit(e) - MIN_SEND_BEFORE_HIT_MS):
                    _finish(e["id"], "failed", "could not get the troops out "
                            "(%d attempts) - they are still home for the hit"
                            % attempts, path=path)
            return 0.2

        # Nothing due: sleep until the next thing that is, at most 2s so new
        # tags and cancel requests from the dashboard are picked up.
        wake = [e["cancel_at_ms"] for e in outs] + [
            max(e["send_at_ms"] - SEND_EARLY_MS - SEND_EARLY_PER_BACKLOG_MS * i,
                int(e.get("retry_at_ms") or 0))
            for i, e in enumerate(planned)]
        if not wake:
            return 2.0
        return max(0.2, min(2.0, (min(wake) - 1500 - now) / 1000.0))
