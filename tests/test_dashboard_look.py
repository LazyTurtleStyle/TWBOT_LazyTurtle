"""The look stays in one file: static/dashboard.css has every colour, the pages
use its names, and what it says can be read."""
import glob
import os
import re

import pytest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
STYLES = os.path.join(ROOT, "webmanager", "static", "dashboard.css")
PAGES = sorted(glob.glob(os.path.join(ROOT, "webmanager", "templates", "*.html")))
FILES = PAGES + [os.path.join(ROOT, "webmanager", "static", "ui.js")]


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


CSS = read(STYLES)
THEMES = {re.search(r'data-theme="(\w+)"', head)[1]: dict(re.findall(r"(--[a-z0-9-]+):\s*(#[0-9a-f]{6})\b", body))
          for head, body in re.findall(r'^([^\n{]*\[data-theme="\w+"\]) \{(.*?)^\}', CSS, re.S | re.M)}


@pytest.mark.parametrize("path", FILES, ids=os.path.basename)
def test_a_page_names_no_colour_of_its_own(path):
    text = re.sub(r"&#\d+;|href=\"[^\"]*\"|'#[a-z]", "", read(path))
    assert not re.findall(r"#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b(?!\w)|rgba?\(|hsl\(", text)


@pytest.mark.parametrize("path", FILES, ids=os.path.basename)
def test_a_page_only_uses_names_that_exist(path):
    known = set(re.findall(r"(--[a-z0-9-]+):", CSS))
    assert set(re.findall(r"var\((--[a-z0-9-]+)", read(path))) <= known


@pytest.mark.parametrize("path", FILES, ids=os.path.basename)
def test_a_page_has_no_emoji_and_no_browser_popup(path):
    text = read(path)
    assert not re.findall("[\U0001F000-\U0001FAFF☀-➿⏩-⏺]", text)
    assert not re.findall(r"&#(?:9888|9201|9200|128\d{3}|127\d{3}|129\d{3});", text)
    assert not re.findall(r"\\u2[67][0-9a-f]{2}", text)
    assert not re.search(r"(?<![\w.])confirm\(", text)


def test_bootstrap_is_gone():
    assert not [p for p in FILES if "bootstrap" in read(p).lower()]
    used = set()
    for path in FILES:
        for names in re.findall(r"class=[\"']([^\"'{}<>]*)[\"']", read(path)):
            used.update(names.split())
    layout = {c for c in used if re.match(r"(col|row|form|input-group|d|align|justify)-|[mp][tblrxy]?-\d|btn-|alert-|card|table", c)}
    # Every layout class a page uses has a rule of our own, or changes nothing on purpose.
    harmless = {"table-striped", "col-lg-12", "input-group-append", "input-group-sm",
                "form-check-input", "form-check-label", "form-check-inline", "alert-secondary", "px-1", "py-0"}
    own = set(re.findall(r"\.([a-zA-Z][\w-]*)", CSS + "".join(re.findall(r"<style>(.*?)</style>", "".join(map(read, PAGES)), re.S))))
    assert layout - own - harmless == set()


def light(colour):
    parts = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    parts = [p / 12.92 if p <= .04045 else ((p + .055) / 1.055) ** 2.4 for p in parts]
    return .2126 * parts[0] + .7152 * parts[1] + .0722 * parts[2]


def contrast(a, b):
    high, low = sorted((light(a), light(b)), reverse=True)
    return (high + .05) / (low + .05)


def mix(colour, share, ground):
    """color-mix() of a wash on its ground."""
    pairs = [(int(colour[i:i + 2], 16), int(ground[i:i + 2], 16)) for i in (1, 3, 5)]
    return "#" + "".join("%02x" % round(a * share + b * (1 - share)) for a, b in pairs)


INKS = ["--ink", "--ink-dim", "--ink-faint", "--accent", "--good", "--bad-text", "--note", "--value"]


def test_the_themes_are_the_ones_you_can_choose():
    from test_dashboard import server
    assert set(THEMES) == set(dict(server.THEMES))
    assert len(THEMES) >= 5 and server.THEMES[0][0] == "forge"


@pytest.mark.parametrize("theme", THEMES)
def test_a_theme_sets_every_colour(theme):
    assert set(THEMES[theme]) == set(THEMES["forge"])
    assert theme == "forge" or THEMES[theme] != THEMES["forge"]


@pytest.mark.parametrize("theme", THEMES)
def test_text_can_be_read(theme):
    t, weak = THEMES[theme], []
    for ground in ("--bg", "--bar", "--surface", "--surface-2", "--well", "--field"):
        weak += [(ink, ground) for ink in INKS if contrast(t[ink], t[ground]) < 4.5]
    for ink, ground in (("--on-accent", "--accent"), ("--on-bad", "--bad"), ("--on-good", "--good")):
        weak += [(ink, ground)] if contrast(t[ink], t[ground]) < 4.5 else []
    # Text on a wash: badges, and the bar that says you are under attack.
    for ink, wash, share in (("--good", "--good", .17), ("--bad-text", "--bad", .2), ("--note", "--note", .14),
                             ("--ink", "--accent", .15), ("--ink-dim", "--bad", .22), ("--bad-text", "--bad", .22)):
        if contrast(t[ink], mix(t[wash], share, t["--surface"])) < 4.5:
            weak.append((ink, "wash of " + wash))
    # Marks that are not text need less, but must be there.
    for mark in ("--off", "--line-strong"):
        weak += [(mark, "--surface")] if contrast(t[mark], t["--surface"]) < 1.6 else []
    for mark in ("--accent", "--good", "--map-other", "--map-barb"):
        weak += [(mark, "--map-ground")] if contrast(t[mark], t["--map-ground"]) < 2 else []
    for mark in ("--wood", "--clay", "--iron"):
        weak += [(mark, "--surface")] if contrast(t[mark], t["--surface"]) < 3 else []
    assert weak == []


def test_the_design_system_shows_the_same_styles():
    assert read(os.path.join(ROOT, "design-system", "styles.css")) == CSS
