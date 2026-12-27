"""
HL7 v2 messaging over MLLP (Minimal Lower Layer Protocol).
Supports sending and receiving HL7 messages.
"""

import socket
import threading
import time
import logging
from collections import deque
from datetime import datetime
from typing import Callable, Optional

from config.network import address_allowed, parse_host_allowlist

logger = logging.getLogger(__name__)

# MLLP framing characters
MLLP_START = b'\x0b'
MLLP_END   = b'\x1c\x0d'

# Limits, so one sender cannot exhaust the memory or threads of the program.
MAX_MESSAGE_BYTES   = 20 * 1024 * 1024   # large enough for an embedded PDF
MAX_CONNECTIONS     = 50                 # handled at the same time
IDLE_TIMEOUT        = 30                 # seconds without any data
MESSAGE_TIMEOUT     = 120                # seconds for one whole message
KEEP_CHARS          = 256 * 1024         # of a message, in the history

HL7_AVAILABLE = True
try:
    import hl7 as hl7lib
except ImportError:
    HL7_AVAILABLE = False


def check_available():
    if not HL7_AVAILABLE:
        raise RuntimeError("hl7 library not installed.\nRun: pip install hl7")


def wrap_mllp(message: str) -> bytes:
    """Wrap HL7 message in MLLP framing."""
    return MLLP_START + message.encode("latin-1") + MLLP_END


def unwrap_mllp(data: bytes) -> str:
    """Remove MLLP framing and return the HL7 message string."""
    if data.startswith(MLLP_START):
        data = data[1:]
    if data.endswith(MLLP_END):
        data = data[:-2]
    return data.decode("latin-1", errors="replace")


class MessageTooLarge(ValueError):
    pass


def receive_mllp(sock: socket.socket, max_bytes: int | None = None,
                 deadline: float | None = None) -> bytes:
    """Read until the end-of-message marker or until the other side closes.

    Raises MessageTooLarge above *max_bytes* and TimeoutError when nothing
    arrives within the socket's timeout or *deadline* (time.monotonic()) has
    passed.
    """
    max_bytes = MAX_MESSAGE_BYTES if max_bytes is None else max_bytes
    data = bytearray()
    while True:
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError("the message took too long to arrive")
        chunk = sock.recv(65536)
        if not chunk:
            break
        # The marker may be split over two chunks.
        start = max(0, len(data) - len(MLLP_END) + 1)
        data += chunk
        if data.find(MLLP_END, start) >= 0:
            break
        if len(data) > max_bytes:
            raise MessageTooLarge(f"the message is larger than {max_bytes // (1024 * 1024)} MB")
    return bytes(data)


def shorten(message: str) -> str:
    """*message* as kept in the history: very long ones are cut off."""
    if len(message) <= KEEP_CHARS:
        return message
    return message[:KEEP_CHARS] + f"… ({len(message) - KEEP_CHARS} more characters not kept)"


def format_raw_bytes(data: bytes, label: str = "") -> str:
    """
    Format a raw byte buffer for debug display.

    Printable ASCII characters are shown as-is. Everything else —
    including the MLLP framing bytes (0x0B, 0x1C, 0x0D) and any other
    control/non-ASCII bytes — is shown as <0xNN> so nothing is invisible.

    Example output:
      TX (47 bytes):
      <0x0B>MSH|^~\\&|SEND|FAC|REC|FAC|...<CR><0x1C><0x0D>

    Carriage returns (0x0D = \\r) inside the HL7 message are shown as <CR>
    so segment boundaries are visible without breaking the log line.
    """
    total, data = len(data), data[:KEEP_CHARS]
    parts = []
    for byte in data:
        if byte == 0x0D:
            parts.append("<CR>")          # HL7 segment separator — show explicitly
        elif byte == 0x0B:
            parts.append("<0x0B>")        # MLLP start-of-block
        elif byte == 0x1C:
            parts.append("<0x1C>")        # MLLP end-of-block
        elif 0x20 <= byte <= 0x7E:
            parts.append(chr(byte))       # printable ASCII — show as-is
        else:
            parts.append(f"<0x{byte:02X}>")  # everything else as hex
    prefix = f"{label} ({total} bytes):\n  " if label else ""
    suffix = f"… ({total - len(data)} more bytes)" if total > len(data) else ""
    return prefix + "".join(parts) + suffix


def send_hl7(host: str, port: int, message: str,
             timeout: int = 10,
             debug_callback: Optional[Callable] = None) -> tuple[bool, str]:
    """
    Send an HL7 message via MLLP and return the ACK.

    debug_callback: if provided, called with a formatted string showing
                    the raw bytes sent and received (including MLLP framing).
    Returns (success, ack_message_or_error)
    """
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            raw_out = wrap_mllp(message)

            # Log what we're about to send before actually sending
            if debug_callback:
                debug_callback(format_raw_bytes(raw_out, "TX"))

            sock.sendall(raw_out)

            # Read response
            response = receive_mllp(sock, deadline=time.monotonic() + max(timeout, 60))

            # Log what we received
            if debug_callback:
                debug_callback(format_raw_bytes(response, "RX"))

            ack = unwrap_mllp(response)
            return True, ack
    except socket.timeout:
        return False, f"Connection timed out after {timeout}s"
    except ConnectionRefusedError:
        return False, f"Connection refused to {host}:{port}"
    except Exception as e:
        return False, str(e)


def parse_hl7(message: str) -> dict:
    """Parse HL7 message into a dict of segment -> fields."""
    result = {}
    for line in message.strip().split("\r"):
        if not line:
            continue
        parts = line.split("|")
        seg = parts[0]
        result[seg] = parts
    return result


def format_hl7_display(message: str) -> str:
    """Format HL7 message for display with segment labels."""
    lines = []
    for seg in message.strip().split("\r"):
        if seg:
            lines.append(seg)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# HL7 MLLP Listener
# ---------------------------------------------------------------------------

# ACK codes the listener can be configured to return (MSA-1).
# AA = Application Accept, AE = Application Error, AR = Application Reject.
ACK_CODES = ("AA", "AE", "AR")

_ACK_TEXT = {
    "AA": "Message received successfully",
    "AE": "Application error (configured test response)",
    "AR": "Application reject (configured test response)",
}


class HL7Listener:
    """Simple MLLP TCP server to receive HL7 messages.

    ack_code: MSA-1 value returned for every message — "AA" (default),
              or "AE"/"AR" so senders' negative-ACK handling can be tested.
    """

    def __init__(self, port: int, callback: Optional[Callable] = None,
                 debug_callback: Optional[Callable] = None,
                 ack_code: str = "AA",
                 allowed_hosts: Optional[list] = None,
                 reject_callback: Optional[Callable] = None):
        self.port = port
        self.callback = callback
        # Empty = accept every sender. reject_callback(host) is told about
        # connections that were dropped because the sender is not allowed.
        self.allowed_networks = parse_host_allowlist(allowed_hosts)
        self.reject_callback = reject_callback
        # debug_callback receives formatted raw-byte strings when enabled
        self.debug_callback = debug_callback
        self.ack_code = ack_code if ack_code in ACK_CODES else "AA"
        self._sock = None
        self._thread = None
        self.running = False
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        # Bounded so a long-running listener cannot grow memory without limit
        self.received_messages = deque(maxlen=500)

    def _handle_client(self, conn, addr):
        try:
            conn.settimeout(IDLE_TIMEOUT)
            data = receive_mllp(conn, deadline=time.monotonic() + MESSAGE_TIMEOUT)
            if data:
                # Log raw received bytes if debug is on
                if self.debug_callback:
                    self.debug_callback(format_raw_bytes(data, f"RX from {addr[0]}:{addr[1]}"))

                msg = unwrap_mllp(data)
                self.received_messages.append({
                    "timestamp": datetime.now().isoformat(),
                    "from": str(addr),
                    "message": shorten(msg)
                })
                if self.callback:
                    self.callback(msg, addr)

                # Build and send ACK
                ack = self._build_ack(msg)
                raw_ack = wrap_mllp(ack)

                # Log raw ACK bytes if debug is on
                if self.debug_callback:
                    self.debug_callback(format_raw_bytes(raw_ack, f"TX ACK to {addr[0]}:{addr[1]}"))

                conn.sendall(raw_ack)
        except (MessageTooLarge, TimeoutError) as e:
            logger.warning("HL7 connection from %s closed: %s", addr[0], e)
        except Exception as e:
            logger.error(f"HL7 client error: {e}")
        finally:
            conn.close()
            self._slots.release()

    def _build_ack(self, message: str) -> str:
        """Build an ACK, swapping sender/receiver from the incoming MSH.

        The MSA-1 code comes from self.ack_code (AA/AE/AR) and the MSH-12
        version is echoed from the incoming message rather than hardcoded.
        """
        now = datetime.now().strftime("%Y%m%d%H%M%S")
        lines = message.strip().split("\r")
        ctrl_id = "UNKNOWN"
        version = "2.3"
        # Default to the incoming message's receiving fields (i.e. us)
        send_app = ""
        send_fac = ""
        recv_app = ""
        recv_fac = ""
        for line in lines:
            if line.startswith("MSH"):
                parts = line.split("|")
                ctrl_id = parts[9] if len(parts) > 9 else "UNKNOWN"
                # Swap: our ACK's sender = incoming receiver, and vice-versa
                recv_app = parts[2] if len(parts) > 2 else ""
                recv_fac = parts[3] if len(parts) > 3 else ""
                send_app = parts[4] if len(parts) > 4 else ""
                send_fac = parts[5] if len(parts) > 5 else ""
                if len(parts) > 11 and parts[11].strip():
                    version = parts[11].strip()
                break
        code = self.ack_code if self.ack_code in ACK_CODES else "AA"
        return (
            f"MSH|^~\\&|{send_app}|{send_fac}|{recv_app}|{recv_fac}|{now}||ACK|{now}|P|{version}\r"
            f"MSA|{code}|{ctrl_id}|{_ACK_TEXT[code]}\r"
        )

    def _run(self):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("", self.port))
        self._sock.listen(5)
        self._sock.settimeout(1.0)
        self.running = True
        while self.running:
            try:
                conn, addr = self._sock.accept()
                if not address_allowed(addr[0], self.allowed_networks):
                    logger.warning("HL7 listener rejected connection from %s", addr[0])
                    # Report before closing, so the rejection is recorded by
                    # the time the sender sees the connection drop.
                    if self.reject_callback:
                        try:
                            self.reject_callback(addr[0])
                        except Exception:
                            logger.exception("HL7 reject callback failed")
                    conn.close()
                    continue
                if not self._slots.acquire(blocking=False):
                    logger.warning("HL7 listener refused %s: %d connections are open already",
                                   addr[0], MAX_CONNECTIONS)
                    conn.close()
                    continue
                t = threading.Thread(target=self._handle_client,
                                     args=(conn, addr), daemon=True)
                t.start()
            except socket.timeout:
                continue
            except Exception:
                break
        self._sock.close()

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        logger.info(f"HL7 listener started on port {self.port}")

    def stop(self):
        self.running = False
        if self._thread:
            self._thread.join(timeout=3)
        logger.info("HL7 listener stopped")


def send_mllp(host: str, port: int, message: str,
              debug_callback: Optional[Callable] = None):
    """
    Send an HL7 message via MLLP.
    debug_callback: if provided, receives formatted raw-byte strings for TX and RX.
    """
    try:
        ok, response = send_hl7(host, port, message, debug_callback=debug_callback)
        return ok, response
    except Exception as e:
        return False, str(e)
