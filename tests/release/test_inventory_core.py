"""Unit tests for the pure cargo/nextest inventory parsing and comparison."""

from __future__ import annotations

import unittest

import _support  # noqa: F401

from inventory_core import (  # noqa: E402
    compare_inventories,
    parse_cargo_test_list,
    parse_cargo_test_targets,
    parse_nextest_list,
)


METADATA_JSON = """
{"packages": [{"name": "dattobcdr-mcp", "targets": [
  {"name": "dattobcdr_mcp", "kind": ["lib"]},
  {"name": "dattobcdr-mcp", "kind": ["bin"]},
  {"name": "client_wiremock", "kind": ["test"]},
  {"name": "diagnostic_logging", "kind": ["test"]}
]}]}
"""

NEXTEST_JSON = """
{"rust-build-meta": {}, "test-count": 3, "rust-suites": {
  "dattobcdr-mcp": {"kind": "lib", "binary-name": "dattobcdr_mcp",
    "testcases": {"a": {}, "b": {}}},
  "dattobcdr-mcp::bin/dattobcdr-mcp": {"kind": "bin", "binary-name": "dattobcdr-mcp",
    "testcases": {}},
  "dattobcdr-mcp::client_wiremock": {"kind": "test", "binary-name": "client_wiremock",
    "testcases": {"c": {}}}
}}
"""


class ParseCargoTestTargetsTests(unittest.TestCase):
    def test_returns_lib_bin_and_test_targets(self):
        self.assertEqual(
            parse_cargo_test_targets(METADATA_JSON),
            [
                ("bin", "dattobcdr-mcp"),
                ("lib", "dattobcdr_mcp"),
                ("test", "client_wiremock"),
                ("test", "diagnostic_logging"),
            ],
        )


class ParseCargoTestListTests(unittest.TestCase):
    def test_parses_listed_tests(self):
        output = "config_allowlist_precedence: test\npagination_bounds: test\n"
        self.assertEqual(
            parse_cargo_test_list(output),
            {"config_allowlist_precedence", "pagination_bounds"},
        )

    def test_ignores_summary_and_module_lines(self):
        output = "21 tests\nsome::module::path: test\n"
        self.assertEqual(parse_cargo_test_list(output), {"some::module::path"})


class ParseNextestListTests(unittest.TestCase):
    def test_parses_per_binary_suites(self):
        inventory = parse_nextest_list(NEXTEST_JSON)
        self.assertEqual(
            inventory,
            {
                "dattobcdr_mcp": {"a", "b"},
                "dattobcdr-mcp": set(),
                "client_wiremock": {"c"},
            },
        )

    def test_missing_suites_section_fails_loudly(self):
        with self.assertRaises(KeyError):
            parse_nextest_list("{}")


class CompareInventoriesTests(unittest.TestCase):
    def test_identical_inventories(self):
        cargo = {"lib": {"a", "b"}, "wiremock": {"c"}}
        diff = compare_inventories(cargo, cargo)
        self.assertTrue(diff.identical)
        self.assertEqual(diff.cargo_total, 3)
        self.assertIn("identical (3 tests)", diff.summary())

    def test_reports_cargo_only_and_nextest_only(self):
        diff = compare_inventories(
            {"lib": {"a", "b"}}, {"lib": {"b", "c"}, "extra": {"d"}}
        )
        self.assertFalse(diff.identical)
        self.assertEqual(diff.missing_in_nextest, {"lib": {"a"}})
        self.assertEqual(diff.missing_in_cargo, {"lib": {"c"}, "extra": {"d"}})


if __name__ == "__main__":
    unittest.main()
