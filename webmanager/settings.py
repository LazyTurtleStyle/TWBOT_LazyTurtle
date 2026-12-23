"""Every setting of the dashboard: its name, help text, unit, page and level.

This is the only place that knows them. The pages are built from it, so is the
search, and saving checks against it. To add a setting, add one line to the
block of its feature and a default to config.example.json. A setting that is
missing here is not lost: it shows up under Advanced on the page of its section.

`village_template.*` settings exist once per village as well. The template holds
the value for all villages; a village with another value differs on purpose.
"""
import collections
import copy
import json
import os

EXAMPLE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.example.json")
VILLAGE = "village_template."

# Not settings: the bot's own version, and what villages differ in.
NOT_SETTINGS = ("build", "villages")
# Settings the bot no longer reads. Older configs still carry them.
RETIRED = {VILLAGE + "evacuate_fragile_units_on_attack", VILLAGE + "support_others",
           VILLAGE + "support_others_factor", VILLAGE + "support_others_max_villages",
           VILLAGE + "request_support_on_attack", "units.manage_defence"}

BLOCKS = collections.OrderedDict()
SETTINGS = collections.OrderedDict()


class Setting:
    """One setting. `kind` says how it is edited, `own` that it is personal
    information, so being unlike the example means nothing."""

    def __init__(self, level, key, name, help, unit="", kind=None, options=None,
                 default=None, confirm="", own=False):
        self.level, self.key, self.name, self.help = level, key, name, help
        self.unit, self.options, self.confirm, self.own = unit, options, confirm, own
        self.fallback, self._kind = default, kind
        self.block = None

    @property
    def per_village(self):
        return self.key.startswith(VILLAGE)

    @property
    def default(self):
        return copy.deepcopy(lookup(example(), self.key, self.fallback))

    @property
    def kind(self):
        if self._kind:
            return self._kind
        if self.options:
            return "select"
        value = self.default
        if isinstance(value, bool):
            return "switch"
        if isinstance(value, (int, float)):
            return "number"
        return "list" if isinstance(value, list) else "json" if isinstance(value, dict) else "text"


def basic(key, name, help, **more):
    return Setting("basic", key, name, help, **more)


def advanced(key, name, help, **more):
    return Setting("advanced", key, name, help, **more)


def block(id, page, pane, title, text, main, settings):
    BLOCKS[id] = {"id": id, "page": page, "pane": pane, "title": title, "text": text,
                  "main": main, "settings": settings}
    for setting in settings:
        setting.block = id
        SETTINGS[setting.key] = setting


def define():
    block("farming", "/farms", "barbs", "Farming",
          "Attacks nearby barbarian villages again and again for their resources.", main="farms.farm", settings=[
        basic("farms.farm", "Farm barbarian villages",
              "Switch for farming in all villages."),
        basic("farms.template_id_scout", "Scout template number (A)",
              "Number of your in-game Farm Assistant template A. The bot sends it when it has no recent report.",
              kind='number'),
        basic("farms.template_id_minimal", "Farm template number (B)",
              "Number of your in-game template B. Sent when a report is too old to trust its loot.",
              kind='number'),
        basic("farms.template_minimal_troops", "Troops in farm template B",
              "Fill in exactly what template B sends in the game. The bot uses it to judge whether a wall is too risky.",
              kind='troops', own=True),
        basic("farms.max_farms", "Villages to check per round",
              "Nearest villages first. More villages means more requests per round.",
              unit='villages'),
        basic("farms.search_radius", "Search distance",
              "Villages further away than this are never farmed.",
              unit='fields'),
        basic("farms.default_away_time", "Wait before farming the same village again",
              "1800 seconds is half an hour.",
              unit='seconds'),
        advanced("farms.full_loot_away_time", "Wait after a full haul",
              "For villages that filled your troops last time. Normally shorter.",
              unit='seconds'),
        advanced("farms.low_loot_away_time", "Wait after little loot",
              "For villages that gave little. Normally longer.",
              unit='seconds'),
        advanced("farms.min_points", "Smallest target",
              "Targets with this many points or fewer are skipped.",
              unit='points'),
        advanced("farms.max_points", "Largest target",
              "Targets with this many points or more are skipped.",
              unit='points'),
        advanced("farms.attack_higher_points", "Also farm villages bigger than your own",
              "Off: a target that is as big as the sending village, or bigger, is skipped."),
        advanced("farms.find_player_owned", "Farm player villages too",
              "No effect: the bot never reads it. Use the Player farms tab, or extra villages to farm below."),
        advanced("farms.minimal_loss_tolerance", "Skip a farm that would cost this many troops",
              "A number of troops, not a percentage. 0.5 means: skip it when the wall is expected to kill half a unit or more.",
              unit='troops'),
        advanced("farms.wall_farm_max_wall", "Send a bigger farm instead, up to wall level",
              "When a wall is too risky for template B, scout first and send a bigger farm that fits the loot. 0 is off.",
              unit='level'),
        advanced("farms.report_freshness_hours", "Trust loot in a report for",
              "Within this time the bot sends exactly enough troops for the loot in the report.",
              unit='hours'),
        advanced("farms.report_max_age_hours", "Scout again after",
              "An older report is ignored and the village is scouted again.",
              unit='hours'),
        advanced("farms.stale_report_minimal", "Farm with B on an old report instead of scouting",
              "Saves a separate scout. Only works when template B includes a scout."),
        advanced("farms.lost_scout_retry_hours", "Leave a village alone after a lost scout",
              "A scout that died means somebody is defending there.",
              unit='hours'),
        advanced("farms.max_kind_refusals", "Stop a round after this many refused sends",
              "The game refuses a send when the troops are gone. The bot then stops that type of farm for this round.",
              unit='times'),
        advanced("farms.light_reports", "Read green reports from the list",
              "Records green farm reports from the list without opening each one. Saves many requests."),
        advanced("farms.light_report_intel_hours", "Open a scout report again after",
              "With the setting above on, a report with a scout is still opened when your newest scouting is older than this.",
              unit='hours'),
        advanced("farms.forced_peace_times", "Periods without attacks",
              "No farms are sent in these periods, for example during Christmas peace.",
              kind='periods'),
        advanced("bot.farm_prune_days", "Forget unused targets after",
              "Targets you have not attacked for this long are forgotten. 0 never forgets. Unsafe villages are always kept.",
              unit='days'),
        advanced("village_template.farm_enabled", "Farm from this village",
              "Off keeps this village's troops home. Scavenging and building go on."),
        advanced("village_template.scout_first", "Scout before the first farm",
              "No effect: the bot never reads it. A target without a recent report is always scouted first."),
        advanced("village_template.additional_farms", "Extra villages to farm",
              "Village numbers, separated by commas. Player villages listed here are farmed too."),
    ]),
    block("night", "/farms", "barbs", "Night farming",
          "Sends fewer, bigger farms while you sleep.", main="farms.night_farm.enabled", settings=[
        basic("farms.night_farm.enabled", "Bigger farms at night",
              "Switch for the bigger night farms."),
        basic("farms.night_farm.minimal", "Troops in template B at night",
              "The bot changes template B in the game at night and puts the day troops back in the morning.",
              kind='troops'),
        advanced("farms.night_farm.start", "Night starts at",
              "Server time.",
              unit='hour'),
        advanced("farms.night_farm.end", "Night ends at",
              "May be after midnight.",
              unit='hour'),
        advanced("farms.night_farm.wait_factor", "Wait this many times longer at night",
              "With 3, a village that normally rests 30 minutes rests 90 minutes at night.",
              unit='times'),
    ]),
    block("scavenging", "/farms", "scavenge", "Scavenging",
          "Sends idle troops out to collect resources.", main="farms.scavenge", settings=[
        basic("farms.scavenge", "Scavenge with idle troops",
              "Switch for scavenging in all villages. Off stops every kind of scavenging."),
        basic("village_template.gather_enabled", "Scavenge in this village",
              "Sends the troops that are idle after farming."),
        basic("village_template.gather_selection", "Scavenging options to use",
              "1 uses only the best option, 4 uses all of them.",
              options=[(1, '1, best only'), (2, '2'), (3, '3'), (4, '4, all unlocked')]),
        basic("village_template.gather_exclude_units", "Units that scavenge",
              "Units that are off stay home, for example light cavalry for farming.",
              kind='units_off'),
        basic("village_template.gather_when_attacked", "Keep scavenging under attack",
              "Off keeps troops home to defend while an attack is coming."),
        basic("village_template.gather_night_consolidate", "One long run at night",
              "Sends everything on one long trip instead of several short ones."),
        advanced("village_template.gather_night_start", "Night run starts at",
              "Only used with one long run at night. Server time.",
              unit='hour'),
        advanced("village_template.gather_night_end", "Troops back by",
              "The trip is sized to be back by then.",
              unit='hour'),
        advanced("village_template.gather_night_min_hours", "Shortest night run",
              "With less time left than this, the bot sends normal runs instead.",
              unit='hours', default=5),
        advanced("village_template.advanced_gather", "Split troops for the best yield",
              "Divides troops so all runs finish at about the same time."),
        advanced("farms.gather_group_policies", "Rules per village group",
              "Per in-game group: never, pause under attack, or always. A group rule beats the village's own setting.",
              kind='custom'),
        advanced("village_template.scavenge_unlock_enabled", "Unlock new options automatically",
              "One option at a time, lowest first, at the headquarters levels below."),
        advanced("village_template.prioritize_scavenge_unlock", "Save up for an unlock before building",
              "Waits with building until the unlock is paid."),
        advanced("village_template.scavenge_unlock_hq_1", "Unlock option 1 at headquarters level",
              "The first option is nearly free, so an early level is fine.",
              unit='level'),
        advanced("village_template.scavenge_unlock_hq_2", "Unlock option 2 at headquarters level",
              "Only used when options are unlocked automatically.",
              unit='level'),
        advanced("village_template.scavenge_unlock_hq_3", "Unlock option 3 at headquarters level",
              "Only used when options are unlocked automatically.",
              unit='level'),
        advanced("village_template.scavenge_unlock_hq_4", "Unlock option 4 at headquarters level",
              "Expensive. Wait until the warehouse can hold the costs.",
              unit='level'),
    ]),
    block("mass", "/farms", "mass", "Mass scavenging",
          "Scavenges with a whole village group in one go, on its own clock.", main="farms.mass_scavenge.enabled", settings=[
        basic("farms.mass_scavenge.enabled", "Scavenge a whole group at once",
              "While this is on, only the chosen group scavenges. All other villages keep their troops home."),
        basic("farms.mass_scavenge.group", "Village group",
              "Only villages in this group scavenge. All others keep their troops home.",
              kind='group_name'),
        basic("farms.mass_scavenge.units", "Units to send",
              "The first unit fills the most valuable option first.",
              kind='units'),
        basic("farms.mass_scavenge.runtime_off_hours", "Attack villages back after",
              "For villages that mostly send axes, light cavalry or mounted archers.",
              unit='hours'),
        basic("farms.mass_scavenge.runtime_def_hours", "Defence villages back after",
              "For all other villages in the group.",
              unit='hours'),
        advanced("farms.mass_scavenge.keep_home", "Troops that stay home, per village",
              "Held back in every village of the group.",
              kind='troops'),
        advanced("farms.mass_scavenge.options", "Options to use",
              "Leave a number out to keep that option free.",
              kind='numbers'),
        advanced("farms.mass_scavenge.prioritise_high_option", "Fill the best option first",
              "Off spreads the troops evenly when there are plenty."),
        advanced("farms.mass_scavenge.interval_minutes", "Run every",
              "Only during the bot's active hours.",
              unit='minutes'),
        advanced("farms.mass_scavenge.jitter_minutes", "Random spread",
              "Shifts every run a little.",
              unit='minutes'),
        advanced("farms.mass_scavenge.skip_under_attack", "Skip villages under attack",
              "Troops stay home in a village with an incoming attack."),
        advanced("farms.mass_scavenge.night_consolidate", "One long run before the night",
              "Sends one long run just before the active hours end."),
        advanced("farms.mass_scavenge.night_hours", "Length of the night run",
              "About as long as you are away.",
              unit='hours'),
        advanced("farms.mass_scavenge.night_lead_minutes", "Send the night run this long before bedtime",
              "The bot has to send the run before it goes to sleep. This is how early it may do that.",
              unit='minutes'),
    ]),
    block("players", "/farms", "players", "Player farms",
          "Farms player villages you know are empty, and stops when a run goes wrong.", main="farms.player_farm", settings=[
        basic("farms.player_farm", "Farm the villages on the list",
              "Switch for the list of player villages.",
              default=True),
        basic("farms.player_farm_night_skip", "Pause between 23:00 and 08:00",
              "No attacks on players at night.",
              default=True),
        advanced("farms.player_farm_priority", "Send these before barbarian farms",
              "Gives your list first claim on the light cavalry.",
              default=True),
        advanced("farms.player_farm_jitter", "Random spread on the interval (0.10 = 10%)",
              "0.10 turns every 100 minutes into 90 to 110 minutes.",
              default=0.1),
    ]),
    block("shaper", "/farms", "shaper", "Barb shaper",
          "Breaks walls of barbarian villages with rams, so farming costs fewer troops.", main="farms.barb_shaper", settings=[
        basic("farms.barb_shaper", "Break walls of barbarian villages",
              "Switch for sending rams and axes to break walls."),
        basic("farms.shaper_min_wall", "Only walls above level",
              "With 2, only walls of level 3 and higher are broken.",
              unit='level'),
        basic("farms.shaper_loss_tolerance", "Most troops to lose per attack",
              "Judged with the worst possible luck. More axes are added until it fits.",
              unit='troops'),
        basic("farms.shaper_max_sends", "Attacks per village per round",
              "More attacks break walls faster, but use more rams and axes at once.",
              unit='attacks'),
        advanced("farms.shaper_ram_reserve", "Rams that stay home",
              "These are never used for breaking walls.",
              unit='rams'),
        advanced("farms.shaper_share_axes", "Use axes that scavenging also uses",
              "Off keeps this feature idle while axes scavenge."),
        advanced("farms.shaper_axe_cap", "Most axes per village per round",
              "0 is no limit. Below 20 nothing is sent.",
              unit='axes'),
        advanced("farms.shaper_max_travel_hours", "Longest trip, one way",
              "0 is no limit. Rams set the speed.",
              unit='hours'),
    ]),
    block("scheduler", "/attacks", "scheduler", "Scheduler",
          "Sends the commands you plan at exactly the right moment.", main=None, settings=[
        basic("bot.scheduled_attacks", "Send planned commands",
              "Off: planned attacks and supports stay in the list and are not sent. Works after a restart of the bot."),
        advanced("bot.sched_prestage_seconds", "Prepare a command this early",
              "The bot opens the rally point this long before the command has to leave, so only the last click is left.",
              unit='seconds'),
        advanced("bot.sched_lead_seconds", "Send earlier to make up for network delay",
              "Added to the delay the bot measures itself. Leave it at 0 unless commands land late every time.",
              unit='seconds'),
    ]),
    block("nobles", "/attacks", "noble", "Noble barb",
          "Takes over barbarian villages with your nobles, one job at a time.", main="farms.noble_barb", settings=[
        basic("farms.noble_barb", "Noble barbarian villages from the list",
              "Off holds every job on the Noble barb list. The jobs stay armed."),
        advanced("farms.noble_focus_fire", "Finish one target before the next",
              "Off spreads the nobles, so several villages go down at once and none is finished first."),
        advanced("farms.noble_escort_reserve", "Keep escort troops home for nobles",
              "Farming, scavenging and wall breaking leave the nobles and their escort alone when a noble job is ready to go."),
        advanced("bot.noble_check_seconds", "Check noble jobs every",
              "How often the bot looks whether a noble job can go. At least 60. Works after a restart of the bot.",
              unit='seconds', default=300),
    ]),
    block("incoming", "/defense", "overview", "Incoming attacks",
          "Watches for attacks on your villages and tells you when they land.", main="bot.incoming_check", settings=[
        basic("bot.incoming_check", "Watch for incoming attacks",
              "Reads the list of incoming attacks on its own schedule, separate from the normal rounds."),
        basic("bot.incoming_check_min", "Check at least every",
              "300 is five minutes. Lower finds attacks sooner and guesses the unit better, but costs more requests.",
              unit='seconds'),
        basic("bot.incoming_check_max", "Check at most every",
              "The bot picks a random moment between this and the shortest time.",
              unit='seconds'),
    ]),
    block("dodge", "/defense", "dodge", "Dodge",
          "Takes troops out of a village just before a marked attack lands.", main="defence.dodge", settings=[
        basic("defence.dodge", "Dodge marked attacks",
              "Takes all troops out just before a marked attack lands and brings them back right after. Off: nothing leaves, but troops that are already out still come home."),
        basic("defence.dodge_trigger", "Text that marks an attack to dodge",
              "Rename an attack in the game so its name contains this text. Capitals do not matter."),
        basic("defence.dodge_leave_before_seconds", "Leave before the hit",
              "At least 30. Shorter keeps troops home longer but leaves less time to try again.",
              unit='seconds'),
        advanced("defence.dodge_return_after_seconds", "Home after the hit",
              "Counted from the last marked attack.",
              unit='seconds'),
        advanced("defence.dodge_merge_seconds", "Combine attacks that land within",
              "Marked attacks this close together are dodged in one trip.",
              unit='seconds'),
        advanced("defence.dodge_keep_trigger", "Text for dodging with a blocker left home",
              "Attacks with this text are dodged too, but a few troops stay home to stop fakes."),
        advanced("defence.dodge_keep_spear", "Spears in the blocker",
              "With fewer at home, all of them stay.",
              unit='spears'),
        advanced("defence.dodge_keep_sword", "Swords in the blocker",
              "With fewer at home, all of them stay.",
              unit='swords'),
        advanced("defence.dodge_keep_spy", "Scouts in the blocker",
              "Also stops enemy scouts.",
              unit='scouts'),
    ]),
    block("snipes", "/defense", "snipe", "Snipes",
          "Sends the snipes and cancel-snipes you arm.", main=None, settings=[
        advanced("bot.snipe", "Run the snipes you arm",
              "Off: snipes you arm on the Snipe tab are not sent. Works after a restart of the bot.",
              default=True),
        advanced("bot.csnipe", "Run the cancel-snipes you arm",
              "Off: cancel-snipes you arm are not sent. Works after a restart of the bot.",
              default=True),
        advanced("bot.snipe_presend_sync", "Measure the clock again just before sending",
              "Reads the server clock again about 2 seconds before a snipe. In tests this made snipes less accurate, so it is normally off. Works after a restart.",
              default=False),
        advanced("bot.snipe_rename_format", "Name given to a snipe that holds",
              "New name for your support after a snipe that holds. Use {x}, {y} and {ms}. Empty leaves the name alone. Works after a restart.",
              default='{x}|{y} [{ms} ms]'),
    ]),
    block("villages", "/villages", "settings", "All villages",
          "What happens with new villages and their names.", main=None, settings=[
        basic("bot.add_new_villages", "Manage new villages automatically",
              "A village you conquer gets the settings below and is managed from the next round."),
        basic("village_template.managed", "Bot manages this village",
              "Off: the bot leaves the village completely alone."),
        advanced("bot.auto_set_village_names", "Rename villages in the game",
              "Gives villages a number in the order of the list. When you lose a village, all villages after it get a new number in the game."),
        advanced("bot.village_name_template", "Name pattern",
              "{num} becomes the number."),
        advanced("bot.village_name_number_length", "Digits in the number",
              "With 3, the first village is 001.",
              unit='digits'),
        advanced("bot.village_name_number_start", "First number",
              "The number of the first village in the list."),
    ]),
    block("building", "/building", "settings", "Building",
          "Builds your villages step by step from a template.", main="building.manage_buildings", settings=[
        basic("building.manage_buildings", "Build automatically",
              "Switch for building in all villages."),
        basic("village_template.building", "Building template",
              "The list of steps to build. Off builds nothing. Edit the lists on the Templates tab.",
              kind='builder'),
        basic("building.max_queued_items", "Jobs in the queue (2, or 5 with premium)",
              "How many jobs the bot keeps in the queue of the game.",
              unit='jobs'),
        basic("building.farm_priority_pop_pct", "Build a farm when this full",
              "Builds a farm before it is needed, once this much of the population room is used. 0 waits until a building is really blocked.",
              unit='%'),
        advanced("village_template.farm_priority_pop_pct", "Build a farm when this full, this village",
              "-1 follows the setting for the whole account above. 0 is off.",
              unit='%'),
        advanced("building.max_lookahead", "Steps to look ahead in the template",
              "When the next step costs too much, the bot may take a later one. This is how far ahead it looks.",
              unit='steps'),
        advanced("building.default", "Template when a village has none",
              "Only used when a village has no template of its own.",
              kind='builder'),
    ]),
    block("recruitment", "/recruitment", "settings", "Recruitment",
          "Recruits and researches troops from a template.", main="units.recruit", settings=[
        basic("units.recruit", "Recruit automatically",
              "Switch for recruiting in all villages."),
        basic("village_template.units", "Troop template",
              "How many troops of each kind to keep, step by step. Off recruits nothing. Edit it on the Templates tab.",
              kind='troops_template'),
        basic("units.batch_size", "Most units per order",
              "Higher recruits faster and ties up more resources at once. Raise it later in the game.",
              unit='units'),
        basic("units.upgrade", "Research automatically",
              "Researches the levels in the troop template at the smithy."),
        basic("village_template.snobs", "Nobles to make",
              "Mints coins or stores resources and makes nobles until there are this many. Needs an academy. 0 makes none.",
              unit='nobles'),
        advanced("village_template.prioritize_building", "Building goes before recruiting",
              "No recruiting while the next building cannot be paid."),
        advanced("village_template.prioritize_snob", "Nobles go before recruiting",
              "No recruiting while the next noble cannot be paid."),
        advanced("units.randomize_unit_queue", "Vary the order of units",
              "Recruits the kinds in a different order every round, so one kind does not take everything."),
        advanced("units.remove_manual_queued", "Cancel recruitment you queued by hand",
              "Clears orders you placed by hand when they are in the way of the template."),
        advanced("units.default", "Template when a village has none",
              "Only used when a village has no template of its own.",
              kind='troops_template'),
    ]),
    block("flags", "/flags", "", "Flags",
          "Puts your flags on the right villages.", main="flags.manage", settings=[
        basic("flags.manage", "Manage flags",
              "Off: the bot only reads your flags and never moves one."),
        basic("flags.auto_assign", "Apply the plan every day",
              "Applies the plan once a day, in the first round of the active hours. Off: only when you press Apply."),
        basic("village_template.flag_type", "Flag when no group rule fits",
              "For villages that no rule on this page covers.",
              options=[(0, 'No flag'), (1, 'Resources'), (2, 'Recruitment'), (3, 'Attack'), (4, 'Defence'), (5, 'Luck'), (6, 'Population'), (7, 'Coin costs'), (8, 'Haul')]),
        advanced("flags.keep_manual", "Leave flags you placed by hand",
              "A flag of another kind than planned is left alone, for example an attack flag for an operation."),
        advanced("flags.upgrade_only", "Only swap for a better flag",
              "Off sorts the levels again by village size every time, which also moves good flags away."),
        advanced("flags.min_upgrade_levels", "Swap from this many levels better",
              "A swap blocks the village's flag for 24 hours, so small steps are often not worth it.",
              unit='levels'),
        advanced("flags.auto_upgrade", "Combine three spare flags",
              "Turns three spare flags of the same kind and level into one of the next level. Flags on a village are never used."),
        advanced("flags.max_reads_per_run", "Flag pages read per round",
              "Only matters for the first round on a big account. The rest follows in later rounds.",
              unit='pages'),
    ]),
    block("manager", "/account_manager", "", "Account manager",
          "Lets the premium Account Manager of the game do the work.", main="account_manager.enabled", settings=[
        basic("account_manager.enabled", "Use the in-game Account Manager",
              "For accounts with the premium Account Manager. Off: the bot does everything itself and the three choices below are ignored."),
        basic("account_manager.building", "It does the building",
              "The bot stops building."),
        basic("account_manager.recruiting", "It does the recruiting",
              "The bot stops recruiting."),
        basic("account_manager.research", "It does the research",
              "The bot stops researching."),
        basic("account_manager.auto_setup", "Re-apply templates every morning",
              "Templates run out after a few days. This applies the plan on this page again in the first round of every day."),
    ]),
    block("trading", "/market", "resources", "Trading",
          "Trades resources with other players when a village is short.", main="market.auto_trade", settings=[
        basic("market.auto_trade", "Trade with other players",
              "Places and accepts offers on the market for resources a village is short of."),
        basic("market.max_trade_amount", "Largest offer",
              "One merchant carries 1000.",
              unit='resources'),
        basic("market.trades_per_hour", "Trades per hour, per village",
              "2 is one trade every half hour. 0 uses the old setting under Advanced.",
              unit='trades'),
        advanced("market.trade_round_to_1000", "Only whole thousands",
              "Other players skip offers that leave a merchant half empty. Your first village may also offer 500 while its warehouse is under 10,000."),
        advanced("market.max_trade_duration", "Longest trade",
              "Offers that need a longer trip are not placed or accepted.",
              unit='hours'),
        advanced("market.auto_remove", "Remove old offers of the bot",
              "Removes the bot's own offers once they are older than the longest trade. Offers you placed yourself stay."),
        advanced("market.trade_multiplier", "Allow uneven trades",
              "Only for worlds that allow offers of unequal size."),
        advanced("market.trade_multiplier_value", "Uneven trade ratio (1.0 = equal)",
              "Above 1 you give more than you ask, so offers are taken sooner. Below 1 you give less."),
        advanced("market.trade_max_per_hour", "Hours between trades (old setting)",
              "Only used when trades per hour is 0.",
              unit='hours', default=1),
        advanced("market.trade_for_premium", "Offer leftovers for premium points (old way)",
              "The older way of selling, through normal market offers. The Premium points tab replaces it. Both this and the village setting must be on."),
        advanced("village_template.trade_for_premium", "Offer leftovers for premium points here (old way)",
              "Only works together with the account setting above."),
    ]),
    block("selling", "/market", "premium", "Watching and selling",
          "Watches the premium exchange and sells resources for points at a good price.", main="premium.track_market", settings=[
        basic("premium.track_market", "Watch the premium exchange",
              "Reads the prices of the premium exchange at random moments, only during the active hours."),
        basic("premium.sell", "Sell resources for premium points",
              "Sells right after a reading, when the price is good enough. Never spends points."),
        basic("premium.max_rate", "Start selling at or below (resources per point)",
              "Resources you pay for one point. The bot starts selling when the price is at or below this. 0 never sells that resource. The right number differs a lot per world.",
              kind='three'),
        basic("premium.keep_pct", "Keep in every warehouse",
              "Only what a village has above this is sold.",
              unit='%'),
        basic("premium.max_pp_per_day", "Most points sold per day",
              "The bot stops selling for the day when it reaches this.",
              unit='points'),
        basic("village_template.premium_sell", "Sell from this village",
              "Turn it off for a village that needs everything it makes."),
        advanced("premium.stop_rate", "Stop selling above (resources per point)",
              "Once it is selling, the bot goes on until the price passes this. 0 is the same as the start.",
              kind='three'),
        advanced("premium.sell_relative", "Follow the market price instead",
              "Compares the price with the middle price of the last 24 hours. The fixed prices are then only used while there is no history.",
              default=False),
        advanced("premium.sell_start_pct", "Start this far below the usual price",
              "Only used when following the market.",
              unit='%', default=20),
        advanced("premium.sell_stop_pct", "Stop this far below the usual price",
              "Only used when following the market.",
              unit='%', default=10),
        advanced("premium.sell_full_pct", "Sell at the usual price when this full",
              "A resource that fills this much of the warehouse no longer waits for a low price. 0 is off.",
              unit='%', default=0),
        advanced("premium.sell_overflow_pct", "Sell at any price when this full",
              "Sells it down by ten points, whatever the price, so nothing is lost. 0 is off.",
              unit='%', default=0),
        advanced("premium.sell_balanced", "Spread a sale over the resources",
              "Sells one merchant at a time, cheapest resource first, and keeps the three close together.",
              default=False),
        advanced("premium.sell_surplus_only", "Only sell above the village's average",
              "Keeps the cheapest resource from being sold out while the others pile up.",
              default=False),
        advanced("premium.skip_short", "Never sell what a village is short of",
              "Compared with the other two resources in the same village."),
        advanced("premium.track_min_minutes", "Read at least every",
              "The bot picks a random moment between this and the longest time.",
              unit='minutes'),
        advanced("premium.track_max_minutes", "Read at most every",
              "One page per reading, however many villages you have.",
              unit='minutes'),
    ]),
    block("buying", "/market", "premium", "Buying",
          "Buys resources with premium points, only at very good prices.", main="premium.buy", settings=[
        basic("premium.buy", "Buy resources with premium points",
              "Spends your premium points. Buys one resource per reading, only at very good prices.",
              default=False, confirm='The bot will spend your premium points on resources, up to the limit per day. Switch it on?'),
        basic("premium.buy_min_rate", "Only buy when a point gives at least",
              "Resources you get for one point. 0 never buys that resource.",
              kind='three', default={'wood': 0, 'stone': 0, 'iron': 0}),
        basic("premium.buy_max_pp_per_day", "Most points spent per day",
              "The bot never spends more than this in one day.",
              unit='points', default=100),
        advanced("premium.buy_max_pp_per_read", "Most points spent at once",
              "Limit for a single purchase.",
              unit='points', default=25),
        advanced("premium.buy_vs_median", "Only buy at this many times the usual price",
              "With 1.5, a point must give half as much again as it usually did in the last 24 hours.",
              unit='times', default=1.5),
        advanced("premium.buy_fill_pct", "Fill the warehouse up to",
              "Of the village that reads the exchange. Nothing is bought above this.",
              unit='%', default=90),
    ]),
    block("balancing", "/balancer", "", "Resource balancing",
          "Sends resources between your own villages.", main="balancer.enabled", settings=[
        basic("balancer.enabled", "Send resources between your villages",
              "Merchants carry resources from villages with plenty to villages that need them."),
        basic("balancer.boost_small", "Feed small villages",
              "Villages under the points limit below are filled up by the big ones."),
        basic("balancer.ratio_balance", "Even out wood, clay and iron",
              "A village with far too much iron sends it to villages that are short of iron, and the same for wood and clay."),
        basic("balancer.sender_min_points", "Villages send from",
              "Smaller villages never give anything away.",
              unit='points'),
        basic("balancer.receiver_max_points", "Villages receive up to",
              "Only for feeding small villages. Above this a village is no longer fed.",
              unit='points'),
        basic("balancer.target_fill_pct", "Fill the receiver up to",
              "Part of the receiver's own warehouse, so a small village never overflows.",
              unit='%'),
        basic("balancer.send_cooldown_minutes", "Wait between sends of a village",
              "This decides how often merchants go out.",
              unit='minutes'),
        advanced("balancer.sender_keep", "Sender keeps of each resource",
              "On top of what the sender needs for its own building and recruiting.",
              unit='resources'),
        advanced("balancer.min_send_amount", "Smallest send",
              "Stops merchants from walking nearly empty.",
              unit='resources'),
        advanced("balancer.ratio_margin_pct", "Even out from this difference",
              "A resource this far above the village's own average is given away, and this far below is filled up.",
              unit='%'),
        advanced("balancer.fill_mode", "How to split a send",
              "Both start with the resource the receiver has least of.",
              options=[('even', 'Lowest first, until it catches up'), ('biggest_gap', 'Lowest first, all the way up')]),
        advanced("balancer.target_order", "Who receives first",
              "Matters when there are not enough merchants for everyone.",
              options=[('nearest', 'Nearest village'), ('emptiest', 'Emptiest village')]),
        advanced("balancer.sender_order", "Who sends first",
              "Matters when several villages could help the same one.",
              options=[('nearest', 'Nearest village'), ('highest_points', 'Most points'), ('most_resources', 'Most to spare'), ('fullest', 'Fullest warehouse')]),
        advanced("balancer.max_sends_per_receiver", "Deliveries per village per period",
              "The period is the wait between sends above.",
              unit='deliveries'),
        advanced("balancer.reserve_merchants", "Merchants kept free for trading",
              "Raise it when trading on the market runs out of merchants.",
              unit='merchants'),
        advanced("balancer.use_transport_overview", "Read transports from one page",
              "Saves a request per send. Falls back to the market page when it cannot be read."),
        advanced("balancer.merchant_minutes_per_field", "Merchant speed (minutes per field)",
              "Leave it empty. The bot measures it. Too low makes it forget deliveries that are still walking.",
              unit='minutes', kind='number'),
    ]),
    block("minting", "/minting", "", "Coin minting",
          "Keeps one village stocked, so the game can mint coins there.", main="minting.enabled", settings=[
        basic("minting.enabled", "Keep one village stocked for coins",
              "Asks your other villages for resources, so the game can mint coins there. The bot never mints itself."),
        basic("minting.village", "Village that mints",
              "Put your coin flag there and turn on automatic minting in the game.",
              kind='village'),
        basic("minting.group", "Take resources from group",
              "Use a group when only your big villages should send.",
              kind='group'),
        basic("minting.keep", "Every sender keeps (per resource)",
              "Left behind in every village that sends, so it can go on building.",
              unit='resources'),
        advanced("minting.interval_minutes", "Ask for resources every",
              "Once an hour is enough. Merchants need time to arrive.",
              unit='minutes'),
        advanced("minting.ratio", "Resource mix",
              "Coin mix asks for exactly what a coin costs.",
              options=[('coin', 'Coin mix'), ('even', 'Equal amounts')]),
        advanced("minting.min_send", "Skip villages that can send less than",
              "Not worth a trip.",
              unit='resources'),
    ]),
    block("events", "/events", "", "Events",
          "Plays the event of the week for you.", main="events.auto_play", settings=[
        basic("events.auto_play", "Play the running event",
              "Uses the event energy every round, so the bar is never full for nothing."),
        basic("events.craft_priority", "Items to aim for",
              "Only for the anvil event. Rare metals are kept for the best item that needs them.",
              options=[('noble', 'Nobles and warehouse'), ('defense', 'Defence'), ('building', 'Building'), ('custom', 'My own list')]),
        advanced("events.option", "Choice to make",
              "auto takes the choice that is worth most at that moment. A number always takes that one."),
        advanced("events.craft_spare", "Craft with leftover metals",
              "Only for the anvil event. Every craft counts for the event pass and the daily ranking."),
        advanced("events.craft_items", "Your own list of items",
              "Only with your own list. Item numbers from the game, best first, with commas between them.",
              default=[]),
        advanced("events.craft_limits", "Most to make, per item",
              "Fill in the Max column of the anvil table on this page. Empty is no limit, 0 is never.",
              kind='custom', default={}),
    ]),
    block("reports", "/report_analysis", "", "Report analysis",
          "Finds enemy villages that lost their attack army and notes it on the map.", main=None, settings=[
        basic("report_analysis.min_units", "Counts as a big attack from",
              "A smaller attack is seen as a scout or a fake.",
              unit='troops'),
        basic("report_analysis.min_loss_pct", "Counts as dead from (% lost)",
              "An attack nearly always loses everything or almost nothing, so anything above 80 finds the same villages.",
              unit='%'),
        basic("report_analysis.rebuild_days", "Probably rebuilt after",
              "After this the page asks you to look again. 0 never assumes it is back.",
              unit='days'),
        advanced("report_analysis.alive_max_loss_pct", "Counts as alive up to (% lost)",
              "Everything between this and dead is left out, because it is unclear.",
              unit='%'),
        advanced("report_analysis.note_prefix", "Note for a dead attack army",
              "Written on the village in the game, with the kind of village and the date."),
        advanced("report_analysis.note_prefix_alive", "Note for a living attack army",
              "Written on the village in the game, with the last date it was seen."),
        advanced("report_analysis.note_rebuild", "Text before the rebuild date",
              "Comes in front of the expected date in the note."),
    ]),
    block("world", "/settings", "", "World",
          "Which world this is and what it has.", main=None, settings=[
        basic("server.endpoint", "Game address",
              "The address of the game for this world, up to game.php.", own=True),
        advanced("server.server", "World name",
              "Short name of the world, for example nl99.", own=True),
        advanced("server.server_on_twstats", "World is on TWStats",
              "The bot then reads world data from twstats.com."),
        advanced("world.knight_enabled", "World has the paladin",
              "The bot finds this out itself when it is not set.",
              kind='maybe'),
        advanced("world.quests_enabled", "World has quests (the bot finishes them)",
              "The bot finds this out itself when it is not set.",
              kind='maybe'),
        advanced("world.archers_enabled", "World has archers",
              "Adds archers and mounted archers to recruiting and scavenging."),
        advanced("world.building_destruction_enabled", "World has rams and catapults",
              "Off: rams and catapults are not recruited."),
        advanced("world.flags_enabled", "World has flags",
              "No effect on the bot. Only shown on the Flags page.",
              kind='maybe'),
        advanced("world.boosters_enabled", "World has boosters",
              "No effect on the bot.",
              kind='maybe'),
        advanced("world.trade_for_premium", "World has premium trading",
              "No effect on the bot. The real switches are on the Market page."),
    ]),
    block("timing", "/settings", "", "Timing",
          "When the bot works and how fast.", main=None, settings=[
        basic("bot.active_hours", "Active hours",
              "For example 6-23 or 5-23:30. Timed attacks, snipes and dodges go on outside these hours.",
              unit='hours'),
        basic("bot.active_delay", "Pause between rounds, active hours",
              "Lower looks at every village more often and sends more requests.",
              unit='seconds'),
        basic("bot.inactive_still_active", "Keep running outside active hours",
              "On: outside the active hours the bot goes on with a longer pause. Off: it sleeps until the active hours start again."),
        advanced("bot.inactive_delay", "Pause between rounds, other hours",
              "Only used when the bot keeps running outside the active hours.",
              unit='seconds'),
        advanced("bot.delay_factor", "Pause between actions (1 = normal, higher = slower)",
              "The bot waits 3 to 7 seconds between actions, times this number. Very low values can get you banned.",
              unit='times'),
        basic("bot.claim_daily_bonus", "Open the daily bonus chests",
              "Opens chests that are ready, once a day. Never spends premium points."),
        advanced("bot.light_villages", "Skip villages with nothing to do",
              "Villages without anything to do are updated from the overview pages, which saves many requests on a big account."),
        advanced("bot.light_full_visit_hours", "Visit a skipped village every",
              "Picks up what the overview does not show, such as quest rewards. 0 is never.",
              unit='hours'),
        advanced("bot.light_full_visits_per_pass", "Extra visits per round",
              "Spreads those visits over the day.",
              unit='visits'),
        advanced("bot.light_cycle_minutes", "Refresh skipped villages every",
              "Villages that farm or build keep the normal pace.",
              unit='minutes'),
        advanced("bot.dynamic_group_hours", "Re-read dynamic groups every",
              "Groups the bot uses itself are always read every hour. This is for the others, which only feed the filters here.",
              unit='hours'),
    ]),
    block("notifications", "/settings", "", "Notifications",
          "Sends you a Telegram message when something needs you.", main="notifications.enabled", settings=[
        basic("notifications.enabled", "Send Telegram messages",
              "Sends messages to a Telegram chat. The steps are below."),
        basic("notifications.token", "Telegram bot token",
              "You get it from @BotFather. Only shown as saved, never in full.",
              kind='secret'),
        basic("notifications.channel_id", "Telegram chat number",
              "Usually starts with -100. @getidsbot tells you the number."),
        advanced("notifications.label", "Text in front of every message",
              "Useful when several worlds use the same chat."),
        advanced("notifications.notify_session", "Session expired",
              "The bot was logged out, or it is logged in again. Best kept on."),
        advanced("notifications.notify_captcha", "Captcha waiting",
              "The game asks for a captcha, and the bot waits until you solve it. Best kept on."),
        advanced("notifications.notify_timed", "Timed command went wrong",
              "Troops that could not be called back, or a command that was missed or left late. Best kept on."),
        advanced("notifications.notify_attack", "Noble and snipe results",
              "How noble jobs, snipes and cancel-snipes ended."),
        advanced("notifications.notify_crash", "Bot crashed",
              "The bot stopped, or a village failed three rounds in a row."),
        advanced("notifications.notify_village", "Village lost or unreadable",
              "Also when the clock of this machine differs from the game."),
        advanced("notifications.notify_farm", "Player farm stopped",
              "A target on the Player farms list stopped itself."),
        advanced("notifications.notify_startup", "Bot started",
              "One message every time the bot starts."),
        advanced("notifications.captcha_reminder_hours", "Repeat a captcha reminder every",
              "Only during the active hours. 0 sends no reminders.",
              unit='hours'),
    ]),
    block("log", "/settings", "", "Log and storage",
          "What the bot keeps on this machine.", main=None, settings=[
        advanced("reporting.enabled", "Keep a log of what the bot does",
              "A list of actions for a file or database. This is not about battle reports."),
        advanced("reporting.connection_string", "Where the log goes",
              "file:// and a file name, or mysql:// with user, password and database."),
        advanced("bot.clean_reports", "Reports to keep (0 = all)",
              "Older reports are deleted. Every 1000 reports use about 3 MB of memory.",
              unit='reports'),
        advanced("bot.check_update", "Check for a new version at start",
              "Looks on GitHub for a newer version when the bot starts."),
    ]),
    block("session", "/session", "", "Browser",
          "The browser the bot pretends to be.", main=None, settings=[
        advanced("bot.user_agent", "Browser name the bot uses",
              "Must be the same browser your cookie comes from."),
    ]),

# Where a setting nobody described turns up, by its section in config.json.
HOME_OF = {"farms": "farming", VILLAGE[:-1]: "villages", "bot": "timing", "building": "building",
           "units": "recruitment", "flags": "flags", "account_manager": "manager",
           "market": "trading", "premium": "selling", "balancer": "balancing",
           "minting": "minting", "events": "events", "report_analysis": "reports",
           "defence": "dodge", "notifications": "notifications", "reporting": "log",
           "server": "world", "world": "world"}

_example = [None, None]


def example():
    """config.example.json, read again when it changes."""
    try:
        stamp = os.path.getmtime(EXAMPLE)
        if _example[0] != stamp:
            with open(EXAMPLE) as handle:
                _example[:] = [stamp, json.load(handle)]
    except (OSError, ValueError):
        return _example[1] or {}
    return _example[1]


def lookup(tree, key, missing=None):
    for step in key.split("."):
        if not isinstance(tree, dict) or step not in tree:
            return missing
        tree = tree[step]
    return tree


def leaves(tree, prefix=""):
    """The settings in a config, where a described one may hold a dict itself."""
    for name, value in (tree or {}).items():
        key = prefix + name
        if not prefix and name in NOT_SETTINGS or key in RETIRED:
            continue
        if isinstance(value, dict) and key not in SETTINGS and (value or not prefix):
            yield from leaves(value, key + ".")
        elif prefix:
            yield key


def undescribed(config):
    """Settings in the config or the example that this file does not know."""
    out = []
    for key in list(leaves(example())) + list(leaves(config)):
        if key not in SETTINGS and key not in out:
            out.append(key)
    return out


def find(key, config=None):
    """The setting for a key, described or not."""
    if key in SETTINGS:
        return SETTINGS[key]
    if key not in undescribed(config):
        return None
    setting = Setting("advanced", key, key.split(".")[-1].replace("_", " ").capitalize(),
                      "New setting without a description yet.",
                      default=lookup(config or {}, key))
    setting.block = HOME_OF.get(key.split(".")[0], "log")
    return setting


def in_block(id, config):
    """Every setting of a block, the ones without a description last."""
    extra = [find(key, config) for key in undescribed(config)]
    return BLOCKS[id]["settings"] + [s for s in extra if s.block == id]


def value_of(setting, config):
    return lookup(config or {}, setting.key, setting.default)


def is_changed(setting, value):
    """Unlike the default. A default that is empty means "fill this in", so
    filling it in is not a change."""
    default = setting.default
    if setting.own or default is None or default == "":
        return False
    return value != default


def as_text(setting, value):
    """A value the way a person reads it."""
    if value is None or value == "" or value == [] or value == {}:
        return "empty"
    if isinstance(value, bool):
        return "on" if value else "off"
    for option, label in setting.options or ():
        if option == value:
            return label
    if isinstance(value, dict):
        names = {"stone": "clay", "spy": "scout"}
        return ", ".join("%s %s" % (names.get(k, k), v) for k, v in value.items())
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return ("%s %s" % (value, setting.unit)).strip()


def differing(setting, config):
    """Ids of the villages with another value than all villages have."""
    if not setting.per_village:
        return []
    name, everyone = setting.key[len(VILLAGE):], value_of(setting, config)
    return [vid for vid, own in ((config or {}).get("villages") or {}).items()
            if isinstance(own, dict) and own.get(name, everyone) != everyone]


define()
