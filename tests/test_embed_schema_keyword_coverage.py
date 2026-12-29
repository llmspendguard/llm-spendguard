"""Guard the embedding schemas against constraints the local checker ignores."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-embed-schema-keyword-coverage-")

import ast
import copy
import inspect
import textwrap
import unittest

from spendguard.generate.execution.embed_batch_row_validation import EMBED_BATCH_ROW_SCHEMAS
from spendguard.generate.work_integrity.output_contract import _check_schema, _check_schema_node

_MUTATED_KEYWORD = "finite"


def embed_checker_accessed_keywords():
    """Read keyword accesses from the checker's actual implementation, not a parallel list."""
    trees = [ast.parse(textwrap.dedent(inspect.getsource(checker)))
             for checker in (_check_schema, _check_schema_node)]
    keywords = set()
    for node in (node for tree in trees for node in ast.walk(tree)):
        key = None
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "schema"
                and node.func.attr == "get" and node.args):
            key = node.args[0]
        elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "schema":
            key = node.slice
        elif isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            if isinstance(node.comparators[0], ast.Name) and node.comparators[0].id == "schema":
                key = node.left
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            keywords.add(key.value)
    return keywords


def validate_embed_schema_keyword_coverage(schemas):
    supported = embed_checker_accessed_keywords()
    pending = list(schemas.values())
    while pending:
        schema = pending.pop()
        unexpected = set(schema) - supported
        if unexpected:
            raise AssertionError(f"Schema keywords not enforced by checker: {sorted(unexpected)}")
        pending.extend(schema.get("properties", {}).values())
        for key in ("items", "additionalProperties"):
            if isinstance(schema.get(key), dict):
                pending.append(schema[key])


class EmbedSchemaKeywordCoverageTests(unittest.TestCase):
    def test_every_schema_keyword_is_checked(self):
        validate_embed_schema_keyword_coverage(EMBED_BATCH_ROW_SCHEMAS)

    def test_unchecked_keyword_mutation_fails(self):
        mutated = copy.deepcopy(EMBED_BATCH_ROW_SCHEMAS)
        mutated["success"]["properties"]["custom_id"][_MUTATED_KEYWORD] = True
        with self.assertRaisesRegex(AssertionError, _MUTATED_KEYWORD):
            validate_embed_schema_keyword_coverage(mutated)


if __name__ == "__main__":
    unittest.main(verbosity=2)
