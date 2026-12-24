"""Published-release verification and tap-notification contract tests."""

from __future__ import annotations

import sys
import unittest
from unittest import mock

import _support  # noqa: F401
import fakes  # noqa: E402

import notify_tap as notify_module  # noqa: E402
import verify as verify_module  # noqa: E402
from release_core import (  # noqa: E402
    MANIFEST_NAME,
    notification_problems,
    release_metadata_problems,
)

SHA = "b" * 40
REPOSITORY = "jakewimmer/dattobcdr-mcp"
TAP_REPOSITORY = "jakewimmer/homebrew-tools"


def published_release(assets: list[dict]) -> dict:
    return {
        "tag_name": "v0.1.0",
        "draft": False,
        "prerelease": False,
        "assets": assets,
    }


def asset_entries(payloads: dict[str, bytes]) -> list[dict]:
    return [{"name": name, "url": f"https://api.example/assets/{name}"} for name in payloads]


class ReleaseMetadataTests(unittest.TestCase):
    def test_published_matching_release_has_no_problems(self):
        release = published_release([])
        self.assertEqual(release_metadata_problems(release, "v0.1.0"), [])

    def test_draft_is_a_problem(self):
        release = published_release([])
        release["draft"] = True
        self.assertTrue(release_metadata_problems(release, "v0.1.0"))

    def test_prerelease_is_a_problem(self):
        release = published_release([])
        release["prerelease"] = True
        self.assertTrue(release_metadata_problems(release, "v0.1.0"))

    def test_tag_mismatch_is_a_problem(self):
        release = published_release([])
        problems = release_metadata_problems(release, "v0.2.0")
        self.assertTrue(any("tag_name" in problem for problem in problems))


class ResolveTagShaTests(unittest.TestCase):
    def test_lightweight_tag_resolves_directly(self):
        transport = fakes.FakeTransport()
        transport.on_json(
            "GET", f"/repos/{REPOSITORY}/git/ref/tags/v0.1.0",
            (200, {"object": {"type": "commit", "sha": SHA}}),
        )
        self.assertEqual(
            verify_module.resolve_tag_sha(transport, REPOSITORY, "v0.1.0"), SHA
        )

    def test_annotated_tag_peels_one_hop(self):
        transport = fakes.FakeTransport()
        transport.on_json(
            "GET", f"/repos/{REPOSITORY}/git/ref/tags/v0.1.0",
            (200, {"object": {"type": "tag", "sha": "t" * 40}}),
        )
        transport.on_json(
            "GET", f"/repos/{REPOSITORY}/git/tags/{'t' * 40}",
            (200, {"object": {"type": "commit", "sha": SHA}}),
        )
        self.assertEqual(
            verify_module.resolve_tag_sha(transport, REPOSITORY, "v0.1.0"), SHA
        )

    def test_missing_tag_is_an_error(self):
        transport = fakes.FakeTransport()
        transport.on_json(
            "GET", f"/repos/{REPOSITORY}/git/ref/tags/v0.1.0", (404, None)
        )
        with self.assertRaises(verify_module.VerifyError):
            verify_module.resolve_tag_sha(transport, REPOSITORY, "v0.1.0")


class VerifyMainTests(unittest.TestCase):
    def run_verify(self, transport: fakes.FakeTransport, sha: str = SHA) -> int:
        argv = [
            "verify.py",
            "--repository", REPOSITORY,
            "--tag", "v0.1.0",
            "--sha", sha,
        ]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(verify_module, "GitHubTransport") as transport_cls,
        ):
            transport_cls.from_environment.return_value = transport
            return verify_module.main()

    def build_release_responses(self, transport: fakes.FakeTransport) -> None:
        payloads = fakes.staged_assets()
        release = published_release(asset_entries(payloads))
        transport.on_json("GET", f"/repos/{REPOSITORY}/releases/tags/v0.1.0", (200, release))
        transport.on_json(
            "GET", f"/repos/{REPOSITORY}/git/ref/tags/v0.1.0",
            (200, {"object": {"type": "commit", "sha": SHA}}),
        )
        for name, payload in payloads.items():
            transport.on_download(f"https://api.example/assets/{name}", payload)

    def test_valid_published_release_verifies(self):
        transport = fakes.FakeTransport()
        self.build_release_responses(transport)
        self.assertEqual(self.run_verify(transport), 0)

    def test_missing_release_fails(self):
        transport = fakes.FakeTransport()
        transport.on_json("GET", f"/repos/{REPOSITORY}/releases/tags/v0.1.0", (404, None))
        self.assertEqual(self.run_verify(transport), 1)

    def test_draft_release_fails(self):
        transport = fakes.FakeTransport()
        release = published_release([])
        release["draft"] = True
        transport.on_json("GET", f"/repos/{REPOSITORY}/releases/tags/v0.1.0", (200, release))
        self.assertEqual(self.run_verify(transport), 1)

    def test_wrong_commit_binding_fails(self):
        transport = fakes.FakeTransport()
        self.build_release_responses(transport)
        self.assertEqual(self.run_verify(transport, sha="c" * 40), 1)

    def test_corrupted_public_bytes_fail(self):
        transport = fakes.FakeTransport()
        self.build_release_responses(transport)
        first_archive = sorted(transport.downloads)[0]
        tampered = dict(transport.downloads)
        if first_archive == MANIFEST_NAME:
            first_archive = sorted(name for name in tampered if name != MANIFEST_NAME)[0]
        tampered[first_archive] = b"corrupted"
        transport.downloads.clear()
        transport.downloads.update(tampered)
        self.assertEqual(self.run_verify(transport), 1)


class NotifyTapTests(unittest.TestCase):
    def run_notify(self, transport: fakes.FakeTransport, argv: list[str]) -> int:
        with (
            mock.patch.object(sys, "argv", ["notify_tap.py", *argv]),
            mock.patch.object(notify_module, "GitHubTransport") as transport_cls,
        ):
            transport_cls.from_environment.return_value = transport
            return notify_module.main()

    def notify_argv(self) -> list[str]:
        return [
            "--tap-repository", TAP_REPOSITORY,
            "--event-type", "homebrew-tools-release",
            "--source-repository", REPOSITORY,
            "--tag", "v0.1.0",
        ]

    def test_dispatch_sent_with_payload_only(self):
        transport = fakes.FakeTransport()
        transport.on_json("POST", f"/repos/{TAP_REPOSITORY}/dispatches", (204, None))
        code = self.run_notify(transport, self.notify_argv())
        self.assertEqual(code, 0)
        (_kind, method, path, body), = transport.calls
        self.assertEqual(method, "POST")
        self.assertEqual(path, f"/repos/{TAP_REPOSITORY}/dispatches")
        self.assertEqual(
            body,
            {
                "event_type": "homebrew-tools-release",
                "client_payload": {"repository": REPOSITORY, "tag": "v0.1.0"},
            },
        )

    def test_failed_dispatch_fails_job(self):
        transport = fakes.FakeTransport()
        transport.on_json("POST", f"/repos/{TAP_REPOSITORY}/dispatches", (500, None))
        self.assertEqual(self.run_notify(transport, self.notify_argv()), 1)

    def test_contract_violation_fails_before_any_request(self):
        transport = fakes.FakeTransport()
        argv = [
            "--tap-repository", "someone-else/tools",
            "--event-type", "homebrew-tools-release",
            "--source-repository", REPOSITORY,
            "--tag", "v0.1.0",
        ]
        code = self.run_notify(transport, argv)
        self.assertEqual(code, 1)
        self.assertEqual(transport.calls, [])


class NotificationContractTests(unittest.TestCase):
    def test_valid_notification_has_no_problems(self):
        self.assertEqual(
            notification_problems(TAP_REPOSITORY, "homebrew-tools-release", REPOSITORY, "v0.1.0"),
            [],
        )

    def test_each_field_is_checked(self):
        problems = notification_problems("other/tap", "other-event", "other/src", "notatag")
        self.assertEqual(len(problems), 4)


if __name__ == "__main__":
    unittest.main()
