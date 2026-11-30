"""Import RSNA CTP configurations as relay pipelines.

Input is a bundle of files — a CTP ``config.xml`` plus the scripts it refers
to, uploaded separately or as one ZIP (e.g. the whole CTP folder). Each CTP
``<Pipeline>`` with a DicomImportService becomes a relay pipeline proposal:

    DicomImportService   → port, accepted called/calling AE titles and hosts
    DicomFilter          → filter condition (same expression language)
    DicomPixelAnonymizer → site blackout rules (same signature format)
    DicomAnonymizer      → identity mode, dates, UIDs, private tags, keeps,
                           removals, clinical trial attributes
    lookup table         → study number registry (pseudonymisation)
    DicomExportService   → destination (an existing or new Remote AE preset)

The relay always starts from the DICOM PS3.15 Basic Profile; CTP choices are
mapped onto it, never used to weaken it silently. Everything that cannot be
reproduced exactly is listed in the per-pipeline report, so an administrator
reviews the result before anything is saved. Nothing here writes to disk.
"""

from __future__ import annotations

import copy
import io
import posixpath
import re
import zipfile
import xml.etree.ElementTree as ET

__all__ = ["ImportError_", "expand_bundle", "analyse_bundle", "parse_anonymizer_script",
           "parse_lookup_table"]


class ImportError_(ValueError):
    """The bundle cannot be imported at all (e.g. no config.xml)."""


_MAX_TOTAL = 64 * 1024 * 1024
_MAX_FILES = 5000
_SR_SUFFIX = ".stdstages."


# ── File bundle ──────────────────────────────────────────────────────────────

def _norm(path: str) -> str:
    p = posixpath.normpath(path.replace("\\", "/")).lstrip("/")
    return "" if p.startswith("..") else p


def expand_bundle(files: list[tuple[str, bytes]]) -> dict[str, bytes]:
    """{path: content}; ZIP archives are unpacked (with size limits)."""
    out: dict[str, bytes] = {}
    total = 0
    for name, data in files:
        if name.lower().endswith(".zip") or data[:4] == b"PK\x03\x04":
            try:
                zf = zipfile.ZipFile(io.BytesIO(data))
            except zipfile.BadZipFile:
                raise ImportError_(f"{name} is not a valid ZIP file")
            for info in zf.infolist():
                if info.is_dir():
                    continue
                p = _norm(info.filename)
                # Only text-like CTP files are of interest; skip DICOM data,
                # jars and other bulk content in a full CTP folder.
                if not p or not re.search(r"\.(xml|script|properties|txt|lut)$", p, re.I):
                    continue
                total += info.file_size
                if total > _MAX_TOTAL or len(out) >= _MAX_FILES:
                    raise ImportError_("the ZIP is too large to import (limit 64 MB of "
                                       "configuration and script files)")
                out[p] = zf.read(info)
        else:
            p = _norm(name) or name
            total += len(data)
            if total > _MAX_TOTAL:
                raise ImportError_("the upload is too large (limit 64 MB)")
            out[p] = data
    return out


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", "replace")


class _Resolver:
    """Find a file referenced from config.xml (relative to the CTP folder)."""

    def __init__(self, files: dict[str, bytes], config_path: str):
        self.files = files
        self.base = posixpath.dirname(config_path)
        self.by_name: dict[str, list[str]] = {}
        for p in files:
            self.by_name.setdefault(posixpath.basename(p).lower(), []).append(p)

    def get(self, ref: str) -> tuple[str | None, str | None]:
        if not ref:
            return None, None
        ref_n = _norm(ref)
        for cand in (posixpath.join(self.base, ref_n) if self.base else ref_n, ref_n):
            if cand in self.files:
                return cand, _decode(self.files[cand])
        # Same relative tail anywhere in the bundle, else same file name.
        tails = [p for p in self.files if p.endswith("/" + ref_n) or p == ref_n]
        if not tails:
            tails = self.by_name.get(posixpath.basename(ref_n).lower(), [])
        if len(tails) >= 1:
            tails.sort(key=len)
            return tails[0], _decode(self.files[tails[0]])
        return None, None


# ── Anonymizer script ────────────────────────────────────────────────────────

def parse_anonymizer_script(text: str) -> dict:
    """Parse a CTP DicomAnonymizer script (XML or the older properties form).

    Returns {"params": {}, "elements": {tag: (enabled, script, name)},
             "keep_groups": set[int], "keep": set[str], "remove": set[str]}.
    Keep/remove sets hold the enabled global commands (e.g. "privategroups",
    "safeprivateelements", "curves", "overlays", "unspecifiedelements").
    """
    res = {"params": {}, "elements": {}, "keep_groups": set(), "keep": set(), "remove": set()}
    stripped = text.lstrip()
    if stripped.startswith("<"):
        try:
            root = ET.fromstring(stripped)
        except ET.ParseError as exc:
            raise ImportError_(f"anonymizer script is not valid XML: {exc}")
        for el in root:
            tag = el.tag.lower()
            t = (el.get("t") or "").strip()
            enabled = (el.get("en") or "T").upper().startswith("T")
            body = (el.text or "").strip()
            if tag == "p":
                res["params"][t.upper()] = body
            elif tag == "e" and re.fullmatch(r"[0-9A-Fa-f]{8}", t):
                res["elements"][int(t, 16)] = (enabled, body, el.get("n") or "")
            elif tag == "k" and enabled:
                if re.fullmatch(r"[0-9A-Fa-f]{4}", t):
                    res["keep_groups"].add(int(t, 16))
                else:
                    res["keep"].add(t.lower())
            elif tag == "r" and enabled:
                res["remove"].add(t.lower())
        return res
    # Properties form: param.X = v / set.[gggg,eeee]Name = script /
    # keep.group18 = label / remove.privategroups = label; '#' disables a line.
    for raw in text.splitlines():
        line = raw.strip()
        enabled = True
        if line.startswith("#"):
            enabled = False
            line = line.lstrip("#").strip()
        if not line or line.startswith("!") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        kl = key.lower()
        if kl.startswith("param.") and enabled:
            res["params"][key[6:].upper()] = value
        elif kl.startswith("set."):
            m = re.match(r"set\.[\[(]?([0-9A-Fa-f]{4})\s*,?\s*([0-9A-Fa-f]{4})[\])]?(.*)", key, re.I)
            if m:
                res["elements"][int(m.group(1) + m.group(2), 16)] = (enabled, value,
                                                                    m.group(3).strip())
        elif kl.startswith("keep.") and enabled:
            g = re.fullmatch(r"keep\.group([0-9A-Fa-f]+)", kl)
            if g:
                res["keep_groups"].add(int(g.group(1), 16))
            else:
                res["keep"].add(kl[5:])
        elif kl.startswith("remove.") and enabled:
            res["remove"].add(kl[7:])
    return res


def parse_lookup_table(text: str) -> dict[str, dict[str, str]]:
    """{keyType: {original: replacement}} from a CTP lookup table."""
    out: dict[str, dict[str, str]] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#!":
            continue
        # Java properties: the first unescaped '=' or ':' separates key and value.
        m = re.match(r"((?:\\.|[^=:\\])*)\s*[=:]\s*(.*)", line)
        if not m:
            continue
        key = re.sub(r"\\(.)", r"\1", m.group(1)).strip()
        value = re.sub(r"\\(.)", r"\1", m.group(2)).strip()
        if "/" not in key:
            continue
        ktype, _, orig = key.partition("/")
        out.setdefault(ktype.strip(), {})[orig.strip()] = value
    return out


def _func(script: str, name: str) -> list[str] | None:
    """Arguments of the first @name(...) call in *script*, or None."""
    m = re.search(r"@" + name + r"\s*\(", script, re.I)
    if not m:
        return None
    i, depth, cur, args = m.end(), 1, "", []
    while i < len(script):
        ch = script[i]
        if ch == "\\" and i + 1 < len(script):
            cur += script[i + 1]
            i += 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                args.append(cur.strip())
                return [a for a in args if a != ""] if args != [""] else []
        elif ch == "," and depth == 1:
            args.append(cur.strip())
            cur = ""
            i += 1
            continue
        cur += ch
        i += 1
    return None


def _first_func(script: str) -> str:
    m = re.search(r"@(\w+)\s*\(", script or "")
    return m.group(1).lower() if m else ""


def _param_value(arg: str, params: dict) -> str:
    arg = (arg or "").strip()
    if arg.startswith("@"):
        return params.get(arg[1:].upper(), "")
    return arg.strip('"')


def _literal_or_param(script: str, params: dict) -> str | None:
    """A constant value: plain text or only @param(@X) calls; else None."""
    s = (script or "").strip()
    if not s:
        return None
    s2 = re.sub(r"@param\s*\(\s*@(\w+)\s*\)", lambda m: params.get(m.group(1).upper(), ""), s,
                flags=re.I)
    return None if "@" in s2 else s2


# ── Pipeline translation ─────────────────────────────────────────────────────

_PT_CHAR = (0x00100040, 0x00101010, 0x00101020, 0x00101030)   # sex, age, size, weight
_DEVICE = (0x00081010, 0x00181000)                             # station, serial
_INSTITUTION = (0x00080080, 0x00080081, 0x00081040)
_STUDY_DESC, _SERIES_DESC = 0x00081030, 0x0008103E
_IDENTITY = {0x00100010, 0x00100020, 0x00080050}
_UIDS = (0x0020000D, 0x0020000E, 0x00080018)
_DATES = (0x00080020, 0x00080023, 0x00080022, 0x00080021)
_TRIAL = {0x00120010: "sponsor", 0x00120020: "protocol_id", 0x00120021: "protocol_name",
          0x00120030: "site_id", 0x00120031: "site_name"}
_IGNORED_STAGES = {
    "IDMap": "the relay keeps its own key list",
    "ObjectTracker": "the relay keeps its own study overview",
    "ObjectLogger": "the relay logs to its own activity log",
    "DicomDecompressor": "the relay decodes compressed images itself when it blacks them out",
    "DicomAuditLogger": "the relay writes its own audit log",
}


def _tag_str(t: int) -> str:
    return f"({t >> 16:04X},{t & 0xFFFF:04X})"


def _ae_from_name(name: str) -> str:
    s = re.sub(r"[^A-Z0-9_]", "_", name.upper()).strip("_") or "CTP"
    return s[:16]


def _translate_anonymizer(text: str, lookup: dict | None, defaults: dict,
                          notes: list, ps315_actions: dict) -> tuple[dict, dict]:
    """Return (pipeline overrides, registry {original: pseudonym})."""
    def note(level, msg):
        notes.append({"level": level, "text": msg})

    a = parse_anonymizer_script(text)
    params, el = a["params"], a["elements"]
    over: dict = {}
    registry: dict[str, str] = {}

    def entry(tag):
        e = el.get(tag)
        return e if e and e[0] else None

    # Identity
    pid = entry(0x00100020)
    script = pid[1] if pid else ""
    fn = _first_func(script)
    prefix = script.split("@", 1)[0] if "@" in script else ""
    ps = dict(defaults["pseudonym"])
    if fn == "lookup":
        args = _func(script, "lookup") or []
        ktype = args[1] if len(args) > 1 else "ptid"
        action = (args[2].lower() if len(args) > 2 else "")
        over["mode"] = "pseudonymize"
        ps["unknown_patient"] = "quarantine"
        if action in ("keep", "skip", "empty", "remove", "default", "ignore"):
            note("warn", f"CTP's @lookup with action '{action}' for unknown patients would pass "
                         "patient data on or drop it; the relay keeps unknown patients in "
                         "quarantine instead (register them, then release).")
        table = (lookup or {}).get(ktype)
        if lookup is None:
            note("warn", "The anonymizer uses a lookup table, but the lookup table file was not "
                         "in the upload — the study number registry starts empty.")
        elif not table:
            note("warn", f"The lookup table has no '{ktype}/…' entries for Patient ID.")
        else:
            registry = dict(table)
            note("ok", f"{len(registry)} patient(s) from the lookup table ({ktype}) will be "
                       "added to the study number registry.")
        others = sorted(k for k in (lookup or {}) if k != ktype)
        if others:
            note("info", "Lookup table key types not used for Patient ID are not imported: "
                         + ", ".join(others) + ".")
    elif fn == "integer":
        args = _func(script, "integer") or []
        over["mode"] = "pseudonymize"
        ps["unknown_patient"] = "assign"
        ps["prefix"] = prefix[:32]
        try:
            ps["digits"] = max(1, min(12, int(args[2])))
        except (IndexError, ValueError):
            pass
        note("warn", "CTP @integer numbers patients from its own counter database, which "
                     "cannot be imported: numbering starts again at 1. Patients CTP already "
                     "numbered get a new number unless you import them into the registry.")
    elif fn in ("hash", "hashptid", "hashname", "encrypt", "initials"):
        over["mode"] = "anonymize"
        ps["anonymize_scope"] = "patient"
        ps["prefix"] = (prefix or "ANON-")[:32]
        note("warn", f"CTP @{fn} becomes a one-way code per patient. The code is computed "
                     "differently from CTP's, so patients CTP already processed get a "
                     "different code.")
    elif fn in ("empty", "remove", "blank") or (pid and _literal_or_param(script, params)
                                                is not None):
        over["mode"] = "anonymize"
        ps["anonymize_scope"] = "study"
        ps["prefix"] = "ANON-"
        note("warn", "CTP gives every patient the same (or an empty) Patient ID; the relay "
                     "uses a separate one-way code per study instead, so studies stay apart "
                     "in the PACS.")
    else:
        over["mode"] = "pseudonymize"
        ps["unknown_patient"] = "assign"
        note("warn", "CTP leaves the Patient ID unchanged in this script"
                     + (f" ({script})" if script else "") + ". The relay never sends the "
                     "original Patient ID on; patients get study numbers instead.")
    over["pseudonym"] = ps
    name_e = entry(0x00100010)
    if name_e and _first_func(name_e[1]) not in ("", "empty", "remove"):
        note("info", "Patient's Name becomes the study number / code (CTP: "
                     f"{name_e[1][:60]}).")

    # Accession
    acc = entry(0x00080050)
    fa = _first_func(acc[1]) if acc else "empty"
    if fa in ("empty", "remove", "blank") or not acc:
        over["accession"] = "empty"
    else:
        over["accession"] = "hash"
        if fa == "keep" or fa == "":
            note("warn", "CTP keeps the Accession Number; the relay replaces it with a code.")

    # Dates
    sd = entry(0x00080020)
    fd = _first_func(sd[1]) if sd else ""
    if fd == "incrementdate":
        args = _func(sd[1], "incrementdate") or []
        try:
            inc = abs(int(_param_value(args[1], params)))
        except (IndexError, ValueError):
            inc = 365
        over["dates"] = "shift"
        over["date_shift_max_days"] = max(1, min(3650, inc or 365))
        note("info", f"Dates: CTP shifts every date by the same {inc} days; the relay shifts per "
                     f"patient by 1–{over['date_shift_max_days']} days (intervals within a "
                     "patient are kept).")
    elif fd == "hashdate":
        over["dates"] = "shift"
        over["date_shift_max_days"] = 3650
        note("info", "Dates: CTP @hashdate shifts per patient (up to 10 years back); the relay "
                     "does the same with its own per-patient offset.")
    elif fd in ("keep", "") and (sd or 0x0008 in a["keep_groups"]):
        over["dates"] = "keep"
        note("warn", "Dates are kept unchanged (as in CTP).")
    elif fd == "modifydate":
        over["dates"] = "remove"
        note("warn", "CTP @modifydate (e.g. keep only the year) is not available; dates are "
                     "removed instead.")
    else:
        over["dates"] = "remove"

    # UIDs
    retain = dict(defaults["retain"])
    uid_keep = [t for t in _UIDS if entry(t) and _first_func(entry(t)[1]) in ("keep", "")]
    retain["uids"] = bool(uid_keep)
    if uid_keep:
        note("warn", "CTP keeps the original UIDs; so does this pipeline (Keep original UIDs).")
    elif any(entry(t) and _first_func(entry(t)[1]) == "hashuid" for t in _UIDS):
        note("info", "UIDs: CTP @hashuid becomes the relay's own UID replacement under 2.25 "
                     f"(UIDROOT {params.get('UIDROOT', '?')} is not used).")

    # Private tags
    if "privategroups" in a["remove"]:
        retain["safe_private"] = "safeprivateelements" in a["keep"]
    else:
        retain["safe_private"] = True
        note("warn", "CTP keeps all private tags; the relay keeps only the safe private tags "
                     "listed in DICOM PS3.15 and removes the rest.")
    if "curves" not in a["remove"] or "overlays" not in a["remove"]:
        note("info", "Curves and overlays are always removed by the relay (they can hold "
                     "burned-in text).")
    if "unspecifiedelements" in a["remove"]:
        note("info", "CTP 'remove unchecked elements' is not copied: attributes not named in "
                     "the script follow the PS3.15 Basic Profile.")

    def kept(tag):
        e = entry(tag)
        return bool(e) and _first_func(e[1]) in ("keep", "require", "always")

    retain["patient_characteristics"] = any(kept(t) for t in _PT_CHAR)
    retain["device_identity"] = any(kept(t) for t in _DEVICE)
    retain["institution_identity"] = any(kept(t) for t in _INSTITUTION)
    over["retain"] = retain
    over["keep_descriptions"] = kept(_STUDY_DESC) and kept(_SERIES_DESC)

    # Element-level keeps/removals on top of the profile
    keep_tags, remove_tags, approx = [], [], []
    handled = set(_PT_CHAR) | set(_DEVICE) | set(_INSTITUTION) | _IDENTITY | set(_UIDS) | \
        set(_DATES) | set(_TRIAL) | {_STUDY_DESC, _SERIES_DESC, 0x00120063, 0x00120062}
    for tag, (enabled, script, name) in sorted(el.items()):
        if not enabled or tag in handled or (tag >> 16) & 1:
            continue
        f = _first_func(script)
        profile_action = ps315_actions.get(tag)
        label = f"{name or ''} {_tag_str(tag)}".strip()
        if f in ("keep", "require", "always") or (f == "" and not script):
            if profile_action not in (None, "K"):
                keep_tags.append(_tag_str(tag))
        elif f in ("remove", "empty", "blank"):
            if profile_action is None:
                remove_tags.append(_tag_str(tag))
        elif f in ("hashuid", "hashdate", "incrementdate"):
            continue
        elif f == "param" and (tag >> 16) == 0x0013:
            continue    # CTP's own private project block — removed with private tags
        else:
            approx.append(label)
    if keep_tags:
        over["keep_tags"] = keep_tags
        note("warn", f"{len(keep_tags)} attribute(s) that PS3.15 removes are kept because the "
                     "CTP script keeps them: " + ", ".join(keep_tags[:12])
             + ("…" if len(keep_tags) > 12 else "") + ". Check that this is intended.")
    if remove_tags:
        over["remove_tags"] = remove_tags
        note("info", f"{len(remove_tags)} extra attribute(s) removed as in CTP: "
                     + ", ".join(remove_tags[:12]) + ("…" if len(remove_tags) > 12 else ""))
    if approx:
        note("info", f"{len(approx)} attribute(s) use CTP functions without an equivalent "
                     "(e.g. @round, @if, @contents); they follow the PS3.15 Basic Profile: "
                     + ", ".join(approx[:10]) + ("…" if len(approx) > 10 else ""))
    groups = sorted(g for g in a["keep_groups"])
    if groups:
        note("info", "CTP 'keep group' commands (" + ", ".join(f"{g:04X}" for g in groups)
                     + ") are not copied: identifying attributes in those groups (e.g. "
                     "Device Serial Number, Protocol Name) follow the PS3.15 profile.")

    # Clinical trial attributes
    trial = dict(defaults["trial"])
    for tag, field in _TRIAL.items():
        e = entry(tag)
        if e:
            v = _literal_or_param(e[1], params)
            if v:
                trial[field] = v[:64]
    if trial.get("protocol_id"):
        over["trial"] = trial
    elif any(trial.values()):
        note("info", "Clinical trial attributes are only written when a Protocol ID is set; "
                     "fill it in to use them.")
        over["trial"] = trial
    return over, registry


def analyse_bundle(files: dict[str, bytes], *, remote_aes: list[dict],
                   defaults: dict, existing_signatures: list | None = None) -> dict:
    """Translate every CTP pipeline in *files* into a relay pipeline proposal."""
    from dicom.deid import ps315
    from dicom.deid.conditions import ConditionError, parse_condition, strip_comments
    from dicom.deid.pixels import ScriptError, builtin_signatures, parse_script
    from dicom.deid.profile import _resolve

    configs = sorted((p for p in files if posixpath.basename(p).lower() == "config.xml"),
                     key=lambda p: (p.count("/"), p))
    if not configs:
        raise ImportError_("No config.xml found. Upload CTP's config.xml together with its "
                           "scripts, or the CTP folder as a ZIP.")
    cfg_path = configs[0]
    try:
        root = ET.fromstring(_decode(files[cfg_path]).lstrip("﻿").strip())
    except ET.ParseError as exc:
        raise ImportError_(f"{cfg_path} is not valid XML: {exc}")
    res = _Resolver(files, cfg_path)
    ps315_actions = {int(t, 16): _resolve(b) for t, _n, b, _o in ps315.PROFILE
                     if re.fullmatch(r"[0-9A-F]{8}", t)}

    # Rules already in the rules file (by default: the standard library) are
    # not added a second time.
    known = existing_signatures if existing_signatures is not None else builtin_signatures()
    builtin_keys = {s.key for s in known}
    pixel_new_sigs: list = []
    pixel_seen: set = set()
    global_notes: list[dict] = []
    proposals = []
    presets_needed: dict[str, dict] = {}
    used_ae = set()

    for idx, pipe in enumerate(root.iter("Pipeline")):
        name = (pipe.get("name") or f"CTP pipeline {idx + 1}").strip()
        notes: list[dict] = []
        p = copy.deepcopy(defaults)
        p["name"] = name[:64]
        p["enabled"] = False
        registry: dict[str, str] = {}
        conditions: list[str] = []
        has_import = False
        dest = None

        def note(level, msg, _n=notes):
            _n.append({"level": level, "text": msg})

        def _import_filter(ref, sname, _conds=conditions, _note=note):
            path, text = res.get(ref)
            if text is None:
                _note("err", f"Filter script '{ref}' of '{sname}' was not in the upload; "
                             "the filter is not imported.")
                return
            try:
                cond = parse_condition(text)
            except ConditionError as exc:
                _note("err", f"Filter {path} uses syntax the relay does not support "
                             f"({exc}); it is not imported.")
                return
            if cond.source:
                _conds.append(f"( {strip_comments(cond.source).strip()} )")
                _note("ok", f"Filter from {path} imported.")

        for stage in pipe:
            cls = (stage.get("class") or "").strip()
            short = cls.rsplit(".", 1)[-1] if cls else stage.tag
            sname = stage.get("name") or short
            if short == "DicomImportService":
                if has_import:
                    note("warn", f"Only the first DICOM import service is used; '{sname}' "
                                 "(port " + (stage.get("port") or "?") + ") is ignored.")
                    continue
                has_import = True
                try:
                    p["port"] = int(stage.get("port") or 0)
                except ValueError:
                    p["port"] = 0
                called = [c.get("calledAET") for c in stage if c.tag == "accept"
                          and c.get("calledAET")]
                calling = [c.get("callingAET") for c in stage if c.tag == "accept"
                           and c.get("callingAET")]
                ips = [c.get("ip") for c in stage if c.tag == "accept" and c.get("ip")]
                sops = [c.get("sopClass") for c in stage if c.tag == "accept"
                        and c.get("sopClass")]
                rejects = [c for c in stage if c.tag == "reject"]
                p["ae_title"] = (called[0].strip()[:16] if called else "")
                if len(called) > 1:
                    note("info", "CTP accepted several called AE titles ("
                                 + ", ".join(called) + "); the pipeline listens as "
                                 f"{p['ae_title']}.")
                if not called:
                    note("info", "CTP accepts any called AE title; choose the AE title the "
                                 "PACS should send to.")
                p["allowed_calling_aes"] = [c.strip()[:16] for c in calling]
                p["allowed_hosts"] = [i.strip() for i in ips]
                if sops:
                    import pydicom.uid as _uid
                    uids = []
                    for s in sops:
                        s = s.strip()
                        uids.append(s if re.fullmatch(r"[0-9.]+", s)
                                    else str(getattr(_uid, s, "")) or None)
                    good = [u for u in uids if u]
                    if good:
                        conditions.append(" + ".join(f'SOPClassUID.equals("{u}")' for u in good))
                    if len(good) != len(uids):
                        note("warn", "Some accepted SOP class names were not recognised and "
                                     "are ignored.")
                if rejects:
                    note("warn", f"{len(rejects)} CTP reject rule(s) (black lists) are not "
                                 "supported; use the accepted calling AE titles / hosts.")
            elif short == "DicomFilter":
                _import_filter(stage.get("script"), sname)
                continue
            elif short == "DicomPixelAnonymizer":
                ref = stage.get("script")
                path, text = res.get(ref)
                if text is None:
                    note("err", f"Pixel anonymizer script '{ref}' was not in the upload.")
                    continue
                try:
                    sigs = parse_script(text, source="site")
                except ScriptError as exc:
                    note("err", f"Pixel anonymizer script {path}: {exc}; not imported.")
                    continue
                new = [s for s in sigs if s.key not in builtin_keys]
                for sig in new:
                    key = sig.key
                    if key not in pixel_seen:
                        pixel_seen.add(key)
                        pixel_new_sigs.append(sig)
                note("ok", f"Pixel blackout: {len(sigs)} signature(s) in {path}, "
                           f"{len(new)} not yet in the blackout rules (added at the top of the "
                           "rules, which apply to all pipelines).")
                p["pixel"] = {**p["pixel"], "enabled": True}
            elif short == "DicomAnonymizer":
                if stage.get("dicomScript"):
                    note("warn", "CTP only anonymised objects matching the anonymizer's "
                                 "dicomScript; the relay de-identifies everything it forwards.")
                path, text = res.get(stage.get("script"))
                if text is None:
                    note("err", f"Anonymizer script '{stage.get('script')}' was not in the "
                                "upload; the PS3.15 Basic Profile defaults are used.")
                    continue
                lookup = None
                if stage.get("lookupTable"):
                    lpath, ltext = res.get(stage.get("lookupTable"))
                    if ltext is not None:
                        lookup = parse_lookup_table(ltext)
                try:
                    over, registry = _translate_anonymizer(text, lookup, defaults, notes,
                                                           ps315_actions)
                except ImportError_ as exc:
                    note("err", str(exc))
                    continue
                for k, v in over.items():
                    p[k] = v
                note("ok", f"Anonymizer {path} translated onto the PS3.15 Basic Profile.")
            elif short == "DicomExportService":
                if stage.get("dicomScript"):
                    _import_filter(stage.get("dicomScript"), sname)
                url = stage.get("url") or ""
                m = re.match(r"dicom://([^:@/]+):([^:@/]*)@([^:/]+):(\d+)", url.strip(), re.I)
                if dest is not None:
                    note("warn", f"Only the first DICOM export is used; '{sname}' ({url}) "
                                 "is ignored.")
                elif not m:
                    note("err", f"Export URL '{url}' is not dicom://CALLED:CALLING@host:port.")
                else:
                    called, calling, host, port = m.group(1), m.group(2), m.group(3), int(m.group(4))
                    preset = next((ae for ae in remote_aes
                                   if str(ae.get("ae_title", "")).strip().upper() == called.upper()
                                   and str(ae.get("host", "")).strip() == host
                                   and int(ae.get("port") or 0) == port), None)
                    if preset:
                        pname = preset["name"]
                        note("ok", f"Destination: existing Remote AE preset '{pname}'.")
                    else:
                        pname = f"{called} ({host})"[:64]
                        presets_needed[pname] = {"name": pname, "ae_title": called[:16],
                                                 "host": host, "port": port}
                        note("info", f"Destination: a new Remote AE preset '{pname}' "
                                     f"({called}@{host}:{port}) will be created.")
                    p["destination"] = {"mode": "preset", "preset": pname}
                    p["calling_ae"] = calling[:16]
                    dest = pname
            elif short.endswith("ExportService"):
                note("warn", f"'{sname}' ({short}) is not supported — the relay sends with "
                             "DICOM C-STORE only.")
            elif short.endswith("ImportService"):
                note("info", f"'{sname}' ({short}) is not imported — the relay receives over "
                             "DICOM only.")
            elif short in _IGNORED_STAGES:
                note("info", f"'{sname}' ({short}) is not needed: {_IGNORED_STAGES[short]}.")
            else:
                note("info", f"'{sname}' ({short}) has no equivalent and is skipped.")

        if not has_import:
            global_notes.append({"level": "info", "text":
                                 f"Pipeline '{name}' has no DICOM import service and is skipped."})
            continue
        recommended = True
        if dest is None:
            p["destination"] = {"mode": "sender", "preset": ""}
            recommended = False
            note("warn", "This CTP pipeline does not export over DICOM (it stores or sends "
                         "elsewhere). If imported, results go back to the sending AE.")
        if conditions:
            p["filter"] = {**p["filter"], "condition": " *\n".join(conditions)}
        if not p.get("ae_title"):
            p["ae_title"] = _ae_from_name(name)
        base, n = p["ae_title"], 2
        while p["ae_title"].upper() in used_ae:
            suffix = str(n)
            p["ae_title"] = base[:16 - len(suffix)] + suffix
            n += 1
        used_ae.add(p["ae_title"].upper())
        proposals.append({"index": len(proposals), "pipeline": p, "notes": notes,
                          "recommended": recommended,
                          "registry_count": len(registry), "_registry": registry})

    if not proposals:
        raise ImportError_("config.xml contains no pipeline with a DicomImportService.")
    pixel_text = "".join(
        f"{re.sub(r'[{}()]', '', sig.name)[:120] or 'Imported from CTP'}\n"
        f"  {{ {sig.condition.source} }}\n  "
        + " ".join(f"({l},{t},{w},{h})" for l, t, w, h in sig.regions) + "\n\n"
        for sig in pixel_new_sigs)
    return {"config": cfg_path, "proposals": proposals, "notes": global_notes,
            "pixel_rules_text": pixel_text, "pixel_rules_new": len(pixel_new_sigs),
            "presets": list(presets_needed.values())}
