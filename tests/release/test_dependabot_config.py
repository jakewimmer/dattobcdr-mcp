"""Dependabot configuration contract: schedule, cooldown, grouping, strategy."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import _support  # noqa: F401

CONFIG_PATH = Path(_support.REPO_ROOT) / ".github" / "dependabot.yml"


def config_text() -> str:
    return CONFIG_PATH.read_text(encoding="utf-8")


def update_blocks(text: str) -> dict[str, str]:
    """Split the updates list into ecosystem name -> block text."""
    blocks: dict[str, str] = {}
    current: str | None = None
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("- package-ecosystem:"):
            if current is not None:
                blocks[current] = "\n".join(lines)
            current = stripped.split(":", 1)[1].strip().strip('"')
            lines = []
            continue
        if current is not None:
            lines.append(line)
    if current is not None:
        blocks[current] = "\n".join(lines)
    return blocks


def group_types(block: str, group_name: str) -> list[str] | None:
    """Extract a group's update-types list, or None when absent."""
    match = re.search(
        re.escape(group_name) + r":\s*\n\s*update-types:\s*\n"
        r"((?:\s*- \"[\w-]+\"\s*\n?)+)",
        block,
    )
    if match is None:
        return None
    return re.findall(r"- \"([\w-]+)\"", match.group(1))


class DependabotConfigContractTests(unittest.TestCase):
    def setUp(self):
        self.text = config_text()
        self.blocks = update_blocks(self.text)

    def test_declares_version_two(self):
        self.assertRegex(self.text, r"(?m)^version:\s*2\s*$")

    def test_has_cargo_and_actions_ecosystems(self):
        self.assertEqual(set(self.blocks), {"cargo", "github-actions"})

    def test_common_policy_per_ecosystem(self):
        for name, block in self.blocks.items():
            with self.subTest(ecosystem=name):
                self.assertIn('interval: "weekly"', block)
                self.assertIn('day: "monday"', block)
                self.assertIn('time: "06:00"', block)
                self.assertIn('timezone: "Etc/UTC"', block)
                self.assertIn('target-branch: "main"', block)
                self.assertRegex(block, r"open-pull-requests-limit:\s*5")
                self.assertRegex(block, r"cooldown:\s*\n\s*default-days:\s*7")

    def test_cargo_uses_increase_strategy(self):
        self.assertRegex(self.blocks["cargo"], r"versioning-strategy:\s*increase")

    def test_minor_and_patch_grouped_separately_from_major(self):
        for prefix, ecosystem in (("cargo", "cargo"), ("actions", "github-actions")):
            block = self.blocks[ecosystem]
            with self.subTest(ecosystem=ecosystem):
                self.assertEqual(
                    group_types(block, f"{prefix}-minor-and-patch"),
                    ["minor", "patch"],
                    "minor/patch group must contain exactly minor and patch",
                )
                self.assertEqual(
                    group_types(block, f"{prefix}-major"),
                    ["major"],
                    "major group must contain exactly major",
                )

    def test_header_documents_security_update_exception(self):
        header = self.text.split("version: 2", 1)[0]
        self.assertIn("security", header.lower())
        self.assertIn("never delay security updates", header.lower())


if __name__ == "__main__":
    unittest.main()
