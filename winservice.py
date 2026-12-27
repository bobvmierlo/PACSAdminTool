"""
Run the PACS Admin Tool web server as a Windows service.

    PacsAdminToolWeb.exe --install-service              (asks for admin rights)
    PacsAdminToolWeb.exe --install-service --port 8080 --data-dir D:\\PacsData
    PacsAdminToolWeb.exe --uninstall-service
    python webmain.py --install-service                 (needs pywin32)

The service starts with Windows, before anyone logs on, and is restarted
automatically when it stops unexpectedly. It runs as LocalSystem and uses
the data folder of the user who installed it (unless --data-dir is given),
so existing settings, accounts and key lists carry over.

The Service Control Manager starts the same executable with the hidden
--run-as-service option; host_service() then hands control to pywin32's
service dispatcher. Installing and removing use sc.exe, so they need no
extra packages.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

DEFAULT_SERVICE_NAME = "PACSAdminTool"
DISPLAY_NAME = "PACS Admin Tool"
DESCRIPTION = ("PACS Admin Tool web server: DICOM/HL7 tools, DICOM receiver "
               "and anonymisation relay, available in the browser.")

# Recovery: restart after 5 s, 5 s, then 60 s; reset the failure count after a day.
_FAILURE_ACTIONS = "restart/5000/restart/5000/restart/60000"
_FAILURE_RESET_SECONDS = 86400

# Set while this process runs as a service (see host_service).
_service_name: str | None = None
_stop_requested = threading.Event()


# ─────────────────────────────────────────────────────────────────────────────
# State shared with the rest of the app
# ─────────────────────────────────────────────────────────────────────────────

def running_as_service() -> bool:
    return _service_name is not None


def service_name() -> str | None:
    return _service_name


def request_stop() -> None:
    """Ask the service to stop cleanly (used by the updater)."""
    _stop_requested.set()


# ─────────────────────────────────────────────────────────────────────────────
# Command line
# ─────────────────────────────────────────────────────────────────────────────

def add_arguments(parser) -> None:
    import argparse
    group = parser.add_argument_group(
        "Windows service",
        "Install the web server as a Windows service that starts with Windows "
        "and runs without anyone logged on. Asks for administrator rights. "
        "--host, --port, --cert, --key and --data-dir given together with "
        "--install-service are stored in the service.")
    group.add_argument("--install-service", action="store_true",
                       help="Install (or reinstall) the Windows service and start it.")
    group.add_argument("--uninstall-service", action="store_true",
                       help="Stop and remove the Windows service. The data "
                            "folder is kept.")
    group.add_argument("--service-name", default=DEFAULT_SERVICE_NAME,
                       metavar="NAME",
                       help=f"Service name (default: {DEFAULT_SERVICE_NAME}). "
                            "Use different names to run several instances "
                            "on different ports.")
    # Used by the Service Control Manager, not by people.
    group.add_argument("--run-as-service", action="store_true",
                       help=argparse.SUPPRESS)
    # Set on the copy relaunched with administrator rights.
    group.add_argument("--elevated", action="store_true", help=argparse.SUPPRESS)


def wants_console(argv: list[str]) -> bool:
    return any(a in ("--install-service", "--uninstall-service") for a in argv)


def _option_value(argv: list[str], name: str) -> str | None:
    for i, arg in enumerate(argv):
        if arg == name and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
    return None


def apply_data_dir_argument(argv: list[str]) -> None:
    """Honour --data-dir by setting PACS_DATA_DIR.

    Must run before config.manager is imported: it reads the variable once.
    """
    value = _option_value(argv, "--data-dir")
    if value:
        os.environ["PACS_DATA_DIR"] = os.path.abspath(value)


def _launch_command() -> list[str]:
    """How to start this program again: the .exe, or python + webmain.py."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webmain.py")
    return [sys.executable, script]


def service_command_line(args, data_dir: str) -> list[str]:
    """The command the Service Control Manager runs to start the service.

    Only options given explicitly are stored, so host and port otherwise
    follow config.json (Settings → web server) after a service restart.
    """
    cmd = _launch_command() + ["--run-as-service",
                               "--service-name", args.service_name,
                               "--data-dir", os.path.abspath(data_dir)]
    if args.host:
        cmd += ["--host", args.host]
    if args.port:
        cmd += ["--port", str(args.port)]
    if args.cert:
        cmd += ["--cert", os.path.abspath(args.cert),
                "--key", os.path.abspath(args.key)]
    return cmd


def run_command(args, argv: list[str], port_in_use=None) -> int | None:
    """Run --install-service / --uninstall-service; None when neither was given.

    *port_in_use(host, port)* tells whether something already listens there.
    """
    if not (args.install_service or args.uninstall_service):
        return None
    if sys.platform != "win32":
        print("Installing as a service is only supported on Windows. On Linux, "
              "use a systemd unit or the Docker image.", file=sys.stderr)
        return 1
    if args.elevated:
        import admin_cli
        admin_cli.keep_window_open()
    if not _is_admin():
        if args.elevated:   # elevation did not give admin rights; don't loop
            print("Administrator rights are needed to install or remove a "
                  "service.", file=sys.stderr)
            return 1
        return _relaunch_elevated(argv)
    if args.install_service:
        return install(args, port_in_use)
    return uninstall(args.service_name)


# ─────────────────────────────────────────────────────────────────────────────
# Install / uninstall (sc.exe)
# ─────────────────────────────────────────────────────────────────────────────

def _is_admin() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _relaunch_elevated(argv: list[str]) -> int:
    """Start this command again with administrator rights (UAC prompt)."""
    import ctypes
    from config.manager import APP_DIR

    extra = ["--elevated"]
    # An administrator who elevates with another account has another home
    # folder: pass on the data folder of the user who asked.
    if _option_value(argv, "--data-dir") is None:
        extra += ["--data-dir", os.path.abspath(APP_DIR)]
    launch = _launch_command()
    params = subprocess.list2cmdline(launch[1:] + list(argv) + extra)
    print("Administrator rights are needed; continuing in a new window.")
    result = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", launch[0], params, None, 1)
    if result <= 32:
        print("Administrator rights were not granted; nothing was changed.",
              file=sys.stderr)
        return 1
    return 0


def _sc(*params: str) -> subprocess.CompletedProcess:
    return subprocess.run(["sc.exe", *params], capture_output=True, text=True,
                          errors="replace",
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _state(name: str) -> str | None:
    """RUNNING / STOPPED / START_PENDING / …, or None when not installed."""
    result = _sc("query", name)
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if "STATE" in line:
            parts = line.split()
            return parts[-1] if parts else None
    return None


def _wait_for(name: str, wanted: str, timeout: float) -> str | None:
    deadline = time.monotonic() + timeout
    state = _state(name)
    while state != wanted and time.monotonic() < deadline:
        time.sleep(0.5)
        state = _state(name)
    return state


def _check(result: subprocess.CompletedProcess, what: str) -> bool:
    if result.returncode == 0:
        return True
    print(f"{what} failed: {(result.stdout + result.stderr).strip()}", file=sys.stderr)
    return False


def install(args, port_in_use=None) -> int:
    from config.manager import APP_DIR, load_config

    name = args.service_name
    data_dir = os.path.abspath(APP_DIR)
    if args.cert and not args.key or args.key and not args.cert:
        print("--cert and --key must be provided together.", file=sys.stderr)
        return 1
    bin_path = subprocess.list2cmdline(service_command_line(args, data_dir))

    if _state(name) is not None:
        print(f"Service '{name}' already exists; it is replaced.")
        if uninstall(name, quiet=True) != 0:
            return 1

    if not _check(_sc("create", name, "binPath=", bin_path, "start=", "auto",
                      "DisplayName=", DISPLAY_NAME if name == DEFAULT_SERVICE_NAME
                      else f"{DISPLAY_NAME} ({name})"),
                  "Creating the service"):
        return 1
    _sc("description", name, DESCRIPTION)
    _sc("failure", name, "reset=", str(_FAILURE_RESET_SECONDS),
        "actions=", _FAILURE_ACTIONS)
    # Also count a stop with an error code as a failure, so it is restarted.
    _sc("failureflag", name, "1")

    web = load_config().get("web", {})
    port = args.port or web.get("port", 5000)
    host = args.host or web.get("host", "0.0.0.0")
    print(f"Service '{name}' installed.")
    print(f"  Data folder: {data_dir}")
    print(f"  Runs as:     LocalSystem, starts automatically with Windows")

    if port_in_use and port_in_use(host, port):
        print(f"\nPort {port} is in use (probably by PACS Admin Tool started by "
              "hand). Close it (Exit in its tray icon), then start the service "
              f"with:  sc start {name}")
        return 0

    _sc("start", name)
    state = _wait_for(name, "RUNNING", 20)
    if state != "RUNNING":
        print(f"\nThe service did not start (state: {state}). See the log in "
              f"{os.path.join(data_dir, 'logs')} or the Windows Event Viewer.",
              file=sys.stderr)
        return 1
    scheme = "https" if args.cert else "http"
    shown = "localhost" if host in ("0.0.0.0", "::", "") else host
    print(f"  Running:     {scheme}://{shown}:{port}")
    if not args.host:
        print("  A new installation is only reachable from this computer. To let others\n"
              "  connect: Settings > Web Server > Host 0.0.0.0, then restart the service.")
    return 0


def uninstall(name: str, quiet: bool = False) -> int:
    if _state(name) is None:
        print(f"Service '{name}' is not installed.")
        return 0 if quiet else 1
    if _state(name) != "STOPPED":
        _sc("stop", name)
        if _wait_for(name, "STOPPED", 30) != "STOPPED":
            print(f"Service '{name}' did not stop; try again or stop it in "
                  "services.msc.", file=sys.stderr)
            return 1
    if not _check(_sc("delete", name), "Removing the service"):
        return 1
    # sc delete only marks the service for deletion; wait until it is gone
    # so a reinstall can create it again straight away.
    deadline = time.monotonic() + 10
    while _state(name) is not None and time.monotonic() < deadline:
        time.sleep(0.5)
    if not quiet:
        print(f"Service '{name}' removed. The data folder was kept.")
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# Running as a service
# ─────────────────────────────────────────────────────────────────────────────

def host_service(name: str, run_server) -> int:
    """Hand this process to the Service Control Manager.

    *run_server* is called in a background thread and blocks while the web
    server runs. Returns once the service has stopped; the caller exits the
    process (the web server's threads do not stop by themselves).
    """
    global _service_name
    try:
        import servicemanager
        import win32event
        import win32service
        import win32serviceutil
    except ImportError:
        print("Running as a Windows service needs pywin32 "
              "(pip install pywin32).", file=sys.stderr)
        return 1

    _service_name = name

    class PacsAdminToolService(win32serviceutil.ServiceFramework):
        _svc_name_ = name
        _svc_display_name_ = DISPLAY_NAME

        def __init__(self, service_args):
            super().__init__(service_args)
            self._stop_event = win32event.CreateEvent(None, 0, 0, None)

        def SvcStop(self):
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
            win32event.SetEvent(self._stop_event)

        def SvcDoRun(self):
            servicemanager.LogInfoMsg(f"{DISPLAY_NAME}: service starting")
            failure: list[BaseException] = []

            def _target():
                try:
                    run_server()
                except BaseException as exc:   # SystemExit included
                    failure.append(exc)

            server = threading.Thread(target=_target, name="pacs-web-server",
                                      daemon=True)
            server.start()
            while True:
                if win32event.WaitForSingleObject(self._stop_event, 500) == \
                        win32event.WAIT_OBJECT_0 or _stop_requested.is_set():
                    servicemanager.LogInfoMsg(f"{DISPLAY_NAME}: service stopped")
                    return
                if not server.is_alive():
                    reason = failure[0] if failure else "the web server ended"
                    servicemanager.LogErrorMsg(
                        f"{DISPLAY_NAME}: web server stopped unexpectedly: {reason}")
                    # Raising reports a failure, so Windows restarts the service.
                    raise RuntimeError(f"web server stopped unexpectedly: {reason}")

    servicemanager.Initialize()
    servicemanager.PrepareToHostSingle(PacsAdminToolService)
    try:
        servicemanager.StartServiceCtrlDispatcher()
    except Exception as exc:
        # Error 1063: started from a prompt instead of by Windows.
        print(f"--run-as-service is used by Windows to start the service; "
              f"use --install-service instead. ({exc})", file=sys.stderr)
        return 1
    return 0
