"""Defects found by a 4-vendor review and confirmed by two independent validators, each with a guard.

WHY THIS FILE EXISTS. A fix without a test is a fix that comes back — that is how `_MARKER_MODELS` sat
defined-and-unreferenced and how output_cap's measured rung could never fire. Every entry below was:
found by 2+ vendors independently, then confirmed by BOTH opus and gpt-5.5 reading the real source. The
gate was itself checked with a negative control: a fabricated defect against code that explicitly guards
the case was rejected by both validators, each citing the guard by line.

The pattern in the first two is worth naming: BOTH are the project's core invariant violated inside the
code written to enforce it. That is not irony, it is the reason external review is worth paying for — the
author is the last person able to see it.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reviewed-defects-stay-fixed-")
import contextlib
import datetime
import io
import os
import pathlib
import sys
import tempfile
from unittest.mock import patch

REVIEWED_CATALOG_CORRUPTION = b'{"models": {"existing-model": {"id": "existing-model"}}, BROKEN'
REVIEWED_CATALOG_MODEL = "reviewed-catalog-write-probe"
REVIEWED_CATALOG_PROVIDER = "reviewed-catalog-provider"
REVIEWED_CATALOG_SOURCE = "owner-supplied reviewed-defect fixture"
REVIEWED_CATALOG_INPUT_RATE = 2.0
REVIEWED_CATALOG_OUTPUT_RATE = 4.0
REVIEWED_CATALOG_VERIFIED = datetime.datetime.now(datetime.timezone.utc).date().isoformat()

# ISOLATE BEFORE IMPORTING ANYTHING. This file writes through spendguard's own paths, and on 2026-08-10 a
# check added here overwrote the user's real ~/.spendguard/config.json — 9KB of settings replaced by a
# 26-byte probe value, silently, with the suite still green. The package resolves its paths AT IMPORT, so
# the redirect has to happen before the first `from spendguard import ...` below, not after.
if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-reviewed-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from spendguard import expected_output as eo, reconcile
from spendguard import fleet as reviewed_fleet

failures = []


from functools import partial
from _script_checks import record_script_check
check = partial(record_script_check, failures, record_before_print=True)


def test_expected_output_never_returns_a_SILENT_zero():
    """expected_output.py:79 — 2 vendors, both validators, HIGH.

    warn_unknown() existed, said "an estimate that silently treats unknown output as ZERO is the bug this
    module exists to end", and expect() returned the zero WITHOUT EVER CALLING IT. The module that forbids
    silent zeros was producing one."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        n, basis = eo.expect("a-model-that-cannot-possibly-be-priced-xyz")
    check("the unknown path still returns a number a caller can do arithmetic with", n == 0)
    check("...and NAMES itself unknown", basis == "unknown", basis)
    check("...and is NOT silent about it", bool(err.getvalue().strip()),
          "returning 0 quietly is the exact failure this module was written to prevent")


def test_a_measured_provider_total_of_zero_is_not_treated_as_absence():
    """reconcile.py:63 — 2 vendors, both validators.

    `if not truth_total: return None` swallowed 0.0 four lines below a docstring promising that a failed
    fetch never reads as "$0 / 100% covered". A provider that billed NOTHING while we attribute spend to it
    is the loudest leak there is, and it was the quietest."""
    msg = reconcile.residual_warning(0.0, 12.50)
    check("truth=$0 with $12.50 attributed WARNS", bool(msg), repr(msg))
    check("zero provider truth preserves the measured residual", reconcile.residual(0.0, 12.50) == -12.50)
    check("truth=$0 with $0 attributed stays quiet — nothing is wrong there",
          reconcile.residual_warning(0.0, 0.0) is None)
    check("truth=None (fetch FAILED) is still distinct from truth=0 (provider billed nothing)",
          reconcile.residual(None, 12.50) is None and
          bool(reconcile.residual_warning(None, 12.50)),
          "an unreadable bill and a zero bill are different facts and must not share a message")


def test_missing_pipx_is_named_without_discarding_path_inventory():
    with tempfile.TemporaryDirectory() as temporary:
        workspace = pathlib.Path(temporary)
        target = workspace / "target"
        target.mkdir()
        root = workspace / "alias"
        root.symlink_to(target, target_is_directory=True)
        interpreter = root / "python"
        check("discovery fixture preserves an unresolved symlink", interpreter.absolute() != interpreter.resolve())
        launcher = root / "spendguard"
        interpreter.touch()
        launcher.write_text(f"#!{interpreter}\n")
        with patch.dict(os.environ, {reviewed_fleet.FLEET_TEST_ISOLATION_ENV: ""}), patch.object(
                reviewed_fleet.subprocess, "run", side_effect=FileNotFoundError("pipx unavailable fixture")):
            discovery = reviewed_fleet.discover_host_spendguard_installations(cli_paths=[launcher])
        check("missing pipx is a named inventory gap",
              discovery["gaps"][0]["source"] == reviewed_fleet.FLEET_PIPX_INVENTORY_SOURCE)
        check("PATH inventory survives missing pipx",
              discovery["installations"][0]["python_executable"] == str(interpreter.absolute()))


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    

# ══════════════════════════════════════════════════════════════════════════════════════════════════
# WAVE 1, the singletons. Each was confirmed by both validators reading the real source.
# ══════════════════════════════════════════════════════════════════════════════════════════════════
from spendguard import cascade, callio, close, output_contract          # noqa: E402

print("\n-- nothing tried is not something tried (cascade) --")
# An empty ladder skipped the loop and returned n_tried=1 with output='' — shaped exactly like a model
# answering with an empty string, which is a completely different event.
_r = cascade.cascade("hi", [], intent=None, _caller=lambda m, p: (0.0, "x"))
check("an empty ladder reports n_tried=0, not 1", _r["n_tried"] == 0)
check("...and output is None, not '' (which reads as an empty answer)", _r["output"] is None)
check("...and it says WHY rather than returning a bare shape", bool(_r.get("why")))

# A rung that RAISES is a rung that failed, and escalating past a failure is what a cascade is for.
_calls = []
def _flaky(m, p):
    _calls.append(m)
    if m == "cheap":
        raise TimeoutError("cheap model timed out")
    return (0.01, "answer from " + m)
_r = cascade.cascade("hi", ["cheap", "strong"], verify=lambda p, o: True, _caller=_flaky)
check("a rung that raises escalates instead of killing the run", _r["model"] == "strong", str(_r))
check("...and the failure is RECORDED, not swallowed", bool(_r.get("errors")), str(_r.get("errors")))
check("...and both rungs were actually attempted", _calls == ["cheap", "strong"], str(_calls))

print("\n-- limit=0 means no rows, not no limit (callio) --")
# unjudged(0) returned EVERY unjudged row. The caller most likely to pass 0 is a budget loop that has run
# out of room — the worst possible moment to hand back the whole table.
check("unjudged(0) returns nothing", callio.unjudged(0) == [])

print("\n-- a callable's identity includes its module (output_contract) --")
# Two modules each defining `validate` produced the same identity, so one contract's test flag satisfied
# the other's — the exact staleness this identity exists to expire.
def validate(x):        # noqa: E306
    return True
_a = output_contract.describe(validate)
validate.__module__ = "some.other.module"
_b = output_contract.describe(validate)
check("same qualname in different modules -> different identities", _a != _b, f"{_a} vs {_b}")

print("\n-- a month string is parsed, not eyeballed (close) --")
# `len==7 and [4]=="-"` accepted '2024-99', which built a window no row can fall in and closed the month
# at $0.00 without complaint.
for _bad in ("2024-ab", "2024-99", "2024-00"):
    _out = io.StringIO()
    with contextlib.redirect_stdout(_out):
        _rc = close.main(["--month", _bad])
    check(f"--month {_bad} is refused", _rc == 2)
    check("invalid month prints the usage contract", _out.getvalue() ==
          "close: --month must be YYYY-MM (a real year and month, e.g. 2026-08)\n")





# ══════════════════════════════════════════════════════════════════════════════════════════════════
# WAVE 2, after agentic near-miss grouping. Exact-line matching found 5 candidate sites and 1 real
# defect; grouping findings that describe ONE defect at slightly different lines found 33 and 10.
# ══════════════════════════════════════════════════════════════════════════════════════════════════
print("\n-- a variant with NO measurement is killed, not promoted (experiment) --")
# _measure swallowed every failure, and the caller read `killed = scores and mean(scores) < THRESH`.
# scores=[] is falsy, so a variant whose pilot calls ALL failed read as NOT killed — and was expanded to
# the full sample and paid for. The one arm proven unable to answer got the most money.
from spendguard import experiment as _x                                      # noqa: E402
_experiment_samples = [("pilot prompt", "reference", "base")] * (_x.KILL_PILOT + 1)
with (patch.object(_x, "_base_model", return_value="base"),
      patch.object(_x, "_samples", return_value=_experiment_samples),
      patch.object(_x, "_count_tokens", return_value=1),
      patch.object(_x.pricing, "realtime_cost", return_value=1),
      patch.object(_x, "_meta", return_value=0),
      patch.object(_x.config, "meta_cap", return_value=1),
      patch.object(_x.calls, "context", return_value=contextlib.nullcontext()),
      patch.object(_x, "_call", side_effect=RuntimeError("pilot failed")) as _failed_pilot,
      contextlib.redirect_stdout(io.StringIO())):
    _pilot_result = _x.experiment("reviewed pilot", run=True)
_pilot_arm = _pilot_result["results"][0]
check("failed pilot is killed without expansion", _pilot_arm["killed"] and
      _failed_pilot.call_count == _x.KILL_PILOT)
check("failed pilot records its reason", _pilot_arm["reason"] == "no successful pilot call")
check("failed pilot counts every failure", _pilot_arm["failures"] == _x.KILL_PILOT)

print("\n-- a failed bulk load is rolled back, not left for the next commit (ledger.bulk) --")
from spendguard.ledger import SpendLedger as _SL                             # noqa: E402
from spendguard import config as _bulk_config
with tempfile.TemporaryDirectory() as _bulk_dir:
    _bulk_path = pathlib.Path(_bulk_dir) / "ledger.db"
    _bulk_connection = _bulk_config.open_ledger_connection(_bulk_path)
    _bulk_ledger = _SL(_bulk_path, owned_connection=_bulk_connection)
    _bulk_connection.execute("CREATE TABLE rollback_probe (value INTEGER)")
    _bulk_connection.commit()
    try:
        with _bulk_ledger.bulk():
            _bulk_connection.execute("INSERT INTO rollback_probe VALUES (1)")
            raise RuntimeError("injected bulk failure")
    except RuntimeError:
        pass
    _bulk_connection.commit()
    check("failed bulk writes do not land on a later commit",
          _bulk_connection.execute("SELECT count(*) FROM rollback_probe").fetchone()[0] == 0)
    _bulk_connection.close()

print("\n-- and one the code was RIGHT about (clear_true_down) --")
# Both validators confirmed that clearing a failed-fetch provider's corrections was a bug. It is not:
# test_true_down.py predates the finding and encodes the intent — a provider we could not read is NEVER
# trued down, so its rows fall back to the gate ESTIMATE, which is labelled as an estimate. Keeping the
# old correction would leave a stale number wearing the stronger 'billed truth' label.
from spendguard import budget as _b                                          # noqa: E402
with patch.dict(_b.clear_true_down.__globals__, {"clear_readable_true_down": lambda since: (since, None)}):
    check("clear_true_down clears all providers", _b.clear_true_down("probe") == ("probe", None))


print("\n-- wave 2, the rest (7 confirmed after grouping) --")
from spendguard import config as _cfg, config_schema as _cs, setup as _st                # noqa: E402

# OWNERSHIP OF AN INTERPRETER HOOK IS A MARKER WE WROTE, not the word "spendguard" appearing anywhere.
# `"spendguard" in contents` is satisfied by a user's own sitecustomize that merely mentions us in a
# comment — and --uninstall then DELETED it. That is not recoverable from here.
with tempfile.TemporaryDirectory() as _reviewed_hook_dir:
    _reviewed_hook = pathlib.Path(_reviewed_hook_dir) / _st._SITECUSTOMIZE_HOOK_NAME
    _reviewed_user_hook = "# my own hook; mentions spendguard in a comment\nimport os\n"
    _reviewed_hook.write_text(_reviewed_user_hook)
    _reviewed_real_exists = _st.os.path.exists
    with (patch.object(_st, "_interpreter_purelib", return_value=_reviewed_hook_dir),
          patch.object(_st.os.path, "exists", wraps=_st.os.path.exists) as _reviewed_exists,
          contextlib.redirect_stdout(io.StringIO())):
        _reviewed_exists.side_effect = lambda path: True if str(path).endswith("/bin/python") else _reviewed_real_exists(path)
        _reviewed_uninstall = _st._install_hook_source_path_locked("", venv=_reviewed_hook_dir, uninstall=True)
    check("uninstall preserves an unrelated user hook", _reviewed_uninstall == 1 and
          _reviewed_hook.read_text() == _reviewed_user_hook)
    _reviewed_hook.write_text(_st._HOOK)
    with (patch.object(_st, "_interpreter_purelib", return_value=_reviewed_hook_dir),
          patch.object(_st.os.path, "exists", wraps=_st.os.path.exists) as _reviewed_exists,
          contextlib.redirect_stdout(io.StringIO())):
        _reviewed_exists.side_effect = lambda path: True if str(path).endswith("/bin/python") else _reviewed_real_exists(path)
        _reviewed_uninstall = _st._install_hook_source_path_locked("", venv=_reviewed_hook_dir, uninstall=True)
    check("uninstall removes its own hook", _reviewed_uninstall == 0 and not _reviewed_hook.exists())

# A glob hit can vanish before the stat() — these directories include version-manager trees that rewrite
# themselves. An unguarded stat() raised out of a function whose job is "find it, or return None".
check("a CLI candidate that disappears mid-search does not raise",
      _cfg.resolve_cli("a-binary-that-does-not-exist-anywhere") is None)

# Two declared kinds were not in this file's own vocabulary — "number" where everything else uses
# int/float, and "float" on a character count.
_kinds = {e.get("kind") for e in _cs.SETTINGS}
check("no one-off 'number' kind survives", "number" not in _kinds, str(sorted(_kinds))[:120])
check("snippet_len is an int, not a float", next(
    e for e in _cs.SETTINGS if e["key"] == "snippet_len")["kind"] == "int")


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# WAVE 1, RE-GROUPED. 53 sites -> 110, and 57 of them were invisible to exact-line matching.
# ══════════════════════════════════════════════════════════════════════════════════════════════════
print("\n-- the receipt honours its own scope (receipt.tally) --")
# tally() took `project` and `conv` and used NEITHER, while budget.spent_since supported both all along.
# So tally(project=repo) — which is how the per-repo receipt is built — returned the GLOBAL total under a
# per-repo heading. The number the receipt exists to make honest was the one number in it that was not.
from spendguard import receipt as _r                                         # noqa: E402
_glob = _r.tally()["api"]["month"]
_none = _r.tally(project="a-repo-that-has-never-spent-anything")["api"]["month"]
check("a repo with no spend reports 0, not the global total", _none == 0 or _none < _glob,
      f"scoped {_none} vs global {_glob}")

print("\n-- an unreadable price file is never overwritten (pricing.set_price) --")
# `except: data = {}` + a full rewrite DESTROYED every verified price on one bad read, in the file whose
# whole discipline is "prices enter this table only with provenance".
from spendguard import config as reviewed_catalog_config, model_catalog as reviewed_catalog_api  # noqa: E402
from spendguard import pricing as _p2                                        # noqa: E402
reviewed_catalog_floor_snapshot = reviewed_catalog_api.catalog_seed_document()
with tempfile.TemporaryDirectory() as reviewed_catalog_temporary_home:
    reviewed_catalog_home = pathlib.Path(reviewed_catalog_temporary_home)
    with patch.object(reviewed_catalog_config, "HOME", reviewed_catalog_home):
        reviewed_catalog_target = pathlib.Path(_p2.user_prices_path())
        # Check the sink BEFORE writing the fault: a regression must never poison the packaged floor.
        assert reviewed_catalog_target.parent == reviewed_catalog_home, "authoring escaped isolated HOME"
        reviewed_catalog_target.write_bytes(REVIEWED_CATALOG_CORRUPTION)
        try:
            _p2.set_price(REVIEWED_CATALOG_MODEL, REVIEWED_CATALOG_PROVIDER,
                          REVIEWED_CATALOG_INPUT_RATE, REVIEWED_CATALOG_OUTPUT_RATE,
                          source=REVIEWED_CATALOG_SOURCE, verified=REVIEWED_CATALOG_VERIFIED)
            check("an unreadable catalog overlay is REFUSED, not replaced", False, "it overwrote the file")
        except ValueError:
            check("an unreadable catalog overlay is REFUSED, not replaced", True)
        check("...and all original corrupt bytes survive",
              reviewed_catalog_target.read_bytes() == REVIEWED_CATALOG_CORRUPTION)
        check("...and the packaged catalog remains byte-identical",
              reviewed_catalog_api.catalog_seed_document() == reviewed_catalog_floor_snapshot)

print("\n-- a call class is the WHOLE prompt, not its first 512 chars (bulkgate.sig) --")
# A shared preamble longer than 512 chars is the norm here — system blocks, review briefs, compacted
# source. Different calls collided into one class, so caps, latencies and cache entries from one were
# served to another.
from spendguard import bulkgate as _bg                                       # noqa: E402
check("two prompts sharing a 512-char preamble get different signatures",
      _bg.sig("m", prompt="X" * 512 + "AAAA") != _bg.sig("m", prompt="X" * 512 + "BBBB"))

print("\n-- a callable's identity is its CODE, not its name (output_contract) --")
# module+qualname was this morning's fix, and every module-level lambda is `<lambda>` in the same module,
# so they all still shared one identity. Found only by re-validating the FIXED code.
from spendguard import output_contract as _oc2                               # noqa: E402
_l1, _l2 = (lambda x: x + 1), (lambda x: x + 2)
_l1.__module__ = _l2.__module__ = "same.module"
check("two different lambdas in one module get different identities",
      _oc2.describe(_l1) != _oc2.describe(_l2), f"{_oc2.describe(_l1)} vs {_oc2.describe(_l2)}")


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# THE SPLITS. Sites where opus and gpt-5.5 DISAGREED, resolved by reading the real code — which is
# what a split needs: a third judgement grounded in the source, not a tie-break between two opinions.
# ══════════════════════════════════════════════════════════════════════════════════════════════════
print("\n-- bool is a subclass of int, and the guard covered only half of it (output_contract) --")
from spendguard.output_contract import _check_schema as _cs2                 # noqa: E402
for _t in ("integer", "number"):
    try:
        _cs2(True, {"type": _t}, "$")
        check(f"a boolean is REJECTED where {_t} is required", False, "True passed as a number")
    except ValueError:
        check(f"a boolean is REJECTED where {_t} is required", True)
try:
    _cs2(True, {"type": "boolean"}, "$")
    check("...and a boolean is still accepted where boolean is required", True)
except ValueError:
    check("...and a boolean is still accepted where boolean is required", False)

print("\n-- a UTC timestamp with no offset is UTC, not local (ledger._day_period) --")
# fromisoformat returns a NAIVE datetime, and .astimezone() on a naive value assumes LOCAL time — so a
# UTC-canonical stamp was shifted by the host's offset and the charge landed on the wrong DAY, and at a
# month boundary in the wrong PERIOD.
from spendguard.ledger import _day_period as _dp                             # noqa: E402
check("a naive UTC stamp keeps its own day under a UTC period",
      _dp("2026-08-09T23:30:00", "UTC")[0] == "2026-08-09",
      str(_dp("2026-08-09T23:30:00", "UTC")))
check("...and an explicit offset is respected",
      _dp("2026-08-09T23:30:00+00:00", "UTC")[0] == "2026-08-09")

print("\n-- every Bedrock model call leaves a trace, even the ones we cannot meter --")
# Streaming ops carry their usage inside the response body, and reading it would consume what the caller
# is waiting for. "Cannot measure" was implemented as "do nothing", so a streaming call left NO row at
# all — ungoverned spend that the coverage number counts as covered.
from spendguard import bedrock_adapter as _ba                                # noqa: E402
check("streaming ops are recognised rather than ignored", bool(_ba._STREAM_OPS))
check("...and are not confused with the metered ones", not (_ba._OPS & _ba._STREAM_OPS))

print("\n-- a settings cache with no invalidation (config._cfg) --")
from spendguard import config as _cfg3                                       # noqa: E402
from spendguard.store.configuration import config_store as _cfg3_store        # noqa: E402  — _cfg reads CONFIG_JSON here
check("cfg_invalidate() exists for in-process writes", callable(_cfg3.cfg_invalidate))
# BEHAVIOUR, NOT AN ATTRIBUTE. The first version asserted hasattr(_cfg, "_mtime") — an implementation
# detail that is unset when no config file exists yet, so it failed in an isolated HOME while the caching
# worked correctly. What matters is that a rewritten file is SEEN.
# A TEST NEVER WRITES TO A REAL USER PATH. The first version of this check wrote to _cfg.CONFIG_JSON
# directly — and this file runs in the SHARED home, so it OVERWROTE ~/.spendguard/config.json with its own
# probe value and destroyed every setting in it. Measured: the file went from ~9KB to 26 bytes, calls
# logging silently switched off, and the next review wave's independent ledger cross-check read $0.00 as a
# result. A guard that damages the thing it guards is worse than no guard.
#
# CONFIG_JSON is redirected to a temp file for the duration, so the property is still exercised end to end
# and nothing outside the temp directory is touched.
import json as _json3, tempfile as _tf3, time as _time3, pathlib as _pl3     # noqa: E402
_real_cfg_path = _cfg3.CONFIG_JSON
_tmp_cfg = _pl3.Path(_tf3.mkdtemp(prefix="spendguard-cfgtest-")) / "config.json"
_cfg3.CONFIG_JSON = _tmp_cfg
_cfg3_store.CONFIG_JSON = _tmp_cfg            # the _cfg reader resolves CONFIG_JSON in config_store's globals
try:
    _tmp_cfg.write_text(_json3.dumps({"probe": {"k": "first"}}))
    _cfg3.cfg_invalidate()
    check("a config value reads back", _cfg3._cfg_get("probe", "k") == "first",
          str(_cfg3._cfg_get("probe", "k")))
    _time3.sleep(0.01)                                                       # distinct mtime
    _tmp_cfg.write_text(_json3.dumps({"probe": {"k": "second"}}))
    check("...and a REWRITE of the file is seen without an explicit invalidate",
          _cfg3._cfg_get("probe", "k") == "second",
          f"got {_cfg3._cfg_get('probe', 'k')!r} — a cache with no invalidation freezes a setting at "
          f"whatever time it was first needed")
finally:
    _cfg3.CONFIG_JSON = _real_cfg_path
    _cfg3_store.CONFIG_JSON = _real_cfg_path
    _cfg3.cfg_invalidate()
check("...and the REAL config path was never written to",
      _cfg3.CONFIG_JSON == _real_cfg_path and _tmp_cfg.exists())


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# WAVE 3. 10 files, first clean 4-vendor panel, 22 confirmed.
# ══════════════════════════════════════════════════════════════════════════════════════════════════
print("\n-- a $0 alert threshold means MORE sensitive, not less (report) --")
# `(a.alert_threshold or 1e9) * 0.1` collapsed a deliberate 0 into max(1.0, 0.0) — so the user asking for
# maximum sensitivity got the leak alert on everything over a dollar. The two readings of 0 point in
# exactly opposite directions, which is the worst case for a silent coercion.
from spendguard import report as _rep                                        # noqa: E402
from types import SimpleNamespace
from spendguard import anomaly as _anomaly, calibrate as _report_calibrate, ledger_sync as _ledger_sync
from spendguard import learn as _report_learn, realized as _report_realized, review as _report_review
from spendguard.manage.admission import admission_accessors as _report_admission
REVIEWED_LEAK_ABOVE_MINIMUM = 1.01
with (patch.object(_rep, "_fetch_sources_concurrently", return_value=({}, 0, {}, {}, {}, None)),
      patch.object(_report_admission, "resolve_realtime_by_day", return_value=({}, {})),
      patch.object(_report_admission, "resolve_meta_spent_since", return_value=0),
      patch.object(_ledger_sync, "_compute", return_value={"leak": REVIEWED_LEAK_ABOVE_MINIMUM}),
      patch.object(_ledger_sync, "leak_line", return_value=None),
      patch.object(_anomaly, "lines", return_value=[]),
      patch.object(_report_calibrate, "pair", return_value={}),
      patch.object(_report_calibrate, "push_shared", return_value={}),
      patch.object(_report_calibrate, "fetch_shared", return_value={}),
      patch.object(_report_realized, "sync_to_guarded", return_value={}),
      patch.object(_report_review, "auto_fresh", return_value={}),
      patch.object(_report_learn, "insights", return_value=[]),
      contextlib.redirect_stdout(io.StringIO())):
    _zero_threshold_result = _rep.generate_report(SimpleNamespace(alert_threshold=0))
check("zero alert threshold reports a leak above the minimum", _zero_threshold_result == 2)

print("\n-- an UNDATED record is not an OLD one (sources) --")
# `("" < cutoff)` is True for every non-empty cutoff, so any entry with a missing day was dropped from the
# window — spend excluded from a total for having no date.
from spendguard import sources as _src                                       # noqa: E402
_undated = {"cost": 1.0, "day": None}
_old = {"cost": 2.0, "day": "2000-01-01"}
_source = _src._LedgerSource(__name__, SimpleNamespace(
    update=lambda: ({"ledger": {"undated": _undated, "old": _old}}, None)), lambda _state: None)
check("undated spend remains in the window while old spend is excluded",
      _source.read(days=1)["total_usd"] == _undated["cost"])

print("\n-- put() enforces the (model, prompt_hash) natural key — a random PK let every put() INSERT (semcache) --")
# With a random-uuid PK + a bare INSERT, every put() INSERTED, the cache grew without bound, and get()'s
# "LIMIT 1 with no ORDER BY" could keep serving the OLD output for a re-cached prompt forever. Enforced now by an
# ATOMIC upsert on the natural key (ON CONFLICT DO UPDATE, race-safe); the earlier DELETE-then-INSERT form also
# qualifies. The invariant, not the mechanism, is what must stay fixed.
from spendguard import semcache as _sc                                       # noqa: E402
SEMCACHE_UPSERT_GUARD_PROMPT = "reviewed natural key persistence"
SEMCACHE_UPSERT_GUARD_MODEL = __name__
SEMCACHE_UPSERT_GUARD_OUTPUTS = ("prior cached response", "replacement cached response")
for _replacement in SEMCACHE_UPSERT_GUARD_OUTPUTS:
    _sc.put(SEMCACHE_UPSERT_GUARD_PROMPT, SEMCACHE_UPSERT_GUARD_MODEL, _replacement)
from spendguard import config as _semcache_guard_config
with _semcache_guard_config.ledger_op("semcache_upsert_guard", lambda connection: None) as _semcache_guard_connection:
    _semcache_guard_rows = _semcache_guard_connection.execute(
        "SELECT output FROM semcache WHERE model=? AND prompt_hash=?",
        (SEMCACHE_UPSERT_GUARD_MODEL, _sc._hash(SEMCACHE_UPSERT_GUARD_PROMPT))).fetchall()
check("put() persists exactly one row and replaces its stale output",
      _semcache_guard_rows == [(SEMCACHE_UPSERT_GUARD_OUTPUTS[-1],)])

print("\n-- a confidence that is null or non-numeric is UNSTATED, not a crash (review) --")
from spendguard import review as _rev                                        # noqa: E402
for _v, _want in ((None, 0.5), ("high", 0.5), ("", 0.5), (0.9, 0.9), (2.0, 1.0), (-1, 0.0)):
    check(f"_conf({_v!r}) -> {_want}", _rev._conf(_v) == _want, str(_rev._conf(_v)))

print("\n-- SQL column names are whitelisted, not interpolated (learn) --")
from spendguard import learn as _lrn                                         # noqa: E402
try:
    _lrn.update_insight("x", **{"confidence=1; DROP TABLE insights--": 1})
    check("a non-column key is REFUSED", False, "it was accepted into the SET clause")
except ValueError:
    check("a non-column key is REFUSED", True)


# ── cross-file DRIFT found by the capability axis (2026-08-10) ────────────────────────────────────────────
# These read SOURCE rather than behaviour in a few places: the defect is often an absent guard, and the
# shortest honest proof that a guard is present is that its line is there. Each such check is paired with a
# behavioural one where the behaviour is reachable offline.
SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "spendguard"
# Each of these was a copy of a job that another module already did correctly. The copy is what regressed,
# so the guard pins the copy's behaviour to the canonical one's.

# chat.day_totals leaked across orgs: `and r["org"]` made the filter run only for rows that HAD an org, so an
# unclassified conversation skipped it entirely and pushed under whatever org was connected.
from spendguard.generate.spend_capture import chat as _chat
_chat_fixture = {"org": None, "project": "p", "model": "m", "day": "2026-01-01",
                 "value": 1.0, "in_tok": 1, "out_tok": 1, "uuid": "conversation"}
with patch.object(_chat, "_day_rows", return_value=[_chat_fixture]):
    check("chat excludes unclassified rows from a named organization",
          _chat.day_totals("member", org_label="organization") == [])
    check("chat includes unclassified rows without an organization filter",
          len(_chat.day_totals("member")) == 1)

# chat.sync POSTed without a replace directive, so the server STACKED rows on every re-classification.
from spendguard.egress import saas_accessors as _chat_saas
with patch.object(_chat, "_chat_enabled", return_value=True), \
        patch.object(_chat_saas, "resolve_saas_connection", return_value={"enabled": True, "visibility": "team"}), \
        patch.object(_chat_saas, "resolve_contributor_ok", return_value=(True, "")), \
        patch.object(_chat, "refresh_chat_conversations", return_value=(None, {})), \
        patch.object(_chat, "_chat_refresh_gap_notice", return_value=None), \
        patch.object(_chat_saas, "resolve_contributor", return_value="member"), \
        patch.object(_chat, "day_totals", return_value=[{}]), \
        patch.object(_chat_saas, "resolve__row_uid", return_value="row"), \
        patch.object(_chat_saas, "resolve__request", return_value={}) as _chat_request:
    _chat.sync()
    check("chat sync requests replacement of the full chat ledger",
          _chat_request.call_args.args[2].get("replace") == [{"channel": "claude-ai", "billed": False}])

# `r.get('cost', 0)` defaults only on a MISSING key; an unpriced model puts a present None there, which
# reaches :.4f and raises — after the call was billed.
with patch.object(_chat, "_convs_in_range", return_value=[{"title": "reviewed", "value": 1}]), \
        patch.object(_chat, "_proj_of", return_value="project"), \
        patch.object(_chat, "_chat_whole_evidence_plan", return_value=(["prompt"], 1, 1, 0)), \
        patch.object(_chat.pricing, "realtime_cost", return_value=0), \
        patch.object(_chat, "_chat_execute_evidence_plan", return_value={"cost": None, "text": ""}), \
        patch.object(_chat, "_parse_story", return_value={}), contextlib.redirect_stdout(io.StringIO()):
    _story_result = _chat.story(run=True)
check("chat story succeeds when its cost is unknown", _story_result == 0)

# One quantile algorithm. _pctl returned 0 on an empty sample — a confident wrong answer that max_tokens
# would then be sized from — and _sec used a different, off-by-one nearest-rank index.
from spendguard import bulkgate, calibrate                                             # noqa: E402
check("_pctl says UNKNOWN on an empty sample, never 0", bulkgate._pctl([], 0.9) is None)
check("_pctl and calibrate._quantile agree", bulkgate._pctl([1, 2, 3, 4], 0.5) == int(calibrate._quantile([1, 2, 3, 4], 0.5)))

# codex_exec._bin consulted PATH BEFORE the env pin, silently ignoring an explicit $SPENDGUARD_CODEX_BIN.
from spendguard.generate.execution import codex_exec as _codex_exec
with patch.dict(os.environ, {"SPENDGUARD_CODEX_BIN": sys.executable}), \
        patch("shutil.which", return_value=__file__):
    check("codex binary pin takes precedence over PATH", _codex_exec._bin() == sys.executable)

# modal_adapter.account_total returned None for an empty window, conflating a real $0 with an unreadable bill.
from spendguard.generate.spend_capture import modal_adapter as _modal
with patch.object(_modal, "_report", return_value=[]):
    check("modal account_total reports an empty window as zero", _modal.PROVIDER.account_total() == 0)
with patch.object(_modal, "_report", side_effect=OSError("injected unreadable bill")):
    check("modal account_total reports an unreadable bill as unknown", _modal.PROVIDER.account_total() is None)

# THE SEAM: the gate wrote gate_ledger, the calibrator read cost_predictions, nothing bridged them — so
# spendguard's own estimates never reached spendguard's own learned estimator.
with patch.object(calibrate, "record_prediction", return_value=True) as _prediction:
    bulkgate.record_estimate("reviewed-sig", "reviewed-model", 1.0, 2)
check("bulkgate.record_estimate forwards the prediction to the calibrator",
      _prediction.call_count == 1 and _prediction.call_args.args ==
      ("reviewed-sig", "gate:reviewed-sig", "reviewed-model", 1.0) and
      _prediction.call_args.kwargs == {"n": 2, "transport": "batch"})
check("the record_estimate name collision is resolved", hasattr(calibrate, "record_prediction"))

# "Is this a genuine human ask?" was decided by three substrings, in TWO places. A real ask that opened with
# "the tool_result came back empty" was silently DROPPED, taking its whole segment with it.
from spendguard import conv                                                            # noqa: E402
for _t in ("the tool_result came back empty, can you check?", "<thinking> is what I want explained",
              "[Request interrupted] — please resume"):
       check(f"a real ask beginning {_t[:24]!r} is not dropped", bool(conv._is_user_ask({"type": "user"}, _t)))
check("the ask decider is agentic and lives in ONE place", callable(getattr(conv, "classify_user_asks", None)))
from spendguard.generate.spend_capture import claudecode as _reviewed_claudecode
_reviewed_ask = "the tool_result came back empty, can you check?"
_reviewed_record = {"type": "user", "message": {"content": _reviewed_ask}}
with (patch.object(_reviewed_claudecode, "_scan_new_lines", return_value=iter([_reviewed_record])),
      patch.object(conv, "_is_user_ask", return_value=True) as _reviewed_decider):
    _reviewed_digest = _reviewed_claudecode._digest("probe")
check("claudecode delegates ask classification", _reviewed_decider.call_count == 1 and
      _reviewed_digest["prompt"] == _reviewed_ask)

# claudecode.show_claudecode_work could not tell an unreadable session directory from a period with no work.
with tempfile.TemporaryDirectory() as _reviewed_sessions:
    with patch.object(_reviewed_claudecode, "_projects_dir", return_value=_reviewed_sessions):
        _reviewed_empty = _reviewed_claudecode._read_session_digests()
    with (patch.object(_reviewed_claudecode, "_projects_dir", return_value=str(pathlib.Path(_reviewed_sessions) / "missing")),
          contextlib.redirect_stdout(io.StringIO())):
        _reviewed_missing = _reviewed_claudecode._read_session_digests()
check("claudecode distinguishes unreadable directory from empty", _reviewed_empty == [] and _reviewed_missing is None)


# An unpriced model took the WHOLE OpenAI report down with a KeyError, while the Anthropic path beside it
# had degraded gracefully since day one. Unpriced is never silently $0 — it contributes 0 and is NAMED.
from spendguard import pricing as _pr, reconcile_anthropic as _ra                      # noqa: E402
_pr.UNPRICED_SEEN.clear()
check("an unpriced model costs 0 without raising", _pr.cost_or_unpriced("no-such-model-zzz", 1000, 10) == 0.0)
check("...and the model is NAMED, not silently absorbed", "no-such-model-zzz" in _pr.UNPRICED_SEEN)
check("there is ONE unpriced registry, not one per module", _ra.UNKNOWN_MODELS is _pr.UNPRICED_SEEN)
_pr.UNPRICED_SEEN.clear()

# reconcile_anthropic._get passed NO timeout and handed back an unread, unclosed response — a provider stall
# became a hung reconcile with no error and no output.
REVIEWED_TRANSPORT_URL = "https://example.invalid"
REVIEWED_TRANSPORT_TIMEOUT = 23
with patch.object(_cfg, "api_get", return_value={"probe": True}) as _reviewed_get:
    _reviewed_result = _ra._anthropic_get(REVIEWED_TRANSPORT_URL, "probe")
check("reconciliation uses shared transport", _reviewed_result == {"probe": True} and _reviewed_get.call_count == 1)
from unittest.mock import MagicMock as _ReviewedMagicMock
from spendguard.store.configuration import config_store as _reviewed_config_store
_reviewed_context = _ReviewedMagicMock()
_reviewed_context.__enter__.return_value.read1.side_effect = [b"{}", b""]
with patch.object(_reviewed_config_store, "provider_get_open", return_value=_reviewed_context) as _reviewed_open:
    _reviewed_transport_result = _cfg.api_get(REVIEWED_TRANSPORT_URL, {}, timeout=REVIEWED_TRANSPORT_TIMEOUT)
check("shared transport forwards timeout and closes response",
      _reviewed_transport_result == {} and
      0 < _reviewed_open.call_args.kwargs["per_operation"] <= REVIEWED_TRANSPORT_TIMEOUT and
      _reviewed_context.__exit__.call_count == 1)

# cachetest had a second, weaker system-prompt extractor whose regex truncated at an escaped quote — and the
# truncated length feeds the "is this worth caching" threshold.
from spendguard.analyze.measurement import cachetest as _cachetest
REVIEWED_SYSTEM_PROMPT = 'Explain the user\'s "request" and preserve the full evidence.'
with tempfile.TemporaryDirectory() as _cache_dir:
    _script_path = pathlib.Path(_cache_dir) / "prompt.py"
    _script_path.write_text("SYSTEM_PROMPT = " + repr(REVIEWED_SYSTEM_PROMPT))
    check("cachetest preserves text after an escaped quote",
          _cachetest._system_from_script(_script_path) == REVIEWED_SYSTEM_PROMPT)


# ── silent failures that SURVIVED adversarial refutation (2026-08-11) ─────────────────────────────────────
# 179 swallowing functions triaged agentically; 60 called dangerous; 26 kept after refuters tried to knock
# them down; 7 of those confirmed by reading. These are the ones where the swallow LOSES MONEY OR TRUTH.

# The realtime recorder (_rt_flush, _record_tool_fees, the _rt_agg aggregate + RT_LOG) moved to the Spend
# Capture context; the reviewed-defect fixes travelled with the code, so assert against its new home.
# _rt_flush emptied the aggregate BEFORE writing, so a failed write deleted real spend records for good —
# in the tool whose whole purpose is not losing track of spend.
from spendguard import gate                                                            # noqa: E402
from spendguard.generate.spend_capture import realtime_spend_recorder as _rtrec        # noqa: E402
_rtrec._rt_agg.clear()
_rtrec._rt_agg[("2026-01-01", "openai", "m")] = [1, 0.5, 10, 5, 0]
_orig_log = _rtrec.RT_LOG
with tempfile.TemporaryDirectory() as _gap_dir:
    _rtrec.RT_LOG = os.path.join(_gap_dir, "missing", "realtime.jsonl")
    try:
        from unittest.mock import patch as _gap_patch
        with _gap_patch.object(_rtrec, "_record_realtime_log_gap") as _gap_marker:
            _rtrec._rt_flush()
        check("uncertain append is never retried", not _rtrec._rt_agg)
        check("failed append retains its values in gap evidence",
              _gap_marker.call_args.args[0][("2026-01-01", "openai", "m")][1] == 0.5)
    finally:
        _rtrec.RT_LOG = _orig_log
        _rtrec._rt_agg.clear()

# _tool_fee_count returned the PARTIAL count on a parse failure — money the gate silently did not charge,
# surfacing later only as an unexplained reconcile residual.
class _BadResp:
    @property
    def output(self):
        raise RuntimeError("unparseable")
check("an uncountable tool-fee response is UNKNOWN, not a partial number", gate._tool_fee_count(_BadResp()) is None)


class _CleanResp:
    output = []
    usage = None
check("...and a genuinely fee-free response is still 0, not None", gate._tool_fee_count(_CleanResp()) == 0)
with (patch.object(gate, "_gate_warn_once") as _reviewed_fee_warning,
      patch.object(_rtrec, "_record_rt") as _reviewed_fee_record):
    _rtrec._record_tool_fees("probe", {}, _BadResp())
    check("unknown fee count warns without recording a fee", _reviewed_fee_warning.call_count == 1 and
          _reviewed_fee_record.call_count == 0)
    _reviewed_fee_warning.reset_mock()
    _rtrec._record_tool_fees("probe", {}, _CleanResp())
    check("zero fee count stays quiet without recording a fee", _reviewed_fee_warning.call_count == 0 and
          _reviewed_fee_record.call_count == 0)
# Both branches intentionally return without recording; their source shape is not observable behavior.

# Two copies of "meta spend today" returned 0.0 when the ledger could not be read, and both figures are
# shown to an operator deciding whether to approve a run.
from spendguard import advisor as _advisor, budget as _budget
from spendguard.manage.admission import admission_accessors as _admission_accessors
for _owner, _name, _function in ((_admission_accessors, "resolve_meta_spent_today", _advisor._meta_spent),
                                  (_budget, "meta_spent_today", _x._meta)):
    with patch.object(_owner, _name, side_effect=OSError("injected unreadable ledger")):
        check(f"{_function.__module__}.{_function.__name__} returns UNKNOWN on read failure",
              _function() is None)
    with patch.object(_owner, _name, return_value=0):
        check(f"{_function.__module__}.{_function.__name__} preserves measured zero",
              _function() == 0)

# calibrate.estimate collided with pricing.estimate, and pricing's is what `spendguard.estimate` binds — so
# the plain name reached the NAIVE figure while the learned predictor had to be asked for by module path.
from spendguard import calibrate as _cal                                               # noqa: E402
check("the learned predictor has a name that says so", callable(getattr(_cal, "predict_cost", None)))
check("...with the old name kept as an alias for existing consumers", _cal.estimate is _cal.predict_cost)


# ── the 9 disputed findings adjudicated as STILL REAL (2026-08-12) ───────────────────────────────────────
# 45 wave rows sat as "SPLIT — needs a human" and were never resolved either way. Adjudicated against the
# code as it is now: 19 already fixed, 16 not a defect, 9 still real. These are those.

# output_contract._as_obj checked `isinstance(item, str)`, so a BYTES payload was handed back unparsed and
# every downstream contract check compared b'{"ok": true}' against a dict shape and called the output
# malformed. Providers and file readers return bytes routinely, and a contract failure blocks a bulk run.
from spendguard import output_contract as _oc                                          # noqa: E402
check("a bytes JSON payload parses", _oc._as_obj(b'{"ok": true}')[0] == {"ok": True})
check("...and matches what the str form gives", _oc._as_obj(b'{"a":1}')[0] == _oc._as_obj('{"a":1}')[0])
check("genuinely-binary input is handed back untouched, not mangled",
      isinstance(_oc._as_obj(b"\xff\xfe\x00")[0], (bytes, bytearray)))

# The audit globbed `<dir>/*.py` — TOP LEVEL ONLY — so from a repo root it scanned the few files that happen
# to sit there and reported clean on a tree whose code is all one directory down. Made recursive, it
# immediately found 14 literals it had never been able to see.
from spendguard.analyze.assurance import audit as _reviewed_audit
import importlib as _reviewed_importlib
with patch.dict(os.environ, {"SPENDGUARD_AUDIT_EXCLUDE": "reviewed_custom_exclusion"}):
    _reviewed_importlib.reload(_reviewed_audit)
    check("the price audit reads exclusion configuration", _reviewed_audit.EXCLUDE_DIRS ==
          {"reviewed_custom_exclusion"})
_reviewed_importlib.reload(_reviewed_audit)
with tempfile.TemporaryDirectory() as _audit_dir:
    _audit_nested = pathlib.Path(_audit_dir) / "nested"
    _audit_nested.mkdir()
    (_audit_nested / "probe.py").write_text("rate = (15, 75)\n")
    with (patch.object(_reviewed_audit, "SCRIPTS", _audit_dir),
          patch.object(_reviewed_audit, "EXCLUDE_DIRS", set()),
          contextlib.redirect_stdout(io.StringIO())):
        _audit_nested_result = _reviewed_audit.audit_repository_price_literals(ci=True)
    _audit_output = io.StringIO()
    with (patch.object(_reviewed_audit, "SCRIPTS", _audit_dir),
          patch.object(_reviewed_audit, "EXCLUDE_DIRS", {_audit_nested.name}),
          patch.object(_reviewed_audit, "deep", return_value=[]) as _audit_deep,
          contextlib.redirect_stdout(_audit_output)):
        _audit_excluded_result = _reviewed_audit.audit_repository_price_literals(ci=True, is_deep=True)
    check("the price audit scans nested files", _audit_nested_result == 1)
    check("the price audit respects configured exclusions", _audit_excluded_result == 0 and
          _audit_deep.call_args.args[0] == [])
    check("the price audit reports excluded files", _audit_output.getvalue().splitlines()[1] ==
          f"  SKIPPED 1 file(s) in excluded dirs ({_audit_nested.name}) — override with "
          "SPENDGUARD_AUDIT_EXCLUDE. Not scanned is not clean.")

# setup.py's post-install verification imported openai unconditionally, so an Anthropic-only environment —
# entirely normal — got a raw ImportError traceback and no answer about whether the gate was enforcing.
from spendguard.platform import setup as _reviewed_setup
import importlib.util as _reviewed_importlib_util
import subprocess as _reviewed_subprocess


def reviewed_sdk_probe_subprocess(args, **_kwargs):
    _capture = io.StringIO()
    _gated_method = SimpleNamespace(_spend_gated=True)
    _anthropic_module = SimpleNamespace(Batches=SimpleNamespace(create=_gated_method))
    with (patch.object(_reviewed_importlib_util, "find_spec",
                       side_effect=lambda name: object() if name == "anthropic" else None),
          patch("importlib.import_module", return_value=_anthropic_module),
          contextlib.redirect_stdout(_capture)):
        exec(args[2], {})
    return SimpleNamespace(stdout=_capture.getvalue())


with patch.object(_reviewed_subprocess, "run", side_effect=reviewed_sdk_probe_subprocess):
    _sdk_states = _reviewed_setup._sdk_gate_states(sys.executable)
check("an absent OpenAI SDK is reported absent", _sdk_states["openai"] == "absent")
check("an installed gated Anthropic SDK is checked independently", _sdk_states["anthropic"] == "patched")
check("absent SDK is rendered as absent",
      _reviewed_setup._render_sdk_gate_states(_sdk_states) ==
      "openai: SDK not installed · anthropic: ENFORCING · httpx: SDK not installed")

# expected_output promised "never 0" in two docstrings while deliberately returning 0 with basis='unknown'.
# The 0 is the right number to hand back — a caller doing arithmetic needs one — but a reader trusting the
# guarantee would not defend against it, which converts a known hazard into an unknown one.
from spendguard import expected_output as _eo                                           # noqa: E402
check("expect() still returns a number for the unmeasurable case", _eo.expect("no-such-model-xyz")[0] == 0)
check("...flagged as `unknown`, which is what callers must check", _eo.expect("no-such-model-xyz")[1] == "unknown")


# ── C6 close-outs (2026-11-13). Behaviour is guarded end-to-end in the paired dedicated tests named below; these
# pin the fix's invariant line so a regression that silently removes it is caught here too. ──────────────────────
print("\n-- a stuck-running delegate job with a dead launcher and no child is reclaimed (delegate_jobs reaper) --")
# Old reaper reclaimed only on a provably-DEAD warm owner; an UNKNOWN owner (owner_pid None, no child_pid) was
# skipped forever. Behavioural guard: tests/test_delegate_job_lifecycle_maintenance.py (dead-launcher-no-child-job).
_reviewed_test_dir = pathlib.Path(__file__).resolve().parent
with tempfile.TemporaryDirectory() as _reviewed_child_home:
    _reviewed_child_env = dict(os.environ, SPENDGUARD_HOME=_reviewed_child_home)
    _reviewed_reaper = _reviewed_subprocess.run(
        [sys.executable, str(_reviewed_test_dir / "test_delegate_job_lifecycle_maintenance.py")],
        env=_reviewed_child_env, capture_output=True, text=True)
check("the reaper reclaims dead launchers without children", _reviewed_reaper.returncode == 0,
      _reviewed_reaper.stdout + _reviewed_reaper.stderr)

print("\n-- doctor binds an unpriced advisor cap only when the advisor is the active default picker (gate) --")
# The advisor-UNPRICED red ("the meta cap cannot be computed") is now magnitude-aware: it binds doctor's exit only
# when _default_reasoning_is_best_value() (the advisor is on the hot path), and the SPENDGUARD_ALLOW_UNPRICED_ADVISOR
# escape hatch waives the bind. Behavioural guard: tests/test_doctor_binds_advisor_unpriced_cap.py (states a/b/c).
with tempfile.TemporaryDirectory() as _reviewed_doctor_home:
    _reviewed_doctor = _reviewed_subprocess.run(
        [sys.executable, str(_reviewed_test_dir / "test_doctor_binds_advisor_unpriced_cap.py")],
        env=dict(os.environ, SPENDGUARD_HOME=_reviewed_doctor_home), capture_output=True, text=True)
check("doctor binds advisor cap only when active and permits explicit override", _reviewed_doctor.returncode == 0,
      _reviewed_doctor.stdout + _reviewed_doctor.stderr)


print(f"\n{'[FAIL]' if failures else 'OK'} test_reviewed_defects_stay_fixed: {len(failures)} failure(s)")
sys.exit(1 if failures else 0)
