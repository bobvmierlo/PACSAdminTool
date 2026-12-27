"""Security hardening: storing, listeners, accounts, sessions, uploads, DICOMweb."""

import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import zipfile

import pydicom
import pytest
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian

from tests.test_receiver_hardening import _free_port, admin, app, regular  # noqa: F401

CT = "1.2.840.10008.5.1.4.1.1.2"


def make_ds(sop="1.2.3.4", name="Jansen^Piet"):
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.file_meta.MediaStorageSOPClassUID = ds.SOPClassUID = CT
    ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID = sop
    ds.StudyInstanceUID, ds.SeriesInstanceUID = "1.2.3", "1.2.3.1"
    ds.PatientName, ds.PatientID, ds.Modality = name, "123", "CT"
    return ds


def ds_bytes(ds):
    buf = io.BytesIO()
    ds.save_as(buf, enforce_file_format=True)
    return buf.getvalue()


# ── Storage SCP ──────────────────────────────────────────────────────────────

@pytest.fixture()
def scp(tmp_path):
    from dicom.operations import SCPListener
    running = []

    def start(**kwargs):
        log = []
        listener = SCPListener("RECV", _free_port(), storage_dir=str(tmp_path / "recv"),
                               log_callback=log.append, **kwargs)
        listener.start()
        running.append(listener)
        return listener, log
    yield start
    for listener in running:
        listener.stop()


def c_store(port, ds, called="RECV"):
    from pynetdicom import AE
    ae = AE("SENDER")
    ae.add_requested_context(CT, ExplicitVRLittleEndian)
    assoc = ae.associate("127.0.0.1", port, ae_title=called)
    if not assoc.is_established:
        return None
    status = assoc.send_c_store(ds).Status
    assoc.release()
    return status


class TestStoring:
    def test_failed_save_is_reported_to_the_sender(self, scp, monkeypatch):
        import dicom.operations as ops
        listener, log = scp()

        def full(*_a):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(ops, "save_dataset", full)
        assert c_store(listener.port, make_ds()) == 0xA700
        assert not any(m.startswith("Stored:") for m in log)
        assert not [f for *_, files in os.walk(listener.storage_dir) for f in files]

    def test_existing_object_is_not_overwritten(self, scp):
        listener, log = scp()
        assert c_store(listener.port, make_ds()) == 0
        assert c_store(listener.port, make_ds()) == 0            # the same one again
        assert c_store(listener.port, make_ds(name="Other^One")) == 0
        folder = os.path.join(listener.storage_dir, "1.2.3", "1.2.3.1")
        names = {f: str(pydicom.dcmread(os.path.join(folder, f)).PatientName)
                 for f in os.listdir(folder)}
        assert names == {"1.2.3.4.dcm": "Jansen^Piet", "1.2.3.4_2.dcm": "Other^One"}
        assert any("both are kept" in m for m in log)

    def test_wrong_called_ae_title(self, scp):
        listener, log = scp(require_called_aet=True)
        assert c_store(listener.port, make_ds(), called="WRONG") is None
        assert c_store(listener.port, make_ds()) == 0
        assert any("every system on the network" in m for m in log)


# ── HL7 listener ─────────────────────────────────────────────────────────────

class TestHL7Limits:
    @pytest.fixture()
    def listener(self, monkeypatch):
        import hl7_module.messaging as m
        monkeypatch.setattr(m, "MAX_MESSAGE_BYTES", 200_000)
        monkeypatch.setattr(m, "MAX_CONNECTIONS", 3)
        monkeypatch.setattr(m, "IDLE_TIMEOUT", 1)
        got = []
        lst = m.HL7Listener(_free_port(), callback=lambda msg, _a: got.append(msg))
        lst.got = got
        lst.start()
        while not lst.running:
            time.sleep(0.02)
        yield lst
        lst.stop()

    def test_size_time_and_connection_limits(self, listener):
        def connect():
            return socket.create_connection(("127.0.0.1", listener.port), timeout=5)

        with connect() as s:                                # too large
            with pytest.raises(OSError):
                for _ in range(200):
                    s.sendall(b"\x0b" + b"x" * 65536)
                    time.sleep(0.001)
        silent = [connect() for _ in range(3)]
        time.sleep(0.2)
        with connect() as extra:                            # all places taken
            assert extra.recv(10) == b""
        for s in silent:                                    # dropped after the time-out
            assert s.recv(10) == b""
            s.close()
        time.sleep(0.2)
        assert listener.got == []
        from hl7_module.messaging import send_hl7
        ok, ack = send_hl7("127.0.0.1", listener.port, "MSH|^~\\&|A|B|C|D|1||ADT|42|P|2.3\r")
        assert ok and "MSA|AA|42" in ack

    def test_marker_split_over_two_packets(self):
        from hl7_module.messaging import receive_mllp
        a, b = socket.socketpair()
        a.sendall(b"\x0bMSH|x\x1c")
        threading.Timer(0.2, lambda: a.sendall(b"\x0d")).start()
        b.settimeout(3)
        assert receive_mllp(b) == b"\x0bMSH|x\x1c\x0d"
        a.close(), b.close()


# ── Regular expressions in conditions ────────────────────────────────────────

class TestRegexTimeLimit:
    EVIL = 'SeriesDescription.matches("(a|aa)+$")'

    def _ds(self):
        ds = make_ds()
        ds.SeriesDescription = "a" * 40 + "!"
        return ds

    def test_slow_expression_is_stopped(self):
        from dicom.deid.conditions import ConditionError, ConditionTimeout, parse_condition
        started = time.monotonic()
        with pytest.raises(ConditionTimeout):
            parse_condition(self.EVIL).matches(self._ds())
        assert time.monotonic() - started < 5
        for bad in ('Modality.matches("' + "a" * 600 + '")', "(" * 9000, "(" * 90000,
                    'Modality.matches("(a{1000}){1000}")',
                    'Modality.matches("' + "(?:" * 25 + "a" + "+)" * 25 + '")',
                    'Modality.matches("(b|(?=(a{300}){300}))")'):
            with pytest.raises(ConditionError):
                parse_condition(bad)

    def test_undecided_rule_does_not_count_as_no_rule(self):
        from dicom.deid.conditions import ConditionTimeout
        from dicom.deid.pixels import find_signature, parse_script
        rules = parse_script("Slow\n  { " + self.EVIL + " }\n  (0,0,10,10)\n")
        with pytest.raises(ConditionTimeout):
            find_signature(self._ds(), rules, use_builtin=False)

    def test_route_answers(self, regular):  # noqa: F811
        r = regular.post("/api/relay/pixel-rules/test", data={
            "file": (io.BytesIO(ds_bytes(self._ds())), "a.dcm"), "condition": self.EVIL})
        assert r.status_code == 200
        assert "takes too long" in r.get_json()["condition_error"]


# ── Accounts ─────────────────────────────────────────────────────────────────

class TestAccounts:
    def test_damaged_file_does_not_reopen_setup(self, admin):  # noqa: F811
        import web.auth as auth
        good = open(auth.USERS_PATH).read()
        with open(auth.USERS_PATH, "w") as fh:
            fh.write(good[:40])
        assert auth.has_users()
        r = admin.get("/api/config")
        assert r.status_code == 503 and "users.json" in r.get_json()["error"]
        assert admin.post("/setup", json={"username": "x", "password": "testpass1",
                                          "setup_code": "TESTCODE"}).status_code == 403
        with open(auth.USERS_PATH, "w") as fh:
            fh.write(good)
        assert admin.get("/api/config").status_code == 200     # still logged in

    def test_simultaneous_changes_are_all_kept(self, app):  # noqa: F811
        import web.auth as auth
        errors = []

        def add(n):
            try:
                auth.create_user(f"u{n}", "password1")
                for _ in range(5):
                    assert auth.save_user_settings(f"u{n}", {"show_advanced_tabs": True})
                    assert auth.has_users()
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=add, args=(n,)) for n in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert not errors
        assert {u["username"] for u in auth.list_users()} == {f"u{n}" for n in range(8)}

    def test_parallel_guesses_are_limited(self, app, admin):  # noqa: F811
        codes = []

        def guess():
            codes.append(app.test_client().post(
                "/login", json={"username": "admin", "password": "wrong"}).status_code)
        threads = [threading.Thread(target=guess) for _ in range(30)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert codes.count(401) == 5 and codes.count(429) == 25

    def test_others_cannot_lock_out_the_owner(self, app, admin):  # noqa: F811
        def login(ip, password):
            return app.test_client().post(
                "/login", json={"username": "admin", "password": password},
                environ_overrides={"REMOTE_ADDR": ip}).status_code
        assert login("10.0.0.1", "testpass1") == 200
        for n in range(12):                       # 60 guesses from 12 addresses
            for _ in range(5):
                login(f"10.0.1.{n}", "wrong")
        assert login("10.0.2.1", "wrong") == 429   # guessing goes no further
        assert login("10.0.0.1", "testpass1") == 200

    def test_unknown_user_costs_a_hash_too(self, app, monkeypatch):  # noqa: F811
        import web.auth as auth
        calls = []
        monkeypatch.setattr(auth, "check_password_hash", lambda *a: calls.append(a) or True)
        assert auth.verify_password("nobody", "x") is False
        assert len(calls) == 1


class TestSessions:
    @staticmethod
    def _copy(app, client):  # noqa: F811
        copy = app.test_client()
        copy.set_cookie("session", client.get_cookie("session").value)
        return copy

    def test_copied_cookie_ends_with_logout(self, app, admin):  # noqa: F811
        copy = self._copy(app, admin)
        assert copy.get("/api/config").status_code == 200
        admin.post("/logout")
        assert copy.get("/api/config").status_code == 401
        import web.auth as auth                     # also after a restart
        auth._revoked = None
        assert self._copy(app, copy).get("/api/config").status_code == 401 \
            if copy.get_cookie("session") else True

    def test_maximum_length(self, app, admin):  # noqa: F811
        with admin.session_transaction() as s:
            s["login_at"] -= 13 * 3600
        r = admin.get("/api/config")
        assert r.status_code == 401 and r.get_json()["reason"] == "expired"

    def test_other_websites_are_refused(self, admin):  # noqa: F811
        def clear(**headers):
            return admin.post("/api/hl7/history/clear", headers=headers).status_code
        assert clear(Origin="http://localhost") == 200
        assert clear() == 200                                    # not a browser
        assert clear(Origin="http://localhost:8080") == 403
        assert clear(Origin="null") == 403
        assert clear(**{"Sec-Fetch-Site": "same-site"}) == 403
        assert clear(**{"Sec-Fetch-Site": "same-origin", "Origin": "https://x"}) == 200
        assert clear(Origin="https://pacs.example",
                     **{"X-Forwarded-Host": "pacs.example"}) == 200


# ── What a regular user may do ───────────────────────────────────────────────

class TestRegularUser:
    @pytest.mark.parametrize("path", ["/api/scp/start", "/api/scp/stop",
                                      "/api/hl7/listener/start", "/api/hl7/listener/stop"])
    def test_cannot_control_listeners(self, regular, path):  # noqa: F811
        assert regular.post(path, json={}).status_code == 403

    @pytest.mark.parametrize("patch", [{"log_level": "DEBUG"}, {"language": "nl"},
                                       {"orm_field_map": {}}])
    def test_cannot_change_settings_of_everyone(self, regular, patch):  # noqa: F811
        assert regular.post("/api/config", json=patch).status_code == 403

    def test_own_language(self, admin, regular):  # noqa: F811
        assert regular.post("/api/user/settings", json={"language": "nl"}).status_code == 200
        assert regular.post("/api/user/settings", json={"language": "xx"}).status_code == 400
        assert regular.get("/api/locale/current").get_json()["language"] == "nl"
        assert admin.get("/api/locale/current").get_json()["language"] == "en"


# ── DICOMweb ─────────────────────────────────────────────────────────────────

class _Answer:
    status_code, content, headers, is_redirect = 200, b"[]", {}, False

    def raise_for_status(self): pass
    def json(self): return []


class TestDicomweb:
    PRESET = {"name": "PACS", "base_url": "https://pacs/dw", "auth_type": "basic",
              "username": "svc", "password": "s3cret!"}

    @pytest.fixture(autouse=True)
    def _setup(self, admin, monkeypatch):  # noqa: F811
        import requests
        assert admin.post("/api/config", json={"dicomweb_presets": [self.PRESET]}).status_code == 200
        self.calls = []

        def get(url, **kwargs):
            self.calls.append((url, kwargs))
            return _Answer()
        monkeypatch.setattr(requests, "get", get)

    def test_password_is_masked_but_works(self, admin, regular):  # noqa: F811
        import web.context as ctx
        for client in (admin, regular):
            r = client.get("/api/config")
            assert "s3cret!" not in r.get_data(as_text=True)
            preset = r.get_json()["dicomweb_presets"][0]
            assert client.post("/api/dicomweb/test", json=preset).get_json()["ok"]
            assert self.calls[-1][1]["auth"].password == "s3cret!"
        # Saving the settings back keeps it …
        assert admin.post("/api/config", json={"dicomweb_presets": [
            {**preset, "name": "Renamed"}]}).status_code == 200
        assert ctx.config["dicomweb_presets"][0]["password"] == "s3cret!"
        # … but it never goes to another server.
        moved = {**preset, "base_url": "https://evil/dw"}
        assert admin.post("/api/config", json={"dicomweb_presets": [moved]}).status_code == 400
        assert admin.post("/api/dicomweb/test", json=moved).status_code == 400

    def test_only_configured_servers_for_regular_users(self, admin, regular):  # noqa: F811
        other = {"base_url": "http://10.0.0.5:8042"}
        for path in ("test", "qido", "wado"):
            r = regular.post(f"/api/dicomweb/{path}", json={**other, "study_uid": "1.2"})
            assert r.status_code == 400
        r = regular.post("/api/dicomweb/stow", data=other)
        assert r.status_code == 400
        assert not self.calls
        assert admin.post("/api/dicomweb/test", json=other).get_json()["ok"]
        assert self.calls[-1][1]["allow_redirects"] is False

    def test_uid_cannot_change_the_path(self, regular):  # noqa: F811
        r = regular.post("/api/dicomweb/wado", json={"base_url": "https://pacs/dw",
                                                     "study_uid": "../../admin"})
        assert r.status_code == 400 and not self.calls


# ── Files ────────────────────────────────────────────────────────────────────

class TestUploads:
    @pytest.mark.parametrize("path,field", [("/api/dicom/anonymize", "files[]"),
                                            ("/api/dicom/uid-remap", "files")])
    def test_neutral_names(self, admin, path, field):  # noqa: F811
        r = admin.post(path, data={field: [
            (io.BytesIO(ds_bytes(make_ds("1.2.3.4"))), "JANSEN_PIET_19500101.dcm"),
            (io.BytesIO(ds_bytes(make_ds("1.2.3.5"))), "../../evil.dcm")]})
        with zipfile.ZipFile(io.BytesIO(r.data)) as zf:
            assert {"00001.dcm", "00002.dcm"} <= set(zf.namelist())
            for name in zf.namelist():
                assert ".." not in name and "JANSEN" not in name
                assert name.endswith(".dcm") or b"JANSEN" not in zf.read(name)

    def test_size_limit(self, admin, app):  # noqa: F811
        assert admin.post("/api/config", json={"web": {"max_upload_mb": 1}}).status_code == 200
        r = admin.post("/api/dicom/anonymize", data={
            "files[]": (io.BytesIO(b"x" * 2_000_000), "a.dcm")})
        assert r.status_code == 413 and "1 MB" in r.get_json()["error"]
        assert app.test_client().post("/login", json={"username": "x" * 100_000}).status_code == 413

    def test_decompression_bombs(self):
        import struct
        import zlib
        from dicom import check_pixel_size
        from dicom.dicomize import image_to_dicom

        def chunk(kind, data):
            return (struct.pack(">I", len(data)) + kind + data
                    + struct.pack(">I", zlib.crc32(kind + data)))
        png = (b"\x89PNG\r\n\x1a\n"
               + chunk(b"IHDR", struct.pack(">IIBBBBB", 11000, 11000, 1, 0, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(b"\0" * (11000 * 1376)))
               + chunk(b"IEND", b""))
        with pytest.raises(ValueError, match="too large"):
            image_to_dicom(png, "a.png", {})
        ds = make_ds()
        ds.Rows = ds.Columns = 65535
        ds.BitsAllocated = 16
        with pytest.raises(ValueError, match="too large"):
            check_pixel_size(ds)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_files_are_private(tmp_path):
    code = ("import os, sys; from config.fileutil import *; restrict_new_files(); "
            "p = sys.argv[1]; os.makedirs(p + '/new'); open(p + '/new/f', 'w').close(); "
            "make_folder_private(p); write_json_atomic(p + '/j', {})")
    folder = tmp_path / "data"
    folder.mkdir(mode=0o755)
    env = {k: v for k, v in os.environ.items() if k != "PACS_UMASK"}
    subprocess.run([sys.executable, "-c", code, str(folder)], check=True, env=env)
    for path in (folder, folder / "new", folder / "new" / "f", folder / "j"):
        assert path.stat().st_mode & 0o077 == 0, path


def test_first_config(tmp_path, monkeypatch):
    import config.manager as m
    monkeypatch.setattr(m, "APP_DIR", str(tmp_path))
    monkeypatch.setattr(m, "CONFIG_PATH", str(tmp_path / "config.json"))
    (tmp_path / "users.json").write_text("{}")
    assert not m.create_first_config()                # an existing installation
    (tmp_path / "users.json").unlink()
    assert m.create_first_config()
    cfg = json.loads((tmp_path / "config.json").read_text())
    assert cfg["web"]["host"] == "127.0.0.1" and cfg["local_ae"]["require_called_aet"]
    assert not m.create_first_config()


# ── Web server ───────────────────────────────────────────────────────────────

class TestWebServer:
    @staticmethod
    def _serve(handler, ssl_context=None):
        from werkzeug.serving import make_server
        server = make_server("127.0.0.1", 0, lambda _e, start: (start("200 OK", []), [b"ok"])[1],
                             threaded=True, request_handler=handler, ssl_context=ssl_context)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def test_silent_and_too_many_connections(self):
        from web.httpserver import request_handler
        server = self._serve(request_handler(per_ip=3, idle_timeout=1))
        try:
            def connect():
                return socket.create_connection(("127.0.0.1", server.port), timeout=5)
            silent = [connect() for _ in range(3)]
            time.sleep(0.3)
            with connect() as extra:
                extra.sendall(b"GET / HTTP/1.0\r\n\r\n")
                try:
                    assert extra.recv(100) == b""
                except ConnectionResetError:
                    pass
            for s in silent:
                assert s.recv(100) == b""
                s.close()
            time.sleep(0.2)
            with connect() as s:
                s.sendall(b"GET / HTTP/1.0\r\n\r\n")
                answer = s.recv(1000)
            assert answer.startswith(b"HTTP/1") and b"200" in answer
            assert b"Werkzeug" not in answer and b"Python" not in answer
        finally:
            server.shutdown()

    def test_silent_client_does_not_block_https(self, tmp_path):
        import shutil
        import ssl
        import urllib.request
        from web.httpserver import request_handler, tls_context
        if not shutil.which("openssl"):
            pytest.skip("openssl not installed")
        cert, key = str(tmp_path / "c.pem"), str(tmp_path / "k.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        server = self._serve(request_handler(), tls_context(cert, key))
        try:
            with socket.create_connection(("127.0.0.1", server.port)):   # says nothing
                time.sleep(0.2)
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}),
                    urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=cert)))
                assert opener.open(f"https://localhost:{server.port}/", timeout=5).read() == b"ok"
        finally:
            server.shutdown()


def test_pages_have_no_inline_scripts_or_external_sources():
    static = os.path.join(os.path.dirname(__file__), "..", "web", "static")
    for page in ("index.html", "login.html", "setup.html", "dwv-viewer.html"):
        html = open(os.path.join(static, page), encoding="utf-8").read()
        assert not re.search(r"<script(?![^>]*\bsrc=)", html), page
        assert not re.search(r"<(?:script|link)[^>]+(?:src|href)=[\"'](?:https?:)?//", html), page


def test_api_docs_are_local(admin):  # noqa: F811
    r = admin.get("/api/docs")
    assert "https://" not in r.get_data(as_text=True)
    assert "cdn" not in r.headers["Content-Security-Policy"]
    for path in re.findall(r'(?:src|href)="(/static/[^"]+)"', r.get_data(as_text=True)):
        assert admin.get(path).status_code == 200
