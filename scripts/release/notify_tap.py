#!/usr/bin/env python3
# pattern: Imperative Shell
"""Notify the homebrew-tools tap that a verified release is published.

Sends the single enrolled repository_dispatch event with only the source
repository and tag; the tap re-fetches and re-verifies everything from the
authoritative release, so the payload is a hint, never an authority.

The GITHUB_TOKEN must be the short-lived GitHub App installation token
minted by the calling workflow.

Usage:

    python3 scripts/release/notify_tap.py \
        --tap-repository jakewimmer/homebrew-tools \
        --event-type homebrew-tools-release \
        --source-repository jakewimmer/dattobcdr-mcp --tag v0.1.0
"""

from __future__ import annotations

import argparse
import sys

from github_transport import GitHubApiError, GitHubTransport
from release_core import notification_problems


def main() -> int:
    """Validate the notification contract and POST the dispatch."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tap-repository", required=True, help="enrolled tap repository")
    parser.add_argument("--event-type", required=True, help="repository_dispatch event type")
    parser.add_argument("--source-repository", required=True, help="producing repository")
    parser.add_argument("--tag", required=True, help="published release tag (vX.Y.Z)")
    args = parser.parse_args()

    problems = notification_problems(
        args.tap_repository, args.event_type, args.source_repository, args.tag
    )
    if problems:
        for problem in problems:
            print(f"tap notification contract violation: {problem}", file=sys.stderr)
        return 1

    try:
        transport = GitHubTransport.from_environment()
        status, _payload = transport.request_json(
            "POST",
            f"/repos/{args.tap_repository}/dispatches",
            json_body={
                "event_type": args.event_type,
                "client_payload": {
                    "repository": args.source_repository,
                    "tag": args.tag,
                },
            },
        )
    except (GitHubApiError, OSError) as error:
        print(f"tap notification failed: {error}", file=sys.stderr)
        return 1
    if status != 204:
        print(f"tap notification failed with HTTP {status}", file=sys.stderr)
        return 1
    print(
        f"notified {args.tap_repository} ({args.event_type}) for "
        f"{args.source_repository}@{args.tag}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
