"""Three deferred findings, fixed together.

1. **UTC/local month-boundary drift.** Every ledger day-key is written in UTC, but all 15 default `since`
   windows were built from `date.today()` — LOCAL. West of UTC the month boundary is wrong for 7-8 hours around
   the 1st, so `trust` / `close` / the leak check computed a residual that changed with the time of day and then
   self-corrected — the hardest possible bug to trust-debug. One helper (`config.month_start_utc`), used
   everywhere.
2. **Unpriced units estimated at $0 SILENTLY in the pre-spend path.** `_est_usd_images` / `_est_usd_speech`
   returned $0 on KeyError with no warning while their `_act_*` twins warned. That value feeds the CAP check, so
   an unpriced model could never trip a cap and the user learned only after the money was gone — backwards for a
   pre-spend gate.
3. **`--help` / `--version` didn't exist.** The module docstring (10 of 60+ commands) printed for every help
   request, every version request AND every typo, always exiting 1.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-deferred-fixes-")
import os, sys, tempfile, datetime

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-deferred-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

import io
import contextlib
import ast
import json
from pathlib import Path
from unittest.mock import patch
import spendguard
from spendguard import config, cli, gate

failures = 0
def check(label, cond):
    global failures
    ok = bool(cond)
    if not ok: failures += 1
    print(f"  [{'OK' if ok else 'FAIL'}] {label}")


print("-- 1. money windows are UTC, matching how day-keys are WRITTEN --")
utc_now = datetime.datetime.now(datetime.timezone.utc)
check("month_start_utc is the 1st of the UTC month", config.month_start_utc() == utc_now.strftime("%Y-%m-01"))
check("today_utc is the UTC date", config.today_utc() == utc_now.strftime("%Y-%m-%d"))
check("both are plain YYYY-MM-DD strings (what the ledger compares against)",
      len(config.month_start_utc()) == 10 and config.month_start_utc().endswith("-01"))
# The old scan had no exclusions: this exact local-month call is forbidden throughout the package.
LOCAL_MONTH_CALL_EXCLUSIONS = frozenset()  # No package module has a justified exception.
LOCAL_MONTH_FIRST_DAY = 1
local_month_calls = []
package_root = Path(next(iter(spendguard.__path__)))
for source_path in package_root.rglob("*.py"):
    if source_path.relative_to(package_root) in LOCAL_MONTH_CALL_EXCLUSIONS:
        continue
    for node in ast.walk(ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "replace" and isinstance(node.func.value, ast.Call)
                and isinstance(node.func.value.func, ast.Attribute)
                and node.func.value.func.attr == "today"
                and isinstance(node.func.value.func.value, ast.Name)
                and node.func.value.func.value.id == "date"
                and not node.func.value.args and not node.func.value.keywords
                and any(keyword.arg == "day" and isinstance(keyword.value, ast.Constant)
                        and keyword.value.value == LOCAL_MONTH_FIRST_DAY for keyword in node.keywords)):
            local_month_calls.append(f"{source_path.relative_to(package_root)}:{node.lineno}")
check(f"no local date.today().replace(day=1) calls in package: {local_month_calls}", not local_month_calls)
# Exercise each supported consumer below; scanning one source directory missed nested modules.
BOUNDARY_SENTINEL = "2042-03-01"
boundary_calls = []
saved_month_start_utc = config.month_start_utc
config.month_start_utc = lambda: boundary_calls.append(BOUNDARY_SENTINEL) or BOUNDARY_SENTINEL

from spendguard import ledger_sync, report, saas, signal, trust, workdone
from spendguard import budget, callio, conv, reconcile_anthropic

report.openai_by_day = lambda: ({}, 0)
reconcile_anthropic.cost_by_day = lambda since=None, strict_fetch=False, until=None: ({}, {})
gate.realtime_by_day = lambda since=None: ({}, {})
trust_result = trust.trust_report(with_server=False)
check("trust uses the shared UTC helper", trust_result["since"] == BOUNDARY_SENTINEL)

ledger_sync._provider_batch_by_day = lambda since: ({}, 0)
budget.by_day = lambda kind=None, since=None, exclude_reconciled=False: {}
budget.ledger_start = lambda kind=None: None
ledger_result = ledger_sync._compute()
check("ledger_sync uses the shared UTC helper", ledger_result["since"] == BOUNDARY_SENTINEL)

config.api_key = lambda name: None
report.admin_billed_realtime_total()
check("report uses the shared UTC helper", boundary_calls.count(BOUNDARY_SENTINEL) == 3)

saas.ready = lambda: (False, "isolated test")
saas_result = saas.crosscheck()
check("saas uses the shared UTC helper",
      boundary_calls.count(BOUNDARY_SENTINEL) == 4
      and set(saas_result) == {"error"} and bool(saas_result["error"]))

signal_db = callio._callio_db()
signal_db.execute("CREATE TABLE IF NOT EXISTS call_io (intent TEXT, model TEXT, batch TEXT, quality TEXT, "
                  "in_tok INTEGER, out_tok INTEGER, ts TEXT)")
signal_db.commit()
callio._callio_db = lambda: signal_db
signal.backfill = None
from spendguard import backfill
backfill._openai_rows = lambda: []
backfill._anthropic_rows = lambda: []
conv.batch_project_map = lambda: {}
signal._cancelled_billed = lambda bmap=None: {}
signal_result = signal.build_signals()
check("signal uses the shared UTC helper",
      boundary_calls.count(BOUNDARY_SENTINEL) == 5 and signal_result == [])

workdone._repos = lambda: {}
workdone_boundaries = []
workdone._batch_intents = lambda since: workdone_boundaries.append(since) or {}
workdone_result = workdone.build_workdone()
check("workdone uses the shared UTC helper",
      workdone_result == [] and workdone_boundaries == [BOUNDARY_SENTINEL])

budget.by_key = lambda since=None: {}
config._key_profile = lambda: None
with contextlib.redirect_stdout(io.StringIO()):
    cli_rc = cli._dispatch(["keys"])
check("cli uses the shared UTC helper",
      cli_rc == 0 and boundary_calls.count(BOUNDARY_SENTINEL) == 7)
check("LLM reconciliation source defaults to the UTC boundary",
      ledger_sync.LLMSource(conn={})._since == BOUNDARY_SENTINEL)
check("realtime reconciliation source defaults to the UTC boundary",
      ledger_sync.RealtimeSource(conn={})._since == BOUNDARY_SENTINEL)
config.month_start_utc = saved_month_start_utc
signal_db.close()

print("-- 2. an unpriced unit is LOUD in the pre-spend path (it feeds the cap check) --")
gate._unit_warned.clear()
buf = io.StringIO()
with contextlib.redirect_stderr(buf):
    model, usd = gate._est_usd_images({"model": "no-such-image-model-xyz", "n": 2})
check("estimate still returns $0 (never a guessed price)", usd == 0.0)
check("unpriced image is registered for warning",
      ("image", model) in gate._unit_warned and bool(buf.getvalue()))
gate._unit_warned.clear()
buf = io.StringIO()
with contextlib.redirect_stderr(buf):
    _m, usd2 = gate._est_usd_speech({"model": "no-such-tts-model-xyz", "input": "hello"})
check("tts estimate warns too", usd2 == 0.0 and ("tts_char", _m) in gate._unit_warned and bool(buf.getvalue()))
buf = io.StringIO()                                  # dedup: one warning per (kind, model), not per call
with contextlib.redirect_stderr(buf):
    gate._est_usd_speech({"model": "no-such-tts-model-xyz", "input": "hello"})
check("the warning is deduped per (kind, model) — not spam in a loop", buf.getvalue() == "")
gate._unit_warned.clear()
buf = io.StringIO()
from spendguard import pricing
pricing.UNIT_PRICES["image"]["test-priced-model"] = 0.04   # inject: the synced cache is absent in an isolated home
with contextlib.redirect_stderr(buf):
    _m, usd3 = gate._est_usd_images({"model": "test-priced-model", "n": 2})
check("a PRICED model estimates silently and correctly ($0.08 for 2)",
      abs(usd3 - 0.08) < 1e-9 and not buf.getvalue())

print("-- 3. --help / --version exist, exit 0, and cover the real surface --")
def run(args):
    b = io.StringIO()
    with contextlib.redirect_stdout(b):
        rc = cli.main(args)
    return rc, b.getvalue()

for flag in ("--help", "-h", "help"):
    rc, out = run([flag])
    check(f"`{flag}` exits 0 with the grouped surface", rc == 0 and out == cli.help_text() + "\n")
rc, out = run(["--version"])
version_output = io.StringIO()
with contextlib.redirect_stdout(version_output):
    version_rc = cli.cli_core_version([], "--version", ["--version"])
check("`--version` dispatches the version renderer", rc == version_rc == 0 and out == version_output.getvalue())
check("`-V` works too", run(["-V"])[0] == 0)
rc, out = run(["--commands"])
check("help lists many more than the old 10", rc == 0 and len(cli._all_commands()) >= 25)
from spendguard.capability_cli_help_generation import render_capability_cli_grouped_help
check("help renders the registry-backed grouped surface",
      cli.help_text() == render_capability_cli_grouped_help().rstrip())
check("help presents the full reference and deeper-surface notice",
      {"Not listed here: the deeper surface (bootstrap, insights, compare, experiment internals, tag, …).",
       "Full reference: https://docs.llmspendguard.com/CLI/  ·  every setting: `spendguard config`"}
      <= set(cli.help_text().splitlines()))

print("-- help can't drift from the dispatch: every advertised command must dispatch --")
from _script_checks import cli_dispatch_preserves_owner_call
from spendguard.capability_registry import CLI_COMMAND_BINDINGS
from spendguard.capability_registry import CLI_COMMAND_GRAMMARS
from spendguard.capability_cli_callable_generation import registered_callable_cli_commands
first_run_entries = {entry["name"]: entry["group"] for contract in CLI_COMMAND_GRAMMARS.values()
                     for entry in contract.get("help_entries", ())}
check("first-run commands belong to the start group",
      all(first_run_entries.get(command) == "start here" for command in ("scan", "run", "init", "doctor")))
from spendguard.capability_cli_help_generation import CAPABILITY_CLI_GROUPED_COMMAND_WIDTH
first_run_help_entries = [entry for contract in CLI_COMMAND_GRAMMARS.values()
                          for entry in contract.get("help_entries", ()) if entry["group"] == "start here"]
help_lines = cli.help_text().splitlines()
start_index = help_lines.index("start here:") if "start here:" in help_lines else -1
next_group_index = next((i for i in range(start_index + 1, len(help_lines)) if not help_lines[i]), len(help_lines))
check("first-run entries are rendered in their group",
      start_index >= 0 and all(
          f"  {entry['name']:<{CAPABILITY_CLI_GROUPED_COMMAND_WIDTH}} {entry['description']}"
          in help_lines[start_index + 1:next_group_index] for entry in first_run_help_entries))
callable_commands = registered_callable_cli_commands()
REQUIRED_PARAMETER_EXAMPLES = {
    "string": "example", "integer": 1, "number": 1.0,
    "boolean": True, "array": [], "object": {}, "null": None,
}
missing = []
for advertised_command in cli._all_commands():
    advertised_binding = CLI_COMMAND_BINDINGS.get(advertised_command)
    if advertised_binding is None:
        advertised_declaration = callable_commands.get(advertised_command)
        if advertised_declaration is None:
            missing.append(advertised_command)
            continue
        advertised_variant = advertised_declaration[1]
        advertised_arguments = []
        expected_arguments = {}
        public_names = {target: source for source, target in advertised_variant.parameter_renames.items()}
        for parameter in advertised_variant.parameters:
            if (not parameter.required
                    or any(surface == "CLI" for surface, _ in parameter.surface_restrictions)):
                continue
            public_name = public_names.get(parameter.name, parameter.name)
            value = (parameter.schema.enum[0] if parameter.schema.enum
                     else REQUIRED_PARAMETER_EXAMPLES[parameter.schema.type])
            if parameter.schema.type == "array" and getattr(parameter.schema.items, "type", None) == "string":
                value = [REQUIRED_PARAMETER_EXAMPLES["string"]]
                argument_value = value[0]
            else:
                argument_value = (str(value) if parameter.schema.type in {"string", "integer", "number"}
                                  else json.dumps(value))
            advertised_arguments.append("--" + public_name.replace("_", "-"))
            if not (parameter.schema.type == "boolean" and parameter.default is False):
                advertised_arguments.append(argument_value)
            if parameter.kind == "VAR_KEYWORD":
                expected_arguments.update(value)
            else:
                expected_arguments[public_name] = value
        with patch("spendguard.capability_surface_generation.invoke_capability_tool_variant",
                   return_value=0) as callable_owner_mock:
            advertised_result = cli._dispatch([advertised_command, *advertised_arguments])
            callable_owner_mock.assert_called_once_with(advertised_variant, expected_arguments)
            if advertised_result != 0:
                missing.append(advertised_command)
    elif not cli_dispatch_preserves_owner_call(
            advertised_command, advertised_binding.handler_ref, advertised_binding.invocation_policy,
            legacy_argv_prefix=advertised_binding.legacy_argv_prefix, command_arguments=[]):
        missing.append(advertised_command)
check(f"every command in the help table is really dispatched: {missing}", not missing)

print("-- a typo gets did-you-mean and exit 2 (not the old exit-1 docstring dump) --")
err = io.StringIO()
with contextlib.redirect_stderr(err), patch("difflib.get_close_matches", return_value=["reconcile"]) as suggestions:
    rc = cli.main(["reconcil"])
check("exit 2 consults suggestions", rc == 2 and suggestions.call_count == 1
      and suggestions.call_args.args == ("reconcil", cli._all_commands()))
check("suggestion output is rendered", err.getvalue() ==
      "unknown command 'reconcil' — did you mean: reconcile?\n`spendguard --help` lists every command.\n")

print(f"\n{'[FAIL]' if failures else 'OK'} test_deferred_fixes: {failures} failure(s)")
sys.exit(1 if failures else 0)
