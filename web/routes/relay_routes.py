"""Anonymisation relay routes: pipelines, status, lookup, registry, quarantine,
blackout rules.

Who may do what:
  * any logged-in user — see status and recent (pseudonymised) studies, look
    up the original patient (when the pipeline allows users), view and
    release quarantined instances;
  * admins — create/change pipelines, manage the pseudonym registry, export
    it, edit blackout rules, force-release without blackout, delete.
Every re-identification (lookup, registry view/export, quarantine preview)
is written to the audit log (NEN 7513).
"""

import base64
import io
import logging
import os
import tempfile

from flask import Blueprint, Response, jsonify, request, send_file

import web.context as ctx
from web.audit import changes as _changes, log as _audit, log_view as _audit_view
from web.auth import is_admin, require_admin, require_login
from web.helpers import _req_ip, _req_user

logger = logging.getLogger(__name__)

bp = Blueprint("relay", __name__)


def _mgr():
    from dicom.relay import get_manager
    return get_manager()


def _pipeline_cfg(pid: str):
    for p in _mgr().load_pipelines():
        if p["id"] == pid:
            return p
    return None


def _runtime(pid: str):
    return _mgr().pipelines.get(pid)


def _not_found():
    return jsonify({"ok": False, "error": "Pipeline not found."}), 404


def _ready():
    if _mgr().store is None:
        return jsonify({"ok": False, "error": "The relay is not running."}), 503
    return None


def _may_lookup(p: dict) -> bool:
    return is_admin() or p.get("lookup", "users") == "users"


# ── Pipelines ────────────────────────────────────────────────────────────────

@bp.route("/api/relay/pipelines", methods=["GET"])
@require_login
def relay_pipelines():
    err = _ready()
    if err:
        return err
    m = _mgr()
    status = m.status()
    out = []
    for p in m.load_pipelines():
        item = dict(p)
        item["status"] = status.get(p["id"])
        item["totals"] = m.store.stats(p["id"])
        out.append(item)
    from dicom.relay import default_pipeline
    return jsonify({"ok": True, "pipelines": out, "defaults": default_pipeline(),
                    "settings": m.settings(), "is_admin": is_admin()})


@bp.route("/api/relay/pipelines", methods=["POST"])
@require_admin
def relay_pipeline_save():
    err = _ready()
    if err:
        return err
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "Request body must be a JSON object."}), 400
    body.pop("status", None)
    body.pop("totals", None)
    is_new = not body.get("id")
    if not is_new and _pipeline_cfg(body["id"]) is None:
        return _not_found()
    before = {} if is_new else _pipeline_cfg(body["id"])
    try:
        saved = _mgr().upsert(body)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    _audit("relay.pipeline.create" if is_new else "relay.pipeline.update",
           ip=_req_ip(), user=_req_user(),
           detail={"pipeline_id": saved["id"], "name": saved["name"],
                   "ae_title": saved["ae_title"], "port": saved["port"],
                   "mode": saved["mode"], "enabled": saved["enabled"],
                   "changes": _changes(before, saved)})
    rt = _runtime(saved["id"])
    warning = rt.listen_error if rt else None
    return jsonify({"ok": True, "pipeline": saved, "warning": warning})


@bp.route("/api/relay/pipelines/<pid>", methods=["DELETE"])
@require_admin
def relay_pipeline_delete(pid):
    err = _ready()
    if err:
        return err
    p = _pipeline_cfg(pid)
    if p is None:
        return _not_found()
    _mgr().delete(pid)
    _audit("relay.pipeline.delete", ip=_req_ip(), user=_req_user(),
           detail={"pipeline_id": pid, "name": p["name"]})
    return jsonify({"ok": True})


@bp.route("/api/relay/settings", methods=["POST"])
@require_admin
def relay_settings_save():
    err = _ready()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    try:
        days = int(body.get("quarantine_retention_days", 14))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Retention must be a number of days."}), 400
    if not 1 <= days <= 365:
        return jsonify({"ok": False, "error": "Retention must be between 1 and 365 days."}), 400
    before = _mgr().settings()
    _mgr().save_settings({"quarantine_retention_days": days})
    _audit("relay.settings", ip=_req_ip(), user=_req_user(),
           detail={"quarantine_retention_days": days,
                   "changes": _changes(before, _mgr().settings())})
    return jsonify({"ok": True})


@bp.route("/api/relay/status", methods=["GET"])
@require_login
def relay_status():
    err = _ready()
    if err:
        return err
    return jsonify({"ok": True, "status": _mgr().status()})


@bp.route("/api/relay/pipelines/<pid>/studies", methods=["GET"])
@require_login
def relay_studies(pid):
    err = _ready()
    if err:
        return err
    if _pipeline_cfg(pid) is None:
        return _not_found()
    return jsonify({"ok": True, "studies": _mgr().store.recent_studies(pid, limit=200)})


# ── Re-identification lookup ─────────────────────────────────────────────────

@bp.route("/api/relay/lookup", methods=["GET"])
@require_login
def relay_lookup():
    err = _ready()
    if err:
        return err
    q = (request.args.get("q") or "").strip()
    pid = (request.args.get("pipeline") or "").strip()
    if not q:
        return jsonify({"ok": False, "error": "Enter a study number, accession number or "
                                              "patient ID."}), 400
    pipelines = _mgr().load_pipelines()
    allowed = [p["id"] for p in pipelines if _may_lookup(p) and (not pid or p["id"] == pid)]
    names = {p["id"]: p["name"] for p in pipelines}
    res = _mgr().store.lookup(q, allowed)
    for row in res["patients"] + res["studies"]:
        row["pipeline_name"] = names.get(row["pipeline_id"], row["pipeline_id"])
    _audit("relay.lookup", ip=_req_ip(), user=_req_user(),
           detail={"query": q[:64], "pipeline_id": pid or None,
                   "patients_found": len(res["patients"]),
                   "studies_found": len(res["studies"]),
                   "patient_ids": sorted({p["original_id"] for p in res["patients"]})[:50]})
    return jsonify({"ok": True, **res})


# ── Pseudonym registry ───────────────────────────────────────────────────────

@bp.route("/api/relay/pipelines/<pid>/patients", methods=["GET"])
@require_admin
def relay_patients(pid):
    err = _ready()
    if err:
        return err
    p = _pipeline_cfg(pid)
    if p is None:
        return _not_found()
    search = (request.args.get("search") or "").strip()
    try:
        offset = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        offset = 0
    rows, total = _mgr().store.list_patients(pid, search=search, limit=100, offset=offset)
    _audit_view("relay.registry.view", f"{pid}:{search}", ip=_req_ip(), user=_req_user(),
                detail={"pipeline_id": pid, "search": search[:64], "rows": len(rows)})
    return jsonify({"ok": True, "patients": rows, "total": total})


@bp.route("/api/relay/pipelines/<pid>/patients", methods=["POST"])
@require_admin
def relay_patient_add(pid):
    from dicom.deid.store import PseudonymConflict
    err = _ready()
    if err:
        return err
    p = _pipeline_cfg(pid)
    if p is None:
        return _not_found()
    body = request.get_json(silent=True) or {}
    ps = p.get("pseudonym") or {}
    try:
        pseudo = _mgr().store.register(pid, body.get("original_id", ""),
                                       body.get("pseudo_id", ""), name=body.get("name", ""),
                                       prefix=ps.get("prefix", ""),
                                       digits=int(ps.get("digits", 4)))
    except (ValueError, PseudonymConflict) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    _audit("relay.registry.add", ip=_req_ip(), user=_req_user(),
           detail={"pipeline_id": pid, "pseudo_id": pseudo,
                   "patient_ids": [str(body.get("original_id", "")).strip()]})
    return jsonify({"ok": True, "pseudo_id": pseudo})


@bp.route("/api/relay/pipelines/<pid>/patients/update", methods=["POST"])
@require_admin
def relay_patient_update(pid):
    """Correct a key list row (typo in the patient ID, other study number, name)."""
    from dicom.deid.store import PseudonymConflict
    err = _ready()
    if err:
        return err
    if _pipeline_cfg(pid) is None:
        return _not_found()
    body = request.get_json(silent=True) or {}
    try:
        res = _mgr().store.update_patient(
            pid, body.get("original_id", ""),
            new_original_id=body.get("new_original_id", ""),
            new_pseudo_id=body.get("pseudo_id", ""), name=body.get("name", ""))
    except LookupError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404
    except (ValueError, PseudonymConflict) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    _audit("relay.registry.update", ip=_req_ip(), user=_req_user(),
           detail={"pipeline_id": pid,
                   "pseudo_id": [res["old"]["pseudo_id"], res["new"]["pseudo_id"]],
                   "patient_ids": sorted({res["old"]["original_id"], res["new"]["original_id"]})})
    return jsonify({"ok": True, **res})


@bp.route("/api/relay/pipelines/<pid>/patients/delete", methods=["POST"])
@require_admin
def relay_patient_delete(pid):
    err = _ready()
    if err:
        return err
    if _pipeline_cfg(pid) is None:
        return _not_found()
    body = request.get_json(silent=True) or {}
    try:
        row = _mgr().store.delete_patient(pid, body.get("original_id", ""))
    except LookupError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404
    _audit("relay.registry.delete", ip=_req_ip(), user=_req_user(),
           detail={"pipeline_id": pid, "pseudo_id": row["pseudo_id"],
                   "patient_ids": [row["original_id"]],
                   "studies_sent": _mgr().store.studies_for(pid, row["pseudo_id"])})
    return jsonify({"ok": True, **row})


@bp.route("/api/relay/pipelines/<pid>/patients/import", methods=["POST"])
@require_admin
def relay_patient_import(pid):
    err = _ready()
    if err:
        return err
    p = _pipeline_cfg(pid)
    if p is None:
        return _not_found()
    f = request.files.get("file")
    text = ""
    if f:
        raw = f.read(5 * 1024 * 1024 + 1)
        if len(raw) > 5 * 1024 * 1024:
            return jsonify({"ok": False, "error": "File is larger than 5 MB."}), 400
        for enc in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
    else:
        text = (request.get_json(silent=True) or {}).get("text", "")
    ps = p.get("pseudonym") or {}
    result = _mgr().store.import_csv(pid, text, prefix=ps.get("prefix", ""),
                                     digits=int(ps.get("digits", 4)))
    _audit("relay.registry.import", ip=_req_ip(), user=_req_user(),
           detail={"pipeline_id": pid, "added": result["added"],
                   "existing": result["existing"], "errors": len(result["errors"])})
    return jsonify({"ok": True, **result})


@bp.route("/api/relay/pipelines/<pid>/patients/export", methods=["GET"])
@require_admin
def relay_patient_export(pid):
    err = _ready()
    if err:
        return err
    p = _pipeline_cfg(pid)
    if p is None:
        return _not_found()
    csv_text = _mgr().store.export_csv(pid)
    _audit("relay.registry.export", ip=_req_ip(), user=_req_user(),
           detail={"pipeline_id": pid, "name": p["name"],
                   "rows": max(0, csv_text.count("\n") - 1)})
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in p["name"])[:40]
    return Response("﻿" + csv_text, mimetype="text/csv",
                    headers={"Content-Disposition":
                             f'attachment; filename="keylist_{safe or pid}.csv"'})


# ── Quarantine ───────────────────────────────────────────────────────────────

@bp.route("/api/relay/quarantine", methods=["GET"])
@require_login
def relay_quarantine_list():
    err = _ready()
    if err:
        return err
    from dicom.relay import QUARANTINE_STAGES
    pid = (request.args.get("pipeline") or "").strip()
    names = {p["id"]: p["name"] for p in _mgr().load_pipelines()}
    items = []
    for rid, rt in _mgr().pipelines.items():
        if pid and rid != pid:
            continue
        for it in rt.list_quarantine():
            it["pipeline_name"] = names.get(rid, rid)
            it["stage_label"] = QUARANTINE_STAGES.get(it.get("stage"), it.get("stage"))
            items.append(it)
    items.sort(key=lambda x: x.get("id", ""), reverse=True)
    return jsonify({"ok": True, "items": items[:500], "total": len(items)})


@bp.route("/api/relay/quarantine/<pid>/<qid>/preview", methods=["GET"])
@require_login
def relay_quarantine_preview(pid, qid):
    err = _ready()
    if err:
        return err
    rt = _runtime(pid)
    path = rt.quarantine_path(qid) if rt else None
    if not path:
        return jsonify({"ok": False, "error": "Not found."}), 404
    from web.routes.scp_routes import _render_frame
    try:
        buf, _total, _wc, _ww, _mod = _render_frame(path, 0)
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Cannot render this image: {exc}"}), 422
    _audit_view("relay.quarantine.view", f"{pid}:{qid}", ip=_req_ip(), user=_req_user(),
                detail={"pipeline_id": pid, "item": qid})
    return send_file(buf, mimetype="image/png")


@bp.route("/api/relay/quarantine/<pid>/<qid>/release", methods=["POST"])
@require_login
def relay_quarantine_release(pid, qid):
    err = _ready()
    if err:
        return err
    rt = _runtime(pid)
    if rt is None or not rt.quarantine_path(qid):
        return jsonify({"ok": False, "error": "Not found."}), 404
    force = bool((request.get_json(silent=True) or {}).get("force_pixels"))
    if force and not is_admin():
        return jsonify({"ok": False, "error": "Only an administrator can release an image "
                                              "without blacking it out."}), 403
    outcome = rt.release(qid, force_pixels=force)
    _audit("relay.quarantine.release", ip=_req_ip(), user=_req_user(),
           detail={"pipeline_id": pid, "item": qid, "force_pixels": force,
                   "outcome": outcome})
    return jsonify({"ok": True, "outcome": outcome})


@bp.route("/api/relay/quarantine/<pid>/<qid>/patient", methods=["GET"])
@require_admin
def relay_quarantine_patient(pid, qid):
    """Original patient of a quarantined instance, to register it."""
    err = _ready()
    if err:
        return err
    rt = _runtime(pid)
    info = rt.quarantined_patient(qid) if rt else None
    if info is None:
        return jsonify({"ok": False, "error": "Not found."}), 404
    ps = (_pipeline_cfg(pid) or {}).get("pseudonym") or {}
    _audit_view("relay.quarantine.patient", f"{pid}:{qid}", ip=_req_ip(), user=_req_user(),
                detail={"pipeline_id": pid, "item": qid,
                        "patient_ids": [info["patient_id"]] if info["patient_id"] else []})
    return jsonify({"ok": True, **info, "prefix": ps.get("prefix", ""),
                    "digits": ps.get("digits", 4)})


@bp.route("/api/relay/quarantine/<pid>/<qid>/register", methods=["POST"])
@require_admin
def relay_quarantine_register(pid, qid):
    """Register the quarantined patient, then release all of their instances."""
    from dicom.deid.store import PseudonymConflict
    err = _ready()
    if err:
        return err
    rt = _runtime(pid)
    p = _pipeline_cfg(pid)
    info = rt.quarantined_patient(qid) if rt else None
    if info is None or p is None:
        return jsonify({"ok": False, "error": "Not found."}), 404
    if not info["patient_id"]:
        return jsonify({"ok": False, "error": "This object has no Patient ID."}), 400
    if p.get("mode") != "pseudonymize":
        return jsonify({"ok": False, "error": "This pipeline does not use a key list."}), 400
    body = request.get_json(silent=True) or {}
    ps = p.get("pseudonym") or {}
    try:
        pseudo = _mgr().store.register(pid, info["patient_id"], body.get("pseudo_id", ""),
                                       name=body.get("name") or info["patient_name"],
                                       prefix=ps.get("prefix", ""),
                                       digits=int(ps.get("digits", 4)))
    except (ValueError, PseudonymConflict) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    counts: dict[str, int] = {}
    for it in rt.list_quarantine():
        if it.get("stage") != "patient":
            continue
        other = rt.quarantined_patient(it["id"])
        if other and other["patient_id"] == info["patient_id"]:
            outcome = rt.release(it["id"])
            counts[outcome] = counts.get(outcome, 0) + 1
    _audit("relay.registry.add", ip=_req_ip(), user=_req_user(),
           detail={"pipeline_id": pid, "pseudo_id": pseudo, "from_quarantine": qid,
                   "patient_ids": [info["patient_id"]], "released": counts})
    return jsonify({"ok": True, "pseudo_id": pseudo, "outcomes": counts})


@bp.route("/api/relay/quarantine/release-all", methods=["POST"])
@require_login
def relay_quarantine_release_all():
    """Re-run every quarantined instance (optionally of one pipeline/stage)."""
    err = _ready()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    pid = (body.get("pipeline") or "").strip()
    stage = (body.get("stage") or "").strip()
    counts: dict[str, int] = {}
    for rid, rt in list(_mgr().pipelines.items()):
        if pid and rid != pid:
            continue
        for it in rt.list_quarantine():
            if stage and it.get("stage") != stage:
                continue
            try:
                outcome = rt.release(it["id"])
            except FileNotFoundError:
                continue
            counts[outcome] = counts.get(outcome, 0) + 1
    _audit("relay.quarantine.release_all", ip=_req_ip(), user=_req_user(),
           detail={"pipeline_id": pid or None, "stage": stage or None, "outcomes": counts})
    return jsonify({"ok": True, "outcomes": counts})


@bp.route("/api/relay/quarantine/<pid>/<qid>", methods=["DELETE"])
@require_admin
def relay_quarantine_delete(pid, qid):
    err = _ready()
    if err:
        return err
    rt = _runtime(pid)
    if rt is None or not rt.delete_quarantined(qid):
        return jsonify({"ok": False, "error": "Not found."}), 404
    _audit("relay.quarantine.delete", ip=_req_ip(), user=_req_user(),
           detail={"pipeline_id": pid, "item": qid})
    return jsonify({"ok": True})


# ── Blackout rules ───────────────────────────────────────────────────────────
#
# One rules file (relay/pixel_rules.script) holds the standard RSNA CTP rules
# and the site's own rules, in the order they are checked.

def _rules_payload() -> dict:
    from dicom.deid.pixels import builtin_signatures
    m = _mgr()
    rules = m.site_signatures()
    builtin = {s.key: s for s in builtin_signatures()}
    keys = {s.key for s in rules}
    out = []
    for i, sig in enumerate(rules):
        d = sig.to_dict()
        d["index"] = i
        d["standard"] = sig.key in builtin
        out.append(d)
    try:
        mtime = os.path.getmtime(m.rules_path)
    except OSError:
        mtime = None
    return {"rules": out, "path": m.rules_path, "modified": mtime,
            "standard_total": len(builtin),
            "standard_missing": sum(1 for k in builtin if k not in keys),
            "standard_missing_names": [s.name for k, s in builtin.items() if k not in keys],
            "categories": sorted({s.category for s in rules if s.category}
                                 | {s.category for s in builtin.values() if s.category})}


@bp.route("/api/relay/pixel-rules", methods=["GET"])
@require_login
def relay_rules_get():
    err = _ready()
    if err:
        return err
    payload = _rules_payload()
    payload["text"] = _mgr().site_rules_text()
    return jsonify({"ok": True, **payload})


@bp.route("/api/relay/pixel-rules", methods=["POST"])
@require_admin
def relay_rules_save():
    """Save the whole rule list ({"rules": [...]}) or raw script text ({"text": ...})."""
    from dicom.deid.pixels import ScriptError, rule_from_dict
    err = _ready()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    m = _mgr()
    if isinstance(body.get("rules"), list):
        if len(body["rules"]) > 5000:
            return jsonify({"ok": False, "error": "At most 5000 rules."}), 400
        rules = []
        for i, d in enumerate(body["rules"]):
            try:
                rules.append(rule_from_dict(d if isinstance(d, dict) else {}))
            except ValueError as exc:
                name = (d or {}).get("name") if isinstance(d, dict) else None
                return jsonify({"ok": False, "index": i,
                                "error": f"Rule {i + 1}{f' ({name})' if name else ''}: {exc}"}), 400
        m.save_rules(rules)
        count = len(rules)
    else:
        text = body.get("text", "")
        if not isinstance(text, str) or len(text) > 2_000_000:
            return jsonify({"ok": False, "error": "Rules must be text of at most 2 MB."}), 400
        try:
            count = len(m.save_site_rules(text))
        except ScriptError as exc:
            return jsonify({"ok": False, "error": str(exc), "line": exc.line}), 400
    _audit("relay.pixel_rules.save", ip=_req_ip(), user=_req_user(),
           detail={"rules": count, "mode": "list" if "rules" in body else "text"})
    return jsonify({"ok": True, "count": count})


@bp.route("/api/relay/pixel-rules/validate", methods=["POST"])
@require_login
def relay_rules_validate():
    """Check a condition while it is being typed."""
    from dicom.deid.conditions import ConditionError, parse_condition
    body = request.get_json(silent=True) or {}
    src = " ".join(str(body.get("condition") or "").split())
    if not src:
        return jsonify({"ok": False, "error": "Enter a condition."})
    if "{" in src or "}" in src:
        return jsonify({"ok": False, "error": "A condition cannot contain { or }."})
    try:
        parse_condition(src)
    except ConditionError as exc:
        return jsonify({"ok": False, "error": str(exc)})
    return jsonify({"ok": True})


@bp.route("/api/relay/pixel-rules/add", methods=["POST"])
@require_admin
def relay_rules_add():
    """Add one rule (drawing tool) at the top: the first matching rule wins."""
    from dicom.deid.pixels import rule_from_dict
    err = _ready()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    body.setdefault("category", "Site")
    body["name"] = body.get("name") or "Site rule"
    try:
        rule = rule_from_dict(body)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)[:1].upper() + str(exc)[1:]}), 400
    m = _mgr()
    rules = [rule] + list(m.site_signatures())
    m.save_rules(rules)
    _audit("relay.pixel_rules.add", ip=_req_ip(), user=_req_user(),
           detail={"name": rule.name, "regions": len(rule.regions), "rules": len(rules)})
    return jsonify({"ok": True, "count": len(rules)})


@bp.route("/api/relay/pixel-rules/restore", methods=["POST"])
@require_admin
def relay_rules_restore():
    """Add missing standard rules, or reset the file to the standard rules."""
    err = _ready()
    if err:
        return err
    mode = (request.get_json(silent=True) or {}).get("mode", "missing")
    if mode not in ("missing", "reset"):
        return jsonify({"ok": False, "error": "mode must be 'missing' or 'reset'."}), 400
    added = _mgr().restore_builtin(mode)
    _audit("relay.pixel_rules.restore", ip=_req_ip(), user=_req_user(),
           detail={"mode": mode, "rules": added})
    return jsonify({"ok": True, "added": added})


@bp.route("/api/relay/pixel-rules/export", methods=["GET"])
@require_login
def relay_rules_export():
    text = _mgr().site_rules_text()
    return Response(text, mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition":
                             'attachment; filename="pixel_rules.script"'})


@bp.route("/api/relay/pixel-rules/import", methods=["POST"])
@require_admin
def relay_rules_import():
    """Import a CTP DicomPixelAnonymizer script: add new rules on top, or replace all."""
    from dicom.deid.pixels import ScriptError, parse_script
    err = _ready()
    if err:
        return err
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "Choose a script file."}), 400
    raw = f.read(2_000_001)
    if len(raw) > 2_000_000:
        return jsonify({"ok": False, "error": "The file is larger than 2 MB."}), 400
    text = raw.decode("utf-8-sig", "replace")
    mode = request.form.get("mode", "merge")
    try:
        sigs = parse_script(text, source="site")
    except ScriptError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    if not sigs:
        return jsonify({"ok": False, "error": "No rules found in this file."}), 400
    m = _mgr()
    if mode == "replace":
        m.save_rules(sigs)
        added = len(sigs)
    else:
        current = list(m.site_signatures())
        keys = {s.key for s in current}
        new = [s for s in sigs if s.key not in keys]
        if new:
            m.save_rules(new + current)
        added = len(new)
    _audit("relay.pixel_rules.import", ip=_req_ip(), user=_req_user(),
           detail={"mode": mode, "file": f.filename, "rules_in_file": len(sigs),
                   "added": added})
    return jsonify({"ok": True, "added": added, "in_file": len(sigs)})


@bp.route("/api/relay/pixel-rules/test", methods=["POST"])
@require_login
def relay_rules_test():
    """Which rule matches an uploaded file, and how it looks after blackout."""
    import pydicom
    from dicom.deid import pixels as px
    from dicom.deid.conditions import ConditionError, ConditionTimeout, parse_condition
    err = _ready()
    if err:
        return err
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "Upload a DICOM file."}), 400
    try:
        ds = pydicom.dcmread(io.BytesIO(f.read()))
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Not a readable DICOM file: {exc}"}), 400
    rules = _mgr().site_signatures()
    cond_error = ""
    try:
        sig = px.find_signature(ds, rules, use_builtin=False)
    except ConditionTimeout as exc:
        sig, cond_error = None, str(exc)
    risk = px.assess_risk(ds)
    attrs = {}
    for kw in ("Modality", "Manufacturer", "ManufacturerModelName", "Rows", "Columns",
               "SeriesDescription", "ImageType", "BurnedInAnnotation", "SOPClassUID"):
        v = getattr(ds, kw, "")
        attrs[kw] = "\\".join(map(str, v)) if type(v).__name__ == "MultiValue" else str(v or "")
    sig_dict = None
    if sig:
        sig_dict = sig.to_dict()
        sig_dict["index"] = next(i for i, r in enumerate(rules) if r is sig)
    cond_match = None
    cond_src = (request.form.get("condition") or "").strip()
    if cond_src:
        try:
            cond_match = parse_condition(cond_src).matches(ds)
        except ConditionTimeout as exc:
            cond_error = str(exc)
        except ConditionError:
            cond_match = None
    result = {"ok": True, "signature": sig_dict, "risk": risk, "condition_matches": cond_match,
              "condition_error": cond_error,
              "suggested_condition": px.suggest_condition(ds), "attributes": attrs}
    if "PixelData" in ds:
        from web.routes.scp_routes import _render_frame
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "test.dcm")
            from dicom import save_dataset
            save_dataset(ds, path)
            try:
                buf, *_ = _render_frame(path, 0)
                result["preview"] = "data:image/png;base64," + \
                    base64.b64encode(buf.getvalue()).decode("ascii")
            except Exception as exc:
                result["preview_error"] = str(exc)
    _audit("relay.pixel_rules.test", ip=_req_ip(), user=_req_user(),
           detail={"matched": sig.name if sig else None, "risk": risk})
    return jsonify(result)


# ── Import from RSNA CTP ─────────────────────────────────────────────────────

_CTP_MAX_UPLOAD = 64 * 1024 * 1024


def _ctp_analyse():
    """Read the uploaded CTP files and return (analysis, error_response)."""
    from dicom.deid.ctp_import import ImportError_, analyse_bundle, expand_bundle
    from dicom.relay import default_pipeline, validate_pipeline
    uploads = request.files.getlist("files")
    if not uploads:
        return None, (jsonify({"ok": False, "error": "Upload CTP's config.xml and its "
                                                    "scripts, or the CTP folder as a ZIP."}), 400)
    raw, total = [], 0
    for f in uploads:
        data = f.read(_CTP_MAX_UPLOAD + 1)
        total += len(data)
        if total > _CTP_MAX_UPLOAD:
            return None, (jsonify({"ok": False, "error": "Upload is larger than 64 MB."}), 400)
        raw.append((f.filename or "upload", data))
    try:
        files = expand_bundle(raw)
        result = analyse_bundle(files, remote_aes=ctx.config.get("remote_aes", []) or [],
                                defaults=default_pipeline(),
                                existing_signatures=_mgr().site_signatures())
    except ImportError_ as exc:
        return None, (jsonify({"ok": False, "error": str(exc)}), 400)
    existing = _mgr().load_pipelines()
    for pr in result["proposals"]:
        pr["validation"] = validate_pipeline(pr["pipeline"], existing, _mgr().reserved_ports())
    return result, None


@bp.route("/api/relay/import/ctp/preview", methods=["POST"])
@require_admin
def relay_ctp_preview():
    err = _ready()
    if err:
        return err
    result, err = _ctp_analyse()
    if err:
        return err
    for pr in result["proposals"]:
        pr.pop("_registry", None)
    return jsonify({"ok": True, **result})


@bp.route("/api/relay/import/ctp/apply", methods=["POST"])
@require_admin
def relay_ctp_apply():
    """Create the selected pipelines. All-or-nothing on validation errors."""
    import json as _json
    from config.manager import save_config
    from dicom.deid.store import PseudonymConflict
    from dicom.relay import normalise_pipeline, validate_pipeline
    err = _ready()
    if err:
        return err
    result, err = _ctp_analyse()
    if err:
        return err
    try:
        selection = _json.loads(request.form.get("selection") or "[]")
        import_rules = (request.form.get("import_rules", "1") or "1") not in ("0", "false")
    except ValueError:
        return jsonify({"ok": False, "error": "Invalid selection."}), 400
    chosen = []
    for sel in selection if isinstance(selection, list) else []:
        try:
            pr = result["proposals"][int(sel.get("index"))]
        except (TypeError, ValueError, IndexError, AttributeError):
            continue
        p = dict(pr["pipeline"])
        p["ae_title"] = str(sel.get("ae_title", p["ae_title"])).strip()
        try:
            p["port"] = int(sel.get("port", p["port"]))
        except (TypeError, ValueError):
            p["port"] = 0
        p["name"] = str(sel.get("name", p["name"])).strip()[:64] or p["name"]
        p["enabled"] = bool(sel.get("enabled", False))
        chosen.append((normalise_pipeline(p), pr["_registry"]))
    if not chosen:
        return jsonify({"ok": False, "error": "Select at least one pipeline."}), 400

    # Validate everything before writing anything.
    m = _mgr()
    others = m.load_pipelines()
    errors = {}
    for p, _reg in chosen:
        e = validate_pipeline(p, others, m.reserved_ports())
        if e:
            errors[p["name"]] = e
        others = others + [dict(p, id=p.get("id") or f"new-{len(others)}")]
    if errors:
        return jsonify({"ok": False, "error": "Nothing was imported — fix these first: "
                        + "; ".join(f"{k}: {v}" for k, v in errors.items()),
                        "errors": errors}), 400

    # Remote AE presets for the CTP export destinations
    wanted = {p["destination"].get("preset") for p, _ in chosen
              if p["destination"].get("mode") == "preset"}
    presets = ctx.config.setdefault("remote_aes", [])
    names = {ae.get("name") for ae in presets}
    created_presets = []
    for pre in result["presets"]:
        if pre["name"] in wanted and pre["name"] not in names:
            presets.append(dict(pre))
            created_presets.append(pre["name"])
    if created_presets:
        save_config(ctx.config)

    created, registry_added, registry_errors = [], 0, []
    for p, reg in chosen:
        saved = m.upsert(p)
        created.append({"id": saved["id"], "name": saved["name"],
                        "ae_title": saved["ae_title"], "port": saved["port"]})
        ps = saved.get("pseudonym") or {}
        for orig, pseudo in reg.items():
            try:
                m.store.register(saved["id"], orig, pseudo, prefix=ps.get("prefix", ""),
                                 digits=int(ps.get("digits", 4)), source="import")
                registry_added += 1
            except (ValueError, PseudonymConflict) as exc:
                registry_errors.append(f"{orig}: {exc}")
    rules_added = 0
    if import_rules and result["pixel_rules_new"]:
        from dicom.deid.pixels import parse_script
        imported = parse_script(result["pixel_rules_text"], source="site")
        for sig in imported:
            sig.category = sig.category or "CTP import"
        m.save_rules(imported + list(m.site_signatures()))
        rules_added = len(imported)
    _audit("relay.import.ctp", ip=_req_ip(), user=_req_user(),
           detail={"config": result["config"], "pipelines": created,
                   "presets_created": created_presets, "registry_added": registry_added,
                   "registry_errors": len(registry_errors), "pixel_rules_added": rules_added})
    return jsonify({"ok": True, "created": created, "presets_created": created_presets,
                    "registry_added": registry_added, "registry_errors": registry_errors[:50],
                    "pixel_rules_added": rules_added})
