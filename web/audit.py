"""
Audit logging for PACS Admin Tool.

Every significant operation is written as a JSON line to
$PACS_DATA_DIR/logs/audit.log so that administrators have a trail of who
did what and when. Retention (default 365 days, within the 500 MB log
directory cap) is handled by web.logmaint.

Each entry contains:
  ts       – ISO-8601 timestamp (UTC)
  ip       – client IP address
  user     – authenticated username, or "-" for unauthenticated requests
  event    – dot-notation event name  (e.g. "dicom.c_echo", "auth.login")
  detail   – dict of operation-specific parameters (no passwords)
  result   – "ok" | "error"
  error    – error message (only present on result=="error")
  seq, prev, hash – the seal that makes tampering visible (web.audit_chain)

Records of a changed setting carry detail.changes: a list of
{"key", "old", "new"} with secrets masked (see ``changes``).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from logging.handlers import TimedRotatingFileHandler

from config.manager import APP_DIR, LOG_DIR
from web.audit_chain import AuditChain

# ---------------------------------------------------------------------------
# Module-level audit logger – separate file, never suppressed by log_level
# ---------------------------------------------------------------------------

_audit_logger: logging.Logger | None = None
_chain: AuditChain | None = None
_lock = threading.Lock()          # one record at a time, in chain order


def _get_audit_logger() -> logging.Logger:
    global _audit_logger, _chain
    if _audit_logger is not None:
        return _audit_logger

    os.makedirs(LOG_DIR, exist_ok=True)
    logger = logging.getLogger("pacs_admin.audit")
    logger.setLevel(logging.INFO)
    logger.propagate = False          # keep audit lines out of the main log

    handler = TimedRotatingFileHandler(
        os.path.join(LOG_DIR, "audit.log"),
        when="midnight",
        utc=True,
        backupCount=0,                # retention is handled by web.logmaint
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)

    _chain = AuditChain(os.path.join(APP_DIR, "audit_chain.json"), LOG_DIR)
    _audit_logger = logger
    return logger


def log(
    event: str,
    *,
    ip: str = "-",
    user: str = "-",
    detail: dict | None = None,
    result: str = "ok",
    error: str | None = None,
) -> None:
    """Write one audit record.

    Args:
        event:  Dot-notation name, e.g. "dicom.c_echo".
        ip:     Client IP address (use request.remote_addr in callers).
        user:   Authenticated username or "-".
        detail: Dict of operation parameters.  Passwords must never appear here.
        result: "ok" or "error".
        error:  Error message (only when result == "error").
    """
    entry: dict = {
        "ts":     datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "ip":     ip,
        "user":   user,
        "event":  event,
        "detail": detail or {},
        "result": result,
    }
    if error:
        entry["error"] = error
    with _lock:
        audit_logger = _get_audit_logger()
        written = False
        try:
            with _chain.exclusive():
                line = _chain.seal(entry)
                audit_logger.info("%s", line)
                written = True
                _chain.commit(line)
        except OSError:
            logging.getLogger(__name__).exception("Could not seal an audit record")
            if not written:       # a record without a seal beats no record
                audit_logger.info("%s", json.dumps(entry, default=str))


def verify() -> dict:
    """Check the whole audit log for tampering; see AuditChain.verify()."""
    with _lock:
        _get_audit_logger()
        chain = _chain
        with chain.exclusive():
            snap = chain.snapshot()
    return chain.verify(snap)


# ---------------------------------------------------------------------------
# What changed: old and new values of a settings change
# ---------------------------------------------------------------------------

_SECRET_WORDS = ("password", "passwd", "token", "secret", "webhook_url", "api_key")
_MAX_CHANGES = 100
_MAX_VALUE_LEN = 200


def _hidden_name(owner, key: str) -> str:
    """The key to judge a value by; a bearer token is kept under "username"."""
    bearer = isinstance(owner, dict) and owner.get("auth_type") == "bearer"
    return "token" if bearer and key == "username" else key


def _shown(key: str, value):
    """*value* as it may appear in the log."""
    if isinstance(value, dict):
        return {k: _shown(_hidden_name(value, k), v) for k, v in value.items()}
    if any(w in key.lower() for w in _SECRET_WORDS):
        return "***" if value else value
    if isinstance(value, list):
        return [_shown(key, v) for v in value]
    if isinstance(value, str) and len(value) > _MAX_VALUE_LEN:
        return value[:_MAX_VALUE_LEN] + "…"
    return value


def _by_name(items) -> dict | None:
    """{name: item} for a list of uniquely named dicts (presets, servers)."""
    if not items or not all(isinstance(i, dict) and i.get("name") for i in items):
        return None
    named = {str(i["name"]): i for i in items}
    return named if len(named) == len(items) else None


def changes(old, new, key: str = "") -> list[dict]:
    """Differences between two settings: [{"key", "old", "new"}, …].

    None means the setting did not exist on that side. Secrets are reported
    as changed without showing them.
    """
    out: list[dict] = []

    def walk(a, b, path: str, name: str) -> None:
        if a == b:
            return
        if isinstance(a, dict) and isinstance(b, dict):
            for k in [*a, *(k for k in b if k not in a)]:
                judged = _hidden_name(a, k) if _hidden_name(a, k) != k else _hidden_name(b, k)
                walk(a.get(k), b.get(k), f"{path}.{k}" if path else str(k), str(judged))
            return
        if isinstance(a, list) and isinstance(b, list):
            na, nb = _by_name(a), _by_name(b)
            if (na or not a) and (nb or not b):
                na, nb = na or {}, nb or {}
                for k in [*na, *(k for k in nb if k not in na)]:
                    walk(na.get(k), nb.get(k), f"{path}[{k}]", name)
                return
        out.append({"key": path, "old": _shown(name, a), "new": _shown(name, b)})

    walk(old, new, key, key)
    if len(out) > _MAX_CHANGES:
        more = len(out) - _MAX_CHANGES
        out = out[:_MAX_CHANGES] + [{"key": f"… {more} more", "old": None, "new": None}]
    return out


def recent_changes(limit: int = 200) -> list[dict]:
    """The latest records that contain changes, newest first."""
    from web.audit_chain import _files
    found: list[dict] = []
    for path in reversed(_files(LOG_DIR)):
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines = [ln for ln in fh if '"changes": [{' in ln]
        except OSError:
            continue
        for line in reversed(lines):
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            found.append({k: entry.get(k) for k in ("ts", "user", "ip", "event", "detail")})
            if len(found) >= limit:
                return found
    return found


# ---------------------------------------------------------------------------
# Access logging helpers (NEN 7513: who looked at which patient's data)
# ---------------------------------------------------------------------------

_MAX_PATIENT_IDS = 50


def patient_ids(rows, key: str = "PatientID") -> list[str]:
    """Distinct, non-empty patient IDs from query result rows (capped at 50)."""
    seen: list[str] = []
    for row in rows or []:
        pid = str((row.get(key) if isinstance(row, dict) else getattr(row, key, "")) or "").strip()
        if pid and pid not in seen:
            seen.append(pid)
            if len(seen) >= _MAX_PATIENT_IDS:
                break
    return seen


def query_criteria(d: dict, fields) -> dict:
    """The non-empty search criteria of a query request, for the audit record."""
    return {f: d[f] for f in fields if d.get(f) not in (None, "", [])}


_recent_views: dict = {}
_VIEW_DEDUPE_SECONDS = 300


def log_view(event: str, key: str, **kwargs) -> None:
    """Audit a read of patient data, at most once per user/event/key per 5 min.

    Viewers fetch a series image by image (and a video in many range
    requests); without de-duplication one look at a study would write
    hundreds of identical records.
    """
    import time as _time
    now = _time.monotonic()
    ident = (kwargs.get("user", "-"), event, key)
    last = _recent_views.get(ident)
    if last is not None and now - last < _VIEW_DEDUPE_SECONDS:
        return
    if len(_recent_views) > 10000:
        _recent_views.clear()
    _recent_views[ident] = now
    log(event, **kwargs)
