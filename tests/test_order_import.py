"""Attaching outside studies to a worklist order."""

import io
import os
import sys
import time

import pydicom
import pytest
from pydicom.dataset import Dataset
from pynetdicom import AE, evt

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dicom import order_import as oi, save_dataset  # noqa: E402
from tests.test_relay import make_ds  # noqa: E402
from tests.test_security_features import _login, admin, app, regular  # noqa: E402,F401

CT = "1.2.840.10008.5.1.4.1.1.2"
ORDER = {"PatientName": "Doe^John", "PatientID": "900", "PatientBirthDate": "19700101",
         "PatientSex": "M", "Accession": "ACC9", "StudyInstanceUID": "1.2.3.9",
         "RequestedProcedureID": "RP1", "Procedure": "Import CD", "StepID": "S1"}


def study(**over):
    return {"PatientName": "Doe^John", "PatientID": "1", "PatientBirthDate": "19700101",
            "PatientSex": "M", **over}


def data(ds) -> bytes:
    buf = io.BytesIO()
    save_dataset(ds, buf)
    return buf.getvalue()


class TestCompare:
    @pytest.mark.parametrize("name,result", [
        ("Doe^John", "same"), ("DOE^JOHN^^^", "same"), ("John Doe", "same"), ("Döe^John", "same"),
        ("Doe^J", "similar"), ("Doe-Smith^John", "similar"),
        ("Smith^John", "differs"), ("", "unknown")])
    def test_names(self, name, result):
        assert oi.compare(study(PatientName=name), ORDER)[0]["result"] == result

    @pytest.mark.parametrize("over,bad", [
        ({}, False), ({"PatientName": "Doe^J"}, False), ({"PatientBirthDate": "19700102"}, True),
        ({"PatientSex": "F"}, True), ({"PatientSex": ""}, False), ({"PatientBirthDate": ""}, True),
        ({"PatientName": "Smith^John"}, True)])
    def test_when_to_warn(self, over, bad):
        assert oi.mismatch(oi.compare(study(**over), ORDER)) is bad


class TestAttach:
    def _attached(self, ds, order=ORDER, new_study=True):
        row = {k: str(ds.get(k, "")) for k in oi.SUMMARY_TAGS}
        mapping = oi.uid_mapping([row], order["StudyInstanceUID"]) if new_study else None
        ds = pydicom.dcmread(io.BytesIO(data(ds)))
        oi.attach(ds, order, mapping, modified_by="ME")
        return pydicom.dcmread(io.BytesIO(data(ds)))

    def test_identity_uids_and_trace(self):
        ds = make_ds()
        ds.IssuerOfPatientID = "ELSEWHERE"
        old = {k: str(ds[k].value) for k in ("StudyInstanceUID", "SeriesInstanceUID",
                                             "SOPInstanceUID", "PatientID")}
        ref = Dataset()
        ref.ReferencedSOPClassUID, ref.ReferencedSOPInstanceUID = CT, ds.SOPInstanceUID
        ds.ReferencedImageSequence = [ref]
        out = self._attached(ds)
        assert (out.PatientID, out.PatientName, out.AccessionNumber) == ("900", "Doe^John", "ACC9")
        assert out.StudyInstanceUID == "1.2.3.9" and "IssuerOfPatientID" not in out
        assert out.SOPInstanceUID != old["SOPInstanceUID"]
        assert out.file_meta.MediaStorageSOPInstanceUID == out.SOPInstanceUID
        assert out.ReferencedImageSequence[0].ReferencedSOPInstanceUID == out.SOPInstanceUID
        before = out.OriginalAttributesSequence[0].ModifiedAttributesSequence[0]
        assert {k: before[k].value for k in old} == old
        assert before.IssuerOfPatientID == "ELSEWHERE"
        assert out.RequestAttributesSequence[0].RequestedProcedureID == "RP1"
        again = self._attached(ds)
        assert again.SOPInstanceUID == out.SOPInstanceUID       # no duplicates on a second import

    def test_history_is_kept(self):
        once = self._attached(make_ds())
        first = once.OriginalAttributesSequence[0].ModifiedAttributesSequence[0].SOPInstanceUID
        twice = self._attached(once, {**ORDER, "PatientID": "901", "StudyInstanceUID": "1.2.3.10"})
        assert len(twice.OriginalAttributesSequence) == 2
        assert twice.OriginalAttributesSequence[0].ModifiedAttributesSequence[0] \
            .SOPInstanceUID == first

    def test_keep_uids(self):
        ds = make_ds()
        out = self._attached(ds, new_study=False)
        assert (out.StudyInstanceUID, out.SOPInstanceUID) == (ds.StudyInstanceUID,
                                                              ds.SOPInstanceUID)

    def test_name_outside_the_character_set(self):
        ds = make_ds()
        ds.SpecificCharacterSet = "ISO_IR 100"
        ds.InstitutionName = "Zürich"
        item = Dataset()
        item.SpecificCharacterSet = "ISO_IR 100"
        item.CodeMeaning = "Übersicht"
        ds.ProcedureCodeSequence = [item]
        out = self._attached(ds, {**ORDER, "PatientName": "Łoś^Żaneta"})
        assert out.PatientName == "Łoś^Żaneta" and out.InstitutionName == "Zürich"
        assert out.ProcedureCodeSequence[0].CodeMeaning == "Übersicht"


@pytest.fixture()
def pacs():
    got = []

    def store(event):
        got.append(event.dataset)
        return got.status if hasattr(got, "status") else 0x0000
    ae = AE(ae_title="PACS")
    ae.add_supported_context(CT)
    srv = ae.start_server(("127.0.0.1", 0), block=False, evt_handlers=[(evt.EVT_C_STORE, store)])
    yield {"got": got, "ae": {"ae_title": "PACS", "host": "127.0.0.1",
                              "port": srv.server_address[1]}}
    srv.shutdown()


def _wait(client, job_id):
    for _ in range(100):
        job = client.get(f"/api/jobs/{job_id}").get_json()
        job = job.get("job", job)
        if job["state"] != "running":
            return job
        time.sleep(0.1)
    raise AssertionError("job did not finish")


class TestApi:
    def _upload(self, client, *sets, import_id=""):
        files = [(io.BytesIO(data(ds)), f"CD/IM{i}") for i, ds in enumerate(sets)]
        files.append((io.BytesIO(b"MZ viewer"), "CD/viewer.exe"))
        r = client.post("/api/import", data={"files[]": files, "import_id": import_id},
                        content_type="multipart/form-data")
        assert r.status_code == 200, r.get_json()
        return r.get_json()

    def test_whole_flow(self, admin, regular, pacs, tmp_path):  # noqa: F811
        a, b = make_ds(sop_uid="1.2.3.4.1"), make_ds(sop_uid="1.2.3.4.2")
        res = self._upload(admin, a)
        res = self._upload(admin, a, b, import_id=res["import_id"])
        assert (res["images"], res["skipped"], len(res["studies"])) == (2, 2, 1)
        url = f"/api/import/{res['import_id']}"
        s = res["studies"][0]
        order = {**ORDER, "PatientBirthDate": "19991231", "PatientName": s["PatientName"]}
        body = {"studies": [s["key"]], "order": order, **pacs["ae"]}

        assert regular.post(url + "/check", json=body).status_code == 404
        assert admin.post(url + "/check", json=body).get_json()["mismatch"] is True
        r = admin.post(url + "/send", json=body)
        assert r.status_code == 409 and r.get_json()["mismatch"] and pacs["got"] == []

        r = admin.post(url + "/send", json={**body, "confirmed": True})
        job = _wait(admin, r.get_json()["job_id"])
        assert job["state"] == "completed", job
        assert [d.PatientID for d in pacs["got"]] == ["900", "900"]
        assert {d.StudyInstanceUID for d in pacs["got"]} == {"1.2.3.9"}
        assert admin.post(url + "/check", json=body).status_code == 404
        left = [f for _d, _s, fs in os.walk(tmp_path / "import_staging") for f in fs]
        assert left == []

    def test_refused_images_can_be_sent_again(self, admin, pacs):  # noqa: F811
        import web.routes.import_routes as ir
        res = self._upload(admin, make_ds())
        order = {**ORDER, **{k: res["studies"][0][k] for k in
                             ("PatientName", "PatientBirthDate", "PatientSex")}}
        order["PatientBirthDate"] = order["PatientBirthDate"] or "19700101"
        body = {"studies": [res["studies"][0]["key"]], "order": order, "confirmed": True,
                "ae_title": "PACS", "host": "127.0.0.1", "port": 1}
        url = f"/api/import/{res['import_id']}/send"
        job = _wait(admin, admin.post(url, json=body).get_json()["job_id"])
        assert job["state"] == "error" and job["remaining"] == 1
        assert res["import_id"] in ir._imports
        job = _wait(admin, admin.post(url, json={**body, **pacs["ae"]}).get_json()["job_id"])
        assert job["state"] == "completed"

    def test_order_without_study_uid(self, admin, pacs):  # noqa: F811
        res = self._upload(admin, make_ds())
        body = {"studies": [res["studies"][0]["key"]], "order": {**ORDER, "StudyInstanceUID": ""},
                "confirmed": True, **pacs["ae"]}
        r = admin.post(f"/api/import/{res['import_id']}/send", json=body)
        assert r.status_code == 400 and "Study Instance UID" in r.get_json()["error"]


class Pacs:
    """An archive that keeps what it receives, like the real one."""

    def __init__(self, get=True, local=("PACSADMIN", 0)):
        from pynetdicom import build_context, sop_class as sc
        self.objects, self.refuse, self.late = {}, set(), []
        self.find_sop = sc.StudyRootQueryRetrieveInformationModelFind
        ae = AE(ae_title="PACS")
        ae.add_supported_context(self.find_sop)
        ae.add_supported_context(sc.StudyRootQueryRetrieveInformationModelMove)
        if get:
            ae.add_supported_context(sc.StudyRootQueryRetrieveInformationModelGet)
        ae.add_supported_context(CT, scu_role=True, scp_role=True)
        self.contexts = [build_context(CT)]
        self.local = local
        self.srv = ae.start_server(("127.0.0.1", 0), block=False, evt_handlers=[
            (evt.EVT_C_FIND, self.find), (evt.EVT_C_GET, self.get), (evt.EVT_C_MOVE, self.move),
            (evt.EVT_C_STORE, self.store)])
        self.ae = {"ae_title": "PACS", "host": "127.0.0.1", "port": self.srv.server_address[1]}

    def add(self, *sets):
        for ds in sets:
            self.objects[ds.SOPInstanceUID] = ds

    def store(self, event):
        ds = event.dataset
        ds.file_meta = event.file_meta
        self.add(ds)
        return 0

    def of(self, study_uid):
        return [d for d in self.objects.values() if d.StudyInstanceUID == study_uid]

    def find(self, event):
        q = event.identifier
        seen = set()
        for ds in self.of(q.StudyInstanceUID):
            r = Dataset()
            r.QueryRetrieveLevel = q.QueryRetrieveLevel
            r.StudyInstanceUID = ds.StudyInstanceUID
            if q.QueryRetrieveLevel != "STUDY":
                r.SeriesInstanceUID = ds.SeriesInstanceUID
            if q.QueryRetrieveLevel == "IMAGE":
                r.SOPInstanceUID, r.SOPClassUID = ds.SOPInstanceUID, ds.SOPClassUID
            key = str(r)
            if key not in seen:
                seen.add(key)
                yield 0xFF00, r

    def get(self, event):
        wanted = event.identifier.get("SOPInstanceUID")
        found = [d for d in self.of(event.identifier.StudyInstanceUID)
                 if d.SOPInstanceUID not in self.refuse
                 and (not wanted or d.SOPInstanceUID == wanted)]
        yield len(found)
        for ds in found:
            yield 0xFF00, ds
        self.add(*self.late)
        self.late = []

    def move(self, event):
        if event.move_destination.strip() != self.local[0]:
            yield None, None
            return
        yield "127.0.0.1", self.local[1], {"contexts": self.contexts}
        yield from self.get(event)


@pytest.fixture()
def archive():
    made = []

    def build(**kw):
        made.append(Pacs(**kw))
        return made[-1]
    yield build
    for a in made:
        a.srv.shutdown()


class TestFromPacs:
    """Images that are in the PACS already, without an order."""

    @staticmethod
    def _outside(n=2):
        sets = [make_ds(sop_uid=f"1.2.3.7.{i}") for i in range(n)]
        for ds in sets:
            ds.PatientBirthDate = "19700101"
        return sets

    @staticmethod
    def _order(ds, **over):
        return {**ORDER, "PatientName": str(ds.PatientName), "PatientSex": "", **over}

    def _fetch(self, client, pacs, uid):
        r = client.post("/api/import/fetch", json={**pacs.ae, "study_uid": uid})
        assert r.status_code == 200, r.get_json()
        return _wait(client, r.get_json()["job_id"])

    def _send(self, client, pacs, job, order, **over):
        r = client.post(f"/api/import/{job['import_id']}/send", json={
            "studies": [s["key"] for s in job["studies"]], "order": order, **pacs.ae, **over})
        return r, (_wait(client, r.get_json()["job_id"]) if r.status_code == 200 else None)

    def test_original_stays_and_a_new_study_appears(self, admin, archive):  # noqa: F811
        pacs, sets = archive(), self._outside()
        pacs.add(*sets)
        uid = sets[0].StudyInstanceUID
        job = self._fetch(admin, pacs, uid)
        assert job["state"] == "completed", job
        assert (job["received"], job["expected"]) == (2, 2)
        _r, sent = self._send(admin, pacs, job, self._order(sets[0]))
        assert sent["state"] == "completed" and (sent["listed"], sent["late"]) == (2, 0), sent
        assert [d.PatientID for d in pacs.of(uid)] == ["PAT001"] * 2
        new = pacs.of("1.2.3.9")
        assert [d.PatientID for d in new] == ["900", "900"] and len(pacs.objects) == 4
        assert not {d.SeriesInstanceUID for d in new} & {d.SeriesInstanceUID for d in sets}

        job = self._fetch(admin, pacs, uid)          # doing it again adds nothing
        self._send(admin, pacs, job, self._order(sets[0]))
        assert len(pacs.objects) == 4

    def test_uses_c_move_without_c_get(self, admin, archive, monkeypatch):  # noqa: F811
        import socket
        import web.context as ctx
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        monkeypatch.setitem(ctx.config, "local_ae", {"ae_title": "PACSADMIN", "port": port})
        pacs, sets = archive(get=False, local=("PACSADMIN", port)), self._outside()
        pacs.add(*sets)
        job = self._fetch(admin, pacs, sets[0].StudyInstanceUID)
        assert job["state"] == "completed" and job["received"] == 2, job

        pacs.local = ("OTHER", port)
        job = self._fetch(admin, pacs, sets[0].StudyInstanceUID)
        assert job["state"] == "error" and "does not know the C-MOVE destination" in job["message"]

    def test_incomplete_retrieve_must_be_accepted(self, admin, archive):  # noqa: F811
        pacs, sets = archive(), self._outside(3)
        pacs.add(*sets)
        pacs.refuse = {"1.2.3.7.1"}
        job = self._fetch(admin, pacs, sets[0].StudyInstanceUID)
        assert (job["received"], job["expected"]) == (2, 3)
        r, _ = self._send(admin, pacs, job, self._order(sets[0]))
        assert r.status_code == 409 and r.get_json()["missing"] == 1
        _r, sent = self._send(admin, pacs, job, self._order(sets[0]), accept_incomplete=True)
        assert sent["state"] == "completed" and sent["late"] == 0

    def test_images_that_arrive_meanwhile_are_reported(self, admin, archive):  # noqa: F811
        pacs, sets = archive(), self._outside(3)
        pacs.add(*sets[:2])
        pacs.late = sets[2:]
        job = self._fetch(admin, pacs, sets[0].StudyInstanceUID)
        _r, sent = self._send(admin, pacs, job, self._order(sets[0]))
        assert sent["late"] == 1

    def test_uids_always_change(self, admin, archive):  # noqa: F811
        pacs, sets = archive(), self._outside()
        pacs.add(*sets)
        uid = sets[0].StudyInstanceUID
        job = self._fetch(admin, pacs, uid)
        for order, over in ((self._order(sets[0]), {"study_uid": "keep"}),
                            (self._order(sets[0], StudyInstanceUID=uid), {})):
            r, _ = self._send(admin, pacs, job, order, **over)
            assert r.status_code == 400
        _r, sent = self._send(admin, pacs, job, self._order(sets[0], StudyInstanceUID=""))
        assert sent["state"] == "completed"
        assert {d.StudyInstanceUID for d in pacs.objects.values()} - {uid} and \
            len(pacs.of(uid)) == 2

    def test_unknown_study_and_cancel(self, admin, archive, tmp_path):  # noqa: F811
        pacs = archive()
        job = self._fetch(admin, pacs, "1.2.3")
        assert job["state"] == "error" and "does not have this study" in job["message"]
        assert admin.delete(f"/api/import/{job['import_id']}").status_code == 200
        assert os.listdir(tmp_path / "import_staging") == []
