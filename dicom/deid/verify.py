"""Look for the original patient in a de-identified object.

A profile removes attributes it knows about. It cannot know that somebody
typed the patient's name in a series description, or that a vendor repeats the
Patient ID in an attribute of its own. So after de-identification:

1. ``collect_identifiers`` — run on the *original* dataset — lists what must
   be gone: names, IDs, accession number, birth date and instance UIDs;
2. ``mask_identifiers`` blanks whatever is still found in text;
3. ``find_identifiers`` / ``verify_file`` searches the written result again.
   Anything it reports means the object must not leave the building.

Reports name the attribute, never the value that was found.

Pixel data is not searched: text burned into an image is a separate problem
(see dicom.deid.pixels), and neither are compressed streams inside documents.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from pydicom.datadict import tag_for_keyword

from dicom.deid import ps315

__all__ = ["Identifiers", "collect_identifiers", "mask_identifiers", "find_identifiers",
           "verify_file", "remap_uids"]

MASK = "***"
_STANDARD_UID_ROOT = "1.2.840.10008."

_TEXT_VRS = {"AE", "CS", "LO", "LT", "PN", "SH", "ST", "UC", "UR", "UT"}
_BYTES_VRS = {"OB", "UN"}

# Values shorter than this occur by accident; they only count when a name
# element is exactly that value.
_MIN_LEN = 4
_MIN_BYTES_LEN = 6
_MAX_BINARY = 64 * 1024 * 1024

# A surname can also be an ordinary word or a manufacturer. In these
# attributes a single name word proves nothing.
_NOT_FREE_TEXT = {
    "CodeMeaning", "CodeValue", "LongCodeValue", "URNCodeValue", "CodingSchemeDesignator",
    "Manufacturer", "ManufacturerModelName", "SoftwareVersions", "ConversionType",
    "DeidentificationMethod", "SpecificCharacterSet",
}

_UID_TAGS = {int(key, 16) for key, _name, action, _opts in ps315.PROFILE
             if action == "U" and "x" not in key and key != "private"}


def _fold(text: str) -> str:
    """Lower case without accents, one output character per input character."""
    out = []
    for ch in text:
        base = unicodedata.normalize("NFKD", ch)[:1].lower()[:1]
        out.append(base or ch)
    return "".join(out)


def _bounded(pattern: str) -> str:
    # A letter or digit on either side means it is part of something else.
    return rf"(?<![^\W_]){pattern}(?![^\W_])"


@dataclass
class Identifiers:
    """What to look for. Build it with collect_identifiers()."""
    strong: list = field(default_factory=list)       # compiled patterns, any text
    weak: list = field(default_factory=list)         # single name words, free text only
    exact_names: set = field(default_factory=set)    # short names, whole value only
    uids: set = field(default_factory=set)
    literals: list = field(default_factory=list)     # compiled bytes patterns
    ignore: set = field(default_factory=set)         # replacement values

    def __bool__(self) -> bool:
        return bool(self.strong or self.weak or self.exact_names or self.uids)


def _values(ds, keyword: str) -> list[str]:
    try:
        value = ds.get(keyword)
    except Exception:
        return []
    if value is None or value == "":
        return []
    many = type(value).__name__ == "MultiValue" or isinstance(value, (list, tuple))
    return [str(v).strip() for v in (value if many else [value]) if str(v).strip()]


def _date_forms(value: str) -> list[str]:
    if not re.fullmatch(r"\d{8}", value):
        return []
    y, m, d = value[:4], value[4:6], value[6:]
    forms = [value]
    for sep in ("-", "/", "."):
        forms += [f"{d}{sep}{m}{sep}{y}", f"{y}{sep}{m}{sep}{d}"]
    return forms


def collect_identifiers(ds, *, keep=(), uids: bool = True, replacements=()) -> Identifiers:
    """The identifying values of *ds*, before it is de-identified.

    keep: tags (int) the user chose to leave in the result; their values are
    not searched for. uids: False when the original UIDs are kept.
    replacements: values that are written on purpose (new name, new ID). A
    needle that is part of a replacement cannot be told apart from it.
    """
    ids = Identifiers(ignore={str(r).strip() for r in replacements if str(r).strip()})
    replaced = [_fold(r) for r in ids.ignore]
    seen: set = set()

    def usable(text: str, minimum: int = _MIN_LEN) -> bool:
        key = _fold(text)
        if len(text) < minimum or key in seen:
            return False
        if any(re.search(_bounded(re.escape(key)), r) for r in replaced):
            return False
        seen.add(key)
        return True

    def strong(text: str) -> None:
        ids.strong.append(re.compile(_bounded(re.escape(_fold(text)))))
        literal(text)

    def literal(text: str) -> None:
        if len(text) < _MIN_BYTES_LEN:
            return
        for raw in {text.encode("utf-8", "ignore"), text.encode("latin-1", "ignore")}:
            if len(raw) >= _MIN_BYTES_LEN:
                ids.literals.append(re.compile(
                    rb"(?<![0-9A-Za-z])" + re.escape(raw) + rb"(?![0-9A-Za-z])", re.I))

    keep = {int(t) for t in keep}

    def source(keyword: str) -> list[str]:
        return [] if tag_for_keyword(keyword) in keep else _values(ds, keyword)

    id_values = _values(ds, "PatientID") + source("OtherPatientIDs")
    if tag_for_keyword("OtherPatientIDsSequence") not in keep:
        for item in ds.get("OtherPatientIDsSequence") or []:
            id_values += _values(item, "PatientID")
    id_values += source("AccessionNumber")
    for value in id_values:
        if usable(value):
            strong(value)
    for value in source("PatientBirthDate"):
        for form in _date_forms(value):
            if usable(form):
                ids.strong.append(re.compile(_bounded(re.escape(form))))

    for name in _values(ds, "PatientName") + source("OtherPatientNames") \
            + source("PatientBirthName"):
        for group in name.split("="):
            _add_name(ids, group, usable, literal)

    if uids:
        for kw in ("StudyInstanceUID", "SeriesInstanceUID", "SOPInstanceUID",
                   "FrameOfReferenceUID"):
            for uid in _values(ds, kw):
                if not uid.startswith(_STANDARD_UID_ROOT) and usable(uid):
                    ids.uids.add(uid)
                    strong(uid)
    return ids


def _add_name(ids: Identifiers, name: str, usable, literal) -> None:
    parts = [p.strip() for p in name.split("^")]
    family = parts[0]
    given = parts[1].split()[0] if len(parts) > 1 and parts[1] else ""
    if family and given and usable(f"{family} {given}", 3):
        f, g = re.escape(_fold(family)), re.escape(_fold(given))
        gap = r"[\s,.^_\-]+"
        ids.strong += [re.compile(_bounded(p)) for p in (
            f + gap + g, g + gap + f,
            re.escape(_fold(given[0])) + r"[.\s^_]+" + f)]
        literal(f"{family}^{given}")
    for part in parts:
        words = [part] + re.split(r"[\s,\-]+", part)
        for word in dict.fromkeys(w.strip(" .'") for w in words):
            if not word or not any(c.isalpha() for c in word):
                continue
            if len(word) >= _MIN_LEN:
                if usable(word):
                    ids.weak.append(re.compile(_bounded(re.escape(_fold(word)))))
            elif part is family and word == family and usable(word, 2):
                ids.exact_names.add(_fold(word))


# ── searching ────────────────────────────────────────────────────────────────

def _spans(text: str, keyword: str, vr: str, ids: Identifiers) -> list[tuple[int, int]]:
    """Where *text* contains an identifier."""
    if text.strip() in ids.ignore:
        return []
    folded = _fold(text)
    spans = [m.span() for p in ids.strong for m in p.finditer(folded)]
    if vr != "CS" and keyword not in _NOT_FREE_TEXT:
        spans += [m.span() for p in ids.weak for m in p.finditer(folded)]
        if vr != "AE" and folded.strip(" ^") in ids.exact_names:
            spans.append((0, len(text)))
    return spans


def _mask(text: str, spans: list[tuple[int, int]], vr: str) -> str:
    if vr == "CS":
        return "REMOVED"       # a code string may not contain asterisks
    out, pos = [], 0
    for start, end in sorted(spans):
        if start >= pos:
            out += [text[pos:start], MASK]
        pos = max(pos, end)
    return "".join(out) + text[pos:]


def _in_bytes(raw, ids: Identifiers) -> bool:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > _MAX_BINARY:
        return False
    return any(p.search(raw) for p in ids.literals)


def _label(elem_or_tag, keyword: str = "") -> str:
    tag = getattr(elem_or_tag, "tag", elem_or_tag)
    text = f"({tag.group:04X},{tag.element:04X})"
    return f"{keyword} {text}" if keyword else text


def _text_values(value) -> list[str]:
    if value is None:
        return []
    if type(value).__name__ == "MultiValue" or isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [str(value)]


def _visit(ds, ids: Identifiers, fix: bool, path: str, found: list[str]) -> None:
    for tag in sorted(ds.keys()):
        if tag.group == 0x7FE0:
            continue
        try:
            elem = ds[tag]
            value, vr, keyword = elem.value, elem.VR, elem.keyword
        except Exception:
            # Not decodable, so not maskable either: judge the raw bytes.
            raw = getattr(ds.get_item(tag), "value", b"")
            if _in_bytes(raw, ids):
                found.append(path + _label(tag))
                if fix:
                    del ds[tag]
            continue
        label = path + _label(tag, keyword)
        if vr == "SQ":
            for item in value or []:
                _visit(item, ids, fix, label + " > ", found)
        elif vr == "UI":
            if any(v in ids.uids for v in _text_values(value)):
                found.append(label)
        elif vr in _TEXT_VRS:
            texts = _text_values(value)
            spans = [_spans(t, keyword, vr, ids) for t in texts]
            if any(spans):
                found.append(label)
                if fix:
                    new = [_mask(t, s, vr) if s else t for t, s in zip(texts, spans)]
                    elem.value = new if len(new) > 1 else new[0]
        elif vr in _BYTES_VRS and _in_bytes(value, ids):
            found.append(label)
            if fix and (vr == "UN" or tag.is_private):
                del ds[tag]


def find_identifiers(ds, ids: Identifiers) -> list[str]:
    """Attributes of *ds* that still contain one of *ids* (names only)."""
    found: list[str] = []
    fm = getattr(ds, "file_meta", None)
    if fm is not None:
        _visit(fm, ids, False, "", found)
    _visit(ds, ids, False, "", found)
    return list(dict.fromkeys(found))


def mask_identifiers(ds, ids: Identifiers) -> list[str]:
    """Blank *ids* in the text of *ds*; returns the attributes it touched.

    UIDs and embedded documents cannot be blanked: they are left for
    find_identifiers to report.
    """
    found: list[str] = []
    _visit(ds, ids, True, "", found)
    remaining = set(find_identifiers(ds, ids))
    return [f for f in dict.fromkeys(found) if f not in remaining]


def verify_file(source, ids: Identifiers) -> list[str]:
    """Read a written result back and search it; see find_identifiers()."""
    import pydicom
    options = {"defer_size": 1024 * 1024} if isinstance(source, str) else {}
    return find_identifiers(pydicom.dcmread(source, **options), ids)


# ── UIDs ─────────────────────────────────────────────────────────────────────

def remap_uids(ds, mapping: dict, new_uid) -> None:
    """Replace every instance UID in *ds*, also in references and sequences.

    mapping: old -> new, shared by all files of a batch so that references
    between them stay intact. new_uid: callable returning a fresh UID.
    """
    def convert(uid: str, known_only: bool) -> str:
        uid = uid.strip().rstrip("\x00")
        if not uid or uid.startswith(_STANDARD_UID_ROOT):
            return uid
        if uid not in mapping:
            if known_only:
                return uid
            mapping[uid] = new_uid()
        return mapping[uid]

    def walk(item, known_only: bool) -> None:
        for tag in list(item.keys()):
            if tag.group == 0x7FE0:
                continue
            try:
                elem = item[tag]
                value, vr = elem.value, elem.VR
            except Exception:
                continue
            if vr == "SQ":
                for sub in value or []:
                    walk(sub, known_only)
            elif vr == "UI" and value and (known_only or int(tag) in _UID_TAGS):
                new = [convert(v, known_only) for v in _text_values(value)]
                elem.value = new if len(new) > 1 else new[0]

    walk(ds, False)
    # Second pass: a UID we just replaced may also sit in an attribute the
    # standard does not list, e.g. a private one.
    walk(ds, True)
    fm = getattr(ds, "file_meta", None)
    if fm is not None and "MediaStorageSOPInstanceUID" in fm and "SOPInstanceUID" in ds:
        fm.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
