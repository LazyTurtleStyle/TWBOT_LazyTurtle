"""Turns the settings in settings.py into what the pages show, for one world."""
import os

try:
    from webmanager import settings
    from webmanager.utils import DataReader
except ImportError:
    import settings
    from utils import DataReader

UNITS = ("spear", "sword", "axe", "archer", "spy", "light", "marcher", "heavy", "ram", "catapult")
SCAVENGERS = ("spear", "sword", "axe", "archer", "light", "marcher", "heavy")
UNIT_NAMES = {"spear": "Spear", "sword": "Sword", "axe": "Axe", "archer": "Archer", "spy": "Scout",
              "light": "Light cavalry", "marcher": "Mounted archer", "heavy": "Heavy cavalry",
              "ram": "Ram", "catapult": "Catapult"}
RESOURCES = (("wood", "Wood"), ("stone", "Clay"), ("iron", "Iron"))


def template_names(category):
    """Available template names under templates/<category> (no extension)."""
    folder = os.path.join(DataReader.project_root(), "templates", category)
    try:
        return sorted(os.path.splitext(f)[0] for f in os.listdir(folder)
                      if not f.startswith(".") and os.path.isfile(os.path.join(folder, f)))
    except OSError:
        return []


def village_names():
    names = {}
    for vid, village in (DataReader.cache_grab("managed") or {}).items():
        public = (village or {}).get("public") or {}
        names[str(vid)] = village.get("name") or public.get("name") or str(vid)
    return names


def choices(setting, value, config):
    """(value, label) pairs for the settings that are picked from a list."""
    kind = setting.kind
    if kind in ("builder", "troops_template"):
        names = template_names("builder" if kind == "builder" else "troops")
        out = [(name, name) for name in names]
        if value and value not in names:
            out.append((value, "%s (missing)" % value))
        if setting.per_village:
            out.insert(0, (False, "Off, build nothing" if kind == "builder" else "Off, recruit nothing"))
        return out
    if kind == "maybe":
        return [(None, "Not known yet"), (True, "Yes"), (False, "No")]
    if kind == "village":
        out = [("", "Choose a village")] + sorted(village_names().items(), key=lambda v: str(v[1]))
    elif kind == "group":
        out = [("0", "Every village")] + [
            (str(g.get("id")), g.get("name")) for g in DataReader.groups_grab() if str(g.get("id")) != "0"]
    elif kind == "group_name":
        out = [("", "Choose a group")] + [(g.get("name"), g.get("name")) for g in DataReader.groups_grab()]
        for group in DataReader.groups_grab():
            if str(group.get("id")) == str(value):    # an older config holds the number
                value = group.get("name")
    else:
        out = list(setting.options or [])
    if str(value) not in [str(option) for option, _ in out]:
        out.append((value, "%s (not found)" % value))
    return out


def raw(value):
    """A value as the text the browser sends back for it."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def view(setting, config, village=None):
    """One setting for the page: of all villages, or of one village."""
    everyone = settings.value_of(setting, config)
    if village is None:
        value, base = everyone, setting.default
        changed = settings.is_changed(setting, value)
    else:
        own = ((config or {}).get("villages") or {}).get(village) or {}
        value, base = own.get(setting.key[len(settings.VILLAGE):], everyone), everyone
        changed = value != everyone
    out = {"key": setting.key, "name": setting.name, "help": setting.help, "unit": setting.unit,
           "kind": setting.kind, "level": setting.level, "confirm": setting.confirm,
           "id": "s-" + setting.key.replace(".", "-").replace("_", "-"),
           "value": value, "raw": raw(value), "changed": changed, "village": village,
           "base": settings.as_text(setting, base), "differs": []}
    kind = out["kind"]
    if kind in ("select", "builder", "troops_template", "maybe", "village", "group", "group_name"):
        picked = choices(setting, value, config)
        out["choices"] = [(raw(option), label, raw(option) == raw(value)) for option, label in picked]
        labels = dict((raw(option), label) for option, label in picked)
        out["base"] = labels.get(raw(base), out["base"])
        if kind == "group_name" and not any(chosen for _, _, chosen in out["choices"]):
            names = {str(g.get("id")): g.get("name") for g in DataReader.groups_grab()}
            out["choices"] = [(v, label, v == names.get(str(value))) for v, label, _ in out["choices"]
                              if v != raw(value)]
    elif kind == "secret":
        out.update(value=None, raw="", saved=bool(value), base="", changed=False)
    elif kind == "troops":
        counts = value if isinstance(value, dict) else {}
        out["parts"] = [(unit, UNIT_NAMES[unit], counts.get(unit) or 0) for unit in UNITS]
    elif kind == "three":
        counts = value if isinstance(value, dict) else {}
        out["parts"] = [(res, label, counts.get(res) or 0) for res, label in RESOURCES]
    elif kind in ("units", "units_off"):
        listed = value if isinstance(value, list) else []
        archers = settings.value_of(settings.SETTINGS["world.archers_enabled"], config)
        shown = [u for u in SCAVENGERS if archers or u not in ("archer", "marcher") or u in listed]
        out["parts"] = [(u, UNIT_NAMES[u], (u in listed) == (kind == "units")) for u in shown]
        if kind == "units_off":
            out["base"] = "all units" if not base else "all but " + out["base"]
    elif kind == "numbers":
        out["parts"] = [(n, str(n), n in (value or [])) for n in (1, 2, 3, 4)]
    elif kind == "periods":
        out["parts"] = [(p.get("start", ""), p.get("end", "")) for p in value or [] if isinstance(p, dict)]
    elif kind == "list":
        out["raw"] = ", ".join(str(item) for item in value or [])
    elif kind == "json":
        out["raw"] = settings.json.dumps(value)
    if village is None and setting.per_village:
        names = village_names()
        out["differs"] = [(vid, names.get(vid, vid)) for vid in settings.differing(setting, config)]
        out["for_all"] = True
    return out


def block(id, config=None, village=None):
    """A feature's settings: the switch, the basic ones and the advanced ones."""
    config = DataReader.config_grab() if config is None else config
    spec = settings.BLOCKS[id]
    shown = [view(s, config, village) for s in settings.in_block(id, config)
             if village is None or s.per_village]
    main = next((v for v in shown if v["key"] == spec["main"]), None)
    rest = [v for v in shown if v is not main]
    advanced = [v for v in rest if v["level"] == "advanced"]
    return {"id": id, "village": village, "title": spec["title"], "text": spec["text"], "main": main,
            "on": main["value"] if main else True, "page": spec["page"], "pane": spec["pane"],
            "basic": [v for v in rest if v["level"] == "basic"], "advanced": advanced,
            "changed": sum(1 for v in advanced if v["changed"])}


def village_blocks(village, config=None):
    """What one village can have differently, by feature."""
    config = DataReader.config_grab() if config is None else config
    blocks = [block(id, config, village) for id in settings.BLOCKS]
    return [b for b in blocks if b["basic"] or b["advanced"]]


def index(config=None):
    """Every setting for the search, with where it is."""
    config = DataReader.config_grab() if config is None else config
    out = []
    for id, spec in settings.BLOCKS.items():
        for setting in settings.in_block(id, config):
            out.append({"key": setting.key, "name": setting.name, "help": setting.help,
                        "where": spec["title"], "level": setting.level,
                        "url": "%s?find=%s%s" % (spec["page"], setting.key,
                                                 "#" + spec["pane"] if spec["pane"] else "")})
    return out
