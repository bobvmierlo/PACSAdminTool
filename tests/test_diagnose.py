"""Study diagnosis against small in-process archives on localhost."""

import json
import os
import socket
import sys
import time
from io import BytesIO

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

pytest.importorskip("pynetdicom")

from pydicom.dataset import Dataset, FileMetaDataset  # noqa: E402
from pydicom.encaps import encapsulate  # noqa: E402
from pydicom.uid import (  # noqa: E402
    ExplicitVRLittleEndian, ImplicitVRLittleEndian, JPEGBaseline8Bit, generate_uid,
)
from pynetdicom import AE, evt  # noqa: E402
from pynetdicom import sop_class as sc  # noqa: E402

from dicom.diagnose import (  # noqa: E402
    DiagnosisCancelled, StudyDiagnosis, _is_private, inspect_file, storage_contexts, uid_name,
)

US = "1.2.840.10008.5.1.4.1.1.6.1"
US_MF = "1.2.840.10008.5.1.4.1.1.3.1"
PRIVATE = "1.3.46.670589.2.99.1.1"
STUDY, SERIES = generate_uid(), generate_uid()
_FIND = sc.StudyRootQueryRetrieveInformationModelFind
_GET = sc.StudyRootQueryRetrieveInformationModelGet
_MOVE = sc.StudyRootQueryRetrieveInformationModelMove


def _jpeg() -> bytes:
    from PIL import Image
    buf = BytesIO()
    Image.new("L", (16, 16), 90).save(buf, "JPEG")
    return buf.getvalue()


JPEG = _jpeg()


def make(sop=US_MF, frames=1, ts=ExplicitVRLittleEndian, **extra):
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = ts
    ds.SOPClassUID, ds.SOPInstanceUID = sop, generate_uid()
    ds.StudyInstanceUID, ds.SeriesInstanceUID = STUDY, SERIES
    ds.PatientID, ds.PatientName, ds.Modality = "SECRET-ID", "Secret^Name", "US"
    ds.Rows = ds.Columns = 16
    ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
    ds.BitsAllocated = ds.BitsStored = 8
    ds.HighBit, ds.PixelRepresentation = 7, 0
    if frames > 1:
        ds.NumberOfFrames = frames
    if ts == JPEGBaseline8Bit:
        ds.PixelData = encapsulate([JPEG] * frames)
        ds["PixelData"].VR = "OB"
        ds["PixelData"].is_undefined_length = True
    else:
        ds.PixelData = bytes(16 * 16 * frames)
    for k, v in extra.items():
        setattr(ds, k, v)
    return ds


class Archive:
    """A PACS that can be told to misbehave."""

    def __init__(self, objects, *, announced=None, refuse=(), abort_on=(), get=True,
                 destinations=None, find_status=None):
        self.objects = {str(d.SOPInstanceUID): d for d in objects}
        self.announced = len(objects) if announced is None else announced
        self.refuse, self.abort_on = set(refuse), set(abort_on)
        self.destinations = destinations or {}
        self.find_status = find_status
        ae = AE(ae_title="ARCHIVE")
        ae.add_supported_context(_FIND)
        ae.add_supported_context(_MOVE)
        if get:
            ae.add_supported_context(_GET)
            for sop in {str(d.SOPClassUID) for d in objects}:
                ae.add_supported_context(
                    sop, [ExplicitVRLittleEndian, ImplicitVRLittleEndian, JPEGBaseline8Bit],
                    scu_role=True, scp_role=True)
        self.server = ae.start_server(("127.0.0.1", 0), block=False, evt_handlers=[
            (evt.EVT_C_FIND, self.find), (evt.EVT_C_GET, self.get), (evt.EVT_C_MOVE, self.move)])
        self.address = {"ae_title": "ARCHIVE", "host": "127.0.0.1",
                        "port": self.server.socket.getsockname()[1]}

    def find(self, event):
        q = event.identifier
        if self.find_status:
            yield self.find_status, None
            return
        r = Dataset()
        r.QueryRetrieveLevel = q.QueryRetrieveLevel
        r.StudyInstanceUID = STUDY
        if q.QueryRetrieveLevel == "STUDY":
            if q.get("StudyInstanceUID") in ("", None, STUDY):
                r.AccessionNumber = "ACC1"
                r.NumberOfStudyRelatedInstances = self.announced
                yield 0xFF00, r
        elif q.QueryRetrieveLevel == "SERIES":
            r.SeriesInstanceUID, r.Modality, r.SeriesNumber = SERIES, "US", 1
            r.NumberOfSeriesRelatedInstances = self.announced
            yield 0xFF00, r
        else:
            for uid, ds in self.objects.items():
                r = Dataset()
                r.QueryRetrieveLevel = "IMAGE"
                r.SOPInstanceUID, r.SOPClassUID = uid, ds.SOPClassUID
                r.NumberOfFrames = ds.get("NumberOfFrames")
                yield 0xFF00, r

    def _selected(self, event):
        wanted = event.identifier.get("SOPInstanceUID")
        return [d for u, d in self.objects.items() if not wanted or u == wanted]

    def _send(self, event):
        found = self._selected(event)
        yield len(found)
        for ds in found:
            uid = str(ds.SOPInstanceUID)
            if uid in self.abort_on:
                event.assoc.abort()
                return
            if uid in self.refuse:
                status = Dataset()
                status.Status, status.ErrorComment = 0xC001, "Cannot read object"
                yield status, None
                return
            yield 0xFF00, ds

    def get(self, event):
        yield from self._send(event)

    def move(self, event):
        dest = self.destinations.get(event.move_destination)
        if dest is None:
            yield None, None
            return
        contexts = [(d.SOPClassUID, d.file_meta.TransferSyntaxUID) for d in self.objects.values()]
        from pynetdicom import build_context
        yield "127.0.0.1", dest, {"contexts": [build_context(s, t) for s, t in set(contexts)]}
        yield from self._send(event)

    def close(self):
        self.server.shutdown()


@pytest.fixture()
def archive():
    made = []

    def build(objects, **kw):
        made.append(Archive(objects, **kw))
        return made[-1]
    yield build
    for a in made:
        a.close()


@pytest.fixture()
def receiver_system():
    """Start an SCP that accepts only the given (SOP class, syntaxes)."""
    servers = []

    def build(contexts):
        ae = AE(ae_title="TARGET")
        for sop, syntaxes in contexts:
            ae.add_supported_context(sop, syntaxes)
        stored = []
        srv = ae.start_server(("127.0.0.1", 0), block=False, evt_handlers=[
            (evt.EVT_C_STORE, lambda e: stored.append(1) or 0)])
        srv.stored = stored
        servers.append(srv)
        return srv, {"ae_title": "TARGET", "host": "127.0.0.1",
                     "port": srv.socket.getsockname()[1]}
    yield build
    for s in servers:
        s.shutdown()


def diagnose(arch, **kw):
    kw.setdefault("study_uid", STUDY)
    return StudyDiagnosis("TOOL", arch.address, **kw).run()


def codes(result):
    return {f["code"]: f for f in result["findings"]}


class TestHelpers:
    def test_private(self):
        assert _is_private(PRIVATE) and not _is_private(US)
        assert "Philips" in uid_name(PRIVATE)

    @pytest.mark.parametrize("n", [1, 2, 5, 40, 63, 127, 200])
    def test_contexts_fit_budget(self, n):
        cx = storage_contexts([f"1.2.{i}" for i in range(n)], 127)
        assert len(cx) <= 127
        assert len({s for s, _ in cx}) == min(n, 127)
        for sop in {s for s, _ in cx}:
            assert JPEGBaseline8Bit in [t for s, ts in cx if s == sop for t in ts]


class TestRetrieve:
    def test_loops_counted_as_images(self, archive):
        """46 loops that a PACS shows as ~1600 images are not a loss."""
        r = diagnose(archive([make(frames=35, ts=JPEGBaseline8Bit) for _ in range(6)],
                             announced=207))
        c = codes(r)
        assert r["verdict"] == "info", r["findings"]
        assert c["frames_not_objects"]["params"] == {"objects": 6, "frames": 210}
        assert "count_is_frames" in c and "count_mismatch" not in c
        assert c["retrieved_completely"]["params"]["n"] == 6
        assert r["groups"][0]["ts"] == JPEGBaseline8Bit

    def test_no_patient_data_in_result(self, archive):
        text = json.dumps(diagnose(archive([make(PatientBirthDate="19700101")])))
        assert "SECRET" not in text and "Secret" not in text

    def test_abort_is_pinned_to_the_object(self, archive):
        objects = [make() for _ in range(6)]
        bad = str(objects[2].SOPInstanceUID)
        r = diagnose(archive(objects, abort_on=[bad]))
        c = codes(r)
        assert c["retrieve_failed"]["params"]["status"] == "ABORTED"
        assert c["objects_not_delivered"]["examples"] == [bad]
        assert c["objects_not_delivered"]["rows"][0]["status"] == "ABORTED"
        assert c["only_individually"]["params"]["n"] == 3
        assert r["study"]["received"] == 5

    def test_status_and_comment_are_reported(self, archive):
        objects = [make() for _ in range(3)]
        r = diagnose(archive(objects, refuse=[str(objects[1].SOPInstanceUID)]))
        row = codes(r)["objects_not_delivered"]["rows"][0]
        assert (row["status"], row["comment"]) == ("C001", "Cannot read object")

    def test_private_class_is_retrieved_and_flagged(self, archive):
        r = diagnose(archive([make(), make(sop=PRIVATE)]))
        c = codes(r)
        assert c["private_sop"]["params"]["n"] == 1
        assert r["study"]["received"] == 2

    def test_get_unsupported(self, archive):
        r = diagnose(archive([make()], get=False))
        assert r["findings"][0]["code"] == "retrieve_not_supported"

    def test_query_only(self, archive):
        r = diagnose(archive([make()], announced=5), method="none")
        assert "count_mismatch" in codes(r)
        assert r["objects"][0]["state"] == "not_tested"

    def test_by_accession(self, archive):
        r = diagnose(archive([make()]), study_uid="", accession="ACC1")
        assert r["study"]["uid"] == STUDY

    def test_not_found_and_unreachable(self, archive):
        a = archive([make()])
        assert codes(diagnose(a, study_uid="1.2.3")).keys() == {"study_not_found"}
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            a.address["port"] = s.getsockname()[1]
        assert codes(diagnose(a)).keys() == {"source_unreachable"}

    def test_query_refused(self, archive):
        c = codes(diagnose(archive([make()], find_status=0xC000)))
        assert c["query_failed"]["params"] == {"level": "STUDY", "status": "C000"}

    def test_reference(self, archive):
        objects = [make() for _ in range(4)]
        r = diagnose(archive(objects[:3]), reference=archive(objects).address)
        f = codes(r)["missing_vs_reference"]
        assert f["examples"] == [str(objects[3].SOPInstanceUID)]
        assert r["findings"][0] is f

    def test_cancel(self, archive):
        a = archive([make() for _ in range(3)])
        d = StudyDiagnosis("TOOL", a.address, study_uid=STUDY)
        d.cancel()
        with pytest.raises(DiagnosisCancelled):
            d.run()

    def test_damage_survives_transfer(self, archive):
        short = make(frames=4)
        short.PixelData = short.PixelData[:300]
        r = diagnose(archive([make(), short]))
        f = codes(r)["pixel_data_short"]
        assert f["examples"] == [str(short.SOPInstanceUID)]
        assert r["verdict"] == "error"

    def test_temp_files_are_removed(self, archive, tmp_path, monkeypatch):
        monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
        diagnose(archive([make()]))
        assert os.listdir(tmp_path) == []


class TestTarget:
    def test_refused_class_and_syntax(self, archive, receiver_system):
        srv, target = receiver_system([(US_MF, [ExplicitVRLittleEndian])])
        r = diagnose(archive([make(ts=JPEGBaseline8Bit), make(), make(sop=PRIVATE)]),
                     target=target)
        c = codes(r)
        assert c["target_refuses_class"]["params"]["n"] == 1
        assert c["target_refuses_class"]["params"]["left"] == 2
        assert c["target_needs_conversion"]["params"]["n"] == 1
        assert r["findings"][0]["code"] == "target_refuses_class"
        assert srv.stored == []         # negotiation only, nothing sent

    def test_everything_refused(self, archive, receiver_system):
        _, target = receiver_system([(US, [ExplicitVRLittleEndian])])
        c = codes(diagnose(archive([make()]), target=target))
        assert c["target_refuses_class"]["params"]["left"] == 0

    def test_accepts_all(self, archive, receiver_system):
        _, target = receiver_system([(US_MF, [ExplicitVRLittleEndian])])
        assert "target_accepts_all" in codes(diagnose(archive([make()]), target=target))

    def test_unknown_syntax_without_retrieve(self, archive, receiver_system):
        _, target = receiver_system([(US_MF, [JPEGBaseline8Bit])])
        r = diagnose(archive([make()]), target=target, method="none")
        assert r["groups"][0]["target"] == "unknown_syntax"


class TestInspect:
    def check(self, tmp_path, ds, **expect):
        path = tmp_path / "x.dcm"
        ds.save_as(path, enforce_file_format=True)
        info = inspect_file(str(path), {"study_uid": STUDY, **expect})
        return {c for c, _ in info["issues"]}

    def test_good_objects(self, tmp_path):
        assert self.check(tmp_path, make(frames=3)) == set()
        assert self.check(tmp_path, make(frames=3, ts=JPEGBaseline8Bit)) == set()

    def test_missing_frames(self, tmp_path):
        ds = make(frames=3, ts=JPEGBaseline8Bit)
        ds.NumberOfFrames = 5
        assert self.check(tmp_path, ds) == {"missing_frames"}

    def test_damaged_frame(self, tmp_path):
        ds = make(frames=3, ts=JPEGBaseline8Bit)
        ds.PixelData = encapsulate([JPEG, JPEG[:60], JPEG])
        assert self.check(tmp_path, ds) == {"damaged_frames"}

    def test_undecodable_frame(self, tmp_path):
        ds = make(ts=JPEGBaseline8Bit)
        ds.PixelData = encapsulate([JPEG[:2] + b"\x00" * 40 + JPEG[-2:]])
        assert self.check(tmp_path, ds) == {"decode_failed"}

    def test_identifiers(self, tmp_path):
        assert self.check(tmp_path, make(), study_uid="1.2.3") == {"uid_mismatch"}
        assert "missing_uid" in self.check(tmp_path, make(SeriesInstanceUID=""))

    def test_no_pixels(self, tmp_path):
        ds = make()
        del ds.PixelData
        assert self.check(tmp_path, ds) == {"no_pixel_data"}

    def test_invalid_value_does_not_leak(self, tmp_path):
        ds = make()
        with pytest.warns(UserWarning):
            ds.StudyDate = "SECRETDATE"
        path = tmp_path / "x.dcm"
        ds.save_as(path, enforce_file_format=True)
        issues = inspect_file(str(path), {"study_uid": STUDY})["issues"]
        assert issues and all("SECRET" not in d for _, d in issues)

    def test_truncated_and_garbage(self, tmp_path):
        path = tmp_path / "x.dcm"
        ds = make()
        ds.add_new(0x00204000, "LT", "comment " * 20)
        del ds.PixelData, ds.Rows, ds.Columns, ds.BitsAllocated
        for e in ("SamplesPerPixel", "PhotometricInterpretation", "BitsStored", "HighBit",
                  "PixelRepresentation"):
            delattr(ds, e)
        ds.save_as(path, enforce_file_format=True)
        path.write_bytes(path.read_bytes()[:-50])
        assert "truncated_element" in {c for c, _ in inspect_file(str(path), {})["issues"]}
        path.write_bytes(b"not dicom")
        assert inspect_file(str(path), {})["issues"][0][0] == "unreadable"


# ── through the web API ───────────────────────────────────────────────────────

from tests.test_web_api import app, authed_client, client  # noqa: E402,F401


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run_job(c, body):
    resp = c.post("/api/dicom/diagnose", json=body)
    assert resp.status_code == 200, resp.data
    for _ in range(300):
        job = c.get(f"/api/jobs/{resp.get_json()['job_id']}").get_json()["job"]
        if job["state"] != "running":
            return job
        time.sleep(0.1)
    raise AssertionError("diagnosis did not finish")


class TestApi:
    def test_requires_login(self, client):  # noqa: F811
        assert client.post("/api/dicom/diagnose", json={}).status_code in (302, 401, 503)

    def test_input_checks(self, authed_client):  # noqa: F811
        base = {"ae_title": "A", "host": "127.0.0.1", "port": 104}
        for bad in ({}, base, {**base, "study_uid": "1.*"},
                    {**base, "study_uid": "1.2", "method": "x"},
                    {**base, "study_uid": "1.2", "target": {"ae_title": "B"}},
                    {**base, "study_uid": "1.2", "target": "B"}):
            assert authed_client.post("/api/dicom/diagnose", json=bad).status_code == 400
        assert authed_client.post("/api/dicom/diagnose/nope/cancel").status_code == 404

    @pytest.mark.parametrize("shared", [False, True])
    def test_move(self, authed_client, archive, shared, tmp_path):  # noqa: F811
        import web.context as ctx
        from dicom.operations import SCPListener
        port = _free_port()
        ctx.config["local_ae"] = {"ae_title": "TOOL", "port": port}
        a = archive([make(ts=JPEGBaseline8Bit), make(sop=PRIVATE)], destinations={"TOOL": port})
        listener = None
        if shared:
            listener = SCPListener("TOOL", port, storage_dir=str(tmp_path / "recv"))
            listener.start()
            ctx._scp_listener = listener
        try:
            job = _run_job(authed_client, {**a.address, "study_uid": STUDY, "method": "move"})
            assert job["state"] == "completed", job
            assert job["result"]["study"]["received"] == 2, job["result"]["findings"]
            assert "retrieved_completely" in codes(job["result"])
            if shared:
                assert listener.running and listener.store_tap is None
                assert not list((tmp_path / "recv").rglob("*.dcm"))
        finally:
            ctx._scp_listener = None
            if listener:
                listener.stop()

    def test_move_unknown_destination(self, authed_client, archive):  # noqa: F811
        import web.context as ctx
        ctx.config["local_ae"] = {"ae_title": "TOOL", "port": _free_port()}
        a = archive([make()])
        job = _run_job(authed_client, {**a.address, "study_uid": STUDY, "method": "move"})
        assert job["result"]["findings"][0]["code"] == "move_destination_unknown"


def _emitted():
    """Finding codes in the backend source."""
    import re
    from dicom import diagnose as mod
    src = open(mod.__file__, encoding="utf-8").read()
    found = set(re.findall(r'_add\(\s*"([a-z_]+)"', src)) - {"source_", "target_"}
    found |= set(StudyDiagnosis._OBJECT_ISSUES) | {"retrieve_not_supported",
                                                   "retrieve_no_association"}
    for prefix in ("source_", "target_"):
        found |= {prefix + k for k in ("unreachable", "rejected", "no_contexts")}
    return found - {"target_no_contexts"}


@pytest.mark.parametrize("lang", ["en", "nl"])
def test_every_finding_is_explained(lang):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "locales", f"{lang}.json"), encoding="utf-8") as fh:
        texts = json.load(fh)["diagnose"]
    missing = [f"{c}.{part}" for c in sorted(_emitted()) for part in ("title", "text")
               if not texts["findings"].get(c, {}).get(part)]
    assert not missing
    assert set(texts["findings"]) == _emitted()
