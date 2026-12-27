"""
Authentication helpers for PACS Admin Tool.

Users are stored as a JSON file at $PACS_DATA_DIR/users.json.
Passwords are hashed with Werkzeug's PBKDF2-SHA256 (600 000 iterations).
Sessions are signed Flask cookies backed by a persistent secret key.

Roles
-----
  admin  – can use all features and manage users
  user   – can use all DICOM/HL7 features, cannot manage users
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import stat
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from functools import wraps

from flask import request, jsonify, redirect, session
from werkzeug.security import check_password_hash, generate_password_hash

from config.fileutil import write_json_atomic
from config.manager import APP_DIR

logger = logging.getLogger(__name__)

USERS_PATH   = os.path.join(APP_DIR, "users.json")
SECRET_KEY_PATH = os.path.join(APP_DIR, "secret_key")
SETUP_CODE_PATH = os.path.join(APP_DIR, "setup_code.txt")
REVOKED_PATH = os.path.join(APP_DIR, "revoked_sessions.json")


# ---------------------------------------------------------------------------
# Secret key – generated once, stored on disk, never changes across restarts
# ---------------------------------------------------------------------------

def _write_private(path: str, text: str) -> None:
    """Write a file that only this account can read, from the first byte on."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        f.write(text)


def load_or_create_secret_key() -> str:
    """Return the Flask secret key, creating and persisting it on first call."""
    os.makedirs(APP_DIR, exist_ok=True)
    if os.path.isfile(SECRET_KEY_PATH):
        with open(SECRET_KEY_PATH, "r", encoding="utf-8") as f:
            key = f.read().strip()
        if key:
            return key
    key = secrets.token_hex(32)
    _write_private(SECRET_KEY_PATH, key)
    logger.info("Generated new Flask secret key at %s", SECRET_KEY_PATH)
    return key


# ---------------------------------------------------------------------------
# First-run setup code
#
# Until the first admin exists, /setup is reachable without logging in. To
# stop whoever happens to reach the server first from claiming it, setup
# requires a one-time code that is only visible to someone with access to
# the server: it is printed to the console/log and written to
# $PACS_DATA_DIR/setup_code.txt. PACS_SETUP_CODE may preset it (automated
# deployments). The file is removed once setup is complete.
# ---------------------------------------------------------------------------

def ensure_setup_code() -> str | None:
    """Create (or reuse) the setup code while no users exist; else clean up."""
    if has_users():
        clear_setup_code()
        return None
    code = os.environ.get("PACS_SETUP_CODE", "").strip()
    if not code and os.path.isfile(SETUP_CODE_PATH):
        with open(SETUP_CODE_PATH, "r", encoding="utf-8") as f:
            code = f.read().strip()
    if not code:
        raw = secrets.token_hex(6).upper()
        code = f"{raw[:4]}-{raw[4:8]}-{raw[8:]}"
    os.makedirs(APP_DIR, exist_ok=True)
    _write_private(SETUP_CODE_PATH, code + "\n")
    # The code itself goes to the console only, not into the log file.
    logger.warning("First-time setup: open the web UI and enter the setup code stored in %s",
                   SETUP_CODE_PATH)
    if sys.stderr:                      # None in the Windows program without console
        print(f"  Setup code: {code}", file=sys.stderr, flush=True)
    return code


def verify_setup_code(code: str) -> bool:
    expected = os.environ.get("PACS_SETUP_CODE", "").strip()
    if not expected and os.path.isfile(SETUP_CODE_PATH):
        with open(SETUP_CODE_PATH, "r", encoding="utf-8") as f:
            expected = f.read().strip()
    given = (code or "").strip().upper()
    return bool(expected) and secrets.compare_digest(given, expected.upper())


def clear_setup_code() -> None:
    try:
        os.remove(SETUP_CODE_PATH)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Could not remove %s", SETUP_CODE_PATH, exc_info=True)


# ---------------------------------------------------------------------------
# User store
# ---------------------------------------------------------------------------

def _locked(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        with _users_lock:
            return f(*args, **kwargs)
    return wrapper


class UserStoreError(RuntimeError):
    """users.json exists but cannot be read."""


# Held while reading, changing and writing back the user list, so two
# changes at the same time cannot undo each other.
_users_lock = threading.RLock()


def _load() -> list[dict]:
    """The stored users. A damaged file is an error, never "no users yet":
    that would offer the first-time setup of a server that has accounts."""
    try:
        with open(USERS_PATH, "r", encoding="utf-8") as f:
            users = json.load(f)["users"]
        if not isinstance(users, list):
            raise ValueError("'users' is not a list")
        return users
    except FileNotFoundError:
        return []
    except Exception as exc:
        logger.error("Could not read %s: %s", USERS_PATH, exc)
        raise UserStoreError(
            "The user accounts file (users.json) cannot be read. Restore it from a "
            "backup, or remove it to run the first-time setup again.") from exc


def _save(users: list[dict]) -> None:
    write_json_atomic(USERS_PATH, {"users": users}, indent=2)


def has_users() -> bool:
    """Whether accounts exist; also true when the accounts file is damaged."""
    try:
        return bool(_load())
    except UserStoreError:
        return True


def list_users() -> list[dict]:
    """Return all users with the password_hash stripped out."""
    return [
        {k: v for k, v in u.items() if k != "password_hash"}
        for u in _load()
    ]


def find_user(username: str) -> dict | None:
    for u in _load():
        if u["username"] == username:
            return u
    return None


@_locked
def create_user(username: str, password: str, role: str = "user") -> dict:
    users = _load()
    if any(u["username"] == username for u in users):
        raise ValueError(f"Username '{username}' already exists.")
    user = {
        "id":            str(uuid.uuid4()),
        "username":      username,
        "password_hash": generate_password_hash(password),
        "role":          role,
        "created_at":    datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    users.append(user)
    _save(users)
    logger.info("User created: %s (role=%s)", username, role)
    return {k: v for k, v in user.items() if k != "password_hash"}


@_locked
def delete_user(username: str) -> bool:
    users = _load()
    new_users = [u for u in users if u["username"] != username]
    if len(new_users) == len(users):
        return False
    _save(new_users)
    logger.info("User deleted: %s", username)
    return True


@_locked
def change_password(username: str, new_password: str) -> bool:
    users = _load()
    for u in users:
        if u["username"] == username:
            u["password_hash"] = generate_password_hash(new_password)
            # Invalidate every existing session of this user.
            u["session_version"] = int(u.get("session_version", 0)) + 1
            _save(users)
            logger.info("Password changed for: %s", username)
            return True
    return False


# Compared against for unknown usernames, so the response takes as long as
# for a known one and does not reveal which usernames exist.
_dummy_hash: str | None = None


def verify_password(username: str, password: str) -> bool:
    global _dummy_hash
    user = find_user(username)
    if not user:
        if _dummy_hash is None:
            _dummy_hash = generate_password_hash(secrets.token_hex(16))
        check_password_hash(_dummy_hash, password)
        return False
    return check_password_hash(user["password_hash"], password)


# ---------------------------------------------------------------------------
# Login brute-force protection
#
# Attempts are tracked in memory. An attempt is counted BEFORE the password is
# checked (begin_login) and taken back when it succeeds, so sending many
# requests at the same moment does not give extra guesses. Three limits:
#
#   username from one address   5   the usual case
#   one address, any username  20   trying many accounts
#   username, any address      50   guessing from many machines; addresses
#                                   that logged in as this user before are
#                                   exempt, so nobody can lock out the owner
#
# After reaching a limit, attempts are rejected until LOGIN_LOCKOUT_SECONDS
# after the last one. State resets on process restart, which is acceptable:
# the goal is to make online guessing impractically slow.
# ---------------------------------------------------------------------------

LOGIN_MAX_FAILURES      = 5
LOGIN_MAX_PER_ADDRESS   = 20
LOGIN_MAX_PER_USERNAME  = 50
LOGIN_WINDOW_SECONDS    = 900   # attempts older than this are forgotten
LOGIN_LOCKOUT_SECONDS   = 60    # wait after a limit is reached
_LOGIN_MAX_TRACKED      = 10_000

_failed_logins: dict[str, list[float]] = {}
_known_logins: set[tuple[str, str]] = set()     # (username, address) that logged in
_failed_logins_lock = threading.Lock()


def _login_limits(username: str, ip: str) -> dict[str, int]:
    name, ip = (username or "").lower()[:200], ip or "-"
    limits = {f"pair:{name}|{ip}": LOGIN_MAX_FAILURES, f"ip:{ip}": LOGIN_MAX_PER_ADDRESS}
    if (name, ip) not in _known_logins:
        limits[f"user:{name}"] = LOGIN_MAX_PER_USERNAME
    return limits


def _lockout_locked(limits: dict[str, int], now: float) -> int:
    remaining = 0
    for key, limit in limits.items():
        recent = [t for t in _failed_logins.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
        if not recent:
            _failed_logins.pop(key, None)
            continue
        _failed_logins[key] = recent
        if len(recent) >= limit:
            wait = LOGIN_LOCKOUT_SECONDS - (now - recent[-1])
            if wait > 0:
                remaining = max(remaining, int(wait) + 1)
    return remaining


def login_lockout_remaining(username: str, ip: str) -> int:
    """Seconds the caller must still wait before another attempt; 0 if none."""
    with _failed_logins_lock:
        return _lockout_locked(_login_limits(username, ip), time.time())


def begin_login(username: str, ip: str) -> int:
    """Count an attempt, before checking the password.

    Returns 0 when it may go ahead, else the seconds to wait (not counted).
    """
    now = time.time()
    with _failed_logins_lock:
        limits = _login_limits(username, ip)
        wait = _lockout_locked(limits, now)
        if wait:
            return wait
        if len(_failed_logins) > _LOGIN_MAX_TRACKED:
            for key in [k for k, v in _failed_logins.items()
                        if not v or now - v[-1] >= LOGIN_LOCKOUT_SECONDS]:
                del _failed_logins[key]
        for key in limits:
            _failed_logins.setdefault(key, []).append(now)
    return 0


def login_succeeded(username: str, ip: str) -> None:
    """Forget the attempts of someone who gave the right password."""
    name, ip = (username or "").lower()[:200], ip or "-"
    with _failed_logins_lock:
        _failed_logins.pop(f"pair:{name}|{ip}", None)
        # Only this attempt: a valid account must not reset the count of
        # guesses at other accounts from the same address.
        for key in (f"ip:{ip}", f"user:{name}"):
            if _failed_logins.get(key):
                _failed_logins[key].pop()
        _known_logins.add((name, ip))


# ---------------------------------------------------------------------------
# Session helpers
#
# Sessions are signed cookies, so the server cannot delete them. Instead each
# session carries the user's ``session_version``; changing the password bumps
# it (and deleting the user removes it), which makes every older cookie
# invalid on its next request. ``last_active`` implements the idle timeout,
# ``login_at`` the maximum length of a session. Logging out puts the session's
# id on a list of ended sessions, so a copied cookie stops working too.
# ---------------------------------------------------------------------------

DEFAULT_SESSION_TIMEOUT_MINUTES = 30
SESSION_MAX_SECONDS = 12 * 3600      # log in again at least this often

_revoked: dict[str, float] | None = None     # session id -> when it may be forgotten
_revoked_lock = threading.Lock()


def _revoked_sessions() -> dict[str, float]:
    """The ended sessions (call with _revoked_lock held)."""
    global _revoked
    if _revoked is None:
        try:
            with open(REVOKED_PATH, "r", encoding="utf-8") as fh:
                _revoked = {str(k): float(v) for k, v in json.load(fh).items()}
        except FileNotFoundError:
            _revoked = {}
        except Exception:
            logger.warning("Could not read %s", REVOKED_PATH, exc_info=True)
            _revoked = {}
    return _revoked


def end_session() -> None:
    """Log out: clear the cookie and refuse copies of it from now on."""
    sid = session.get("sid")
    if sid:
        now = time.time()
        with _revoked_lock:
            ended = _revoked_sessions()
            for old in [k for k, until in ended.items() if until < now]:
                del ended[old]
            ended[sid] = now + SESSION_MAX_SECONDS
            try:
                write_json_atomic(REVOKED_PATH, ended)
            except OSError:
                logger.warning("Could not store the ended session", exc_info=True)
    session.clear()


def session_timeout_seconds(config: dict | None) -> int:
    try:
        minutes = int(((config or {}).get("web") or {}).get(
            "session_timeout_minutes", DEFAULT_SESSION_TIMEOUT_MINUTES))
    except (TypeError, ValueError):
        minutes = DEFAULT_SESSION_TIMEOUT_MINUTES
    return max(1, minutes) * 60


def start_session(username: str) -> None:
    """Log *username* in on the current (fresh) session."""
    user = find_user(username) or {}
    session.clear()
    session["username"]    = username
    session["sv"]          = int(user.get("session_version", 0))
    session["sid"]         = secrets.token_hex(16)
    session["login_at"]    = int(time.time())
    session["last_active"] = int(time.time())
    session.permanent      = True


def check_session(config: dict | None, touch: bool = True) -> str | None:
    """Validate the logged-in session.

    Returns None when the session is valid (and, with *touch*, records the
    request as activity), otherwise a reason string after clearing the
    session: "expired" (idle timeout or maximum length) or "revoked" (logged
    out, user deleted or password changed since login).
    """
    username = session.get("username")
    if not username:
        return "missing"
    user = find_user(username)
    if not user or int(user.get("session_version", 0)) != int(session.get("sv", 0)):
        session.clear()
        return "revoked"
    with _revoked_lock:
        ended = session.get("sid") in _revoked_sessions()
    if ended or not session.get("sid"):
        session.clear()
        return "revoked"
    now = int(time.time())
    if now - int(session.get("login_at", 0)) > SESSION_MAX_SECONDS:
        session.clear()
        return "expired"
    last = int(session.get("last_active", 0))
    if now - last > session_timeout_seconds(config):
        session.clear()
        return "expired"
    # Rewrite the cookie at most every 30 s instead of on every API call.
    if touch and now - last >= 30:
        session["last_active"] = now
    return None


def current_user() -> dict | None:
    username = session.get("username")
    if not username:
        return None
    return find_user(username)


def is_admin() -> bool:
    user = current_user()
    return user is not None and user.get("role") == "admin"


# ---------------------------------------------------------------------------
# Per-user settings
# ---------------------------------------------------------------------------

DEFAULT_USER_SETTINGS: dict = {
    "show_advanced_tabs": False,
    # Menu bar: {"order": [tab ids], "advanced": [tab ids]}; empty = default.
    "nav_layout":         {},
    "language":           "",      # empty = the language of the installation
    "remote_aes":         [],
    "dicomweb_presets":   [],
    "cfind_presets":      [],
}


def get_user_settings(username: str) -> dict:
    """Return a user's settings dict, merged with defaults for missing keys."""
    user = find_user(username)
    stored = (user or {}).get("settings", {})
    return {**DEFAULT_USER_SETTINGS, **stored}


@_locked
def save_user_settings(username: str, patch: dict) -> bool:
    """Merge *patch* into the user's existing settings and persist.

    Only keys present in DEFAULT_USER_SETTINGS are accepted; unknown keys
    are silently ignored so old clients cannot inject arbitrary data.
    Returns False if the user is not found.
    """
    users = _load()
    for u in users:
        if u["username"] == username:
            existing = {**DEFAULT_USER_SETTINGS, **u.get("settings", {})}
            for key in DEFAULT_USER_SETTINGS:
                if key in patch:
                    existing[key] = patch[key]
            u["settings"] = existing
            _save(users)
            logger.debug("User settings updated for %s: %s", username, list(patch.keys()))
            return True
    return False


# ---------------------------------------------------------------------------
# Decorators
# ---------------------------------------------------------------------------

def require_login(f):
    """Redirect browsers to /login; return 401 JSON for API calls."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("username"):
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Authentication required."}), 401
            return redirect("/login")
        return f(*args, **kwargs)
    return decorated


def require_admin(f):
    """Like require_login but also enforces the admin role."""
    @wraps(f)
    def decorated(*args, **kwargs):
        user = current_user()
        if not user:
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Authentication required."}), 401
            return redirect("/login")
        if user.get("role") != "admin":
            return jsonify({"ok": False, "error": "Admin access required."}), 403
        return f(*args, **kwargs)
    return decorated
