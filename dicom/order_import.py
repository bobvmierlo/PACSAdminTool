"""Attach studies from outside to a worklist order.

They come from a CD, or are in the PACS already without an order ("missing
RIS"). In that case the result goes back as a new study and the original stays
where it is, for the PACS to clean up.

The images get the patient, accession number and, normally, the Study
Instance UID of the order. What was in the file before is kept in the
Original Attributes Sequence, so the change can be traced.

When a study moves to another Study Instance UID its series and images get new
UIDs too: an archive may already hold the originals, and one UID must not mean
two different objects. New UIDs are derived from the old ones, so importing
the same CD twice for one order gives the same objects and no duplicates.
"""

from __future__ import annotations

import copy
import hashlib
import os
import re
import unicodedata
from datetime import datetime

from pydicom import dcmread
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

MEDIA_DIRECTORY = "1.2.840.10008.1.3.10"

SUMMARY_TAGS = [
    "SOPClassUID", "SOPInstanceUID", "StudyInstanceUID", "SeriesInstanceUID", "Modality",
    "PatientName", "PatientID", "PatientBirthDate", "PatientSex", "StudyDate",
    "StudyDescription", "AccessionNumber", "InstitutionName", "SpecificCharacterSet",
]


# ── reading ──────────────────────────────────────────────────────────────────

def read_summary(path: str) -> dict | None:
    """What the import needs to know about a file; None if it is no image."""
    try:
        ds = dcmread(path, stop_before_pixels=True, specific_tags=SUMMARY_TAGS)
        if str(ds.file_meta.get("MediaStorageSOPClassUID", "")) == MEDIA_DIRECTORY:
            return None
        row = {k: " ".join(str(ds.get(k) or "").split()) for k in SUMMARY_TAGS}
    except Exception:
        return None
    return row if row["SOPInstanceUID"] and row["StudyInstanceUID"] else None


def group_studies(rows: list[dict]) -> list[dict]:
    """Studies in *rows*, each with its patient and number of series and images."""
    studies: dict[tuple, dict] = {}
    for r in rows:
        key = (r["StudyInstanceUID"], r["PatientID"], r["PatientName"], r["PatientBirthDate"])
        s = studies.setdefault(key, {
            "key": hashlib.sha256("\0".join(key).encode()).hexdigest()[:16],
            **{k: r[k] for k in ("StudyInstanceUID", "PatientName", "PatientID",
                                 "PatientBirthDate", "PatientSex", "StudyDate",
                                 "StudyDescription", "AccessionNumber", "InstitutionName")},
            "_series": set(), "_modalities": set(), "images": 0})
        s["_series"].add(r["SeriesInstanceUID"])
        s["_modalities"].add(r["Modality"])
        s["images"] += 1
        r["study_key"] = s["key"]
    out = []
    for s in studies.values():
        s["series"] = len(s.pop("_series"))
        s["modalities"] = sorted(m for m in s.pop("_modalities") if m)
        out.append(s)
    return sorted(out, key=lambda s: s["StudyDate"], reverse=True)


# ── comparing ────────────────────────────────────────────────────────────────

def _words(name: str) -> list[str]:
    """Comparable parts of a person name: no case, accents or punctuation."""
    text = unicodedata.normalize("NFKD", name.split("=")[0])
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    return re.findall(r"[^\W_]+", text)


def _family(name: str) -> set[str]:
    return {w for w in _words(name.partition("^")[0]) if len(w) > 2}


def compare(study: dict, order: dict) -> list[dict]:
    """Patient data side by side.

    result: "same", "similar" (a name that is written differently), "differs"
    or "unknown" (missing on one side). The patient ID of another hospital is
    normally different, so that alone is never "differs".
    """
    rows = []

    def add(field, result):
        rows.append({"field": field, "file": study.get(field, ""),
                     "order": order.get(field, ""), "result": result})

    a, b = study.get("PatientName", ""), order.get("PatientName", "")
    if not _words(a) or not _words(b):
        add("PatientName", "unknown")
    elif sorted(_words(a)) == sorted(_words(b)):
        add("PatientName", "same")
    else:
        # Maiden names, initials instead of first names, a missing prefix.
        add("PatientName", "similar" if _family(a) & _family(b) else "differs")
    for field in ("PatientBirthDate", "PatientSex"):
        a, b = (re.sub(r"\W", "", str(d.get(field, ""))).upper() for d in (study, order))
        known = a and b and not (field == "PatientSex" and "U" in (a, b))
        add(field, "unknown" if not known else "same" if a == b else "differs")
    same_id = study.get("PatientID", "").strip() == order.get("PatientID", "").strip()
    add("PatientID", "same" if same_id else "unknown")
    return rows


def mismatch(rows: list[dict]) -> bool:
    """True when this may be another patient: something contradicts, or
    neither name nor date of birth could confirm it."""
    results = {r["field"]: r["result"] for r in rows}
    return "differs" in results.values() or (
        results["PatientName"] == "unknown" or results["PatientBirthDate"] == "unknown")


# ── changing ─────────────────────────────────────────────────────────────────

_CLEAR = ("IssuerOfPatientID", "IssuerOfPatientIDQualifiersSequence",
          "IssuerOfAccessionNumberSequence")


def derive_uid(old: str, study_uid: str) -> str:
    """The UID an object gets inside *study_uid*; always the same one."""
    digest = hashlib.sha256(f"{study_uid}\0{old}".encode()).digest()
    return f"2.25.{int.from_bytes(digest[:16], 'big')}"


def _use_unicode(ds) -> None:
    """Re-encode the whole object as UTF-8."""
    ds.decode()
    for elem in ds.iterall():
        if elem.VR == "SQ":
            for item in elem.value or []:
                if "SpecificCharacterSet" in item:
                    del item.SpecificCharacterSet
    ds.SpecificCharacterSet = "ISO_IR 192"


def _remap(ds, mapping: dict[str, str]) -> None:
    for elem in ds.iterall():
        if elem.VR != "UI" or not elem.value:
            continue
        values = [elem.value] if isinstance(elem.value, str) else list(elem.value)
        new = [mapping.get(str(v), v) for v in values]
        if new != values:
            elem.value = new if len(new) > 1 else new[0]
    if "MediaStorageSOPInstanceUID" in ds.file_meta:
        ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID


def attach(ds, order: dict, uid_map: dict[str, str] | None, *, modified_by: str,
           now: datetime | None = None) -> None:
    """Give *ds* the identity of *order*.

    uid_map holds the new UID for every study, series and image in the import
    (so references between them stay right); None keeps all UIDs.
    """
    new = {
        "PatientName": order.get("PatientName", ""), "PatientID": order.get("PatientID", ""),
        "PatientBirthDate": order.get("PatientBirthDate", ""),
        "PatientSex": order.get("PatientSex", ""),
        "AccessionNumber": order.get("Accession", ""),
    }
    # Only when the order has them; empty would throw information away.
    for keyword, value in (("StudyDescription", order.get("Procedure")),
                           ("ReferringPhysicianName", order.get("ReferringPhysicianName"))):
        if value:
            new[keyword] = value

    text = "".join([*new.values(), order.get("StepDescription", ""),
                    order.get("Procedure", "")])
    charset = ds.get("SpecificCharacterSet") or ""
    if not text.isascii() and charset != "ISO_IR 192":
        _use_unicode(ds)

    original = Dataset()
    for keyword in [*new, *_CLEAR, *(["StudyInstanceUID", "SeriesInstanceUID", "SOPInstanceUID"]
                                     if uid_map else [])]:
        if keyword in ds and ds[keyword].value not in (None, "", new.get(keyword)):
            original[keyword] = ds[keyword]
    earlier = list(ds.get("OriginalAttributesSequence") or [])
    if uid_map:
        # Without the history: that must keep showing the old UIDs. The copy
        # in *original* shares its elements with ds, so that is detached too.
        original = copy.deepcopy(original)
        if "OriginalAttributesSequence" in ds:
            del ds.OriginalAttributesSequence
        _remap(ds, uid_map)
    for keyword, value in new.items():
        setattr(ds, keyword, value)
    for keyword in _CLEAR:
        if keyword in ds:
            del ds[keyword]

    request = Dataset()
    for keyword, key in (("AccessionNumber", "Accession"),
                         ("StudyInstanceUID", "StudyInstanceUID"),
                         ("RequestedProcedureID", "RequestedProcedureID"),
                         ("RequestedProcedureDescription", "Procedure"),
                         ("ScheduledProcedureStepID", "StepID"),
                         ("ScheduledProcedureStepDescription", "StepDescription")):
        if order.get(key):
            setattr(request, keyword, order[key])
    if len(request):
        ds.RequestAttributesSequence = Sequence([request])
    if len(original):
        record = Dataset()
        record.ModifiedAttributesSequence = Sequence([original])
        record.AttributeModificationDateTime = (now or datetime.now()).strftime("%Y%m%d%H%M%S")
        record.ModifyingSystem = modified_by
        record.SourceOfPreviousValues = str(ds.get("InstitutionName") or "")[:64]
        record.ReasonForTheAttributeModification = "COERCE"
        earlier.append(record)
    if earlier:
        ds.OriginalAttributesSequence = Sequence(earlier)


def uid_mapping(rows: list[dict], study_uid: str) -> dict[str, str]:
    """New UIDs for the studies, series and images in *rows*."""
    mapping = {}
    for r in rows:
        for keyword in ("SeriesInstanceUID", "SOPInstanceUID"):
            if r[keyword]:
                mapping[r[keyword]] = derive_uid(r[keyword], study_uid)
    for r in rows:
        mapping[r["StudyInstanceUID"]] = study_uid
    return mapping


def study_uid_for(order: dict, rows: list[dict]) -> str:
    """The order's Study Instance UID, or a fixed one derived from the order."""
    if order.get("StudyInstanceUID"):
        return order["StudyInstanceUID"]
    number = order.get("Accession") or order.get("RequestedProcedureID")
    return derive_uid(number or rows[0]["StudyInstanceUID"], f"order\0{order['PatientID']}")


def convert_file(source: str, target: str, order: dict, uid_map, modified_by: str) -> None:
    from . import save_dataset
    ds = dcmread(source)
    attach(ds, order, uid_map, modified_by=modified_by)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    save_dataset(ds, target)
