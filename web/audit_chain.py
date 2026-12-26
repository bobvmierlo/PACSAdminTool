"""Makes tampering with the audit log visible.

Every audit record carries the seal of the record before it (``prev``) and its
own (``hash``): a keyed hash over the record including ``prev``. Editing,
inserting or deleting a line breaks the chain at that point.

The key and the last seal live in audit_chain.json in the data directory, not
in the log directory, so lines removed from the *end* are noticed as well.
Someone with full access to the server and this file can still forge a chain;
what this proves is that nobody edited the log files themselves.

Log clean-up removes whole files from the beginning. That is legitimate, so a
chain may start anywhere; ``seq`` tells how many older records are gone.
"""

from __future__ import annotations

import contextlib
import glob
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import tempfile
import time

logger = logging.getLogger(__name__)

_SEALED = re.compile(r'^(\{.*), "hash": "([0-9a-f]{64})"\}$')
MAX_PROBLEMS = 50


def _files(log_dir: str) -> list[str]:
    """Audit files, oldest first (rotated ones carry their date in the name)."""
    active = os.path.join(log_dir, "audit.log")
    paths = sorted(glob.glob(glob.escape(active) + ".*"))
    return paths + ([active] if os.path.exists(active) else [])


def _last_line(path: str) -> str:
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        block = b""
        while size > 0 and block.strip().count(b"\n") < 1:
            step = min(65536, size)
            size -= step
            fh.seek(size)
            block = fh.read(step) + block
    lines = block.strip().split(b"\n")
    return lines[-1].decode("utf-8", "replace") if lines else ""


@contextlib.contextmanager
def _file_lock(path: str):
    """Exclusive between processes: the command line tool writes records too."""
    with open(path, "a+b") as fh:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            for attempt in range(100):
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if attempt == 99:
                        raise
                    time.sleep(0.05)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield


class AuditChain:
    """Seals records and checks them again.

    seal(), commit() and snapshot() belong inside ``with chain.exclusive():``.
    Threads of one process need their own lock around that.
    """

    def __init__(self, state_path: str, log_dir: str):
        self._path = state_path
        self._log_dir = log_dir
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        with _file_lock(self._path + ".lock"):
            self._read()
            self._catch_up()
            self._save()          # a new key must be there for the next process

    @contextlib.contextmanager
    def exclusive(self):
        with _file_lock(self._path + ".lock"):
            self._read()
            yield

    def _read(self) -> None:
        state = self._load()
        self._key = bytes.fromhex(state["key"])
        self.head = state["head"]
        self.seq = state["seq"]

    # ── state ──────────────────────────────────────────────────────────────
    def _load(self) -> dict:
        try:
            with open(self._path, encoding="utf-8") as fh:
                state = json.load(fh)
            bytes.fromhex(state["key"])
            return {"key": state["key"], "head": str(state["head"]), "seq": int(state["seq"])}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            logger.error("The audit seal file %s is unreadable; starting a new chain", self._path)
        return {"key": secrets.token_hex(32), "head": "", "seq": 0}

    def _save(self) -> None:
        folder = os.path.dirname(self._path)
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"key": self._key.hex(), "head": self.head, "seq": self.seq}, fh)
            try:
                os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
            os.replace(tmp, self._path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _catch_up(self) -> None:
        """Adopt a last record that was written just before a crash.

        Any other difference is left alone on purpose: the next record then
        points at a predecessor that is not there, and the check reports it.
        """
        files = _files(self._log_dir)
        if not files:
            return
        try:
            entry, seal = self.open(_last_line(files[-1]))
        except (OSError, ValueError):
            return
        if entry and seal and seal != self.head and entry.get("prev") == self.head:
            self.head, self.seq = seal, int(entry.get("seq") or self.seq + 1)

    # ── sealing ────────────────────────────────────────────────────────────
    def _mac(self, text: str) -> str:
        return hmac.new(self._key, text.encode("utf-8"), hashlib.sha256).hexdigest()

    def seal(self, entry: dict) -> str:
        """The line to write for *entry*."""
        body = json.dumps({**entry, "seq": self.seq + 1, "prev": self.head}, default=str)[:-1]
        return f'{body}, "hash": "{self._mac(body)}"}}'

    def commit(self, line: str) -> None:
        """*line* is in the log: it is now the head of the chain."""
        self.head = _SEALED.match(line).group(2)
        self.seq += 1
        self._save()

    def open(self, line: str) -> tuple[dict, str]:
        """(record, seal); the seal is "" for a record without a valid one.

        Raises ValueError when the line is not a record at all.
        """
        entry = json.loads(line)
        if not isinstance(entry, dict):
            raise ValueError("not a record")
        m = _SEALED.match(line)
        if m and hmac.compare_digest(self._mac(m.group(1)), m.group(2)):
            return entry, m.group(2)
        return entry, ""

    # ── checking ───────────────────────────────────────────────────────────
    def snapshot(self) -> dict:
        """What verify() needs; take it under the same lock as writing."""
        files = _files(self._log_dir)
        return {"files": [(p, os.path.getsize(p)) for p in files], "head": self.head}

    def verify(self, snap: dict) -> dict:
        """Check every record in *snap*.

        Problems have a kind: "altered" (the seal does not fit), "missing"
        (records before this one are gone or were moved), "unsealed" (a line
        without a seal between sealed ones), "unreadable" or "truncated"
        (the last records are gone).
        """
        problems: list[dict] = []
        count = unsealed = total_problems = 0
        previous: str | None = None      # seal of the last record; None = no chain yet
        first: dict | None = None
        last_ts = ""

        def report(kind, path, line_no, ts=""):
            nonlocal total_problems
            total_problems += 1
            if len(problems) < MAX_PROBLEMS:
                problems.append({"kind": kind, "file": os.path.basename(path),
                                 "line": line_no, "ts": ts})

        for path, size in snap["files"]:
            try:
                fh = open(path, "rb")
            except OSError:
                report("unreadable", path, 0)
                continue
            with fh:
                read = 0
                for no, raw in enumerate(fh, 1):
                    read += len(raw)
                    if read > size:
                        break            # written after the snapshot
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if not line:
                        continue
                    try:
                        entry, seal = self.open(line)
                    except ValueError:
                        report("unreadable", path, no)
                        continue
                    ts = str(entry.get("ts", ""))
                    if not seal:
                        if "hash" in entry:
                            report("altered", path, no, ts)
                            # Trust its stated seal for the link, so one edit
                            # is one problem and not two.
                            previous = str(entry["hash"])
                        elif previous is None:
                            unsealed += 1     # from before sealing was introduced
                        else:
                            report("unsealed", path, no, ts)
                        continue
                    if previous is not None and entry.get("prev") != previous:
                        report("missing", path, no, ts)
                    if first is None:
                        first = entry
                    previous, last_ts = seal, ts
                    count += 1
        if (previous or "") != snap["head"]:
            report("truncated", "audit.log", 0, last_ts)
        return {
            "intact": total_problems == 0, "records": count, "unsealed_before": unsealed,
            "older_removed": max(0, int((first or {}).get("seq") or 1) - 1),
            "first": (first or {}).get("ts", ""), "last": last_ts,
            "problems": problems, "problem_count": total_problems,
        }
