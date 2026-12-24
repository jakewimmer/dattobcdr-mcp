"""Exercise the release HTTP transport against local HTTP servers."""

from __future__ import annotations

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import _support  # noqa: F401
from github_transport import GitHubApiError, GitHubTransport  # noqa: E402


class LocalServer:
    """Serve configured routes on a random loopback port and record requests."""

    def __init__(self, label: str, routes: dict[str, tuple[int, dict[str, str], bytes]]):
        self.label = label
        self.routes = routes
        self.received: list[tuple[str, str, str | None]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(handler_self) -> None:
                self.received.append(
                    (self.label, handler_self.path, handler_self.headers.get("Authorization"))
                )
                status, headers, body = self.routes[handler_self.path]
                handler_self.send_response(status)
                for name, value in headers.items():
                    handler_self.send_header(name, value)
                handler_self.send_header("Content-Length", str(len(body)))
                handler_self.end_headers()
                handler_self.wfile.write(body)

            def log_message(handler_self, format: str, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address
        return f"http://{host}:{port}"

    def __enter__(self) -> LocalServer:
        self.thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class GitHubTransportLocalHttpTests(unittest.TestCase):
    def test_redirect_sends_token_only_to_first_server(self):
        body = b"asset payload"
        with LocalServer("B", {"/asset": (200, {}, body)}) as server_b:
            with LocalServer(
                "A", {"/redirect": (302, {"Location": f"{server_b.base_url}/asset"}, b"")}
            ) as server_a:
                transport = GitHubTransport("local-test-token")

                self.assertEqual(transport.download(f"{server_a.base_url}/redirect"), body)

        self.assertEqual(server_a.received[0][2], "Bearer local-test-token")
        self.assertEqual(server_b.received[0][2], None)

    def test_redirect_chain_over_transport_cap_fails(self):
        routes = {
            f"/redirect/{index}": (
                302,
                {"Location": f"/redirect/{index + 1}"},
                b"",
            )
            for index in range(6)
        }
        with LocalServer("chain", routes) as server:
            with self.assertRaises(GitHubApiError):
                GitHubTransport(None).download(f"{server.base_url}/redirect/0")

    def test_redirect_without_location_fails(self):
        with LocalServer("missing-location", {"/redirect": (302, {}, b"")}) as server:
            with self.assertRaises(GitHubApiError):
                GitHubTransport(None).download(f"{server.base_url}/redirect")

    def test_download_rejects_body_over_size_cap(self):
        with LocalServer("oversized", {"/asset": (200, {}, b"four")}) as server:
            with self.assertRaises(GitHubApiError):
                GitHubTransport(None).download(f"{server.base_url}/asset", max_bytes=3)


if __name__ == "__main__":
    unittest.main()
