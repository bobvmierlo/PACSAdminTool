"""Calling as another AE title, over HTTP and on the wire."""

import os
import sys

import pytest
from pynetdicom.sop_class import Verification

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_scu_results import scp  # noqa: E402,F401
from tests.test_security_features import admin, app  # noqa: E402,F401


def test_echo_as_another_ae(admin, scp):  # noqa: F811
    body = {"ae_title": "PACS", "host": "127.0.0.1", "port": scp([Verification], calling="CT1")}
    assert admin.post("/api/dicom/echo", json=body).get_json()["ok"] is False
    assert admin.post("/api/dicom/echo", json={**body, "calling_ae": "CT1"}).get_json()["ok"]


@pytest.mark.parametrize("bad", ["X" * 17, "A\\B", "Ä"])
def test_invalid_title(admin, bad):  # noqa: F811
    r = admin.post("/api/dicom/echo", json={"ae_title": "PACS", "host": "127.0.0.1", "port": 1,
                                            "calling_ae": bad})
    assert r.status_code == 400


def test_connection_test_job(admin, scp):  # noqa: F811
    import time
    r = admin.post("/api/dicom/conntest", json={
        "ae_title": "PACS", "host": "127.0.0.1", "port": scp([Verification])}).get_json()
    for _ in range(100):
        job = admin.get(f"/api/jobs/{r['job_id']}").get_json()
        job = job.get("job", job)
        if job["state"] != "running":
            break
        time.sleep(0.1)
    assert job["state"] == "completed" and [s["id"] for s in job["steps"]] == r["all_steps"]
