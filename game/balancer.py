"""
Village-to-village resource balancing.

Rich villages (by points) push resources to poor ones so a freshly conquered or
rim village can grow without waiting on its own tiny production. This is the
in-game "send resources" screen, not the market's trade offers - no ratio, no
counter-party, just merchants moving goods between your own villages.

Target selection is driven by how full the *receiver* is, never by what the
sender can spare: a rim village at storage 4 holds 2.8k per resource, so an
uncapped send would overflow and waste merchant trips. Amounts are always
clamped to `target_fill_pct` of the receiver's own warehouse.

"How full the receiver is" is read from the receiver's own snapshot, which it
writes when it runs - up to a full bot pass ago. A delivery that has landed
since then is invisible, and so is one still on the road, so several senders
in a row each plan against the same pre-delivery stock and fill the same empty
warehouse again: that is how a 62k warehouse ends up with 86k of wood on its
way. So every send is written down together with the moment it lands, and
`_headroom` counts anything that lands after the snapshot was taken as already
delivered. See `_mark_sent` and `_pending`.
"""
import logging
import math
import re
import time
from html import unescape

from core import ownership
from core.extractors import Extractor
from core.filemanager import FileManager

RESOURCES = ("wood", "stone", "iron")
MERCHANT_CAPACITY = 1000
# Last-resort guess at the market's speed, used only until the world has been
# measured: the classic TW market runs at 30 minutes per field divided by the
# world speed. Do not trust it - on a speed 1.5 world this predicts 20
# minutes per field and the game's own confirmation page says 1. Every send
# reads the real trip time off that page and stores it (see
# _record_merchant_speed), so this only ever decides sends made before the
# first confirmation page has been read.
MERCHANT_MINUTES_PER_FIELD = 30
# Sanity bounds for a merchant speed timed off a confirmation page. Wide on
# purpose: they reject a misread clock, not an unusually quick world.
MIN_SANE_MINUTES_PER_FIELD = 2.0
MAX_SANE_MINUTES_PER_FIELD = 120.0
# Ceiling on a computed trip, so an unknown coordinate cannot block a receiver
# for good. See ResourceBalancer.travel_seconds.
MAX_TRAVEL_SECONDS = 24 * 3600
STATE_FILE = "cache/balancer.json"
WORLD_CONFIG_FILE = "cache/world/config.json"

# read_receiver's answer when the receiver has no marketplace at all: the page
# that prints what is already on its way is simply not rendered, so there is
# nothing to read and nothing wrong with the reading.
NO_MARKET = "no_market"
# How long that verdict stands before it is checked again. A marketplace is
# built back (or catapulted down) on the scale of hours, and the cost of being
# wrong is only that a village waits one window longer for resources, so this
# is deliberately generous: the point is to stop every sender in the account
# re-asking the same dead page on every pass.
NO_MARKET_TTL = 4 * 3600

# The transport overview lists every convoy heading to any of the account's
# villages on one page. Read once and shared by every sender in the pass; the
# bot's own sends after the read are added from the ledger. See
# ResourceBalancer.receiver_state.
TRANSPORT_TTL = 5 * 60
# The last overview read, kept for the dashboard's Market page.
TRANSPORT_CACHE = "cache/transport_incoming.json"
_TRANSPORT = {"ts": 0, "incoming": None}
_RE_INFO_VILLAGE = re.compile(r'screen=info_village&(?:amp;)?id=(\d+)')
_RE_TRANSPORT_RES = re.compile(
    r'icon header (wood|stone|iron)"[^>]*>\s*</span>(.*?)</span>\s*(?:<span class="nowrap"|</td>)',
    re.S)


def parse_transport_overview(page_text):
    """{village_id: {resource: amount}} heading to each village, or None.

    Every row of the "Aankomend" list names the sending village first and the
    receiving one second, then the load. An empty list is a real answer ({}),
    told apart from a page that did not load by the overview's own form.
    """
    text = page_text or ""
    start = text.find('id="trades_table"')
    if start < 0:
        return {} if "mode=trader" in text and "overview_villages" in text else None
    end = text.find("</table>", start)
    table = text[start:end if end > 0 else len(text)]
    incoming = {}
    for row in re.findall(r"(?s)<tr[^>]*>(.*?)</tr>", table):
        ids = _RE_INFO_VILLAGE.findall(row)
        if len(ids) < 2:
            continue
        target = incoming.setdefault(ids[1], {r: 0 for r in RESOURCES})
        for res, cell in _RE_TRANSPORT_RES.findall(row):
            digits = re.sub(r"\D", "", re.sub(r"<[^>]+>", "", cell))
            target[res] += int(digits or 0)
    return incoming


def _load_state():
    if not FileManager.path_exists(STATE_FILE):
        return {}
    return FileManager.load_json_file(STATE_FILE) or {}


def _save_state(state):
    FileManager.save_json_file_atomic(state, STATE_FILE)


class ResourceBalancer:
    """Pushes spare resources from one village to poorer ones."""

    def __init__(self, wrapper, village_id):
        self.wrapper = wrapper
        self.village_id = str(village_id)
        self.logger = logging.getLogger("Balancer: %s" % village_id)

        self.enabled = False
        self.sender_min_points = 4000
        self.receiver_max_points = 1000
        self.target_fill_pct = 90
        self.fill_mode = "even"
        self.target_order = "nearest"
        self.sender_order = "nearest"
        self.send_cooldown = 3600
        self.max_sends_per_receiver = 1
        self.reserve_merchants = 0
        self.min_send_amount = 250
        self.sender_keep = 0
        # The two jobs a pass can do. Boosting is the original one: feed the
        # small villages. Ratio balancing evens out each village's own mix of
        # wood, clay and iron by swapping surpluses between villages - see
        # ratio_surplus / ratio_shortfall.
        # Read what is on its way to every village off one overview page per
        # pass, instead of opening each receiver's market page before a send.
        self.use_transport_overview = False
        self.boost_small = True
        self.ratio_balance = False
        self.ratio_margin_pct = 20
        # Minutes per field to assume until the game has told us better. None
        # means "no idea", and falls back to the classic-TW guess.
        self.merchant_minutes_per_field = None
        self._world_speed_cache = None
        # Trip time the game stated for the last send, filled in by send().
        self.last_travel_seconds = None
        # Per-resource hold-back for this village's own unpaid queue, filled in
        # by run() from the resource manager. See _needed_resources().
        self.reserve = {}

    # ---------------------------------------------------------------- helpers

    def _cooldown_left(self):
        last = _load_state().get(self.village_id, {}).get("last_send", 0)
        return max(0, int(last + self.send_cooldown - time.time()))

    def _mark_sent(self, target_id, amounts, arrival, kind=None):
        state = _load_state()
        state[self.village_id] = {
            "last_send": int(time.time()),
            "last_target": str(target_id),
            "last_amounts": amounts,
        }
        # Deliveries are tracked per receiver, so any sender can tell whether the
        # village it wants to help has already been served and how often.
        deliveries = state.setdefault("_deliveries", {})
        key = str(target_id)
        now = int(time.time())
        # Only the current window is ever read, so keep a day of history and let
        # the rest go - otherwise this list grows for the life of the world.
        history = [t for t in self._delivery_times(target_id) if t >= now - 86400]
        deliveries[key] = history + [now]
        # The same send, kept a second time with its arrival: until it lands,
        # nobody may count the receiver's warehouse as having room for it.
        flights = state.setdefault("_inflight", {})
        pending = [f for f in (flights.get(key) or [])
                   if int(f.get("arrival") or 0) >= now - 86400]
        flight = {
            "sent": now,
            "arrival": int(arrival),
            "amounts": {r: int(v) for r, v in amounts.items() if r in RESOURCES},
            "from": self.village_id,
        }
        if kind:
            flight["kind"] = kind
        pending.append(flight)
        flights[key] = pending
        _save_state(state)

    @staticmethod
    def _delivery_times(target_id):
        """Timestamps of deliveries to this receiver, oldest first.

        Older state stored a single timestamp per receiver; read it as a
        one-element history so upgrading does not lose the record.
        """
        raw = (_load_state().get("_deliveries") or {}).get(str(target_id))
        if raw is None:
            return []
        if isinstance(raw, (int, float)):
            return [int(raw)]
        return [int(t) for t in raw]

    def _last_delivery(self, target_id):
        times = self._delivery_times(target_id)
        return max(times) if times else 0

    def deliveries_in_window(self, target_id):
        """How many times this receiver has been served within one cooldown."""
        cutoff = time.time() - self.send_cooldown
        return len([t for t in self._delivery_times(target_id) if t >= cutoff])

    @staticmethod
    def _first_seen(target_id):
        """When this target first came up as needing resources.

        Without it, a target with no delivery history looks infinitely starved,
        so every sender's escape hatch fires on the same pass and they all ship
        to the same village against the same stale headroom. Stamping the first
        sighting gives the preferred sender one cooldown of exclusivity before
        anyone else is allowed to step in.
        """
        state = _load_state()
        seen = state.setdefault("_seen", {})
        key = str(target_id)
        if key not in seen:
            seen[key] = int(time.time())
            _save_state(state)
        return int(seen[key])

    @staticmethod
    def _no_market_until(target_id):
        """When this receiver's "no marketplace" verdict expires, or 0."""
        entry = (_load_state().get("_no_market") or {}).get(str(target_id))
        return int(entry or 0) + NO_MARKET_TTL if entry else 0

    @staticmethod
    def _mark_no_market(target_id):
        """Record that this receiver has no marketplace. True the first time,
        so the warning is said once rather than by every sender on every pass."""
        state = _load_state()
        marks = state.setdefault("_no_market", {})
        key = str(target_id)
        now = int(time.time())
        fresh = int(marks.get(key) or 0) + NO_MARKET_TTL > now
        marks[key] = now
        _save_state(state)
        return not fresh

    @staticmethod
    def _clear_no_market(target_id):
        """A receiver that answered properly has a marketplace again."""
        state = _load_state()
        marks = state.get("_no_market") or {}
        if marks.pop(str(target_id), None) is not None:
            _save_state(state)

    def _mark_turn(self):
        """Record that this village got its chance to send during this pass."""
        state = _load_state()
        turns = state.setdefault("_turns", {})
        turns[self.village_id] = int(time.time())
        _save_state(state)

    @staticmethod
    def _last_turn(village_id):
        """When that village last reached the sending stage of its own run."""
        return int((_load_state().get("_turns") or {}).get(str(village_id), 0))

    @staticmethod
    def _managed_villages():
        """Every managed village's last snapshot, keyed by id.

        These are written by each village at the end of its own run, so they are
        up to one full bot pass old. That is fine for points and coordinates,
        and close enough for stock levels: between passes a small village
        produces far less than the headroom being filled.
        """
        out = {}
        for name in FileManager.list_directory("cache/managed", ends_with=".json"):
            data = FileManager.load_json_file("cache/managed/%s" % name)
            if data:
                out[name.replace(".json", "")] = data
        return ownership.present(out)

    @staticmethod
    def _points(village):
        return int(((village or {}).get("public") or {}).get("points") or 0)

    @staticmethod
    def _location(village):
        loc = ((village or {}).get("public") or {}).get("location")
        if isinstance(loc, (list, tuple)) and len(loc) == 2:
            try:
                return int(loc[0]), int(loc[1])
            except (TypeError, ValueError):
                return None
        return None

    @staticmethod
    def _distance(a, b):
        if not a or not b:
            return 9999.0
        return math.hypot(a[0] - b[0], a[1] - b[1])

    def _world_speed(self):
        if self._world_speed_cache is None:
            config = FileManager.load_json_file(WORLD_CONFIG_FILE) or {}
            try:
                speed = float(config.get("speed") or 1.0)
            except (TypeError, ValueError):
                speed = 1.0
            self._world_speed_cache = speed if speed > 0 else 1.0
        return self._world_speed_cache

    def minutes_per_field(self):
        """How fast this world's merchants are.

        Three sources, best first: what the game timed for one of our own
        sends, what the config says to assume, and the classic-TW guess. The
        measurement always wins - it comes from the confirmation page of a real
        send, so it is not an estimate at all - which means the config setting
        only matters on a world that has not sent anything yet.
        """
        measured = (_load_state().get("_merchant") or {}).get("minutes_per_field")
        for candidate in (measured, self.merchant_minutes_per_field):
            try:
                value = float(candidate)
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
        return MERCHANT_MINUTES_PER_FIELD / self._world_speed()

    def _record_merchant_speed(self, distance, seconds):
        """Remember a trip the game itself timed for us.

        One send tells us everything: the confirmation page prints the one-way
        duration, and we know how far it was going. Storing the rate rather
        than the trip makes it usable for every other pair of villages.
        """
        if distance <= 0 or seconds <= 0:
            return
        rate = round(seconds / 60.0 / distance, 4)
        # One bad reading used to become the world's speed for good, and a rate
        # that is too FAST is the dangerous direction: every convoy then looks
        # delivered while it is still travelling, and the receivers overfill.
        # Seen live - a banked 1.0 min/field against a real 4.01 put
        # 23k of clay into a 22k warehouse.
        #
        # The bounds are deliberately wide. The world model (30 / world speed)
        # is only a guess and was itself five times out here, so it cannot be
        # the yardstick; these are the limits of anything physically sane on
        # any world, and exist to catch a misread clock, not to second-guess a
        # real measurement.
        if not MIN_SANE_MINUTES_PER_FIELD <= rate <= MAX_SANE_MINUTES_PER_FIELD:
            self.logger.warning(
                "Ignoring a merchant speed of %.3f min/field timed over %.1f "
                "fields - outside %g-%g, so it is a misread page rather than "
                "a fast world", rate, distance,
                MIN_SANE_MINUTES_PER_FIELD, MAX_SANE_MINUTES_PER_FIELD)
            return
        state = _load_state()
        known = (state.get("_merchant") or {}).get("minutes_per_field")
        # A measurement that disagrees with the settled rate by more than a
        # factor of two is a parse going wrong, not the world changing speed.
        # The first reading has nothing to check against and is trusted; a
        # second one that contradicts it is not, so a single bad page cannot
        # take over.
        if known and not (0.5 <= rate / float(known) <= 2.0):
            self.logger.warning(
                "Ignoring a merchant speed of %.3f min/field: this world has "
                "been timed at %.3f, and one page disagreeing by more than "
                "double is a misread, not a change", rate, float(known))
            return
        state["_merchant"] = {
            "minutes_per_field": rate,
            "measured": int(time.time()),
            "over_fields": round(distance, 3),
            "seconds": int(seconds),
        }
        _save_state(state)
        if known != rate:
            self.logger.info(
                "Merchants on this world travel %.3f min/field "
                "(timed over %.1f fields by the game itself)", rate, distance)

    def travel_seconds(self, sender, receiver):
        """How long merchants need between two villages, rounded up.

        Only used when the game has not told us directly - the first send on a
        world, or a confirmation page this cannot read. Rounding up is
        deliberate: overestimating the trip makes this village wait a little
        longer before topping the receiver up again, while underestimating it
        declares a convoy landed while it is still on the road, which is the
        exact overshoot the ledger exists to prevent.

        A missing coordinate makes `_distance` return its 9999 sentinel, which
        would park the receiver behind a convoy arriving in a hundred years,
        so the result is capped at a day - longer than any trip between two
        villages of the same account.
        """
        distance = self._distance(self._location(sender), self._location(receiver))
        return min(int(math.ceil(distance * self.minutes_per_field() * 60)),
                   MAX_TRAVEL_SECONDS)

    def read_receiver(self, target_id):
        """What the game says a village holds, can hold, and has coming.

        The receiver's own market page prints "Binnenkomende grondstoffen" -
        the exact totals of every convoy still travelling, counted by the
        server. That is the number the headroom calculation actually wants, and
        it is not an estimate: no travel model, no ledger, and no way for two
        senders to disagree about it.

        The ledger this replaces had to guess when a convoy would land, and a
        guess that runs fast writes a convoy off as delivered while it is still
        on the road - which is how a 22k warehouse ends up with 23k of clay
        booked into it by two senders who each measured the same empty space.

        The same page is rendered as the receiver, so its own stock and
        warehouse size come off it too - fresher than the snapshot it wrote at
        the end of its last run, and free, since the request is already being
        made.

        Returns None when the page cannot be read, which the caller treats as
        "do not send", because sending on an unknown headroom is the mistake
        this exists to prevent.
        """
        page = self.wrapper.get_url(
            "game.php?village=%s&screen=market&mode=call" % target_id)
        text = getattr(page, "text", "") or ""
        if not text:
            return None
        shown = ((Extractor.game_state(text) or {}).get("village") or {}).get("id")
        if shown is not None and str(shown) != str(target_id):
            # The game opens one of our own villages when asked for somebody
            # else's: this one was lost, and would get our resources.
            return None
        # A village whose marketplace is at 0 renders the page without the
        # incoming-resources table at all, which is indistinguishable from a
        # failed read if you only look for the markers. It is worth telling
        # apart: one means the session or the page is wrong and is worth a
        # warning every time, the other is a standing fact about that village
        # that no amount of retrying will change. The level is read from the
        # game's own state blob rather than the page's wording, so it does not
        # depend on the account's language.
        level = re.search(r'"market"\s*:\s*"?(\d+)', text)
        if level and int(level.group(1)) == 0:
            return NO_MARKET
        total = {}
        for res in RESOURCES:
            marker = 'id="total_%s"' % res
            start = text.find(marker)
            if start < 0:
                return None
            # The cell is sliced out before the digits are read: the game writes
            # thousands separators as their own <span>, so "23<span>.</span>000"
            # reads as 23 to anything that stops at the first tag.
            end = text.find("</td>", start)
            cell = text[start:end if end > 0 else start + 300]
            digits = re.sub(r"\D", "", re.sub(r"<[^>]+>", "", cell))
            total[res] = int(digits or 0)
        stock = {}
        for res in RESOURCES:
            found = re.search(r'"%s"\s*:\s*(\d+)' % res, text)
            if not found:
                return None
            stock[res] = int(found.group(1))
        cap = re.search(r'"storage_max"\s*:\s*(\d+)', text)
        if not cap:
            return None
        return {"incoming": total, "resources": stock,
                "storage_max": int(cap.group(1))}

    def _transport_incoming(self):
        """The account-wide incoming list, read at most once per TRANSPORT_TTL."""
        now = time.time()
        if _TRANSPORT["incoming"] is not None and now - _TRANSPORT["ts"] < TRANSPORT_TTL:
            return _TRANSPORT["incoming"], _TRANSPORT["ts"]
        page = self.wrapper.get_url(
            "game.php?village=%s&screen=overview_villages&mode=trader&type=inc&page=-1"
            % self.village_id)
        incoming = parse_transport_overview(getattr(page, "text", "") or "")
        if incoming is None:
            return None, 0
        _TRANSPORT.update(ts=now, incoming=incoming)
        try:
            FileManager.save_json_file_atomic(
                {"ts": int(now), "incoming": incoming}, TRANSPORT_CACHE)
        except Exception:
            pass  # only the dashboard reads it
        return incoming, now

    def receiver_state(self, vid, village):
        """What a receiver holds, can hold and has coming - the same answer as
        read_receiver, without opening the receiver's market page.

        Stock is its snapshot plus what it has produced since, so it errs
        towards less room, never more. What is coming is the transport
        overview plus every send of this bot made after that overview was
        read. Falls back to read_receiver when any of it is missing.
        """
        if not self.use_transport_overview:
            return self.read_receiver(vid)
        cap = int(village.get("storage_max") or 0)
        stock = village.get("resources") or {}
        if cap <= 0 or not stock:
            return self.read_receiver(vid)
        incoming, read_at = self._transport_incoming()
        if incoming is None:
            return self.read_receiver(vid)
        now = time.time()
        snapped = int(village.get("last_run") or 0)
        hours = max(0.0, now - snapped) / 3600.0
        production = village.get("production") or {}
        landed = {r: 0 for r in RESOURCES}
        coming = dict(incoming.get(str(vid)) or {r: 0 for r in RESOURCES})
        for flight in self._in_flight_table().get(str(vid)) or []:
            arrival = int(flight.get("arrival") or 0)
            amounts = {r: int(a) for r, a in (flight.get("amounts") or {}).items()
                       if r in RESOURCES}
            if snapped < arrival <= now:
                # Landed since the snapshot: no longer on the overview, not in
                # the snapshot either - without this the room is overstated by
                # exactly the convoy that just filled it.
                for res, amount in amounts.items():
                    landed[res] += amount
            elif arrival > now and int(flight.get("sent") or 0) >= read_at:
                # Sent after the overview was read, so not on it yet.
                for res, amount in amounts.items():
                    coming[res] = coming.get(res, 0) + amount
        now_stock = {r: min(cap, int(stock.get(r, 0) or 0) + landed[r]
                            + int(float(production.get(r, 0) or 0) * hours))
                     for r in RESOURCES}
        return {"incoming": coming, "resources": now_stock, "storage_max": cap}

    @staticmethod
    def _pending(flights, since):
        """Resources on the road that a snapshot taken at `since` cannot show.

        A village's snapshot records what it held when it last ran, which
        means it already includes every convoy that had landed by then and no
        others. So a send still counts as outstanding exactly while its
        arrival is later than that moment - one test that covers both a convoy
        genuinely still travelling and one that landed after the receiver last
        wrote down what it was holding.

        A receiver that has never written a `last_run` (an older snapshot)
        gives `since` of 0, so everything sent recently is counted. That is the
        safe way round: it under-fills rather than overflows.
        """
        total = {}
        for flight in flights or []:
            if int(flight.get("arrival") or 0) <= since:
                continue
            for res, amount in (flight.get("amounts") or {}).items():
                if res in RESOURCES:
                    total[res] = total.get(res, 0) + int(amount)
        return total

    @staticmethod
    def _in_flight_table():
        """Every receiver's outstanding convoys, read once per pass."""
        return _load_state().get("_inflight") or {}

    def _fill_ratio(self, village, coming=None):
        """How full the village is, 0..1, averaged over the three resources.

        Counts inbound convoys as already delivered, so `target_order`
        "emptiest" stops ranking a village that has three loads on the way
        ahead of one that has none.
        """
        cap = int(village.get("storage_max") or 0)
        if cap <= 0:
            return 1.0
        res = village.get("resources") or {}
        coming = coming or {}
        total = sum(min(int(res.get(r, 0) or 0) + coming.get(r, 0), cap)
                    for r in RESOURCES)
        return total / float(cap * len(RESOURCES))

    def _headroom(self, village, coming=None):
        """Per-resource room left below target_fill_pct of the receiver's cap.

        Resources still walking towards the village count as if they had
        arrived. Without that every sender plans against the same
        pre-delivery stock, and three of them independently fill the same
        empty warehouse - which is how a 62k warehouse gets 86k of wood.
        """
        cap = int(village.get("storage_max") or 0)
        if cap <= 0:
            return {}
        ceiling = int(cap * self.target_fill_pct / 100.0)
        res = village.get("resources") or {}
        coming = coming or {}
        room = {}
        for r in RESOURCES:
            have = int(res.get(r, 0) or 0) + coming.get(r, 0)
            if ceiling > have:
                room[r] = ceiling - have
        return room

    # ----------------------------------------------------------------- picking

    def pick_targets(self, villages, my_points):
        """Villages under the receiver threshold that still have room, ordered
        by the configured preference. The sender never targets itself, and a
        village only counts as a receiver if it is genuinely poorer."""
        me = villages.get(self.village_id) or {}
        my_loc = self._location(me)
        # One read of the ledger for the whole pass; every candidate below is
        # judged on stock plus whatever is still walking towards it.
        flights = self._in_flight_table()

        candidates = []
        for vid, village in villages.items():
            if vid == self.village_id:
                continue
            points = self._points(village)
            if points > self.receiver_max_points or points >= my_points:
                continue
            # Known to have no marketplace, so its incoming-resources page will
            # not render and the headroom cannot be measured. Skipping it here
            # rather than at the end of the pass is what saves the request -
            # one per sender per pass, for a village that cannot be helped.
            if self._no_market_until(vid) > time.time():
                self.logger.debug(
                    "Skipping %s: no marketplace, nothing to read there", vid)
                continue
            coming = self._pending(flights.get(vid),
                                   int(village.get("last_run") or 0))
            room = self._headroom(village, coming)
            if not any(v >= self.min_send_amount for v in room.values()):
                if coming:
                    self.logger.debug(
                        "Skipping %s: %s already on the way covers its room",
                        vid, ", ".join("%d %s" % (v, k)
                                       for k, v in coming.items()))
                continue
            candidates.append((vid, village, room, coming))

        if self.target_order == "emptiest":
            candidates.sort(key=lambda c: self._fill_ratio(c[1], c[3]))
        else:
            candidates.sort(
                key=lambda c: self._distance(my_loc, self._location(c[1])))
        return [(vid, village, room) for vid, village, room, _ in candidates]

    @staticmethod
    def _needed_resources(requested):
        """What a village still cannot pay for, per resource.

        `requested` is the resource manager's {source: {resource: shortfall}}:
        an entry appears only when the village wants something it cannot
        currently afford, and is zeroed again as soon as it can.

        Two things are deliberately dropped. `pop` is not a resource - it is
        missing farm space, and no amount of wood fixes it, so a village that
        wants a farm it has no room for must not be stopped from giving its
        overflowing warehouse away. And sources are combined with max() rather
        than sum(): each one computes its shortfall against the same stock, so
        adding them up counts the same missing wood once per queue item.
        """
        need = {}
        for wants in (requested or {}).values():
            for res, amount in (wants or {}).items():
                if res in RESOURCES and amount and int(amount) > 0:
                    need[res] = max(need.get(res, 0), int(amount))
        return need

    def _spare(self, res, stock):
        """How much of one resource this village may give away.

        Held back: the flat `sender_keep`, plus whatever its own build or
        recruit queue still cannot pay for. Reserving the shortfall alone, and
        only of the resource that is actually short, is the whole difference
        between a queue item costing the sender 5k wood and it costing every
        send the village would otherwise have made.
        """
        have = int(stock.get(res, 0) or 0)
        return max(0, have - self.sender_keep - int(self.reserve.get(res, 0)))

    def _spare_stock(self, village):
        """Total resources this village could give away.

        Reads another village's snapshot, so the queue shortfall comes from the
        `required_resources` it wrote there rather than from a live manager.
        """
        res = village.get("resources") or {}
        need = self._needed_resources(village.get("required_resources"))
        return sum(max(0, int(res.get(r, 0) or 0) - self.sender_keep - need.get(r, 0))
                   for r in RESOURCES)

    def _spare_fill(self, village):
        """Spare stock as a fraction of this village's own warehouse, 0..1.

        Ranking on raw stock always hands the job to whoever built the biggest
        warehouse, even when it sits half empty while a smaller village is
        about to overflow. Measuring each sender against its own capacity picks
        the one closest to wasting production instead.
        """
        cap = int(village.get("storage_max") or 0)
        if cap <= 0:
            return 0.0
        return self._spare_stock(village) / float(cap * len(RESOURCES))

    def rank_senders(self, villages, target):
        """Qualifying senders for one target, best first.

        'nearest' is relative to the target, so the ranking is computed per
        target rather than once globally.

        Every sender must rank a given target identically - that agreement is
        what lets `may_serve` decide who owns it without any of them talking to
        each other - so ties break on village id rather than on whatever order
        the snapshots happened to be read off disk in.
        """
        target_loc = self._location(target)
        senders = [
            (vid, v) for vid, v in villages.items()
            if self._points(v) >= self.sender_min_points
            and self._points(v) > self._points(target)
        ]
        if self.sender_order == "most_resources":
            senders.sort(key=lambda s: (-self._spare_stock(s[1]), s[0]))
        elif self.sender_order == "fullest":
            senders.sort(key=lambda s: (-self._spare_fill(s[1]), s[0]))
        elif self.sender_order == "highest_points":
            senders.sort(key=lambda s: (-self._points(s[1]), s[0]))
        else:
            senders.sort(
                key=lambda s: (self._distance(target_loc, self._location(s[1])),
                               s[0]))
        return [vid for vid, _ in senders]

    def may_serve(self, target_id, ranked):
        """Whether this village should be the one to feed `target_id`.

        The preferred sender always may. A lower-ranked one steps in only once
        the preferred sender has demonstrably passed on the job - otherwise a
        target whose designated sender is out of merchants (the normal state for
        a heavy trading village) would never be fed at all.

        "Passed on the job" used to mean "the target has gone a full cooldown
        without a delivery", and that opens the door for every sender at the
        same instant the target becomes eligible again. Whichever village the
        bot happens to visit first that pass claims it, `max_sends_per_receiver`
        then locks everyone else out, and the configured order never gets a
        say: the village at the top of the run order feeds the whole rim.

        Measuring against the preferred sender's own last turn removes the
        race. It has to have actually run, and left this target unserved,
        before anyone else may take it.
        """
        if not ranked or ranked[0] == self.village_id:
            return True
        if self.village_id not in ranked:
            return False
        preferred = ranked[0]
        turn = self._last_turn(preferred)
        opened = self._eligible_since(target_id)
        # The preferred sender has run since this receiver came back up for a
        # delivery, and still sent it nothing: no merchants, or nothing to
        # spare. Comparing against when the *window* opened rather than
        # against the last delivery matters - a turn taken while the receiver
        # was still in its cooldown is not a turn it passed on.
        if turn > opened:
            self.logger.debug(
                "Stepping in for %s: preferred sender %s had its turn and passed",
                target_id, preferred)
            return True
        # Backstop for a preferred sender that is not running at all - never
        # has, or not since before the window opened a whole cooldown ago.
        # Without it a paused or balancer-disabled village would still rank
        # first and quietly starve everything it was picked for.
        idle = time.time() - max(turn, opened)
        if idle >= self.send_cooldown:
            self.logger.debug(
                "Stepping in for %s: preferred sender %s has not run in %ds",
                target_id, preferred, int(idle))
            return True
        return False

    def _eligible_since(self, target_id):
        """When this receiver last became free to accept another delivery.

        `max_sends_per_receiver` deliveries inside one cooldown fill the
        window, so it reopens when the oldest of those ages out. A receiver
        that has never had a full window has been eligible since it was first
        seen as needy.
        """
        cap = max(1, self.max_sends_per_receiver)
        times = sorted(self._delivery_times(target_id))
        if len(times) >= cap:
            return times[-cap] + self.send_cooldown
        return self._first_seen(target_id)

    # ------------------------------------------------------------------ market

    @staticmethod
    def parse_travel_seconds(page_text):
        """The one-way trip time the confirmation page itself states.

        The page lists the duration, then the arrival, then the return - but
        under translated labels, so matching on the words would only work in
        one language. The times are read as a group instead and made to prove
        themselves: the return is exactly one duration after the arrival, so a
        stated duration is believable when some later pair of clocks is exactly
        that far apart.

        The three are found by their relationship rather than by position. They
        are not the last three clocks on the page: the server clock sits in the
        footer, after all of them, and assuming otherwise measured the gap
        between the return and the footer instead - which matches nothing, so
        every real confirmation page was rejected and the world's merchant
        speed was never learned. A page of

            2:19:33   22:53:15   01:12:48   20:33:42
            duration  arrival    return     server clock

        now reads 8373 seconds, because 01:12:48 is 2:19:33 after 22:53:15.

        Anything that fails to line up returns None, and the caller falls back
        to the distance model.
        """
        times = [int(h) * 3600 + int(m) * 60 + int(sec)
                 for h, m, sec in re.findall(
                     r"\b(\d{1,3}):([0-5]\d):([0-5]\d)\b", page_text)]
        if len(times) < 3:
            return None
        # Ordered triple: the duration is printed before the arrival, and the
        # arrival before the return. Requiring the order stops a coincidental
        # gap elsewhere on the page from being read as a trip time.
        for i, duration in enumerate(times):
            if not 0 < duration <= MAX_TRAVEL_SECONDS:
                continue
            for j in range(i + 1, len(times)):
                for k in range(j + 1, len(times)):
                    if (times[k] - times[j]) % 86400 == duration:
                        return duration
        return None

    def merchants_available(self, page_text):
        found = re.search(r'market_merchant_available_count">(\d+)', page_text)
        return int(found.group(1)) if found else 0

    def _plan(self, room, stock, merchants):
        """Split the free merchants over the resources the target has room for.

        Merchants are the scarce thing and they are *discrete*: one carries 1000
        of a single resource, and a 3056 send occupies four of them, not 3.056.
        Budgeting in raw resources instead of whole merchants overcommits, so
        both modes below settle up in whole merchants before returning. Every
        plan is capped by merchants, by the sender's own stock, and by the
        receiver's headroom.
        """
        if self.fill_mode == "even":
            return self._plan_even(room, stock, merchants)
        return self._plan_biggest_gap(room, stock, merchants)

    def _plan_biggest_gap(self, room, stock, merchants):
        """Fill the emptiest resource to the ceiling, then the next one.

        Cheap and fine while the budget is small next to the gaps, but a big
        budget lets the first resource leapfrog the others in a single send.
        """
        plan = {}
        left = int(merchants)
        # Biggest need first: a merchant is worth most where the gap is widest.
        for res, want in sorted(room.items(), key=lambda kv: -kv[1]):
            if left < 1:
                break
            amount = min(int(want), self._spare(res, stock),
                         left * MERCHANT_CAPACITY)
            if amount < self.min_send_amount:
                continue
            plan[res] = amount
            left -= -(-amount // MERCHANT_CAPACITY)  # ceil
        return plan

    def _plan_even(self, room, stock, merchants):
        """Level the receiver's three resources instead of topping one up.

        Every resource shares one ceiling, so the one with the most room is the
        one the receiver has least of. Pouring the whole budget into it - what
        biggest-gap-first does - can push it past the others in a single send:
        1334 wood next to 16274 iron becomes 18334 wood next to 3949 stone.

        So the budget floods in from the bottom instead, like water finding its
        level: the emptiest resource rises to meet the second emptiest, then
        both rise together, until the merchants run out. The receiver ends up
        as flat as the budget allows; the sender gives up uneven amounts, which
        is the cheaper problem to have in a developed village.
        """
        # How far each resource *could* be raised. The sender's stock only caps
        # that distance - it must never decide the ordering. Folding stock in
        # any earlier ranks the resources by what the sender happens to hold
        # and levels the wrong ones: a receiver on 9809 iron and 97061 stone,
        # fed by a sender sitting on stone, gets its fullest resource topped up.
        cap = {}
        for res, want in room.items():
            limit = min(int(want), self._spare(res, stock))
            if limit > 0:
                cap[res] = limit
        # Nothing is pushed up on its own. The water line below only levels the
        # resources this sender can supply, so one sitting on stone alone used
        # to "level" a receiver on 15k wood, 48k stone and 12k iron by sending
        # it 58k stone: a quarter of all live sends left the receiver more
        # lopsided than they found it, and each one used up the receiver's
        # delivery for the window on the resource it needed least. So a
        # resource may rise no higher than the best of the other two can get -
        # by what this send brings, or by where it already stands. A village
        # that is short across the board still gets everything the sender has;
        # a send that could only widen the gap is left for a sender that can
        # close it.
        reach = {r: int(room.get(r, 0)) - cap.get(r, 0) for r in RESOURCES}
        for res in list(cap):
            others = min(reach[r] for r in RESOURCES if r != res)
            cap[res] = min(cap[res], int(room[res]) - others)
            if cap[res] <= 0:
                del cap[res]
        budget = int(merchants) * MERCHANT_CAPACITY
        if not cap or budget <= 0:
            return {}

        def fill_to(line):
            """Raise everything that sits deeper than `line` up to it."""
            return {r: min(max(0, int(room[r]) - line), cap[r]) for r in cap}

        # The water line is a distance below the ceiling, shared by all three.
        # A high line costs nothing, a line of 0 fills every resource to the
        # ceiling; the lowest line the budget can pay for is the flattest
        # outcome available. Resources the sender cannot supply drop out at
        # their cap on their own, and their share of the budget goes to the
        # rest, which is exactly what should happen.
        low, high = 0, max(int(room[r]) for r in cap)
        while low < high:
            mid = (low + high) // 2
            if sum(fill_to(mid).values()) > budget:
                low = mid + 1
            else:
                high = mid

        # A zero allocation is not a send; min_send_amount may itself be 0.
        plan = {r: a for r, a in fill_to(low).items()
                if a > 0 and a >= self.min_send_amount}
        # Budgeting in resources rather than merchants can round up to one
        # merchant per resource over once the per-resource ceil is applied.
        # Shave the biggest allocation down to a whole merchant until it fits.
        while plan and self.merchants_for(plan) > merchants:
            res = max(plan, key=lambda r: plan[r])
            plan[res] -= plan[res] % MERCHANT_CAPACITY or MERCHANT_CAPACITY
            if plan[res] <= 0 or plan[res] < self.min_send_amount:
                del plan[res]
        return plan

    # ----------------------------------------------------------- ratio pass

    def ratio_surplus(self, stock):
        """What this village holds too much of next to its own other two.

        A village's mix is judged against itself, never against anyone else's
        warehouse: 200k clay next to 25k iron is a surplus of clay whatever
        the size of the village, and 4k of everything is no surplus at all. A
        resource counts once it is more than ratio_margin_pct above the
        village's own average, and only the part above that average may go -
        so a sender never ends up short of what it just gave away. What its
        own queue is waiting for is held back first, as for any send.
        """
        have = {r: int(stock.get(r, 0) or 0) for r in RESOURCES}
        mean = sum(have.values()) / 3.0
        over = mean * (1 + self.ratio_margin_pct / 100.0)
        surplus = {}
        for res in RESOURCES:
            if have[res] > over:
                amount = min(int(have[res] - mean), self._spare(res, have))
                if amount >= max(1, self.min_send_amount):
                    surplus[res] = amount
        return surplus

    def ratio_shortfall(self, stock, coming=None, storage_max=0):
        """What a receiver is short of next to its own other two.

        The mirror of ratio_surplus: a resource more than ratio_margin_pct
        under the village's own average is short by the distance to that
        average. Whatever is already on its way counts as delivered, and
        nothing is planned past target_fill_pct of the receiver's warehouse.
        The two margins leave a dead band around the average, so a village
        that has just been levelled is neither a sender nor a receiver of
        that resource on the next pass - nothing goes back and forth.
        """
        coming = coming or {}
        have = {r: int(stock.get(r, 0) or 0) + int(coming.get(r, 0) or 0)
                for r in RESOURCES}
        mean = sum(have.values()) / 3.0
        under = mean * (1 - self.ratio_margin_pct / 100.0)
        ceiling = int(int(storage_max or 0) * self.target_fill_pct / 100.0)
        short = {}
        for res in RESOURCES:
            if have[res] >= under:
                continue
            amount = int(mean - have[res])
            if ceiling:
                amount = min(amount, ceiling - have[res])
            if amount >= max(1, self.min_send_amount):
                short[res] = amount
        return short

    def pick_ratio_targets(self, villages, surplus):
        """Villages short of something this one has too much of, neediest
        first. Judged on their snapshots plus the in-flight ledger; the amount
        is measured again live right before anything is sent."""
        if not surplus:
            return []
        me = villages.get(self.village_id) or {}
        my_loc = self._location(me)
        flights = self._in_flight_table()
        candidates = []
        for vid, village in villages.items():
            if vid == self.village_id:
                continue
            if self._no_market_until(vid) > time.time():
                continue
            coming = self._pending(flights.get(vid),
                                   int(village.get("last_run") or 0))
            short = self.ratio_shortfall(village.get("resources") or {}, coming,
                                         village.get("storage_max") or 0)
            match = {r: min(short[r], surplus[r]) for r in short if r in surplus}
            if not match:
                continue
            candidates.append((-sum(match.values()),
                               self._distance(my_loc, self._location(village)),
                               vid, village))
        candidates.sort(key=lambda c: (c[0], c[1], c[2]))
        return [(vid, village) for _, _, vid, village in candidates]

    def plan_ratio(self, short, surplus, merchants):
        """Fit a swap into the free merchants: each resource the receiver is
        short of and this village has spare, biggest first, in whole merchant
        loads where it has to be cut."""
        plan = {}
        left = int(merchants)
        wants = {r: min(short[r], surplus[r]) for r in short if r in surplus}
        for res, amount in sorted(wants.items(), key=lambda kv: (-kv[1], kv[0])):
            if left < 1:
                break
            amount = min(amount, left * MERCHANT_CAPACITY)
            if amount < max(1, self.min_send_amount):
                continue
            plan[res] = amount
            left -= -(-amount // MERCHANT_CAPACITY)
        return plan

    @staticmethod
    def merchants_for(plan):
        """Whole merchants a plan occupies."""
        return sum(-(-v // MERCHANT_CAPACITY) for v in plan.values())

    def send(self, target, amounts):
        """Two-step in-game send: fill the form, then confirm it.

        The confirm page echoes hidden fields (a per-send token among them);
        posting them straight back keeps this working without hard-coding names
        the game may change. Worlds that set confirmation_skipping_hash still
        work - the first response is then already the result page.

        The confirmation page also states how long the merchants will be on the
        road. That is the one number the bot cannot work out for itself, so it
        is read off into `last_travel_seconds` on the way past; run() turns it
        into the delivery's arrival time.
        """
        self.last_travel_seconds = None
        loc = self._location(target)
        if not loc:
            self.logger.warning("Target has no coordinates, skipping")
            return False

        payload = {
            "x": loc[0],
            "y": loc[1],
            "target_type": "coord",
            "input": "%d|%d" % loc,
            "h": self.wrapper.last_h,
        }
        for res in RESOURCES:
            payload[res] = amounts.get(res, "") or ""

        url = ("game.php?village=%s&screen=market&mode=send&try=confirm_send"
               % self.village_id)
        result = self.wrapper.post_url(url, data=payload)
        if not result:
            return False

        # The confirmation form carries its own action URL, which is NOT the one
        # the first step was posted to: it is screen=market&action=send with a
        # fresh h token in the query string. Posting the confirmation anywhere
        # else silently re-renders the send form and dispatches nothing, so the
        # action is always read back off the page rather than reconstructed.
        form = re.search(r'<form[^>]*id="market-confirm-form"[^>]*>', result.text)
        if not form:
            self.logger.warning(
                "No confirmation form returned - nothing was sent to %s",
                amounts and target.get("name"))
            return False
        action = re.search(r'action="([^"]+)"', form.group(0))
        if not action:
            self.logger.warning("Confirmation form has no action, nothing sent")
            return False
        confirm_url = unescape(action.group(1))

        self.last_travel_seconds = self.parse_travel_seconds(result.text)

        hidden = dict(re.findall(
            r'<input[^>]*type="hidden"[^>]*name="([^"]+)"[^>]*value="([^"]*)"',
            result.text))
        if not hidden:
            self.logger.warning("Confirmation form has no fields, nothing sent")
            return False

        confirmed = self.wrapper.post_url(confirm_url, data=hidden)
        if not confirmed or not Extractor.game_state(confirmed):
            self.logger.warning("The send did not go through")
            return False
        # Still sitting on the confirmation page means the send did not go
        # through; never report a phantom delivery.
        if 'id="market-confirm-form"' in confirmed.text:
            self.logger.warning(
                "Send was not confirmed by the game, treating as failed")
            return False
        return True

    # -------------------------------------------------------------------- main

    def run(self, my_points, my_stock, my_needs=None, merchants_free=None):
        """Send spare resources to poorer villages. Returns sends performed.

        `merchants_free` is how many merchants the production overview says are
        home, when the caller has it. With none free the market is not opened
        at all: the page would only say the same thing.

        `my_needs` is the resource manager's request table. It used to be a
        single boolean that vetoed the whole run - one unpaid queue item and a
        village with three full warehouses sent nothing to anybody, including
        the two resources it was drowning in. It is now a per-resource
        hold-back instead: the queue keeps first claim on what it is short of,
        and everything above that still goes out.
        """
        if not self.enabled:
            return 0
        if my_points < self.sender_min_points:
            self.logger.debug(
                "Not a sender: %d points is under the %d threshold",
                my_points, self.sender_min_points)
            return 0
        # From here on this village counts as having had its turn this pass,
        # whether or not it ends up sending anything. Everything below is a
        # reason it *cannot* send - its own cooldown, no free merchants,
        # nothing spare - and each of those is a reason a lower-ranked sender
        # should be allowed to cover for it.
        self._mark_turn()
        self.reserve = self._needed_resources(my_needs)
        if self.reserve:
            self.logger.debug(
                "Holding back for this village's own queue: %s",
                ", ".join("%d %s" % (v, k) for k, v in self.reserve.items()))
        left = self._cooldown_left()
        if left:
            self.logger.debug("Not sending for another %d seconds", left)
            return 0

        villages = self._managed_villages()
        targets = self.pick_targets(villages, my_points) if self.boost_small else []
        ratio_targets = self.pick_ratio_targets(
            villages, self.ratio_surplus(my_stock)) if self.ratio_balance else []
        if not targets and not ratio_targets:
            self.logger.debug(
                "Nothing to send: no village under %d points has room%s",
                self.receiver_max_points,
                ", and nobody is short of what this village has too much of"
                if self.ratio_balance else "")
            return 0

        if merchants_free is not None and merchants_free - self.reserve_merchants < 1:
            self.logger.info(
                "No merchants free to balance resources (%d reserved)",
                self.reserve_merchants)
            return 0

        url = "game.php?village=%s&screen=market&mode=send" % self.village_id
        page = self.wrapper.get_url(url)
        if not page:
            return 0
        merchants = self.merchants_available(page.text) - self.reserve_merchants
        if merchants < 1:
            self.logger.info(
                "No merchants free to balance resources (%d reserved)",
                self.reserve_merchants)
            return 0

        sent = 0
        # Every eligible receiver is considered; the cap is per receiver, not
        # per sender, so one sender can top up several villages in a pass while
        # no village gets served twice over.
        for vid, target, room in targets:
            if merchants < 1:
                break
            served = self.deliveries_in_window(vid)
            if served >= self.max_sends_per_receiver:
                self.logger.debug(
                    "Skipping %s: already had %d delivery/deliveries this window",
                    vid, served)
                continue
            if not self.may_serve(vid, self.rank_senders(villages, target)):
                self.logger.debug(
                    "Leaving %s to a better-ranked sender", vid)
                continue
            # Asked of the snapshot first because the live reading below costs
            # a request: a sender with nothing this receiver is short of has no
            # reason to go and look.
            if not self._plan(room, my_stock, merchants):
                self.logger.debug(
                    "Skipping %s: nothing spare here that it is short of", vid)
                continue
            # Everything up to here ran off cached snapshots and the in-flight
            # ledger, which is fine for choosing who to help. It is not good
            # enough to decide how much: the ledger has to predict when convoys
            # land, and a prediction that runs fast frees up room that does not
            # exist. So the room is re-measured against what the server says is
            # actually on its way, immediately before committing merchants.
            live = self.receiver_state(vid, target)
            if live is NO_MARKET:
                # Said once per village per TTL rather than once per sender per
                # pass: with 50 senders this was 200+ identical warnings a day
                # about a single village, which is how a real one gets missed.
                if self._mark_no_market(vid):
                    self.logger.warning(
                        "%s has no marketplace, so what is already on its way "
                        "cannot be read - it will not be balanced until one is "
                        "built there", target.get("name") or vid)
                continue
            if live is None:
                self.logger.warning(
                    "Could not read what is already heading to %s - not "
                    "sending rather than guessing", vid)
                continue
            self._clear_no_market(vid)
            incoming = live["incoming"]
            room = self._headroom(live, incoming)
            if not any(v >= self.min_send_amount for v in room.values()):
                self.logger.info(
                    "Skipping %s: %s already on the way fills it", vid,
                    ", ".join("%d %s" % (v, k) for k, v in incoming.items() if v))
                continue
            plan = self._plan(room, my_stock, merchants)
            if not plan:
                continue
            used = self.merchants_for(plan)
            name = target.get("name") or vid
            self.logger.info(
                "Sending %s to %s (%d merchants)",
                ", ".join("%d %s" % (v, k) for k, v in plan.items()), name, used)
            if not self.send(target, plan):
                continue
            self.wrapper.reporter.report(
                self.village_id, "TWB_BALANCE",
                "Sent %s to %s" % (
                    ", ".join("%d %s" % (v, k) for k, v in plan.items()), name))
            for res, amount in plan.items():
                my_stock[res] = max(0, int(my_stock.get(res, 0)) - amount)
            merchants -= used
            self._book_send(vid, target, plan, villages, "boost")
            sent += 1

        if self.ratio_balance and merchants >= 1:
            sent += self._ratio_pass(villages, my_stock, merchants)
        return sent

    def _book_send(self, vid, target, plan, villages, kind=None):
        """Write a send down so nobody plans against the same warehouse room."""
        me = villages.get(self.village_id)
        here, there = self._location(me), self._location(target)
        travel = self.last_travel_seconds
        if travel and here and there:
            # The game timed this trip, and both ends are known, so it also
            # measures this world's merchants for every later send. Both
            # coordinates have to be real: `_distance` answers 9999 for a
            # missing one, which would bank an absurdly fast rate and make
            # every future convoy look like it had already landed.
            self._record_merchant_speed(self._distance(here, there), travel)
        elif not travel:
            travel = self.travel_seconds(me, target)
        self._mark_sent(vid, plan, time.time() + travel, kind)

    def _ratio_pass(self, villages, my_stock, merchants):
        """Swap this village's surpluses for other villages' shortfalls.

        Runs after the small villages have been served, on the merchants they
        left. Each send carries only resources this village holds too much of
        to a village holding too little of them, so a def village drowning in
        iron feeds the off villages that are starved of it, and they pay it
        back in the clay they have piled up when their own turn comes.
        Receivers are measured live first, exactly as a boost send is.
        """
        sent = 0
        for vid, target in self.pick_ratio_targets(
                villages, self.ratio_surplus(my_stock)):
            if merchants < 1:
                break
            surplus = self.ratio_surplus(my_stock)
            if not surplus:
                break
            live = self.receiver_state(vid, target)
            if live is NO_MARKET:
                self._mark_no_market(vid)
                continue
            if live is None:
                self.logger.warning(
                    "Could not read what is already heading to %s - not "
                    "sending rather than guessing", vid)
                continue
            self._clear_no_market(vid)
            short = self.ratio_shortfall(live["resources"], live["incoming"],
                                         live["storage_max"])
            plan = self.plan_ratio(short, surplus, merchants)
            if not plan:
                continue
            used = self.merchants_for(plan)
            name = target.get("name") or vid
            self.logger.info(
                "Evening out: sending %s to %s (%d merchants)",
                ", ".join("%d %s" % (v, k) for k, v in plan.items()), name, used)
            if not self.send(target, plan):
                continue
            self.wrapper.reporter.report(
                self.village_id, "TWB_BALANCE",
                "Evened out: sent %s to %s" % (
                    ", ".join("%d %s" % (v, k) for k, v in plan.items()), name))
            for res, amount in plan.items():
                my_stock[res] = max(0, int(my_stock.get(res, 0)) - amount)
            merchants -= used
            self._book_send(vid, target, plan, villages, "ratio")
            sent += 1
        return sent
