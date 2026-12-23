"""The password of the dashboard.

Kept in cache/dashboard.json, which git ignores: a one-way hash of the password,
a secret that signs the cookie of a device that logged in, and a key for the
browser extension and for scripts. A password is optional: the dashboard asks
once, on the first visit, and stays open when you say no. A file that cannot be
read keeps it closed.

Forgot it? On the machine of the bot:  python3 webmanager/auth.py reset
"""
import hmac
import json
import os
import secrets
import sys
import threading
import time
import uuid

from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "cache", "dashboard.json")
COOKIE = "twb_login"
KEY_HEADER = "X-TWB-Key"
STAY_SECONDS = 90 * 24 * 3600
SHORTEST = 8

_lock = threading.Lock()
_said_no = False        # for a disk that cannot be written: do not ask again and again


def load():
    """What is saved, {} when nothing is, None when it cannot be read."""
    try:
        with open(FILE, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _save(data):
    """In one go, and readable for nobody but the user the dashboard runs as."""
    os.makedirs(os.path.dirname(FILE), exist_ok=True)
    temporary = "%s.%s.tmp" % (FILE, uuid.uuid4().hex)
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                   "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
    os.replace(temporary, FILE)


def theme():
    return (load() or {}).get("theme")


def is_set():
    data = load()
    return data is None or bool(data.get("password"))


def check(password):
    data = load()
    return bool(data and data.get("password")
                and check_password_hash(data["password"], str(password or "")))


def set_password(password):
    """Save a password, or none. Every device has to log in again, and the
    extension needs its new key: whoever had the old ones is out."""
    with _lock:
        data = load() or {}
        for name in ("password", "secret", "key", "open"):
            data.pop(name, None)
        if password:
            data.update(password=generate_password_hash(password),
                        secret=secrets.token_hex(32), key=secrets.token_urlsafe(32))
        _save(data)


def answered():
    """Whether the question of the first visit was answered, with yes or no."""
    return is_set() or _said_no or bool(load().get("open"))


def keep_open():
    """No password, and do not ask again."""
    global _said_no
    with _lock:
        data = load()
        if data is None or data.get("password"):
            return
        try:
            _save(dict(data, open=True))
        except OSError:
            _said_no = True


def key():
    """What the extension and scripts send in the X-TWB-Key header."""
    return (load() or {}).get("key") or ""


def key_fits(sent):
    mine = key()
    return bool(mine and sent) and hmac.compare_digest(mine.encode(), str(sent).encode())


def _signer():
    secret = (load() or {}).get("secret")
    return URLSafeTimedSerializer(secret, salt=COOKIE) if secret else None


def ticket():
    """The cookie for a device that logged in."""
    signer = _signer()
    return signer.dumps("in") if signer else ""


def ticket_age(cookie):
    """Seconds since that cookie was given out, or None when it is not valid."""
    signer = _signer()
    if not signer or not cookie:
        return None
    try:
        _, when = signer.loads(cookie, max_age=STAY_SECONDS, return_timestamp=True)
    except BadData:
        return None
    return max(0, time.time() - when.timestamp())


class Guesses:
    """Slows guessing down: after five wrong passwords from one address it has
    to wait, longer every time."""
    FREE = 5
    LONGEST = 15 * 60

    def __init__(self):
        self._wrong = {}
        self._lock = threading.Lock()

    def wait(self, address):
        """Seconds this address still has to wait."""
        with self._lock:
            return max(0, int(round(self._wrong.get(address, (0, 0))[1] - time.time())))

    def wrong(self, address):
        with self._lock:
            now = time.time()
            for old in [a for a, (_, until) in self._wrong.items() if until < now - 3600]:
                del self._wrong[old]
            count = self._wrong.get(address, (0, 0))[0] + 1
            pause = min(self.LONGEST, 30 * 2 ** (count - self.FREE)) if count >= self.FREE else 0
            self._wrong[address] = (count, now + pause)

    def right(self, address):
        with self._lock:
            self._wrong.pop(address, None)


if __name__ == "__main__":
    if sys.argv[1:] == ["reset"]:
        set_password(None)
        print("The password is gone and the dashboard is open again.\n"
              "It asks for a new one when you open it.")
    else:
        print(__doc__)
