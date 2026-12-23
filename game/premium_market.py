"""
Premium exchange watcher.

The premium exchange is one market per world: it holds a stock of each
resource up to a capacity, and its price moves with how full it is. Selling
resources for premium points is only possible while there is room under the
capacity, and the price is best right after somebody has bought the market
out. Those windows are short - players pile in within minutes, at their busiest
in the morning and when people come home from work - and on an older world the
market sits full most of the day.

A human can not watch for that; the bot can. This module only watches: it
reads the exchange page on a clock of its own (a random 13-19 minutes by
default, active hours only) and keeps the history, so the dashboard's Market
page can show when the windows open on this world and what a sensible price is
before anything is sold. One read covers the whole account - it is the same
market from every village.

Prices, as the game computes them (PremiumExchange.receiveData):
- rate[res] is the marginal price in points per resource,
  base - elasticity * stock / (capacity + stock_size_modifier);
- the "Koers" the exchange screen prints is what one point buys, found by the
  game's own capped search (see koers()), with the 3% buy tax and the price
  rising as the stock drops. Selling a point's worth
  costs about 1 / rate (no sell tax on the worlds seen so far), and each sale
  pushes the stock up and the price down.

Selling (premium.sell, ALPHA) rides on the same reading: right after it, a
resource whose Koers is at or below its start (max_rate) is sold until the
Koers would pass its stop (stop_rate), out of
villages' resources above premium.keep_pct, cheapest resource first, capped at
premium.max_pp_per_day. Every sale is quoted by the game first and only
confirmed when the quote still holds. With buy on it also buys, but only at
the extremes: see plan_buy().

Settings live in config.json under "premium". Tracking and selling ship off.
"""

import json
import logging
import math
import random
import time

from core.extractors import Extractor
from core import ownership
from core.filemanager import FileManager
from core.notification import Notification

logger = logging.getLogger("PremiumMarket")

RESOURCES = ("wood", "stone", "iron")
STATE_FILE = "cache/premium_market.json"
# Written by the dashboard's "Check now" button, removed once served: read the
# exchange on the next tick instead of waiting for the clock.
CHECK_REQUEST = "cache/premium_check.json"
HISTORY_FILE = "cache/premium_market_history.json"
# Two weeks of reads at the fastest sane interval is ~1500 rows; keep a little
# more so a slower clock still shows a fortnight.
HISTORY_DAYS = 14
HISTORY_MAX_ROWS = 2500
# A reading sells from at most this many villages, so a wide window never turns
# into a burst of requests.
MAX_SALES_PER_READ = 4
SALES_KEPT = 2000
# Balanced selling: how far (percent of the warehouse) one resource may be
# sold below the smallest of the other two
BALANCE_SLACK_PCT = 25
# Seconds between two transactions of one reading: the exchange answers a
# transaction that comes too soon after the last with "still processing"
SALE_GAP_SECONDS = 4
# How long a purchase is on its way when the exchange does not say.
DELIVERY_SECONDS = 2 * 3600
# A sold point may cost this much more than the Koers limit before the quote
# is refused: the Koers is a buy price (3% tax), and each sale moves the price.
QUOTE_SLACK = 1.06

DEFAULTS = {
    "track_market": False,
    "track_min_minutes": 13,
    "track_max_minutes": 19,
    "sell": False,
    # Start selling a resource only while the exchange's Koers is at or below
    # this many resources per point; 0 never sells that resource.
    "max_rate": {"wood": 0, "stone": 0, "iron": 0},
    # Once started, keep selling until the Koers would pass this; 0 = the same
    # as the start. A high number sells until the market is full.
    "stop_rate": {"wood": 0, "stone": 0, "iron": 0},
    # A village keeps at least this percent of its warehouse of a resource.
    "keep_pct": 50,
    "max_pp_per_day": 50,
    # Never sell a resource a village is short of next to its own other two.
    "skip_short": True,
    # Sell against the market's own level instead of fixed numbers: start when
    # the Koers is sell_start_pct below the median of the last 24 hours and
    # keep going until it is less than sell_stop_pct below it.
    "sell_relative": False,
    # Sell only what a village has above the average of its three resources,
    # so the cheapest one is not sold down while the others pile up.
    "sell_surplus_only": False,
    # Spread a reading's sale over the resources a merchant (1000) at a time:
    # each goes to the resource that is cheapest at that moment, never taking
    # one more than a few loads below the smallest of the other two.
    "sell_balanced": False,
    # A resource at or above this percent of the warehouse is sold down by ten
    # points whatever the Koers - it would otherwise overflow (0 = off).
    "sell_overflow_pct": 0,
    # A resource at or above this percent of the warehouse already sells at the
    # market's usual price (the 24-hour median, or the stop rate without
    # history) instead of waiting for a cheap moment (0 = off).
    "sell_full_pct": 0,
    "sell_start_pct": 20,
    "sell_stop_pct": 10,
    # Buying: only at the extremes, when a point buys at least buy_min_rate of
    # a resource (0 = never) AND at least buy_vs_median times the Koers the
    # exchange usually had over the last day.
    "buy": False,
    "buy_min_rate": {"wood": 0, "stone": 0, "iron": 0},
    "buy_vs_median": 1.5,
    "buy_max_pp_per_read": 25,
    "buy_max_pp_per_day": 100,
    # Fill the reading village's warehouse up to this percent, never more.
    "buy_fill_pct": 90,
}


def settings(config):
    """The premium section with every key present and sane."""
    raw = dict((config or {}).get("premium") or {})
    conf = dict(DEFAULTS)
    conf.update({k: v for k, v in raw.items() if k in DEFAULTS})
    rates = dict(DEFAULTS["max_rate"])
    rates.update({r: v for r, v in (raw.get("max_rate") or {}).items() if r in RESOURCES})
    conf["max_rate"] = {r: max(0, int(_num(rates.get(r), 0))) for r in RESOURCES}
    stops = dict(DEFAULTS["stop_rate"])
    stops.update({r: v for r, v in (raw.get("stop_rate") or {}).items() if r in RESOURCES})
    # Never below the start: a stop under it would end every sale before it began.
    conf["stop_rate"] = {r: max(conf["max_rate"][r], int(_num(stops.get(r), 0)))
                         if conf["max_rate"][r] else 0 for r in RESOURCES}
    buys = dict(DEFAULTS["buy_min_rate"])
    buys.update({r: v for r, v in (raw.get("buy_min_rate") or {}).items() if r in RESOURCES})
    conf["buy_min_rate"] = {r: max(0, int(_num(buys.get(r), 0))) for r in RESOURCES}
    conf["buy_vs_median"] = max(0.0, float(_num(conf["buy_vs_median"], 1.5)))
    for key in ("buy_max_pp_per_read", "buy_max_pp_per_day"):
        conf[key] = max(0, int(_num(conf[key], DEFAULTS[key])))
    conf["buy_fill_pct"] = min(100, max(0, int(_num(conf["buy_fill_pct"], 90))))
    conf["buy"] = bool(conf["buy"])
    conf["sell_relative"] = bool(conf["sell_relative"])
    conf["sell_surplus_only"] = bool(conf["sell_surplus_only"])
    conf["sell_balanced"] = bool(conf["sell_balanced"])
    overflow = int(_num(conf["sell_overflow_pct"], 0))
    conf["sell_overflow_pct"] = min(100, max(20, overflow)) if overflow > 0 else 0
    full = int(_num(conf["sell_full_pct"], 0))
    conf["sell_full_pct"] = min(100, max(20, full)) if full > 0 else 0
    conf["sell_start_pct"] = min(90, max(0, int(_num(conf["sell_start_pct"], 20))))
    conf["sell_stop_pct"] = min(conf["sell_start_pct"],
                                max(0, int(_num(conf["sell_stop_pct"], 10))))
    low = max(1, int(_num(conf["track_min_minutes"], 13)))
    high = max(low, int(_num(conf["track_max_minutes"], 19)))
    conf["track_min_minutes"], conf["track_max_minutes"] = low, high
    conf["keep_pct"] = min(100, max(0, int(_num(conf["keep_pct"], 50))))
    conf["max_pp_per_day"] = max(0, int(_num(conf["max_pp_per_day"], 50)))
    for key in ("track_market", "sell", "skip_short"):
        conf[key] = bool(conf[key])
    return conf


def _num(value, default):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


# -- prices ---------------------------------------------------------------------

def marginal_rate(stock, capacity, constants):
    """Points per resource at this stock: the game's own formula."""
    c = constants or {}
    return c.get("resource_base_price", 0) - c.get("resource_price_elasticity", 0) \
        * stock / (capacity + c.get("stock_size_modifier", 0))


def koers(stock, capacity, constants, buy_tax):
    """What the exchange screen prints, computed the way the game's own script
    does (PremiumExchange.calculateRateForOnePoint): start at floor(1/price)
    resources, and step down one at a time while buying that many would cost
    more than one point - but never more than 50 steps. On a new world the
    loop finds the true amount; on an old, full one it runs out of steps, which
    is why the screen there shows a little more than a point really buys."""
    rate = marginal_rate(stock, capacity, constants)
    if rate <= 0:
        return None
    tax = 1 + (buy_tax or 0)

    def cost(a):
        return tax * (rate + marginal_rate(stock - a, capacity, constants)) / 2 * a

    amount = int(math.floor(1 / rate))
    steps = 0
    while cost(amount) > 1 and steps < 50:
        steps += 1
        amount -= 1
    return amount


def buy_cost(stock, capacity, constants, buy_tax, amount):
    """Points that buying amount resources costs, tax included: the price
    rises as the stock drops over the purchase."""
    now = marginal_rate(stock, capacity, constants)
    after = marginal_rate(stock - amount, capacity, constants)
    return (1 + (buy_tax or 0)) * (now + after) * amount / 2


def buy_amount(stock, capacity, constants, buy_tax, points):
    """The most resources points premium points buy right now, out of the
    exchange's stock."""
    if points <= 0 or stock <= 0 or marginal_rate(stock, capacity, constants) <= 0:
        return 0
    lo, hi = 0, int(stock)
    if buy_cost(stock, capacity, constants, buy_tax, hi) <= points:
        return hi
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if buy_cost(stock, capacity, constants, buy_tax, mid) <= points:
            lo = mid
        else:
            hi = mid - 1
    return lo


def snapshot(data, now=None):
    """One reading of the exchange, reduced to what is worth keeping."""
    now = int(now or time.time())
    stock = {r: int(data["stock"][r]) for r in RESOURCES}
    capacity = {r: int(data["capacity"][r]) for r in RESOURCES}
    rates = {r: float(data["rates"][r]) for r in RESOURCES}
    tax = data.get("tax") or {}
    return {
        "ts": now,
        "stock": stock,
        "capacity": capacity,
        "room": {r: max(0, capacity[r] - stock[r]) for r in RESOURCES},
        "koers": {r: koers(stock[r], capacity[r], data.get("constants") or {},
                           tax.get("buy", 0)) for r in RESOURCES},
        # What selling one more point's worth costs right now (marginal).
        "sell_cost": {r: (int(math.ceil(1 / (rates[r] * (1 - (tax.get("sell") or 0)))))
                          if rates[r] > 0 else None) for r in RESOURCES},
        "rates": rates,
        "tax": {"buy": tax.get("buy", 0), "sell": tax.get("sell", 0)},
        "constants": data.get("constants") or {},
        "merchants": data.get("merchants"),
        "duration": int(_num(data.get("duration"), 0)),
    }


def sellable_points(snap, res, max_koers):
    """How many whole points `res` could be sold for before the price passes
    max_koers or the market fills - and what it would cost in resources.

    Walks the game's price curve one point at a time: selling pushes the stock
    up, which lowers the rate, which makes the next point dearer.
    """
    if not max_koers or snap["room"].get(res, 0) <= 0:
        return 0, 0
    stock = snap["stock"][res]
    cap = snap["capacity"][res]
    consts = snap["constants"]
    buy_tax = snap["tax"].get("buy", 0)
    points, spent = 0, 0
    while points < 10000:
        rate = marginal_rate(stock, cap, consts)
        k = koers(stock, cap, consts, buy_tax)
        if k is None or k > max_koers:
            break
        # Resources for one more point at the current (falling) rate.
        need = int(math.ceil(1 / rate)) if rate > 0 else None
        if need is None or stock + need > cap:
            break
        stock += need
        spent += need
        points += 1
    return points, spent


# -- selling -------------------------------------------------------------------

def points_for(stock, capacity, constants, sell_tax, amount):
    """Points the game pays for selling `amount` now (its calculateCost with a
    negative amount: the price falls as the stock rises over the sale)."""
    now = marginal_rate(stock, capacity, constants)
    after = marginal_rate(stock + amount, capacity, constants)
    return (1 + (sell_tax or 0)) * (now + after) * amount / 2


def amount_for_points(stock, capacity, constants, sell_tax, points, budget):
    """What to ask the exchange for so that it sells exactly `points` points,
    or None when that would take more than `budget` (or the room left).

    The game sells whole points only: it rounds the points a request is worth
    UP and resizes the amount to match (asked for 300 iron worth 1.26 points,
    it quoted 475 iron for 2). So the request aims a quarter point short; the
    game's rounding lands it on `points`, and the quote is checked anyway."""
    limit = min(int(budget), capacity - stock)
    if limit <= 0:
        return None
    goal = points - 0.25
    if points_for(stock, capacity, constants, sell_tax, limit) < points:
        # Even the whole budget does not pay for `points`: the game's rounding
        # up would ask for more than the village may give.
        return None
    lo, hi = 1, limit
    while lo < hi:
        mid = (lo + hi) // 2
        if points_for(stock, capacity, constants, sell_tax, mid) >= goal:
            hi = mid
        else:
            lo = mid + 1
    return lo


def short_resources(stock, margin_pct):
    """Resources a village holds too little of next to its own other two - the
    balancer's evening-out judgement."""
    mean = sum(stock.get(r, 0) for r in RESOURCES) / 3.0
    if mean <= 0:
        return set()
    return {r for r in RESOURCES if stock.get(r, 0) < mean * (1 - margin_pct / 100.0)}


def _overflowing(village, res, pct):
    """Whether a village holds at least pct percent of its warehouse of res."""
    storage = int(village.get("storage_max") or 0)
    have = int((village.get("resources") or {}).get(res, 0) or 0)
    return storage > 0 and have * 100 >= storage * pct


def plan_balanced(snap, conf, villages, sold_today=0, margin_pct=20, read_village=None,
                  notes=None):
    """plan_sales with sell_balanced: a merchant load (1000) at a time, each to
    the resource that is cheapest right then on the simulated market, among
    those whose Koers is at or below the start (or already selling and still
    under the stop), above the keep share, not short, and not below the
    smallest of the village's other two. The loads are then summed per village
    and resource and sized to whole points, like plan_sales.

    A resource filling sell_full_pct of its warehouse sells at the usual price
    already; one filling sell_overflow_pct sells at any price down to ten points
    under that. `notes`, a dict, gets why each resource of each village was not
    sold on the first load."""
    remaining = max(0, conf["max_pp_per_day"] - int(sold_today or 0))
    allowed = remaining
    consts = snap.get("constants") or {}
    sell_tax = (snap.get("tax") or {}).get("sell", 0)
    buy_tax = (snap.get("tax") or {}).get("buy", 0)
    stock = dict(snap["stock"])
    loads = {}
    opened = set()
    dumping = set()
    ceiling = {}
    usual = conf.get("usual") or {}
    full_pct = conf.get("sell_full_pct") or 0
    overflow_pct = conf.get("sell_overflow_pct") or 0
    donors = sorted((villages or {}).items(),
                    key=lambda kv: -sum(int(v or 0) for v in ((kv[1].get("resources") or {}).values())))
    for vid, v in donors:
        have = {r: int((v.get("resources") or {}).get(r, 0) or 0) for r in RESOURCES}
        storage = int(v.get("storage_max") or 0)
        free = (v.get("merchants") or {}).get("free")
        if str(vid) == str(read_village) and snap.get("merchants") is not None:
            free = snap["merchants"]
        free = int(free) if free is not None else 1000
        short = short_resources(have, margin_pct) if conf["skip_short"] else set()
        points_so_far = 0.0
        first = True
        if free <= 0 and notes is not None:
            notes[str(vid)] = {r: "no free merchants" for r in RESOURCES}
        while free > 0 and points_so_far < remaining:
            best = None
            why = {}
            for r in RESOURCES:
                cap = snap["capacity"][r]
                if r in short:
                    why[r] = "short next to the other two"
                    continue
                if stock[r] + 1000 > cap:
                    why[r] = "exchange full"
                    continue
                if have[r] - 1000 < storage * conf["keep_pct"] // 100:
                    why[r] = "at the keep share"
                    continue
                # Each load goes to the cheapest resource right then, so the
                # price itself rotates the sale; a resource may still not drop
                # more than a quarter of the warehouse below the smallest of
                # the other two, which keeps the mix usable for recruiting.
                slack = max(3000, storage * BALANCE_SLACK_PCT // 100)
                if have[r] - 1000 < min(have[o] for o in RESOURCES if o != r) - slack:
                    why[r] = "too far below the other two"
                    continue
                k = koers(stock[r], cap, consts, buy_tax) or 10 ** 9
                start = conf["max_rate"].get(r) or 0
                stop = conf["stop_rate"].get(r) or start
                normal = start and k <= (stop if r in opened else start)
                ok = normal
                if not ok and storage and full_pct and have[r] * 100 >= storage * full_pct:
                    # Filling up: the usual price is good enough.
                    ok = k <= max(stop, usual.get(r) or stop)
                if not ok and storage and overflow_pct \
                        and (have[r] - 1000) * 100 >= storage * (overflow_pct - 10):
                    ok = (have[r] * 100 >= storage * overflow_pct) or (vid, r) in dumping
                if not ok:
                    why[r] = "price %d above %d" % (k, start)
                    continue
                if best is None or k < best[0]:
                    best = (k, r, normal)
            if first and notes is not None:
                notes[str(vid)] = why
            first = False
            if best is None:
                break
            r = best[1]
            key = (str(vid), r)
            ceiling[key] = 0 if key in ceiling and ceiling[key] == 0 else max(ceiling.get(key, 0), best[0])
            if best[2]:
                opened.add(r)
            elif overflow_pct and have[r] * 100 >= storage * overflow_pct:
                dumping.add((vid, r))
                ceiling[key] = 0  # any price
            points_so_far += points_for(stock[r], snap["capacity"][r], consts, sell_tax, 1000)
            stock[r] += 1000
            have[r] -= 1000
            free -= 1
            loads[(str(vid), r)] = loads.get((str(vid), r), 0) + 1000
        remaining -= int(points_so_far)
    sales = []
    stock = dict(snap["stock"])
    for (vid, r), amount in sorted(loads.items(), key=lambda kv: -kv[1]):
        cap = snap["capacity"][r]
        # Loads are whole merchants, and the last one may pay past the limit.
        points = min(int(points_for(stock[r], cap, consts, sell_tax, amount)), allowed)
        if points < 1:
            continue
        ask = amount_for_points(stock[r], cap, consts, sell_tax, points, amount)
        while ask is None and points > 1:
            points -= 1
            ask = amount_for_points(stock[r], cap, consts, sell_tax, points, amount)
        if ask is None:
            continue
        normal = conf["stop_rate"].get(r) or conf["max_rate"].get(r) or 0
        top = ceiling.get((vid, r), normal)
        sales.append({"village": vid, "res": r, "amount": ask, "points": points, "budget": amount,
                      "limit": 10 ** 6 if top == 0 else max(normal, top)})
        stock[r] += ask
        allowed -= points
        if len(sales) >= MAX_SALES_PER_READ:
            break
    return sales


def plan_sales(snap, conf, villages, sold_today=0, margin_pct=20, read_village=None, notes=None):
    """What to sell against this reading: [{village, res, amount, points}].

    Cheapest resource first (fewest resources per point). A resource is only
    sold when its Koers is at or below its start (max_rate); the market then
    takes points while the Koers stays at or below its stop (stop_rate); villages with the
    most to spare supply them, each only what is above keep_pct of its
    warehouse and what its free merchants carry. The simulated stock rises with
    every planned sale, so the next one is priced on the market it leaves.
    """
    if conf.get("sell_balanced"):
        return plan_balanced(snap, conf, villages, sold_today, margin_pct, read_village, notes)
    remaining = max(0, conf["max_pp_per_day"] - int(sold_today or 0))
    consts = snap.get("constants") or {}
    sell_tax = (snap.get("tax") or {}).get("sell", 0)
    stock = dict(snap["stock"])
    sales = []
    # Merchants a village has left in this plan: one merchant carries 1000 of
    # one resource, and a village selling iron has that many fewer for wood.
    merchants_left = {}
    order = sorted(RESOURCES, key=lambda r: snap["koers"].get(r) or 10 ** 9)
    overflow = conf.get("sell_overflow_pct") or 0
    for res in order:
        start = conf["max_rate"].get(res) or 0
        limit = conf["stop_rate"].get(res) or start
        if remaining <= 0 or len(sales) >= MAX_SALES_PER_READ:
            continue
        # Only a Koers at or below the start opens a sale; once open it runs
        # on until the price would pass the stop. A resource about to overflow
        # a warehouse sells at any price, but only what overflows.
        cheap = bool(start) and (snap["koers"].get(res) or 10 ** 9) <= start
        if not cheap:
            if not overflow or not any(_overflowing(v, res, overflow) for v in (villages or {}).values()):
                continue
            limit = 10 ** 6
        cap = snap["capacity"][res]
        sim = dict(snap, stock=dict(stock, **{res: stock[res]}),
                   room=dict(snap["room"], **{res: max(0, cap - stock[res])}))
        left, _ = sellable_points(sim, res, limit)
        left = min(left, remaining)
        donors = []
        for vid, v in (villages or {}).items():
            have = {r: int((v.get("resources") or {}).get(r, 0) or 0) for r in RESOURCES}
            storage = int(v.get("storage_max") or 0)
            if conf["skip_short"] and res in short_resources(have, margin_pct):
                continue
            free = (v.get("merchants") or {}).get("free")
            if str(vid) == str(read_village) and snap.get("merchants") is not None:
                # The exchange page was read from this village: its merchant
                # count is live, and fresher than any snapshot.
                free = snap["merchants"]
            spare = have[res] - storage * conf["keep_pct"] // 100
            if conf.get("sell_surplus_only"):
                spare = min(spare, have[res] - sum(have.values()) // 3)
            if overflow and _overflowing(v, res, overflow):
                spare = max(spare if cheap else 0, have[res] - storage * (overflow - 10) // 100)
            elif not cheap:
                continue
            if free is not None:
                free = merchants_left.setdefault(str(vid), int(free))
            if free is None:
                # Not known (a snapshot only carries it once the overview pass
                # has refreshed it - never, on a one-village account). Plan on
                # what is spare; the game's quote refuses a sale its merchants
                # cannot carry.
                budget = spare
            elif free <= 0:
                continue
            else:
                budget = min(spare, free * 1000)
            if budget > 0:
                donors.append((budget, str(vid)))
        for budget, vid in sorted(donors, reverse=True):
            if left <= 0 or len(sales) >= MAX_SALES_PER_READ:
                break
            points = left
            amount = None
            while points > 0:
                amount = amount_for_points(stock[res], cap, consts, sell_tax, points, budget)
                if amount is not None:
                    break
                points -= 1
            if points <= 0 or amount is None:
                continue
            sales.append({"village": vid, "res": res, "amount": amount, "points": points,
                          "budget": budget, "limit": limit})
            if vid in merchants_left:
                merchants_left[vid] -= -(-amount // 1000)
            stock[res] += amount
            left -= points
            remaining -= points
    return sales


def usual_koers(history, now, hours=24):
    """The median Koers of each resource over the last `hours` of readings."""
    rows = [h for h in history or [] if int(h.get("ts", 0)) >= now - hours * 3600]
    out = {}
    for r in RESOURCES:
        seen = sorted(h["koers"][r] for h in rows if (h.get("koers") or {}).get(r))
        if seen:
            out[r] = seen[len(seen) // 2]
    return out


def selling_rates(conf, history, now):
    """The settings with sell_relative applied: start and stop for each
    resource taken from the median Koers of the last day, so they follow the
    market as it fills up. Fixed rates stay for a resource with no history."""
    if not conf.get("sell_relative"):
        return conf
    usual = usual_koers(history, now)
    start, stop = dict(conf["max_rate"]), dict(conf["stop_rate"])
    for r, median in usual.items():
        start[r] = int(median * (100 - conf["sell_start_pct"]) / 100)
        stop[r] = max(start[r], int(median * (100 - conf["sell_stop_pct"]) / 100))
    return dict(conf, max_rate=start, stop_rate=stop, usual=usual)


def on_the_way(purchases, duration, now):
    """{resource: amount} bought but not delivered yet: the exchange's merchants
    need `duration` seconds."""
    out = {r: 0 for r in RESOURCES}
    for p in purchases or []:
        if p.get("ok") and p.get("res") in out and int(p.get("ts") or 0) + duration > now:
            out[p["res"]] += int(p.get("amount") or 0)
    return out


def plan_buy(snap, conf, history, village, points_left, bought_today=0, now=None,
             coming=None):
    """At most one purchase against this reading: {res, amount, points, koers},
    or None. Only a resource whose Koers is at or above its buy_min_rate and
    buy_vs_median times its usual Koers qualifies, the most extreme first; the
    purchase is capped by the points per read and per day, the points the
    account holds, the exchange's stock and the reading village's warehouse -
    in which earlier purchases (`coming`) still on their way have their place."""
    if not conf.get("buy") or not village:
        return None
    now = now or snap.get("ts") or time.time()
    usual = usual_koers(history, now)
    budget = min(conf["buy_max_pp_per_read"],
                 conf["buy_max_pp_per_day"] - int(bought_today or 0))
    if points_left is not None:
        budget = min(budget, int(points_left))
    if budget < 1:
        return None
    consts = snap.get("constants") or {}
    buy_tax = (snap.get("tax") or {}).get("buy", 0)
    picks = []
    for res in RESOURCES:
        floor = conf["buy_min_rate"].get(res) or 0
        k = snap["koers"].get(res) or 0
        if not floor or k < floor:
            continue
        if usual.get(res) and k < conf["buy_vs_median"] * usual[res]:
            continue
        picks.append((k / float(usual.get(res) or k), res))
    storage = int(village.get("storage_max") or 0)
    walking = on_the_way(coming, snap.get("duration") or DELIVERY_SECONDS, now)
    for _, res in sorted(picks, reverse=True):
        space = storage * conf["buy_fill_pct"] // 100 - int(village.get(res) or 0) \
            - walking[res]
        stock, cap = snap["stock"][res], snap["capacity"][res]
        amount = min(buy_amount(stock, cap, consts, buy_tax, budget), space, stock)
        points = int(math.ceil(buy_cost(stock, cap, consts, buy_tax, amount))) if amount > 0 else 0
        if points < 1 or amount < snap["koers"][res]:
            continue
        return {"res": res, "amount": int(amount), "points": points,
                "koers": snap["koers"][res], "usual": usual.get(res)}
    return None


def execute_buy(wrapper, village_id, buy, floor):
    """Quote, check, confirm a purchase. Returns (points spent, error). The
    quote must still give at least floor resources per point (less the quote
    slack) and cost no more points than planned."""
    res, amount = buy["res"], int(buy["amount"])
    raw = wrapper.get_api_action(
        village_id, action="exchange_begin", params={"screen": "market"},
        data={"buy_%s" % res: amount})
    row = _row_for(_body(raw), res)
    if row is None:
        return 0, "no quote from the exchange: %s" % str(raw)[:300]
    for attempt in range(2):
        if row.get("error"):
            return 0, str(row.get("error"))
        points = abs(float(row.get("cost") or 0))
        got = abs(int(row.get("amount") or 0))
        if points < 1 or not got:
            return 0, "the quote buys nothing"
        if points > buy["points"]:
            return 0, "the quote costs %d points, more than the %d planned" % (points, buy["points"])
        if floor and got / points < floor / QUOTE_SLACK:
            return 0, "price moved: %d per point" % (got / points)
        answer = _body(wrapper.get_api_action(
            village_id, action="exchange_confirm", params={"screen": "market"},
            data={"rate_%s" % res: row.get("rate_hash"), "buy_%s" % res: got, "mb": "1"}))
        if isinstance(answer, dict) and answer.get("success") is True:
            return int(points), None
        requote = _row_for((answer or {}).get("transactions")
                           if isinstance(answer, dict) else None, res)
        if requote is None or attempt:
            return 0, "not confirmed: %s" % str(answer)[:400]
        row = requote
    return 0, "market kept moving"


def buy(wrapper, snap, conf, state, village_id, game_state, now):
    """Buy into this reading if the settings allow; records the purchase."""
    daily = state.setdefault("bought", {})
    today = _today(now)
    for day in list(daily):
        if day != today:
            daily.pop(day, None)
    gs = game_state or {}
    village = dict(gs.get("village") or {})
    pp = (gs.get("player") or {}).get("pp")
    plan = plan_buy(snap, conf, load_history(), village,
                    int(pp) if pp is not None else None, daily.get(today, 0), now,
                    coming=state.get("buys"))
    if not plan:
        return None
    points, error = execute_buy(wrapper, village_id, plan, conf["buy_min_rate"].get(plan["res"]))
    entry = dict(plan, kind="buy", village=str(village_id), ts=int(time.time()),
                 ok=bool(points), planned=plan["points"], points=points or 0, error=error)
    state.setdefault("buys", []).append(entry)
    del state["buys"][:-SALES_KEPT]
    if points:
        daily[today] = daily.get(today, 0) + points
        logger.info("Bought %d %s for %d premium points (%d per point, usually %s)",
                    plan["amount"], plan["res"], points, plan["koers"], plan["usual"])
        Notification.send("TWB premium: bought %d %s for %d points (%d per point, usually %s)" % (
            plan["amount"], plan["res"], points, plan["amount"] // max(1, points), plan["usual"]))
    else:
        logger.warning("Premium purchase of %d %s not done: %s", plan["amount"], plan["res"], error)
    return entry


def _body(result):
    """The payload of an ajax answer, whichever way it is wrapped."""
    if isinstance(result, dict) and "response" in result:
        return result["response"]
    return result


def _check_quote(row, sale, limit):
    """(points, sold, error) for one quoted transaction row."""
    if not row:
        return 0, 0, "no quote from the exchange"
    if row.get("error"):
        return 0, 0, str(row.get("error"))
    points = abs(float(row.get("cost") or 0))
    sold = abs(int(row.get("amount") or 0))
    if points < 1 or not sold:
        return 0, 0, "the quote earns no points"
    if sale.get("budget") and sold > sale["budget"]:
        # The game rounded the sale up to whole points past what this village
        # may give (its keep share, its merchants).
        return 0, 0, "the game wants %d, more than the %d this village may give" % (
            sold, sale["budget"])
    if limit and sold / points > limit * QUOTE_SLACK:
        return 0, 0, "price moved: %d per point" % (sold / points)
    return points, sold, None


def _row_for(rows, res):
    rows = rows if isinstance(rows, list) else []
    return next((q for q in rows if isinstance(q, dict) and q.get("resource") == res), None)


def execute_sale(wrapper, sale, limit):
    """Quote, check, confirm - the game's own two steps. Returns (points, error).

    When the market moves between the quote and the confirmation (someone else
    sold in the meantime) the game does not sell: it answers with a fresh
    quote, the way its own screen asks you again. A fresh quote that still
    passes every check is confirmed once more; one that does not ends the
    sale with the game's own reason.

    The game rounds a sale up to whole points. When that rounding asks more
    than the village may give, the sale is asked again for one point less
    instead of being dropped.
    """
    points, error, over = _sell_once(wrapper, sale, limit)
    if over:
        sold, quoted = over
        if quoted >= 2:
            # Half a point under the next-lower whole point: the game rounds
            # that request up to exactly one point fewer.
            smaller = int(sold - 1.5 * sold / quoted)
            if 0 < smaller < int(sale["amount"]):
                return _sell_once(wrapper, dict(sale, amount=smaller), limit)[:2]
    return points, error


def _sell_once(wrapper, sale, limit):
    """One quote-and-confirm round: (points, error, over), over being
    (amount, points) of a quote that wanted more than the sale's budget."""
    res, amount = sale["res"], int(sale["amount"])
    raw = wrapper.get_api_action(
        sale["village"], action="exchange_begin", params={"screen": "market"},
        data={"sell_%s" % res: amount})
    row = _row_for(_body(raw), res)
    if row is None:
        return 0, "no quote from the exchange: %s" % str(raw)[:300], None
    points, sold, error = _check_quote(row, sale, limit)
    if error:
        return 0, error, _over_budget(row, sale)
    for attempt in range(2):
        answer = _body(wrapper.get_api_action(
            sale["village"], action="exchange_confirm", params={"screen": "market"},
            data={"rate_%s" % res: row.get("rate_hash"), "sell_%s" % res: sold, "mb": "1"}))
        if isinstance(answer, dict) and answer.get("success") is True:
            return int(points), None, None
        requote = _row_for((answer or {}).get("transactions")
                           if isinstance(answer, dict) else None, res)
        if requote is None:
            return 0, "not confirmed: %s" % str(answer)[:400], None
        if attempt:
            break
        row = requote
        points, sold, error = _check_quote(row, sale, limit)
        if error:
            return 0, "market moved before the confirmation: %s" % error, _over_budget(row, sale)
    return 0, "market kept moving: %s" % str(answer)[:400], None


def _over_budget(row, sale):
    """(amount, points) when this quote failed only on the village's budget."""
    if not row or row.get("error") or not sale.get("budget"):
        return None
    sold = abs(int(row.get("amount") or 0))
    points = abs(float(row.get("cost") or 0))
    if sold > sale["budget"] and points >= 1:
        return sold, int(round(points))
    return None


def _today(now):
    return time.strftime("%Y-%m-%d", time.localtime(now))


def _managed_villages():
    out = {}
    for name in FileManager.list_directory("cache/managed", ends_with=".json") or []:
        data = FileManager.load_json_file("cache/managed/%s" % name)
        if data:
            out[name.replace(".json", "")] = data
    return out


def after_sales(villages, sales):
    """The snapshots without what was sold since each was taken. Pure.

    A village's snapshot is as old as its last turn, and in a long cycle the
    exchange is read more often than that: the same stock was sold twice."""
    out = {}
    for vid, village in (villages or {}).items():
        since = int(village.get("last_run") or 0)
        gone = {r: sum(int(s.get("amount") or 0) for s in sales or []
                       if s.get("ok") and s.get("res") == r and since
                       and str(s.get("village")) == str(vid)
                       and int(s.get("ts") or 0) > since) for r in RESOURCES}
        have = village.get("resources") or {}
        out[vid] = dict(village, resources=dict(have, **{
            r: max(0, int(have.get(r, 0) or 0) - gone[r]) for r in RESOURCES
            if r in have or gone[r]}))
    return out


def sellers(villages, config):
    """The villages that may sell: not one the balancer is boosting.

    A village under the balancer's receiver_max_points is being fed by the
    others; selling its stock on the exchange would undo exactly that. A
    village whose own settings say `premium_sell: false` never sells either.
    """
    villages = ownership.present(villages)
    own = (config or {}).get("villages") or {}
    villages = {vid: v for vid, v in (villages or {}).items()
                if (own.get(str(vid)) or {}).get("premium_sell", True) is not False}
    bal = (config or {}).get("balancer") or {}
    if not (bal.get("enabled") and bal.get("boost_small", True)):
        return villages
    small = int(bal.get("receiver_max_points") or 0)
    return {vid: v for vid, v in villages.items()
            if int(((v.get("public") or {}).get("points")) or 0) > small}


def sell(wrapper, snap, conf, config, state, now):
    """Sell into this reading if the settings allow; records every sale."""
    daily = state.setdefault("daily", {})
    today = _today(now)
    for day in list(daily):
        if day != today:
            daily.pop(day, None)
    margin = int(((config or {}).get("balancer") or {}).get("ratio_margin_pct", 20) or 20)
    conf = selling_rates(conf, load_history(), now)
    notes = {}
    villages = after_sales(sellers(_managed_villages(), config), state.get("sales"))
    plan = plan_sales(snap, conf, villages, daily.get(today, 0), margin,
                      read_village=state.get("read_village"), notes=notes)
    if not plan:
        # Say why a cheap enough Koers sold nothing; a price that is simply
        # too high is the normal case and stays quiet.
        cheap = {r for r in RESOURCES if conf["max_rate"].get(r)
                 and (snap["koers"].get(r) or 10 ** 9) <= conf["max_rate"][r]}
        odd = ["%s %s %d: %s" % (vid, r, snap["koers"][r], why)
               for vid, per in sorted(notes.items())
               for r, why in sorted(per.items()) if r in cheap and not why.startswith("price")]
        if odd:
            logger.info("Premium: nothing sold - %s", "; ".join(odd))
    sales = state.setdefault("sales", [])
    for index, sale in enumerate(plan):
        if index:
            # The exchange refuses a new transaction while it is still
            # processing the last one ("verwerkt nog steeds je vorige transactie")
            time.sleep(SALE_GAP_SECONDS)
        points, error = execute_sale(wrapper, sale, sale.get("limit") or conf["stop_rate"].get(sale["res"]))
        if error and "vorige transactie" in error:
            time.sleep(SALE_GAP_SECONDS * 2)
            points, error = execute_sale(wrapper, sale, sale.get("limit") or conf["stop_rate"].get(sale["res"]))
        entry = dict(sale, ts=int(time.time()), ok=bool(points), points=points or 0,
                     planned=sale["points"], error=error)
        sales.append(entry)
        if points:
            daily[today] = daily.get(today, 0) + points
            logger.info("Sold %d %s for %d premium points from village %s",
                        sale["amount"], sale["res"], points, sale["village"])
            Notification.send("TWB premium: sold %d %s for %d points (%d per point)" % (
                sale["amount"], sale["res"], points, sale["amount"] // max(1, points)))
        else:
            logger.warning("Premium sale of %d %s from %s not done: %s",
                           sale["amount"], sale["res"], sale["village"], error)
            # The market moved or refused: the rest of this plan was priced on
            # the same reading, so leave it for the next one.
            break
    del sales[:-SALES_KEPT]
    return plan


# -- state and history -------------------------------------------------------

def load_state():
    return FileManager.load_json_file(STATE_FILE) or {}


def save_state(state):
    FileManager.save_json_file_atomic(state, STATE_FILE)


def load_history():
    data = FileManager.load_json_file(HISTORY_FILE)
    return data if isinstance(data, list) else []


def _append_history(snap):
    keep_after = snap["ts"] - HISTORY_DAYS * 86400
    rows = [r for r in load_history() if int(r.get("ts", 0)) >= keep_after]
    rows.append({"ts": snap["ts"], "stock": snap["stock"], "capacity": snap["capacity"],
                 "koers": snap["koers"]})
    FileManager.save_json_file_atomic(rows[-HISTORY_MAX_ROWS:], HISTORY_FILE)


def check_requested():
    return bool(FileManager.load_json_file(CHECK_REQUEST))


def due(state, conf, now=None):
    """Whether the watcher should read the exchange now: the clock says so, or
    someone pressed Check now."""
    now = now or time.time()
    return now >= int(state.get("next_read") or 0) or check_requested()


def watch(wrapper, village_id, config, now=None):
    """Read the exchange if tracking or selling is on and the clock says so,
    and sell into the reading when selling is on.

    Returns the new snapshot, or None when nothing was read. The next read is
    scheduled a random track_min..track_max minutes out, so the reads never
    fall into a fixed rhythm.
    """
    conf = settings(config)
    if not (conf["track_market"] or conf["sell"] or conf["buy"]) or not village_id:
        return None
    state = load_state()
    now = now or time.time()
    if not due(state, conf, now):
        return None
    gap = random.uniform(conf["track_min_minutes"], conf["track_max_minutes"]) * 60
    if check_requested():
        FileManager.remove_file(CHECK_REQUEST)
    page = wrapper.get_url("game.php?village=%s&screen=market&mode=exchange" % village_id)
    data = Extractor.premium_data(getattr(page, "text", "") or "")
    state["next_read"] = int(now + gap)
    if not data or not all(k in data for k in ("stock", "capacity", "rates")):
        state["last_error"] = int(now)
        save_state(state)
        logger.warning("Could not read the premium exchange; next try in %d min",
                       gap // 60)
        return None
    snap = snapshot(data, now)
    state["last"] = snap
    state["last_read"] = int(now)
    state["read_village"] = str(village_id)
    state.pop("last_error", None)
    save_state(state)
    _append_history(snap)
    if conf["sell"] and any(snap["room"].values()):
        try:
            sell(wrapper, snap, conf, config, state, now)
        finally:
            save_state(state)
    if conf["buy"]:
        try:
            buy(wrapper, snap, conf, state, village_id,
                Extractor.game_state(getattr(page, "text", "") or ""), now)
        finally:
            save_state(state)
    logger.info("Premium exchange: %s", ", ".join(
        "%s %s per point (%s)" % (r, snap["koers"][r],
                                  "full" if not snap["room"][r]
                                  else "%dk room" % (snap["room"][r] // 1000))
        for r in RESOURCES))
    return snap
