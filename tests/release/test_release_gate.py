"""Release gate contract tests: tag binding, version match, CI requirement."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _support  # noqa: F401
import fakes  # noqa: E402

import gate as gate_module  # noqa: E402
from release_core import (  # noqa: E402
    WORKFLOW_PATH,
    CiRun,
    is_canonical_tag,
    parse_cargo_package_version,
)

SHA = "b" * 40
REPOSITORY = "jakewimmer/dattobcdr-mcp"


def ci_run(
    run_id: int,
    status: str,
    conclusion: str | None,
    *,
    event: str = "push",
    head_branch: str = "main",
    head_sha: str = SHA,
    path: str = WORKFLOW_PATH,
) -> CiRun:
    return CiRun(
        id=run_id,
        head_sha=head_sha,
        head_branch=head_branch,
        event=event,
        path=path,
        status=status,
        conclusion=conclusion,
    )


class CanonicalTagTests(unittest.TestCase):
    def test_accepts_stable_tags(self):
        for tag in ("v0.1.0", "v1.2.3", "v10.20.30"):
            self.assertTrue(is_canonical_tag(tag), tag)

    def test_rejects_noncanonical_tags(self):
        for tag in ("1.2.3", "v1.2", "v1.2.3-rc1", "v01.2.3", "vx.y.z", "v1.2.3+build"):
            self.assertFalse(is_canonical_tag(tag), tag)


class ParseCargoPackageVersionTests(unittest.TestCase):
    def test_reads_package_version(self):
        text = '[package]\nname = "dattobcdr-mcp"\nversion = "0.1.0"\n'
        self.assertEqual(parse_cargo_package_version(text), "0.1.0")

    def test_ignores_other_sections(self):
        text = '[dependencies]\nversion = "9.9.9"\n[package]\nversion = "0.1.0"\n'
        self.assertEqual(parse_cargo_package_version(text), "0.1.0")

    def test_missing_version_returns_none(self):
        self.assertIsNone(parse_cargo_package_version("[package]\nname = \"x\"\n"))


class CiGateDecisionTests(unittest.TestCase):
    def test_satisfied_by_successful_main_push_run(self):
        runs = [ci_run(2, "completed", "success")]
        self.assertEqual(gate_module.ci_gate_decision(runs, SHA), "satisfied")

    def test_failed_by_failing_run(self):
        runs = [ci_run(3, "completed", "failure")]
        self.assertEqual(gate_module.ci_gate_decision(runs, SHA), "failed")

    def test_waiting_while_run_in_progress(self):
        runs = [ci_run(4, "in_progress", None)]
        self.assertEqual(gate_module.ci_gate_decision(runs, SHA), "waiting")

    def test_pr_merge_commit_never_satisfies(self):
        runs = [ci_run(5, "completed", "success", event="pull_request")]
        self.assertEqual(gate_module.ci_gate_decision(runs, SHA), "waiting")

    def test_different_sha_never_satisfies(self):
        runs = [ci_run(6, "completed", "success", head_sha="c" * 40)]
        self.assertEqual(gate_module.ci_gate_decision(runs, SHA), "waiting")

    def test_unrelated_workflow_never_satisfies(self):
        runs = [ci_run(7, "completed", "success", path=".github/workflows/other.yml")]
        self.assertEqual(gate_module.ci_gate_decision(runs, SHA), "waiting")

    def test_no_runs_is_waiting(self):
        self.assertEqual(gate_module.ci_gate_decision([], SHA), "waiting")

    def test_newest_run_decides(self):
        runs = [ci_run(10, "completed", "success"), ci_run(11, "completed", "failure")]
        self.assertEqual(gate_module.ci_gate_decision(runs, SHA), "failed")


class ParseWorkflowRunsTests(unittest.TestCase):
    def test_parses_api_payload(self):
        payload = {"workflow_runs": [{"id": 1, "head_sha": SHA, "head_branch": "main",
                                      "event": "push", "path": WORKFLOW_PATH,
                                      "status": "completed", "conclusion": "success"}]}
        runs = gate_module.parse_workflow_runs(payload)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].conclusion, "success")

    def test_malformed_payload_fails_loudly(self):
        import gate

        with self.assertRaises(gate.GateError):
            gate.parse_workflow_runs({"nope": []})


class ResolveTagCommitTests(unittest.TestCase):
    def test_peels_tag_with_commit_revision(self):
        with mock.patch.object(gate_module, "run_git", return_value=SHA + "\n") as fake:
            self.assertEqual(gate_module.resolve_tag_commit("v0.1.0"), SHA)
        fake.assert_called_once_with(["rev-parse", "v0.1.0^{commit}"])

    def test_reachability_true_false_and_error(self):
        def run(*_args, **_kwargs):
            return subprocess.CompletedProcess([], 0)

        with mock.patch.object(gate_module.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            self.assertTrue(gate_module.commit_reachable_from_main(SHA))
        with mock.patch.object(gate_module.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
            self.assertFalse(gate_module.commit_reachable_from_main(SHA))
        with mock.patch.object(
            gate_module.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 128, stderr="boom"),
        ):
            with self.assertRaises(gate_module.GateError):
                gate_module.commit_reachable_from_main(SHA)


class GateMainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output_path = Path(self.tmp.name) / "github-output.txt"

    def run_gate(
        self,
        argv: list[str],
        transport: fakes.FakeTransport,
        *,
        cargo_version: str = "0.1.0",
        reachable: bool = True,
    ) -> tuple[int, str]:
        cargo_text = f'[package]\nname = "dattobcdr-mcp"\nversion = "{cargo_version}"\n'

        def fake_run_git(args: list[str]) -> str:
            if args[:1] == ["rev-parse"]:
                return SHA + "\n"
            if args[:1] == ["show"]:
                return cargo_text
            raise AssertionError(f"unexpected git call: {args}")

        with (
            mock.patch.object(gate_module, "run_git", side_effect=fake_run_git),
            mock.patch.object(
                gate_module, "commit_reachable_from_main", return_value=reachable
            ),
            mock.patch.object(sys, "argv", ["gate.py", *argv]),
            mock.patch.object(gate_module, "GitHubTransport") as transport_cls,
            mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(self.output_path)}),
        ):
            transport_cls.from_environment.return_value = transport
            code = gate_module.main()
        output = self.output_path.read_text() if self.output_path.exists() else ""
        return code, output

    def gate_argv(self, tag: str = "v0.1.0", timeout: int = 0) -> list[str]:
        return [
            "--repository", REPOSITORY,
            "--tag", tag,
            "--ci-timeout-seconds", str(timeout),
            "--poll-seconds", "1",
        ]

    def test_gate_passes_with_satisfied_ci(self):
        transport = fakes.FakeTransport()
        transport.on_json(
            "GET",
            f"/repos/{REPOSITORY}/actions/workflows/ci.yml/runs?head_sha={SHA}&event=push&per_page=100",
            (200, {"workflow_runs": [
                {"id": 1, "head_sha": SHA, "head_branch": "main", "event": "push",
                 "path": WORKFLOW_PATH, "status": "completed", "conclusion": "success"}
            ]}),
        )
        code, output = self.run_gate(self.gate_argv(), transport)
        self.assertEqual(code, 0)
        self.assertIn(f"sha={SHA}", output)
        self.assertIn("tag=v0.1.0", output)

    def test_gate_times_out_without_matching_ci(self):
        transport = fakes.FakeTransport()
        transport.on_json(
            "GET",
            f"/repos/{REPOSITORY}/actions/workflows/ci.yml/runs?head_sha={SHA}&event=push&per_page=100",
            (200, {"workflow_runs": []}),
        )
        code, _output = self.run_gate(self.gate_argv(), transport)
        self.assertEqual(code, 1)

    def test_gate_fails_when_ci_failed(self):
        transport = fakes.FakeTransport()
        transport.on_json(
            "GET",
            f"/repos/{REPOSITORY}/actions/workflows/ci.yml/runs?head_sha={SHA}&event=push&per_page=100",
            (200, {"workflow_runs": [
                {"id": 1, "head_sha": SHA, "head_branch": "main", "event": "push",
                 "path": WORKFLOW_PATH, "status": "completed", "conclusion": "failure"}
            ]}),
        )
        code, _output = self.run_gate(self.gate_argv(), transport)
        self.assertEqual(code, 1)

    def test_gate_rejects_version_mismatch(self):
        transport = fakes.FakeTransport()
        code, _output = self.run_gate(self.gate_argv(), transport, cargo_version="0.2.0")
        self.assertEqual(code, 1)

    def test_gate_rejects_unreachable_commit(self):
        transport = fakes.FakeTransport()
        code, _output = self.run_gate(self.gate_argv(), transport, reachable=False)
        self.assertEqual(code, 1)

    def test_gate_rejects_noncanonical_tag_before_git(self):
        calls: list[list[str]] = []

        def fake_run_git(args: list[str]) -> str:
            calls.append(args)
            return SHA + "\n"

        transport = fakes.FakeTransport()
        with (
            mock.patch.object(gate_module, "run_git", side_effect=fake_run_git),
            mock.patch.object(sys, "argv", ["gate.py", *self.gate_argv("v0.1.0-rc1")]),
            mock.patch.object(gate_module, "GitHubTransport") as transport_cls,
        ):
            transport_cls.from_environment.return_value = transport
            code = gate_module.main()
        self.assertEqual(code, 1)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
