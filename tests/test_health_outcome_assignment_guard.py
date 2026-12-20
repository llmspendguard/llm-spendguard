"""Keep health outcome fields under the single cause-derived outcome function."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-health-outcome-guard-")

import ast
import inspect
import pathlib
import tempfile
import textwrap
import unittest
from unittest.mock import patch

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


def _health_independent_exit_or_label(tree, *, strict_exit=True, strict_sys_exit=False, allow_status_delegate=False):
    """Find literal exit decisions and printed overall health labels."""
    findings = []
    labels = {"OK", "WARN", "FAILED", "UNREVIEWED", "LIVE"}
    exit_parameters = {"exit_code", "returncode", "return_code", "exit_status", "status_code"}
    signatures = {}
    bindings = {}
    for function in ast.walk(tree):
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = function.args.posonlyargs + function.args.args
            signatures.setdefault(function.name, []).append([argument.arg for argument in arguments])

    for assignment in ast.walk(tree):
        if isinstance(assignment, (ast.Assign, ast.AnnAssign)):
            targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    bindings.setdefault(target.id, []).append(assignment.value)

    outcome_mutations = {call.args[0].id for call in ast.walk(tree)
                         if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                         and call.func.id == "sweep_outcome" and call.args and isinstance(call.args[0], ast.Name)}

    def outcome_mapping(expression, seen=frozenset()):
        if isinstance(expression, ast.Call):
            function = expression.func
            name = function.id if isinstance(function, ast.Name) else (
                function.attr if isinstance(function, ast.Attribute) else "")
            return name in {"derive_health_outcome", "sweep", "_tool_health", "health_cli_exception_outcome"}
        if isinstance(expression, ast.Name) and expression.id not in seen:
            if expression.id in outcome_mutations:
                return True
            values = bindings.get(expression.id, ())
            return bool(values) and all(outcome_mapping(value, seen | {expression.id}) for value in values)
        return False

    def outcome_exit(expression, seen=frozenset()):
        if isinstance(expression, ast.Subscript):
            return (isinstance(expression.slice, ast.Constant) and expression.slice.value == "exit_code"
                    and outcome_mapping(expression.value))
        if allow_status_delegate and isinstance(expression, ast.Call):
            return ast.unparse(expression) == "cli_core_status(rest, cmd, argv)"
        if isinstance(expression, ast.Name) and expression.id not in seen:
            values = bindings.get(expression.id, ())
            return bool(values) and all(outcome_exit(value, seen | {expression.id}) for value in values)
        return False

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
        if isinstance(node, ast.Return) and ((strict_exit and not outcome_exit(node.value))
                                             or (not strict_exit and node.value and integer_choice(node.value))):
            findings.append(("return", node.lineno))
        if isinstance(node, ast.Call):
            function = node.func
            name = function.id if isinstance(function, ast.Name) else (
                function.attr if isinstance(function, ast.Attribute) else "")
            if name in {"exit", "SystemExit"} or name.endswith("_exit"):
                strict_call = strict_exit or (strict_sys_exit and name in {"exit", "SystemExit"})
                if ((strict_call and (len(node.args) != 1 or not outcome_exit(node.args[0])))
                        or (not strict_call and node.args and
                            (integer_choice(node.args[0]) or isinstance(node.args[0], ast.Constant)))):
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
                self.assertEqual(_health_independent_exit_or_label(node, strict_exit=False, strict_sys_exit=True), [], node.name)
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
                self.assertEqual(_health_independent_exit_or_label(tree, strict_exit=False, strict_sys_exit=True), [], name)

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
            "def command():\n    result = derive_health_outcome(causes)\n"
            "    print(result['label'])\n    return result['exit_code']\n")), [])
        self.assertEqual(_health_independent_exit_or_label(ast.parse(
            "def sample(count): pass\ndef command():\n    sample(1)\n")), [])

    def test_health_entrypoints_do_not_choose_exit_codes_or_labels(self):
        for function in (cli.cli_health_command, mcp_server._tool_health,
                         mcp_server.capability_health_operation, mcp_server.health_cli_exception_outcome,
                         mcp_server._health_operation_until_deadline, reliability.sweep,
                         lanes.probe, lanes._probe_lane_set, gate.control_gate_runtime,
                         gate._report_doctor_eval_judge_policy):
            tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
            self.assertEqual(_health_independent_exit_or_label(
                tree, strict_exit=function in (cli.cli_health_command, gate.control_gate_runtime),
                strict_sys_exit=True), [], function.__name__)

        reliability_tree = ast.parse(textwrap.dedent(inspect.getsource(reliability.main)))
        self.assertEqual(_health_independent_exit_or_label(reliability_tree), [])

        lane_tree = ast.parse(textwrap.dedent(inspect.getsource(lanes.main)))
        self.assertEqual(_health_independent_exit_or_label(lane_tree.body[0].body[-1]), [])
        probe_branches = [node for node in ast.walk(lane_tree) if isinstance(node, ast.If)
                          and any(isinstance(part, ast.Constant) and part.value == "lanes/--probe"
                                  for part in ast.walk(node.test))]
        self.assertTrue(probe_branches)
        for branch in probe_branches:
            self.assertEqual(_health_independent_exit_or_label(branch), [])

        estimate_branches = [node for node in ast.walk(lane_tree) if isinstance(node, ast.If)
                             and any(isinstance(part, ast.Constant) and part.value == "lanes/--estimate"
                                     for part in ast.walk(node.test))
                             and any(isinstance(part, ast.Return) for part in ast.walk(node))]
        self.assertTrue(estimate_branches)
        for branch in estimate_branches:
            self.assertEqual(_health_independent_exit_or_label(branch), [])

        dispatch_tree = ast.parse(textwrap.dedent(inspect.getsource(cli._dispatch)))
        doctor_branches = [node for node in ast.walk(dispatch_tree) if isinstance(node, ast.If)
                           and any(isinstance(part, ast.Constant) and part.value == "doctor"
                                   for part in ast.walk(node.test))]
        self.assertTrue(doctor_branches)
        self.assertIs(gate._cli, gate.control_gate_runtime)
        status_tree = ast.parse(textwrap.dedent(inspect.getsource(cli.cli_core_status)))
        self.assertEqual([ast.unparse(node.value) for node in ast.walk(status_tree) if isinstance(node, ast.Return)],
                         ["gate._cli(cmd, live=registered_cli_option_token('doctor+status/--live') in rest)"])
        for branch in doctor_branches:
            self.assertEqual(_health_independent_exit_or_label(branch, strict_exit=False), [])
            self.assertEqual(_health_independent_exit_or_label(branch, allow_status_delegate=True), [])

    def test_probe_branch_enforces_outcome_exit_allowlist(self):
        original_getsource = inspect.getsource
        source = original_getsource(lanes.main)
        marker = "    if registered_cli_option_token('lanes/--probe') in argv:\n"
        self.assertIn(marker, source)
        mutated = source.replace(marker, marker + "        return bool(failed)\n", 1)
        def source_with_probe_violation(function):
            return mutated if function is lanes.main else original_getsource(function)
        with patch.object(inspect, "getsource", side_effect=source_with_probe_violation):
            with self.assertRaises(AssertionError):
                self.test_health_entrypoints_do_not_choose_exit_codes_or_labels()

    def test_scratch_health_handler_violations_are_rejected(self):
        source = textwrap.dedent(inspect.getsource(cli.cli_health_command))
        violations = ("return 2", "return failed and 2 or 0", "return failed", "return int(failed)",
                      "send(exit_code=1)", "send(exit_status=-1)", "sys.exit(1)", "sys.exit(failed)", "sys.exit(int(failed))",
                      "def send(exit_code): pass\n    send(1)",
                      "print('FAILED' if failed else 'OK')")
        with tempfile.TemporaryDirectory() as directory:
            scratch = pathlib.Path(directory) / "health_handler_copy.py"
            for violation in violations:
                with self.subTest(violation=violation):
                    scratch.write_text(source + "    " + violation + "\n", encoding="utf-8")
                    self.assertTrue(_health_independent_exit_or_label(ast.parse(scratch.read_text(encoding="utf-8"))))

    def test_exit_allowlist_rejects_non_outcome_values(self):
        for expression in ("1", "failed and 1 or 0", "failed", "int(failed)"):
            for statement in (f"return {expression}", f"sys.exit({expression})"):
                with self.subTest(statement=statement):
                    tree = ast.parse(f"def command():\n    failed = True\n    {statement}\n")
                    self.assertTrue(_health_independent_exit_or_label(tree))
                    if statement.startswith("sys.exit"):
                        self.assertTrue(_health_independent_exit_or_label(tree, strict_exit=False, strict_sys_exit=True))
        for statement in ("return result['exit_code']", "sys.exit(code)"):
            tree = ast.parse(f"def command():\n    result = derive_health_outcome(causes)\n"
                             f"    code = result['exit_code']\n    {statement}\n")
            self.assertEqual(_health_independent_exit_or_label(tree), [])
        overwritten = ast.parse("def command():\n    result = derive_health_outcome(causes)\n"
                                "    code = result['exit_code']\n    code = failed\n    return code\n")
        self.assertTrue(_health_independent_exit_or_label(overwritten))
        invented = ast.parse("def command():\n    result = {'exit_code': 0}\n    return result['exit_code']\n")
        self.assertTrue(_health_independent_exit_or_label(invented))


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(HealthOutcomeAssignmentGuardTests)
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
