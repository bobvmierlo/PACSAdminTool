"""Persistent key store for the de-identification relay (SQLite).

Holds, per pipeline:
  * the secret used for HMAC-derived UIDs, hashes and date shifts;
  * the pseudonym registry (original Patient ID ⇄ study number) — only for
    pipelines in pseudonymisation mode;
  * one row per processed study with counters. In anonymisation mode the
    original identifiers are *not* stored, so there is no way back.

The database is the re-identification key: it is created with owner-only
permissions and every lookup goes through the audited web API.
"""

from __future__ import annotations

import csv
import io
import os
import re
import secrets
import sqlite3
import stat
import threading
from datetime import datetime, timezone

__all__ = ["KeyStore", "UnknownPatient", "PseudonymConflict"]


class UnknownPatient(LookupError):
    """The patient is not pre-registered and the pipeline does not auto-assign."""


class PseudonymConflict(ValueError):
    """The pseudonym is already used for a different patient."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS secrets (
    pipeline_id TEXT PRIMARY KEY,
    secret      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS counters (
    pipeline_id TEXT PRIMARY KEY,
    next_number INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS patients (
    pipeline_id   TEXT NOT NULL,
    original_id   TEXT NOT NULL,
    original_name TEXT NOT NULL DEFAULT '',
    birth_date    TEXT NOT NULL DEFAULT '',
    pseudo_id     TEXT NOT NULL,
    source        TEXT NOT NULL DEFAULT 'auto',
    created       TEXT NOT NULL,
    PRIMARY KEY (pipeline_id, original_id),
    UNIQUE (pipeline_id, pseudo_id)
);
CREATE TABLE IF NOT EXISTS studies (
    pipeline_id        TEXT NOT NULL,
    pseudo_study_uid   TEXT NOT NULL,
    pseudo_patient_id  TEXT NOT NULL DEFAULT '',
    pseudo_accession   TEXT NOT NULL DEFAULT '',
    original_study_uid TEXT,
    original_patient_id TEXT,
    original_accession TEXT,
    study_date         TEXT,
    study_description  TEXT,
    modalities         TEXT NOT NULL DEFAULT '',
    first_seen         TEXT NOT NULL,
    last_seen          TEXT NOT NULL,
    received           INTEGER NOT NULL DEFAULT 0,
    sent               INTEGER NOT NULL DEFAULT 0,
    quarantined        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (pipeline_id, pseudo_study_uid)
);
CREATE INDEX IF NOT EXISTS ix_patients_pseudo ON patients (pseudo_id);
CREATE INDEX IF NOT EXISTS ix_patients_orig   ON patients (original_id);
CREATE INDEX IF NOT EXISTS ix_studies_seen    ON studies (pipeline_id, last_seen);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean(v) -> str:
    return str(v or "").strip()


def _csv_safe(v) -> str:
    """Neutralise spreadsheet formulas (values come from DICOM headers)."""
    v = "" if v is None else str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


class KeyStore:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        new = not os.path.exists(path)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(_SCHEMA)
        if new:
            try:
                os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ── secrets ─────────────────────────────────────────────────────────────
    def secret(self, pipeline_id: str) -> bytes:
        with self._lock:
            row = self._db.execute("SELECT secret FROM secrets WHERE pipeline_id=?",
                                   (pipeline_id,)).fetchone()
            if row:
                return bytes.fromhex(row["secret"])
            value = secrets.token_hex(32)
            self._db.execute("INSERT INTO secrets (pipeline_id, secret) VALUES (?, ?)",
                             (pipeline_id, value))
            return bytes.fromhex(value)

    # ── pseudonym registry ──────────────────────────────────────────────────
    def get_pseudonym(self, pipeline_id: str, original_id: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT pseudo_id FROM patients WHERE pipeline_id=? AND original_id=?",
                (pipeline_id, _clean(original_id))).fetchone()
            return row["pseudo_id"] if row else None

    def _next_free(self, pipeline_id: str, prefix: str, digits: int) -> str:
        row = self._db.execute("SELECT next_number FROM counters WHERE pipeline_id=?",
                               (pipeline_id,)).fetchone()
        n = row["next_number"] if row else 1
        while True:
            candidate = f"{prefix}{n:0{max(1, digits)}d}"
            taken = self._db.execute(
                "SELECT 1 FROM patients WHERE pipeline_id=? AND pseudo_id=?",
                (pipeline_id, candidate)).fetchone()
            n += 1
            if not taken:
                break
        self._db.execute(
            "INSERT INTO counters (pipeline_id, next_number) VALUES (?, ?) "
            "ON CONFLICT(pipeline_id) DO UPDATE SET next_number=excluded.next_number",
            (pipeline_id, n))
        return candidate

    def get_or_assign(self, pipeline_id: str, original_id: str, *, name: str = "",
                      birth_date: str = "", prefix: str = "", digits: int = 4,
                      auto_assign: bool = True) -> tuple[str, bool]:
        """Return (pseudonym, newly_assigned) for a patient."""
        original_id = _clean(original_id)
        if not original_id:
            raise UnknownPatient("the object has no Patient ID")
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT pseudo_id, original_name, birth_date FROM patients "
                    "WHERE pipeline_id=? AND original_id=?",
                    (pipeline_id, original_id)).fetchone()
                if row:
                    # Pre-registered (imported) rows may lack name/birth date.
                    if (name and not row["original_name"]) or \
                            (birth_date and not row["birth_date"]):
                        self._db.execute(
                            "UPDATE patients SET original_name=COALESCE(NULLIF(original_name,''), ?), "
                            "birth_date=COALESCE(NULLIF(birth_date,''), ?) "
                            "WHERE pipeline_id=? AND original_id=?",
                            (_clean(name), _clean(birth_date), pipeline_id, original_id))
                    self._db.execute("COMMIT")
                    return row["pseudo_id"], False
                if not auto_assign:
                    self._db.execute("COMMIT")
                    raise UnknownPatient(
                        "patient is not registered for this project "
                        "(the project only accepts pre-registered patients)")
                pseudo = self._next_free(pipeline_id, prefix, digits)
                self._db.execute(
                    "INSERT INTO patients (pipeline_id, original_id, original_name, birth_date, "
                    "pseudo_id, source, created) VALUES (?, ?, ?, ?, ?, 'auto', ?)",
                    (pipeline_id, original_id, _clean(name), _clean(birth_date), pseudo, _now()))
                self._db.execute("COMMIT")
                return pseudo, True
            except UnknownPatient:
                raise
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def register(self, pipeline_id: str, original_id: str, pseudo_id: str = "", *,
                 name: str = "", prefix: str = "", digits: int = 4,
                 source: str = "manual") -> str:
        """Add one mapping; an empty pseudo_id gets the next number."""
        original_id = _clean(original_id)
        pseudo_id = _clean(pseudo_id)
        if not original_id:
            raise ValueError("original Patient ID is required")
        if pseudo_id and (len(pseudo_id) > 64 or "\\" in pseudo_id):
            raise ValueError("pseudonym must be at most 64 characters without '\\'")
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT pseudo_id FROM patients WHERE pipeline_id=? AND original_id=?",
                    (pipeline_id, original_id)).fetchone()
                if row:
                    if pseudo_id and row["pseudo_id"] != pseudo_id:
                        raise PseudonymConflict(
                            f"patient already has pseudonym {row['pseudo_id']}")
                    self._db.execute("COMMIT")
                    return row["pseudo_id"]
                if pseudo_id:
                    clash = self._db.execute(
                        "SELECT original_id FROM patients WHERE pipeline_id=? AND pseudo_id=?",
                        (pipeline_id, pseudo_id)).fetchone()
                    if clash:
                        raise PseudonymConflict(f"pseudonym {pseudo_id} is already in use")
                else:
                    pseudo_id = self._next_free(pipeline_id, prefix, digits)
                self._db.execute(
                    "INSERT INTO patients (pipeline_id, original_id, original_name, pseudo_id, "
                    "source, created) VALUES (?, ?, ?, ?, ?, ?)",
                    (pipeline_id, original_id, _clean(name), pseudo_id, source, _now()))
                self._db.execute("COMMIT")
                return pseudo_id
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def studies_for(self, pipeline_id: str, pseudo_id: str) -> int:
        """How many studies were processed under this pseudonym."""
        with self._lock:
            return self._db.execute(
                "SELECT COUNT(*) FROM studies WHERE pipeline_id=? AND pseudo_patient_id=?",
                (pipeline_id, pseudo_id)).fetchone()[0]

    def update_patient(self, pipeline_id: str, original_id: str, *, new_original_id: str,
                       new_pseudo_id: str, name: str) -> dict:
        """Correct one key list row. Returns {"old": {...}, "new": {...}}.

        Studies that were already sent keep the identifiers they were sent with;
        only the key list (and so future studies and lookups) changes.
        """
        original_id = _clean(original_id)
        new_original_id = _clean(new_original_id)
        new_pseudo_id = _clean(new_pseudo_id)
        if not new_original_id or not new_pseudo_id:
            raise ValueError("original Patient ID and study number are required")
        if len(new_pseudo_id) > 64 or "\\" in new_pseudo_id:
            raise ValueError("study number must be at most 64 characters without '\\'")
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT original_id, original_name, birth_date, pseudo_id FROM patients "
                    "WHERE pipeline_id=? AND original_id=?", (pipeline_id, original_id)).fetchone()
                if not row:
                    raise LookupError("patient not found in the key list")
                if new_original_id != original_id and self._db.execute(
                        "SELECT 1 FROM patients WHERE pipeline_id=? AND original_id=?",
                        (pipeline_id, new_original_id)).fetchone():
                    raise PseudonymConflict(f"patient {new_original_id} already has a study number")
                if new_pseudo_id != row["pseudo_id"] and self._db.execute(
                        "SELECT 1 FROM patients WHERE pipeline_id=? AND pseudo_id=?",
                        (pipeline_id, new_pseudo_id)).fetchone():
                    raise PseudonymConflict(f"study number {new_pseudo_id} is already in use")
                self._db.execute(
                    "UPDATE patients SET original_id=?, pseudo_id=?, original_name=? "
                    "WHERE pipeline_id=? AND original_id=?",
                    (new_original_id, new_pseudo_id, _clean(name), pipeline_id, original_id))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return {"old": dict(row), "new": {"original_id": new_original_id,
                                          "pseudo_id": new_pseudo_id,
                                          "original_name": _clean(name)}}

    def delete_patient(self, pipeline_id: str, original_id: str) -> dict:
        """Remove one key list row (studies already sent are not touched)."""
        with self._lock:
            row = self._db.execute(
                "SELECT original_id, pseudo_id FROM patients WHERE pipeline_id=? AND original_id=?",
                (pipeline_id, _clean(original_id))).fetchone()
            if not row:
                raise LookupError("patient not found in the key list")
            self._db.execute("DELETE FROM patients WHERE pipeline_id=? AND original_id=?",
                             (pipeline_id, row["original_id"]))
        return dict(row)

    def import_csv(self, pipeline_id: str, text: str, *, prefix: str = "",
                   digits: int = 4) -> dict:
        """Import "original_id[;pseudo_id[;name]]" lines (comma, semicolon or tab)."""
        sample = text[:2048]
        delimiter = ";" if sample.count(";") >= sample.count(",") else ","
        if "\t" in sample and sample.count("\t") > sample.count(delimiter):
            delimiter = "\t"
        added = existing = 0
        errors: list[str] = []
        for lineno, row in enumerate(csv.reader(io.StringIO(text), delimiter=delimiter), 1):
            cells = [c.strip() for c in row]
            if not cells or not any(cells) or cells[0].startswith("#"):
                continue
            if lineno == 1 and re.fullmatch(r"(?i)(original|patient)[ _]?id|patientid",
                                            cells[0] or ""):
                continue  # header line
            original = cells[0]
            pseudo = cells[1] if len(cells) > 1 else ""
            name = cells[2] if len(cells) > 2 else ""
            try:
                before = self.get_pseudonym(pipeline_id, original)
                self.register(pipeline_id, original, pseudo, name=name, prefix=prefix,
                              digits=digits, source="import")
                if before:
                    existing += 1
                else:
                    added += 1
            except (ValueError, PseudonymConflict) as exc:
                errors.append(f"line {lineno}: {exc}")
        return {"added": added, "existing": existing, "errors": errors}

    def list_patients(self, pipeline_id: str, search: str = "", limit: int = 200,
                      offset: int = 0) -> tuple[list[dict], int]:
        q = "FROM patients WHERE pipeline_id=?"
        args: list = [pipeline_id]
        if search:
            q += " AND (original_id LIKE ? OR pseudo_id LIKE ? OR original_name LIKE ?)"
            like = f"%{search}%"
            args += [like, like, like]
        with self._lock:
            total = self._db.execute(f"SELECT COUNT(*) {q}", args).fetchone()[0]
            rows = self._db.execute(
                "SELECT original_id, original_name, birth_date, pseudo_id, source, created, "
                "(SELECT COUNT(*) FROM studies s WHERE s.pipeline_id=patients.pipeline_id "
                " AND s.pseudo_patient_id=patients.pseudo_id) AS studies "
                f"{q} ORDER BY created DESC LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
        return [dict(r) for r in rows], total

    def export_csv(self, pipeline_id: str) -> str:
        with self._lock:
            rows = self._db.execute(
                "SELECT original_id, pseudo_id, original_name, birth_date, source, created "
                "FROM patients WHERE pipeline_id=? ORDER BY pseudo_id", (pipeline_id,)).fetchall()
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(["original_id", "pseudo_id", "original_name", "birth_date", "source", "created"])
        for r in rows:
            w.writerow([_csv_safe(r[k]) for k in r.keys()])
        return buf.getvalue()

    # ── studies ─────────────────────────────────────────────────────────────
    def record_study(self, pipeline_id: str, pseudo_study_uid: str, *,
                     pseudo_patient_id: str, pseudo_accession: str, modality: str,
                     original: dict | None, received: int = 0, quarantined: int = 0) -> bool:
        """Upsert a study row; *original* is None in anonymisation mode.

        Returns True when the study was not seen before."""
        now = _now()
        o = original or {}
        with self._lock:
            row = self._db.execute(
                "SELECT modalities FROM studies WHERE pipeline_id=? AND pseudo_study_uid=?",
                (pipeline_id, pseudo_study_uid)).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO studies (pipeline_id, pseudo_study_uid, pseudo_patient_id, "
                    "pseudo_accession, original_study_uid, original_patient_id, "
                    "original_accession, study_date, study_description, modalities, "
                    "first_seen, last_seen, received, quarantined) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (pipeline_id, pseudo_study_uid, pseudo_patient_id, pseudo_accession,
                     o.get("study_uid"), o.get("patient_id"), o.get("accession"),
                     o.get("study_date"), o.get("study_description"), modality or "",
                     now, now, received, quarantined))
                return True
            else:
                mods = [m for m in (row["modalities"] or "").split(",") if m]
                if modality and modality not in mods:
                    mods.append(modality)
                self._db.execute(
                    "UPDATE studies SET last_seen=?, received=received+?, "
                    "quarantined=quarantined+?, modalities=? "
                    "WHERE pipeline_id=? AND pseudo_study_uid=?",
                    (now, received, quarantined, ",".join(mods), pipeline_id, pseudo_study_uid))
                return False

    def count_sent(self, pipeline_id: str, pseudo_study_uid: str, n: int = 1) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE studies SET sent=sent+?, last_seen=? "
                "WHERE pipeline_id=? AND pseudo_study_uid=?",
                (n, _now(), pipeline_id, pseudo_study_uid))

    def recent_studies(self, pipeline_id: str, limit: int = 100) -> list[dict]:
        """Recent studies — pseudonymised side only (no original identifiers)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT pseudo_study_uid, pseudo_patient_id, pseudo_accession, modalities, "
                "first_seen, last_seen, received, sent, quarantined FROM studies "
                "WHERE pipeline_id=? ORDER BY last_seen DESC LIMIT ?",
                (pipeline_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def lookup(self, query: str, pipeline_ids: list[str] | None = None,
               limit: int = 50) -> dict:
        """Search patients and studies by pseudonym *or* original identifier.

        Exact matches only (case-insensitive) — this is a re-identification
        tool, not a browsing tool.
        """
        q = _clean(query)
        if not q:
            return {"patients": [], "studies": []}
        filt = ""
        args_p: list = []
        if pipeline_ids is not None:
            if not pipeline_ids:
                return {"patients": [], "studies": []}
            filt = f" AND pipeline_id IN ({','.join('?' * len(pipeline_ids))})"
            args_p = list(pipeline_ids)
        with self._lock:
            patients = self._db.execute(
                "SELECT pipeline_id, original_id, original_name, birth_date, pseudo_id, "
                "source, created FROM patients WHERE (pseudo_id = ? COLLATE NOCASE OR "
                f"original_id = ? COLLATE NOCASE){filt} LIMIT ?",
                [q, q] + args_p + [limit]).fetchall()
            ids = {(p["pipeline_id"], p["pseudo_id"]) for p in patients}
            studies = self._db.execute(
                "SELECT pipeline_id, pseudo_study_uid, pseudo_patient_id, pseudo_accession, "
                "original_study_uid, original_patient_id, original_accession, study_date, "
                "study_description, modalities, first_seen, last_seen, received, sent, "
                "quarantined FROM studies WHERE (pseudo_study_uid = ? OR "
                "pseudo_accession = ? COLLATE NOCASE OR original_study_uid = ? OR "
                "original_accession = ? COLLATE NOCASE OR pseudo_patient_id = ? COLLATE NOCASE "
                f"OR original_patient_id = ? COLLATE NOCASE){filt} "
                "ORDER BY last_seen DESC LIMIT ?",
                [q] * 6 + args_p + [limit]).fetchall()
            # Studies of the matched patients as well
            for pid, pseudo in ids:
                more = self._db.execute(
                    "SELECT pipeline_id, pseudo_study_uid, pseudo_patient_id, pseudo_accession, "
                    "original_study_uid, original_patient_id, original_accession, study_date, "
                    "study_description, modalities, first_seen, last_seen, received, sent, "
                    "quarantined FROM studies WHERE pipeline_id=? AND pseudo_patient_id=? "
                    "ORDER BY last_seen DESC LIMIT ?", (pid, pseudo, limit)).fetchall()
                studies = list(studies) + list(more)
        seen = set()
        uniq = []
        for s in studies:
            key = (s["pipeline_id"], s["pseudo_study_uid"])
            if key not in seen:
                seen.add(key)
                uniq.append(dict(s))
        # Patients behind matched studies (pseudonymisation mode only)
        pats = [dict(p) for p in patients]
        known = {(p["pipeline_id"], p["original_id"]) for p in pats}
        with self._lock:
            for s in uniq:
                if s.get("original_patient_id") and \
                        (s["pipeline_id"], s["original_patient_id"]) not in known:
                    row = self._db.execute(
                        "SELECT pipeline_id, original_id, original_name, birth_date, pseudo_id, "
                        "source, created FROM patients WHERE pipeline_id=? AND original_id=?",
                        (s["pipeline_id"], s["original_patient_id"])).fetchone()
                    if row:
                        pats.append(dict(row))
                        known.add((s["pipeline_id"], s["original_patient_id"]))
        return {"patients": pats, "studies": uniq[:limit]}

    def stats(self, pipeline_id: str) -> dict:
        with self._lock:
            p = self._db.execute("SELECT COUNT(*) FROM patients WHERE pipeline_id=?",
                                 (pipeline_id,)).fetchone()[0]
            s = self._db.execute(
                "SELECT COUNT(*), COALESCE(SUM(received),0), COALESCE(SUM(sent),0) "
                "FROM studies WHERE pipeline_id=?", (pipeline_id,)).fetchone()
        return {"patients": p, "studies": s[0], "instances_received": s[1],
                "instances_sent": s[2]}
