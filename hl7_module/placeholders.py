"""Fill-in fields such as ``{accession}`` in HL7 messages."""

from __future__ import annotations

import itertools
import re
from datetime import datetime

_FIELD = re.compile(r"\{([a-z][a-z0-9_]*)\}")

# Longer names people expect, and the short ones the templates use.
ALIASES = {
    "accession": "acc", "patient_id": "pid", "patient_name": "name", "birth_date": "dob",
    "timestamp": "ts", "control_id": "msgid",
}
AUTOMATIC = ("ts", "msgid")

_counter = itertools.count()


def canonical(name: str) -> str:
    return ALIASES.get(name, name)


def placeholders(message: str) -> list[str]:
    """Fields in *message* that somebody has to fill in, in order."""
    names = dict.fromkeys(canonical(m) for m in _FIELD.findall(message))
    return [n for n in names if n not in AUTOMATIC]


def new_control_id(now: datetime | None = None) -> str:
    """A unique message control ID; 20 characters, the limit in HL7 2.3."""
    now = now or datetime.now()
    return f"{now:%Y%m%d%H%M%S}{now.microsecond // 1000:03d}{next(_counter) % 1000:03d}"


def _escape(value: str) -> str:
    """Keep a value inside its field. ^ and ~ stay: "LAST^FIRST" is meant so."""
    return value.replace("|", "\\F\\").replace("\r", " ").replace("\n", " ")


def fill(message: str, values: dict, control_id: str = "",
         now: datetime | None = None) -> tuple[str, list[str]]:
    """Replace the fields. Returns (message, names of fields without a value).

    A field that is present in *values* but empty stays empty in the message;
    only fields nobody supplied count as missing.
    """
    now = now or datetime.now()
    known = {canonical(k): _escape(str(v)) for k, v in values.items() if v is not None}
    known["ts"] = now.strftime("%Y%m%d%H%M%S")
    known["msgid"] = control_id or new_control_id(now)
    family, _, rest = known.get("name", "").partition("^")
    if "name" in known:
        known.setdefault("name_last", family)
        known.setdefault("name_first", rest.partition("^")[0])
    missing: dict = {}

    def replace(match):
        name = canonical(match.group(1))
        if name not in known:
            missing[name] = True
            return match.group(0)
        return known[name]

    return _FIELD.sub(replace, message), list(missing)


def set_control_id(message: str, control_id: str) -> str:
    """Put *control_id* in MSH-10."""
    head, sep, tail = message.partition("\r")
    if not head.startswith("MSH") or len(head) < 4:
        return message
    fields = head.split(head[3])
    fields += [""] * (10 - len(fields))
    fields[9] = control_id
    return head[3].join(fields) + sep + tail


def control_id_of(message: str) -> str:
    head = message.partition("\r")[0]
    fields = head.split(head[3]) if len(head) > 3 else []
    return fields[9] if len(fields) > 9 else ""


def read_ack(ack: str) -> dict:
    """{"code", "control_id", "text"} of an acknowledgement, {} if it is none."""
    for segment in re.split(r"[\r\n]+", ack or ""):
        if segment.startswith("MSA") and len(segment) > 3:
            f = segment.split(segment[3]) + [""] * 4
            return {"code": f[1].strip().upper(), "control_id": f[2].strip(),
                    "text": f[3].strip()}
    return {}
