# pattern: Functional Core
"""Pure parsing and comparison for the cargo/nextest test inventory check.

Both runners describe a test inventory as a mapping from test-binary name to
the set of test names that binary contains. This module converts each tool's
native output into that shape and reports the difference. It performs no I/O
so the comparison logic stays unit-testable without a Rust toolchain.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

TargetSelection = tuple[str, str]
"""A cargo test target: (selector kind, target name), e.g. ("lib", "dattobcdr_mcp")."""


@dataclass(frozen=True)
class InventoryDiff:
    """Difference between the cargo and nextest per-binary inventories."""

    cargo_total: int
    nextest_total: int
    missing_in_nextest: dict[str, set[str]] = field(default_factory=dict)
    missing_in_cargo: dict[str, set[str]] = field(default_factory=dict)

    @property
    def identical(self) -> bool:
        """True when both tools list exactly the same tests per binary."""
        return not self.missing_in_cargo and not self.missing_in_nextest

    def summary(self) -> str:
        """Human-readable one-line summary of the comparison."""
        if self.identical:
            return f"inventories identical ({self.cargo_total} tests)"
        parts = []
        for label, deltas in (
            ("cargo-only", self.missing_in_nextest),
            ("nextest-only", self.missing_in_cargo),
        ):
            for binary in sorted(deltas):
                tests = ", ".join(sorted(deltas[binary]))
                parts.append(f"{label} [{binary}]: {tests}")
        return "; ".join(parts)


def parse_cargo_test_targets(metadata_json: str) -> list[TargetSelection]:
    """Extract every testable cargo target from `cargo metadata` output.

    Returns (kind, name) pairs where kind is the `cargo test` selector for
    the target: "lib", "bin", or "test".

    Args:
        metadata_json: stdout of `cargo metadata --format-version 1`.

    Returns:
        Sorted (kind, name) pairs for every lib, bin, and integration-test
        target across all workspace packages.
    """
    document = json.loads(metadata_json)
    selections: list[TargetSelection] = []
    for package in document["packages"]:
        for target in package["targets"]:
            kinds = target["kind"]
            if "lib" in kinds:
                selections.append(("lib", target["name"]))
            elif "bin" in kinds:
                selections.append(("bin", target["name"]))
            elif "test" in kinds:
                selections.append(("test", target["name"]))
    return sorted(selections)


def parse_cargo_test_list(list_output: str) -> set[str]:
    """Parse `cargo test -- --list` output into the set of test names.

    Args:
        list_output: stdout of a `cargo test ... -- --list` run.

    Returns:
        Test names; harness summary lines without the ": test" suffix are
        ignored.
    """
    names: set[str] = set()
    for line in list_output.splitlines():
        name, separator, kind = line.strip().rpartition(": ")
        if separator and kind == "test":
            names.add(name)
    return names


def parse_nextest_list(list_output: str) -> dict[str, set[str]]:
    """Parse `cargo nextest list --message-format json` into per-binary sets.

    Args:
        list_output: stdout of the nextest lister (a single JSON document).

    Returns:
        Mapping from nextest binary-name (which equals the cargo target
        name) to the set of test names in that binary.

    Raises:
        KeyError: when the document lacks the rust-suites section, so a
            truncated or restructured listing fails loudly instead of
            comparing an empty inventory.
    """
    document = json.loads(list_output)
    inventory: dict[str, set[str]] = {}
    for suite in document["rust-suites"].values():
        inventory[suite["binary-name"]] = set(suite.get("testcases", {}))
    return inventory


def assemble_cargo_inventory(
    selections: list[TargetSelection],
    list_outputs: dict[TargetSelection, str],
) -> dict[str, set[str]]:
    """Combine per-target `cargo test --list` output into one inventory.

    Args:
        selections: targets returned by parse_cargo_test_targets.
        list_outputs: mapping from each selection to its lister stdout.

    Returns:
        Mapping from cargo target name to the set of test names.

    Raises:
        KeyError: when a selection has no captured output, so incomplete
            capture fails loudly rather than silently dropping a binary.
    """
    inventory: dict[str, set[str]] = {}
    for selection in selections:
        inventory[selection[1]] = parse_cargo_test_list(list_outputs[selection])
    return inventory


def compare_inventories(
    cargo: dict[str, set[str]], nextest: dict[str, set[str]]
) -> InventoryDiff:
    """Diff two per-binary inventories keyed by test-binary name.

    Args:
        cargo: inventory captured from `cargo test --list`.
        nextest: inventory captured from `cargo nextest list`.

    Returns:
        An InventoryDiff with binaries that have tests only on one side.
    """
    missing_in_nextest = {
        binary: tests - nextest.get(binary, set()) for binary, tests in cargo.items()
    }
    missing_in_cargo = {
        binary: tests - cargo.get(binary, set()) for binary, tests in nextest.items()
    }
    return InventoryDiff(
        cargo_total=sum(len(tests) for tests in cargo.values()),
        nextest_total=sum(len(tests) for tests in nextest.values()),
        missing_in_nextest={b: t for b, t in missing_in_nextest.items() if t},
        missing_in_cargo={b: t for b, t in missing_in_cargo.items() if t},
    )
