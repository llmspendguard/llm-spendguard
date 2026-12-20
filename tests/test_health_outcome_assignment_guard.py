"""Keep health outcome fields under the single cause-derived outcome function."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-health-outcome-guard-")

import ast
import inspect
import textwrap
import unittest

from spendguard import reliability
from spendguard.generate.execution import vendor_call
from spendguard.interface import cli, mcp_server
from spendguard.platform import lanes


_HEALTH_DERIVED_FIELDS = frozenset(("outcome", "status", "partial", "exit_code", "label"))


def _health_derived_field_writes(tree, *, allow_ledger_status=False):
    """Find literal health outcome fields assigned through dicts or subscripts."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            keys = {key.value for key in node.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)}
            ledger_record = allow_ledger_status and {"status", "line", "age_s"} <= keys
            found.extend((key.value, key.lineno) for key in node.keys
                         if isinstance(key, ast.Constant) and key.value in _HEALTH_DERIVED_FIELDS
                         and not (ledger_record and key.value == "status"))
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
            key = node.slice
            if isinstance(key, ast.Constant) and key.value in _HEALTH_DERIVED_FIELDS:
                found.append((key.value, node.lineno))
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if node.attr in _HEALTH_DERIVED_FIELDS:
                found.append((node.attr, node.lineno))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("update", "setdefault"):
            for keyword in node.keywords:
                if keyword.arg in _HEALTH_DERIVED_FIELDS:
                    found.append((keyword.arg, node.lineno))
            if node.func.attr == "setdefault" and node.args:
                key = node.args[0]
                if isinstance(key, ast.Constant) and key.value in _HEALTH_DERIVED_FIELDS:
                    found.append((key.value, node.lineno))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
            found.extend((keyword.arg, node.lineno) for keyword in node.keywords
                         if keyword.arg in _HEALTH_DERIVED_FIELDS)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("__setitem__", "__delitem__", "pop") and node.args:
                key = node.args[0]
                if isinstance(key, ast.Constant) and key.value in _HEALTH_DERIVED_FIELDS:
                    found.append((key.value, node.lineno))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in ("setattr", "delattr") and len(node.args) >= 2:
                key = node.args[1]
                if isinstance(key, ast.Constant) and key.value in _HEALTH_DERIVED_FIELDS:
                    found.append((key.value, node.lineno))
    return found


class HealthOutcomeAssignmentGuardTests(unittest.TestCase):
    def test_health_surfaces_never_assign_derived_fields(self):
        module = ast.parse(inspect.getsource(reliability))
        for node in module.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name != "derive_health_outcome":
                self.assertEqual(_health_derived_field_writes(node), [], node.name)
        for function in (mcp_server._tool_health, mcp_server.capability_health_operation,
                         mcp_server.health_cli_exception_outcome,
                         mcp_server._health_operation_until_deadline, mcp_server._cached_health_reconciliation_lines,
                         cli.cli_health_command, lanes.lane_auth_status, lanes.lanes_status,
                         lanes._collect_lane_status_row, lanes._record_probe, lanes.probe, lanes._probe_lane_set,
                         lanes._merge_codex_pool_health_snapshot, vendor_call._record_lane_metering_transition):
            tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
            self.assertEqual(_health_derived_field_writes(
                tree, allow_ledger_status=function is mcp_server._cached_health_reconciliation_lines), [], function.__name__)
        for module in (cli, mcp_server, lanes, vendor_call):
            for name, function in inspect.getmembers(module, inspect.isfunction):
                if function.__module__ != module.__name__ or not ("health" in name or "probe" in name):
                    continue
                tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
                self.assertEqual(_health_derived_field_writes(
                    tree, allow_ledger_status=function is mcp_server._cached_health_reconciliation_lines), [], name)

    def test_guard_rejects_independent_writes_and_accepts_serialization(self):
        prohibited = (
            'result = {"partial": True}', 'result.update({"status": "ok"})',
            'result["exit_code"] = 0', 'result.label = "OK"',
            'result = dict(outcome="ok")', 'result.setdefault("partial", False)',
            'result |= {"label": "OK"}', 'result.update(partial=True)', 'del result["status"]',
            'setattr(result, "status", "ok")', 'delattr(result, "label")',
            'result.__setitem__("partial", True)', 'result.__delitem__("outcome")', 'result.pop("exit_code")',
        )
        for source in prohibited:
            with self.subTest(source=source):
                self.assertTrue(_health_derived_field_writes(ast.parse(source)))
        serialization = '{key: result[key] for key in ("status", "partial", "exit_code", "label")}'
        self.assertEqual(_health_derived_field_writes(ast.parse(serialization)), [])
        ledger = '{"status": "cached", "line": line, "age_s": age}'
        self.assertEqual(_health_derived_field_writes(ast.parse(ledger), allow_ledger_status=True), [])


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(HealthOutcomeAssignmentGuardTests)
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
