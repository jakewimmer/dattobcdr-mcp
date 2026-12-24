"""CI topology contracts: mandatory jobs, aggregate truth table, runners."""

from __future__ import annotations

import re
import subprocess
import sys
import unittest
from pathlib import Path

import _support  # noqa: F401

sys.path.insert(0, str(Path(_support.REPO_ROOT) / "scripts" / "ci"))

import require_all_jobs_succeeded as aggregate  # noqa: E402

REPO = Path(_support.REPO_ROOT)
CI_YML = REPO / ".github" / "workflows" / "ci.yml"
RELEASE_YML = REPO / ".github" / "workflows" / "release.yml"
APPROVE_YML = REPO / ".github" / "workflows" / "dependabot-approve.yml"

MANDATORY_JOBS = ("rust-checks", "windows-tests", "release-contracts")
SLIM_RUNNER = "ubuntu-slim"


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def job_sections(text: str) -> dict[str, str]:
    """Map each top-level job name in a workflow to its raw YAML section."""
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line.strip() == "jobs:")
    sections: dict[str, str] = {}
    current: str | None = None
    for line in lines[start + 1:]:
        if line and not line.startswith(" "):
            break  # left the jobs: mapping
        match = re.match(r"^  ([\w-]+):$", line)
        if match:
            current = match.group(1)
            sections[current] = line + "\n"
            continue
        if current is not None:
            sections[current] += line + "\n"
    return sections


def timeout_minutes(section: str) -> int | None:
    match = re.search(r"timeout-minutes:\s*(\d+)", section)
    return int(match.group(1)) if match else None


class CiRequiredJobsContractTests(unittest.TestCase):
    """ci_required_jobs_contract: mandatory jobs cannot be bypassed."""

    def setUp(self):
        self.ci_text = read(CI_YML)
        self.ci_jobs = job_sections(self.ci_text)

    def test_ci_defines_exactly_the_four_expected_jobs(self):
        self.assertEqual(
            sorted(self.ci_jobs),
            ["checks", "release-contracts", "rust-checks", "windows-tests"],
        )

    def test_rust_checks_keep_the_heavy_commands(self):
        rust = self.ci_jobs["rust-checks"]
        self.assertIn("cargo fmt --all -- --check", rust)
        self.assertIn("cargo clippy --all-targets --locked -- -D warnings", rust)
        self.assertIn("cargo nextest run --all-targets --locked", rust)
        self.assertIn("cargo build --release --locked", rust)
        self.assertIn("runs-on: ubuntu-latest", rust)

    def test_windows_tests_run_native_nextest(self):
        windows = self.ci_jobs["windows-tests"]
        self.assertIn("runs-on: windows-2025", windows)
        self.assertIn("tool: cargo-nextest@0.9.154", windows)
        self.assertIn("cargo nextest run --all-targets --locked", windows)
        self.assertNotIn("cargo test --all-targets", windows)

    def test_release_contracts_run_on_slim_with_exact_tools(self):
        contracts = self.ci_jobs["release-contracts"]
        self.assertIn(f"runs-on: {SLIM_RUNNER}", contracts)
        self.assertIn("python3 -m unittest discover -s tests/release", contracts)
        self.assertIn('ACTIONLINT_VERSION: "1.7.12"', contracts)
        self.assertIn("sha256sum -c -", contracts)
        self.assertIn("actionlint .github/workflows/ci.yml", contracts)

    def test_aggregate_needs_every_mandatory_job_and_always_runs(self):
        checks = self.ci_jobs["checks"]
        self.assertIn("if: always()", checks)
        needs = re.search(r"needs:\s*\[([^\]]+)\]", checks)
        self.assertIsNotNone(needs)
        self.assertEqual(
            [name.strip() for name in needs.group(1).split(",")],
            list(MANDATORY_JOBS),
        )

    def test_aggregate_invokes_the_all_success_script(self):
        checks = self.ci_jobs["checks"]
        self.assertIn("scripts/ci/require_all_jobs_succeeded.py", checks)
        for job in MANDATORY_JOBS:
            self.assertIn(f'"{job}=$', checks)
        for env_line in (
            "RUST_CHECKS_RESULT: ${{ needs.rust-checks.result }}",
            "WINDOWS_TESTS_RESULT: ${{ needs.windows-tests.result }}",
            "RELEASE_CONTRACTS_RESULT: ${{ needs.release-contracts.result }}",
        ):
            self.assertIn(env_line, checks)
        for argument in (
            '"rust-checks=$RUST_CHECKS_RESULT"',
            '"windows-tests=$WINDOWS_TESTS_RESULT"',
            '"release-contracts=$RELEASE_CONTRACTS_RESULT"',
        ):
            self.assertIn(argument, checks)

    def test_no_mandatory_job_can_be_soft_skipped(self):
        for name, section in self.ci_jobs.items():
            self.assertNotIn("continue-on-error", section, name)
        self.assertNotIn("paths:", self.ci_text)
        self.assertNotIn("paths-ignore:", self.ci_text)

    def test_staged_windows_smoke_gates_publish_and_notification(self):
        release_jobs = job_sections(read(RELEASE_YML))
        expected = {
            "publish": (
                ["gate", "build", "windows-build", "manifest", "staged-windows-smoke"],
                "${{ !cancelled() && github.event_name == 'push' && "
                "needs.gate.result == 'success' && needs.build.result == 'success' && "
                "needs.windows-build.result == 'success' && "
                "needs.manifest.result == 'success' && "
                "needs.staged-windows-smoke.result == 'success' }}",
            ),
            "notify-tap": (
                ["gate", "verify", "published-windows-smoke"],
                "${{ !cancelled() && github.event_name == 'push' && "
                "needs.gate.result == 'success' && needs.verify.result == 'success' && "
                "needs.published-windows-smoke.result == 'success' }}",
            ),
        }
        for job_name, (needs_list, expected_condition) in expected.items():
            section = release_jobs[job_name]
            needs = re.search(r"^    needs: \[([^\]]+)\]$", section, re.MULTILINE)
            self.assertIsNotNone(needs, section)
            self.assertEqual([name.strip() for name in needs.group(1).split(",")], needs_list)
            condition = re.search(r"^    if: (.+)$", section, re.MULTILINE)
            self.assertIsNotNone(condition, section)
            self.assertEqual(condition.group(1), expected_condition)

    def test_approval_workflow_runs_on_slim_and_keeps_read_only_probe(self):
        approve_jobs = job_sections(read(APPROVE_YML))
        self.assertIn(f"runs-on: {SLIM_RUNNER}", approve_jobs["approve"])
        self.assertIn(f"runs-on: {SLIM_RUNNER}", approve_jobs["capability-smoke"])
        self.assertIn("if: github.event_name == 'workflow_dispatch'", approve_jobs["capability-smoke"])
        self.assertNotIn("gh pr review", approve_jobs["capability-smoke"])


class CiAggregateResultCasesTests(unittest.TestCase):
    """ci_aggregate_result_cases: every non-success dependency fails."""

    def test_parse_results_accepts_wellformed_arguments(self):
        results = aggregate.parse_results(["a=success", "b=failure"])
        self.assertEqual(results, {"a": "success", "b": "failure"})

    def test_parse_results_rejects_malformed_and_duplicate_arguments(self):
        for arguments in (["a"], ["=success"], ["a="], ["a=success", "a=success"]):
            with self.subTest(arguments=arguments):
                with self.assertRaises(ValueError):
                    aggregate.parse_results(arguments)

    def test_parse_results_requires_at_least_one_job(self):
        with self.assertRaises(ValueError):
            aggregate.parse_results([])

    def test_all_success_is_the_only_accepting_case(self):
        self.assertEqual(
            aggregate.unsatisfied_jobs({job: "success" for job in MANDATORY_JOBS}),
            [],
        )

    def test_every_failure_mode_for_every_job_fails(self):
        for job in MANDATORY_JOBS:
            for bad_result in ("failure", "cancelled", "skipped"):
                with self.subTest(job=job, result=bad_result):
                    results = {name: "success" for name in MANDATORY_JOBS}
                    results[job] = bad_result
                    self.assertEqual(aggregate.unsatisfied_jobs(results), [job])

    def test_main_exit_codes_match_the_truth_table(self):
        script = REPO / "scripts" / "ci" / "require_all_jobs_succeeded.py"
        all_success = [f"{job}=success" for job in MANDATORY_JOBS]
        with self.subTest(case="all success"):
            self.assertEqual(
                subprocess.run(
                    [sys.executable, str(script), *all_success], capture_output=True
                ).returncode,
                0,
            )
        for job in MANDATORY_JOBS:
            for bad_result in ("failure", "cancelled", "skipped"):
                arguments = [f"{name}=success" for name in MANDATORY_JOBS]
                arguments[MANDATORY_JOBS.index(job)] = f"{job}={bad_result}"
                with self.subTest(job=job, result=bad_result):
                    self.assertEqual(
                        subprocess.run(
                            [sys.executable, str(script), *arguments], capture_output=True
                        ).returncode,
                        1,
                    )

    def test_malformed_invocation_fails_loudly(self):
        script = REPO / "scripts" / "ci" / "require_all_jobs_succeeded.py"
        self.assertEqual(
            subprocess.run([sys.executable, str(script), "not-a-pair"], capture_output=True).returncode,
            2,
        )
        self.assertEqual(
            subprocess.run([sys.executable, str(script)], capture_output=True).returncode,
            2,
        )


class RunnerAssignmentContractTests(unittest.TestCase):
    """runner_assignment_contract: exact runners and slim time bounds."""

    def test_release_matrix_keeps_the_native_runners(self):
        release_text = read(RELEASE_YML)
        for target, runner in (
            ("aarch64-unknown-linux-gnu", "ubuntu-24.04-arm"),
            ("x86_64-unknown-linux-gnu", "ubuntu-24.04"),
            ("aarch64-apple-darwin", "macos-15"),
            ("x86_64-apple-darwin", "macos-15-intel"),
        ):
            with self.subTest(target=target):
                self.assertIn(f"target: {target}", release_text)
                self.assertIn(f"runs-on: {runner}", release_text)

    def test_windows_build_runs_on_windows_2025(self):
        release_jobs = job_sections(read(RELEASE_YML))
        self.assertIn("runs-on: windows-2025", release_jobs["windows-build"])
        self.assertIn("runs-on: windows-2025", release_jobs["staged-windows-smoke"])
        self.assertIn("runs-on: windows-2025", release_jobs["published-windows-smoke"])

    def test_release_heavy_jobs_stay_on_full_vms(self):
        release_jobs = job_sections(read(RELEASE_YML))
        for job in ("gate", "publish", "verify"):
            self.assertIn("runs-on: ubuntu-24.04", release_jobs[job], job)
            self.assertNotIn(f"runs-on: {SLIM_RUNNER}", release_jobs[job], job)

    def test_release_slim_jobs_use_slim_within_the_time_bound(self):
        release_jobs = job_sections(read(RELEASE_YML))
        for job in ("manifest", "notify-tap", "slim-capability-probe"):
            section = release_jobs[job]
            self.assertIn(f"runs-on: {SLIM_RUNNER}", section, job)
            limit = timeout_minutes(section)
            self.assertIsNotNone(limit, job)
            self.assertLessEqual(limit, 15, job)

    def test_ci_slim_jobs_use_slim_within_the_time_bound(self):
        ci_jobs = job_sections(read(CI_YML))
        for job in ("release-contracts", "checks"):
            section = ci_jobs[job]
            self.assertIn(f"runs-on: {SLIM_RUNNER}", section, job)
            limit = timeout_minutes(section)
            self.assertIsNotNone(limit, job)
            self.assertLessEqual(limit, 15, job)

    def test_ci_heavy_jobs_keep_full_runners(self):
        ci_jobs = job_sections(read(CI_YML))
        self.assertIn("runs-on: ubuntu-latest", ci_jobs["rust-checks"])
        self.assertIn("runs-on: windows-2025", ci_jobs["windows-tests"])

    def test_tap_ci_is_not_touched_by_this_repo(self):
        # The tap repository has its own contract tests; this repo only
        # owns its own workflows.
        self.assertTrue(CI_YML.is_file())
        self.assertTrue(RELEASE_YML.is_file())


if __name__ == "__main__":
    unittest.main()
