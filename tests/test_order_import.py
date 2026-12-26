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
