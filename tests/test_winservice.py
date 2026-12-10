"""Tests for running the web server as a Windows service (winservice.py).

The Service Control Manager itself only exists on Windows; these tests cover
the parts that decide what gets installed and how updates restart the service.
"""

import argparse
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import winservice


def _parse(*argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--cert", default=None)
    parser.add_argument("--key", default=None)
    parser.add_argument("--data-dir", default=None)
    winservice.add_arguments(parser)
    return parser.parse_args(list(argv))


def test_service_command_line_minimal(tmp_path):
    args = _parse("--install-service")
    cmd = winservice.service_command_line(args, str(tmp_path))
    assert "--run-as-service" in cmd
    assert cmd[cmd.index("--service-name") + 1] == winservice.DEFAULT_SERVICE_NAME
    assert cmd[cmd.index("--data-dir") + 1] == str(tmp_path)
    # Host and port follow config.json unless given explicitly
    assert "--host" not in cmd and "--port" not in cmd
    assert "--install-service" not in cmd


def test_service_command_line_keeps_explicit_options(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    args = _parse("--install-service", "--host", "127.0.0.1", "--port", "8080",
                  "--cert", "cert.pem", "--key", "key.pem",
                  "--service-name", "PacsTest")
    cmd = winservice.service_command_line(args, "data")
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1"
    assert cmd[cmd.index("--port") + 1] == "8080"
    assert cmd[cmd.index("--cert") + 1] == str(tmp_path / "cert.pem")
    assert cmd[cmd.index("--key") + 1] == str(tmp_path / "key.pem")
    assert cmd[cmd.index("--service-name") + 1] == "PacsTest"
    assert cmd[cmd.index("--data-dir") + 1] == str(tmp_path / "data")


def test_source_install_runs_webmain_with_python(tmp_path, monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    cmd = winservice.service_command_line(_parse("--install-service"), str(tmp_path))
    assert cmd[0] == sys.executable
    assert os.path.basename(cmd[1]) == "webmain.py"


def test_frozen_install_runs_the_exe(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Tools\PacsAdminToolWeb.exe")
    cmd = winservice.service_command_line(_parse("--install-service"), str(tmp_path))
    assert cmd[0] == r"C:\Tools\PacsAdminToolWeb.exe"
    assert cmd[1] == "--run-as-service"


@pytest.mark.parametrize("argv", [["--data-dir", "x"], ["--data-dir=x"]])
def test_data_dir_argument_sets_env(argv, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PACS_DATA_DIR", raising=False)
    winservice.apply_data_dir_argument(argv)
    assert os.environ["PACS_DATA_DIR"] == str(tmp_path / "x")


def test_no_data_dir_leaves_env_alone(monkeypatch):
    monkeypatch.setenv("PACS_DATA_DIR", "/somewhere")
    winservice.apply_data_dir_argument(["--port", "5000"])
    assert os.environ["PACS_DATA_DIR"] == "/somewhere"


def test_no_service_command_returns_none():
    assert winservice.run_command(_parse(), []) is None


@pytest.mark.skipif(sys.platform == "win32", reason="checks the non-Windows message")
def test_install_refused_outside_windows(capsys):
    assert winservice.run_command(_parse("--install-service"), ["--install-service"]) == 1
    assert "only supported on Windows" in capsys.readouterr().err


def test_wants_console():
    assert winservice.wants_console(["--install-service"])
    assert winservice.wants_console(["--uninstall-service"])
    assert not winservice.wants_console(["--run-as-service"])
    assert not winservice.wants_console([])


def test_not_a_service_by_default():
    assert not winservice.running_as_service()
    assert winservice.service_name() is None


class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))


@pytest.fixture()
def swap(tmp_path, monkeypatch):
    import web.updater as up
    import subprocess
    monkeypatch.setattr(up.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(up.time, "sleep", lambda s: None)
    popen = _Recorder()
    monkeypatch.setattr(up.subprocess, "Popen", popen)
    monkeypatch.setattr(subprocess, "DETACHED_PROCESS", 0x8, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    exits = _Recorder()
    monkeypatch.setattr(up.os, "_exit", exits)
    return up, tmp_path / "pacs_tool_update.bat", popen, exits


def test_update_restarts_loose_exe(swap):
    up, batch, popen, exits = swap
    up._swap_windows(r"C:\t\app.exe.update", r"C:\t\app.exe")
    script = batch.read_text()
    assert 'start "" "C:\\t\\app.exe"' in script
    assert "sc start" not in script
    assert exits.calls, "a loose exe exits straight away"


def test_update_restarts_the_service(swap, monkeypatch):
    up, batch, popen, exits = swap
    monkeypatch.setattr(winservice, "_service_name", "PACSAdminTool")
    monkeypatch.setattr(winservice, "_stop_requested", type(winservice._stop_requested)())
    up._swap_windows(r"C:\t\app.exe.update", r"C:\t\app.exe")
    script = batch.read_text()
    assert 'sc start "PACSAdminTool"' in script
    assert 'start "" ' not in script
    # Failing to replace the exe must not leave the service stopped
    assert "goto START" in script and "exit /B 1" not in script
    # The service stops through the SCM instead of exiting abruptly
    assert not exits.calls
    assert winservice._stop_requested.is_set()
