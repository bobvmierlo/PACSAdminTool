"""What the SCU operations report when the other side refuses, fails or hangs up.

A real pynetdicom SCP on localhost answers, so statuses travel over the wire.
"""

import os
import sys

import pytest
from pydicom.dataset import Dataset, FileMetaDataset
from pynetdicom import AE, evt
from pynetdicom.sop_class import (
    ModalityWorklistInformationFind,
    StudyRootQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelGet,
    StudyRootQueryRetrieveInformationModelMove,
    Verification,
)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dicom.operations import c_echo, c_find, c_get, c_move, dmwl_find  # noqa: E402

FIND = StudyRootQueryRetrieveInformationModelFind


def _match():
    ds = Dataset()
    ds.QueryRetrieveLevel = "STUDY"
    ds.StudyInstanceUID = "1.2.3"
    return ds


@pytest.fixture()
def scp():
    """start(contexts, handlers, calling=None) → port of a running SCP "PACS"."""
    servers = []

    def start(contexts, handlers=(), calling=None):
        ae = AE(ae_title="PACS")
        for cx in contexts:
            ae.add_supported_context(cx)
        ae.require_called_aet = True
        if calling:
            ae.require_calling_aet = [calling]
        srv = ae.start_server(("127.0.0.1", 0), block=False, evt_handlers=list(handlers))
        servers.append(srv)
        return srv.server_address[1]

    yield start
    for srv in servers:
        srv.shutdown()


class TestEcho:
    def test_success(self, scp):
        ok, _ = c_echo("ME", "127.0.0.1", scp([Verification]), "PACS")
        assert ok

    def test_unknown_calling_ae_is_named(self, scp):
        port = scp([Verification], calling="CT1")
        ok, msg = c_echo("ME", "127.0.0.1", port, "PACS")
        assert not ok and "does not know the calling AE title 'ME'" in msg
        assert c_echo("CT1", "127.0.0.1", port, "PACS")[0]

    def test_wrong_called_ae_is_named(self, scp):
        ok, msg = c_echo("ME", "127.0.0.1", scp([Verification]), "OTHER")
        assert not ok and "does not use the AE title 'OTHER'" in msg

    def test_service_not_offered(self, scp):
        ok, msg = c_echo("ME", "127.0.0.1", scp([FIND]), "PACS")
        assert not ok and "does not offer this service" in msg

    def test_nobody_there(self, scp):
        ok, msg = c_echo("ME", "127.0.0.1", 1, "PACS")
        assert not ok and "No connection to 127.0.0.1:1" in msg


@pytest.mark.parametrize("find,sop", [
    (lambda port: c_find("ME", "127.0.0.1", port, "PACS", _match()), FIND),
    (lambda port: dmwl_find("ME", "127.0.0.1", port, "PACS", _match()),
     ModalityWorklistInformationFind),
], ids=["c_find", "dmwl_find"])
class TestFind:
    def _port(self, scp, sop, handler):
        return scp([sop], [(evt.EVT_C_FIND, handler)])

    def test_success(self, scp, find, sop):
        def handler(event):
            yield 0xFF00, _match()
        ok, rows, _ = find(self._port(scp, sop, handler))
        assert ok and len(rows) == 1

    def test_failure_status_is_not_an_empty_answer(self, scp, find, sop):
        def handler(event):
            yield 0xA700, None
        ok, rows, msg = find(self._port(scp, sop, handler))
        assert not ok and rows == [] and "0xA700 (out of resources)" in msg

    def test_partial_results_are_kept(self, scp, find, sop):
        def handler(event):
            yield 0xFF00, _match()
            yield 0xC001, None
        ok, rows, msg = find(self._port(scp, sop, handler))
        assert not ok and len(rows) == 1 and "received before that" in msg

    def test_connection_lost(self, scp, find, sop):
        def handler(event):
            event.assoc.abort()
            yield 0x0000, None
        ok, rows, msg = find(self._port(scp, sop, handler))
        assert not ok and "no final answer" in msg


class TestRetrieve:
    def test_move_to_unknown_destination(self, scp):
        def handler(event):
            yield None, None
        port = scp([StudyRootQueryRetrieveInformationModelMove], [(evt.EVT_C_MOVE, handler)])
        ok, msg = c_move("ME", "127.0.0.1", port, "PACS", _match(), "NOWHERE")
        assert not ok
        assert "move destination unknown" in msg and "'NOWHERE' added as a destination" in msg

    def test_get_failure(self, scp, tmp_path):
        def handler(event):
            yield 1
            yield 0xA702, None
        port = scp([StudyRootQueryRetrieveInformationModelGet], [(evt.EVT_C_GET, handler)])
        ok, msg = c_get("ME", "127.0.0.1", port, "PACS", _match(), str(tmp_path))
        assert not ok and "0xA702" in msg


def test_c_store_with_a_refused_file_is_not_ok(scp, tmp_path):
    from pydicom.uid import ExplicitVRLittleEndian
    from pynetdicom.sop_class import CTImageStorage

    from dicom import save_dataset
    from dicom.operations import c_store

    paths = []
    for i in (1, 2):
        ds = Dataset()
        ds.SOPClassUID, ds.SOPInstanceUID = CTImageStorage, f"1.2.3.{i}"
        ds.file_meta = FileMetaDataset()
        ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
        ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
        paths.append(str(tmp_path / f"{i}.dcm"))
        save_dataset(ds, paths[-1])
    port = scp([CTImageStorage], [(
        evt.EVT_C_STORE,
        lambda e: 0x0000 if str(e.dataset.SOPInstanceUID).endswith(".1") else 0xC000)])
    ok, msg = c_store("ME", "127.0.0.1", port, "PACS", paths)
    assert not ok and "Success: 1, Failed: 1" in msg


class TestExtraTags:
    def _add(self, raw):
        from web.routes.dicom_routes import _cfind_extra_tag
        ds = Dataset()
        _cfind_extra_tag(ds, raw)
        return ds

    def test_private_tag_with_creator(self):
        ds = self._add("(07a3,1018,ELSCINT1)")
        assert ds[0x07A3, 0x0010].value == "ELSCINT1"
        assert (0x07A3, 0x1018) in ds

    @pytest.mark.parametrize("raw", ["(07a3,1018)", "(0010,2160)", "InstitutionName",
                                     "RequestAttributesSequence", "(0028,0106)"])
    def test_can_be_sent(self, raw):
        from pynetdicom.dsutils import encode
        assert encode(self._add(raw), True, True)

    @pytest.mark.parametrize("raw", ["(0008,FFFE)", "NoSuchTag", "(0008"])
    def test_unknown_tag_is_explained(self, raw):
        with pytest.raises(ValueError, match="Unknown extra tag"):
            self._add(raw)


class TestConnectionTest:
    @staticmethod
    def _run(port, **kw):
        from dicom.conntest import ConnectionTest
        steps = ConnectionTest("ME", {"ae_title": "PACS", "host": "127.0.0.1", "port": port},
                               **kw).run()
        return {s["id"]: s for s in steps}

    @staticmethod
    def _codes(steps):
        return {k: (s["status"], s["code"]) for k, s in steps.items()}

    def test_everything_works(self, scp):
        asked = []

        def find(event):
            asked.append(event.identifier)
            yield 0x0000, None

        def move(event):
            assert event.move_destination.strip() == "ME"
            yield "127.0.0.1", 1
            yield 0

        def get(event):
            yield 0

        port = scp([Verification, FIND, StudyRootQueryRetrieveInformationModelGet,
                    StudyRootQueryRetrieveInformationModelMove, ModalityWorklistInformationFind],
                   [(evt.EVT_C_FIND, find), (evt.EVT_C_MOVE, move), (evt.EVT_C_GET, get)])
        steps = self._run(port, receiver={"running": True, "ae_title": "ME", "port": 104})
        assert self._codes(steps) == {
            "network": ("ok", "ok"), "echo": ("ok", "ok"), "find": ("ok", "ok"),
            "get": ("ok", "ok"), "move": ("ok", "destination_accepted"),
            "receiver": ("ok", "ok"), "services": ("info", "list")}
        assert "PYNETDICOM" in steps["echo"]["detail"]
        assert steps["services"]["accepted"] == ["Modality Worklist"]
        assert set(asked[0].dir()) == {"QueryRetrieveLevel", "StudyInstanceUID"}

    def test_unknown_destination_and_missing_services(self, scp):
        def move(event):
            yield None, None
        steps = self._run(scp([Verification, StudyRootQueryRetrieveInformationModelMove],
                              [(evt.EVT_C_MOVE, move)]))
        codes = self._codes(steps)
        assert codes["move"] == ("error", "destination_unknown")
        assert codes["find"] == ("error", "not_offered")
        assert codes["get"] == ("info", "not_offered")
        assert codes["receiver"] == ("warn", "stopped")

    def test_unknown_calling_ae_stops_early(self, scp):
        codes = self._codes(self._run(scp([Verification], calling="CT1")))
        assert codes["echo"] == ("error", "calling_unknown")
        assert codes["find"] == codes["move"] == ("skipped", "skipped")

    def test_can_call_as_another_ae(self, scp):
        codes = self._codes(self._run(scp([Verification], calling="CT1"), calling_ae="CT1"))
        assert codes["echo"] == ("ok", "ok")

    def test_port_closed(self):
        codes = self._codes(self._run(1))
        assert codes["network"] == ("error", "refused")
        assert codes["echo"] == ("skipped", "skipped")
