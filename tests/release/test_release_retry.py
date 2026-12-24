"""Publication retry semantics: staged-byte resume, divergence safe stops."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import _support  # noqa: F401
import fakes  # noqa: E402

import publish as publish_module  # noqa: E402
from release_core import (  # noqa: E402
    ARCHIVE_NAMES,
    MANIFEST_NAME,
    WINDOWS_ARCHIVE_NAME,
)

SHA = "b" * 40
REPOSITORY = "jakewimmer/dattobcdr-mcp"


class PublishRetryTestsBase(unittest.TestCase):
    """Shared publication-retry harness; subclasses pick the tag contract."""

    TAG = "v0.1.0"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.staging = Path(self.tmp.name) / "staging"
        self.staging.mkdir()
        self.transport = fakes.FakeTransport()

    def write_staging(self, payloads: dict[str, bytes]) -> None:
        for name, payload in payloads.items():
            (self.staging / name).write_bytes(payload)

    def run_publish(self) -> int:
        argv = [
            "publish.py",
            "--repository", REPOSITORY,
            "--tag", self.TAG,
            "--sha", SHA,
            "--staging", str(self.staging),
        ]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(publish_module, "GitHubTransport") as transport_cls,
        ):
            transport_cls.from_environment.return_value = self.transport
            return publish_module.main()

    def draft_release(self, assets: list[dict]) -> dict:
        return {
            "id": 123,
            "tag_name": self.TAG,
            "draft": True,
            "prerelease": False,
            "assets": assets,
            "upload_url": f"https://api.example/upload{{?name,label}}",
            "html_url": "https://github.com/jakewimmer/dattobcdr-mcp/releases",
        }

    def asset_entry(self, name: str, url: str | None = None) -> dict:
        return {"name": name, "url": url or f"https://api.example/assets/{name}"}

    def stub_create_and_upload(self, payloads: dict[str, bytes]) -> None:
        transport = self.transport
        transport.on_json("GET", f"/repos/{REPOSITORY}/releases/tags/{self.TAG}", (404, None))
        transport.on_json(
            "POST",
            f"/repos/{REPOSITORY}/releases",
            lambda body: self.assert_create_body(body) or (201, self.draft_release([])),
        )
        for name, payload in payloads.items():
            transport.on_bytes(
                "POST", f"https://api.example/upload?name={name}", (201, {"name": name})
            )
        transport.on_json(
            "GET", "/repos/{}/releases/123".format(REPOSITORY),
            (200, self.draft_release([self.asset_entry(name) for name in sorted(payloads)])),
        )
        for name, payload in payloads.items():
            transport.on_download(f"https://api.example/assets/{name}", payload)
        transport.on_json("PATCH", f"/repos/{REPOSITORY}/releases/123", (200, {"id": 123}))

    def assert_create_body(self, body: object) -> None:
        expected = {
            "tag_name": self.TAG,
            "target_commitish": SHA,
            "draft": True,
            "prerelease": False,
        }
        for key, value in expected.items():
            assert body[key] == value, f"create body {key} mismatch"

    def uploaded_names(self) -> list[str]:
        return sorted(
            parse_qs(urlsplit(call[2]).query)["name"][0]
            for call in self.transport.calls
            if call[0] == "bytes"
        )


class PublishMainTests(PublishRetryTestsBase):
    """Publication retry semantics for the v0.1.0 four-archive contract."""

    TAG = "v0.1.0"

    def test_full_publication_happy_path(self):
        payloads = fakes.staged_assets(tag=self.TAG)
        self.write_staging(payloads)
        self.stub_create_and_upload(payloads)
        self.assertEqual(self.run_publish(), 0)
        uploaded = [call for call in self.transport.calls if call[0] == "bytes"]
        self.assertEqual(len(uploaded), 5)
        methods = {call[1] for call in self.transport.calls if call[0] == "json"}
        self.assertIn("POST", methods)
        self.assertIn("PATCH", methods)
        self.assertNotIn("DELETE", methods)

    def test_published_identical_release_is_verify_only(self):
        payloads = fakes.staged_assets(tag=self.TAG)
        self.write_staging(payloads)
        release = {
            "id": 9,
            "tag_name": self.TAG,
            "draft": False,
            "prerelease": False,
            "assets": [self.asset_entry(name) for name in payloads],
        }
        transport = self.transport
        transport.on_json("GET", f"/repos/{REPOSITORY}/releases/tags/{self.TAG}", (200, release))
        for name, payload in payloads.items():
            transport.on_download(f"https://api.example/assets/{name}", payload)
        self.assertEqual(self.run_publish(), 0)
        methods = {call[1] for call in transport.calls if call[0] == "json"}
        self.assertNotIn("POST", methods)
        self.assertNotIn("PATCH", methods)

    def test_published_divergent_release_fails_without_mutation(self):
        payloads = fakes.staged_assets(tag=self.TAG)
        self.write_staging(payloads)
        release = {
            "id": 9,
            "tag_name": self.TAG,
            "draft": False,
            "prerelease": False,
            "assets": [self.asset_entry(name) for name in payloads],
        }
        transport = self.transport
        transport.on_json("GET", f"/repos/{REPOSITORY}/releases/tags/{self.TAG}", (200, release))
        for name, payload in payloads.items():
            downloaded = b"divergent" if name == ARCHIVE_NAMES[0] else payload
            transport.on_download(f"https://api.example/assets/{name}", downloaded)
        self.assertEqual(self.run_publish(), 1)
        methods = {call[1] for call in transport.calls if call[0] == "json"}
        self.assertNotIn("POST", methods)
        self.assertNotIn("PATCH", methods)
        self.assertNotIn("DELETE", methods)

    def test_partial_draft_completes_without_overwrite(self):
        payloads = fakes.staged_assets(tag=self.TAG)
        self.write_staging(payloads)
        present = [ARCHIVE_NAMES[0], MANIFEST_NAME]
        release = self.draft_release([self.asset_entry(name) for name in present])
        transport = self.transport
        transport.on_json("GET", f"/repos/{REPOSITORY}/releases/tags/{self.TAG}", (200, release))
        for name in present:
            transport.on_download(f"https://api.example/assets/{name}", payloads[name])
        missing = [name for name in payloads if name not in present]
        for name in missing:
            transport.on_bytes(
                "POST", f"https://api.example/upload?name={name}", (201, {"name": name})
            )
        transport.on_json(
            "GET", f"/repos/{REPOSITORY}/releases/123",
            (200, self.draft_release([self.asset_entry(name) for name in sorted(payloads)])),
        )
        for name, payload in payloads.items():
            transport.on_download(f"https://api.example/assets/{name}", payload)
        transport.on_json("PATCH", f"/repos/{REPOSITORY}/releases/123", (200, {"id": 123}))
        self.assertEqual(self.run_publish(), 0)
        self.assertEqual(self.uploaded_names(), sorted(missing))

    def test_refreshed_draft_divergence_stops_before_patch(self):
        payloads = fakes.staged_assets(tag=self.TAG)
        self.write_staging(payloads)
        initial_name = ARCHIVE_NAMES[0]
        initial_draft = self.draft_release([self.asset_entry(initial_name)])
        transport = self.transport
        transport.on_json(
            "GET", f"/repos/{REPOSITORY}/releases/tags/{self.TAG}", (200, initial_draft)
        )
        transport.on_download(
            f"https://api.example/assets/{initial_name}", payloads[initial_name]
        )

        missing_names = [name for name in payloads if name != initial_name]
        for name in missing_names:
            transport.on_bytes(
                "POST", f"https://api.example/upload?name={name}", (201, {"name": name})
            )

        refreshed_assets = [
            self.asset_entry(name, f"https://api.example/refreshed/{name}")
            for name in sorted(payloads)
        ]
        transport.on_json(
            "GET",
            f"/repos/{REPOSITORY}/releases/123",
            (200, self.draft_release(refreshed_assets)),
        )
        for name, payload in payloads.items():
            refreshed_payload = b"altered after upload" if name == ARCHIVE_NAMES[0] else payload
            transport.on_download(f"https://api.example/refreshed/{name}", refreshed_payload)

        self.assertEqual(self.run_publish(), 1)
        methods = [call[1] for call in transport.calls if call[0] == "json"]
        self.assertNotIn("POST", methods)
        self.assertNotIn("PATCH", methods)
        self.assertEqual(
            len([call for call in transport.calls if call[0] == "bytes"]), len(missing_names)
        )

    def test_divergent_draft_asset_stops_safely(self):
        payloads = fakes.staged_assets(tag=self.TAG)
        self.write_staging(payloads)
        release = self.draft_release([self.asset_entry(ARCHIVE_NAMES[0])])
        transport = self.transport
        transport.on_json("GET", f"/repos/{REPOSITORY}/releases/tags/{self.TAG}", (200, release))
        transport.on_download(
            f"https://api.example/assets/{ARCHIVE_NAMES[0]}", b"divergent bytes"
        )
        self.assertEqual(self.run_publish(), 1)
        methods = {call[1] for call in transport.calls if call[0] == "json"}
        self.assertNotIn("PATCH", methods)
        self.assertNotIn("DELETE", methods)
        uploads = [call for call in transport.calls if call[0] == "bytes"]
        self.assertEqual(uploads, [])

    def test_lost_staging_artifacts_stop_before_network(self):
        payloads = fakes.staged_assets(tag=self.TAG)
        del payloads[MANIFEST_NAME]
        self.write_staging(payloads)
        self.assertEqual(self.run_publish(), 1)
        self.assertEqual(self.transport.calls, [])

    def test_tampered_staging_bytes_stop(self):
        payloads = fakes.staged_assets(tag=self.TAG)
        payloads[ARCHIVE_NAMES[1]] = b"tampered archive bytes"
        self.write_staging(payloads)
        self.assertEqual(self.run_publish(), 1)
        self.assertEqual(self.transport.calls, [])

    def test_failed_draft_creation_fails(self):
        payloads = fakes.staged_assets(tag=self.TAG)
        self.write_staging(payloads)
        transport = self.transport
        transport.on_json("GET", f"/repos/{REPOSITORY}/releases/tags/{self.TAG}", (404, None))
        transport.on_json("POST", f"/repos/{REPOSITORY}/releases", (422, {"message": "no"}))
        self.assertEqual(self.run_publish(), 1)

    def test_staging_load_rejects_unexpected_names(self):
        payloads = fakes.staged_assets(tag=self.TAG)
        payloads["stray.txt"] = b"x"
        self.write_staging(payloads)
        with self.assertRaises(publish_module.PublishError):
            publish_module.load_staging(self.staging, self.TAG)


class WindowsPublishRetryTests(PublishRetryTestsBase):
    """windows_release_retry_cases: v0.1.1 six-asset publication semantics."""

    TAG = "v0.1.1"

    def test_full_v011_publication_uploads_six_assets(self):
        payloads = fakes.staged_assets(tag=self.TAG)
        self.write_staging(payloads)
        self.stub_create_and_upload(payloads)
        self.assertEqual(self.run_publish(), 0)
        self.assertIn(WINDOWS_ARCHIVE_NAME, self.uploaded_names())
        self.assertEqual(len(self.uploaded_names()), 6)

    def test_partial_six_asset_draft_resumes_without_overwrite(self):
        payloads = fakes.staged_assets(tag=self.TAG)
        self.write_staging(payloads)
        present = [ARCHIVE_NAMES[0], MANIFEST_NAME]
        release = self.draft_release([self.asset_entry(name) for name in present])
        transport = self.transport
        transport.on_json("GET", f"/repos/{REPOSITORY}/releases/tags/{self.TAG}", (200, release))
        for name in present:
            transport.on_download(f"https://api.example/assets/{name}", payloads[name])
        missing = [name for name in payloads if name not in present]
        for name in missing:
            transport.on_bytes(
                "POST", f"https://api.example/upload?name={name}", (201, {"name": name})
            )
        transport.on_json(
            "GET", f"/repos/{REPOSITORY}/releases/123",
            (200, self.draft_release([self.asset_entry(name) for name in sorted(payloads)])),
        )
        for name, payload in payloads.items():
            transport.on_download(f"https://api.example/assets/{name}", payload)
        transport.on_json("PATCH", f"/repos/{REPOSITORY}/releases/123", (200, {"id": 123}))
        self.assertEqual(self.run_publish(), 0)
        self.assertEqual(self.uploaded_names(), sorted(missing))
        self.assertIn(WINDOWS_ARCHIVE_NAME, missing)

    def test_divergent_windows_zip_stops_before_mutation(self):
        payloads = fakes.staged_assets(tag=self.TAG)
        self.write_staging(payloads)
        release = {
            "id": 9,
            "tag_name": self.TAG,
            "draft": False,
            "prerelease": False,
            "assets": [self.asset_entry(name) for name in payloads],
        }
        transport = self.transport
        transport.on_json("GET", f"/repos/{REPOSITORY}/releases/tags/{self.TAG}", (200, release))
        for name, payload in payloads.items():
            downloaded = b"divergent zip" if name == WINDOWS_ARCHIVE_NAME else payload
            transport.on_download(f"https://api.example/assets/{name}", downloaded)
        self.assertEqual(self.run_publish(), 1)
        methods = {call[1] for call in transport.calls if call[0] == "json"}
        self.assertNotIn("POST", methods)
        self.assertNotIn("PATCH", methods)
        self.assertNotIn("DELETE", methods)
        self.assertEqual([call for call in transport.calls if call[0] == "bytes"], [])

    def test_published_identical_v011_release_is_verify_only(self):
        payloads = fakes.staged_assets(tag=self.TAG)
        self.write_staging(payloads)
        release = {
            "id": 9,
            "tag_name": self.TAG,
            "draft": False,
            "prerelease": False,
            "assets": [self.asset_entry(name) for name in payloads],
        }
        transport = self.transport
        transport.on_json("GET", f"/repos/{REPOSITORY}/releases/tags/{self.TAG}", (200, release))
        for name, payload in payloads.items():
            transport.on_download(f"https://api.example/assets/{name}", payload)
        self.assertEqual(self.run_publish(), 0)
        methods = {call[1] for call in transport.calls if call[0] == "json"}
        self.assertNotIn("POST", methods)
        self.assertNotIn("PATCH", methods)

    def test_v010_staging_is_rejected_for_a_v011_tag_before_network(self):
        payloads = fakes.staged_assets(tag="v0.1.0")
        self.write_staging(payloads)
        self.assertEqual(self.run_publish(), 1)
        self.assertEqual(self.transport.calls, [])


if __name__ == "__main__":
    unittest.main()
