"""Find out why a study cannot be retrieved, exported or forwarded completely.

The diagnosis combines everything the DICOM network can tell about one study:

1. *Inventory*  — C-FIND at STUDY, SERIES and IMAGE level: what does the
   archive say it holds, object by object?
2. *Reference*  — optionally the same inventory on a second archive (for
   example the original source), to spot objects lost on the way in.
3. *Retrieve*   — C-GET, or C-MOVE to ourselves. Objects are written to disk
   exactly as received, so damage is preserved instead of repaired. Whatever
   does not arrive is then requested one object at a time, which pins the
   failure to specific objects and their status codes.
4. *Inspection* — every received object is checked for damage, wrong
   identifiers and invalid values.
5. *Target*     — optionally negotiate (without sending anything) with the
   intended receiver, to see which SOP classes / transfer syntaxes it takes.

The result is a list of findings with a stable ``code``, counts and object
UIDs; the user interface turns the codes into an explanation. No patient name
or ID ever ends up in the result.
"""

from __future__ import annotations

import logging
import os
import queue
import shutil
import tempfile
import threading
import time
from collections import Counter, defaultdict
from typing import Callable, Optional

from .operations import (
    MAX_REQUESTED_CONTEXTS,
    PYNETDICOM_AVAILABLE,
    VIDEO_STORAGE_SOPS,
    _associate,
    _make_ae,
    check_available,
    classify_connect_failure,
    is_encapsulated_syntax,
)
from .validator import SEV_ERROR as _VAL_ERROR, _valid_uid, validate_dicom
from .video import VIDEO_TRANSFER_SYNTAXES, is_video_transfer_syntax

if PYNETDICOM_AVAILABLE:
    import pydicom
    from pydicom import config as pydicom_config
    from pydicom.dataset import Dataset
    from pydicom.uid import UID
    from pynetdicom import build_role, evt
    from pynetdicom.sop_class import (
        StudyRootQueryRetrieveInformationModelFind as _FIND,
        StudyRootQueryRetrieveInformationModelGet as _GET,
        StudyRootQueryRetrieveInformationModelMove as _MOVE,
        Verification,
    )

logger = logging.getLogger(__name__)

ERROR, WARNING, INFO = "error", "warning", "info"

IMPLICIT_LE = "1.2.840.10008.1.2"
EXPLICIT_LE = "1.2.840.10008.1.2.1"
UNCOMPRESSED = (EXPLICIT_LE, IMPLICIT_LE)

# Proposed when retrieving, each in its own presentation context where the
# 128-context budget allows it, so the archive can hand over every object in
# the transfer syntax it is stored in.
RETRIEVE_SYNTAXES = [
    "1.2.840.10008.1.2.4.50",    # JPEG Baseline
    "1.2.840.10008.1.2.4.70",    # JPEG Lossless SV1
    "1.2.840.10008.1.2.4.90",    # JPEG 2000 Lossless
    "1.2.840.10008.1.2.4.91",    # JPEG 2000
    "1.2.840.10008.1.2.5",       # RLE Lossless
    "1.2.840.10008.1.2.4.80",    # JPEG-LS Lossless
    "1.2.840.10008.1.2.4.81",    # JPEG-LS Near-lossless
    "1.2.840.10008.1.2.4.51",    # JPEG Extended
    "1.2.840.10008.1.2.4.57",    # JPEG Lossless
    "1.2.840.10008.1.2.2",       # Explicit VR Big Endian
    "1.2.840.10008.1.2.1.99",    # Deflated
]

# Generous: an archive may have to fetch the study from slow storage first.
RETRIEVE_TIMEOUT = 300
SINGLE_TIMEOUT = 60

MAX_RETRIES = 500          # objects requested one by one after a bulk retrieve
SAME_FAILURE_LIMIT = 25    # identical failures in one SOP class prove the point
MAX_TIMEOUTS = 3
MAX_EXAMPLES = 20
MAX_OBJECT_ROWS = 5000
LARGE_OBJECT_BYTES = 1024 ** 3

# Statuses that are about the request itself; asking per object is pointless.
_GLOBAL_FAILURES = {0xA801, 0x0122, 0x0124, 0x0211}

# Owners of the UID roots under which private SOP classes are issued.
_VENDOR_ROOTS = (
    ("1.3.46.670589.", "Philips"),
    ("1.2.840.113543.", "Philips (ATL/HP)"),
    ("1.2.840.113619.", "GE"),
    ("1.3.12.2.1107.", "Siemens"),
    ("1.2.392.200036.9116.", "Canon/Toshiba"),
    ("1.2.752.24.", "Sectra"),
    ("1.2.124.113532.", "Agfa"),
)


class DiagnosisCancelled(Exception):
    """The user stopped the diagnosis."""


class _Stop(Exception):
    """A finding was recorded that makes any further step pointless."""


class _ConnectError(Exception):
    def __init__(self, kind: str, detail: str = "", assoc=None):
        super().__init__(detail or kind)
        self.kind, self.detail, self.assoc = kind, detail, assoc


# ── small helpers ─────────────────────────────────────────────────────────────

def _is_private(uid: str) -> bool:
    return bool(uid) and not uid.startswith("1.2.840.10008.")


def uid_name(uid: str) -> str:
    """Readable name of a SOP class or transfer syntax UID."""
    uid = str(uid or "")
    if not uid:
        return "?"
    name = UID(uid).name
    if name != uid:
        return name
    for root, vendor in _VENDOR_ROOTS:
        if uid.startswith(root):
            return f"{vendor} private ({uid})"
    return uid


def _int(value) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _text(ds, keyword: str) -> str:
    """Value of *keyword* as text; damaged elements read as empty."""
    try:
        value = ds.get(keyword, "")
    except Exception:
        return ""
    return "" if value is None else str(value).strip()


def _texts(ds, keyword: str) -> list[str]:
    try:
        value = ds.get(keyword)
    except Exception:
        return []
    if value is None or value == "":
        return []
    values = [value] if isinstance(value, str) or not hasattr(value, "__iter__") else value
    return [str(v).strip() for v in values if str(v).strip()]


def _open(ae, server: dict, tls, timeout: Optional[int] = None, **kwargs):
    """Associate, or raise _ConnectError saying *why* it did not work."""
    if timeout:
        ae.dimse_timeout = timeout
    assoc = _associate(ae, server["host"], int(server["port"]), server["ae_title"], tls, **kwargs)
    if assoc.is_established:
        return assoc
    kind, detail = classify_connect_failure(assoc)
    raise _ConnectError(kind, detail, assoc)


def _release(assoc) -> None:
    try:
        if assoc is not None and assoc.is_established:
            assoc.release()
    except Exception:
        logger.debug("Release failed", exc_info=True)


def storage_contexts(sop_classes: list[str], budget: int) -> list[tuple[str, list[str]]]:
    """Divide *budget* presentation contexts over *sop_classes*.

    A context is accepted for one transfer syntax only, so a class gets one
    context per compressed syntax when there is room, with the leftovers
    combined in a last context.
    """
    if not sop_classes:
        return []
    per_class = max(1, budget // len(sop_classes))
    out: list[tuple[str, list[str]]] = []
    for sop in sop_classes[:budget]:
        video_first = sop in VIDEO_STORAGE_SOPS
        compressed = (RETRIEVE_SYNTAXES[:5] + VIDEO_TRANSFER_SYNTAXES + RETRIEVE_SYNTAXES[5:]
                      if video_first else RETRIEVE_SYNTAXES + VIDEO_TRANSFER_SYNTAXES)
        if per_class == 1:
            out.append((sop, list(UNCOMPRESSED) + compressed))
            continue
        single = compressed[:per_class - 2] if len(compressed) > per_class - 1 else compressed
        rest = compressed[len(single):]
        out.append((sop, list(UNCOMPRESSED)))
        out.extend((sop, [ts]) for ts in single)
        if rest:
            out.append((sop, rest))
    return out


# ── inspection of one received object ─────────────────────────────────────────

# Already covered by a more specific check below.
_VALIDATOR_SKIP = {
    "PARSE_FAILED", "NO_FILE_META", "MISSING_PIXEL_DATA",
}


# UIDs are checked separately; for the rest a wrong value cannot be encoded.
_TEXT_VRS = {"AE", "AS", "CS", "DA", "DS", "DT", "IS", "LO", "LT", "PN", "SH", "ST", "TM"}


def _walk_elements(ds, issues: list, path: str = "") -> None:
    """Read every element, recording the ones that cannot be interpreted."""
    for tag in sorted(ds.keys()):
        raw = ds.get_item(tag)
        length = getattr(raw, "length", None)
        value = getattr(raw, "value", None)
        name = path + str(tag)
        if isinstance(value, bytes) and length not in (None, 0xFFFFFFFF) and len(value) < length:
            if tag != 0x7FE00010:       # judged by the pixel data checks
                issues.append(("truncated_element", name))
            continue
        try:
            elem = ds[tag]
            value = elem.value
        except Exception:
            issues.append(("bad_element", name))
            continue
        if elem.VR == "SQ":
            for item in value or []:
                _walk_elements(item, issues, name + " > ")
            continue
        if tag.is_private or tag == 0x7FE00010 or value in (None, ""):
            continue
        if elem.VR not in _TEXT_VRS:
            continue
        try:
            for part in (value if elem.VM > 1 else [value]):
                # str() gives numbers (IS, DS) back in their original notation.
                pydicom.valuerep.validate_value(elem.VR, str(part), pydicom_config.RAISE)
        except ValueError:
            # Never include the value: it may identify the patient.
            issues.append(("invalid_value", f"{name} {elem.keyword or ''} ({elem.VR})"))
        except Exception:
            pass


def _strip_padding(data: bytes) -> bytes:
    return data.rstrip(b"\x00")


def _check_encapsulated(ds, ts: str, frames: int, issues: list) -> None:
    from pydicom.encaps import generate_fragments, generate_fragmented_frames

    elem = ds["PixelData"]
    if not elem.is_undefined_length:
        issues.append(("not_encapsulated", uid_name(ts)))
        return
    try:
        data = elem.value
        # The first item is the basic offset table.
        fragments = max(0, sum(1 for _ in generate_fragments(data)) - 1)
    except Exception:
        issues.append(("broken_encapsulation", ""))
        return
    if fragments == 0:
        issues.append(("no_pixel_data", ""))
        return
    if is_video_transfer_syntax(ts):
        return              # one bitstream, not divided into frames
    if fragments < frames:
        issues.append(("missing_frames", f"{fragments}/{frames}"))
        return
    try:
        parts = [b"".join(p) for p in generate_fragmented_frames(data, number_of_frames=frames)]
    except Exception:
        issues.append(("broken_encapsulation", ""))
        return
    if len(parts) != frames:
        issues.append(("missing_frames", f"{len(parts)}/{frames}"))
        return

    bad = 0
    if ts in ("1.2.840.10008.1.2.4.90", "1.2.840.10008.1.2.4.91"):
        # Raw codestream, or (not allowed, but common) wrapped in a JP2 file.
        bad = sum(1 for p in parts
                  if not p.startswith((b"\xff\x4f\xff\x51", b"\x00\x00\x00\x0cjP")))
    elif ts.startswith("1.2.840.10008.1.2.4.") and ts[len("1.2.840.10008.1.2.4."):] in (
            "50", "51", "57", "70", "80", "81"):
        bad = sum(1 for p in parts
                  if not p.startswith(b"\xff\xd8") or not _strip_padding(p).endswith(b"\xff\xd9"))
    if bad:
        issues.append(("damaged_frames", f"{bad}/{frames}"))
        return
    _try_decode(ds, ts, frames, issues)


def _try_decode(ds, ts: str, frames: int, issues: list) -> None:
    """Decode the first and last frame, if a decoder for *ts* is installed."""
    try:
        from pydicom.pixels import get_decoder
        plugins = get_decoder(ts).available_plugins
    except Exception:
        return
    if not plugins:
        return
    plugin = "pillow" if "pillow" in plugins else plugins[0]
    failures = 0
    try:
        for index in sorted({0, frames - 1}):
            try:
                pydicom.pixels.get_decoder(ts).as_array(
                    ds, index=index, raw=True, decoding_plugin=plugin)
            except Exception:
                failures += 1
    finally:
        if failures:
            issues.append(("decode_failed", uid_name(ts)))


def _check_pixels(ds, ts: str, frames: int, issues: list) -> None:
    has_pixels = any(k in ds for k in ("PixelData", "FloatPixelData", "DoubleFloatPixelData"))
    if not has_pixels:
        if "Rows" in ds or "BitsAllocated" in ds:
            issues.append(("no_pixel_data", ""))
        return
    if "PixelData" not in ds:
        return
    rows, cols = _int(_text(ds, "Rows")), _int(_text(ds, "Columns"))
    if not rows or not cols:
        issues.append(("no_dimensions", ""))
        return
    if is_encapsulated_syntax(ts):
        _check_encapsulated(ds, ts, frames, issues)
        return
    try:
        from pydicom.pixels.utils import get_expected_length
        expected = get_expected_length(ds)
        actual = len(ds["PixelData"].value or b"")
    except Exception:
        issues.append(("pixel_description", ""))
        return
    if actual < expected:
        issues.append(("pixel_data_short", f"{actual}/{expected}"))


def inspect_file(path: str, expect: dict) -> dict:
    """Inspect one received object.

    *expect* holds what the archive announced: ``sop_uid``, ``sop_class``,
    ``series_uid`` (may be empty) and ``study_uid``. Returns the object's
    properties with ``issues`` as a list of ``(code, detail)`` pairs.
    """
    issues: list[tuple[str, str]] = []
    info = {"issues": issues, "frames": 0, "modality": "", "patient_key": None,
            "series_uid": expect.get("series_uid", ""), "sop_class": expect.get("sop_class", "")}
    try:
        ds = pydicom.dcmread(path)
        ts = str(ds.file_meta.get("TransferSyntaxUID", "") or "")
        if not ds.keys():
            raise ValueError("empty dataset")
    except Exception as exc:
        issues.append(("unreadable", type(exc).__name__))
        return info

    _walk_elements(ds, issues)

    uids = {k: _text(ds, k) for k in ("SOPInstanceUID", "SOPClassUID",
                                      "StudyInstanceUID", "SeriesInstanceUID")}
    for keyword, uid in uids.items():
        if not uid:
            issues.append(("missing_uid", keyword))
        elif not _valid_uid(uid):
            issues.append(("invalid_uid", keyword))
    for keyword, key in (("SOPInstanceUID", "sop_uid"), ("SOPClassUID", "sop_class"),
                         ("SeriesInstanceUID", "series_uid"), ("StudyInstanceUID", "study_uid")):
        if uids[keyword] and expect.get(key) and uids[keyword] != expect[key]:
            issues.append(("uid_mismatch", keyword))

    has_image = "Rows" in ds or "PixelData" in ds
    frames = max(1, _int(_text(ds, "NumberOfFrames")) or 1)
    info.update(frames=frames if has_image else 0, modality=_text(ds, "Modality"),
                series_uid=uids["SeriesInstanceUID"] or info["series_uid"],
                sop_class=uids["SOPClassUID"] or info["sop_class"],
                patient_key=hash(_text(ds, "PatientID")))
    try:
        _check_pixels(ds, ts, frames, issues)
    except Exception:
        logger.debug("Pixel check failed", exc_info=True)
        issues.append(("pixel_description", ""))

    try:
        if os.path.getsize(path) <= 256 * 1024 * 1024:
            with open(path, "rb") as fh:
                report = validate_dicom(fh.read())
            own = {code for code, _ in issues}
            for f in report["findings"]:
                if f["severity"] != _VAL_ERROR or f["code"] in _VALIDATOR_SKIP:
                    continue
                if "UID" in f["code"] or "SOP" in f["code"]:
                    if own & {"missing_uid", "invalid_uid", "uid_mismatch"}:
                        continue
                if f["code"] in ("MISSING_ROWS", "MISSING_COLUMNS") and "no_dimensions" in own:
                    continue
                issues.append(("conformance", f"{f['tag']} {f['name']}"))
    except Exception:
        logger.debug("Validator failed", exc_info=True)
    return info


# ── receiving ─────────────────────────────────────────────────────────────────

class _Sink:
    """Takes C-STORE requests, spools the raw bytes and inspects them.

    Inspection runs in its own thread so it never delays the archive, and
    every file is deleted right after it: a study can be many gigabytes.
    """

    def __init__(self, study_uid: str, inventory: dict, directory: str = ""):
        self.study_uid = study_uid
        self.inventory = inventory
        self.dir = directory or tempfile.mkdtemp(prefix="pacs_diagnose_")
        self.objects: dict[str, dict] = {}
        self.duplicates: Counter = Counter()
        self.local_errors: list[str] = []
        self.bytes = 0
        self.count_duplicates = True
        self._queue: queue.Queue = queue.Queue()
        self._seq = 0
        self._lock = threading.Lock()
        self._worker = threading.Thread(target=self._run, daemon=True, name="diagnose-inspect")
        self._worker.start()

    def belongs(self, event) -> bool:
        """True when a C-STORE on a shared listener is meant for us."""
        if str(event.request.AffectedSOPInstanceUID or "") in self.inventory:
            return True
        try:
            return str(event.dataset.get("StudyInstanceUID", "")) == self.study_uid
        except Exception:
            return False

    def store(self, event) -> int:
        try:
            uid = str(event.request.AffectedSOPInstanceUID or "")
            sop_class = str(event.request.AffectedSOPClassUID or "")
            raw = event.encoded_dataset()
            with self._lock:
                self._seq += 1
                path = os.path.join(self.dir, f"{self._seq}.dcm")
                duplicate = uid in self.objects
                if duplicate and self.count_duplicates:
                    self.duplicates[uid] += 1
            if duplicate:
                return 0x0000
            with open(path, "wb") as fh:
                fh.write(raw)
        except OSError as exc:
            self.local_errors.append(exc.strerror or type(exc).__name__)
            return 0xA700
        except Exception as exc:
            logger.exception("Diagnosis: could not take in object")
            self.local_errors.append(type(exc).__name__)
            return 0xC210
        rec = {"sop_uid": uid, "sop_class": sop_class, "size": len(raw),
               "ts": str(event.context.transfer_syntax), "issues": []}
        with self._lock:
            self.objects[uid] = rec
            self.bytes += len(raw)
        self._queue.put((path, rec))
        return 0x0000

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            path, rec = item
            try:
                known = self.inventory.get(rec["sop_uid"], {})
                rec.update(inspect_file(path, {
                    "sop_uid": rec["sop_uid"], "sop_class": rec["sop_class"],
                    "series_uid": known.get("series_uid", ""), "study_uid": self.study_uid}))
            except Exception:
                logger.exception("Diagnosis: inspection failed")
                rec["issues"] = [("unreadable", "")]
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass
                self._queue.task_done()

    @property
    def pending(self) -> int:
        return self._queue.unfinished_tasks

    def close(self) -> None:
        # Drop what is still waiting (only after a cancel or a failure).
        try:
            while True:
                self._queue.get_nowait()
                self._queue.task_done()
        except queue.Empty:
            pass
        self._queue.put(None)
        self._worker.join(timeout=30)
        shutil.rmtree(self.dir, ignore_errors=True)


# ── the diagnosis ─────────────────────────────────────────────────────────────

class StudyDiagnosis:
    """One diagnosis run; see the module docstring.

    ``source``, ``target`` and ``reference`` are dicts with ``ae_title``,
    ``host`` and ``port``. For ``method="move"`` a *receiver* is needed: a
    context manager factory ``receiver(sink, sop_classes, on_negotiated)``
    that delivers incoming C-STORE requests for our own AE title to the sink.
    """

    def __init__(self, local_ae: str, source: dict, study_uid: str = "",
                 accession: str = "", method: str = "get",
                 target: Optional[dict] = None, reference: Optional[dict] = None,
                 tls: Optional[dict] = None, receiver: Optional[Callable] = None,
                 progress: Optional[Callable] = None,
                 calling_ae: Optional[str] = None):
        check_available()
        self.local_ae = local_ae                 # C-MOVE destination: ourselves
        self.calling_ae = calling_ae or local_ae  # who we say we are
        self.source = source
        self.study_uid = study_uid.strip()
        self.accession = accession.strip()
        self.method = method
        self.target = target
        self.reference = reference
        self.tls = tls
        self.receiver = receiver
        self._progress = progress or (lambda phase, **kw: None)
        self._cancelled = threading.Event()
        self._assoc = None

        self.findings: list[dict] = []
        self.study: dict = {}
        self.series: dict[str, dict] = {}
        self.inventory: dict[str, dict] = {}
        self.failures: dict[str, dict] = {}     # sop_uid → {status, comment}
        self.recovered: set[str] = set()
        self.untested = 0
        self.bulk: dict = {}
        self.pairs: list[dict] = []
        self.refused_by_us: Counter = Counter()

    # ── control ───────────────────────────────────────────────────────────
    def cancel(self) -> None:
        self._cancelled.set()
        assoc = self._assoc
        try:
            if assoc is not None and assoc.is_established:
                assoc.abort()
        except Exception:
            logger.debug("Abort failed", exc_info=True)

    def _check_cancel(self) -> None:
        if self._cancelled.is_set():
            raise DiagnosisCancelled()

    def _add(self, code: str, severity: str, uids=(), rows=None, **params) -> None:
        self.findings.append({
            "code": code, "severity": severity, "params": params,
            "rows": rows or [], "examples": list(uids)[:MAX_EXAMPLES]})

    # ── main sequence ─────────────────────────────────────────────────────
    def run(self) -> dict:
        sink = None
        try:
            try:
                self._inventory_source()
                if self.reference:
                    self._compare_reference()
                sink = _Sink(self.study_uid, self.inventory)
                if self.method != "none":
                    self._retrieve(sink)
                self._check_cancel()
                self._judge_inventory(sink)
                if self.method != "none":
                    self._judge_retrieve(sink)
                    self._judge_objects(sink)
                if self.target:
                    self._test_target(sink)
            except _Stop:
                pass
            self._check_cancel()
            return self._result(sink)
        finally:
            if sink:
                sink.close()

    # ── C-FIND ────────────────────────────────────────────────────────────
    def _find(self, assoc, level: str, keys: dict, returns: tuple) -> tuple[list, str]:
        """Return (matches, failure); *failure* is empty when all went well."""
        ds = Dataset()
        ds.QueryRetrieveLevel = level
        for kw in returns:
            setattr(ds, kw, None if kw.startswith("Number") else "")
        for kw, value in keys.items():
            setattr(ds, kw, value)
        rows, failure = [], ""
        for status, identifier in assoc.send_c_find(ds, _FIND):
            self._check_cancel()
            if not status or "Status" not in status:
                failure = "NO_RESPONSE"
            elif status.Status in (0xFF00, 0xFF01):
                if identifier is not None:
                    rows.append(identifier)
                else:
                    failure = "BAD_IDENTIFIER"
            elif status.Status != 0x0000:
                failure = f"{status.Status:04X}"
        return rows, failure

    def _query(self, server: dict, study_uid: str, accession: str = "") -> dict:
        """Full inventory of one study on *server*."""
        ae = _make_ae(self.calling_ae)
        ae.add_requested_context(_FIND)
        assoc = self._assoc = _open(ae, server, self.tls)
        out = {"study": None, "matches": 0, "series": {}, "instances": {},
               "duplicates": [], "failures": []}
        try:
            keys = {"StudyInstanceUID": study_uid} if study_uid else {"AccessionNumber": accession}
            rows, failure = self._find(assoc, "STUDY", keys, (
                "StudyInstanceUID", "AccessionNumber", "StudyDate", "ModalitiesInStudy",
                "SOPClassesInStudy", "NumberOfStudyRelatedSeries",
                "NumberOfStudyRelatedInstances", "InstanceAvailability"))
            if failure:
                out["failures"].append(("STUDY", failure))
            # An archive that ignores a key returns unrelated studies.
            if study_uid:
                rows = [r for r in rows if _text(r, "StudyInstanceUID") == study_uid]
            else:
                rows = [r for r in rows if _text(r, "AccessionNumber") == accession]
            by_uid = {_text(r, "StudyInstanceUID"): r for r in rows}
            by_uid.pop("", None)
            out["matches"] = len(by_uid)
            if len(by_uid) != 1:
                return out
            study_uid, row = next(iter(by_uid.items()))
            out["study"] = {
                "uid": study_uid, "date": _text(row, "StudyDate"),
                "modalities": _texts(row, "ModalitiesInStudy"),
                "sop_classes": _texts(row, "SOPClassesInStudy"),
                "series": _int(_text(row, "NumberOfStudyRelatedSeries")),
                "instances": _int(_text(row, "NumberOfStudyRelatedInstances")),
            }
            rows, failure = self._find(assoc, "SERIES", {"StudyInstanceUID": study_uid}, (
                "SeriesInstanceUID", "Modality", "SeriesNumber",
                "NumberOfSeriesRelatedInstances"))
            if failure:
                out["failures"].append(("SERIES", failure))
            for r in rows:
                uid = _text(r, "SeriesInstanceUID")
                if uid:
                    out["series"][uid] = {
                        "uid": uid, "modality": _text(r, "Modality"),
                        "number": _text(r, "SeriesNumber"),
                        "announced": _int(_text(r, "NumberOfSeriesRelatedInstances")),
                        "listed": 0}
            for n, series_uid in enumerate(out["series"], 1):
                self._progress("query", done=n, total=len(out["series"]))
                rows, failure = self._find(
                    assoc, "IMAGE",
                    {"StudyInstanceUID": study_uid, "SeriesInstanceUID": series_uid},
                    ("SOPInstanceUID", "SOPClassUID", "InstanceNumber", "NumberOfFrames",
                     "InstanceAvailability", "AvailableTransferSyntaxUID"))
                if failure:
                    out["failures"].append(("IMAGE", failure))
                    if failure == "NO_RESPONSE" and not assoc.is_established:
                        break
                for r in rows:
                    uid = _text(r, "SOPInstanceUID")
                    if not uid:
                        continue
                    out["series"][series_uid]["listed"] += 1
                    if uid in out["instances"]:
                        out["duplicates"].append(uid)
                        continue
                    out["instances"][uid] = {
                        "series_uid": series_uid, "sop_class": _text(r, "SOPClassUID"),
                        "number": _text(r, "InstanceNumber"),
                        "frames": _int(_text(r, "NumberOfFrames")),
                        "availability": _text(r, "InstanceAvailability"),
                        "ts": _texts(r, "AvailableTransferSyntaxUID")}
            return out
        finally:
            _release(assoc)

    def _inventory_source(self) -> None:
        self._progress("query", done=0, total=0)
        try:
            inv = self._query(self.source, self.study_uid, self.accession)
        except _ConnectError as exc:
            self._check_cancel()
            self._add("source_" + exc.kind, ERROR, detail=exc.detail, **self._server(self.source))
            raise _Stop
        for level, failure in dict.fromkeys(inv["failures"]):
            self._add("query_failed", ERROR if level == "STUDY" else WARNING,
                      level=level, status=failure)
        if inv["matches"] != 1:
            if inv["matches"] > 1:
                self._add("multiple_studies", ERROR, n=inv["matches"])
            elif not inv["failures"]:
                self._add("study_not_found", ERROR, **self._server(self.source))
            raise _Stop
        self.study = inv["study"]
        self.study_uid = self.study["uid"]
        self.series = inv["series"]
        self.inventory = inv["instances"]
        self.listed_twice = inv["duplicates"]

    @staticmethod
    def _server(server: dict) -> dict:
        return {"ae": server["ae_title"], "host": server["host"], "port": server["port"]}

    # ── reference archive ─────────────────────────────────────────────────
    def _compare_reference(self) -> None:
        self._progress("reference")
        name = self.reference["ae_title"]
        try:
            ref = self._query(self.reference, self.study_uid)
        except _ConnectError as exc:
            self._check_cancel()
            self._add("reference_failed", WARNING, ae=name, detail=exc.detail or exc.kind)
            return
        if ref["matches"] != 1:
            self._add("reference_no_study", WARNING, ae=name)
            return
        theirs, ours = set(ref["instances"]), set(self.inventory)
        self.study["reference_instances"] = len(theirs) or ref["study"]["instances"]
        if not theirs or not ours:
            self._add("reference_failed", WARNING, ae=name, detail="IMAGE-level C-FIND")
            return
        missing = sorted(theirs - ours)
        if missing:
            self._add("missing_vs_reference", ERROR, missing, ae=name, n=len(missing),
                      total=len(theirs), rows=self._class_rows(
                          Counter(ref["instances"][u]["sop_class"] for u in missing)))
        else:
            self._add("reference_equal", INFO, ae=name, total=len(theirs))
        extra = sorted(ours - theirs)
        if extra:
            self._add("extra_vs_reference", INFO, extra, ae=name, n=len(extra))

    @staticmethod
    def _class_rows(counter: Counter, extra: Optional[dict] = None) -> list[dict]:
        return [{"name": uid_name(sop), "uid": sop, "n": n, **((extra or {}).get(sop, {}))}
                for sop, n in counter.most_common()]

    # ── retrieve ──────────────────────────────────────────────────────────
    def _sop_classes(self) -> list[str]:
        """SOP classes in the study, most frequent first."""
        counted = Counter(i["sop_class"] for i in self.inventory.values() if i["sop_class"])
        classes = [sop for sop, _ in counted.most_common()]
        classes += [s for s in self.study.get("sop_classes", []) if s not in classes]
        return [s for s in classes if _valid_uid(s)]

    def _identifier(self, sop_uid: str = "") -> "Dataset":
        ds = Dataset()
        ds.StudyInstanceUID = self.study_uid
        ds.QueryRetrieveLevel = "STUDY"
        if sop_uid:
            ds.QueryRetrieveLevel = "IMAGE"
            ds.SeriesInstanceUID = self.inventory[sop_uid]["series_uid"]
            ds.SOPInstanceUID = sop_uid
        return ds

    def _open_retrieve(self, sink: _Sink, timeout: int):
        ae = _make_ae(self.calling_ae)
        if self.method == "move":
            ae.add_requested_context(_MOVE)
            self._assoc = _open(ae, self.source, self.tls, timeout)
            return self._assoc
        ae.add_requested_context(_GET)
        classes = self._sop_classes()
        if not classes or not all(i["sop_class"] for i in self.inventory.values()):
            # The archive does not tell what is in the study: cast a wide net.
            from pynetdicom.presentation import AllStoragePresentationContexts
            wide = VIDEO_STORAGE_SOPS + [
                "1.2.840.10008.5.1.4.1.1.6.1", "1.2.840.10008.5.1.4.1.1.7",
                "1.2.840.10008.5.1.4.1.1.2", "1.2.840.10008.5.1.4.1.1.4",
                "1.2.840.10008.5.1.4.1.1.88.33", "1.2.840.10008.5.1.4.1.1.88.34",
                "1.2.840.10008.5.1.4.1.1.88.22", "1.2.840.10008.5.1.4.1.1.88.11",
            ] + [str(cx.abstract_syntax) for cx in AllStoragePresentationContexts]
            classes = list(dict.fromkeys(classes + wide))
        for sop, syntaxes in storage_contexts(classes, MAX_REQUESTED_CONTEXTS - 1):
            ae.add_requested_context(sop, syntaxes)
        proposed = {str(cx.abstract_syntax) for cx in ae.requested_contexts} - {str(_GET)}
        assoc = _open(ae, self.source, self.tls, timeout,
                      evt_handlers=[(evt.EVT_C_STORE, sink.store)],
                      ext_neg=[build_role(s, scu_role=True, scp_role=True) for s in proposed])
        self._assoc = assoc
        accepted = {str(cx.abstract_syntax) for cx in assoc.accepted_contexts}
        self.bulk["not_offered"] = sorted(
            {i["sop_class"] for i in self.inventory.values() if i["sop_class"]} - accepted)
        if str(_GET) not in accepted:
            _release(assoc)
            raise _ConnectError("no_contexts", "", assoc)
        return assoc

    def _request(self, assoc, identifier, on_pending=None) -> dict:
        """One C-GET / C-MOVE; returns the final status and counters."""
        started = time.monotonic()
        if self.method == "move":
            responses = assoc.send_c_move(identifier, self.local_ae, _MOVE)
        else:
            responses = assoc.send_c_get(identifier, _GET)
        out = {"status": "NO_RESPONSE", "comment": "", "failed_uids": []}
        for status, ident in responses:
            if not status or "Status" not in status:
                timed_out = time.monotonic() - started >= (assoc.dimse_timeout or 1e9)
                out["status"] = "TIMEOUT" if timed_out else "ABORTED"
                break
            for key, kw in (("completed", "NumberOfCompletedSuboperations"),
                            ("failed", "NumberOfFailedSuboperations"),
                            ("warning", "NumberOfWarningSuboperations")):
                if kw in status:
                    out[key] = _int(status.get(kw))
            if status.Status in (0xFF00, 0xFF01):
                started = time.monotonic()
                if on_pending:
                    on_pending()
                continue
            out["status"] = f"{status.Status:04X}"
            out["comment"] = _text(status, "ErrorComment")[:200]
            if ident is not None:
                out["failed_uids"] = _texts(ident, "FailedSOPInstanceUIDList")
        self._check_cancel()
        return out

    def _wait_for_arrivals(self, sink: _Sink, wanted: Callable[[], bool], quiet: float) -> None:
        """Some archives answer a C-MOVE before they have sent everything."""
        last, since = len(sink.objects), time.monotonic()
        while not wanted() and time.monotonic() - since < quiet:
            self._check_cancel()
            time.sleep(0.1)
            if len(sink.objects) != last:
                last, since = len(sink.objects), time.monotonic()

    def _retrieve(self, sink: _Sink) -> None:
        if self.method != "move":
            self._retrieve_all(sink)
            return
        try:
            with self.receiver(sink, self._sop_classes(), self._on_negotiated):
                self._retrieve_all(sink)
        except OSError as exc:
            self._add("receiver_failed", ERROR, detail=str(exc))
            self.bulk["blocked"] = True

    def _on_negotiated(self, assoc) -> None:
        """An archive connected to deliver objects; note what we turned down."""
        accepted = {str(cx.abstract_syntax) for cx in assoc.accepted_contexts}
        self.bulk["connected"] = True
        ours = set(self._sop_classes())
        for cx in assoc.rejected_contexts:
            sop = str(cx.abstract_syntax)
            if sop not in accepted and (not ours or sop in ours):
                self.refused_by_us[str(cx.abstract_syntax)] += 1

    def _retrieve_all(self, sink: _Sink) -> None:
        total = len(self.inventory) or self.study.get("instances") or 0

        def tick():
            self._progress("retrieve", done=len(sink.objects), total=total)

        tick()
        stop = threading.Event()

        def ticker():
            while not stop.wait(1):
                tick()

        # Not every archive sends pending responses, so report by the clock.
        threading.Thread(target=ticker, daemon=True).start()
        assoc = None
        try:
            try:
                assoc = self._open_retrieve(sink, RETRIEVE_TIMEOUT)
            except _ConnectError as exc:
                self._check_cancel()
                self.bulk["blocked"] = True
                self._add("retrieve_not_supported" if exc.kind == "no_contexts"
                          else "retrieve_no_association", ERROR,
                          method="C-GET" if self.method == "get" else "C-MOVE",
                          detail=exc.detail or exc.kind)
                return
            self.bulk.update(self._request(assoc, self._identifier()))
            if self.method == "move" and self.bulk["status"] in ("0000", "B000"):
                self._wait_for_arrivals(sink, lambda: len(sink.objects) >= total, 10)
        finally:
            stop.set()
            if self.bulk.get("status") in ("ABORTED", "TIMEOUT"):
                self._drop(assoc)
            else:
                _release(assoc)
        self.bulk["received"] = len(sink.objects)
        self._retry_missing(sink)

    def _retry_missing(self, sink: _Sink) -> None:
        """Request every object that did not arrive on its own."""
        missing = [u for u in self.inventory if u not in sink.objects]
        code = self.bulk["status"]
        is_status = len(code) == 4
        if not missing or (is_status and int(code, 16) in _GLOBAL_FAILURES):
            return
        sink.count_duplicates = False

        # Round-robin over the SOP classes, so each one gets its turn.
        by_class: dict[str, list] = defaultdict(list)
        for uid in missing:
            by_class[self.inventory[uid]["sop_class"]].append(uid)
        order, lanes = [], [list(v) for v in by_class.values()]
        while lanes:
            for lane in lanes:
                order.append(lane.pop(0))
            lanes = [lane for lane in lanes if lane]

        assoc, tried, timeouts = None, 0, 0
        streak: dict[str, tuple[str, int]] = {}
        try:
            for uid in order:
                self._check_cancel()
                sop = self.inventory[uid]["sop_class"]
                if (tried >= MAX_RETRIES or timeouts >= MAX_TIMEOUTS
                        or streak.get(sop, ("", 0))[1] >= SAME_FAILURE_LIMIT):
                    self.untested += 1
                    continue
                tried += 1
                self._progress("retry", done=tried, total=min(len(order), MAX_RETRIES))
                try:
                    fresh = assoc is None or not assoc.is_established
                    if fresh:
                        assoc = self._open_retrieve(sink, SINGLE_TIMEOUT)
                    res = self._request(assoc, self._identifier(uid))
                    if res["status"] == "ABORTED" and not fresh:
                        # The previous object may have broken the association;
                        # only a clean one can put the blame on this object.
                        assoc = self._open_retrieve(sink, SINGLE_TIMEOUT)
                        res = self._request(assoc, self._identifier(uid))
                except _ConnectError as exc:
                    self._check_cancel()
                    self.failures[uid] = {"status": "NO_ASSOCIATION", "comment": exc.detail}
                    assoc = None
                    timeouts += 1
                    time.sleep(1)
                    continue
                if res["status"] in ("ABORTED", "TIMEOUT"):
                    self._drop(assoc)
                    assoc = None
                if self.method == "move" and res["status"] == "0000":
                    self._wait_for_arrivals(sink, lambda u=uid: u in sink.objects, 3)
                if uid in sink.objects:
                    self.recovered.add(uid)
                    streak.pop(sop, None)
                    continue
                status = "NOT_SENT" if res["status"] in ("0000", "B000") else res["status"]
                if status == "TIMEOUT":
                    timeouts += 1
                self.failures[uid] = {"status": status, "comment": res["comment"]}
                prev, n = streak.get(sop, ("", 0))
                streak[sop] = (status, n + 1 if prev == status else 1)
        finally:
            _release(assoc)

    @staticmethod
    def _drop(assoc) -> None:
        """Get rid of an association in an unknown state."""
        try:
            if assoc.is_established:
                assoc.abort()
        except Exception:
            logger.debug("Abort failed", exc_info=True)

    # ── conclusions ───────────────────────────────────────────────────────
    def _frames(self, sink: Optional[_Sink]) -> int:
        total = 0
        for uid, item in self.inventory.items():
            rec = sink.objects.get(uid) if sink else None
            frames = rec.get("frames") if rec and rec.get("frames") else item["frames"]
            total += frames or 1
        if not self.inventory and sink:
            total = sum(r.get("frames") or 1 for r in sink.objects.values())
        return total

    def _finish_inspection(self, sink: _Sink) -> None:
        while sink.pending:
            self._check_cancel()
            total = len(sink.objects)
            self._progress("inspect", done=max(0, total - sink.pending), total=total)
            time.sleep(0.1)

    def _judge_inventory(self, sink: _Sink) -> None:
        self._finish_inspection(sink)
        listed = len(self.inventory)
        announced = self.study.get("instances")
        objects = listed or len(sink.objects)
        frames = self._frames(sink)
        self.study["frames"] = frames
        if objects and frames > objects:
            self._add("frames_not_objects", INFO, objects=objects, frames=frames)
        if not listed and not any(f["code"] == "query_failed" for f in self.findings):
            self._add("no_image_query", WARNING)
        if listed and announced is not None and announced != listed:
            # Not necessarily equal: archives differ in how they count stills,
            # reports and loops.
            if frames > listed and abs(announced - frames) <= 0.05 * frames:
                self._add("count_is_frames", INFO, announced=announced, listed=listed,
                          frames=frames)
            else:
                rows = [{"name": f"{s['modality']} #{s['number'] or '?'}", "uid": s["uid"],
                         "n": s["listed"], "announced": s["announced"]}
                        for s in self.series.values()
                        if s["announced"] is not None and s["announced"] != s["listed"]]
                self._add("count_mismatch", WARNING, announced=announced, listed=listed, rows=rows)
        if self.listed_twice:
            self._add("duplicate_uids", ERROR, dict.fromkeys(self.listed_twice),
                      n=len(set(self.listed_twice)))
        away = {u: i["availability"] for u, i in self.inventory.items()
                if i["availability"] in ("NEARLINE", "OFFLINE", "UNAVAILABLE")}
        if away:
            self._add("not_online", WARNING, away, n=len(away), total=listed,
                      states=", ".join(sorted(set(away.values()))))
        classes = Counter(i["sop_class"] for i in self.inventory.values() if i["sop_class"])
        for uid, rec in sink.objects.items():
            if not self.inventory.get(uid, {}).get("sop_class"):
                classes[rec["sop_class"]] += 1
        private = Counter({s: n for s, n in classes.items() if _is_private(s)})
        if private:
            self._add("private_sop", WARNING, n=sum(private.values()), total=objects,
                      rows=self._class_rows(private))

    def _judge_retrieve(self, sink: _Sink) -> None:
        method = "C-GET" if self.method == "get" else "C-MOVE"
        if sink.local_errors:
            self._add("local_storage_failed", ERROR, detail=sink.local_errors[0],
                      n=len(sink.local_errors))
        if self.bulk.get("blocked"):
            return
        status, received = self.bulk["status"], len(sink.objects)
        total = len(self.inventory) or self.study.get("instances") or 0
        if self.refused_by_us:
            self._add("refused_by_us", WARNING, rows=self._class_rows(self.refused_by_us))
        if status == "A801":
            self._add("move_destination_unknown", ERROR, ae=self.local_ae,
                      source=self.source["ae_title"])
            return
        if self.method == "get" and self.bulk.get("not_offered"):
            counts = Counter(i["sop_class"] for u, i in self.inventory.items()
                             if i["sop_class"] in self.bulk["not_offered"] and u not in sink.objects)
            if counts:
                self._add("source_refuses_class", WARNING, n=sum(counts.values()),
                          rows=self._class_rows(counts))
        if self.method == "move" and not received and not self.bulk.get("connected"):
            self._add("move_nothing_arrived", ERROR, ae=self.local_ae, status=status,
                      source=self.source["ae_title"])
            return
        if status not in ("0000", "B000"):
            self._add("retrieve_failed", ERROR, method=method, status=status,
                      comment=self.bulk.get("comment", ""),
                      received=self.bulk["received"], total=total)

        missing = [u for u in self.inventory if u not in sink.objects]
        if missing:
            groups: dict[tuple, list] = defaultdict(list)
            for uid in missing:
                fail = self.failures.get(uid, {"status": "NOT_TESTED", "comment": ""})
                groups[(self.inventory[uid]["sop_class"], fail["status"],
                        fail["comment"])].append(uid)
            rows = [{"name": uid_name(sop), "uid": sop, "n": len(uids), "status": st,
                     "comment": comment}
                    for (sop, st, comment), uids in
                    sorted(groups.items(), key=lambda g: -len(g[1]))]
            self._add("objects_not_delivered", ERROR, missing, n=len(missing), total=total,
                      rows=rows)
        elif not self.inventory and total and received < total:
            self._add("fewer_received", ERROR, received=received, total=total)
        if self.recovered:
            self._add("only_individually", WARNING, sorted(self.recovered),
                      n=len(self.recovered), method=method)
        extra = sorted(set(sink.objects) - set(self.inventory)) if self.inventory else []
        if extra:
            self._add("unlisted_objects", WARNING, extra, n=len(extra))
        if sink.duplicates and not self.listed_twice:
            self._add("duplicate_uids", ERROR, sink.duplicates, n=len(sink.duplicates))
        if total and not missing and not self.recovered and received >= total:
            self._add("retrieved_completely", INFO, n=received, method=method)

    # issue code → severity of the finding it leads to
    _OBJECT_ISSUES = {
        "unreadable": ERROR, "truncated_element": ERROR, "bad_element": ERROR,
        "no_pixel_data": ERROR, "no_dimensions": ERROR, "pixel_description": ERROR,
        "pixel_data_short": ERROR, "not_encapsulated": ERROR, "broken_encapsulation": ERROR,
        "missing_frames": ERROR, "damaged_frames": ERROR, "decode_failed": ERROR,
        "missing_uid": ERROR, "invalid_uid": ERROR, "uid_mismatch": ERROR,
        "conformance": WARNING, "invalid_value": WARNING,
    }

    def _judge_objects(self, sink: _Sink) -> None:
        total = len(sink.objects)
        uids: dict[str, dict] = defaultdict(dict)
        details: dict[str, Counter] = defaultdict(Counter)
        for uid, rec in sink.objects.items():
            for code, detail in set(map(tuple, rec["issues"])):
                uids[code][uid] = True
                # Per-object numbers ("45/60") do not add up to a useful table.
                details[code][detail if "/" not in detail else ""] += 1
        for code, severity in self._OBJECT_ISSUES.items():
            if code in uids:
                rows = [{"name": d, "n": n} for d, n in details[code].most_common(30) if d]
                self._add(code, severity, uids[code], rows=rows, n=len(uids[code]), total=total)
        patients = {r["patient_key"] for r in sink.objects.values()
                    if r.get("patient_key") is not None}
        if len(patients) > 1:
            self._add("multiple_patients", ERROR, n=len(patients))
        large = {u: r["size"] for u, r in sink.objects.items() if r["size"] >= LARGE_OBJECT_BYTES}
        if large:
            self._add("large_objects", WARNING, large, n=len(large),
                      gb=f"{max(large.values()) / 1024 ** 3:.1f}")

    # ── receiver of the forwarded study ───────────────────────────────────
    def _pair_counts(self, sink: _Sink) -> Counter:
        """(SOP class, transfer syntax) → number of objects."""
        pairs: Counter = Counter()
        for rec in sink.objects.values():
            pairs[(rec["sop_class"], rec["ts"])] += 1
        for uid, item in self.inventory.items():
            if uid not in sink.objects and item["sop_class"]:
                pairs[(item["sop_class"], item["ts"][0] if item["ts"] else "")] += 1
        return pairs

    def _negotiate(self, wanted: list[tuple[str, str]]) -> set[tuple[str, str]]:
        """Which of the (class, syntax) pairs does the target accept?"""
        accepted: set[tuple[str, str]] = set()
        step = MAX_REQUESTED_CONTEXTS - 1
        for i in range(0, len(wanted), step):
            ae = _make_ae(self.calling_ae)
            ae.add_requested_context(Verification)
            for sop, ts in wanted[i:i + step]:
                ae.add_requested_context(sop, ts)
            try:
                assoc = self._assoc = _open(ae, self.target, self.tls)
            except _ConnectError as exc:
                if exc.kind == "no_contexts":
                    continue
                raise
            accepted |= {(str(cx.abstract_syntax), str(cx.transfer_syntax[0]))
                         for cx in assoc.accepted_contexts}
            _release(assoc)
        return accepted

    def _test_target(self, sink: _Sink) -> None:
        self._progress("target")
        name = self.target["ae_title"]
        counts = self._pair_counts(sink)
        counts = Counter({k: n for k, n in counts.items() if _valid_uid(k[0])})
        if not counts:
            self._add("target_nothing_to_test", INFO, ae=name)
            return
        wanted = [k for k in counts if k[1]]
        for sop, ts in counts:
            wanted += [(sop, u) for u in UNCOMPRESSED]
            if not ts:
                wanted += [(sop, c) for c in RETRIEVE_SYNTAXES[:5]]
        takes = lambda sop: any(a == sop for a, _ in accepted)  # noqa: E731
        try:
            accepted = self._negotiate(list(dict.fromkeys(wanted)))
        except _ConnectError as exc:
            self._check_cancel()
            self._add("target_" + exc.kind, WARNING, detail=exc.detail, local=self.calling_ae,
                      **self._server(self.target))
            return
        refused, convert, stuck = Counter(), Counter(), Counter()
        for (sop, ts), n in counts.most_common():
            plain = any((sop, u) in accepted for u in UNCOMPRESSED)
            if ts and (sop, ts) in accepted:
                verdict = "accepted"
            elif not ts and takes(sop):
                verdict = "unknown_syntax"
            elif not plain:
                # Nothing at all for this class, or only syntaxes we did not need.
                verdict = "refused"
                refused[sop] += n
            elif ts in UNCOMPRESSED:
                verdict = "accepted"
            elif is_video_transfer_syntax(ts):
                verdict = "refused_video"
                stuck[(sop, ts)] += n
            else:
                verdict = "convert"
                convert[(sop, ts)] += n
            self.pairs.append({"sop_class": sop, "ts": ts, "n": n, "verdict": verdict})

        def rows(counter):
            return [{"name": f"{uid_name(s)} — {uid_name(t)}", "uid": s, "n": n}
                    for (s, t), n in counter.most_common()]

        total = sum(counts.values())
        if refused:
            self._add("target_refuses_class", ERROR, ae=name, n=sum(refused.values()),
                      left=total - sum(refused.values()), total=total,
                      rows=self._class_rows(refused))
        if stuck:
            self._add("target_refuses_video", ERROR, ae=name, n=sum(stuck.values()),
                      total=total, rows=rows(stuck))
        if convert:
            self._add("target_needs_conversion", WARNING, ae=name, n=sum(convert.values()),
                      total=total, rows=rows(convert))
        if not (refused or stuck or convert):
            self._add("target_accepts_all", INFO, ae=name, total=total)

    # ── result ────────────────────────────────────────────────────────────
    # Most telling first: something that explains missing objects by itself
    # goes above symptoms and side issues.
    _RANK = [
        "source_unreachable", "source_rejected", "source_no_contexts", "study_not_found",
        "multiple_studies", "local_storage_failed", "receiver_failed",
        "retrieve_not_supported", "retrieve_no_association", "move_destination_unknown",
        "move_nothing_arrived", "missing_vs_reference", "target_refuses_class",
        "target_refuses_video", "unreadable", "truncated_element", "broken_encapsulation",
        "missing_frames", "damaged_frames", "pixel_data_short", "no_pixel_data",
        "not_encapsulated", "decode_failed", "bad_element", "no_dimensions",
        "pixel_description", "duplicate_uids", "missing_uid", "invalid_uid", "uid_mismatch",
        "multiple_patients", "objects_not_delivered", "fewer_received", "retrieve_failed",
        "query_failed", "private_sop", "source_refuses_class", "target_needs_conversion",
        "only_individually", "not_online", "count_mismatch",
    ]

    def _result(self, sink: Optional[_Sink]) -> dict:
        severity = {ERROR: 0, WARNING: 1, INFO: 2}
        rank = {code: i for i, code in enumerate(self._RANK)}
        self.findings.sort(key=lambda f: (severity[f["severity"]],
                                          rank.get(f["code"], len(rank))))
        received = sink.objects if sink else {}

        verdicts = {(p["sop_class"], p["ts"]): p["verdict"] for p in self.pairs}
        groups: dict[tuple, dict] = {}
        rows = []
        for uid in list(dict.fromkeys([*self.inventory, *received])):
            item, rec = self.inventory.get(uid, {}), received.get(uid)
            sop = item.get("sop_class") or (rec or {}).get("sop_class", "")
            ts = rec["ts"] if rec else (item["ts"][0] if item.get("ts") else "")
            frames = (rec or {}).get("frames") or item.get("frames") or 1
            if rec:
                state = "retry" if uid in self.recovered else "received"
            elif self.method == "none" or self.bulk.get("blocked"):
                state = "not_tested"
            else:
                state = self.failures.get(uid, {}).get("status", "NOT_TESTED")
            key = (sop, ts)
            g = groups.setdefault(key, {
                "sop_class": sop, "sop_name": uid_name(sop), "private": _is_private(sop),
                "ts": ts, "ts_name": uid_name(ts) if ts else "", "objects": 0, "frames": 0,
                "received": 0, "damaged": 0,
                "target": verdicts.get((rec["sop_class"] if rec else sop, ts), "")})
            issues = sorted({c for c, _ in rec["issues"]}) if rec else []
            g["objects"] += 1
            g["frames"] += frames
            g["received"] += bool(rec)
            g["damaged"] += any(self._OBJECT_ISSUES[c] == ERROR for c in issues)
            rows.append({"sop_uid": uid, "series_uid": item.get("series_uid", ""),
                         "number": item.get("number", ""), "sop_class": sop,
                         "sop_name": g["sop_name"], "ts_name": g["ts_name"], "frames": frames,
                         "size": rec["size"] if rec else None, "state": state,
                         "issues": issues})
        rows.sort(key=lambda r: (r["state"] == "received" and not r["issues"]))
        worst = self.findings[0]["severity"] if self.findings else INFO
        return {
            "verdict": worst,
            "study": {**self.study, "uid": self.study_uid,
                      "listed": len(self.inventory), "series_listed": len(self.series),
                      "received": len(received), "received_bytes": sink.bytes if sink else 0},
            "method": self.method,
            "source": self._server(self.source),
            "target": self._server(self.target) if self.target else None,
            "reference": self._server(self.reference) if self.reference else None,
            "retrieve": {k: self.bulk.get(k) for k in
                         ("status", "comment", "completed", "failed", "warning", "received")},
            "untested": self.untested,
            "findings": self.findings,
            "groups": sorted(groups.values(), key=lambda g: -g["objects"]),
            "objects": rows[:MAX_OBJECT_ROWS],
            "objects_total": len(rows),
        }
