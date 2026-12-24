"""Shared test doubles and fixtures for the release script suites."""

from __future__ import annotations

import _support  # noqa: F401

from release_core import (  # noqa: E402
    ARCHIVE_NAMES,
    MANIFEST_NAME,
    WINDOWS_ARCHIVE_NAME,
    build_archive_bytes,
    build_zip_archive_bytes,
    expected_asset_names,
    sha256_hex,
)

FAKE_BINARY = b"\x7fELF-fake-dattobcdr-mcp-binary-payload"
FAKE_WINDOWS_BINARY = b"MZ-fake-dattobcdr-mcp-windows-binary-payload"


class FakeTransport:
    """Scriptable stand-in for github_transport.GitHubTransport.

    Handlers map "METHOD path" (or an absolute URL for raw requests) to
    either a (status, payload) tuple or a callable receiving the request
    body. Unhandled calls raise AssertionError so tests fail loudly on any
    unexpected network activity.
    """

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.json_handlers: dict[tuple[str, str], object] = {}
        self.bytes_handlers: dict[tuple[str, str], object] = {}
        self.downloads: dict[str, bytes] = {}

    def on_json(self, method: str, path: str, responder: object) -> None:
        self.json_handlers[(method, path)] = responder

    def on_bytes(self, method: str, url: str, responder: object) -> None:
        self.bytes_handlers[(method, url)] = responder

    def on_download(self, url: str, payload: bytes) -> None:
        self.downloads[url] = payload

    def request_json(
        self, method: str, path: str, *, json_body: object | None = None
    ) -> tuple[int, object | None]:
        self.calls.append(("json", method, path, json_body))
        responder = self.json_handlers.get((method, path))
        if responder is None:
            raise AssertionError(f"unexpected request: {method} {path}")
        if callable(responder):
            return responder(json_body)
        return responder

    def request_bytes(
        self,
        method: str,
        url: str,
        *,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> tuple[int, object | None]:
        self.calls.append(("bytes", method, url, len(data)))
        responder = self.bytes_handlers.get((method, url))
        if responder is None:
            raise AssertionError(f"unexpected request: {method} {url}")
        if callable(responder):
            return responder(data)
        return responder

    def download(self, url: str, max_bytes: int | None = None) -> bytes:
        self.calls.append(("download", url))
        if url not in self.downloads:
            raise AssertionError(f"unexpected download: {url}")
        return self.downloads[url]

    def methods(self) -> set[str]:
        """Return the HTTP verbs used so far (download reads report GET)."""
        return {call[1] for call in self.calls}


def staged_assets(
    binary_payload: bytes = FAKE_BINARY,
    tag: str = "v0.1.0",
    windows_payload: bytes = FAKE_WINDOWS_BINARY,
) -> dict[str, bytes]:
    """Build a valid staged-asset set for a tag's contract.

    v0.1.0 stages the four Unix archives plus a matching manifest; v0.1.1
    and later also stage the Windows ZIP built from the Windows payload.
    """
    payloads = {name: build_archive_bytes(binary_payload) for name in ARCHIVE_NAMES}
    if WINDOWS_ARCHIVE_NAME in expected_asset_names(tag):
        payloads[WINDOWS_ARCHIVE_NAME] = build_zip_archive_bytes(windows_payload)
    payloads[MANIFEST_NAME] = manifest_bytes(payloads)
    return payloads


def manifest_bytes(payloads: dict[str, bytes]) -> bytes:
    """Render the SHA256SUMS text covering exactly the given archive names."""
    archive_names = sorted(name for name in payloads if name != MANIFEST_NAME)
    lines = [f"{sha256_hex(payloads[name])}  {name}" for name in archive_names]
    return ("\n".join(lines) + "\n").encode("ascii")
