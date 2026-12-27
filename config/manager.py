"""
Configuration management for PACS Admin Tool.
Stores and loads AE configurations, presets, and settings.
"""

import json
import logging
import os

from config.fileutil import write_json_atomic

logger = logging.getLogger(__name__)


APP_DIR = (
    os.environ.get("PACS_DATA_DIR")
    or os.path.join(os.path.expanduser("~"), ".pacs_admin_tool")
)
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
LOG_DIR = os.path.join(APP_DIR, "logs")

DEFAULT_CONFIG = {
    "local_ae": {
        "ae_title": "PACSADMIN",
        "port": 11112,
        # Storage SCP sender restrictions; empty = accept everyone.
        "allowed_calling_aes": [],
        "allowed_hosts": [],   # IP addresses and/or CIDR networks
        # Refuse senders that call us by another AE title than ours.
        "require_called_aet": False,
    },
    "remote_aes": [],
    "dicom_tls": {
        # When enabled, every outgoing SCU association (C-ECHO, C-FIND,
        # C-MOVE, C-GET, C-STORE, DMWL, Storage Commitment, IOCM) and the
        # Storage SCP listener negotiate TLS instead of a plaintext socket.
        "enabled": False,
        "cert_file": "",  # this app's identity cert (client + server auth)
        "key_file": "",   # private key matching cert_file
        "ca_file": "",    # CA bundle to verify the peer's certificate
    },
    "dicomweb_presets": [],
    "hl7": {
        "listen_port": 2575,
        "default_host": "127.0.0.1",
        "default_port": 2575,
        # HL7 listener sender restriction; empty = accept everyone.
        "allowed_hosts": [],   # IP addresses and/or CIDR networks
    },
    "hl7_servers": [],
    "orm_field_map": {
        "patient_name":      "PID.5",
        "patient_id":        "PID.3",
        "patient_dob":       "PID.7",
        "patient_sex":       "PID.8",
        "accession_number":  "OBR.3",
        "study_description": "OBR.4",
        "study_datetime":    "OBR.7"
    },
    "dicomize": {
        "default_fps": 10
    },
    "query_defaults": {
        "query_level": "STUDY",
        "date_range": ""
    },
    "web": {
        "host": "0.0.0.0",
        "port": 5000,
        # Log out after this many minutes without activity.
        "session_timeout_minutes": 30,
        "max_upload_mb": 2048,       # per request
        # Set when the app is only reachable through an HTTPS reverse proxy.
        "behind_https_proxy": False,
    },
    # Watch the remote AEs and the relay (see web/monitor.py).
    "monitoring": {
        "enabled": False,
        "interval_minutes": 5,
        "failures_before_alert": 3,
        "excluded": [],         # names of remote AEs that are not watched
        "relay": True,
        "webhook_url": "",      # secret: whoever has it can post messages
        "webhook_format": "auto",
    },
    "log_level": "INFO",
    # Rotated audit logs are kept this long, but the whole log directory is
    # capped at 500 MB — when that limit is hit the oldest logs go first.
    "audit_retention_days": 365,
    "language": "en",
}


def _deep_merge(base: dict, override: dict) -> dict:
    """
    Recursively merge *override* into a copy of *base*.
    - Dict values are merged recursively so nested keys added to DEFAULT_CONFIG
      in later versions are picked up even when the saved config pre-dates them.
    - Non-dict values in *override* replace those in *base*.
    - Keys present only in *base* (new defaults) are preserved.
    """
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config() -> dict:
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r") as f:
                loaded = json.load(f)
            # Usage telemetry was removed; drop the stored settings
            # (including the anonymous installation ID) from older configs.
            if isinstance(loaded, dict) and loaded.pop("telemetry", None) is not None:
                try:
                    save_config(loaded)
                except OSError:
                    logger.warning("Could not remove telemetry settings from %s",
                                   CONFIG_PATH, exc_info=True)
            # Deep-merge: new default keys are picked up even for nested dicts.
            return _deep_merge(DEFAULT_CONFIG, loaded)
        except Exception:
            logger.warning(
                "Could not load config from %s (corrupt or unreadable); "
                "falling back to defaults.",
                CONFIG_PATH,
                exc_info=True,
            )
    return _deep_merge(DEFAULT_CONFIG, {})


def save_config(config: dict):
    # Owner-only: the file holds passwords (of DICOMweb servers, for example).
    write_json_atomic(CONFIG_PATH, config, indent=2)


def create_first_config(web_host: str | None = None) -> bool:
    """Settings of a new installation, stricter than what older ones have.

    A new installation is only reachable from the computer itself until
    someone chooses otherwise. Does nothing when there already are settings
    or accounts. Returns whether the settings were created.
    """
    if os.path.exists(CONFIG_PATH) or os.path.exists(os.path.join(APP_DIR, "users.json")):
        return False
    config = _deep_merge(DEFAULT_CONFIG, {
        "web": {"host": web_host or "127.0.0.1"},
        "local_ae": {"require_called_aet": True},
    })
    save_config(config)
    return True


def get_remote_ae(config: dict, name: str) -> dict | None:
    for ae in config.get("remote_aes", []):
        if ae.get("name") == name:
            return ae
    return None
