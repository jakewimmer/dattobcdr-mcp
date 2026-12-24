#!/usr/bin/env python3
# pattern: Imperative Shell
"""Verify cargo test and nextest report identical per-binary test inventories.

Orchestrates both runners' listing modes and delegates every parsing and
comparison decision to inventory_core, so the equality judgment is testable
without a Rust toolchain. Exits 0 when the inventories match; prints a diff
and exits 1 otherwise.

Usage (from the repository root):

    python3 scripts/test_inventory_parity.py
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from inventory_core import (  # noqa: E402
    assemble_cargo_inventory,
    compare_inventories,
    parse_cargo_test_targets,
    parse_nextest_list,
)


def run_cargo(args: list[str]) -> str:
    """Run a cargo command and return its stdout, failing fast on errors.

    Args:
        args: cargo subcommand and flags, without the leading "cargo".

    Returns:
        The command's stdout.

    Raises:
        SystemExit: when cargo exits nonzero, with the command and the last
            stderr line for actionable context.
    """
    try:
        completed = subprocess.run(
            ["cargo", *args], check=True, capture_output=True, text=True
        )
    except subprocess.CalledProcessError as error:
        stderr_lines = (error.stderr or "").strip().splitlines()
        detail = stderr_lines[-1] if stderr_lines else "<no stderr output>"
        raise SystemExit(
            f"cargo {' '.join(args)} failed with exit {error.returncode}: {detail}"
        ) from error
    return completed.stdout


def cargo_list_args(
    selection: tuple[str, str], locked: bool
) -> list[str]:
    """Build the `cargo test --list` argument vector for one target.

    Args:
        selection: (kind, name) pair from parse_cargo_test_targets.
        locked: whether to pass --locked so resolution matches CI.

    Returns:
        The argument list for run_cargo, ending in "-- --list".
    """
    kind, name = selection
    selector = {"lib": ("--lib",), "bin": ("--bin", name), "test": ("--test", name)}[kind]
    args = ["test", *selector]
    if locked:
        args.append("--locked")
    args.extend(["--", "--list"])
    return args


def main() -> int:
    """List with both runners and compare their inventories.

    Returns:
        0 when inventories are identical, 1 otherwise.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--no-locked",
        action="store_true",
        help="omit --locked (CI always runs with --locked; only for offline runs)",
    )
    args = parser.parse_args()
    locked = not args.no_locked

    metadata_args = ["metadata", "--no-deps", "--format-version", "1"]
    if locked:
        metadata_args.append("--locked")
    selections = parse_cargo_test_targets(run_cargo(metadata_args))

    outputs = {}
    for selection in selections:
        outputs[selection] = run_cargo(cargo_list_args(selection, locked))
    cargo_inventory = assemble_cargo_inventory(selections, outputs)

    nextest_args = ["nextest", "list", "--all-targets", "--message-format", "json"]
    if locked:
        nextest_args.append("--locked")
    nextest_inventory = parse_nextest_list(run_cargo(nextest_args))

    diff = compare_inventories(cargo_inventory, nextest_inventory)
    print(diff.summary())
    return 0 if diff.identical else 1


if __name__ == "__main__":
    sys.exit(main())
