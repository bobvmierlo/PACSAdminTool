"""
Sender allowlists for the built-in DICOM and HL7 listeners.

An allowlist is a list of IP addresses and/or CIDR networks
(e.g. ``["10.1.2.3", "10.20.0.0/16"]``). An empty list means
"accept every sender", which keeps the listeners open by default.
"""

import ipaddress
import logging

logger = logging.getLogger(__name__)


def validate_host_entry(entry: str) -> str | None:
    """Return an error message if *entry* is not an IP address or CIDR network."""
    if not isinstance(entry, str) or not entry.strip():
        return "must be a non-empty string"
    try:
        ipaddress.ip_network(entry.strip(), strict=False)
    except ValueError:
        return f"'{entry}' is not a valid IP address or CIDR network"
    return None


def parse_host_allowlist(entries) -> list:
    """Turn config entries into ip_network objects, skipping invalid ones."""
    networks = []
    for entry in entries or []:
        try:
            networks.append(ipaddress.ip_network(str(entry).strip(), strict=False))
        except ValueError:
            logger.warning("Ignoring invalid allowlist entry: %r", entry)
    return networks


def address_allowed(address: str, networks: list) -> bool:
    """True when *address* is covered by *networks*, or when the list is empty."""
    if not networks:
        return True
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    # An IPv4 client on a dual-stack socket shows up as ::ffff:a.b.c.d
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip.version == net.version and ip in net for net in networks)


# ─────────────────────────────────────────────────────────────────────────────
# Explaining "could not listen" errors
# ─────────────────────────────────────────────────────────────────────────────

_WSAEACCES = 10013       # forbidden: held by another account, or reserved
_WSAEADDRINUSE = 10048


def _windows_port_owner(port: int) -> str | None:
    """'name.exe (PID n)' of the process listening on TCP *port*, if found."""
    import subprocess
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True,
                             text=True, errors="replace", timeout=10,
                             creationflags=no_window).stdout
    except Exception:
        return None
    pid = None
    for line in out.splitlines():
        parts = line.split()
        if (len(parts) >= 5 and parts[3].upper() == "LISTENING"
                and parts[1].rsplit(":", 1)[-1] == str(port)):
            pid = parts[4]
            break
    if not pid:
        return None
    name = None
    try:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, errors="replace",
                             timeout=10, creationflags=no_window).stdout
        first = out.strip().splitlines()[0] if out.strip() else ""
        if first.startswith('"'):
            name = first.split('","')[0].strip('"')
    except Exception:
        pass
    return f"{name} (PID {pid})" if name else f"PID {pid}"


def _windows_port_reserved(port: int) -> bool:
    """True when Windows has reserved *port* (excluded port range, e.g. Hyper-V)."""
    import subprocess
    try:
        out = subprocess.run(
            ["netsh", "interface", "ipv4", "show", "excludedportrange", "protocol=tcp"],
            capture_output=True, text=True, errors="replace", timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except Exception:
        return False
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            if int(parts[0]) <= port <= int(parts[1]):
                return True
    return False


def explain_listen_error(port: int, exc: BaseException) -> str:
    """A readable reason why listening on *port* failed, with what to do.

    On Windows, error 10013 ("access forbidden") when opening a listener
    nearly always means that another program running under another user
    account already listens on the port (for example a copy of PACS Admin
    Tool started by hand next to the Windows service, or RSNA CTP), or that
    Windows has reserved the port.
    """
    code = getattr(exc, "winerror", None)
    if code not in (_WSAEACCES, _WSAEADDRINUSE):
        return str(exc)
    owner = _windows_port_owner(port)
    if owner:
        return (f"port {port} is already in use by {owner}. Stop that program "
                "(or the other PACS Admin Tool instance), or choose another port.")
    if code == _WSAEACCES and _windows_port_reserved(port):
        return (f"port {port} is reserved by Windows (see: netsh interface ipv4 "
                "show excludedportrange protocol=tcp). Choose another port.")
    if code == _WSAEACCES:
        return (f"Windows does not allow listening on port {port} ({exc}). "
                "Usually another program running under another user account "
                "uses the port, or security software blocks it.")
    return f"port {port} is already in use ({exc})."
