"""Connection routes: monitoring status, test message, connection test."""

import logging
import threading

from flask import Blueprint, jsonify, request

import web.context as ctx
from web import monitor
from web.audit import log as _audit
from web.auth import require_admin, require_login
from web.helpers import (
    _bad_request,
    _calling_ae,
    _dicom_tls,
    _local_ae,
    _req_ip,
    _req_user,
    _require_dicom_fields,
)
from web.jobs import create_job, update_job

logger = logging.getLogger(__name__)
bp = Blueprint("monitor", __name__)


@bp.route("/api/monitor/status", methods=["GET"])
@require_login
def monitor_status():
    """Current state and recent history of the watched nodes."""
    m = monitor.get_monitor()
    if m is None:
        return jsonify({"ok": True, "enabled": False, "nodes": []})
    return jsonify({"ok": True, **m.status()})


@bp.route("/api/monitor/test", methods=["POST"])
@require_admin
def monitor_test():
    """Send a test message to the webhook (the given one or the saved one)."""
    d = request.get_json(silent=True) or {}
    cfg = monitor.settings(ctx.config)
    url = str(d.get("webhook_url") or "").strip() or cfg["webhook_url"]
    fmt = d.get("webhook_format") or cfg["webhook_format"]
    if not url:
        return _bad_request("Enter a webhook address first.")
    error = monitor.validate({"webhook_url": url, "webhook_format": fmt})
    if error:
        return _bad_request(error)
    error = monitor.get_monitor().test(url, fmt)
    _audit("monitor.test", ip=_req_ip(), user=_req_user(),
           result="error" if error else "ok", error=error or None)
    return jsonify({"ok": not error, "error": error})


# ── connection test ──────────────────────────────────────────────────────────

def _receiver_state() -> dict:
    with ctx._listener_lock:
        scp = ctx._scp_listener
        if not (scp and scp.running):
            return {"running": False}
        return {"running": True, "ae_title": scp.ae_title, "port": scp.port}


@bp.route("/api/dicom/conntest", methods=["POST"])
@require_login
def conntest_start():
    """Test the whole connection with one node; returns a job id.

    GET /api/jobs/<id> gives the finished ``steps`` while it runs.
    """
    d = request.get_json(silent=True)
    err = _require_dicom_fields(d)
    if err:
        return err
    from dicom.conntest import STEPS, ConnectionTest

    server = {"ae_title": str(d["ae_title"]).strip(), "host": str(d["host"]).strip(),
              "port": int(d["port"])}
    calling, tls = _calling_ae(d), _dicom_tls()
    ip, user = _req_ip(), _req_user()
    job_id = create_job("conntest")
    about = {"server": server, "local_ae": _local_ae(), "calling_ae": calling,
             "tls": bool(tls), "all_steps": STEPS}
    update_job(job_id, steps=[], **about)
    steps: list[dict] = []

    def on_step(step):
        steps.append(step)
        update_job(job_id, steps=list(steps))

    def run():
        try:
            ConnectionTest(_local_ae(), server, calling_ae=calling, tls=tls,
                           receiver=_receiver_state(), on_step=on_step).run()
            failed = [s["id"] for s in steps if s["status"] == "error"]
            _audit("dicom.conntest", ip=ip, user=user,
                   detail={**server, "calling_ae": calling, "failed": failed},
                   result="error" if failed else "ok")
            update_job(job_id, state="completed")
        except Exception as exc:
            logger.exception("Connection test failed")
            update_job(job_id, state="error", message=f"{type(exc).__name__}: {exc}")

    threading.Thread(target=run, daemon=True, name="conntest").start()
    return jsonify({"ok": True, "job_id": job_id, **about})
