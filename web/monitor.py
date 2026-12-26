"""Watches the saved DICOM nodes and the relay, and warns through a webhook.

Every round a C-ECHO goes to each system preset. One miss means nothing — a
PACS may be restarting — so an alarm needs several misses in a row. Then one
message goes out, and another when the node answers again.

For the relay it reports new objects in quarantine, a destination that keeps
refusing, and a listener that cannot start.

Messages never contain patient data: only names of nodes and projects,
counts, and technical errors.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

DEFAULTS = {
    "enabled": False,
    "interval_minutes": 5,
    "failures_before_alert": 3,
    "excluded": [],            # names of presets that are not watched
    "relay": True,
    "webhook_url": "",
    "webhook_format": "auto",  # "auto" | "teams" | "text"
}
FORMATS = ("auto", "teams", "text")

HISTORY = 288                  # rounds kept per node: a day at 5 minutes
MAX_PENDING = 50               # undelivered messages kept
RELAY_SEND_FAILURES = 3        # failed rounds in a row before an alarm
QUARANTINE_QUIET = 15 * 60     # seconds between quarantine messages per project
_TICK = 5

_TEAMS_HOSTS = (".webhook.office.com", ".logic.azure.com", ".powerplatform.com",
                ".powerautomate.com", ".azure-apihub.net")


def settings(config: dict) -> dict:
    return {**DEFAULTS, **(config.get("monitoring") or {})}


def validate(cfg: dict) -> str | None:
    """Error message for a "monitoring" config section, or None."""
    unknown = set(cfg) - set(DEFAULTS)
    if unknown:
        return f"Unknown monitoring setting(s): {sorted(unknown)}"
    for key in ("enabled", "relay"):
        if key in cfg and not isinstance(cfg[key], bool):
            return f"monitoring.{key} must be a boolean."
    for key, low, high in (("interval_minutes", 1, 1440), ("failures_before_alert", 1, 100)):
        value = cfg.get(key, DEFAULTS[key])
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            return f"monitoring.{key} must be a whole number between {low} and {high}."
    if not isinstance(cfg.get("excluded", []), list) or \
            not all(isinstance(n, str) for n in cfg.get("excluded", [])):
        return "monitoring.excluded must be a list of preset names."
    if cfg.get("webhook_format", "auto") not in FORMATS:
        return f"monitoring.webhook_format must be one of {', '.join(FORMATS)}."
    url = cfg.get("webhook_url", "")
    if not isinstance(url, str) or len(url) > 2048:
        return "monitoring.webhook_url must be a text of at most 2048 characters."
    if url:
        try:
            parts = urlparse(url)
            valid = parts.scheme in ("https", "http") and bool(parts.hostname)
        except ValueError:
            valid = False
        if not valid:
            return "monitoring.webhook_url must be an http(s) address."
    return None


# ── webhook ──────────────────────────────────────────────────────────────────

def payload(url: str, fmt: str, title: str, text: str, good: bool) -> dict:
    """The JSON body: an Adaptive Card for Teams, {"text": …} for the rest."""
    if fmt == "auto":
        host = (urlparse(url).hostname or "").lower()
        fmt = "teams" if host.endswith(_TEAMS_HOSTS) else "text"
    if fmt == "text":
        return {"text": f"{title}\n{text}"}
    return {"type": "message", "attachments": [{
        "contentType": "application/vnd.microsoft.card.adaptive",
        "contentUrl": None,
        "content": {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard", "version": "1.4",
            "body": [
                {"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium",
                 "color": "Good" if good else "Attention", "wrap": True},
                {"type": "TextBlock", "text": text, "wrap": True},
            ]},
    }]}


def deliver(url: str, fmt: str, title: str, text: str, good: bool) -> str:
    """Post one message. Returns "" or an error without the (secret) address."""
    import requests
    try:
        res = requests.post(url, json=payload(url, fmt, title, text, good), timeout=10,
                            allow_redirects=False)
    except requests.exceptions.RequestException as exc:
        return f"The webhook could not be reached ({type(exc).__name__})."
    if res.ok:
        return ""
    return f"The webhook answered with status {res.status_code}."


# ── the monitor ──────────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Monitor:
    """echo(ae) -> (ok, message); relay() -> list of pipeline states."""

    def __init__(self, get_config, echo, relay, log, audit, state_path, translate,
                 send=deliver):
        self._get_config, self._echo, self._relay = get_config, echo, relay
        self._log, self._audit, self._t, self._send = log, audit, translate, send
        self._state_path = state_path
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._next = 0.0
        self.nodes: dict[str, dict] = {}
        self.pipelines: dict[str, dict] = {}
        self.pending: deque = deque(maxlen=MAX_PENDING)
        self.last_round = ""
        self.delivery = {"last_ok": "", "last_error": "", "last_error_at": ""}
        self._load()

    # ── state on disk: an alarm must survive a restart, or its "solved"
    #    message never comes ────────────────────────────────────────────────
    def _load(self) -> None:
        try:
            with open(self._state_path, encoding="utf-8") as fh:
                state = json.load(fh)
            for name, n in state["nodes"].items():
                self.nodes[name] = {**n, "history": deque(n.get("history") or [], HISTORY)}
            self.pipelines = state["pipelines"]
            self.pending.extend(state["pending"])
        except FileNotFoundError:
            pass
        except Exception:
            logger.warning("Could not read the monitoring state", exc_info=True)

    def _save(self) -> None:
        with self._lock:
            state = {"nodes": {k: {**n, "history": list(n["history"])}
                               for k, n in self.nodes.items()},
                     "pipelines": self.pipelines, "pending": list(self.pending)}
        tmp = self._state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            os.replace(tmp, self._state_path)
        except OSError:
            logger.warning("Could not store the monitoring state", exc_info=True)

    # ── lifecycle ──────────────────────────────────────────────────────────
    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="monitor")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def _loop(self) -> None:
        while not self._stop.wait(_TICK):
            cfg = settings(self._get_config())
            if not cfg["enabled"]:
                self._next = 0.0
                continue
            # A shorter interval takes effect now, not after the old one.
            due = min(self._next, time.monotonic() + cfg["interval_minutes"] * 60)
            if time.monotonic() < due:
                continue
            self._next = time.monotonic() + cfg["interval_minutes"] * 60
            try:
                self.round()
            except Exception:
                logger.exception("Monitoring round failed")

    # ── one round ──────────────────────────────────────────────────────────
    def round(self) -> None:
        cfg = settings(self._get_config())
        presets = {str(ae["name"]): ae for ae in self._get_config().get("remote_aes") or []
                   if ae.get("name") and ae.get("host") and ae.get("port") and ae.get("ae_title")
                   and ae["name"] not in cfg["excluded"]}
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(self._timed_echo, presets.values()))
        with self._lock:
            self.nodes = {k: v for k, v in self.nodes.items() if k in presets}
            for (name, ae), (ok, message, ms) in zip(presets.items(), results):
                self._judge_node(name, ae, ok, message, ms, cfg["failures_before_alert"])
            if cfg["relay"]:
                self._check_relay()
            self.last_round = _now()
        self._flush(cfg)
        self._save()

    def _timed_echo(self, ae: dict) -> tuple[bool, str, int]:
        started = time.monotonic()
        try:
            ok, message = self._echo(ae)
        except Exception as exc:
            ok, message = False, f"{type(exc).__name__}: {exc}"
        return ok, message, round((time.monotonic() - started) * 1000)

    def _judge_node(self, name, ae, ok, message, ms, threshold) -> None:
        node = self.nodes.setdefault(name, {
            "status": "unknown", "since": _now(), "failures": 0, "alarmed": False,
            "history": deque(maxlen=HISTORY)})
        now = _now()
        status = "ok" if ok else "error"
        if node["status"] != status:
            node["status"], node["since"] = status, now
        node.update(ae_title=ae["ae_title"], host=ae["host"], port=ae["port"],
                    message=message, checked=now, latency_ms=ms if ok else None)
        node["history"].append([now, ok, ms if ok else None])
        node["failures"] = 0 if ok else node["failures"] + 1
        where = f"{ae['ae_title']}@{ae['host']}:{ae['port']}"
        if not ok and not node["alarmed"] and node["failures"] >= threshold:
            node["alarmed"] = True
            self._notify("node_down", False, name=name, where=where, message=message,
                         n=node["failures"])
        elif ok and node["alarmed"]:
            node["alarmed"] = False
            self._notify("node_up", True, name=name, where=where)

    def _check_relay(self) -> None:
        current = {p["id"]: p for p in self._relay()}
        self.pipelines = {k: v for k, v in self.pipelines.items() if k in current}
        for pid, p in current.items():
            seen = self.pipelines.setdefault(pid, {
                "run": p["run"], "quarantined": p["quarantined"], "reported_at": 0.0,
                "sending": False, "listening": False})
            if seen["run"] != p["run"]:              # restarted: its counters are new
                seen["run"], seen["quarantined"] = p["run"], {}
            new = {k: n - seen["quarantined"].get(k, 0) for k, n in p["quarantined"].items()}
            new = {k: n for k, n in new.items() if n > 0}
            if new and time.time() - seen["reported_at"] >= QUARANTINE_QUIET:
                seen["quarantined"], seen["reported_at"] = dict(p["quarantined"]), time.time()
                reasons = "; ".join(f"{n}× {self._t('relay.stage_' + k)}" for k, n in new.items())
                self._notify("relay_quarantine", False, name=p["name"], n=sum(new.values()),
                             reasons=reasons)
            self._edge(seen, "sending", p["send_failures"] >= RELAY_SEND_FAILURES,
                       p["send_failures"] == 0, "relay_send", name=p["name"],
                       n=p["waiting"], message=p["send_error"])
            self._edge(seen, "listening", bool(p["listen_error"]), not p["listen_error"],
                       "relay_listen", name=p["name"], message=p["listen_error"] or "")

    def _edge(self, seen: dict, key: str, bad: bool, good: bool, event: str, **values) -> None:
        """Report a problem once, and once more when it is over."""
        if bad and not seen[key]:
            seen[key] = True
            self._notify(event + "_down", False, **values)
        elif good and seen[key]:
            seen[key] = False
            self._notify(event + "_up", True, **values)

    # ── messages ───────────────────────────────────────────────────────────
    def _notify(self, event: str, good: bool, **values) -> None:
        title = self._t(f"monitor.{event}_title", **values)
        text = self._t(f"monitor.{event}_text", **values)
        self._log(f"{title} {text}", "ok" if good else "err")
        self._audit("monitor.solved" if good else "monitor.alarm", {"event": event, **values})
        self.pending.append({"title": title, "text": text, "good": good, "ts": _now()})

    def _flush(self, cfg: dict) -> None:
        """Deliver what is waiting; what fails is tried again next round."""
        url = cfg["webhook_url"]
        if not url:
            self.pending.clear()       # on screen and in the log only
            return
        while self.pending:
            m = self.pending[0]
            stamp = datetime.fromisoformat(m["ts"]).astimezone().strftime("%d-%m-%Y %H:%M")
            error = self._send(url, cfg["webhook_format"], m["title"],
                               f"{m['text']} ({stamp})", m["good"])
            if error:
                if self.delivery["last_error"] != error:
                    self._log(error, "err")
                self.delivery.update(last_error=error, last_error_at=_now())
                return
            self.pending.popleft()
            self.delivery.update(last_ok=_now(), last_error="")

    def test(self, url: str, fmt: str) -> str:
        """Send a test message; returns "" or an error."""
        return self._send(url, fmt, self._t("monitor.test_title"),
                          self._t("monitor.test_text"), True)

    def status(self) -> dict:
        cfg = settings(self._get_config())
        with self._lock:
            nodes = [{"name": name, **n, "history": list(n["history"])}
                     for name, n in self.nodes.items()]
            return {"enabled": cfg["enabled"], "interval_minutes": cfg["interval_minutes"],
                    "failures_before_alert": cfg["failures_before_alert"],
                    "last_round": self.last_round, "nodes": nodes,
                    "webhook": bool(cfg["webhook_url"]), "pending": len(self.pending),
                    "delivery": dict(self.delivery)}


# ── wiring ───────────────────────────────────────────────────────────────────

_monitor: Monitor | None = None


def relay_states() -> list[dict]:
    from dicom.relay import get_manager
    states = []
    for p in list(get_manager().pipelines.values()):
        s = p.stats
        states.append({
            "id": p.id, "name": p.cfg.get("name") or p.id, "run": p.run_id,
            "quarantined": dict(s.quarantined_by_stage), "send_failures": s.send_failures_in_a_row,
            "send_error": s.last_send_error or "", "waiting": p.queue_sizes()["outgoing"],
            "listen_error": p.listen_error if p.cfg.get("enabled") else None})
    return states


def start(get_config, app_dir: str) -> Monitor:
    """(Re)start the monitor of this process."""
    global _monitor
    from locales import t
    from web.audit import log as audit_log
    from web.helpers import _dicom_tls, _local_ae, _log

    def echo(ae):
        from dicom.operations import c_echo
        return c_echo(_local_ae(), ae["host"], int(ae["port"]), ae["ae_title"], tls=_dicom_tls())

    if _monitor:
        _monitor.stop()
    os.makedirs(app_dir, exist_ok=True)
    _monitor = Monitor(
        get_config, echo, relay_states,
        log=lambda m, level: _log("monitor", m, level),
        audit=lambda event, detail: audit_log(
            event, user="monitor", detail=detail,
            result="error" if event == "monitor.alarm" else "ok"),
        state_path=os.path.join(app_dir, "monitor_state.json"), translate=t)
    _monitor.start()
    return _monitor


def get_monitor() -> Monitor | None:
    return _monitor
