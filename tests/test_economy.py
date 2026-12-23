"""Trading, balancing and the premium exchange when things are not as they
should be: other villages, lost pages, stock that is on its way."""
import random
import time
from types import SimpleNamespace

import pytest

from core import ownership
from core.filemanager import FileManager
from game import balancer as bal
from game import premium_market as pm
from game import resources
from game.resources import ResourceManager
from test_premium_market import DATA

RES = ("wood", "stone", "iron")


@pytest.fixture(autouse=True)
def world(monkeypatch, tmp_path):
    monkeypatch.setattr(FileManager, "_data_dir", str(tmp_path))
    FileManager.create_directories(["cache/managed", "cache/world"])
    monkeypatch.setattr(bal, "_TRANSPORT", {"ts": 0, "incoming": None})
    return tmp_path


def state(village_id=1, wood=1000, stone=1000, iron=1000, pop=0, storage=10000, extra=""):
    return ('<script>TribalWars.updateGameData({"player":{"id":1},"village":{"id":%s,'
            '"name":"v","wood":%d,"stone":%d,"iron":%d,"pop":%d,"pop_max":1000,'
            '"storage_max":%d,"buildings":{"market":"10"}}});</script>%s'
            % (village_id, wood, stone, iron, pop, storage, extra))


class Wrapper:
    """Pages by a piece of their url; None is a lost request."""
    last_h = "h"

    def __init__(self, pages=None, default=""):
        self.pages, self.default = pages or {}, default
        self.posts, self.gets = [], []
        self.reporter = SimpleNamespace(report=lambda *a: None)
        self.post_answer = state()

    def _answer(self, url):
        for piece, page in self.pages.items():
            if piece in url:
                if isinstance(page, list):
                    page = page.pop(0) if len(page) > 1 else page[0]
                return None if page is None else SimpleNamespace(text=page, status_code=200)
        return SimpleNamespace(text=self.default, status_code=200)

    def get_url(self, url, headers=None, action=False):
        self.gets.append(url)
        return self._answer(url)

    def post_url(self, url, data, headers=None):
        self.posts.append((url, data))
        return None if self.post_answer is None else SimpleNamespace(
            text=self.post_answer, status_code=200)


def manager(wrapper, village_id="1", storage=10000, **actual):
    import logging
    rm = ResourceManager(wrapper, village_id)
    rm.actual.update(dict({"wood": 1000, "stone": 1000, "iron": 1000, "pop": 100}, **actual))
    rm.storage, rm.logger = storage, logging.getLogger("rm")
    return rm


@pytest.fixture
def daytime(monkeypatch):
    noon = time.struct_time((2026, 12, 23, 12, 0, 0, 2, 357, 0))
    monkeypatch.setattr(resources.time, "localtime", lambda *a: noon)


# -- resources.py ---------------------------------------------------------------

def test_every_village_has_its_own_stock_and_wishes():
    one, two = manager(Wrapper(), "1", wood=9000), manager(Wrapper(), "2", wood=50)
    assert one.actual["wood"] == 9000
    two.request("building", "wood", 400)
    assert one.requested == {} and one.can_recruit()


def test_farm_space_is_not_something_to_trade_for():
    rm = manager(Wrapper())
    rm.request("building", "pop", 900)
    rm.request("building", "iron", 500)
    assert rm.get_needs() == ("iron", 500)
    rm = manager(Wrapper())
    rm.request("building", "pop", 900)
    assert rm.get_needs() is None


def offer(offer_id, gives, amount, wants, price):
    return ('<!-- insert the offer -->\n   <tr><td><span class="icon header %s"> </span>%s</td>'
            '<td><span class="icon header %s"> </span>%s</td>'
            '<td><span class="icon header ratio"> </span>1</td>'
            '<input type="hidden" name="id" value="%d"></tr>\n'
            % (gives, amount, wants, price, offer_id))


@pytest.mark.parametrize("amount, price, taken", [
    ("1.000", "1.000", True), ("1.000", "900", True), ("1.000", "2.500", False),
    ("8.000", "8.000", False)])       # far more than was asked for
def test_an_offer_is_only_taken_at_a_fair_price(amount, price, taken):
    w = Wrapper({"other_offer": offer(5, "iron", amount, "wood", price)})
    rm = manager(w, wood=9000)
    assert bool(rm.check_other_offers("iron", 800, "wood")) is taken
    assert len(w.posts) == int(taken)


def test_the_cheapest_offer_is_taken():
    w = Wrapper({"other_offer": offer(5, "iron", "1.000", "wood", "1.000")
                 + offer(6, "iron", "1.000", "wood", "800")})
    assert manager(w, wood=9000).check_other_offers("iron", 800, "wood")
    assert w.posts[0][1]["id"] == "6"


def test_an_offer_that_did_not_get_through_is_not_counted():
    w = Wrapper({"other_offer": offer(5, "iron", "1.000", "wood", "1.000")})
    w.post_answer = None
    rm = manager(w, wood=9000)
    assert not rm.check_other_offers("iron", 800, "wood")
    assert rm.actual["wood"] == 9000 and rm.last_trade == 0


@pytest.mark.parametrize("lost", ["all_own_offer", "other_offer", "mode=own_offer"])
def test_a_lost_market_page_does_not_end_the_villages_turn(daytime, lost):
    w = Wrapper({lost: None}, default='market_merchant_available_count">9')
    rm = manager(w, wood=9000)
    rm.request("building", "iron", 800)
    rm.manage_market()


def test_own_offers_are_not_forgotten_over_a_login_page(daytime):
    resources._save_bot_offers({"7": {"village": "1", "created": int(time.time())}})
    manager(Wrapper(default="<html>log in</html>")).drop_existing_trades()
    assert "7" in resources._load_bot_offers()
    manager(Wrapper(default=state())).drop_existing_trades()
    assert resources._load_bot_offers() == {}


# -- balancer.py -------------------------------------------------------------------

CONFIRM = ('<form id="market-confirm-form" action="game.php?screen=market&amp;action=send">'
           '<input type="hidden" name="a" value="1"></form>')


def call_page(village_id, incoming=(0, 0, 0), **stock):
    cells = "".join('<td id="total_%s">%d</td>' % (r, n) for r, n in zip(RES, incoming))
    return state(village_id, extra=cells, **stock)


def managed(village_id, points, x, **stock):
    FileManager.save_json_file({
        "name": "v%s" % village_id, "public": {"points": points, "location": [x, 500]},
        "resources": dict({r: 0 for r in RES}, **stock), "storage_max": 10000,
        "last_run": int(time.time())}, "cache/managed/%s.json" % village_id)


def boost(pages, answers=None):
    managed("1", 5000, 500, wood=9000, stone=9000, iron=9000)
    managed("2", 300, 501)
    w = Wrapper(dict({"mode=send": 'market_merchant_available_count">20'}, **pages))
    queue = list(answers or [CONFIRM, state()])

    def post(url, data, headers=None):
        w.posts.append((url, data))
        text = queue.pop(0)
        return None if text is None else SimpleNamespace(text=text, status_code=200)
    w.post_url = post
    b = bal.ResourceBalancer(w, "1")
    b.enabled = True
    sent = b.run(5000, {"wood": 9000, "stone": 9000, "iron": 9000}, {})
    return w, sent


def test_a_small_village_is_fed():
    w, sent = boost({"mode=call": call_page(2)})
    assert sent == 1 and len(w.posts) == 2


def test_a_village_that_was_lost_is_not_fed():
    # The game answers for a village that is not ours with one that is.
    w, sent = boost({"mode=call": call_page(1)})
    assert sent == 0 and w.posts == []


def test_a_village_missing_from_the_overview_is_left_alone(monkeypatch):
    monkeypatch.setattr(ownership, "missing", {"2"})
    w, sent = boost({"mode=call": call_page(2)})
    assert sent == 0 and w.posts == []


@pytest.mark.parametrize("last", [None, "<html>log in</html>"])
def test_a_send_that_did_not_get_through_is_not_booked(last):
    w, sent = boost({"mode=call": call_page(2)}, [CONFIRM, last])
    assert sent == 0 and not bal._load_state().get("_inflight")


# -- premium_market.py ----------------------------------------------------------------

def conf(**kw):
    return pm.settings({"premium": dict({
        "sell": True, "max_rate": {r: 400 for r in RES}, "keep_pct": 10,
        "max_pp_per_day": 5000, "skip_short": True, "sell_balanced": True, "buy": True,
        "buy_min_rate": {r: 100 for r in RES}, "buy_vs_median": 0, "buy_fill_pct": 65}, **kw)})


def test_what_was_bought_and_is_on_its_way_takes_room_too():
    snap = pm.snapshot(dict(DATA, duration=5760))
    village = {"storage_max": 20000, "wood": 12900, "stone": 12900, "iron": 5000}
    now = time.time()
    first = pm.plan_buy(snap, conf(), [], village, 100, now=now)
    assert first and first["res"] == "iron"
    on_its_way = [{"kind": "buy", "ok": True, "res": "iron", "amount": 7900,
                   "village": "1", "ts": now - 1200}]
    assert pm.plan_buy(snap, conf(), [], village, 100, now=now, coming=on_its_way) is None
    landed = [dict(on_its_way[0], ts=now - 6000)]
    assert pm.plan_buy(snap, conf(), [], village, 100, now=now, coming=landed)


def test_stock_sold_since_the_village_was_read_is_not_sold_again():
    now = int(time.time())
    village = {"resources": {r: 30000 for r in RES}, "storage_max": 40000,
               "public": {"points": 3000}, "last_run": now - 1800}
    sold = [{"ok": True, "village": "1", "res": r, "amount": 25000, "ts": now - 900}
            for r in RES] + [{"ok": True, "village": "1", "res": "wood", "amount": 9000,
                              "ts": now - 3600}]        # before it was read
    left = pm.after_sales({"1": village}, sold)["1"]["resources"]
    assert left == {r: 5000 for r in RES}
    assert village["resources"]["wood"] == 30000


def test_a_sale_never_passes_the_daily_limit_or_the_keep_share():
    luck = random.Random(4)
    for _ in range(400):
        stock = {r: int(DATA["stock"][r] * luck.uniform(.5, 1.1)) for r in RES}
        snap = pm.snapshot(dict(DATA, stock=stock, merchants=luck.choice([3, 40, 200])))
        have = {r: luck.randrange(0, 100000) for r in RES}
        keep, limit = luck.choice([0, 10, 50]), luck.choice([1, 5, 30, 5000])
        c = conf(keep_pct=keep, max_pp_per_day=limit,
                 sell_full_pct=luck.choice([0, 75]), sell_overflow_pct=luck.choice([0, 90]))
        sales = pm.plan_sales(snap, c, {"1": {"resources": have, "storage_max": 100000}},
                              read_village="1")
        assert sum(s["points"] for s in sales) <= limit, (limit, sales)
        for s in sales:
            assert have[s["res"]] - s["amount"] >= keep * 1000
        assert sum(-(-s["amount"] // 1000) for s in sales) <= snap["merchants"]


def test_nothing_is_sold_from_a_village_missing_from_the_overview(monkeypatch):
    monkeypatch.setattr(ownership, "missing", {"2"})
    both = {v: {"public": {"points": 3000}} for v in "12"}
    assert set(pm.sellers(both, {})) == {"1"}


def test_the_overview_says_which_villages_are_missing(monkeypatch, tmp_path):
    from bot_harness import Wrapper as Pages, make_bot, overview, row
    monkeypatch.setattr(ownership, "missing", set())
    make_bot(monkeypatch, tmp_path, Pages([overview(row("1"))])).run()
    assert ownership.missing == {"2"} and ownership.present({"1": 1, "2": 2}) == {"1": 1}


# -- round amounts ---------------------------------------------------------------------

@pytest.mark.parametrize("need, stock, storage, most, offered", [
    (1350, 9000, 20000, 4000, 1000),      # not 1350 for 1350
    (1600, 9000, 20000, 4000, 2000),
    (9999, 9000, 20000, 4000, 4000),
    (2700, 9000, 20000, 2500, 2000),      # never past the maximum
    (2700, 8600, 20000, 4000, 3000),
    (300, 9000, 20000, 4000, 1000),       # a merchant is not sent out for 300
    (300, 4000, 8000, 4000, 500),         # a small village may offer half a load
    (700, 4000, 8000, 4000, 500),
    (800, 4000, 8000, 4000, 1000),
    (1350, 4000, 8000, 4000, 1000),
])
def test_offers_are_whole_merchant_loads(daytime, monkeypatch, need, stock, storage, most, offered):
    rm = manager(Wrapper(default=state()), wood=stock, storage=storage)
    rm.max_trade_amount, rm.only_village = most, True
    rm.request("building", "iron", need)
    placed = []
    monkeypatch.setattr(rm, "trade", lambda *offer: placed.append(offer))
    rm.manage_market()
    assert placed == [("wood", offered, "iron", offered)]


def test_an_offer_is_rounded_down_to_what_the_village_has(daytime, monkeypatch):
    rm = manager(Wrapper(default=state()), wood=2600, storage=6000)
    rm.request("building", "iron", 2800)
    placed = []
    monkeypatch.setattr(rm, "trade", lambda *offer: placed.append(offer))
    rm.manage_market()
    assert placed == [("wood", 2000, "iron", 2000)]


def test_rounding_can_be_switched_off(daytime, monkeypatch):
    rm = manager(Wrapper(default=state()), wood=9000)
    rm.trade_round_to_1000 = False
    rm.request("building", "iron", 1350)
    placed = []
    monkeypatch.setattr(rm, "trade", lambda *offer: placed.append(offer))
    rm.manage_market()
    assert placed == [("wood", 1350, "iron", 1350)]


def test_a_small_village_taken_later_offers_whole_loads(daytime, monkeypatch):
    rm = manager(Wrapper(default=state()), wood=4000, storage=8000)
    rm.request("building", "iron", 300)
    placed = []
    monkeypatch.setattr(rm, "trade", lambda *offer: placed.append(offer))
    rm.manage_market()
    assert placed == [("wood", 1000, "iron", 1000)]


@pytest.mark.parametrize("villages, only", [({"1": {}}, True), ({"1": {}, "2": {}}, False)])
def test_the_market_knows_whether_it_is_the_only_village(monkeypatch, villages, only):
    from game.village import Village
    village = Village(wrapper=SimpleNamespace(get_action=lambda **k: None), village_id="1")
    village.config = {"villages": villages, "market": {"auto_trade": True}}
    village.logger = SimpleNamespace(info=lambda *a: None, debug=lambda *a: None)
    village.builder = SimpleNamespace(get_level=lambda b: 5)
    village.resman = SimpleNamespace(manage_market=lambda **k: None, update=lambda s: None)
    village.go_manage_market()
    assert village.resman.only_village is only
