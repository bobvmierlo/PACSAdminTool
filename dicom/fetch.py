"""Retrieve a whole study into a folder, and check what an archive holds.

Builds on the study diagnosis, which already knows how to retrieve
everything an archive has: it asks for the exact object types, takes each
object in its stored transfer syntax and requests missing ones again.
"""

from __future__ import annotations

from .diagnose import StudyDiagnosis, _ConnectError, _Sink, _Stop
from .operations import describe_status

__all__ = ["FetchError", "StudyFetch", "list_instances"]


class FetchError(Exception):
    """The study could not be retrieved; the text says why."""


class _FolderSink(_Sink):
    """Keeps the received files instead of inspecting them."""

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            self._queue.task_done()
            if item is None:
                return

    def close(self) -> None:
        self._queue.put(None)
        self._worker.join(timeout=30)


class StudyFetch(StudyDiagnosis):
    """fetch(folder) retrieves with C-GET, or with C-MOVE if that is no use."""

    def fetch(self, folder: str) -> dict:
        """{"received", "expected", "method"}; expected is None if unknown."""
        try:
            self._inventory_source()
        except _Stop:
            raise FetchError(self._why()) from None
        sink = _FolderSink(self.study_uid, self.inventory, folder)
        try:
            for self.method in ("get", "move"):
                self.findings.clear()
                self.failures.clear()
                self.bulk = {}
                self._retrieve(sink)
                self._check_cancel()
                if sink.objects:
                    break
            if sink.local_errors:
                raise FetchError(f"The images could not be stored here: {sink.local_errors[0]}.")
            if not sink.objects:
                raise FetchError(self._why())
            # The list is exact; the announced number may count frames.
            complete_list = self.inventory and not self._query_failed
            expected = len(self.inventory) if complete_list else self.study.get("instances")
            return {"received": len(sink.objects), "expected": expected, "method": self.method}
        finally:
            sink.close()

    def _inventory_source(self) -> None:
        self._query_failed = False
        super()._inventory_source()
        self._query_failed = any(f["code"] == "query_failed" for f in self.findings)

    def _why(self) -> str:
        name = self.source["ae_title"]
        codes = {f["code"]: f["params"] for f in self.findings}
        if "study_not_found" in codes:
            return f"'{name}' does not have this study (any more)."
        if "receiver_failed" in codes:
            return f"Could not receive images here: {codes['receiver_failed'].get('detail')}"
        for code, params in codes.items():
            if code.startswith(("source_", "retrieve_")):
                detail = params.get("detail") or "no association"
                return f"No connection with '{name}' to retrieve the study: {detail}"
        status = self.bulk.get("status", "")
        if status == "A801":
            return (f"'{name}' does not know the C-MOVE destination '{self.local_ae}'. Have it "
                    "added there with this server's address and the port of the DICOM Receiver.")
        try:
            reason = describe_status(int(status, 16))
        except ValueError:
            reason = status or "query failed"
        if self.bulk.get("comment"):
            reason += f", {self.bulk['comment']}"
        return f"'{name}' sent no images: {reason}."


def list_instances(calling_ae: str, server: dict, study_uid: str, tls=None) -> set[str] | None:
    """SOP Instance UIDs of a study on *server*; None if it cannot tell."""
    query = StudyDiagnosis(calling_ae, server, study_uid=study_uid, tls=tls)
    try:
        found = query._query(server, study_uid)
    except _ConnectError:
        return None
    return None if found["failures"] else set(found["instances"])
