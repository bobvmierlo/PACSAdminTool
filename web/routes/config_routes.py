"""Config API routes."""

import logging

from flask import Blueprint, jsonify, request

import web.context as ctx
from web.audit import changes as _changes, log as _audit
from web.auth import require_admin, is_admin
from config.secrets import mask_presets, unmask_presets
from web.helpers import _req_ip, _req_user

logger = logging.getLogger(__name__)

bp = Blueprint("config", __name__)

# ---------------------------------------------------------------------------
# Config schema
# ---------------------------------------------------------------------------
_CONFIG_SCHEMA = {
    "local_ae":          dict,
    "remote_aes":        list,
    "dicomweb_presets":  list,
    "hl7":               dict,
    "hl7_servers":       list,
    "orm_field_map":     dict,
    "dicomize":          dict,
    "query_defaults":    dict,
    "web":               dict,
    "log_level":         str,
    "language":          str,
    "audit_retention_days": int,
    "dicom_tls":         dict,
    "monitoring":        dict,
}

_LOG_LEVELS   = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
_MAX_ALLOWLIST = 256
_MAX_AE_TITLE = 16

_MAX_HOST_LEN = 253


def _validate_host_allowlist(value, name: str) -> str | None:
    from config.network import validate_host_entry
    if not isinstance(value, list):
        return f"{name} must be a list."
    if len(value) > _MAX_ALLOWLIST:
        return f"{name} may contain at most {_MAX_ALLOWLIST} entries."
    for i, entry in enumerate(value):
        err = validate_host_entry(entry)
        if err:
            return f"{name}[{i}] {err}."
    return None


def _validate_config_payload(data: dict) -> str | None:
    """Validate a config update payload. Returns an error message or None."""
    if not isinstance(data, dict):
        return "Payload must be a JSON object."
    unknown = set(data.keys()) - set(_CONFIG_SCHEMA.keys())
    if unknown:
        return f"Unknown config key(s): {sorted(unknown)}"
    for key, value in data.items():
        expected = _CONFIG_SCHEMA[key]
        if not isinstance(value, expected):
            return f"'{key}' must be {expected.__name__}, got {type(value).__name__}."
    if "audit_retention_days" in data:
        days = data["audit_retention_days"]
        if isinstance(days, bool) or not (1 <= days <= 3650):
            return "audit_retention_days must be an integer between 1 and 3650."
    if "log_level" in data:
        if data["log_level"].upper() not in _LOG_LEVELS:
            return f"Invalid log_level '{data['log_level']}'. Must be one of {sorted(_LOG_LEVELS)}."
    if "local_ae" in data:
        ae = data["local_ae"]
        if not isinstance(ae.get("ae_title", ""), str) or len(ae.get("ae_title", "")) > _MAX_AE_TITLE:
            return f"local_ae.ae_title must be a string of at most {_MAX_AE_TITLE} characters."
        if "port" in ae and not isinstance(ae["port"], int):
            return "local_ae.port must be an integer."
        if "port" in ae and not (1 <= ae["port"] <= 65535):
            return "local_ae.port must be between 1 and 65535."
        if not isinstance(ae.get("require_called_aet", False), bool):
            return "local_ae.require_called_aet must be a boolean."
        if "allowed_calling_aes" in ae:
            aes = ae["allowed_calling_aes"]
            if not isinstance(aes, list) or len(aes) > _MAX_ALLOWLIST:
                return f"local_ae.allowed_calling_aes must be a list of at most {_MAX_ALLOWLIST} entries."
            for i, t in enumerate(aes):
                if not isinstance(t, str) or not t.strip() or len(t.strip()) > _MAX_AE_TITLE:
                    return (f"local_ae.allowed_calling_aes[{i}] must be an AE title "
                            f"of 1-{_MAX_AE_TITLE} characters.")
        if "allowed_hosts" in ae:
            err = _validate_host_allowlist(ae["allowed_hosts"], "local_ae.allowed_hosts")
            if err:
                return err
    if "remote_aes" in data:
        for i, ae in enumerate(data["remote_aes"]):
            if not isinstance(ae, dict):
                return f"remote_aes[{i}] must be an object."
            for field in ("name", "host", "ae_title"):
                if field in ae and not isinstance(ae[field], str):
                    return f"remote_aes[{i}].{field} must be a string."
            if "ae_title" in ae and len(ae["ae_title"]) > _MAX_AE_TITLE:
                return f"remote_aes[{i}].ae_title exceeds {_MAX_AE_TITLE} characters."
            if "host" in ae and len(ae["host"]) > _MAX_HOST_LEN:
                return f"remote_aes[{i}].host exceeds {_MAX_HOST_LEN} characters."
            if "port" in ae and not isinstance(ae["port"], int):
                return f"remote_aes[{i}].port must be an integer."
            if "port" in ae and not (1 <= ae["port"] <= 65535):
                return f"remote_aes[{i}].port must be between 1 and 65535."
    if "dicomweb_presets" in data:
        _MAX_URL_LEN = 2048
        for i, p in enumerate(data["dicomweb_presets"]):
            if not isinstance(p, dict):
                return f"dicomweb_presets[{i}] must be an object."
            for field in ("name", "base_url", "auth_type", "username",
                          "password", "token"):
                if field in p and not isinstance(p[field], str):
                    return f"dicomweb_presets[{i}].{field} must be a string."
            if "base_url" in p and len(p["base_url"]) > _MAX_URL_LEN:
                return f"dicomweb_presets[{i}].base_url exceeds {_MAX_URL_LEN} characters."
            if "auth_type" in p and p["auth_type"] not in ("none", "basic", "bearer"):
                return (f"dicomweb_presets[{i}].auth_type must be "
                        "'none', 'basic', or 'bearer'.")
    if "hl7" in data:
        hl7 = data["hl7"]
        for port_key in ("listen_port", "default_port"):
            if port_key in hl7:
                if not isinstance(hl7[port_key], int) or not (1 <= hl7[port_key] <= 65535):
                    return f"hl7.{port_key} must be an integer between 1 and 65535."
        if "default_host" in hl7 and (
            not isinstance(hl7["default_host"], str) or len(hl7["default_host"]) > _MAX_HOST_LEN
        ):
            return f"hl7.default_host must be a string of at most {_MAX_HOST_LEN} characters."
        if "allowed_hosts" in hl7:
            err = _validate_host_allowlist(hl7["allowed_hosts"], "hl7.allowed_hosts")
            if err:
                return err
    if "hl7_servers" in data:
        for i, srv in enumerate(data["hl7_servers"]):
            if not isinstance(srv, dict):
                return f"hl7_servers[{i}] must be an object."
            for field in ("name", "host"):
                if field in srv and not isinstance(srv[field], str):
                    return f"hl7_servers[{i}].{field} must be a string."
            if "host" in srv and len(srv["host"]) > _MAX_HOST_LEN:
                return f"hl7_servers[{i}].host exceeds {_MAX_HOST_LEN} characters."
            if "port" in srv and (not isinstance(srv["port"], int) or not (1 <= srv["port"] <= 65535)):
                return f"hl7_servers[{i}].port must be an integer between 1 and 65535."
    if "web" in data:
        web = data["web"]
        if "port" in web:
            if not isinstance(web["port"], int) or not (1 <= web["port"] <= 65535):
                return "web.port must be an integer between 1 and 65535."
        if "host" in web and (
            not isinstance(web["host"], str) or len(web["host"]) > _MAX_HOST_LEN
        ):
            return f"web.host must be a string of at most {_MAX_HOST_LEN} characters."
        if "session_timeout_minutes" in web:
            t = web["session_timeout_minutes"]
            if isinstance(t, bool) or not isinstance(t, int) or not (1 <= t <= 720):
                return "web.session_timeout_minutes must be an integer between 1 and 720."
        if "max_upload_mb" in web:
            mb = web["max_upload_mb"]
            if isinstance(mb, bool) or not isinstance(mb, int) or not (1 <= mb <= 102400):
                return "web.max_upload_mb must be an integer between 1 and 102400."
        if "behind_https_proxy" in web and not isinstance(web["behind_https_proxy"], bool):
            return "web.behind_https_proxy must be a boolean."
    if "monitoring" in data:
        from web.monitor import validate
        err = validate(data["monitoring"])
        if err:
            return err
    if "dicom_tls" in data:
        tls = data["dicom_tls"]
        if "enabled" in tls and not isinstance(tls["enabled"], bool):
            return "dicom_tls.enabled must be a boolean."
        for field in ("cert_file", "key_file", "ca_file"):
            if field in tls and not isinstance(tls[field], str):
                return f"dicom_tls.{field} must be a string."
    return None


@bp.route("/api/config", methods=["GET"])
def get_config():
    """Return the current config as JSON."""
    # Nobody needs to see a stored password, not even an administrator.
    config = {**ctx.config,
              "dicomweb_presets": mask_presets(ctx.config.get("dicomweb_presets"))}
    if not is_admin() and (config.get("monitoring") or {}).get("webhook_url"):
        # Whoever knows this address can post messages in the channel.
        config = {**config, "monitoring": {**config["monitoring"], "webhook_url": ""}}
    return jsonify(config)


@bp.route("/api/config", methods=["POST"])
@require_admin
def save_config_route():
    """Validate and persist a config update from the browser.

    These settings apply to everyone; personal ones are at /api/user/settings.
    """
    from config.manager import save_config
    from locales import set_language

    data = request.get_json(silent=True)
    if data is None:
        return jsonify({"ok": False, "error": "Request body must be valid JSON."}), 400
    if isinstance(data, dict):
        # Usage telemetry was removed; ignore the key from older clients or
        # restored config backups instead of rejecting the whole save.
        data.pop("telemetry", None)
    error = _validate_config_payload(data)
    if error:
        logger.warning("Config update rejected: %s", error)
        return jsonify({"ok": False, "error": error}), 400
    if "dicomweb_presets" in data:
        error = unmask_presets(data["dicomweb_presets"], ctx.config.get("dicomweb_presets"))
        if error:
            return jsonify({"ok": False, "error": error}), 400
    logger.debug("Config update keys: %s", list(data.keys()))
    changed = _changes({k: ctx.config.get(k) for k in data}, data)
    ctx.config.update(data)
    save_config(ctx.config)
    if "log_level" in data:
        level = getattr(logging, data["log_level"].upper(), logging.INFO)
        logging.getLogger().setLevel(level)
        logger.info("Log level changed to %s", data["log_level"].upper())
    if "language" in data:
        set_language(data["language"])
        logger.info("Language changed to %s", data["language"])
    _audit("config.save", ip=_req_ip(), user=_req_user(),
           detail={"keys": sorted(data.keys()), "changes": changed})
    return jsonify({"ok": True})
