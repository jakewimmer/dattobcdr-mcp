"""Manifest-builder contract tests against the real workflow call shape."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _support  # noqa: F401
import fakes  # noqa: F401

import build_manifest as build_manifest_module  # noqa: E402
import sys as _sys  # noqa: E402
from unittest import mock  # noqa: E402

from release_core import (  # noqa: E402
    ARCHIVE_NAMES,
    MANIFEST_NAME,
    parse_checksum_manifest,
)


class BuildManifestMainTests(unittest.TestCase):
    """Drive build_manifest.main() exactly as the release workflow does."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.artifacts = Path(self.tmp.name) / "staging"
        self.artifacts.mkdir()
        self.output = Path(self.tmp.name) / "SHA256SUMS"

    def write_archives(self) -> None:
        for name in ARCHIVE_NAMES:
            (self.artifacts / name).write_bytes(fakes.build_archive_bytes(b"binary"))

    def run_builder(self) -> int:
        argv = [
            "build_manifest.py",
            "--artifacts", str(self.artifacts),
            "--output", str(self.output),
        ]
        with mock.patch.object(_sys, "argv", argv):
            return build_manifest_module.main()

    def test_four_archives_build_a_valid_manifest(self):
        # The workflow stages exactly the four archives: no manifest yet.
        self.write_archives()
        self.assertEqual(self.run_builder(), 0)
        manifest = parse_checksum_manifest(self.output.read_text(encoding="ascii"))
        self.assertEqual(set(manifest), set(ARCHIVE_NAMES))

    def test_manifest_file_in_staging_is_rejected(self):
        # A SHA256SUMS from a previous attempt must not sneak into staging.
        self.write_archives()
        (self.artifacts / MANIFEST_NAME).write_bytes(b"stale manifest")
        self.assertEqual(self.run_builder(), 1)

    def test_missing_archive_fails(self):
        self.write_archives()
        (self.artifacts / ARCHIVE_NAMES[0]).unlink()
        self.assertEqual(self.run_builder(), 1)

    def test_unexpected_file_fails(self):
        self.write_archives()
        (self.artifacts / "stray.txt").write_bytes(b"x")
        self.assertEqual(self.run_builder(), 1)


if __name__ == "__main__":
    unittest.main()
