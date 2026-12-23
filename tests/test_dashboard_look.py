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
TOKENS = dict(re.findall(r"(--[a-z0-9-]+):\s*(#[0-9a-f]{6})\b", CSS.split("}")[0]))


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
    high, low = sorted((light(TOKENS[a]), light(TOKENS[b])), reverse=True)
    return (high + .05) / (low + .05)


@pytest.mark.parametrize("ground", ["--bg", "--surface", "--surface-2", "--well"])
@pytest.mark.parametrize("ink", ["--ink", "--ink-dim", "--ink-faint", "--accent", "--good", "--bad-text", "--note", "--value"])
def test_text_can_be_read(ink, ground):
    assert contrast(ink, ground) >= 4.5


@pytest.mark.parametrize("ink,ground", [("--on-accent", "--accent"), ("--on-bad", "--bad"), ("--on-good", "--good")])
def test_buttons_can_be_read(ink, ground):
    assert contrast(ink, ground) >= 4.5


def test_the_design_system_shows_the_same_styles():
    assert read(os.path.join(ROOT, "design-system", "styles.css")) == CSS
