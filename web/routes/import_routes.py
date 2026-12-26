"""Import images from outside and attach them to a worklist order.

The images are uploaded, or retrieved from the PACS when they are there
already without an order.
"""

import logging
import os
import secrets
import shutil
import threading
import time

from flask import Blueprint, jsonify, request

import config.manager
from dicom import order_import as oi
from web.audit import log as _audit
from web.auth import require_login
from web.helpers import (
    _bad_request,
    _calling_ae,
    _client_room,
    _dicom_tls,
    _local_ae,
    _log,
    _req_ip,
    _req_user,
    _require_dicom_fields,
    _upload_path,
)
from web.jobs import create_job, update_job

logger = logging.getLogger(__name__)
bp = Blueprint("order_import", __name__)

MAX_IDLE = 4 * 3600          # seconds before a forgotten import is deleted
BATCH = 100                  # images per association
CONFIRM_WAIT = 20            # seconds a PACS gets to list what it received

_ORDER_KEYS = ("PatientName", "PatientID", "PatientBirthDate", "PatientSex", "Accession",
               "StudyInstanceUID", "RequestedProcedureID", "Procedure", "StepID",
               "StepDescription", "ReferringPhysicianName")

_lock = threading.Lock()
_imports: dict[str, dict] = {}
_cleaner: threading.Timer | None = None


def _staging() -> str:
    return os.path.join(config.manager.APP_DIR, "import_staging")


def delete_leftovers() -> None:
    """Delete images that a previous run of the program left behind."""
    with _lock:
        active = {imp["dir"] for imp in _imports.values()}
    try:
        entries = list(os.scandir(_staging()))
    except OSError:
        return
    for entry in entries:
        try:
            if entry.path not in active and entry.stat().st_mtime < time.time() - MAX_IDLE:
                shutil.rmtree(entry.path, ignore_errors=True)
        except OSError:
            continue


def _discard(import_id: str) -> None:
    with _lock:
        imp = _imports.pop(import_id, None)
    if imp:
        shutil.rmtree(imp["dir"], ignore_errors=True)


def _clean_up() -> None:
    """Delete forgotten imports; runs as long as there are any."""
    global _cleaner
    delete_leftovers()
    cutoff = time.time() - MAX_IDLE
    with _lock:
        old = [k for k, v in _imports.items() if v["used"] < cutoff and not v["busy"]]
    for import_id in old:
        _discard(import_id)
    with _lock:
        _cleaner = None
        if _imports:
            _schedule_locked()


def _schedule_locked() -> None:
    global _cleaner
    if _cleaner is None:
        _cleaner = threading.Timer(600, _clean_up)
        _cleaner.daemon = True
        _cleaner.start()


def _open(import_id: str) -> dict | None:
    """The import, if it belongs to this user."""
    with _lock:
        imp = _imports.get(import_id)
        if imp is None or imp["user"] != _req_user():
            return None
        imp["used"] = time.time()
        return imp


def _gone():
    return jsonify({"ok": False, "error": "This import no longer exists. "
                                          "Choose the files again."}), 404


def _summary(import_id: str, imp: dict) -> dict:
    studies = oi.group_studies(imp["rows"])
    for s in studies:
        s["from_pacs"] = s["StudyInstanceUID"] in imp["sources"]
    return {"ok": True, "import_id": import_id, "images": len(imp["rows"]),
            "skipped": imp["skipped"], "studies": studies}


def _new_import() -> tuple[str, dict]:
    import_id = secrets.token_urlsafe(16)
    folder = os.path.join(_staging(), import_id)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    imp = {"dir": folder, "user": _req_user(), "used": time.time(), "busy": False,
           "rows": [], "skipped": 0, "count": 0, "lock": threading.Lock(),
           "sources": {},       # study UID → where it was retrieved from
           "fetch": None, "discard": False}
    with _lock:
        _imports[import_id] = imp
        _schedule_locked()
    return import_id, imp


def _busy():
    return jsonify({"ok": False, "error": "This import is still being retrieved or sent."}), 409


@bp.route("/api/import", methods=["POST"])
@require_login
def import_upload():
    """Upload files (form field files[]), in as many calls as needed.

    The first call returns an import_id to pass along with the next ones.
    Files that are not DICOM images (viewers, DICOMDIR) are skipped.
    """
    files = request.files.getlist("files[]")
    if not files:
        return _bad_request("No files uploaded.")
    import_id = request.form.get("import_id", "")
    if import_id:
        imp = _open(import_id)
        if imp is None:
            return _gone()
        if imp["busy"]:
            return _busy()
    else:
        import_id, imp = _new_import()
    with imp["lock"]:
        known = {r["SOPInstanceUID"] for r in imp["rows"]}
        for f in files:
            path = _upload_path(os.path.join(imp["dir"], "in"), f.filename, imp["count"], "file")
            imp["count"] += 1
            f.save(path)
            row = oi.read_summary(path)
            if row is None or row["SOPInstanceUID"] in known:
                imp["skipped"] += row is None
                os.remove(path)
                continue
            known.add(row["SOPInstanceUID"])
            imp["rows"].append({**row, "path": path})
        return jsonify(_summary(import_id, imp))


@bp.route("/api/import/fetch", methods=["POST"])
@require_login
def import_fetch():
    """Retrieve a study from the PACS into an import; returns a job id.

    The finished job has the same fields as an upload, plus ``received`` and
    ``expected``. Retrieves with C-GET, or C-MOVE when that is not offered.
    """
    d = request.get_json(silent=True)
    err = _require_dicom_fields(d)
    if err:
        return err
    study_uid = str(d.get("study_uid") or "").strip()
    if not study_uid or any(c in study_uid for c in "*?\\"):
        return _bad_request("Missing or invalid field: 'study_uid'.")
    import_id = str(d.get("import_id") or "")
    if import_id:
        imp = _open(import_id)
        if imp is None:
            return _gone()
    else:
        import_id, imp = _new_import()
    with _lock:
        if imp["busy"]:
            return _busy()
        imp["busy"] = True

    from dicom.diagnose import DiagnosisCancelled
    from dicom.fetch import StudyFetch
    from web.routes.diagnose_routes import _receiver

    server = {"ae_title": str(d["ae_title"]).strip(), "host": str(d["host"]).strip(),
              "port": int(d["port"])}
    calling = _calling_ae(d)
    ip, user = _req_ip(), _req_user()
    job_id = create_job("import_fetch")
    update_job(job_id, import_id=import_id, phase="query", counts={})
    try:
        fetch = imp["fetch"] = StudyFetch(
            _local_ae(), server, study_uid=study_uid, tls=_dicom_tls(), receiver=_receiver,
            calling_ae=calling,
            progress=lambda phase, **counts: update_job(job_id, phase=phase, counts=counts))
    except Exception as exc:
        imp["busy"] = False
        update_job(job_id, state="error", message=str(exc))
        return jsonify({"ok": False, "error": str(exc)}), 500

    def run():
        outcome: dict = {"state": "error"}
        got: dict = {}
        error = None
        try:
            folder = os.path.join(imp["dir"], "in", f"fetch-{secrets.token_hex(4)}")
            os.makedirs(folder)
            got = fetch.fetch(folder)
            with imp["lock"]:
                known = {r["SOPInstanceUID"] for r in imp["rows"]}
                for entry in sorted(os.scandir(folder), key=lambda e: e.name):
                    row = oi.read_summary(entry.path)
                    if row is None or row["SOPInstanceUID"] in known:
                        imp["skipped"] += row is None
                        os.remove(entry.path)
                        continue
                    known.add(row["SOPInstanceUID"])
                    imp["rows"].append({**row, "path": entry.path})
                expected = got["expected"]
                present = sum(r["StudyInstanceUID"] == study_uid for r in imp["rows"])
                imp["sources"][study_uid] = {
                    "server": server, "calling": calling,
                    "missing": max(0, (expected or 0) - present)}
                outcome = {"state": "completed", "study_uid": study_uid, "received": present,
                           "expected": expected, **_summary(import_id, imp)}
        except DiagnosisCancelled:
            error = "cancelled"
            outcome = {"state": "cancelled"}
        except Exception as exc:
            if type(exc).__name__ != "FetchError":
                logger.exception("Retrieving for an import failed")
            error = str(exc) or type(exc).__name__
        finally:
            imp["busy"], imp["fetch"], imp["used"] = False, None, time.time()
        _audit("dicom.import.fetch", ip=ip, user=user,
               detail={**server, "calling_ae": calling, "study_uid": study_uid, **got},
               result="error" if error else "ok", error=error)
        if imp["discard"]:
            _discard(import_id)
        update_job(job_id, **outcome, message=error or "")

    threading.Thread(target=run, daemon=True, name="import-fetch").start()
    return jsonify({"ok": True, "job_id": job_id, "import_id": import_id})


@bp.route("/api/import/<import_id>", methods=["DELETE"])
@require_login
def import_cancel(import_id):
    """Delete an import; stops a retrieve that is still running."""
    imp = _open(import_id)
    if imp is None:
        return _gone()
    fetch = imp["fetch"]
    if fetch is not None:
        imp["discard"] = True
        fetch.cancel()
        if imp["busy"]:
            return jsonify({"ok": True})
    elif imp["busy"]:
        return _busy()
    _discard(import_id)
    return jsonify({"ok": True})


def _selection(imp: dict, body: dict):
    """(rows, order, comparisons, error) for the chosen studies and order."""
    order = body.get("order")
    if not isinstance(order, dict):
        return None, None, None, "Choose an order first."
    order = {k: str(order.get(k) or "").strip() for k in _ORDER_KEYS}
    if not order["PatientID"] or not order["PatientName"]:
        return None, None, None, "The order has no patient ID or name."
    keys = body.get("studies")
    studies = [s for s in oi.group_studies(imp["rows"])
               if isinstance(keys, list) and s["key"] in keys]
    if not studies:
        return None, None, None, "Choose at least one study."
    chosen = {s["key"] for s in studies}
    rows = [r for r in imp["rows"] if r["study_key"] in chosen]
    comparisons = []
    for s in studies:
        fields = oi.compare(s, order)
        comparisons.append({"key": s["key"], "fields": fields, "mismatch": oi.mismatch(fields)})
    return rows, order, comparisons, None


@bp.route("/api/import/<import_id>/check", methods=["POST"])
@require_login
def import_check(import_id):
    """Compare the patient in the chosen studies with the one in the order."""
    imp = _open(import_id)
    if imp is None:
        return _gone()
    _rows, _order, comparisons, error = _selection(imp, request.get_json(silent=True) or {})
    if error:
        return _bad_request(error)
    return jsonify({"ok": True, "comparisons": comparisons,
                    "mismatch": any(c["mismatch"] for c in comparisons)})


def _confirm(server: dict, calling: str, tls, study_uid: str, sent: set[str]) -> dict:
    """Does the PACS list what it accepted? {"listed": number, or None}.

    The originals may be cleaned up later, so "accepted" is not enough.
    """
    from dicom.fetch import list_instances
    deadline = time.monotonic() + CONFIRM_WAIT
    while True:
        try:
            present = list_instances(calling, server, study_uid, tls)
        except Exception:
            logger.exception("Could not check the sent study")
            present = None
        listed = None if present is None else len(sent & present)
        if listed in (None, len(sent)) or time.monotonic() > deadline:
            return {"listed": listed}
        time.sleep(2)


def _late(sources: dict, rows: list[dict], tls) -> int:
    """Images that reached the PACS after we retrieved the study."""
    from dicom.fetch import list_instances
    ours = {r["SOPInstanceUID"] for r in rows}
    late = 0
    for uid, src in sources.items():
        try:
            present = list_instances(src["calling"], src["server"], uid, tls) or set()
        except Exception:
            logger.exception("Could not check the original study")
            continue
        late += max(0, len(present - ours) - src["missing"])
    return late


@bp.route("/api/import/<import_id>/send", methods=["POST"])
@require_login
def import_send(import_id):
    """Attach the chosen studies to the order and send them; returns a job id.

    study_uid: "order" (default) puts everything in the study of the order,
    "keep" leaves the UIDs as they are; not possible for studies that came
    from a PACS, since that still has the originals. A patient that does not
    match needs "confirmed": true, an incomplete retrieve "accept_incomplete":
    true. Afterwards the job tells whether the PACS lists all images.
    """
    imp = _open(import_id)
    if imp is None:
        return _gone()
    body = request.get_json(silent=True)
    err = _require_dicom_fields(body)
    if err:
        return err
    rows, order, comparisons, error = _selection(imp, body)
    if error:
        return _bad_request(error)
    mode = body.get("study_uid", "order")
    if mode not in ("order", "keep"):
        return _bad_request("'study_uid' must be 'order' or 'keep'.")
    study_uids = {r["StudyInstanceUID"] for r in rows}
    sources = {uid: imp["sources"][uid] for uid in study_uids if uid in imp["sources"]}
    if sources and mode == "keep":
        return _bad_request("The PACS still has the originals, so the UIDs must change.")
    if mode == "order" and not order["StudyInstanceUID"] and not sources:
        return _bad_request("The order has no Study Instance UID; keep the original one.")
    if mode == "order" and order["StudyInstanceUID"] in sources:
        return _bad_request("This study already has the Study Instance UID of the order.")
    if mode == "order":
        order["StudyInstanceUID"] = oi.study_uid_for(order, rows)
    missing = sum(src["missing"] for src in sources.values())
    if missing and body.get("accept_incomplete") is not True:
        return jsonify({"ok": False, "missing": missing,
                        "error": f"{missing} image(s) could not be retrieved."}), 409
    mismatched = any(c["mismatch"] for c in comparisons)
    if mismatched and body.get("confirmed") is not True:
        return jsonify({"ok": False, "mismatch": True, "comparisons": comparisons,
                        "error": "The patient in the files does not match the order."}), 409
    with _lock:
        if imp["busy"]:
            return _busy()
        imp["busy"] = True

    server = {"ae_title": str(body["ae_title"]).strip(), "host": str(body["host"]).strip(),
              "port": int(body["port"])}
    calling, tls, modified_by = _calling_ae(body), _dicom_tls(), _local_ae()
    ip, user, to = _req_ip(), _req_user(), _client_room()
    job_id = create_job("import")
    update_job(job_id, total=len(rows), done=0)
    uid_map = oi.uid_mapping(rows, order["StudyInstanceUID"]) if mode == "order" else None

    def run():
        from dicom.operations import c_store
        out = os.path.join(imp["dir"], "out")
        errors: list[str] = []
        sent_uids: set[str] = set()
        after: dict = {}
        sent = 0
        ok = False
        try:
            for start in range(0, len(rows), BATCH):
                paths = []
                for i, r in enumerate(rows[start:start + BATCH]):
                    target = os.path.join(out, f"{start + i:06d}.dcm")
                    try:
                        oi.convert_file(r["path"], target, order, uid_map, modified_by)
                        paths.append(target)
                    except Exception as exc:
                        errors.append(f"{os.path.basename(r['path'])}: {exc}")
                results: dict[str, bool] = {}
                if paths:
                    good, msg = c_store(
                        calling, server["host"], server["port"], server["ae_title"], paths,
                        tls=tls, file_result=lambda p, k, d: results.__setitem__(p, k))
                    if not good:
                        errors.append(msg)
                    sent += sum(results.values())
                shutil.rmtree(out, ignore_errors=True)
                update_job(job_id, done=start + len(rows[start:start + BATCH]), sent=sent)
                for i, r in enumerate(rows[start:start + BATCH]):
                    if results.get(os.path.join(out, f"{start + i:06d}.dcm")):
                        sent_uids.add((uid_map or {}).get(r["SOPInstanceUID"],
                                                         r["SOPInstanceUID"]))
                if paths and not results:
                    break                    # no connection: the rest will fail too
            ok = sent == len(rows)
            message = f"Sent {sent} of {len(rows)} image(s)."
            if not ok and errors:
                message += " " + errors[0]
            if ok and mode == "order":
                update_job(job_id, phase="confirm")
                after = _confirm(server, calling, tls, order["StudyInstanceUID"], sent_uids)
                after["late"] = _late(sources, rows, tls)
        except Exception as exc:
            logger.exception("Import failed")
            errors.append(str(exc))
            message = f"Sent {sent} of {len(rows)} image(s). {exc}"
        finally:
            imp["busy"] = False
            imp["used"] = time.time()
        _audit("dicom.import", ip=ip, user=user, detail={
            **server, "calling_ae": calling, "images": len(rows), "sent": sent,
            "patient_id": order["PatientID"], "accession": order["Accession"],
            "study_uid": order["StudyInstanceUID"] if mode == "order" else "kept",
            "original_patient_ids": sorted({r["PatientID"] for r in rows}),
            "original_study_uids": sorted({r["StudyInstanceUID"] for r in rows}),
            "from_pacs": sorted(src["server"]["ae_title"] for src in sources.values()),
            "missing": missing, **after, "mismatch_confirmed": mismatched},
            result="ok" if ok else "error", error=None if ok else message)
        _log("import", message, "ok" if ok else "err", to=to)
        if ok:
            # Studies that were not chosen can still go to another order.
            sent_paths = {r["path"] for r in rows}
            with imp["lock"]:
                imp["rows"] = [r for r in imp["rows"] if r["path"] not in sent_paths]
                for path in sent_paths:
                    try:
                        os.remove(path)
                    except OSError:
                        logger.warning("Could not delete %s", path)
            if not imp["rows"]:
                _discard(import_id)
        update_job(job_id, state="completed" if ok else "error", message=message, sent=sent,
                   errors=errors[:20], remaining=len(imp["rows"]), **after)

    threading.Thread(target=run, daemon=True, name="order-import").start()
    return jsonify({"ok": True, "job_id": job_id, "images": len(rows)})
