#!/usr/bin/env python3
# pattern: Imperative Shell
"""Validate a pushed release tag before any build or publication work.

The gate binds the tag to an immutable commit SHA, requires the tag to
equal the Cargo package version, requires the commit to be reachable from
main, and requires a completed successful push-to-main run of the exact CI
workflow for that exact commit. It then emits "sha=" and "tag=" lines for
the calling workflow.

Usage:

    python3 scripts/release/gate.py \
        --repository jakewimmer/dattobcdr-mcp --tag v0.1.0
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

from github_transport import GitHubApiError, GitHubTransport
from release_core import (
    MAIN_BRANCH,
    WORKFLOW_PATH,
    CiRun,
    ReleaseContractError,
    ci_gate_decision,
    is_canonical_tag,
    parse_cargo_package_version,
    tag_matches_package_version,
)


class GateError(RuntimeError):
    """Raised when a gate requirement fails or cannot be evaluated."""


def run_git(args: list[str]) -> str:
    """Run a git command and return stdout, failing fast on errors.

    Raises:
        GateError: when git exits nonzero, with the last stderr line.
    """
    try:
        completed = subprocess.run(
            ["git", *args], check=True, capture_output=True, text=True
        )
    except subprocess.CalledProcessError as error:
        stderr_lines = (error.stderr or "").strip().splitlines()
        detail = stderr_lines[-1] if stderr_lines else "<no stderr output>"
        raise GateError(
            f"git {' '.join(args)} failed with exit {error.returncode}: {detail}"
        ) from error
    return completed.stdout


def resolve_tag_commit(tag: str) -> str:
    """Peel a tag to its commit SHA using the local object database."""
    return run_git(["rev-parse", f"{tag}^{{commit}}"]).strip()


def commit_reachable_from_main(sha: str) -> bool:
    """Return True when the commit is an ancestor of origin/main."""
    completed = subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, f"origin/{MAIN_BRANCH}"],
        capture_output=True,
        text=True,
    )
    if completed.returncode == 0:
        return True
    if completed.returncode == 1:
        return False
    detail = (completed.stderr or "").strip() or "<no stderr output>"
    raise GateError(f"git merge-base failed with exit {completed.returncode}: {detail}")


def parse_workflow_runs(payload: object) -> list[CiRun]:
    """Convert a workflow-runs API payload into CiRun records.

    Raises:
        GateError: when the payload shape is unexpected, so a partial
            response can never be mistaken for an empty run list.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
        raise GateError("workflow runs response has an unexpected shape")
    runs: list = []
    for entry in payload["workflow_runs"]:
        try:
            runs.append(
                CiRun(
                    id=int(entry["id"]),
                    head_sha=entry["head_sha"],
                    head_branch=entry["head_branch"],
                    event=entry["event"],
                    path=entry["path"],
                    status=entry["status"] or "",
                    conclusion=entry.get("conclusion"),
                )
            )
        except (KeyError, TypeError, ValueError) as error:
            raise GateError(f"workflow run entry is missing fields: {error}") from error
    return runs


def wait_for_ci(
    transport: GitHubTransport,
    repository: str,
    sha: str,
    timeout_seconds: int,
    poll_seconds: int,
) -> str:
    """Poll the CI gate decision until it resolves or the timeout elapses.

    Returns:
        "satisfied", "failed", or "waiting" (timeout) from ci_gate_decision.
    """
    path = (
        f"/repos/{repository}/actions/workflows/ci.yml/runs"
        f"?head_sha={sha}&event=push&per_page=100"
    )
    deadline = time.monotonic() + timeout_seconds
    while True:
        status, payload = transport.request_json("GET", path)
        if status != 200:
            raise GateError(f"fetching workflow runs failed with HTTP {status}")
        decision = ci_gate_decision(parse_workflow_runs(payload), sha)
        if decision in ("satisfied", "failed"):
            return decision
        if time.monotonic() >= deadline:
            return "waiting"
        time.sleep(poll_seconds)


def write_gate_outputs(sha: str, tag: str) -> None:
    """Emit sha= and tag= lines to $GITHUB_OUTPUT when set, else stdout."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        print(f"sha={sha}")
        print(f"tag={tag}")
        return
    with open(output_path, "a", encoding="utf-8") as handle:
        handle.write(f"sha={sha}\ntag={tag}\n")


def main() -> int:
    """Run every gate check and emit workflow outputs on success."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True, help="owner/name repository")
    parser.add_argument("--tag", required=True, help="pushed release tag (vX.Y.Z)")
    parser.add_argument(
        "--ci-timeout-seconds", type=int, default=600,
        help="how long to wait for a matching CI run before failing",
    )
    parser.add_argument("--poll-seconds", type=int, default=20, help="CI polling interval")
    args = parser.parse_args()

    try:
        if not is_canonical_tag(args.tag):
            raise GateError(f"tag {args.tag!r} is not a canonical vX.Y.Z release tag")
        sha = resolve_tag_commit(args.tag)
        manifest_text = run_git(["show", f"{sha}:Cargo.toml"])
        package_version = parse_cargo_package_version(manifest_text)
        if not tag_matches_package_version(args.tag, package_version):
            raise GateError(
                f"tag {args.tag!r} does not match the Cargo package version "
                f"({package_version!r} at {sha})"
            )
        if not commit_reachable_from_main(sha):
            raise GateError(f"commit {sha} is not reachable from origin/{MAIN_BRANCH}")
        transport = GitHubTransport.from_environment()
        decision = wait_for_ci(
            transport, args.repository, sha, args.ci_timeout_seconds, args.poll_seconds
        )
        if decision == "waiting":
            raise GateError(
                f"timed out after {args.ci_timeout_seconds}s waiting for a completed "
                f"successful push-to-main run of {WORKFLOW_PATH} for commit {sha}"
            )
        if decision == "failed":
            raise GateError(
                f"the main-branch CI run for commit {sha} failed; release is blocked"
            )
        write_gate_outputs(sha, args.tag)
        print(f"gate passed: tag {args.tag} -> commit {sha}, main-branch CI satisfied")
        return 0
    except (GateError, GitHubApiError, ReleaseContractError, OSError) as error:
        print(f"release gate failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
