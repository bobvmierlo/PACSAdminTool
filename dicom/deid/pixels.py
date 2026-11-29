"""Burned-in annotation handling: signature matching, risk detection, blackout.

A *signature* (CTP DicomPixelAnonymizer format) pairs a condition on the
DICOM header with the pixel regions that hold patient data on that device's
screen layout. The first matching signature wins; site rules are checked
before the built-in library so a site can override a built-in entry.

Images that are likely to carry burned-in text but match no signature are
reported as *risky*: the relay quarantines them (or, if configured, forwards
them with a warning) instead of silently sending patient data on.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .conditions import ConditionError, parse_condition

__all__ = [
    "Signature", "ScriptError", "parse_script", "builtin_signatures",
    "find_signature", "assess_risk", "apply_blackout", "PixelCleanError",
    "suggest_condition",
]


class ScriptError(ValueError):
    """Syntax error in a signature script (with a 1-based line number)."""

    def __init__(self, line: int, message: str):
        super().__init__(f"line {line}: {message}")
        self.line = line
        self.message = message


class PixelCleanError(RuntimeError):
    """Pixel data could not be decoded/blacked out — the image must not leave."""


@dataclass
class Signature:
    name: str
    condition: object            # conditions.Condition
    regions: list                # [(left, top, width, height), ...]
    source: str = "builtin"      # "builtin" or "site"
    line: int = 0

    def to_dict(self) -> dict:
        return {"name": self.name, "condition": self.condition.source,
                "regions": [list(r) for r in self.regions],
                "source": self.source, "line": self.line}


# CTP: a negative left/top is measured from the right/bottom edge.
_REGION_RE = re.compile(r"\s*\(\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)")


def parse_script(text: str, source: str = "site") -> list[Signature]:
    """Parse a CTP DicomPixelAnonymizer script into signatures.

    Raises ScriptError for an unbalanced brace, an invalid condition or a
    signature without regions.
    """
    text = text or ""
    sigs: list[Signature] = []
    pos = 0
    last_comment = ""
    while True:
        start = text.find("{", pos)
        if start < 0:
            break
        # The line before the brace (ignoring rulers) names the signature.
        preceding = text[pos:start]
        for raw in preceding.splitlines():
            line = raw.strip()
            if line and not set(line) <= set("*-=_ "):
                last_comment = line
        line_no = text.count("\n", 0, start) + 1
        end = text.find("}", start)
        if end < 0:
            raise ScriptError(line_no, "'{' without a closing '}'")
        nested = text.find("{", start + 1)
        if 0 <= nested < end:
            raise ScriptError(line_no, "'{' inside a condition — missing '}'?")
        cond_src = " ".join(text[start + 1:end].split())
        try:
            condition = parse_condition(cond_src)
        except ConditionError as exc:
            raise ScriptError(line_no, str(exc))
        regions = []
        p = end + 1
        while True:
            m = _REGION_RE.match(text, p)
            if not m:
                break
            regions.append(tuple(int(v) for v in m.groups()))
            p = m.end()
        if not regions:
            raise ScriptError(line_no, "signature has no (left,top,width,height) regions")
        sigs.append(Signature(last_comment or f"Signature at line {line_no}",
                              condition, regions, source, line_no))
        pos = p
    return sigs


_BUILTIN_CACHE: list[Signature] | None = None


def builtin_signatures() -> list[Signature]:
    global _BUILTIN_CACHE
    if _BUILTIN_CACHE is None:
        from .pixel_library import CTP_PIXEL_SCRIPT
        _BUILTIN_CACHE = parse_script(CTP_PIXEL_SCRIPT, source="builtin")
    return _BUILTIN_CACHE


def find_signature(ds, site_signatures: list[Signature] | None = None,
                   use_builtin: bool = True) -> Signature | None:
    """Return the first signature matching *ds* (site rules first)."""
    candidates = list(site_signatures or [])
    if use_builtin:
        candidates += builtin_signatures()
    for sig in candidates:
        try:
            if sig.condition.matches(ds):
                return sig
        except Exception:
            continue
    return None


# ── Risk detection ───────────────────────────────────────────────────────────

# Secondary capture and video/photo SOP classes are screen grabs or camera
# images: burned-in text (or a face) is the norm, not the exception.
#   1.2.840.10008.5.1.4.1.1.7*      Secondary Capture family (incl. multi-frame)
#   1.2.840.10008.5.1.4.1.1.77.1.*  VL endoscopic / microscopic / photographic (+ video)
# Ultrasound is covered by its modality (unless the device states
# BurnedInAnnotation NO).
_RISKY_MODALITIES = {"US", "IVUS", "ES", "XC", "GM", "SM", "OT", "DOC", "OP", "OPT"}
_RISKY_IMAGE_TYPES = ("SCREEN SAVE", "SCREENSAVE", "DOSE", "SCREEN_SAVE", "REPORT")
_RISKY_DESCRIPTIONS = re.compile(
    r"dose|patient\s*protocol|screen\s*save|screen\s*capture|report|exam\s*protocol",
    re.IGNORECASE)


def _s(ds, keyword) -> str:
    v = getattr(ds, keyword, "")
    if v is None:
        return ""
    if isinstance(v, (list, tuple)) or type(v).__name__ == "MultiValue":
        return "\\".join(str(x) for x in v)
    return str(v)


def assess_risk(ds) -> str | None:
    """Return why *ds* probably holds burned-in patient data, or None.

    Order matters: an explicit BurnedInAnnotation=YES always counts; an
    explicit NO is trusted except for screen captures and camera images,
    which devices routinely mislabel.
    """
    if "PixelData" not in ds and "FloatPixelData" not in ds and \
            "DoubleFloatPixelData" not in ds:
        return None
    burned = _s(ds, "BurnedInAnnotation").strip().upper()
    sop = _s(ds, "SOPClassUID").strip()
    modality = _s(ds, "Modality").strip().upper()
    if burned == "YES":
        return "BurnedInAnnotation is YES"
    if sop.startswith("1.2.840.10008.5.1.4.1.1.7"):
        return "secondary capture (screen capture)"
    if sop.startswith("1.2.840.10008.5.1.4.1.1.77.1."):
        return "visible-light photo/endoscopy/video image"
    if burned == "NO":
        return None
    if modality in _RISKY_MODALITIES:
        return f"modality {modality} usually carries burned-in text"
    image_type = _s(ds, "ImageType").upper()
    for marker in _RISKY_IMAGE_TYPES:
        if marker in image_type:
            return f"ImageType contains {marker}"
    desc = _s(ds, "SeriesDescription")
    if _RISKY_DESCRIPTIONS.search(desc):
        return f"series description '{desc}' suggests a dose/report screen"
    return None


def suggest_condition(ds) -> str:
    """A starting condition for a new site rule, built from *ds*'s header."""
    parts = []

    def quote(v: str) -> str:
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'

    modality = _s(ds, "Modality").strip()
    if modality:
        parts.append(f"Modality.equals({quote(modality)})")
    manufacturer = _s(ds, "Manufacturer").strip()
    if manufacturer:
        parts.append(f"Manufacturer.containsIgnoreCase({quote(manufacturer)})")
    model = _s(ds, "ManufacturerModelName").strip()
    if model:
        parts.append(f"ManufacturerModelName.containsIgnoreCase({quote(model)})")
    for kw in ("Rows", "Columns"):
        v = _s(ds, kw).strip()
        if v:
            parts.append(f"{kw}.equals({quote(v)})")
    return " *\n  ".join(parts) or "true."


# ── Blackout ─────────────────────────────────────────────────────────────────

def apply_blackout(ds, regions: list) -> int:
    """Fill *regions* with black in every frame of *ds*, in place.

    Compressed pixel data is decoded and stored uncompressed afterwards
    (Explicit VR Little Endian); the original encoding cannot be kept because
    re-encoding lossy data would degrade the rest of the image. Returns the
    number of regions that intersected the image.

    Raises PixelCleanError when the pixel data cannot be decoded, so the
    caller can keep the image back instead of sending it unchanged.
    """
    try:
        import numpy as np
        from pydicom.uid import ExplicitVRLittleEndian
    except ImportError as exc:  # pragma: no cover
        raise PixelCleanError(f"numpy is required for pixel blackout ({exc})")

    if "PixelData" not in ds:
        raise PixelCleanError("no PixelData to clean")
    fm = getattr(ds, "file_meta", None)
    ts = getattr(fm, "TransferSyntaxUID", None) if fm is not None else None

    from dicom.video import is_video_transfer_syntax
    if ts is not None and is_video_transfer_syntax(str(ts)):
        raise PixelCleanError("pixel data is an MPEG/HEVC video stream; "
                              "burned-in text in video cannot be blacked out")
    if int(getattr(ds, "BitsAllocated", 8) or 8) == 1:
        raise PixelCleanError("1-bit pixel data is not supported for blackout")

    try:
        if ts is not None and ts.is_compressed:
            # Converts YBR JPEG data to RGB and updates Photometric
            # Interpretation / Transfer Syntax to match the stored result.
            ds.decompress(as_rgb=True)
        arr = ds.pixel_array
    except Exception as exc:
        raise PixelCleanError(f"pixel data could not be decoded "
                              f"({getattr(ts, 'name', ts)}): {exc}")

    arr = np.array(arr, copy=True)
    rows = int(ds.Rows)
    cols = int(ds.Columns)
    frames = int(getattr(ds, "NumberOfFrames", 1) or 1)
    samples = int(getattr(ds, "SamplesPerPixel", 1) or 1)

    # Normalise to (frames, rows, cols, samples) for one code path.
    view = arr
    if frames == 1:
        view = view[np.newaxis, ...]
    if samples == 1:
        view = view[..., np.newaxis]
    if view.shape[1] != rows or view.shape[2] != cols:
        raise PixelCleanError(f"unexpected pixel array shape {arr.shape}")

    photometric = str(getattr(ds, "PhotometricInterpretation", "")).upper()
    if photometric == "MONOCHROME1":
        fill = view.max()        # MONOCHROME1: high values are displayed black
    elif photometric == "MONOCHROME2":
        fill = view.min()
    else:
        fill = 0

    hit = 0
    for left, top, width, height in regions:
        left, top = int(left), int(top)
        if left < 0:
            left += cols       # CTP: negative offsets count from the right/bottom
        if top < 0:
            top += rows
        x0, y0 = max(0, left), max(0, top)
        x1, y1 = min(cols, left + int(width)), min(rows, top + int(height))
        if x1 <= x0 or y1 <= y0:
            continue
        view[:, y0:y1, x0:x1, :] = fill
        hit += 1

    out = view
    if samples == 1:
        out = out[..., 0]
    if frames == 1:
        out = out[0]
    out = np.ascontiguousarray(out)
    out = out.astype(out.dtype.newbyteorder("<"), copy=False)
    data = out.tobytes()
    if len(data) % 2:
        data += b"\x00"
    ds.PixelData = data
    if "PixelData" in ds:
        ds["PixelData"].VR = "OB" if int(getattr(ds, "BitsAllocated", 8)) <= 8 else "OW"
    if samples > 1:
        ds.PlanarConfiguration = 0
    if fm is not None and str(getattr(fm, "TransferSyntaxUID", "")) not in (
            "1.2.840.10008.1.2", "1.2.840.10008.1.2.1"):
        fm.TransferSyntaxUID = ExplicitVRLittleEndian
    return hit
