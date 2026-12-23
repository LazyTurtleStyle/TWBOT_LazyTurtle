"""
Manages building management manager
"""
import logging
import random
import re
import time

from core.extractors import Extractor


class BuildingManager:
    """
    Core class for building management
    """
    logger = None
    levels = {}

    # Amount of building in the queue to look ahead into
    # Increasing this will gain massive points but lack of resources
    max_lookahead = 2

    # Proactively queue a farm once population usage reaches this percent
    # (e.g. 80 = at 80% full / 20% free). 0 disables it, leaving only the
    # reactive "next building does not fit" behaviour.
    farm_priority_pop_pct = 0

    queue = []
    waits = []
    waits_building = []

    # The jobs actually sitting in the in-game HQ queue (see start_update).
    queue_ingame = []

    costs = {}

    wrapper = None
    village_id = None
    game_state = {}

    # Can be increased with a premium account
    max_queue_len = 2
    resman = None
    raw_template = None

    can_build_three_min = False

    # Set by the village when a scavenge unlock is pending but unaffordable and
    # the village prioritises unlocking over building: holds building this cycle
    # so resources accumulate for the unlock.
    hold_for_scavenge = False

    def __init__(self, wrapper, village_id):
        """
        Create the building manager
        """
        self.wrapper = wrapper
        self.village_id = village_id
        self.queue, self.waits, self.waits_building = [], [], []

    def create_update_links(self, extracted_buildings):
        """
        Creates update links for a building
        """
        link = self.game_state["link_base_pure"] + "main&action=upgrade_building"

        for building in extracted_buildings:
            _id = extracted_buildings[building]["id"]
            _link = link + "&id=" + _id + "&type=main&h=" + self.game_state["csrf"]

            extracted_buildings[building]["build_link"] = _link

        return extracted_buildings

    def start_update(self, build=False, set_village_name=None):
        """
        Start a building manager run
        """
        main_data = self.wrapper.get_action(village_id=self.village_id, action="main")
        self.game_state = Extractor.game_state(main_data) if main_data else None
        if not self.game_state:
            # A transient fetch/parse failure must not crash the whole bot
            # (main() retries with a fresh TWB and the cycle starts over);
            # skip this building run and let the next cycle try again.
            (self.logger or logging.getLogger("Builder")).warning(
                "Village %s: could not read the main screen (no game state) - "
                "skipping this building run", self.village_id)
            return False
        vname = self.game_state["village"]["name"]

        if not self.logger:
            self.logger = logging.getLogger(fr"Builder: {vname}")

        if self.complete_actions(main_data.text):
            return self.start_update(build=build, set_village_name=set_village_name)
        self.costs = Extractor.building_data(main_data)
        self.costs = self.create_update_links(self.costs)

        if self.resman:
            self.resman.update(self.game_state)
            if "building" in self.resman.requested:
                # new run, remove request
                self.resman.requested["building"] = {}
        if set_village_name and vname != set_village_name:
            self.wrapper.post_url(
                url=f"game.php?village={self.village_id}&screen=main&action=change_name",
                data={"name": set_village_name, "h": self.wrapper.last_h},
            )

        self.logger.debug("Updating building levels")
        tmp = self.game_state["village"]["buildings"]
        for e in tmp:
            tmp[e] = int(tmp[e])
        self.levels = tmp
        existing_queue = Extractor.active_building_queue(main_data)
        # Real number of buildings queued in the in-game HQ right now (max 2, or
        # 5 with premium), surfaced on the dashboard, distinct from self.queue
        # which is the bot's full planned build order.
        self.queue_count_ingame = existing_queue
        # ... and what those jobs are, in queue order, for the dashboard.
        self.queue_ingame = Extractor.building_queue(main_data)
        if existing_queue == 0:
            self.waits = []
            self.waits_building = []
        if self.is_queued():
            self.logger.info(
                "No build operation was executed: queue full, %d left", len(self.queue)
            )
            return False
        if not build:
            return False

        if existing_queue != 0 and existing_queue != len(self.waits):
            self.adopt_ingame_queue()
        if existing_queue != 0 and existing_queue != len(self.waits):
            if existing_queue > 1:
                self.logger.warning(
                    "Building queue out of sync, waiting until %d manual actions are finished!",
                    existing_queue
                )
                return True
            else:
                self.logger.info(
                    "Just 1 manual action left, trying to queue next building"
                )

        if existing_queue == 1:
            r = self.max_queue_len - 1
        else:
            r = self.max_queue_len - len(self.waits)
        for x in range(r):
            result = self.get_next_building_action()
            if not result:
                self.logger.info(
                    "No build more operations where executed (%d current, %d left)",
                    len(self.waits), len(self.queue)
                )
                return False
        # Check for instant build after putting something in the queue
        main_data = self.wrapper.get_action(village_id=self.village_id, action="main")
        if self.complete_actions(main_data.text):
            self.can_build_three_min = True
            return self.start_update(build=build, set_village_name=set_village_name)
        return True

    def complete_actions(self, text):
        """
        Automatically finish a building if the world allows it
        TODO: add premium options to lower build costs
        """
        res = re.search(
            r'(?s)(\d+),\s*\'BuildInstantFree.+?data-available-from="(\d+)"', text
        )
        if res and int(res.group(2)) <= time.time():
            quickbuild_url = f"game.php?village={self.village_id}&screen=main&ajaxaction=build_order_reduce"
            quickbuild_url += f"&h={self.wrapper.last_h}&id={res.group(1)}&destroy=0"
            result = self.wrapper.get_url(quickbuild_url)
            self.logger.debug("Quick build action was completed, re-running function")
            return result
        return False

    def adopt_ingame_queue(self):
        """Take over the jobs already in the in-game HQ queue as our own waits.

        The waits are only in memory, so after a restart (or when a job was
        queued by hand) the bot saw a queue it did not place and sat idle until
        every job had finished, leaving a free slot unused. The queue page says
        when each job is done, which is all a wait is. Left untouched when the
        page gave no finish time for a job - the old wait-it-out still applies.
        """
        jobs = self.queue_ingame or []
        ready = [job.get("ready_at") for job in jobs]
        if not jobs or any(not r for r in ready):
            return
        self.waits = sorted(float(r) for r in ready)
        self.logger.info(
            "Building queue: taking over %d queued job(s) the bot did not place "
            "(restart or manual)", len(jobs)
        )

    def queued_level(self, building):
        """The level a building reaches once the in-game queue is done."""
        level = int(self.levels.get(building, 0))
        for job in self.queue_ingame or []:
            if job.get("building") == building and job.get("level"):
                level = max(level, int(job["level"]))
        return level

    def put_wait(self, wait_time):
        """
        Puts an item in the active building queue
        Blocking entries until the building is completed
        """
        self.is_queued()
        if len(self.waits) == 0:
            f_time = time.time() + wait_time
            self.waits.append(f_time)
            return f_time
        else:
            lastw = self.waits[-1]
            f_time = lastw + wait_time
            self.waits.append(f_time)
            self.logger.debug("Building finish time: %s", str(f_time))
            return f_time

    def is_queued(self):
        """
        Checks if a building is already queued
        """
        if len(self.waits) == 0:
            return False
        for w in list(self.waits):
            if w < time.time():
                self.waits.pop(0)
        return len(self.waits) >= self.max_queue_len

    def has_enough(self, build_item):
        """
        Checks if there are enough resources to queue a building
        """
        if (
                build_item["iron"] > self.resman.storage
                or build_item["wood"] > self.resman.storage
                or build_item["stone"] > self.resman.storage
        ):
            build_data = "storage:%d" % (int(self.levels["storage"]) + 1)
            if (
                    len(self.queue)
                    and "storage"
                    not in [x.split(":")[0] for x in self.queue[0: self.max_lookahead]]
                    and int(self.levels["storage"]) != 30
            ):
                self.queue.insert(0, build_data)
                self.logger.info(
                    "Adding storage in front of queue because queue item exceeds storage capacity"
                )

        r = True
        if build_item["wood"] > self.game_state["village"]["wood"]:
            req = build_item["wood"] - self.game_state["village"]["wood"]
            self.resman.request(source="building", resource="wood", amount=req)
            r = False
        if build_item["stone"] > self.game_state["village"]["stone"]:
            req = build_item["stone"] - self.game_state["village"]["stone"]
            self.resman.request(source="building", resource="stone", amount=req)
            r = False
        if build_item["iron"] > self.game_state["village"]["iron"]:
            req = build_item["iron"] - self.game_state["village"]["iron"]
            self.resman.request(source="building", resource="iron", amount=req)
            r = False
        if build_item["pop"] > (
                self.game_state["village"]["pop_max"] - self.game_state["village"]["pop"]
        ):
            req = build_item["pop"] - (
                    self.game_state["village"]["pop_max"]
                    - self.game_state["village"]["pop"]
            )
            self.resman.request(source="building", resource="pop", amount=req)
            r = False
        if not r:
            self.logger.debug(f"Requested resources: {self.resman.requested}")
        return r

    def get_level(self, building):
        """
        Gets a building level
        """
        if building not in self.levels:
            return 0
        return self.levels[building]

    def readable_ts(self, seconds):
        """
        Makes stuff more human
        """
        seconds -= time.time()
        seconds = seconds % (24 * 3600)
        hour = seconds // 3600
        seconds %= 3600
        minutes = seconds // 60
        seconds %= 60

        return "%d:%02d:%02d" % (hour, minutes, seconds)

    def get_next_building_action(self, index=0):
        """
        Calculates the next best possible building action
        """
        if self.hold_for_scavenge:
            self.logger.info("Holding building: prioritising a pending scavenge unlock")
            return False

        if index >= len(self.queue) or index >= self.max_lookahead:
            self.logger.debug("Not building anything because insufficient resources or index out of range")
            return False

        queue_check = self.is_queued()
        if queue_check:
            self.logger.debug("Not building because of queued items: %s", self.waits)
            return False

        # Farm gets bumped to the front of the queue either reactively (the next
        # building does not fit the remaining population) or proactively once
        # population usage crosses farm_priority_pop_pct (0 = off).
        need_farm = bool(self.resman and self.resman.in_need_of("pop"))
        reason = "low on pop"
        if not need_farm and self.farm_priority_pop_pct:
            pop = self.game_state["village"].get("pop", 0)
            pop_max = self.game_state["village"].get("pop_max", 0)
            if pop_max and (pop / pop_max) * 100 >= self.farm_priority_pop_pct:
                need_farm = True
                reason = "pop %d/%d at/over %d%% threshold" % (
                    pop, pop_max, self.farm_priority_pop_pct
                )

        if need_farm:
            # Count a farm level already in the in-game queue, or the entry
            # would be dropped as done right after it was put in front
            farm_level = self.queued_level("farm")
            build_data = "farm:%d" % (farm_level + 1)
            if (
                    len(self.queue)
                    and "farm"
                    not in [x.split(":")[0] for x in self.queue[0: self.max_lookahead]]
                    and farm_level < 30
            ):
                self.queue.insert(0, build_data)
                self.logger.info("Adding farm in front of queue (%s)", reason)
                return self.get_next_building_action(0)

        if len(self.queue):
            entry = self.queue[index]
            entry, min_lvl = entry.split(":")
            min_lvl = int(min_lvl)
            # Already reached, or already in the in-game queue (also when that
            # job was placed before a restart or by hand) -> done
            if min_lvl <= max(self.levels[entry], self.queued_level(entry)):
                self.queue.pop(index)
                return self.get_next_building_action(index)
            if entry not in self.costs:
                self.logger.debug("Ignoring %s because not yet available", entry)
                return self.get_next_building_action(index + 1)
            check = self.costs[entry]
            if "max_level" in check and min_lvl > check["max_level"]:
                self.logger.debug(
                    "Removing entry %s because max_level exceeded", entry
                )
                self.queue.pop(index)
                return self.get_next_building_action(index)
            if check["can_build"] and self.has_enough(check) and "build_link" in check:
                queue = self.put_wait(check["build_time"])
                self.logger.info(
                    "Building %s %d -> %d (finishes: %s)"
                    % (
                        entry,
                        self.levels[entry],
                        self.levels[entry] + 1,
                        self.readable_ts(queue),
                    )
                )
                self.wrapper.reporter.report(
                    self.village_id,
                    "TWB_BUILD",
                    "Building %s %d -> %d (finishes: %s)"
                    % (
                        entry,
                        self.levels[entry],
                        self.levels[entry] + 1,
                        self.readable_ts(queue),
                    ),
                )
                self.levels[entry] += 1
                response = self.wrapper.get_url(
                    check["build_link"].replace("amp;", ""), action=True)
                if response is None:
                    # Not known to be built (captcha, network error), so not
                    # counted. The next run reads the real queue off the page
                    # and builds it then, unless it did get through after all.
                    self.levels[entry] -= 1
                    self.waits.remove(queue)
                    self.logger.warning(
                        "Building %s did not go through, trying again next cycle", entry)
                    return False
                if self.can_build_three_min:
                    # Wait some random time
                    time.sleep(random.randint(3, 7) / 10)
                    result = self.complete_actions(text=response.text)
                    if result:
                        # Remove first item from the queue
                        self.queue.pop(0)
                        index -= 1
                    # Building was completed, queueing another
                self.game_state = Extractor.game_state(response)
                self.costs = Extractor.building_data(response)
                # Trigger function again because game state is changed
                self.costs = self.create_update_links(self.costs)
                if self.resman and "building" in self.resman.requested:
                    # Build something, remove request
                    self.resman.requested["building"] = {}
                return True
            else:
                return self.get_next_building_action(index + 1)
