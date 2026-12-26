"""Test everything about the connection with one DICOM node.

Each step asks the node a real question, but about a study that cannot exist,
so no patient data is requested and nothing is stored or changed:

    network     TCP connection to host and port
    echo        association and C-ECHO
    find        C-FIND at study level
    get         C-GET
    move        C-MOVE to our own AE title: does the node know us?
    receiver    is something listening here for what a C-MOVE sends?
    services    which other services and image types the node offers us

A step is a dict: ``id``, ``status`` (ok/warn/error/info/skipped), ``code``
(for the user interface), ``detail`` (technical text) and ``ms``.
"""

from __future__ import annotations

import socket
import time
import uuid
from typing import Callable, Optional

from .operations import (
    PYNETDICOM_AVAILABLE,
    _SubOperations,
    _associate,
    _collect_matches,
    _make_ae,
    check_available,
    classify_connect_failure,
    connect_failure_message,
    describe_status,
)

if PYNETDICOM_AVAILABLE:
    from pydicom.dataset import Dataset
    from pynetdicom.sop_class import (
        ModalityPerformedProcedureStep,
        ModalityWorklistInformationFind,
        PatientRootQueryRetrieveInformationModelFind,
        StorageCommitmentPushModel,
        StudyRootQueryRetrieveInformationModelFind as _FIND,
        StudyRootQueryRetrieveInformationModelGet as _GET,
        StudyRootQueryRetrieveInformationModelMove as _MOVE,
        Verification,
    )

    SERVICES = [
        ("Modality Worklist", ModalityWorklistInformationFind),
        ("Modality Performed Procedure Step", ModalityPerformedProcedureStep),
        ("Storage Commitment", StorageCommitmentPushModel),
        ("Patient Root Query", PatientRootQueryRetrieveInformationModelFind),
        ("CT", "1.2.840.10008.5.1.4.1.1.2"),
        ("Enhanced CT", "1.2.840.10008.5.1.4.1.1.2.1"),
        ("MR", "1.2.840.10008.5.1.4.1.1.4"),
        ("Enhanced MR", "1.2.840.10008.5.1.4.1.1.4.1"),
        ("CR", "1.2.840.10008.5.1.4.1.1.1"),
        ("DX", "1.2.840.10008.5.1.4.1.1.1.1"),
        ("Mammography", "1.2.840.10008.5.1.4.1.1.1.2"),
        ("Breast Tomosynthesis", "1.2.840.10008.5.1.4.1.1.13.1.3"),
        ("Ultrasound", "1.2.840.10008.5.1.4.1.1.6.1"),
        ("Ultrasound Multi-frame", "1.2.840.10008.5.1.4.1.1.3.1"),
        ("XA", "1.2.840.10008.5.1.4.1.1.12.1"),
        ("Secondary Capture", "1.2.840.10008.5.1.4.1.1.7"),
        ("Video Photographic", "1.2.840.10008.5.1.4.1.1.77.1.4.1"),
        ("Encapsulated PDF", "1.2.840.10008.5.1.4.1.1.104.1"),
        ("Basic Text SR", "1.2.840.10008.5.1.4.1.1.88.11"),
        ("Dose SR", "1.2.840.10008.5.1.4.1.1.88.67"),
        ("Key Object Selection", "1.2.840.10008.5.1.4.1.1.88.59"),
        ("Presentation State", "1.2.840.10008.5.1.4.1.1.11.1"),
    ]

__all__ = ["ConnectionTest"]

STEPS = ["network", "echo", "find", "get", "move", "receiver", "services"]
TCP_TIMEOUT = 6
ACSE_TIMEOUT = 10
DIMSE_TIMEOUT = 20


class ConnectionTest:
    """One run against ``server`` (ae_title, host, port).

    calling_ae: who we say we are. local_ae: the C-MOVE destination, which is
    always ourselves. receiver: {"running", "ae_title", "port"} of the DICOM
    Receiver. on_step is called with every finished step.
    """

    def __init__(self, local_ae: str, server: dict, *, calling_ae: str = "",
                 tls: Optional[dict] = None, receiver: Optional[dict] = None,
                 on_step: Optional[Callable] = None):
        check_available()
        self.local_ae = local_ae
        self.calling_ae = calling_ae or local_ae
        self.server = server
        self.tls = tls
        self.receiver = receiver or {}
        self.on_step = on_step or (lambda step: None)
        self.steps: list[dict] = []

    # ── running ────────────────────────────────────────────────────────────
    def run(self) -> list[dict]:
        reachable = True
        for step_id in STEPS:
            if not reachable and step_id != "receiver":
                step = {"status": "skipped", "code": "skipped"}
                ms = None
            else:
                started = time.monotonic()
                try:
                    step = getattr(self, "_" + step_id)()
                except Exception as exc:
                    step = {"status": "error", "code": "failed",
                            "detail": f"{type(exc).__name__}: {exc}"}
                ms = round((time.monotonic() - started) * 1000)
            step = {"id": step_id, "detail": "", "ms": ms, **step}
            self.steps.append(step)
            self.on_step(step)
            if step_id == "network" and step["status"] == "error":
                reachable = False
            if step_id == "echo" and step["code"] in ("calling_unknown", "called_unknown",
                                                      "rejected", "unreachable"):
                reachable = False      # every next association fails the same way
        return self.steps

    # ── steps ──────────────────────────────────────────────────────────────
    def _network(self) -> dict:
        host, port = self.server["host"], int(self.server["port"])
        try:
            address = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0][4][0]
        except OSError as exc:
            return {"status": "error", "code": "dns", "detail": f"{host}: {exc}"}
        where = f"{host}:{port}" + (f" ({address})" if address != host else "")
        try:
            with socket.create_connection((host, port), timeout=TCP_TIMEOUT):
                return {"status": "ok", "code": "ok", "detail": where}
        except ConnectionRefusedError:
            return {"status": "error", "code": "refused", "detail": where}
        except TimeoutError:
            return {"status": "error", "code": "timeout", "detail": where}
        except OSError as exc:
            return {"status": "error", "code": "network", "detail": f"{where}: {exc}"}

    def _connect(self, *contexts):
        """(association, None) or (None, failed step)."""
        ae = _make_ae(self.calling_ae)
        ae.acse_timeout = ACSE_TIMEOUT
        ae.dimse_timeout = DIMSE_TIMEOUT
        for cx in contexts:
            ae.add_requested_context(cx)
        s = self.server
        assoc = _associate(ae, s["host"], int(s["port"]), s["ae_title"], self.tls)
        if assoc.is_established:
            return assoc, None
        kind, reason = classify_connect_failure(assoc)
        if kind == "rejected":
            low = reason.lower()
            code = ("calling_unknown" if "calling" in low
                    else "called_unknown" if "called" in low else "rejected")
        else:
            code = "not_offered" if kind == "no_contexts" else "unreachable"
        return None, {
            "status": "error", "code": code,
            "detail": connect_failure_message(assoc, self.calling_ae, s["ae_title"],
                                              s["host"], int(s["port"]))}

    def _echo(self) -> dict:
        assoc, failed = self._connect(Verification)
        if failed:
            return failed
        status = assoc.send_c_echo()
        self._release(assoc)
        if status and status.Status == 0x0000:
            return {"status": "ok", "code": "ok", "detail": self._peer(assoc)}
        return {"status": "error", "code": "status",
                "detail": describe_status(status.Status, status) if status else "no answer"}

    @staticmethod
    def _peer(assoc) -> str:
        """Implementation the node identifies itself with."""
        acceptor = assoc.acceptor
        name = acceptor.implementation_version_name or ""
        uid = acceptor.implementation_class_uid or ""
        parts = [str(name.decode("ascii", "replace") if isinstance(name, bytes) else name).strip(),
                 str(uid)]
        return ", ".join(p for p in parts if p)

    @staticmethod
    def _release(assoc) -> None:
        if assoc.is_established:
            assoc.release()

    @staticmethod
    def _question() -> "Dataset":
        """A study that does not exist anywhere."""
        ds = Dataset()
        ds.QueryRetrieveLevel = "STUDY"
        ds.StudyInstanceUID = f"2.25.{uuid.uuid4().int}"
        return ds

    def _find(self) -> dict:
        assoc, failed = self._connect(_FIND)
        if failed:
            return self._optional(failed, "error")
        try:
            rows, error = _collect_matches(assoc, self._question(), _FIND)
        finally:
            self._release(assoc)
        if error:
            return {"status": "error", "code": "status", "detail": error}
        if rows:
            # It answered with studies we did not ask for.
            return {"status": "warn", "code": "ignores_uid", "detail": f"{len(rows)} result(s)"}
        return {"status": "ok", "code": "ok"}

    def _get(self) -> dict:
        # An image context is needed too, or some archives refuse outright.
        assoc, failed = self._connect(_GET, "1.2.840.10008.5.1.4.1.1.7")
        if failed:
            return self._optional(failed, "info")
        if not any(cx.abstract_syntax == _GET for cx in assoc.accepted_contexts):
            self._release(assoc)
            return {"status": "info", "code": "not_offered"}
        ops = _SubOperations()
        try:
            for status, _ in assoc.send_c_get(self._question(), _GET):
                ops.add(status)
        finally:
            self._release(assoc)
        return self._retrieve_outcome(ops)

    def _move(self) -> dict:
        assoc, failed = self._connect(_MOVE)
        if failed:
            return self._optional(failed, "error")
        ops = _SubOperations()
        try:
            for status, _ in assoc.send_c_move(self._question(), self.local_ae, _MOVE):
                ops.add(status)
        finally:
            self._release(assoc)
        if ops.final == 0xA801:
            return {"status": "error", "code": "destination_unknown", "detail": ops.error}
        outcome = self._retrieve_outcome(ops)
        if outcome["code"] == "ok":
            # Accepted without complaint; not every archive looks at the
            # destination when there is nothing to send.
            outcome["code"] = "destination_accepted"
        return outcome

    @staticmethod
    def _retrieve_outcome(ops) -> dict:
        if ops.final is None:
            return {"status": "error", "code": "no_answer", "detail": ops.error}
        if ops.error:
            # The service works, it just calls "no such study" a failure.
            return {"status": "warn", "code": "status", "detail": ops.error}
        return {"status": "ok", "code": "ok"}

    @staticmethod
    def _optional(failed: dict, status: str) -> dict:
        """A service that is simply not offered is not a broken connection."""
        return {**failed, "status": status} if failed["code"] == "not_offered" else failed

    def _receiver(self) -> dict:
        r = self.receiver
        if not r.get("running"):
            return {"status": "warn", "code": "stopped", "detail": self.local_ae}
        where = f"{r.get('ae_title')}, port {r.get('port')}"
        if str(r.get("ae_title", "")).strip() != self.local_ae.strip():
            return {"status": "warn", "code": "other_title", "detail": where}
        return {"status": "ok", "code": "ok", "detail": where}

    def _services(self) -> dict:
        assoc, failed = self._connect(*(uid for _name, uid in SERVICES))
        if failed and failed["code"] != "not_offered":
            return failed
        accepted = set()
        if assoc:
            accepted = {str(cx.abstract_syntax) for cx in assoc.accepted_contexts}
            self._release(assoc)
        return {"status": "info", "code": "list",
                "accepted": [n for n, uid in SERVICES if str(uid) in accepted],
                "refused": [n for n, uid in SERVICES if str(uid) not in accepted]}
