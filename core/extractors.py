"""
File used for data extraction
"""

import html
import json
import re
from datetime import datetime
from html import unescape as _unescape


# Precompiled regexes (patterns copied verbatim from the inline versions).
# Python's re module already caches compiled literals, so the win is small, but
# compiling once up front is cleaner and avoids the per-call cache lookup - it
# matters most for the patterns used inside the units_overview row loop.
_RE_VILLAGE_DATA = re.compile(r'var village = (.+);')
_RE_GAME_STATE = re.compile(r'TribalWars\.updateGameData\((.+?)\);')
_RE_BUILDING_DATA = re.compile(r'(?s)BuildingMain.buildings = (\{.+?\});')
_RE_QUESTS = re.compile(r'Quests.setQuestData\((\{.+?\})\);')
_RE_QUEST_REWARDS = re.compile(r'RewardSystem\.setRewards\(\s*(\[\{.+?\}\]),')
_RE_MAP_DATA = re.compile(r'(?s)TWMap.sectorPrefech = (\[(.+?)\]);')
_RE_SMITH_DATA = re.compile(r'(?s)BuildingSmith.techs = (\{.+?\});')
_RE_PREMIUM_DATA = re.compile(r'(?s)PremiumExchange.receiveData\((.+?)\);')
_RE_RECRUIT_DATA = re.compile(r'(?s)unit_managers.units = (\{.+?\});')
_RE_QUOTE_KEYS = re.compile(r'([\{\s,])(\w+)(:)')
_RE_UNITS_HOME = re.compile(r'<table id="units_home".*?</tr>(.*?)</tr>', re.DOTALL)
_RE_UNIT_ITEMS_HOME = re.compile(r'class=\'unit-item unit-item-(.*?)\'[^>]*>(\d+)</td>')
_RE_TOOLTIP = re.compile(r'\s*tooltip\s*')
_RE_BUILD_QUEUE = re.compile('(?s)<table id="build_queue"(.+?)</table>')
_RE_UNITS_TABLE = re.compile(r'(?s)<table id="units_table".*?</table>')
# One job in the HQ build queue. The row's class names the building the way the
# game does internally (buildorder_farm), which beats the translated label in
# the cell next to it; the id="buildorder_2" on queued rows is deliberately not
# matched, hence the class attribute anchor.
_RE_BUILD_ORDER = re.compile(r'class="[^"]*\bbuildorder_([a-z_]+)"')
_RE_BUILD_ENDTIME = re.compile(r'data-endtime="(\d+)"')
_RE_BUILD_DURATION = re.compile(r'<span>(\d+):(\d{2}):(\d{2})</span>')
_RE_NUMBER = re.compile(r'\d+')
_RE_COMMANDS_TABLE = re.compile(r'(?s)<table id="commands_table".*?</table>')
_RE_UNIT_HEADER = re.compile(r'unit-item-(\w+)|unit_(\w+)\b')
# A returning command carries return_*.webp icons instead of the attack ones.
# Its first cell names the village the troops are coming BACK from, so a return
# would otherwise read as an outgoing command aimed at that village.
_RE_RETURN_ICON = re.compile(r'return_\w+\.webp')
_RE_COORD_PAIR = re.compile(r'\((\d+)\|(\d+)\)')
# Present on the command overview whatever it lists (the type filter links and
# the group links all carry it), so it tells "no commands" apart from "this is
# not the page I asked for" - the caller must not read the second as the first.
_RE_COMMANDS_PAGE = re.compile(r'screen=overview_villages&(?:amp;)?mode=commands')
_RE_TR = re.compile(r'(?s)<tr.*?</tr>')
_RE_TD = re.compile(r'(?s)<td[^>]*>(.*?)</td>')
_RE_TAG = re.compile(r'<[^>]+>')
_RE_COORD = re.compile(r'\(\d+\|\d+\)')
_RE_NONDIGIT = re.compile(r'\D')
_RE_RECRUIT_QUEUE = re.compile(r'(?s)TrainOverview\.cancelOrder\((\d+)\)')
_RE_VILLAGE_IDS = re.compile(r'<span class="quickedit-vn" data-id="(\w+)"')
_RE_VILLAGE_ANCHOR = re.compile(r'(?s)<span class="village_anchor.+?</tr>')
_RE_UNITS_TOTAL = re.compile(r'(?s)class=\Wunit-item unit-item-([a-z]+)\W.+?(\d+)</td>')
# A single troop cell on an overview_villages units table. The unit is not named
# on the type=complete variant (only the header carries the icons), so the cell
# is matched on the class alone and mapped to a unit by column position.
_RE_UNIT_CELL = re.compile(
    r'''(?s)<t[dh][^>]*class=['"]unit-item[^'"]*['"][^>]*>\s*([\d.,]+)\s*</t[dh]>''')
_RE_PLACE_ENTRY_ALL = re.compile(r'units_entry_all_(\w+)[^>]*>\s*\(([\d.,]+)\)')
_RE_ATTACK_FORM = re.compile(r'(?s)<input.+?name="(.+?)".+?value="(.*?)"')
_RE_ATTACK_DURATION = re.compile(r'<span class="relative_time" data-duration="(\d+)"')
_RE_REPORT_TABLE = re.compile(r'(?s)class="report-link" data-id="(\d+)"')
# One row of the report list, and what report_rows() reads off it.
_RE_REPORT_ROW = re.compile(r'(?s)<tr class="[^"]*report-\d+[^"]*">.*?</tr>')
_RE_REPORT_ROW_ID = re.compile(r'class="report-link" data-id="(\d+)"')
_RE_REPORT_DOT = re.compile(r'graphic/dots/(\w+?)(?:@2x)?\.(?:png|webp)')
_RE_REPORT_HAUL = re.compile(r'graphic/max_loot/\d(?:@2x)?\.(?:png|webp)"\s+title="([^"]*)"')
_RE_REPORT_TITLE = re.compile(r'(?s)class="quickedit-label">(.*?)</span>')
_RE_REPORT_DATE = re.compile(r'<td class="nowrap">\s*(\d{2}\.\d{2}\.\d{2} \d{2}:\d{2})\s*</td>')
_RE_COORDS = re.compile(r'\((\d{1,3})\|(\d{1,3})\)')
_RE_REPORT_GROUP_SELECT = re.compile(r'(?s)<select name="group_id".+?</select>')
_RE_OPTION_VALUE = re.compile(r'<option value="(\d+)"')
_RE_FARM_ICON = re.compile(
    r'<a([^>]*class="farm_village_(\d+) farm_icon farm_icon_([a-d])[^"]*"[^>]*)>')
_RE_FORECAST = re.compile(r'data-units-forecast="([^"]*)"')
# The report an enabled C icon farms from: the game picks its own latest report
_RE_FARM_ICON_REPORT = re.compile(r'sendUnitsFromReport\(\s*this\s*,\s*\d+\s*,\s*(\d+)')
# The same page's template editor and the troop count its buttons are greyed
# out against: what each template sends, and what is home to send.
_RE_FARM_TEMPLATE_ID = re.compile(r'name="template\[(\d+)\]\[id\]"')
_RE_FARM_TEMPLATE_UNIT = re.compile(r'name="([a-z]+)\[(\d+)\]"[^>]*value="(\d+)"')
_RE_FARM_UNITS_HOME = re.compile(r'Accountmanager\.farm\.current_units\s*=\s*(\{.*?\});')
# The mass-scavenge screen inlines its state as bare JSON objects in a script
# tag. Matched without DOTALL on purpose: the game emits one object per line and
# the pattern is greedy, so letting it cross lines would swallow the whole tag.
_RE_SCRIPT_BLOCK = re.compile(r'(?s)<script[^>]*>(.*?)</script>')
# The production overview (overview_villages&mode=prod). Its cells are found by
# what they hold rather than by their column: the header is translated per
# world, and the leading notes column comes and goes.
_RE_PRODUCTION_TABLE = re.compile(r'(?s)<table id="production_table".*?</table>')
_RE_VILLAGE_LABEL = re.compile(r'class="quickedit-label" data-text="([^"]*)"')
_RE_RESOURCE_SPAN = re.compile(
    r'(?s)<span class="[^"]*\b(wood|stone|iron)\b[^"]*">(.*?)</span>\s*(?=<span class="[^"]*\b(?:wood|stone|iron)\b|</td>|$)')
_RE_RATIO = re.compile(r'^(\d+)\s*/\s*(\d+)$')
_RE_ATTACK_ICON = re.compile(r'command/attack[\w.]*\.(?:png|webp)')
_RE_INLINE_OBJECT = re.compile(r'\{.*:\{.*:.*\}\}')
# Units a rally-point command can carry, in the game's own order. Kept here (not
# imported from game.attack_scheduler) so the extractors stay free of game
# imports - this module is the bottom of the stack.
UNIT_KEYS = (
    "spear", "sword", "axe", "archer", "spy", "light", "marcher",
    "heavy", "ram", "catapult", "knight", "snob",
)


class Extractor:
    """
    Defines various regexes for data retrieval (precompiled at module level).
    """
    @staticmethod
    def village_data(res):
        """
        Detects village data on a page
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        grabber = _RE_VILLAGE_DATA.search(res)
        if grabber:
            data = grabber.group(1)
            return json.loads(data, strict=False)

    @staticmethod
    def game_state(res):
        """
        Detects the game state that is available on most pages

        A request that came back with nothing - a dead session, a captcha, a
        socket that gave up - arrives here as None, and reading .text off it
        used to raise straight through the caller and take the bot down. It is
        read as an empty page instead, so this returns None the same way it does
        for a page that simply has no game state in it, and the caller deals
        with "no data" rather than an exception. Every extractor in this file
        does the same, for the same reason.
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        grabber = _RE_GAME_STATE.search(res)
        if grabber:
            data = grabber.group(1)
            return json.loads(data, strict=False)

    @staticmethod
    def building_data(res):
        """
        Fetches building data from the main building
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        dre = _RE_BUILDING_DATA.search(res)
        if dre:
            return json.loads(dre.group(1), strict=False)

        return None

    @staticmethod
    def get_quests(res, skip=()):
        """
        Gets quest data on almost any page. ``skip`` holds quest ids the caller
        already tried to complete, so a quest the game keeps reporting as
        finished cannot be handed back over and over.
        """
        if res is None:
            return None
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        get_quests = _RE_QUESTS.search(res)
        if get_quests:
            result = json.loads(get_quests.group(1), strict=False)
            for quest in result:
                if quest in skip:
                    continue
                data = result[quest]
                if data['goals_completed'] == data['goals_total']:
                    return quest
        return None

    @staticmethod
    def get_quest_rewards(res):
        """
        Detects if there are rewards available for quests
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        get_rewards = _RE_QUEST_REWARDS.search(res)
        rewards = []
        if get_rewards:
            result = json.loads(get_rewards.group(1), strict=False)
            for reward in result:
                if reward['status'] == "unlocked":
                    rewards.append(reward)
        # Return all off them
        return rewards

    @staticmethod
    def map_data(res):
        """
        Detects other villages on the map page
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        data = _RE_MAP_DATA.search(res)
        if data:
            result = json.loads(data.group(1), strict=False)
            return result

    @staticmethod
    def smith_data(res):
        """
        Gets smith data
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        data = _RE_SMITH_DATA.search(res)
        if data:
            result = json.loads(data.group(1), strict=False)
            return result
        return None

    @staticmethod
    def premium_data(res):
        """
        Detects data on the premium exchange page
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        data = _RE_PREMIUM_DATA.search(res)
        if data:
            result = json.loads(data.group(1), strict=False)
            return result
        return None

    @staticmethod
    def recruit_data(res):
        """
        Fetches recruit data for the current building
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        data = _RE_RECRUIT_DATA.search(res)
        if data:
            raw = data.group(1)
            processed = _RE_QUOTE_KEYS.sub(r'\1"\2"\3', raw)
            result = json.loads(processed, strict=False)
            return result

    @staticmethod
    def units_in_village(res):
        """
        Detects all units in the village
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        matches = _RE_UNITS_HOME.search(res)
        # We get the start of the table and grab the 2nd row (Where "From this village" troops are located)
        if matches:
            table_content = matches.group(1)
            unit_matches = _RE_UNIT_ITEMS_HOME.findall(table_content)
            # Find all the tuples (name, quantity) under the class "unit-item unit-item-*troop_name*"
            units = [(_RE_TOOLTIP.sub('', unit_name), unit_quantity) for unit_name, unit_quantity in
                     unit_matches if int(unit_quantity) > 0]
            # Filter units with quantity = 0, also for the Paladin,
            # the name would be "knight tooltip", so we had to remove that.
            return units
        return []

    @staticmethod
    def units_in_place(res):
        """
        Available units on a rally point send form (screen=place): the (N)
        "select all" links next to each unit input. Returns {unit: int}.
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        return {
            unit: int(count.replace(".", "").replace(",", ""))
            for unit, count in _RE_PLACE_ENTRY_ALL.findall(res)
        }

    @staticmethod
    def active_building_queue(res):
        """
        Detects queued building entries
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        builder = _RE_BUILD_QUEUE.search(res)
        if not builder:
            return 0

        return builder.group(1).count('<a class="btn btn-cancel"')

    @staticmethod
    def units_overview(res):
        """
        Sum the per-unit troop counts across every village row of an
        overview_villages?mode=units table (e.g. type=moving "op pad", or
        type=away). Returns {unit: count}. Unit column order is read from the
        table header so worlds without archers/paladins parse correctly.
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        m = _RE_UNITS_TABLE.search(res)
        if not m:
            return {}
        table = m.group(0)
        units = []
        for a, b in _RE_UNIT_HEADER.findall(table):
            unit = a or b
            if unit not in units:
                units.append(unit)
        if not units:
            return {}
        out = {u: 0 for u in units}
        # Each data row: <td>village (x|y)</td><td>status</td> + one <td> per unit.
        for row in _RE_TR.findall(table):
            cells = _RE_TD.findall(row)
            if len(cells) < 2 + len(units):
                continue
            texts = [_RE_TAG.sub('', c).strip() for c in cells]
            if not _RE_COORD.search(texts[0] or ''):
                continue
            for i, unit in enumerate(units):
                digits = _RE_NONDIGIT.sub('', texts[2 + i] or '')
                if digits:
                    out[unit] += int(digits)
        return {u: c for u, c in out.items() if c}

    @staticmethod
    def troop_templates(res):
        """The player's rally-point troop templates, from a screen=place page.

        Returns {id: {"name", "units", "use_all"}} where "units" is expressed
        the way the scheduler wants it - a plain count, or "all" for the unit
        types the template marks as send-everything. Templates are per player,
        not per village, so one read covers the whole account.
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        anchor = res.find("TroopTemplates.current")
        if anchor == -1:
            return {}
        start = res.find("{", anchor)
        if start == -1:
            return {}
        try:
            # raw_decode walks the real JSON grammar, so a brace or quote inside
            # a template's help text cannot cut the object short.
            data, _end = json.JSONDecoder().raw_decode(res, start)
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}

        out = {}
        for template_id, template in data.items():
            if not isinstance(template, dict):
                continue
            use_all = [u for u in (template.get("use_all") or []) if u in UNIT_KEYS]
            units = {u: "all" for u in use_all}
            for unit in UNIT_KEYS:
                if unit in units:
                    continue
                try:
                    count = int(template.get(unit, 0) or 0)
                except (TypeError, ValueError):
                    continue
                if count > 0:
                    units[unit] = count
            out[str(template_id)] = {
                "name": template.get("name") or str(template_id),
                "units": units,
                "use_all": use_all,
            }
        return out

    @staticmethod
    def building_queue(res):
        """
        What the in-game HQ is actually building, from a screen=main page.

        Returns [{"building", "level", "duration", "ready_at"}] in queue order:
        the job under construction first, then the ones waiting behind it.
        "ready_at" is a unix timestamp (server clock) and is None when the page
        gave no anchor to count from; "duration" is seconds of build time.

        The building key comes off the row's buildorder_<key> class and the
        level off the trailing number in the name cell, so nothing here depends
        on the world's language.
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        table = _RE_BUILD_QUEUE.search(res)
        if not table:
            return []
        out = []
        running_ts = None
        for row in _RE_TR.findall(table.group(1)):
            name = _RE_BUILD_ORDER.search(row)
            if not name:
                continue  # header, or the progress-bar row under the first job
            cells = _RE_TD.findall(row)
            levels = _RE_NUMBER.findall(_RE_TAG.sub(' ', cells[0])) if cells else []
            duration = 0
            span = _RE_BUILD_DURATION.search(row)
            if span:
                hours, minutes, seconds = (int(p) for p in span.groups())
                duration = hours * 3600 + minutes * 60 + seconds
            # The job in progress carries its finish time; the ones behind it
            # only carry their own build time, so they finish one after another.
            endtime = _RE_BUILD_ENDTIME.search(row)
            if endtime:
                running_ts = int(endtime.group(1))
            elif running_ts is not None:
                running_ts += duration
            out.append({
                "building": name.group(1),
                "level": int(levels[-1]) if levels else None,
                "duration": duration,
                "ready_at": running_ts,
            })
        return out

    @staticmethod
    def units_overview_complete(res):
        """
        Per-village troop locations from overview_villages?mode=units&type=complete.

        That page is the only one that says where a village's units actually
        are: it renders five rows per village - own troops at home, everything
        standing in the village (including other villages' support), own troops
        stationed elsewhere, own troops in transit, and the game's own total.
        A single village page (screen=place&mode=units) cannot tell us this;
        it never lists the troops this village has parked in another village.

        Returns {village_id: {"own": {}, "in_village": {}, "elsewhere": {},
        "moving": {}}}, counts per unit. Units the world has but the village
        does not own are kept as zeroes: callers read the key set as "which
        units does this world have at all". The row labels are translated per
        world, so the rows are read positionally - the village name cell (a
        quickedit-vn span) marks the start of each group.

        NOTE "in_village" holds foreign support and so must never be summed
        across villages together with "elsewhere": every supporting unit shows
        up in both, once at its host and once at its owner.
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        m = _RE_UNITS_TABLE.search(res)
        if not m:
            return {}
        table = m.group(0)
        rows = _RE_TR.findall(table)
        if not rows:
            return {}
        units = []
        for a, b in _RE_UNIT_HEADER.findall(rows[0]):
            unit = a or b
            if unit not in units:
                units.append(unit)
        if not units:
            return {}

        order = ("own", "in_village", "elsewhere", "moving")
        out = {}
        current = None
        position = 0
        for row in rows[1:]:
            village = _RE_VILLAGE_IDS.search(row)
            if village:
                current = village.group(1)
                position = 0
            if current is None:
                continue
            if position >= len(order):
                continue  # the game's own "total" row - we recompute it instead
            counts = _RE_UNIT_CELL.findall(row)
            if len(counts) != len(units):
                continue
            out.setdefault(current, {k: {} for k in order})[order[position]] = {
                unit: int(_RE_NONDIGIT.sub('', counts[i]) or 0)
                for i, unit in enumerate(units)
            }
            position += 1
        return out

    @staticmethod
    def production_overview(res):
        """
        Every village's stock, from overview_villages?mode=prod.

        One request for the whole account, where reading the same numbers off
        each village's own page is one request per village. Returns
        {village_id: {"name", "location", "points", "resources", "storage_max",
        "merchants_free", "merchants_total", "pop_used", "pop_max",
        "under_attack"}}. "location" is None when the label carries no
        coordinates (the player can hide them), and a village whose row cannot
        be read whole is left out rather than returned half-filled: the caller
        falls back to visiting it.
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        m = _RE_PRODUCTION_TABLE.search(res)
        if not m:
            return {}
        out = {}
        for row in _RE_TR.findall(m.group(0)):
            village = _RE_VILLAGE_IDS.search(row)
            if not village:
                continue
            cells = _RE_TD.findall(row)
            stock_at = next((i for i, cell in enumerate(cells)
                             if _RE_RESOURCE_SPAN.search(cell)), None)
            # points | resources | storage | merchants | farm, in that order
            if stock_at is None or stock_at < 1 or len(cells) < stock_at + 4:
                continue
            resources = {
                kind: int(_RE_NONDIGIT.sub('', _RE_TAG.sub('', amount)) or 0)
                for kind, amount in _RE_RESOURCE_SPAN.findall(cells[stock_at])
            }
            merchants = _RE_RATIO.match(_RE_TAG.sub('', cells[stock_at + 2]).strip())
            farm = _RE_RATIO.match(_RE_TAG.sub('', cells[stock_at + 3]).strip())
            storage = _RE_NONDIGIT.sub('', _RE_TAG.sub('', cells[stock_at + 1]))
            if len(resources) != 3 or not merchants or not farm or not storage:
                continue
            label = _RE_VILLAGE_LABEL.search(row)
            coords = _RE_COORD_PAIR.search(_RE_TAG.sub('', cells[stock_at - 2])
                                           if stock_at >= 2 else '')
            out[village.group(1)] = {
                "name": _unescape(label.group(1)) if label else None,
                "location": [int(coords.group(1)), int(coords.group(2))] if coords else None,
                "points": int(_RE_NONDIGIT.sub('', _RE_TAG.sub('', cells[stock_at - 1])) or 0),
                "resources": resources,
                "storage_max": int(storage),
                "merchants_free": int(merchants.group(1)),
                "merchants_total": int(merchants.group(2)),
                "pop_used": int(farm.group(1)),
                "pop_max": int(farm.group(2)),
                "under_attack": bool(_RE_ATTACK_ICON.search(row)),
            }
        return out

    @staticmethod
    def outgoing_commands(res):
        """
        Our own commands in flight, from an overview_villages?mode=commands
        table. Returns [{"x", "y", "units": {unit: count}}], one entry per
        command, where x/y are the TARGET coordinates.

        Returns None - NOT an empty list - when the page could not be read at
        all (a session redirect, a captcha wall, markup that changed). Callers
        use this to decide whether troops are safe to send, and there "I could
        not look" must never be mistaken for "nothing is out there".

        Unit column order is read from the table header, so worlds without
        archers or paladins parse correctly. Returning troops are skipped: the
        first cell of a return names the village they are coming back from, so
        counting them would read a noble on its way home as one on its way out.

        NOTE the page paginates (25 rows by default) - request it with page=-1
        or this only ever sees the soonest arrivals.
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        on_page = bool(_RE_COMMANDS_PAGE.search(res))
        m = _RE_COMMANDS_TABLE.search(res)
        if not m:
            # The overview drops the table entirely when nothing is out.
            return [] if on_page else None
        table = m.group(0)
        units = []
        for a, b in _RE_UNIT_HEADER.findall(table):
            unit = a or b
            if unit and unit not in units:
                units.append(unit)
        if not units:
            return None
        commands = []
        # Each data row: <td>label + target (x|y)</td><td>source village</td>
        # <td>arrival</td> + one <td> per unit.
        for row in _RE_TR.findall(table):
            if _RE_RETURN_ICON.search(row):
                continue
            cells = _RE_TD.findall(row)
            if len(cells) < 3 + len(units):
                continue
            texts = [_RE_TAG.sub('', c).strip() for c in cells]
            target = _RE_COORD_PAIR.search(texts[0] or '')
            if not target:
                continue
            counts = {}
            for i, unit in enumerate(units):
                digits = _RE_NONDIGIT.sub('', texts[3 + i] or '')
                if digits and int(digits):
                    counts[unit] = int(digits)
            commands.append({
                "x": int(target.group(1)),
                "y": int(target.group(2)),
                "units": counts,
            })
        return commands

    @staticmethod
    def active_recruit_queue(res):
        """
        Detects active recruitment entries
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        builder = _RE_RECRUIT_QUEUE.findall(res)
        return builder

    @staticmethod
    def village_ids_from_overview(res):
        """
        Fetches villages from the overview page
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        villages = _RE_VILLAGE_IDS.findall(res)
        return list(set(villages))

    @staticmethod
    def units_in_total(res):
        """
        Gets total amount of units in a village
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        # hide units from other villages
        res = _RE_VILLAGE_ANCHOR.sub('', res)
        data = _RE_UNITS_TOTAL.findall(res)
        return data

    @staticmethod
    def attack_form(res):
        """
        Detects input fiels in the attack form
        ... because there are many :)
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        data = _RE_ATTACK_FORM.findall(res)
        return data

    @staticmethod
    def attack_duration(res):
        """
        Detects the duration of an attack
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        data = _RE_ATTACK_DURATION.search(res)
        if data:
            return int(data.group(1))
        return 0

    @staticmethod
    def report_table(res):
        """
        Fetches information from a report
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        data = _RE_REPORT_TABLE.findall(res)
        return data

    @staticmethod
    def report_rows(res):
        """
        What the report list shows per report, without opening it:
        {report_id: {"dot", "spy", "loot", "coords", "when"}}.

        "dot" is the result colour (green = no losses), "spy" whether a spy
        went along, "loot" the haul from the max-loot icon's tooltip as
        {"wood": "123", ...} (None when the row has no haul icon), "coords" the
        x|y pairs in the title (attacker first) and "when" the list's date as a
        unix timestamp (minute precision).
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        rows = {}
        for row in _RE_REPORT_ROW.findall(res):
            rid = _RE_REPORT_ROW_ID.search(row)
            if not rid:
                continue
            dot = _RE_REPORT_DOT.search(row)
            loot = None
            haul = _RE_REPORT_HAUL.search(row)
            if haul:
                tip = html.unescape(haul.group(1)).replace('<span class="grey">.</span>', "")
                loot = {k: v for k, v in re.findall(
                    r'icon header (wood|stone|iron)"[^>]*>\s*</span>\s*(\d+)', tip)}
            title = _RE_REPORT_TITLE.search(row)
            coords = _RE_COORDS.findall(title.group(1)) if title else []
            when = None
            date = _RE_REPORT_DATE.search(row)
            if date:
                try:
                    when = int(datetime.strptime(date.group(1), "%d.%m.%y %H:%M").timestamp())
                except ValueError:
                    when = None
            rows[rid.group(1)] = {
                "dot": dot.group(1) if dot else None,
                "spy": "command/spy." in row,
                "loot": loot,
                "coords": ["%s|%s" % c for c in coords],
                "when": when,
            }
        return rows

    @staticmethod
    def report_groups(res):
        """
        Report-folder ids from the group selector on the report screen.
        The main folder (group 0) is implicit and not listed as an option.
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        select = _RE_REPORT_GROUP_SELECT.search(res)
        if not select:
            return []
        return _RE_OPTION_VALUE.findall(select.group(0))

    @staticmethod
    def farm_assistant_icons(res):
        """
        Reads the per-target A/B/C/D Farm Assistant icons from the am_farm overview page.
        For each village id, returns whether each icon is disabled (greyed out in-game,
        e.g. not enough troops or the wall makes it a guaranteed loss) and, for the C
        ("from report") icon, the exact troop forecast the game itself calculated
        (data-units-forecast), since that troop count isn't something we choose ourselves.
        Returns {village_id: {"a": {...}, "b": {...}, "c": {...}}}, only for icons present.
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        result = {}
        for match in _RE_FARM_ICON.finditer(res):
            attrs, vid, kind = match.group(1), match.group(2), match.group(3)
            disabled = "farm_icon_disabled" in attrs
            forecast = None
            forecast_match = _RE_FORECAST.search(attrs)
            if forecast_match:
                raw = forecast_match.group(1).replace("&quot;", '"')
                forecast = json.loads(raw, strict=False)
            report = _RE_FARM_ICON_REPORT.search(attrs)
            result.setdefault(vid, {})[kind] = {
                "disabled": disabled,
                "forecast": forecast,
                "report_id": report.group(1) if report else None,
            }
        return result

    @staticmethod
    def farm_assistant_templates(res):
        """
        What each Farm Assistant template sends, from the editor on the am_farm
        page: {template id: {unit: count}}, units a template does not use left
        out. {} when the page carries no editor.
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        templates = {int(tid): {} for tid in _RE_FARM_TEMPLATE_ID.findall(res)}
        for unit, tid, count in _RE_FARM_TEMPLATE_UNIT.findall(res):
            if int(tid) in templates and int(count) > 0:
                templates[int(tid)][unit] = int(count)
        return templates

    @staticmethod
    def farm_assistant_units(res):
        """
        The troops the Farm Assistant counts as home in this village, {unit:
        count}, or None when the page does not say.
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        match = _RE_FARM_UNITS_HOME.search(res)
        if not match:
            return None
        try:
            return {unit: int(count) for unit, count in json.loads(match.group(1)).items()}
        except (ValueError, TypeError):
            return None

    @staticmethod
    def daily_bonus_data(res):
        """
        The DailyBonus.init cycle state from the daily-bonus screen: chests
        keyed by day (is_locked / is_collected / reward) plus
        reward_count_unlocked. None when the page carries no daily bonus.
        The init call has several arguments, so the first JSON object is
        parsed with raw_decode instead of a regex.
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        marker = res.find("DailyBonus.init(")
        if marker == -1:
            return None
        start = res.find("{", marker)
        if start == -1:
            return None
        try:
            data, _ = json.JSONDecoder().raw_decode(res[start:])
            return data
        except ValueError:
            return None

    @staticmethod
    def scavenge_mass_screen(res):
        """The ScavengeMassScreen payload from screen=place&mode=scavenge_mass.

        That page carries, in one request, everything a scavenge decision needs
        for up to 50 villages: troops at home, which options are unlocked, which
        already have a squad out, and the world's own duration constants. It is
        what makes an account-wide scavenge pass affordable - the per-village
        path costs two requests per village to learn the same things.

        Returns {"options": {1..4: {...}}, "villages": [{...}]} or None when the
        page could not be read (session redirect, world without the screen).
        Callers must treat None as "do not send": an empty village list would
        read as "nothing to scavenge with" and quietly skip the whole account.

        The page inlines several JSON blobs in one script tag. They are matched
        per line (the game emits one per line) and told apart by their shape
        rather than their position, because the surrounding blobs differ between
        worlds and a positional index silently picks up the wrong object.
        """
        if type(res) != str:
            res = getattr(res, "text", "") or ""
        block = None
        for script in _RE_SCRIPT_BLOCK.findall(res):
            if "ScavengeMassScreen" in script:
                block = script
                break
        if block is None:
            return None
        options, villages = None, None
        for blob in _RE_INLINE_OBJECT.findall(block):
            try:
                parsed = json.loads("[" + blob + "]")
            except ValueError:
                continue
            if not parsed or not isinstance(parsed[0], dict):
                continue
            first = parsed[0]
            # The options blob is a single dict keyed "1".."4"; the village blob
            # is a comma-separated run of village objects (hence the brackets).
            if options is None and "loot_factor" in (first.get("1") or {}):
                options = {int(k): v for k, v in first.items()}
            elif villages is None and "village_id" in first:
                villages = [v for v in parsed if isinstance(v, dict)
                            and "village_id" in v]
        if options is None or villages is None:
            return None
        return {"options": options, "villages": villages}
