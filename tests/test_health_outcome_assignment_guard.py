"""Keep health outcome fields under the single cause-derived outcome function."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-health-outcome-guard-")

import ast
import inspect
import pathlib
import tempfile
import textwrap
import unittest

from spendguard import reliability
from spendguard.generate.execution import vendor_call
from spendguard.interface import cli, mcp_server
from spendguard.manage.admission import gate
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


def _health_independent_exit_or_label(tree):
    """Find literal exit decisions and printed overall health labels."""
    findings = []
    labels = {"OK", "WARN", "FAILED", "UNREVIEWED", "LIVE"}
    exit_parameters = {"exit_code", "returncode", "return_code", "exit_status", "status_code"}
    signatures = {}
    for function in ast.walk(tree):
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = function.args.posonlyargs + function.args.args
            signatures.setdefault(function.name, []).append([argument.arg for argument in arguments])

    def integer_choice(expression):
        if isinstance(expression, ast.Constant):
            return type(expression.value) is int
        if isinstance(expression, (ast.UnaryOp, ast.BoolOp, ast.IfExp, ast.BinOp)):
            return any(integer_choice(child) for child in ast.iter_child_nodes(expression))
        return False

    def contains_health_label(part):
        return (isinstance(part, ast.Constant) and isinstance(part.value, str)
                and any(word.strip(":[]()") in labels for word in part.value.split()))

    printed_names = {part.id for node in ast.walk(tree) if isinstance(node, ast.Call)
                     and isinstance(node.func, ast.Name) and node.func.id == "print"
                     for argument in node.args for part in ast.walk(argument) if isinstance(part, ast.Name)}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = node.value
            if value is not None:
                for target in targets:
                    if (isinstance(target, ast.Name) and ("exit" in target.id or target.id in exit_parameters)
                            and integer_choice(value)):
                        findings.append(("exit assignment", node.lineno))
                    if isinstance(target, ast.Name) and target.id in printed_names:
                        if any(contains_health_label(part) for part in ast.walk(value)):
                            findings.append(("label assignment", node.lineno))
        if isinstance(node, ast.Return) and node.value and integer_choice(node.value):
            findings.append(("return", node.lineno))
        if isinstance(node, ast.Call):
            function = node.func
            name = function.id if isinstance(function, ast.Name) else (
                function.attr if isinstance(function, ast.Attribute) else "")
            if name in {"exit", "SystemExit"} or name.endswith("_exit"):
                if node.args and (integer_choice(node.args[0]) or isinstance(node.args[0], ast.Constant)):
                    findings.append(("exit", node.lineno))
            for parameters in signatures.get(name, ()):
                offset = 1 if isinstance(function, ast.Attribute) and parameters[:1] in (["self"], ["cls"]) else 0
                for index, argument in enumerate(node.args):
                    if index + offset < len(parameters) and parameters[index + offset] in exit_parameters:
                        if integer_choice(argument):
                            findings.append(("positional exit argument", node.lineno))
            for keyword in node.keywords:
                if keyword.arg in exit_parameters and integer_choice(keyword.value):
                    findings.append(("exit argument", node.lineno))
            if name == "print":
                for argument in node.args:
                    if any(contains_health_label(part) for part in ast.walk(argument)):
                        findings.append(("label", node.lineno))
    return findings


class HealthOutcomeAssignmentGuardTests(unittest.TestCase):
    def test_health_surfaces_never_assign_derived_fields(self):
        module = ast.parse(inspect.getsource(reliability))
        for node in module.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name != "derive_health_outcome":
                self.assertEqual(_health_derived_field_writes(node), [], node.name)
                self.assertEqual(_health_independent_exit_or_label(node), [], node.name)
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
                self.assertEqual(_health_independent_exit_or_label(tree), [], name)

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

    def test_guard_rejects_independent_exit_codes_and_printed_labels(self):
        violations = (
            "def command():\n    return 2\n",
            "def command():\n    return -1\n",
            "def command():\n    return 2 if failed else 1\n",
            "def command():\n    return failed and 2 or 0\n",
            "def command():\n    return failed + 2\n",
            "def command():\n    sys.exit(failed and 2 or 0)\n",
            "def command():\n    sys.exit(1)\n",
            "def command():\n    sys.exit('failed')\n",
            "def command():\n    raise SystemExit(2)\n",
            "def command():\n    report(exit_code=1)\n",
            "def command():\n    report(exit_status=-1)\n",
            "def command():\n    returncode = 1\n    report(returncode)\n",
            "def report(exit_code): pass\ndef command():\n    report(1)\n",
            "class Writer:\n    def report(self, exit_code): pass\ndef command():\n    writer.report(1)\n",
            "def command():\n    probe_exit = 1\n    return probe_exit\n",
            "def command():\n    print('FAILED' if failed else 'OK')\n",
            "def command():\n    print('FAILED: health probe')\n",
            "def command():\n    label = 'FAILED' if failed else 'OK'\n    print(label)\n",
        )
        for source in violations:
            with self.subTest(source=source):
                self.assertTrue(_health_independent_exit_or_label(ast.parse(source)))
        self.assertEqual(_health_independent_exit_or_label(ast.parse(
            "def command():\n    print(result['label'])\n    return result['exit_code']\n")), [])
        self.assertEqual(_health_independent_exit_or_label(ast.parse(
            "def sample(count): pass\ndef command():\n    sample(1)\n")), [])

    def test_health_entrypoints_do_not_choose_exit_codes_or_labels(self):
        for function in (cli.cli_health_command, mcp_server._tool_health,
                         mcp_server.capability_health_operation, mcp_server.health_cli_exception_outcome,
                         mcp_server._health_operation_until_deadline, reliability.sweep,
                         lanes.probe, lanes._probe_lane_set, gate.control_gate_runtime,
                         gate._report_doctor_eval_judge_policy):
            tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
            self.assertEqual(_health_independent_exit_or_label(tree), [], function.__name__)

        lane_tree = ast.parse(textwrap.dedent(inspect.getsource(lanes.main)))
        probe_branches = [node for node in ast.walk(lane_tree) if isinstance(node, ast.If)
                          and any(isinstance(part, ast.Constant) and part.value == "lanes/--probe"
                                  for part in ast.walk(node.test))]
        self.assertTrue(probe_branches)
        for branch in probe_branches:
            self.assertEqual(_health_independent_exit_or_label(branch), [])

        dispatch_tree = ast.parse(textwrap.dedent(inspect.getsource(cli._dispatch)))
        doctor_branches = [node for node in ast.walk(dispatch_tree) if isinstance(node, ast.If)
                           and any(isinstance(part, ast.Constant) and part.value == "doctor"
                                   for part in ast.walk(node.test))]
        self.assertTrue(doctor_branches)
        for branch in doctor_branches:
            self.assertEqual(_health_independent_exit_or_label(branch), [])

    def test_scratch_health_handler_violations_are_rejected(self):
        source = textwrap.dedent(inspect.getsource(cli.cli_health_command))
        violations = ("return 2", "return failed and 2 or 0", "send(exit_code=1)", "send(exit_status=-1)", "sys.exit(1)",
                      "def send(exit_code): pass\n    send(1)",
                      "print('FAILED' if failed else 'OK')")
        with tempfile.TemporaryDirectory() as directory:
            scratch = pathlib.Path(directory) / "health_handler_copy.py"
            for violation in violations:
                with self.subTest(violation=violation):
                    scratch.write_text(source + "    " + violation + "\n", encoding="utf-8")
                    self.assertTrue(_health_independent_exit_or_label(ast.parse(scratch.read_text(encoding="utf-8"))))


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(HealthOutcomeAssignmentGuardTests)
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
