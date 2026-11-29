"""Condition expressions on DICOM attributes, compatible with RSNA CTP scripts.

The same syntax is used by CTP's DicomFilter and DicomPixelAnonymizer, so
signatures from a CTP ``DicomPixelAnonymizer.script`` can be pasted in
unchanged::

    Modality.equals("US") * Manufacturer.containsIgnoreCase("Philips")
    ( SeriesDescription.contains("Dose") + ImageType.contains("SCREEN SAVE") )
    ![0008,0070].startsWith("GE") * Rows.equals("512")

Operators: ``*`` AND, ``+`` OR, ``!`` NOT, parentheses. Precedence ! > * > +.
Attributes: a DICOM keyword (``Modality``), a tag (``[0008,0060]``), or a
sequence path (``CTDIPhantomTypeCodeSequence::CodeMeaning``). A keyword that is
not present at the top level is searched for inside sequences, so
``CodeMeaning`` finds the first code meaning anywhere in the object.
Methods: equals, equalsIgnoreCase, contains, containsIgnoreCase, startsWith,
startsWithIgnoreCase, endsWith, endsWithIgnoreCase, matches (regular
expression, full match), isLessThan, isGreaterThan (numeric), isBlank, exists.
``true.`` and ``false.`` are literals; ``//`` starts a comment (CTP filter
scripts).

The expression is parsed into a small tree — nothing is ever passed to eval().
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = ["ConditionError", "parse_condition", "Condition", "attribute_value"]


class ConditionError(ValueError):
    """Raised for a syntax error in a condition expression."""


_METHODS_WITH_ARG = {
    "equals", "equalsignorecase", "contains", "containsignorecase",
    "startswith", "startswithignorecase", "endswith", "endswithignorecase",
    "matches", "islessthan", "isgreaterthan",
}
_METHODS_NO_ARG = {"isblank", "exists"}

_TOKEN_RE = re.compile(r"""
    \s*(?:
      (?P<lpar>\()|(?P<rpar>\))|(?P<and>\*)|(?P<or>\+)|(?P<not>!)|
      (?P<literal>(?:true|false)\.)|
      (?P<attr>(?:\[[0-9A-Fa-f]{4}\s*,\s*[0-9A-Fa-f]{4}\]|[A-Za-z][A-Za-z0-9_]*)
               (?:::(?:\[[0-9A-Fa-f]{4}\s*,\s*[0-9A-Fa-f]{4}\]|[A-Za-z][A-Za-z0-9_]*))*)
      \s*\.\s*(?P<method>[A-Za-z]+)\s*\(\s*(?P<arg>"(?:[^"\\]|\\.)*")?\s*\)
    )""", re.VERBOSE)


# ── AST ──────────────────────────────────────────────────────────────────────

@dataclass
class _Test:
    path: list            # list of keyword strings or (group, elem) tuples
    method: str           # lower-cased method name
    arg: str | None
    regex: re.Pattern | None = None

    def evaluate(self, ds) -> bool:
        present, value = attribute_value(ds, self.path)
        m = self.method
        if m == "exists":
            return present
        if m == "isblank":
            return value.strip() == ""
        arg = self.arg or ""
        if m == "equals":
            return value == arg
        if m == "equalsignorecase":
            return value.lower() == arg.lower()
        if m == "contains":
            return arg in value
        if m == "containsignorecase":
            return arg.lower() in value.lower()
        if m == "startswith":
            return value.startswith(arg)
        if m == "startswithignorecase":
            return value.lower().startswith(arg.lower())
        if m == "endswith":
            return value.endswith(arg)
        if m == "endswithignorecase":
            return value.lower().endswith(arg.lower())
        if m == "matches":
            return bool(self.regex.fullmatch(value))
        if m in ("islessthan", "isgreaterthan"):
            # CTP: strip everything but digits and '.', false when unparsable.
            try:
                a = float(re.sub(r"[^0-9.]", "", value))
                b = float(re.sub(r"[^0-9.]", "", arg))
            except ValueError:
                return False
            return a < b if m == "islessthan" else a > b
        return False  # pragma: no cover — rejected by the parser


@dataclass
class _Not:
    child: object

    def evaluate(self, ds) -> bool:
        return not self.child.evaluate(ds)


@dataclass
class _And:
    children: list

    def evaluate(self, ds) -> bool:
        return all(c.evaluate(ds) for c in self.children)


@dataclass
class _Or:
    children: list

    def evaluate(self, ds) -> bool:
        return any(c.evaluate(ds) for c in self.children)


@dataclass
class _Literal:
    value: bool

    def evaluate(self, ds) -> bool:
        return self.value


class Condition:
    """A parsed condition; call ``matches(ds)`` to evaluate it."""

    def __init__(self, source: str, tree):
        self.source = source
        self._tree = tree

    def matches(self, ds) -> bool:
        return bool(self._tree.evaluate(ds))

    def __repr__(self) -> str:  # pragma: no cover
        return f"Condition({self.source!r})"


# ── Parser ───────────────────────────────────────────────────────────────────

def _parse_path(text: str) -> list:
    path = []
    for part in text.split("::"):
        part = part.strip()
        if part.startswith("["):
            g, e = part[1:-1].split(",")
            path.append((int(g, 16), int(e, 16)))
        else:
            path.append(part)
    return path


def _unquote(s: str) -> str:
    body = s[1:-1]
    return re.sub(r"\\(.)", r"\1", body)


def _tokenize(source: str) -> list:
    tokens = []
    pos = 0
    n = len(source)
    while pos < n:
        if source[pos:].strip() == "":
            break
        m = _TOKEN_RE.match(source, pos)
        if not m:
            snippet = source[pos:pos + 30].strip()
            raise ConditionError(f"cannot parse condition near: {snippet!r}")
        pos = m.end()
        kind = m.lastgroup
        if m.group("method"):
            method = m.group("method").lower()
            raw_arg = m.group("arg")
            if method in _METHODS_WITH_ARG:
                if raw_arg is None:
                    raise ConditionError(f"{m.group('method')}() needs a quoted value")
                arg = _unquote(raw_arg)
            elif method in _METHODS_NO_ARG:
                arg = None
            else:
                raise ConditionError(f"unknown method {m.group('method')!r}")
            regex = None
            if method == "matches":
                try:
                    regex = re.compile(arg)
                except re.error as exc:
                    raise ConditionError(f"invalid regular expression {arg!r}: {exc}")
            try:
                path = _parse_path(m.group("attr"))
            except ValueError:
                raise ConditionError(f"invalid attribute {m.group('attr')!r}")
            tokens.append(("test", _Test(path, method, arg, regex)))
        elif m.group("literal"):
            tokens.append(("test", _Literal(m.group("literal").startswith("true"))))
        else:
            for k in ("lpar", "rpar", "and", "or", "not"):
                if m.group(k):
                    tokens.append((k, None))
                    break
            else:  # pragma: no cover
                raise ConditionError(f"unexpected token {kind}")
    return tokens


class _Parser:
    def __init__(self, tokens):
        self.tokens = tokens
        self.i = 0

    def peek(self):
        return self.tokens[self.i][0] if self.i < len(self.tokens) else None

    def take(self, kind):
        if self.peek() != kind:
            raise ConditionError(f"expected {kind!r} in condition")
        tok = self.tokens[self.i]
        self.i += 1
        return tok

    def parse_or(self):
        children = [self.parse_and()]
        while self.peek() == "or":
            self.i += 1
            children.append(self.parse_and())
        return children[0] if len(children) == 1 else _Or(children)

    def parse_and(self):
        children = [self.parse_unary()]
        while self.peek() == "and":
            self.i += 1
            children.append(self.parse_unary())
        return children[0] if len(children) == 1 else _And(children)

    def parse_unary(self):
        kind = self.peek()
        if kind == "not":
            self.i += 1
            return _Not(self.parse_unary())
        if kind == "lpar":
            self.i += 1
            node = self.parse_or()
            self.take("rpar")
            return node
        if kind == "test":
            node = self.tokens[self.i][1]
            self.i += 1
            return node
        raise ConditionError("incomplete condition" if kind is None
                             else f"unexpected {kind!r} in condition")


def strip_comments(source: str) -> str:
    """Remove ``//`` comments (outside quoted strings), as CTP filters allow."""
    out = []
    for line in source.splitlines():
        in_str = esc = False
        cut = len(line)
        for i, ch in enumerate(line):
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = not in_str
            elif not in_str and line.startswith("//", i):
                cut = i
                break
        out.append(line[:cut])
    return "\n".join(out)


def parse_condition(source: str) -> Condition:
    """Parse *source*; raises ConditionError on a syntax error.

    An empty / whitespace-only expression matches everything.
    """
    source = strip_comments(source or "").strip()
    if not source:
        return Condition("", _Literal(True))
    parser = _Parser(_tokenize(source))
    tree = parser.parse_or()
    if parser.i != len(parser.tokens):
        raise ConditionError("unexpected text after the end of the condition")
    return Condition(source, tree)


# ── Attribute access ─────────────────────────────────────────────────────────

def _elem_to_str(elem) -> str:
    value = elem.value
    if value is None:
        return ""
    if elem.VR == "SQ":
        return ""
    if isinstance(value, bytes):
        try:
            return value.decode("latin-1").rstrip("\x00 ")
        except Exception:
            return ""
    try:
        from pydicom.multival import MultiValue
        if isinstance(value, (list, tuple, MultiValue)):
            return "\\".join(_scalar_str(v) for v in value)
    except ImportError:  # pragma: no cover
        pass
    return _scalar_str(value)


def _scalar_str(v) -> str:
    original = getattr(v, "original_string", None)
    if isinstance(original, str):
        return original.strip()
    return str(v).strip()


def _resolve_tag(ds, key):
    """Return the data element for *key* (keyword or (g, e)) at this level."""
    if isinstance(key, tuple):
        tag = (key[0] << 16) | key[1]
        if tag in ds:
            return ds[tag]
        fm = getattr(ds, "file_meta", None)
        if key[0] == 0x0002 and fm is not None and tag in fm:
            return fm[tag]
        return None
    try:
        from pydicom.datadict import tag_for_keyword
    except ImportError:  # pragma: no cover
        return None
    tag = tag_for_keyword(key)
    if tag is None:
        return None
    if tag in ds:
        return ds[tag]
    fm = getattr(ds, "file_meta", None)
    if (tag >> 16) == 0x0002 and fm is not None and tag in fm:
        return fm[tag]
    return None


def _deep_find(ds, key, depth=0):
    if depth > 8:
        return None
    for elem in ds:
        if elem.VR == "SQ" and elem.value:
            for item in elem.value:
                found = _resolve_tag(item, key)
                if found is not None:
                    return found
                found = _deep_find(item, key, depth + 1)
                if found is not None:
                    return found
    return None


def attribute_value(ds, path) -> tuple[bool, str]:
    """Return (present, string value) of a keyword/tag path in *ds*."""
    current = ds
    for i, key in enumerate(path):
        last = i == len(path) - 1
        elem = _resolve_tag(current, key)
        if elem is None and len(path) == 1:
            elem = _deep_find(current, key)
        if elem is None:
            return False, ""
        if last:
            return True, _elem_to_str(elem)
        if elem.VR != "SQ" or not elem.value:
            return False, ""
        current = elem.value[0]
    return False, ""
