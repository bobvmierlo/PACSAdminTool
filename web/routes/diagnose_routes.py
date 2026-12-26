"""Study diagnosis routes.

POST /api/dicom/diagnose                 Start a diagnosis; returns a job id.
POST /api/dicom/diagnose/<id>/cancel     Stop it.

Progress and the final result are read through GET /api/jobs/<id>: ``phase``
and ``counts`` while running, ``result`` once completed.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager

from flask import Blueprint, jsonify, request

import web.context as ctx
from web.audit import log as _audit
from web.auth import require_login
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
bp = Blueprint("diagnose", __name__)

# One at a time: a diagnosis moves whole studies, and C-MOVE needs our port.
_lock = threading.Lock()
_running: dict = {}     # {"job_id": ..., "diagnosis": ...} while one runs

# The listener has room for one tap; an import may retrieve at the same time.
_receiver_lock = threading.Lock()
RECEIVER_WAIT = 300


@contextmanager
def _receiver(sink, sop_classes, on_negotiated):
    """The receiver below, for one retrieve at a time."""
    if not _receiver_lock.acquire(timeout=RECEIVER_WAIT):
        raise OSError("the receiver is in use by another retrieve; try again later")
    try:
        with _open_receiver(sink, sop_classes, on_negotiated):
            yield
    finally:
        _receiver_lock.release()


@contextmanager
def _open_receiver(sink, sop_classes, on_negotiated):
    """Deliver C-STORE requests to our AE title to *sink* (for C-MOVE).

    Uses the DICOM Receiver when it is running, since only one listener can
    have the port the archive knows us by; other senders keep working.
    Otherwise a temporary listener is started. Raises OSError if that fails.
    """
    from dicom.operations import SCPListener

    def tap(event):
        return sink.store(event) if sink.belongs(event) else None

    with ctx._listener_lock:
        listener = ctx._scp_listener
        own = not (listener and listener.running)
        if own:
            local = ctx.config.get("local_ae", {})
            listener = SCPListener(
                ae_title=_local_ae(), port=int(local.get("port") or 11112),
                storage_dir=sink.dir, tls=_dicom_tls(),
                allowed_calling_aes=local.get("allowed_calling_aes"),
                allowed_hosts=local.get("allowed_hosts"),
                # Not running as a receiver: turn away everything else.
                store_handler=lambda event: 0xA700,
                accept_storage_commitment=False)
            listener.start()
    try:
        listener.add_storage_classes(sop_classes)
        listener.negotiation_tap = on_negotiated
        listener.store_tap = tap
        yield
    finally:
        listener.store_tap = listener.negotiation_tap = None
        if own:
            listener.stop()


def _server(d) -> dict:
    return {"ae_title": str(d["ae_title"]).strip(), "host": str(d["host"]).strip(),
            "port": int(d["port"])}


@bp.route("/api/dicom/diagnose", methods=["POST"])
@require_login
def diagnose_start():
    """Start a study diagnosis in the background."""
    d = request.get_json(silent=True)
    err = _require_dicom_fields(d)
    if err:
        return err
    servers = {}
    for key in ("target", "reference"):
        if d.get(key):
            if not isinstance(d[key], dict):
                return _bad_request(f"'{key}' must be an object.")
            err = _require_dicom_fields(d[key])
            if err:
                return err
            servers[key] = _server(d[key])
    study_uid = str(d.get("study_uid") or "").strip()
    accession = str(d.get("accession") or "").strip()
    if not study_uid and not accession:
        return _bad_request("Missing required field: 'study_uid' or 'accession'.")
    if any(c in study_uid + accession for c in "*?\\"):
        return _bad_request("Wildcards are not allowed: a diagnosis covers one study.")
    method = d.get("method") or "get"
    if method not in ("get", "move", "none"):
        return _bad_request("'method' must be 'get', 'move' or 'none'.")

    from dicom.diagnose import DiagnosisCancelled, StudyDiagnosis

    with _lock:
        if _running:
            return jsonify({"ok": False, "code": "busy",
                            "error": "Another diagnosis is still running."}), 409
        job_id = create_job("diagnose")

        def on_progress(phase, **counts):
            update_job(job_id, phase=phase, counts=counts)

        try:
            diagnosis = StudyDiagnosis(
                _local_ae(), _server(d), study_uid=study_uid, accession=accession,
                method=method, tls=_dicom_tls(), receiver=_receiver, calling_ae=_calling_ae(d),
                progress=on_progress, **servers)
        except Exception as exc:
            logger.exception("Diagnosis setup error")
            update_job(job_id, state="error", message=str(exc))
            return jsonify({"ok": False, "error": str(exc)}), 500
        _running.update(job_id=job_id, diagnosis=diagnosis)

    ip, user = _req_ip(), _req_user()

    def audit(result, error=None):
        _audit("dicom.diagnose", ip=ip, user=user,
               detail={"ae_title": d["ae_title"], "host": d["host"], "method": method,
                       "study_uid": diagnosis.study_uid, "accession": accession,
                       **{k: v["ae_title"] for k, v in servers.items()}},
               result=result, error=error)

    def run():
        try:
            result = diagnosis.run()
            audit("ok")
            update_job(job_id, state="completed", result=result)
        except DiagnosisCancelled:
            audit("cancelled")
            update_job(job_id, state="cancelled")
        except Exception as exc:
            logger.exception("Diagnosis failed")
            audit("error", str(exc))
            update_job(job_id, state="error", message=f"{type(exc).__name__}: {exc}")
        finally:
            with _lock:
                _running.clear()

    threading.Thread(target=run, daemon=True, name="diagnose").start()
    return jsonify({"ok": True, "job_id": job_id})


@bp.route("/api/dicom/diagnose/<job_id>/cancel", methods=["POST"])
@require_login
def diagnose_cancel(job_id):
    """Stop a running diagnosis."""
    with _lock:
        diagnosis = _running.get("diagnosis") if _running.get("job_id") == job_id else None
    if diagnosis is None:
        return jsonify({"ok": False, "error": "Unknown job id"}), 404
    diagnosis.cancel()
    return jsonify({"ok": True})
