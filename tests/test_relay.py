"""Tests for the anonymisation relay (dicom/deid/*, dicom/relay.py, relay routes).

Covers the de-identification engine (PS3.15 Basic Profile + options), the
CTP-compatible condition language and pixel signature library, burned-in
blackout, the key store, and an end-to-end run over real DICOM associations:
a "PACS" sends a study to the relay, the relay de-identifies it and sends it
back to that PACS on its own.
"""

import io
import json
import os
import socket
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

np = pytest.importorskip("numpy")
import pydicom  # noqa: E402
from pydicom.dataset import Dataset, FileMetaDataset  # noqa: E402
from pydicom.uid import ExplicitVRLittleEndian  # noqa: E402

from dicom import save_dataset  # noqa: E402
from dicom.deid import pixels as px  # noqa: E402
from dicom.deid.conditions import ConditionError, parse_condition  # noqa: E402
from dicom.deid.profile import DeidOptions, Deidentifier, date_shift_days  # noqa: E402
from dicom.deid.store import KeyStore, PseudonymConflict, UnknownPatient  # noqa: E402

SECRET = b"s" * 32
US_SOP = "1.2.840.10008.5.1.4.1.1.6.1"
CT_SOP = "1.2.840.10008.5.1.4.1.1.2"


def make_ds(*, modality="CT", sop=CT_SOP, rows=64, cols=64, rgb=False,
            manufacturer="ACME", model="Scanner 1", sop_uid="1.2.826.0.1.3680043.2.1.1",
            study_uid="1.2.826.0.1.3680043.2.1", series_uid="1.2.826.0.1.3680043.2.1.2",
            patient_id="PAT001", series_description="", burned_in=None, pixels=True):
    fm = FileMetaDataset()
    fm.MediaStorageSOPClassUID = sop
    fm.MediaStorageSOPInstanceUID = sop_uid
    fm.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = Dataset()
    ds.file_meta = fm
    ds.SOPClassUID = sop
    ds.SOPInstanceUID = sop_uid
    ds.StudyInstanceUID = study_uid
    ds.SeriesInstanceUID = series_uid
    ds.FrameOfReferenceUID = "1.2.826.0.1.3680043.2.1.9"
    ds.PatientName = "DOE^JOHN"
    ds.PatientID = patient_id
    ds.PatientBirthDate = "19800615"
    ds.PatientSex = "F"
    ds.PatientWeight = "70"
    ds.StudyDate = "20260310"
    ds.StudyTime = "101500"
    ds.AccessionNumber = "ACC12345"
    ds.StudyDescription = "CT THORAX"
    ds.SeriesDescription = series_description
    ds.InstitutionName = "General Hospital"
    ds.StationName = "CT01"
    ds.ReferringPhysicianName = "SMITH^ANNA"
    ds.OperatorsName = "TECH^BOB"
    ds.Modality = modality
    ds.Manufacturer = manufacturer
    ds.ManufacturerModelName = model
    ds.DeviceSerialNumber = "SN123"
    if burned_in:
        ds.BurnedInAnnotation = burned_in
    other = Dataset()
    other.PatientID = "OTHER-ID-9"
    ds.OtherPatientIDsSequence = [other]
    ref = Dataset()
    ref.ReferencedSOPClassUID = sop
    ref.ReferencedSOPInstanceUID = "1.2.826.0.1.3680043.2.1.1.77"
    ds.ReferencedImageSequence = [ref]
    # Private blocks: one safe (GEMS_ACQU_01 table speed), one unknown.
    ds.add_new(0x00190010, "LO", "GEMS_ACQU_01")
    ds.add_new(0x00191023, "DS", "39.37")       # Table Speed — safe
    ds.add_new(0x00191099, "LO", "DOE JOHN")     # not in the safe list
    ds.add_new(0x00290010, "LO", "ACME PRIVATE")
    ds.add_new(0x00291001, "LO", "PAT001")
    ds.add_new(0x60003000, "OW", b"\x00\x01" * 8)   # overlay data
    ds.add_new(0x60000010, "US", 4)
    if pixels:
        ds.Rows = rows
        ds.Columns = cols
        ds.BitsAllocated = 8
        ds.BitsStored = 8
        ds.HighBit = 7
        ds.PixelRepresentation = 0
        if rgb:
            ds.SamplesPerPixel = 3
            ds.PhotometricInterpretation = "RGB"
            ds.PlanarConfiguration = 0
            ds.PixelData = np.full((rows, cols, 3), 200, np.uint8).tobytes()
        else:
            ds.SamplesPerPixel = 1
            ds.PhotometricInterpretation = "MONOCHROME2"
            ds.PixelData = np.full((rows, cols), 200, np.uint8).tobytes()
    return ds


def roundtrip(ds):
    buf = io.BytesIO()
    save_dataset(ds, buf)
    buf.seek(0)
    return pydicom.dcmread(buf)


# ── Conditions ───────────────────────────────────────────────────────────────

class TestConditions:
    def test_operators_and_precedence(self):
        ds = make_ds(modality="US", manufacturer="Philips Medical")
        assert parse_condition('Modality.equals("US") * Manufacturer.containsIgnoreCase("philips")').matches(ds)
        assert parse_condition('Modality.equals("CT") + Modality.equals("US")').matches(ds)
        assert not parse_condition('!Modality.equals("US")').matches(ds)
        # * binds tighter than +
        assert parse_condition('Modality.equals("CT") * Rows.equals("1") + true.').matches(ds)
        assert not parse_condition('Modality.equals("CT") * ( Rows.equals("1") + true. )').matches(ds)

    def test_tag_syntax_numbers_and_nested_search(self):
        ds = make_ds()
        assert parse_condition('[0008,0070].startsWith("AC")').matches(ds)
        assert parse_condition('Rows.equals("64")').matches(ds)
        # A keyword that only exists inside a sequence is found there.
        assert parse_condition('ReferencedSOPInstanceUID.endsWith(".77")').matches(ds)
        assert parse_condition('ReferencedImageSequence::ReferencedSOPInstanceUID.endsWith(".77")').matches(ds)
        assert parse_condition('Manufacturer.matches("AC.E")').matches(ds)
        assert parse_condition('BurnedInAnnotation.isBlank()').matches(ds)
        assert not parse_condition('BurnedInAnnotation.exists()').matches(ds)

    def test_empty_condition_matches_everything(self):
        assert parse_condition("").matches(make_ds())

    @pytest.mark.parametrize("bad", [
        'Modality.equals("US"', 'Modality.foo("x")', 'Modality.equals(US)',
        'Modality.equals("US") *', '__import__("os").system("x")', 'Manufacturer.matches("(")',
    ])
    def test_syntax_errors(self, bad):
        with pytest.raises(ConditionError):
            parse_condition(bad)


# ── Pixel signatures and blackout ────────────────────────────────────────────

class TestPixels:
    def test_builtin_library_parses(self):
        sigs = px.builtin_signatures()
        assert len(sigs) >= 50
        assert all(s.regions for s in sigs)

    def test_ctp_signature_matches_and_blacks_out(self):
        # Philips iU22 480-line layout: CTP library region (0,0,640,47)
        ds = make_ds(modality="US", sop=US_SOP, rows=480, cols=640, rgb=True,
                     manufacturer="Philips Medical Systems", model="iU22")
        sig = px.find_signature(ds)
        assert sig is not None and (0, 0, 640, 47) in sig.regions
        px.apply_blackout(ds, sig.regions)
        arr = roundtrip(ds).pixel_array
        assert arr[:47].max() == 0
        assert arr[47:].min() == 200

    def test_site_rules_take_precedence(self):
        ds = make_ds(modality="US", sop=US_SOP, rows=480, cols=640, rgb=True,
                     manufacturer="Philips Medical Systems", model="iU22")
        site = px.parse_script('My override\n { Modality.equals("US") }\n (0,0,10,10)')
        assert px.find_signature(ds, site).regions == [(0, 0, 10, 10)]

    def test_monochrome1_fills_with_max_and_multiframe(self):
        ds = make_ds(rows=32, cols=32)
        ds.PhotometricInterpretation = "MONOCHROME1"
        ds.NumberOfFrames = 2
        frames = np.zeros((2, 32, 32), np.uint8)
        frames[:, 20:, :] = 255
        ds.PixelData = frames.tobytes()
        px.apply_blackout(ds, [(0, 0, 32, 8)])
        arr = roundtrip(ds).pixel_array
        assert arr.shape == (2, 32, 32)
        assert (arr[:, :8, :] == 255).all()
        assert (arr[:, 8:20, :] == 0).all()

    def test_jpeg_is_decoded_and_stored_uncompressed(self):
        from PIL import Image
        from pydicom.encaps import encapsulate
        from pydicom.uid import JPEGBaseline8Bit
        ds = make_ds(modality="US", sop=US_SOP, rows=64, cols=64, rgb=True)
        img = Image.fromarray(np.full((64, 64, 3), 200, np.uint8))
        b = io.BytesIO()
        img.save(b, format="JPEG", quality=95)
        ds.PixelData = encapsulate([b.getvalue()])
        ds["PixelData"].VR = "OB"
        ds.PhotometricInterpretation = "YBR_FULL_422"
        ds.file_meta.TransferSyntaxUID = JPEGBaseline8Bit
        px.apply_blackout(ds, [(0, 0, 64, 10)])
        out = roundtrip(ds)
        assert out.file_meta.TransferSyntaxUID == ExplicitVRLittleEndian
        assert out.PhotometricInterpretation == "RGB"
        assert out.pixel_array[:10].max() == 0
        assert out.pixel_array[20:].mean() > 150

    def test_rle_compressed_16bit(self):
        from pydicom.uid import RLELossless
        ds = make_ds(rows=32, cols=32)
        ds.BitsAllocated = 16
        ds.BitsStored = 12
        ds.HighBit = 11
        img = np.full((32, 32), 3000, np.uint16)
        img[31, 31] = 50                       # darkest value → fill value
        ds.PixelData = img.tobytes()
        ds.compress(RLELossless)
        px.apply_blackout(ds, [(0, 0, 32, 4)])
        out = roundtrip(ds)
        assert out.file_meta.TransferSyntaxUID == ExplicitVRLittleEndian
        assert out.pixel_array.dtype == np.uint16
        assert (out.pixel_array[:4] == 50).all()
        assert out.pixel_array[4:31].min() == 3000

    def test_video_cannot_be_cleaned(self):
        ds = make_ds(modality="US", sop=US_SOP)
        ds.file_meta.TransferSyntaxUID = "1.2.840.10008.1.2.4.102"   # MPEG-4 AVC
        with pytest.raises(px.PixelCleanError):
            px.apply_blackout(ds, [(0, 0, 10, 10)])

    def test_risk_detection(self):
        assert px.assess_risk(make_ds()) is None                         # plain CT
        assert px.assess_risk(make_ds(modality="US", sop=US_SOP))         # US
        assert px.assess_risk(make_ds(modality="US", sop=US_SOP, burned_in="NO")) is None
        assert px.assess_risk(make_ds(burned_in="YES"))
        assert px.assess_risk(make_ds(sop="1.2.840.10008.5.1.4.1.1.7", burned_in="NO"))
        assert px.assess_risk(make_ds(modality="XA", series_description="Patient Protocol"))
        assert px.assess_risk(make_ds(modality="CT", series_description="Dose Report"))
        assert px.assess_risk(make_ds(pixels=False, burned_in="YES")) is None

    def test_script_errors_report_line(self):
        with pytest.raises(px.ScriptError) as exc:
            px.parse_script("ok\n{ Modality.equals(\"US\") }\n(0,0,1,1)\n\nbad\n{ Modality.equals(\"US\") }\n")
        assert exc.value.line == 6


# ── Tag de-identification ────────────────────────────────────────────────────

class TestProfile:
    def _apply(self, ds, **opts):
        d = Deidentifier(DeidOptions(**opts), SECRET)
        d.apply(ds, patient_id="STUDY-0001", patient_name="STUDY-0001", accession="ABC123")
        return roundtrip(ds)

    def test_basic_profile(self):
        out = self._apply(make_ds())
        assert out.PatientName == "STUDY-0001" and out.PatientID == "STUDY-0001"
        assert out.AccessionNumber == "ABC123"
        for kw in ("PatientBirthDate", "OtherPatientIDsSequence", "InstitutionName",
                   "StationName", "OperatorsName", "DeviceSerialNumber", "StudyDescription"):
            assert not getattr(out, kw, None), kw
        assert out.ReferringPhysicianName == ""      # Z: present but empty
        assert out.StudyDate == ""
        assert out.PatientIdentityRemoved == "YES"
        assert out.LongitudinalTemporalInformationModified == "REMOVED"
        assert "113100" in [i.CodeValue for i in out.DeidentificationMethodCodeSequence]
        assert 0x60003000 not in out and 0x60000010 not in out   # overlays removed

    def test_uids_are_replaced_consistently(self):
        a = roundtrip(make_ds())
        b_ds = make_ds(sop_uid="1.2.826.0.1.3680043.2.1.2.5")
        out_a = self._apply(make_ds())
        out_b = self._apply(b_ds)
        assert out_a.StudyInstanceUID.startswith("2.25.")
        assert out_a.StudyInstanceUID == out_b.StudyInstanceUID       # same study
        assert out_a.SOPInstanceUID != out_b.SOPInstanceUID
        assert out_a.file_meta.MediaStorageSOPInstanceUID == out_a.SOPInstanceUID
        assert out_a.FrameOfReferenceUID != a.FrameOfReferenceUID
        ref = out_a.ReferencedImageSequence[0]
        assert ref.ReferencedSOPInstanceUID.startswith("2.25.")
        assert ref.ReferencedSOPClassUID == CT_SOP                     # class UIDs stay

    def test_private_tags_safe_list(self):
        out = self._apply(make_ds(), safe_private=True)
        assert out[0x00191023].value == 39.37
        assert 0x00191099 not in out and 0x00291001 not in out and 0x00290010 not in out
        out = self._apply(make_ds(), safe_private=False)
        assert not any(e.tag.group & 1 for e in out)

    def test_options(self):
        out = self._apply(make_ds(), patient_characteristics=True, device_identity=True,
                          institution_identity=True, keep_descriptions=True, dates="keep")
        assert out.PatientSex == "F" and out.PatientAge == "045Y" and out.PatientWeight == 70
        assert out.DeviceSerialNumber == "SN123" and out.StationName == "CT01"
        assert out.InstitutionName == "General Hospital"
        assert out.StudyDescription == "CT THORAX"
        assert out.StudyDate == "20260310"
        assert out.LongitudinalTemporalInformationModified == "UNMODIFIED"
        out = self._apply(make_ds(), uids=True)
        assert out.StudyInstanceUID == "1.2.826.0.1.3680043.2.1"

    def test_date_shift(self):
        days = date_shift_days(SECRET, "PAT001", 30)
        assert -30 <= days <= -1
        assert days == date_shift_days(SECRET, "PAT001", 30)     # deterministic
        ds = make_ds()
        d = Deidentifier(DeidOptions(dates="shift"), SECRET)
        d.apply(ds, patient_id="X", patient_name="X", accession=None, shift_days=-10)
        assert ds.StudyDate == "20260228"
        assert ds.StudyTime == "101500"
        assert ds.LongitudinalTemporalInformationModified == "MODIFIED"

    def test_keep_and_remove_overrides(self):
        out = self._apply(make_ds(), keep_tags=[0x00081010], remove_tags=[0x00080070])
        assert out.StationName == "CT01"
        assert "Manufacturer" not in out

    def test_sr_clean_structured_content(self):
        ds = make_ds(pixels=False, sop="1.2.840.10008.5.1.4.1.1.88.67", modality="SR")
        item_text = Dataset()
        item_text.ValueType = "TEXT"
        item_text.TextValue = "Patient John Doe tolerated well"
        item_name = Dataset()
        item_name.ValueType = "PNAME"
        item_name.PersonName = "DOE^JOHN"
        item_num = Dataset()
        item_num.ValueType = "NUM"
        mv = Dataset()
        mv.NumericValue = "12.5"
        item_num.MeasuredValueSequence = [mv]
        item_uid = Dataset()
        item_uid.ValueType = "UIDREF"
        item_uid.UID = "1.2.826.0.1.3680043.2.1.55"
        ds.ContentSequence = [item_text, item_name, item_num, item_uid]
        out = self._apply(ds, clean_structured_content=True)
        cs = out.ContentSequence
        assert cs[0].TextValue == ""
        assert cs[1].PersonName != "DOE^JOHN"
        assert str(cs[2].MeasuredValueSequence[0].NumericValue) == "12.5"
        assert cs[3].UID.startswith("2.25.")

    def test_sr_content_removed_without_option(self):
        ds = make_ds(pixels=False, sop="1.2.840.10008.5.1.4.1.1.88.11", modality="SR")
        item = Dataset()
        item.ValueType = "TEXT"
        item.TextValue = "Report about John Doe"
        ds.ContentSequence = [item]
        out = self._apply(ds)
        assert len(out.get("ContentSequence", [])) == 0


# ── Key store ────────────────────────────────────────────────────────────────

class TestKeyStore:
    def test_assign_register_lookup(self, tmp_path):
        ks = KeyStore(str(tmp_path / "k.sqlite"))
        assert ks.secret("p1") == ks.secret("p1")
        assert ks.secret("p1") != ks.secret("p2")
        a, new = ks.get_or_assign("p1", "PAT001", prefix="ST-", digits=3)
        assert (a, new) == ("ST-001", True)
        assert ks.get_or_assign("p1", "PAT001", prefix="ST-", digits=3) == ("ST-001", False)
        assert ks.register("p1", "PAT002", "ST-002") == "ST-002"
        b, _ = ks.get_or_assign("p1", "PAT003", prefix="ST-", digits=3)
        assert b == "ST-003"                     # skips the manually used number
        with pytest.raises(PseudonymConflict):
            ks.register("p1", "PAT004", "ST-001")
        with pytest.raises(UnknownPatient):
            ks.get_or_assign("p1", "PAT999", auto_assign=False)
        ks.record_study("p1", "2.25.1", pseudo_patient_id="ST-001", pseudo_accession="AB",
                        modality="CT", original={"study_uid": "1.2.3", "patient_id": "PAT001",
                                                 "accession": "ACC1"}, received=1)
        res = ks.lookup("st-001")
        assert res["patients"][0]["original_id"] == "PAT001"
        assert res["studies"][0]["original_accession"] == "ACC1"
        res = ks.lookup("ACC1")                  # reverse: original accession
        assert res["patients"][0]["pseudo_id"] == "ST-001"
        assert ks.lookup("ST-00")["patients"] == []      # exact match only
        assert ks.lookup("ST-001", ["other"])["patients"] == []

    def test_csv_import_export(self, tmp_path):
        ks = KeyStore(str(tmp_path / "k.sqlite"))
        r = ks.import_csv("p1", "original_id;pseudo_id\nPAT1;S-1\nPAT2;\nPAT1;S-1\nPAT3;S-1\n",
                          prefix="S-", digits=1)
        assert r["added"] == 2 and r["existing"] == 1 and len(r["errors"]) == 1
        assert ks.get_pseudonym("p1", "PAT2") == "S-2"
        assert "PAT1;S-1" in ks.export_csv("p1")
        ks.register("p1", "PAT9", "S-9", name="=HYPERLINK(1)")
        assert "'=HYPERLINK(1)" in ks.export_csv("p1")


# ── End-to-end over DICOM ────────────────────────────────────────────────────

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait(cond, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


@pytest.fixture()
def relay_env(tmp_path):
    """A fake PACS (Storage SCP) plus a relay manager bound to tmp_path."""
    from dicom.operations import SCPListener
    from dicom.relay import RelayManager

    pacs_port = _free_port()
    pacs_dir = tmp_path / "pacs"
    pacs = SCPListener("FAKEPACS", pacs_port, storage_dir=str(pacs_dir))
    pacs.start()
    config = {"remote_aes": [{"name": "Main PACS", "ae_title": "FAKEPACS",
                              "host": "127.0.0.1", "port": pacs_port}],
              "local_ae": {"port": 11112}, "web": {"port": 5000}, "hl7": {"listen_port": 2575}}
    logs = []
    audits = []
    mgr = RelayManager()
    mgr.configure(str(tmp_path / "relay"), lambda: config,
                  log_fn=lambda m, lvl="info": logs.append((lvl, m)),
                  audit_fn=lambda e, d: audits.append((e, d)))
    yield {"mgr": mgr, "pacs": pacs, "pacs_dir": pacs_dir, "config": config,
           "logs": logs, "audits": audits}
    mgr.shutdown()
    pacs.stop()


def _received(pacs_dir):
    return [os.path.join(r, f) for r, _d, fs in os.walk(pacs_dir) for f in fs
            if f.endswith(".dcm")]


def _send(paths_or_ds, port, tmp_path, calling="FAKEPACS", called="RELAY1"):
    from dicom.operations import c_store
    paths = []
    for i, ds in enumerate(paths_or_ds):
        p = str(tmp_path / f"send_{i}_{time.time_ns()}.dcm")
        save_dataset(ds, p)
        paths.append(p)
    ok, msg = c_store(calling, "127.0.0.1", port, called, paths)
    assert ok, msg
    return msg


class TestRelayEndToEnd:
    def _pipeline(self, mgr, **over):
        p = {"name": "Study X", "ae_title": "RELAY1", "port": _free_port(),
             "destination": {"mode": "sender"},
             "pseudonym": {"prefix": "SX-", "digits": 3}}
        p.update(over)
        return mgr.upsert(p)

    def test_roundtrip_pseudonymised_back_to_sender(self, relay_env, tmp_path):
        mgr = relay_env["mgr"]
        p = self._pipeline(mgr)
        ct1 = make_ds(sop_uid="1.2.826.0.1.3680043.2.1.1.1")
        ct2 = make_ds(sop_uid="1.2.826.0.1.3680043.2.1.1.2")
        _send([ct1, ct2], p["port"], tmp_path)
        assert _wait(lambda: len(_received(relay_env["pacs_dir"])) == 2), relay_env["logs"]
        outs = [pydicom.dcmread(f) for f in _received(relay_env["pacs_dir"])]
        assert {o.PatientID for o in outs} == {"SX-001"}
        assert len({o.StudyInstanceUID for o in outs}) == 1
        assert outs[0].StudyInstanceUID != ct1.StudyInstanceUID
        assert all(not o.get("InstitutionName") for o in outs)
        # Key store: look up the original from the study number
        res = mgr.store.lookup("SX-001")
        assert res["patients"][0]["original_id"] == "PAT001"
        # The PACS stores the files just before the relay books them as sent.
        assert _wait(lambda: mgr.store.lookup("SX-001")["studies"][0]["sent"] == 2)
        assert any(e == "relay.study.received" for e, _ in relay_env["audits"])
        rt = mgr.pipelines[p["id"]]
        assert _wait(lambda: rt.queue_sizes() == {"incoming": 0, "outgoing": 0, "quarantine": 0})

    def test_anonymise_mode_keeps_no_link(self, relay_env, tmp_path):
        mgr = relay_env["mgr"]
        p = self._pipeline(mgr, mode="anonymize", pseudonym={"prefix": "AN-"})
        _send([make_ds()], p["port"], tmp_path)
        assert _wait(lambda: len(_received(relay_env["pacs_dir"])) == 1), relay_env["logs"]
        out = pydicom.dcmread(_received(relay_env["pacs_dir"])[0])
        assert out.PatientID.startswith("AN-") and out.PatientID != "PAT001"
        assert mgr.store.lookup("PAT001") == {"patients": [], "studies": []}
        assert mgr.store.lookup(out.PatientID)["patients"] == []

    def test_unknown_us_is_quarantined_then_released_with_rule(self, relay_env, tmp_path):
        mgr = relay_env["mgr"]
        p = self._pipeline(mgr)
        us = make_ds(modality="US", sop=US_SOP, rows=100, cols=120, rgb=True,
                     manufacturer="Nobody Medical", model="Unknown 1")
        _send([us], p["port"], tmp_path)
        rt = mgr.pipelines[p["id"]]
        assert _wait(lambda: len(rt.list_quarantine()) == 1), relay_env["logs"]
        item = rt.list_quarantine()[0]
        assert item["stage"] == "pixel"
        assert "Nobody Medical" in item["suggested_condition"]
        assert _received(relay_env["pacs_dir"]) == []
        # Add a site rule from the suggestion, release → blacked out and sent
        mgr.save_site_rules("Nobody US\n{ " + item["suggested_condition"] + " }\n(0,0,120,20)\n")
        assert rt.release(item["id"]) == "queued"
        assert _wait(lambda: len(_received(relay_env["pacs_dir"])) == 1), relay_env["logs"]
        out = pydicom.dcmread(_received(relay_env["pacs_dir"])[0])
        assert out.pixel_array[:20].max() == 0 and out.pixel_array[30:].min() == 200
        assert "113101" in [i.CodeValue for i in out.DeidentificationMethodCodeSequence]
        assert rt.list_quarantine() == []

    def test_preregistered_only_and_filters(self, relay_env, tmp_path):
        mgr = relay_env["mgr"]
        p = self._pipeline(mgr, pseudonym={"prefix": "R-", "unknown_patient": "quarantine"},
                           filter={"modalities": ["CT"]})
        mgr.store.register(p["id"], "PAT001", "R-42")
        _send([make_ds(patient_id="PAT001", sop_uid="1.2.826.0.1.3680043.2.1.1.10"),
               make_ds(patient_id="PAT777", sop_uid="1.2.826.0.1.3680043.2.1.1.11"),
               make_ds(modality="MR", sop="1.2.840.10008.5.1.4.1.1.4",
                       sop_uid="1.2.826.0.1.3680043.2.1.1.12")], p["port"], tmp_path)
        rt = mgr.pipelines[p["id"]]
        assert _wait(lambda: len(_received(relay_env["pacs_dir"])) == 1 and
                     len(rt.list_quarantine()) == 1 and rt.stats.dropped == 1), relay_env["logs"]
        assert pydicom.dcmread(_received(relay_env["pacs_dir"])[0]).PatientID == "R-42"
        assert rt.list_quarantine()[0]["stage"] == "patient"

    def test_unknown_sender_goes_to_quarantine(self, relay_env, tmp_path):
        mgr = relay_env["mgr"]
        p = self._pipeline(mgr)
        _send([make_ds()], p["port"], tmp_path, calling="STRANGER")
        rt = mgr.pipelines[p["id"]]
        assert _wait(lambda: len(rt.list_quarantine()) == 1), relay_env["logs"]
        assert rt.list_quarantine()[0]["stage"] == "destination"

    def test_destination_down_is_retried(self, relay_env, tmp_path):
        mgr = relay_env["mgr"]
        relay_env["pacs"].stop()
        p = self._pipeline(mgr)
        _send([make_ds()], p["port"], tmp_path)
        rt = mgr.pipelines[p["id"]]
        assert _wait(lambda: rt.queue_sizes()["outgoing"] == 1 and rt.stats.send_errors >= 1)
        relay_env["pacs"].start()
        rt._backoff_until = 0
        rt._wake_export.set()
        assert _wait(lambda: len(_received(relay_env["pacs_dir"])) == 1), relay_env["logs"]

    def test_patient_in_a_kept_description_is_masked(self, relay_env, tmp_path):
        mgr = relay_env["mgr"]
        p = self._pipeline(mgr, keep_descriptions=True)
        _send([make_ds(series_description="Thorax John Doe PAT001")], p["port"], tmp_path)
        assert _wait(lambda: len(_received(relay_env["pacs_dir"])) == 1), relay_env["logs"]
        out = pydicom.dcmread(_received(relay_env["pacs_dir"])[0])
        assert out.SeriesDescription == "Thorax *** ***"
        warned = [m for lvl, m in relay_env["logs"] if lvl == "warn"]
        assert any("SeriesDescription" in m and "Doe" not in m for m in warned)

    def test_leak_is_quarantined_and_not_sent(self, relay_env, tmp_path):
        mgr = relay_env["mgr"]
        p = self._pipeline(mgr, keep_tags=["(0042,0011)"])
        ds = make_ds(patient_id="PAT00123")
        ds.EncapsulatedDocument = b"report of PAT00123 "
        _send([ds], p["port"], tmp_path)
        rt = mgr.pipelines[p["id"]]
        assert _wait(lambda: len(rt.list_quarantine()) == 1), relay_env["logs"]
        item = rt.list_quarantine()[0]
        assert item["stage"] == "leak" and "EncapsulatedDocument" in item["reason"]
        assert "PAT00123" not in item["reason"]
        assert _received(relay_env["pacs_dir"]) == []
        assert rt.queue_sizes()["outgoing"] == 0

    def test_partly_refused_batch_is_not_sent_twice(self, relay_env, tmp_path, monkeypatch):
        """Accepted objects leave the outbox even when others are refused."""
        mgr = relay_env["mgr"]
        monkeypatch.setattr("dicom.relay._MAX_SEND_ATTEMPTS", 1)
        import dicom.operations as ops
        real, calls = ops.c_store, []

        def flaky(*args, file_result=None, **kw):
            paths = args[4]
            calls.append(len(paths))
            ok, msg = real(*args[:4], paths[:1], file_result=file_result, **kw)
            for path in paths[1:]:
                file_result(path, False, "status 0xC000")
            return False, msg
        p = self._pipeline(mgr)
        rt = mgr.pipelines[p["id"]]
        rt._backoff_until = time.time() + 60          # collect first, send together
        _send([make_ds(sop_uid=f"1.2.826.0.1.3680043.2.1.1.{i}") for i in (1, 2)],
              p["port"], tmp_path)
        assert _wait(lambda: rt.queue_sizes()["outgoing"] == 2)
        monkeypatch.setattr(ops, "c_store", flaky)
        rt._backoff_until = 0
        assert _wait(lambda: rt.queue_sizes()["outgoing"] == 0), relay_env["logs"]
        assert calls == [2] and rt.stats.sent == 1
        assert [q["stage"] for q in rt.list_quarantine()] == ["send"]

    def test_validation(self, relay_env):
        mgr = relay_env["mgr"]
        p = self._pipeline(mgr)
        with pytest.raises(ValueError, match="already used"):
            mgr.upsert({"name": "Other", "ae_title": "RELAY2", "port": p["port"]})
        with pytest.raises(ValueError, match="DICOM Receiver"):
            mgr.upsert({"name": "Other", "ae_title": "RELAY2", "port": 11112})
        with pytest.raises(ValueError, match="AE title"):
            mgr.upsert({"name": "Other", "ae_title": "relay1", "port": _free_port()})
        with pytest.raises(ValueError, match="condition"):
            mgr.upsert({"name": "Other", "ae_title": "RELAY3", "port": _free_port(),
                        "filter": {"condition": 'Modality.equals("CT"'}})


# ── Web API ──────────────────────────────────────────────────────────────────

@pytest.fixture()
def app(tmp_path):
    os.environ["PACS_DATA_DIR"] = str(tmp_path)
    import importlib
    import config.manager as config_mod
    import web.auth as auth_mod
    import web.server as server_mod
    importlib.reload(config_mod)
    importlib.reload(auth_mod)
    importlib.reload(server_mod)
    app = server_mod.app
    app.config["TESTING"] = True
    yield app
    from dicom.relay import get_manager
    get_manager().shutdown()
    os.environ.pop("PACS_DATA_DIR", None)


@pytest.fixture()
def admin_client(app):
    c = app.test_client()
    resp = c.post("/setup", data=json.dumps({"username": "admin", "password": "testpass1",
                                             "setup_code": "TESTCODE"}),
                  content_type="application/json")
    assert resp.status_code == 200
    return c


class TestRelayApi:
    def test_pipeline_crud_lookup_registry(self, admin_client, caplog):
        r = admin_client.post("/api/relay/pipelines", json={
            "name": "Trial A", "ae_title": "TRIALA", "port": _free_port(),
            "destination": {"mode": "preset", "preset": "Nope"},
            "pseudonym": {"prefix": "TA-", "digits": 2}})
        assert r.status_code == 200, r.json
        pid = r.json["pipeline"]["id"]
        lst = admin_client.get("/api/relay/pipelines").json
        assert lst["pipelines"][0]["status"]["listening"] is True
        assert "secret" not in json.dumps(lst)

        r = admin_client.post(f"/api/relay/pipelines/{pid}/patients/import",
                              json={"text": "PAT1;TA-07\nPAT2\n"})
        assert r.json["added"] == 2
        r = admin_client.get("/api/relay/lookup?q=TA-07")
        assert r.json["patients"][0]["original_id"] == "PAT1"
        r = admin_client.get(f"/api/relay/pipelines/{pid}/patients/export")
        assert b"PAT2" in r.data
        assert "relay.lookup" in caplog.text and "relay.registry.export" in caplog.text

        r = admin_client.post("/api/relay/pixel-rules", json={"text": "bad {"})
        assert r.status_code == 400
        std = admin_client.get("/api/relay/pixel-rules").json
        assert len(std["rules"]) == std["standard_total"] >= 50     # seeded file
        r = admin_client.post("/api/relay/pixel-rules/add", json={
            "name": "X", "condition": 'Modality.equals("US")', "regions": [[0, 0, 5, 5]]})
        assert r.json["count"] == std["standard_total"] + 1
        rules = admin_client.get("/api/relay/pixel-rules").json["rules"]
        assert rules[0]["name"] == "X" and rules[0]["category"] == "Site"   # added on top

        assert admin_client.delete(f"/api/relay/pipelines/{pid}").status_code == 200
        assert admin_client.get("/api/relay/pipelines").json["pipelines"] == []

    def test_user_permissions(self, admin_client, app):
        admin_client.post("/api/users", json={"username": "bob", "password": "bobpass12",
                                              "role": "user"})
        r = admin_client.post("/api/relay/pipelines", json={
            "name": "Admins only", "ae_title": "ADM1", "port": _free_port(),
            "lookup": "admins"})
        pid = r.json["pipeline"]["id"]
        admin_client.post(f"/api/relay/pipelines/{pid}/patients",
                          json={"original_id": "PAT1", "pseudo_id": "Z1"})
        user = app.test_client()
        login = user.post("/login", json={"username": "bob", "password": "bobpass12"})
        if login.status_code != 200:
            pytest.skip("user creation API differs")
        assert user.post("/api/relay/pipelines", json={"name": "x"}).status_code == 403
        assert user.get(f"/api/relay/pipelines/{pid}/patients").status_code == 403
        assert user.get("/api/relay/lookup?q=Z1").json["patients"] == []
        assert admin_client.get("/api/relay/lookup?q=Z1").json["patients"]


def test_render_frame_single_frame_colour(tmp_path):
    """A single-frame RGB image (rows, cols, 3) must not be read as 300 frames."""
    from web.routes.scp_routes import _render_frame
    from PIL import Image
    ds = make_ds(modality="US", sop=US_SOP, rows=30, cols=40, rgb=True)
    p = str(tmp_path / "rgb.dcm")
    save_dataset(ds, p)
    buf, total, *_ = _render_frame(p, 0)
    assert total == 1
    assert Image.open(buf).size == (40, 30)


def test_listener_retries_busy_port(tmp_path, monkeypatch):
    """A pipeline whose port is taken starts listening once it is freed."""
    import dicom.relay as relay_mod
    from dicom.relay import RelayManager
    monkeypatch.setattr(relay_mod, "_LISTEN_RETRY", 0.2)
    port = _free_port()
    blocker = socket.socket()
    blocker.bind(("", port))
    blocker.listen(1)
    mgr = RelayManager()
    mgr.configure(str(tmp_path / "relay"), lambda: {"remote_aes": []})
    try:
        p = mgr.upsert({"name": "Busy", "ae_title": "BUSY", "port": port})
        rt = mgr.pipelines[p["id"]]
        assert not rt.listening and rt.listen_error
        blocker.close()
        assert _wait(lambda: rt.listening, timeout=10)
        assert rt.listen_error is None
    finally:
        blocker.close()
        mgr.shutdown()


# ── CTP import ───────────────────────────────────────────────────────────────

CTP_CONFIG = """<Configuration>
  <Server port="80"/>
  <Pipeline name="Study Long">
    <DicomImportService name="Import" class="org.rsna.ctp.stdstages.DicomImportService"
        root="roots/import" port="{port}">
      <accept calledAET="CTP_LONG"/>
      <accept callingAET="PACS1"/>
    </DicomImportService>
    <DicomFilter name="Filter" class="org.rsna.ctp.stdstages.DicomFilter" root="r/f"
        script="scripts/filter.script"/>
    <DicomPixelAnonymizer name="Pix" class="org.rsna.ctp.stdstages.DicomPixelAnonymizer"
        root="r/p" script="scripts/pixel.script"/>
    <IDMap name="Map" class="org.rsna.ctp.stdstages.IDMap" root="r/m"/>
    <DicomAnonymizer name="Anon" class="org.rsna.ctp.stdstages.DicomAnonymizer" root="r/a"
        script="scripts/anon.script" lookupTable="scripts/LookupTable.properties"/>
    <DicomExportService name="Export" class="org.rsna.ctp.stdstages.DicomExportService"
        root="r/e" url="dicom://RESEARCHPACS:CTP_LONG@10.1.2.3:104"/>
  </Pipeline>
  <Pipeline name="Storage only">
    <DicomImportService name="Import2" class="org.rsna.ctp.stdstages.DicomImportService"
        root="r/i2" port="{port2}"/>
    <FileStorageService name="Store" class="org.rsna.ctp.stdstages.FileStorageService" root="s"/>
  </Pipeline>
  <Pipeline name="HTTP only">
    <HttpImportService name="H" class="org.rsna.ctp.stdstages.HttpImportService" root="h" port="9"/>
  </Pipeline>
</Configuration>"""

CTP_ANON_XML = """<script>
 <p t="DATEINC">-120</p>
 <p t="SITEID">7</p>
 <p t="TRIALNAME">LongTrial</p>
 <e en="T" t="00100010" n="PatientName">@hash(this,10)</e>
 <e en="T" t="00100020" n="PatientID">@lookup(this,ptid)</e>
 <e en="T" t="00080050" n="AccessionNumber">@hash(this,16)</e>
 <e en="T" t="00080020" n="StudyDate">@incrementdate(this,@DATEINC)</e>
 <e en="T" t="0020000d" n="StudyInstanceUID">@hashuid(@UIDROOT,this)</e>
 <e en="T" t="00100040" n="PatientSex">@keep()</e>
 <e en="T" t="00081030" n="StudyDescription">@keep()</e>
 <e en="T" t="0008103e" n="SeriesDescription">@keep()</e>
 <e en="T" t="00081010" n="StationName">@remove()</e>
 <e en="T" t="00080070" n="Manufacturer">@empty()</e>
 <e en="T" t="00102180" n="Occupation">@keep()</e>
 <e en="T" t="00120020" n="ClinicalTrialProtocolID">@param(@TRIALNAME)</e>
 <e en="T" t="00120030" n="ClinicalTrialSiteID">@param(@SITEID)</e>
 <e en="F" t="00081050" n="PerformingPhysicianName">@keep()</e>
 <k en="T" t="0018">Keep group 0018</k>
 <k en="T" t="safeprivateelements">Keep safe private elements</k>
 <r en="T" t="privategroups">Remove private groups</r>
 <r en="T" t="curves">Remove curves</r>
 <r en="T" t="overlays">Remove overlays</r>
</script>"""


def _ctp_files(port=1104, port2=1105, anon=CTP_ANON_XML):
    from dicom.deid.pixel_library import CTP_PIXEL_SCRIPT
    return {
        "CTP/config.xml": CTP_CONFIG.format(port=port, port2=port2).encode(),
        "CTP/scripts/anon.script": anon.encode(),
        "CTP/scripts/LookupTable.properties": b"# key list\nptid/PAT001 = LONG-001\nptid/PAT002=LONG-002\nacc/1=2\n",
        "CTP/scripts/filter.script": b'// CT and MR only\nModality.equals("CT") + Modality.equals("MR") // end\n',
        "CTP/scripts/pixel.script": (CTP_PIXEL_SCRIPT + '\nOur echo\n { Modality.equals("US") }\n (0,0,100,10) (-20,-10,20,10)\n').encode(),
    }


class TestCtpImport:
    def _analyse(self, files, remote_aes=None):
        from dicom.deid.ctp_import import analyse_bundle
        from dicom.relay import default_pipeline
        return analyse_bundle(files, remote_aes=remote_aes or [], defaults=default_pipeline())

    def test_full_translation(self):
        r = self._analyse(_ctp_files())
        assert [p["pipeline"]["name"] for p in r["proposals"]] == ["Study Long", "Storage only"]
        pr = r["proposals"][0]
        p = pr["pipeline"]
        assert pr["recommended"] and not r["proposals"][1]["recommended"]
        assert (p["ae_title"], p["port"], p["enabled"]) == ("CTP_LONG", 1104, False)
        assert p["allowed_calling_aes"] == ["PACS1"]
        assert p["mode"] == "pseudonymize" and p["pseudonym"]["unknown_patient"] == "quarantine"
        assert pr["_registry"] == {"PAT001": "LONG-001", "PAT002": "LONG-002"}
        assert p["dates"] == "shift" and p["date_shift_max_days"] == 120
        assert p["accession"] == "hash"
        assert p["retain"]["safe_private"] and p["retain"]["patient_characteristics"]
        assert not p["retain"]["device_identity"] and not p["retain"]["uids"]
        assert p["keep_descriptions"]
        assert "(0010,2180)" in p["keep_tags"]          # Occupation: PS3.15 removes it
        assert "(0008,0070)" in p["remove_tags"]        # Manufacturer: PS3.15 keeps it
        assert "(0008,1050)" not in p["keep_tags"]      # disabled entry ignored
        assert p["trial"]["protocol_id"] == "LongTrial" and p["trial"]["site_id"] == "7"
        assert p["destination"] == {"mode": "preset", "preset": "RESEARCHPACS (10.1.2.3)"}
        assert p["calling_ae"] == "CTP_LONG"
        assert r["presets"][0]["ae_title"] == "RESEARCHPACS"
        cond = parse_condition(p["filter"]["condition"])
        assert cond.matches(make_ds(modality="MR")) and not cond.matches(make_ds(modality="US"))
        assert r["pixel_rules_new"] == 1                 # built-in entries are not duplicated
        sigs = px.parse_script(r["pixel_rules_text"])
        assert sigs[0].regions == [(0, 0, 100, 10), (-20, -10, 20, 10)]
        assert any("HTTP only" in n["text"] for n in r["notes"])
        from dicom.relay import validate_pipeline
        assert validate_pipeline(p, [], {}) is None

    def test_existing_preset_reused_and_zip(self):
        import zipfile as zf_mod
        from dicom.deid.ctp_import import expand_bundle
        buf = io.BytesIO()
        with zf_mod.ZipFile(buf, "w") as zf:
            for k, v in _ctp_files().items():
                zf.writestr(k, v)
            zf.writestr("CTP/libraries/big.jar", b"x" * 10)        # ignored
            zf.writestr("../evil.xml", b"<x/>")                     # path traversal dropped
        files = expand_bundle([("ctp.zip", buf.getvalue())])
        assert "CTP/config.xml" in files and not any("jar" in f or "evil" in f for f in files)
        r = self._analyse(files, remote_aes=[{"name": "Research", "ae_title": "researchpacs",
                                              "host": "10.1.2.3", "port": 104}])
        assert r["proposals"][0]["pipeline"]["destination"]["preset"] == "Research"
        assert r["presets"] == []

    def test_properties_format_and_hash_mode(self):
        from dicom.deid.ctp_import import parse_anonymizer_script
        text = ("param.DATEINC = -30\n"
                "set.[0010,0020]PatientID = @hashptid(@SITEID,this)\n"
                "#set.[0008,0080]InstitutionName = @keep()\n"
                "set.[0008,0020]StudyDate = @keep()\n"
                "keep.group18 = Keep group 18\n"
                "remove.privategroups = Remove private groups\n")
        a = parse_anonymizer_script(text)
        assert a["elements"][0x00100020][0] is True
        assert a["elements"][0x00080080][0] is False
        assert a["keep_groups"] == {0x18} and "privategroups" in a["remove"]
        r = self._analyse(_ctp_files(anon=text))
        p = r["proposals"][0]["pipeline"]
        assert p["mode"] == "anonymize" and p["dates"] == "keep"
        assert not p["retain"]["safe_private"] and not p["retain"]["institution_identity"]
        assert any("different code" in n["text"] for n in r["proposals"][0]["notes"])

    def test_missing_files_are_reported(self):
        from dicom.deid.ctp_import import ImportError_
        r = self._analyse({"config.xml": CTP_CONFIG.format(port=1, port2=2).encode()})
        levels = [n["level"] for n in r["proposals"][0]["notes"]]
        assert levels.count("err") >= 3          # filter, pixel and anonymizer scripts missing
        with pytest.raises(ImportError_):
            self._analyse({"scripts/anon.script": b"<script/>"})

    def test_negative_regions_from_right_bottom(self):
        ds = make_ds(rows=40, cols=50)
        img = np.full((40, 50), 200, np.uint8)
        img[0, 0] = 5                               # darkest value → fill value
        ds.PixelData = img.tobytes()
        px.apply_blackout(ds, [(-10, -5, 10, 5)])   # bottom-right 10×5 corner
        arr = roundtrip(ds).pixel_array
        assert (arr[35:40, 40:50] == 5).all()
        assert arr[1:35].min() == 200 and arr[1:, :40].min() == 200

    def test_filter_comments_and_numeric(self):
        cond = parse_condition('// header\nRows.isGreaterThan("32") * Columns.isLessThan("100") // x')
        assert cond.matches(make_ds(rows=64, cols=64))
        assert not cond.matches(make_ds(rows=16, cols=64))
        assert parse_condition('SeriesDescription.contains("a//b")').matches(
            make_ds(series_description="xa//bx"))


class TestCtpImportApi:
    def _post(self, client, url, files, **form):
        data = {"files": [(io.BytesIO(v), k) for k, v in files.items()]}
        data.update(form)
        return client.post(url, data=data, content_type="multipart/form-data")

    def test_preview_and_apply(self, admin_client, app):
        import web.context as ctx
        port = _free_port()
        files = _ctp_files(port=port, port2=_free_port())
        r = self._post(admin_client, "/api/relay/import/ctp/preview", files)
        assert r.status_code == 200, r.json
        assert r.json["proposals"][0]["validation"] is None
        assert "_registry" not in r.json["proposals"][0]
        assert admin_client.get("/api/relay/pipelines").json["pipelines"] == []   # nothing saved

        # All-or-nothing: an invalid AE title blocks the whole import
        bad = json.dumps([{"index": 0, "ae_title": "", "port": port}])
        r = self._post(admin_client, "/api/relay/import/ctp/apply", files, selection=bad)
        assert r.status_code == 400
        assert admin_client.get("/api/relay/pipelines").json["pipelines"] == []

        sel = json.dumps([{"index": 0, "ae_title": "CTP_LONG", "port": port, "enabled": False}])
        r = self._post(admin_client, "/api/relay/import/ctp/apply", files, selection=sel,
                       import_rules="1")
        assert r.status_code == 200, r.json
        assert r.json["registry_added"] == 2 and r.json["pixel_rules_added"] == 1
        assert r.json["presets_created"] == ["RESEARCHPACS (10.1.2.3)"]
        assert any(ae["name"] == "RESEARCHPACS (10.1.2.3)" for ae in ctx.config["remote_aes"])
        pl = admin_client.get("/api/relay/pipelines").json["pipelines"]
        assert len(pl) == 1 and pl[0]["enabled"] is False and pl[0]["name"] == "Study Long"
        assert admin_client.get("/api/relay/lookup?q=LONG-002").json["patients"][0]["original_id"] == "PAT002"
        rules = admin_client.get("/api/relay/pixel-rules").json["rules"]
        assert rules[0]["name"] == "Our echo" and rules[0]["category"] == "CTP import"


# ── Key list corrections ─────────────────────────────────────────────────────

class TestKeyListCorrections:
    def test_update_and_delete(self, tmp_path):
        ks = KeyStore(str(tmp_path / "k.sqlite"))
        ks.register("p1", "PAT0O1", "S-1")          # typo: letter O
        ks.register("p1", "PAT002", "S-2")
        ks.record_study("p1", "2.25.9", pseudo_patient_id="S-1", pseudo_accession="",
                        modality="CT", original={"patient_id": "PAT0O1"}, received=1)
        assert ks.studies_for("p1", "S-1") == 1
        res = ks.update_patient("p1", "PAT0O1", new_original_id="PAT001",
                                new_pseudo_id="S-1", name="Doe")
        assert res["old"]["original_id"] == "PAT0O1"
        assert ks.get_pseudonym("p1", "PAT001") == "S-1"
        assert ks.get_pseudonym("p1", "PAT0O1") is None
        with pytest.raises(PseudonymConflict):
            ks.update_patient("p1", "PAT001", new_original_id="PAT001", new_pseudo_id="S-2", name="")
        with pytest.raises(PseudonymConflict):
            ks.update_patient("p1", "PAT001", new_original_id="PAT002", new_pseudo_id="S-1", name="")
        with pytest.raises(ValueError):
            ks.update_patient("p1", "PAT001", new_original_id="", new_pseudo_id="S-1", name="")
        with pytest.raises(LookupError):
            ks.update_patient("p1", "NOPE", new_original_id="X", new_pseudo_id="Y", name="")
        rows, total = ks.list_patients("p1")
        assert total == 2 and {r["pseudo_id"]: r["studies"] for r in rows} == {"S-1": 1, "S-2": 0}
        assert ks.delete_patient("p1", "PAT002")["pseudo_id"] == "S-2"
        assert ks.get_pseudonym("p1", "PAT002") is None
        with pytest.raises(LookupError):
            ks.delete_patient("p1", "PAT002")
        # A deleted number is free again for a new registration
        assert ks.register("p1", "PAT003", "S-2") == "S-2"

    def test_paging(self, tmp_path):
        ks = KeyStore(str(tmp_path / "k.sqlite"))
        for i in range(250):
            ks.register("p1", f"PAT{i:03d}", prefix="S-", digits=3)
        page3, total = ks.list_patients("p1", limit=100, offset=200)
        assert total == 250 and len(page3) == 50


class TestKeyListApi:
    def test_update_delete_endpoints(self, admin_client, caplog):
        r = admin_client.post("/api/relay/pipelines", json={
            "name": "K", "ae_title": "KEYS", "port": _free_port()})
        pid = r.json["pipeline"]["id"]
        admin_client.post(f"/api/relay/pipelines/{pid}/patients",
                          json={"original_id": "PAT9", "pseudo_id": "K-9", "name": "Doe^J"})
        r = admin_client.get(f"/api/relay/pipelines/{pid}/patients")
        assert r.json["patients"][0]["original_name"] == "Doe^J"
        r = admin_client.post(f"/api/relay/pipelines/{pid}/patients/update", json={
            "original_id": "PAT9", "new_original_id": "PAT09", "pseudo_id": "K-09", "name": "Doe^John"})
        assert r.status_code == 200, r.json
        assert admin_client.get("/api/relay/lookup?q=K-09").json["patients"][0]["original_id"] == "PAT09"
        r = admin_client.post(f"/api/relay/pipelines/{pid}/patients/update", json={
            "original_id": "missing", "new_original_id": "x", "pseudo_id": "y"})
        assert r.status_code == 404
        r = admin_client.post(f"/api/relay/pipelines/{pid}/patients/delete", json={"original_id": "PAT09"})
        assert r.status_code == 200
        assert admin_client.get("/api/relay/lookup?q=K-09").json["patients"] == []
        assert "relay.registry.update" in caplog.text and "relay.registry.delete" in caplog.text

    def test_register_from_quarantine_releases(self, admin_client, tmp_path):
        import web.context as ctx
        from dicom.operations import SCPListener
        from dicom.relay import get_manager
        pacs_port = _free_port()
        pacs = SCPListener("FAKEPACS", pacs_port, storage_dir=str(tmp_path / "pacs"))
        pacs.start()
        try:
            ctx.config["remote_aes"] = [{"name": "PACS", "ae_title": "FAKEPACS",
                                         "host": "127.0.0.1", "port": pacs_port}]
            port = _free_port()
            r = admin_client.post("/api/relay/pipelines", json={
                "name": "Only registered", "ae_title": "ONLYREG", "port": port,
                "pseudonym": {"prefix": "OR-", "digits": 2, "unknown_patient": "quarantine"}})
            pid = r.json["pipeline"]["id"]
            _send([make_ds(sop_uid="1.2.826.0.1.3680043.2.1.1.31"),
                   make_ds(sop_uid="1.2.826.0.1.3680043.2.1.1.32")], port, tmp_path,
                  called="ONLYREG")
            rt = get_manager().pipelines[pid]
            assert _wait(lambda: len(rt.list_quarantine()) == 2)
            qid = rt.list_quarantine()[0]["id"]
            info = admin_client.get(f"/api/relay/quarantine/{pid}/{qid}/patient").json
            assert info["patient_id"] == "PAT001"
            r = admin_client.post(f"/api/relay/quarantine/{pid}/{qid}/register", json={"pseudo_id": ""})
            assert r.status_code == 200, r.json
            assert r.json["pseudo_id"] == "OR-01" and r.json["outcomes"] == {"queued": 2}
            assert _wait(lambda: len(_received(tmp_path / "pacs")) == 2)
            assert rt.list_quarantine() == []
        finally:
            pacs.stop()


# ── One editable rules file ──────────────────────────────────────────────────

class TestRulesFile:
    def test_metadata_roundtrip_and_disabled(self):
        text = ("## category: US\n## disabled\n## note: checked 2026 (by Bob)\n"
                "My echo\n  { Modality.equals(\"US\") }\n  (0,0,10,10)\n")
        sig = px.parse_script(text)[0]
        assert (sig.name, sig.category, sig.enabled) == ("My echo", "US", False)
        assert px.find_signature(make_ds(modality="US"), [sig], use_builtin=False) is None
        again = px.parse_script(px.serialize_rules([sig]))[0]
        assert (again.category, again.enabled, again.note) == ("US", False, "checked 2026 [by Bob]")

    def test_builtin_names_are_unique_and_categorised(self):
        sigs = px.builtin_signatures()
        assert len({s.name for s in sigs}) == len(sigs)
        assert {"CT", "US", "NM"} <= {s.category for s in sigs}
        round_trip = px.parse_script(px.serialize_rules(sigs))
        assert [(s.name, s.key) for s in round_trip] == [(s.name, s.key) for s in sigs]

    def test_rule_from_dict_validation(self):
        ok = px.rule_from_dict({"name": "A", "condition": 'Rows.equals("1")',
                                "regions": [[-5, 0, 5, 5]]})
        assert ok.regions == [(-5, 0, 5, 5)]
        for bad in ({"condition": 'Rows.equals("1")', "regions": [[0, 0, 1, 1]]},
                    {"name": "A", "condition": "Rows.equals(", "regions": [[0, 0, 1, 1]]},
                    {"name": "A", "condition": 'Rows.equals("1")', "regions": []},
                    {"name": "A", "condition": 'Rows.equals("1")', "regions": [[0, 0, 0, 1]]}):
            with pytest.raises(ValueError):
                px.rule_from_dict(bad)

    def test_migration_keeps_own_rules_on_top(self, tmp_path):
        from dicom.relay import RelayManager
        base = tmp_path / "relay"
        base.mkdir()
        (base / "pixel_rules.script").write_text(
            "Old site rule\n{ Modality.equals(\"US\") }\n(0,0,9,9)\n", encoding="utf-8")
        mgr = RelayManager()
        mgr.configure(str(base), lambda: {})
        try:
            rules = mgr.site_signatures()
            assert rules[0].name == "Old site rule" and rules[0].category == "Site"
            assert len(rules) == 1 + len(px.builtin_signatures())
            # Second start: no second migration, hand edits are kept.
            mgr.save_rules(rules[:2])
            mgr.shutdown()
            mgr.configure(str(base), lambda: {})
            assert len(mgr.site_signatures()) == 2
            assert mgr.restore_builtin("missing") == len(px.builtin_signatures()) - 1
            assert len(mgr.site_signatures()) == len(px.builtin_signatures()) + 1
            assert mgr.restore_builtin("reset") == len(px.builtin_signatures())
            assert mgr.site_signatures()[0].name != "Old site rule"
        finally:
            mgr.shutdown()

    def test_broken_old_file_is_backed_up(self, tmp_path):
        from dicom.relay import RelayManager
        base = tmp_path / "relay"
        base.mkdir()
        (base / "pixel_rules.script").write_text("broken {", encoding="utf-8")
        mgr = RelayManager()
        mgr.configure(str(base), lambda: {})
        try:
            assert (base / "pixel_rules.script.bak").read_text() == "broken {"
            assert len(mgr.site_signatures()) == len(px.builtin_signatures())
        finally:
            mgr.shutdown()


class TestRulesApi:
    def test_edit_disable_reorder_import_export(self, admin_client):
        data = admin_client.get("/api/relay/pixel-rules").json
        rules = data["rules"]
        assert data["standard_missing"] == 0 and all(r["standard"] for r in rules)
        assert data["path"].endswith("pixel_rules.script")
        # Edit a standard rule: it stays, but is no longer marked as standard
        rules[0]["regions"] = [[0, 0, 512, 250]]
        rules[1]["enabled"] = False
        rules.insert(0, {"name": "Top", "category": "Site", "condition": 'Modality.equals("US")',
                         "regions": [[0, 0, 5, 5]], "enabled": True, "note": "mine"})
        r = admin_client.post("/api/relay/pixel-rules", json={"rules": rules})
        assert r.status_code == 200, r.json
        data = admin_client.get("/api/relay/pixel-rules").json
        assert data["rules"][0]["name"] == "Top" and data["rules"][0]["note"] == "mine"
        assert data["rules"][1]["standard"] is False and data["rules"][2]["enabled"] is False
        assert data["standard_missing"] == 1
        # Invalid rule: nothing saved, the error names the rule
        bad = data["rules"] + [{"name": "Broken", "condition": "Rows.equals(", "regions": [[0, 0, 1, 1]]}]
        r = admin_client.post("/api/relay/pixel-rules", json={"rules": bad})
        assert r.status_code == 400 and "Broken" in r.json["error"]
        assert r.json["index"] == len(bad) - 1
        assert admin_client.post("/api/relay/pixel-rules/validate",
                                 json={"condition": "Rows.equals("}).json["ok"] is False
        assert admin_client.post("/api/relay/pixel-rules/validate",
                                 json={"condition": 'Rows.equals("1")'}).json["ok"] is True
        # Restore the missing standard rule
        assert admin_client.post("/api/relay/pixel-rules/restore",
                                 json={"mode": "missing"}).json["added"] == 1
        # Export → import (merge) adds nothing new; a new file adds on top
        exported = admin_client.get("/api/relay/pixel-rules/export").data
        assert b"## category: Site" in exported
        r = admin_client.post("/api/relay/pixel-rules/import", content_type="multipart/form-data",
                              data={"file": (io.BytesIO(exported), "rules.script"), "mode": "merge"})
        assert r.json["added"] == 0
        r = admin_client.post("/api/relay/pixel-rules/import", content_type="multipart/form-data",
                              data={"file": (io.BytesIO(b'Other\n{ Rows.equals("7") }\n(1,1,1,1)\n'),
                                             "x.script"), "mode": "merge"})
        assert r.json["added"] == 1
        assert admin_client.get("/api/relay/pixel-rules").json["rules"][0]["name"] == "Other"

    def test_test_file_reports_matching_rule(self, admin_client):
        ds = make_ds(modality="US", sop=US_SOP, rows=480, cols=640, rgb=True,
                     manufacturer="Philips Medical Systems", model="iU22")
        buf = io.BytesIO()
        save_dataset(ds, buf)
        r = admin_client.post("/api/relay/pixel-rules/test", content_type="multipart/form-data",
                              data={"file": (io.BytesIO(buf.getvalue()), "us.dcm"),
                                    "condition": 'Modality.equals("US") * Rows.equals("480")'})
        assert r.json["condition_matches"] is True
        sig = r.json["signature"]
        assert "IU22" in sig["name"] and sig["regions"] == [[0, 0, 640, 47]]
        rules = admin_client.get("/api/relay/pixel-rules").json["rules"]
        assert rules[sig["index"]]["name"] == sig["name"]
