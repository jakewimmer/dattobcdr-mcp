"""Release and CI workflow contracts: pinning, permissions, injection, jobs."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import _support  # noqa: F401

REPO = Path(_support.REPO_ROOT)
RELEASE_YML = REPO / ".github" / "workflows" / "release.yml"
CI_YML = REPO / ".github" / "workflows" / "ci.yml"

EXPECTED_TARGET_RUNNERS = {
    "aarch64-unknown-linux-gnu": "ubuntu-24.04-arm",
    "x86_64-unknown-linux-gnu": "ubuntu-24.04",
    "aarch64-apple-darwin": "macos-15",
    "x86_64-apple-darwin": "macos-15-intel",
}


def run_blocks(text: str) -> list[str]:
    """Extract every run: block (multi-line and single-line) from a workflow."""
    blocks: list[str] = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if stripped.startswith("run:"):
            content = stripped[len("run:"):].strip()
            if content in {"|", "|-", ">", ">-", "|+", ">+"}:
                indent = len(lines[index]) - len(lines[index].lstrip())
                collected: list[str] = []
                index += 1
                while index < len(lines):
                    line = lines[index]
                    if line.strip() and (len(line) - len(line.lstrip())) <= indent:
                        break
                    collected.append(line)
                    index += 1
                blocks.append("\n".join(collected))
                continue
            blocks.append(content)
        index += 1
    return blocks


class ReleaseWorkflowPinningTests(unittest.TestCase):
    def setUp(self):
        self.text = RELEASE_YML.read_text(encoding="utf-8")

    def test_every_action_is_sha_pinned_with_version_comment(self):
        uses_lines = [line for line in self.text.splitlines() if "uses:" in line]
        self.assertTrue(uses_lines)
        for line in uses_lines:
            self.assertRegex(
                line,
                r"uses:\s+[\w.-]+/[\w.-]+@[0-9a-f]{40}\s+#\s+v?[\w.]+",
                f"unpinned or uncommented action: {line.strip()}",
            )

    def test_upload_artifacts_retained_bounded(self):
        # Two file-level steps: the matrix build step expands to four uploads
        # at runtime, plus the manifest upload.
        self.assertRegex(self.text, r"retention-days:\s*7")
        self.assertEqual(self.text.count("retention-days: 7"), 2)

    def test_uploads_fail_on_missing_files(self):
        self.assertEqual(self.text.count("if-no-files-found: error"), 2)


class ReleaseWorkflowPermissionTests(unittest.TestCase):
    def setUp(self):
        self.text = RELEASE_YML.read_text(encoding="utf-8")

    def test_top_level_permissions_are_read_only(self):
        self.assertRegex(self.text, r"permissions:\s*\n\s*contents:\s*read")

    def test_only_the_publish_job_writes_contents(self):
        self.assertEqual(len(re.findall(r"(?m)^\s*contents: write$", self.text)), 1)
        publish_section = self.text[self.text.index("  publish:") : self.text.index("  verify:")]
        self.assertIn("contents: write", publish_section)

    def test_concurrency_is_per_tag_and_never_cancels(self):
        self.assertIn("group: release-${{ github.ref }}", self.text)
        self.assertIn("cancel-in-progress: false", self.text)


class ReleaseWorkflowJobTests(unittest.TestCase):
    def setUp(self):
        self.text = RELEASE_YML.read_text(encoding="utf-8")

    def test_gate_runs_only_on_tag_push(self):
        gate = self.text[self.text.index("  gate:") : self.text.index("  build:")]
        self.assertIn("if: github.event_name == 'push'", gate)

    def test_build_matrix_covers_the_four_native_targets(self):
        for target, runner in EXPECTED_TARGET_RUNNERS.items():
            with self.subTest(target=target):
                self.assertIn(f"target: {target}", self.text)
                self.assertIn(f"runs-on: {runner}", self.text)

    def test_publication_jobs_require_push_and_successful_gate(self):
        for job in ("publish:", "verify:", "notify-tap:"):
            start = self.text.index(f"  {job}")
            section = self.text[start : start + 400]
            self.assertIn("github.event_name == 'push'", section, job)
            self.assertIn("needs.gate.result == 'success'", section, job)

    def test_read_only_build_mode_publishes_nothing(self):
        self.assertIn("workflow_dispatch:", self.text)
        self.assertIn("Read-only build validation; publishes nothing", self.text)
        build_if = self.text[self.text.index("  build:") : self.text.index("  manifest:")]
        self.assertIn("github.event_name == 'workflow_dispatch'", build_if)


class ReleaseWorkflowInjectionTests(unittest.TestCase):
    def setUp(self):
        self.text = RELEASE_YML.read_text(encoding="utf-8")

    def test_run_blocks_contain_no_expression_interpolation(self):
        blocks = run_blocks(self.text)
        self.assertTrue(blocks)
        for block in blocks:
            self.assertNotIn("${{", block)

    def test_release_sha_passes_through_environment(self):
        self.assertIn("RELEASE_SHA: ${{ needs.gate.outputs.sha }}", self.text)
        for block in run_blocks(self.text):
            if "RELEASE_SHA" in block:
                self.assertIn('"$RELEASE_SHA"', block)


class ReleaseSmokeAndPackagingTests(unittest.TestCase):
    def setUp(self):
        self.text = RELEASE_YML.read_text(encoding="utf-8")

    def test_smoke_tests_run_without_datto_credentials(self):
        runs = [block for block in run_blocks(self.text) if "--version" in block or "--help" in block]
        self.assertEqual(len(runs), 2)
        for block in runs:
            self.assertIn(
                "env -u DATTO_BCDR_API_USERNAME -u DATTO_BCDR_API_PASSWORD", block
            )

    def test_release_build_uses_locked_targeted_build(self):
        self.assertIn(
            'cargo build --release --locked --package dattobcdr-mcp --bin dattobcdr-mcp '
            '--target "$RELEASE_TARGET"',
            self.text,
        )
        self.assertIn("RELEASE_TARGET: ${{ matrix.target }}", self.text)

    def test_smoke_and_package_steps_use_cargo_targeted_binary_layout(self):
        self.assertIn('target/$RELEASE_TARGET/release/dattobcdr-mcp', self.text)
        self.assertNotIn('target/release/$RELEASE_TARGET', self.text)

    def test_notification_uses_app_token_scoped_to_tap(self):
        self.assertIn(
            "actions/create-github-app-token@"
            "acaece7d8da19e4b5d04e168913c70a76932682e # v3.5.0",
            self.text,
        )
        # client-id is the modern identifier input; app-id is deprecated by
        # the action itself.
        self.assertIn("client-id: ${{ vars.HOMEBREW_APP_CLIENT_ID }}", self.text)
        self.assertNotIn("app-id:", self.text)
        self.assertIn("private-key: ${{ secrets.HOMEBREW_APP_PRIVATE_KEY }}", self.text)
        self.assertIn("owner: jakewimmer", self.text)
        self.assertIn("repositories: homebrew-tools", self.text)
        self.assertIn("GITHUB_TOKEN: ${{ steps.app-token.outputs.token }}", self.text)

    def test_only_the_notification_job_uses_the_app_key(self):
        self.assertEqual(self.text.count("HOMEBREW_APP_PRIVATE_KEY"), 1)


class CiWorkflowContractTests(unittest.TestCase):
    def setUp(self):
        self.text = CI_YML.read_text(encoding="utf-8")

    def test_nextest_is_pinned_and_replaces_cargo_test(self):
        self.assertIn(
            "taiki-e/install-action@4fead11d320dd82fe0017341561c0da863a5896b # v2.91.7",
            self.text,
        )
        self.assertIn("tool: cargo-nextest@0.9.154", self.text)
        self.assertIn("cargo nextest run --all-targets --locked", self.text)
        self.assertNotIn("cargo test --all-targets", self.text)

    def test_preserved_check_commands(self):
        self.assertIn("cargo fmt --all -- --check", self.text)
        self.assertIn("cargo clippy --all-targets --locked -- -D warnings", self.text)
        self.assertIn("cargo build --release --locked", self.text)

    def test_workflow_name_and_permissions_unchanged(self):
        self.assertIn("name: CI", self.text)
        self.assertRegex(self.text, r"permissions:\s*\n\s*contents:\s*read")
        self.assertIn("name: Release build", self.text)

    def test_ci_runs_release_contracts_and_actionlint(self):
        self.assertIn("python3 -m unittest discover -s tests/release", self.text)
        self.assertIn('ACTIONLINT_VERSION: "1.7.12"', self.text)
        self.assertIn("sha256sum -c -", self.text)
        self.assertIn("actionlint .github/workflows/ci.yml", self.text)


if __name__ == "__main__":
    unittest.main()
