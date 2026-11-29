"""Tag-level de-identification: DICOM PS3.15 Basic Profile plus options.

The action of every attribute comes from Table E.1-1 (dicom/deid/ps315.py,
generated from the standard). Options mirror the standard's columns:

    retain safe private, retain UIDs, retain device identity, retain
    institution identity, retain patient characteristics, retain
    longitudinal full dates / modified (shifted) dates, clean structured
    content (SR), keep (a curated set of) descriptions.

Actions: X remove, Z empty, D dummy value, K keep, U replace UID. Compound
codes ("X/Z", "X/Z/D", …) leave the choice to the implementation; to keep
objects valid without inventing values we resolve them to Z (empty) when Z
is allowed and D otherwise, and treat "X/Z/U*" (reference sequences) as
"keep and replace the UIDs inside".

New UIDs are derived with HMAC-SHA256 from a per-project secret, so the same
original UID always maps to the same new UID: resending a study gives the
same result, and references between objects (series → study, presentation
state → image, SR → image) stay intact without storing a UID table.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import ps315

__all__ = ["DeidOptions", "Deidentifier", "hmac_uid", "hmac_hex", "date_shift_days",
           "DESCRIPTION_TAGS", "OPTION_CODES"]

# Descriptions people usually want to keep for sorting/hanging protocols.
# PS3.15 lists them under "Clean Descriptors": they *may* contain names, so
# keeping them is a deliberate, documented choice per project.
DESCRIPTION_TAGS = [
    0x00081030,  # Study Description
    0x0008103E,  # Series Description
    0x00181030,  # Protocol Name
    0x00400254,  # Performed Procedure Step Description
    0x00321060,  # Requested Procedure Description
    0x00400007,  # Scheduled Procedure Step Description
    0x00189424,  # Acquisition Protocol Description
]

# CID 7050 De-identification Method codes (PS3.16).
OPTION_CODES = {
    "basic":                    ("113100", "Basic Application Confidentiality Profile"),
    "clean_pixel":              ("113101", "Clean Pixel Data Option"),
    "clean_structured_content": ("113104", "Clean Structured Content Option"),
    "full_dates":               ("113106", "Retain Longitudinal Temporal Information Full Dates Option"),
    "modified_dates":           ("113107", "Retain Longitudinal Temporal Information Modified Dates Option"),
    "patient_characteristics":  ("113108", "Retain Patient Characteristics Option"),
    "device_identity":          ("113109", "Retain Device Identity Option"),
    "uids":                     ("113110", "Retain UIDs Option"),
    "safe_private":             ("113111", "Retain Safe Private Option"),
    "institution_identity":     ("113112", "Retain Institution Identity Option"),
}

_DUMMY_TEXT = "ANONYMIZED"
_VR_MAX_LEN = {"AE": 16, "CS": 16, "SH": 16, "LO": 64, "PN": 64, "ST": 1024,
               "LT": 10240, "UT": 10240, "UC": 10240, "AS": 4}
_STANDARD_UID_ROOT = "1.2.840.10008."
_TEXT_VALUE = 0x0040A160
_CONTENT_SEQUENCE = 0x0040A730
_OVERLAY_GROUPS = range(0x6000, 0x6020, 2)
_CURVE_GROUPS = range(0x5000, 0x5020, 2)


def hmac_hex(secret: bytes, value: str) -> str:
    return hmac.new(secret, value.encode("utf-8"), hashlib.sha256).hexdigest()


def hmac_uid(secret: bytes, uid: str) -> str:
    """Deterministic replacement UID under the 2.25 (UUID) root."""
    digest = hmac.new(secret, ("uid:" + uid).encode("ascii", "replace"),
                      hashlib.sha256).digest()
    return f"2.25.{uuid.UUID(bytes=digest[:16], version=4).int}"


def date_shift_days(secret: bytes, patient_key: str, max_days: int) -> int:
    """Per-patient date offset in days, between -max_days and -1.

    The same patient always gets the same offset, so intervals between that
    patient's studies are preserved while the real dates are not revealed.
    """
    max_days = max(1, int(max_days))
    n = int(hmac_hex(secret, "dateshift:" + patient_key)[:12], 16)
    return -(1 + n % max_days)


@dataclass
class DeidOptions:
    safe_private: bool = True
    uids: bool = False                    # retain UIDs
    device_identity: bool = False
    institution_identity: bool = False
    patient_characteristics: bool = True
    dates: str = "remove"                 # "remove" | "keep" | "shift"
    date_shift_max_days: int = 365
    keep_descriptions: bool = False
    clean_structured_content: bool = False   # SR: keep tree, strip text/names
    keep_tags: list = field(default_factory=list)    # extra tags (int) to keep
    remove_tags: list = field(default_factory=list)  # extra tags (int) to remove


def _resolve(code: str) -> str:
    code = code.strip().upper()
    if code in ("X", "Z", "D", "K", "U", "C"):
        return code
    if code == "X/Z/U*":
        return "K"           # keep the reference sequence; its UIDs get U inside
    if "Z" in code.split("/"):
        return "Z"
    if "D" in code.split("/"):
        return "D"
    return "X"


def _build_action_map(opts: DeidOptions) -> tuple[dict, dict]:
    """Return ({tag: action}, {pattern: action}) after applying the options."""
    actions: dict[int, str] = {}
    patterns: dict[str, str] = {}
    for tag_key, _name, basic, col in ps315.PROFILE:
        act = _resolve(basic)
        if opts.uids and col.get("uids") == "K":
            act = "K"
        if opts.device_identity and col.get("device_identity") == "K":
            act = "K"
        if opts.institution_identity and col.get("institution_identity") == "K":
            act = "K"
        if opts.patient_characteristics and col.get("patient_characteristics") == "K":
            act = "K"
        if opts.dates == "keep" and col.get("full_dates") == "K":
            act = "K"
        if opts.dates == "shift" and col.get("modified_dates") == "C":
            act = "SHIFT"
        if opts.clean_structured_content and col.get("clean_structured_content") == "C" \
                and tag_key == "0040A730":
            act = "K"
        if tag_key == "private":
            continue
        if "x" in tag_key:
            patterns[tag_key] = act
            continue
        actions[int(tag_key, 16)] = act
    if opts.keep_descriptions:
        for t in DESCRIPTION_TAGS:
            actions[t] = "K"
    for t in opts.keep_tags:
        actions[int(t)] = "K"
    for t in opts.remove_tags:
        actions[int(t)] = "X"
    return actions, patterns


_SAFE_PRIVATE = {(g, c.strip().upper(), e) for g, c, e, _vr, _m in ps315.SAFE_PRIVATE}


class Deidentifier:
    """Apply a configured profile to datasets (thread-safe, stateless per call)."""

    def __init__(self, opts: DeidOptions, secret: bytes):
        self.opts = opts
        self.secret = secret
        self.actions, self.patterns = _build_action_map(opts)
        self._remove_overlays = self.patterns.get("60xx3000", "X") != "K"
        self._remove_curves = self.patterns.get("50xxxxxx", "X") != "K"

    # ── value helpers ───────────────────────────────────────────────────────
    def new_uid(self, uid: str) -> str:
        uid = str(uid or "").strip().rstrip("\x00")
        if not uid or uid.startswith(_STANDARD_UID_ROOT):
            return uid
        return hmac_uid(self.secret, uid)

    def _shift_da(self, value: str, days: int) -> str:
        v = value.strip()
        if len(v) < 8 or not v[:8].isdigit():
            return ""
        try:
            d = date(int(v[:4]), int(v[4:6]), int(v[6:8])) + timedelta(days=days)
        except ValueError:
            return ""
        return d.strftime("%Y%m%d") + v[8:]

    # ── main entry point ────────────────────────────────────────────────────
    def apply(self, ds, *, patient_id: str, patient_name: str,
              accession: str | None, shift_days: int = 0,
              extra_methods: list[str] | None = None,
              set_values: dict | None = None) -> list[str]:
        """De-identify *ds* in place; returns a list of notes for the log.

        accession: replacement Accession Number, or None to empty it.
        shift_days: date offset (used when opts.dates == "shift").
        set_values: {keyword: value} written after de-identification (e.g.
                    clinical trial attributes).
        """
        notes: list[str] = []
        opts = self.opts

        # Patient's Age must be derived before the birth date disappears.
        if opts.patient_characteristics and not str(getattr(ds, "PatientAge", "") or ""):
            age = _derive_age(ds)
            if age:
                ds.PatientAge = age

        self._walk(ds, shift_days, in_content=False)
        self._clean_private(ds)
        if self._remove_overlays:
            _remove_groups(ds, _OVERLAY_GROUPS)
        if self._remove_curves:
            _remove_groups(ds, _CURVE_GROUPS)

        # Identity
        ds.PatientName = patient_name
        ds.PatientID = patient_id
        if accession:
            ds.AccessionNumber = accession
        elif "AccessionNumber" in ds:
            ds.AccessionNumber = ""
        ds.PatientIdentityRemoved = "YES"

        methods = ["basic"]
        for name in ("safe_private", "uids", "device_identity",
                     "institution_identity", "patient_characteristics"):
            if getattr(opts, name):
                methods.append(name)
        if opts.dates == "keep":
            methods.append("full_dates")
            ds.LongitudinalTemporalInformationModified = "UNMODIFIED"
        elif opts.dates == "shift":
            methods.append("modified_dates")
            ds.LongitudinalTemporalInformationModified = "MODIFIED"
        else:
            ds.LongitudinalTemporalInformationModified = "REMOVED"
        if opts.clean_structured_content and _CONTENT_SEQUENCE in ds:
            methods.append("clean_structured_content")
        methods += list(extra_methods or [])
        self._set_method(ds, methods, opts)

        for kw, value in (set_values or {}).items():
            if value not in (None, ""):
                setattr(ds, kw, value)

        fm = getattr(ds, "file_meta", None)
        if fm is not None:
            for tag in (0x00020016, 0x00020017, 0x00020018, 0x00020100, 0x00020102):
                if tag in fm:
                    del fm[tag]   # sending/receiving AE titles, private meta info
            if "SOPInstanceUID" in ds:
                fm.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
        return notes

    # ── traversal ───────────────────────────────────────────────────────────
    def _walk(self, ds, shift_days: int, in_content: bool) -> None:
        for elem in list(ds):
            tag = int(elem.tag)
            group = tag >> 16
            if group & 1:
                # Private: handled by _clean_private, but recurse into kept
                # private sequences later there.
                continue
            if group == 0x0002:
                continue
            action = self.actions.get(tag)
            if in_content and tag == _TEXT_VALUE:
                action = "Z"
            if action is None:
                if elem.VR == "SQ" and elem.value:
                    for item in elem.value:
                        self._walk(item, shift_days,
                                   in_content or tag == _CONTENT_SEQUENCE)
                continue
            self._apply_action(ds, elem, action, shift_days, in_content)

    def _apply_action(self, ds, elem, action: str, shift_days: int, in_content: bool):
        tag = elem.tag
        vr = elem.VR
        if action == "X":
            del ds[tag]
        elif action == "Z":
            elem.value = [] if vr == "SQ" else None
        elif action == "D":
            if vr == "UI":
                elem.value = self._map_uid_value(elem.value)
            else:
                elem.value = _dummy(vr) if vr != "SQ" else []
        elif action == "U":
            if vr == "SQ":
                for item in elem.value or []:
                    self._walk(item, shift_days, in_content)
            else:
                elem.value = self._map_uid_value(elem.value)
        elif action == "SHIFT":
            if vr == "DA":
                elem.value = self._map_multi(elem.value,
                                             lambda v: self._shift_da(v, shift_days))
            elif vr == "DT":
                elem.value = self._map_multi(elem.value,
                                             lambda v: self._shift_da(v, shift_days))
            elif vr == "SQ":
                for item in elem.value or []:
                    self._walk(item, shift_days, in_content)
            # TM and other VRs in the date set: times are kept unchanged.
        else:  # "K" or "C" treated as keep
            if action == "C":
                # A "clean" we cannot do automatically: fall back to removal.
                del ds[tag]
                return
            if vr == "SQ":
                for item in elem.value or []:
                    self._walk(item, shift_days,
                               in_content or int(tag) == _CONTENT_SEQUENCE)

    def _map_uid_value(self, value):
        return self._map_multi(value, self.new_uid)

    @staticmethod
    def _map_multi(value, fn):
        if value is None:
            return value
        if isinstance(value, (list, tuple)) or type(value).__name__ == "MultiValue":
            return [fn(str(v)) for v in value]
        return fn(str(value))

    # ── private attributes ──────────────────────────────────────────────────
    def _clean_private(self, ds) -> None:
        keep_safe = self.opts.safe_private
        creators: dict[tuple[int, int], str] = {}
        for elem in ds:
            g, e = elem.tag.group, elem.tag.element
            if g & 1 and 0x0010 <= e <= 0x00FF:
                creators[(g, e)] = str(elem.value or "").strip().upper()
        used_blocks: set = set()
        for elem in list(ds):
            g, e = elem.tag.group, elem.tag.element
            if not g & 1:
                if elem.VR == "SQ" and elem.value:
                    for item in elem.value:
                        self._clean_private(item)
                continue
            if 0x0010 <= e <= 0x00FF:
                continue               # creators handled below
            block = (g, e >> 8)
            creator = creators.get(block)
            if keep_safe and creator is not None and (g, creator, e & 0xFF) in _SAFE_PRIVATE:
                used_blocks.add(block)
                continue
            del ds[elem.tag]
        for (g, e) in creators:
            if (g, e) not in used_blocks:
                tag = (g << 16) | e
                if tag in ds:
                    del ds[tag]
        # Group length / other odd-group leftovers (e.g. (gggg,0000), (gggg,0001-000F))
        for elem in list(ds):
            g, e = elem.tag.group, elem.tag.element
            if g & 1 and e < 0x0010:
                del ds[elem.tag]

    @staticmethod
    def _set_method(ds, methods: list[str], opts: DeidOptions) -> None:
        from pydicom.dataset import Dataset
        items = []
        seen = set()
        for m in methods:
            if m in seen or m not in OPTION_CODES:
                continue
            seen.add(m)
            code, meaning = OPTION_CODES[m]
            item = Dataset()
            item.CodeValue = code
            item.CodingSchemeDesignator = "DCM"
            item.CodeMeaning = meaning
            items.append(item)
        ds.DeidentificationMethodCodeSequence = items
        # LO, VM 1-n: one value per method, each within the 64-char limit.
        values = ["PACS Admin Tool relay"] + [
            OPTION_CODES[m][1][:64] for m in methods if m in OPTION_CODES]
        if opts.keep_descriptions:
            values.append("Study/series descriptions retained")
        ds.DeidentificationMethod = list(dict.fromkeys(values))


def _dummy(vr: str):
    if vr in ("DA",):
        return "19000101"
    if vr == "DT":
        return "19000101000000"
    if vr == "TM":
        return "000000"
    if vr in ("IS", "DS"):
        return "0"
    if vr == "AS":
        return "000D"
    if vr in ("US", "SS", "UL", "SL", "FL", "FD", "UV", "SV", "AT"):
        return 0
    if vr in ("OB", "OW", "OF", "OD", "OL", "OV", "UN"):
        return b""
    if vr == "UR":
        return ""
    if vr == "UI":
        return ""
    if vr == "PN":
        return _DUMMY_TEXT
    return _DUMMY_TEXT[:_VR_MAX_LEN.get(vr, 64)]


def _remove_groups(ds, groups) -> None:
    for elem in list(ds):
        if elem.tag.group in groups:
            del ds[elem.tag]
        elif elem.VR == "SQ" and elem.value:
            for item in elem.value:
                _remove_groups(item, groups)


def _derive_age(ds) -> str:
    """Patient's Age (AS) from birth date and study/acquisition date."""
    birth = str(getattr(ds, "PatientBirthDate", "") or "").strip()
    ref = ""
    for kw in ("StudyDate", "SeriesDate", "AcquisitionDate", "ContentDate"):
        ref = str(getattr(ds, kw, "") or "").strip()
        if ref:
            break
    try:
        b = date(int(birth[:4]), int(birth[4:6]), int(birth[6:8]))
        r = date(int(ref[:4]), int(ref[4:6]), int(ref[6:8]))
    except (ValueError, IndexError):
        return ""
    if r < b:
        return ""
    days = (r - b).days
    years = r.year - b.year - ((r.month, r.day) < (b.month, b.day))
    if years >= 2:
        return f"{min(years, 999):03d}Y"
    months = (r.year - b.year) * 12 + r.month - b.month - (r.day < b.day)
    if months >= 2:
        return f"{months:03d}M"
    if days >= 14:
        return f"{days // 7:03d}W"
    return f"{days:03d}D"
