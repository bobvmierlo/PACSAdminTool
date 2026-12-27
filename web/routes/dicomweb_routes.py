"""DICOMweb routes: QIDO-RS (query), STOW-RS (store), WADO-RS (retrieve).

All three services speak HTTP/HTTPS against a DICOMweb-capable server
(Orthanc, DCM4CHEE, Google Healthcare API, Azure DICOM Service, etc.).

Endpoints
---------
POST /api/dicomweb/qido    QIDO-RS query for studies / series / instances
POST /api/dicomweb/stow    STOW-RS upload of one or more DICOM files
POST /api/dicomweb/wado    WADO-RS retrieval → returned as ZIP download
POST /api/dicomweb/test    Quick connectivity test (1-study QIDO-RS)
"""

from __future__ import annotations

import io
import logging
import re
import zipfile

from flask import Blueprint, jsonify, request, send_file, session

import web.context as ctx
from config.secrets import MASK, same_server
from web.audit import log as _audit
from web.auth import get_user_settings, is_admin
from web.helpers import _req_ip, _req_user

logger = logging.getLogger(__name__)
bp = Blueprint("dicomweb", __name__)

_MAX_URL_LEN   = 2048
_WADO_TIMEOUT  = 120   # seconds
_STOW_TIMEOUT  = 120
_QIDO_TIMEOUT  = 30


# ── shared helpers ────────────────────────────────────────────────────────────

def _get_requests():
    """Lazy-import requests; raise a friendly error if not installed."""
    try:
        import requests as _r
        return _r
    except ImportError:
        raise RuntimeError(
            "The 'requests' package is required for DICOMweb features. "
            "Install it with: pip install requests"
        )


def _build_auth_and_headers(auth_type: str, username: str,
                             password: str, token: str,
                             extra_headers: dict | None = None):
    """Return (auth, headers) for a requests call.

    Basic auth is handled via requests.auth.HTTPBasicAuth.
    Bearer token is added as an Authorization header.
    """
    requests = _get_requests()
    auth    = None
    headers = dict(extra_headers or {})

    if auth_type == "basic" and username:
        auth = requests.auth.HTTPBasicAuth(username, password)
    elif auth_type == "bearer" and token:
        headers["Authorization"] = f"Bearer {token}"

    return auth, headers


class _Refused(ValueError):
    """The request is not allowed or not valid; the text says why."""


def _server_cfg(d) -> tuple[str, str, str, str, str]:
    """(base_url, auth_type, username, password, token) for a request.

    The page only knows a mask for the password or token of a system preset;
    it is replaced here by the stored one, but only for the same server and
    username. Users who are not an administrator may only reach servers that
    an administrator has set up as a system preset: otherwise anyone with an
    account could let this server fetch any address in the network.
    """
    values = {key: str(d.get(key) or "") for key in
              ("base_url", "auth_type", "username", "password", "token")}
    base_url = values["base_url"].strip().rstrip("/")
    if not base_url:
        raise _Refused("base_url is required")
    if len(base_url) > _MAX_URL_LEN:
        raise _Refused("base_url too long")
    if not base_url.lower().startswith(("http://", "https://")):
        raise _Refused("base_url must start with http:// or https://")
    system = [p for p in ctx.config.get("dicomweb_presets") or []
              if same_server(p.get("base_url"), base_url)]
    if not system and not is_admin():
        raise _Refused("Only DICOMweb servers that an administrator added to the system "
                       "presets can be used.")
    if MASK in (values["password"], values["token"]):
        own = get_user_settings(session.get("username", "")).get("dicomweb_presets") or []
        known = system + [p for p in own if isinstance(p, dict)
                          and same_server(p.get("base_url"), base_url)]
        for key in ("password", "token"):
            if values[key] == MASK:
                stored = next((p[key] for p in known if p.get(key) and p[key] != MASK
                               and (p.get("username") or "") == values["username"]), None)
                if stored is None:
                    raise _Refused("Enter the password or token again: the stored one "
                                   "belongs to another server or username.")
                values[key] = stored
    return (base_url, values["auth_type"] or "none", values["username"],
            values["password"], values["token"])


_UID_RE = re.compile(r"[0-9][0-9.]{0,127}")


def _uid(value, name: str) -> str:
    """A UID for use in a URL; anything else could point to another path."""
    uid = str(value or "").strip()
    if uid and not _UID_RE.fullmatch(uid):
        raise _Refused(f"{name} is not a valid UID")
    return uid


def _check(resp):
    """Raise for an error answer, and for a redirect: following one would
    reach a server that nobody configured."""
    if resp.is_redirect:
        raise RuntimeError(f"HTTP {resp.status_code}: the server redirects to "
                           f"{resp.headers.get('Location', '?')[:300]}. "
                           "Use that address in the preset if it is correct.")
    resp.raise_for_status()


@bp.errorhandler(_Refused)
def _refused(exc):
    logger.warning("DICOMweb request refused: %s", exc)
    return jsonify({"ok": False, "error": str(exc)}), 400


def _parse_multipart_to_parts(content: bytes, boundary: bytes) -> list[bytes]:
    """Split a multipart/related body on *boundary* and return part bodies."""
    delim = b"--" + boundary
    parts = []
    for seg in content.split(delim)[1:]:
        # End delimiter
        stripped = seg.strip()
        if stripped == b"--" or stripped.startswith(b"--"):
            break
        # Strip leading CRLF
        if seg.startswith(b"\r\n"):
            seg = seg[2:]
        sep = seg.find(b"\r\n\r\n")
        if sep == -1:
            continue
        body = seg[sep + 4:]
        if body.endswith(b"\r\n"):
            body = body[:-2]
        if body:
            parts.append(body)
    return parts


def _multipart_to_zip(content: bytes, content_type: str) -> bytes:
    """Convert a WADO-RS multipart/related response into a ZIP archive."""
    boundary: bytes | None = None
    for part in content_type.split(";"):
        part = part.strip()
        if part.lower().startswith("boundary="):
            boundary = part[9:].strip().strip('"').encode()
            break

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if boundary:
            dicom_parts = _parse_multipart_to_parts(content, boundary)
            if dicom_parts:
                for i, body in enumerate(dicom_parts):
                    zf.writestr(f"instance_{i + 1:04d}.dcm", body)
            else:
                # Boundary found but parsing yielded nothing — fall back
                zf.writestr("response.bin", content)
        else:
            # No boundary found; store raw content as single file
            zf.writestr("response.bin", content)
    return buf.getvalue()


# ── QIDO-RS ───────────────────────────────────────────────────────────────────

@bp.route("/api/dicomweb/qido", methods=["POST"])
def dicomweb_qido():
    """QIDO-RS: Query studies, series, or instances via DICOMweb REST."""
    d = request.get_json(silent=True) or {}

    base_url, auth_type, username, password, token = _server_cfg(d)

    level      = d.get("level", "studies")   # studies | series | instances
    study_uid  = _uid(d.get("study_uid"), "study_uid")
    series_uid = _uid(d.get("series_uid"), "series_uid")
    params     = d.get("params") or {}
    if not isinstance(params, dict):
        raise _Refused("params must be an object")

    # Build the QIDO-RS URL according to level
    if level == "series":
        if study_uid:
            url = f"{base_url}/studies/{study_uid}/series"
        else:
            url = f"{base_url}/series"
    elif level == "instances":
        if study_uid and series_uid:
            url = f"{base_url}/studies/{study_uid}/series/{series_uid}/instances"
        elif study_uid:
            url = f"{base_url}/studies/{study_uid}/instances"
        else:
            url = f"{base_url}/instances"
    else:
        url = f"{base_url}/studies"

    auth, headers = _build_auth_and_headers(
        auth_type, username, password, token,
        {"Accept": "application/dicom+json"},
    )

    try:
        requests = _get_requests()
        resp = requests.get(url, params=params, headers=headers,
                            auth=auth, timeout=_QIDO_TIMEOUT,
                            allow_redirects=False)
        _check(resp)
        results = resp.json() if resp.content else []
        if not isinstance(results, list):
            results = [results]

        pids = []
        for item in results:
            val = ((item or {}).get("00100020") or {}).get("Value") if isinstance(item, dict) else None
            if val and str(val[0]) not in pids and len(pids) < 50:
                pids.append(str(val[0]))
        _audit("dicomweb.qido", ip=_req_ip(), user=_req_user(),
               detail={"url": url, "level": level,
                       "criteria": params if isinstance(params, dict) else {},
                       "results": len(results), "patient_ids": pids},
               result="ok")
        return jsonify({"ok": True, "results": results, "count": len(results)})

    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        msg    = f"HTTP {status}: {exc}" if status else str(exc)
        logger.exception("QIDO-RS request failed: %s", url)
        _audit("dicomweb.qido", ip=_req_ip(), user=_req_user(),
               detail={"url": url}, result="error", error=msg)
        return jsonify({"ok": False, "error": msg}), 500


# ── STOW-RS ───────────────────────────────────────────────────────────────────

@bp.route("/api/dicomweb/stow", methods=["POST"])
def dicomweb_stow():
    """STOW-RS: Upload DICOM files to a DICOMweb server."""
    base_url, auth_type, username, password, token = _server_cfg(request.form)

    files = request.files.getlist("files[]")
    if not files:
        return jsonify({"ok": False, "error": "No files uploaded"}), 400

    # Build multipart/related body
    boundary = "DICOMwebSTOWBoundary"
    body     = io.BytesIO()
    for f in files:
        data = f.read()
        body.write(f"--{boundary}\r\n".encode())
        body.write(b"Content-Type: application/dicom\r\n\r\n")
        body.write(data)
        body.write(b"\r\n")
    body.write(f"--{boundary}--\r\n".encode())

    auth, headers = _build_auth_and_headers(
        auth_type, username, password, token,
        {
            "Content-Type": (
                f'multipart/related; type="application/dicom"; '
                f'boundary={boundary}'
            ),
            "Accept": "application/dicom+json",
        },
    )

    url = f"{base_url}/studies"
    try:
        requests = _get_requests()
        resp = requests.post(url, data=body.getvalue(), headers=headers,
                             auth=auth, timeout=_STOW_TIMEOUT,
                             allow_redirects=False)
        _check(resp)
        result = resp.json() if resp.content else {}

        _audit("dicomweb.stow", ip=_req_ip(), user=_req_user(),
               detail={"url": url, "files": len(files)}, result="ok")
        return jsonify({"ok": True, "result": result, "files_sent": len(files)})

    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        msg    = f"HTTP {status}: {exc}" if status else str(exc)
        logger.exception("STOW-RS request failed: %s", url)
        _audit("dicomweb.stow", ip=_req_ip(), user=_req_user(),
               detail={"url": url}, result="error", error=msg)
        return jsonify({"ok": False, "error": msg}), 500


# ── WADO-RS ───────────────────────────────────────────────────────────────────

@bp.route("/api/dicomweb/wado", methods=["POST"])
def dicomweb_wado():
    """WADO-RS: Retrieve a study/series/instance and return as a ZIP file."""
    d = request.get_json(silent=True) or {}

    base_url, auth_type, username, password, token = _server_cfg(d)

    study_uid    = _uid(d.get("study_uid"), "study_uid")
    series_uid   = _uid(d.get("series_uid"), "series_uid")
    instance_uid = _uid(d.get("instance_uid"), "instance_uid")

    if not study_uid:
        return jsonify({"ok": False, "error": "study_uid is required"}), 400

    # Build WADO-RS URL
    url = f"{base_url}/studies/{study_uid}"
    if series_uid:
        url += f"/series/{series_uid}"
        if instance_uid:
            url += f"/instances/{instance_uid}"

    auth, headers = _build_auth_and_headers(
        auth_type, username, password, token,
        {"Accept": 'multipart/related; type="application/dicom"'},
    )

    try:
        requests = _get_requests()
        resp = requests.get(url, headers=headers, auth=auth,
                            timeout=_WADO_TIMEOUT, allow_redirects=False)
        _check(resp)

        content_type = resp.headers.get("Content-Type", "")
        zip_bytes    = _multipart_to_zip(resp.content, content_type)

        # Derive a sensible filename
        if instance_uid:
            filename = f"{instance_uid}.zip"
        elif series_uid:
            filename = f"{series_uid}.zip"
        else:
            filename = f"{study_uid}.zip"

        _audit("dicomweb.wado", ip=_req_ip(), user=_req_user(),
               detail={"url": url}, result="ok")

        return send_file(
            io.BytesIO(zip_bytes),
            mimetype="application/zip",
            as_attachment=True,
            download_name=filename,
        )

    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        msg    = f"HTTP {status}: {exc}" if status else str(exc)
        logger.exception("WADO-RS request failed: %s", url)
        _audit("dicomweb.wado", ip=_req_ip(), user=_req_user(),
               detail={"url": url}, result="error", error=msg)
        return jsonify({"ok": False, "error": msg}), 500


# ── Connectivity test ─────────────────────────────────────────────────────────

@bp.route("/api/dicomweb/test", methods=["POST"])
def dicomweb_test():
    """Quick connectivity test: QIDO-RS /studies?limit=1."""
    d = request.get_json(silent=True) or {}

    base_url, auth_type, username, password, token = _server_cfg(d)

    auth, headers = _build_auth_and_headers(
        auth_type, username, password, token,
        {"Accept": "application/dicom+json"},
    )
    url = f"{base_url}/studies"
    try:
        requests = _get_requests()
        resp = requests.get(url, params={"limit": "1"},
                            headers=headers, auth=auth, timeout=10,
                            allow_redirects=False)
        _check(resp)
        return jsonify({"ok": True,
                        "status_code": resp.status_code,
                        "message": f"HTTP {resp.status_code} OK"})
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        msg    = f"HTTP {status}: {exc}" if status else str(exc)
        return jsonify({"ok": False, "error": msg}), 200
