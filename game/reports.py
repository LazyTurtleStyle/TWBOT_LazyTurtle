"""
Report management
"""
import json
import logging
import re
import time
from datetime import datetime

from core.extractors import Extractor
from core.filemanager import FileManager


class ReportManager:
    """
    Class to "efficiently" manage reports
    """
    wrapper = None
    village_id = None
    game_state = None
    logger = None
    last_reports = {}
    # Which cycle the folders were last read in, and when. The folders are
    # account-wide, so one read serves every village; reading them again per
    # village cost ~4 requests each, about a third of a village's whole run.
    # None (no cycle ever announced) keeps the old read-every-time behaviour
    # for callers that do not run the main loop.
    cycle = None
    read_in_cycle = None
    read_at = 0
    # But a cycle can take over an hour, and farming decides per farm from
    # these reports whether it is still safe - so a read older than this is
    # done again, or a farm that killed one village's troops would keep being
    # hit by its neighbours until the next cycle.
    MAX_AGE = 20 * 60
    # Green farm reports are recorded from the report list instead of being
    # opened one by one (farms.light_reports). A report that carries a spy is
    # still opened when the target's newest spy intel is older than this.
    light_reports = False
    light_intel_hours = 3
    _coord_ids = None

    def __init__(self, wrapper=None, village_id=None):
        """
        Creates the report manager
        """
        self.wrapper = wrapper
        self.village_id = village_id

    def has_resources_left(self, vid):
        """
        Checks if there are any resources left after farm
        Used by the farm manager script
        """
        possible_reports = []
        for repid in self.last_reports:
            entry = self.last_reports[repid]
            if vid == entry["dest"] and entry["extra"].get("when", None):
                possible_reports.append(entry)
        # self.logger.debug(f"Considered {len(possible_reports)} reports")
        if len(possible_reports) == 0:
            return False, {}

        def highest_when(attack):
            """
            Converts the date of an attack when resource gains were high
            """
            return datetime.fromtimestamp(int(attack["extra"]["when"]))

        entry = max(possible_reports, key=highest_when)
        self.logger.debug("This is the newest? %s", datetime.fromtimestamp(int(entry["extra"]["when"])))
        if entry["extra"].get("resources", None):
            return True, entry["extra"]["resources"]
        return False, {}

    def latest_for(self, vid, report_type=None):
        """
        Finds the most recent report for a village id, optionally restricted to a report type
        ("scout" or "attack"). "scout" matches any report carrying spy intel (resources/
        buildings) - not just pure scout (A) actions, but also B/C farms sent with a spy in
        the troop mix, since a surviving spy refreshes the exact same intel. Reports get
        labelled type="attack" rather than "scout" whenever they also contain combat results,
        so filtering on extra["resources"] instead of the type field is what actually catches
        those. Returns (report_id, extra_dict, age_seconds) or (None, None, None)
        """
        possible_reports = []
        for repid in self.last_reports:
            entry = self.last_reports[repid]
            if report_type == "scout":
                if "resources" not in entry.get("extra", {}):
                    continue
            elif report_type and entry.get("type") != report_type:
                continue
            if vid == entry["dest"] and entry["extra"].get("when", None):
                possible_reports.append((repid, entry))
        if len(possible_reports) == 0:
            return None, None, None

        def highest_when(item):
            return int(item[1]["extra"]["when"])

        report_id, entry = max(possible_reports, key=highest_when)
        age_seconds = int(time.time()) - int(entry["extra"]["when"])
        return report_id, entry["extra"], age_seconds

    def lost_scout_age(self, vid):
        """Seconds since the latest report on vid, when that report is a scout
        run in which every spy died - the village has defenders we cannot see.
        None otherwise. Such reports carry the loss only in units_losses, so
        safe_to_engage reads them as "no intel" and asks for another scout.
        """
        report_id, extra, age = self.latest_for(vid)
        if report_id is None or age is None:
            return None
        sent = {u: int(n) for u, n in (extra.get("units_sent") or {}).items() if int(n)}
        lost = {u: int(n) for u, n in (extra.get("units_losses") or {}).items() if int(n)}
        if sent and set(sent) == {"spy"} and lost.get("spy", 0) >= sent["spy"]:
            return age
        return None

    def safe_to_engage(self, vid):
        """
        Calculates if a village is safe to engage without custom interaction
        Just sending a 0 losses attack overrides this behaviour
        """
        for repid in self.last_reports:
            entry = self.last_reports[repid]
            if vid == entry["dest"]:
                if entry["type"] == "attack" and entry["losses"] == {}:
                    return 1
                # A fully repelled scout leaves no defender table in the
                # report, so defence_units is absent: no intel, not "safe"
                defence_units = entry["extra"].get("defence_units")
                if (
                        entry["type"] == "scout"
                        and entry["losses"] == {}
                        and defence_units is not None
                        and (
                        defence_units == {}
                        or defence_units
                        == entry["extra"].get("defence_losses")
                )
                ):
                    return 1

                if entry["losses"] != {}:
                    # Acceptable losses for attacks
                    print(f'Units sent: {entry["extra"].get("units_sent", {})}')
                    print(f'Units lost: {entry["losses"]}')

                for sent_type, amount in entry["extra"].get("units_sent", {}).items():
                    if sent_type in entry["losses"]:
                        if amount == entry["losses"][sent_type]:
                            return 0  # Lost all units!
                        elif entry["losses"][sent_type] <= 1:
                            # Allow to lose 1 unit (luck depended)
                            return 1  # Lost 'just' one unit

                if entry["losses"] != {}:
                    return 0  # Disengage if anything was lost!
        return -1

    @classmethod
    def new_cycle(cls):
        """Called by the main loop before its village loop: the next read()
        goes to the game again, the ones after it in the same cycle do not."""
        cls.cycle = (cls.cycle or 0) + 1

    def read(self, page=0, full_run=False):
        """
        Read reports from every report folder. In-game report filters can file
        new reports straight into a group, so only polling the main folder can
        silently miss everything (seen live 2026-07-09: all farm reports were
        auto-filed into "Rooftochten"/"Farm-assistent" and farming stalled).
        """
        if not self.logger:
            self.logger = logging.getLogger("Reports")

        # Reports are account-wide, so last_reports is deliberately a class
        # attribute: one cache read shared by every village. Assigning through
        # self here would bind an *instance* attribute that shadows it, and
        # since every village holds its own ReportManager for the life of the
        # process, each one would load - and keep - a private copy of the whole
        # report cache. That is ~80MB per village at 29k reports (seen live
        # 2026-08-03: 8 villages, ~800MB RSS and swapping on a 1GB box).
        if len(ReportManager.last_reports) == 0:
            self.logger.info("First run, re-reading cache entries")
            ReportManager.last_reports = ReportCache.cache_grab()
            self.logger.info("Got %d reports from cache", len(ReportManager.last_reports))

        if not full_run and ReportManager.cycle is not None \
                and ReportManager.read_in_cycle == ReportManager.cycle \
                and time.time() - ReportManager.read_at < ReportManager.MAX_AGE:
            return

        # The main folder's page carries the group selector, from which the
        # other folders are discovered.
        groups = self.read_group("0", page=page, full_run=full_run)
        if groups is None:
            # The main folder could not be fetched: leave the cycle unmarked
            # so the next village tries again.
            return
        ReportManager.read_in_cycle = ReportManager.cycle
        ReportManager.read_at = time.time()
        for group_id in groups:
            self.read_group(group_id, page=page, full_run=full_run)
        if groups:
            self.reset_group_view()

    def reset_group_view(self):
        """Leave the report screen on the main folder again.

        The game remembers the folder that was opened last and re-opens it the
        next time the report screen is loaded - in the player's own browser
        too, since that is the same account. Reading every folder therefore
        strands them on whichever one happened to be read last (in practice
        Farm-assistent) instead of "Alle". One request to put the selection
        back is cheaper than making the player re-pick it every session.
        """
        url = f"game.php?village={self.village_id}&screen=report&mode=all&group_id=0"
        if self.wrapper.get_url(url) is None:
            # Purely cosmetic, and the next cycle ends with another attempt.
            self.logger.debug("Could not switch the report view back to Alle")

    def read_group(self, group_id, page=0, full_run=False):
        """
        Read one report folder, recursing through its pages. Returns the other
        folder ids found in the page's group selector, or None when a page
        could not be fetched.
        """
        offset = page * 12
        url = f"game.php?village={self.village_id}&screen=report&mode=all&group_id={group_id}"
        if page > 0:
            url += f"&from={offset}"
        result = self.wrapper.get_url(url)
        # get_url() answers a failed request with None. Handing that to the
        # extractors raised AttributeError straight out of the run loop and killed
        # the process (seen live 2026-08-08); a dropped request just means no
        # reports this cycle, so bail and let the next cycle pick them up.
        if result is None:
            self.logger.warning(
                "Could not fetch report group %s page %d, skipping", group_id, page
            )
            return None
        self.game_state = Extractor.game_state(result)
        groups = [g for g in Extractor.report_groups(result) if g != group_id]
        new = 0

        ids = Extractor.report_table(result)
        rows = Extractor.report_rows(result) if self.light_reports else {}
        for report_id in ids:
            if report_id in self.last_reports:
                continue
            new += 1
            light = self.light_entry(report_id, rows.get(report_id))
            if light:
                self.last_reports[report_id] = light
                continue
            url = f"game.php?village={self.village_id}&screen=report&mode=all&group_id={group_id}&view={report_id}"
            data = self.wrapper.get_url(url)
            # Same as above: leave the report out of last_reports so a dropped
            # request is retried next cycle instead of being lost or fatal.
            if data is None:
                self.logger.warning("Could not fetch report %s, skipping", report_id)
                continue

            get_type = re.search(r'class="report_(\w+)', data.text)
            if get_type:
                report_type = get_type.group(1)
                if report_type == "ReportAttack":
                    self.attack_report(data.text, report_id)
                    continue

                else:
                    # Capture the report timestamp for every type (scavenging,
                    # trade, ...) so the dashboard can split them into last-24h
                    # vs total. Best-effort: leaves extra empty if not found.
                    # Only combat reports render the millisecond span after the
                    # clock; here the date is the whole "Verzonden" cell, so the
                    # match is anchored on the tag boundaries instead. The page's
                    # own server clock can't collide: it is split over two spans
                    # and uses a 4-digit, slash-separated date.
                    extra = {}
                    when_match = re.search(
                        r'>\s*(\d{2}\.\d{2}\.\d{2} \d{2}\:\d{2}\:\d{2})\s*<',
                        data.text)
                    if when_match:
                        try:
                            extra["when"] = int(datetime.strptime(
                                when_match.group(1), "%d.%m.%y %H:%M:%S").timestamp())
                        except ValueError:
                            pass
                    res = self.put(report_id, report_type=report_type, data=extra)
                    self.last_reports[report_id] = res
        if new == 12 or full_run and page < 20:
            page += 1
            self.logger.debug(
                "%d new reports where added, also checking page %d of group %s",
                new, page, group_id
            )
            return self.read_group(group_id, page, full_run=full_run)
        return groups

    @classmethod
    def coord_ids(cls):
        """Village id by "x|y" from the village cache, built once."""
        if cls._coord_ids is None:
            ids = {}
            try:
                names = FileManager.list_directory("cache/villages", ends_with=".json")
            except OSError:
                names = []
            for name in names:
                entry = FileManager.load_json_file(f"cache/villages/{name}") or {}
                loc = entry.get("location")
                if loc and entry.get("id") is not None:
                    ids["%s|%s" % (loc[0], loc[1])] = str(entry["id"])
            cls._coord_ids = ids
        return cls._coord_ids

    def light_entry(self, report_id, row):
        """Record a green farm report from its row in the report list, or None
        when it has to be opened after all.

        The list already shows what farming reads from such a report: the dot
        (green = nothing lost), the exact loot in the haul icon, and whether a
        spy went along. Only a farm target (one we have a farm entry for) hit
        without losses qualifies; anything else - losses, a player's village, a
        spy whose intel is due - is opened as before.
        """
        if not row or row.get("dot") != "green" or row.get("loot") is None:
            return None
        coords = row.get("coords") or []
        if len(coords) < 2:
            return None
        dest = self.coord_ids().get(coords[1])
        if not dest or not FileManager.load_json_file(f"cache/attacks/{dest}.json"):
            return None
        if row.get("spy"):
            _, _, age = self.latest_for(dest, report_type="scout")
            if age is None or age > self.light_intel_hours * 3600:
                return None
        extra = {"loot": row["loot"], "from_list": True}
        if row.get("when"):
            extra["when"] = row["when"]
        output = {"type": "attack", "origin": self.coord_ids().get(coords[0]),
                  "dest": dest, "losses": {}, "extra": extra}
        ReportCache.set_cache(report_id, output)
        self.logger.debug("Recorded green farm report %s from the list", report_id)
        return output

    def re_unit(self, inp):
        """
        No idea why I made this and what it does
        Guessing reading a line of units?
        """
        output = {}
        for row in inp:
            k, v = row
            if int(v) > 0:
                output[k] = int(v)
        return output

    def re_building(self, inp):
        """
        Read building levels from a report entry
        """
        output = {}
        for row in inp:
            k = row["id"]
            v = row["level"]
            if int(v) > 0:
                output[k] = int(v)
        return output

    def attack_report(self, report, report_id):
        """
        A report where we attacked a village
        """
        from_village = None
        from_player = None

        to_village = None
        to_player = None

        extra = {}

        losses = {}

        # Ondersteun zowel Nederlandse als Engelse rapportdatums.
        date_patterns = [
            (
                r'(\d{2}\.\d{2}\.\d{2} \d{2}:\d{2}:\d{2})<span class="small grey">',
                "%d.%m.%y %H:%M:%S",
            ),
            (
                r'\b([A-Za-z]{3,9}\s+\d{1,2},\s+\d{4}\s+\d{2}:\d{2}:\d{2})(?:\.\d+)?',
                "%b %d, %Y %H:%M:%S",
            ),
        ]

        for pattern, date_format in date_patterns:
            match = re.search(pattern, report)
            if not match:
                continue

            try:
                extra["when"] = int(
                    datetime.strptime(match.group(1), date_format).timestamp()
                )
                break
            except ValueError:
                continue

        attacker = re.search(r'(?s)(<table id="attack_info_att".+?</table>)', report)
        if attacker:
            attacker_data = re.search(
                r'data-player="(\d+)" data-id="(\d+)"', attacker.group(1)
            )
            if attacker_data:
                from_player = attacker_data.group(1)
                from_village = attacker_data.group(2)
                units = re.search(
                    r'(?s)<table id="attack_info_att_units"(.+?)</table>',
                    attacker.group(1),
                )
                if units:
                    sent_units = re.findall("(?s)<tr>(.+?)</tr>", units.group(1))
                    extra["units_sent"] = self.re_unit(
                        Extractor.units_in_total(sent_units[0])
                    )
                    if len(sent_units) == 2:
                        extra["units_losses"] = self.re_unit(
                            Extractor.units_in_total(sent_units[1])
                        )
                        if from_player == self.game_state["player"]["id"]:
                            losses = extra["units_losses"]

        defender = re.search(r'(?s)(<table id="attack_info_def".+?</table>)', report)
        if defender:
            defender_data = re.search(
                r'data-player="(\d+)" data-id="(\d+)"', defender.group(1)
            )
            if defender_data:
                to_player = defender_data.group(1)
                to_village = defender_data.group(2)
                units = re.search(
                    r'(?s)<table id="attack_info_def_units"(.+?)</table>',
                    defender.group(1),
                )
                if units:
                    def_units = re.findall("(?s)<tr>(.+?)</tr>", units.group(1))
                    extra["defence_units"] = self.re_unit(
                        Extractor.units_in_total(def_units[0])
                    )
                    if len(def_units) == 2:
                        extra["defence_losses"] = self.re_unit(
                            Extractor.units_in_total(def_units[1])
                        )
                        if to_player == self.game_state["player"]["id"]:
                            losses = extra["defence_losses"]
        results = re.search(r'(?s)(<table id="attack_results".+?</table>)', report)
        report = report.replace('<span class="grey">.</span>', "")
        if results:
            loot = {}
            for loot_entry in re.findall(
                    r'<span class="icon header (wood|stone|iron)".+?</span>(\d+)', report
            ):
                loot[loot_entry[0]] = loot_entry[1]
            extra["loot"] = loot
            self.logger.info("attack report %s -> %s", from_village, to_village)

        scout_results = re.search(
            r'(?s)(<table id="attack_spy_resources".+?</table>)', report
        )
        if scout_results:
            self.logger.info("scout report %s -> %s", from_village, to_village)
            scout_buildings = re.search(
                r'(?s)<input id="attack_spy_building_data" type="hidden" value="(.+?)"',
                report,
            )
            if scout_buildings:
                raw = scout_buildings.group(1).replace("&quot;", '"')
                extra["buildings"] = self.re_building(json.loads(raw))
            found_res = {}
            for loot_entry in re.findall(
                    r'<span class="icon header (wood|stone|iron)".+?</span>(\d+)', scout_results.group(1)
            ):
                found_res[loot_entry[0]] = loot_entry[1]
            extra["resources"] = found_res
            units_away = re.search(
                r'(?s)(<table id="attack_spy_away".+?</table>)', report
            )
            if units_away:
                data_away = self.re_unit(Extractor.units_in_total(units_away.group(1)))
                extra["units_away"] = data_away

        # Loyalty ("Toestemming") change - only present when a noble hit. The
        # noble-barb manager tracks the target's loyalty from this. The server
        # wraps the numbers in tags: "Gedaald van <b>100</b> naar <b>73</b>".
        loyalty = re.search(
            r'(?is)(?:toestemming|instemming|loyalty|zustimmung).{0,200}?'
            r'(?:van|from|von)(?:\s|<[^>]*>)*(\d+)(?:\s|<[^>]*>)*'
            r'(?:naar|to|auf)(?:\s|<[^>]*>)*(-?\d+)', report)
        if loyalty:
            extra["loyalty"] = [int(loyalty.group(1)), int(loyalty.group(2))]

        attack_type = "scout" if scout_results and not results else "attack"
        res = self.put(
            report_id, attack_type, from_village, to_village, data=extra, losses=losses
        )
        self.last_reports[report_id] = res
        return True

    def put(
            self,
            report_id,
            report_type,
            origin_village=None,
            dest_village=None,
            losses={},
            data={},
    ):
        """
        Creates a report file
        """
        output = {
            "type": report_type,
            "origin": origin_village,
            "dest": dest_village,
            "losses": losses,
            "extra": data,
        }
        ReportCache.set_cache(report_id, output)
        self.logger.info(
            "Processed %s report with id %s", report_type, str(report_id)
        )
        return output


class ReportCache:
    """
    File cache for local reports
    """
    @staticmethod
    def get_cache(report_id):
        """
        Reads a report entry
        """
        return FileManager.load_json_file(f"cache/reports/{report_id}.json")

    @staticmethod
    def set_cache(report_id, entry):
        """
        Creates a report entry
        """
        FileManager.save_json_file(entry, f"cache/reports/{report_id}.json")

    @staticmethod
    def cache_grab():
        """
        Reads all locally stored reports
        """
        output = {}

        for existing in FileManager.list_directory("cache/reports", ends_with=".json"):
            output[existing.replace(".json", "")] = FileManager.load_json_file(f"cache/reports/{existing}")
        return output
