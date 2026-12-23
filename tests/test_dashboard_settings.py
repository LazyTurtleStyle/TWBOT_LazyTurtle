"""The settings on the dashboard: every one has a home, saving touches nothing
else, and the pages hold up with any number of villages. Made-up worlds only."""
import json
import os
import re
import time

import pytest

from test_dashboard import SAME, World, server, world  # noqa: F401
from webmanager import settings, settings_page

BLOCKS = settings.BLOCKS

# Not settings. `build` is the bot's version, `villages` holds what villages
# have for themselves, which is shown on the page of each village.
EXCEPTIONS = {"build", "villages"}


def example():
    with open(settings.EXAMPLE) as handle:
        return json.load(handle)


# -- every setting has one home ---------------------------------------------------

def test_every_setting_of_the_example_is_described_once():
    assert set(settings.NOT_SETTINGS) == EXCEPTIONS
    assert settings.undescribed({}) == []
    described = [s.key for block in BLOCKS.values() for s in block["settings"]]
    assert len(described) == len(set(described))


@pytest.mark.parametrize("key", list(settings.SETTINGS))
def test_a_setting_is_complete(key):
    setting = settings.SETTINGS[key]
    assert len(setting.name) > 3 and "_" not in setting.name
    assert len(setting.help) > 10
    assert setting.level in ("basic", "advanced")
    assert setting.default is not None or settings.lookup(example(), key, "gone") is None


def test_every_setting_is_on_exactly_one_page(world):
    pages = {}
    for page in {block["page"] for block in BLOCKS.values()}:
        html = world.get(page).get_data(as_text=True)
        for key in re.findall(r'data-key="([^"]+)"', html):
            pages.setdefault(key, []).append(page)
    assert {key: len(where) for key, where in pages.items() if len(where) != 1} == {}
    assert set(pages) == set(settings.SETTINGS)
    assert all(pages[key] == [BLOCKS[s.block]["page"]] for key, s in settings.SETTINGS.items())


def test_a_feature_shows_few_settings_at_first():
    for block in BLOCKS.values():
        assert sum(s.level == "basic" for s in block["settings"]) <= 7, block["id"]


def test_a_new_setting_shows_up_by_itself(world):
    config = world.config()
    config["farms"]["brand_new"] = 5
    config["village_template"]["also_new"] = True
    config["farms"]["night_farm"]["third"] = "x"
    world.write("config.json", config)
    html = world.get("/farms").get_data(as_text=True)
    assert 'data-key="farms.brand_new"' in html and 'data-key="farms.night_farm.third"' in html
    assert 'data-key="village_template.also_new"' in world.get("/villages").get_data(as_text=True)
    assert world.post("farms.brand_new", "6")["value"] == "6"
    assert world.config()["farms"]["brand_new"] == 6


def test_a_retired_setting_stays_away(world):
    config = world.config()
    config["units"]["manage_defence"] = False
    config["village_template"]["scout_first"] = True
    world.write("config.json", config)
    assert "scout_first" not in world.get("/farms").get_data(as_text=True)
    assert "manage_defence" not in world.get("/recruitment").get_data(as_text=True)


def test_the_search_knows_every_setting(world):
    found = world.get("/app/setting/index").get_json()
    assert found.pop()["url"] == "/settings#colours"    # the theme, kept in the browser
    assert {s["key"] for s in found} == set(settings.SETTINGS)
    for s in found:
        page = s["url"].split("?")[0]
        assert page == BLOCKS[settings.SETTINGS[s["key"]].block]["page"]


# -- saving ----------------------------------------------------------------------

def flat(tree, prefix=""):
    out = {}
    for key, value in tree.items():
        if isinstance(value, dict) and value:
            out.update(flat(value, prefix + key + "."))
        else:
            out[prefix + key] = value
    return out


def post(self, key, value=None, code=200, **more):
    answer = self.web.post("/app/setting", json=dict(more, key=key, value=value), headers=SAME)
    assert answer.status_code == code, answer.get_data(as_text=True)
    return answer.get_json()


World.post = post

ONE_OF_EACH = [   # kind, setting, what the page sends, what is saved
    ("switch", "farms.farm", "false", False),
    ("number", "farms.minimal_loss_tolerance", "0.4", 0.4),
    ("number", "farms.template_id_scout", "153", 153),
    ("text", "defence.dodge_trigger", "123", "123"),
    ("secret", "notifications.token", "1:abc", "1:abc"),
    ("select", "balancer.fill_mode", "biggest_gap", "biggest_gap"),
    ("maybe", "world.quests_enabled", "true", True),
    ("troops", "farms.night_farm.minimal", '{"light": 3}', {"light": 3}),
    ("three", "premium.max_rate", '{"wood": 1, "stone": 2, "iron": 3}', {"wood": 1, "stone": 2, "iron": 3}),
    ("units", "farms.mass_scavenge.units", '["spear"]', ["spear"]),
    ("numbers", "farms.mass_scavenge.options", "[3, 4]", [3, 4]),
    ("periods", "farms.forced_peace_times",
     '[{"start": "24.12.26 18:00:00", "end": "26.12.26 08:00:00"}]',
     [{"start": "24.12.26 18:00:00", "end": "26.12.26 08:00:00"}]),
    ("custom", "farms.gather_group_policies", '{"OFF": "never"}', {"OFF": "never"}),
    ("list", "events.craft_items", "4, 8", ["4", "8"]),
    ("builder", "building.default", "basic", "basic"),
    ("troops_template", "units.default", "mixed", "mixed"),
    ("village", "minting.village", "1", "1"),
    ("group", "minting.group", "12", "12"),
    ("group_name", "farms.mass_scavenge.group", "OFF", "OFF"),
]


def test_every_kind_of_setting_is_tried_below():
    kinds = {s.kind for s in settings.SETTINGS.values()}
    assert kinds == {kind for kind, *_ in ONE_OF_EACH} | {"units_off"}   # with the villages


@pytest.mark.parametrize("kind,key,typed,saved", ONE_OF_EACH)
def test_saving_changes_only_that_setting(world, kind, key, typed, saved):
    assert settings.SETTINGS[key].kind == kind
    before = world.config()
    answer = world.post(key, typed)
    after = world.config()
    assert settings.lookup(after, key) == saved
    changed = {k for k in set(flat(before)) | set(flat(after)) if flat(before).get(k) != flat(after).get(k)}
    assert changed and all(k == key or k.startswith(key + ".") for k in changed)
    # What the page shows after saving is the setting itself.
    assert 'data-key="%s"' % key in answer["html"]
    world.post(key, reset=True)
    assert settings.lookup(world.config(), key) == settings.SETTINGS[key].default


@pytest.mark.parametrize("key,typed", [
    ("farms.max_farms", "many"), ("farms.max_farms", ""), ("farms.template_id_scout", "abc"),
    ("balancer.fill_mode", "sideways"), ("village_template.flag_type", "99"),
    ("world.quests_enabled", "perhaps"), ("premium.max_rate", '{"wood": "x"}'),
    ("farms.night_farm.minimal", '{"light": -1}'), ("bot.active_hours", "8"),
    ("no.such_setting", "1"),
])
def test_a_wrong_value_is_refused_with_a_reason(world, key, typed):
    before = world.config()
    assert world.post(key, typed, code=400)["error"]
    assert world.config() == before


@pytest.fixture
def three(world):
    config = world.config()
    config["villages"] = {str(i): dict(config["village_template"]) for i in (1, 2, 3)}
    config["villages"]["3"]["gather_selection"] = 2     # different on purpose
    del config["villages"]["2"]["gather_selection"]     # from before the setting existed
    world.write("config.json", config)
    world.selection = lambda: [world.config()["villages"][i].get("gather_selection") for i in "123"]
    return world


KEY = "village_template.gather_selection"


def test_all_villages_follow_except_the_ones_that_differ(three):
    answer = three.post(KEY, "4")
    assert three.selection() == [4, 4, 2]
    assert three.config()["village_template"]["gather_selection"] == 4
    assert "1 village differs" in answer["html"]
    assert "1 village differs" in three.get("/farms").get_data(as_text=True)


def test_all_villages_can_be_made_the_same(three):
    three.post(KEY, "4")
    answer = three.post(KEY, everyone=True)
    assert three.selection() == [4, 4, 4]
    assert "differs" not in answer["html"]


def test_one_village_can_differ_and_follow_again(three):
    answer = three.post(KEY, "3", village="1")
    assert three.selection() == [3, None, 2] and "All villages: 1, best only" in answer["html"]
    assert three.config()["village_template"]["gather_selection"] == 1
    three.post(KEY, village="1", reset=True)
    assert three.selection()[0] == 1


def test_only_village_settings_can_differ_per_village(three):
    three.post("farms.max_farms", "3", code=400, village="1")
    three.post(KEY, "3", code=400, village="77")


def test_the_quick_control_follows_the_same_rule(three):
    config = three.config()
    config["villages"]["3"]["gather_when_attacked"] = True
    config["village_template"]["gather_night_consolidate"] = False
    three.write("config.json", config)
    assert three.get("/app/quick/set", key="scavenge_night", value="true").get_json()["ok"]
    after = three.config()
    assert after["farms"]["mass_scavenge"]["night_consolidate"] is True
    assert [v["gather_night_consolidate"] for v in after["villages"].values()] == [True] * 3


def test_filling_in_your_own_information_is_not_a_change(world):
    for key, value in (("farms.template_id_scout", "153"), ("farms.template_minimal_troops", '{"light": 1}'),
                       ("notifications.channel_id", "-100"), ("server.endpoint", "https://xx1.example/game.php")):
        assert "data-changed" not in world.post(key, value)["html"]
    assert "data-changed" in world.post("farms.max_farms", "26")["html"]
    assert settings_page.block("farming")["advanced"][0]["changed"] is False


def test_spending_points_asks_first(world):
    assert 'data-confirm="The bot will spend your premium points' in world.get("/market").get_data(as_text=True)


# -- pages with any number of villages and attacks ----------------------------------

PAGES = ["/", "/villages", "/village?id=1", "/attacks", "/defense", "/farms", "/map", "/building",
         "/recruitment", "/flags", "/account_manager", "/market", "/balancer", "/minting", "/events",
         "/report_analysis", "/settings", "/session", "/logs"]


def fill(world, villages, attacks):
    config, now = world.config(), int(time.time())
    for name in ("managed", "villages"):
        (world.path / "cache" / name / "1.json").unlink()
    config["villages"] = {}
    for i in range(1, villages + 1):
        config["villages"][str(i)] = dict(config["village_template"])
        place = [500 + i % 8, 500 + i // 8]
        world.write("cache/managed/%d.json" % i, {
            "name": "V%03d" % i, "public": {"id": str(i), "name": "V%03d" % i, "location": place, "owner": "7",
                                            "points": 100 * i},
            "resources": {"wood": 990 if i == 2 else 10, "stone": 10, "iron": 10}, "storage_max": 1000,
            "available_troops": {"spear": 5}, "troops": {"spear": 5}, "building_queue": ["main:2"],
            "building_queue_ingame": [{"building": "main", "level": 2, "ready_at": now + 60}] if i != 3 else []})
        world.write("cache/villages/%d.json" % i, {"id": str(i), "name": "V%03d" % i, "location": place,
                                                   "owner": "7", "tribe": "0", "points": 100 * i})
    for a in range(attacks if villages else 0):
        target = str(villages - a % min(villages, 8))
        world.write("cache/incomings/%d.json" % (900 + a), {
            "id": str(900 + a), "command_id": str(900 + a), "target_id": target, "target_village_id": target,
            "origin_id": "5000", "origin_coords": [470, 470], "player_name": "Somebody",
            "arrival": now + 9000 - a * 60, "first_seen": now - 60, "type": "attack"})
    world.write("config.json", config)
    world.write("cache/session.json", {"endpoint": "https://xx1.example/game.php", "server": "xx1",
                                       "cookies": {"sid": "TOP-SECRET"}})
    world.write("cache/cookies.txt", "sid=TOP-SECRET")
    world.write("cache/portal_cookies.json", {"cookies": {"pid": "TOP-SECRET"}})


@pytest.mark.parametrize("attacks", [0, 40])
@pytest.mark.parametrize("villages", [0, 1, 60])
def test_every_page_loads_and_holds_no_secret(world, villages, attacks):
    fill(world, villages, attacks)
    config = world.config()
    config["notifications"]["token"] = "123:TELEGRAM-SECRET"
    world.write("config.json", config)
    for page in PAGES + ["/app/setting/index", "/api/get"]:
        answer = world.get(page)
        assert answer.status_code == 200, page
        text = answer.get_data(as_text=True)
        assert "TOP-SECRET" not in text and "TELEGRAM-SECRET" not in text, page
    assert "TELEGRAM-SECRET" not in world.save("farms.max_farms", "9").get_data(as_text=True)


def test_the_overview_shows_what_needs_attention_first(world):
    fill(world, 60, 40)
    html = world.get("/").get_data(as_text=True)
    order = [html.index(text) for text in ("Under attack", "Needs action", "Attacks by village",
                                           "Farm runs", "Villages that need attention", "<h3>Activity")]
    assert order == sorted(order)
    shown = re.findall(r'<a class="lrow" href="/village\?id=(\d+)"', html)
    assert len(shown) == 10 and {"2", "3"} <= set(shown)    # 8 attacked, 1 full, 1 idle
    assert '<details class="atk" >' in html and 'class="atk" open' not in html
    first = re.findall(r'<summary class="lrow">.*?data-left="(\d+)"', html, re.S)
    assert first == sorted(first)


def test_a_few_attacks_are_shown_open(world):
    fill(world, 3, 3)
    assert 'class="atk" open' in world.get("/").get_data(as_text=True)


def test_an_expired_session_puts_the_cookie_box_first(world):
    fill(world, 1, 0)
    assert 'id="session_data"' not in world.get("/").get_data(as_text=True)
    world.write("cache/world/incoming_session.json", {"logged_out": True})
    html = world.get("/").get_data(as_text=True)
    assert html.index('id="session_data"') < html.index("Needs action" if "Needs action" in html else "Farm runs")
    assert "Session expired" in html


# -- old addresses ------------------------------------------------------------------

@pytest.mark.parametrize("old,new", [
    ("/setup", "/settings"), ("/building_templates", "/building#templates"),
    ("/building_templates?t=a b.txt", "/building?t=a%20b.txt#templates"),
    ("/unit_templates?t=basic.txt", "/recruitment?t=basic.txt#templates"),
])
def test_old_addresses_lead_to_the_new_place(world, old, new):
    answer = world.get(old)
    assert answer.status_code == 302 and answer.headers["Location"] == new


def test_the_old_settings_tabs_lead_to_the_new_place(world):
    html = world.get("/config").get_data(as_text=True)
    moved = json.loads(re.search(r"moved = (\{.*?\}),", html).group(1))
    sections = set(example()) - EXCEPTIONS
    assert sections <= set(moved)
    assert moved["farms"] == "/farms#barbs" and moved["notifications"] == "/settings"
    for target in moved.values():
        assert world.get(target.split("#")[0]).status_code == 200


def test_no_page_links_to_an_old_address():
    folder = os.path.join(os.path.dirname(settings.__file__), "templates")
    for name in os.listdir(folder):
        with open(os.path.join(folder, name)) as handle:
            assert not re.search(r'href="/(config|setup|building_templates|unit_templates)\b', handle.read()), name


# -- colours ------------------------------------------------------------------------

@pytest.mark.parametrize("cookie,used", [(None, "forge"), ("night", "night"), ("parchment", "parchment"),
                                         ("gone", "forge"), ('"><script>', "forge")])
def test_the_theme_of_this_browser_is_used(world, monkeypatch, cookie, used):
    monkeypatch.setattr(server, "DASHBOARD_FILE", str(world.path / "none.json"))
    if cookie:
        world.web.set_cookie("twb_theme", cookie)
    html = world.get("/settings").get_data(as_text=True)
    assert '<html lang="en" data-theme="%s">' % used in html
    assert re.findall(r'data-theme="(\w+)" aria-checked="true"', html) == [used]


@pytest.mark.parametrize("content,cookie,used", [
    ('{"theme": "parchment"}', None, "parchment"), ('{"theme": "parchment"}', "night", "night"),
    ('{"theme": "gone"}', None, "forge"), ("[1", None, "forge"), ("[]", None, "forge")])
def test_an_installation_can_have_its_own_standard(world, monkeypatch, content, cookie, used):
    monkeypatch.setattr(server, "DASHBOARD_FILE", str(world.write("dashboard.json", content)))
    if cookie:
        world.web.set_cookie("twb_theme", cookie)
    assert 'data-theme="%s">' % used in world.get("/").get_data(as_text=True).split("<head>")[0]
