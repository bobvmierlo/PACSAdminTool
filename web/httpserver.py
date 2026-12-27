"""Limits for the built-in web server (Werkzeug).

Werkzeug's server has no time-outs or connection limit of its own. It is kept
because the program needs WebSockets, threads and Windows support in one
process; these limits stop a single client from occupying it. For larger
networks put a reverse proxy in front of it (see the README).
"""

import logging
import ssl
import threading
from collections import Counter

from werkzeug.serving import WSGIRequestHandler

logger = logging.getLogger(__name__)

IDLE_TIMEOUT            = 60    # seconds a client may stay silent
MAX_CONNECTIONS         = 400
MAX_CONNECTIONS_PER_IP  = 100   # each open page uses one or a few


class _Connections:
    """Counts the open connections, in total and per address."""

    def __init__(self, total: int, per_ip: int | None):
        self.total, self.per_ip = total, per_ip
        self._open: Counter = Counter()
        self._lock = threading.Lock()

    def enter(self, ip: str) -> bool:
        with self._lock:
            if self._open.total() >= self.total or \
                    (self.per_ip and self._open[ip] >= self.per_ip):
                return False
            self._open[ip] += 1
            return True

    def leave(self, ip: str) -> None:
        with self._lock:
            self._open[ip] -= 1
            if self._open[ip] <= 0:
                del self._open[ip]


def request_handler(behind_proxy: bool = False,
                    max_connections: int = MAX_CONNECTIONS,
                    per_ip: int = MAX_CONNECTIONS_PER_IP,
                    idle_timeout: float = IDLE_TIMEOUT) -> type[WSGIRequestHandler]:
    """The request handler class to pass to ``app.run(request_handler=…)``."""
    # Behind a proxy every connection comes from the proxy's address.
    connections = _Connections(max_connections, None if behind_proxy else per_ip)

    class LimitedRequestHandler(WSGIRequestHandler):
        timeout = idle_timeout              # applied to the socket by setup()

        def __init__(self, request, client_address, server):
            ip = client_address[0]
            if not connections.enter(ip):
                logger.warning("Too many open connections; refused one from %s", ip)
                return                      # the server closes the socket
            try:
                super().__init__(request, client_address, server)
            except (TimeoutError, ssl.SSLError, ConnectionError) as exc:
                logger.debug("Connection from %s ended: %s", ip, exc)
            finally:
                connections.leave(ip)

        def version_string(self) -> str:
            return "PACS-Admin-Tool"        # do not advertise the versions in use

    return LimitedRequestHandler


class _LazyHandshakeContext(ssl.SSLContext):
    """Does the TLS handshake in the connection's own thread.

    By default it happens while accepting the connection, so one client that
    connects and stays silent would keep everybody else out.
    """

    def wrap_socket(self, sock, *args, **kwargs):
        kwargs["do_handshake_on_connect"] = False
        return super().wrap_socket(sock, *args, **kwargs)


def tls_context(cert_file: str, key_file: str) -> ssl.SSLContext:
    context = _LazyHandshakeContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert_file, key_file)
    return context
