"""Tests for the explanation shown when a listener cannot open its port."""

import os
import socket
import subprocess
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config.network as net

NETSTAT = """
Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:5000           0.0.0.0:0              LISTENING       4120
  TCP    0.0.0.0:7777           0.0.0.0:0              LISTENING       9312
  TCP    10.0.0.5:7777          10.0.0.9:50211         ESTABLISHED     9312
"""
TASKLIST = '"PacsAdminToolWeb.exe","9312","Console","1","210,000 K"\n'
EXCLUDED = """
Protocol tcp Port Exclusion Ranges

Start Port    End Port
----------    --------
      7700        7799
     50000       50059     *
"""


def _winerror(code):
    exc = OSError(13, "An attempt was made to access a socket in a way forbidden")
    exc.winerror = code
    return exc


@pytest.fixture()
def fake_run(monkeypatch):
    outputs = {}

    def run(cmd, **kwargs):
        return types.SimpleNamespace(stdout=outputs.get(cmd[0], ""), returncode=0)

    monkeypatch.setattr(subprocess, "run", run)
    return outputs


def test_owner_is_named(fake_run):
    fake_run.update(netstat=NETSTAT, tasklist=TASKLIST)
    msg = net.explain_listen_error(7777, _winerror(10013))
    assert "PacsAdminToolWeb.exe (PID 9312)" in msg


def test_reserved_port_is_explained(fake_run):
    fake_run.update(netstat="", netsh=EXCLUDED)
    msg = net.explain_listen_error(7778, _winerror(10013))
    assert "reserved by Windows" in msg


def test_unknown_cause_gives_a_hint(fake_run):
    msg = net.explain_listen_error(6000, _winerror(10013))
    assert "another user account" in msg


def test_other_errors_are_unchanged():
    exc = OSError(98, "Address already in use")
    assert net.explain_listen_error(7777, exc) == str(exc)


def test_scp_listener_reports_the_reason(monkeypatch, tmp_path):
    from dicom.operations import SCPListener
    monkeypatch.setattr(net, "explain_listen_error",
                        lambda port, exc: f"explained {port}")
    with socket.socket() as busy:
        busy.bind(("", 0))
        busy.listen()
        port = busy.getsockname()[1]
        monkeypatch.setattr("pynetdicom.ae.ApplicationEntity.make_server",
                            lambda *a, **k: (_ for _ in ()).throw(OSError(98, "in use")))
        listener = SCPListener(ae_title="TEST", port=port, storage_dir=str(tmp_path))
        with pytest.raises(OSError, match=f"explained {port}"):
            listener.start()
