"""Fill-in fields, control IDs, saved messages and how answers are judged."""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hl7_module import placeholders as ph  # noqa: E402
from tests.test_security_features import admin, app  # noqa: E402,F401

MSG = "MSH|^~\\&|RIS|H|PACS|H|{ts}||ORM^O01|{msgid}|P|2.3\rPID|||{pid}||{name}\rORC|NW|{accession}"


class TestFill:
    def test_values_aliases_and_automatic_fields(self):
        out, missing = ph.fill(MSG, {"pid": "1", "patient_name": "A^B", "acc": "X9"}, "ID1")
        assert missing == []
        assert "|ID1|P|" in out and "||1||A^B" in out and out.endswith("NW|X9")

    def test_missing_is_reported_but_empty_is_allowed(self):
        assert ph.fill(MSG, {"pid": "", "name": "A"})[1] == ["acc"]
        assert ph.placeholders(MSG) == ["pid", "name", "acc"]

    def test_value_cannot_break_out_of_its_field(self):
        out, _ = ph.fill("PID|{pid}|x", {"pid": "a|b\rOBX|1"})
        assert out == "PID|a\\F\\b OBX\\F\\1|x"

    def test_value_is_not_filled_again(self):
        assert ph.fill("{pid}{acc}", {"pid": "{acc}", "acc": "1"})[0] == "{acc}1"

    def test_control_ids_are_unique_and_short(self):
        ids = {ph.new_control_id() for _ in range(500)}
        assert len(ids) == 500 and all(len(i) == 20 for i in ids)

    def test_set_control_id(self):
        out = ph.set_control_id("MSH|^~\\&|A|B|C|D|T||ADT^A08|OLD|P|2.3\rPID|1", "NEW")
        assert ph.control_id_of(out) == "NEW" and out.endswith("\rPID|1") and "OLD" not in out
        assert ph.set_control_id("MSH|^~\\&|A", "N").split("|")[9] == "N"

    def test_read_ack(self):
        assert ph.read_ack("MSH|^~\\&\rMSA|AE|7|Bad PID\r") == \
            {"code": "AE", "control_id": "7", "text": "Bad PID"}
        assert ph.read_ack("hello") == {}


@pytest.fixture()
def receiver():
    from hl7_module.messaging import HL7Listener
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    got = []
    listener = HL7Listener(port, lambda *a, **k: got.append(a))
    listener.start()
    listener.got = got
    yield listener
    listener.stop()


class TestApi:
    def test_send_filled_message(self, admin, receiver):  # noqa: F811
        body = {"host": "127.0.0.1", "port": receiver.port, "message": MSG,
                "values": {"pid": "1", "name": "A^B"}}
        r = admin.post("/api/hl7/send", json=body)
        assert r.status_code == 400 and r.get_json()["missing"] == ["acc"]
        body["values"]["acc"] = "X"
        d = admin.post("/api/hl7/send", json=body).get_json()
        assert d["ok"] and d["ack"]["code"] == "AA"
        assert d["ack"]["control_id"] == ph.control_id_of(d["message"])

    def test_refusal_is_not_a_success(self, admin, receiver):  # noqa: F811
        receiver.ack_code = "AR"
        d = admin.post("/api/hl7/send", json={
            "host": "127.0.0.1", "port": receiver.port, "message": "MSH|^~\\&|||||||ADT|7|P|2.3",
        }).get_json()
        assert not d["ok"] and "refused the message (AR)" in d["error"]

    def test_preview_sends_nothing(self, admin):  # noqa: F811
        d = admin.post("/api/hl7/send", json={
            "message": MSG, "preview": True, "values": {"pid": "1", "name": "A", "acc": "2"},
        }).get_json()
        assert d["ok"] and "{" not in d["message"]

    def test_saved_messages(self, admin):  # noqa: F811
        r = admin.post("/api/hl7/templates/save", json={
            "name": "Mijn ORM", "description": "a\nport: 1", "body": MSG.replace("\r", "\r\n"),
            "host": "pacs.local", "port": 2575})
        name = r.get_json()["filename"]
        rows = {t["filename"]: t for t in admin.get("/api/hl7/templates").get_json()}
        assert rows[name]["custom"] and rows[name]["host"] == "pacs.local"
        assert rows[name]["port"] == 2575
        body = admin.get(f"/api/hl7/templates/{name}").get_json()["body"]
        assert body.replace("\r", "\n").splitlines()[0].startswith("MSH|")
        standard = next(t["filename"] for t in rows.values() if not t["custom"])
        assert admin.delete(f"/api/hl7/templates/{standard}").status_code == 404
        assert admin.delete(f"/api/hl7/templates/{name}").status_code == 200
        assert len(admin.get("/api/hl7/templates").get_json()) == len(rows) - 1

    def test_name_cannot_escape_the_folder(self, admin, tmp_path):  # noqa: F811
        r = admin.post("/api/hl7/templates/save", json={"name": "../../x", "body": "MSH|"})
        assert r.get_json()["filename"] == "x.hl7"
        assert admin.delete("/api/hl7/templates/..%2Fconfig.json").status_code == 404
