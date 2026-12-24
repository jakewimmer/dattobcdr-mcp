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
    WINDOWS_ARCHIVE_NAME,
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
        self.package_manifest = Path(self.tmp.name) / "Cargo.toml"
        self.package_manifest.write_text(
            '[package]\nname = "dattobcdr-mcp"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )

    def write_archives(self, tag: str = "v0.1.0") -> None:
        payloads = fakes.staged_assets(tag=tag)
        del payloads[MANIFEST_NAME]
        for name, payload in payloads.items():
            (self.artifacts / name).write_bytes(payload)

    def run_builder(self, *extra_args: str) -> int:
        argv = [
            "build_manifest.py",
            "--artifacts", str(self.artifacts),
            "--output", str(self.output),
            "--package-manifest", str(self.package_manifest),
            *extra_args,
        ]
        with mock.patch.object(_sys, "argv", argv):
            return build_manifest_module.main()

    def test_four_archives_build_a_valid_manifest(self):
        # The workflow stages exactly the staged archives: no manifest yet.
        self.write_archives()
        self.assertEqual(self.run_builder(), 0)
        manifest = parse_checksum_manifest(self.output.read_text(encoding="ascii"))
        self.assertEqual(set(manifest), set(ARCHIVE_NAMES))

    def test_cargo_version_selects_the_contract(self):
        self.package_manifest.write_text(
            '[package]\nname = "dattobcdr-mcp"\nversion = "0.1.1"\n',
            encoding="utf-8",
        )
        self.write_archives(tag="v0.1.1")
        self.assertEqual(self.run_builder(), 0)
        manifest = parse_checksum_manifest(
            self.output.read_text(encoding="ascii"),
            (*ARCHIVE_NAMES, WINDOWS_ARCHIVE_NAME),
        )
        self.assertEqual(set(manifest), {*ARCHIVE_NAMES, WINDOWS_ARCHIVE_NAME})

    def test_explicit_tag_selects_the_contract(self):
        self.write_archives(tag="v0.1.1")
        self.assertEqual(self.run_builder("--tag", "v0.1.1"), 0)
        manifest = parse_checksum_manifest(
            self.output.read_text(encoding="ascii"),
            (*ARCHIVE_NAMES, WINDOWS_ARCHIVE_NAME),
        )
        self.assertEqual(set(manifest), {*ARCHIVE_NAMES, WINDOWS_ARCHIVE_NAME})

    def test_missing_windows_archive_for_v011_fails(self):
        self.write_archives(tag="v0.1.1")
        (self.artifacts / WINDOWS_ARCHIVE_NAME).unlink()
        self.assertEqual(self.run_builder("--tag", "v0.1.1"), 1)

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

    def test_invalid_tag_fails(self):
        self.write_archives()
        self.assertEqual(self.run_builder("--tag", "release-branch"), 1)

    def test_manifest_without_version_fails_for_dispatch_builds(self):
        self.package_manifest.write_text('[package]\nname = "dattobcdr-mcp"\n')
        self.write_archives()
        self.assertEqual(self.run_builder(), 1)


if __name__ == "__main__":
    unittest.main()
