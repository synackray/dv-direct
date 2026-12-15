"""Single-user login: scrypt password hash in settings, HMAC-signed session cookie."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

COOKIE = "dvd_session"
MAX_AGE = 30 * 24 * 3600


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def check_password(pw: str, stored: str) -> bool:
    try:
        kind, salt, h = stored.split("$")
        if kind != "scrypt":
            return False
        got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(got, base64.b64decode(h))
    except (ValueError, TypeError):
        return False


def _sig(secret: str, msg: str) -> str:
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


def make_session(user: str, secret: str, now: float | None = None) -> str:
    exp = int((now or time.time()) + MAX_AGE)
    msg = f"{user}|{exp}"
    return f"{msg}|{_sig(secret, msg)}"


def read_session(value: str | None, secret: str, now: float | None = None) -> str | None:
    if not value or not secret:
        return None
    try:
        user, exp, sig = value.rsplit("|", 2)
    except ValueError:
        return None
    if not hmac.compare_digest(sig, _sig(secret, f"{user}|{exp}")):
        return None
    if int(exp) < (now or time.time()):
        return None
    return user
