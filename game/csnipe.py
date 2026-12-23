"""
Cancel-snipe ("c-snipe") engine.

A cancel snipe puts a village's defense back home inside the milliseconds-wide
gap of an incoming noble train. The mechanic: troops whose command is cancelled
walk home for exactly as long as they had been under way, so a command sent at
S and cancelled at C returns at 2C - S. We send the defense out at a (far
enough) target, measure S to the millisecond, cancel at C = (S + R) / 2, and
the stack lands back home at the chosen return moment R - e.g. 25ms behind the
first hit of the train, in front of the nobles.

The outgoing command is an attack on a barbarian village or support to one of
your own; the dodge is identical either way and the choice is only about where
the troops end up if the cancel never goes through. A barb bounces them back
unattended but is a fight - a grown barb defends, and that is how a failed
cancel eats a stack. Support parks them in the target village, alive, until you
recall them by hand. The game settles the kind: a barbarian village cannot be
supported and your own cannot be attacked.

Constraints, and how they shape the flow:

- Commands can only be cancelled within the world's command_cancel_time
  (usually 10 min) of sending, and the cancel moment is the halfway point, so
  the send must happen within 2x cancel-time of R. The runner claims a snipe
  ``lead_seconds`` (default 18 min) before R and waits out any remaining gate.
- The outgoing target must be far enough away that the troops are still under
  way at C; otherwise they land on the barb and return on their own schedule.
  The server's own travel duration (from the confirm screen) is the
  authoritative check.
- Return arithmetic (measured live on an NL world, 2026-07-08, via the test tab): the
  server credits a cancelled command's under-way time in WHOLE seconds - the
  troops land back at S + 2k seconds, keeping the send's millisecond offset
  exactly. The ms-precise "2C - S" arrival the cancel-response page displays is
  a rendering artifact; the command list afterwards (and the troops) follow the
  quantized value, so the achieved return is read back from the command list,
  never from the cancel page. Natural (uncancelled) returns floor the turnaround
  at the target to :000 - the same whole-second crediting.
- What k counts, resolved live 2026-09-15: k is the number of wall-clock second
  BOUNDARIES crossed between the send and the cancel, NOT (C - S) / 1000. Two
  real snipes settled it, both with the cancel a hair past its aim:

      send .611, cancel .861 same second  -> k as planned, return .611  (+139ms)
      send .950, cancel .100 next second  -> k+1,          return .950  (+2163ms)

  The second one is the whole proof: under send-ms crediting it had been under
  way k seconds and 150ms and should have returned on plan; it came back a full
  2s later, which is only what crossing one extra :000 buys. So the cancel is
  planned against a wall-clock second and fired in the MIDDLE of it, where half
  a second of slack sits on either side. Aiming it at S + k*1000 + margin - as
  this did - silently bought the extra boundary for every send whose ms landed
  at .850 or later, 15% of them, and that is a 2s late return: harmless on a
  lone dodge, fatal in a train's 100ms gap.
- Consequences for accuracy: the send's ms IS the return's ms, so the send is
  aimed at R's ms offset plus a small late buffer on the correct 2-SECOND
  parity (return - send must be an even number of seconds), and S is
  *measured* afterwards (the outgoing command's ms arrival minus the server
  travel duration). Send jitter shifts the return 1:1 within the second;
  a send more than the buffer EARLY bumps the return one 2s slot later
  (harmless), never earlier. The jitter is mostly a stable per-connection
  bias (the rtt/2 request lead includes server render time), so throwaway
  probes fired just before the real send measure it live and let the buffer
  shrink from ~150ms to ~40ms: achieved returns run R+~30..90ms calibrated,
  R+150..400ms blind.
- Asymmetry: a return that is EARLY puts the stack home before the hit it was
  dodging (fatal), a late one just lands deeper into the gap. The cancel only
  has to land inside a one-second window, but firing before the window opens
  rolls the return a fatal 2s early - so k is sized from the earliest the
  send may have fired, the cancel fires a margin into the window with no
  latency lead, and overshooting the far edge merely costs 2s of lateness.
  The window is anchored to wall-clock seconds (see above), so the cancel goes
  in the middle of the crediting second rather than a margin past the send's
  own ms.

Parsing notes: TW renders ms clocks split across markup
('14:26:49<span>:641</span>'), so clock regexes must run on tag-stripped
text, and command ids are NOT chronological, so our command is identified by
its expected ms arrival rather than by id order.

Storage reuses attack_scheduler's locked, atomic queue-file helpers on a
separate file (cache/csnipes.json) shared between the bot process (executes)
and the web dashboard (arms/disarms). Snipes run sequentially on their own
background thread; overlapping snipes are executed in start order, so arm at
most one per gap.
"""

import html as html_lib
import logging
import re
import time

from bs4 import BeautifulSoup

from core.extractors import Extractor
from core.filemanager import FileManager
from core.notification import Notification
from core.server_clock import GameClock
from game import attack_scheduler
from game.incomings import WORLD_CONFIG_CACHE

CSNIPE_FILE = "cache/csnipes.json"

DEFAULT_LEAD_SECONDS = 18 * 60
DEFAULT_GAP_MS = 50
# Fallback cancel window when the world config has not been cached yet.
DEFAULT_CANCEL_WINDOW = 600
# The outgoing troops must still be at least this long under way at the cancel
# moment, or the command would land on the target instead of being cancelled.
MIN_CANCEL_MARGIN_MS = 60_000
# Safety margin kept inside the cancel window (send early enough that C stays
# clearly within command_cancel_time of S).
CANCEL_WINDOW_SLACK_MS = 10_000
# Re-sync the server clock and refresh the cancel link this long before C.
FINAL_SYNC_SECONDS = 25
# The return keeps the send's ms, so the send is aimed this far past R's ms
# offset: send jitter (observed ~+-100ms) then stays on the late side, and
# only a send earlier than this buffer bumps the return one 2s slot later
# (late = harmless) instead of landing it before the target (fatal).
SEND_LATE_BUFFER_MS = 150
# Fire the cancel this far into its one-second window (adaptive: rtt/2
# clamped to this range). Before the window opens the return rolls 2s early
# - fatal; past the far edge it slips 2s late - harmless.
# Where in the crediting second to fire the cancel. The credit is the number of
# wall-clock second boundaries crossed (see the module docstring), so the safest
# place is the middle of that second: half a second of room on both sides, and
# the one-way latency of the request itself only pushes it further from the
# edge that matters. Firing near a boundary is what cost a live snipe 2s.
CANCEL_MID_SECOND_MS = 500
# An unmeasured send may have fired up to this much before the aimed moment;
# k is sized from that early bound (a too-small k returns 2s early).
UNMEASURED_SEND_EARLY_MS = 300
# Send-timing calibration: the rtt/2 request lead includes server render
# time, so sends land a connection-dependent but fairly stable few tens of
# ms off the aim (observed ~-65ms). Throwaway one-unit probes fired at the
# snipe target just before the real send measure today's bias live; with a
# calibrated bias the late buffer shrinks to the probe-spread-based minimum
# below instead of the blind SEND_LATE_BUFFER_MS.
PROBE_COUNT = 2
PROBE_MIN_LEAD_MS = 180_000   # skip probing when the snipe is this close
PROBED_BUFFER_MIN_MS = 40
PROBED_BUFFER_ONE_SAMPLE_MS = 75
# Two-sided window mode (alpha): with a window_ms on the snipe the return may
# land at most that far past R, so a send whose measured ms falls outside it
# is cancelled right away and re-fired on a later 2s slot - repeat-until-in-
# band instead of one-shot jitter luck. Retries go on until R is closer than
# RETRY_MIN_LEAD_MS (the last attempt still needs locate + the halfway
# cancel); a kept miss is late-safe, never early.
#
# MAX_SEND_ATTEMPTS only applies while another snipe is waiting on this
# runner. Snipes run one after another, so one that keeps re-firing holds up
# everything behind it - that is what the budget was for. Alone it only threw
# time away: a live snipe stopped after 8 attempts with 16 minutes to go, kept
# a send that came home 2s late, and the village fell to the nobles it was
# meant to wall. Two of those 8 attempts had landed inside the gap.
MAX_SEND_ATTEMPTS = 8
RETRY_MIN_LEAD_MS = 45_000
# A snipe stuck in 'running' this long has lost its runner (crash/restart);
# it is marked failed instead of re-executed, since its send may have fired.
STALE_RUNNING_SECONDS = 45 * 60

# Matches an arrival wall clock that includes milliseconds ('23:20:43:387');
# plain countdowns and second-precision clocks have no 4th group and are ignored.
_RE_CLOCK_MS = re.compile(r"(\d{1,2}):(\d{2}):(\d{2}):(\d{1,3})")
# The in-page link that cancels a command (info_command screen).
_RE_CANCEL_URL = re.compile(
    r"href=\"([^\"]*(?:action=cancel|cancel_command|ajax=cancel)[^\"]*)\"")

logger = logging.getLogger("CSnipe")


# -- queue storage (attack_scheduler's locked atomic file, our own path) ------

def _resolve(path):
    return path or FileManager.get_path(CSNIPE_FILE)


def load_snipes(path=None):
    """Current snipe queue (always a list)."""
    return attack_scheduler.load_schedule(path=_resolve(path))


def _update(mutator, path=None):
    return attack_scheduler.update(mutator, path=_resolve(path))


def arm(entry, path=None):
    """Append a new armed snipe and return it (with an assigned id)."""
    entry.setdefault("status", "armed")
    return attack_scheduler.add_command(entry, path=_resolve(path))


def disarm(snipe_id, path=None):
    """Disarm a snipe. Before it runs it is simply dropped from execution;
    while running the runner is asked to cancel the outgoing command right
    away, so the troops come home early instead of at the snipe moment.
    Returns 'disarmed', 'disarm_requested' or None (not found / finished)."""
    def mut(commands):
        for c in commands:
            if c.get("id") != snipe_id:
                continue
            if c.get("status") == "armed":
                c["status"] = "disarmed"
                c["finished"] = int(time.time())
                return "disarmed"
            if c.get("status") == "running":
                c["disarm_requested"] = True
                return "disarm_requested"
        return None
    return _update(mut, path)


def prune(max_age_done=86400, path=None):
    """Drop finished snipes older than max_age_done seconds."""
    now = int(time.time())

    def mut(commands):
        commands[:] = [
            c for c in commands
            if c.get("status") in ("armed", "running")
            or now - int(c.get("finished", c.get("created", now))) < max_age_done
        ]
    _update(mut, path)


def next_start_ts(path=None):
    """Earliest start moment among armed snipes, or None when idle."""
    armed = [c for c in load_snipes(path) if c.get("status") == "armed"]
    if not armed:
        return None
    return min(float(c.get("start_ts", 0)) for c in armed)


def claim_due(path=None, now=None):
    """Atomically move due armed snipes to 'running' and return them. A snipe
    that has been 'running' far longer than any legitimate execution lost its
    runner and is marked failed (its send may already have fired, so it must
    not be re-executed). What a stopped bot left behind is sorted out sooner,
    by recover()."""
    now = now if now is not None else time.time()
    claimed = []

    def mut(commands):
        for c in commands:
            status = c.get("status")
            if status == "armed" and float(c.get("start_ts", 0)) <= now:
                c["status"] = "running"
                c["claimed_at"] = int(now)
                c["claimed_by"] = attack_scheduler.RUN_ID
                claimed.append(dict(c))
            elif (status == "running"
                    and now - int(c.get("claimed_at", 0)) > STALE_RUNNING_SECONDS):
                c["status"] = "failed"
                c["finished"] = int(now)
                c["result"] = "runner died mid-snipe (bot restarted?)"
    _update(mut, path)
    return claimed


def recover(path=None, resume=True):
    """Sort out what a bot that was stopped left 'running'. Once, at start.

    `launching` is written just before a send. Without it the troops never
    left, and the snipe is armed again. With it a cancel-snipe is taken up
    where it was left (`resume`): its troops have to come home. A support snipe
    may or may not have left, and is not sent a second time."""
    unsure = []

    def mut(commands):
        for c in commands:
            if c.get("status") != "running" \
                    or c.get("claimed_by") == attack_scheduler.RUN_ID:
                continue
            launching = c.get("launching")
            if not c.get("claimed_by"):         # left by an older version
                launching = True
            if c.get("cancelled_ms"):
                c.update(status="done", finished=int(time.time()),
                         result="cancelled just before the bot was stopped")
            elif not launching:
                c["status"] = "armed"
            elif resume and c.get("send_target_ms") and c.get("travel_seconds"):
                c.update(status="armed", resume=True, start_ts=int(time.time()))
            else:
                c.update(status="failed", finished=int(time.time()),
                         result="the bot was stopped around its send - it may have "
                                "left, look in the rally point")
                if not c.get("wave"):
                    unsure.append(dict(c))
    _update(mut, path)
    if unsure:
        Notification.alert(
            "TWB: the bot was stopped while sending %s. They may have left or not - "
            "look in the rally point." % ", ".join(_describe(c) for c in unsure[:5]))


def _others_waiting(snipe_id, path=None, now=None):
    """True when another snipe is queued behind this one on the runner: claimed
    in the same batch (running, not stale) or armed and already due."""
    now = time.time() if now is None else now
    for c in load_snipes(path):
        if c.get("id") == snipe_id:
            continue
        status = c.get("status")
        if status == "running" \
                and now - int(c.get("claimed_at", 0)) <= STALE_RUNNING_SECONDS:
            return True
        if status == "armed" and float(c.get("start_ts", 0)) <= now:
            return True
    return False


def _stop_retrying(attempt, time_left_ms, others_waiting):
    """Why the window retries end now, or None to fire again. Time is the only
    limit for a snipe on its own; the attempt budget only when another snipe
    is waiting for the runner."""
    if time_left_ms < RETRY_MIN_LEAD_MS:
        return "out of time"
    if others_waiting and attempt >= MAX_SEND_ATTEMPTS:
        return "another snipe is waiting"
    return None


def _patch(snipe_id, path=None, **fields):
    def mut(commands):
        for c in commands:
            if c.get("id") == snipe_id:
                c.update(fields)
    _update(mut, path)


def _get(snipe_id, path=None):
    for c in load_snipes(path):
        if c.get("id") == snipe_id:
            return c
    return None


def _event(snipe_id, message, path=None):
    """Append a timestamped line to the snipe's event log (shown on the tab)."""
    logger.info("[%s] %s", snipe_id, message)
    stamp = time.strftime("%H:%M:%S")

    def mut(commands):
        for c in commands:
            if c.get("id") == snipe_id:
                events = c.setdefault("events", [])
                events.append("%s %s" % (stamp, message))
                del events[:-30]
    _update(mut, path)


def _finish(snipe_id, status, result, path=None, notify=True, **fields):
    _patch(snipe_id, path=path, status=status, result=result,
           finished=int(time.time()), **fields)
    _event(snipe_id, "%s: %s" % (status, result), path=path)
    if notify:
        route = ""
        try:
            entry = _get(snipe_id, path) or {}
            data = FileManager.load_json_file(
                "cache/villages/%s.json" % entry.get("village_id")) or {}
            loc = data.get("location") or []
            if entry:
                route = " %s%s via %s|%s" % (
                    data.get("name") or entry.get("village_id"),
                    " (%s|%s)" % (loc[0], loc[1]) if len(loc) == 2 else "",
                    entry.get("target_x"), entry.get("target_y"))
        except Exception:  # a notification must never fail a snipe
            route = ""
        Notification.send("TWB c-snipe %s%s: %s" % (status, route, result),
                          category="attack")


# -- server clock ------------------------------------------------------------

# The snipe engine's own clock lives in core.server_clock now: the attack
# scheduler needs the same millisecond aiming, and one implementation of a
# server-clock estimator is enough.
_Clock = GameClock


# -- page parsing ------------------------------------------------------------

def _page_text(html):
    """Tag-stripped page text for clock parsing. TW splits ms clocks across
    markup ('14:26:49<span class="small grey">:641</span>'), so the regex must
    run on text with the tags removed and NO separator inserted - anything
    between the seconds and the ms breaks the match."""
    return BeautifulSoup(html or "", "html.parser").get_text()


def _match_clock_ms(text, expected_ms):
    """Find the millisecond wall clock in `text` that corresponds to the epoch
    we expect within a few seconds, and return its exact epoch ms.

    Pages carry several clocks (countdowns, the server-time footer); only
    H:MM:SS:mmm forms are considered, and the right one is identified by where
    it falls in the quarter of an hour relative to `expected_ms`. Time zones
    differ by whole quarters, so that is timezone-proof - and unlike the second
    alone it does not take a command landing minutes away for ours."""
    expected_s = int(expected_ms // 1000)
    best = None
    for match in _RE_CLOCK_MS.finditer(text or ""):
        second = int(match.group(2)) * 60 + int(match.group(3))
        millis = int(match.group(4))
        epoch_s = expected_s + ((second - expected_s % 900 + 450) % 900 - 450)
        epoch_ms = epoch_s * 1000 + millis
        if abs(epoch_ms - expected_ms) <= 3000:
            if best is None or abs(epoch_ms - expected_ms) < abs(best - expected_ms):
                best = epoch_ms
    return best


def _extract_cancel_url(text):
    match = _RE_CANCEL_URL.search(text or "")
    return html_lib.unescape(match.group(1)) if match else None


def _command_rows(html, coords):
    """[(command id, row text)] of the commands to `coords` a page lists."""
    rows = []
    for link in BeautifulSoup(html or "", "html.parser").find_all(
            "a", href=re.compile(r"screen=info_command")):
        row = link.find_parent("tr")
        cid = re.search(r"id=(\d+)", link.get("href", ""))
        if row and cid and coords in row.get_text():
            rows.append((int(cid.group(1)), row.get_text()))
    return rows


def outgoing_ids(res, target_x, target_y):
    """Ids of the commands to a target on an overview page, or None when that
    page could not be read. Taken just before a launch it tells ours apart
    from everything that was already walking."""
    if not _is_game_page(res):
        return None
    return {cid for cid, _ in _command_rows(
        res.text, "(%s|%s)" % (target_x, target_y))}


def list_is_readable(wrapper, village_id):
    """After a launch that was looked for in vain: whether the list it should be
    on can be read at all. Only then does "not there" mean it never left."""
    return _is_game_page(wrapper.get_url(
        "game.php?village=%s&screen=overview" % village_id))


UNCHECKED = "it may have left, the rally point could not be read - look at it"


def recorded_ids():
    """Ids the bot wrote down for commands it sent earlier, in any module."""
    ids = set()
    for name in (CSNIPE_FILE, "cache/snipes.json", "cache/dodges.json",
                 attack_scheduler.SCHEDULE_FILE):
        for entry in attack_scheduler.load_schedule(path=FileManager.get_path(name)):
            try:
                ids.add(int(entry.get("outgoing_id")))
            except (TypeError, ValueError):
                continue
    return ids


def _is_game_page(res):
    """Whether this is a logged-in page, not a captcha, a login or nothing."""
    text = getattr(res, "text", "") or ""
    if not text or 'data-bot-protect="forced"' in text:
        return False
    try:
        return bool(Extractor.game_state(res))
    except ValueError:
        return False


def _refresh_cookies(wrapper):
    """Take over a session that was renewed while this runner was busy."""
    session = FileManager.load_json_file("cache/session.json")
    if session and session.get("cookies") and getattr(wrapper, "web", None) is not None:
        wrapper.web.cookies.update(session["cookies"])


def locate_sent(wrapper, clock, village_id, target_x, target_y,
                expected_arrival_ms, tries=3, pause=1.0, **which):
    """_locate_outgoing for a command that was certainly sent: a lost request
    is no reason to give it up, so it is looked for a few times."""
    best = (None, None, None)
    for attempt in range(tries):
        if attempt:
            time.sleep(pause)
        found = _locate_outgoing(wrapper, clock, village_id, target_x, target_y,
                                 expected_arrival_ms, **which)
        if found[0]:
            best = found
        if found[2]:
            break
    return best


def recall(wrapper, village_id, command_id, cancel_url, tries=3, pause=1.0, find=None):
    """Cancel one of our commands and make sure the game did it.

    A cancel request answers with a page whatever happens, also with a captcha
    or the login page, so the answer alone proves nothing. The command's own
    page does: as long as it still offers to cancel, it is still walking -
    unless the game has by then answered two cancels the normal way, with a
    fresh link the second time; then the page is what is misleading.
    Returns the server ms of the cancel, or None when it did not get through.
    `find()` -> (command_id, cancel_url) looks up a command not located yet."""
    answered = None
    attempt = 0
    while attempt < tries:
        if attempt and not answered:
            time.sleep(pause)
        attempt += 1
        if not command_id and not cancel_url and find:
            command_id, cancel_url = find()
        info_url = ("game.php?village=%s&screen=info_command&id=%s&type=own"
                    % (village_id, command_id)) if command_id else None
        if not cancel_url and info_url:
            page = wrapper.get_url(info_url)
            cancel_url = _extract_cancel_url(page.text) if _is_game_page(page) else None
        if not cancel_url:
            _refresh_cookies(wrapper)
            continue
        asked = time.time() * 1000.0
        res = wrapper.get_url(cancel_url)
        reached = _is_game_page(res)
        if reached:
            state = Extractor.game_state(res) or {}
            asked = float(state.get("time_generated") or asked)
        elif res is not None:
            _refresh_cookies(wrapper)       # a captcha or login page: not done
            continue
        page = wrapper.get_url(info_url) if info_url else None
        if _is_game_page(page):
            # No answer at all (res None) may still have been carried out, and
            # then the link is gone as well.
            cancel_url = _extract_cancel_url(page.text)
            if cancel_url is None or (reached and answered):
                return answered or asked
            if reached:
                answered, tries = asked, max(tries, attempt + 1)
        elif reached:
            return answered or asked
    return None


def recall_or_keep_trying(wrapper, village_id, command_id, cancel_url, send_ms, what):
    """recall(), and when it does not get through leave it to the recall runner.
    Returns the words for the result."""
    from game import recalls
    if recall(wrapper, village_id, command_id, cancel_url):
        return "recalled"
    if not (command_id or cancel_url):
        return "could NOT be recalled, it is walking"
    recalls.add(village_id, command_id, cancel_url, send_ms, what)
    return "NOT recalled yet, still trying"


def _locate_outgoing(wrapper, clock, village_id, target_x, target_y,
                     expected_arrival_ms, known=(), before=None, first=False):
    """Find our just-sent command and return (command_id, arrival_ms, cancel_url).

    The village overview lists outgoing commands as info_command links whose
    row text carries the target coordinates and a ms arrival clock. Ours is
    the row whose arrival matches the expected one (send + server travel time,
    +-3s) - command ids are NOT chronological, so id order cannot identify it;
    it only serves as a fallback when no row clock parses. The info_command
    page then confirms the millisecond arrival and gives the cancel link. Any
    of the three may come back None - callers degrade gracefully.

    What is returned may be cancelled, so it must never be somebody else's:
    `known` are ids that are certainly not it, and `before` everything that was
    walking there just before the launch (outgoing_ids; None when not read).
    Without that reading a command whose clock says another moment is not ours;
    with it, a new command is ours however late the launch got through.
    `first` takes the earliest of several (wave 1 of a train) over the nearest."""
    res = clock.sync(wrapper, "game.php?village=%s&screen=overview" % village_id)
    if res is None:
        return None, None, None
    coords = "(%s|%s)" % (target_x, target_y)
    matched, unmatched = [], []
    not_ours = set(known) | set(before or ())
    for command_id, text in _command_rows(res.text, coords):
        if command_id in not_ours:
            continue
        arrival = _match_clock_ms(text, expected_arrival_ms)
        if arrival is not None:
            matched.append((arrival if first else abs(arrival - expected_arrival_ms),
                            command_id))
        elif before is not None or not _RE_CLOCK_MS.search(text):
            unmatched.append(command_id)
    candidates = [cid for _, cid in sorted(matched)]
    candidates += [c for c in sorted(set(unmatched), reverse=True)
                   if c not in candidates]
    for command_id in candidates[:3]:
        page = clock.sync(
            wrapper,
            "game.php?village=%s&screen=info_command&id=%d&type=own"
            % (village_id, command_id))
        if page is None or coords not in page.text:
            continue
        text = _page_text(page.text)
        arrival_ms = _match_clock_ms(text, expected_arrival_ms)
        if arrival_ms is None and before is None and _RE_CLOCK_MS.search(text):
            continue
        cancel_url = _extract_cancel_url(page.text)
        if arrival_ms is not None or cancel_url:
            return command_id, arrival_ms, cancel_url
    return None, None, None


# -- execution ---------------------------------------------------------------

def _describe(snipe):
    """A snipe's command in the words of a message."""
    return "the troops of village %s to %s|%s" % (
        snipe.get("village_id"), snipe.get("target_x"), snipe.get("target_y"))


def _cancel_window_ms():
    config = FileManager.load_json_file(WORLD_CONFIG_CACHE) or {}
    return int(config.get("command_cancel_time") or DEFAULT_CANCEL_WINDOW) * 1000


def _plan_cancel(send_low_ms, send_high_ms, return_ms):
    """Cancel moment under the quantized-return model: the troops land back at
    S + 2k seconds, so pick the smallest k whose return is not before return_ms
    and fire in the middle of the wall-clock second that credits it.

    The credit is the number of second BOUNDARIES crossed between the send and
    the cancel, not (cancel - send) / 1000 - measured live, see the module
    docstring. So the cancel is anchored to a wall-clock second, never to the
    send's own millisecond: aiming it at S + k*1000 + margin put it in the next
    second whenever the send's ms was late enough that frac + margin passed
    :000, and the extra boundary is credited as k+1, which lands the troops a
    silent 2 seconds late. On a lone dodge that is harmless. In a noble train's
    100ms gap it is the difference between walling the nobles and walking home
    to a conquered village.

    k is sized from the EARLIEST the send may have fired so the return is never
    before return_ms, and the crediting second from the LATEST, so a send that
    turns out to have been in the previous second is credited k+1 (2s late,
    safe) rather than k-1 (2s early, fatal). Pass send_low == send_high for a
    measured send. Returns (fire_at_ms, margin_ms, k)."""
    k = max(1, -(-(return_ms - send_low_ms) // 2000))
    crediting_second = send_high_ms // 1000 + k
    margin = CANCEL_MID_SECOND_MS
    return int(crediting_second * 1000 + margin), margin, k


def _probe_send_bias(wrapper, clock, sid, village_id, tx, ty, units, path,
                     network_lead=0.0, support=False):
    """Measure today's send-timing bias with throwaway probes.

    Fires up to PROBE_COUNT one-unit commands at the snipe target, compares
    each processed send moment (ms arrival minus server travel time) against
    its aim, and cancels the probe right away. The probes use one unit of a
    type from the snipe's own selection, so the caller must wait until they
    are home again (second return value) before preparing the real send.
    They must be the same KIND of command as the real send - the bias being
    measured is this connection's send timing, but a probe of the wrong type
    is simply refused by the game and measures nothing.
    Returns (offsets list in ms, epoch ms when all probe troops are back)."""
    unit = next(iter(units))
    offsets = []
    probes = set()
    home_ms = 0
    for attempt in range(PROBE_COUNT):
        entry = _get(sid, path)
        if entry is None or entry.get("disarm_requested"):
            break
        confirm_data, duration, err = attack_scheduler.prepare_command(
            wrapper, village_id, tx, ty, {unit: 1}, support=support)
        if err:
            break
        aim = int(clock.server_now_ms() + 3000)
        clock.sleep_until(aim, network_lead)
        ok, _ = attack_scheduler.fire_command(
            wrapper, village_id, confirm_data,
            expect="support" if support else "attack")
        # Look for the command even when the launch reported failure: a probe
        # that WAS created and is then abandoned walks to the barb and back
        # with the village's spear, which is how a "failed calibration" left
        # troops in the air. Only the measurement is skipped, never the cancel.
        probe_id, arrival, cancel_url = _locate_outgoing(
            wrapper, clock, village_id, tx, ty, aim + duration * 1000,
            known=recorded_ids() | probes)
        if probe_id:
            probes.add(probe_id)
        cancelled_at = clock.server_now_ms()
        if cancel_url:
            recall_or_keep_trying(wrapper, village_id, probe_id, cancel_url, aim,
                                  "a cancel-snipe's test unit")
            # a cancelled probe walks home for as long as it was under way
            home_ms = max(home_ms, cancelled_at + (cancelled_at - aim) + 3000)
        elif ok:
            # sent, but the command could not be found to cancel: it lands on
            # the barb and walks back on its own; travel there and back plus
            # slack. Only when it really was sent - charging the caller a
            # multi-hour wait for a launch that created nothing would hold the
            # real send until long after the gap it was aimed at.
            home_ms = max(home_ms, aim + 2000 * duration + 5000)
        if not ok:
            break
        if arrival is not None:
            offset = arrival - duration * 1000 - aim
            if abs(offset) <= 400:  # anything bigger is a mismeasurement
                offsets.append(int(offset))
    return offsets, int(home_ms)


def _wait_checking_disarm(snipe_id, clock, until_server_ms, path):
    """Coarse-sleep until the given server moment, polling the queue so a
    dashboard disarm is noticed. Returns True if a disarm was requested."""
    while clock.server_now_ms() < until_server_ms:
        entry = _get(snipe_id, path)
        if entry is None or entry.get("disarm_requested") \
                or entry.get("status") not in ("running",):
            return True
        time.sleep(min(2.0, max(0.05,
                   (until_server_ms - clock.server_now_ms()) / 1000.0)))
    return False


def execute(wrapper, snipe, path=None, network_lead=0.0):
    """Run one claimed snipe to completion: send, measure, cancel.

    Timeline (all server epoch ms): R = earliest acceptable return; S = send,
    aimed at R's ms offset + SEND_LATE_BUFFER_MS on the correct 2-second
    parity (the return lands at S + 2k whole seconds, keeping S's ms); the
    cancel fires a margin into the one-second window crediting the k whose
    return is not before R. Achieved return: R + buffer + residual send
    jitter - typically R+30..90ms with probe calibration, R+150..400ms
    without, +2s when the send misfires early - never < R.

    With window_ms set (two-sided window, alpha) the send is instead aimed at
    the window's middle and re-fired - cancel the miss, wait the troops home,
    try a later 2s slot - until a measured send lands the return inside
    [R, R + window_ms] or time runs out (or, with another snipe
    waiting on the runner, after MAX_SEND_ATTEMPTS)."""
    if snipe.get("resume"):
        return _resume(wrapper, snipe, path)
    sid = snipe.get("id")
    village_id = snipe.get("village_id")
    return_ms = int(snipe.get("return_ms", 0))
    # Barbarians can only be attacked and your own villages can only be
    # supported, so the target decides this at arming time and the runner just
    # honours it. The dodge itself is identical either way; what differs is
    # where the troops end up if the cancel never goes through - bounced off a
    # barb and walking home, or parked in the village they were sent to.
    support = bool(snipe.get("support"))

    clock = _Clock()
    give_up = return_ms / 1000.0 - 60       # later than this there is no point
    while clock.offset_ms is None:
        clock.sync(wrapper, "game.php?village=%s&screen=overview" % village_id)
        if clock.offset_ms is not None or time.time() + 3 > give_up \
                or (_get(sid, path) or {}).get("disarm_requested"):
            break
        _refresh_cookies(wrapper)
        time.sleep(attack_scheduler.PREPARE_RETRY_SECONDS)
    if clock.offset_ms is None:
        return _finish(sid, "failed", "could not sync the server clock "
                       "(session dead?)", path=path)
    _event(sid, "clock synced (offset %+dms, rtt %dms)"
           % (clock.offset_ms, clock.rtt * 1000), path=path)

    cancel_window = _cancel_window_ms()
    # Gate: the send may happen at most (2 x cancel window) before R, or the
    # halfway cancel moment would fall outside the window. Claimed early
    # (small-cancel-time worlds), we wait the difference out first.
    send_floor = return_ms - (2 * cancel_window - CANCEL_WINDOW_SLACK_MS)
    if clock.server_now_ms() < send_floor - 5000:
        _event(sid, "waiting for the cancel-window gate (world cancel time %ds)"
               % (cancel_window // 1000), path=path)
        if _wait_checking_disarm(sid, clock, send_floor - 5000, path):
            return _finish(sid, "disarmed", "disarmed before send", path=path,
                           notify=False)

    # Live calibration: the send's ms IS the return's ms and cannot be fixed
    # after firing, so when there is time, measure today's send-timing bias
    # with throwaway probes and shrink the blind late buffer accordingly.
    # The buffer widens with the probes' disagreement: it must absorb the
    # residual jitter left after subtracting the systematic bias.
    send_bias, buffer_ms = 0, SEND_LATE_BUFFER_MS
    if return_ms - clock.server_now_ms() > PROBE_MIN_LEAD_MS:
        _event(sid, "calibrating send timing with %d probe(s)" % PROBE_COUNT,
               path=path)
        offsets, probes_home = _probe_send_bias(
            wrapper, clock, sid, village_id, snipe.get("target_x"),
            snipe.get("target_y"), snipe.get("units") or {}, path,
            network_lead, support=support)
        if len(offsets) >= 2:
            send_bias = sum(offsets) // len(offsets)
            spread = max(offsets) - min(offsets)
            buffer_ms = min(SEND_LATE_BUFFER_MS,
                            max(PROBED_BUFFER_MIN_MS, 30 + spread))
        elif len(offsets) == 1:
            send_bias, buffer_ms = offsets[0], PROBED_BUFFER_ONE_SAMPLE_MS
        if offsets:
            _event(sid, "send bias %s ms - aiming %+dms past the target ms "
                   "(instead of the blind +%d)"
                   % ("/".join("%+d" % o for o in offsets),
                      buffer_ms, SEND_LATE_BUFFER_MS), path=path)
        else:
            _event(sid, "send-bias probes failed; keeping the safe +%dms "
                   "buffer" % SEND_LATE_BUFFER_MS, path=path)
        if probes_home and _wait_checking_disarm(sid, clock, probes_home,
                                                 path):
            return _finish(sid, "disarmed", "disarmed before send", path=path,
                           notify=False)

    # Two-sided window (alpha): the return may land at most window_ms past R
    # (both sides fatal, e.g. a tight train gap). Aim mid-window instead of
    # target + buffer, and turn the one-shot send into fire-measure-refire:
    # a send whose measured ms misses the window is cancelled immediately
    # (troops home in seconds) and re-fired on a later 2s slot.
    window_ms = int(snipe.get("window_ms") or 0)
    # Aimed BEFORE the hit: home in time to stand in it, not out for it. The
    # dangerous direction flips - late is now after the hit - so a send that
    # cannot be brought inside the window is not kept "late-safe"; it is
    # cancelled at once and the troops walk home early, long before the hit,
    # which is the safe side of this one.
    first_hit = snipe.get("first_hit_ms")
    before_hit = bool(first_hit) and return_ms < int(first_hit)

    attempt = 0
    attempts = set()              # command ids of this snipe's own earlier sends
    while True:
        attempt += 1
        # Prepare the outgoing command (rally point open + confirm). The
        # server's travel duration from the confirm page is authoritative;
        # every attempt needs a fresh confirm token.
        confirm_data, duration, err = attack_scheduler.prepare_again(
            lambda: attack_scheduler.prepare_command(
                wrapper, village_id, snipe.get("target_x"), snipe.get("target_y"),
                snipe.get("units") or {}, support=support), give_up, wrapper)
        if err:
            return _finish(sid, "failed", err, path=path)

        now = clock.server_now_ms()
        if return_ms - now < 20_000:
            return _finish(sid, "failed", "armed/claimed too late - the train "
                           "lands in under 20s", path=path)
        # First send moment >= now+2s (and >= the gate) on the right 2-second
        # parity: the return keeps the send's ms and lands an even number of
        # seconds after it, so aim at R's ms offset + how late we mean to be,
        # corrected by the measured bias (the send is expected to land at
        # aim + bias), all mod 2s.
        #
        # How late we mean to be is the buffer - as close to the target as the
        # calibration allows - and NOT the middle of the window. Aiming mid-
        # window read the window as a request instead of a limit: a live snipe
        # with a 1900ms window was aimed 950ms late, landed +987ms, and was
        # reported as a window hit. It was a hit. It was also a second late in a
        # gap measured in tens of milliseconds, when the same send aimed at the
        # buffer would have landed +95ms.
        #
        # The middle only wins when the window is tighter than the buffer:
        # there, aiming at the buffer is aiming past the far edge, so every
        # send misses and the retry budget burns for nothing.
        lateness = buffer_ms
        if window_ms and window_ms < buffer_ms:
            lateness = window_ms // 2
        aim = (return_ms + lateness - send_bias) % 2000
        earliest = max(now + 2000, send_floor)
        send_target = earliest - (earliest % 2000) + aim
        if send_target < earliest:
            send_target += 2000

        cancel_at, _, _ = _plan_cancel(send_target, send_target, return_ms)
        if duration * 1000 < (cancel_at - send_target) + MIN_CANCEL_MARGIN_MS:
            return _finish(
                sid, "failed",
                "target too close: troops would arrive in %ds but must still be "
                "under way at the cancel moment %ds after the send - pick a barb "
                "further out" % (duration, (cancel_at - send_target) // 1000),
                path=path)

        entry = _get(sid, path)
        if entry is None or entry.get("disarm_requested"):
            return _finish(sid, "disarmed", "disarmed before send", path=path,
                           notify=False)

        _patch(sid, path=path, send_target_ms=int(send_target),
               travel_seconds=int(duration), send_attempts=attempt, launching=True)
        # The landing this aim implies, said before the send rather than after
        # it: the ms alone cannot show a 2-second parity that is off, which is
        # exactly the failure that looks like "right ms, one second out".
        implied = int((send_target + send_bias - return_ms) % 2000)
        _event(sid, "sending in %.1fs (aimed at .%03d, to land +%dms past the "
               "target)%s"
               % ((send_target - now) / 1000.0, send_target % 1000, implied,
                  " - attempt %d" % attempt if attempt > 1 else ""), path=path)
        clock.sleep_until(send_target, network_lead)
        # The mechanic does not care which kind of command it is - troops
        # cancelled mid-flight walk home either way - but the game does, and so
        # must the check: verifying an attack on a barb against "support"
        # rejected every send the game had made correctly, and since the check
        # runs AFTER the request, the command was already standing in the rally
        # point when the snipe reported failure.
        ok, msg = attack_scheduler.fire_command(
            wrapper, village_id, confirm_data,
            expect="support" if support else "attack")
        lost = msg == attack_scheduler.NO_ANSWER
        if not ok and not lost:
            # The game may have made a command anyway (a launch can be refused
            # for being the wrong kind only because it exists), and a failed
            # snipe must never leave the village's defence walking to a barb.
            # Pull it back if it is there; the cancel window is minutes wide
            # and we are inside it by seconds.
            stray_id, _, stray_url = _locate_outgoing(
                wrapper, clock, village_id, snipe.get("target_x"),
                snipe.get("target_y"), send_target + duration * 1000,
                known=recorded_ids() | attempts)
            stray = ""
            if stray_url:
                stray = " - the command it made: " + recall_or_keep_trying(
                    wrapper, village_id, stray_id, stray_url, send_target,
                    _describe(snipe))
            return _finish(sid, "failed", msg + stray, path=path)

        # Measure the true send moment: the outgoing command's millisecond arrival
        # minus the (whole-second) server travel duration. Falls back to the aimed
        # moment when the page cannot be read.
        command_id, arrival_out_ms, cancel_url = locate_sent(
            wrapper, clock, village_id, snipe.get("target_x"),
            snipe.get("target_y"), send_target + duration * 1000,
            known=recorded_ids() | attempts)
        if lost and not command_id and list_is_readable(wrapper, village_id):
            return _finish(sid, "failed", msg + " - the troops did not leave", path=path)
        if command_id:
            attempts.add(command_id)
        if arrival_out_ms is not None:
            send_actual = arrival_out_ms - duration * 1000
            send_low = send_high = send_actual
            _event(sid, "send measured at .%03d (aimed .%03d, %+dms vs aim)"
                   % (send_actual % 1000, send_target % 1000,
                      send_actual - send_target), path=path)
        else:
            # Unmeasured send: bound it both ways. k is sized from the earliest
            # it may have fired and the cancel window from the latest - a wrong
            # guess in either direction would bring the troops home 2s early.
            send_low = send_target - UNMEASURED_SEND_EARLY_MS
            send_high = send_target + int(clock.rtt * 1000)
            send_actual = send_high
            _event(sid, "could not read the outgoing command's ms arrival; "
                   "bounding the send -%d/+%dms around the aim (late-safe)"
                   % (UNMEASURED_SEND_EARLY_MS, int(clock.rtt * 1000)), path=path)
        if not cancel_url:
            # It is out there all the same. The cancel is minutes away, so it
            # is looked for again by then instead of being given up here.
            _event(sid, "could not find the outgoing command yet - looking again "
                   "before the cancel", path=path)
            break

        if not window_ms:
            break
        # Window verdict: the return keeps the send's ms, so it lands this far
        # past R (an early-side send quantizes to the next slot = far past).
        past = int((send_actual - return_ms) % 2000)
        if arrival_out_ms is not None and past <= window_ms:
            _event(sid, "send inside the window - return lands +%dms of the "
                   "allowed +%d" % (past, window_ms), path=path)
            break
        time_left = return_ms - clock.server_now_ms()
        stop = _stop_retrying(
            attempt, time_left,
            attempt >= MAX_SEND_ATTEMPTS and _others_waiting(sid, path))
        if stop:
            if before_hit:
                if not recall(wrapper, village_id, command_id, cancel_url):
                    recall_or_keep_trying(wrapper, village_id, command_id, cancel_url,
                                          send_actual, _describe(snipe))
                    return _finish(sid, "failed", "no send landed inside the "
                                   "window before the hit, and cancelling the "
                                   "last one failed - it may come home AFTER "
                                   "the hit; recall it by hand", path=path)
                return _finish(sid, "missed", "no send landed inside the window "
                               "before the hit (attempt %d, %s) - cancelled at "
                               "once, so the troops are home early, well before "
                               "the hit" % (attempt, stop),
                               path=path)
            _event(sid, "stopping retries (attempt %d, %s, %ds left) - "
                   "keeping this send, late-safe"
                   % (attempt, stop, int(time_left / 1000)),
                   path=path)
            break
        # Missed: pull the troops home right away and try a later slot. A
        # measured miss is a fresh bias sample - fold it in so the next aim
        # starts closer.
        if arrival_out_ms is not None:
            send_bias = (send_bias + int(send_actual - send_target)) // 2
            reason = ("return would land +%dms vs target (window +%d)"
                      % (past, window_ms))
        else:
            reason = "send unmeasured - cannot verify the window"
        _event(sid, "attempt %d missed: %s - cancelling and re-firing"
               % (attempt, reason), path=path)
        if not recall(wrapper, village_id, command_id, cancel_url):
            _event(sid, "cancel of the missed attempt failed; keeping it "
                   "(late-safe) instead of risking a double command", path=path)
            break
        _patch(sid, path=path, launching=False)
        cancelled_at = clock.server_now_ms()
        # a cancelled command walks home for as long as it was under way
        home_ms = cancelled_at + (cancelled_at - send_actual) + 3000
        if _wait_checking_disarm(sid, clock, home_ms, path):
            return _finish(sid, "disarmed", "disarmed between window attempts; "
                           "the outgoing command was already cancelled",
                           path=path, notify=False)

    return _bring_home(wrapper, clock, snipe, path, send_low, send_high,
                       send_target + duration * 1000, command_id, cancel_url,
                       known=recorded_ids() | (attempts - {command_id}))


def _resume(wrapper, snipe, path=None):
    """Take up a cancel-snipe whose bot was stopped after (or around) the send."""
    sid, village_id = snipe.get("id"), snipe.get("village_id")
    target = snipe.get("target_x"), snipe.get("target_y")
    travel = int(snipe["travel_seconds"]) * 1000
    expected = int(snipe["send_target_ms"]) + travel
    until = int(snipe["send_target_ms"]) + _cancel_window_ms()
    known = recorded_ids() - {snipe.get("outgoing_id")}
    _event(sid, "taken up again after a restart", path=path)
    clock = _Clock()
    command_id = arrival_ms = cancel_url = None
    missing = 0
    while time.time() * 1000 < until:
        page = clock.sync(wrapper, "game.php?village=%s&screen=overview" % village_id)
        if _is_game_page(page) and clock.offset_ms is not None:
            command_id, arrival_ms, cancel_url = _locate_outgoing(
                wrapper, clock, village_id, target[0], target[1], expected, known=known)
            if command_id:
                break
            missing += 1
            if missing >= 3:
                # It is not walking, so it never left: start over.
                _patch(sid, path=path, status="armed", resume=False, launching=False)
                _event(sid, "the send never left - armed again", path=path)
                return None
        else:
            _refresh_cookies(wrapper)
        time.sleep(1.5)
    if not command_id:
        Notification.alert("TWB c-snipe: after a restart %s could not be found to recall. "
                           "Look in the rally point." % _describe(snipe))
        return _finish(sid, "failed", "not found again after a restart - look in the "
                       "rally point", path=path, notify=False)
    if arrival_ms is not None:
        send_low = send_high = arrival_ms - travel
    else:
        send_low = int(snipe["send_target_ms"]) - UNMEASURED_SEND_EARLY_MS
        send_high = int(snipe["send_target_ms"]) + int(clock.rtt * 1000)
    return _bring_home(wrapper, clock, snipe, path, send_low, send_high, expected,
                       command_id, cancel_url, known=known)


def _bring_home(wrapper, clock, snipe, path, send_low, send_high, expected_arrival,
                command_id, cancel_url, known=()):
    """The second half of a cancel-snipe: wait for the halfway point, cancel,
    and report when the troops are back."""
    sid, village_id = snipe.get("id"), snipe.get("village_id")
    return_ms = int(snipe.get("return_ms", 0))
    support = bool(snipe.get("support"))
    window_ms = int(snipe.get("window_ms") or 0)
    send_actual = send_high
    cancel_at, margin_ms, k = _plan_cancel(send_low, send_high, return_ms)
    return_planned = send_low + 2000 * k
    _patch(sid, path=path, send_ms=int(send_actual), outgoing_id=command_id,
           cancel_ms=int(cancel_at), return_planned_ms=int(return_planned))
    _event(sid, "cancel window opens at .%03d, firing +%dms in (in %.1fs) - "
           "return quantizes to .%03d (%+dms vs target)"
           % ((send_high + k * 1000) % 1000, margin_ms,
              (cancel_at - clock.server_now_ms()) / 1000.0,
              return_planned % 1000, return_planned - return_ms), path=path)

    # Wait out most of the gap; a disarm now means "bring them home ASAP".
    if _wait_checking_disarm(sid, clock,
                             cancel_at - FINAL_SYNC_SECONDS * 1000, path):
        entry = _get(sid, path) or {}
        if entry.get("status") != "running":  # deleted externally; still cancel
            _event(sid, "queue entry vanished; cancelling immediately", path=path)
        cancel_at = clock.server_now_ms() + 1500
        _event(sid, "disarm requested - cancelling now, troops return early",
               path=path)
        disarmed = True
    else:
        disarmed = False
        # Final re-sync close to C: refresh the clock offset and the cancel
        # link (same page), so drift over the multi-minute wait is gone.
        if command_id:
            page = clock.sync(
                wrapper, "game.php?village=%s&screen=info_command&id=%d&type=own"
                % (village_id, command_id))
            fresh = _extract_cancel_url(page.text) if page is not None else None
            if fresh:
                cancel_url = fresh

    def find():
        cid, _, url = _locate_outgoing(
            wrapper, clock, village_id, snipe.get("target_x"), snipe.get("target_y"),
            expected_arrival, known=known)
        return cid, url

    if not cancel_url and not disarmed:
        while not cancel_url and clock.server_now_ms() < cancel_at - 4000:
            command_id, cancel_url = find()
            if not cancel_url:
                time.sleep(2)

    # Fire the cancel with NO latency lead: the margin is already inside
    # cancel_at, and server processing lands one-way-latency further into the
    # window - never before it opens (before = the return rolls 2s early =
    # home before the hit = dead stack; past the far edge = 2s late, safe).
    if not disarmed:
        _event(sid, "cancel fires at .%03d (%dms into the return window)"
               % (cancel_at % 1000, margin_ms), path=path)
    clock.sleep_until(cancel_at, lead=False)
    cancel_actual = recall(wrapper, village_id, command_id, cancel_url, tries=2,
                           pause=0.5, find=find)
    if not cancel_actual:
        # Late is harmless here and not coming home is not, so keep at it for
        # as long as the game allows a cancel.
        until = send_high + _cancel_window_ms()
        _event(sid, "the cancel did not get through - trying again until %s"
               % time.strftime("%H:%M:%S", time.localtime(until / 1000.0)), path=path)
        Notification.alert("TWB c-snipe: could not recall %s yet. Trying until %s." % (
            _describe(snipe), time.strftime("%H:%M:%S", time.localtime(until / 1000.0))))
        while not cancel_actual and clock.server_now_ms() < until:
            time.sleep(3)
            cancel_actual = recall(wrapper, village_id, command_id, cancel_url,
                                   tries=1, find=find)
    if not cancel_actual:
        where = ("arrive as support and stay there until you recall them by hand"
                 if support else "hit the target and return on their own")
        Notification.alert("TWB c-snipe: %s could NOT be recalled - the troops will %s."
                           % (_describe(snipe), where))
        return _finish(sid, "failed", "the cancel did not get through - the troops "
                       "will %s" % where, path=path, notify=False)

    # Report what actually happened. The cancel page renders a ms-precise
    # arrival the real event does NOT follow, so it is never trusted; the
    # server-side cancel moment gives the quantized estimate (the second
    # boundaries crossed, see _plan_cancel), and the returning command's ms
    # clock in the command list is the authoritative value when readable.
    _patch(sid, path=path, cancelled_ms=int(cancel_actual))
    elapsed_s = max(0, int(cancel_actual) // 1000 - int(send_actual) // 1000)
    return_actual = int(send_actual + 2000 * elapsed_s)
    _, arrival_back_ms, _ = _locate_outgoing(
        wrapper, clock, village_id, snipe.get("target_x"),
        snipe.get("target_y"), return_actual)
    if arrival_back_ms is not None:
        return_actual = arrival_back_ms
    delta = return_actual - return_ms
    status = "disarmed" if disarmed else "done"
    window_note = ""
    if window_ms and not disarmed:
        window_note = " - window +%d %s" % (
            window_ms, "HIT" if 0 <= delta <= window_ms else "MISSED")
    summary = ("troops return at .%03d, %+dms vs target%s%s"
               % (return_actual % 1000, delta,
                  "" if arrival_back_ms is not None else " (estimated)",
                  window_note)) \
        if not disarmed else \
        "cancelled early on request; troops return ahead of the snipe moment"
    _finish(sid, status, summary, path=path, notify=not disarmed,
            return_actual_ms=int(return_actual), delta_ms=int(delta))


def run_due(wrapper, path=None, network_lead=0.0):
    """Claim and execute every due snipe, soonest first. Returns the count."""
    executed = 0
    for snipe in sorted(claim_due(path=path),
                        key=lambda s: float(s.get("start_ts", 0))):
        try:
            execute(wrapper, snipe, path=path, network_lead=network_lead)
        except Exception as exc:  # never let one bad snipe kill the thread
            logger.exception("c-snipe %s crashed", snipe.get("id"))
            _finish(snipe.get("id"), "failed", "exception: %s" % exc, path=path)
        executed += 1
    return executed
