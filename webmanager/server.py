import collections
import json
import os
import sys
sys.path.insert(0, "../")

from flask import Flask, g, jsonify, request, render_template, redirect, Response
from jinja2 import UndefinedError

try:
    from webmanager import auth, settings, settings_page
    from webmanager.helpfile import buildings, unit_building, unit_list
    from webmanager.utils import (BadSetting, DataReader, BotManager, MapBuilder, BuildingTemplateManager,
                                  UnitTemplateManager, OverviewBuilder, AttackPlanner,
                                  DefenseOverview, CSnipeOverview, SnipeOverview,
                                  DodgeOverview,
                                  PlayerFarmOverview, PlanImport,
                                  AccountManagerOverview, EventOverview,
                                  MintingOverview, FlagsOverview,
                                  BalancerOverview, ReportAnalysisOverview,
                                  MarketOverview, PremiumOverview)
except ImportError:
    import auth
    import settings
    import settings_page
    from helpfile import buildings, unit_building, unit_list
    from utils import (BadSetting, DataReader, BotManager, MapBuilder, BuildingTemplateManager,
                       UnitTemplateManager, OverviewBuilder, PlanImport,
                       AccountManagerOverview, EventOverview, MintingOverview,
                       FlagsOverview, BalancerOverview, ReportAnalysisOverview,
                       MarketOverview, PremiumOverview)

import datetime
from urllib.parse import quote, urlsplit

bm = BotManager()

app = Flask(__name__)
# Debug is enabled ONLY for local binds (see the __main__ block below). The
# Werkzeug interactive debugger runs arbitrary code on any unhandled exception,
# so it must never be on when the panel is reachable off-host.
app.config["DEBUG"] = False
# Template auto-reload, which Flask otherwise ties to DEBUG. Turning the
# debugger off for an off-host bind (above) also stopped Jinja re-reading its
# templates, so the panel went on serving whatever HTML it had cached since its
# first render - an edited page looked like an edit that had not worked, and the
# only way to see it was to restart the panel. This is a stat() per template per
# render and nothing else; it does not bring the debugger back.
app.config["TEMPLATES_AUTO_RELOAD"] = True

# Cookie holding the selected world ("" / absent = the default world).
WORLD_COOKIE = "twb_world"
# Cookie with the colours chosen in this browser, set by static/ui.js.
THEME_COOKIE = "twb_theme"
# The themes in static/dashboard.css. The first one is the standard.
THEMES = (("forge", "Forge"), ("night", "Night"), ("lagoon", "Lagoon"),
          ("heather", "Heather"), ("parchment", "Parchment"))
# What anyone may open: the way in, and the looks of it.
IN_THE_OPEN = ("/login", "/welcome")
guesses = auth.Guesses()


def _wants_page():
    """A page someone opens, and not a call made by a page or a script."""
    return (request.method == "GET" and "text/html" in request.headers.get("Accept", "")
            and "X-Requested-With" not in request.headers)


@app.before_request
def _ask_for_the_password():
    """First of all: with a password set, nothing is given to a device that did
    not log in. The machine itself is no exception, because behind a proxy every
    visitor looks like the machine itself."""
    if not auth.is_set():
        if request.path == "/" and _wants_page() and not auth.answered():
            return redirect("/welcome")
        return None
    g.login_age = auth.ticket_age(request.cookies.get(auth.COOKIE))
    if (g.login_age is not None or request.path in IN_THE_OPEN
            or request.path.startswith("/static/")
            or auth.key_fits(request.headers.get(auth.KEY_HEADER))):
        return None
    if _wants_page():
        return redirect("/login?next=" + quote(request.full_path.rstrip("?")))
    answer = jsonify({"ok": False, "error": "log in to the dashboard first"})
    answer.headers["X-TWB-Login"] = "needed"
    return answer, 401


def _stay_logged_in(answer):
    answer.set_cookie(auth.COOKIE, auth.ticket(), max_age=auth.STAY_SECONDS,
                      httponly=True, samesite="Lax", secure=request.is_secure)
    g.login_age = 0
    return answer


@app.after_request
def _renew_login(answer):
    """The 90 days count from the last visit, not from the first."""
    if (g.get("login_age") or 0) > 24 * 3600:
        _stay_logged_in(answer)
    return answer


@app.before_request
def _select_active_world():
    """Point DataReader at the world chosen via the navbar switcher (cookie).
    A ?world= query param overrides the cookie so cookie-less clients
    (the session-restore browser extension) can target a world."""
    DataReader.set_active_world(request.args.get("world") or request.cookies.get(WORLD_COOKIE))


# Everything else under /app/ changes something, also where it is a plain GET.
READ_ONLY = ("/app/nobles/view", "/app/nightbonus", "/app/village/groups",
             "/app/troops/live", "/app/dead-clears", "/app/report_analysis/status",
             "/app/village/note", "/app/snipe/wave", "/app/playerfarm/estimate",
             "/app/setting/index",
             "/app/tw-")


@app.before_request
def _only_from_the_dashboard():
    """Refuse changes another website makes through the user's browser.

    A password is optional, so any page open in a browser on this network could
    otherwise stop the bot or replace its session with one hidden image. A
    browser says where a request comes from, or (an https page calling this http
    one) keeps silent; it never leaves out that it is a browser. Scripts on the
    machine and the session extension are let through.
    """
    if request.method in ("GET", "HEAD") and (
            not request.path.startswith(("/app/", "/bot/")) or request.path == "/bot/log"
            or request.path.startswith(READ_ONLY)):
        return None
    source = request.headers.get("Origin") or request.headers.get("Referer")
    if source is None:
        if not (request.user_agent.string or "").startswith("Mozilla"):
            return None
    else:
        parts = urlsplit(source)
        if parts.scheme.endswith("-extension") or parts.netloc and parts.netloc in (
                request.host, request.headers.get("X-Forwarded-Host")):
            return None
    return jsonify({"ok": False, "error": "only the dashboard itself can do this"}), 403


@app.errorhandler(BadSetting)
def _bad_setting(error):
    return jsonify({"ok": False, "error": str(error)}), 400


# The menu: groups of (address, name, icon). DOCK is the bar at the bottom of a phone.
MENU = (
    ("Daily", (("/", "Overview", "overview"), ("/villages", "Villages", "villages"),
               ("/attacks", "Attack", "attack"), ("/defense", "Defense", "defense"),
               ("/farms", "Farms & scavenging", "farms"), ("/map", "Map", "map"))),
    ("Village management", (("/building", "Building", "building"),
                            ("/recruitment", "Recruitment", "recruitment"),
                            ("/flags", "Flags", "flags"),
                            ("/account_manager", "Account manager", "manager"))),
    ("Economy", (("/market", "Market", "market"), ("/balancer", "Resource balancing", "balancer"),
                 ("/minting", "Coin minting", "minting"))),
    ("Extra", (("/events", "Events", "events"), ("/report_analysis", "Report analysis", "reports"))),
    ("System", (("/settings", "Settings", "settings"), ("/session", "Session", "session"),
                ("/logs", "Bot logs", "logs"))),
)
DOCK = (("/", "Overview", "overview"), ("/attacks", "Attack", "attack"),
        ("/defense", "Defense", "defense"), ("/farms", "Farms", "farms"))


def top_status(running):
    """The two lamps in the top bar: (state, text) of the bot and the session."""
    watchdog = DataReader.watchdog_state()
    if not running:
        bot = ("off", "Bot stopped")
    elif watchdog.get("reason") == "captcha":
        bot = ("bad", "Captcha")
    elif watchdog.get("stalled"):
        bot = ("bad", "Bot stuck")
    else:
        bot = ("good", "Bot running")
    if DataReader.session_logged_out():
        session = ("bad", "Session expired")
    elif not DataReader.get_session().get("cookies"):
        session = ("bad", "No session")
    else:
        session = ("good", "Session valid")
    return {"bot": bot, "session": session}


def chosen_theme():
    """The colours of this browser. A cookie, so the phone can differ from the
    laptop. Without one: the "theme" in cache/dashboard.json, or the standard."""
    wanted = request.cookies.get(THEME_COOKIE)
    if wanted not in dict(THEMES):
        wanted = auth.theme()
    return wanted if wanted in dict(THEMES) else THEMES[0][0]


def asset(name):
    """Address of a file in static/, new whenever the file changes."""
    try:
        stamp = int(os.path.getmtime(os.path.join(app.static_folder, name)))
    except OSError:
        stamp = 0
    return "/static/%s?v=%d" % (name, stamp)


app.jinja_env.globals.update(asset=asset, menu=MENU, dock=DOCK, feature=settings_page.block)


@app.context_processor
def _inject_worlds():
    """Make the active world + world list + bot run-state available to every template."""
    running = bm.is_running(DataReader.active_world())
    return {
        "lamps": top_status(running),
        "themes": THEMES,
        "theme": chosen_theme(),
        "active_world": DataReader.active_world(),
        "worlds": DataReader.list_worlds(),
        "bot_running": running,
        "session_expired": DataReader.session_logged_out(),
        "quick_toggles": quick_settings_state(),
    }


@app.route('/world/select')
def world_select():
    """Switch the dashboard to a world (stored in a cookie) and reload."""
    world = request.args.get("world", "")
    resp = redirect(request.referrer or "/")
    if world and world != "__default__":
        resp.set_cookie(WORLD_COOKIE, os.path.basename(world), max_age=60 * 60 * 24 * 365)
    else:
        resp.set_cookie(WORLD_COOKIE, "", expires=0)
    return resp


@app.template_filter('ts')
def format_timestamp(value):
    """Render a unix timestamp as a short local date/time, or '-' if missing."""
    if not value:
        return "-"
    try:
        return datetime.datetime.fromtimestamp(int(value)).strftime("%d %b %H:%M")
    except (ValueError, OSError, TypeError):
        return "-"


@app.template_filter('tsms')
def format_timestamp_ms(value):
    """Like `ts`, but always to the millisecond.

    A timed attack is queued to land on an exact moment, and in this game that
    moment matters to the millisecond - a defender can slip a snipe into a
    100ms gap. So the queue shows all three digits even when they are zero:
    ".000" says the command lands exactly on the second, where a blank said
    only that nobody knows."""
    if not value:
        return "-"
    try:
        moment = datetime.datetime.fromtimestamp(float(value))
    except (ValueError, OSError, TypeError):
        return "-"
    millis = moment.microsecond // 1000
    return moment.strftime("%d %b %H:%M:%S") + ".%03d" % millis


@app.template_filter('comma')
def format_comma(value):
    """Thousands-separated integer, or the original value if not numeric.

    A number a page asks for but the file never wrote arrives here as Jinja's
    Undefined, and int() on that raises past the template - taking the whole
    page down over one missing cell. A number that is not there reads as a
    dash, the same as everywhere else."""
    try:
        return "{:,}".format(int(value))
    except UndefinedError:
        return "-"
    except (ValueError, TypeError):
        return value


@app.template_filter('kshort')
def format_kshort(value):
    """Abbreviate big numbers: 1447 -> 1.4k, 35115 -> 35.1k, 1.2M -> 1.2m."""
    try:
        n = int(value)
    except UndefinedError:
        return "-"
    except (ValueError, TypeError):
        return value
    if abs(n) < 1000:
        return str(n)
    for div, suffix in ((1_000_000_000, 'b'), (1_000_000, 'm'), (1000, 'k')):
        if abs(n) >= div:
            out = "{:.1f}".format(n / div).rstrip('0').rstrip('.')
            return out + suffix
    return str(n)


@app.template_filter('dur')
def format_duration(value):
    """Render a number of seconds as H:MM:SS (or M:SS), '-' if missing."""
    try:
        seconds = int(value)
    except (UndefinedError, ValueError, TypeError):
        return "-"
    sign = "-" if seconds < 0 else ""
    seconds = abs(seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return "%s%d:%02d:%02d" % (sign, hours, minutes, secs)
    return "%s%d:%02d" % (sign, minutes, secs)


@app.template_filter('ago')
def format_ago(value):
    """Render a unix timestamp as a compact 'time ago' string."""
    if not value:
        return ""
    try:
        delta = datetime.datetime.now() - datetime.datetime.fromtimestamp(int(value))
    except (ValueError, OSError, TypeError):
        return ""
    seconds = int(delta.total_seconds())
    if seconds < 0:
        return "just now"
    if seconds < 60:
        return "%ds ago" % seconds
    if seconds < 3600:
        return "%dm ago" % (seconds // 60)
    if seconds < 86400:
        return "%dh ago" % (seconds // 3600)
    return "%dd ago" % (seconds // 86400)


def sync():
    reports = DataReader.cache_grab("reports")
    villages = DataReader.cache_grab("villages")
    attacks = DataReader.cache_grab("attacks")
    config = DataReader.config_grab()
    managed = DataReader.cache_grab("managed")
    bot_status = bm.is_running(DataReader.active_world())

    # Newest reports first (higher id == more recent), keep the latest 100.
    sort_reports = {key: value for key, value in
                    sorted(reports.items(), key=lambda item: int(item[0]), reverse=True)}
    n_items = {k: sort_reports[k] for k in list(sort_reports)[:100]}

    out_struct = {
        "attacks": attacks,
        "villages": villages,
        "config": config,
        "reports": n_items,
        "bot": managed,
        "status": bot_status
    }
    return out_struct


@app.route('/api/get', methods=['GET'])
def get_vars():
    return jsonify(without_secrets(sync()))


def without_secrets(data):
    """The same data without the Telegram token, which no page needs."""
    config = dict(data.get("config") or {})
    if (config.get("notifications") or {}).get("token"):
        config["notifications"] = dict(config["notifications"], token="saved")
    return dict(data, config=config)


@app.route('/bot/start')
def start_bot():
    world = DataReader.active_world()
    bm.start(world)
    return jsonify(bm.is_running(world))


@app.route('/bot/stop')
def stop_bot():
    world = DataReader.active_world()
    bm.stop(world)
    return jsonify(not bm.is_running(world))


@app.route('/app/world/create', methods=['POST'])
def world_create():
    """Create a new world's config from the dashboard, optionally starting it."""
    result = DataReader.create_world(
        request.form.get("url", ""),
        request.form.get("user_agent", ""),
        request.form.get("cookie", ""),
    )
    if not result.get("ok"):
        return jsonify(result)
    start = str(request.form.get("start", "")).lower() in ("1", "true", "on", "yes")
    if start:
        bm.start(result["world"])
    result["started"] = bool(start)
    return jsonify(result)


def noble_overview(data):
    """Noble jobs + the source-village picker data for the noble tab."""
    managed = data.get('bot', {}) or {}
    sources = []
    for vid, v in managed.items():
        pub = (v or {}).get('public') or {}
        loc = pub.get('location')
        sources.append({
            "id": str(vid),
            "name": v.get('name') or pub.get('name') or vid,
            "coord": "%s|%s" % (loc[0], loc[1]) if loc and len(loc) == 2 else "",
            "troops": (v or {}).get('available_troops') or {},
        })
    sources.sort(key=lambda s: str(s["name"]))
    jobs = sorted(
        DataReader.noble_grab(),
        key=lambda j: ({"armed": 0, "paused": 1, "stopped": 2, "done": 3}
                       .get(j.get("status"), 9), -(j.get("created") or 0)))
    return {"jobs": jobs, "sources": sources}


@app.route('/attacks', methods=['GET'])
def attacks_page():
    data = sync()
    scheduled = sorted(
        DataReader.schedule_display(),
        key=lambda c: (c.get("status") != "pending", c.get("send_ts") or 0),
    )
    return render_template('attacks.html', data=data,
                           plan=AttackPlanner.build(data), scheduled=scheduled,
                           ops=AttackPlanner.operations(data, scheduled),
                           noble=noble_overview(data))


@app.route('/app/noble/add', methods=['POST'])
def noble_add():
    """Create an auto-noble job. Expects JSON: source_id, target_x, target_y,
    escort {unit: count}, escort_min_pct. The job starts paused (disarmed)."""
    body = request.get_json(silent=True) or {}
    entry, error = DataReader.noble_add(
        target_x=body.get("target_x"),
        target_y=body.get("target_y"),
        source_id=body.get("source_id"),
        escort=body.get("escort") or {},
        escort_min_pct=body.get("escort_min_pct", 80),
    )
    if error:
        return jsonify({"ok": False, "error": error})
    return jsonify({"ok": True, "entry": entry})


@app.route('/app/noble/add_many', methods=['POST'])
def noble_add_many():
    """Create several auto-noble jobs from one pasted list of coordinates.
    Expects JSON: source_id, targets [[x, y], ...], escort, escort_min_pct.

    Each target is added on its own and reports its own result, because the
    reasons one coordinate is refused - not barbarian any more, not in the map
    cache yet, already has a job - are per-village and none of them should stop
    the rest of the list. Jobs are created in the order pasted, which is the
    order they are prioritised in.
    """
    body = request.get_json(silent=True) or {}
    results = []
    for pair in (body.get("targets") or [])[:200]:
        try:
            tx, ty = int(pair[0]), int(pair[1])
        except (TypeError, ValueError, IndexError):
            results.append({"coord": str(pair), "ok": False,
                            "error": "not a coordinate"})
            continue
        entry, error = DataReader.noble_add(
            target_x=tx, target_y=ty,
            source_id=body.get("source_id"),
            escort=body.get("escort") or {},
            escort_min_pct=body.get("escort_min_pct", 80),
        )
        results.append({"coord": "%d|%d" % (tx, ty), "ok": bool(entry),
                        "error": error,
                        "name": entry.get("target_name") if entry else None,
                        "distance": entry.get("distance") if entry else None})
    return jsonify({"ok": True, "added": sum(1 for r in results if r["ok"]),
                    "results": results})


@app.route('/app/noble/toggle', methods=['GET', 'POST'])
def noble_toggle():
    jid = request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
    state = DataReader.noble_toggle(jid)
    return jsonify({"ok": state is not None, "status": state})


@app.route('/app/noble/move', methods=['GET', 'POST'])
def noble_move():
    """Reorder a noble job: the list order is the priority order."""
    payload = request.get_json(silent=True) or {}
    jid = request.args.get("id") or payload.get("id")
    direction = request.args.get("dir") or payload.get("dir") or "up"
    if direction not in ("up", "down"):
        return jsonify({"ok": False, "error": "direction must be up or down"})
    return jsonify({"ok": bool(DataReader.noble_move(jid, direction))})


@app.route('/app/noble/remove', methods=['GET', 'POST'])
def noble_remove():
    jid = request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
    return jsonify({"ok": DataReader.noble_remove(jid)})


@app.route('/app/attack/schedule', methods=['POST'])
def attack_schedule():
    """Queue a timed attack. Expects JSON: origin_id, target_x, target_y,
    arrival (unix seconds), units {unit: count}. Optional: train
    {mode, escort} to split the stack into a noble train, and dry_run to get
    the resulting waves back without queueing anything."""
    body = request.get_json(silent=True) or {}
    entry, error = DataReader.schedule_create(
        origin_id=body.get("origin_id"),
        target_x=body.get("target_x"),
        target_y=body.get("target_y"),
        units=body.get("units") or {},
        arrival_ts=body.get("arrival"),
        train=body.get("train"),
        dry_run=bool(body.get("dry_run")),
        guard=body.get("guard"),
    )
    if error:
        return jsonify({"ok": False, "error": error})
    return jsonify({"ok": True, "entry": entry})


@app.route('/app/nobles/view', methods=['GET'])
def nobles_view():
    """The commands on one or more targets (?targets=x|y,x|y), ours and the
    tribe's, with the gap in front of each and which attacks a noble can follow."""
    targets = []
    for part in (request.args.get("targets") or "").replace(" ", ",").split(","):
        if "|" in part:
            x, y = part.split("|", 1)
            if x.strip().isdigit() and y.strip().isdigit():
                targets.append((int(x), int(y)))
    return jsonify(DataReader.noble_view(targets))


@app.route('/app/nobles/plan', methods=['POST'])
def nobles_plan():
    """Plan nobles behind the free attacks on the given targets (no side effects)."""
    return jsonify(DataReader.noble_plan(request.get_json(silent=True) or {}))


@app.route('/app/nobles/queue', methods=['POST'])
def nobles_queue():
    """Queue planned noble rows in the scheduler, guarded by where they land."""
    body = request.get_json(silent=True) or {}
    return jsonify(DataReader.noble_queue(body.get("rows") or [],
                                          max_ms=int(body.get("max_ms") or 40),
                                          miss=body.get("miss") or "keep"))


@app.route('/app/nobles/rename', methods=['POST'])
def nobles_rename():
    """Rename our nobles on the given targets to 'x|y [n ms]'."""
    return jsonify(DataReader.nobles_rename((request.get_json(silent=True) or {}).get("targets") or []))


@app.route('/app/nightbonus', methods=['GET', 'POST'])
def night_bonus():
    """Night bonus windows per defending player ('Player = 23:00-07:00' lines)."""
    if request.method == 'POST':
        return jsonify(DataReader.night_bonus_set((request.get_json(silent=True) or {}).get("text") or ""))
    return jsonify(DataReader.night_bonus())


@app.route('/app/antisnipe/plan', methods=['POST'])
def antisnipe_plan():
    """Anti-snipe tries in front of the nobles on the given targets (no side effects)."""
    return jsonify(DataReader.antisnipe_plan(request.get_json(silent=True) or {}))


@app.route('/app/antisnipe/queue', methods=['POST'])
def antisnipe_queue():
    """Queue planned anti-snipe tries in the scheduler, guarded per noble."""
    body = request.get_json(silent=True) or {}
    return jsonify(DataReader.antisnipe_queue(body.get("rows") or [],
                                              done_ms=int(body.get("done_ms") or 10)))


@app.route('/app/village/groups', methods=['GET'])
def village_groups_list():
    """The account's village groups (id, name, size) for pickers."""
    return jsonify([{"id": g.get("id"), "name": g.get("name"), "size": len(g.get("villages") or [])}
                    for g in DataReader.village_groups()])


@app.route('/app/attack/templates/refresh', methods=['GET', 'POST'])
def attack_templates_refresh():
    """Ask the bot to re-read the in-game troop templates on its next pass."""
    return jsonify({"ok": DataReader.troop_templates_expire()})


@app.route('/app/attack/plan/parse', methods=['POST'])
def attack_plan_parse():
    """Read a pasted attack plan and report what it would queue. No side effects:
    the Attack tab shows this for review before anything is scheduled."""
    body = request.get_json(silent=True) or {}
    return jsonify({"ok": True, "plan": PlanImport.build(body.get("text") or "")})


@app.route('/app/attack/plan/queue', methods=['POST'])
def attack_plan_queue():
    """Queue the rows the user ticked in the import table. Expects JSON:
    rows [{origin_id, target_x, target_y, arrival, units, train}], where train
    is {mode, escort} for the noble rows. Every row goes through the same
    validation as a hand-made scheduled attack, and each reports its own
    result - one bad line does not stop the rest of the plan."""
    body = request.get_json(silent=True) or {}
    results = []
    for index, row in enumerate(body.get("rows") or []):
        entry, error = DataReader.schedule_create(
            origin_id=row.get("origin_id"),
            target_x=row.get("target_x"),
            target_y=row.get("target_y"),
            units=row.get("units") or {},
            arrival_ts=row.get("arrival"),
            train=row.get("train"),
            support=bool(row.get("support")),
        )
        results.append({
            "line": row.get("line", index + 1),
            "ok": error is None,
            "error": error,
            "id": (entry or {}).get("id"),
            "waves": len((entry or {}).get("waves") or []),
            "notes": (entry or {}).get("notes") or [],
        })
    return jsonify({
        "ok": True,
        "queued": sum(1 for r in results if r["ok"]),
        "results": results,
    })


@app.route('/app/attack/schedule/cancel', methods=['GET', 'POST'])
def attack_schedule_cancel():
    cid = request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
    return jsonify({"ok": DataReader.schedule_cancel(cid)})


@app.route('/app/attack/schedule/cancel_many', methods=['POST'])
def attack_schedule_cancel_many():
    """Cancel several queued commands at once. Expects JSON {ids: [...]}.
    Only pending commands change, so re-sending a stale list is harmless."""
    body = request.get_json(silent=True) or {}
    cancelled = DataReader.schedule_cancel_many(body.get("ids") or [])
    return jsonify({"ok": True, "cancelled": int(cancelled or 0)})


@app.route('/app/attack/schedule/retime', methods=['POST'])
def attack_schedule_retime():
    """Move queued commands to new arrival times. Expects JSON:
    {rows: [{id, arrival}]}, arrival in unix seconds (milliseconds kept).

    Takes a list because the useful edits are relative ones across several
    commands at once - pushing a noble train a second behind the nukes it is
    following in. Each row reports its own result, so one command that has run
    out of lead time does not stop the rest.
    """
    body = request.get_json(silent=True) or {}
    results = []
    for row in body.get("rows") or []:
        entry, error = DataReader.schedule_retime(
            (row or {}).get("id"), (row or {}).get("arrival"))
        results.append({"id": (row or {}).get("id"), "ok": bool(entry),
                        "error": error,
                        "arrival": entry.get("arrival_ts") if entry else None,
                        "send_ts": entry.get("send_ts") if entry else None})
    return jsonify({"ok": True, "moved": sum(1 for r in results if r["ok"]),
                    "results": results})


@app.route('/app/attack/schedule/retroop', methods=['POST'])
def attack_schedule_retroop():
    """Change what a queued command carries. Expects JSON:
    {id, units: {unit: n}, waves: n}. `waves` only means anything for a fake
    train, where it is how many copies of the stack go out.

    The arrival is held and the send moment re-derived, so a slower stack can be
    refused for no longer reaching the target in time.
    """
    body = request.get_json(silent=True) or {}
    entry, error = DataReader.schedule_retroop(
        body.get("id"), body.get("units") or {}, body.get("waves"))
    return jsonify({"ok": bool(entry), "error": error,
                    "send_ts": entry.get("send_ts") if entry else None,
                    "travel_seconds": entry.get("travel_seconds") if entry else None,
                    "notes": entry.get("notes") if entry else None})


@app.route('/defense', methods=['GET'])
def defense_page():
    data = sync()
    return render_template('defense.html', data=data,
                           defense=DefenseOverview.build(data),
                           csnipe=CSnipeOverview.build(data),
                           snipe=SnipeOverview.build(data),
                           dodge=DodgeOverview.build(data))


@app.route('/app/csnipe/arm', methods=['POST'])
def csnipe_arm():
    """Arm a cancel snipe. Expects JSON: village_id, incoming_id, first_hit_ms
    (epoch ms of the train's first hit), aim_ms (return this many ms after it),
    lead_min, target_x, target_y, units {unit: count}, test (dry run against a
    chosen return moment instead of an incoming), window_ms (optional: the
    return must land at most this many ms past the target - the engine
    re-fires missed sends until one is inside the window), support (send the
    outgoing command as support rather than an attack - required for one of
    your own villages, impossible for a barbarian)."""
    body = request.get_json(silent=True) or {}
    entry, error = DataReader.csnipe_arm(
        village_id=body.get("village_id"),
        incoming_id=body.get("incoming_id"),
        first_hit_ms=body.get("first_hit_ms"),
        aim_ms=body.get("aim_ms"),
        lead_min=body.get("lead_min"),
        target_x=body.get("target_x"),
        target_y=body.get("target_y"),
        units=body.get("units") or {},
        test=bool(body.get("test")),
        window_ms=body.get("window_ms"),
        support=bool(body.get("support")),
    )
    if error:
        return jsonify({"ok": False, "error": error})
    return jsonify({"ok": True, "entry": entry})


@app.route('/app/troops/live', methods=['GET'])
def troops_live():
    """What is standing in one village this second, read off the live rally
    point with the bot's session. One request to the game per call, so it is
    driven by a button rather than by rendering the page."""
    village_id = request.args.get("village_id") or ""
    if not village_id:
        return jsonify({"ok": False, "reason": "bad_village"})
    return jsonify(DataReader.live_home_troops(village_id))


@app.route('/app/dead-clears', methods=['GET'])
def dead_clears():
    """Every enemy village that has thrown a stack at us and what became of its
    clear, from the reports already cached. Each row carries "dead" or "alive";
    optional min_units / min_loss_pct / alive_max_loss_pct narrow it."""
    def _int(name):
        raw = request.args.get(name)
        try:
            return int(raw) if raw not in (None, "") else None
        except ValueError:
            return None
    return jsonify({"ok": True,
                    "rows": DataReader.dead_clears(
                        _int("min_units"), _int("min_loss_pct"),
                        _int("alive_max_loss_pct"), _int("rebuild_days"),
                        request.args.get("prefix"),
                        request.args.get("prefix_alive"),
                        request.args.get("rebuild_word"))})


@app.route('/app/report_analysis/run', methods=['POST'])
def report_analysis_run():
    """Queue one notes job for the bot: the selection the page is showing
    (view, owner) and the thresholds and words it is showing it with."""
    body = request.get_json(silent=True) or {}
    keep = ("view", "owner", "min_units", "min_loss_pct", "alive_max_loss_pct",
            "rebuild_days", "prefix", "prefix_alive", "rebuild_word",
            "min_off_pct")
    job = {k: body.get(k) for k in keep if body.get(k) is not None}
    return jsonify({"ok": DataReader.report_analysis_request(job)})


@app.route('/app/report_analysis/status', methods=['GET'])
def report_analysis_status():
    """Where the queued notes job is: queued, running (with counts) or done."""
    state = DataReader.report_analysis_state_grab()
    return jsonify({"ok": True, "job": state.get("job") or {},
                    "noted": len(state.get("noted") or {})})


@app.route('/app/village/note', methods=['GET', 'POST'])
def village_note():
    """GET reads a village's note (and who/where it is); POST adds one line to
    it, keeping whatever was already written there."""
    village_id = (request.args.get("village_id")
                  or (request.form.get("village_id") if request.form else None))
    if not village_id:
        return jsonify({"ok": False, "reason": "bad_village"})
    if request.method == "GET":
        return jsonify(DataReader.village_note_read(village_id))
    line = request.form.get("line") or ""
    if not line.strip():
        return jsonify({"ok": False, "reason": "empty_line"})
    # replace=<prefix>,<prefix>: this line is the Report analysis module's, and
    # an older line of its own on the village is replaced rather than kept.
    replace = request.form.get("replace")
    prefixes = ([p for p in replace.split("|")] if replace is not None else None)
    return jsonify(DataReader.village_note_add(village_id, line.strip(), prefixes))


@app.route('/app/csnipe/cancel', methods=['GET', 'POST'])
def csnipe_cancel():
    sid = request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
    state = DataReader.csnipe_disarm(sid)
    return jsonify({"ok": bool(state), "state": state})


@app.route('/app/dodge/cancel', methods=['GET', 'POST'])
def dodge_cancel():
    """Drop a planned dodge, or bring the troops of one that is out home now."""
    did = request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
    state = DataReader.dodge_cancel(did)
    return jsonify({"ok": bool(state), "state": state})


@app.route('/app/dodge/restore', methods=['GET', 'POST'])
def dodge_restore():
    """Take back a cancelled dodge: it is planned again from the attack names
    as they stand, as long as one of its attacks is still on its way."""
    did = request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
    state = DataReader.dodge_restore(did)
    return jsonify({"ok": bool(state), "state": state})


@app.route('/app/snipe/arm', methods=['POST'])
def snipe_arm():
    """Arm one support-snipe per selected option. Expects JSON: incoming_id,
    target_village_id, land_ms (epoch ms the support must land), options
    [{village_id, pace_unit, units {unit: count}}], shortfall, min_pct, boost,
    max_delta_ms, hit_ms (epoch ms the attack itself lands)."""
    body = request.get_json(silent=True) or {}
    armed, errors = DataReader.snipe_arm_batch(
        incoming_id=body.get("incoming_id"),
        target_village_id=body.get("target_village_id"),
        land_ms=body.get("land_ms"),
        options=body.get("options") or [],
        shortfall=body.get("shortfall"),
        min_pct=body.get("min_pct"),
        boost=body.get("boost"),
        max_delta_ms=body.get("max_delta_ms"),
        hit_ms=body.get("hit_ms"),
        tribe_target_id=body.get("tribe_target_id"),
    )
    return jsonify({"ok": bool(armed), "armed": len(armed), "errors": errors})


@app.route('/app/tribesnipe/add', methods=['POST'])
def tribesnipe_add():
    """Store a tribemate's village as snipe target, one entry per attack.
    Expects JSON: x, y, arrivals [epoch ms the attack lands], label."""
    body = request.get_json(silent=True) or {}
    added, errors = DataReader.tribe_target_add(
        body.get("x"), body.get("y"), body.get("arrivals") or [],
        label=body.get("label") or "")
    return jsonify({"ok": bool(added), "added": added, "errors": errors})


@app.route('/app/tribesnipe/remove', methods=['GET', 'POST'])
def tribesnipe_remove():
    tid = request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
    return jsonify({"ok": DataReader.tribe_target_remove(tid)})


@app.route('/app/snipe/wave', methods=['GET', 'POST'])
def snipe_wave_route():
    """GET: wave settings, last bot tick and the noble trains. POST: store
    settings and/or switch the wave on/off (JSON body, any DEFAULTS key)."""
    if request.method == 'POST':
        return jsonify(DataReader.snipe_wave_save(request.get_json(silent=True) or {}))
    return jsonify(DataReader.snipe_wave_overview())


@app.route('/app/snipe/cancel', methods=['GET', 'POST'])
def snipe_cancel():
    sid = request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
    state = DataReader.snipe_disarm(sid)
    return jsonify({"ok": bool(state), "state": state})


@app.route('/account_manager', methods=['GET'])
def account_manager_page():
    data = sync()
    return render_template('account_manager.html', data=data,
                           am=AccountManagerOverview.build(data))


@app.route('/app/am/plan/save', methods=['POST'])
def am_plan_save():
    """Replace one screen's group -> template rows. Expects JSON:
    {section, rows: [{group_id, template_id, group_name, template_name}]}.
    Order matters and is kept: the bot applies the rows top to bottom, so a
    later row deliberately overrides an earlier one where two groups overlap."""
    body = request.get_json(silent=True) or {}
    ok = DataReader.am_plans_save(body.get("section"), body.get("rows") or [])
    return jsonify({"ok": bool(ok)})


@app.route('/app/am/apply', methods=['GET', 'POST'])
def am_apply():
    """Ask the bot to apply the whole plan on its next cycle."""
    return jsonify({"ok": DataReader.am_request("run_now")})


@app.route('/app/am/refresh', methods=['GET', 'POST'])
def am_refresh():
    """Ask the bot to re-read the manager's templates, groups and village
    state - after adding or renaming a template in game."""
    return jsonify({"ok": DataReader.am_request("refresh")})


@app.route('/flags', methods=['GET'])
def flags_page():
    data = sync()
    return render_template('flags.html', data=data, fl=FlagsOverview.build(data))


@app.route('/app/flags/plan/save', methods=['POST'])
def flags_plan_save():
    """Replace the whole group -> flag type plan. Expects JSON:
    {rows: [{group_id, group_name, flag_type}]}. Order matters and is kept: the
    bot applies the rows top to bottom, so a later row deliberately overrides an
    earlier one where two groups overlap."""
    body = request.get_json(silent=True) or {}
    return jsonify({"ok": bool(DataReader.flag_plan_save(body.get("rows") or []))})


@app.route('/app/flags/apply', methods=['GET', 'POST'])
def flags_apply():
    """Ask the bot to apply the flag plan on its next cycle."""
    return jsonify({"ok": DataReader.flag_request("run_now")})


@app.route('/app/flags/recheck', methods=['POST'])
def flags_recheck():
    """Apply the flag plan once taking every upgrade, however small - the
    Overview page's button for when flags.min_upgrade_levels held some back."""
    return jsonify({"ok": DataReader.flag_request("full_recheck")})


@app.route('/app/flags/refresh', methods=['GET', 'POST'])
def flags_refresh():
    """Ask the bot to re-read the flag screen - the inventory, and which flag
    each village is carrying. Read-only, so it works with flags.manage off."""
    return jsonify({"ok": DataReader.flag_request("refresh")})


@app.route('/balancer', methods=['GET'])
def balancer_page():
    data = sync()
    return render_template('balancer.html', data=data,
                           bal=BalancerOverview.build(data))


@app.route('/market', methods=['GET'])
def market_page():
    data = sync()
    return render_template('market.html', data=data, mk=MarketOverview.build(data),
                           pm=PremiumOverview.build(data))


@app.route('/app/premium/check', methods=['POST'])
def premium_check():
    """The Premium points tab's Check now: read the exchange within a minute."""
    return jsonify({"ok": DataReader.premium_check_request()})


@app.route('/report_analysis', methods=['GET'])
def report_analysis_page():
    data = sync()
    return render_template('report_analysis.html', data=data,
                           ra=ReportAnalysisOverview.build(data))


@app.route('/minting', methods=['GET'])
def minting_page():
    data = sync()
    return render_template('minting.html', data=data, mint=MintingOverview.build(data))


@app.route('/app/minting/run', methods=['GET', 'POST'])
def minting_run_now():
    """Ask the bot to do a resource run on its next cycle, rather than waiting
    out the interval."""
    return jsonify({"ok": DataReader.minting_run_now()})


@app.route('/app/groups/refresh', methods=['POST'])
def groups_refresh():
    """Ask the bot to re-read every in-game village group now, instead of on
    its own schedule - for after a group was made or changed in game."""
    return jsonify({"ok": DataReader.groups_refresh()})


@app.route('/events', methods=['GET'])
def events_page():
    data = sync()
    return render_template('events.html', data=data, ev=EventOverview.build(data))


@app.route('/app/event/refresh', methods=['GET', 'POST'])
def event_refresh():
    """Ask the bot to re-read the running event on its next cycle."""
    return jsonify({"ok": DataReader.event_refresh(request.args.get("screen"))})


# The anvil's settings, set from the Events page itself: which items to aim
# for, whether metals no target needs are crafted anyway, and how many of one
# item is enough. Anything else is refused, so this cannot become a way to
# write arbitrary config.
EVENT_SETTINGS = {"craft_priority": ("noble", "defense", "building", "custom"),
                  "craft_spare": ("true", "false")}


@app.route('/app/event/set', methods=['GET', 'POST'])
def event_set():
    key = request.args.get("key")
    value = request.args.get("value")
    if key == "craft_limit":
        # One limit per item: a whole number, or empty for "no limit".
        item = request.args.get("item") or ""
        value = (value or "").strip()
        if not item.isdigit() or not (value == "" or value.isdigit()):
            return jsonify({"ok": False, "error": "not a number"})
        DataReader.config_set(parameter="events.craft_limits.%s" % item,
                              value=value or "null")
        return jsonify({"ok": True})
    if value not in EVENT_SETTINGS.get(key, ()):
        return jsonify({"ok": False, "error": "unknown setting"})
    # config_set JSON-decodes the value, so "true" lands as a boolean and a
    # profile name, which is not JSON, stays a string.
    DataReader.config_set(parameter="events.%s" % key, value=value)
    return jsonify({"ok": True})


@app.route('/app/notification/test', methods=['POST'])
def notification_test():
    """Send a test Telegram message using the selected world's saved config."""
    try:
        from core.notification import Notification
        # Pass the active world's config explicitly: the web process's
        # FileManager is not world-aware (only DataReader is), so letting
        # Notification.test() read config.json itself would hit the wrong file.
        ok, err = Notification.test(config=DataReader.config_grab())
    except Exception as exc:  # e.g. telegram lib missing
        ok, err = False, str(exc)
    return jsonify({"ok": ok, "error": err})


def _warehouse_capacity(level):
    """Standard TribalWars warehouse capacity for a storage level (caps at 400k)."""
    try:
        level = int(level)
    except (TypeError, ValueError):
        return 1000
    return min(400000, int(round(1000 * (1.2294934 ** (level - 1))))) if level else 1000


def _farm_capacity(level):
    """Standard TribalWars farm population capacity for a farm level (caps at 24k)."""
    try:
        level = int(level)
    except (TypeError, ValueError):
        return 240
    return min(24000, int(round(240 * (1.172103 ** (level - 1))))) if level else 240


def pre_process_village_detail(data, vid):
    """Dashboard view-model for one village (resources + capacity, troops, queue)."""
    vd = (data.get('bot', {}) or {}).get(str(vid)) or {}
    public = vd.get('public', {}) or {}
    res = vd.get('resources', {}) or {}
    levels = vd.get('buidling_levels', {}) or {}
    prod = vd.get('production', {}) or {}

    def _i(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return 0

    # Prefer the exact capacity the game reported; fall back to the level formula.
    cap = _i(vd.get('storage_max')) or _warehouse_capacity(levels.get('storage'))
    pop_cap = _i(vd.get('pop_max')) or _farm_capacity(levels.get('farm'))

    resources = []
    for key, label in (('wood', 'Wood'), ('stone', 'Clay'), ('iron', 'Iron')):
        stored = _i(res.get(key))
        resources.append({'key': key, 'label': label, 'stored': stored, 'cap': cap,
                          'pct': min(100, round(stored * 100 / cap)) if cap else 0,
                          'full': cap and stored >= cap * 0.97,
                          'prod': _i(prod.get(key))})
    # pop_used is exact when present; otherwise resman stores free pop, so derive used.
    if vd.get('pop_used') is not None:
        pop = _i(vd.get('pop_used'))
    else:
        pop = max(0, pop_cap - _i(res.get('pop')))
    home = {k: _i(v) for k, v in (vd.get('available_troops', {}) or {}).items()}
    # The village's own snapshot cannot see the units it has standing in another
    # village, so its "troops" figure is not a real total. Use the account-wide
    # reading the bot caches (own + elsewhere + in transit) whenever it has one.
    located = (DataReader.troop_locations().get('by_village') or {}).get(str(vid)) or {}
    if located:
        home = {k: _i(v) for k, v in (located.get('own') or {}).items()}
        away = {}
        for part in ('elsewhere', 'moving'):
            for unit, count in (located.get(part) or {}).items():
                away[unit] = away.get(unit, 0) + _i(count)
        total = dict(home)
        for unit, count in away.items():
            total[unit] = total.get(unit, 0) + count
    else:
        total = {k: _i(v) for k, v in (vd.get('troops', {}) or {}).items()}
        away = {k: max(0, total.get(k, 0) - home.get(k, 0)) for k in total}
    return {
        'id': str(vid),
        'name': vd.get('name') or public.get('name') or vid,
        'location': public.get('location'),
        'points': public.get('points'),
        'pop_now': pop, 'pop_cap': pop_cap,
        'pop_pct': min(100, round(pop * 100 / pop_cap)) if pop_cap else 0,
        'resources': resources,
        'storage_level': levels.get('storage'),
        'farm_level': levels.get('farm'),
        'troops_total': total, 'troops_home': home, 'troops_away': away,
        'queue_count': vd.get('active_building_queue', 0),
        'queue_plan': (vd.get('building_queue') or [])[:8],
        'under_attack': vd.get('under_attack'),
        'scavenge_state': vd.get('scavenge_state'),
        'has_snapshot': bool(vd),
    }


@app.route('/map', methods=['GET'])
def get_map():
    sync_data = sync()
    # An explicit ?center=<village id> wins; otherwise the page opens on the
    # middle of our own villages, which the builder works out.
    map_data = MapBuilder.build(
        sync_data['villages'], mine=sync_data.get('bot') or {},
        current_village=request.args.get("center"))
    return render_template('map.html', data=sync_data, map=map_data)


@app.route('/village', methods=['GET'])
def get_village_config():
    data = sync()
    vid = request.args.get("id", None)
    known = vid in ((data.get("config") or {}).get("villages") or {})
    return render_template('village.html', data=data, village=vid if known else None,
                           blocks=settings_page.village_blocks(vid, data.get("config")) if known else [],
                           detail=pre_process_village_detail(data, vid))


def _template_select_value(value):
    """Village building/units as a <select> value: a name, 'false' for the
    per-village off-switch, or '' when the key is absent (inherits the global
    building.default / units.default)."""
    if value is False:
        return 'false'
    if isinstance(value, str) and value:
        return value
    return ''


def pre_process_overrides(data):
    """Per-village override rows for the villages page.

    A village "overrides" the global village_template when its stored config
    differs from it in any field. Fields that are inherently per-village
    (additional_farms) or that the template itself doesn't carry are ignored.
    """
    config = data.get('config', {}) or {}
    template = config.get('village_template', {}) or {}
    villages_cfg = config.get('villages', {}) or {}
    ignore = {'additional_farms'}
    compare_keys = [k for k in template.keys() if k not in ignore]

    # The in-game groups, as the bot last read them, so the table can be cut
    # down to "my off villages" the way the game itself is organised. Inverted
    # to {village id: [group ids]} because that is what a row needs.
    groups = DataReader.groups_grab()
    group_of = {}
    for group in groups:
        for member in (group.get('villages') or []):
            group_of.setdefault(str(member), []).append(str(group.get('id')))

    rows = []
    overriding = 0
    for vid, vdata in (data.get('bot', {}) or {}).items():
        vid = str(vid)
        public = (vdata or {}).get('public', {}) or {}
        loc = public.get('location')
        coord = '{}|{}'.format(loc[0], loc[1]) if isinstance(loc, (list, tuple)) and len(loc) == 2 else None
        vcfg = villages_cfg.get(vid)

        if vcfg is None:
            rows.append({
                'id': vid,
                'name': vdata.get('name') or public.get('name') or vid,
                'coord': coord,
                'has_config': False,
                'overrides': False,
                'diff': [],
                'building': None,
                'units': None,
                'building_value': '',
                'units_value': '',
                'managed': False,
                'gather_enabled': bool(template.get('gather_enabled', False)),
                'farm_enabled': bool(template.get('farm_enabled', True)),
                'groups': group_of.get(vid, []),
            })
            continue

        # Only fields the village explicitly carries count as overrides; a
        # missing key means it inherits the template (e.g. a setting added
        # after the village was saved), not that it diverges from it.
        diff = [k for k in compare_keys if k in vcfg and vcfg.get(k) != template.get(k)]
        is_override = bool(diff)
        if is_override:
            overriding += 1
        rows.append({
            'id': vid,
            'name': vdata.get('name') or public.get('name') or vid,
            'coord': coord,
            'has_config': True,
            'overrides': is_override,
            'diff': diff,
            'building': vcfg.get('building'),
            'units': vcfg.get('units'),
            'building_value': _template_select_value(vcfg.get('building')),
            'units_value': _template_select_value(vcfg.get('units')),
            'managed': bool(vcfg.get('managed')),
            'gather_enabled': bool(vcfg.get('gather_enabled', template.get('gather_enabled', False))),
            'farm_enabled': bool(vcfg.get('farm_enabled', template.get('farm_enabled', True))),
            'groups': group_of.get(vid, []),
        })

    rows.sort(key=lambda r: (not r['overrides'], r['name'].lower()))
    here = {r['id'] for r in rows}
    group_options = []
    for group in groups:
        held = sum(1 for v in (group.get('villages') or []) if str(v) in here)
        if held:
            group_options.append({'id': str(group.get('id')),
                                  'name': group.get('name'),
                                  'type': group.get('type'), 'count': held})
    total = len(rows)
    summary = '{} of {} village{} {} from the settings for all villages.'.format(
        overriding, total, '' if total == 1 else 's', 'differs' if overriding == 1 else 'differ')
    return {
        'rows': rows,
        'summary': summary,
        'overriding': overriding,
        'total': total,
        # Options for the inline editors on the villages page.
        'builder_templates': settings_page.template_names('builder'),
        'troop_templates': settings_page.template_names('troops'),
        'building_default': config.get('building', {}).get('default') or 'purple_predator',
        'units_default': config.get('units', {}).get('default') or 'basic',
        # The account-wide gates behind these columns. A village reading "on"
        # while the switch above it is off is a true statement about the config
        # and a false one about what the bot is doing, so the page says so.
        'scavenge_global': bool(config.get('farms', {}).get('scavenge', True)),
        'farm_global': bool(config.get('farms', {}).get('farm', False)),
        # Only groups that actually hold one of these villages: the list is
        # every group on the account, and offering ones that would filter the
        # table down to nothing is just a way to look broken.
        'groups': group_options,
    }


@app.route('/villages', methods=['GET'])
def get_village_overview():
    data = sync()
    return render_template('villages.html', data=data, overrides=pre_process_overrides(data),
                           overview=OverviewBuilder.build(data))


def _new_template(folder, content=""):
    """Create the template typed on the page. Returns its file name, or None."""
    plain = os.path.basename((request.form.get('new') or "").strip())
    if not plain or plain.startswith("."):
        return None
    if not plain.endswith('.txt'):
        plain = "%s.txt" % plain
    path = os.path.join(folder, plain)
    if not os.path.exists(path):
        with open(path, 'w') as ouf:
            ouf.write(content)
    return plain


@app.route('/building', methods=['GET', 'POST'])
def building_page():
    if request.method == 'POST':
        name = _new_template(BuildingTemplateManager.template_dir())
        return redirect("/building?t=%s#templates" % quote(name) if name else "/building#templates")
    return render_template('building.html', data=sync(), selected=request.args.get('t'),
                           templates=BuildingTemplateManager.template_cache_list(),
                           buildings=buildings)


@app.route('/recruitment', methods=['GET', 'POST'])
def recruitment_page():
    if request.method == 'POST':
        name = _new_template(UnitTemplateManager.template_dir(), "[]\n")
        return redirect("/recruitment?t=%s#templates" % quote(name) if name else "/recruitment#templates")
    selected = request.args.get('t')
    return render_template('recruitment.html', data=sync(), selected=selected,
                           templates=UnitTemplateManager.template_cache_list(),
                           stages=UnitTemplateManager.template_get(selected) if selected else [],
                           buildings=buildings, units=unit_list)


@app.route('/building_templates', methods=['GET', 'POST'])
def get_building_templates():
    return _moved_templates("/building")


@app.route('/unit_templates', methods=['GET', 'POST'])
def get_unit_templates():
    return _moved_templates("/recruitment")


def _moved_templates(page):
    if request.method == 'POST':     # 307 sends the form along
        return redirect(page, code=307)
    name = request.args.get('t')
    return redirect(page + ("?t=%s" % quote(name) if name else "") + "#templates")


@app.route('/app/template/building/save', methods=['POST'])
def building_template_save():
    payload = request.get_json(silent=True) or {}
    name = payload.get("name")
    if not name:
        return jsonify({"ok": False, "error": "missing name"})
    rows = []
    for entry in payload.get("rows", []):
        building = (entry.get("building") or "").strip()
        if building not in buildings:
            continue
        try:
            level = int(entry.get("level"))
        except (TypeError, ValueError):
            continue
        if level < 1:
            continue
        rows.append((building, level))
    BuildingTemplateManager.template_save(name, rows)
    return jsonify({"ok": True, "rows": len(rows)})


@app.route('/app/template/building/delete', methods=['POST'])
def building_template_delete():
    payload = request.get_json(silent=True) or {}
    name = payload.get("name") or request.form.get("name")
    if not name:
        return jsonify({"ok": False, "error": "missing name"})
    return jsonify({"ok": BuildingTemplateManager.template_delete(name)})


# Keys a stage owns directly; anything else (e.g. legacy "farm"/"stable") is passed
# through unchanged so editing a hand-written template never loses data.
STAGE_MANAGED_KEYS = ("building", "level", "build", "upgrades", "units", "extra")


def normalize_unit_stage(stage):
    """Turn an editor stage into the on-disk format, grouping units by building."""
    building = (stage.get("building") or "").strip()
    if building not in buildings:
        return None
    try:
        level = int(stage.get("level"))
    except (TypeError, ValueError):
        return None
    if level < 1:
        return None

    out = {"building": building, "level": level}

    upgrades = {}
    for unit, lvl in (stage.get("upgrades") or {}).items():
        if unit not in unit_list:
            continue
        try:
            lvl = int(lvl)
        except (TypeError, ValueError):
            continue
        if lvl >= 1:
            upgrades[unit] = lvl
    if upgrades:
        out["upgrades"] = upgrades

    build = {}
    for unit, amount in (stage.get("units") or {}).items():
        if unit not in unit_list:
            continue
        try:
            amount = int(amount)
        except (TypeError, ValueError):
            continue
        if amount >= 1:
            build.setdefault(unit_building[unit], {})[unit] = amount
    out["build"] = build

    # Preserve any non-managed keys the template author had (farm compositions, etc.).
    for key, value in (stage.get("extra") or {}).items():
        if key not in STAGE_MANAGED_KEYS:
            out[key] = value
    return out


@app.route('/app/template/unit/save', methods=['POST'])
def unit_template_save():
    payload = request.get_json(silent=True) or {}
    name = payload.get("name")
    if not name:
        return jsonify({"ok": False, "error": "missing name"})
    stages = []
    for raw in payload.get("stages", []):
        stage = normalize_unit_stage(raw)
        if stage is not None:
            stages.append(stage)
    UnitTemplateManager.template_save(name, stages)
    return jsonify({"ok": True, "stages": len(stages)})


@app.route('/app/template/unit/delete', methods=['POST'])
def unit_template_delete():
    payload = request.get_json(silent=True) or {}
    name = payload.get("name") or request.form.get("name")
    if not name:
        return jsonify({"ok": False, "error": "missing name"})
    return jsonify({"ok": UnitTemplateManager.template_delete(name)})


# Quick-toggle whitelist: key -> (label, config path). The first four are global
# booleans; "scavenge" is per-village so it is broadcast to every village.
QUICK_TOGGLES = {
    "farm": ("Farming", "farms.farm"),
    "recruit": ("Recruiting", "units.recruit"),
    "build": ("Building", "building.manage_buildings"),
    "trade": ("Trading", "market.auto_trade"),
    # Account-wide gate ANDed with each village's own gather_enabled, the same
    # shape as Farming and Building. Defaults on, so a config written before the
    # key existed keeps behaving as it did - the per-village flags still decide.
    "scavenge": ("Scavenging", "farms.scavenge", True),
    # Sits under Scavenging because the master switch stops it too: "turn
    # scavenging off" has to mean all of it, however the runs are sent. It is
    # listed first of the three because it decides WHICH path sends, while the
    # two below only tune the per-village one.
    "mass_scavenge": ("Mass scavenging", "farms.mass_scavenge.enabled"),
    # "per village" on this one because only the per-village path reads it;
    # mass scavenging decides for itself whether an incoming stops a village.
    "scavenge_attacked": ("Scavenge when attacked (per village)", "village_template.gather_when_attacked"),
    # Night consolidation is the same intention on both paths - cover the hours
    # nobody is watching with one long run - so one switch sets both (see
    # ALSO_SET). They differ only in how the run is sized, which is a detail of
    # each path rather than a decision worth two toggles.
    "scavenge_night": ("Night consolidate", "village_template.gather_night_consolidate"),
    # The in-game (premium) Account Manager. Each job is its own switch because
    # it is enabled per feature in game, and the master switch is separate so
    # the three can be set up before handing the work over.
    "am": ("Account manager", "account_manager.enabled"),
    # Labelled "(in game)" because these sit directly under the bot's own
    # Building / Recruiting / Research switches: three rows reading exactly
    # "Building" in one panel is an invitation to turn off the wrong one.
    "am_build": ("Building (in game)", "account_manager.building"),
    "am_recruit": ("Recruiting (in game)", "account_manager.recruiting"),
    "am_research": ("Research (in game)", "account_manager.research"),
    "am_setup": ("Morning setup", "account_manager.auto_setup"),
    # The weekly event: its energy bar refills whether or not anyone is looking,
    # which is exactly the kind of thing worth handing over with one click.
    "event": ("Play the event", "events.auto_play"),
    "mint": ("Feed the coin village", "minting.enabled"),
    "dodge": ("Dodge tagged attacks", "defence.dodge"),
}

# Per-village quick toggles are broadcast to every village (not a global
# section). These two are behaviour flags rather than an on/off gate - they only
# mean anything for a village already scavenging - so setting them everywhere is
# the useful thing. The master switch above deliberately is NOT one of them: it
# used to be, and turning it off overwrote every per-village choice with 'off'.
PER_VILLAGE_TOGGLES = {"scavenge_attacked": "gather_when_attacked",
                       "scavenge_night": "gather_night_consolidate"}

# Extra config paths a quick toggle sets alongside its own. Night consolidation
# exists on both scavenging paths and a user flipping one switch means both:
# having it cover only the villages the mass pass no longer touches is the kind
# of half-applied setting you only notice by finding troops at home all night.
ALSO_SET = {"scavenge_night": "farms.mass_scavenge.night_consolidate"}


def quick_settings_state():
    """Current on/off value for each quick toggle, for rendering the side panel."""
    config = DataReader.config_grab()
    state = []
    for key, spec in QUICK_TOGGLES.items():
        label, path = spec[0], spec[1]
        # Most switches are off until turned on; one that gates behaviour which
        # already existed has to default on, or upgrading would silently stop it.
        default = spec[2] if len(spec) > 2 else False
        # Dotted path of any depth, matching DataReader.config_set: a toggle can
        # point into a nested block (farms.mass_scavenge.enabled), and reading it
        # back has to walk the same way the write does or the panel renders the
        # default instead of the saved value.
        node = config
        for step in path.split('.')[:-1]:
            node = node.get(step) or {}
        on = bool(node.get(path.split('.')[-1], default))
        state.append({"key": key, "label": label, "on": on})
    return state


@app.route('/app/quick/set', methods=['GET'])
def quick_set():
    key = request.args.get("key")
    value = request.args.get("value")
    if key not in QUICK_TOGGLES:
        return jsonify({"ok": False, "error": "unknown toggle"})
    if key in PER_VILLAGE_TOGGLES:
        # All villages, except the ones that differ on purpose.
        DataReader.template_set(QUICK_TOGGLES[key][1], value)
    else:
        DataReader.config_set(parameter=QUICK_TOGGLES[key][1], value=value)
    if key in ALSO_SET:
        DataReader.config_set(parameter=ALSO_SET[key], value=value)
    return jsonify({"ok": True, "key": QUICK_TOGGLES[key][1]})


@app.route('/app/setting', methods=['POST'])
def setting_save():
    """Save one setting and answer with how it looks now. Expects JSON: key and
    one of value (text), reset, everyone (make all villages the same) or look
    (change nothing). With village it is about that village only."""
    body = request.get_json(silent=True) or {}
    key, village = str(body.get("key") or ""), body.get("village")
    config = DataReader.config_grab()
    setting = settings.find(key, config)
    if setting is None or village and not setting.per_village:
        raise BadSetting("there is no setting called %s" % key)
    message = "Saved"
    if body.get("look"):
        pass
    elif village:
        value = body.get("value")
        if body.get("reset"):
            value, message = settings.value_of(setting, config), "Follows all villages again"
            value = value if isinstance(value, str) else json.dumps(value)
        if not DataReader.village_config_set(str(village), key[len(settings.VILLAGE):], value):
            raise BadSetting("village %s has no settings of its own yet" % village)
    else:
        value, everyone = body.get("value"), bool(body.get("everyone"))
        if body.get("reset"):
            value, message = setting.default, "Back to the default"
        elif everyone:
            value, message = settings.value_of(setting, config), "All villages are the same now"
        if not isinstance(value, str):
            value = "" if value is None else json.dumps(value)
        if setting.per_village:
            DataReader.template_set(key, value, everyone=everyone)
        else:
            DataReader.config_set(key, value)
    view = settings_page.view(setting, DataReader.config_grab(), village)
    macros = app.jinja_env.get_template("_ui.html").module
    return jsonify({"ok": True, "message": message, "value": view["raw"],
                    "village": village, "html": str(macros.setting(view))})


@app.route('/app/setting/index', methods=['GET'])
def setting_index():
    """Every setting with its name, help and address, for the search."""
    return jsonify(settings_page.index() + [{
        "key": THEME_COOKIE, "name": "Colours of the dashboard", "where": "Settings",
        "help": "Theme, dark or light: %s." % ", ".join(name for _, name in THEMES),
        "level": "basic", "url": "/settings#colours"}, {
        "key": auth.COOKIE, "name": "Password of the dashboard", "where": "Settings",
        "help": "Set, change or remove the password, or log out on this device.",
        "level": "basic", "url": "/settings#password"}])


# Per-village scavenging parameters that the Farms page broadcasts account-wide.
SCAVENGE_PARAMS = ("gather_enabled", "gather_selection", "advanced_gather",
                   "gather_when_attacked",
                   "gather_night_consolidate", "gather_night_start", "gather_night_end",
                   "gather_exclude_units",
                   "scavenge_unlock_enabled", "prioritize_scavenge_unlock",
                   "scavenge_unlock_hq_1", "scavenge_unlock_hq_2",
                   "scavenge_unlock_hq_3", "scavenge_unlock_hq_4")


@app.route('/app/scavenge/set', methods=['GET'])
def scavenge_set():
    """Broadcast a scavenging setting to every village + the village template."""
    parameter = request.args.get("parameter")
    value = request.args.get("value")
    if parameter not in SCAVENGE_PARAMS:
        return jsonify({"ok": False, "error": "unknown parameter"})
    DataReader.broadcast_village_set(parameter, value)
    return jsonify({"ok": True})


def farm_settings_state():
    """Current farm config + a per-village scavenging snapshot for the Farms page."""
    config = DataReader.config_grab()
    farms = config.get("farms", {}) or {}
    template = config.get("village_template", {}) or {}
    villages = config.get("villages", {}) or {}
    managed = DataReader.cache_grab("villages") or {}

    def village_name(vid):
        info = managed.get(str(vid), {}) or {}
        return info.get("name") or (info.get("public", {}) or {}).get("name") or vid

    per_village = []
    for vid, vcfg in villages.items():
        per_village.append({
            "id": vid,
            "name": village_name(vid),
            "gather_enabled": bool(vcfg.get("gather_enabled", False)),
            "gather_selection": vcfg.get("gather_selection", template.get("gather_selection", 1)),
            "advanced_gather": bool(vcfg.get("advanced_gather", template.get("advanced_gather", True))),
            "gather_when_attacked": bool(vcfg.get("gather_when_attacked", template.get("gather_when_attacked", False))),
            "gather_night_consolidate": bool(vcfg.get("gather_night_consolidate", template.get("gather_night_consolidate", False))),
        })
    per_village.sort(key=lambda v: str(v["name"]))

    # Account-wide scavenging defaults shown on the broadcast controls: fall back to
    # the village template, since that is what new villages inherit.
    scavenge = {
        "gather_enabled": bool(template.get("gather_enabled", False)),
        "gather_selection": template.get("gather_selection", 1),
        "advanced_gather": bool(template.get("advanced_gather", True)),
        # Units NOT to send scavenging (e.g. keep light cav for farming). Stored as
        # an exclude list; the UI shows the inverse ("scavenge with these units").
        "gather_exclude_units": list(template.get("gather_exclude_units", []) or []),
        "gather_when_attacked": bool(template.get("gather_when_attacked", False)),
        # Group policies (alpha): in-game group (name or id) -> never /
        # pause_attacked / always; authoritative over the per-village flag.
        "gather_group_policies": dict(farms.get("gather_group_policies") or {}),
        # The in-game groups the incoming tracker has cached, for the picker.
        "village_groups": DataReader.groups_grab(),
        # Compact picker data: one resolved row per assigned policy + the
        # groups still without one (accounts can have 30+ groups; listing
        # them all as rows would swamp the page).
        "group_policy_rows": None,  # filled below
        "group_policy_unassigned": None,
        "archers_enabled": bool((config.get("world", {}) or {}).get("archers_enabled", False)),
        "gather_night_consolidate": bool(template.get("gather_night_consolidate", False)),
        "gather_night_start": template.get("gather_night_start", 23),
        "gather_night_end": template.get("gather_night_end", 7),
        "scavenge_unlock_enabled": bool(template.get("scavenge_unlock_enabled", False)),
        "prioritize_scavenge_unlock": bool(template.get("prioritize_scavenge_unlock", False)),
        "scavenge_unlock_hq_1": template.get("scavenge_unlock_hq_1", 1),
        "scavenge_unlock_hq_2": template.get("scavenge_unlock_hq_2", 5),
        "scavenge_unlock_hq_3": template.get("scavenge_unlock_hq_3", 8),
        "scavenge_unlock_hq_4": template.get("scavenge_unlock_hq_4", 15),
    }
    # Barb shaper (alpha): config with defaults + the send/result log the
    # game-side BarbShaper keeps in cache/barbshaper.json.
    shaper_entries = []
    try:
        shaper_path = DataReader.data_path("cache", "barbshaper.json")
        if os.path.exists(shaper_path):
            with open(shaper_path) as f:
                for vid, e in (json.load(f) or {}).items():
                    e = dict(e or {})
                    e["id"] = vid
                    e["source_name"] = village_name(e.get("source"))
                    shaper_entries.append(e)
            shaper_entries.sort(key=lambda e: e.get("sent_at", 0), reverse=True)
    except Exception:
        pass
    # Cost preview per wall level, using the exact same math the bot runs.
    costs = []
    try:
        from game.barbshaper import BarbShaper
        tolerance = float(farms.get("shaper_loss_tolerance", 1.0) or 1.0)
        for wall in (3, 5, 7, 10, 12, 15, 20):
            rams = BarbShaper.rams_to_raze(wall)
            axes = BarbShaper.axes_needed(rams, wall, tolerance, 100000)
            costs.append({"wall": wall, "rams": rams, "axes": axes})
    except Exception:
        pass
    shaper = {
        "enabled": bool(farms.get("barb_shaper", False)),
        "min_wall": farms.get("shaper_min_wall", 2),
        "loss_tolerance": farms.get("shaper_loss_tolerance", 1.0),
        "max_sends": farms.get("shaper_max_sends", 2),
        "ram_reserve": farms.get("shaper_ram_reserve", 0),
        "share_axes": bool(farms.get("shaper_share_axes", False)),
        "axe_cap": farms.get("shaper_axe_cap", 0),
        "max_travel_hours": farms.get("shaper_max_travel_hours", 0),
        "entries": shaper_entries,
        "costs": costs,
    }

    # Resolve the group-policy map into display rows (one per assigned
    # policy) + the groups still without one, for the compact picker.
    groups = scavenge["village_groups"] or []
    by_key = {}
    for g in groups:
        by_key[str(g.get("name", "")).lower()] = g
        by_key[str(g.get("id", ""))] = g
    rows = []
    taken = set()
    for key, policy in scavenge["gather_group_policies"].items():
        g = by_key.get(str(key).lower()) or by_key.get(str(key))
        if g:
            taken.add(str(g.get("id")))
        rows.append({
            "key": key, "policy": policy,
            "name": g.get("name") if g else key,
            "type": g.get("type") if g else None,
            "villages": len(g.get("villages") or []) if g else None,
            "missing": g is None,
        })
    rows.sort(key=lambda r: str(r["name"]).lower())
    scavenge["group_policy_rows"] = rows
    scavenge["group_policy_unassigned"] = sorted(
        (g for g in groups if str(g.get("id")) not in taken),
        key=lambda g: str(g.get("name", "")).lower())

    return {"farms": farms, "scavenge": scavenge, "villages": per_village,
            "shaper": shaper, "mass": mass_scavenge_state(config)}


def mass_scavenge_state(config):
    """Mass-scavenging settings plus what the last pass actually did.

    The settings are read through the module's own settings() so the page shows
    the values the bot will use, defaults included, rather than a second copy of
    the defaults that can drift away from it.
    """
    from game import massgather
    conf = massgather.settings(config)
    groups = DataReader.groups_grab()
    members = massgather.group_villages(conf["group"], groups=groups)
    state = DataReader.mass_gather_grab()
    last = int(state.get("last_run") or 0)
    return {
        "settings": conf,
        "groups": groups,
        # None means the configured group does not exist (renamed, deleted);
        # that is a different problem from an empty group and reads differently.
        "group_found": members is not None,
        "group_size": len(members) if members else 0,
        "unit_options": [(u, u.capitalize()) for u in massgather.UNIT_CARRY],
        "last_run": last,
        "last_sent": state.get("last_sent"),
        "last_villages": state.get("last_villages"),
        "last_skipped": state.get("last_skipped"),
        "next_run": (last + int(state.get("next_gap") or 0)) if last else 0,
    }


@app.route('/farms', methods=['GET'])
def get_farms():
    data = sync()
    return render_template('farms.html', data=data,
                           farms=farm_settings_state(),
                           playerfarms=PlayerFarmOverview.build(data))


@app.route('/app/playerfarm/add', methods=['POST'])
def playerfarm_add():
    """Add a target to the player-farm hit list. Expects JSON: target_x,
    target_y, source_id, units {unit: count}, interval_min."""
    body = request.get_json(silent=True) or {}
    entry, error = DataReader.playerfarm_add(
        target_x=body.get("target_x"),
        target_y=body.get("target_y"),
        source_id=body.get("source_id"),
        units=body.get("units") or {},
        interval_min=body.get("interval_min"),
        full_interval_min=body.get("full_interval_min"),
        stop_on=body.get("stop_on"),
    )
    if error:
        return jsonify({"ok": False, "error": error})
    return jsonify({"ok": True, "entry": entry})


@app.route('/app/playerfarm/change', methods=['POST'])
def playerfarm_change():
    """Change a target on the list. Expects JSON: id, and units, interval_min,
    full_interval_min and stop_on as they have to be from now on."""
    body = request.get_json(silent=True) or {}
    entry, error = DataReader.playerfarm_change(
        body.get("id"), units=body.get("units") or {}, interval_min=body.get("interval_min"),
        full_interval_min=body.get("full_interval_min"), stop_on=body.get("stop_on"))
    if error:
        return jsonify({"ok": False, "error": error})
    return jsonify({"ok": True, "entry": entry})


@app.route('/app/playerfarm/estimate', methods=['GET'])
def playerfarm_estimate():
    """Production calculator: ?x=&y=&interval_min= uses the newest scout intel
    for that village; passing wood/stone/iron (mine levels, optional storage)
    computes from those instead."""
    args = request.args
    levels = None
    if any(args.get(k) for k in ("wood", "stone", "iron")):
        levels = {k: args.get(k) or 0 for k in ("wood", "stone", "iron")}
        if args.get("storage"):
            levels["storage"] = args.get("storage")
    estimate, error = DataReader.playerfarm_estimate(
        args.get("x"), args.get("y"), args.get("interval_min"), levels=levels)
    if error:
        return jsonify({"ok": False, "error": error})
    return jsonify({"ok": True, "estimate": estimate})


@app.route('/app/playerfarm/toggle', methods=['GET', 'POST'])
def playerfarm_toggle():
    fid = request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
    state = DataReader.playerfarm_toggle(fid)
    return jsonify({"ok": state is not None, "state": state})


@app.route('/app/playerfarm/remove', methods=['GET', 'POST'])
def playerfarm_remove():
    fid = request.args.get("id") or (request.get_json(silent=True) or {}).get("id")
    return jsonify({"ok": bool(DataReader.playerfarm_remove(fid))})


@app.route('/app/village/apply_template', methods=['POST'])
def village_apply_template():
    """Reset one village (or all, when no id) to the default village_template settings."""
    vid = request.args.get("village_id")
    if vid is None:
        vid = (request.get_json(silent=True) or {}).get("village_id")
    applied = DataReader.apply_village_template(vid)
    if applied is False:
        return jsonify({"ok": False, "error": "no village_template configured"})
    return jsonify({"ok": True, "applied": applied})


@app.route('/app/village/apply_opening', methods=['POST'])
def village_apply_opening():
    """Apply the 'opening (into off)' spear-rush + scavenging preset to one village."""
    vid = request.args.get("village_id")
    if vid is None:
        vid = (request.get_json(silent=True) or {}).get("village_id")
    if not DataReader.apply_opening_strategy(vid):
        return jsonify({"ok": False, "error": "village has no config entry"})
    return jsonify({"ok": True})


@app.route('/app/incoming/tag', methods=['POST'])
def incoming_tag():
    command_id = request.form.get("command_id")
    tag = request.form.get("tag", "")
    if not command_id:
        return jsonify({"ok": False, "error": "missing command_id"})
    saved = DataReader.incoming_tag_set(command_id, tag)
    # Also try to push it to TribalWars as the attack's in-game label. This is
    # best-effort: it only works once the bot has captured the rename endpoint
    # from a logged-in incomings page, and the tag is always saved locally first.
    ingame = DataReader.incoming_rename_ingame(command_id, tag) if tag else {"ok": False, "reason": "empty"}
    return jsonify({"ok": saved, "ingame": ingame})


@app.route('/app/session/set', methods=['POST'])
def session_set():
    # Report *why* a save failed instead of 500-ing into the page's generic
    # "Error saving session" - pasting a cookie is the one thing every new user
    # does before anything else works, so a blind failure there is expensive.
    raw = request.form.get("session", "")
    try:
        return jsonify({"ok": DataReader.session_set(raw)})
    except Exception as e:
        return jsonify({"ok": False, "error": "%s: %s" % (type(e).__name__, e)})


@app.route('/app/portal-cookies/set', methods=['POST'])
def portal_cookies_set():
    raw = request.form.get("cookies", "")
    try:
        return jsonify({"ok": DataReader.portal_cookies_set(raw)})
    except Exception as e:
        return jsonify({"ok": False, "error": "%s: %s" % (type(e).__name__, e)})


@app.route('/app/tw-open', methods=['GET'])
def tw_open():
    from urllib.parse import urlparse
    session = DataReader.get_session()
    endpoint = session.get("endpoint") or ""
    domain = urlparse(endpoint).hostname or ""
    return render_template('tw_open.html', endpoint=endpoint, domain=domain)


@app.route('/app/tw-cookies-export', methods=['GET'])
def tw_cookies_export():
    import time
    from urllib.parse import urlparse
    session = DataReader.get_session()
    game_cookies = session.get("cookies") or {}
    if not game_cookies:
        # No world selected (e.g. extension fetch without the dashboard's
        # world cookie), fall back to the most recently active world.
        import glob
        candidates = glob.glob(os.path.join(
            DataReader.project_root(), "worlds", "*", "cache", "session.json"))
        if candidates:
            newest = max(candidates, key=os.path.getmtime)
            world_name = os.path.basename(os.path.dirname(os.path.dirname(newest)))
            DataReader.set_active_world(world_name)
            session = DataReader.get_session()
            game_cookies = session.get("cookies") or {}
    endpoint = session.get("endpoint") or ""
    portal_cookies = DataReader.portal_cookies_get()
    game_domain = urlparse(endpoint).hostname or ""
    expiry = int(time.time()) + 60 * 60 * 24 * 30

    def make_entries(cookies, domain):
        return [
            {
                "name": k, "value": v,
                "domain": domain, "hostOnly": True,
                "path": "/", "secure": True, "httpOnly": True,
                "sameSite": "no_restriction", "session": False,
                "expirationDate": expiry,
            }
            for k, v in cookies.items()
        ]

    cookie_list = make_entries(game_cookies, game_domain)
    if portal_cookies:
        cookie_list += make_entries(
            portal_cookies, DataReader.portal_domain(game_domain))

    resp = jsonify(cookie_list)
    resp.headers["Content-Disposition"] = (
        'attachment; filename="tw-cookies-%s.json"' % (game_domain or "export")
    )
    return resp


def _build_extension_zip(flavour="chrome"):
    """The session-restore extension, packed for one browser.

    Chrome and Firefox disagree about exactly one line of the manifest and
    agree about everything else - none of the JavaScript differs, because every
    API it calls (cookies, storage, tabs, action, runtime) exists in both and
    Firefox accepts the chrome.* alias. So the two downloads are the same files
    with the background declaration swapped:

        chrome   background.service_worker  - the only form Chrome accepts
        firefox  background.scripts         - the only form Firefox accepts

    Firefox also wants an add-on id of its own before it will take the folder,
    which Chrome ignores and would reject in strict mode, so it is only added
    where it belongs.
    """
    import io
    import zipfile
    ext_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'browser-extension')
    if not os.path.isdir(ext_dir):
        return None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for fname in sorted(os.listdir(ext_dir)):
            fpath = os.path.join(ext_dir, fname)
            if not os.path.isfile(fpath):
                continue
            if fname == "background.js":
                # Bake in this server's address and the selected world so the
                # extension works out of the box, no Options needed.
                with open(fpath) as f:
                    code = f.read()
                code = code.replace(
                    'const DEFAULT_SERVER = "http://localhost:5000";',
                    'const DEFAULT_SERVER = %s;' % json.dumps(request.host_url.rstrip('/')))
                code = code.replace(
                    'const DEFAULT_WORLD = "";',
                    'const DEFAULT_WORLD = %s;' % json.dumps(DataReader.active_world() or ""))
                code = code.replace(
                    'const DEFAULT_KEY = "";',
                    'const DEFAULT_KEY = %s;' % json.dumps(auth.key()))
                zf.writestr(fname, code)
            elif fname == "manifest.json":
                # Point the content script at this server so the dashboard's
                # "Open game" button can talk to the extension, and put the
                # world in the name so multiple copies are distinguishable.
                with open(fpath) as f:
                    manifest = json.load(f)
                match = request.host_url.rstrip('/') + "/*"
                for cs in manifest.get("content_scripts", []):
                    if match not in cs["matches"]:
                        cs["matches"].append(match)
                world = DataReader.active_world()
                if world:
                    manifest["name"] += " (%s)" % world
                    manifest["action"]["default_title"] = \
                        "Open TribalWars %s with bot session" % world
                if flavour == "firefox":
                    # Firefox has no service worker in MV3; it runs the same
                    # file as an event page instead.
                    manifest["background"] = {"scripts": ["background.js"]}
                    # Without an id of its own Firefox refuses to load the
                    # folder at all, and a signed build needs a stable one.
                    manifest["browser_specific_settings"] = {
                        "gecko": {
                            "id": "twb-session-restore@%s" % (world or "local"),
                            "strict_min_version": "115.0",
                        }
                    }
                zf.writestr(fname, json.dumps(manifest, indent=2))
            else:
                zf.write(fpath, fname)
    buf.seek(0)
    return buf.read()


def _extension_response(flavour):
    blob = _build_extension_zip(flavour)
    if blob is None:
        return "Extension folder not found on server.", 404
    suffix = "-firefox" if flavour == "firefox" else ""
    zip_name = "twb-session-extension-%s%s.zip" % (
        DataReader.active_world() or "default", suffix)
    return Response(blob, content_type='application/zip',
                    headers={'Content-Disposition': 'attachment; filename="%s"' % zip_name})


@app.route('/app/tw-extension.zip', methods=['GET'])
def tw_extension_zip():
    return _extension_response("chrome")


@app.route('/app/tw-extension-firefox.zip', methods=['GET'])
def tw_extension_firefox_zip():
    return _extension_response("firefox")


@app.route('/app/tw-proxy', methods=['GET'])
@app.route('/app/tw-proxy/<path:subpath>', methods=['GET'])
def tw_proxy(subpath=''):
    import requests as _req
    import re
    from urllib.parse import urlparse

    session = DataReader.get_session()
    cookies = session.get("cookies") or {}
    endpoint = session.get("endpoint") or ""
    if not endpoint or endpoint == "None":
        return "No game endpoint configured. Run the bot first.", 503

    parsed = urlparse(endpoint)
    base = "%s://%s" % (parsed.scheme, parsed.netloc)

    if subpath:
        url = base + "/" + subpath
        qs = request.query_string.decode()
        if qs:
            url += "?" + qs
    else:
        url = endpoint

    config = DataReader.config_grab()
    ua = (config.get("bot") or {}).get("user_agent") or "Mozilla/5.0"

    try:
        tw_resp = _req.get(url, cookies=cookies,
                           headers={"User-Agent": ua,
                                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                                    "Accept-Language": "nl,en;q=0.5"},
                           allow_redirects=True, timeout=20)
    except Exception as e:
        return "Proxy request failed: %s" % str(e), 502

    # If TW redirected us off the game domain the session is invalid
    final_host = urlparse(tw_resp.url).hostname or ""
    if final_host != parsed.hostname:
        return render_template("tw_proxy_dead.html", redirect_url=tw_resp.url,
                               domain=parsed.hostname), 401

    ct = tw_resp.headers.get("Content-Type", "text/html")
    if "text/html" not in ct:
        return Response(tw_resp.content, content_type=ct)

    html = tw_resp.text

    # Strip ALL JavaScript, TW's JS detects the wrong hostname and redirects.
    # The overview HTML is fully server-rendered so this gives a clean read-only snapshot.
    html = re.sub(r'<script\b[^>]*>.*?</script>', '', html, flags=re.DOTALL | re.IGNORECASE)
    html = re.sub(r'<noscript\b[^>]*>.*?</noscript>', '', html, flags=re.DOTALL | re.IGNORECASE)

    # Point assets (CSS, images) directly at TW so they load without auth
    base_tag = '<base href="%s/">' % base

    banner = (
        '<div style="position:fixed;top:0;left:0;right:0;z-index:99999;'
        'background:#E07B2C;color:#fff;padding:7px 16px;font:600 13px/1 sans-serif;'
        'display:flex;align-items:center;gap:12px;box-shadow:0 2px 8px rgba(0,0,0,.5)">'
        '<span>&#128065; TWB read-only snapshot &mdash; JS disabled, navigation limited</span>'
        '<span style="margin-left:auto;display:flex;gap:12px">'
        '<a href="/app/tw-proxy" style="color:#fff;text-decoration:underline">Refresh</a>'
        '<a href="/" style="color:#fff;text-decoration:underline">Dashboard</a>'
        '</span></div><div style="padding-top:38px">'
    )

    html_lower = html.lower()
    head_idx = html_lower.find("<head>")
    if head_idx != -1:
        insert_at = head_idx + len("<head>")
        html = html[:insert_at] + "\n" + base_tag + "\n" + html[insert_at:]

    body_idx = html_lower.find("<body")
    if body_idx != -1:
        end = html.index(">", body_idx) + 1
        html = html[:end] + "\n" + banner + html[end:]
        html = html.replace("</body>", "</div></body>", 1)

    return Response(html, content_type="text/html; charset=utf-8")


def _bot_log_path(world):
    """Return the bot's live rotating log (cache/twb.log) for a world.

    This is the file setup_file_logging() writes via Python logging, so it stays
    current no matter how the bot was launched - tmux, start.sh, or the dashboard's
    own BotManager.start(). The old bot_<world>.log only captured stdout from a
    dashboard-initiated start, so it went stale (showing a days-old "last report")
    whenever the bot was started another way.
    """
    wd = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    key = os.path.basename(str(world).strip()) if world and str(world).strip() else ""
    if key:
        return os.path.join(wd, "worlds", key, "cache", "twb.log")
    return os.path.join(wd, "cache", "twb.log")


@app.route('/', methods=['GET'])
def get_home():
    data = sync()
    overview = OverviewBuilder.build(data)
    # Whoever is hit first comes first.
    overview["active_incoming"].sort(key=lambda v: min(
        [c["arrival"] for c in v["commands"] if c.get("arrival")] or [float("inf")]))
    return render_template('bot.html', data=data, overview=overview,
                           attention=overview_attention(data, overview),
                           groups=DataReader.groups_status(),
                           flags=DataReader.flags_status(), session=session_info())


def session_info():
    """What the pages may know about the session: never the cookie itself."""
    session = DataReader.get_session()
    endpoint = session.get("endpoint")
    return {"saved": bool(session.get("cookies")), "expired": DataReader.session_logged_out(),
            "pasted": DataReader.session_pasted(),
            "endpoint": endpoint if endpoint and endpoint != "None" else "",
            "portal_domain": DataReader.portal_domain(),
            "portal_saved": bool(DataReader.portal_cookies_get())}


def overview_attention(data, overview):
    """What on the Overview asks for the user: things to do, and villages to look at."""
    config = data.get("config") or {}
    attacked = {str(v["id"]) for v in overview["active_incoming"]}
    builds = settings.value_of(settings.SETTINGS["building.manage_buildings"], config)
    own = config.get("villages") or {}
    villages, full, idle = [], 0, 0
    for v in overview["villages"]:
        reasons = []
        if str(v["id"]) in attacked:
            reasons.append("under attack")
        if (v.get("storage_pct") or 0) >= 95:
            reasons.append("warehouse %d%% full" % v["storage_pct"])
            full += 1
        if builds and v.get("storage_max") and not v.get("queue_ingame") \
                and (own.get(str(v["id"])) or {}).get("building", True) is not False:
            reasons.append("builds nothing")
            idle += 1
        if reasons:
            villages.append({"id": v["id"], "name": v["name"], "location": v.get("location"),
                             "why": reasons, "attacked": str(v["id"]) in attacked})
    # The soonest attack first, then the villages with the most to look at.
    order = [str(v["id"]) for v in overview["active_incoming"]]
    villages.sort(key=lambda v: (order.index(str(v["id"])) if v["attacked"] else len(order),
                                 -len(v["why"])))
    todo = []

    def add(icon, title, text, url):
        todo.append({"icon": icon, "title": title, "text": text, "url": url})

    def many(n, word):
        return "%d %s%s" % (n, word, "" if n == 1 else "s")
    lost = [c for c in DataReader.schedule_grab() if c.get("status") in ("failed", "missed")]
    if lost:
        add("attack", many(len(lost), "planned command") + " did not go", "Missed or failed. The scheduler shows why",
            "/attacks#scheduler")
    stopped = [f for f in DataReader.playerfarm_grab() if f.get("status") == "stopped"]
    if stopped:
        add("farms", many(len(stopped), "player farm") + " stopped", "After a bad report, or the game refused the attack",
            "/farms#players")
    if full:
        balancing = settings.value_of(settings.SETTINGS["balancer.enabled"], config)
        add("warehouse", many(full, "warehouse") + " almost full",
            "Resource balancing is on" if balancing else "Resource balancing is off", "/balancer")
    if idle:
        add("building", many(idle, "village") + (" builds" if idle == 1 else " build") + " nothing",
            "The template is finished, or resources are short", "/villages")
    return {"todo": todo, "villages": villages[:10], "more": max(0, len(villages) - 10)}


@app.route('/session', methods=['GET'])
def session_page():
    return render_template('session.html', data=sync(), session=session_info())


@app.route('/settings', methods=['GET'])
def settings_home():
    return render_template('settings.html', data=sync(), has_password=auth.is_set(),
                           shortest=auth.SHORTEST)


def _local_path(wanted):
    """Where to go after logging in: only a page of this dashboard, and never an
    address that changes something."""
    wanted = wanted or "/"
    if (not wanted.startswith("/") or wanted.startswith("//") or "\\" in wanted
            or any(ord(c) < 33 for c in wanted)
            or wanted.startswith(("/app/", "/bot/")) and not wanted.startswith("/app/tw-open")):
        return "/"
    return wanted


def _how_long(seconds):
    minutes = -(-seconds // 60)
    return "a minute" if minutes <= 1 else "%d minutes" % minutes


def _check_password(typed):
    """None when it is right, otherwise what to tell. Counts the wrong ones."""
    if auth.load() is None:
        return "cache/dashboard.json cannot be read. See below how to start again."
    wait = guesses.wait(request.remote_addr)
    if wait:
        return "Too many wrong passwords. Try again in %s." % _how_long(wait)
    if auth.check(typed):
        guesses.right(request.remote_addr)
        return None
    guesses.wrong(request.remote_addr)
    return "That is not the password."


def _new_password_problem(new, again):
    if len(new) < auth.SHORTEST:
        return "Use at least %d characters." % auth.SHORTEST
    return None if new == again else "The two passwords are not the same."


@app.route('/login', methods=['GET', 'POST'])
def login():
    wanted = _local_path(request.values.get("next"))
    if not auth.is_set() or g.login_age is not None:
        return redirect(wanted)
    problem = None
    if request.method == "POST":
        problem = _check_password(request.form.get("password"))
        if not problem:
            return _stay_logged_in(redirect(wanted))
    return render_template('login.html', first=False, problem=problem, next=wanted), \
        403 if problem else 200


@app.route('/welcome', methods=['GET', 'POST'])
def welcome():
    """Asked once, on the first visit: a password, or no password."""
    if auth.answered():
        return redirect("/")
    problem = None
    if request.method == "POST":
        if request.form.get("open"):
            auth.keep_open()
            return redirect("/")
        new = request.form.get("password") or ""
        problem = _new_password_problem(new, request.form.get("again"))
        if not problem:
            try:
                auth.set_password(new)
                return _stay_logged_in(redirect("/"))
            except OSError:
                problem = "The password could not be saved. You can go on without one."
    return render_template('login.html', first=True, problem=problem, shortest=auth.SHORTEST), \
        400 if problem else 200


@app.route('/app/password', methods=['POST'])
def password_set():
    """Set, change or (with an empty new one) remove the password."""
    body = request.get_json(silent=True) or {}
    new = str(body.get("new") or "")
    problem = (_check_password(body.get("current")) if auth.is_set() else None) or (
        _new_password_problem(new, body.get("again")) if new or not body.get("remove") else None)
    if problem:
        raise BadSetting(problem)
    if new:
        auth.set_password(new)
        return _stay_logged_in(jsonify({"ok": True}))
    auth.set_password(None)
    auth.keep_open()
    return jsonify({"ok": True})


@app.route('/app/logout', methods=['POST'])
def logout():
    g.login_age = None
    answer = jsonify({"ok": True})
    answer.delete_cookie(auth.COOKIE)
    return answer


@app.route('/setup', methods=['GET'])
def setup_page():
    return redirect("/settings")


@app.route('/config', methods=['GET'])
def config_page():
    """The old page with every setting had a tab per section (/config#farms).
    A server never sees the part after the #, so a small page sends you on."""
    moved = {section: settings.BLOCKS[id]["page"] + ("#" + settings.BLOCKS[id]["pane"]
                                                     if settings.BLOCKS[id]["pane"] else "")
             for section, id in settings.HOME_OF.items()}
    return render_template('moved.html', moved=moved)


@app.route('/logs', methods=['GET'])
def get_logs():
    world = DataReader.active_world()
    return render_template('logs.html', data=sync(), world=world or 'default',
                           log_path=_bot_log_path(world))


@app.route('/bot/log', methods=['GET'])
def get_bot_log():
    """Return the last N lines of the bot's log file as JSON."""
    world = DataReader.active_world()
    path = _bot_log_path(world)
    n = max(1, min(request.args.get('n', 200, type=int), 500))
    if not os.path.exists(path):
        return jsonify({'lines': [], 'missing': True, 'path': path})
    try:
        with open(path, 'r', errors='replace') as fh:
            lines = list(collections.deque(fh, maxlen=n))
        return jsonify({'lines': [l.rstrip('\n') for l in lines], 'missing': False, 'path': path})
    except Exception as e:
        return jsonify({'lines': [], 'missing': True, 'error': str(e), 'path': path})


@app.route('/app/config/set', methods=['GET'])
def config_set():
    vid = request.args.get("village_id", None)
    if not vid:
        parameter = request.args.get("parameter")
        value = request.args.get("value", None)
        DataReader.config_set(parameter=parameter, value=value)
    else:
        param = request.args.get("parameter") or ""
        if param.startswith("village."):
            param = param.replace("village.", "")
        if not DataReader.village_config_set(village_id=vid, parameter=param,
                                             value=request.args.get("value", None)):
            raise BadSetting("village %s has no settings of its own yet" % vid)

    return jsonify(without_secrets(sync()))


def _is_local_host(host):
    return host in ("localhost", "127.0.0.1", "::1")


if len(sys.argv) > 1:
    # Pass a second argument to bind on all interfaces, e.g.:
    #   python server.py 5000 0.0.0.0
    # so the dashboard becomes reachable from other devices on your network.
    # Leave it off (host stays localhost) to keep it local-only.
    host = sys.argv[2] if len(sys.argv) > 2 else "localhost"
    debug = _is_local_host(host)
    if not debug and not auth.is_set():
        print("WARNING: the dashboard has no password, and everyone who can reach %s:%s "
              "can use it. You can set one on the Settings page." % (host, sys.argv[1]))
    app.run(host=host, port=sys.argv[1], debug=debug)
else:
    # Default no-arg run binds localhost only, so the debugger is safe here.
    app.run(debug=True)
