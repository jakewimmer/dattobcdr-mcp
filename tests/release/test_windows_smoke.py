"""Windows smoke harness tests: staged validation and protocol failures.

The harness's native Windows execution is proven by the hosted release
jobs; these tests exercise its validation and protocol assertion logic
with bounded synthetic subprocess fixtures (a stub executable inside a
valid ZIP), so a wrong version, bad stdout, a wrong tool inventory, a
nonzero exit, or a hanging EOF all fail the harness.
"""

from __future__ import annotations

import gc
import io
import os
import sys
import tempfile
import warnings
import textwrap
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import _support  # noqa: F401
import fakes  # noqa: E402

import windows_smoke  # noqa: E402
from release_core import (  # noqa: E402
    ARCHIVE_NAMES,
    MANIFEST_NAME,
    WINDOWS_ARCHIVE_NAME,
    WINDOWS_BINARY_NAME,
    build_zip_archive_bytes,
    sha256_hex,
)

RUNNING_ON_POSIX = os.name == "posix"

STUB_TEMPLATE = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json
    import sys
    import time

    VERSION = {version!r}
    TOOLS = {tools!r}
    PROTOCOL_NOISE = {protocol_noise!r}
    TRAILING_NOISE = {trailing_noise!r}
    EXIT_CODE = {exit_code!r}
    HANG_ON_EOF = {hang_on_eof!r}

    def emit(frame):
        sys.stdout.write(json.dumps(frame) + "\\n")
        sys.stdout.flush()

    for argument in sys.argv[1:]:
        if argument == "--version":
            sys.stdout.write(VERSION + "\\n")
            sys.stdout.flush()
            sys.exit(EXIT_CODE)
        if argument == "--help":
            sys.stdout.write("usage: dattobcdr-mcp stub\\n")
            sys.stdout.flush()
            sys.exit(EXIT_CODE)

    if PROTOCOL_NOISE:
        sys.stdout.write(PROTOCOL_NOISE + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        frame = json.loads(line)
        if frame.get("method") == "initialize":
            emit({{"jsonrpc": "2.0", "id": frame["id"],
                   "result": {{"serverInfo": {{"name": "dattobcdr-mcp"}}}}}})
        elif frame.get("method") == "tools/list":
            emit({{"jsonrpc": "2.0", "id": frame["id"],
                   "result": {{"tools": [{{"name": name}} for name in TOOLS]}}}})
    if TRAILING_NOISE:
        sys.stdout.write(TRAILING_NOISE + "\\n")
        sys.stdout.flush()
    if HANG_ON_EOF:
        time.sleep(120)
    sys.exit(EXIT_CODE)
    """
)


def stub_script(
    version: str = "dattobcdr-mcp 0.1.1",
    tools: tuple[str, ...] = windows_smoke.EXPECTED_TOOL_NAMES,
    protocol_noise: str = "",
    exit_code: int = 0,
    hang_on_eof: bool = False,
    trailing_noise: str = "",
) -> bytes:
    """Render the synthetic server stub used in place of a real Windows exe."""
    return STUB_TEMPLATE.format(
        version=version,
        tools=tuple(tools),
        protocol_noise=protocol_noise,
        exit_code=exit_code,
        hang_on_eof=hang_on_eof,
        trailing_noise=trailing_noise,
    ).encode("utf-8")


def full_manifest(zip_bytes: bytes) -> bytes:
    """Render a contract-complete manifest whose ZIP entry is the given bytes."""
    payloads = {name: fakes.build_archive_bytes(b"unix") for name in ARCHIVE_NAMES}
    payloads[WINDOWS_ARCHIVE_NAME] = zip_bytes
    return fakes.manifest_bytes(payloads)


class WindowsSmokeHarnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.staging = Path(self.tmp.name) / "staging"

    def write_staging(self, zip_bytes: bytes, manifest: bytes | None = None) -> None:
        self.staging.mkdir(parents=True, exist_ok=True)
        (self.staging / WINDOWS_ARCHIVE_NAME).write_bytes(zip_bytes)
        (self.staging / MANIFEST_NAME).write_bytes(
            manifest if manifest is not None else full_manifest(zip_bytes)
        )

    def stub_zip(self, **stub_kwargs) -> bytes:
        return build_zip_archive_bytes(stub_script(**stub_kwargs))

    def run_smoke(self, *extra_args: str) -> int:
        argv = ["windows_smoke.py", "--staging", str(self.staging), *extra_args]
        with mock.patch.object(sys, "argv", argv):
            return windows_smoke.main()

    @unittest.skipUnless(RUNNING_ON_POSIX, "stub fixtures need POSIX exec bits")
    def test_happy_path_passes(self):
        self.write_staging(self.stub_zip())
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 0)

    @unittest.skipUnless(RUNNING_ON_POSIX, "stub fixtures need POSIX exec bits")
    def test_wrong_version_fails(self):
        self.write_staging(self.stub_zip(version="dattobcdr-mcp 0.1.0"))
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)

    @unittest.skipUnless(RUNNING_ON_POSIX, "stub fixtures need POSIX exec bits")
    def test_nonzero_exit_fails(self):
        self.write_staging(self.stub_zip(exit_code=3))
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)

    @unittest.skipUnless(RUNNING_ON_POSIX, "stub fixtures need POSIX exec bits")
    def test_wrong_tool_inventory_fails(self):
        reduced = windows_smoke.EXPECTED_TOOL_NAMES[:-1]
        self.write_staging(self.stub_zip(tools=reduced))
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)

    @unittest.skipUnless(RUNNING_ON_POSIX, "stub fixtures need POSIX exec bits")
    def test_non_json_stdout_fails(self):
        self.write_staging(self.stub_zip(protocol_noise="definitely not json"))
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)

    @unittest.skipUnless(RUNNING_ON_POSIX, "stub fixtures need POSIX exec bits")
    def test_non_json_stdout_after_tools_list_fails(self):
        self.write_staging(self.stub_zip(trailing_noise="not json after tools/list"))
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)

    @unittest.skipUnless(RUNNING_ON_POSIX, "stub fixtures need POSIX exec bits")
    def test_valid_json_rpc_after_tools_list_is_tolerated(self):
        trailing_frame = '{"jsonrpc": "2.0", "method": "notifications/done"}'
        self.write_staging(self.stub_zip(trailing_noise=trailing_frame))
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 0)

    @unittest.skipUnless(RUNNING_ON_POSIX, "stub fixtures need POSIX exec bits")
    def test_early_failure_closes_pipes_without_resource_warnings(self):
        self.write_staging(self.stub_zip(tools=windows_smoke.EXPECTED_TOOL_NAMES[:-1]))
        with warnings.catch_warnings(record=True) as captured:
            warnings.simplefilter("always", ResourceWarning)
            self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)
            gc.collect()
        self.assertFalse(
            [warning for warning in captured if issubclass(warning.category, ResourceWarning)],
            captured,
        )

    @unittest.skipUnless(RUNNING_ON_POSIX, "stub fixtures need POSIX exec bits")
    def test_hanging_eof_fails_within_the_bound(self):
        self.write_staging(self.stub_zip(hang_on_eof=True))
        with mock.patch.object(windows_smoke, "EOF_TIMEOUT_SECONDS", 2):
            self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)

    def test_missing_manifest_is_rejected(self):
        self.staging.mkdir(parents=True)
        (self.staging / WINDOWS_ARCHIVE_NAME).write_bytes(self.stub_zip())
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)

    def test_extra_staging_file_is_rejected(self):
        self.write_staging(self.stub_zip())
        (self.staging / "stray.tar.gz").write_bytes(b"x")
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)

    def test_hidden_staging_file_is_rejected(self):
        self.write_staging(self.stub_zip())
        (self.staging / ".stale").write_bytes(b"x")
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)

    def test_staging_subdirectory_is_rejected(self):
        self.write_staging(self.stub_zip())
        (self.staging / "unexpected").mkdir()
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)

    @unittest.skipUnless(RUNNING_ON_POSIX, "symlink fixtures require POSIX")
    def test_staging_symlink_is_rejected(self):
        self.write_staging(self.stub_zip())
        target = self.staging.parent / "archive-target.zip"
        target.write_bytes((self.staging / WINDOWS_ARCHIVE_NAME).read_bytes())
        (self.staging / WINDOWS_ARCHIVE_NAME).unlink()
        (self.staging / WINDOWS_ARCHIVE_NAME).symlink_to(target)
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)

    def test_checksum_mismatch_is_rejected(self):
        zip_bytes = self.stub_zip()
        tampered = full_manifest(zip_bytes).decode("ascii").replace(
            sha256_hex(zip_bytes), "f" * 64
        )
        self.write_staging(zip_bytes, manifest=tampered.encode("ascii"))
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)

    def test_corrupt_zip_is_rejected(self):
        self.write_staging(self.stub_zip()[:-10])
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)

    def test_missing_exe_member_is_rejected(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("other.exe", stub_script())
        self.write_staging(buffer.getvalue())
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)

    def test_empty_zip_member_is_rejected(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            info = zipfile.ZipInfo(WINDOWS_BINARY_NAME, date_time=(1980, 1, 1, 0, 0, 0))
            archive.writestr(info, b"")
        self.write_staging(buffer.getvalue())
        self.assertEqual(self.run_smoke("--tag", "v0.1.1"), 1)


class WindowsSmokeUnitTests(unittest.TestCase):
    def test_resolve_expected_version_from_tag(self):
        self.assertEqual(windows_smoke.resolve_expected_version("v0.1.1", None), "0.1.1")

    def test_resolve_expected_version_from_cargo_manifest(self):
        manifest = Path(self.enterContext(tempfile.TemporaryDirectory())) / "Cargo.toml"
        manifest.write_text('[package]\nname = "dattobcdr-mcp"\nversion = "0.2.3"\n')
        self.assertEqual(windows_smoke.resolve_expected_version(None, manifest), "0.2.3")

    def test_resolve_expected_version_rejects_noncanonical_tags(self):
        with self.assertRaises(windows_smoke.SmokeError):
            windows_smoke.resolve_expected_version("not-a-tag", None)

    def test_credential_environment_is_scrubbed_then_synthetic(self):
        environment = {
            "DATTO_BCDR_API_USERNAME": "real-user",
            "DATTO_BCDR_API_PASSWORD": "real-pass",
            "PATH": "/usr/bin",
        }
        with mock.patch.dict(os.environ, environment):
            scrubbed = windows_smoke.credential_free_env()
            self.assertNotIn("DATTO_BCDR_API_USERNAME", scrubbed)
            self.assertNotIn("DATTO_BCDR_API_PASSWORD", scrubbed)
            self.assertEqual(scrubbed["PATH"], "/usr/bin")
            synthetic = windows_smoke.synthetic_credential_env()
            self.assertEqual(synthetic["DATTO_BCDR_API_USERNAME"], windows_smoke.SYNTHETIC_USER)
            self.assertEqual(synthetic["DATTO_BCDR_API_PASSWORD"], windows_smoke.SYNTHETIC_PASS)


if __name__ == "__main__":
    unittest.main()
