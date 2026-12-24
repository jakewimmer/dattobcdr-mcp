# pattern: Imperative Shell
"""GitHub REST access shared by the release scripts.

Every network call is bounded by a timeout and every download by a size
cap. Redirects are followed manually so the API authorization token is
never forwarded to a redirect target: only the first request to the API
host carries credentials.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping

from release_core import DOWNLOAD_LIMIT_BYTES

API_BASE = "https://api.github.com"
_REQUEST_TIMEOUT_SECONDS = 30
_DOWNLOAD_TIMEOUT_SECONDS = 120
_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class GitHubApiError(RuntimeError):
    """Raised when a GitHub API request or download fails."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Redirect handler that turns 3xx responses into HTTPErrors."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class GitHubTransport:
    """Minimal GitHub REST client with bounded requests and downloads."""

    def __init__(self, token: str | None, api_base: str = API_BASE):
        """Store the token (may be None for anonymous access) and API base."""
        self.token = token
        self.api_base = api_base.rstrip("/")

    @classmethod
    def from_environment(cls) -> "GitHubTransport":
        """Build a transport using the GITHUB_TOKEN environment variable."""
        return cls(token=os.environ.get("GITHUB_TOKEN"))

    def request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: object | None = None,
    ) -> tuple[int, object | None]:
        """Send one API request and return (status, parsed JSON or None).

        Args:
            method: HTTP verb.
            path: absolute URL or an API path beginning with "/".
            json_body: optional JSON-serializable request body.

        Returns:
            The final HTTP status and the parsed JSON body (None when empty).
            Error statuses are returned, not raised, so callers decide how
            to react.

        Raises:
            GitHubApiError: on transport failure, a redirect attempt, or an
                unparseable body.
        """
        url = path if path.startswith("http") else f"{self.api_base}{path}"
        data = None
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        status, body, _headers = self._send(request)
        if not body:
            return status, None
        try:
            return status, json.loads(body)
        except json.JSONDecodeError as error:
            raise GitHubApiError(f"{method} {path} returned unparseable JSON") from error

    def request_bytes(
        self,
        method: str,
        url: str,
        *,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> tuple[int, object | None]:
        """Send a raw-byte request (release asset uploads) to an absolute URL.

        Args:
            method: HTTP verb (POST for uploads).
            url: absolute upload URL from a release object.
            data: raw bytes to send as the request body.
            content_type: content type for the body.

        Returns:
            The HTTP status and parsed JSON body (None when empty).

        Raises:
            GitHubApiError: on transport failure or an unparseable body.
        """
        headers = {
            "Accept": "application/vnd.github+json",
            "Content-Type": content_type,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        status, body, _headers = self._send(request)
        if not body:
            return status, None
        try:
            return status, json.loads(body)
        except json.JSONDecodeError as error:
            raise GitHubApiError(f"{method} {url} returned unparseable JSON") from error

    def download(self, url: str, max_bytes: int = DOWNLOAD_LIMIT_BYTES) -> bytes:
        """Download an asset, following redirects without credentials.

        Args:
            url: asset URL (API asset endpoint or final download URL).
            max_bytes: hard cap on the downloaded size.

        Returns:
            The asset bytes.

        Raises:
            GitHubApiError: on transport failure, too many redirects, a
                missing redirect target, an HTTP error status, or exceeding
                the size cap.
        """
        current_url = url
        for hop in range(_MAX_REDIRECTS + 1):
            if hop == _MAX_REDIRECTS:
                raise GitHubApiError(f"download from {url} exceeded redirect limit")
            # Only the first request (the API host) carries authorization;
            # redirect targets never receive the token.
            headers = {"Accept": "application/octet-stream"}
            if hop == 0 and self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            request = urllib.request.Request(current_url, headers=headers, method="GET")
            status, body, response_headers = self._send(
                request, timeout=_DOWNLOAD_TIMEOUT_SECONDS
            )
            if status in _REDIRECT_STATUSES:
                location = response_headers.get("Location")
                if not location:
                    raise GitHubApiError(
                        f"download from {url} redirected without a Location header"
                    )
                current_url = urllib.parse.urljoin(current_url, location)
                continue
            if status >= 400:
                raise GitHubApiError(f"download from {url} failed with HTTP {status}")
            if len(body) > max_bytes:
                raise GitHubApiError(
                    f"download from {url} exceeds the {max_bytes}-byte cap"
                )
            return body
        raise GitHubApiError(f"download from {url} exceeded redirect limit")  # pragma: no cover

    def _send(
        self, request: urllib.request.Request, timeout: int = _REQUEST_TIMEOUT_SECONDS
    ) -> tuple[int, bytes, Mapping[str, str]]:
        """Execute one request; return (status, body, response headers).

        HTTP error statuses are returned rather than raised so callers can
        inspect the error body.
        """
        try:
            with _OPENER.open(request, timeout=timeout) as response:
                return (
                    response.status,
                    response.read(DOWNLOAD_LIMIT_BYTES + 1),
                    response.headers,
                )
        except urllib.error.HTTPError as error:
            body = error.read(DOWNLOAD_LIMIT_BYTES + 1)
            headers = error.headers
            error.close()  # avoid ResourceWarning on the implicit cleanup path
            return error.code, body, headers
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise GitHubApiError(
                f"{request.method} {request.full_url} failed: {error}"
            ) from error
