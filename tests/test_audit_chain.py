"""The sealed audit log and the record of what a settings change changed."""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_security_features import _login, admin, app, regular  # noqa: E402,F401
from web.audit import changes  # noqa: E402
from web.audit_chain import AuditChain  # noqa: E402


class Log:
    """An audit log on disk, written the way web.audit does it."""

    def __init__(self, tmp_path):
        self.dir = tmp_path / "logs"
        self.dir.mkdir()
        self.path = self.dir / "audit.log"
        self.state = str(tmp_path / "audit_chain.json")
        self.chain = self.open()

    def open(self):
        return AuditChain(self.state, str(self.dir))

    def write(self, *events, commit=True):
        for event in events:
            line = self.chain.seal({"ts": f"2026-01-01T00:00:{self.chain.seq:02d}", "event": event})
            with open(self.path, "a") as fh:
                fh.write(line + "\n")
            if commit:
                self.chain.commit(line)

    def rotate(self, day):
        self.path.rename(f"{self.path}.{day}")

    def edit(self, change):
        lines = self.path.read_text().splitlines()
        self.path.write_text("".join(x + "\n" for x in change(lines)))

    def check(self):
        return self.chain.verify(self.chain.snapshot())

    def kinds(self):
        return [p["kind"] for p in self.check()["problems"]]


@pytest.fixture()
def log(tmp_path):
    return Log(tmp_path)


class TestChain:
    def test_untouched_log_over_restart_and_rotation(self, log):
        log.write("a", "b")
        log.rotate("2026-01-01")
        log.chain = log.open()
        log.write("c")
        res = log.check()
        assert res["intact"] and res["records"] == 3 and res["older_removed"] == 0

    def test_records_from_before_the_seal(self, log):
        log.path.write_text('{"event": "old"}\n{"event": "older"}\n')
        log.write("a")
        res = log.check()
        assert res["intact"] and res["unsealed_before"] == 2

    @pytest.mark.parametrize("change,kind", [
        (lambda x: [x[0], x[1].replace('"b"', '"x"'), *x[2:]], "altered"),
        (lambda x: [x[0], *x[2:]], "missing"),
        (lambda x: x[:-1], "truncated"),
        (lambda x: [x[1], x[0], *x[2:]], "missing"),
        (lambda x: [*x[:2], '{"event": "fake"}', *x[2:]], "unsealed"),
        (lambda x: [*x[:2], "garbage", *x[2:]], "unreadable"),
    ], ids=["edited", "deleted", "end-cut", "swapped", "inserted", "garbage"])
    def test_tampering_is_found(self, log, change, kind):
        log.write("a", "b", "c", "d")
        assert log.kinds() == []
        log.edit(change)
        assert log.kinds()[0] == kind

    def test_one_edit_is_one_problem(self, log):
        log.write("a", "b", "c")
        log.edit(lambda x: [x[0], x[1].replace('"b"', '"x"'), x[2]])
        assert log.kinds() == ["altered"]

    def test_cut_end_stays_visible_after_new_records(self, log):
        log.write("a", "b", "c")
        log.edit(lambda x: x[:-1])
        log.chain = log.open()
        log.write("d")
        assert log.kinds() == ["missing"]

    def test_recomputed_seal_without_the_key(self, log, tmp_path):
        log.write("a")
        other = AuditChain(str(tmp_path / "other.json"), str(tmp_path / "none"))
        log.edit(lambda x: [other.seal({"event": "forged"})])
        assert "altered" in log.kinds()

    def test_clean_up_of_old_files_is_not_tampering(self, log):
        log.write("a", "b")
        log.rotate("2026-01-01")
        log.write("c")
        log.rotate("2026-01-02")
        log.write("d")
        os.remove(f"{log.path}.2026-01-01")
        res = log.check()
        assert res["intact"] and res["older_removed"] == 2
        assert res["first"].endswith("00:02")

    def test_crash_between_record_and_seal_file(self, log):
        log.write("a")
        log.write("b", commit=False)
        log.chain = log.open()
        log.write("c")
        assert log.check()["intact"]

    def test_two_processes_write_one_chain(self, log):
        """The command line tool logs while the server is running."""
        import subprocess
        code = """if True:
            import sys
            from web.audit_chain import AuditChain
            chain = AuditChain(sys.argv[1], sys.argv[2])
            for i in range(40):
                with chain.exclusive():
                    line = chain.seal({"event": sys.argv[3], "n": i})
                    with open(sys.argv[2] + "/audit.log", "a") as fh:
                        fh.write(line + "\\n")
                    chain.commit(line)
        """
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        procs = [subprocess.Popen([sys.executable, "-c", code, log.state, str(log.dir), name],
                                  cwd=root) for name in "ab"]
        assert [p.wait(30) for p in procs] == [0, 0]
        with log.chain.exclusive():
            res = log.check()
        assert res["intact"] and res["records"] == 80

    def test_long_records(self, log):
        log.write("x" * 200_000)
        log.write("y" * 200_000, commit=False)
        log.chain = log.open()
        log.write("z")
        assert log.check()["intact"]


class TestChanges:
    def test_nested_and_named(self):
        old = {"local_ae": {"ae_title": "A", "port": 104},
               "remote_aes": [{"name": "PACS", "host": "a"}, {"name": "Old", "host": "x"}]}
        new = {"local_ae": {"ae_title": "A", "port": 105},
               "remote_aes": [{"name": "PACS", "host": "b"}, {"name": "New", "host": "y"}]}
        got = {c["key"]: (c["old"], c["new"]) for c in changes(old, new)}
        assert got == {
            "local_ae.port": (104, 105), "remote_aes[PACS].host": ("a", "b"),
            "remote_aes[Old]": ({"name": "Old", "host": "x"}, None),
            "remote_aes[New]": (None, {"name": "New", "host": "y"})}

    def test_only_the_address_of_a_webhook_is_secret(self):
        got = changes({"webhook_format": "auto"}, {"webhook_format": "text"})
        assert got == [{"key": "webhook_format", "old": "auto", "new": "text"}]

    def test_secrets_are_masked(self):
        old = {"dicomweb_presets": [{"name": "A", "auth_type": "bearer", "username": "tok1"}],
               "monitoring": {"webhook_url": "https://x/1"}}
        new = {"dicomweb_presets": [{"name": "A", "auth_type": "bearer", "username": "tok2"},
                                    {"name": "B", "password": "pw3", "token": ""}],
               "monitoring": {"webhook_url": "https://x/2"}}
        text = json.dumps(changes(old, new))
        assert not any(s in text for s in ("tok1", "tok2", "pw3", "https://x"))
        assert "monitoring.webhook_url" in text and "dicomweb_presets[B]" in text

    def test_nothing_changed(self):
        assert changes({"a": [1]}, {"a": [1]}) == []


class TestApi:
    def test_config_change_is_readable_and_sealed(self, admin):  # noqa: F811
        assert admin.post("/api/config", json={"audit_retention_days": 90}).status_code == 200
        entry = admin.get("/api/audit/changes").get_json()["entries"][0]
        assert entry["event"] == "config.save" and entry["user"] == "admin"
        assert entry["detail"]["changes"] == [
            {"key": "audit_retention_days", "old": 365, "new": 90}]
        res = admin.post("/api/audit/verify").get_json()
        assert res["intact"] and res["records"] >= 2

    def test_admins_only(self, regular):  # noqa: F811
        assert regular.get("/api/audit/changes").status_code == 403
        assert regular.post("/api/audit/verify").status_code == 403
