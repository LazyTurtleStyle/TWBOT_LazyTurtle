"""Building and unit names for the template editors. Settings are in settings.py."""
buildings = ["main", "barracks", "stable", "watchtower", "smith", "garage", "place", "statue", "market", "wood",
             "stone", "iron", "farm", "hide", "wall", "snob", "church"]

# Maps each recruitable unit to the building it is produced from. Mirrors
# game/troopmanager.py:unit_building - used by the unit-template editor to group a
# stage's recruit amounts into the build={building: {unit: amount}} structure.
unit_building = {
    "spear": "barracks",
    "sword": "barracks",
    "axe": "barracks",
    "archer": "barracks",
    "spy": "stable",
    "light": "stable",
    "marcher": "stable",
    "heavy": "stable",
    "ram": "garage",
    "catapult": "garage",
}
unit_list = list(unit_building.keys())
