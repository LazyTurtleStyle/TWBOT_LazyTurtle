"""The password of the dashboard: optional, asked once, and closed when it is set."""
import io
import json
import os
import stat
import zipfile

import pytest

from test_dashboard import BROWSER, SAME, World, server, world  # noqa: F401
from webmanager import auth as same_auth

auth = server.auth
PAGE = dict(SAME, Accept="text/html,application/xhtml+xml")
PASSWORD = "correct horse"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    assert auth is same_auth
    monkeypatch.setattr(server, "guesses", auth.Guesses())


@pytest.fixture
def new(world):  # noqa: F811
    """Never opened before."""
    os.unlink(auth.FILE)
    return world


@pytest.fixture
def closed(world):  # noqa: F811
    auth.set_password(PASSWORD)
    return world


def log_in(w, password=PASSWORD, **more):
    return w.web.post("/login", data=dict(more, password=password), headers=PAGE)


def saved():
    with open(auth.FILE) as handle:
        return json.load(handle)


# -- the first visit -------------------------------------------------------------

def test_the_first_visit_asks_and_no_is_remembered(new):
    answer = new.get("/", headers=PAGE)
    assert answer.status_code == 302 and answer.location == "/welcome"
    assert "Go on without a password" in new.get("/welcome").get_data(as_text=True)
    answer = new.web.post("/welcome", data={"open": "1"}, headers=PAGE)
    assert answer.location == "/"
    assert new.get("/", headers=PAGE).status_code == 200
    assert saved() == {"open": True}
    assert new.get("/welcome").status_code == 302


def test_the_question_never_stands_in_the_way(new):
    """Other pages, the calls of a page and scripts work without an answer."""
    assert new.get("/farms", headers=PAGE).status_code == 200
    assert new.get("/app/setting/index").status_code == 200
    assert new.get("/", headers={"User-Agent": "curl"}).status_code == 200


def test_no_also_works_when_nothing_can_be_saved(new, monkeypatch):
    def full(data):
        raise OSError("disk full")
    monkeypatch.setattr(auth, "_save", full)
    answer = new.web.post("/welcome", data={"password": PASSWORD, "again": PASSWORD}, headers=PAGE)
    assert answer.status_code == 400 and "could not be saved" in answer.get_data(as_text=True)
    new.web.post("/welcome", data={"open": "1"}, headers=PAGE)
    assert new.get("/", headers=PAGE).status_code == 200


def test_a_password_on_the_first_visit(new):
    for first, again, text in (("short", "short", "at least 8"), (PASSWORD, "other horse", "not the same")):
        answer = new.web.post("/welcome", data={"password": first, "again": again}, headers=PAGE)
        assert answer.status_code == 400 and text in answer.get_data(as_text=True)
    assert not auth.is_set()
    answer = new.web.post("/welcome", data={"password": PASSWORD, "again": PASSWORD}, headers=PAGE)
    assert answer.location == "/"
    assert new.get("/", headers=PAGE).status_code == 200       # this device is in
    assert World(new.path).get("/", headers=PAGE).status_code == 302
    # nobody can set another one this way
    World(new.path).web.post("/welcome", data={"password": "their own one", "again": "their own one"}, headers=PAGE)
    assert auth.check(PASSWORD)


def test_another_website_cannot_answer(new):
    for url in ("/welcome", "/login"):
        assert new.web.post(url, data={"password": "x" * 9, "again": "x" * 9},
                            headers=dict(BROWSER, Origin="http://evil.example")).status_code == 403
    assert not auth.answered()


# -- closed ----------------------------------------------------------------------

def test_every_address_is_closed(closed):
    """Also one that is added later: the only open ones are listed here."""
    web = closed.web
    for rule in server.app.url_map.iter_rules():
        url = rule.rule.replace("<path:subpath>", "game.php").replace("<path:filename>", "ui.js")
        assert "<" not in url, url
        for method in rule.methods - {"OPTIONS"}:
            page = web.open(url, method=method, headers=PAGE)
            call = web.open(url, method=method, headers=SAME)
            if url in ("/login", "/welcome") or url.startswith("/static/"):
                assert page.status_code != 401
                continue
            assert call.status_code == 401 and call.headers["X-TWB-Login"], url
            assert page.status_code == (302 if method == "GET" else 401), url
            assert method != "GET" or page.location.startswith("/login?next=/"), url


def test_the_login_page_tells_nothing(closed):
    closed.write("cache/session.json", {"cookies": {"sid": "SECRETSID"}, "endpoint": "https://nl99.tribalwars.nl/game.php"})
    html = closed.get("/login", headers=PAGE).get_data(as_text=True)
    for word in ("SECRETSID", "nl99", "Session valid", "Bot running", "Bot stopped", "One"):
        assert word not in html


def test_logging_in_and_out(closed):
    assert log_in(closed, "wrong horse").status_code == 403
    assert closed.get("/farms", headers=PAGE).status_code == 302
    answer = log_in(closed, next="/farms?x=1#players")
    assert answer.location == "/farms?x=1#players"
    cookie = answer.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert closed.get("/farms", headers=PAGE).status_code == 200
    assert closed.get("/login", headers=PAGE).status_code == 302
    assert closed.web.post("/app/logout", headers=SAME).status_code == 200
    assert closed.get("/farms", headers=PAGE).status_code == 302


@pytest.mark.parametrize("wanted", ["//evil.example", "https://evil.example", "/\\evil.example",
                                    "/\t/evil.example", "evil", "", "/bot/stop", "/app/config/set?parameter=x"])
def test_after_logging_in_only_a_page_of_the_dashboard(closed, wanted):
    assert log_in(closed, next=wanted).location == "/"
    assert closed.get("/login", next=wanted, headers=PAGE).location == "/"


@pytest.mark.parametrize("cookie", ["", "in", "x.y.z"])
def test_a_made_up_cookie_is_refused(closed, cookie):
    closed.web.set_cookie(auth.COOKIE, cookie)
    assert closed.get("/farms", headers=PAGE).status_code == 302


def test_the_login_lasts_90_days_after_the_last_visit(closed, monkeypatch):
    log_in(closed)
    import time
    real, day = time.time, 24 * 3600
    assert "Set-Cookie" not in closed.get("/farms", headers=PAGE).headers
    monkeypatch.setattr(time, "time", lambda: real() + 80 * day)
    assert auth.COOKIE in closed.get("/farms", headers=PAGE).headers["Set-Cookie"]
    monkeypatch.setattr(time, "time", lambda: real() + 160 * day)
    assert closed.get("/farms", headers=PAGE).status_code == 200
    # and logging out on such a day is not undone by the renewal
    closed.web.post("/app/logout", headers=SAME)
    assert closed.get("/farms", headers=PAGE).status_code == 302
    log_in(closed)
    monkeypatch.setattr(time, "time", lambda: real() + 260 * day)
    assert closed.get("/farms", headers=PAGE).status_code == 302


def test_guessing_gets_slower(closed, monkeypatch):
    import time
    real, ahead = time.time, [0]
    monkeypatch.setattr(time, "time", lambda: real() + ahead[0])
    for _ in range(5):
        assert "not the password" in log_in(closed, "wrong").get_data(as_text=True)
    assert "Try again in" in log_in(closed).get_data(as_text=True)      # also the right one has to wait
    phone = World(closed.path)              # another address does not have to wait
    assert phone.web.post("/login", data={"password": PASSWORD}, headers=PAGE,
                          environ_base={"REMOTE_ADDR": "10.0.0.9"}).status_code == 302
    waits = []
    for _ in range(8):
        waits.append(server.guesses.wait("127.0.0.1"))
        ahead[0] += waits[-1] + 1
        log_in(closed, "wrong")
    assert waits == sorted(waits) and waits[0] == 30 and waits[-1] == 900
    ahead[0] += 901
    assert log_in(closed).status_code == 302
    assert server.guesses.wait("127.0.0.1") == 0


# -- changing it ------------------------------------------------------------------

def change(w, **body):
    return w.web.post("/app/password", json=body, headers=SAME)


def test_setting_changing_and_removing_it(world):  # noqa: F811
    assert "No password." in world.get("/settings").get_data(as_text=True)
    assert change(world, new="short", again="short").status_code == 400
    assert change(world, new="", again="").status_code == 400
    assert change(world, new=PASSWORD, again=PASSWORD).status_code == 200
    phone = World(world.path)
    log_in(phone)
    old = saved()
    assert change(world, new="another horse", again="another horse").status_code == 400     # without the old one
    assert change(world, current="nope", remove=True).status_code == 400
    assert auth.check(PASSWORD)
    assert change(world, current=PASSWORD, new="another horse", again="another horse").status_code == 200
    assert world.get("/farms", headers=PAGE).status_code == 200
    assert phone.get("/farms", headers=PAGE).status_code == 302
    assert not {old["key"], old["secret"]} & set(saved().values())
    assert change(world, current="another horse", remove=True).status_code == 200
    assert saved() == {"open": True}
    assert phone.get("/", headers=PAGE).status_code == 200


def test_what_is_saved(world):  # noqa: F811
    with open(auth.FILE, "w") as handle:
        json.dump({"theme": "parchment"}, handle)
    auth.set_password(PASSWORD)
    assert saved()["theme"] == "parchment" and PASSWORD not in json.dumps(saved())
    assert stat.S_IMODE(os.stat(auth.FILE).st_mode) == 0o600
    assert os.listdir(os.path.dirname(auth.FILE)) == ["dashboard.json"]
    auth.set_password(None)                 # what "auth.py reset" does
    assert saved() == {"theme": "parchment"} and not auth.answered()
    auth.keep_open()
    auth.set_password(None)                 # and the question comes back, also after a "no"
    assert not auth.answered()


@pytest.mark.parametrize("content", ["[1", "[]", ""])
def test_a_broken_file_keeps_it_closed(world, content):  # noqa: F811
    with open(auth.FILE, "w") as handle:
        handle.write(content)
    assert world.get("/farms", headers=PAGE).status_code == 302
    assert "cannot be read" in log_in(world).get_data(as_text=True)
    auth.set_password(None)
    assert world.get("/farms", headers=PAGE).status_code == 200


# -- the extension and scripts ------------------------------------------------------

def test_the_extension_gets_a_key(closed):
    assert closed.get("/app/tw-extension.zip").status_code == 401
    log_in(closed)
    data = closed.get("/app/tw-extension.zip", headers=PAGE).data
    code = zipfile.ZipFile(io.BytesIO(data)).read("background.js").decode()
    assert 'const DEFAULT_KEY = %s;' % json.dumps(auth.key()) in code
    closed.write("cache/session.json", {"cookies": {"sid": "x"}, "endpoint": "https://nl99.tribalwars.nl/game.php"})
    other = World(closed.path)
    for key, status in ((auth.key(), 200), ("wrong", 401), ("", 401), ("é", 401)):
        headers = dict(BROWSER, Origin="chrome-extension://abc")
        headers[auth.KEY_HEADER] = key.encode("utf-8").decode("latin-1")
        assert other.get("/app/tw-cookies-export", headers=headers).status_code == status, key


def test_without_a_password_there_is_no_key(world):  # noqa: F811
    code = zipfile.ZipFile(io.BytesIO(world.get("/app/tw-extension.zip").data)).read("background.js").decode()
    assert 'const DEFAULT_KEY = "";' in code


def test_the_key_and_the_hash_are_on_no_page(closed):
    from test_dashboard import PAGES
    log_in(closed)
    for page in PAGES + ["/app/tw-open", "/api/get"]:
        html = closed.get(page, headers=PAGE).get_data(as_text=True)
        assert not any(saved()[name] in html for name in ("key", "secret", "password")), page
