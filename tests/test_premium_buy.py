"""Plain-assert checks for buying on the premium exchange: python3 tests/test_premium_buy.py"""
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import game.premium_market as pm  # noqa: E402

logging.disable(logging.CRITICAL)
CONSTS = {"resource_base_price": 0.015, "resource_price_elasticity": 0.0148, "stock_size_modifier": 20000}
CONF = pm.settings({"premium": {"buy": True, "buy_min_rate": {"wood": 350, "stone": 350, "iron": 350}}})
NOW = 1_800_000_000


def snap(stock):
    cap = {"wood": 300000, "stone": 300000, "iron": 300000}
    st = {"wood": stock, "stone": 150000, "iron": 150000}
    return {"ts": NOW, "stock": st, "capacity": cap, "constants": CONSTS, "tax": {"buy": 0.03, "sell": 0},
            "koers": {r: pm.koers(st[r], cap[r], CONSTS, 0.03) for r in pm.RESOURCES}}


def history(koers):
    return [{"ts": NOW - 3600 * i, "koers": {"wood": koers, "stone": koers, "iron": koers}} for i in range(10)]


VILLAGE = {"wood": 5000, "stone": 5000, "iron": 5000, "storage_max": 40000}


def test_the_buy_price_matches_the_koers_for_one_point():
    s = snap(270000)
    assert pm.buy_amount(270000, 300000, CONSTS, 0.03, 1) == s["koers"]["wood"]


def test_an_extreme_reading_buys():
    s = snap(285000)
    assert s["koers"]["wood"] >= 350
    plan = pm.plan_buy(s, CONF, history(150), VILLAGE, 500)
    assert plan["res"] == "wood" and plan["points"] <= 25
    assert plan["amount"] / plan["points"] >= 350 * 0.95


def test_a_usual_reading_does_not_buy():
    s = snap(285000)
    assert pm.plan_buy(s, CONF, history(s["koers"]["wood"]), VILLAGE, 500) is None


def test_below_the_floor_does_not_buy():
    assert pm.plan_buy(snap(150000), CONF, history(50), VILLAGE, 500) is None


def test_the_warehouse_and_the_points_cap_it():
    s = snap(285000)
    full = dict(VILLAGE, wood=34000)
    assert pm.plan_buy(s, CONF, history(150), full, 500)["amount"] <= 2000
    assert pm.plan_buy(s, CONF, history(150), VILLAGE, 0) is None
    assert pm.plan_buy(s, CONF, history(150), VILLAGE, 500, bought_today=100) is None


def test_off_by_default():
    assert pm.plan_buy(snap(285000), pm.settings({}), history(150), VILLAGE, 500) is None


def test_relative_selling_follows_the_median():
    conf = pm.settings({"premium": {"sell": True, "sell_relative": True,
                                    "max_rate": {"wood": 180, "stone": 180, "iron": 180}}})
    live = pm.selling_rates(conf, history(200), NOW)
    assert live["max_rate"]["wood"] == 160 and live["stop_rate"]["wood"] == 180
    assert pm.selling_rates(conf, [], NOW)["max_rate"]["wood"] == 180
    off = pm.settings({"premium": {"max_rate": {"wood": 180}}})
    assert pm.selling_rates(off, history(200), NOW)["max_rate"]["wood"] == 180


def sell_snap(koers_stock):
    cap = {r: 300000 for r in pm.RESOURCES}
    st = {r: koers_stock for r in pm.RESOURCES}
    snap = {"ts": NOW, "stock": st, "capacity": cap, "constants": CONSTS, "tax": {"buy": 0.03, "sell": 0},
            "room": {r: cap[r] - st[r] for r in pm.RESOURCES},
            "koers": {r: pm.koers(st[r], cap[r], CONSTS, 0.03) for r in pm.RESOURCES}}
    return snap


def sell_conf(**extra):
    raw = {"sell": True, "max_rate": {r: 400 for r in pm.RESOURCES}, "keep_pct": 20,
           "max_pp_per_day": 1000, "skip_short": False}
    raw.update(extra)
    return pm.settings({"premium": raw})


TOWN = {"1": {"resources": {"wood": 32000, "stone": 28000, "iron": 26000}, "storage_max": 33500,
              "merchants": {"free": 60}}}


def test_without_surplus_only_the_cheap_resource_sells_down_to_the_keep():
    sales = pm.plan_sales(sell_snap(200000), sell_conf(), TOWN)
    wood = sum(x["amount"] for x in sales if x["res"] == "wood")
    assert wood > 20000


def test_surplus_only_sells_just_what_is_above_the_average():
    sales = pm.plan_sales(sell_snap(200000), sell_conf(sell_surplus_only=True), TOWN)
    assert sum(x["amount"] for x in sales if x["res"] == "wood") <= 32000 - 28666
    assert not [x for x in sales if x["res"] == "iron"]


def test_an_overflowing_resource_sells_whatever_the_koers():
    town = {"1": dict(TOWN["1"], resources={"wood": 3000, "stone": 33000, "iron": 20000})}
    expensive = dict(sell_conf(sell_overflow_pct=90), max_rate={r: 50 for r in pm.RESOURCES},
                     stop_rate={r: 50 for r in pm.RESOURCES})
    sales = pm.plan_sales(sell_snap(200000), expensive, town)
    assert [x["res"] for x in sales] == ["stone"]
    assert 33000 - sales[0]["amount"] >= 33500 * 80 // 100 - 1000
    assert pm.plan_sales(sell_snap(200000), dict(expensive, sell_overflow_pct=0), town) == []


def test_balanced_spreads_the_merchants_over_the_cheap_resources():
    snap = sell_snap(250000)
    snap["stock"]["stone"] = 240000
    snap["koers"] = {r: pm.koers(snap["stock"][r], 300000, CONSTS, 0.03) for r in pm.RESOURCES}
    snap["merchants"] = 26
    conf = sell_conf(sell_balanced=True, max_rate={r: 1000 for r in pm.RESOURCES}, stop_rate={r: 1000 for r in pm.RESOURCES})
    town = {"1": {"resources": {"wood": 43000, "stone": 47000, "iron": 32000}, "storage_max": 62000,
                  "merchants": {"free": 26}}}
    sales = pm.plan_sales(snap, conf, town, read_village="1")
    sold = {x["res"]: x["amount"] for x in sales}
    # the cheapest (stone) goes first, then the price rotates the rest
    assert len(sold) >= 2 and sold["stone"] == max(sold.values())
    left = {"wood": 43000 - sold.get("wood", 0), "stone": 47000 - sold.get("stone", 0),
            "iron": 32000 - sold.get("iron", 0)}
    for r, n in left.items():
        assert n >= min(v for o, v in left.items() if o != r) - 62000 * pm.BALANCE_SLACK_PCT // 100 - 1000
    assert sum(sold.values()) <= 26000


def test_balanced_still_sells_an_even_mix():
    snap = sell_snap(250000)
    snap["merchants"] = 26
    conf = sell_conf(sell_balanced=True, keep_pct=10, max_rate={r: 1000 for r in pm.RESOURCES},
                     stop_rate={r: 1000 for r in pm.RESOURCES})
    town = {"1": {"resources": {"wood": 24264, "stone": 24706, "iron": 23837}, "storage_max": 62305,
                  "merchants": {"free": 26}}}
    sales = pm.plan_sales(snap, conf, town, read_village="1")
    assert sum(x["amount"] for x in sales) > 10000
    left = {r: town["1"]["resources"][r] - sum(x["amount"] for x in sales if x["res"] == r) for r in pm.RESOURCES}
    assert max(left.values()) - min(left.values()) <= 62305 * pm.BALANCE_SLACK_PCT // 100 + 1000


def test_balanced_keeps_the_keep_share():
    snap = sell_snap(250000)
    snap["merchants"] = 26
    conf = sell_conf(sell_balanced=True, keep_pct=50, max_rate={r: 1000 for r in pm.RESOURCES})
    town = {"1": {"resources": {"wood": 33000, "stone": 33000, "iron": 33000}, "storage_max": 62000,
                  "merchants": {"free": 26}}}
    for x in pm.plan_sales(snap, conf, town, read_village="1"):
        assert 33000 - x["amount"] >= 31000 - 1000


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok  ", name)
            except Exception as e:  # noqa: BLE001
                failed += 1
                print("FAIL", name, repr(e))
    sys.exit(1 if failed else 0)
