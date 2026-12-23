"""Is a trip as long as it was planned?

Timed commands are planned on a travel time worked out beforehand, but the
game's own is the one that counts, and that can differ: a seal in the target
village or a tribe skill makes support faster for as long as it lasts, and a
unit can turn out slower than thought. The game's confirm page has all of that
in it, so nothing has to be known about where a boost comes from.

Every command is compared when it is prepared, which costs nothing. For support
that is not enough: when a boost that was counted on has ended, the send moment
is long past by then. So the first support to each village is looked at well
ahead - once per village, not per send - and what is learned there moves the
others going to it.
"""
import logging
import time

from core.notification import Notification
from game import attack_scheduler

# The look happens this share of the trip before the first send (a boost is
# worth up to about a fifth), and never closer to it than LOOK_AHEAD_MIN.
LOOK_AHEAD_SHARE = 0.25
LOOK_AHEAD_MIN = 300
# What was seen for a village holds this long.
LOOK_AGAIN_SECONDS = 3600
LOOK_TRIES = 3
LOOK_RETRY_SECONDS = 60
# A difference smaller than this is rounding.
TOLERANCE_SECONDS = 3
TOLERANCE_SHARE = 0.005
# A trip this much longer is another unit, not a boost: tell, but do not move
# others by it.
MAX_SHIFT_SHARE = 1.5

logger = logging.getLogger("TravelCheck")


class Attacks:
    """How the attack scheduler's queue is read and changed."""
    live = "pending"

    @staticmethod
    def arrival(c):
        return float(c.get("arrival_ts") or 0)

    @staticmethod
    def send(c):
        return float(c.get("send_ts") or 0)

    @staticmethod
    def move(c, send):
        c["send_ts"] = int(send)
        c["travel_seconds"] = int(Attacks.arrival(c) - send)

    @staticmethod
    def origin(c):
        return c.get("origin_id")

    @staticmethod
    def is_support(c):
        return bool(c.get("support"))


class Snipes:
    """The same for the support snipes'."""
    live = "armed"

    @staticmethod
    def arrival(c):
        return float(c.get("land_ms") or 0) / 1000.0

    @staticmethod
    def send(c):
        from game import snipe
        return float(c.get("send_est_ts")
                     or float(c.get("start_ts") or 0) + snipe.PRESTAGE_SECONDS)

    @staticmethod
    def move(c, send):
        from game import snipe
        c["send_est_ts"] = int(send)
        c["start_ts"] = int(send - snipe.PRESTAGE_SECONDS)

    @staticmethod
    def origin(c):
        return c.get("village_id")

    @staticmethod
    def is_support(c):
        return True


def _target(c):
    return str(c.get("target_x")), str(c.get("target_y"))


def _minutes(seconds):
    return "%d:%02d" % (int(seconds) // 60, int(seconds) % 60)


def same_pace(units, confirm):
    """Whether the confirmed command holds every unit it was planned with. One
    that is away may have been the slowest, and then the times do not compare."""
    if not units or attack_scheduler.has_all(units):
        return False
    try:
        return all(int((confirm or {}).get(u) or 0) > 0
                   for u, n in units.items() if int(n or 0) > 0)
    except (TypeError, ValueError):
        return False


def compare(command, actual, queue, path=None):
    """Learn from the game's travel time for one command. When the trip turns
    out longer than planned, the others of the same kind to that village leave
    earlier by as much. They are never moved later: one that was planned with
    the boost already counted in would then be late, and one that is claimed too
    early finds its own right moment. Support is told about, once per village."""
    planned = queue.arrival(command) - queue.send(command)
    if actual <= 0 or planned <= 0 or \
            abs(actual - planned) <= max(TOLERANCE_SECONDS, TOLERANCE_SHARE * planned):
        return
    ratio = actual / planned
    support = queue.is_support(command)
    result = {"moved": 0, "tell": support and not command.get("travel_told")}

    def mut(commands):
        for c in commands:
            if _target(c) != _target(command) or queue.is_support(c) != support:
                continue
            if c.get("travel_told") and c.get("id") == command.get("id"):
                result["tell"] = False
            c["travel_told"] = True
            if c.get("status") != queue.live or not 1 < ratio <= MAX_SHIFT_SHARE \
                    or c.get("travel_moved"):
                continue
            trip = (queue.arrival(c) - queue.send(c)) * ratio
            queue.move(c, queue.arrival(c) - trip)
            c["travel_moved"] = True
            result["moved"] += c.get("id") != command.get("id")
    attack_scheduler.update(mut, path)
    logger.info("trip %s -> %s|%s takes %ds instead of %ds, %d other(s) moved",
                queue.origin(command), command.get("target_x"), command.get("target_y"),
                actual, planned, result["moved"])
    if not result["tell"]:
        return
    if ratio < 1:
        why = ("A speed boost (a seal or a tribe skill) seems to be active there. The "
               "bot sends at the right moment by itself")
    else:
        why = ("A boost that was counted on seems to have ended, or a slower unit goes "
               "along. %d other command(s) to it leave earlier now" % result["moved"])
    Notification.alert("TWB: support to %s|%s takes %s instead of %s. %s." % (
        command.get("target_x"), command.get("target_y"), _minutes(actual),
        _minutes(planned), why))


def look_ahead(wrapper, queue, path=None):
    """Look at the trip of the first support to a village, if one is due for it.
    Two requests; nothing is sent. Returns whether it did."""
    now = time.time()
    villages = {}
    for c in attack_scheduler.load_schedule(path):
        if c.get("status") == queue.live and queue.is_support(c) and not c.get("wave"):
            villages.setdefault(_target(c), []).append(c)
    for target, commands in villages.items():
        first = min(commands, key=queue.send)
        trip = queue.arrival(first) - queue.send(first)
        left = queue.send(first) - now
        if not 60 < left <= max(LOOK_AHEAD_MIN, LOOK_AHEAD_SHARE * trip):
            continue
        if now - max(c.get("travel_looked") or 0 for c in commands) < LOOK_AGAIN_SECONDS \
                or int(first.get("look_tries") or 0) >= LOOK_TRIES \
                or now < float(first.get("look_after") or 0):
            continue
        units = first.get("units") or {}
        from game import csnipe
        csnipe._refresh_cookies(wrapper)
        confirm, actual, err = attack_scheduler.prepare_command(
            wrapper, queue.origin(first), first.get("target_x"), first.get("target_y"),
            units, support=True)
        seen = not err and actual > 0 and same_pace(units, confirm)

        def mut(entries):
            for c in entries:
                if _target(c) != target or not queue.is_support(c):
                    continue
                if seen:
                    c["travel_looked"] = int(now)
                elif c.get("id") == first.get("id"):
                    # Usually the troops are not home yet; its own preparation
                    # tells in the end.
                    c["look_tries"] = int(c.get("look_tries") or 0) + 1
                    c["look_after"] = now + LOOK_RETRY_SECONDS
        attack_scheduler.update(mut, path)
        if seen:
            compare(first, actual, queue, path)
        return True
    return False
