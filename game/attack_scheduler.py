"""
Scheduled (timed) attacks.

The Attack tab lets you queue an attack to land at a chosen time; this module
stores those commands and fires them. Scheduling is by *arrival* time: the send
moment is arrival - travel_time, computed when the command is created. A
background thread in the bot process (twb.py) watches the queue and runs the
send when each command is due.

Precision: only the final launch request is time-critical - the open and confirm
steps run during the pre-stage window - and it is aimed on the game's own clock,
which is read for free off the rally-point page while the command is prepared.
The game computes travel as a whole number of seconds, so a command's arrival
carries the milliseconds of its send: an arrival can be asked for to the
millisecond and is hit to within the send jitter (tens of ms on a fast host, plus
whatever sched_lead_seconds is set to). With no clock reading available it falls
back to the host clock, which is only as good as that clock, i.e. about a second.
This is enough to order a nuke in front of its nobles; a cancel snipe still wants
game/csnipe.py, which measures and re-fires rather than aiming once.

A command may carry `waves`: several unit splits that must leave together, which
is how a noble train is sent (one noble per wave, so the loyalty drops in one
uninterruptible sequence). Every wave is prepared during the pre-stage window and
only the launch requests are left for the send moment, so the waves leave a
single round-trip apart rather than a whole rally-point sequence apart.

The queue file is shared by two processes (the bot writes statuses, the web
dashboard appends/cancels), so every read-modify-write goes through update():
a cross-process file lock around an atomic replace. Due commands are *claimed*
(pending -> sending) under that lock before sending, so a command is launched by
exactly one caller even if two run at once.
"""
import json
import logging
import os
import random
import re
import time
import uuid

from core.extractors import Extractor
from core.filemanager import FileManager
from core.notification import Notification
from core.server_clock import GameClock

try:
    import fcntl  # POSIX only; absent on Windows
except ImportError:  # pragma: no cover
    fcntl = None

SCHEDULE_FILE = "cache/scheduled_attacks.json"

# Units the rally point form accepts, in a stable order.
UNIT_KEYS = [
    "spear", "sword", "axe", "archer", "spy", "light", "marcher",
    "heavy", "ram", "catapult", "knight", "snob",
]

logger = logging.getLogger("AttackScheduler")


# How early (seconds) to claim a command and run the open+confirm steps before
# its send moment, so only the final fast launch request remains to time. Must
# comfortably exceed the open+confirm round-trips.
PRESTAGE_SECONDS = 15
# This process, written on everything it claims. A command still being worked on
# by another id was left behind by a bot that is gone: see recover().
RUN_ID = uuid.uuid4().hex
# Compensation (seconds) for the launch request's own one-way latency: fire this
# much before the computed launch moment so troops actually leave on time. Tune
# to roughly your ping to the game server (observed near-zero on a fast host, so
# 0.0 lands on target; raise it if attacks land late, lower if they land early).
NETWORK_LEAD = 0.0
# Human-pacing gap (seconds) inserted BETWEEN the open and confirm prep steps of a
# timed send. Timed sends run on a priority_mode wrapper, which strips the normal
# 3-7s pacing so the final launch can fire instantly; without this, open+confirm
# would hit the server back-to-back with only network latency between them - an
# unnatural signature bot detection watches for on the (heavily-scrutinised)
# attack path. This gap runs entirely inside the pre-stage window, well before the
# launch, so it NEVER affects arrival accuracy - only the launch request is
# time-critical. Keep the max comfortably under PRESTAGE_SECONDS.
PREP_JITTER_MIN = 0.4
PREP_JITTER_MAX = 1.8

# How far the server-clock aim may move a launch away from the host-clock aim
# before it is treated as a misreading rather than clock drift. The host has
# never been more than a fraction of a second off the game server, so anything
# past this is a bad game_state reading, and a bad reading must not be able to
# throw a command out by minutes. Beyond it the host clock is used, i.e. exactly
# what the scheduler did before it could read the server's clock at all.
MAX_CLOCK_CORRECTION = 3.0

# Extra pre-stage seconds per follow-up wave: every wave needs its own
# open+confirm round trip (plus the human-pacing gap between them) before any of
# them can be fired, and all of that has to be done before the launch moment.
PRESTAGE_PER_WAVE = 12


# Re-read the server clock this long before each launch, on the connection the
# launch then uses. The pre-stage reading is ~15s old by the launch and was
# taken over rally-point pages whose round trips say little about the bare
# launch request; aimed on it, a noble landed 72ms early on 2026-11-13, while
# the noble-spam sender (fresh reading just before the send) landed within
# ~15ms all evening.
PRESYNC_SECONDS = 3.0
# The game processes one player's sends at least 100ms apart, whatever village
# or target (measured on nl116, 2026-11-12): a send queued closer than this to
# another lands 100ms late. Kept a little wider for the jitter.
SEND_SPACING_MS = 150
# Landings read back after a send tune the next launches (median of the recent
# ones), the way the snipe engine does. Only a sample is read back - each costs
# two requests - so at most one per this many seconds.
CALIBRATION_FILE = "cache/sched_calibration.json"
CALIBRATION_SAMPLES = 15
CALIBRATION_MAX_AGE = 3 * 3600
CALIBRATION_CAP_MS = 300
READBACK_EVERY_SECONDS = 60


def calibration_lead_ms(samples, now, network_lead=0.0):
    """Extra lead in ms (positive = fire earlier) from recent landings. Pure.

    Each sample's raw_ms is how late that send landed with no lead at all; the
    median of the recent ones becomes the total lead, less what network_lead
    already gives. No recent samples: 0, the configured lead alone."""
    recent = [x for x in samples or []
              if now - x.get("when", 0) <= CALIBRATION_MAX_AGE
              and abs(x.get("raw_ms", 0)) <= CALIBRATION_CAP_MS]
    recent = sorted(recent, key=lambda x: x["when"])[-CALIBRATION_SAMPLES:]
    if not recent:
        return 0.0
    raws = sorted(x["raw_ms"] for x in recent)
    mid = len(raws) // 2
    median = raws[mid] if len(raws) % 2 else (raws[mid - 1] + raws[mid]) / 2.0
    return median - network_lead * 1000.0


def _calibration():
    data = FileManager.load_json_file(CALIBRATION_FILE) or {}
    return data.get("samples") or [], data.get("last_readback", 0)


def _record_landing(raw_ms, now):
    samples, _ = _calibration()
    samples = (samples + [{"when": now, "raw_ms": raw_ms}])[-50:]
    FileManager.save_json_file({"samples": samples, "last_readback": now},
                               CALIBRATION_FILE)


def readback_due(now):
    """Whether this send should be read back (a sample every READBACK_EVERY_SECONDS)."""
    _, last = _calibration()
    return now - (last or 0) >= READBACK_EVERY_SECONDS


def send_conflicts(send_ms, others_ms, spacing=SEND_SPACING_MS):
    """The other send moments within `spacing` ms of this one. Pure."""
    return [o for o in others_ms if o is not None and abs(o - send_ms) < spacing]


def command_prestage(command, lead=PRESTAGE_SECONDS):
    """Seconds before its send moment that this command must be claimed.

    A train resolved at send time may come out a wave or two bigger than it
    looked when it was queued (a noble finished in the meantime), so it budgets
    for `train.max_waves` - and never grows past what was budgeted here, or the
    extra open+confirm round trips would push the launch past its moment.
    """
    spec = command.get("train") or {}
    planned = max(len(command.get("waves") or []), int(spec.get("max_waves") or 0))
    return lead + max(0, planned - 1) * PRESTAGE_PER_WAVE


def _resolve(path):
    """Absolute path of the queue file. None -> the bot's world-aware default."""
    return path or FileManager.get_path(SCHEDULE_FILE)


def _read(path):
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError):
        return []
    commands = data.get("commands") if isinstance(data, dict) else None
    return commands if isinstance(commands, list) else []


def _write_atomic(path, commands):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump({"commands": commands}, f, indent=2, sort_keys=False)
    os.replace(tmp, path)  # atomic on POSIX, so readers never see a partial file


class _Lock:
    """Cross-process exclusive lock on <path>.lock (no-op without fcntl)."""

    def __init__(self, path):
        self.lockpath = path + ".lock"
        self.fh = None

    def __enter__(self):
        if fcntl is None:
            return self
        os.makedirs(os.path.dirname(self.lockpath), exist_ok=True)
        self.fh = open(self.lockpath, "w")
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if self.fh is not None:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
            self.fh.close()
            self.fh = None


def update(mutator, path=None):
    """Atomically read -> mutate -> write the queue under the cross-process lock.

    `mutator(commands)` edits the list in place; its return value is passed back
    to the caller (e.g. the claimed commands, or a changed flag)."""
    path = _resolve(path)
    with _Lock(path):
        commands = _read(path)
        result = mutator(commands)
        _write_atomic(path, commands)
    return result


def load_schedule(path=None):
    """Current queue (always a list). Reads are lock-free: writes are atomic."""
    return _read(_resolve(path))


def add_command(entry, path=None):
    """Append a new scheduled command and return it (with an assigned id)."""
    entry.setdefault("id", uuid.uuid4().hex[:12])
    entry.setdefault("status", "pending")
    entry.setdefault("created", int(time.time()))
    update(lambda commands: commands.append(entry), path)
    return entry


def cancel_command(command_id, path=None):
    """Mark a pending command cancelled. Returns True if one was changed."""
    def mut(commands):
        changed = False
        for c in commands:
            if c.get("id") == command_id and c.get("status") == "pending":
                c["status"] = "cancelled"
                c["finished"] = int(time.time())
                changed = True
        return changed
    return update(mut, path)


def cancel_commands(command_ids, path=None):
    """Mark every named pending command cancelled. Returns how many changed.

    One locked read-modify-write for the whole set: calling cancel_command in a
    loop would take the queue's lock once per command, and the point of a bulk
    cancel is that there are a lot of them.
    """
    wanted = {str(i) for i in (command_ids or [])}
    if not wanted:
        return 0

    def mut(commands):
        changed = 0
        for c in commands:
            if str(c.get("id")) in wanted and c.get("status") == "pending":
                c["status"] = "cancelled"
                c["finished"] = int(time.time())
                changed += 1
        return changed
    return update(mut, path)


def prune(max_age_done=86400, path=None):
    """Drop finished commands older than max_age_done so the file stays small."""
    now = int(time.time())

    def mut(commands):
        kept = [
            c for c in commands
            if c.get("status") in ("pending", "sending")
            or now - int(c.get("finished", c.get("created", now))) < max_age_done
        ]
        commands[:] = kept
    update(mut, path)


def next_send_ts(path=None, lead=PRESTAGE_SECONDS):
    """Earliest send moment among pending commands, or None when idle.

    A train needs a longer pre-stage than a single command (one open+confirm per
    wave), so its send moment is reported early by exactly that difference -
    that way a caller that wakes `lead` seconds before this still has time to
    prepare every wave.
    """
    pending = [c for c in load_schedule(path) if c.get("status") == "pending"]
    if not pending:
        return None
    return min(float(c.get("send_ts", 0)) - (command_prestage(c, lead) - lead)
               for c in pending)


# Once a command is prepared its launch should be seconds away; a longer wait
# means the game's travel time differs from the planned one.
MAX_PREPARED_WAIT = 180

# A pending command whose launch moment passed more than this long ago is
# dropped instead of sent late.
MAX_LATE_SECONDS = 120


def _group_landed(commands):
    """Per guard group with a `need`: how many of its tries were sent and kept
    (a try that landed outside its window was recalled and counts as failed)."""
    landed = {}
    for c in commands:
        g = c.get("guard") or {}
        if g.get("need") and g.get("group") and c.get("status") == "sent":
            landed[g["group"]] = landed.get(g["group"], 0) + 1
    return landed


def claim_due(path=None, lead=0.0, now=None):
    """Atomically move every due pending command to 'sending' and return them, so
    a command is claimed by exactly one caller (no double-send). One left in
    'sending' by a bot that was stopped is not touched here: see recover()."""
    now = now if now is not None else time.time()
    claimed, missed = [], []

    def mut(commands):
        landed = _group_landed(commands)
        for c in commands:
            status = c.get("status")
            g = c.get("guard") or {}
            if status == "pending" and g.get("need") \
                    and landed.get(g.get("group"), 0) >= int(g["need"]):
                # Tries on one target: enough of them already went and stayed.
                c["status"] = "cancelled"
                c["result"] = "not needed: %d of its group already sent" % landed[g["group"]]
                continue
            due = float(c.get("send_ts", 0)) - command_prestage(c, lead) <= now
            late = now - float(c.get("send_ts", 0))
            if status == "pending" and due and late > MAX_LATE_SECONDS:
                # Its launch moment is long gone (the bot was stopped, logged
                # out, or the queue was restored from an archive): sending now
                # would land hours or days off the plan, on targets that may
                # have changed hands since. Never fire it.
                c["status"] = "failed"
                c["result"] = "missed: its launch was %d min ago, not sent" % (late // 60)
                c["finished"] = int(now)
                missed.append(dict(c))
                continue
            if status == "pending" and due:
                c["status"] = "sending"
                c["claimed_at"] = int(time.time())
                c["claimed_by"] = RUN_ID
                c["launching"] = False
                claimed.append(dict(c))  # copy: caller reads it after the lock releases
    update(mut, path)
    if missed:
        Notification.alert("TWB: %s missed and not sent any more: %s" % (
            "a timed command was" if len(missed) == 1
            else "%d timed commands were" % len(missed), describe_all(missed)))
    return claimed


def describe(command):
    """A command in the words of a message."""
    return "%s of village %s on %s|%s (landing %s)" % (
        "support" if command.get("support") else
        "nobles" if has_noble(command) else "attack",
        command.get("origin_id"), command.get("target_x"), command.get("target_y"),
        time.strftime("%H:%M:%S", time.localtime(float(command.get("arrival_ts") or 0))))


def describe_all(commands, most=5):
    text = ", ".join(describe(c) for c in commands[:most])
    return text + (" and %d more" % (len(commands) - most) if len(commands) > most else "")


def has_noble(command):
    return any((units or {}).get("snob") for units in
               [command.get("units")] + list(command.get("waves") or []))


def recover(path=None):
    """Sort out what a bot that was stopped left in 'sending'. Once, at start.

    `launching` is written just before a launch. Without it the command never
    left, so it goes back in the queue (where one that is by now too late is
    dropped). With it nobody can know: sending it again could be the second
    time, so it is not, and you are asked to look."""
    unsure = []

    def mut(commands):
        for c in commands:
            if c.get("status") != "sending" or c.get("claimed_by") == RUN_ID:
                continue
            if c.get("claimed_by") and not c.get("launching"):
                c["status"] = "pending"
                continue
            c["status"] = "failed"
            c["finished"] = int(time.time())
            c["result"] = ("the bot was stopped around its launch - it may have left, "
                           "look in the rally point")
            unsure.append(dict(c))
    update(mut, path)
    if unsure:
        Notification.alert("TWB: the bot was stopped while sending %s. It may have "
                           "left or not - look in the rally point."
                           % describe_all(unsure))


def _mark_launching(command_id, path=None):
    def mut(commands):
        for c in commands:
            if c.get("id") == command_id:
                c["launching"] = True
    update(mut, path)


def _set_status(command_id, status, path=None, **extra):
    def mut(commands):
        for c in commands:
            if c.get("id") == command_id:
                c["status"] = status
                c["finished"] = int(time.time())
                c.update(extra)
    update(mut, path)




def has_all(units):
    """True when any unit count is the literal "all"."""
    return any(str(n).strip().lower() == "all" for n in (units or {}).values())


def resolve_all_units(units, home):
    """Replace every "all" with what `home` says is actually standing there.

    `home` is a {unit: count} reading of the village - the rally point's own
    numbers at send time, or the bot's last snapshot when this is only building
    a preview. Unit counts typed as numbers are left exactly as they are: the
    user asked for that many, and being short is the rally point's call to make.
    """
    home = home or {}
    out = {}
    for unit, count in (units or {}).items():
        if str(count).strip().lower() == "all":
            try:
                count = int(home.get(unit, 0) or 0)
            except (TypeError, ValueError):
                count = 0
        else:
            try:
                count = int(count)
            except (TypeError, ValueError):
                continue
        if count > 0:
            out[unit] = count
    return out


def fit_escort(escort, counts, followers):
    """Shrink the per-wave escort to what the village can actually spare.

    Only matters for a resolved-at-send-time train: the army that came home may
    be smaller than it was when the command was queued, and a train that lands
    with slightly thinner escorts still conquers - one that refuses to leave
    does not. Returns (escort, notes).
    """
    escort, notes = dict(escort or {}), []
    if followers <= 0:
        return {}, notes
    for unit, per_wave in sorted(escort.items()):
        have = counts.get(unit, 0)
        if per_wave * followers <= have:
            continue
        fits = have // followers
        notes.append("escort trimmed to %d %s per wave (only %d home)"
                     % (fits, unit, have))
        if fits > 0:
            escort[unit] = fits
        else:
            del escort[unit]
    return escort, notes


def split_train(units, mode="front", escort=None):
    """Split one stack into a noble train: N waves, exactly one noble each.

    A train exists because a village is only conquered when its loyalty is
    driven below zero, which takes several nobles, and because each noble must
    arrive in its own command. The waves land within a few hundred ms of each
    other, so the defender cannot snipe the gap between them.

    mode "front": the whole army rides with the first noble and every following
    noble takes only `escort` (the classic 25-50 light cavalry). Hits hardest,
    but a defender who snipes the first wave kills the stack.
    mode "even": every wave gets an equal share (1/N) of the army, remainders
    going to the first. Costs some punch, survives a snipe on any single wave.

    Returns (waves, error). `units` must be plain numbers by this point - an
    "all" entry is resolved against the rally point first (resolve_all_units),
    at schedule time for the preview and again just before sending.
    """
    units = dict(units or {})
    for unit, count in units.items():
        if str(count).strip().lower() == "all":
            return None, "'all' has to be resolved to a count before splitting"
    counts = {}
    for unit, count in units.items():
        try:
            count = int(count)
        except (TypeError, ValueError):
            continue
        if count > 0:
            counts[unit] = count

    nobles = counts.get("snob", 0)
    if nobles < 2:
        return None, "a noble train needs at least 2 nobles"

    escort = {u: int(n) for u, n in (escort or {}).items()
              if str(n).strip().isdigit() and int(n) > 0 and u != "snob"}

    if mode == "even":
        waves = []
        for index in range(nobles):
            wave = {"snob": 1}
            for unit, count in counts.items():
                if unit == "snob":
                    continue
                share = count // nobles
                if index == 0:
                    share += count % nobles  # remainder rides with the first
                if share > 0:
                    wave[unit] = share
            waves.append(wave)
        return waves, None

    # Front-loaded: the followers take their escort out of the same stack, so
    # the escort has to actually be in it.
    followers = nobles - 1
    for unit, per_wave in escort.items():
        needed = per_wave * followers
        if counts.get(unit, 0) < needed:
            return None, ("not enough %s for the escort: %d in the stack, %d needed "
                          "(%d per wave x %d following nobles)"
                          % (unit, counts.get(unit, 0), needed, per_wave, followers))

    first = {}
    for unit, count in counts.items():
        if unit == "snob":
            first["snob"] = 1
            continue
        left = count - escort.get(unit, 0) * followers
        if left > 0:
            first[unit] = left
    waves = [first]
    for _ in range(followers):
        wave = {"snob": 1}
        wave.update(escort)
        waves.append(wave)
    return waves, None


# What prepare_command says when a request did not get through, as opposed to the
# game refusing the command. Only these are worth asking again.
NO_RALLY_POINT = "could not open rally point"
NO_FORM = ("the rally point did not return a send form - "
           "check the session, not the village")
NO_CONFIRM = "rally point confirm request failed"
TRANSIENT_ERRORS = (NO_RALLY_POINT, NO_FORM, NO_CONFIRM,
                    "could not open the rally point to count troops")
PREPARE_RETRY_SECONDS = 1.5
# fire_command's words for a launch that got no answer: it may well have left.
NO_ANSWER = "launch request failed (no response)"


def prepare_again(prepare, until, wrapper=None):
    """Call prepare() -> (..., error) again while a lost request is what stops
    it and there is time left before `until` (epoch seconds)."""
    while True:
        result = prepare()
        if result[-1] not in TRANSIENT_ERRORS \
                or time.time() + PREPARE_RETRY_SECONDS + 1.0 > until:
            return result
        logger.info("%s - trying again", result[-1])
        if wrapper is not None:
            from game import csnipe
            csnipe._refresh_cookies(wrapper)
        time.sleep(PREPARE_RETRY_SECONDS)


def launch_wait(arrival, duration, network_lead=NETWORK_LEAD, clock=None, command_id=None):
    """(seconds to wait before firing, which clock it was aimed on).

    The host clock gives the baseline. When a server-clock reading was taken
    while the command was prepared, the aim comes from that instead: the game
    computes travel as a whole number of seconds, so a command's arrival carries
    the milliseconds of its send - hitting a sub-second arrival means firing on
    the server's clock rather than on ours, leading by the one-way latency so the
    request is *processed* at the intended moment.

    `arrival` may therefore be fractional; a whole-second arrival aims at .000.
    Without a reading (the page had no game state) this is the old host-clock
    arithmetic exactly.
    """
    wait = (arrival - duration - network_lead) - time.time()
    if clock is None or clock.offset_ms is None:
        # The page carried no game state, so there is nothing better than our
        # own clock to aim with - which is what this always used to do.
        return wait, "aimed on the host clock"
    server_wait = clock.wait_for((arrival - duration) * 1000.0,
                                 network_lead=network_lead)
    if abs(server_wait - wait) > MAX_CLOCK_CORRECTION:
        logger.warning(
            "Scheduled attack %s: the server clock puts the launch %.1fs from "
            "where the host clock puts it - ignoring that as a misread reading "
            "and firing on the host clock",
            command_id, server_wait - wait)
        return wait, "aimed on the host clock - server reading refused"
    return server_wait, "aimed on the server clock, rtt %dms" % int(clock.rtt * 1000)


def prepare_command(wrapper, origin_id, x, y, units, support=False, clock=None,
                    keep=None, building=None):
    """Open the rally point and run the confirm step, but do NOT launch yet.

    Returns (confirm_data, server_duration, error). confirm_data is the ready-to
    -launch form; server_duration is TribalWars' own travel time for this command
    in seconds (the authoritative figure for hitting an exact arrival).
    With support=True the command is an "Ondersteunen" (support) send instead
    of an attack - used by the snipe engine.

    Counts are reconciled against what is actually standing in the village at
    SEND time, read from the rally point page itself:

      - "all" means every one of that unit at home;
      - a fixed count is capped at what is home, never raised. The game refuses
        the WHOLE command when any count exceeds what is available, so without
        the cap a nice-to-have (the 50 scouts a nuke carries to see an empty
        village) would take the nuke down with it whenever the village was a
        few scouts short;
      - a noble count is the exception: it is the number of waves a train
        splits into, so it is never quietly reduced.

    A command that ends up with nothing left to hit with is stopped rather than
    sent - see the scout-packet check below.

    `keep` ({unit: count}) leaves that many of a unit at home out of an "all":
    the dodge that keeps a small blocker behind for fakes. It comes off the
    live count read here, never off a snapshot, so what stays is what was
    asked for."""
    units = dict(units or {})
    want_all = [u for u in units if str(units[u]).strip().lower() == "all"]
    fixed = {}
    for u, n in units.items():
        if u in want_all:
            continue
        try:
            n = int(n)
        except (TypeError, ValueError):
            continue
        if n > 0:
            fixed[u] = n
    if not want_all and not fixed:
        return None, 0, "no units selected"

    # 1) Open the rally point to collect the form's hidden fields + token. The
    # fetch is timed so a caller aiming at a millisecond arrival can read the
    # server's clock off this page rather than spending a request on it.
    open_url = f"game.php?village={origin_id}&screen=place&target_type=coord"
    t0 = time.time()
    pre = wrapper.get_url(open_url)
    if clock is not None:
        clock.observe(pre, t0, time.time())
    if not pre:
        return None, 0, NO_RALLY_POINT
    # Every command is reconciled against what is standing in the village, not
    # only the ones that said "all": a fixed count the village cannot cover
    # would otherwise have the game refuse the command whole.
    home = Extractor.units_in_place(pre)
    if not any(int(n or 0) > 0 for n in home.values()):
        # An empty village and a page that was never the send form (a dropped
        # session, bot protection, a redirect) both read as nothing available
        # here, and they are worth telling apart: one means retrying is
        # pointless, the other means the session needs looking at. The unit
        # inputs themselves are always rendered, so they decide it.
        #
        # Both shapes of "nothing available" have to be caught. The rally
        # point renders the (N) "select all" link as "(0)" for units with
        # none at home, so an empty village comes back as a full dict of
        # zeros, not as no entries at all - reading only `if not home` let
        # that fall through to the per-unit reconciliation below and report
        # an empty village as "nothing the command asks for is at home",
        # which callers cannot tell from troops they failed to move.
        form = {name for name, _ in Extractor.attack_form(pre)}
        if not form.intersection(UNIT_KEYS):
            return None, 0, NO_FORM
        return None, 0, "no troops at home at all"

    resolved, short = {}, []
    keep = keep or {}
    for u in want_all:
        at_home = int(home.get(u, 0) or 0) - max(0, int(keep.get(u, 0) or 0))
        if at_home > 0:
            resolved[u] = at_home
    for u, want in fixed.items():
        at_home = int(home.get(u, 0) or 0)
        if u == "snob":
            # A noble count is structural - it is how many waves the train
            # splits into - so it is never capped down to fit. Short nobles
            # mean the train as planned cannot happen, and that is worth
            # saying plainly instead of sending a smaller one.
            if at_home < want:
                return None, 0, ("%d noble%s at home, the command asks for %d"
                                 % (at_home, "" if at_home == 1 else "s", want))
            resolved[u] = want
            continue
        if at_home < want:
            short.append("%s %d/%d" % (u, at_home, want))
        if at_home > 0:
            resolved[u] = min(want, at_home)

    if not resolved:
        return None, 0, "nothing the command asks for is at home"
    # A command is defined by the units that do the work, and one of those
    # coming up empty is normally harmless - that is what lets a nuke ask for
    # a paladin it may not own. It stops being harmless when EVERY one of them
    # turned out to be away: the command then leaves as whatever incidental
    # scouts were standing there, so a nuke or a fake arrives as a scout
    # packet, tells the defender nothing and wastes the slot. That is never
    # what was queued, so it does not go at all.
    punch = [u for u in units if u != "spy"]
    if punch and not any(resolved.get(u, 0) > 0 for u in punch):
        return None, 0, (
            "only scouts are at home (no %s), so this would leave as a "
            "scout packet instead of the command that was queued"
            % ", ".join(sorted(punch)))
    if short:
        # Worth a line in the log: the command still goes, but it is not quite
        # the one that was queued, and that is the sort of thing you want to
        # find afterwards rather than wonder about.
        logger.info("Scheduled command from %s: capped to what is at home (%s)",
                    origin_id, ", ".join(short))
    units = resolved
    pre_data = {k: v for k, v in Extractor.attack_form(pre)}
    pre_data.update({str(u): str(n) for u, n in units.items()})
    pre_data.update({"x": x, "y": y, "target_type": "coord"})
    # The submit button's name tells the server the command type - and the
    # rally point renders BOTH buttons, so both names come back from the form
    # scrape. Setting one without clearing the other posts them together, and
    # the server resolves that in favour of attack: a support send then built
    # an attack confirm, the launch had its only type field stripped off as
    # "the other kind", and the game created nothing at all while the request
    # still came back 200. Three snipes reported sent and none existed.
    #
    # Verified against the live rally point: posting both yields a confirm page
    # carrying attack=true, posting support alone yields support=true.
    pre_data.pop("support" if not support else "attack", None)
    if support:
        pre_data["support"] = "Ondersteunen"
    else:
        pre_data["attack"] = "Aanvallen"

    # Human-pacing gap between opening the rally point and confirming it. Only
    # needed when the wrapper is in priority_mode (timed sends), where its built-in
    # 3-7s pacing is off - a normal wrapper already spaces these two requests. This
    # runs during the pre-stage window, so it does not delay the launch.
    if getattr(wrapper, "priority_mode", False):
        time.sleep(random.uniform(PREP_JITTER_MIN, PREP_JITTER_MAX))

    # 2) Confirm step: returns the launch form (fresh token), the server's exact
    # travel duration, and an error box if the target/troops are invalid.
    confirm_url = f"game.php?village={origin_id}&screen=place&try=confirm"
    conf = wrapper.post_url(url=confirm_url, data=pre_data)
    if not conf:
        return None, 0, NO_CONFIRM
    if '<div class="error_box">' in conf.text:
        # Surface the game's own reason (e.g. newbie/points protection, invalid
        # target, no troops) - callers like the player-farm loop decide from it.
        box = re.search(r'<div class="error_box">\s*(.*?)\s*</div>',
                        conf.text, re.S)
        detail = re.sub(r"<[^>]+>", " ", box.group(1)).strip() if box else ""
        detail = re.sub(r"\s+", " ", detail)
        return None, 0, "rally point rejected the command%s" % (
            ": %s" % detail if detail else " (bad target or no troops)")

    if not Extractor.attack_form(conf):
        # A captcha or login page: launching from it would send an empty form.
        return None, 0, NO_CONFIRM
    duration = Extractor.attack_duration(conf)
    confirm_data = {}
    # The confirm form carries a field for the *other* command type too; strip
    # it so the launch unambiguously matches the button that was pressed.
    drop_key = "attack" if support else "support"
    for k, v in Extractor.attack_form(conf):
        if k == drop_key:
            continue
        confirm_data[k] = v
    # Catapult target: the wall unless the command names another building.
    confirm_data.update({"building": building or "wall", "h": wrapper.last_h})
    if "x" not in confirm_data:
        confirm_data["x"] = x
    return confirm_data, duration, None


def fire_command(wrapper, origin_id, confirm_data, expect=None):
    """Send the final launch request for an already-prepared command.

    A truthy response is not a sent command. The game answers 200 to a launch
    it refused, to bot protection, and to a payload it could not make sense of.
    Reporting all three as "sent" is how three support snipes came back
    successful having never left the village.

    The two shapes are easy to tell apart once you look:

        sent      {"response":{"type":"support","source_village":{...}}}
        refused   <!DOCTYPE html> ... <title>Actie ongeldig</title>

    A launch that worked answers with JSON describing the command it made, and
    that JSON names the type - so `expect` ("attack" or "support") is checked
    against it. That is the assertion the original bug needed: a support send
    that the server had quietly turned into an attack would have failed here
    the first time instead of being discovered three snipes later.
    """
    result = wrapper.get_api_action(
        village_id=origin_id,
        action="popup_command",
        params={"screen": "place"},
        data=confirm_data,
    )
    if not result:
        return False, NO_ANSWER
    # get_api_action hands back the decoded JSON when the game sent JSON, and
    # the raw response when it did not - so a dict here is already the answer,
    # and anything else has to be read out of the page. Treating the dict as a
    # response object was reading every successful launch as a failure, which
    # is the same mistake as before with the sign flipped.
    if isinstance(result, dict):
        payload = result
    else:
        text = getattr(result, "text", "") or ""
        if 'data-bot-protect="forced"' in text:
            return False, "bot protection is up - the command did NOT leave"
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            # Not JSON, so the game rendered a page at us instead of making a
            # command. Its <title> is the closest thing to a reason it gives.
            title = re.search(r"<title>(.*?)</title>", text, re.S)
            why = re.sub(r"\s+", " ", title.group(1)).strip() if title else ""
            return False, ("the game did not accept the launch%s"
                           % (": %s" % why if why else " (no command was created)"))
    if isinstance(payload, dict) and payload.get("error"):
        return False, "the game refused the launch: %s" % payload["error"]
    response = (payload or {}).get("response") or {}
    if not response:
        return False, "the launch returned no command (nothing was created)"
    kind = response.get("type")
    if expect and kind and kind != expect:
        # Phrased without an article: "a attack" is the sort of thing that
        # makes a real warning look like a bug in the warning.
        return False, ("the game made this a %s command, not %s - it is the "
                       "wrong kind and it has been sent" % (kind, expect))
    return True, "sent" + (" as %s" % kind if kind else "")


def send_command(wrapper, origin_id, x, y, units):
    """Immediate (untimed) send: prepare then fire back-to-back."""
    confirm_data, _duration, err = prepare_command(wrapper, origin_id, x, y, units)
    if err:
        return False, err
    return fire_command(wrapper, origin_id, confirm_data, expect="attack")


def _aim_and_fire(wrapper, clock, origin, arrival, duration, confirm_list,
                  network_lead, command_id, expect, target=None, on_launch=None):
    """Wait for the launch moment, re-reading the server clock PRESYNC_SECONDS
    before it, then fire every prepared confirm back-to-back. Returns
    (results, aimed_on, lead_ms): results is [(ok, msg)] per confirm."""
    aimed_on = "not timed - no travel time on the confirm page"
    lead_ms = network_lead * 1000.0
    if duration > 0 and arrival > 0:
        correction = calibration_lead_ms(_calibration()[0], time.time(), network_lead)
        lead = network_lead + correction / 1000.0
        lead_ms = lead * 1000.0
        wait, aimed_on = launch_wait(arrival, duration, lead, clock, command_id)
        if wait > MAX_PREPARED_WAIT:
            # The game's travel time is shorter than the one the send moment
            # was planned on (another pace than expected), so the launch is
            # still far off. Sleeping here would hold the one runner thread and
            # every command queued behind it; refuse this one instead.
            msg = ("the game's travel time (%ds) is %.0f min shorter than planned - "
                   "not sent, re-plan it" % (duration, wait / 60))
            logger.warning("Scheduled attack %s: %s", command_id, msg)
            return [(False, msg) for _ in confirm_list], aimed_on, lead_ms
        if wait > PRESYNC_SECONDS + 0.5:
            time.sleep(wait - PRESYNC_SECONDS)
            before = clock.offset_ms
            page = clock.sync(wrapper, "game.php?village=%s&screen=overview" % origin)
            if target:
                # What already walks there, so the read-back cannot take one of
                # those for the command launched now.
                from game import csnipe
                clock.walking_before = csnipe.outgoing_ids(page, *target)
            if clock.offset_ms is None:
                clock.offset_ms = before
            wait, aimed_on = launch_wait(arrival, duration, lead, clock, command_id)
            aimed_on += ", re-synced %.0fs before" % PRESYNC_SECONDS
        if on_launch:
            on_launch()
            wait, _ = launch_wait(arrival, duration, lead, clock, command_id)
        if correction:
            aimed_on += ", calibrated %+dms" % round(correction)
        if wait > 0:
            time.sleep(wait)
        elif wait < -2:
            # Claimed too late to hit the window (e.g. prepare was slow); send
            # anyway but report how far off the launch is.
            logger.warning("Scheduled attack %s launching %.1fs late", command_id, -wait)
    results = [fire_command(wrapper, origin, cd, expect=expect) for cd in confirm_list]
    return results, aimed_on, lead_ms


def _read_back(wrapper, clock, command, arrival, lead_ms, note=None):
    """Where the (first) command really landed: (landed_ms, cancel_url, text).
    Writes its id down, so a later read-back knows it for another command.
    Records the landing for calibration. (None, None, '') when it could not be
    read."""
    try:
        from game import csnipe
        aim_ms = int(round(arrival * 1000))
        cid, landed_ms, cancel_url = csnipe.locate_sent(
            wrapper, clock, command.get("origin_id"), command.get("target_x"),
            command.get("target_y"), aim_ms, known=csnipe.recorded_ids(),
            before=getattr(clock, "walking_before", None),
            first=bool(command.get("waves")),
            # A guard's verdict is worth asking again for, a sample is not.
            tries=3 if command.get("guard") else 1)
        (command if note is None else note)["outgoing_id"] = cid
    except Exception as exc:  # reading back is a bonus, never a failure
        logger.debug("read-back failed: %s", exc)
        return None, None, ""
    if landed_ms is None:
        return None, cancel_url, ""
    delta = landed_ms - aim_ms
    _record_landing(delta + lead_ms, time.time())
    return landed_ms, cancel_url, "landed %+dms vs the aim" % delta


def _recall(wrapper, command, cancel_url, send_ms):
    """Call a guarded command back; the words for its result."""
    from game import csnipe
    command["guard_missed"] = True      # as planned, not something to report
    return csnipe.recall_or_keep_trying(
        wrapper, command.get("origin_id"), command.get("outgoing_id"), cancel_url,
        send_ms, "the attack of village %s on %s|%s" % (
            command.get("origin_id"), command.get("target_x"), command.get("target_y")))


def guard_before_verdict(guard, landed_ms):
    """(keep, text, gap) for an anti-snipe: a command meant to land in front of
    a noble (`before_ms`), closer than the gap as it stands (`max_ms`). Pure.
    A landing that does not make the gap smaller is never kept."""
    before = int(guard.get("before_ms") or 0)
    best = int(guard.get("max_ms") or 0)
    if landed_ms is None:
        return False, "could not read where it landed", None
    gap = before - int(landed_ms)
    if 1 <= gap < best:
        return True, "lands %dms in front of the noble (gap was %dms)" % (gap, best), gap
    if gap <= 0:
        return False, "lands %s the noble" % ("on the same ms as" if gap == 0 else "%dms behind" % -gap), gap
    return False, "lands %dms in front of the noble - no better than the %dms gap" % (gap, best), gap


def guard_verdict(guard, landed_ms):
    """(keep, text) for a guarded command - one meant to land just behind
    another command (its `after_ms`). Pure.

    It is in place when it lands after that command and at most max_ms behind
    it. Outside, `miss` decides: "keep" leaves it walking (a noble that landed
    a little off is still a noble), "cancel" recalls it."""
    after = int(guard.get("after_ms") or 0)
    max_ms = int(guard.get("max_ms") or 0)
    if landed_ms is None:
        return True, "could not read where it landed"
    behind = int(landed_ms) - after
    if 0 < behind <= max_ms:
        return True, "lands %dms behind its attack" % behind
    where = ("%dms behind its attack, outside the %dms" % (behind, max_ms)
             if behind > 0 else "%s its attack" % (
                 "on the same ms as" if behind == 0 else "%dms in front of" % -behind))
    if (guard.get("miss") or "keep") == "cancel":
        return False, "lands " + where
    return True, "lands " + where + " - kept"


def _tighten_group(command, gap, path=None):
    """An anti-snipe stayed with `gap` ms in front of its noble: the other
    pending tries on that noble now have to beat it, and once it is within the
    group's `done_ms` they are dropped."""
    group = (command.get("guard") or {}).get("group")
    if not group:
        return
    done = int((command.get("guard") or {}).get("done_ms") or 10)

    def mutate(commands):
        for c in commands:
            g = c.get("guard") or {}
            if c.get("id") == command.get("id") or g.get("group") != group \
                    or c.get("status") != "pending":
                continue
            if gap <= done:
                c["status"] = "cancelled"
                c["result"] = "not needed: another anti-snipe landed %dms in front of the noble" % gap
            else:
                g["max_ms"] = min(int(g.get("max_ms") or gap), gap)
                c["guard"] = g
    update(mutate, path=path)


def execute_timed(wrapper, command, network_lead=NETWORK_LEAD, readback=None,
                  prepared=None):
    """Prepare a command, then fire it so the troops LAND at command['arrival_ts'].

    The wait is computed from the server's reported duration (not our estimate),
    so arrival accuracy is limited only by the final request's latency/jitter,
    not by travel-time rounding. The server clock is read again just before the
    launch, and a sample of sends is read back to calibrate the lead.
    `prepared` = (clock, confirm_data, duration) when run_due already did the
    rally-point steps. Returns (ok, message)."""
    if prepared is None:
        prepared = prepare_timed(wrapper, command)
    clock, confirm_data, duration, err = prepared
    if err:
        return False, err
    arrival = float(command.get("arrival_ts", 0))
    support = bool(command.get("support"))
    results, aimed_on, lead_ms = _aim_and_fire(
        wrapper, clock, command.get("origin_id"), arrival, duration, [confirm_data],
        network_lead, command.get("id"), "support" if support else "attack",
        target=(command.get("target_x"), command.get("target_y")),
        on_launch=command.get("on_launch"))
    ok, msg = results[0]
    lost = msg == NO_ANSWER
    if not ok and not (lost and duration > 0 and arrival > 0):
        return ok, msg
    seen = None
    if lost:
        # No answer is not the same as not sent: the rally point knows.
        seen = _read_back(wrapper, clock, dict(command, guard=True), arrival, lead_ms,
                          note=command)
        if not command.get("outgoing_id"):
            from game import csnipe
            return False, "%s - %s" % (msg, (
                "it did not leave" if csnipe.list_is_readable(wrapper, command.get("origin_id"))
                else csnipe.UNCHECKED))
    msg = "%s sent (server travel %ds; %s)%s" % (
        "support" if support else "attack", duration, aimed_on,
        " - the answer got lost, but it left" if lost else "")
    ok = True
    guard = command.get("guard")
    if readback is None:
        readback = bool(guard) or readback_due(time.time())
    if readback and duration > 0 and arrival > 0:
        landed_ms, cancel_url, landed = seen or _read_back(
            wrapper, clock, command, arrival, lead_ms)
        if landed:
            msg += " - " + landed
        if guard and guard.get("before_ms"):
            keep, verdict, gap = guard_before_verdict(guard, landed_ms)
            msg += " - " + verdict
            if keep:
                _tighten_group(command, gap)
            else:
                return False, msg + " - " + _recall(wrapper, command, cancel_url,
                                                    (arrival - duration) * 1000)
        elif guard:
            keep, verdict = guard_verdict(guard, landed_ms)
            msg += " - " + verdict
            if not keep:
                return False, msg + " - " + _recall(wrapper, command, cancel_url,
                                                    (arrival - duration) * 1000)
    return ok, msg


def prepare_timed(wrapper, command):
    """The rally-point steps of a single timed command, done ahead of its
    launch: (clock, confirm_data, duration, error)."""
    clock = GameClock()
    confirm_data, duration, err = prepare_again(lambda: prepare_command(
        wrapper, command.get("origin_id"), command.get("target_x"),
        command.get("target_y"), command.get("units") or {},
        support=bool(command.get("support")), clock=clock,
        keep=command.get("keep"), building=command.get("building")),
        float(command.get("send_ts") or 0), wrapper)
    return clock, confirm_data, duration, err


def resolve_train_waves(wrapper, origin_id, units, spec, notes):
    """Split a train against the village's troops as they stand right now.

    Reads the rally point once (the same page prepare_command opens, so this is
    one extra request per train) and divides that. The number of waves is what
    was planned when the command was queued, capped by the nobles really there:
    the pre-stage window was sized for that many waves, and a wave whose noble
    is missing would only fail at the rally point anyway.

    Returns (waves, error) and appends any adjustment to `notes`.
    """
    page = wrapper.get_url(
        f"game.php?village={origin_id}&screen=place&target_type=coord")
    if not page:
        return None, "could not open the rally point to count troops"
    home = Extractor.units_in_place(page)
    if not home:
        return None, "could not read the troops at home"

    counts = resolve_all_units(units, home)
    planned = int(spec.get("nobles") or 0)
    budget = max(planned, int(spec.get("max_waves") or 0))
    available = counts.get("snob", 0)
    # A noble count typed as a number is a wish, not a fact - if that many are
    # not standing here, sending the wave anyway just earns a rejection from the
    # rally point. Cap on what the village actually holds.
    at_home = int(home.get("snob", 0) or 0)
    if at_home and available > at_home:
        available = at_home
    if available < 1:
        return None, "no nobles at home when the train was due"
    if budget and available > budget:
        notes.append("%d nobles home, sending %d waves (the window was "
                     "pre-staged for that many)" % (available, budget))
        available = budget
    elif planned and available < planned:
        notes.append("%d wave%s instead of %d (only %d noble%s home)"
                     % (available, "" if available == 1 else "s", planned,
                        available, "" if available == 1 else "s"))
    counts["snob"] = available
    if available < 2:
        notes.append("single noble left, sending it as one command")

    escort, escort_notes = fit_escort(
        spec.get("escort"), counts, available - 1)
    notes.extend(escort_notes)

    if available < 2:
        # split_train needs two nobles to be a train; one noble is just a
        # command, and the whole army rides with it either way.
        return [counts], None
    return split_train(counts, mode=spec.get("mode") or "front", escort=escort)


def execute_timed_train(wrapper, command, network_lead=NETWORK_LEAD):
    """Fire a noble train so the first wave LANDS at command['arrival_ts'].

    Every wave is prepared up front (open + confirm, during the pre-stage
    window), so when the launch moment comes only the bare launch requests are
    left and the waves leave back-to-back - the gap between them is one request
    round-trip, not a whole rally-point sequence.

    Preparing a wave does not spend troops, and each wave is a disjoint slice of
    what is home, so the confirms all pass and the launches still validate as
    the earlier waves consume their share. Returns (ok, message).
    """
    waves = command.get("waves") or []
    origin = command.get("origin_id")
    x, y = command.get("target_x"), command.get("target_y")
    notes = []

    spec = command.get("train") or {}
    if spec.get("dynamic"):
        # The command was queued with "all": read the village now and split what
        # is actually standing there, so troops that were out farming when this
        # was scheduled still ride along - and troops that never came back do
        # not make the whole train fail on a count that no longer exists.
        waves, err = prepare_again(lambda: resolve_train_waves(
            wrapper, origin, command.get("units") or {}, spec, notes),
            float(command.get("send_ts") or 0) - 3, wrapper)
        if err:
            return False, err

    clock = GameClock()
    prepared, failed = [], []
    for index, units in enumerate(waves):
        confirm_data, duration, err = prepare_again(
            lambda: prepare_command(wrapper, origin, x, y, units, clock=clock),
            float(command.get("send_ts") or 0) - 3 * (len(waves) - index - 1), wrapper)
        if err:
            if index == 0:
                # The first wave carries the army (front-loaded) or an equal
                # share of it; without it there is no train worth sending.
                return False, "wave 1 could not be prepared: %s" % err
            failed.append("wave %d: %s" % (index + 1, err))
            continue
        prepared.append((index, confirm_data, duration))

    arrival = float(command.get("arrival_ts", 0))
    duration = prepared[0][2]
    results, aimed_on, lead_ms = _aim_and_fire(
        wrapper, clock, origin, arrival, duration, [p[1] for p in prepared],
        network_lead, command.get("id"), "attack", target=(x, y),
        on_launch=command.get("on_launch"))
    sent, errors, unsure = [], list(failed), []
    for (index, _cd, _duration), (ok, msg) in zip(prepared, results):
        if ok:
            sent.append(index + 1)
        elif msg == NO_ANSWER:
            unsure.append(index + 1)
        else:
            errors.append("wave %d: %s" % (index + 1, msg))
    if unsure:
        # Count what is really walking there now.
        from game import csnipe
        before = getattr(clock, "walking_before", None)
        now = csnipe.outgoing_ids(
            wrapper.get_url("game.php?village=%s&screen=overview" % origin), x, y)
        left = len(now - before) - len(sent) if now is not None and before is not None else 0
        for index in unsure:
            if left > 0:
                sent.append(index)
                left -= 1
            else:
                errors.append("wave %d: %s" % (index, NO_ANSWER))
        sent.sort()

    if not sent:
        return False, "no wave left the village (%s)" % ("; ".join(errors) or "unknown")
    message = "train sent: %d/%d waves (server travel %ds; %s)" % (
        len(sent), len(waves), duration, aimed_on)
    if 1 in sent and duration > 0 and arrival > 0 and readback_due(time.time()):
        landed = _read_back(wrapper, clock, command, arrival, lead_ms)[2]
        if landed:
            message += " - wave 1 " + landed
    for detail in notes + errors:
        message += " - %s" % detail
    return True, message


def run_due(wrapper, lead=PRESTAGE_SECONDS, network_lead=NETWORK_LEAD, path=None):
    """Claim and fire every command entering its pre-stage window. Each is claimed
    (pending -> sending) atomically so it fires exactly once, prepared, fired at
    the precise moment, then marked sent/failed. Returns the number sent.

    All single commands claimed together are prepared FIRST and only then fired,
    soonest first, each at its own moment: preparing one while another's launch
    moment passes is how two commands due seconds apart used to leave the second
    one late. Trains still run one at a time (their waves are already fired
    back-to-back from one prepare). Two launches closer than SEND_SPACING_MS
    get a warning in the result: the game will push the later one 100ms."""
    sent = 0
    claimed = sorted(claim_due(path=path, lead=lead),
                     key=lambda c: float(c.get("send_ts", 0)))
    singles = [c for c in claimed if not c.get("waves")]
    trains = [c for c in claimed if c.get("waves")]
    prepared = {}
    for c in singles:
        try:
            prepared[c.get("id")] = prepare_timed(wrapper, c)
        except Exception as exc:
            prepared[c.get("id")] = (None, None, 0, "exception: %s" % exc)

    def launch_ms(c):
        clock, _cd, duration, err = prepared.get(c.get("id")) or (None, None, 0, "x")
        if err or not duration:
            return None
        return float(c.get("arrival_ts", 0)) * 1000.0 - duration * 1000.0

    def when(c):
        return launch_ms(c) or float(c.get("send_ts", 0)) * 1000.0

    moments = {c.get("id"): launch_ms(c) for c in singles}
    for c in sorted(trains + singles, key=when):
        cid = c.get("id")
        c["on_launch"] = lambda cid=cid: _mark_launching(cid, path)
        try:
            if c.get("waves"):
                ok, msg = execute_timed_train(wrapper, c, network_lead=network_lead)
            else:
                ok, msg = execute_timed(wrapper, c, network_lead=network_lead,
                                        prepared=prepared.get(cid))
                mine = launch_ms(c)
                if ok and mine is not None:
                    close = send_conflicts(mine, [m for k, m in moments.items() if k != cid])
                    if close:
                        msg += " - another send %dms away: the game spaces sends 100ms" \
                               % min(abs(m - mine) for m in close)
        except Exception as exc:  # never let one bad command kill the loop
            ok, msg = False, "exception: %s" % exc
        _set_status(cid, "sent" if ok else "failed", path=path,
                    result=msg, sent_at=int(time.time()),
                    **({"outgoing_id": c["outgoing_id"]} if c.get("outgoing_id") else {}))
        logger.info(
            "Scheduled attack %s %s -> %s|%s: %s",
            cid, c.get("origin_id"), c.get("target_x"), c.get("target_y"), msg,
        )
        if ok:
            sent += 1
        elif not c.get("guard_missed"):
            report_failure(c, msg)
    return sent


# Failed commands not said yet, and when the last message about any went out.
_unreported = []
_reported_at = 0.0
FAILURE_ALERT_SECONDS = 300


def report_failure(command, why):
    _unreported.append("%s: %s" % (describe(command), why))
    flush_failures()


def flush_failures():
    """Say which commands failed: the first at once, more within five minutes
    together, so a whole batch going wrong is not a message each."""
    global _reported_at
    if not _unreported or 0 <= time.time() - _reported_at < FAILURE_ALERT_SECONDS:
        return
    _reported_at = time.time()
    lines, more = _unreported[:5], len(_unreported) - 5
    del _unreported[:]
    Notification.alert("TWB: not sent - " + "; ".join(lines)
                       + (" - and %d more" % more if more > 0 else ""))
