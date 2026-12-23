"""
TWB - an open source Tribal Wars bot
"""
#
# This file is part of the TWB distribution (https://github.com/stefan2200/TWB).
# Copyright (c) 2024 Stefan2200
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, version 3.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
# General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.
#

import collections
import datetime
import difflib
import json
import logging
import os
import random
import sys
import signal
import threading
import time
import traceback
import coloredlogs
import requests

from core import ownership
from core.notification import Notification
from core.updater import check_update
from core.filemanager import FileManager
from core.instance_lock import InstanceLock
from core.output_cap import cap_redirected_output
from core.request import WebWrapper
from game.village import Village
from game.incomings import IncomingManager, groups_refresh_requested
from game.reports import ReportManager
from game import attack_scheduler
from game import csnipe
from game import snipe_wave
from game import dodge
from game import accountmanager
from game import dailybonus
from game import events
from game import flags
from game import lightpass
from game import markings
from game import minter
from game import recalls
from game import reportanalysis
from game import snipe
from game import travelcheck
from game.noblebarb import NobleBarbManager, escort_reservations
from game.massgather import MassGatherManager, settings as mass_settings
from game import premium_market
from game.playerfarm import PlayerFarmManager
from manager import VillageManager
from pages.overview import OverviewPage
from core.exceptions import UnsupportedPythonVersion
from core.extractors import Extractor
from core.server_clock import ServerClock

coloredlogs.install(
    level=logging.DEBUG if "-q" not in sys.argv else logging.INFO,
    fmt="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)


def setup_file_logging():
    """Persist the bot's output (and any crash) to a rotating log file in the
    active world's cache dir, so it survives the tmux pane / a shutdown.

    Must run after resolve_world_dir() so the path lands in worlds/<name>/cache/.
    """
    from logging.handlers import RotatingFileHandler
    try:
        # Idempotent: called again after adopting a world so the log follows the
        # new data dir instead of writing to two files at once.
        root_logger = logging.getLogger()
        for old in list(root_logger.handlers):
            if isinstance(old, RotatingFileHandler):
                root_logger.removeHandler(old)
                old.close()
        log_path = FileManager._resolve("cache/twb.log")
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        handler = RotatingFileHandler(
            log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter(
            "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"))
        logging.getLogger().addHandler(handler)

        # Uncaught exceptions go to stderr by default (lost with the pane); also
        # record them in the log so a crash always leaves a traceback on disk.
        def _log_uncaught(exc_type, exc, tb):
            if issubclass(exc_type, KeyboardInterrupt):
                sys.__excepthook__(exc_type, exc, tb)
                return
            logging.getLogger("twb").critical(
                "Uncaught exception - bot crashed", exc_info=(exc_type, exc, tb))
        sys.excepthook = _log_uncaught

        logging.getLogger("twb").info("Logging to %s (rotates at 2MB, keeps 3)", log_path)
    except Exception as exc:  # never let logging setup stop the bot
        logging.warning("Could not set up file logging: %s", exc)

logging.getLogger("requests").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)

os.chdir(os.path.dirname(os.path.realpath(__file__)))


# Line-buffer stdout so progress reaches the log as it is printed. A bot started
# from the dashboard has its stdout redirected to a file, where the default block
# buffering can sit on "waiting for ..." messages for minutes - long enough to
# look hung while it is patiently waiting for something the user has to do.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

# The --world name this process was started with (None = default/root world).
# Set by resolve_world_dir() before anything reads config or cache.
ACTIVE_WORLD = None

# A village has to be missing from this many complete overviews in a row before
# its own page is asked whether it is lost, and where a removed village's
# settings are kept.
LOST_AFTER_OVERVIEWS = 3
REMOVED_VILLAGES_FILE = "cache/removed_villages.json"

# A village, or the overview, failing this many cycles in a row is worth a message.
FAILING_ALERT_CYCLES = 3


def signal_handler(sig, frame):
    print('Exiting...')
    sys.exit(0)


signal.signal(signal.SIGINT, signal_handler)


class TWB:
    """
    Core class that manages activating times, sleeps, general web wrapper
    Also verifies, merges and updates the config file automatically
    """
    res = None
    wrapper = None
    should_run = True
    # When the villages that need no visit were last refreshed from the
    # overview pages (game/lightpass.py). 0 = not yet, so a start refreshes.
    light_refreshed_at = 0
    runs = 0
    # Set by main() on a bot that takes over from one that crashed.
    is_retry = False
    # When this process started. Stamped into the heartbeat so the dashboard can
    # tell "reports stopped coming in" apart from "the bot only just came back
    # up and nothing has had time to return yet" (see OverviewBuilder._farm_stall_state).
    started = int(time.time())
    # Set by get_overview when the overview comes back as a login page; the run
    # loop skips the cycle instead of treating every village as unavailable.
    session_logged_out = False
    # Set by get_overview when the overview did not load at all. That says
    # nothing about the session or the villages: the cycle is skipped, no more.
    overview_failed = False
    # One-shot: compare the host clock to the game server's time once per startup
    # and warn if they diverge (forced-peace windows + scheduled attacks are timed
    # against the host clock, so a skew silently offsets them).
    _clock_checked = False
    # Warn when the host clock differs from server time by more than this (seconds).
    CLOCK_SKEW_WARN_SECONDS = 300
    # A wall-clock gap is a timezone difference, so it is whole minutes wide and
    # invisible to the epoch check above; warn once past a minute.
    _wall_clock_warned = False
    CLOCK_WALL_WARN_SECONDS = 60
    # True after an overview came back logged-in but with zero parseable villages
    # (a parse failure, not an empty account). Used to notify once per transition.
    _village_parse_failed = False
    # Troop-movement data is dashboard-only and doesn't need per-cycle freshness.
    # Refresh it at most this often to avoid two extra full-page GETs every cycle
    # (cuts request volume and the bot-like request count).
    TROOP_MOVE_REFRESH_SECONDS = 300
    # Rally-point troop templates belong to the player, not the village, and
    # only change when the player edits one - but when they do, they want it in
    # the dashboard's picker now, not next cycle. Cheap enough to re-read hourly
    # (and the dashboard can expire this to pull an edit in straight away).
    TEMPLATE_REFRESH_SECONDS = 3600

    def __init__(self):
        # Mutable state must live on the instance: main() retries a crash with
        # a fresh TWB(), and class-level lists survive into it - the retry then
        # runs every village twice and the auto-renamer numbers the duplicates
        # (villages named 004+ instead of 001+).
        self.villages = []
        self.found_villages = []
        # {village_id: number of complete overviews in a row it was not on}
        self.missing_villages = {}
        # {village_id: number of its turns in a row that ended in an error}
        self.failed_cycles = {}
        # Number of cycles in a row in which the overview did not load.
        self.failed_overviews = 0
        # {village_id: {unit: count}} held back for the armed noble jobs this
        # cycle, see noble_escort_reserve().
        self.troop_reserve = {}
        # Held for the length of a noble-barb pass. The cycle calls it and so
        # does noble_runner's thread; two at once would each see the same
        # noble at home and each send it.
        self._noble_lock = threading.Lock()

    @staticmethod
    def internet_online():
        """
        Checks whether the bot has internet access
        """
        try:
            # Neutral connectivity probe; intentionally not the upstream repo.
            requests.get("https://www.google.com", timeout=(10, 60))
            return True
        except requests.RequestException:
            # Not only a timeout: a DNS failure or a refused connection is just
            # as offline, and must not take the bot down.
            return False

    def wait_while_offline(self, config):
        """Sleep one delay before the connection is checked again."""
        print("Internet seems to be down, waiting till its back online...")
        sleep = 0
        if self.is_active_hours(config=config):
            sleep = config["bot"]["active_delay"]
        else:
            if config["bot"]["inactive_still_active"]:
                sleep = config["bot"]["inactive_delay"]

        sleep += random.randint(20, 120)
        dtn = datetime.datetime.now()
        dt_next = dtn + datetime.timedelta(0, sleep)
        print(
            "Dead for %.2f minutes (next run at: %s)" % (sleep / 60, dt_next.time())
        )
        time.sleep(sleep)

    def manual_config(self):
        """
        Runs through manual steps of configuring the bot
        """
        logging.info(
            "Hello and welcome, it looks like you don't have a config file (yet)"
        )
        if not FileManager.path_exists("config.example.json"):
            logging.error(
                "Oh no, config.example.json and config.json do not exist. You broke something didn't you?"
            )
            return False
        logging.info(
            "Please enter the current (logged-in) URL of the world you are playing on (or q to exit)"
            "The URL should look something like this:\n"
            "https://nl01.tribalwars.nl/game.php?village=12345&screen=overview"
        )
        input_url = input("URL: ")
        if input_url.strip() == "q":
            return False
        server = input_url.split("://")[1].split("/")[0]
        game_endpoint = input_url.split("?")[0]
        sub_parts = server.split(".")[0]
        logging.info("Game endpoint: %s", game_endpoint)
        logging.info("World: %s", sub_parts.upper())
        check = input("Does this look correct? [nY]")
        if "y" in check.lower():
            browser_ua = input(
                "Enter your browser user agent "
                "(to lower detection rates). Just google what is my user agent> "
            )
            if browser_ua and len(browser_ua) < 10:
                logging.error(
                    "It should start with Chrome, Firefox or something. Please try again"
                )
                return self.manual_config()
            browser_ua = browser_ua.strip()
            disclaimer = """
            Read carefully: Please note the use of this bot can cause bans, kicks, annoyances and other stuff.
            I do my best to make the bot as undetectable as possible but most issues / bans are config related.
            Make sure you keep your bot sleeps at a reasonable numbers and please don't blame me if your account gets banned ;) 
            PS. make sure to regularly (1-2 per day) logout/login using the browser session and supply the new cookie string. 
            Using a single session for 24h straight will probably result in a ban
            """
            logging.info(disclaimer)
            final_check = input(
                "Do you understand this and still wish to continue, please type: yes and press enter> "
            )
            if "yes" not in final_check.lower():
                logging.info("Goodbye :)")
                sys.exit(0)

            template = FileManager.load_json_file("config.example.json", object_pairs_hook=collections.OrderedDict)
            if not template:
                logging.error("Unable to open config.example.json")
                return False
            template["server"]["endpoint"] = game_endpoint
            template["server"]["server"] = sub_parts.lower()
            template["bot"]["user_agent"] = browser_ua

            FileManager.save_json_file_atomic(template, "config.json")
            print("Deployed new configuration file")
            return True

        print("Make sure your url starts with https:// and contains the game.php? part")
        return self.manual_config()

    def config(self):
        """
        Fetches the config file
        Or the example one of it doesn't exist
        Also updates config file with template data in case of an update
        """
        template = FileManager.load_json_file("config.example.json")

        if not FileManager.path_exists("config.json"):
            # The console wizard is opt-in (twb.py --setup): its questions are
            # answered better by the dashboard's Add-world form, which also takes
            # the cookie - and a console truncates a pasted cookie. Waiting for
            # the dashboard also means a bot started before its world exists
            # adopts that world instead of walking the user through building a
            # second config for the same account, which is how two bots end up
            # on one account logging each other out (core/instance_lock.py).
            if "--setup" in sys.argv:
                if not self.manual_config():
                    print("No config file found. Exiting")
                    sys.exit(1)
            elif not wait_for_world_setup():
                sys.exit(1)
            return self.config()

        config = FileManager.load_json_file("config.json", object_pairs_hook=collections.OrderedDict)

        if template and config["build"]["version"] != template["build"]["version"]:
            print(
                "Outdated config file found, merging (old copy saved as config.bak)\n"
                "Remove config.example.json to disable this behavior"
            )

            def merge(current):
                FileManager.copy_file("config.json", "config.bak")
                merged = self.merge_configs(current, template)
                current.clear()
                current.update(merged)

            config = FileManager.update_json_file("config.json", merge)

            print("Deployed new configuration file")

        return config

    @staticmethod
    def merge_configs(old_config, new_config):
        """
        Merges sections of two config files, always ensuring the last version
        """
        to_ignore = ["villages", "build"]
        for section in old_config:
            if section not in to_ignore:
                for entry in old_config.get(section, {}):
                    if entry in new_config.get(section, {}):
                        new_config[section][entry] = old_config[section][entry]
        villages = collections.OrderedDict()
        for v in old_config["villages"]:
            nc = new_config["village_template"]
            vdata = old_config["villages"][v]
            for entry in nc:
                if entry not in vdata:
                    vdata[entry] = nc[entry]
            villages[v] = vdata
        new_config["villages"] = villages
        return new_config

    def get_overview(self, config):
        """
        Gets the overview page to automatically detect world options and owned villages
        """
        overview_page = OverviewPage(self.wrapper)
        self.overview_failed = overview_page.result_get is None
        if self.overview_failed:
            return overview_page, config
        logged_in = bool(Extractor.game_state(overview_page.result_get))
        if not logged_in:
            # The session/cookie expired: the overview is a login page with no
            # villages. Try a non-blocking re-auth from cache/cookies.txt (picks up
            # a freshly dropped cookie automatically), then re-fetch once.
            if self.wrapper.reauth():
                overview_page = OverviewPage(self.wrapper)
                self.overview_failed = overview_page.result_get is None
                if self.overview_failed:
                    return overview_page, config
                logged_in = bool(Extractor.game_state(overview_page.result_get))

        was_logged_out = self.session_logged_out
        self.session_logged_out = not logged_in

        if not logged_in:
            # Do NOT wipe found_villages here: the villages are not gone, the bot is
            # just logged out. Keeping the previous list (and the session_logged_out
            # flag) stops the false "village is not available anymore" and lets the
            # run loop skip the cycle instead of acting on a dead session.
            print(
                "Overview could not be read: the session looks logged out (cookie "
                "expired). Villages are NOT lost - refresh the cookie "
                "(cache/cookies.txt)."
            )
            if not was_logged_out:  # notify once per logout, not every cycle
                Notification.send(
                    "TWB: main bot session is logged out (cookie expired). "
                    "Villages are not lost; refresh the cookie to resume.",
                    category="session",
                )
            return overview_page, config

        if was_logged_out:
            print("Session restored - resuming normal operation")

        self.check_server_clock(overview_page)

        # Prefer the already-parsed villages_data (BS4-based, position-stable).
        # Fall back to the regex extractor if the table parse returned nothing.
        if overview_page.villages_data:
            parsed = list(overview_page.villages_data.keys())
        else:
            parsed = Extractor.village_ids_from_overview(overview_page.result_get.text)

        if parsed:
            if self._village_parse_failed:
                print("Overview parsing recovered - villages read again")
                self._village_parse_failed = False
            self.found_villages = parsed
        else:
            # Logged in (valid game state) but not a single village parsed. A
            # logged-in player always owns at least one village, so this is a
            # parse failure (e.g. the overview markup changed), not an empty
            # account. Overwriting found_villages with [] would make the run loop
            # skip every village as "not available anymore" while the bot looks
            # healthy. Keep the previous list and warn; retry next cycle. The
            # per-village run re-fetches each village's own page independently, so
            # continuing to manage the known villages is safe.
            was_failed = self._village_parse_failed
            self._village_parse_failed = True
            logging.getLogger("twb").warning(
                "Overview parsed zero villages while logged in - treating as a "
                "parse failure and keeping the previous %d village(s). The "
                "overview page markup may have changed.", len(self.found_villages)
            )
            if not was_failed:
                Notification.send(
                    "TWB: could not read any villages from the overview while "
                    "logged in (possible page change). Keeping the known village "
                    "list and retrying; villages are NOT lost.",
                    category="village",
                )
            # found_villages is intentionally left unchanged; skip prune below too.
            return overview_page, config
        if config["bot"].get("add_new_villages", False):
            for found_vid in self.found_villages:
                if found_vid not in config["villages"]:
                    print(
                        f"Village {found_vid} was found but no config entry was found. Adding automatically"
                    )
                    config = self.add_village(village_id=found_vid)

        # Forget villages that are no longer owned (conquered/nobled) so their
        # stale state stops surfacing on the dashboard. Not from an overview with
        # a row that could not be read: that village is missing, not lost.
        if overview_page.complete:
            ownership.update(config["villages"], self.found_villages)
            config = self.prune_lost_villages(config)

        # Cache account-wide "op pad" (moving) troops so the dashboard can split
        # away troops into support (in other villages) vs in transit.
        self.update_troop_movements()
        self.update_troop_templates()

        return overview_page, config

    def check_server_clock(self, overview_page):
        """Track the game server's clock, and warn once if the host disagrees.

        Two separate disagreements matter here, and they need different sources:

        * The host clock has drifted in absolute terms. Epoch timestamps differ,
          so scheduled attacks (which wait on `time.time()`) launch off-target.
          `time_generated` in the page game data catches this.
        * The host runs in another timezone. Epoch timestamps are then *identical*
          and this check sees nothing wrong, but every wall-clock window a player
          writes (forced peace, arrival times) means a different instant to us
          than it did to them. Only the server's own displayed clock catches it,
          which is what ServerClock samples below.
        """
        # Sampled every cycle, not once: it is how forced-peace windows are
        # anchored, and the offset moves when either side enters/leaves DST.
        wall_offset = ServerClock.sample(overview_page.result_get.text)
        if wall_offset is not None and not self._wall_clock_warned \
                and abs(wall_offset) >= self.CLOCK_WALL_WARN_SECONDS:
            self._wall_clock_warned = True
            msg = (
                "Host wall clock is %.1f hours off the game server (server reads "
                "%s). Forced-peace windows are anchored to the server's clock, so "
                "they stay correct, but times you type into the dashboard are read "
                "in your browser's timezone - set the host and browser to the "
                "world's timezone to keep them the same."
                % (wall_offset / 3600.0, ServerClock.now().strftime("%H:%M"))
            )
            logging.getLogger("twb").warning(msg)
            Notification.send("TWB: " + msg, category="village")

        if self._clock_checked:
            return
        game_data = Extractor.game_state(overview_page.result_get)
        generated = (game_data or {}).get("time_generated")
        if not generated:
            return  # no server timestamp on this page; try again next cycle
        self._clock_checked = True
        try:
            server_ts = float(generated) / 1000.0
        except (TypeError, ValueError):
            return
        skew = time.time() - server_ts
        if abs(skew) > self.CLOCK_SKEW_WARN_SECONDS:
            msg = (
                "Host clock differs from the game server by %d seconds (%.1f min). "
                "Forced-peace windows and scheduled attacks are timed against the "
                "host clock and will be offset by this amount - set the host's "
                "timezone/clock to match the server." % (int(skew), skew / 60.0)
            )
            logging.getLogger("twb").warning(msg)
            Notification.send("TWB: " + msg, category="village")
        else:
            logging.getLogger("twb").info(
                "Host clock is within %ds of server time (skew %ds)",
                self.CLOCK_SKEW_WARN_SECONDS, int(skew)
            )

    def update_troop_movements(self):
        """Cache troop locations the per-village snapshot cannot tell apart:
        'op pad' (moving / in transit) and 'elders' (support stationed in other
        villages). Read straight from the game so the dashboard never has to
        derive support from mismatched snapshots.

        The type=complete overview carries all of it in one page, per village,
        so that is what we ask for; the older per-type pages are only a fallback
        for when that table cannot be parsed."""
        if not self.found_villages:
            return
        # Skip the extra GET while the cached split is still fresh; the
        # dashboard tolerates slightly stale movement data.
        existing = FileManager.load_json_file("cache/troops_moving.json")
        if existing and int(time.time()) - int(existing.get("when", 0) or 0) < self.TROOP_MOVE_REFRESH_SECONDS:
            return
        vid = self.found_villages[0]
        base = f"game.php?village={vid}&screen=overview_villages&mode=units&type="
        try:
            # page=-1 keeps every village on one page once the account outgrows
            # the overview's default page size.
            page = self.wrapper.get_url(base + "complete&page=-1")
            by_village = Extractor.units_overview_complete(page) if page else {}
            if by_village:
                def total(key):
                    out = {}
                    for village in by_village.values():
                        for unit, count in (village.get(key) or {}).items():
                            out[unit] = out.get(unit, 0) + count
                    return out

                stamp = int(time.time())
                FileManager.save_json_file({
                    "moving": total("moving"),
                    "support": total("elsewhere"),
                    "home": total("own"),
                    "by_village": by_village,
                    "when": stamp,
                    # When the by_village breakdown was last read for real, so a
                    # later partial write cannot pass stale detail off as fresh.
                    "complete_when": stamp,
                    "partial": False,
                }, "cache/troops_moving.json")
                return
            mv = self.wrapper.get_url(base + "moving")
            sup = self.wrapper.get_url(base + "away")
            # Never clobber a good reading with a partial one. The per-type
            # pages carry no per-village breakdown and no "home" figure, so
            # writing them alone would strip both - and every consumer that
            # asks "where do this village's troops stand" would silently fall
            # back to the per-village snapshot, which only knows what is
            # standing at home. Carry the last complete reading forward and
            # mark the write partial instead.
            payload = {
                "moving": Extractor.units_overview(mv) if mv else {},
                "support": Extractor.units_overview(sup) if sup else {},
                "when": int(time.time()),
                "partial": True,
            }
            if existing:
                for key in ("by_village", "home"):
                    if existing.get(key):
                        payload[key] = existing[key]
                payload["complete_when"] = existing.get("complete_when", existing.get("when"))
            FileManager.save_json_file(payload, "cache/troops_moving.json")
        except Exception as exc:
            # Non-critical: the dashboard falls back to lumped "away". Still log
            # at debug so a persistent parse/markup regression is visible.
            logging.getLogger("twb").debug("update_troop_movements failed: %s", exc)

    def update_troop_templates(self):
        """Cache the player's rally-point troop templates for the dashboard.

        They are what the player already set up in-game ("OFF", "Fake", ...),
        so the Attack tab can offer them instead of asking for the same unit
        list to be typed again. Templates are account-wide and rarely edited,
        hence the long refresh."""
        if not self.found_villages:
            return
        existing = FileManager.load_json_file("cache/troop_templates.json")
        if existing and int(time.time()) - int(existing.get("when", 0) or 0) < self.TEMPLATE_REFRESH_SECONDS:
            return
        vid = self.found_villages[0]
        try:
            page = self.wrapper.get_url(
                f"game.php?village={vid}&screen=place&target_type=coord")
            templates = Extractor.troop_templates(page) if page else {}
            if templates:
                FileManager.save_json_file(
                    {"templates": templates, "when": int(time.time())},
                    "cache/troop_templates.json")
        except Exception as exc:
            # Cosmetic feature: the dashboard just offers no templates.
            logging.getLogger("twb").debug("update_troop_templates failed: %s", exc)

    def add_village(self, village_id, template=None):
        """
        Adds a new village and sets the default template data
        """
        original = self.config()

        if not template and "village_template" not in original:
            print(f"Village entry {village_id} could not be added to the config file!")
            return

        def add(current):
            FileManager.copy_file("config.json", "config.bak")
            current["villages"].setdefault(
                village_id, template if template else current["village_template"])

        config = FileManager.update_json_file("config.json", add)
        print("Deployed new configuration file")
        return config

    def report_failing_overview(self):
        """Send one message when the overview did not load for
        FAILING_ALERT_CYCLES cycles in a row: no village gets a turn then."""
        self.failed_overviews = self.failed_overviews + 1 if self.overview_failed else 0
        if self.failed_overviews == FAILING_ALERT_CYCLES:
            Notification.send(
                "TWB: the overview could not be loaded %d cycles in a row, so no "
                "village gets a turn. The bot keeps trying; the log has the "
                "details." % FAILING_ALERT_CYCLES, category="crash")

    def report_failing_villages(self, errors):
        """Send one message about the villages that now failed
        FAILING_ALERT_CYCLES turns in a row - together, and once per streak.

        `errors` is {village_id: reason} for this cycle. A village that was not
        opened is not in it, and keeps the count it had.
        """
        for vid in errors:
            self.failed_cycles[vid] = self.failed_cycles.get(vid, 0) + 1
        telling = ["village %s (%s)" % (vid, reason[:200])
                   for vid, reason in errors.items()
                   if self.failed_cycles[vid] == FAILING_ALERT_CYCLES]
        if telling:
            Notification.send(
                "TWB: failed %d cycles in a row and is being skipped: %s. The bot "
                "keeps trying every cycle; the log has the details." % (
                    FAILING_ALERT_CYCLES, ", ".join(telling)), category="crash")

    def village_is_lost(self, village_id):
        """True only when the game itself shows the village is no longer ours.

        Asked for a village of somebody else the game gives no error: it opens
        one of the player's own villages instead. So a logged-in page for a
        different village, one that is on the overview, is the proof. Anything
        else - no answer, a login page, an unreadable one - proves nothing.
        """
        res = self.wrapper.get_url(
            "game.php?village=%s&screen=overview" % village_id)
        try:
            shown = str(Extractor.game_state(res)["village"]["id"])
        except (TypeError, KeyError, ValueError):
            return False
        if shown == str(village_id):
            # Ours after all, so the overview is what is wrong: start over.
            self.missing_villages.pop(village_id, None)
            return False
        return shown in self.found_villages

    @staticmethod
    def keep_removed_village(village_id, entry):
        """Store a removed village's settings where nothing overwrites them.

        config.bak is replaced by the next change to the config; this list only
        grows, so a village that is retaken can get its old settings back.
        """
        kept = FileManager.load_json_file(REMOVED_VILLAGES_FILE) or []
        kept.append({"village_id": str(village_id),
                     "removed_at": int(time.time()), "config": entry})
        FileManager.save_json_file_atomic(kept, REMOVED_VILLAGES_FILE)

    def prune_lost_villages(self, config):
        """Forget villages that are no longer owned (conquered / nobled).

        Only called for a complete overview, and then only removes a village
        that was missing from LOST_AFTER_OVERVIEWS of those in a row and whose
        own page confirms it (village_is_lost). When in doubt it stays: a
        village kept too long costs nothing, a wrongly removed one its settings.

        For each lost village it drops the config entry (kept in
        REMOVED_VILLAGES_FILE), deletes the cached state (so the dashboard stops
        showing the village, its troops and resources) and stops managing it.
        config.json is backed up to config.bak first.
        """
        if not self.found_villages:
            return config
        # Rebuilt from the villages missing right now, so one that is back on
        # the overview starts counting from zero again.
        self.missing_villages = {
            vid: self.missing_villages.get(vid, 0) + 1
            for vid in config.get("villages", {})
            if vid not in self.found_villages}
        lost = [vid for vid, count in list(self.missing_villages.items())
                if count >= LOST_AFTER_OVERVIEWS and self.village_is_lost(vid)]
        if not lost:
            return config
        removed = []

        def remove(current):
            for vid in lost:
                if vid not in current["villages"]:
                    continue
                try:
                    self.keep_removed_village(vid, current["villages"][vid])
                except Exception as exc:
                    logging.getLogger("twb").warning(
                        "Village %s is lost, but its settings could not be stored "
                        "in %s - not removing it: %s", vid, REMOVED_VILLAGES_FILE,
                        str(exc) or type(exc).__name__)
                    continue
                if not removed:
                    FileManager.copy_file("config.json", "config.bak")
                del current["villages"][vid]
                removed.append(vid)

        config = FileManager.update_json_file("config.json", remove)
        for vid in removed:
            print("Village %s is no longer owned (conquered/nobled) - removing it" % vid)
            Notification.send(
                "TWB: village %s was lost (conquered/nobled). Removing it from the bot." % vid,
                category="village")
            self.missing_villages.pop(vid, None)
            FileManager.remove_file("cache/managed/%s.json" % vid)
            # Drop it from the in-memory managed list so the run loop stops touching it.
            self.villages = [v for v in self.villages if str(v.village_id) != str(vid)]
        if removed:
            print("Deployed new configuration file (removed %d lost village(s))" % len(removed))
        return config

    @staticmethod
    def get_world_options(overview_page: OverviewPage, config):
        """
        Detects world options like flags and knight enabled from the overview page
        """

        def check_and_set(option_key, setting, check_string=None):
            nonlocal changed
            if world_config[option_key] is None:
                world_config[option_key] = setting
                if check_string:
                    world_config[option_key] = check_string in overview_page.result_get.text

                changed = True

        changed = False
        world_settings = overview_page.world_settings
        world_config = config["world"]

        check_and_set("flags_enabled", world_settings.flags)
        check_and_set("knight_enabled", world_settings.knight)
        check_and_set("boosters_enabled", world_settings.boosters)
        check_and_set("quests_enabled", world_settings.quests, "Quests.setQuestData")

        return changed, config

    def save_world_options(self, detected):
        """Save the detected world options, only where none is set yet - the
        user may have filled one in since the config was read."""
        def fill(current):
            world = current.setdefault("world", {})
            for key, value in detected.items():
                if world.get(key) is None:
                    world[key] = value
            self.merge_configs(current, current)

        return FileManager.update_json_file("config.json", fill)

    @staticmethod
    def active_hours_bounds(config):
        """The active window as (start, end) minutes past midnight.

        Split out because more than "are we awake right now" needs it: mass
        scavenging times its overnight run to end when the bot wakes up, and
        deriving that from a second copy of this parser is how the two drift
        apart. Bounds may be whole hours ("6-23") or HH:MM ("5-23:30").
        """

        def to_minutes(bound, is_end):
            if ":" in bound:
                hour, minute = bound.split(":")
                return int(hour) * 60 + int(minute)
            # A whole-hour end bound is inclusive ("6-23" is active
            # 06:00-23:59, matching how a user reads "6 to 23").
            return int(bound) * 60 + (59 if is_end else 0)

        raw_start, raw_end = config["bot"]["active_hours"].split("-")
        return (to_minutes(raw_start.strip(), is_end=False),
                to_minutes(raw_end.strip(), is_end=True))

    @staticmethod
    def is_active_hours(config):
        """
        Checks if the bot is within active hours
        Allows the bot to run more productive during an active session and ensure stealth at night
        Bounds may be whole hours ("6-23") or HH:MM ("5-23:30").
        """
        start, end = TWB.active_hours_bounds(config)
        now = time.localtime()
        now_m = now.tm_hour * 60 + now.tm_min
        if start <= end:
            return start <= now_m <= end
        # Overnight window that wraps past midnight (e.g. "22-6"): active from
        # the start bound through the end bound inclusive.
        return now_m >= start or now_m <= end

    def in_quiet_hours(self, config=None):
        """True while the account is meant to look asleep.

        One definition for the two places that need it: the main loop, which
        decides whether to sleep the cycle away, and the captcha wait, which
        decides how often to re-check a blocked page (core/request.py's
        _captcha_poll_interval).

        The main loop passes its cycle config. The captcha wait passes nothing
        and gets a fresh read, because it may have been blocked for hours and an
        active_hours edit made in the dashboard meanwhile should count.
        """
        if config is None:
            config = self.config()
        if config["bot"].get("inactive_still_active", False):
            return False
        return not self.is_active_hours(config=config)

    def _make_poller_wrapper(self, config):
        """A separate, GET-only web session for the incoming-attack poller.

        It runs in its own thread, so it gets its own WebWrapper (and requests
        session) to avoid racing the main loop's per-request state. Cookies are
        reloaded from the cached session each cycle, so a refreshed login is
        picked up without restarting the bot.
        """
        poller = WebWrapper(
            config["server"]["endpoint"],
            server=config["server"]["server"],
            endpoint=config["server"]["endpoint"],
        )
        poller.block_on_captcha = False  # never input() from a background thread
        if config["bot"].get("user_agent"):
            poller.headers["user-agent"] = config["bot"]["user_agent"]
        return poller

    def poll_wait(self, seconds, woke_for=None):
        """Sleep out the gap between two incoming polls, cut short by the
        dashboard's Refresh groups button.

        The poll is what re-reads the groups, and somebody who just pressed a
        button should not wait nine minutes for it. `woke_for` is the request
        this loop last woke up for, and is returned updated: one press cuts one
        sleep short. A refresh the game refuses stays owed and is retried at
        the normal pace, not every few seconds.
        """
        until = time.time() + seconds
        while self.should_run:
            left = until - time.time()
            if left <= 0:
                break
            asked = groups_refresh_requested()
            if asked and asked != woke_for:
                return asked
            time.sleep(min(left, 5))
        return woke_for

    @staticmethod
    def hot_groups(config):
        """The in-game groups the bot's own modules read, by name or id.

        Their member lists steer what the bot does - who is scavenged, who
        keeps troops home, who gets which flag - so they are refreshed every
        time, whatever bot.dynamic_group_hours allows the others.
        """
        farms = config.get("farms") or {}
        refs = [(farms.get("mass_scavenge") or {}).get("group")]
        refs += list((farms.get("gather_group_policies") or {}).keys())
        try:
            for row in flags.load_plan().get("rows") or []:
                refs += [row.get("group_id"), row.get("group_name")]
        except Exception as exc:
            logging.getLogger("Incomings").debug(
                "Could not read the flag plan's groups: %s", exc)
        return {str(ref).strip().lower() for ref in refs if ref not in (None, "")}

    def incoming_poller(self, config):
        """Background loop: track incoming attacks on their own short cadence.

        Detection accuracy of the auto-tag depends on how soon after an attack
        is sent we first see it (for adjacent villages ram vs. noble is only a
        few minutes apart), so this polls far more often than the main run loop
        and independently of it.
        """
        logger = logging.getLogger("Incomings")
        poller = self._make_poller_wrapper(config)
        low = int(config["bot"].get("incoming_check_min", 300))
        high = int(config["bot"].get("incoming_check_max", 570))
        first = True
        woke_for = None
        while self.should_run:
            # Poll immediately on the first pass instead of sleeping first - a
            # restart otherwise leaves the dashboard's live incomings cache
            # empty (and trusted as authoritative) for up to `high` seconds,
            # during which an actual attack silently doesn't show.
            if first:
                first = False
            else:
                woke_for = self.poll_wait(random.randint(low, high), woke_for)
                if not self.should_run:
                    break
            # Deliberately NOT gated on the activity window. Attack detection
            # is the one thing that still matters while the account is meant to
            # look asleep: an attack landing at 04:00 is exactly the one you
            # cannot afford to first hear about at 05:00. Set `incoming_check`
            # to false to turn this loop off entirely.
            try:
                session = FileManager.load_json_file("cache/session.json")
                if session and session.get("cookies"):
                    poller.web.cookies.update(session["cookies"])
                target = next(iter(config["villages"]), None)
                if not target:
                    continue
                # Re-read so the reminder settings and the activity window can
                # be changed while the bot runs. A config caught mid-write must
                # not cost a poll, so the startup copy stands in for it.
                try:
                    live = FileManager.load_json_file("config.json") or config
                except Exception:
                    live = config
                IncomingManager(
                    village_id=target, wrapper=poller, captcha_alerts=True,
                    captcha_reminder_hours=(live.get("notifications") or {}).get(
                        "captcha_reminder_hours", 3),
                    night_check=lambda: not self.is_active_hours(config=live),
                    hot_groups=self.hot_groups(live),
                    dynamic_group_hours=(live.get("bot") or {}).get(
                        "dynamic_group_hours"),
                ).run()
            except Exception as exc:
                logger.warning("Incoming poll failed: %s", exc)

    def minting_runner(self, config):
        """Background loop: keep the coin village stocked on a real clock.

        The main loop reaches minting once per cycle, and a cycle is however
        long the village loop takes - 56 to 111 minutes on this account in one
        day. For a job with an hourly interval that turns "every hour" into
        "every hour, or whenever the villages finish, whichever is later", and
        merchants need half an hour to walk, so the slack lands as time the coin
        village spends empty while auto-minting has nothing to work with.

        It is the same pass the main loop used to make - minter.run still
        decides for itself whether it is due - only asked punctually. The config
        is re-read here rather than captured at startup, so switching the module
        on or changing its interval takes effect without a restart.
        """
        logger = logging.getLogger("Minter")
        poller = self._make_poller_wrapper(config)
        while self.should_run:
            time.sleep(60)
            if not self.should_run:
                break
            try:
                live = FileManager.load_json_file("config.json") or config
                settings = live.get("minting", {}) or {}
                state = FileManager.load_json_file("cache/minting.json") or {}
                if not settings.get("enabled") and not state.get("run_now"):
                    continue
                session = FileManager.load_json_file("cache/session.json")
                if session and session.get("cookies"):
                    poller.web.cookies.update(session["cookies"])
                minter.run(poller, live)
            except Exception as exc:
                logger.warning("Minting pass failed: %s", exc)

    @staticmethod
    def look_ahead(sender, queue):
        """In a quiet moment: is the trip to a village as long as planned?"""
        path = FileManager.get_path(
            attack_scheduler.SCHEDULE_FILE if queue is travelcheck.Attacks
            else snipe.SNIPE_FILE)
        travelcheck.look_ahead(sender, queue, path)

    @staticmethod
    def recover_queue(module):
        """Let a runner sort out what a stopped bot left behind, without that
        ever being the reason it does not start."""
        try:
            module.recover()
        except Exception as exc:
            logging.getLogger("twb").warning(
                "Could not sort out the old %s queue: %s", module.__name__, exc)

    def scheduled_attack_runner(self, config):
        """Background loop: fire timed attacks queued from the Attack tab.

        Runs on its own clock (not the slow main cycle) so commands launch close
        to their scheduled moment. We wake `prestage` seconds before a command's
        send moment, then run the open+confirm steps and fire the final launch at
        arrival - (server travel time) - network_lead for accuracy. Cookies are
        reloaded from the cached session each time so a refreshed login is picked
        up automatically.
        """
        logger = logging.getLogger("AttackScheduler")
        sender = self._make_poller_wrapper(config)
        # Timed sends must not incur the wrapper's 3-7s human-pacing delay, or the
        # open->confirm->launch sequence lands the attack tens of seconds late.
        sender.priority_mode = True
        prestage = float(config["bot"].get(
            "sched_prestage_seconds", attack_scheduler.PRESTAGE_SECONDS))
        network_lead = float(config["bot"].get(
            "sched_lead_seconds", attack_scheduler.NETWORK_LEAD))
        last_prune = 0
        self.recover_queue(attack_scheduler)
        while self.should_run:
            try:
                now = time.time()
                if now - last_prune > 3600:
                    attack_scheduler.prune()
                    last_prune = now
                attack_scheduler.flush_failures()
                next_send = attack_scheduler.next_send_ts(lead=prestage)
                if next_send is None:
                    time.sleep(2)
                    continue
                wait = next_send - prestage - now
                # Re-check the queue at least every 2s so new/cancelled commands
                # are picked up; sleep until the pre-stage window when imminent.
                if wait > 2:
                    if wait > 20:
                        self.look_ahead(sender, travelcheck.Attacks)
                    time.sleep(2)
                    continue
                if wait > 0:
                    time.sleep(wait)
                if not self.should_run:
                    break
                attack_scheduler.run_due(
                    sender, lead=prestage, network_lead=network_lead,
                    refresh=lambda: csnipe._refresh_cookies(sender))
                time.sleep(0.05)      # never spin, whatever the queue holds
            except Exception as exc:
                logger.warning("Scheduled attack runner error: %s", exc)
                time.sleep(2)

    def csnipe_runner(self, config):
        """Background loop: execute armed cancel-snipes from the Defense tab.

        A snipe occupies its runner from the send until the cancel (up to ~10
        minutes), so it gets its own thread and wrapper instead of sharing the
        scheduled-attack runner - a c-snipe must never delay a timed attack or
        vice versa. Same wake-up pattern as the scheduler otherwise, and
        priority_mode for the same reason: millisecond sends can't afford the
        wrapper's human-pacing delay.
        """
        logger = logging.getLogger("CSnipe")
        sender = self._make_poller_wrapper(config)
        sender.priority_mode = True
        network_lead = float(config["bot"].get(
            "sched_lead_seconds", attack_scheduler.NETWORK_LEAD))
        last_prune = 0
        self.recover_queue(csnipe)
        while self.should_run:
            try:
                now = time.time()
                if now - last_prune > 3600:
                    csnipe.prune()
                    last_prune = now
                next_start = csnipe.next_start_ts()
                if next_start is None or next_start - now > 2:
                    time.sleep(2)
                    continue
                if next_start > now:
                    time.sleep(next_start - now)
                if not self.should_run:
                    break
                session = FileManager.load_json_file("cache/session.json")
                if session and session.get("cookies"):
                    sender.web.cookies.update(session["cookies"])
                csnipe.run_due(sender, network_lead=network_lead)
            except Exception as exc:
                logger.warning("C-snipe runner error: %s", exc)
                time.sleep(2)

    def dodge_runner(self, config):
        """Background loop: dodge the attacks tagged with the dodge trigger.

        Its own thread and wrapper, like the snipe runners: a dodge must never
        wait on a timed attack, and many villages can need one in the same
        minute, so every dodge shares this one timeline (game/dodge.py). The
        config is re-read each pass so the switch and the timings take effect
        without a restart - and a dodge that is already out is always brought
        home, switch or no switch.
        """
        logger = logging.getLogger("Dodge")
        sender = self._make_poller_wrapper(config)
        sender.priority_mode = True
        runner = dodge.Runner(sender)
        last_cookies = 0
        while self.should_run:
            try:
                live = FileManager.load_json_file("config.json") or config
                settings = dodge.settings_from(live)
                if time.time() - last_cookies > 30:
                    session = FileManager.load_json_file("cache/session.json")
                    if session and session.get("cookies"):
                        sender.web.cookies.update(session["cookies"])
                    last_cookies = time.time()
                time.sleep(runner.tick(settings))
            except Exception as exc:
                logger.warning("Dodge runner error: %s", exc)
                time.sleep(2)

    def recall_runner(self, config):
        """Background loop: call back what a sender could not (game/recalls.py).

        A thread of its own, because it matters most while the others are held
        up. Costs a small file read while there is nothing to do.
        """
        logger = logging.getLogger("Recalls")
        sender = self._make_poller_wrapper(config)
        sender.priority_mode = True
        last_prune = 0
        while self.should_run:
            try:
                if time.time() - last_prune > 3600:
                    recalls.prune()
                    last_prune = time.time()
                if recalls.pending():
                    session = FileManager.load_json_file("cache/session.json")
                    if session and session.get("cookies"):
                        sender.web.cookies.update(session["cookies"])
                    recalls.run_due(sender)
            except Exception as exc:
                logger.warning("Recall runner error: %s", exc)
            time.sleep(recalls.RETRY_SECONDS)

    def snipe_runner(self, config):
        """Background loop: execute armed support-snipes from the Defense tab.

        Mirrors the c-snipe runner: its own thread + wrapper (a snipe occupies
        the runner from claim to send, and must never delay a timed attack),
        priority_mode so the ms-precise launch skips the human-pacing delay.
        """
        logger = logging.getLogger("Snipe")
        sender = self._make_poller_wrapper(config)
        sender.priority_mode = True
        network_lead = float(config["bot"].get(
            "sched_lead_seconds", attack_scheduler.NETWORK_LEAD))
        # Re-measure the clock ~2s before each launch (also per snipe:
        # "presend_sync" on the queue entry wins).
        presend_sync = bool(config["bot"].get("snipe_presend_sync", False))
        # Name kept supports "x|y [Nms]"; "" turns it off.
        rename_format = config["bot"].get("snipe_rename_format",
                                          snipe.DEFAULT_RENAME_FORMAT)
        last_prune = 0
        last_wave = 0
        village_ids = list((config.get("villages") or {}).keys())
        self.recover_queue(snipe)
        while self.should_run:
            try:
                now = time.time()
                if now - last_prune > 3600:
                    snipe.prune()
                    last_prune = now
                # Cache-only, so it never delays a send; armed entries are
                # picked up by the claim below like any other snipe.
                if now - last_wave >= snipe_wave.TICK_SECONDS:
                    last_wave = now
                    try:
                        snipe_wave.tick(village_ids)
                    except Exception as exc:
                        logger.warning("Snipe wave error: %s", exc)
                next_start = snipe.next_start_ts()
                if next_start is None or next_start - now > 2:
                    if next_start is not None and next_start - now > 20:
                        self.look_ahead(sender, travelcheck.Snipes)
                    time.sleep(2)
                    continue
                if next_start > now:
                    time.sleep(next_start - now)
                if not self.should_run:
                    break
                session = FileManager.load_json_file("cache/session.json")
                if session and session.get("cookies"):
                    sender.web.cookies.update(session["cookies"])
                snipe.run_due(sender, network_lead=network_lead,
                              presend_sync=presend_sync,
                              rename_format=rename_format)
            except Exception as exc:
                logger.warning("Snipe runner error: %s", exc)
                time.sleep(2)

    def noble_escort_reserve(self, config):
        """Troops the armed noble jobs will need at the end of this cycle,
        as {village_id: {unit: count}}.

        Runs before anything that spends troops (player farms, and per village
        the barb shaper, scavenging and the farm pass) so the escort is still
        home when run_noble_barbs() gets there. Cache-only, no requests. Jobs
        whose escort trigger is not met yet reserve nothing, so a job waiting
        for troops never keeps scavenging idle."""
        farms = config.get("farms", {})
        if not farms.get("noble_barb", True) or \
                not farms.get("noble_escort_reserve", True):
            return {}
        try:
            # Live troop counts (one rally point request per sending village):
            # the managed cache is written after that village's farm pass, so
            # it under-reports exactly the units an escort competes for.
            reserve = escort_reservations(
                wrapper=self.wrapper,
                focus=farms.get("noble_focus_fire", True))
        except Exception as exc:
            logging.getLogger("NobleBarb").warning(
                "Escort reservation failed: %s", exc)
            return {}
        for village_id, units in reserve.items():
            print("Reserving %s in village %s for an armed noble job"
                  % (units, village_id))
        return reserve

    def run_player_farms(self, config):
        """One player-farm pass (curated hit list, report-driven auto-stop).

        With farms.player_farm_priority (default on) this runs BEFORE the
        village loop, so the hit list gets first claim on the light cavalry -
        player farms are the more consistent income, barbs are contested."""
        if not config.get("farms", {}).get("player_farm", True):
            return
        try:
            PlayerFarmManager(wrapper=self.wrapper, config=config,
                              reserve=self.troop_reserve).run()
        except Exception as exc:
            logging.getLogger("PlayerFarm").warning(
                "Player farm pass failed: %s", exc)

    def run_noble_barbs(self, config, wrapper=None):
        """One auto-noble pass (alpha).

        Called from three places: the top of the cycle, the end of it, and the
        noble_runner thread's own clock. They must never overlap - two passes
        reading the same rally point at the same time both see the same noble
        standing there and both send it - so a pass that finds one already
        running steps aside rather than queueing behind it. Nothing is lost by
        skipping: the next pass is minutes away, and the jobs it would have
        looked at are the same ones.
        """
        if not config.get("farms", {}).get("noble_barb", True):
            return
        if not self._noble_lock.acquire(blocking=False):
            return
        try:
            NobleBarbManager(wrapper=wrapper or self.wrapper, config=config).run()
        except Exception as exc:
            logging.getLogger("NobleBarb").warning(
                "Noble-barb pass failed: %s", exc)
        finally:
            self._noble_lock.release()

    def mass_gather_runner(self, config):
        """Background loop: scavenge a whole village group on its own clock.

        This cannot ride the main cycle. A cycle over 60 villages takes hours,
        so hanging a two-hourly scavenge pass off it would give it a two-hourly
        setting and a five-hourly period - and the whole point of the mass
        screen is that the pass is cheap enough to run punctually (two page
        reads and a send for the entire account).

        Cheap while idle in the same way the noble runner is: disabled means no
        requests at all, and the interval is checked against a timestamp on disk
        rather than kept in memory, so a restart does not reset the clock and
        fire a pass the moment the bot comes back up.
        """
        logger = logging.getLogger("MassGather")
        poller = self._make_poller_wrapper(config)
        while self.should_run:
            # Short tick, long interval: the pass itself decides whether it is
            # due, so the tick only has to be fine enough not to drift the
            # jitter into something visibly periodic.
            time.sleep(60)
            if not self.should_run:
                break
            try:
                live = FileManager.load_json_file("config.json") or config
                if not mass_settings(live)["enabled"]:
                    continue
                if not self.is_active_hours(config=live):
                    # A player who is asleep does not launch 60 scavenge runs.
                    continue
                session = FileManager.load_json_file("cache/session.json")
                if session and session.get("cookies"):
                    poller.web.cookies.update(session["cookies"])
                awake_from, awake_until = self.active_hours_bounds(live)
                MassGatherManager(wrapper=poller, config=live,
                                  reserved=self.troop_reserve,
                                  awake_from=awake_from,
                                  awake_until=awake_until).run()
            except Exception as exc:
                logger.warning("Mass scavenge pass failed: %s", exc)

    def premium_runner(self, config):
        """Background loop: watch the premium exchange on its own clock.

        One page read every track_min..track_max minutes (random), only while
        premium.track_market is on and only in active hours - the windows worth
        catching are when players are awake anyway. Disabled costs nothing.
        """
        logger = logging.getLogger("PremiumMarket")
        poller = self._make_poller_wrapper(config)
        while self.should_run:
            time.sleep(60)
            if not self.should_run:
                break
            try:
                live = FileManager.load_json_file("config.json") or config
                conf = premium_market.settings(live)
                if not (conf["track_market"] or conf["sell"]):
                    continue
                if not self.is_active_hours(config=live):
                    continue
                village_id = next(iter(live.get("villages") or {}), None)
                if not village_id:
                    continue
                session = FileManager.load_json_file("cache/session.json")
                if session and session.get("cookies"):
                    poller.web.cookies.update(session["cookies"])
                premium_market.watch(poller, village_id, live)
            except Exception as exc:
                logger.warning("Premium exchange read failed: %s", exc)

    def noble_runner(self, config):
        """Background loop: give armed noble jobs a real clock.

        The cycle passes are the right place to start and finish a pass, but
        they are an hour or more apart on a big account, and a noble is only
        home for as long as it takes to walk out again. A job whose noble lands
        just after the top-of-cycle pass waits out the entire village loop for
        its turn - measured on this account at 45 to 81 minutes - which is time
        the target spends regenerating the loyalty the last noble took off it.

        So the same pass is asked for punctually instead. It is cheap when
        there is nothing to do: an armed-job count read off disk, and no
        requests at all until one is armed. The config is re-read here so
        turning the module off does not need a restart.
        """
        logger = logging.getLogger("NobleBarb")
        poller = self._make_poller_wrapper(config)
        interval = max(60, int(config["bot"].get("noble_check_seconds", 300)))
        while self.should_run:
            time.sleep(interval)
            if not self.should_run:
                break
            try:
                live = FileManager.load_json_file("config.json") or config
                if not live.get("farms", {}).get("noble_barb", True):
                    continue
                # No armed job means no reason to touch the network at all.
                jobs = FileManager.load_json_file("cache/noble_jobs.json") or {}
                entries = jobs.get("commands") if isinstance(jobs, dict) else jobs
                if not any((j or {}).get("status") == "armed"
                           for j in (entries or [])):
                    continue
                session = FileManager.load_json_file("cache/session.json")
                if session and session.get("cookies"):
                    poller.web.cookies.update(session["cookies"])
                self.run_noble_barbs(live, wrapper=poller)
            except Exception as exc:
                logger.warning("Noble-barb poll failed: %s", exc)

    def light_prepare(self, light):
        """Decide what this cycle does about the villages that need no visit.

        Returns (mode, production, snapshots, due). `mode` is "refresh" when
        the production overview was read and every village's snapshot brought
        up to date from it, "skip" when that was done recently enough that
        those villages are simply passed over, and None when the feature is off
        or the overview could not be read - in which case every village is
        opened, which is what the bot did before and is tried again next cycle.

        The refresh has its own, slower clock than the cycle
        (bot.light_cycle_minutes): villages that are farmed or built in keep
        the cycle's pace, the rest have nothing that needs looking at more
        often than a full pass over the account used to come round.
        """
        if not light["enabled"] or not self.found_villages:
            return None, {}, {}, set()
        if time.time() - self.light_refreshed_at < light["cycle_minutes"] * 60:
            return "skip", {}, {}, set()
        try:
            # Both are topped up per visit; with nobody visited, here. Each
            # keeps its own refresh window.
            self.update_troop_movements()
            self.update_troop_templates()
            production = lightpass.read_production(
                self.wrapper, self.found_villages[0])
        except Exception as exc:
            logging.getLogger("LightPass").warning(
                "Reading the production overview failed: %s", exc)
            production = {}
        if not production:
            logging.getLogger("LightPass").warning(
                "No usable production overview - visiting every village this pass")
            return None, {}, {}, set()
        snapshots = {vid: lightpass.refresh_snapshot(vid, row)
                     for vid, row in production.items()}
        due = lightpass.due_for_visit(
            {vid: snap for vid, snap in snapshots.items() if snap},
            light["full_visit_hours"], light["full_visits_per_pass"])
        self.light_refreshed_at = time.time()
        return "refresh", production, snapshots, due

    def light_handle(self, village, config, mode, production, snapshots, due):
        """Deal with one village without opening it, if nothing needs it opened.

        Returns None when the village is done for this cycle, otherwise the
        reason it has to be visited after all.
        """
        vid = str(village.village_id)
        row = production.get(vid)
        if not mode:
            return "light villages off"
        if mode == "refresh" and row is None:
            # Missing from an overview that was just read: not understood, and
            # what is not understood is visited.
            return "not on the overview"
        snapshot = (snapshots.get(vid) if mode == "refresh"
                    else FileManager.load_json_file(lightpass.SNAPSHOT % vid))
        reason = village.visit_reason(config, snapshot)
        if reason is None and vid in due:
            reason = "periodic visit"
        if reason is not None:
            logging.getLogger("LightPass").debug(
                "Opening village %s: %s", vid, reason)
            return reason
        if mode == "refresh":
            try:
                village.run_light(config, row)
            except Exception as exc:
                logging.getLogger("LightPass").warning("Village %s: %s", vid, exc)
            self.heartbeat()
        return None

    def idle(self, seconds):
        """Sleep out the gap between two cycles, stamping the heartbeat on the way.

        The watchdog allows the configured delay plus a grace period. A light
        pass can sleep well past that (bot.light_cycle_minutes), and an idle
        bot must not read as a hung one.
        """
        until = time.time() + seconds
        while self.should_run:
            left = until - time.time()
            if left <= 0:
                break
            time.sleep(min(left, 300))
            self.heartbeat()

    def heartbeat(self, sleeping=False):
        """Stamp proof that the main loop is still turning.

        `sleeping` marks the deliberate overnight pause, so a watchdog can tell
        "idle on purpose" apart from "hung".

        Called as the loop makes progress - not just once per cycle. A full
        cycle over several villages takes far longer than the watchdog's
        threshold (which only budgets for the configured sleep), so stamping
        once at the top made a healthy multi-village bot look hung for the
        back half of every cycle.
        """
        FileManager.save_json_file_atomic(
            {"ts": int(time.time()), "runs": self.runs, "started": self.started,
             "sleeping": bool(sleeping)},
            "cache/heartbeat.json")

    def sleep_through_inactive_hours(self, config):
        """Idle until the activity window reopens, doing nothing at all.

        This is what `inactive_still_active: false` is supposed to mean. The
        point is not to save requests, it is that the account should look like
        a player who went to bed: a human does not start a scavenge run at
        02:40 or keep a build queue topped up all night, and doing so is the
        pattern that makes a bot a bot.

        The heartbeat keeps ticking (flagged as sleeping) so the watchdog does
        not read a deliberate pause as a hang, and the wait is chunked so a
        stop signal is honoured within the minute rather than at dawn.
        """
        chunk = 60
        announced = False
        while self.should_run:
            if self.is_active_hours(config=config):
                if announced:
                    print("Waking up - back inside active hours.")
                return
            if not announced:
                logging.getLogger("twb").info(
                    "Outside active hours (%s) and inactive_still_active is "
                    "off - idling until the window reopens",
                    config["bot"].get("active_hours"))
                print("Sleeping: outside active hours, nothing but incoming "
                      "attack checks will run.")
                announced = True
            self.heartbeat(sleeping=True)
            time.sleep(chunk)
            # Re-read now and then so an active_hours edit in the dashboard is
            # picked up tonight instead of tomorrow.
            self.slept_chunks = getattr(self, "slept_chunks", 0) + 1
            if self.slept_chunks % 10 == 0:
                config = self.config()

    def run(self):
        """
        Run the bot
        TODO: make less messy
        """
        config = self.config()
        # One bot per account. A second instance on the same account does not
        # run twice, it knocks the first one's session out (see
        # core/instance_lock.py) - one bot keeps playing while the other logs
        # "session looks logged out (cookie expired)" every cycle forever.
        holder = InstanceLock.acquire(config["server"]["endpoint"], world=ACTIVE_WORLD)
        if holder:
            print(
                "Another bot is already running for %s: %s.\n"
                "Two bots on one account log each other out - not starting a "
                "second one. Stop the other bot first (or use --world for a "
                "different account)." % (
                    config["server"]["server"], InstanceLock.describe(holder))
            )
            sys.exit(1)
        # Only announce a start that is actually happening - a refused duplicate
        # start should not push a "starting up" notification.
        Notification.send("TWB is starting up", category="startup")
        # Wait here rather than return: main() would count that as a crash.
        while not self.internet_online():
            self.wait_while_offline(config)

        self.wrapper = WebWrapper(
            config["server"]["endpoint"],
            server=config["server"]["server"],
            endpoint=config["server"]["endpoint"],
            reporter_enabled=config["reporting"]["enabled"],
            reporter_constr=config["reporting"]["connection_string"],
        )

        # Lets the captcha wait slow its re-checks down overnight instead of
        # polling a blocked session every 20s until someone wakes up.
        self.wrapper.quiet_hours_check = self.in_quiet_hours
        if self.is_retry and config["bot"].get("user_agent", None):
            # The login check of a retry has always gone out with the configured
            # user agent, left in the headers all wrappers used to share. A
            # first start sets it after the check, below.
            self.wrapper.headers["user-agent"] = config["bot"]["user_agent"]
        self.wrapper.start()
        # A fresh process can't already be inside the captcha-wait loop that owns
        # this marker (core/request.py's _await_captcha_clear), so any leftover
        # file here is necessarily orphaned by a previous instance that was
        # killed/restarted while blocked - clear it or the dashboard is stuck
        # reporting "captcha" forever despite a perfectly healthy heartbeat.
        FileManager.remove_file(WebWrapper.CAPTCHA_BLOCK_FILE)
        if not config["bot"].get("user_agent", None):
            print(
                "No custom user agent was supplied, this will likely get you banned."
                "Please set the bot -> user_agent parameter to your browsers one. "
                "Just google what is my user agent"
            )
            return
        self.wrapper.headers["user-agent"] = config["bot"]["user_agent"]
        for vid in config["villages"]:
            # Append the village as-is. It is freshly constructed each iteration,
            # so there is nothing to copy - and deep-copying it would clone the
            # whole WebWrapper graph (session, cookies, last_response) once per
            # village, which is both a large allocation and wrong: the villages
            # are meant to share one live session, not 41 snapshots of it.
            self.villages.append(Village(wrapper=self.wrapper, village_id=vid))
        # setup additional builder
        rm = None
        defense_states = {}
        if config["bot"].get("incoming_check", True):
            poller_thread = threading.Thread(
                target=self.incoming_poller, args=(config,), daemon=True
            )
            poller_thread.start()
            print("Incoming-attack poller started (every %d-%ds)" % (
                int(config["bot"].get("incoming_check_min", 300)),
                int(config["bot"].get("incoming_check_max", 570)),
            ))
        if config["bot"].get("scheduled_attacks", True):
            sched_thread = threading.Thread(
                target=self.scheduled_attack_runner, args=(config,), daemon=True
            )
            sched_thread.start()
            print("Scheduled-attack runner started")
        if config["bot"].get("csnipe", True):
            csnipe_thread = threading.Thread(
                target=self.csnipe_runner, args=(config,), daemon=True
            )
            csnipe_thread.start()
            print("Cancel-snipe runner started")
        if config["bot"].get("snipe", True):
            snipe_thread = threading.Thread(
                target=self.snipe_runner, args=(config,), daemon=True
            )
            snipe_thread.start()
            print("Support-snipe runner started")
        # Always started, and cheap while off: tagging an attack is the arming,
        # and the switch is read live, so turning dodging on needs no restart.
        dodge_thread = threading.Thread(
            target=self.dodge_runner, args=(config,), daemon=True
        )
        dodge_thread.start()
        print("Dodge runner started")
        recall_thread = threading.Thread(
            target=self.recall_runner, args=(config,), daemon=True
        )
        recall_thread.start()
        print("Recall runner started")
        # Always started: it costs a config read a minute while switched off,
        # and starting it conditionally would mean a restart to turn minting on.
        mint_thread = threading.Thread(
            target=self.minting_runner, args=(config,), daemon=True
        )
        mint_thread.start()
        print("Coin-minting runner started")
        # Same reasoning, and just as cheap while idle: an armed noble job that
        # has to wait out a whole village loop is a noble sitting at home.
        noble_thread = threading.Thread(
            target=self.noble_runner, args=(config,), daemon=True
        )
        noble_thread.start()
        print("Noble-barb runner started")
        # Scavenging for a whole group at once, on a clock of its own rather
        # than whenever each village's turn comes round in the main loop.
        mass_thread = threading.Thread(
            target=self.mass_gather_runner, args=(config,), daemon=True
        )
        mass_thread.start()
        print("Mass scavenging runner started")
        # The premium exchange, watched on a random 13-19 minute clock when
        # premium.track_market is on.
        premium_thread = threading.Thread(
            target=self.premium_runner, args=(config,), daemon=True
        )
        premium_thread.start()
        print("Premium exchange watcher started")
        while self.should_run:
            # Heartbeat: proof the main loop is still turning, independent of the
            # incoming-attack poller and scheduler threads, which run on their own
            # non-blocking wrappers and keep logging even when this loop is stuck
            # (e.g. waiting out a captcha in WebWrapper._await_captcha_clear).
            # OverviewBuilder uses staleness here as a generic "bot stalled" signal.
            self.heartbeat()
            # Once a cycle is often enough: the console grows by megabytes a
            # day, not a minute. Never worth stopping the bot over.
            try:
                cap_redirected_output()
            except Exception as exc:
                logging.getLogger("twb").debug("Could not cap the console output: %s", exc)
            # A sleeping player does nothing at all - see
            # sleep_through_inactive_hours. Checked before the network so a
            # bot that wakes into the dark goes straight back to sleep.
            if self.in_quiet_hours(config):
                self.sleep_through_inactive_hours(config)
                config = self.config()
                continue
            if not self.internet_online():
                self.wait_while_offline(config)
            else:
                config = self.config()
                overview_page, config = self.get_overview(config)
                self.report_failing_overview()
                if self.overview_failed or self.session_logged_out:
                    # Logged out: don't run villages on a dead session. Wait a
                    # normal cycle and retry (a refreshed cookie auto-recovers via
                    # reauth() in get_overview). An overview that did not load
                    # waits the same way, without saying anything of the session.
                    sleep = (
                        config["bot"]["active_delay"]
                        if self.is_active_hours(config=config)
                        else config["bot"]["inactive_delay"]
                    )
                    sleep += random.randint(20, 120)
                    dt_next = datetime.datetime.now() + datetime.timedelta(0, sleep)
                    print(
                        "%s - waiting %.1f min before retrying "
                        "(next run at: %s)" % (
                            "Overview could not be loaded" if self.overview_failed
                            else "Session logged out", sleep / 60, dt_next.time())
                    )
                    time.sleep(sleep)
                    continue
                has_changed, new_cf = self.get_world_options(overview_page, config)
                if has_changed:
                    print("Updated world options")
                    config = self.save_world_options(new_cf["world"])
                    print("Deployed new configuration file")

                known_village_ids = [v.village_id for v in self.villages]
                for vid in config["villages"]:
                    if vid not in known_village_ids:
                        print("Village %s was newly added, registering it for management" % vid)
                        self.villages.append(
                            Village(wrapper=self.wrapper, village_id=vid))

                # Claim the daily login bonus once per day, only during active
                # hours: a chest opened at the same minute past midnight every
                # night is a robotic pattern, a morning claim is what a human
                # session looks like.
                if config["bot"].get("claim_daily_bonus", False) and \
                        self.is_active_hours(config=config):
                    try:
                        dailybonus.run(
                            self.wrapper, next(iter(config["villages"]), None))
                    except Exception as exc:
                        logging.getLogger("DailyBonus").warning(
                            "Daily bonus check failed: %s", exc)

                # Nobles first: nothing has spent a troop yet this cycle, so a
                # job that is ready goes out now instead of 20 minutes later.
                self.run_noble_barbs(config)
                # Then hold back the escorts of the jobs that did NOT send (in
                # flight, or still short) so the rest of the cycle leaves them
                # alone and the pass after the village loop can still fire.
                self.troop_reserve = self.noble_escort_reserve(config)

                # The running event goes here, right behind the noble work: it is
                # only a few seconds per action, and its one real failure is
                # letting the energy bar reach its cap, so it is not something to
                # queue behind the slow parts of a cycle.
                try:
                    events.run(
                        self.wrapper, next(iter(config["villages"]), None),
                        config, overview_html=overview_page.result_get.text)
                except Exception as exc:
                    logging.getLogger("Events").warning(
                        "Event pass failed: %s", exc)

                # Write the notes the Report analysis page queued, if it queued
                # any. Nothing is read otherwise: the job is pressed for once
                # and served once. Behind the event for the same reason as the
                # Account Manager - it is not urgent, and a dead nuke stays dead.
                try:
                    reportanalysis.run(
                        self.wrapper, next(iter(config["villages"]), None),
                        config)
                except Exception as exc:
                    logging.getLogger("ReportAnalysis").warning(
                        "Report analysis pass failed: %s", exc)

                # Re-apply the in-game Account Manager templates. The daily
                # pass inside run() is gated on active hours for the same
                # reason the bonus claim is - a morning setup is what a human
                # session looks like - but an apply asked for from the
                # dashboard is served whenever it was asked.
                #
                # Behind the event because it is the slower of the two: a couple
                # of minutes of form posts, once a day.
                try:
                    accountmanager.run(
                        self.wrapper, next(iter(config["villages"]), None),
                        config,
                        active_hours=self.is_active_hours(config=config))
                except Exception as exc:
                    logging.getLogger("AccountManager").warning(
                        "Account Manager setup failed: %s", exc)

                # Village flags. An account-wide pass rather than a per-village
                # one, because the flags are an account-wide pool: one flag
                # sits on one village, so twenty villages asking for the same
                # flag type is a question about supply, not twenty independent
                # decisions. Read-only unless flags.manage is on.
                try:
                    flags.run(
                        self.wrapper, next(iter(config["villages"]), None),
                        config,
                        active_hours=self.is_active_hours(config=config))
                except Exception as exc:
                    logging.getLogger("Flags").warning(
                        "Flag pass failed: %s", exc)

                # The player's own map markings, so the dashboard's map is
                # coloured the way theirs is. Self-limiting to once a day.
                try:
                    markings.run(self.wrapper,
                                 next(iter(config["villages"]), None))
                except Exception as exc:
                    logging.getLogger("Markings").debug(
                        "Marking refresh failed: %s", exc)

                if config.get("farms", {}).get("player_farm_priority", True):
                    self.run_player_farms(config)


                # Reports are read by the first village of the cycle and reused
                # by the rest, re-read only once that read is 20 minutes old.
                ReportManager.new_cycle()
                village_number = int(
                    config["bot"].get("village_name_number_start", 1) or 1)
                # Villages with nothing per-village switched on are refreshed
                # from the account-wide overviews instead of being opened one
                # by one - see light_prepare.
                light = lightpass.settings(config)
                light_pass, production, snapshots, due = self.light_prepare(light)
                # Whether any village was opened for work this pass, as opposed
                # to bookkeeping - which decides how soon the next pass is.
                opened_for_work = False
                refreshed = 0
                errors = {}
                if light_pass == "refresh":
                    # A visit is what reads the reports, once per cycle for the
                    # whole account. With no village visited nobody would.
                    try:
                        if not rm:
                            rm = ReportManager(
                                wrapper=self.wrapper,
                                village_id=self.found_villages[0])
                        rm.read(full_run=False)
                    except Exception as exc:
                        logging.getLogger("Reports").warning(
                            "Report read failed: %s", exc)
                for village in self.villages:
                    if village.village_id not in self.found_villages:
                        print(
                            "Village %s will be ignored because it is not available anymore"
                            % village.village_id
                        )
                        continue
                    if not rm:
                        rm = village.rep_man
                    else:
                        village.rep_man = rm
                    if (
                            "auto_set_village_names" in config["bot"]
                            and config["bot"]["auto_set_village_names"]
                    ):
                        template = config["bot"]["village_name_template"]
                        fs = (
                                "%0"
                                + str(config["bot"]["village_name_number_length"])
                                + "d"
                        )
                        num_pad = fs % village_number
                        template = template.replace("{num}", num_pad)
                        village.village_set_name = template

                    village.troop_reserve = self.troop_reserve.get(
                        str(village.village_id), {})
                    try:
                        reason = self.light_handle(
                            village, config, light_pass, production, snapshots, due)
                        if reason is None:
                            refreshed += light_pass == "refresh"
                            village_number += 1
                            continue
                        if reason not in lightpass.NOT_WORK:
                            opened_for_work = True
                        # The recruiter counts troops standing in other villages
                        # from this cache, and a full cycle takes far longer than
                        # its refresh window - so top it up here rather than once
                        # per cycle. Costs nothing while the reading is still fresh.
                        self.update_troop_movements()
                        # Same reason: a template edited in-game should reach the
                        # dashboard within minutes, not at the next cycle start.
                        self.update_troop_templates()
                        village.run(config=config)
                        # Each village is minutes of work; stamp as we go so the
                        # watchdog sees progress instead of one silent gap.
                        self.heartbeat()

                        if (
                                village.get_config(
                                    section="units", parameter="manage_defence", default=False
                                )
                                and village.def_man
                        ):
                            defense_states[village.village_id] = (
                                village.def_man.under_attack
                                if village.def_man.allow_support_recv
                                else False
                            )
                        self.failed_cycles.pop(village.village_id, None)
                    except Exception as exc:
                        # One village that cannot be read or trips over
                        # something must not cost the others their turn. It is
                        # tried again next cycle, and keeps its number.
                        logging.getLogger("twb").exception(
                            "Village %s failed this cycle: %s",
                            village.village_id, str(exc) or type(exc).__name__)
                        errors[village.village_id] = str(exc) or type(exc).__name__
                    village_number += 1
                self.report_failing_villages(errors)

                if len(defense_states) and config["farms"]["farm"]:
                    for village in self.villages:
                        if not village.def_man:
                            # Unmanaged, or not opened yet: nobody to tell.
                            continue
                        print("Syncing attack states")
                        village.def_man.my_other_villages = defense_states

                if not config.get("farms", {}).get("player_farm_priority", True):
                    self.run_player_farms(config)

                # Second pass: escorts that only came home while the village
                # loop was running.
                self.run_noble_barbs(config)

                sleep = 0
                if self.is_active_hours(config=config):
                    sleep = config["bot"]["active_delay"]
                else:
                    if config["bot"]["inactive_still_active"]:
                        sleep = config["bot"]["inactive_delay"]

                sleep += random.randint(20, 120)
                if light_pass == "refresh":
                    logging.getLogger("LightPass").info(
                        "%d villages refreshed from the overviews, %d opened",
                        refreshed, len(production) - refreshed)
                if light_pass and not opened_for_work:
                    # No village is farmed, built or recruited in, so there is
                    # nothing for a cycle to do until the next refresh. Waking
                    # up every few minutes to find that out would spend what
                    # was just saved on the account-wide pages a cycle reads.
                    sleep = max(sleep, self.light_refreshed_at
                                + light["cycle_minutes"] * 60 - time.time()
                                + random.randint(20, 120))
                dtn = datetime.datetime.now()
                dt_next = dtn + datetime.timedelta(0, sleep)
                self.runs += 1

                VillageManager.farm_manager(
                    verbose=True,
                    prune_after_days=config["bot"].get("farm_prune_days", 0),
                    # Hand over the reports the villages already loaded rather
                    # than making farm_manager re-read the cache from disk.
                    reports=ReportManager.last_reports or None,
                    clean_reports=config["bot"].get("clean_reports", 0),
                )
                print(
                    "Dead for %.2f minutes (next run at: %s)"
                    % (sleep / 60, dt_next.time())
                )
                sys.stdout.flush()
                # Stamp after the post-cycle work (farm manager, pruning) and
                # before the long sleep, so a healthy idle bot is never older
                # than its own configured delay.
                self.heartbeat()
                self.idle(sleep)

    def start(self):
        """
        First run, verify if dirctory structure exist
        """
        directories = [
            "cache/attacks",
            "cache/reports",
            "cache/villages",
            "cache/world",
            "cache/logs",
            "cache/managed",
            "cache/hunter",
            "cache/incomings",
            "cache/events"
        ]
        FileManager.create_directories(directories)

        self.run()


# How many crashes in a row end the bot, the pause before each new try, and how
# long a run has to last to count as healthy - which starts the count over.
CRASH_LIMIT = 3
CRASH_RETRY_SECONDS = 60
HEALTHY_RUN_SECONDS = 3600


def main():
    """
    Python main entry function
    """
    check_update()
    crashes = 0
    while crashes < CRASH_LIMIT:
        t = TWB()
        t.is_retry = crashes > 0
        started = time.monotonic()
        try:
            t.start()
        except Exception as e:
            t.should_run = False  # signal this instance's background poller to stop
            # An early failure (bad config, etc.) can crash before self.wrapper is
            # assigned; guard it so the except block doesn't raise a secondary
            # AttributeError that escapes the retry loop and skips the notification.
            if t.wrapper and t.wrapper.reporter:
                t.wrapper.reporter.report(0, "TWB_EXCEPTION", str(e))
            print("I crashed :(   %s" % str(e))
            Notification.send("TWB crashed: %s" % str(e), category="crash")
            # Write the full traceback to the rotating log file (cache/twb.log)
            # as well as stderr, so the crash survives the tmux pane / restart.
            logging.getLogger("twb").exception("I crashed :( %s", str(e))
            traceback.print_exc()
        if time.monotonic() - started >= HEALTHY_RUN_SECONDS:
            crashes = 0
        crashes += 1
        if crashes < CRASH_LIMIT:
            time.sleep(CRASH_RETRY_SECONDS)

    Notification.send("TWB has crashed 3 times, exiting", category="crash")


# While no world is set up, how often to look for one and to repeat the how-to.
SETUP_POLL_SECONDS = 10
SETUP_REMIND_SECONDS = 300


def wait_for_world_setup():
    """Wait for a world to be set up from the dashboard, and adopt it.

    A fresh copy has no config.json, and the console is the wrong place to build
    one: the dashboard - which start.bat/start.sh have already opened - asks the
    same questions in a form, writes worlds/<name>/config.json and seeds the
    cookie in one go, with no console line-length limit to truncate it.

    So instead of running the setup wizard here, wait for that world to appear
    and take it. Setting the bot up then needs no console typing and no restart.
    Returns False when it cannot tell which world was meant.
    """
    message = (
        "No world set up yet.\n"
        "Open the dashboard (http://localhost:5000/ by default) and use 'Add "
        "world': paste the logged-in game URL, your browser's user agent and "
        "your cookie string.\n"
        "Waiting for %s - the bot picks it up by itself, no restart needed.\n"
        "(Prefer a console wizard? Stop this and run: twb.py --setup)"
        % FileManager.get_path("config.json")
    )
    print(message)
    last_reminder = time.time()
    while True:
        if FileManager.path_exists("config.json"):
            return True
        worlds = configured_worlds()
        if ACTIVE_WORLD is None and len(worlds) == 1:
            print("Found world '%s' - using it." % adopt_configured_world())
            return True
        if ACTIVE_WORLD is None and len(worlds) > 1:
            print(
                "Several worlds are set up (%s) - start the one you mean by "
                "name, for example:\n"
                "    start.bat %s      (Windows)\n"
                "    ./start.sh %s     (Linux/macOS/Pi)"
                % (", ".join(worlds), worlds[0], worlds[0])
            )
            return False
        if time.time() - last_reminder > SETUP_REMIND_SECONDS:
            print(message)
            last_reminder = time.time()
        time.sleep(SETUP_POLL_SECONDS)


def adopt_configured_world():
    """Point this process at the single configured world under worlds/.

    A bot started with no --world and no config.json of its own is not tied to
    anything yet, so when a world is set up while it waits it can simply take it
    - the same rule start.bat/start.sh use to pick a world, applied at runtime.
    Returns the world name, or None when there is not exactly one to take.
    """
    global ACTIVE_WORLD
    worlds = configured_worlds()
    if ACTIVE_WORLD is not None or len(worlds) != 1:
        return None
    name = worlds[0]
    data_dir = os.path.join(os.path.dirname(__file__), "worlds", name)
    os.makedirs(os.path.join(data_dir, "cache"), exist_ok=True)
    FileManager.set_data_dir(data_dir)
    ACTIVE_WORLD = name
    # Move the log file along with the data dir, or the dashboard's Bot logs
    # pane (which reads the selected world's twb.log) would stay empty.
    setup_file_logging()
    return name


def configured_worlds():
    """Names of worlds under worlds/ that already have a config.json."""
    wdir = os.path.join(os.path.dirname(__file__), "worlds")
    if not os.path.isdir(wdir):
        return []
    return sorted(
        name for name in os.listdir(wdir)
        if os.path.isfile(os.path.join(wdir, name, "config.json"))
    )


def unknown_world(world):
    """Refuse a --world that has no config, and say what to do instead. Exits.

    A mistyped world name used to be indistinguishable from a new one: the data
    dir was created on the spot, the bot found no config in it and waited for a
    world that nothing was ever going to set up, logging nothing after the
    integrity check. Nothing said the name was wrong - `nl99` and `n199` differ
    by one glyph - and the empty directory stayed behind in worlds/, where it
    also showed up in the dashboard's world switcher as a world you could select
    and then see nothing in.
    """
    print("There is no world called '%s': worlds/%s/config.json does not exist."
          % (world, world))
    known = configured_worlds()
    if known:
        print("Worlds set up here: %s" % ", ".join(known))
        close = difflib.get_close_matches(world, known, n=1, cutoff=0.6)
        if close:
            print("Did you mean '%s'?" % close[0])
    print(
        "To add a world, open the dashboard and use 'Add world' (it takes the "
        "cookie too), or run: twb.py --setup --world %s" % world
    )
    sys.exit(1)


def resolve_world_dir():
    """Honour `--world <name>`: point config.json + cache/ at worlds/<name>/.

    Lets several bot instances share one source tree and dashboard while keeping
    fully separate config, session and cache per world. Must run before any
    config/cache access. With no --world the data dir stays the project root, so
    single-world setups are completely unchanged. Returns the world name or None.

    An unset-up world name is rejected here (see unknown_world) rather than
    created, so a typo cannot leave a stray directory or a bot waiting forever.
    `--setup` is the one way to name a world that does not exist yet, because
    that is a request to build its config.
    """
    global ACTIVE_WORLD
    world = None
    argv = sys.argv
    for i, arg in enumerate(argv):
        if arg == "--world" and i + 1 < len(argv):
            world = argv[i + 1]
        elif arg.startswith("--world="):
            world = arg.split("=", 1)[1]
    if not world or not world.strip():
        return None
    # A single path segment only - never escape the worlds/ directory.
    world = os.path.basename(world.strip())
    data_dir = os.path.join(os.path.dirname(__file__), "worlds", world)
    # Check before creating anything: unknown_world() must not leave the very
    # directory behind that it is complaining does not exist.
    if "--setup" not in argv and not os.path.isfile(os.path.join(data_dir, "config.json")):
        unknown_world(world)
    os.makedirs(os.path.join(data_dir, "cache"), exist_ok=True)
    FileManager.set_data_dir(data_dir)
    ACTIVE_WORLD = world
    logging.info("Running world '%s' (data dir: %s)", world, data_dir)
    return world


def self_config_test():
    """
    Checks if the config file consists of valid json if it exists
    """
    file_location = FileManager.get_path("config.json")
    if not os.path.exists(file_location):
        return None
    try:
        with open(file_location, encoding="utf-8") as c_file:
            json.load(c_file)
            return True
    except Exception as e:
        logging.error(e)
        return False


if __name__ == "__main__":
    resolve_world_dir()  # must run before any config/cache access
    setup_file_logging()  # persist output + crashes to worlds/<name>/cache/twb.log
    if "-i" in sys.argv:
        logging.info("Bot integrity check passed")
        check_conf = self_config_test()
        if sys.version_info[0] == 2:
            raise UnsupportedPythonVersion
        if check_conf is True:
            logging.info("Config integrity check passed")
        if check_conf is False:
            logging.error("Config integrity check failed")
            logging.error("It looks like your config file is corrupted and the bot was not able to start.")
            sys.exit(1)
        sys.exit(0)
    main()
