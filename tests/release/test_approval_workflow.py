"""Approval workflow contract and policy cases for Dependabot approvals."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import _support  # noqa: F401

WORKFLOW_PATH = Path(_support.REPO_ROOT) / ".github" / "workflows" / "dependabot-approve.yml"
METADATA_SHA = "25dd0e34f4fe68f24cc83900b1fe3fe149efef98"


def workflow_text() -> str:
    return WORKFLOW_PATH.read_text(encoding="utf-8")


def case_block(text: str) -> str:
    """Return the shell case statement body that decides approval."""
    start = text.index('case "$UPDATE_TYPE" in')
    end = text.index("esac", start)
    return text[start:end]


class ApprovalWorkflowContractTests(unittest.TestCase):
    def setUp(self):
        self.text = workflow_text()

    def test_runs_only_on_pull_request_target_events(self):
        self.assertIn("pull_request_target:", self.text)
        for event in ("opened", "synchronize", "reopened", "ready_for_review"):
            self.assertRegex(self.text, rf"(?m)^\s*-\s*{event}\s*$")

    def test_never_checks_out_or_executes_pr_source(self):
        self.assertNotIn("actions/checkout", self.text)
        self.assertNotIn("gh pr checkout", self.text)
        self.assertNotIn("gh pr diff", self.text)

    def test_never_merges(self):
        self.assertNotIn("gh pr merge", self.text)
        self.assertNotIn("auto-merge", self.text)

    def test_uses_pinned_fetch_metadata(self):
        self.assertIn(f"dependabot/fetch-metadata@{METADATA_SHA} # v3.1.0", self.text)

    def test_job_guards_exact_repository_bot_and_same_repo_head(self):
        job_if = self.text[self.text.index("    if: >-") : self.text.index("runs-on:")]
        self.assertIn("github.actor == 'dependabot[bot]'", job_if)
        self.assertIn("github.repository == 'jakewimmer/dattobcdr-mcp'", job_if)
        self.assertIn(
            "github.event.pull_request.head.repo.full_name == github.repository", job_if
        )

    def test_permissions_stay_read_except_pull_requests(self):
        self.assertRegex(self.text, r"permissions:\s*\n\s*contents:\s*read")
        self.assertRegex(self.text, r"\n\s*pull-requests:\s*write")
        self.assertNotRegex(self.text, r"contents:\s*write")

    def test_only_github_token_secret_is_referenced(self):
        secrets = set(re.findall(r"secrets\.[A-Z_]+", self.text))
        self.assertEqual(secrets, {"secrets.GITHUB_TOKEN"})

    def test_pr_identifiers_pass_through_environment(self):
        self.assertIn("PR_URL: ${{ github.event.pull_request.html_url }}", self.text)
        self.assertIn("PR_NUMBER: ${{ github.event.pull_request.number }}", self.text)
        self.assertNotIn("${{ github.event.pull_request", case_block(self.text))


class ApprovalPolicyCaseTests(unittest.TestCase):
    """The policy table: exactly which update types get approved."""

    def setUp(self):
        self.case = case_block(workflow_text())

    def test_minor_and_patch_are_approved(self):
        minor_branch = self.case[self.case.index("version-update:semver-minor"):]
        patch_ok = "version-update:semver-minor|version-update:semver-patch)" in self.case
        self.assertTrue(patch_ok)
        approve_line = minor_branch[: minor_branch.index(";;")]
        self.assertIn("gh pr review --approve", approve_line)

    def test_major_updates_are_refused_without_approval(self):
        major_branch = self.case[self.case.index("version-update:semver-major)"):]
        major_body = major_branch[: major_branch.index(";;")]
        self.assertIn("Refusing to approve", major_body)
        self.assertNotIn("gh pr review --approve", major_body)

    def test_missing_or_unknown_metadata_fails_closed(self):
        default_branch = self.case[self.case.index("*)"):]
        self.assertIn("exit 1", default_branch)
        self.assertNotIn("gh pr review --approve", default_branch)


class ApprovalRunnerInjectionTests(unittest.TestCase):
    def test_shell_uses_env_variables_not_expressions(self):
        text = workflow_text()
        for block in re.findall(r"(?ms)^\s*run:\s*\|.*?(?=^\s*\S|\Z)", text):
            self.assertNotIn("${{", block)


if __name__ == "__main__":
    unittest.main()
