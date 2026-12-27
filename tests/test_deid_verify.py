"""The check after de-identification: is the original patient really gone?"""

import io
import json
import os
import sys
import zipfile

import pydicom
import pytest
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dicom import save_dataset  # noqa: E402
from dicom.deid.verify import (  # noqa: E402
    collect_identifiers, find_identifiers, mask_identifiers, remap_uids)
from tests.test_web_api import app, authed_client  # noqa: E402,F401

CT = "1.2.840.10008.5.1.4.1.1.2"


def make(**values):
    ds = Dataset()
    ds.SOPClassUID, ds.SOPInstanceUID = CT, "1.2.3.4.5"
    ds.StudyInstanceUID, ds.SeriesInstanceUID = "1.2.3.4", "1.2.3.4.1"
    ds.FrameOfReferenceUID = "1.2.3.4.9"
    ds.PatientName, ds.PatientID = "van der Linden^José", "4711815"
    ds.PatientBirthDate, ds.AccessionNumber = "19600312", "ACC20261"
    ds.Modality, ds.StudyDate = "CT", "20260102"
    for k, v in values.items():
        setattr(ds, k, v)
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.file_meta.MediaStorageSOPClassUID = CT
    ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    return ds


def item(**values):
    ds = Dataset()
    for k, v in values.items():
        setattr(ds, k, v)
    return ds


def hits(original=None, **result):
    ids = collect_identifiers(original or make())
    ds = Dataset()
    for k, v in result.items():
        setattr(ds, k, v)
    return find_identifiers(ds, ids)


class TestSearch:
    @pytest.mark.parametrize("text", [
        "CT van der Linden", "LINDEN, JOSE", "scan for jose van der linden", "J. van der Linden",
        "id 4711815", "acc:ACC20261", "geb. 12-03-1960", "born 1960-03-12", "uid 1.2.3.4",
    ])
    def test_found_in_text(self, text):
        assert hits(SeriesDescription=text) == ["SeriesDescription (0008,103E)"]

    @pytest.mark.parametrize("text", [
        "CT Lindenberg", "14711815", "4711815A", "Linde", "1.2.3.44", "Thorax AP"])
    def test_part_of_something_else_is_not_a_match(self, text):
        assert hits(SeriesDescription=text) == []

    def test_short_name_only_counts_as_whole_value_or_with_first_name(self):
        bos = make(PatientName="Bos^Jan")
        assert hits(bos, SeriesDescription="CT bos 3mm") == []
        assert hits(bos, SeriesDescription="CT Bos Jan") != []
        assert hits(bos, OperatorsName="Bos") != []

    def test_surname_that_is_a_manufacturer_or_code(self):
        philips = make(PatientName="Philips^Anna")
        assert hits(philips, Manufacturer="Philips") == []
        assert hits(philips, CodeMeaning="Philips") == []
        assert hits(philips, StudyDescription="Philips anna") != []

    def test_nested_uid_and_dates(self):
        found = hits(RequestAttributesSequence=[item(StudyInstanceUID="1.2.3.4")])
        assert found == ["RequestAttributesSequence (0040,0275) > StudyInstanceUID (0020,000D)"]
        # A study on the day of birth is not a leak, it is a newborn.
        assert hits(StudyDate="19600312") == []

    def test_binary_attributes(self):
        assert hits(EncapsulatedDocument=b"%PDF patient 4711815 \x00") != []
        assert hits(EncapsulatedDocument=b"%PDF nothing here \x00\x00") == []

    def test_replacement_values_are_not_leaks(self):
        ids = collect_identifiers(make(PatientName="Anonymous", PatientID="ANON"),
                                  replacements=("Anonymous", "ANON"))
        assert find_identifiers(make(PatientName="Anonymous", PatientID="ANON",
                                     StudyInstanceUID="1", SeriesInstanceUID="1",
                                     SOPInstanceUID="1", FrameOfReferenceUID="1",
                                     PatientBirthDate="", AccessionNumber=""), ids) == []

    def test_kept_on_purpose(self):
        ids = collect_identifiers(make(), keep=[0x00080050], uids=False)
        ds = item(AccessionNumber="ACC20261", StudyInstanceUID="1.2.3.4")
        assert find_identifiers(ds, ids) == []


class TestMask:
    def test_only_the_identifier_disappears(self):
        ds = item(StudyDescription="CT van der Linden 3mm", ImageType=["ORIGINAL", "4711815"])
        touched = mask_identifiers(ds, collect_identifiers(make()))
        assert ds.StudyDescription == "CT *** 3mm"
        assert list(ds.ImageType) == ["ORIGINAL", "REMOVED"]
        assert len(touched) == 2 and "Linden" not in " ".join(touched)

    def test_private_blob_is_dropped_document_is_reported(self):
        ds = item(EncapsulatedDocument=b"patient 4711815 ")
        ds.add_new((0x0009, 0x0010), "LO", "VENDOR")
        ds.add_new((0x0009, 0x1001), "UN", b"id=4711815;")
        ids = collect_identifiers(make())
        assert mask_identifiers(ds, ids) == ["Private Creator (0009,1001)"] or \
            (0x0009, 0x1001) not in ds
        assert find_identifiers(ds, ids) == ["EncapsulatedDocument (0042,0011)"]


def test_remap_uids_everywhere():
    ds = make(ReferencedImageSequence=[item(ReferencedSOPClassUID=CT,
                                            ReferencedSOPInstanceUID="9.9.9")],
              RequestAttributesSequence=[item(StudyInstanceUID="1.2.3.4")])
    ds.add_new((0x0009, 0x0010), "LO", "VENDOR")
    ds.add_new((0x0009, 0x1001), "UI", "1.2.3.4")
    n = iter(range(100))
    mapping = {}
    remap_uids(ds, mapping, lambda: f"2.25.{next(n)}")
    assert ds.SOPClassUID == CT
    assert ds.ReferencedImageSequence[0].ReferencedSOPClassUID == CT
    assert ds.ReferencedImageSequence[0].ReferencedSOPInstanceUID == mapping["9.9.9"]
    assert ds.RequestAttributesSequence[0].StudyInstanceUID == ds.StudyInstanceUID
    assert ds[0x0009, 0x1001].value == ds.StudyInstanceUID == mapping["1.2.3.4"]
    assert ds.FrameOfReferenceUID.startswith("2.25.")
    assert ds.file_meta.MediaStorageSOPInstanceUID == ds.SOPInstanceUID


class TestAnonymizerRoute:
    def _post(self, client, ds, name="a.dcm", **form):
        files = ds if isinstance(ds, list) else [ds]
        data = {"files[]": []}
        for i, d in enumerate(files):
            buf = io.BytesIO()
            save_dataset(d, buf)
            buf.seek(0)
            data["files[]"].append((buf, f"{i}_{name}"))
        data.update({"profile": "basic", "patient_name": "Anonymous", "patient_id": "ANON", **form})
        return client.post("/api/dicom/anonymize", data=data, content_type="multipart/form-data")

    @pytest.mark.parametrize("profile", ["basic", "full"])
    def test_nothing_of_the_patient_is_left(self, authed_client, profile):  # noqa: F811
        ds = make(ImageComments="Patient van der Linden", SeriesDescription="Linden thorax",
                  OtherPatientNames="Linden^Pepe",
                  RequestAttributesSequence=[item(StudyInstanceUID="1.2.3.4",
                                                  PatientName="van der Linden^José")])
        resp = self._post(authed_client, ds, profile=profile)
        assert resp.status_code == 200 and resp.headers["X-Anonymize-Failed"] == "0"
        with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
            out = pydicom.dcmread(io.BytesIO(zf.read("00001.dcm")))
            report = zf.read("ANONYMIZATION_WARNINGS.txt").decode()
        text = str(out)
        for secret in ("Linden", "4711815", "ACC20261", "1.2.3.4", "19600312"):
            assert secret not in text
            assert secret not in report
        assert "ImageComments (0020,4000)" in report
        assert out.RequestAttributesSequence[0].PatientName == "Anonymous"
        assert out.StudyDate == "20260102"

    def test_file_that_cannot_be_cleaned_is_withheld(self, authed_client):  # noqa: F811
        bad = make(EncapsulatedDocument=b"patient 4711815 ")
        resp = self._post(authed_client, [make(), bad])
        assert resp.headers["X-Anonymize-Failed"] == "1"
        with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
            assert "00002.dcm" not in zf.namelist()
            assert "NOT in this archive" in zf.read("ANONYMIZATION_WARNINGS.txt").decode()
        assert self._post(authed_client, bad).status_code == 400

    def test_custom_profile_may_keep_the_accession_number(self, authed_client):  # noqa: F811
        resp = self._post(authed_client, make(), profile="mine",
                          custom_tags=json.dumps(["(0010,0030)"]))
        with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
            out = pydicom.dcmread(io.BytesIO(zf.read("00001.dcm")))
        assert out.AccessionNumber == "ACC20261"
