"""Monitoring: when it warns, what it sends, and how the settings are guarded."""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_security_features import _login, admin, app, regular  # noqa: E402,F401
from web import monitor  # noqa: E402

PACS = {"name": "PACS", "ae_title": "PACS", "host": "10.0.0.1", "port": 104}
URL = "https://example.webhook.office.com/secret"


class Rig:
    def __init__(self, tmp_path):
        self.config = {"remote_aes": [PACS], "monitoring": {
            "enabled": True, "failures_before_alert": 3, "webhook_url": URL}}
        self.up, self.relays, self.sent, self.audits = True, [], [], []
        self.error = ""
        self.path = str(tmp_path / "state.json")
        self.m = self.new()

    def new(self):
        return monitor.Monitor(
            lambda: self.config, lambda ae: (self.up, "" if self.up else "refused"),
            lambda: self.relays, log=lambda *a: None,
            audit=lambda e, d: self.audits.append(e), state_path=self.path,
            translate=lambda key, **kw: f"{key} {kw.get('name', '')} {kw.get('n', '')}".strip(),
            send=self._send)

    def _send(self, url, fmt, title, text, good):
        assert url == URL
        if not self.error:
            self.sent.append(title)
        return self.error

    def rounds(self, *states):
        for self.up in states:
            self.m.round()


@pytest.fixture()
def rig(tmp_path):
    return Rig(tmp_path)


class TestNodes:
    def test_alarm_after_several_misses_and_recovery(self, rig):
        rig.rounds(True, False, False)
        assert rig.sent == []
        rig.rounds(False, False, False)
        assert rig.sent == ["monitor.node_down_title PACS 3"]
        rig.rounds(True, True)
        assert rig.sent[1:] == ["monitor.node_up_title PACS"]
        assert rig.audits == ["monitor.alarm", "monitor.solved"]

    def test_a_single_miss_is_silent(self, rig):
        rig.rounds(False, False, True, False, False, True)
        assert rig.sent == []

    def test_alarm_survives_a_restart(self, rig):
        rig.rounds(False, False, False)
        rig.m = rig.new()
        rig.rounds(False, True)
        assert rig.sent == ["monitor.node_down_title PACS 3", "monitor.node_up_title PACS"]

    def test_excluded_node(self, rig):
        rig.config["monitoring"]["excluded"] = ["PACS"]
        rig.rounds(False, False, False)
        assert rig.sent == [] and rig.m.status()["nodes"] == []

    def test_undelivered_message_is_kept(self, rig):
        rig.error = "no route"
        rig.rounds(False, False, False)
        assert rig.m.status()["pending"] == 1
        assert rig.m.status()["delivery"]["last_error"] == "no route"
        rig.error = ""
        rig.m = rig.new()
        rig.rounds(False)
        assert rig.sent == ["monitor.node_down_title PACS 3"]
        assert rig.m.status()["delivery"]["last_error"] == ""

    def test_history(self, rig):
        rig.rounds(True, False)
        node = rig.m.status()["nodes"][0]
        assert node["status"] == "error" and [h[1] for h in node["history"]] == [True, False]
        json.dumps(rig.m.status())


class TestRelay:
    @staticmethod
    def _state(**over):
        return {"id": "p1", "name": "Trial", "run": "r1", "quarantined": {}, "send_failures": 0,
                "send_error": "", "waiting": 0, "listen_error": None, **over}

    def test_quarantine_counts_only_new_items(self, rig, monkeypatch):
        rig.relays = [self._state(quarantined={"leak": 2})]
        rig.rounds(True)
        assert rig.sent == []                    # was there before we looked
        rig.relays = [self._state(quarantined={"leak": 3})]
        rig.rounds(True, True)
        assert rig.sent == ["monitor.relay_quarantine_title Trial 1"]
        rig.relays = [self._state(quarantined={"leak": 9})]
        rig.rounds(True)
        assert len(rig.sent) == 1                # quiet for a while
        monkeypatch.setattr(monitor, "QUARANTINE_QUIET", 0)
        rig.rounds(True)
        assert rig.sent[1] == "monitor.relay_quarantine_title Trial 6"

    def test_counters_restart(self, rig):
        rig.relays = [self._state(quarantined={"leak": 5})]
        rig.rounds(True)
        rig.relays = [self._state(run="r2", quarantined={"leak": 1})]
        rig.rounds(True)
        assert rig.sent == ["monitor.relay_quarantine_title Trial 1"]

    def test_failed_sends_and_recovery(self, rig):
        for failures in (1, 2, 3, 4, 0):
            rig.relays = [self._state(send_failures=failures, waiting=7)]
            rig.rounds(True)
        assert rig.sent == ["monitor.relay_send_down_title Trial 7",
                            "monitor.relay_send_up_title Trial 7"]


class TestWebhook:
    def test_format(self):
        card = monitor.payload(URL, "auto", "T", "x", False)
        assert card["attachments"][0]["content"]["type"] == "AdaptiveCard"
        assert monitor.payload("https://hooks.example.org/1", "auto", "T", "x", True) == \
            {"text": "T\nx"}
        assert "attachments" not in monitor.payload(
            "https://evil.example/?webhook.office.com", "auto", "T", "x", True)

    def test_error_does_not_reveal_the_address(self):
        error = monitor.deliver("http://127.0.0.1:1/secret", "text", "T", "x", True)
        assert error and "secret" not in error and "127" not in error

    @pytest.mark.parametrize("bad", [
        {"interval_minutes": 0}, {"interval_minutes": "5"}, {"interval_minutes": True},
        {"webhook_url": "file:///etc/passwd"}, {"webhook_url": "https://"}, {"enabled": "yes"},
        {"excluded": "PACS"}, {"webhook_format": "sms"}, {"nope": 1}])
    def test_validation(self, bad):
        assert monitor.validate(bad)

    def test_every_message_exists_in_both_languages(self):
        from locales import LOCALES_DIR
        for lang in ("en", "nl"):
            texts = json.loads((LOCALES_DIR / f"{lang}.json").read_text(encoding="utf-8"))
            for event in ("node_down", "node_up", "relay_quarantine", "relay_send_down",
                          "relay_send_up", "relay_listen_down", "relay_listen_up", "test"):
                for part in ("title", "text"):
                    text = texts["monitor"][f"{event}_{part}"]
                    text.format(name="n", where="w", message="m", n=1, reasons="r")
            for stage in ("pixel", "pixel_error", "patient", "leak", "send", "error"):
                assert f"stage_{stage}" in texts["relay"], stage


class TestApi:
    def test_webhook_is_for_admins_and_changes_are_masked(self, admin, regular):  # noqa: F811
        r = admin.post("/api/config", json={"monitoring": {"enabled": False, "webhook_url": URL}})
        assert r.status_code == 200, r.get_json()
        assert admin.get("/api/config").get_json()["monitoring"]["webhook_url"] == URL
        assert regular.get("/api/config").get_json()["monitoring"]["webhook_url"] == ""
        assert regular.post("/api/config", json={"monitoring": {}}).status_code == 403
        assert regular.post("/api/monitor/test").status_code == 403
        assert URL not in json.dumps(admin.get("/api/audit/changes").get_json())
        assert URL not in regular.get("/api/monitor/status").get_data(as_text=True)

    def test_invalid_settings(self, admin):  # noqa: F811
        r = admin.post("/api/config", json={"monitoring": {"interval_minutes": -1}})
        assert r.status_code == 400
