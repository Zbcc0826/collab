"""Keep loopback HTTP tests runnable when the sandbox denies TCP listeners."""

import http.client
import http.server
import socket
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch


@contextmanager
def socketpair_http(handler, port):
    address = ("127.0.0.1", port)

    def connect(connection):
        if (connection.host, connection.port) != address:
            raise AssertionError(f"Unexpected HTTP destination: {connection.host}:{connection.port}")
        connection.sock, peer = socket.socketpair()

        def serve():
            with peer:
                handler(peer, ("127.0.0.1", 1), SimpleNamespace(server_address=address))

        threading.Thread(target=serve, daemon=True).start()

    with patch.object(http.client.HTTPConnection, "connect", connect):
        yield port


@contextmanager
def loopback_http(handler):
    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    except PermissionError:
        with socketpair_http(handler, 18790) as port:
            yield port
    else:
        with server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield server.server_address[1]
            finally:
                server.shutdown()
                thread.join()
