"""A small Tribal Wars server on a virtual clock, for testing the timed senders.

Nothing leaves the machine and nothing really sleeps: time.time() and
time.sleep() move a clock that every request also moves by its latency. The
game's rules that matter for timing are in here as they were measured live:
a command arrives at send + whole seconds of travel, one player's sends are
processed at least 100 ms apart, a command can be cancelled for 600 s, and a
cancelled one is home at send + 2 x (second boundaries crossed).
"""
import json
import random
import re
import time

import requests

GAME = "https://test.invalid/game.php"
START = 1_800_000_000.0
CANCEL_SECONDS = 600
CAPTCHA = '<body data-bot-protect="forced"></body>'
LOGIN = "<html><title>Tribal Wars</title>please log in</html>"


class Command:
    def __init__(self, cid, origin, target, send_ms, travel, kind, units):
        self.id, self.origin, self.target, self.kind = cid, origin, target, kind
        self.send_ms, self.travel, self.units = send_ms, travel, units
        self.arrive_ms = send_ms + travel * 1000
        self.return_ms = None         # set once cancelled

    @property
    def cancelled(self):
        return self.return_ms is not None


class Game:
    def __init__(self, monkeypatch, latency=0.06, skew=0.0, seed=1):
        self.now, self.latency, self.skew = START, latency, skew
        self.rng = random.Random(seed)
        self.villages, self.commands, self.travel = {}, [], {}
        self.incomings = []
        self.last_send_ms = 0
        self.faults = []              # callables(method, url) -> None or an answer
        self.events = []              # (moment, function), run as time passes
        self.log = []                 # (moment, method, url)
        monkeypatch.setattr(time, "time", lambda: self.now)
        monkeypatch.setattr(time, "sleep", self.advance)

    # -- time ---------------------------------------------------------------

    def advance(self, seconds):
        until = self.now + max(0.0, seconds)
        while self.events and min(e[0] for e in self.events) <= until:
            event = min(self.events, key=lambda e: e[0])
            self.events.remove(event)
            self.now = max(self.now, event[0])
            event[1]()
        self.now = max(self.now, until)

    def at(self, moment, action):
        self.events.append((moment, action))

    @property
    def server_ms(self):
        return int(round((self.now + self.skew) * 1000))

    # -- the world ------------------------------------------------------------

    def village(self, vid, x, y, **troops):
        self.villages[str(vid)] = {"xy": (x, y), "troops": troops}

    def travel_seconds(self, origin, target, units):
        fixed = self.travel.get((str(origin), tuple(target)))
        if callable(fixed):
            return fixed(units)
        return fixed if fixed else 1800

    def home(self, vid):
        troops = dict(self.villages[str(vid)]["troops"])
        for c in self.commands:
            if c.origin == str(vid) and not (c.cancelled and c.return_ms <= self.server_ms):
                for u, n in c.units.items():
                    troops[u] = troops.get(u, 0) - n
        return troops

    def send(self, origin, target, units, kind="attack", travel=None):
        """A command created by a click in the game (or by the bot's launch)."""
        moment = self.server_ms
        if moment - self.last_send_ms < 100:
            moment = self.last_send_ms + 100
        self.last_send_ms = moment
        c = Command(self.rng.randrange(10 ** 8, 10 ** 9), str(origin), tuple(target),
                    moment, travel or self.travel_seconds(origin, target, units),
                    kind, dict(units))
        self.commands.append(c)
        return c

    def cancel(self, cid):
        c = next((c for c in self.commands if c.id == int(cid)), None)
        now = self.server_ms
        if c is None or c.cancelled or now >= c.arrive_ms \
                or now - c.send_ms > CANCEL_SECONDS * 1000:
            return False
        c.return_ms = c.send_ms + 2000 * (now // 1000 - c.send_ms // 1000)
        return True

    # -- pages ------------------------------------------------------------------

    def page(self, vid, body=""):
        state = {"player": {"id": 1}, "village": {"id": int(vid)}, "csrf": "tok",
                 "time_generated": self.server_ms}
        return ("<script>TribalWars.updateGameData(%s);</script>&h=tok%s"
                % (json.dumps(state), body))

    @staticmethod
    def clock(ms):
        return "%s<span class='grey'>:%03d</span>" % (
            time.strftime("%H:%M:%S", time.localtime(ms // 1000)), ms % 1000)

    def outgoing_rows(self, vid):
        rows = ""
        for c in self.commands:
            end = c.return_ms if c.cancelled else c.arrive_ms
            if c.origin == str(vid) and end > self.server_ms:
                rows += ('<tr><td><a href="game.php?screen=info_command&id=%d&type=own">'
                         'to (%d|%d)</a></td><td>om %s</td></tr>'
                         % ((c.id,) + c.target + (self.clock(end),)))
        return "<table>%s</table>" % rows

    def info_page(self, vid, cid):
        c = next((c for c in self.commands if c.id == int(cid)), None)
        if c is None:
            return self.page(vid, "<p>unknown</p>")
        link = ""
        if not c.cancelled and self.server_ms - c.send_ms <= CANCEL_SECONDS * 1000:
            link = ('<a href="game.php?village=%s&amp;screen=place&amp;action=cancel'
                    '&amp;id=%d&amp;h=tok">cancel</a>' % (vid, c.id))
        end = c.return_ms if c.cancelled else c.arrive_ms
        return self.page(vid, "to (%d|%d) <td>%s</td>%s" % (c.target + (self.clock(end), link)))

    def place_page(self, vid):
        home = self.home(vid)
        body = '<input name="tok" value="1"><input name="attack" value="A">' \
               '<input name="support" value="S">'
        for unit in ("spear", "sword", "axe", "spy", "light", "heavy", "ram", "snob", "knight"):
            body += '<input name="%s" value=""><a id="units_entry_all_%s">(%d)</a>' % (
                unit, unit, max(0, home.get(unit, 0)))
        return self.page(vid, body)

    def units_page(self, vid):
        cells = "".join("<td class='unit-item unit-item-%s'>%d</td>" % (u, max(0, n))
                        for u, n in self.home(vid).items())
        return self.page(vid, '<table id="units_home"><tr><th></th></tr><tr>%s</tr></table>' % cells)

    def confirm_page(self, vid, data):
        units = {k: int(v) for k, v in data.items()
                 if k in self.villages[str(vid)]["troops"] and str(v).isdigit() and int(v) > 0}
        target = (int(data["x"]), int(data["y"]))
        kind = "support" if "support" in data else "attack"
        body = '<input name="%s" value="true"><input name="x" value="%d">' \
               '<input name="y" value="%d">' % ((kind,) + target)
        for u, n in units.items():
            body += '<input name="%s" value="%d">' % (u, n)
        return self.page(vid, body + '<span class="relative_time" data-duration="%d">'
                         % self.travel_seconds(vid, target, units))

    def incoming(self, cid, origin, target_id, arrive_ms, label="Aanval", player="Foe"):
        self.incomings.append({"id": cid, "origin": origin, "target": str(target_id),
                               "arrive_ms": arrive_ms, "label": label, "player": player})

    def incomings_page(self, vid):
        rows = ""
        for i in self.incomings:
            left = (i["arrive_ms"] - self.server_ms) // 1000
            if left <= 0:
                continue
            x, y = self.villages[i["target"]]["xy"]
            rows += ('<tr><td><span data-id="%d"><span class="quickedit-label">%s</span></span></td>'
                     '<td><a href="game.php?village=%s">v (%d|%d) K55</a></td>'
                     '<td><a href="game.php?id=9">o (%d|%d) K55</a></td>'
                     '<td><a href="game.php?id=7">%s</a></td><td>1</td><td>om %s</td>'
                     '<td>%d:%02d:%02d</td></tr>'
                     % (i["id"], i["label"], i["target"], x, y, i["origin"][0], i["origin"][1],
                        i["player"], self.clock(i["arrive_ms"]),
                        left // 3600, left // 60 % 60, left % 60))
        return self.page(vid, '<table id="incomings_table">%s</table>' % rows)

    # -- one request ---------------------------------------------------------------

    def request(self, method, url, data=None):
        self.log.append((self.now, method, url))
        self.advance(self.latency / 2)
        answer = None
        for fault in list(self.faults):
            answer = fault(method, url)
            if answer is not None:
                break
        if answer is None:
            answer = self.answer(url, data)
        self.advance(self.latency / 2)
        if isinstance(answer, Exception):
            return None
        res = requests.Response()
        res.status_code, res.url, res._content = 200, url, answer.encode()
        return res

    def answer(self, url, data):
        def arg(name):
            found = re.search(r"[?&]%s=([^&]+)" % name, url)
            return found.group(1) if found else None
        vid = arg("village")
        if arg("ajaxaction") == "popup_command":
            kind = "support" if "support" in data else "attack"
            units = {k: int(v) for k, v in data.items()
                     if k in self.villages[vid]["troops"] and str(v).isdigit()}
            self.send(vid, (int(data["x"]), int(data["y"])), units, kind)
            return json.dumps({"response": {"type": kind}})
        if arg("action") == "cancel":
            return self.page(vid, "" if self.cancel(arg("id")) else "cannot be cancelled")
        if arg("screen") == "info_command":
            return self.info_page(vid, arg("id"))
        if arg("mode") == "incomings":
            return self.incomings_page(vid)
        if arg("try") == "confirm":
            return self.confirm_page(vid, data)
        if arg("mode") == "units":
            return self.units_page(vid)
        if arg("screen") == "place":
            return self.place_page(vid)
        return self.page(vid, self.outgoing_rows(vid))

    def fail_once(self, needle, answer=None, method=None):
        """The next request whose url holds `needle` gets `answer` (default: a
        network error)."""
        def fault(how, url):
            if needle in url and (method is None or how == method):
                self.faults.remove(fault)
                return requests.ConnectionError("dropped") if answer is None else answer
            return None
        self.faults.append(fault)


class Wrapper:
    """What the runners use of core.request.WebWrapper."""
    endpoint, priority_mode, block_on_captcha = GAME, True, False

    def __init__(self, game):
        self.game, self.last_h = game, "tok"
        self.headers = {"user-agent": "my browser"}
        self.web = requests.Session()

    def get_url(self, url, headers=None, action=False):
        return self.game.request("GET", url)

    def post_url(self, url, data, headers=None):
        return self.game.request("POST", url, data)

    def get_api_action(self, village_id, action, params=None, data=None):
        res = self.game.request("POST", "game.php?ajaxaction=%s&village=%s"
                                % (action, village_id), dict(data or {}))
        if res is None:
            return None
        try:
            return res.json()
        except ValueError:
            return res
