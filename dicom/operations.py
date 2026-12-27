"""
DICOM networking operations using pynetdicom.
Covers: C-FIND, C-STORE, C-MOVE, C-GET, DMWL, Storage Commitment, IOCM,
        and a simple SCP listener for receiving.
"""

import os
import re
import ssl
import tempfile
import threading
import logging
from datetime import datetime
from typing import Callable, Optional

from . import save_dataset
from .video import VIDEO_TRANSFER_SYNTAXES

try:
    from pynetdicom import AE, evt, debug_logger
    from pynetdicom.sop_class import (
        PatientRootQueryRetrieveInformationModelFind,
        PatientRootQueryRetrieveInformationModelMove,
        PatientRootQueryRetrieveInformationModelGet,
        StudyRootQueryRetrieveInformationModelFind,
        StudyRootQueryRetrieveInformationModelMove,
        StudyRootQueryRetrieveInformationModelGet,
        ModalityWorklistInformationFind,
        StorageCommitmentPushModel,
        Verification,
        CTImageStorage,
        MRImageStorage,
        DigitalXRayImageStorageForPresentation,
        UltrasoundImageStorage,
        SecondaryCaptureImageStorage,
        NuclearMedicineImageStorage,
        ComputedRadiographyImageStorage,
        DigitalMammographyXRayImageStorageForPresentation,
        RTStructureSetStorage,
        RTDoseStorage,
        RTPlanStorage,
        EncapsulatedPDFStorage,
    )
    from pynetdicom.status import STATUS_SUCCESS
    import pydicom
    from pydicom.dataset import Dataset
    from pydicom.uid import generate_uid
    PYNETDICOM_AVAILABLE = True
except ImportError:
    PYNETDICOM_AVAILABLE = False

logger = logging.getLogger(__name__)

# A DICOM UID is dot-separated digits (PS3.5 §9). Received UIDs are used as
# directory and file names, so anything else must never reach os.path.join —
# a sender could otherwise write outside the storage directory ("../..", "/x").
# Up to 128 characters: the standard says 64, but some devices send longer
# ones and those are still harmless as path components.
_UID_PATH_RE = re.compile(r"^[0-9]+(\.[0-9]+)*$")


def _uid_path_component(value, fallback: str) -> str:
    """Return *value* if it is a well-formed UID, otherwise *fallback*."""
    uid = str(value or "").strip().rstrip("\x00").strip()
    if uid and len(uid) <= 128 and _UID_PATH_RE.match(uid):
        return uid
    if uid:
        logger.warning("Received malformed UID %r; storing as %r", uid[:80], fallback)
    return fallback


def _path_inside(root: str, path: str) -> bool:
    """True when *path* resolves to a location inside *root*."""
    root = os.path.realpath(root)
    return os.path.realpath(path).startswith(root + os.sep)


# C-STORE failure statuses (PS3.4 B.2.3). Anything but success tells the
# sender to keep its copy, so these are returned whenever nothing was stored.
STORE_OUT_OF_RESOURCES  = 0xA700
STORE_CANNOT_UNDERSTAND = 0xC000

_store_lock = threading.Lock()


def _same_content(a: str, b: str) -> bool:
    import filecmp
    try:
        return filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def store_received(ds, path: str) -> str:
    """Save a received object at *path* and return where it ended up.

    The object only appears under its name once it is written completely. An
    object that is already there is never replaced: receiving the same one
    again changes nothing, and different content under the same UID is kept
    next to it as ``<uid>_2.dcm``, ``<uid>_3.dcm``, …
    """
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".part")
    os.close(fd)
    try:
        save_dataset(ds, tmp)
        if os.name == "posix":           # mkstemp ignores the umask
            mask = os.umask(0o077)
            os.umask(mask)
            os.chmod(tmp, 0o666 & ~mask)
        base, ext = os.path.splitext(path)
        with _store_lock:
            target, n = path, 1
            while os.path.exists(target):
                if _same_content(tmp, target):
                    os.utime(target)     # counts as received now
                    return target
                n += 1
                target = f"{base}_{n}{ext}"
            os.rename(tmp, target)
        return target
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


# All common storage SOPs for SCP listener
STORAGE_SOPS = [
    CTImageStorage,
    MRImageStorage,
    DigitalXRayImageStorageForPresentation,
    UltrasoundImageStorage,
    SecondaryCaptureImageStorage,
    NuclearMedicineImageStorage,
    ComputedRadiographyImageStorage,
    DigitalMammographyXRayImageStorageForPresentation,
    RTStructureSetStorage,
    RTDoseStorage,
    RTPlanStorage,
    EncapsulatedPDFStorage,
] if PYNETDICOM_AVAILABLE else []

# DICOM PS3.8 allows at most 128 presentation contexts per association
# request. pynetdicom raises once that many have been added, so anything we
# propose beyond the limit is silently lost — we budget for it explicitly.
MAX_REQUESTED_CONTEXTS = 128

# Storage SOP classes whose instances are normally videos or cine loops.
VIDEO_STORAGE_SOPS = [
    "1.2.840.10008.5.1.4.1.1.77.1.1.1",  # Video Endoscopic Image Storage
    "1.2.840.10008.5.1.4.1.1.77.1.2.1",  # Video Microscopic Image Storage
    "1.2.840.10008.5.1.4.1.1.77.1.4.1",  # Video Photographic Image Storage
    "1.2.840.10008.5.1.4.1.1.3.1",       # Ultrasound Multi-frame Image Storage
    "1.2.840.10008.5.1.4.1.1.6.2",       # Enhanced US Volume Storage
    "1.2.840.10008.5.1.4.1.1.7.4",       # Multi-frame True Color Secondary Capture
]


def is_encapsulated_syntax(ts_uid: str) -> bool:
    """True if the transfer syntax stores pixel data as an encapsulated stream.

    Encapsulated data (JPEG, JPEG 2000, MPEG-2/4, HEVC, RLE) is passed through
    byte-for-byte, so the sender cannot fall back to an uncompressed transfer
    syntax if the peer refuses the native one.
    """
    ts_uid = str(ts_uid or "").strip()
    if not ts_uid:
        return False
    try:
        from pydicom.uid import UID
        return bool(UID(ts_uid).is_encapsulated)
    except Exception:
        # Every encapsulated standard syntax lives under the 1.2.840.10008.1.2.4
        # (compressed) or 1.2.840.10008.1.2.5 (RLE) roots.
        return ts_uid.startswith("1.2.840.10008.1.2.4.") or ts_uid == "1.2.840.10008.1.2.5"


def check_available():
    if not PYNETDICOM_AVAILABLE:
        raise RuntimeError(
            "pynetdicom / pydicom not installed.\n"
            "Run: pip install pynetdicom pydicom"
        )


# Timeouts applied to every outgoing (SCU) association. Without these,
# pynetdicom's default dimse_timeout is None (infinite), so a peer that
# accepts the association and then hangs would block the calling thread
# forever. DIMSE is the most generous because C-MOVE/C-GET sub-operation
# responses can be slow on large studies.
ACSE_TIMEOUT    = 30   # association negotiation (seconds)
DIMSE_TIMEOUT   = 120  # per DIMSE message response (seconds)
NETWORK_TIMEOUT = 30   # TCP connect / idle socket (seconds)


def _make_ae(ae_title: str) -> "AE":
    """Create an SCU AE with sane timeouts applied."""
    ae = AE(ae_title=ae_title)
    ae.acse_timeout    = ACSE_TIMEOUT
    ae.dimse_timeout   = DIMSE_TIMEOUT
    ae.network_timeout = NETWORK_TIMEOUT
    return ae


def _tls_client_context(tls_cfg: dict) -> ssl.SSLContext:
    """Build a client-side SSLContext for an outgoing DICOM TLS association.

    Falls back to no peer verification when no CA bundle is configured,
    since many hospital DICOM TLS deployments use self-signed certs without
    a shared CA — the point is encrypting the wire, not full PKI trust.
    """
    ca_file = tls_cfg.get("ca_file") or None
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=ca_file)
    if not ca_file:
        logger.warning("DICOM TLS without a CA bundle: the connection is encrypted "
                       "but the peer's certificate is not verified")
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    if tls_cfg.get("cert_file") and tls_cfg.get("key_file"):
        ctx.load_cert_chain(tls_cfg["cert_file"], tls_cfg["key_file"])
    return ctx


def _tls_server_context(tls_cfg: dict) -> ssl.SSLContext:
    """Build a server-side SSLContext for the DICOM Storage SCP listener."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(tls_cfg["cert_file"], tls_cfg["key_file"])
    if tls_cfg.get("ca_file"):
        ctx.load_verify_locations(tls_cfg["ca_file"])
        ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def _associate(ae, host: str, port: int, ae_title: str,
               tls: Optional[dict] = None, **kwargs):
    """Establish an association, optionally over TLS (see _tls_client_context)."""
    if tls:
        kwargs["tls_args"] = (_tls_client_context(tls), host)
    return ae.associate(host, port, ae_title=ae_title, **kwargs)


def classify_connect_failure(assoc) -> tuple[str, str]:
    """Why an association was not established: ``(kind, detail)``.

    kind is "rejected" (the peer answered with a refusal; detail is its
    reason), "no_contexts" (accepted, but none of the services we asked for)
    or "unreachable" (nobody answered as a DICOM node).
    """
    answer = getattr(getattr(assoc, "acceptor", None), "primitive", None)
    if getattr(assoc, "is_rejected", False) and answer is not None:
        try:
            return "rejected", str(answer.reason_str)
        except Exception:
            return "rejected", ""
    if getattr(assoc, "rejected_contexts", None):
        return "no_contexts", ""
    return "unreachable", ""


def connect_failure_message(assoc, local_ae_title: str, remote_ae_title: str,
                            remote_host: str, remote_port: int) -> str:
    """One plain sentence on why the association failed."""
    kind, detail = classify_connect_failure(assoc)
    where = f"{remote_host}:{remote_port}"
    if kind == "rejected":
        low = detail.lower()
        if "calling" in low:
            return (f"Association rejected: '{remote_ae_title}' does not know the calling "
                    f"AE title '{local_ae_title}'. Have it added on the other system.")
        if "called" in low:
            return (f"Association rejected: {where} does not use the AE title "
                    f"'{remote_ae_title}'. Check the AE title.")
        return (f"Association rejected by '{remote_ae_title}'"
                f"{': ' + detail if detail else ''}.")
    if kind == "no_contexts":
        return (f"'{remote_ae_title}' accepted the connection but does not offer this "
                f"service to '{local_ae_title}'.")
    return (f"No connection to {where}: nothing answered as a DICOM node. "
            f"Check the host, port, firewall and whether TLS is expected.")


# C-FIND / C-MOVE / C-GET final statuses worth explaining (PS3.4 Annex C).
_STATUS_TEXT = {
    0x0122: "SOP class not supported",
    0x0124: "not authorised",
    0x0211: "unrecognised operation",
    0xA700: "out of resources",
    0xA701: "out of resources: cannot count the matches",
    0xA702: "out of resources: cannot carry out the transfers",
    0xA801: "move destination unknown",
    0xA900: "the query does not match the SOP class",
    0xFE00: "cancelled",
}


def describe_status(code: int, dataset=None) -> str:
    """"0xA700 (out of resources) — <ErrorComment from the peer>"."""
    text = f"0x{code:04X}"
    meaning = _STATUS_TEXT.get(code)
    if meaning is None and 0xC000 <= code <= 0xCFFF:
        meaning = "unable to process"
    if meaning:
        text += f" ({meaning})"
    comment = str(getattr(dataset, "ErrorComment", "") or "").strip()
    if comment:
        text += f": {comment}"
    return text


_NO_ANSWER = "no final answer: the other side stopped responding or closed the connection"


def _collect_matches(assoc, query_dataset, sop, on_response=None) -> tuple[list, str]:
    """Run a C-FIND; returns (matches, error). *error* is "" on success.

    The final status decides: a query that ended in a failure status, or
    without any final status, is not a complete answer — reporting it as
    "0 results" would send people looking in the wrong place.
    """
    results: list = []
    error = _NO_ANSWER
    for status, identifier in assoc.send_c_find(query_dataset, sop):
        code = status.Status if status and "Status" in status else None
        if on_response:
            on_response(code, identifier)
        if identifier:
            results.append(identifier)
        if code is None:
            error = _NO_ANSWER
        elif code in (0xFF00, 0xFF01):
            continue
        elif code == 0x0000 or (code & 0xF000) == 0xB000:
            error = ""
        else:
            error = describe_status(code, status)
    return results, error


class _SubOperations:
    """Tallies the sub-operations of a C-MOVE or C-GET from its responses."""

    def __init__(self):
        self.completed = self.failed = self.warning = 0
        self.final: Optional[int] = None
        self.error = _NO_ANSWER

    def add(self, status) -> Optional[int]:
        """Process one response; returns its status code (None = no answer)."""
        code = status.Status if status and "Status" in status else None
        if code is None:
            self.final, self.error = None, _NO_ANSWER
            return None
        for attr, kw in (("completed", "NumberOfCompletedSuboperations"),
                         ("failed", "NumberOfFailedSuboperations"),
                         ("warning", "NumberOfWarningSuboperations")):
            value = getattr(status, kw, None)
            if value is not None:
                setattr(self, attr, int(value))
        if code not in (0xFF00, 0xFF01):
            self.final = code
            self.error = "" if code in (0x0000, 0xB000) else describe_status(code, status)
        return code


# ---------------------------------------------------------------------------
# C-ECHO (Verification)
# ---------------------------------------------------------------------------

def c_echo(local_ae_title: str, remote_host: str, remote_port: int,
           remote_ae_title: str, tls: Optional[dict] = None) -> tuple[bool, str]:
    """Send a C-ECHO to the remote AE. Returns (success, message)."""
    check_available()
    ae = _make_ae(local_ae_title)
    ae.add_requested_context(Verification)
    assoc = _associate(ae, remote_host, remote_port, remote_ae_title, tls)
    if assoc.is_established:
        status = assoc.send_c_echo()
        assoc.release()
        if status and status.Status == 0x0000:
            return True, "C-ECHO succeeded (Status 0x0000)"
        return False, ("C-ECHO failed: " +
                       (describe_status(status.Status, status) if status else _NO_ANSWER))
    return False, connect_failure_message(assoc, local_ae_title, remote_ae_title,
                                          remote_host, remote_port)


# ---------------------------------------------------------------------------
# C-FIND
# ---------------------------------------------------------------------------

def c_find(local_ae_title: str, remote_host: str, remote_port: int,
           remote_ae_title: str, query_dataset: "Dataset",
           query_model: str = "STUDY", tls: Optional[dict] = None) -> tuple[bool, list, str]:
    """
    Perform a C-FIND.
    query_model: 'PATIENT' or 'STUDY'
    Returns (success, results_list, message)
    """
    check_available()
    ae = _make_ae(local_ae_title)

    if query_model == "PATIENT":
        sop = PatientRootQueryRetrieveInformationModelFind
    else:
        sop = StudyRootQueryRetrieveInformationModelFind

    ae.add_requested_context(sop)
    assoc = _associate(ae, remote_host, remote_port, remote_ae_title, tls)
    results = []
    if assoc.is_established:
        try:
            results, error = _collect_matches(assoc, query_dataset, sop)
        finally:
            if assoc.is_established:
                assoc.release()
        if error:
            logger.warning("C-FIND failed: %s", error)
            got = f" {len(results)} result(s) received before that." if results else ""
            return False, results, f"C-FIND failed: {error}.{got}"
        return True, results, f"C-FIND complete. {len(results)} result(s)."
    return False, [], connect_failure_message(assoc, local_ae_title, remote_ae_title,
                                              remote_host, remote_port)


# ---------------------------------------------------------------------------
# C-MOVE
# ---------------------------------------------------------------------------

def c_move(local_ae_title: str, remote_host: str, remote_port: int,
           remote_ae_title: str, query_dataset: "Dataset",
           move_destination: str, query_model: str = "STUDY",
           callback: Optional[Callable] = None,
           tls: Optional[dict] = None) -> tuple[bool, str]:
    """
    Perform a C-MOVE. move_destination is the AE title of the destination SCP.
    """
    check_available()
    ae = _make_ae(local_ae_title)

    if query_model == "PATIENT":
        sop = PatientRootQueryRetrieveInformationModelMove
    else:
        sop = StudyRootQueryRetrieveInformationModelMove

    ae.add_requested_context(sop)
    assoc = _associate(ae, remote_host, remote_port, remote_ae_title, tls)
    if assoc.is_established:
        ops = _SubOperations()
        try:
            for status, _ in assoc.send_c_move(query_dataset, move_destination, sop):
                code = ops.add(status)
                if not callback:
                    continue
                if code in (0xFF00, 0xFF01):
                    callback(f"C-MOVE pending… (completed so far: {ops.completed})")
                elif code == 0xB000:
                    callback(f"C-MOVE partial: completed={ops.completed} "
                             f"failed={ops.failed} warning={ops.warning}")
        finally:
            if assoc.is_established:
                assoc.release()
        counts = f"completed: {ops.completed}, failed: {ops.failed}, warning: {ops.warning}"
        if ops.error:
            logger.warning("C-MOVE failed: %s", ops.error)
            hint = (f" Have '{move_destination}' added as a destination on "
                    f"'{remote_ae_title}'." if ops.final == 0xA801 else "")
            return False, f"C-MOVE failed: {ops.error}. {counts}.{hint}"
        if ops.failed:
            return False, (f"C-MOVE incomplete — {counts}. "
                           f"Failed instances may be unsupported SOP classes on the destination SCP.")
        return True, f"C-MOVE done — completed: {ops.completed}, warning: {ops.warning}."
    return False, connect_failure_message(assoc, local_ae_title, remote_ae_title,
                                          remote_host, remote_port)


# ---------------------------------------------------------------------------
# C-GET (retrieve directly into this application)
# ---------------------------------------------------------------------------

def c_get(local_ae_title: str, remote_host: str, remote_port: int,
          remote_ae_title: str, query_dataset: "Dataset",
          storage_dir: str, query_model: str = "STUDY",
          callback: Optional[Callable] = None,
          tls: Optional[dict] = None) -> tuple[bool, str]:
    """
    Perform a C-GET, pulling files directly to this application.

    Unlike C-MOVE (which instructs a third-party AE to receive the files),
    C-GET delivers all SOP instances back within the same association.
    No separate destination AE or open inbound port is required on a
    firewall — the SCU receives data on the outbound connection it opened.

    Note: C-GET is optional per the DICOM standard and is not supported
    by all PACS systems. If the remote PACS rejects it, use C-MOVE instead.

    Args:
        storage_dir: Local directory where received files are saved.
        callback:    Optional progress function called with status strings.
    """
    check_available()
    os.makedirs(storage_dir, exist_ok=True)

    if query_model == "PATIENT":
        get_sop = PatientRootQueryRetrieveInformationModelGet
    else:
        get_sop = StudyRootQueryRetrieveInformationModelGet

    ae = _make_ae(local_ae_title)
    ae.add_requested_context(get_sop)

    # Negotiate storage contexts so the SCP can push files back to us. Only
    # 128 contexts fit in an association request while the full storage list is
    # larger than that, so propose one context per SOP class (carrying several
    # transfer syntaxes) and take the SOP classes we care about first —
    # otherwise video and the other tail entries fall off the end silently.
    try:
        from pynetdicom.presentation import DEFAULT_TRANSFER_SYNTAXES
        default_ts = list(DEFAULT_TRANSFER_SYNTAXES)
    except ImportError:
        default_ts = ["1.2.840.10008.1.2.1", "1.2.840.10008.1.2"]
    # Video instances carry their bitstream verbatim, so the SCP can only hand
    # one over on a context offering its own encapsulated syntax.
    video_ts = default_ts + VIDEO_TRANSFER_SYNTAXES

    storage_sops: list[str] = [str(sop) for sop in STORAGE_SOPS]
    storage_sops += [uid for uid in VIDEO_STORAGE_SOPS if uid not in storage_sops]
    try:
        from pynetdicom.presentation import AllStoragePresentationContexts
        storage_sops += [cx.abstract_syntax for cx in AllStoragePresentationContexts
                         if cx.abstract_syntax not in storage_sops]
    except ImportError:
        pass

    # C-GET delivers the instances over this same association, which makes us
    # the Storage SCP on those contexts. That has to be negotiated explicitly
    # with SCP/SCU Role Selection (PS3.7 D.3.3.4) — without it the peer has no
    # role it may use and every sub-operation fails with "No presentation
    # context ... has been accepted by the peer ... for the SCU role".
    try:
        from pynetdicom import build_role
    except ImportError:
        build_role = None

    proposed = 1   # the C-GET context added above
    roles = []
    for uid in storage_sops:
        if proposed >= MAX_REQUESTED_CONTEXTS:
            logger.debug("C-GET: presentation context limit reached, "
                         "%s and later SOP classes not proposed", uid)
            break
        try:
            ae.add_requested_context(
                uid, video_ts if uid in VIDEO_STORAGE_SOPS else default_ts)
            proposed += 1
        except Exception:
            continue
        if build_role is not None:
            # Propose both roles: the peer picks which one it wants us to take,
            # and proposing SCP alone is rejected outright by a peer that keeps
            # the default acceptor roles.
            roles.append(build_role(uid, scu_role=True, scp_role=True))

    received: list[str] = []

    def handle_store(event):
        ds = event.dataset
        ds.file_meta = event.file_meta
        sop_uid = _uid_path_component(
            getattr(ds, "SOPInstanceUID", ""),
            datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
        fname = os.path.join(storage_dir, f"{sop_uid}.dcm")
        if not _path_inside(storage_dir, fname):
            return 0xA700   # Out of resources — refuse rather than escape the dir
        try:
            fname = store_received(ds, fname)
        except Exception as exc:
            logger.exception("C-GET: could not save %s", fname)
            if callback:
                callback(f"C-GET: could not save {os.path.basename(fname)}: {exc}")
            return (STORE_OUT_OF_RESOURCES if isinstance(exc, OSError)
                    else STORE_CANNOT_UNDERSTAND)
        received.append(fname)
        if callback:
            callback(f"C-GET received: {os.path.basename(fname)}")
        return 0x0000

    assoc = _associate(ae, remote_host, remote_port, remote_ae_title, tls,
                       evt_handlers=[(evt.EVT_C_STORE, handle_store)],
                       ext_neg=roles or None)
    if not assoc.is_established:
        return False, connect_failure_message(assoc, local_ae_title, remote_ae_title,
                                              remote_host, remote_port)

    ops = _SubOperations()
    try:
        for status, _ in assoc.send_c_get(query_dataset, get_sop):
            code = ops.add(status)
            if not callback:
                continue
            if code in (0xFF00, 0xFF01):
                callback(f"C-GET pending… (received so far: {len(received)})")
            elif code == 0xB000:
                callback(f"C-GET partial: completed={ops.completed} "
                         f"failed={ops.failed} warning={ops.warning}")
    finally:
        if assoc.is_established:
            assoc.release()
    where = f" Files saved to: {storage_dir}" if received else ""
    if ops.error:
        logger.warning("C-GET failed: %s", ops.error)
        return False, f"C-GET failed: {ops.error}. Received: {len(received)}.{where}"
    if ops.failed:
        return False, (f"C-GET incomplete — received: {len(received)}, "
                       f"failed: {ops.failed}, warning: {ops.warning}.{where}")
    return True, (f"C-GET done — {len(received)} file(s) received. "
                  f"Saved to: {storage_dir}")


# ---------------------------------------------------------------------------
# C-STORE (send a DICOM file)
# ---------------------------------------------------------------------------

def c_store(local_ae_title: str, remote_host: str, remote_port: int,
            remote_ae_title: str, dicom_paths: list[str],
            callback: Optional[Callable] = None,
            tls: Optional[dict] = None,
            file_result: Optional[Callable] = None) -> tuple[bool, str]:
    """
    Send one or more DICOM files via C-STORE.

    *file_result*, when given, is called as ``file_result(path, ok, detail)``
    for every file that was attempted (not when the association fails).

    Presentation contexts are negotiated dynamically from the files so that
    non-standard SOP classes (e.g. Multi-frame True Color Secondary Capture,
    Video Photographic Image Storage) and compressed transfer syntaxes
    (JPEG Baseline, MPEG-4/H.264, HEVC, …) are accepted by the peer.
    """
    check_available()
    ae = _make_ae(local_ae_title)

    EXPLICIT_LE = "1.2.840.10008.1.2.1"

    # Work out the contexts to propose before touching the AE. Only 128 fit in
    # an association request, so the SOP class / transfer syntax pairs read
    # from the files being sent get the budget first — they are the ones that
    # actually have to be accepted — and the generic storage SOPs fill up
    # whatever is left.
    file_contexts: list[tuple[str, str]] = []
    seen: set = set()
    for path in dicom_paths:
        try:
            ds = pydicom.dcmread(path, stop_before_pixels=True)
        except Exception as exc:
            logger.warning("Could not read '%s' for context negotiation: %s", path, exc)
            continue
        sop_class = str(getattr(ds, "SOPClassUID", "")).strip()
        if not sop_class:
            continue
        fm = getattr(ds, "file_meta", None)
        ts = str(getattr(fm, "TransferSyntaxUID", "") or EXPLICIT_LE).strip() or EXPLICIT_LE
        # The file's own transfer syntax always goes first: an encapsulated
        # object (MPEG-4/H.264 video, JPEG, …) travels verbatim, so if the peer
        # does not accept a context carrying that exact syntax the file cannot
        # be sent at all. Explicit VR LE is only worth proposing as a companion
        # for uncompressed data, which can be re-encoded on the fly.
        syntaxes = [ts]
        if not is_encapsulated_syntax(ts) and ts != EXPLICIT_LE:
            syntaxes.append(EXPLICIT_LE)
        for syntax in syntaxes:
            key = (sop_class, syntax)
            if key not in seen:
                seen.add(key)
                file_contexts.append(key)

    file_sop_classes = {sop for sop, _ in file_contexts}
    proposed = 0
    for sop_class, syntax in file_contexts:
        if proposed >= MAX_REQUESTED_CONTEXTS:
            break
        try:
            ae.add_requested_context(sop_class, syntax)
            proposed += 1
        except Exception as exc:
            logger.warning("Could not propose %s / %s: %s", sop_class, syntax, exc)

    # Fall back to the standard storage SOPs (default transfer syntaxes) for
    # anything not already covered — e.g. files that could not be pre-read.
    for sop in STORAGE_SOPS:
        if proposed >= MAX_REQUESTED_CONTEXTS:
            break
        if str(sop) in file_sop_classes:
            continue
        try:
            ae.add_requested_context(sop)
            proposed += 1
        except Exception:
            pass

    if proposed >= MAX_REQUESTED_CONTEXTS and len(file_contexts) > MAX_REQUESTED_CONTEXTS:
        msg = (f"{len(file_contexts)} presentation contexts needed but only "
               f"{MAX_REQUESTED_CONTEXTS} can be proposed per association; "
               f"send the files in smaller batches.")
        logger.warning(msg)
        if callback:
            callback(f"WARNING: {msg}")

    assoc = _associate(ae, remote_host, remote_port, remote_ae_title, tls)
    if not assoc.is_established:
        return False, connect_failure_message(assoc, local_ae_title, remote_ae_title,
                                              remote_host, remote_port)

    succeeded = 0
    failed = 0
    for path in dicom_paths:
        try:
            ds = pydicom.dcmread(path)
            status = assoc.send_c_store(ds)
            # 0xB000/0xB006/0xB007 are warnings: the object was stored.
            if status and (status.Status == 0x0000 or (status.Status & 0xF000) == 0xB000):
                succeeded += 1
                if callback:
                    callback(f"Stored: {os.path.basename(path)}")
                if file_result:
                    file_result(path, True, f"0x{status.Status:04X}")
            else:
                failed += 1
                if callback:
                    callback(f"FAILED: {os.path.basename(path)} status=0x{status.Status:04X}" if status else f"FAILED: {path}")
                if file_result:
                    file_result(path, False, f"status 0x{status.Status:04X}" if status
                                else "no response (timeout or aborted association)")
                if not assoc.is_established:
                    break
        except Exception as e:
            failed += 1
            detail = str(e)
            if "presentation context" in detail.lower():
                detail += (f" — '{remote_ae_title}' refused this SOP class / "
                           f"transfer syntax combination, so it has to be "
                           f"enabled on the receiving system before this file "
                           f"can be sent.")
            logger.error(f"C-STORE error for {path}: {detail}")
            if callback:
                callback(f"ERROR: {path}: {detail}")
            if file_result:
                file_result(path, False, detail)
            if not assoc.is_established:
                break

    if assoc.is_established:
        assoc.release()
    not_sent = len(dicom_paths) - succeeded - failed
    message = f"C-STORE done. Success: {succeeded}, Failed: {failed}"
    if not_sent:
        message += f", Not sent: {not_sent} (connection lost)"
    return failed == 0 and not_sent == 0, message


# ---------------------------------------------------------------------------
# DMWL (Modality Worklist)
# ---------------------------------------------------------------------------

def _describe_charset(ds: "Dataset", raw_name=None) -> str:
    """Summarise the character set of a received dataset for debug logging.

    Reports the declared SpecificCharacterSet (0008,0005), the Python codec(s)
    pydicom uses to decode it, and warns when the raw name contains non-ASCII
    bytes although no character set was declared (a common source of mojibake).
    """
    declared = ds.get("SpecificCharacterSet", None)
    if declared in (None, "", []):
        text = "SpecificCharacterSet not declared → default ISO_IR 6 (ASCII)"
        if isinstance(raw_name, (bytes, bytearray)) and any(b > 0x7F for b in raw_name):
            text += "  ⚠ non-ASCII bytes in PatientName without a declared character set"
        return text
    values = [str(declared)] if isinstance(declared, str) else [str(v) for v in declared]
    try:
        from pydicom.charset import convert_encodings
        codecs = convert_encodings(declared)
        if isinstance(codecs, str):
            codecs = [codecs]
        codec_text = ", ".join(codecs)
    except Exception as e:
        codec_text = f"unknown ({e})"
    return f"SpecificCharacterSet={values!r} → Python codec(s): {codec_text}"


def dmwl_find(local_ae_title: str, remote_host: str, remote_port: int,
              remote_ae_title: str, query_dataset: "Dataset",
              log_callback=None, tls: Optional[dict] = None) -> tuple[bool, list, str]:
    """
    Query a Modality Worklist (DMWL) via C-FIND on the MWL SOP.

    log_callback: optional callable(str) that receives verbose debug lines.
                  Pass this from the UI so the user can see exactly what
                  is sent and received — invaluable for diagnosing 0-result issues.
    """
    check_available()

    def _dbg(msg):
        logger.debug(msg)
        if log_callback:
            log_callback(msg)

    # ── Log the outgoing query dataset so we can see what we're actually sending
    _dbg(f"DMWL C-FIND  local='{local_ae_title}'  →  {remote_ae_title}@{remote_host}:{remote_port}")
    _dbg("── Outgoing query dataset ──────────────────────")
    try:
        for elem in query_dataset:
            if elem.VR == "SQ":
                _dbg(f"  {elem.keyword} (SQ):")
                for i, item in enumerate(elem.value):
                    for sub in item:
                        _dbg(f"    [{i}] {sub.keyword} = {repr(sub.value)}")
            else:
                _dbg(f"  {elem.keyword} = {repr(elem.value)}")
    except Exception as e:
        _dbg(f"  (could not iterate dataset: {e})")
    _dbg("────────────────────────────────────────────────")

    ae = _make_ae(local_ae_title)
    ae.add_requested_context(ModalityWorklistInformationFind)
    assoc = _associate(ae, remote_host, remote_port, remote_ae_title, tls)

    if not assoc.is_established:
        msg = connect_failure_message(assoc, local_ae_title, remote_ae_title,
                                      remote_host, remote_port)
        _dbg(f"ERROR: {msg}")
        return False, [], msg

    def _log_response(code, identifier):
        status_hex = f"0x{code:04X}" if code is not None else "None"
        if identifier:
            _dbg(f"  Response status={status_hex}  → got identifier with "
                 f"PatientID={getattr(identifier, 'PatientID', '?')!r}")
            # Raw PatientName as received (before charset decoding) plus the
            # declared character set, to help diagnose encoding issues.
            pname = getattr(identifier, "PatientName", None)
            raw_name = getattr(pname, "original_string", None)
            _dbg(f"    PatientName={str(pname)!r}  original_string={raw_name!r}")
            _dbg(f"    Charset: {_describe_charset(identifier, raw_name)}")
        else:
            _dbg(f"  Response status={status_hex}  → no identifier"
                 f"{'  (final/success)' if code == 0x0000 else ''}")

    results: list = []
    try:
        # Any response that carries an identifier counts as a result, whatever
        # its status: a few systems put the last item in the final response.
        results, error = _collect_matches(assoc, query_dataset,
                                          ModalityWorklistInformationFind, _log_response)
    except Exception as e:
        logger.exception("DMWL C-FIND exception")
        error = str(e) or type(e).__name__

    if assoc.is_established:
        assoc.release()
    _dbg(f"Association released.  Total results collected: {len(results)}")
    if error:
        _dbg(f"ERROR: {error}")
        got = f" {len(results)} item(s) received before that." if results else ""
        return False, results, f"DMWL query failed: {error}.{got}"
    return True, results, f"DMWL query complete. {len(results)} worklist item(s)."


# ---------------------------------------------------------------------------
# Storage Commitment (N-ACTION)
# ---------------------------------------------------------------------------

def storage_commitment_request(local_ae_title: str, remote_host: str,
                                remote_port: int, remote_ae_title: str,
                                sop_class_uid_list: list[tuple[str, str]],
                                callback: Optional[Callable] = None,
                                tls: Optional[dict] = None) -> tuple[bool, str]:
    """
    Send a Storage Commitment N-ACTION request.
    sop_class_uid_list: list of (SOPClassUID, SOPInstanceUID) tuples
    """
    check_available()

    # Build the N-ACTION dataset
    ds = Dataset()
    ds.TransactionUID = generate_uid()
    ref_sop_seq = []
    for sop_class, sop_instance in sop_class_uid_list:
        item = Dataset()
        item.ReferencedSOPClassUID = sop_class
        item.ReferencedSOPInstanceUID = sop_instance
        ref_sop_seq.append(item)
    ds.ReferencedSOPSequence = ref_sop_seq

    ae = _make_ae(local_ae_title)
    ae.add_requested_context(StorageCommitmentPushModel)

    # Handle N-EVENT-REPORT (async response)
    commit_result = {"received": False, "success": False, "details": ""}

    def handle_n_event(event):
        identifier = None
        for getter in (lambda: event.event_information,
                       lambda: event.request.EventInformation):
            try:
                identifier = getter()
                break
            except Exception:
                pass
        if identifier is None:
            identifier = Dataset()
        commit_result["received"] = True
        failed_seq = getattr(identifier, "FailedSOPSequence", None) or []
        success_seq = getattr(identifier, "ReferencedSOPSequence", None) or []
        commit_result["success"] = len(failed_seq) == 0
        commit_result["details"] = (
            f"Committed: {len(success_seq)}, Failed: {len(failed_seq)}"
        )
        if callback:
            callback(f"Storage Commitment response: {commit_result['details']}")
        return 0x0000, None

    handlers = [(evt.EVT_N_EVENT_REPORT, handle_n_event)]
    assoc = _associate(ae, remote_host, remote_port, remote_ae_title, tls,
                       evt_handlers=handlers)
    if not assoc.is_established:
        return False, connect_failure_message(assoc, local_ae_title, remote_ae_title,
                                              remote_host, remote_port)

    try:
        status, resp_ds = assoc.send_n_action(
            ds, 1, StorageCommitmentPushModel,
            "1.2.840.10008.1.3.10"  # well-known Storage Commitment UID
        )
        assoc.release()
        if status and status.Status == 0x0000:
            return True, f"N-ACTION accepted. Transaction UID: {ds.TransactionUID}"
        return False, f"N-ACTION failed: 0x{status.Status:04X}" if status else "No status"
    except Exception as e:
        assoc.release()
        return False, str(e)


# ---------------------------------------------------------------------------
# IOCM - Inventory and Object Change Management (N-ACTION / delete notification)
# ---------------------------------------------------------------------------

def iocm_send_delete_notification(local_ae_title: str, remote_host: str,
                                   remote_port: int, remote_ae_title: str,
                                   study_instance_uid: str,
                                   sop_instances: list[tuple[str, str]],
                                   tls: Optional[dict] = None) -> tuple[bool, str]:
    """
    Send an IOCM delete notification (Significant Change Reason: Deletion).
    Uses N-ACTION on the Instance Availability Notification SOP or
    directly crafts a notification dataset per PS3.4 Annex KK.
    """
    check_available()

    # IOCM uses the "Inventory" service - we use the UPS or IAN SOP for a
    # simplified notification approach here.
    # SOP Class: 1.2.840.10008.5.1.4.33 (Instance Availability Notification)
    IAN_SOP = "1.2.840.10008.5.1.4.33"

    ds = Dataset()
    ds.StudyInstanceUID = study_instance_uid
    ref_series_seq = []
    # Group all instances under one series for simplicity
    series_item = Dataset()
    series_item.SeriesInstanceUID = generate_uid()
    ref_sop_seq = []
    for sop_class, sop_instance in sop_instances:
        sop_item = Dataset()
        sop_item.ReferencedSOPClassUID = sop_class
        sop_item.ReferencedSOPInstanceUID = sop_instance
        sop_item.InstanceAvailability = "UNAVAILABLE"
        ref_sop_seq.append(sop_item)
    series_item.ReferencedSOPSequence = ref_sop_seq
    ref_series_seq.append(series_item)
    ds.ReferencedSeriesSequence = ref_series_seq

    ae = _make_ae(local_ae_title)
    ae.add_requested_context(IAN_SOP)
    assoc = _associate(ae, remote_host, remote_port, remote_ae_title, tls)
    if not assoc.is_established:
        return False, connect_failure_message(assoc, local_ae_title, remote_ae_title,
                                              remote_host, remote_port)
    try:
        status, _ = assoc.send_n_create(ds, IAN_SOP, generate_uid())
        assoc.release()
        if status and status.Status == 0x0000:
            return True, "IOCM delete notification sent successfully."
        return False, f"IOCM N-CREATE status: 0x{status.Status:04X}" if status else "No status"
    except Exception as e:
        assoc.release()
        return False, str(e)


# ---------------------------------------------------------------------------
# SCP Listener (receive C-STORE, C-ECHO)
# ---------------------------------------------------------------------------

class SCPListener:
    """A simple DICOM SCP that accepts C-STORE and C-ECHO."""

    def __init__(self, ae_title: str, port: int,
                 storage_dir: str = None,
                 log_callback: Optional[Callable] = None,
                 n_event_callback: Optional[Callable] = None,
                 tls: Optional[dict] = None,
                 allowed_calling_aes: Optional[list] = None,
                 allowed_hosts: Optional[list] = None,
                 store_handler: Optional[Callable] = None,
                 accept_storage_commitment: bool = True,
                 require_called_aet: bool = False):
        self.ae_title = ae_title
        # Optional replacement for the default "save to storage_dir" C-STORE
        # handler: called with the pynetdicom event, returns a status code.
        self.store_handler = store_handler
        self.accept_storage_commitment = accept_storage_commitment
        # Refuse senders that call us by another AE title than ours.
        self.require_called_aet = require_called_aet
        self.port = port
        self.tls = tls
        # Empty/None = accept any calling AE title / sender address.
        self.allowed_calling_aes = [a.strip() for a in (allowed_calling_aes or [])
                                    if str(a).strip()]
        self.allowed_hosts = list(allowed_hosts or [])
        self.storage_dir = storage_dir or os.path.normpath(
            os.path.join(os.path.expanduser("~"), "pacs_received")
        )
        self.log_callback = log_callback
        # Optional separate callback for Storage Commitment N-EVENT-REPORT results.
        # If None, results fall through to log_callback instead.
        self.n_event_callback = n_event_callback
        # Set temporarily by the study diagnosis, which shares this listener:
        # store_tap(event) returns a status to take an instance over from the
        # normal handler or None to leave it alone; negotiation_tap(assoc) is
        # told about every accepted association.
        self.store_tap: Optional[Callable] = None
        self.negotiation_tap: Optional[Callable] = None
        self._ae = None
        self._server = None
        self._thread = None
        self._syntaxes: list = []
        self.running = False
        os.makedirs(self.storage_dir, exist_ok=True)

    def _log(self, msg):
        logger.info(msg)
        if self.log_callback:
            self.log_callback(msg)

    def add_storage_classes(self, uids) -> None:
        """Also accept these (private) storage SOP classes from now on."""
        from pynetdicom import register_uid
        from pynetdicom.service_class import StorageServiceClass
        from pynetdicom.sop_class import uid_to_service_class

        known = {str(cx.abstract_syntax) for cx in self._ae.supported_contexts}
        for uid in uids:
            if uid in known:
                continue
            if uid_to_service_class(uid) is not StorageServiceClass:
                # Without this pynetdicom would not treat it as storage.
                register_uid(uid, "Storage_" + uid.replace(".", "_"), StorageServiceClass)
            self._ae.add_supported_context(uid, self._syntaxes)
        # The server copies its list for every new association.
        self._server.contexts = self._ae.supported_contexts

    def start(self):
        if not PYNETDICOM_AVAILABLE:
            raise RuntimeError("pynetdicom not installed")
        if self.running:
            return

        ae = AE(ae_title=self.ae_title)
        ae.add_supported_context(Verification)
        if self.allowed_calling_aes:
            # pynetdicom rejects associations from any other calling AE title.
            ae.require_calling_aet = self.allowed_calling_aes
        ae.require_called_aet = self.require_called_aet

        # Broad transfer-syntax list so we accept any encoding a sender offers:
        # uncompressed (implicit/explicit), all JPEG variants, JPEG-LS, JPEG 2000,
        # and RLE.  This prevents "Transfer Syntaxes Not Supported" rejections
        # for compressed modalities (MRI, CT with JPEG-LS, etc.).
        _TS = [
            "1.2.840.10008.1.2",        # Implicit VR Little Endian
            "1.2.840.10008.1.2.1",      # Explicit VR Little Endian
            "1.2.840.10008.1.2.2",      # Explicit VR Big Endian (retired)
            "1.2.840.10008.1.2.4.50",   # JPEG Baseline (Process 1)
            "1.2.840.10008.1.2.4.51",   # JPEG Extended (Process 2 & 4)
            "1.2.840.10008.1.2.4.57",   # JPEG Lossless (Process 14)
            "1.2.840.10008.1.2.4.70",   # JPEG Lossless SV1 (Process 14, SV1)
            "1.2.840.10008.1.2.4.80",   # JPEG-LS Lossless
            "1.2.840.10008.1.2.4.81",   # JPEG-LS Near-Lossless
            "1.2.840.10008.1.2.4.90",   # JPEG 2000 Lossless
            "1.2.840.10008.1.2.4.91",   # JPEG 2000 Lossy
            "1.2.840.10008.1.2.4.92",   # JPEG 2000 Part 2 MC Lossless
            "1.2.840.10008.1.2.4.93",   # JPEG 2000 Part 2 MC
            "1.2.840.10008.1.2.5",      # RLE Lossless
            "1.2.840.10008.1.2.1.99",   # Deflated Explicit VR Little Endian
        ] + VIDEO_TRANSFER_SYNTAXES     # MPEG-2 / MPEG-4 AVC / HEVC video
        self._syntaxes = _TS

        # DICOM allows max 128 presentation contexts per association.
        # We prioritise the SOP classes most commonly sent by PACS systems,
        # putting SR, PR, KO (Key Objects) and common image types first so
        # they are never bumped out by the 128-context limit.
        #
        # We import by UID string to avoid dependency on specific pynetdicom
        # symbol names that vary between versions.
        PRIORITY_SOPS = [
            # Structured Reports
            "1.2.840.10008.5.1.4.1.1.88.11",  # Basic Text SR
            "1.2.840.10008.5.1.4.1.1.88.22",  # Enhanced SR
            "1.2.840.10008.5.1.4.1.1.88.33",  # Comprehensive SR
            "1.2.840.10008.5.1.4.1.1.88.34",  # Comprehensive 3D SR
            "1.2.840.10008.5.1.4.1.1.88.59",  # Key Object Selection
            # Presentation States
            "1.2.840.10008.5.1.4.1.1.11.1",   # Grayscale Softcopy PS
            "1.2.840.10008.5.1.4.1.1.11.2",   # Color Softcopy PS
            "1.2.840.10008.5.1.4.1.1.11.3",   # Pseudo-Color Softcopy PS
            "1.2.840.10008.5.1.4.1.1.11.4",   # Blending Softcopy PS
            # Common image types
            "1.2.840.10008.5.1.4.1.1.2",      # CT
            "1.2.840.10008.5.1.4.1.1.4",      # MR
            "1.2.840.10008.5.1.4.1.1.1",      # Computed Radiography
            "1.2.840.10008.5.1.4.1.1.1.1",    # Digital X-Ray (presentation)
            "1.2.840.10008.5.1.4.1.1.1.2",    # Digital Mammography (presentation)
            "1.2.840.10008.5.1.4.1.1.6.1",    # Ultrasound
            "1.2.840.10008.5.1.4.1.1.7",      # Secondary Capture
            "1.2.840.10008.5.1.4.1.1.12.1",   # XA
            "1.2.840.10008.5.1.4.1.1.128",    # PET
            "1.2.840.10008.5.1.4.1.1.20",     # NM
            "1.2.840.10008.5.1.4.1.1.104.1",  # Encapsulated PDF
            # Video / cine loops — encapsulated MPEG-2, MPEG-4 AVC/H.264 or
            # HEVC. Listed here so they are registered even if a pynetdicom
            # build's AllStoragePresentationContexts is missing them.
        ] + VIDEO_STORAGE_SOPS
        for uid in PRIORITY_SOPS:
            try:
                ae.add_supported_context(uid, _TS)
            except Exception:
                pass

        # Then add all remaining known storage SOP classes up to the 128 limit
        try:
            from pynetdicom.presentation import AllStoragePresentationContexts
            for cx in AllStoragePresentationContexts:
                try:
                    ae.add_supported_context(cx.abstract_syntax, _TS)
                except Exception:
                    pass
        except ImportError:
            for sop in STORAGE_SOPS:
                try:
                    ae.add_supported_context(sop, _TS)
                except Exception:
                    pass

        # Storage Commitment N-EVENT-REPORT callback: a remote SCP opens a new
        # association back to our port to deliver the commit result.
        # We must advertise StorageCommitmentPushModel as a supported context
        # so the association negotiation succeeds.
        if self.accept_storage_commitment:
            ae.add_supported_context(StorageCommitmentPushModel)

        storage_dir = self.storage_dir
        log_fn = self._log
        commit_fn = self.n_event_callback or self._log

        def handle_store(event):
            # Success only when the object really is on disk: a sender may
            # delete its own copy after it.
            try:
                ds = event.dataset
                ds.file_meta = event.file_meta
                ts      = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                sop_uid = _uid_path_component(getattr(ds, "SOPInstanceUID", ""), ts)
                stu_uid = _uid_path_component(getattr(ds, "StudyInstanceUID", ""), "unknown_study")
                ser_uid = _uid_path_component(getattr(ds, "SeriesInstanceUID", ""), "unknown_series")
            except Exception as e:
                log_fn(f"Store error: unreadable object: {e}")
                return STORE_CANNOT_UNDERSTAND
            # Organise into Study/Series subdirectories so stacks land together.
            fname = os.path.join(storage_dir, stu_uid, ser_uid, f"{sop_uid}.dcm")
            if not _path_inside(storage_dir, fname):
                log_fn(f"Store refused: unsafe path for SOP instance {sop_uid}")
                return STORE_OUT_OF_RESOURCES
            try:
                stored = store_received(ds, fname)
            except OSError as e:
                log_fn(f"Store error: {e} — reported to the sender as failed")
                return STORE_OUT_OF_RESOURCES
            except Exception as e:
                log_fn(f"Store error: {e} — reported to the sender as failed")
                return STORE_CANNOT_UNDERSTAND
            if stored != fname:
                log_fn(f"Warning: another object with UID {sop_uid} was already here; "
                       f"both are kept")
            log_fn(f"Stored: {stored}")
            return 0x0000

        def handle_echo(event):
            log_fn(f"C-ECHO from {event.assoc.requestor.ae_title.strip()}")
            return 0x0000

        def handle_n_event_report(event):
            """Receive async Storage Commitment result from remote SCP."""
            try:
                # Access the N-EVENT-REPORT dataset. Try the modern property
                # first (pynetdicom ≥2.0), then fall back to the raw request
                # attribute for older builds.
                identifier = None
                for getter in (
                    lambda: event.event_information,
                    lambda: event.request.EventInformation,
                ):
                    try:
                        identifier = getter()
                        break
                    except Exception:
                        pass
                if identifier is None:
                    identifier = Dataset()

                failed = getattr(identifier, "FailedSOPSequence", None) or []
                success = getattr(identifier, "ReferencedSOPSequence", None) or []
                caller = getattr(
                    getattr(event, "assoc", None),
                    "requestor", type("", (), {"ae_title": b"?"})()
                ).ae_title
                if isinstance(caller, bytes):
                    caller = caller.decode(errors="replace").strip()
                else:
                    caller = str(caller).strip()

                status_word = "All committed" if not failed else f"{len(failed)} failed"
                commit_fn(
                    f"N-EVENT-REPORT from {caller}: "
                    f"committed={len(success)}, failed={len(failed)} — {status_word}"
                )
                for item in failed:
                    reason = getattr(item, "FailureReason", "unknown")
                    reason_str = (f"0x{reason:04X}" if isinstance(reason, int)
                                  else str(reason))
                    commit_fn(
                        f"  Failed UID: "
                        f"{getattr(item, 'ReferencedSOPInstanceUID', '?')} "
                        f"reason={reason_str}"
                    )
            except Exception as exc:
                commit_fn(f"N-EVENT-REPORT handler error: {exc}")
            return 0x0000, None

        def tapped_store(event):
            tap = self.store_tap
            if tap is not None:
                status = tap(event)
                if status is not None:
                    return status
            return (self.store_handler or handle_store)(event)

        def handle_accepted(event):
            tap = self.negotiation_tap
            if tap is not None:
                tap(event.assoc)

        handlers = [
            (evt.EVT_C_STORE, tapped_store),
            (evt.EVT_ACCEPTED, handle_accepted),
            (evt.EVT_C_ECHO, handle_echo),
            (evt.EVT_N_EVENT_REPORT, handle_n_event_report),
        ]

        ssl_context = _tls_server_context(self.tls) if self.tls else None

        from config.network import address_allowed, parse_host_allowlist
        from pynetdicom.transport import ThreadedAssociationServer

        networks = parse_host_allowlist(self.allowed_hosts)

        def verify_request(_request, client_address):
            host = client_address[0]
            if address_allowed(host, networks):
                return True
            self._log(f"Rejected connection from {host} (not in allowed sender hosts)")
            return False

        # Equivalent to ae.start_server(block=False), but the sender check is
        # installed before the server thread starts accepting connections.
        self._ae = ae
        try:
            self._server = ae.make_server(
                ("", self.port),
                evt_handlers=handlers,
                ssl_context=ssl_context,
                server_class=ThreadedAssociationServer,
            )
        except OSError as exc:
            from config.network import explain_listen_error
            error = OSError(explain_listen_error(self.port, exc))
            error.errno, error.winerror = exc.errno, getattr(exc, "winerror", None)
            raise error from exc
        self._server.verify_request = verify_request
        ae._servers.append(self._server)   # server.shutdown() removes it again
        threading.Thread(target=self._server.serve_forever, daemon=True,
                         name=f"SCP@{self.port}").start()
        self.running = True
        restrictions = []
        if self.allowed_calling_aes:
            restrictions.append(f"calling AEs: {', '.join(self.allowed_calling_aes)}")
        if networks:
            restrictions.append(f"hosts: {', '.join(str(n) for n in networks)}")
        suffix = f" — accepting only {'; '.join(restrictions)}" if restrictions else ""
        self._log(f"SCP listening on port {self.port} as '{self.ae_title}'{suffix}")
        if self.open_to_everyone:
            self._log("Warning: every system on the network can send to this receiver. "
                      "Set the allowed senders to restrict it.")

    @property
    def open_to_everyone(self) -> bool:
        return not self.allowed_calling_aes and not self.allowed_hosts

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server = None
        self.running = False
        self._log("SCP stopped.")


# ---------------------------------------------------------------------------
#  Alias functions for GUI compatibility
# ---------------------------------------------------------------------------

def storage_commit(local_ae, host, port, ae_title, uids, callback=None, tls=None):
    """Alias: maps to storage_commitment_request."""
    return storage_commitment_request(
        local_ae["ae_title"] if isinstance(local_ae, dict) else local_ae,
        host, port, ae_title, uids, callback=callback, tls=tls)

def iocm_notify(local_ae, host, port, ae_title, params, callback=None, tls=None):
    """Alias: maps to iocm_send_delete_notification."""
    return iocm_send_delete_notification(
        local_ae["ae_title"] if isinstance(local_ae, dict) else local_ae,
        host, port, ae_title, params, tls=tls)

def run_storage_scp(ae_title, port, save_dir,
                    on_received=None, on_log=None, running_flag=None):
    """Run a blocking Storage SCP that saves files and calls callbacks.

    This is a convenience wrapper around SCPListener for the GUI, which
    needs a blocking call with a ``running_flag`` polling loop.
    """
    import time

    check_available()

    # SCPListener already handles all SOP class registration, Verification,
    # storage-dir creation and logging.
    def _log_and_notify(msg):
        if on_log:
            on_log(msg)
        # When a "Stored:" message arrives, call on_received with the path
        if on_received and msg.startswith("Stored: "):
            path = msg[len("Stored: "):]
            on_received(path)

    listener = SCPListener(
        ae_title=ae_title,
        port=port,
        storage_dir=save_dir,
        log_callback=_log_and_notify,
    )
    listener.start()

    try:
        while running_flag is None or running_flag():
            time.sleep(0.5)
    finally:
        listener.stop()
