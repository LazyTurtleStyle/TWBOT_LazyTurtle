"""Plain-assert checks for recording green farm reports from the list: python3 tests/test_light_reports.py"""
import logging
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from core.extractors import Extractor  # noqa: E402
from core.filemanager import FileManager  # noqa: E402
from game.reports import ReportManager  # noqa: E402

logging.disable(logging.CRITICAL)
ASSET = "https://dsnl.innogamescdn.com/asset/x/graphic"


def row(rid, dot="green", spy=False, loot=(120, 80, 40), target="548|527"):
    icons = f'<img src="{ASSET}/command/spy.webp" title="Bevat verkenners" />' if spy else ""
    haul = ""
    if loot is not None:
        tip = ("Volle buit &lt;br /&gt; "
               + " ".join('&lt;span class=&quot;icon header %s&quot; title=&quot;x&quot;&gt; &lt;/span&gt;%d'
                          % (r, n) for r, n in zip(("wood", "stone", "iron"), loot)))
        haul = f'<img src="{ASSET}/max_loot/1@2x.webp" title="{tip}" alt="" />'
    return (f'<tr class=" report-{rid}"><td></td><td class="report-subject">'
            f'<div class="nowrap float_right">{icons}</div>'
            f'<img src="{ASSET}/dots/{dot}@2x.webp" title="x" />{haul}'
            f'<span class="quickedit report-title" data-id="{rid}"><span class="quickedit-content">'
            f'<a href="#" class="report-link" data-id="{rid}"><span class="quickedit-label">'
            f' Me ([001] Dorp (545|525) C55) valt Barbarendorp ({target}) C55 aan </span></a>'
            f'</span></span></td><td class="nowrap">30.11.26 11:44</td></tr>')


def setup():
    FileManager.set_data_dir(tempfile.mkdtemp(prefix="twb-light-test-"))
    FileManager.create_directories(["cache/villages", "cache/attacks", "cache/reports"])
    FileManager.save_json_file({"id": 7, "location": [548, 527]}, "cache/villages/7.json")
    FileManager.save_json_file({"id": 9, "location": [550, 530]}, "cache/villages/9.json")
    FileManager.save_json_file({"kind": "minimal", "last_attack": 1}, "cache/attacks/7.json")
    ReportManager._coord_ids = None
    ReportManager.last_reports = {}
    rm = ReportManager(wrapper=None, village_id="1")
    rm.logger = logging.getLogger("Reports")
    return rm


def test_rows_are_read_off_the_list():
    rows = Extractor.report_rows(row("11", spy=True) + row("12", dot="yellow", loot=None))
    assert rows["11"]["dot"] == "green" and rows["11"]["spy"] is True
    assert rows["11"]["loot"] == {"wood": "120", "stone": "80", "iron": "40"}
    assert rows["11"]["coords"] == ["545|525", "548|527"]
    assert rows["11"]["when"] is not None
    assert rows["12"]["dot"] == "yellow" and rows["12"]["loot"] is None


def test_a_green_farm_report_is_recorded_without_opening():
    rm = setup()
    entry = rm.light_entry("11", Extractor.report_rows(row("11"))["11"])
    assert entry["dest"] == "7" and entry["losses"] == {}
    assert entry["extra"]["loot"]["wood"] == "120"
    assert rm.safe_to_engage("7") == -1  # not stored by light_entry itself
    rm.last_reports["11"] = entry
    assert rm.safe_to_engage("7") == 1


def test_losses_are_opened():
    rm = setup()
    assert rm.light_entry("11", Extractor.report_rows(row("11", dot="yellow"))["11"]) is None


def test_a_village_we_do_not_farm_is_opened():
    rm = setup()
    assert rm.light_entry("11", Extractor.report_rows(row("11", target="550|530"))["11"]) is None


def test_a_spy_is_opened_when_the_intel_is_due():
    rm = setup()
    assert rm.light_entry("11", Extractor.report_rows(row("11", spy=True))["11"]) is None
    rm.last_reports["5"] = {"type": "attack", "dest": "7", "losses": {},
                            "extra": {"when": int(time.time()) - 600, "resources": {"wood": "1"}}}
    assert rm.light_entry("11", Extractor.report_rows(row("11", spy=True))["11"]) is not None


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok  ", name)
            except Exception as e:  # noqa: BLE001
                failed += 1
                print("FAIL", name, repr(e))
    sys.exit(1 if failed else 0)
