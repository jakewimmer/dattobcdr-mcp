#!/usr/bin/env python3
# pattern: Imperative Shell
"""Fail unless every mandatory CI job reported success.

The always-running aggregate CI job invokes this with one
"job-name=result" argument per mandatory dependency, so a failed,
cancelled, or skipped dependency can never produce a green aggregate
check: only the exact result "success" is accepted.

Usage:

    python3 scripts/ci/require_all_jobs_succeeded.py \
        "rust-checks=success" "windows-tests=success" "release-contracts=success"
"""

from __future__ import annotations

import sys

SATISFIED_RESULT = "success"


def parse_results(arguments: list[str]) -> dict[str, str]:
    """Parse "job-name=result" arguments into a mapping.

    Raises:
        ValueError: when no arguments are supplied, an argument is not
            exactly "job-name=result", or a job name repeats, so a
            malformed invocation fails loudly instead of silently checking
            fewer jobs.
    """
    if not arguments:
        raise ValueError("no job results were supplied")
    results: dict[str, str] = {}
    for argument in arguments:
        name, separator, result = argument.partition("=")
        if not separator or not name or not result:
            raise ValueError(f"expected 'job-name=result', got {argument!r}")
        if name in results:
            raise ValueError(f"job {name!r} appears more than once")
        results[name] = result
    return results


def unsatisfied_jobs(results: dict[str, str]) -> list[str]:
    """Return the job names whose result is not exactly "success"."""
    return sorted(
        name for name, result in results.items() if result != SATISFIED_RESULT
    )


def main(argv: list[str] | None = None) -> int:
    """Exit 0 only when every mandatory job result is success."""
    try:
        results = parse_results(list(sys.argv[1:] if argv is None else argv))
    except ValueError as error:
        print(f"invalid aggregate invocation: {error}", file=sys.stderr)
        return 2
    failed = unsatisfied_jobs(results)
    if failed:
        for name in failed:
            print(
                f"mandatory CI job {name!r} did not succeed "
                f"(result {results[name]!r}); aggregate check fails",
                file=sys.stderr,
            )
        return 1
    print(f"all {len(results)} mandatory CI jobs succeeded")
    return 0


if __name__ == "__main__":
    sys.exit(main())
