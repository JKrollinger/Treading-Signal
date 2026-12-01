"""Password and sessions for the dashboard's remote port (the one behind the tunnel).

The password is never stored: ``data/dashboard_auth.json`` keeps a salted PBKDF2 hash, written by
``dashboard_password.py``. Sessions live in memory, so every restart signs everyone out. Five wrong
passwords in a row lock the login for 15 minutes, for everybody: the page has one owner.

A forgotten password is replaced with a one-time code (``Reset``). The caller sends the code to the
owner's Telegram chat, so only somebody who can read that chat can set a new password.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import threading
import time
from pathlib import Path

from . import config

log = logging.getLogger(__name__)

ITERATIONS = 310_000
MIN_LENGTH = 10
SESSION_S = 12 * 3600
MAX_FAILURES = 5
LOCK_S = 15 * 60
COOKIE = "gt_session"
RESET_DIGITS = 8
RESET_VALID_S = 10 * 60
RESET_COOLDOWN_S = 2 * 60       # between two codes, so the link alone cannot flood the owner's chat
RESET_MAX_TRIES = 5             # wrong codes before the code is thrown away


def auth_file() -> Path:
    return config.DATA_DIR / "dashboard_auth.json"


def _hash(password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def set_password(password: str) -> None:
    if len(password) < MIN_LENGTH:
        raise ValueError(f"the password needs at least {MIN_LENGTH} characters")
    salt = os.urandom(16)
    data = {"salt": salt.hex(), "hash": _hash(password, salt, ITERATIONS).hex(), "iterations": ITERATIONS}
    path = auth_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def _stored() -> dict | None:
    try:
        data = json.loads(auth_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("hash") and data.get("salt") else None
    except (OSError, ValueError):
        return None


def has_password() -> bool:
    return _stored() is not None


def verify(password: str) -> bool:
    data = _stored()
    if data is None:
        return False
    try:
        want = bytes.fromhex(data["hash"])
        got = _hash(password, bytes.fromhex(data["salt"]), int(data.get("iterations") or ITERATIONS))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(want, got)


class Sessions:
    """Who is signed in, and the lock after repeated wrong passwords."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tokens: dict[str, float] = {}
        self._failures = 0
        self._locked_until = 0.0

    def locked_for(self) -> int:
        """Seconds until a login is accepted again (0 = not locked)."""
        with self._lock:
            return max(0, int(self._locked_until - time.monotonic()))

    def login(self, password: str) -> str | None:
        """A new session token for the right password, else None. Counts failures."""
        if self.locked_for():
            return None
        ok = verify(password)
        with self._lock:
            if not ok:
                self._failures += 1
                if self._failures >= MAX_FAILURES:
                    self._failures = 0
                    self._locked_until = time.monotonic() + LOCK_S
                return None
            self._failures = 0
            now = time.monotonic()
            self._tokens = {t: exp for t, exp in self._tokens.items() if exp > now}
            token = secrets.token_urlsafe(32)
            self._tokens[token] = now + SESSION_S
            return token

    def valid(self, token: str | None) -> bool:
        if not token:
            return False
        with self._lock:
            return self._tokens.get(token, 0.0) > time.monotonic()

    def logout(self, token: str | None) -> None:
        with self._lock:
            self._tokens.pop(token or "", None)

    def sign_out_all(self) -> None:
        """After a password change: every session ends and the wrong-password lock is lifted."""
        with self._lock:
            self._tokens.clear()
            self._failures = 0
            self._locked_until = 0.0


class Reset:
    """One code at a time for setting a new password. Kept in memory: a restart cancels it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._digest = b""
        self._expires = 0.0
        self._tries = 0
        self._next_issue = 0.0

    def wait_for(self) -> int:
        """Seconds until another code may be asked for (0 = now)."""
        with self._lock:
            return max(0, math.ceil(self._next_issue - time.monotonic()))

    def pending(self) -> bool:
        with self._lock:
            return bool(self._digest) and self._expires > time.monotonic()

    def issue(self) -> str | None:
        """A new code, replacing any earlier one; None while the cooldown runs."""
        with self._lock:
            now = time.monotonic()
            if now < self._next_issue:
                return None
            code = "".join(secrets.choice("0123456789") for _ in range(RESET_DIGITS))
            self._digest = hashlib.sha256(code.encode()).digest()
            self._expires = now + RESET_VALID_S
            self._tries = 0
            self._next_issue = now + RESET_COOLDOWN_S
            return code

    def cancel(self) -> None:
        """The code could not be delivered: forget it and allow another request at once."""
        with self._lock:
            self._digest, self._expires, self._next_issue = b"", 0.0, 0.0

    def redeem(self, code: str, password: str) -> str:
        """Set ``password`` for the right code. Returns "ok", "weak", "expired" or "wrong".

        A password that is too short costs nothing; a wrong code counts, and after
        ``RESET_MAX_TRIES`` of them the code is gone ("expired").
        """
        if len(password) < MIN_LENGTH:
            return "weak"
        digest = hashlib.sha256("".join(code.split()).encode()).digest()
        with self._lock:
            if not self._digest or self._expires <= time.monotonic():
                self._digest = b""
                return "expired"
            if not hmac.compare_digest(digest, self._digest):
                self._tries += 1
                if self._tries >= RESET_MAX_TRIES:
                    self._digest = b""
                    return "expired"
                return "wrong"
            self._digest = b""                  # one use only
            set_password(password)
            return "ok"
