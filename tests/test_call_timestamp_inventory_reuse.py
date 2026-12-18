"""Ensure inventory mutations reuse unchanged source analysis without hiding new bounds."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-call-timestamp-inventory-reuse-")

import ast
import copy
from collections import Counter
from unittest.mock import patch

import test_call_timestamp_routing_inventory as inventory


def test_call_timestamp_inventory_reuses_unchanged_functions():
    trees = [ast.parse(path.read_text()) for path in inventory.CALL_TIMESTAMP_MODULES]
    analyses = Counter()
    original = inventory.call_timestamp_strings

    def count_inventory_string_analysis(function, tree):
        analyses[function] += 1
        return original(function, tree)

    facts = {}
    with patch.object(inventory, "call_timestamp_strings", count_inventory_string_analysis):
        problems, _ = inventory.inspect_call_timestamp_inventory(trees, inventory.CALL_TIMESTAMP_REVIEW, facts)
        assert not problems
        unchanged = next(function for function, count in analyses.items() if count == 1)
        mutated = list(trees)
        mutated[0] = copy.copy(trees[0])
        mutated[0].body = list(trees[0].body)
        mutated[0].body.append(ast.parse('def inventory_reuse_probe():\n    return "SELECT 1 FROM calls WHERE ts >= ?"\n').body[0])
        problems, _ = inventory.inspect_call_timestamp_inventory(mutated, inventory.CALL_TIMESTAMP_REVIEW, facts)
        assert any("inventory_reuse_probe" in problem for problem in problems)
        assert analyses[unchanged] == 1


if __name__ == "__main__":
    test_call_timestamp_inventory_reuses_unchanged_functions()
