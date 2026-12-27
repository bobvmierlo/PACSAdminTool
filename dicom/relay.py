"""De-identification relay: receive → de-identify → send back, unattended.

Each *pipeline* (a project / use case) owns a DICOM listener (its own AE
title and port). A PACS user sends a study to that AE; the relay

  1. accepts every instance and spools it to disk (the sender gets an
     immediate success, nothing is lost on restart);
  2. filters it (modalities, an optional condition, SOP classes that cannot
     be de-identified such as encapsulated PDF);
  3. blacks out burned-in annotations (CTP signature library + site rules),
     or quarantines images that probably hold burned-in text but match no
     rule;
  4. de-identifies the header (PS3.15 Basic Profile + options) with either a
     study number from the key store (pseudonymisation) or a one-way hash
     (anonymisation);
  5. sends the result to the configured destination — the AE it came from,
     or a fixed preset — retrying until it is delivered.

Designed after RSNA CTP (import → filter → anonymizer → pixel anonymizer →
export pipelines) and Karnak (forward nodes, per-destination profiles,
HMAC-based pseudonymisation). Fail-closed: when a step cannot be completed
the instance is kept back in quarantine, never forwarded half-done.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

logger = logging.getLogger(__name__)

__all__ = ["RelayManager", "get_manager", "validate_pipeline", "default_pipeline",
           "QUARANTINE_STAGES"]

# SOP classes that are dropped: their content cannot be de-identified at
# tag level (documents, meshes, vendor raw data).
_DROP_SOP_PREFIXES = (
    "1.2.840.10008.5.1.4.1.1.104.",   # Encapsulated PDF / CDA / STL / OBJ / MTL
    "1.2.840.10008.5.1.4.1.1.66",     # Raw Data (vendor blobs)
)
_SR_SOP_PREFIX = "1.2.840.10008.5.1.4.1.1.88."

QUARANTINE_STAGES = {
    "pixel":       "Possible burned-in patient data without a blackout rule",
    "pixel_error": "Pixel data could not be blacked out",
    "patient":     "Patient is not registered for this project",
    "destination": "No destination for this sender",
    "leak":        "The original patient could still be found after de-identification",
    "error":       "Processing error",
    "send":        "Destination refused the object",
}

_SEND_BATCH = 200          # instances per association
_LISTEN_RETRY = 10         # seconds between attempts to bind a busy port
_MAX_SEND_ATTEMPTS = 5     # per instance, for refusals by the destination
_AE_RE = re.compile(r"^[ -~]{1,16}$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_json(path: str, data) -> None:
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        try:
            os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path: str, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


# ── Pipeline configuration ───────────────────────────────────────────────────

def default_pipeline() -> dict:
    return {
        "id": "",
        "name": "",
        "enabled": True,
        "ae_title": "",
        "port": 0,
        "allowed_calling_aes": [],
        "allowed_hosts": [],
        "destination": {"mode": "sender", "preset": ""},
        "calling_ae": "",
        "mode": "pseudonymize",          # "pseudonymize" | "anonymize"
        "pseudonym": {
            "prefix": "",
            "digits": 4,
            "unknown_patient": "assign",  # "assign" | "quarantine"
            "anonymize_scope": "patient",  # anonymize: hash per "patient" | "study"
        },
        "accession": "hash",             # "hash" | "empty"
        # Who may look up the original patient behind a study number.
        "lookup": "users",               # "users" (any logged-in user) | "admins"
        "dates": "remove",               # "remove" | "keep" | "shift"
        "date_shift_max_days": 365,
        "retain": {
            "safe_private": True,
            "uids": False,
            "device_identity": False,
            "institution_identity": False,
            "patient_characteristics": True,
        },
        "keep_descriptions": False,
        "keep_tags": [],
        "remove_tags": [],
        "filter": {
            "modalities": [],
            "condition": "",
            "sr": "drop",                # "drop" | "clean" | "basic"
        },
        "pixel": {
            "enabled": True,
            "unmatched": "quarantine",   # "quarantine" | "forward"
        },
        "trial": {"sponsor": "", "protocol_id": "", "protocol_name": "", "site_id": "",
                  "site_name": ""},
    }


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _parse_tag(value) -> int | None:
    s = str(value or "").strip()
    m = re.fullmatch(r"\(?\s*([0-9A-Fa-f]{4})\s*[, ]\s*([0-9A-Fa-f]{4})\s*\)?", s)
    if m:
        return (int(m.group(1), 16) << 16) | int(m.group(2), 16)
    if re.fullmatch(r"[0-9A-Fa-f]{8}", s):
        return int(s, 16)
    try:
        from pydicom.datadict import tag_for_keyword
        t = tag_for_keyword(s)
        return int(t) if t is not None else None
    except Exception:
        return None


def validate_pipeline(p: dict, others: list[dict], reserved_ports: dict) -> str | None:
    """Return an error message for an invalid pipeline, else None."""
    from config.network import validate_host_entry
    from dicom.deid.conditions import ConditionError, parse_condition

    if not str(p.get("name", "")).strip():
        return "Name is required."
    if len(str(p["name"])) > 64:
        return "Name may be at most 64 characters."
    ae = str(p.get("ae_title", "")).strip()
    if not ae or not _AE_RE.match(ae) or "\\" in ae:
        return "AE title must be 1–16 printable characters without a backslash."
    try:
        port = int(p.get("port"))
    except (TypeError, ValueError):
        return "Port must be a number."
    if not 1 <= port <= 65535:
        return "Port must be between 1 and 65535."
    for label, rport in reserved_ports.items():
        if rport and int(rport) == port:
            return f"Port {port} is already used by the {label}."
    for o in others:
        if o.get("id") != p.get("id") and int(o.get("port") or 0) == port:
            return f"Port {port} is already used by pipeline '{o.get('name')}'."
        if o.get("id") != p.get("id") and \
                str(o.get("ae_title", "")).strip().upper() == ae.upper():
            return f"AE title {ae} is already used by pipeline '{o.get('name')}'."
    calling = str(p.get("calling_ae") or "").strip()
    if calling and (not _AE_RE.match(calling) or "\\" in calling):
        return "Calling AE title must be 1–16 printable characters."
    for a in p.get("allowed_calling_aes") or []:
        if not _AE_RE.match(str(a).strip()):
            return f"Allowed calling AE '{a}' is not a valid AE title."
    for h in p.get("allowed_hosts") or []:
        err = validate_host_entry(h)
        if err:
            return f"Allowed host '{h}' {err}."
    dest = p.get("destination") or {}
    if dest.get("mode") not in ("sender", "preset"):
        return "Destination must be 'sender' or 'preset'."
    if dest.get("mode") == "preset" and not str(dest.get("preset") or "").strip():
        return "Choose the destination AE preset."
    if p.get("mode") not in ("pseudonymize", "anonymize"):
        return "Mode must be 'pseudonymize' or 'anonymize'."
    ps = p.get("pseudonym") or {}
    prefix = str(ps.get("prefix") or "")
    if len(prefix) > 32 or "\\" in prefix or not re.fullmatch(r"[ -~]*", prefix):
        return "Study number prefix may be at most 32 printable characters."
    try:
        digits = int(ps.get("digits", 4))
    except (TypeError, ValueError):
        return "Number of digits must be a number."
    if not 1 <= digits <= 12:
        return "Number of digits must be between 1 and 12."
    if ps.get("unknown_patient") not in ("assign", "quarantine"):
        return "Unknown patients must be 'assign' or 'quarantine'."
    if ps.get("anonymize_scope", "patient") not in ("patient", "study"):
        return "Anonymisation scope must be 'patient' or 'study'."
    if p.get("accession") not in ("hash", "empty"):
        return "Accession number must be 'hash' or 'empty'."
    if p.get("lookup") not in ("users", "admins"):
        return "Lookup permission must be 'users' or 'admins'."
    if p.get("dates") not in ("remove", "keep", "shift"):
        return "Dates must be 'remove', 'keep' or 'shift'."
    try:
        shift = int(p.get("date_shift_max_days", 365))
    except (TypeError, ValueError):
        return "Maximum date shift must be a number of days."
    if not 1 <= shift <= 3650:
        return "Maximum date shift must be between 1 and 3650 days."
    for key in ("keep_tags", "remove_tags"):
        for t in p.get(key) or []:
            if _parse_tag(t) is None:
                return f"Unknown tag '{t}' in {key.replace('_', ' ')}."
    flt = p.get("filter") or {}
    for m in flt.get("modalities") or []:
        if not re.fullmatch(r"[A-Z0-9]{1,16}", str(m).strip().upper()):
            return f"'{m}' is not a modality code."
    if flt.get("sr") not in ("drop", "clean", "basic"):
        return "SR handling must be 'drop', 'clean' or 'basic'."
    try:
        parse_condition(flt.get("condition") or "")
    except ConditionError as exc:
        return f"Filter condition: {exc}"
    px = p.get("pixel") or {}
    if px.get("unmatched") not in ("quarantine", "forward"):
        return "Unmatched burned-in images must be 'quarantine' or 'forward'."
    for k, v in (p.get("trial") or {}).items():
        if len(str(v or "")) > 64:
            return f"Clinical trial {k} may be at most 64 characters."
    return None


def normalise_pipeline(p: dict) -> dict:
    p = _merge(default_pipeline(), p or {})
    p["name"] = str(p["name"]).strip()
    p["ae_title"] = str(p["ae_title"]).strip()
    p["calling_ae"] = str(p.get("calling_ae") or "").strip()
    p["port"] = int(p["port"]) if str(p.get("port", "")).strip().isdigit() else p["port"]
    p["allowed_calling_aes"] = [str(a).strip() for a in p.get("allowed_calling_aes") or []
                                if str(a).strip()]
    p["allowed_hosts"] = [str(h).strip() for h in p.get("allowed_hosts") or [] if str(h).strip()]
    p["filter"]["modalities"] = sorted({str(m).strip().upper()
                                        for m in p["filter"].get("modalities") or []
                                        if str(m).strip()})
    p["keep_tags"] = [str(t).strip() for t in p.get("keep_tags") or [] if str(t).strip()]
    p["remove_tags"] = [str(t).strip() for t in p.get("remove_tags") or [] if str(t).strip()]
    try:
        p["pseudonym"]["digits"] = int(p["pseudonym"].get("digits", 4))
        p["date_shift_max_days"] = int(p.get("date_shift_max_days", 365))
    except (TypeError, ValueError):
        pass
    p["enabled"] = bool(p.get("enabled"))
    return p


# ── Pipeline runtime ─────────────────────────────────────────────────────────

class _Stats:
    def __init__(self):
        self.received = 0
        self.processed = 0
        self.sent = 0
        self.dropped = 0
        self.quarantined = 0
        self.quarantined_by_stage: dict[str, int] = {}
        self.send_errors = 0
        self.send_failures_in_a_row = 0
        self.last_send_error = None
        self.last_received = None
        self.last_sent = None
        self.last_error = None
        self.last_error_at = None

    def add_quarantined(self, stage: str) -> None:
        self.quarantined += 1
        self.quarantined_by_stage[stage] = self.quarantined_by_stage.get(stage, 0) + 1

    def to_dict(self):
        return dict(self.__dict__)


class RelayPipeline:
    """One listener + processing worker + export worker."""

    def __init__(self, manager: "RelayManager", cfg: dict):
        self.manager = manager
        self.cfg = cfg
        self.id = cfg["id"]
        base = os.path.join(manager.base_dir, "pipelines", self.id)
        self.incoming = os.path.join(base, "incoming")
        self.outgoing = os.path.join(base, "outgoing")
        self.quarantine = os.path.join(base, "quarantine")
        for d in (self.incoming, self.outgoing, self.quarantine):
            os.makedirs(d, exist_ok=True)
        self.stats = _Stats()
        self.run_id = secrets.token_hex(4)      # tells one run's counters from another's
        self._listener = None
        self._stop = threading.Event()
        self._wake_worker = threading.Event()
        self._wake_export = threading.Event()
        self._threads: list[threading.Thread] = []
        self._attempts: dict[str, int] = {}
        self._backoff_until = 0.0
        self._backoff = 0.0
        self.listen_error: str | None = None
        self._deid = None
        self._deid_key = None

    # ── lifecycle ──────────────────────────────────────────────────────────
    @property
    def listening(self) -> bool:
        return bool(self._listener and self._listener.running)

    def start(self) -> None:
        self._stop.clear()
        targets = [(self._worker, "process"), (self._exporter, "export")]
        if self.cfg.get("enabled"):
            if not self._try_listen():
                # Port still held (e.g. by the previous process during a
                # restart): keep retrying instead of leaving the relay deaf.
                targets.append((self._listen_retry, "listen"))
        # Workers run even when disabled, so queued work is still delivered.
        for target, name in targets:
            t = threading.Thread(target=target, daemon=True,
                                 name=f"relay-{self.id}-{name}")
            t.start()
            self._threads.append(t)

    def _try_listen(self) -> bool:
        from dicom.operations import SCPListener
        listener = SCPListener(
            ae_title=self.cfg["ae_title"], port=int(self.cfg["port"]),
            storage_dir=self.incoming,
            log_callback=lambda m: self.manager.log(self, m),
            tls=self.manager.tls(),
            allowed_calling_aes=self.cfg.get("allowed_calling_aes"),
            allowed_hosts=self.cfg.get("allowed_hosts"),
            store_handler=self._handle_store,
            accept_storage_commitment=False)
        try:
            listener.start()
        except Exception as exc:
            first = self.listen_error is None
            self.listen_error = str(exc)
            if first:
                self.manager.log(self, f"Could not listen on port {self.cfg['port']}: {exc} "
                                       f"— retrying every {_LISTEN_RETRY}s", "err")
            return False
        self._listener = listener
        if self.listen_error:
            self.manager.log(self, f"Listening on port {self.cfg['port']} again", "ok")
        self.listen_error = None
        return True

    def _listen_retry(self) -> None:
        while not self._stop.wait(_LISTEN_RETRY):
            if self._try_listen():
                return

    def stop(self) -> None:
        self._stop.set()
        self._wake_worker.set()
        self._wake_export.set()
        if self._listener:
            try:
                self._listener.stop()
            except Exception:
                logger.debug("listener stop failed", exc_info=True)
            self._listener = None
        for t in self._threads:
            t.join(timeout=10)
        self._threads = []

    # ── receive ────────────────────────────────────────────────────────────
    def _handle_store(self, event) -> int:
        """Spool the instance exactly as received; never decode here."""
        try:
            raw = event.encoded_dataset()
        except Exception as exc:
            self.manager.log(self, f"Could not read received instance: {exc}", "err")
            return 0xC210
        try:
            requestor = event.assoc.requestor
            calling = str(requestor.ae_title).strip()
            host = str(requestor.address)
        except Exception:
            calling, host = "", ""
        name = f"{time.time_ns():020d}_{secrets.token_hex(4)}"
        try:
            tmp = os.path.join(self.incoming, name + ".part")
            with open(tmp, "wb") as fh:
                fh.write(raw)
            _atomic_write_json(os.path.join(self.incoming, name + ".json"),
                               {"calling_ae": calling, "host": host, "received": _now_iso()})
            os.replace(tmp, os.path.join(self.incoming, name + ".dcm"))
        except OSError as exc:
            self.manager.log(self, f"Could not spool received instance: {exc}", "err")
            return 0xA700   # Out of resources — the sender will retry
        self.stats.received += 1
        self.stats.last_received = _now_iso()
        self._wake_worker.set()
        return 0x0000

    # ── process ────────────────────────────────────────────────────────────
    def queue_sizes(self) -> dict:
        def count(d, ext=".dcm"):
            n = 0
            for _root, _dirs, files in os.walk(d):
                n += sum(1 for f in files if f.endswith(ext))
            return n
        return {"incoming": count(self.incoming), "outgoing": count(self.outgoing),
                "quarantine": count(self.quarantine)}

    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                names = sorted(f for f in os.listdir(self.incoming) if f.endswith(".dcm"))
            except OSError:
                names = []
            for f in names:
                if self._stop.is_set():
                    return
                path = os.path.join(self.incoming, f)
                meta_path = path[:-4] + ".json"
                meta = _read_json(meta_path, {}) or {}
                try:
                    self.process_file(path, meta)
                except Exception as exc:  # last-resort safety net
                    logger.exception("relay processing failed")
                    self._to_quarantine(path, meta, "error", f"{type(exc).__name__}: {exc}")
                for p in (path, meta_path):
                    try:
                        os.unlink(p)
                    except FileNotFoundError:
                        pass
                    except OSError:
                        logger.warning("could not remove %s", p)
            self._wake_worker.wait(2.0)
            self._wake_worker.clear()

    def _deidentifier(self):
        from dicom.deid.profile import DeidOptions, Deidentifier
        c = self.cfg
        key = json.dumps({k: c.get(k) for k in ("retain", "dates", "date_shift_max_days",
                                                 "keep_descriptions", "keep_tags",
                                                 "remove_tags", "filter")}, sort_keys=True)
        if self._deid is None or self._deid_key != key:
            r = c.get("retain") or {}
            opts = DeidOptions(
                safe_private=bool(r.get("safe_private")),
                uids=bool(r.get("uids")),
                device_identity=bool(r.get("device_identity")),
                institution_identity=bool(r.get("institution_identity")),
                patient_characteristics=bool(r.get("patient_characteristics")),
                dates=c.get("dates", "remove"),
                date_shift_max_days=int(c.get("date_shift_max_days", 365)),
                keep_descriptions=bool(c.get("keep_descriptions")),
                clean_structured_content=(c.get("filter") or {}).get("sr") == "clean",
                keep_tags=[t for t in (_parse_tag(x) for x in c.get("keep_tags") or []) if t],
                remove_tags=[t for t in (_parse_tag(x) for x in c.get("remove_tags") or []) if t],
            )
            self._deid = Deidentifier(opts, self.manager.store.secret(self.id))
            self._deid_key = key
        return self._deid

    def process_file(self, path: str, meta: dict, *, force_pixels: bool = False) -> str:
        """Run one instance through the pipeline. Returns the outcome."""
        import pydicom
        from dicom import save_dataset
        from dicom.deid import pixels as px
        from dicom.deid.conditions import ConditionTimeout, parse_condition
        from dicom.deid.profile import hmac_hex, date_shift_days
        from dicom.deid.store import UnknownPatient

        c = self.cfg
        try:
            ds = pydicom.dcmread(path)
        except Exception as exc:
            return self._to_quarantine(path, meta, "error", f"not a readable DICOM file: {exc}")

        sop = str(getattr(ds, "SOPClassUID", "") or "")
        modality = str(getattr(ds, "Modality", "") or "").upper()
        flt = c.get("filter") or {}

        # 1. Filter
        reason = None
        if flt.get("modalities") and modality not in flt["modalities"]:
            reason = f"modality {modality or '?'} is not selected for this project"
        elif any(sop.startswith(p) for p in _DROP_SOP_PREFIXES):
            reason = "encapsulated document / raw data cannot be de-identified"
        elif sop.startswith(_SR_SOP_PREFIX) and flt.get("sr") == "drop":
            reason = "structured reports are not forwarded by this project"
        elif flt.get("condition"):
            try:
                if not parse_condition(flt["condition"]).matches(ds):
                    reason = "does not match the project's filter condition"
            except Exception as exc:
                return self._to_quarantine(path, meta, "error", f"filter condition: {exc}")
        if reason:
            self.stats.dropped += 1
            self.manager.log(self, f"Skipped {modality or '?'} instance: {reason}", "debug")
            return "dropped"

        # 2. Destination
        dest = self.manager.resolve_destination(c, meta.get("calling_ae", ""))
        if dest is None:
            who = meta.get("calling_ae") or "?"
            return self._to_quarantine(
                path, meta, "destination",
                f"no AE preset matches the sending AE title '{who}' — add it under "
                f"Settings → Remote AEs or choose a fixed destination", ds=ds)

        # 3. Pseudonym
        orig_pid = str(getattr(ds, "PatientID", "") or "").strip()
        orig_name = str(getattr(ds, "PatientName", "") or "").strip()
        orig_dob = str(getattr(ds, "PatientBirthDate", "") or "").strip()
        orig_study = str(getattr(ds, "StudyInstanceUID", "") or "").strip()
        orig_acc = str(getattr(ds, "AccessionNumber", "") or "").strip()
        orig_date = str(getattr(ds, "StudyDate", "") or "").strip()
        orig_desc = str(getattr(ds, "StudyDescription", "") or "").strip()
        secret = self.manager.store.secret(self.id)
        ps = c.get("pseudonym") or {}
        pseudonymize = c.get("mode") == "pseudonymize"
        if pseudonymize:
            try:
                pseudo_id, new = self.manager.store.get_or_assign(
                    self.id, orig_pid, name=orig_name, birth_date=orig_dob,
                    prefix=ps.get("prefix", ""), digits=int(ps.get("digits", 4)),
                    auto_assign=ps.get("unknown_patient", "assign") == "assign")
            except UnknownPatient as exc:
                return self._to_quarantine(path, meta, "patient", str(exc), ds=ds)
            if new:
                self.manager.log(self, f"New study number {pseudo_id} assigned", "ok")
        else:
            scope_key = orig_study if ps.get("anonymize_scope") == "study" else orig_pid
            pseudo_id = (str(ps.get("prefix") or "ANON-")
                         + hmac_hex(secret, "pid:" + scope_key)[:10].upper())[:64]

        # 4. Pixels (before the header is stripped: rules match on it)
        extra_methods = []
        if (c.get("pixel") or {}).get("enabled", True) and "PixelData" in ds:
            try:
                sig = px.find_signature(ds, self.manager.site_signatures(), use_builtin=False)
            except ConditionTimeout as exc:
                return self._to_quarantine(path, meta, "pixel_error", str(exc), ds=ds)
            if sig:
                try:
                    px.apply_blackout(ds, sig.regions)
                    extra_methods.append("clean_pixel")
                    self.manager.log(self, f"Blacked out {len(sig.regions)} region(s) "
                                           f"({sig.name})", "debug")
                except px.PixelCleanError as exc:
                    return self._to_quarantine(path, meta, "pixel_error",
                                               f"rule '{sig.name}' matched but {exc}", ds=ds)
            else:
                risk = px.assess_risk(ds)
                if risk and not force_pixels:
                    if (c.get("pixel") or {}).get("unmatched", "quarantine") == "quarantine":
                        return self._to_quarantine(path, meta, "pixel", risk, ds=ds)
                    self.manager.log(self, f"Forwarded without blackout rule: {risk}", "warn")
                elif risk and force_pixels:
                    self.manager.log(self, f"Released by a user without blackout: {risk}", "warn")

        # 5. Header
        from dicom.deid.verify import collect_identifiers, mask_identifiers, verify_file
        deid = self._deidentifier()
        accession = None
        if c.get("accession") == "hash" and (orig_acc or orig_study):
            accession = hmac_hex(secret, "acc:" + (orig_acc or orig_study))[:16].upper()
        shift = 0
        if c.get("dates") == "shift":
            shift = date_shift_days(secret, orig_pid or orig_study,
                                    int(c.get("date_shift_max_days", 365)))
        t = c.get("trial") or {}
        set_values = {}
        if t.get("protocol_id"):
            set_values = {
                "ClinicalTrialSponsorName": t.get("sponsor") or t.get("protocol_id"),
                "ClinicalTrialProtocolID": t.get("protocol_id"),
                "ClinicalTrialProtocolName": t.get("protocol_name") or "",
                "ClinicalTrialSiteID": t.get("site_id") or "",
                "ClinicalTrialSiteName": t.get("site_name") or "",
                "ClinicalTrialSubjectID": pseudo_id,
            }
        # What must be gone afterwards, except what the project keeps on purpose.
        ids = collect_identifiers(
            ds, keep=deid.opts.keep_tags, uids=not deid.opts.uids,
            replacements=[pseudo_id, accession or "", *set_values.values()])
        deid.apply(ds, patient_id=pseudo_id, patient_name=pseudo_id, accession=accession,
                   shift_days=shift, extra_methods=extra_methods, set_values=set_values)

        masked = mask_identifiers(ds, ids)
        if masked:
            self.manager.log(self, "The original patient was still mentioned in "
                                   f"{', '.join(masked)} — replaced by ***", "warn")

        # 6. Write, read back and check, then hand over to the exporter
        new_study = str(getattr(ds, "StudyInstanceUID", "") or "")
        new_sop = str(getattr(ds, "SOPInstanceUID", "") or "") or secrets.token_hex(8)
        dest_dir = self._dest_dir(dest)
        final = os.path.join(dest_dir, re.sub(r"[^0-9.]", "_", new_sop)[:120] + ".dcm")
        tmp = final + ".part"
        save_dataset(ds, tmp)
        try:
            leaks = verify_file(tmp, ids)
        except Exception as exc:
            os.unlink(tmp)
            return self._to_quarantine(path, meta, "error",
                                       f"the result could not be read back: {exc}")
        if leaks:
            os.unlink(tmp)
            return self._to_quarantine(path, meta, "leak",
                                       "still present in " + ", ".join(leaks))
        os.replace(tmp, final)
        _atomic_write_json(final[:-4] + ".json", {"study": new_study})

        # Original identifiers are only kept when the project is meant to be
        # reversible (pseudonymisation); anonymisation keeps no link at all.
        original = None
        if pseudonymize:
            original = {"study_uid": orig_study, "patient_id": orig_pid, "accession": orig_acc,
                        "study_date": orig_date, "study_description": orig_desc}
        is_new = self.manager.store.record_study(
            self.id, new_study, pseudo_patient_id=pseudo_id,
            pseudo_accession=accession or "", modality=modality, original=original, received=1)
        if is_new:
            detail = {"pipeline": c.get("name"), "pipeline_id": self.id,
                      "mode": c.get("mode"), "pseudo_patient_id": pseudo_id,
                      "pseudo_study_uid": new_study, "calling_ae": meta.get("calling_ae", ""),
                      "host": meta.get("host", "")}
            if pseudonymize:
                detail["patient_ids"] = [orig_pid] if orig_pid else []
            self.manager.audit("relay.study.received", detail)
            self.manager.log(self, f"New study for {pseudo_id} from "
                                   f"{meta.get('calling_ae') or '?'}", "ok")
        self.stats.processed += 1
        self._wake_export.set()
        return "queued"

    def _dest_dir(self, dest: dict) -> str:
        import hashlib
        key = hashlib.sha1(dest["name"].encode("utf-8")).hexdigest()[:12]
        d = os.path.join(self.outgoing, key)
        os.makedirs(d, exist_ok=True)
        info = os.path.join(d, "_destination.json")
        if not os.path.exists(info):
            _atomic_write_json(info, {"preset": dest["name"]})
        return d

    # ── quarantine ─────────────────────────────────────────────────────────
    def _to_quarantine(self, path: str, meta: dict, stage: str, reason: str, ds=None) -> str:
        qid = f"{time.time_ns():020d}_{secrets.token_hex(4)}"
        dst = os.path.join(self.quarantine, qid + ".dcm")
        info = {"id": qid, "stage": stage, "reason": reason, "quarantined": _now_iso(),
                "calling_ae": meta.get("calling_ae", ""), "host": meta.get("host", ""),
                "received": meta.get("received", "")}
        if ds is not None:
            from dicom.deid.pixels import suggest_condition
            for kw in ("Modality", "Manufacturer", "ManufacturerModelName", "Rows",
                       "Columns", "SOPClassUID", "SeriesDescription", "ImageType",
                       "BurnedInAnnotation"):
                v = getattr(ds, kw, "")
                info[kw] = "\\".join(map(str, v)) if type(v).__name__ == "MultiValue" else str(v or "")
            if stage in ("pixel", "pixel_error"):
                try:
                    info["suggested_condition"] = suggest_condition(ds)
                except Exception:
                    pass
        try:
            shutil.copyfile(path, dst)
            _atomic_write_json(dst[:-4] + ".json", info)
        except OSError as exc:
            self.manager.log(self, f"Could not quarantine instance: {exc}", "err")
            return "error"
        self.stats.add_quarantined(stage)
        self.stats.last_error = reason
        self.stats.last_error_at = _now_iso()
        self.manager.log(self, f"Quarantined ({QUARANTINE_STAGES.get(stage, stage)}): {reason}",
                         "warn")
        return "quarantined"

    def list_quarantine(self) -> list[dict]:
        out = []
        try:
            names = sorted((f for f in os.listdir(self.quarantine) if f.endswith(".json")),
                           reverse=True)
        except OSError:
            return out
        for f in names:
            info = _read_json(os.path.join(self.quarantine, f))
            if info and os.path.exists(os.path.join(self.quarantine, f[:-5] + ".dcm")):
                info["pipeline_id"] = self.id
                out.append(info)
        return out

    def quarantine_path(self, qid: str) -> str | None:
        if not re.fullmatch(r"[0-9]{20}_[0-9a-f]{8}", qid or ""):
            return None
        p = os.path.join(self.quarantine, qid + ".dcm")
        return p if os.path.exists(p) else None

    def release(self, qid: str, force_pixels: bool = False) -> str:
        """Re-run a quarantined instance through the pipeline (current rules)."""
        path = self.quarantine_path(qid)
        if not path:
            raise FileNotFoundError(qid)
        info = _read_json(path[:-4] + ".json", {}) or {}
        meta = {k: info.get(k, "") for k in ("calling_ae", "host", "received")}
        if info.get("stage") == "send":
            # Already de-identified: put it back in the outbox as it is.
            dest_dir = self._dest_dir({"name": info.get("destination", "")})
            target = os.path.join(dest_dir, info.get("file") or (qid + ".dcm"))
            shutil.move(path, target)
            _atomic_write_json(target[:-4] + ".json", {"study": info.get("study", "")})
            os.unlink(path[:-4] + ".json")
            self._attempts.pop(target, None)
            self._wake_export.set()
            return "queued"
        # Move aside first so a new quarantine entry gets a new id.
        work = path + ".release"
        os.replace(path, work)
        try:
            outcome = self.process_file(work, meta, force_pixels=force_pixels)
        except Exception as exc:
            logger.exception("release failed")
            outcome = self._to_quarantine(work, meta, "error", f"{type(exc).__name__}: {exc}")
        finally:
            for p in (work, path[:-4] + ".json"):
                try:
                    os.unlink(p)
                except OSError:
                    pass
        return outcome

    def quarantined_patient(self, qid: str) -> dict | None:
        """Original Patient ID / name of a quarantined instance (for registering)."""
        path = self.quarantine_path(qid)
        if not path:
            return None
        import pydicom
        try:
            ds = pydicom.dcmread(path, stop_before_pixels=True,
                                 specific_tags=["PatientID", "PatientName", "PatientBirthDate"])
        except Exception:
            return None
        return {"patient_id": str(getattr(ds, "PatientID", "") or "").strip(),
                "patient_name": str(getattr(ds, "PatientName", "") or "").strip(),
                "birth_date": str(getattr(ds, "PatientBirthDate", "") or "").strip()}

    def delete_quarantined(self, qid: str) -> bool:
        path = self.quarantine_path(qid)
        if not path:
            return False
        for p in (path, path[:-4] + ".json"):
            try:
                os.unlink(p)
            except OSError:
                pass
        return True

    def purge_quarantine(self, older_than_days: int) -> int:
        cutoff = time.time() - older_than_days * 86400
        n = 0
        for info in self.list_quarantine():
            p = self.quarantine_path(info["id"])
            try:
                if p and os.path.getmtime(p) < cutoff:
                    self.delete_quarantined(info["id"])
                    n += 1
            except OSError:
                pass
        return n

    # ── export ─────────────────────────────────────────────────────────────
    def _exporter(self) -> None:
        while not self._stop.is_set():
            if time.time() >= self._backoff_until:
                try:
                    self._export_once()
                except Exception as exc:
                    logger.exception("relay export failed")
                    self._fail_backoff(str(exc))
            self._wake_export.wait(2.0)
            self._wake_export.clear()

    def _fail_backoff(self, msg: str) -> None:
        self._backoff = min(300.0, max(5.0, self._backoff * 2))
        self._backoff_until = time.time() + self._backoff
        self.stats.send_errors += 1
        self.stats.send_failures_in_a_row += 1
        self.stats.last_send_error = msg
        self.stats.last_error = msg
        self.stats.last_error_at = _now_iso()
        self.manager.log(self, f"{msg} — retrying in {int(self._backoff)} s", "err")

    def _export_once(self) -> None:
        from dicom.operations import c_store
        try:
            dirs = [os.path.join(self.outgoing, d) for d in os.listdir(self.outgoing)]
        except OSError:
            return
        for d in dirs:
            if self._stop.is_set():
                return
            if not os.path.isdir(d):
                continue
            files = sorted(f for f in os.listdir(d) if f.endswith(".dcm"))[:_SEND_BATCH]
            if not files:
                continue
            info = _read_json(os.path.join(d, "_destination.json"), {}) or {}
            preset = self.manager.find_preset(info.get("preset", ""))
            if preset is None:
                self._fail_backoff(f"Destination preset '{info.get('preset')}' no longer exists")
                return
            paths = [os.path.join(d, f) for f in files]
            results: dict[str, tuple[bool, str]] = {}

            def on_result(path, ok, detail):
                results[path] = (ok, detail)

            calling = self.cfg.get("calling_ae") or self.cfg["ae_title"]
            ok, msg = c_store(calling, preset["host"], int(preset["port"]), preset["ae_title"],
                              paths, tls=self.manager.tls(), file_result=on_result)
            if not ok and not results:
                self._fail_backoff(f"Could not connect to {preset['ae_title']}@"
                                   f"{preset['host']}:{preset['port']}: {msg}")
                return
            sent_per_study: dict[str, int] = {}
            failed_now = 0
            for p in paths:
                res = results.get(p)
                if res is None:
                    failed_now += 1      # association dropped before this file
                    continue
                if res[0]:
                    side = _read_json(p[:-4] + ".json", {}) or {}
                    study = side.get("study", "")
                    sent_per_study[study] = sent_per_study.get(study, 0) + 1
                    for x in (p, p[:-4] + ".json"):
                        try:
                            os.unlink(x)
                        except OSError:
                            pass
                    self._attempts.pop(p, None)
                else:
                    failed_now += 1
                    n = self._attempts.get(p, 0) + 1
                    self._attempts[p] = n
                    if n >= _MAX_SEND_ATTEMPTS:
                        self._quarantine_sent_failure(p, preset, res[1])
            for study, n in sent_per_study.items():
                if study:
                    self.manager.store.count_sent(self.id, study, n)
            total = sum(sent_per_study.values())
            if total:
                self.stats.sent += total
                self.stats.last_sent = _now_iso()
                self.manager.log(self, f"Sent {total} instance(s) to {preset['ae_title']}", "ok")
            if failed_now:
                self._fail_backoff(f"{failed_now} instance(s) not accepted by "
                                   f"{preset['ae_title']}")
                return
            self._backoff = 0.0
            self.stats.send_failures_in_a_row = 0
            if len(files) == _SEND_BATCH:
                self._wake_export.set()

    def _quarantine_sent_failure(self, path: str, preset: dict, detail: str) -> None:
        qid = f"{time.time_ns():020d}_{secrets.token_hex(4)}"
        side = _read_json(path[:-4] + ".json", {}) or {}
        dst = os.path.join(self.quarantine, qid + ".dcm")
        info = {"id": qid, "stage": "send", "quarantined": _now_iso(),
                "reason": f"{preset['ae_title']} refused the object {_MAX_SEND_ATTEMPTS} times: "
                          f"{detail}",
                "destination": preset.get("name", ""), "file": os.path.basename(path),
                "study": side.get("study", ""), "deidentified": True}
        try:
            import pydicom
            h = pydicom.dcmread(path, stop_before_pixels=True)
            for kw in ("Modality", "Manufacturer", "ManufacturerModelName", "SOPClassUID"):
                info[kw] = str(getattr(h, kw, "") or "")
        except Exception:
            pass
        try:
            shutil.move(path, dst)
            _atomic_write_json(dst[:-4] + ".json", info)
            os.unlink(path[:-4] + ".json")
        except OSError:
            pass
        self._attempts.pop(path, None)
        self.stats.add_quarantined("send")
        self.manager.log(self, f"Quarantined after repeated refusal: {detail}", "err")

    def status(self) -> dict:
        return {"id": self.id, "listening": self.listening, "listen_error": self.listen_error,
                "stats": self.stats.to_dict(), "queues": self.queue_sizes(),
                "retry_in": max(0, int(self._backoff_until - time.time()))}


# ── Manager ──────────────────────────────────────────────────────────────────

class RelayManager:
    """Owns all pipelines; reconciles running listeners with the saved config."""

    def __init__(self):
        self._lock = threading.RLock()
        self.base_dir: str | None = None
        self.pipelines: dict[str, RelayPipeline] = {}
        self.store = None
        self._get_config: Callable[[], dict] = lambda: {}
        self._log_fn: Optional[Callable] = None
        self._audit_fn: Optional[Callable] = None
        self._site_sigs = None
        self._site_sigs_mtime = None
        self._purger: threading.Thread | None = None
        self._purge_stop = threading.Event()

    # ── setup ──────────────────────────────────────────────────────────────
    def configure(self, base_dir: str, get_config: Callable[[], dict],
                  log_fn: Optional[Callable] = None,
                  audit_fn: Optional[Callable] = None) -> None:
        """(Re)bind to a data directory and start the enabled pipelines."""
        from dicom.deid.store import KeyStore
        with self._lock:
            if self.base_dir and os.path.realpath(self.base_dir) != os.path.realpath(base_dir):
                self.shutdown()
            self._get_config = get_config
            self._log_fn = log_fn
            self._audit_fn = audit_fn
            if self.base_dir is None:
                self.base_dir = base_dir
                os.makedirs(base_dir, exist_ok=True)
                self.store = KeyStore(os.path.join(base_dir, "keystore.sqlite"))
                self._ensure_rules_file()
            self.apply()
            if self._purger is None:
                self._purge_stop.clear()
                self._purger = threading.Thread(target=self._purge_loop, daemon=True,
                                                name="relay-purge")
                self._purger.start()

    def shutdown(self) -> None:
        with self._lock:
            for p in list(self.pipelines.values()):
                p.stop()
            self.pipelines.clear()
            self._purge_stop.set()
            self._purger = None
            if self.store:
                self.store.close()
            self.store = None
            self.base_dir = None
            self._site_sigs = None
            self._site_sigs_mtime = None

    # ── config files ───────────────────────────────────────────────────────
    @property
    def _pipelines_path(self) -> str:
        return os.path.join(self.base_dir, "pipelines.json")

    @property
    def _rules_path(self) -> str:
        return os.path.join(self.base_dir, "pixel_rules.script")

    @property
    def _settings_path(self) -> str:
        return os.path.join(self.base_dir, "settings.json")

    def load_pipelines(self) -> list[dict]:
        data = _read_json(self._pipelines_path, []) if self.base_dir else []
        return [normalise_pipeline(p) for p in data if isinstance(p, dict) and p.get("id")]

    def save_pipelines(self, pipelines: list[dict]) -> None:
        _atomic_write_json(self._pipelines_path, pipelines)

    def settings(self) -> dict:
        s = _read_json(self._settings_path, {}) if self.base_dir else {}
        return {"quarantine_retention_days": int((s or {}).get("quarantine_retention_days", 14))}

    def save_settings(self, s: dict) -> None:
        """Merge *s* into settings.json (keeps internal markers)."""
        current = _read_json(self._settings_path, {}) or {}
        current.update(s)
        _atomic_write_json(self._settings_path, current)

    def reserved_ports(self) -> dict:
        cfg = self._get_config() or {}
        return {
            "DICOM Receiver (local AE)": (cfg.get("local_ae") or {}).get("port"),
            "web interface": (cfg.get("web") or {}).get("port"),
            "HL7 listener": (cfg.get("hl7") or {}).get("listen_port"),
        }

    def upsert(self, p: dict) -> dict:
        with self._lock:
            pipelines = self.load_pipelines()
            p = normalise_pipeline(p)
            if not p.get("id"):
                p["id"] = "p" + secrets.token_hex(5)
            err = validate_pipeline(p, pipelines, self.reserved_ports())
            if err:
                raise ValueError(err)
            replaced = False
            for i, existing in enumerate(pipelines):
                if existing["id"] == p["id"]:
                    pipelines[i] = p
                    replaced = True
            if not replaced:
                pipelines.append(p)
            self.save_pipelines(pipelines)
            self.store.secret(p["id"])     # create the secret up front
            self.apply()
            return p

    def delete(self, pipeline_id: str) -> bool:
        with self._lock:
            pipelines = self.load_pipelines()
            keep = [p for p in pipelines if p["id"] != pipeline_id]
            if len(keep) == len(pipelines):
                return False
            self.save_pipelines(keep)
            self.apply()
            return True

    def apply(self) -> None:
        """Start/stop/restart pipeline runtimes to match pipelines.json."""
        with self._lock:
            wanted = {p["id"]: p for p in self.load_pipelines()}
            for pid in list(self.pipelines):
                running = self.pipelines[pid]
                if pid not in wanted or running.cfg != wanted[pid]:
                    running.stop()
                    del self.pipelines[pid]
            for pid, cfg in wanted.items():
                if pid not in self.pipelines:
                    rp = RelayPipeline(self, cfg)
                    self.pipelines[pid] = rp
                    rp.start()

    # ── helpers used by pipelines ──────────────────────────────────────────
    def log(self, pipeline: RelayPipeline | None, message: str, level: str = "info") -> None:
        name = pipeline.cfg.get("name") if pipeline else "relay"
        text = f"[{name}] {message}"
        if self._log_fn:
            try:
                self._log_fn(text, level)
                return
            except Exception:
                pass
        logger.info(text)

    def audit(self, event: str, detail: dict) -> None:
        if self._audit_fn:
            try:
                self._audit_fn(event, detail)
            except Exception:
                logger.debug("relay audit failed", exc_info=True)

    def tls(self) -> dict | None:
        tls = (self._get_config() or {}).get("dicom_tls") or {}
        return tls if tls.get("enabled") else None

    def find_preset(self, name: str) -> dict | None:
        for ae in (self._get_config() or {}).get("remote_aes", []) or []:
            if ae.get("name") == name and ae.get("host") and ae.get("port") and ae.get("ae_title"):
                return ae
        return None

    def resolve_destination(self, cfg: dict, calling_ae: str) -> dict | None:
        dest = cfg.get("destination") or {}
        if dest.get("mode") == "preset":
            preset = self.find_preset(dest.get("preset", ""))
            return {"name": preset["name"]} if preset else None
        calling = (calling_ae or "").strip().upper()
        if not calling:
            return None
        for ae in (self._get_config() or {}).get("remote_aes", []) or []:
            if str(ae.get("ae_title", "")).strip().upper() == calling and ae.get("name") \
                    and ae.get("host") and ae.get("port"):
                return {"name": ae["name"]}
        return None

    # ── Pixel blackout rules (one file: standard CTP rules + own rules) ────
    _RULES_VERSION = 2

    def _ensure_rules_file(self) -> None:
        """Create the rules file, or fold an older site-rules file into it.

        Up to v3.7 the CTP library lived in the code and pixel_rules.script
        held only the site's own rules, checked first. Now the file holds
        everything: the site rules stay on top, the standard rules follow.
        """
        from dicom.deid.pixels import ScriptError, builtin_signatures, parse_script
        raw = _read_json(self._settings_path, {}) or {}
        if raw.get("pixel_rules_version") == self._RULES_VERSION and \
                os.path.exists(self._rules_path):
            return
        own = []
        text = self.site_rules_text()
        if text.strip():
            try:
                own = parse_script(text, source="site")
                for sig in own:
                    sig.category = sig.category or "Site"
            except ScriptError as exc:
                backup = self._rules_path + ".bak"
                shutil.copyfile(self._rules_path, backup)
                self.log(None, f"The old blackout rules file has an error ({exc}); it was "
                               f"kept as {backup} and replaced by the standard rules", "err")
                own = []
        keys = {s.key for s in own}
        rules = own + [s for s in builtin_signatures() if s.key not in keys]
        self._write_rules(rules)
        self.save_settings({"pixel_rules_version": self._RULES_VERSION})
        if own:
            self.log(None, f"Blackout rules combined into one file: {len(own)} own rule(s) "
                           f"first, then the standard rules")

    def _write_rules(self, rules: list) -> None:
        from dicom.deid.pixels import serialize_rules
        self.save_site_rules(serialize_rules(rules))

    def site_rules_text(self) -> str:
        try:
            with open(self._rules_path, "r", encoding="utf-8") as fh:
                return fh.read()
        except (FileNotFoundError, OSError):
            return ""

    @property
    def rules_path(self) -> str:
        return self._rules_path

    def save_site_rules(self, text: str) -> list:
        """Replace the rules file with *text* (validated first)."""
        from dicom.deid.pixels import parse_script
        sigs = parse_script(text, source="site")   # raises ScriptError
        d = os.path.dirname(self._rules_path)
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, self._rules_path)
        self._site_sigs = None
        return sigs

    def save_rules(self, rules: list) -> None:
        """Replace all rules (list of Signature) — the UI's save."""
        self._write_rules(rules)

    def restore_builtin(self, mode: str) -> int:
        """"missing": add standard rules that are not in the file (at the end);
        "reset": replace the whole file with the standard rules.
        Returns the number of rules added."""
        from dicom.deid.pixels import builtin_signatures
        if mode == "reset":
            self._write_rules(list(builtin_signatures()))
            return len(builtin_signatures())
        current = self.site_signatures()
        keys = {s.key for s in current}
        missing = [s for s in builtin_signatures() if s.key not in keys]
        if missing:
            self._write_rules(list(current) + missing)
        return len(missing)

    def site_signatures(self) -> list:
        """All rules from the rules file, in order (disabled ones included)."""
        from dicom.deid.pixels import ScriptError, parse_script
        try:
            mtime = os.path.getmtime(self._rules_path)
        except OSError:
            return []
        if self._site_sigs is None or self._site_sigs_mtime != mtime:
            try:
                self._site_sigs = parse_script(self.site_rules_text(), source="site")
            except ScriptError as exc:
                # Fail closed: without rules, risky images go to quarantine.
                self.log(None, f"The blackout rules file has an error ({exc}); no rules are "
                               f"applied until it is fixed", "err")
                self._site_sigs = []
            self._site_sigs_mtime = mtime
        return self._site_sigs

    def _purge_loop(self) -> None:
        while not self._purge_stop.wait(3600):
            try:
                days = self.settings()["quarantine_retention_days"]
                with self._lock:
                    pipes = list(self.pipelines.values())
                for p in pipes:
                    n = p.purge_quarantine(days)
                    if n:
                        self.log(p, f"Removed {n} quarantined instance(s) older than {days} days")
            except Exception:
                logger.debug("quarantine purge failed", exc_info=True)

    def status(self) -> dict:
        with self._lock:
            return {pid: p.status() for pid, p in self.pipelines.items()}


_MANAGER: RelayManager | None = None
_MANAGER_LOCK = threading.Lock()


def get_manager() -> RelayManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = RelayManager()
        return _MANAGER
