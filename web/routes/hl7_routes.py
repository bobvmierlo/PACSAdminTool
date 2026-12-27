"""HL7 routes: send, templates, listener start/stop/status, message history."""

import json
import logging
import os
import threading
from datetime import datetime

from flask import Blueprint, jsonify, request

import web.context as ctx
from config.fileutil import write_json_atomic
from web.audit import log as _audit, log_view as _audit_view
from web.auth import require_admin, require_login
from web.helpers import _bad_request, _client_room, _log, _req_ip, _req_user, _require_hl7_fields

logger = logging.getLogger(__name__)

bp = Blueprint("hl7", __name__)

# ── Persisted inbound-message history ────────────────────────────────────────
# The last _HISTORY_MAX received messages survive a server restart, unlike the
# listener's in-memory deque or the browser's localStorage copy.

_HISTORY_MAX  = 200
_history_lock = threading.Lock()


def _history_path() -> str:
    # Resolved lazily so it tracks the live APP_DIR (PACS_DATA_DIR may be
    # re-evaluated when config.manager is reloaded, e.g. in tests).
    import config.manager as config_mod
    return os.path.join(config_mod.APP_DIR, "hl7_history.json")


def _history_load() -> list:
    try:
        with open(_history_path(), "r", encoding="utf-8") as fh:
            entries = json.load(fh)
        return entries if isinstance(entries, list) else []
    except (OSError, ValueError):
        return []


def _history_append(entry: dict) -> None:
    with _history_lock:
        entries = _history_load()
        entries.insert(0, entry)
        del entries[_HISTORY_MAX:]
        path = _history_path()
        try:
            write_json_atomic(path, entries)
        except OSError:
            logger.exception("Could not persist HL7 history")


def _history_clear() -> None:
    with _history_lock:
        try:
            os.remove(_history_path())
        except FileNotFoundError:
            pass
        except OSError:
            logger.exception("Could not clear HL7 history")


@bp.route("/api/hl7/templates", methods=["GET"])
def hl7_templates_list():
    """Return all available HL7 templates (name/description/filename only)."""
    from hl7_templates import load_templates
    templates = load_templates()
    return jsonify([
        {k: t[k] for k in ("name", "description", "filename", "custom", "host", "port")}
        for t in templates
    ])


@bp.route("/api/hl7/templates/<filename>", methods=["GET"])
def hl7_template_get(filename):
    """Return the full body of a specific template by filename."""
    from hl7_templates import load_templates
    for tmpl in load_templates():
        if tmpl["filename"] == filename:
            return jsonify(tmpl)
    return jsonify({"error": f"Template '{filename}' not found"}), 404


@bp.route("/api/hl7/templates/save", methods=["POST"])
def hl7_template_save():
    """Save a message, with or without fill-in fields, for later use."""
    from hl7_templates import save_template
    d = request.get_json(silent=True) or {}
    name = str(d.get("name") or "").strip()
    body = str(d.get("body") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "Template name is required"}), 400
    if not body:
        return jsonify({"ok": False, "error": "Template body is required"}), 400
    port = d.get("port") or None
    if port is not None and (not str(port).isdigit() or not 1 <= int(port) <= 65535):
        return jsonify({"ok": False, "error": "Port must be between 1 and 65535"}), 400
    try:
        filename = save_template(name, body, str(d.get("description") or "").strip(),
                                 str(d.get("host") or "").strip(), port)
    except OSError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500

    _audit("hl7.template.save", ip=_req_ip(), user=_req_user(),
           detail={"filename": filename})
    return jsonify({"ok": True, "filename": filename})


@bp.route("/api/hl7/templates/<filename>", methods=["DELETE"])
@require_login
def hl7_template_delete(filename):
    """Delete a saved message (not the ones that come with the program)."""
    from hl7_templates import delete_template
    if not delete_template(filename):
        return jsonify({"ok": False, "error": "Not a saved message."}), 404
    _audit("hl7.template.delete", ip=_req_ip(), user=_req_user(),
           detail={"filename": filename})
    return jsonify({"ok": True})


@bp.route("/api/hl7/send", methods=["POST"])
def hl7_send():
    """Send an HL7 message via MLLP.

    With "values" the fill-in fields ({acc}, {pid}, …) are replaced first; a
    field without a value is an error. "new_control_id" gives the message a
    fresh MSH-10. "preview" returns the finished message without sending it.
    ``ok`` means the receiver accepted the message, not just received it.
    """
    from hl7_module import placeholders as ph
    from hl7_module.messaging import send_mllp

    d = request.get_json(silent=True)
    if not (isinstance(d, dict) and d.get("preview") and d.get("message")):
        err = _require_hl7_fields(d)
        if err:
            return err
    values = d.get("values")
    if values is not None and not isinstance(values, dict):
        return _bad_request("'values' must be an object.")
    message = str(d["message"]).replace("\r\n", "\r").replace("\n", "\r")
    control_id = ph.new_control_id() if values is not None or d.get("new_control_id") else ""
    if values is not None:
        message, missing = ph.fill(message, values, control_id)
        if missing:
            return jsonify({"ok": False, "missing": missing,
                            "error": "No value for: " + ", ".join(missing)}), 400
    if d.get("new_control_id"):
        message = ph.set_control_id(message, control_id)
    if d.get("preview"):
        return jsonify({"ok": True, "message": message})

    detail = {"host": d["host"], "port": d["port"], "control_id": ph.control_id_of(message)}
    debug = bool(d.get("debug", False))
    try:
        to = _client_room()
        debug_active = debug or logger.isEnabledFor(logging.DEBUG)
        dbg = (lambda m: _log("hl7_send", m, "debug", to=to)) if debug_active else None
        delivered, response = send_mllp(d["host"], int(d["port"]), message, debug_callback=dbg)
        ack = ph.read_ack(response) if delivered else {}
        problem = "" if delivered else response
        if delivered and not response.strip():
            problem = "The receiver closed the connection without an acknowledgement."
        elif ack and ack["code"] not in ("AA", "CA"):
            problem = f"The receiver refused the message ({ack['code'] or 'no code'})" \
                      + (f": {ack['text']}" if ack["text"] else ".")
        elif ack and ack["control_id"] and detail["control_id"] \
                and ack["control_id"] != detail["control_id"]:
            problem = (f"The acknowledgement is for another message "
                       f"({ack['control_id']} instead of {detail['control_id']}).")
        ok = not problem
        _log("hl7_send", f"ACK received: {response[:200]}" if ok else f"FAILED: {problem[:200]}",
             "ok" if ok else "err", to=to)
        _audit("hl7.send", ip=_req_ip(), user=_req_user(),
               detail={**detail, **({"ack": ack["code"]} if ack else {})},
               result="ok" if ok else "error", error=problem[:200] or None)
        return jsonify({"ok": ok, "response": response or problem, "error": problem,
                        "ack": ack, "message": message})
    except Exception as e:
        logger.exception("HL7 Send error")
        _audit("hl7.send", ip=_req_ip(), user=_req_user(), detail=detail,
               result="error", error=str(e))
        return jsonify({"ok": False, "response": str(e), "error": str(e)}), 500


@bp.route("/api/hl7/listener/start", methods=["POST"])
@require_admin
def hl7_listener_start():
    """Start the HL7 MLLP listener."""
    d = request.get_json(silent=True) or {}
    try:
        port = int(d.get("port", ctx.config.get("hl7", {}).get("listen_port", 2575)))
        if not (1 <= port <= 65535):
            raise ValueError
    except (ValueError, TypeError):
        return _bad_request(
            f"'port' must be an integer between 1 and 65535, got: {d.get('port')!r}.")
    debug = bool(d.get("debug", False))

    from hl7_module.messaging import ACK_CODES, HL7Listener, shorten
    ack_code = str(d.get("ack_code", "AA")).upper()
    if ack_code not in ACK_CODES:
        return _bad_request(f"'ack_code' must be one of {list(ACK_CODES)}, got: {d.get('ack_code')!r}.")

    with ctx._listener_lock:
        if ctx._hl7_listener and ctx._hl7_listener.running:
            return jsonify({"ok": False, "message": "Listener already running"})

        def on_message(msg, addr):
            ts_iso = datetime.now().isoformat(timespec="seconds")
            # Shown and kept shortened when it is huge (an embedded document).
            msg = shorten(msg)
            _history_append({"ts": ts_iso, "from": f"{addr[0]}:{addr[1]}",
                             "message": msg})
            ctx.socketio.emit("hl7_message", {
                "ts":      datetime.now().strftime("%H:%M:%S"),
                "from":    f"{addr[0]}:{addr[1]}",
                "message": msg.replace("\r", "\n"),
            })
            _log("hl7_recv", f"Message received from {addr[0]}:{addr[1]}", "ok")

        debug_active = debug or logger.isEnabledFor(logging.DEBUG)
        dbg = (lambda m: _log("hl7_recv", m, "debug")) if debug_active else None

        def on_reject(host):
            _log("hl7_recv", f"Rejected connection from {host} (not in allowed sender hosts)", "warn")

        ctx._hl7_listener = HL7Listener(
            port=port, callback=on_message, debug_callback=dbg, ack_code=ack_code,
            allowed_hosts=ctx.config.get("hl7", {}).get("allowed_hosts"),
            reject_callback=on_reject)
        try:
            ctx._hl7_listener.start()
            _audit("hl7.listener.start", ip=_req_ip(), user=_req_user(),
                   detail={"port": port, "ack_code": ack_code})
            ack_note = "" if ack_code == "AA" else f" (returning {ack_code} ACKs)"
            if not ctx._hl7_listener.allowed_networks:
                _log("hl7_recv", "Every system on the network can send to this listener. "
                     "Set the allowed sender hosts to restrict it.", "warn")
            return jsonify({"ok": True, "message": f"HL7 listener started on port {port}{ack_note}"})
        except Exception as e:
            logger.exception("HL7 Listener start failed")
            _audit("hl7.listener.start", ip=_req_ip(), user=_req_user(),
                   detail={"port": port}, result="error", error=str(e))
            return jsonify({"ok": False, "message": str(e)}), 500


@bp.route("/api/hl7/listener/stop", methods=["POST"])
@require_admin
def hl7_listener_stop():
    """Stop the HL7 MLLP listener."""
    with ctx._listener_lock:
        if ctx._hl7_listener:
            ctx._hl7_listener.stop()
            ctx._hl7_listener = None
    _audit("hl7.listener.stop", ip=_req_ip(), user=_req_user())
    return jsonify({"ok": True, "message": "HL7 listener stopped"})


@bp.route("/api/hl7/listener/status", methods=["GET"])
def hl7_listener_status():
    """Return whether the HL7 listener is currently running."""
    with ctx._listener_lock:
        running = bool(ctx._hl7_listener and ctx._hl7_listener.running)
    return jsonify({"running": running})


@bp.route("/api/hl7/history", methods=["GET"])
def hl7_history():
    """Return the persisted inbound HL7 message history (newest first)."""
    messages = _history_load()
    _audit_view("hl7.history.view", "history", ip=_req_ip(), user=_req_user(),
                detail={"messages": len(messages),
                        "patient_ids": _pid3_list(messages)})
    return jsonify({"ok": True, "messages": messages})


def _pid3_list(entries, limit: int = 50) -> list[str]:
    """Patient identifiers (PID-3, first component) from stored HL7 messages."""
    ids: list[str] = []
    for entry in entries:
        for seg in str(entry.get("message", "")).replace("\r", "\n").split("\n"):
            if seg.startswith("PID|"):
                fields = seg.split("|")
                pid = fields[3].split("~")[0].split("^")[0].strip() if len(fields) > 3 else ""
                if pid and pid not in ids:
                    ids.append(pid)
                break
        if len(ids) >= limit:
            break
    return ids


@bp.route("/api/hl7/history/clear", methods=["POST"])
def hl7_history_clear():
    """Delete the persisted inbound HL7 message history."""
    _history_clear()
    _audit("hl7.history.clear", ip=_req_ip(), user=_req_user())
    return jsonify({"ok": True})
