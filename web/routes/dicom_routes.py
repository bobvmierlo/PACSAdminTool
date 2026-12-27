"""DICOM operation routes: C-ECHO, C-FIND, C-MOVE, C-GET, C-STORE, DMWL,
Storage Commitment, IOCM, Inspector, Anonymize, DICOMDIR, SR, KOS."""

import io
import json
import logging
import os
import re
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

from flask import Blueprint, jsonify, request, send_file

from config.fileutil import write_json_atomic
from config.manager import APP_DIR
from dicom import save_dataset

import web.context as ctx
from web.audit import changes as _changes, log as _audit, patient_ids, query_criteria
from web.auth import is_admin, require_login
from web.helpers import (
    _bad_request,
    _calling_ae,
    _client_room,
    _dataset_to_tag_list,
    _dicom_tls,
    _local_ae,
    _log,
    _req_ip,
    _req_user,
    _require_dicom_fields,
    _safe_str,
    _upload_path,
    calling_ae_from,
    resolve_receive_dir,
)
from web.jobs import create_job, get_job, update_job

logger = logging.getLogger(__name__)

bp = Blueprint("dicom", __name__)

# ── Anonymisation tag profiles ────────────────────────────────────────────────

_ANON_BASIC = [
    (0x0008, 0x0050), (0x0008, 0x0080), (0x0008, 0x0081),
    (0x0008, 0x0090), (0x0008, 0x1010), (0x0008, 0x1048),
    (0x0008, 0x1070), (0x0010, 0x0030), (0x0010, 0x0040),
    (0x0010, 0x1000), (0x0010, 0x1010), (0x0010, 0x1020),
    (0x0010, 0x1030), (0x0010, 0x1040), (0x0010, 0x2160),
    (0x0010, 0x21B0), (0x0020, 0x0010), (0x0032, 0x1032),
    (0x0032, 0x1060),
]
_ANON_FULL = _ANON_BASIC + [
    (0x0008, 0x1030), (0x0008, 0x103E), (0x0018, 0x1030),
    (0x0032, 0x1070), (0x0040, 0x0006), (0x0040, 0x0007),
    (0x0040, 0x0009),
]

_ANON_PROFILES_PATH = os.path.join(APP_DIR, "anon_profiles.json")


def _load_anon_profiles() -> dict:
    """Load custom anonymisation profiles from disk."""
    try:
        with open(_ANON_PROFILES_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_anon_profiles(profiles: dict) -> None:
    write_json_atomic(_ANON_PROFILES_PATH, profiles, indent=2)


def _tag_str_to_tuple(tag_str: str) -> tuple[int, int] | None:
    """Convert '(GGGG,EEEE)' string to (group, elem) int tuple."""
    m = re.match(r"\(?([0-9a-fA-F]{4})[, ]([0-9a-fA-F]{4})\)?", tag_str.strip())
    if m:
        return int(m.group(1), 16), int(m.group(2), 16)
    return None


def _phi_tags_from_form(form) -> list[tuple[int, int]]:
    """Resolve the PHI tag list from the submitted profile fields."""
    profile = form.get("profile", "basic")
    if profile == "full":
        return _ANON_FULL
    if profile == "basic":
        return _ANON_BASIC
    # Custom profile: tags sent as JSON array of "(GGGG,EEEE)" strings
    try:
        custom_list = json.loads(form.get("custom_tags", "[]"))
    except Exception:
        custom_list = []
    return [t for t in (_tag_str_to_tuple(s) for s in custom_list) if t]


def _anon_flag(form, name: str, default: bool = False) -> bool:
    raw = form.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _new_anon_uid() -> str:
    """UUID-derived DICOM UID (2.25. root — globally unique, no registration)."""
    return f"2.25.{uuid.uuid4().int}"


# Modalities whose images very often carry patient data burned into the
# pixels themselves (ultrasound overlays, secondary captures of reports, …).
_BURNED_IN_MODALITIES = {"US", "SC", "OT", "XC", "ES"}


def _delete_tags_recursive(ds, tags: set) -> None:
    """Delete *tags* from *ds* and from every nested sequence item.

    Identifying attributes are not only at the top level — e.g. the
    Referenced/Other Patient ID sequences, Request Attributes, or a
    performing physician inside a procedure-step sequence.
    """
    for tag in tags:
        if tag in ds:
            del ds[tag]
    for elem in list(ds):
        if elem.VR == "SQ" and elem.value:
            for item in elem.value:
                _delete_tags_recursive(item, tags)


def _replace_identity(ds, name: str, pid: str) -> None:
    """Replace the patient's name and ID, also inside sequences."""
    for elem in ds:
        if elem.VR == "SQ":
            for item in elem.value or []:
                if "PatientName" in item:
                    item.PatientName = name
                if "PatientID" in item:
                    item.PatientID = pid
                _replace_identity(item, name, pid)


class AnonymizationLeak(Exception):
    """The result still identifies the patient, so it is withheld."""


# Attributes the check afterwards takes its search values from.
_IDENTIFYING_TAGS = [(0x0008, 0x0050), (0x0010, 0x0030), (0x0010, 0x1000),
                     (0x0010, 0x1001), (0x0010, 0x1002), (0x0010, 0x1005)]


def _anonymize_dataset(ds, phi_tags, repl_name: str, repl_id: str,
                       remove_private: bool = False,
                       uid_map: dict | None = None,
                       keep=()) -> tuple[list[str], object]:
    """Anonymise *ds* in place; returns (warnings, identifiers to verify).

    uid_map, when given, is an old→new map shared across the whole batch so
    all files from one study keep referential integrity after remapping.
    keep: tags (int) the user leaves in on purpose, so not searched for.
    """
    import pydicom
    from dicom.deid.verify import collect_identifiers, mask_identifiers, remap_uids

    ids = collect_identifiers(ds, keep=keep, uids=uid_map is not None,
                              replacements=(repl_name, repl_id))

    warnings: list[str] = []
    ds.PatientName = repl_name
    ds.PatientID   = repl_id
    _replace_identity(ds, repl_name, repl_id)
    tags = {pydicom.tag.Tag(group, elem) for group, elem in phi_tags}
    _delete_tags_recursive(ds, tags)

    if remove_private:
        try:
            ds.remove_private_tags()
        except Exception:
            warnings.append("could not remove private tags")

    if uid_map is not None:
        remap_uids(ds, uid_map, _new_anon_uid)

    masked = mask_identifiers(ds, ids)
    if masked:
        warnings.append("the original patient was still mentioned in " + ", ".join(masked)
                        + " — replaced by ***")

    # Warn when PHI may be burned into the pixel data itself — tag-level
    # anonymisation cannot remove that.
    burned   = str(getattr(ds, "BurnedInAnnotation", "") or "").upper()
    modality = str(getattr(ds, "Modality", "") or "").upper()
    if burned == "YES":
        warnings.append("BurnedInAnnotation=YES — the pixel data itself likely "
                        "contains patient information; visual review required")
    elif modality in _BURNED_IN_MODALITIES and hasattr(ds, "PixelData"):
        warnings.append(f"modality {modality} images frequently contain "
                        "burned-in patient data; visual review recommended")
    return warnings, ids


class _Anonymizer:
    """The Anonymizer tab's settings, applied to a batch of uploads."""

    def __init__(self, form):
        self.profile   = form.get("profile", "basic")
        self.repl_name = form.get("patient_name", "Anonymous")
        self.repl_id   = form.get("patient_id", "ANON")
        self.phi_tags  = _phi_tags_from_form(form)
        # Both default to on: private tags often carry identifiers, and
        # original UIDs link the result back to the source study.
        self.remove_private = _anon_flag(form, "remove_private", default=True)
        self.new_uids       = _anon_flag(form, "new_uids", default=True)
        # Only a custom profile can keep an identifying attribute on purpose.
        self.keep = [] if self.profile in ("basic", "full") else [
            (g << 16) | e for g, e in _IDENTIFYING_TAGS if (g, e) not in self.phi_tags]
        self.uid_map: dict | None = {} if self.new_uids else None
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.withheld = 0

    def process(self, upload) -> bytes | None:
        """The anonymised file, or None (with the reason in self.errors)."""
        import pydicom
        from dicom.deid.verify import verify_file
        name = upload.filename or "?"
        try:
            ds = pydicom.dcmread(io.BytesIO(upload.read()))
            warnings, ids = _anonymize_dataset(
                ds, self.phi_tags, self.repl_name, self.repl_id,
                remove_private=self.remove_private, uid_map=self.uid_map,
                keep=self.keep)
            out = io.BytesIO()
            save_dataset(ds, out)
            # Read the result back as the recipient would and search it.
            out.seek(0)
            leaks = verify_file(out, ids)
            if leaks:
                raise AnonymizationLeak(
                    "withheld: the original patient can still be found in " + ", ".join(leaks))
        except Exception as exc:
            self.withheld += isinstance(exc, AnonymizationLeak)
            self.errors.append(f"{name}: {exc}")
            return None
        self.warnings.extend(f"{name}: {w}" for w in warnings)
        return out.getvalue()

    def audit_detail(self) -> dict:
        return {"profile": self.profile, "remove_private": self.remove_private,
                "new_uids": self.new_uids, "warnings": len(self.warnings),
                "failed": len(self.errors), "withheld": self.withheld}


# ── C-ECHO ────────────────────────────────────────────────────────────────────

@bp.route("/api/dicom/echo", methods=["POST"])
def dicom_echo():
    """Perform a C-ECHO (ping) to a remote DICOM AE."""
    d = request.get_json(silent=True)
    err = _require_dicom_fields(d)
    if err:
        return err
    from dicom.operations import c_echo
    try:
        ok, msg = c_echo(_calling_ae(d), d["host"], int(d["port"]), d["ae_title"], tls=_dicom_tls())
        _audit("dicom.c_echo", ip=_req_ip(), user=_req_user(),
               detail={"ae_title": d["ae_title"], "host": d["host"], "port": d["port"],
                       "calling_ae": _calling_ae(d)},
               result="ok" if ok else "error", error=None if ok else msg)
        return jsonify({"ok": ok, "message": msg})
    except Exception as e:
        logger.exception("C-ECHO exception")
        _audit("dicom.c_echo", ip=_req_ip(), user=_req_user(),
               detail={"ae_title": d.get("ae_title"), "host": d.get("host"), "port": d.get("port")},
               result="error", error=str(e))
        return jsonify({"ok": False, "message": str(e)}), 500


@bp.route("/api/dicom/echo/batch", methods=["POST"])
@require_login
def dicom_echo_batch():
    """Run C-ECHO against every remote AE preset; results streamed via SocketIO."""
    remote_aes = ctx.config.get("remote_aes", [])
    if not remote_aes:
        return jsonify({"ok": True, "message": "No remote AE presets configured.", "total": 0})

    to = _client_room()

    local_ae, tls = _local_ae(), _dicom_tls()

    def test(ae_cfg):
        from dicom.operations import c_echo
        try:
            ok, msg = c_echo(local_ae, ae_cfg["host"], int(ae_cfg["port"]),
                             ae_cfg["ae_title"], tls=tls)
        except Exception as exc:
            ok, msg = False, str(exc)
        ctx.socketio.emit("batch_echo_result", {
            "name": ae_cfg.get("name") or ae_cfg.get("ae_title", "?"),
            "ae_title": ae_cfg.get("ae_title", ""),
            "host": ae_cfg.get("host", ""), "port": ae_cfg.get("port", 0),
            "ok": ok, "message": msg,
        }, to=to)

    def run():
        # Side by side: one unreachable node should not hold up the rest.
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(test, remote_aes))
        ctx.socketio.emit("batch_echo_done", {"total": len(remote_aes)}, to=to)

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"ok": True, "message": f"Testing {len(remote_aes)} AE(s)…",
                    "total": len(remote_aes)})


# ── C-FIND ────────────────────────────────────────────────────────────────────

# Return keys valid at each Query/Retrieve level (DICOM PS3.4 C.6). Strict
# SCPs reject keys that don't belong to the requested level, so only the
# relevant subset is added to the identifier — e.g. StudyDescription is never
# sent for a SERIES/IMAGE-level query.
_CFIND_LEVEL_KEYS = {
    "PATIENT": ["PatientID", "PatientName", "PatientBirthDate", "PatientSex",
                "NumberOfPatientRelatedStudies"],
    "STUDY":   ["PatientID", "PatientName", "StudyDate", "StudyTime",
                "AccessionNumber", "StudyInstanceUID", "StudyDescription",
                "ModalitiesInStudy", "NumberOfStudyRelatedSeries",
                "NumberOfStudyRelatedInstances"],
    "SERIES":  ["StudyInstanceUID", "SeriesInstanceUID", "Modality",
                "SeriesNumber", "SeriesDescription",
                "NumberOfSeriesRelatedInstances"],
    "IMAGE":   ["StudyInstanceUID", "SeriesInstanceUID", "SOPInstanceUID",
                "InstanceNumber"],
}

# UI filter field -> the return key it populates, when that key is valid at
# the requested level.
_CFIND_FILTER_KEYS = {
    "patient_id":   "PatientID",
    "patient_name": "PatientName",
    "accession":    "AccessionNumber",
    "study_date":   "StudyDate",
    "study_uid":    "StudyInstanceUID",
}


def _cfind_extra_tag(ds, raw: str) -> None:
    """Add one user-supplied extra return tag to *ds*.

    Accepts a keyword, "(gggg,eeee)", or a private attribute as
    "(gggg,eeee,Private Creator)". Raises ValueError with an explanation.
    """
    from pydicom.datadict import (dictionary_VR, private_dictionary_VR, tag_for_keyword)
    from pydicom.tag import Tag

    raw = raw.strip()
    if not raw:
        return
    m = re.match(r"^\(?\s*([0-9A-Fa-f]{4})\s*,\s*([0-9A-Fa-f]{4})\s*(?:,\s*(.+?)\s*)?\)?$", raw)
    if not m:
        tag = tag_for_keyword(raw)
        if tag is None:
            raise ValueError(f"Unknown extra tag '{raw}'.")
        ds.add_new(tag, dictionary_VR(tag), None)
        return
    group, elem, creator = int(m.group(1), 16), int(m.group(2), 16), (m.group(3) or "").strip()
    if group % 2 == 0:
        tag = Tag(group, elem)
        try:
            vr = dictionary_VR(tag)
        except KeyError:
            raise ValueError(f"Unknown extra tag '{raw}'.") from None
        ds.add_new(tag, vr.split(" or ")[0], None)
        return
    # Private: a match key needs its creator in the same block, or the
    # archive cannot tell whose attribute is meant.
    offset, block = elem & 0xFF, elem >> 8
    if elem < 0x1000:
        block = 0x10
    if creator:
        ds.add_new(Tag(group, block), "LO", creator)
    tag = Tag(group, (block << 8) | offset)
    try:
        vr = private_dictionary_VR(tag, creator) if creator else "UN"
    except KeyError:
        vr = "LO"
    ds.add_new(tag, vr, None)


@bp.route("/api/dicom/find", methods=["POST"])
def dicom_find():
    """Perform a C-FIND query and return results as JSON."""
    d = request.get_json(silent=True)
    err = _require_dicom_fields(d)
    if err:
        return err
    try:
        from dicom.operations import c_find
        from pydicom.dataset import Dataset

        level = str(d.get("query_level") or "STUDY").upper()
        if level not in _CFIND_LEVEL_KEYS:
            level = "STUDY"
        level_keys = _CFIND_LEVEL_KEYS[level]

        ds = Dataset()
        ds.QueryRetrieveLevel = level
        for key in level_keys:
            setattr(ds, key, "")

        for field, key in _CFIND_FILTER_KEYS.items():
            if key in level_keys:
                setattr(ds, key, d.get(field, ""))

        modality_key = "ModalitiesInStudy" if level == "STUDY" else "Modality"
        if modality_key in level_keys:
            setattr(ds, modality_key, d.get("modality", ""))

        try:
            for raw_tag in d.get("extra_tags", []) or []:
                _cfind_extra_tag(ds, str(raw_tag))
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc), "results": []}), 400

        ok, results, msg = c_find(
            _calling_ae(d), d["host"], int(d["port"]), d["ae_title"],
            ds, d.get("query_model", "STUDY"), tls=_dicom_tls())

        rows = [{
            "PatientID":   _safe_str(getattr(r, "PatientID",          "")),
            "PatientName": _safe_str(getattr(r, "PatientName",         "")),
            "StudyDate":   _safe_str(getattr(r, "StudyDate",           "")),
            "Modality":    _safe_str(getattr(r, "ModalitiesInStudy",
                                     getattr(r, "Modality", ""))),
            "Accession":   _safe_str(getattr(r, "AccessionNumber",     "")),
            "Description": _safe_str(getattr(r, "StudyDescription",    "")),
            "StudyUID":    _safe_str(getattr(r, "StudyInstanceUID",    "")),
            "PatientBirthDate": _safe_str(getattr(r, "PatientBirthDate", "")),
            "Institution": _safe_str(getattr(r, "InstitutionName",     "")),
            "Instances":   _safe_str(getattr(r, "NumberOfStudyRelatedInstances", "")),
            "tags":        _dataset_to_tag_list(r),
        } for r in results]

        _audit("dicom.c_find", ip=_req_ip(), user=_req_user(),
               detail={"ae_title": d["ae_title"], "host": d["host"], "port": d["port"],
                       "calling_ae": _calling_ae(d), "level": d.get("query_level"),
                       "criteria": query_criteria(d, (*_CFIND_FILTER_KEYS, "modality")),
                       "results": len(rows), "patient_ids": patient_ids(rows)},
               result="ok" if ok else "error", error=None if ok else msg)
        return jsonify({"ok": ok, "message": msg, "results": rows})
    except Exception as e:
        logger.exception("C-FIND error")
        _audit("dicom.c_find", ip=_req_ip(), user=_req_user(),
               detail={"ae_title": d.get("ae_title"), "host": d.get("host"), "port": d.get("port")},
               result="error", error=str(e))
        return jsonify({"ok": False, "message": str(e), "results": []}), 500


# ── C-MOVE ────────────────────────────────────────────────────────────────────

@bp.route("/api/dicom/move", methods=["POST"])
def dicom_move():
    """Trigger a C-MOVE; progress streamed via WebSocket."""
    d = request.get_json(silent=True)
    err = _require_dicom_fields(d)
    if err:
        return err
    try:
        from dicom.operations import c_move
        from pydicom.dataset import Dataset

        ds = Dataset()
        ds.QueryRetrieveLevel = "STUDY"
        ds.StudyInstanceUID   = d.get("study_uid", "")

        to = _client_room()
        job_id = create_job("cmove")
        ip, user = _req_ip(), _req_user()     # captured before leaving the request
        calling = _calling_ae(d)
        move_dest = d.get("move_dest") or _local_ae()

        def on_progress(m):
            _log("cfind", m, to=to)
            update_job(job_id, message=m)

        def run():
            ok, msg = c_move(
                calling, d["host"], int(d["port"]), d["ae_title"],
                ds, move_dest, d.get("query_model", "STUDY"),
                callback=on_progress, tls=_dicom_tls())
            _audit("dicom.c_move", ip=ip, user=user,
                   detail={"ae_title": d["ae_title"], "host": d["host"], "calling_ae": calling,
                           "study_uid": d.get("study_uid"), "move_dest": move_dest},
                   result="ok" if ok else "error", error=None if ok else msg)
            _log("cfind", msg, "ok" if ok else "err", to=to)
            update_job(job_id, state="completed" if ok else "error", message=msg)

        threading.Thread(target=run, daemon=True).start()
        return jsonify({"ok": True, "message": "C-MOVE started", "job_id": job_id})
    except Exception as e:
        logger.exception("C-MOVE setup error")
        return jsonify({"ok": False, "message": str(e)}), 500


# ── C-GET ─────────────────────────────────────────────────────────────────────

@bp.route("/api/dicom/get", methods=["POST"])
@require_login
def dicom_get():
    """Trigger a C-GET; files pulled directly to save_dir."""
    d = request.get_json(silent=True)
    err = _require_dicom_fields(d)
    if err:
        return err
    save_dir, dir_error = resolve_receive_dir(d.get("save_dir"), is_admin())
    if dir_error:
        return jsonify({"ok": False, "message": dir_error}), 400
    try:
        from dicom.operations import c_get
        from pydicom.dataset import Dataset

        ds = Dataset()
        ds.QueryRetrieveLevel = "STUDY"
        ds.StudyInstanceUID   = d.get("study_uid", "")

        to = _client_room()
        job_id = create_job("cget")
        ip, user = _req_ip(), _req_user()
        calling = _calling_ae(d)

        def on_progress(m):
            _log("cfind", m, to=to)
            update_job(job_id, message=m)

        def run():
            ok, msg = c_get(
                calling, d["host"], int(d["port"]), d["ae_title"],
                ds, save_dir, d.get("query_model", "STUDY"),
                callback=on_progress, tls=_dicom_tls())
            _audit("dicom.c_get", ip=ip, user=user,
                   detail={"ae_title": d["ae_title"], "host": d["host"], "calling_ae": calling,
                           "study_uid": d.get("study_uid"), "save_dir": save_dir},
                   result="ok" if ok else "error", error=None if ok else msg)
            _log("cfind", msg, "ok" if ok else "err", to=to)
            update_job(job_id, state="completed" if ok else "error", message=msg)

        threading.Thread(target=run, daemon=True).start()
        return jsonify({"ok": True, "message": "C-GET started", "job_id": job_id})
    except Exception as e:
        logger.exception("C-GET setup error")
        return jsonify({"ok": False, "message": str(e)}), 500


# ── C-STORE ───────────────────────────────────────────────────────────────────

@bp.route("/api/dicom/store", methods=["POST"])
def dicom_store():
    """Receive uploaded DICOM files and C-STORE them to the target AE."""
    ae_title = request.form.get("ae_title", "")
    host     = request.form.get("host", "")
    try:
        port = int(request.form.get("port", 104))
        if not (1 <= port <= 65535):
            raise ValueError
    except (ValueError, TypeError):
        return jsonify({"ok": False, "message": "Invalid port value"}), 400
    files = request.files.getlist("files[]")
    calling, calling_error = calling_ae_from(request.form)
    if calling_error:
        return jsonify({"ok": False, "message": calling_error}), 400
    if not host or not ae_title:
        return jsonify({"ok": False, "message": "Missing required fields: host, ae_title"}), 400
    if not files:
        return jsonify({"ok": False, "message": "No files uploaded"}), 400

    tmp_dir_obj = tempfile.TemporaryDirectory(prefix="pacsadmin_store_")
    tmp_dir     = tmp_dir_obj.name
    paths = []
    for i, f in enumerate(files):
        path = _upload_path(tmp_dir, f.filename, i, "upload.dcm")
        f.save(path)
        paths.append(path)

    to = _client_room()
    job_id = create_job("cstore")
    ip, user = _req_ip(), _req_user()

    def on_progress(m):
        _log("cstore", m, to=to)
        update_job(job_id, message=m)

    def run():
        try:
            from dicom.operations import c_store
            ok, msg = c_store(calling, host, port, ae_title, paths,
                              callback=on_progress, tls=_dicom_tls())
            _audit("dicom.c_store", ip=ip, user=user,
                   detail={"ae_title": ae_title, "host": host, "port": port,
                           "calling_ae": calling, "files": len(paths)},
                   result="ok" if ok else "error", error=None if ok else msg)
            _log("cstore", msg, "ok" if ok else "err", to=to)
            update_job(job_id, state="completed" if ok else "error", message=msg)
        except Exception as e:
            logger.exception("C-STORE background error")
            _log("cstore", f"Error: {e}", "err", to=to)
            update_job(job_id, state="error", message=str(e))
        finally:
            tmp_dir_obj.cleanup()

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"ok": True, "message": f"Sending {len(paths)} file(s)…", "job_id": job_id})


# ── Background jobs ───────────────────────────────────────────────────────────

@bp.route("/api/jobs/<job_id>", methods=["GET"])
def dicom_job_status(job_id):
    """Return the current state of a background C-MOVE/C-GET/C-STORE job."""
    job = get_job(job_id)
    if job is None:
        return jsonify({"ok": False, "error": "Unknown job id"}), 404
    return jsonify({"ok": True, "job": job})


# ── DMWL ─────────────────────────────────────────────────────────────────────

@bp.route("/api/dicom/dmwl", methods=["POST"])
def dicom_dmwl():
    """Query a Modality Worklist SCP."""
    d = request.get_json(silent=True)
    err = _require_dicom_fields(d)
    if err:
        return err
    try:
        from dicom.operations import dmwl_find
        from pydicom.dataset import Dataset
        from pydicom.sequence import Sequence

        ds = Dataset()
        ds.PatientID                     = d.get("patient_id",   "")
        ds.PatientName                   = d.get("patient_name",  "")
        ds.AccessionNumber               = d.get("accession",     "")
        ds.RequestedProcedureID          = ""
        ds.RequestedProcedureDescription = ""
        ds.StudyInstanceUID              = ""
        ds.PatientBirthDate              = ""
        ds.PatientSex                    = ""
        ds.ReferringPhysicianName        = ""

        sps = Dataset()
        sps.Modality                          = d.get("modality",    "").strip()
        sps.ScheduledStationAETitle           = d.get("station_aet", "").strip()
        sps.ScheduledProcedureStepStartDate   = d.get("study_date",  "").strip()
        sps.ScheduledProcedureStepStartTime   = ""
        sps.ScheduledProcedureStepDescription = ""
        sps.ScheduledPerformingPhysicianName  = ""
        sps.ScheduledProcedureStepStatus      = ""
        sps.ScheduledProcedureStepID          = ""
        ds.ScheduledProcedureStepSequence = Sequence([sps])

        calling_ae = _calling_ae(d)

        to = _client_room()
        ok, results, msg = dmwl_find(
            calling_ae, d["host"], int(d["port"]), d["ae_title"], ds,
            log_callback=lambda m: _log("dmwl", m, to=to), tls=_dicom_tls())

        rows = []
        for r in results:
            sps_seq  = getattr(r, "ScheduledProcedureStepSequence", [])
            sps_item = sps_seq[0] if sps_seq else None
            rows.append({
                "PatientID":          _safe_str(getattr(r, "PatientID",                    "")),
                "PatientName":        _safe_str(getattr(r, "PatientName",                   "")),
                "PatientBirthDate":   _safe_str(getattr(r, "PatientBirthDate",              "")),
                "PatientSex":         _safe_str(getattr(r, "PatientSex",                    "")),
                "Accession":          _safe_str(getattr(r, "AccessionNumber",               "")),
                "StudyInstanceUID":   _safe_str(getattr(r, "StudyInstanceUID",              "")),
                "InstitutionName":    _safe_str(getattr(r, "InstitutionName",               "")),
                "RequestedProcedureID": _safe_str(getattr(r, "RequestedProcedureID",       "")),
                "Modality":           _safe_str(getattr(sps_item, "Modality",              "") if sps_item else ""),
                "ScheduledDate":      _safe_str(getattr(sps_item, "ScheduledProcedureStepStartDate", "") if sps_item else ""),
                "StationAET":         _safe_str(getattr(sps_item, "ScheduledStationAETitle","") if sps_item else ""),
                "Procedure":          _safe_str(getattr(r, "RequestedProcedureDescription", "")),
                "ReferringPhysicianName": _safe_str(getattr(r, "ReferringPhysicianName", "")),
                "StepID":             _safe_str(getattr(sps_item, "ScheduledProcedureStepID", "") if sps_item else ""),
                "StepDescription":    _safe_str(getattr(sps_item, "ScheduledProcedureStepDescription", "") if sps_item else ""),
                "tags":               _dataset_to_tag_list(r),
            })
        _audit("dicom.dmwl", ip=_req_ip(), user=_req_user(),
               detail={"ae_title": d["ae_title"], "host": d["host"], "port": d["port"],
                       "calling_ae": calling_ae,
                       "criteria": query_criteria(d, ("patient_id", "patient_name", "accession",
                                                      "modality", "station_aet", "study_date")),
                       "results": len(rows), "patient_ids": patient_ids(rows)},
               result="ok" if ok else "error", error=None if ok else msg)
        return jsonify({"ok": ok, "message": msg, "results": rows})
    except Exception as e:
        logger.exception("DMWL error")
        _audit("dicom.dmwl", ip=_req_ip(), user=_req_user(),
               detail={"ae_title": d.get("ae_title"), "host": d.get("host")},
               result="error", error=str(e))
        return jsonify({"ok": False, "message": str(e), "results": []}), 500


# ── Storage Commitment ────────────────────────────────────────────────────────

@bp.route("/api/dicom/commit", methods=["POST"])
def dicom_commit():
    """Send a Storage Commitment N-ACTION request."""
    d = request.get_json(silent=True)
    err = _require_dicom_fields(d)
    if err:
        return err
    uids = d.get("uids", [])
    if not uids:
        return jsonify({"ok": False, "message": "No UIDs provided"}), 400
    try:
        from dicom.operations import storage_commit
        # Each entry is either "SOPClassUID|SOPInstanceUID" (preferred — many
        # SCPs validate the pair) or a bare SOPInstanceUID, in which case we
        # fall back to a generic image SOP class for backwards compatibility.
        GENERIC_SOP_CLASS = "1.2.840.10008.5.1.4.1.1.1"
        uid_pairs = []
        for item in uids:
            if isinstance(item, dict):
                sop_class = str(item.get("sop_class_uid", "")).strip()
                sop_inst  = str(item.get("sop_instance_uid", "")).strip()
            else:
                text = str(item).strip()
                if "|" in text:
                    sop_class, _, sop_inst = (p.strip() for p in text.partition("|"))
                else:
                    sop_class, sop_inst = "", text
            if not sop_inst:
                continue
            uid_pairs.append((sop_class or GENERIC_SOP_CLASS, sop_inst))
        if not uid_pairs:
            return jsonify({"ok": False, "message": "No valid UIDs provided"}), 400

        to = _client_room()
        calling = _calling_ae(d)

        def run():
            ok, msg = storage_commit(
                {"ae_title": calling}, d["host"], int(d["port"]), d["ae_title"],
                uid_pairs, callback=lambda m: _log("commit", m, to=to), tls=_dicom_tls())
            _log("commit", msg, "ok" if ok else "err", to=to)

        threading.Thread(target=run, daemon=True).start()
        return jsonify({"ok": True, "message": "Commitment request sent"})
    except Exception as e:
        logger.exception("Storage Commitment setup error")
        return jsonify({"ok": False, "message": str(e)}), 500


# ── IOCM ─────────────────────────────────────────────────────────────────────

@bp.route("/api/dicom/iocm", methods=["POST"])
def dicom_iocm():
    """Send an IOCM Instance Availability Notification."""
    d = request.get_json(silent=True)
    err = _require_dicom_fields(d)
    if err:
        return err
    try:
        from dicom.operations import iocm_send_delete_notification
        sop_instances = [(d.get("sop_class_uid", ""), d.get("sop_inst_uid", ""))]

        to = _client_room()
        calling = _calling_ae(d)

        def run():
            ok, msg = iocm_send_delete_notification(
                calling, d["host"], int(d["port"]), d["ae_title"],
                d.get("study_uid", ""), sop_instances, tls=_dicom_tls())
            _log("iocm", msg, "ok" if ok else "err", to=to)

        threading.Thread(target=run, daemon=True).start()
        return jsonify({"ok": True, "message": "IOCM notification sent"})
    except Exception as e:
        logger.exception("IOCM setup error")
        return jsonify({"ok": False, "message": str(e)}), 500


# ── Inspector ─────────────────────────────────────────────────────────────────

@bp.route("/api/dicom/inspect", methods=["POST"])
@require_login
def dicom_inspect():
    """Accept a single uploaded DICOM file and return its complete tag tree."""
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "No file provided."}), 400
    try:
        import pydicom
        ds   = pydicom.dcmread(io.BytesIO(f.read()))
        tags = _dataset_to_tag_list(ds)
        ts_uid = ""
        if hasattr(ds, "file_meta") and ds.file_meta:
            ts_uid = _safe_str(getattr(ds.file_meta, "TransferSyntaxUID", ""))
        meta = {
            "filename":          f.filename or "",
            "PatientName":       _safe_str(getattr(ds, "PatientName",  "")),
            "PatientID":         _safe_str(getattr(ds, "PatientID",    "")),
            "Modality":          _safe_str(getattr(ds, "Modality",     "")),
            "StudyDate":         _safe_str(getattr(ds, "StudyDate",    "")),
            "SOPClassUID":       _safe_str(getattr(ds, "SOPClassUID",  "")),
            "TransferSyntaxUID": ts_uid,
        }
        return jsonify({"ok": True, "meta": meta, "tags": tags})
    except Exception as e:
        logger.exception("DICOM inspect error")
        return jsonify({"ok": False, "error": str(e)}), 500


# ── DICOMDIR ──────────────────────────────────────────────────────────────────

@bp.route("/api/dicom/dicomdir", methods=["POST"])
@require_login
def dicom_dicomdir():
    """Accept an uploaded DICOMDIR file and return a structured hierarchy."""
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "No file provided."}), 400
    try:
        import pydicom
        ds = pydicom.dcmread(io.BytesIO(f.read()))
        if not hasattr(ds, "DirectoryRecordSequence"):
            return jsonify({"ok": False,
                            "error": "Not a valid DICOMDIR "
                                     "(DirectoryRecordSequence not found)."}), 400

        pat_order: list[dict] = []
        cur_pat = cur_stu = cur_ser = None

        for rec in ds.DirectoryRecordSequence:
            rt = _safe_str(getattr(rec, "DirectoryRecordType", "")).upper()
            if rt == "PATIENT":
                entry = {
                    "PatientID":   _safe_str(getattr(rec, "PatientID",   "")),
                    "PatientName": _safe_str(getattr(rec, "PatientName", "")),
                    "studies": [],
                }
                pat_order.append(entry)
                cur_pat = entry; cur_stu = None; cur_ser = None
            elif rt == "STUDY":
                s = {
                    "StudyDate":        _safe_str(getattr(rec, "StudyDate",        "")),
                    "StudyDescription": _safe_str(getattr(rec, "StudyDescription", "")),
                    "StudyInstanceUID": _safe_str(getattr(rec, "StudyInstanceUID", "")),
                    "AccessionNumber":  _safe_str(getattr(rec, "AccessionNumber",  "")),
                    "series": [],
                }
                if cur_pat is not None:
                    cur_pat["studies"].append(s)
                cur_stu = s; cur_ser = None
            elif rt == "SERIES":
                ser = {
                    "Modality":          _safe_str(getattr(rec, "Modality",          "")),
                    "SeriesNumber":      _safe_str(getattr(rec, "SeriesNumber",       "")),
                    "SeriesDescription": _safe_str(getattr(rec, "SeriesDescription",  "")),
                    "SeriesInstanceUID": _safe_str(getattr(rec, "SeriesInstanceUID",  "")),
                    "instances": [],
                }
                if cur_stu is not None:
                    cur_stu["series"].append(ser)
                cur_ser = ser
            else:
                inst = {
                    "type":             rt,
                    "InstanceNumber":   _safe_str(getattr(rec, "InstanceNumber", "")),
                    "SOPInstanceUID":   _safe_str(getattr(rec, "ReferencedSOPInstanceUIDInFile", "")),
                    "SOPClassUID":      _safe_str(getattr(rec, "ReferencedSOPClassUIDInFile", "")),
                    "ReferencedFileID": "/".join(list(getattr(rec, "ReferencedFileID", []) or [])),
                }
                if cur_ser is not None:
                    cur_ser["instances"].append(inst)

        total_instances = sum(
            len(ser["instances"])
            for p in pat_order
            for stu in p["studies"]
            for ser in stu["series"]
        )
        return jsonify({
            "ok":              True,
            "patients":        pat_order,
            "total_patients":  len(pat_order),
            "total_instances": total_instances,
        })
    except Exception as e:
        logger.exception("DICOMDIR parse error")
        return jsonify({"ok": False, "error": str(e)}), 500


@bp.route("/api/dicom/dicomdir/generate", methods=["POST"])
@require_login
def dicom_dicomdir_generate():
    """Accept DICOM files and return a ZIP containing a proper DICOM File Set."""
    import zipfile
    import pydicom
    from pydicom.fileset import FileSet

    files = request.files.getlist("files[]")
    if not files or all(not f.filename for f in files):
        return jsonify({"ok": False, "error": "No files provided."}), 400
    try:
        with tempfile.TemporaryDirectory() as work_dir:
            input_dir  = os.path.join(work_dir, "input")
            output_dir = os.path.join(work_dir, "output")
            os.makedirs(input_dir); os.makedirs(output_dir)

            fs = FileSet(); added = 0; skipped: list[str] = []
            for f in files:
                if not f.filename:
                    continue
                safe_name = os.path.basename(f.filename) or "file"
                dest = os.path.join(input_dir, safe_name)
                if os.path.exists(dest):
                    base, ext = os.path.splitext(safe_name)
                    dest = os.path.join(input_dir, f"{base}_{added}{ext}")
                f.save(dest)
                try:
                    fs.add(dest); added += 1
                except Exception as exc:
                    skipped.append(f"{f.filename}: {exc}")

            if added == 0:
                msg = "No valid DICOM files found."
                if skipped:
                    msg += " Errors: " + "; ".join(skipped[:3])
                return jsonify({"ok": False, "error": msg}), 400

            fs.write(output_dir)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for root, _dirs, fnames in os.walk(output_dir):
                    for fname in sorted(fnames):
                        fpath   = os.path.join(root, fname)
                        arcname = os.path.relpath(fpath, output_dir)
                        zf.write(fpath, arcname)
            buf.seek(0)
            return send_file(buf, mimetype="application/zip",
                             as_attachment=True, download_name="DICOMDIR_set.zip")
    except Exception as e:
        logger.exception("DICOMDIR generate error")
        return jsonify({"ok": False, "error": str(e)}), 500


# ── Anonymize ─────────────────────────────────────────────────────────────────

@bp.route("/api/dicom/anonymize", methods=["POST"])
@require_login
def dicom_anonymize():
    """Accept uploaded DICOM files, anonymise them, and return a ZIP."""
    import zipfile

    files = request.files.getlist("files[]")
    if not files:
        return jsonify({"ok": False, "error": "No files provided."}), 400

    anon = _Anonymizer(request.form)
    zip_buf = io.BytesIO(); count = 0
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for number, f in enumerate(files, 1):
            # Neither the files nor the report may carry the original name:
            # that often holds the patient's name, and could contain "../".
            f.filename = f"{number:05d}.dcm"
            data = anon.process(f)
            if data is None:
                continue
            zf.writestr(f.filename, data)
            count += 1
        report = ""
        if anon.errors:
            report += ("Files are numbered in the order they were chosen.\n\n"
                       "The following files are NOT in this archive:\n\n"
                       + "\n".join(anon.errors) + "\n\n")
        if anon.warnings:
            report += ("The following files need manual review:\n\n"
                       + "\n".join(anon.warnings) + "\n")
        if report:
            zf.writestr("ANONYMIZATION_WARNINGS.txt", report)

    _audit("dicom.anonymize", ip=_req_ip(), user=_req_user(),
           detail={"count": count, **anon.audit_detail()},
           result="ok" if count else "error")
    if count == 0:
        return jsonify({"ok": False,
                        "error": "No files could be anonymised. " + "; ".join(anon.errors)}), 400

    zip_buf.seek(0)
    resp = send_file(zip_buf, mimetype="application/zip",
                     as_attachment=True, download_name=f"anonymised_{count}_files.zip")
    resp.headers["X-Anonymize-Warnings"] = str(len(anon.warnings))
    resp.headers["X-Anonymize-Failed"] = str(len(anon.errors))
    return resp


# ── SR Reader ─────────────────────────────────────────────────────────────────

@bp.route("/api/dicom/sr/read", methods=["POST"])
def sr_read():
    """Accept a DICOM SR file and return its readable report text."""
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "No file uploaded"}), 400
    f = request.files["file"]
    if not f.filename:
        return jsonify({"ok": False, "error": "Empty filename"}), 400
    try:
        import pydicom
        from dicom.sr_reader import parse_sr, sr_to_text
        ds          = pydicom.dcmread(io.BytesIO(f.read()))
        parsed      = parse_sr(ds)
        report_text = sr_to_text(parsed)
        return jsonify({
            "ok":      True,
            "meta":    parsed["meta"],
            "title":   parsed["title"],
            "content": parsed["content"],
            "flat":    parsed["flat"],
            "text":    report_text,
            "errors":  parsed["errors"],
        })
    except Exception as e:
        logger.exception("SR read error")
        return jsonify({"ok": False, "error": str(e)}), 500


# ── KOS Creator ───────────────────────────────────────────────────────────────

@bp.route("/api/dicom/kos/extract", methods=["POST"])
def kos_extract():
    """Accept DICOM files and extract study/series/instance info for KOS creation."""
    files = request.files.getlist("files")
    if not files:
        return jsonify({"ok": False, "error": "No files uploaded"}), 400
    try:
        import pydicom
        info: dict = {
            "study_instance_uid": "", "patient_id": "", "patient_name": "",
            "accession_number": "", "study_date": "", "study_description": "",
            "institution_name": "", "series": {}, "errors": [],
        }
        for f in files:
            try:
                ds = pydicom.dcmread(io.BytesIO(f.read()))
                if not info["study_instance_uid"]:
                    info["study_instance_uid"] = _safe_str(getattr(ds, "StudyInstanceUID", ""))
                    info["patient_id"]         = _safe_str(getattr(ds, "PatientID",        ""))
                    info["patient_name"]       = _safe_str(getattr(ds, "PatientName",      ""))
                    info["accession_number"]   = _safe_str(getattr(ds, "AccessionNumber",  ""))
                    info["study_date"]         = _safe_str(getattr(ds, "StudyDate",        ""))
                    info["study_description"]  = _safe_str(getattr(ds, "StudyDescription", ""))
                    info["institution_name"]   = _safe_str(getattr(ds, "InstitutionName",  ""))
                series_uid    = _safe_str(getattr(ds, "SeriesInstanceUID", ""))
                sop_inst_uid  = _safe_str(getattr(ds, "SOPInstanceUID",    ""))
                sop_class_uid = _safe_str(getattr(ds, "SOPClassUID",       ""))
                if series_uid and sop_inst_uid:
                    if series_uid not in info["series"]:
                        info["series"][series_uid] = {"instances": []}
                    info["series"][series_uid]["instances"].append(
                        {"sop_instance_uid": sop_inst_uid, "sop_class_uid": sop_class_uid}
                    )
            except Exception as e:
                info["errors"].append(f"{f.filename}: {e}")
        return jsonify({"ok": True, **info})
    except Exception as e:
        logger.exception("KOS extract error")
        return jsonify({"ok": False, "error": str(e)}), 500


@bp.route("/api/dicom/kos/create", methods=["POST"])
def kos_create():
    """Build a KOS DICOM object from JSON parameters and return it as a .dcm file."""
    body         = request.get_json(force=True) or {}
    study_uid    = body.get("study_instance_uid", "").strip()
    patient_id   = body.get("patient_id",         "").strip()
    patient_name = body.get("patient_name",        "").strip()
    accession    = body.get("accession_number",    "").strip()
    study_date   = body.get("study_date",          "").strip()
    refs         = body.get("referenced_series",   [])
    doc_key      = body.get("doc_title_key",       "of_interest")

    if not study_uid:
        return jsonify({"ok": False, "error": "study_instance_uid is required"}), 400
    if not refs:
        return jsonify({"ok": False, "error": "referenced_series must not be empty"}), 400

    try:
        from dicom.kos_creator import create_kos
        ds = create_kos(
            study_instance_uid = study_uid,
            patient_id         = patient_id,
            patient_name       = patient_name,
            accession_number   = accession,
            study_date         = study_date,
            referenced_series  = refs,
            study_description  = body.get("study_description", ""),
            institution_name   = body.get("institution_name",  ""),
            doc_title_key      = doc_key,
            local_ae_title     = _local_ae(),
        )
        buf = io.BytesIO()
        save_dataset(ds, buf)
        buf.seek(0)
        filename = f"KOS_{study_uid[-12:].replace('.', '_')}.dcm"
        return send_file(buf, mimetype="application/octet-stream",
                         as_attachment=True, download_name=filename)
    except Exception as e:
        logger.exception("KOS create error")
        return jsonify({"ok": False, "error": str(e)}), 500


# ── Anonymize + C-STORE ───────────────────────────────────────────────────────

@bp.route("/api/dicom/anonymize-and-store", methods=["POST"])
@require_login
def dicom_anonymize_and_store():
    """Anonymise DICOM files and immediately C-STORE them to a remote AE."""
    files = request.files.getlist("files[]")
    if not files:
        return jsonify({"ok": False, "error": "No files provided."}), 400

    d = {k: request.form.get(k, "") for k in ("host", "port", "ae_title", "calling_ae")}
    err = _require_dicom_fields(d)
    if err:
        return err

    from dicom.operations import c_store
    anon = _Anonymizer(request.form)
    sent: list[str] = []
    message = ""
    with tempfile.TemporaryDirectory() as tmpdir:
        paths = []
        for f in files:
            data = anon.process(f)
            if data is None:
                continue
            fpath = _upload_path(tmpdir, f.filename, len(paths), f"anon_{len(paths)}.dcm")
            with open(fpath, "wb") as fh:
                fh.write(data)
            paths.append(fpath)
        if paths:
            ok, message = c_store(
                _calling_ae(d), d["host"], int(d["port"]), d["ae_title"], paths,
                tls=_dicom_tls(),
                file_result=lambda path, stored, detail: sent.append(path) if stored else None)
            if not ok:
                anon.errors.append(message)

    complete = len(sent) == len(files)
    _audit("dicom.anonymize_and_store", ip=_req_ip(), user=_req_user(),
           detail={"ae_title": d["ae_title"], "calling_ae": _calling_ae(d),
                   "sent": len(sent), **anon.audit_detail()},
           result="ok" if complete else "error")
    text = f"Sent {len(sent)} of {len(files)} file(s)."
    if anon.errors:
        text += " " + "; ".join(anon.errors)
    return jsonify({"ok": complete, "message": text, "sent": len(sent),
                    "warnings": anon.warnings, "errors": anon.errors})


# ── DICOM Tag Editor ──────────────────────────────────────────────────────────

def _apply_tag_edits(ds, edits: list[dict]) -> None:
    """Apply a list of {tag, value} edits to a pydicom Dataset in-place."""
    import pydicom
    for edit in edits:
        t = _tag_str_to_tuple(edit.get("tag", ""))
        if not t:
            continue
        tag = pydicom.tag.Tag(*t)
        if tag not in ds:
            continue
        elem = ds[tag]
        # Sequences are not editable via this endpoint
        if elem.VR in ("SQ",):
            continue
        try:
            elem.value = edit.get("value", "")
        except Exception:
            pass


@bp.route("/api/dicom/edit", methods=["POST"])
@require_login
def dicom_edit():
    """Accept a DICOM file + JSON tag edits, return the modified DICOM file."""
    import pydicom
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "No file provided."}), 400
    try:
        edits = json.loads(request.form.get("edits", "[]"))
    except Exception:
        return jsonify({"ok": False, "error": "Invalid edits JSON."}), 400
    try:
        ds = pydicom.dcmread(io.BytesIO(f.read()))
        _apply_tag_edits(ds, edits)
        out = io.BytesIO()
        save_dataset(ds, out)
        out.seek(0)
        fname = f.filename or "edited.dcm"
        _audit("dicom.edit", ip=_req_ip(), user=_req_user(),
               detail={"filename": fname, "edits": len(edits)})
        return send_file(out, mimetype="application/octet-stream",
                         as_attachment=True, download_name=fname)
    except Exception as e:
        logger.exception("DICOM edit error")
        return jsonify({"ok": False, "error": str(e)}), 500


@bp.route("/api/dicom/edit-and-store", methods=["POST"])
@require_login
def dicom_edit_and_store():
    """Apply tag edits to an uploaded DICOM file and C-STORE it to a remote AE."""
    import pydicom
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "No file provided."}), 400
    d = {k: request.form.get(k, "") for k in ("host", "port", "ae_title", "calling_ae")}
    err = _require_dicom_fields(d)
    if err:
        return err
    try:
        edits = json.loads(request.form.get("edits", "[]"))
    except Exception:
        return jsonify({"ok": False, "error": "Invalid edits JSON."}), 400
    try:
        ds = pydicom.dcmread(io.BytesIO(f.read()))
        _apply_tag_edits(ds, edits)
        with tempfile.TemporaryDirectory() as tmpdir:
            fpath = _upload_path(tmpdir, f.filename, 0, "edited.dcm")
            save_dataset(ds, fpath)
            from dicom.operations import c_store
            ok, msg = c_store(
                _calling_ae(d), d["host"], int(d["port"]), d["ae_title"], [fpath],
                tls=_dicom_tls()
            )
        _audit("dicom.edit_and_store", ip=_req_ip(), user=_req_user(),
               detail={"ae_title": d["ae_title"], "edits": len(edits)})
        return jsonify({"ok": ok, "message": msg})
    except Exception as e:
        logger.exception("DICOM edit-and-store error")
        return jsonify({"ok": False, "error": str(e)}), 500


# ── DICOM Diff ────────────────────────────────────────────────────────────────

@bp.route("/api/dicom/diff", methods=["POST"])
@require_login
def dicom_diff():
    """Compare two DICOM files tag-by-tag and return a structured diff."""
    import pydicom

    fa = request.files.get("file_a")
    fb = request.files.get("file_b")
    if not fa or not fb:
        return jsonify({"ok": False, "error": "Two files required (file_a, file_b)."}), 400

    def _to_dict(ds, prefix="", result=None):
        """Flatten a dataset to {tag_path: {...}}, recursing into sequences so
        differences inside SQ items are visible (path like (0008,1115)[0].(0020,000E))."""
        if result is None:
            result = {}
        for elem in ds:
            tag_str = f"{prefix}({elem.tag.group:04X},{elem.tag.element:04X})"
            try:
                if elem.VR == "SQ":
                    val = f"[Sequence: {len(elem.value)} item(s)]"
                elif elem.VR in ("OB", "OD", "OF", "OL", "OW", "UN"):
                    val = f"[Binary: {len(elem.value)} bytes]"
                else:
                    val = str(elem.value)
            except Exception:
                val = "[unreadable]"
            result[tag_str] = {
                "keyword": elem.keyword or "",
                "vr":      str(elem.VR),
                "value":   val,
            }
            if elem.VR == "SQ":
                try:
                    for i, item in enumerate(elem.value):
                        _to_dict(item, prefix=f"{tag_str}[{i}].", result=result)
                except Exception:
                    pass
        return result

    try:
        ds_a = pydicom.dcmread(io.BytesIO(fa.read()), force=True)
        ds_b = pydicom.dcmread(io.BytesIO(fb.read()), force=True)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400

    tags_a = _to_dict(ds_a)
    tags_b = _to_dict(ds_b)
    all_tags = sorted(set(tags_a) | set(tags_b))

    rows = []
    for tag in all_tags:
        a = tags_a.get(tag)
        b = tags_b.get(tag)
        if a and not b:
            status = "only_a"
        elif b and not a:
            status = "only_b"
        elif a["value"] != b["value"]:
            status = "different"
        else:
            status = "same"
        rows.append({
            "tag":     tag,
            "keyword": (a or b)["keyword"],
            "vr":      (a or b)["vr"],
            "value_a": a["value"] if a else "",
            "value_b": b["value"] if b else "",
            "status":  status,
        })

    summary = {
        "total":     len(rows),
        "different": sum(1 for r in rows if r["status"] == "different"),
        "only_a":    sum(1 for r in rows if r["status"] == "only_a"),
        "only_b":    sum(1 for r in rows if r["status"] == "only_b"),
        "same":      sum(1 for r in rows if r["status"] == "same"),
    }
    _audit("dicom.diff", ip=_req_ip(), user=_req_user(),
           detail={"file_a": fa.filename, "file_b": fb.filename})
    return jsonify({"ok": True, "rows": rows, "summary": summary})


# ── Custom Anonymisation Profiles ─────────────────────────────────────────────

@bp.route("/api/dicom/anon_profiles", methods=["GET"])
@require_login
def anon_profiles_get():
    """Return the list of custom anonymisation profiles."""
    return jsonify({"ok": True, "profiles": _load_anon_profiles()})


@bp.route("/api/dicom/anon_profiles", methods=["POST"])
@require_login
def anon_profiles_save():
    """Create or update a custom anonymisation profile."""
    body = request.get_json(silent=True) or {}
    name = body.get("name", "").strip()
    tags = body.get("tags", [])
    if not name:
        return jsonify({"ok": False, "error": "Profile name is required."}), 400
    if not isinstance(tags, list):
        return jsonify({"ok": False, "error": "'tags' must be a list."}), 400
    profiles = _load_anon_profiles()
    before = profiles.get(name, {})
    profiles[name] = {"name": name, "tags": tags}
    _save_anon_profiles(profiles)
    _audit("dicom.anon_profile.save", ip=_req_ip(), user=_req_user(),
           detail={"name": name, "tag_count": len(tags),
                   "changes": _changes(before, profiles[name])})
    return jsonify({"ok": True})


@bp.route("/api/dicom/anon_profiles/<path:name>", methods=["DELETE"])
@require_login
def anon_profiles_delete(name: str):
    """Delete a custom anonymisation profile by name."""
    profiles = _load_anon_profiles()
    if name not in profiles:
        return jsonify({"ok": False, "error": "Profile not found."}), 404
    del profiles[name]
    _save_anon_profiles(profiles)
    _audit("dicom.anon_profile.delete", ip=_req_ip(), user=_req_user(),
           detail={"name": name})
    return jsonify({"ok": True})
