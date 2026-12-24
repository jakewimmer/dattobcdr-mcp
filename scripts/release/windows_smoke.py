#!/usr/bin/env python3
# pattern: Imperative Shell
"""Verify a staged or downloaded Windows release ZIP by running its binary.

Loads the Windows archive and SHA256SUMS manifest from one directory,
validates the manifest and archive against the release contract, extracts
the single validated member into a fresh temporary directory, and runs that
explicitly selected executable through the release smoke checks:

  * `--version` prints exactly the packaged version with no Datto
    credentials in the environment,
  * `--help` exits successfully without Datto credentials,
  * a full stdio MCP session (initialize, initialized, tools/list) with
    synthetic credentials returns the exact tool inventory, emits JSON-RPC
    only on stdout, and shuts down cleanly at stdin EOF.

No check ever contacts Datto: credentials are synthetic and no tool is
invoked, so the server never has a request that would produce a call.

Usage:

    python scripts/release/windows_smoke.py --staging staging [--tag vX.Y.Z]
"""

from __future__ import annotations

import argparse
import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import zipfile
from pathlib import Path

from release_core import (
    BINARY_NAME,
    MANIFEST_NAME,
    WINDOWS_ARCHIVE_NAME,
    WINDOWS_BINARY_NAME,
    ReleaseContractError,
    expected_archive_names,
    parse_cargo_package_version,
    parse_checksum_manifest,
    sha256_hex,
    tag_version,
    validate_zip_archive,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

SYNTHETIC_USER = "release-smoke-user"
SYNTHETIC_PASS = "release-smoke-pass"
CREDENTIAL_VARIABLES = ("DATTO_BCDR_API_USERNAME", "DATTO_BCDR_API_PASSWORD")

# Bounded waits for the smoke session; module constants so tests can
# exercise timeout paths without long sleeps.
READ_TIMEOUT_SECONDS = 15
EOF_TIMEOUT_SECONDS = 30

# The exact MCP tool inventory the server must expose. This mirrors the
# stdio_subprocess.rs integration suite, which pins the same names at the
# source-tree boundary.
EXPECTED_TOOL_NAMES = (
    "get_asset",
    "get_asset_screenshot",
    "get_device",
    "list_activity_logs",
    "list_alerts",
    "list_assets",
    "list_devices",
    "list_vm_restores",
)


class SmokeError(RuntimeError):
    """Raised when a Windows artifact smoke check fails."""


def resolve_expected_version(tag: str | None, package_manifest: Path) -> str:
    """Return the packaged version from a tag or the checked-out Cargo.toml.

    The version always comes from the source tree when no tag is supplied,
    so a workflow_dispatch run on a branch resolves the release contract
    from the code under build instead of guessing from the ref name.

    Raises:
        SmokeError: when the tag is invalid or the manifest has no version.
    """
    if tag is not None:
        try:
            return tag_version(tag)
        except ReleaseContractError as error:
            raise SmokeError(str(error)) from error
    version = parse_cargo_package_version(package_manifest.read_text(encoding="utf-8"))
    if version is None:
        raise SmokeError(f"{package_manifest} declares no [package] version")
    return version


def load_and_verify_zip(staging_dir: Path, expected_version: str) -> bytes:
    """Validate the Windows ZIP and its manifest entry; return archive bytes.

    The staging directory must hold exactly the Windows ZIP and SHA256SUMS:
    nothing else is downloaded for this harness, and any extra file means
    the wrong artifacts were fetched.

    Raises:
        SmokeError: on any missing, extra, corrupt, or divergent artifact.
        ReleaseContractError: when the manifest or archive is malformed.
        OSError: when files cannot be read.
    """
    expected = {WINDOWS_ARCHIVE_NAME, MANIFEST_NAME}
    entries = list(staging_dir.iterdir())
    names = {entry.name for entry in entries}
    if names != expected or any(
        entry.is_symlink() or not entry.is_file() for entry in entries
    ):
        raise SmokeError(
            f"staging must contain exactly {sorted(expected)}, found {sorted(names)}"
        )
    payloads = {name: (staging_dir / name).read_bytes() for name in names}
    manifest = parse_checksum_manifest(
        payloads[MANIFEST_NAME].decode("ascii"),
        expected_archive_names(f"v{expected_version}"),
    )
    recorded = manifest[WINDOWS_ARCHIVE_NAME]
    actual = sha256_hex(payloads[WINDOWS_ARCHIVE_NAME])
    if actual != recorded:
        raise SmokeError(
            f"checksum mismatch for {WINDOWS_ARCHIVE_NAME!r}: "
            f"manifest {recorded}, actual {actual}"
        )
    problems = validate_zip_archive(payloads[WINDOWS_ARCHIVE_NAME])
    if problems:
        raise SmokeError("windows archive rejected: " + "; ".join(problems))
    return payloads[WINDOWS_ARCHIVE_NAME]


def extract_binary(zip_bytes: bytes, destination: Path) -> Path:
    """Extract the validated member to a fresh directory and return its path.

    On POSIX hosts the extracted file is marked executable so the same
    harness can drive synthetic stub binaries; on Windows no mode bit
    exists and the exe is directly runnable.
    """
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        payload = archive.read(WINDOWS_BINARY_NAME)
    exe_path = destination / WINDOWS_BINARY_NAME
    exe_path.write_bytes(payload)
    if os.name == "posix":
        exe_path.chmod(0o755)
    return exe_path


def credential_free_env() -> dict[str, str]:
    """The runner environment without any Datto credential variables."""
    env = dict(os.environ)
    for name in CREDENTIAL_VARIABLES:
        env.pop(name, None)
    return env


def synthetic_credential_env() -> dict[str, str]:
    """The runner environment plus explicit synthetic Datto credentials."""
    env = credential_free_env()
    env["DATTO_BCDR_API_USERNAME"] = SYNTHETIC_USER
    env["DATTO_BCDR_API_PASSWORD"] = SYNTHETIC_PASS
    return env


def run_no_credentials(exe_path: Path, argument: str) -> subprocess.CompletedProcess[str]:
    """Run one argument with credentials scrubbed and capture all streams."""
    return subprocess.run(
        [str(exe_path), argument],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=credential_free_env(),
        timeout=30,
    )


def assert_version_output(exe_path: Path, expected_version: str) -> None:
    """`--version` must print exactly the packaged version and exit 0.

    Raises:
        SmokeError: on a nonzero exit or any other version string.
    """
    completed = run_no_credentials(exe_path, "--version")
    if completed.returncode != 0:
        raise SmokeError(
            f"--version exited {completed.returncode}: {completed.stderr.strip()}"
        )
    expected = f"{BINARY_NAME} {expected_version}"
    if completed.stdout.strip() != expected:
        raise SmokeError(
            f"--version printed {completed.stdout.strip()!r}, expected {expected!r}"
        )


def assert_help_runs(exe_path: Path) -> None:
    """`--help` must exit successfully without Datto credentials.

    Raises:
        SmokeError: on a nonzero exit or empty output.
    """
    completed = run_no_credentials(exe_path, "--help")
    if completed.returncode != 0:
        raise SmokeError(
            f"--help exited {completed.returncode}: {completed.stderr.strip()}"
        )
    if not completed.stdout.strip():
        raise SmokeError("--help produced no output")


class StdioSession:
    """Line-delimited JSON-RPC session over the extracted binary's stdio.

    A reader thread pumps stdout (and stderr) into queues so bounded waits
    work on every platform; pipes cannot be selected on Windows.
    """

    def __init__(self, exe_path: Path) -> None:
        self.process = subprocess.Popen(
            [str(exe_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            env=synthetic_credential_env(),
        )
        self.stdout_lines: queue.Queue[str | None] = queue.Queue()
        self.stderr_text: list[str] = []
        self._readers = [
            threading.Thread(target=self._pump_stdout, daemon=True),
            threading.Thread(target=self._pump_stderr, daemon=True),
        ]
        for reader in self._readers:
            reader.start()

    def _pump_stdout(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self.stdout_lines.put(line)
        self.stdout_lines.put(None)

    def _pump_stderr(self) -> None:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            self.stderr_text.append(line)

    def send(self, frame: dict) -> None:
        """Write one JSON-RPC frame followed by a newline."""
        if self.process.stdin is None:
            raise SmokeError("stdin is closed; cannot send")
        self.process.stdin.write(json.dumps(frame) + "\n")
        self.process.stdin.flush()

    def read_frame(self, expected_id: int, timeout_seconds: float = READ_TIMEOUT_SECONDS) -> dict:
        """Read one bounded JSON-RPC response with the expected id.

        Raises:
            SmokeError: on timeout, early EOF, non-JSON output, or a
                mismatched frame.
        """
        try:
            line = self.stdout_lines.get(timeout=timeout_seconds)
        except queue.Empty:
            raise SmokeError(
                f"timed out after {timeout_seconds}s waiting for response {expected_id}"
            ) from None
        if line is None:
            raise SmokeError(f"server closed stdout before response {expected_id}")
        try:
            frame = json.loads(line)
        except json.JSONDecodeError as error:
            raise SmokeError(f"stdout line is not JSON: {line!r}: {error}") from error
        if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
            raise SmokeError(f"stdout line is not JSON-RPC: {line!r}")
        if frame.get("id") != expected_id:
            raise SmokeError(
                f"response id {frame.get('id')!r}, expected {expected_id}: {line!r}"
            )
        return frame

    def close_stdin_and_wait(self, timeout_seconds: float = EOF_TIMEOUT_SECONDS) -> None:
        """Close stdin and require a clean successful exit within the bound.

        Raises:
            SmokeError: on a timeout or nonzero exit.
        """
        if self.process.stdin is not None:
            self.process.stdin.close()
        try:
            code = self.process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            self.process.kill()
            raise SmokeError(
                f"server did not exit within {timeout_seconds}s of stdin EOF"
            ) from None
        if code != 0:
            raise SmokeError(f"server exited {code} after clean stdin EOF")

    def assert_stderr_is_credential_free(self) -> None:
        """Require that the synthetic credential values never reached stderr."""
        stderr = "".join(self.stderr_text)
        if SYNTHETIC_USER in stderr or SYNTHETIC_PASS in stderr:
            raise SmokeError("synthetic credential values leaked to stderr")

    def finish(self) -> None:
        """Stop the process, join readers, and close every process pipe."""
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=10)
        for reader in self._readers:
            reader.join()
        for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
            if pipe is not None and not pipe.closed:
                pipe.close()

    def assert_remaining_stdout_is_json_rpc(self) -> None:
        """Require every stdout line after the expected response to be JSON-RPC."""
        while True:
            line = self.stdout_lines.get_nowait()
            if line is None:
                return
            if not line.strip():
                continue
            try:
                frame = json.loads(line)
            except json.JSONDecodeError as error:
                raise SmokeError(f"stdout line is not JSON: {line!r}: {error}") from error
            if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
                raise SmokeError(f"stdout line is not JSON-RPC: {line!r}")


def assert_stdio_inventory(exe_path: Path, expected_version: str) -> list[str]:
    """Run initialize/initialized/tools/list and verify the exact inventory.

    Every stdout line must be JSON-RPC, the tools/list response must name
    exactly the pinned inventory, credentials must never reach stderr, and
    stdin EOF must shut the server down cleanly.

    Raises:
        SmokeError: on any protocol, inventory, stdout, or EOF failure.
    """
    session = StdioSession(exe_path)
    try:
        session.send(
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {
                        "name": "release-smoke",
                        "version": expected_version,
                    },
                },
            }
        )
        initialize = session.read_frame(0)
        result = initialize.get("result")
        if (
            not isinstance(result, dict)
            or result.get("serverInfo", {}).get("name") != BINARY_NAME
        ):
            raise SmokeError(
                f"initialize result is not from {BINARY_NAME}: {initialize}"
            )
        session.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        session.send({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = session.read_frame(1)
        tools_result = tools.get("result")
        if not isinstance(tools_result, dict) or not isinstance(
            tools_result.get("tools"), list
        ):
            raise SmokeError(f"tools/list response has no tools array: {tools}")
        names = sorted(
            tool.get("name") for tool in tools_result["tools"]
        )
        if names != sorted(EXPECTED_TOOL_NAMES):
            raise SmokeError(
                f"tools/list returned {names}, expected {sorted(EXPECTED_TOOL_NAMES)}"
            )
        session.close_stdin_and_wait()
        session.finish()
        session.assert_remaining_stdout_is_json_rpc()
    finally:
        session.finish()
    session.assert_stderr_is_credential_free()
    return names


def main() -> int:
    """Verify the staged Windows ZIP end to end by running its binary."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--staging",
        required=True,
        type=Path,
        help="directory holding the Windows ZIP and SHA256SUMS",
    )
    parser.add_argument(
        "--tag",
        default=None,
        help="release tag (vX.Y.Z); defaults to the version in the checked-out Cargo.toml",
    )
    parser.add_argument(
        "--package-manifest",
        type=Path,
        default=REPO_ROOT / "Cargo.toml",
        help="Cargo.toml used to derive the version when --tag is absent",
    )
    args = parser.parse_args()

    try:
        expected_version = resolve_expected_version(args.tag, args.package_manifest)
        zip_bytes = load_and_verify_zip(args.staging, expected_version)
        print(f"windows archive verified: sha256 {sha256_hex(zip_bytes)}")
        with tempfile.TemporaryDirectory(prefix="windows-smoke-") as extraction:
            exe_path = extract_binary(zip_bytes, Path(extraction))
            print(f"extracted {WINDOWS_BINARY_NAME} to {exe_path}")
            assert_version_output(exe_path, expected_version)
            assert_help_runs(exe_path)
            names = assert_stdio_inventory(exe_path, expected_version)
        print(
            f"windows smoke passed: version {expected_version}, "
            f"{len(names)} tools, clean EOF, exit 0"
        )
        return 0
    except (SmokeError, ReleaseContractError, OSError, subprocess.SubprocessError) as error:
        print(f"windows smoke failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
