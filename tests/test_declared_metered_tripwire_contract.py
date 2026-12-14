"""Regression contracts for declared metered work and protected executors."""
from __future__ import annotations

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-declared-metered-tripwire-contract-")

import ast
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
from unittest.mock import patch

from spendguard import config
from test_protected_lane_leak_tripwire import (
    OTHER_EXECUTOR, OTHER_PROVIDER, PROTECTED_EXECUTOR, PROTECTED_PROVIDER,
    TEST_COST, TRIPWIRE_PATH, create_tripwire_ledger, tripwire, tripwire_row,
)

baseline_revision = os.environ.get("TRIPWIRE_BASELINE_REVISION")
baseline_path = os.environ.get("TRIPWIRE_BASELINE_SOURCE")
baseline_source = None
if baseline_revision or baseline_path:
    baseline_source = (Path(baseline_path).read_text() if baseline_path else subprocess.check_output(
        ["git", "show", f"{baseline_revision}:scripts/protected_lane_leak_tripwire.py"], text=True))
    tripwire = types.ModuleType("baseline_tripwire_for_contract")
    exec(compile(baseline_source, str(TRIPWIRE_PATH), "exec"), tripwire.__dict__)

DECLARED_INTENT = "example:declared-metered"
UNDECLARED_INTENT = "example:undeclared-metered"
DECLARATION = {"owner": "example-owner", "reason": "example-reason"}
PROBE_RATE = 2
WINDOW_HOURS = 3


def run_declared_metered_case(rows, declarations, hours=1):
    with tempfile.TemporaryDirectory(prefix="sg-declared-metered-") as directory:
        path = Path(directory) / "calls.sqlite"
        create_tripwire_ledger(path, rows)
        output, errors = io.StringIO(), io.StringIO()
        arguments = ["--protect-executor", PROTECTED_EXECUTOR, "--protect-provider", PROTECTED_PROVIDER,
                     "--hours", str(hours), "--ledger-path", str(path)]
        with patch.object(config, "declared_metered_workloads", return_value=declarations, create=True):
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                code = tripwire.main(arguments)
        return code, output.getvalue(), errors.getvalue()


def test_declared_metered_is_visible_and_clean():
    rows = [tripwire_row(provider=OTHER_PROVIDER, executor=OTHER_EXECUTOR),
            tripwire_row(provider=PROTECTED_PROVIDER, executor=None, intent=DECLARED_INTENT, cost=TEST_COST)]
    code, output, errors = run_declared_metered_case(rows, {DECLARED_INTENT: DECLARATION})
    assert code == tripwire.CLEAN_EXIT and not errors, (code, output, errors)
    assert "DECLARED METERED" in output and DECLARED_INTENT in output and "API $" in output, output
    assert str(TEST_COST) in output, output


def test_undeclared_metered_names_intent_and_declaration_command():
    rows = [tripwire_row(provider=PROTECTED_PROVIDER, executor=None, intent=UNDECLARED_INTENT, cost=TEST_COST)]
    code, output, errors = run_declared_metered_case(rows, {})
    assert code == tripwire.LEAK_EXIT and not errors, (code, output, errors)
    assert "UNDECLARED METERED" in output and UNDECLARED_INTENT in output, output
    assert "config" in output and "set" in output and "tripwire.declared_metered" in output, output
    assert "EXECUTOR LEAKS" in output and "0" in output, output


def test_declared_intent_never_exempts_executor():
    rows = [tripwire_row(provider=PROTECTED_PROVIDER, executor=PROTECTED_EXECUTOR, intent=DECLARED_INTENT)]
    code, output, errors = run_declared_metered_case(rows, {DECLARED_INTENT: DECLARATION})
    assert code == tripwire.LEAK_EXIT and not errors, (code, output, errors)
    assert "EXECUTOR LEAKS" in output and DECLARED_INTENT in output, output


def test_declared_rate_scales_with_window():
    declaration = {**DECLARATION, "rate_per_hour": PROBE_RATE}
    other = tripwire_row(provider=OTHER_PROVIDER, executor=OTHER_EXECUTOR)
    probe = tripwire_row(provider=PROTECTED_PROVIDER, executor=None, intent=DECLARED_INTENT)
    code, output, errors = run_declared_metered_case([other] + [probe] * (PROBE_RATE * WINDOW_HOURS),
                                                     {DECLARED_INTENT: declaration}, WINDOW_HOURS)
    assert code == tripwire.CLEAN_EXIT and not errors, (code, output, errors)
    assert "ceiling" in output.lower() and str(PROBE_RATE * WINDOW_HOURS) in output, output
    code, output, errors = run_declared_metered_case([other] + [probe] * (PROBE_RATE * WINDOW_HOURS + 1),
                                                     {DECLARED_INTENT: declaration}, WINDOW_HOURS)
    assert code == tripwire.LEAK_EXIT and not errors, (code, output, errors)


def test_tripwire_has_no_hardcoded_intent_literal():
    tree = ast.parse(baseline_source if baseline_source is not None else TRIPWIRE_PATH.read_text())
    # An intent has a fixed namespace separator; fixed-format parsing is mechanical.
    literals = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)
                and isinstance(node.value, str) and ":" in node.value and " " not in node.value]
    assert "spendguard:reliability-sweep" not in literals, literals




def test_printed_declaration_commands_preserve_every_intent():
    import json
    import shlex
    intents = (UNDECLARED_INTENT, DECLARED_INTENT + '.suffix')
    rows = [tripwire_row(provider=PROTECTED_PROVIDER, executor=None, intent=intent) for intent in intents]
    _, output, _ = run_declared_metered_case(rows, {})
    commands = [shlex.split(line.split('spendguard config set ', 1)[1])
                for line in output.splitlines() if 'spendguard config set ' in line]
    assert len(commands) == len(intents), output
    with tempfile.TemporaryDirectory(prefix='sg-remediation-') as directory:
        path = Path(directory) / 'config.json'
        environment = {**os.environ, 'SPENDGUARD_HOME': directory}
        executable = Path(sys.executable).parent / 'spendguard'
        for ordered in (commands, list(reversed(commands))):
            path.unlink(missing_ok=True)
            for key, raw in ordered:
                raw = raw.replace('REPLACE_WITH_OWNER', DECLARATION['owner']).replace(
                    'REPLACE_WITH_REASON', DECLARATION['reason'])
                for _ in range(2):
                    result = subprocess.run([str(executable), 'config', 'set', key, raw], env=environment,
                                            text=True, capture_output=True, check=False)
                    assert result.returncode == 0, (result.stdout, result.stderr)
            stored = json.loads(path.read_text())['tripwire']['declared_metered']
            assert all(stored.get(intent) == DECLARATION for intent in intents), stored


def test_declaration_placeholders_are_rejected():
    from spendguard.platform import setup
    rows = [tripwire_row(provider=PROTECTED_PROVIDER, executor=None, intent=UNDECLARED_INTENT)]
    _, output, _ = run_declared_metered_case(rows, {})
    import shlex
    line = next(line for line in output.splitlines() if 'spendguard config set ' in line)
    key, raw = shlex.split(line.split('spendguard config set ', 1)[1])
    with tempfile.TemporaryDirectory(prefix='sg-placeholder-') as directory:
        with patch.object(config, 'CONFIG_JSON', Path(directory) / 'config.json'):
            for value in (raw, raw.replace('REPLACE_WITH_OWNER', DECLARATION['owner']),
                          raw.replace('REPLACE_WITH_REASON', DECLARATION['reason'])):
                with contextlib.redirect_stdout(io.StringIO()):
                    assert setup.set_declared_configuration_value(key, value) != 0, value
                assert not config.CONFIG_JSON.exists()


if __name__ == "__main__":
    failures = []
    for test in (test_declared_metered_is_visible_and_clean,
                 test_undeclared_metered_names_intent_and_declaration_command,
                 test_declared_intent_never_exempts_executor,
                 test_declared_rate_scales_with_window,
                 test_tripwire_has_no_hardcoded_intent_literal,
                 test_printed_declaration_commands_preserve_every_intent,
                 test_declaration_placeholders_are_rejected):
        try:
            test()
            print(f"[OK] {test.__name__}")
        except AssertionError as error:
            failures.append(test.__name__)
            print(f"[FAIL] {test.__name__}: {error}")
    sys.exit(bool(failures))
