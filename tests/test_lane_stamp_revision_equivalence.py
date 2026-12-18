"""Compare stamp bytes and resolution counts with frozen historical implementations."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-stamp-revision-equivalence-")
import datetime
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import patch

STAMP_EQUIVALENCE_CHECKOUT = Path(__file__).resolve().parents[1]

ISOLATION_ARGUMENT = "--owned-temp-home"
ISOLATION_PREFIX = "spendguard-agent-stamp-equivalence-"

if len(sys.argv) == 1:
    with tempfile.TemporaryDirectory(prefix=ISOLATION_PREFIX) as owned_home:
        raise SystemExit(subprocess.run(
            [sys.executable, __file__, ISOLATION_ARGUMENT, owned_home],
            env=dict(os.environ, SPENDGUARD_HOME=owned_home), check=False
        ).returncode)

assert len(sys.argv) == 3 and sys.argv[1] == ISOLATION_ARGUMENT
owned_home = Path(sys.argv[2]).resolve(strict=True)
temporary_root = Path(tempfile.gettempdir()).resolve(strict=True)
assert owned_home.parent == temporary_root and owned_home.name.startswith(ISOLATION_PREFIX)
os.environ["SPENDGUARD_HOME"] = str(owned_home)

from spendguard import config
from spendguard.analyze.treasury import lane_value
from spendguard.analyze.spend_reporting import spend_reporting_accessors
from spendguard.store.call_corpus import calls
from spendguard.store.reference_data import pricing
from spendguard.store.spend_search import ledger_read

config.HOME = owned_home
assert Path(config.db_path()).resolve().is_relative_to(owned_home)
FIXTURE_ROW_COUNTS = (24, 10001)
FIXTURE_INPUT_TOKENS = 160
FIXTURE_OUTPUT_TOKENS = 20
FIXTURE_LANES_MODELS = (("codex", "gpt-5"),)
FIXTURE_MONOTONIC_TIME = 1.0
ORIGIN_FIXTURE_DIGEST = "054afd529f5c2a3746caa9f881e5d6f993fbdd694c653c9878a4680289548b76"


def compare_released_lane_stamp():
    calls.record_call("fixture", "gpt-5", "subscription", 0, in_tok=FIXTURE_INPUT_TOKENS,
                      out_tok=FIXTURE_OUTPUT_TOKENS, executor="codex", intent="fixture")
    fixture = Path(__file__).parent / "fixtures" / "lane_value_origin_c832723b.txt"
    content = fixture.read_bytes()
    assert hashlib.sha256(content).hexdigest() == ORIGIN_FIXTURE_DIGEST
    original = types.ModuleType("spendguard.analyze.treasury.lane_value_original_revision")
    original.__package__ = "spendguard.analyze.treasury"
    exec(compile(content.decode(), str(fixture), "exec"), original.__dict__)
    original_price = pricing.price
    path = spend_reporting_accessors.resolve__receipt_aggregate_cache_path()
    assert Path(path).resolve().is_relative_to(owned_home)
    for count in FIXTURE_ROW_COUNTS:
        assert Path(config.db_path()).resolve().is_relative_to(owned_home)
        with sqlite3.connect(config.db_path()) as connection:
            connection.execute("DELETE FROM calls")
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            connection.executemany(
                "INSERT INTO calls (id, ts, provider, model, kind, in_tok, out_tok, cost, executor, "
                "settlement_complete, token_usage_complete) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ((str(index), now, "fixture", model, "subscription", FIXTURE_INPUT_TOKENS,
                  FIXTURE_OUTPUT_TOKENS, 0, lane, 1, 1)
                 for index in range(count)
                 for lane, model in (FIXTURE_LANES_MODELS[index % len(FIXTURE_LANES_MODELS)],)))
        with patch.object(ledger_read.time, "monotonic", return_value=FIXTURE_MONOTONIC_TIME), \
             patch.object(pricing, "price", wraps=original_price) as resolver:
            origin_result = original.stamp_from_ledger()
            assert origin_result is not None
            assert resolver.call_count == count, (count, resolver.call_count)
        origin_aggregate = json.loads(path.read_text())["routed_lane_value"]
        lane_aggregate = origin_aggregate[FIXTURE_LANES_MODELS[0][0]]
        assert sum(lane_aggregate["activity_by_day"].values()) == count
        assert sum(lane_aggregate["by_day"].values()) > 0
        expected = json.dumps(origin_aggregate,
                              sort_keys=True, separators=(",", ":")).encode()
        with patch.object(ledger_read.time, "monotonic", return_value=FIXTURE_MONOTONIC_TIME), \
             patch.object(pricing, "price", wraps=original_price) as resolver:
            branch_result = lane_value.stamp_from_ledger()
            assert branch_result is not None
            assert resolver.call_count <= len(FIXTURE_LANES_MODELS), (count, resolver.call_count)
        actual = json.dumps(json.loads(path.read_text())["routed_lane_value"],
                            sort_keys=True, separators=(",", ":")).encode()
        assert expected == actual, f"origin {expected!r} != branch {actual!r}"
        print(f"PASS {count} rows: aggregate bytes and resolver counts")


if __name__ == "__main__":
    compare_released_lane_stamp()


def exercise_pricing_composition_identity():
    """Compare the composed function and pricing primitive with origin for representative rows."""
    import ast
    from spendguard.store.reference_data import lane_catalog, reference_data_accessors

    def origin_function(module, symbol):
        relative = Path(__file__).parent / "fixtures" / f"{Path(module.__file__).stem}_10a805bb.txt"
        source = relative.read_text()
        tree = ast.parse(source)
        node = next(item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name == symbol)
        compiled = compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(relative), "exec")
        namespace = dict(vars(module))
        exec(compiled, namespace)
        return namespace[symbol], node

    def outcome(function, *args, **kwargs):
        try:
            return ("return", function(*args, **kwargs))
        except Exception as error:
            return ("raise", type(error), str(error))

    def composed_use_name_cost(model, input_tokens, output_tokens, lane):
        if input_tokens is None or output_tokens is None:
            return None
        try:
            input_tokens, output_tokens = int(input_tokens), int(output_tokens)
            card = reference_data_accessors.resolve_use_name_price_card(model, lane)
            return (reference_data_accessors.resolve_use_name_card_cost(card, input_tokens, output_tokens)
                    if card is not None else None)
        except Exception:
            return None

    original_use_name_cost, _ = origin_function(lane_catalog, "use_name_cost")
    original_cost, _ = origin_function(pricing, "_cost")
    for missing_name in ("parse_use_name", "lane_provider"):
        original_attribute = original_use_name_cost.__globals__.pop(missing_name)
        try:
            with patch.object(lane_catalog, missing_name):
                delattr(lane_catalog, missing_name)
                for counts in ((None, FIXTURE_OUTPUT_TOKENS), (FIXTURE_INPUT_TOKENS, None)):
                    args = (FIXTURE_LANES_MODELS[0][1], *counts, FIXTURE_LANES_MODELS[0][0])
                    assert outcome(original_use_name_cost, *args) == ("return", None)
                    assert outcome(lane_catalog.use_name_cost, *args) == ("return", None)
        finally:
            original_use_name_cost.__globals__[missing_name] = original_attribute
    invalid_row = (FIXTURE_LANES_MODELS[0][1], "invalid", FIXTURE_OUTPUT_TOKENS, FIXTURE_LANES_MODELS[0][0])
    with patch.object(pricing, "price", wraps=pricing.price) as price_calls:
        origin_invalid = outcome(original_use_name_cost, *invalid_row)
        origin_calls = price_calls.call_count
    with patch.object(pricing, "price", wraps=pricing.price) as price_calls:
        composed_invalid = outcome(composed_use_name_cost, *invalid_row)
        assert (composed_invalid, price_calls.call_count) == (origin_invalid, origin_calls)
    rows = [(model, FIXTURE_INPUT_TOKENS, FIXTURE_OUTPUT_TOKENS, lane)
            for lane, model in FIXTURE_LANES_MODELS]
    rows.extend([("unknown-matrix-model", FIXTURE_INPUT_TOKENS, FIXTURE_OUTPUT_TOKENS, "codex"),
                 (FIXTURE_LANES_MODELS[0][1], None, FIXTURE_OUTPUT_TOKENS, FIXTURE_LANES_MODELS[0][0]),
                 (FIXTURE_LANES_MODELS[0][1], "invalid", FIXTURE_OUTPUT_TOKENS, FIXTURE_LANES_MODELS[0][0])])
    for model, input_tokens, output_tokens, lane in rows:
        assert outcome(reference_data_accessors.resolve_use_name_cost, model, input_tokens, output_tokens, lane) == outcome(
            original_use_name_cost, model, input_tokens, output_tokens, lane)
        assert outcome(reference_data_accessors.resolve_use_name_cost, model, input_tokens, output_tokens, lane) == outcome(
            composed_use_name_cost, model, input_tokens, output_tokens, lane)
        for batch in (False, True):
            args = (model, input_tokens, output_tokens, 0, batch, "openai", 0)
            assert outcome(pricing._cost, *args) == outcome(original_cost, *args)
    with patch.object(pricing, "realtime_cost", return_value=FIXTURE_INPUT_TOKENS):
        row = rows[0]
        assert outcome(reference_data_accessors.resolve_use_name_cost, *row) == outcome(original_use_name_cost, *row)
    print("PASS composed pricing and _cost match origin, including exception type and message")


def exercise_no_ambient_stamp_memo():
    """The touched modules introduce no module-level stamp memo or context variable."""
    import ast
    from spendguard.store.reference_data import pricing_accessors, reference_data_accessors
    for module in (lane_value, pricing, pricing_accessors, reference_data_accessors):
        tree = ast.parse(Path(module.__file__).read_text())
        for node in tree.body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                value = node.value
                assert not (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                            and value.func.id == "ContextVar"), module.__name__
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                assert not any(isinstance(target, ast.Name) and "stamp" in target.id.lower()
                               and ("memo" in target.id.lower() or "cache" in target.id.lower())
                               for target in targets), module.__name__
    print("PASS no module-level or context-local stamp price memo")


if __name__ == "__main__":
    exercise_pricing_composition_identity()
    exercise_no_ambient_stamp_memo()


def exercise_stamp_pricing_lazy_import():
    """Package and catalog imports must not load stamp-only pricing."""
    program = """
import sys
import spendguard
name = 'spendguard.store.reference_data.lane_stamp_pricing'
assert name not in sys.modules, 'package eagerly loaded stamp pricing'
from spendguard.store.reference_data import lane_catalog
assert name not in sys.modules, 'catalog eagerly loaded stamp pricing'
"""
    subprocess.run([sys.executable, "-c", program], check=True, env=os.environ.copy())
    print("PASS stamp pricing remains lazy after package and catalog imports")


if __name__ == "__main__":
    exercise_stamp_pricing_lazy_import()


def exercise_stamp_preimport_dispatch_identity():
    """A pre-import replacement cannot become a genuine dispatch link."""
    program = '''
import sys
from spendguard.store.reference_data import lane_catalog, pricing, reference_data_accessors as accessors
name = "spendguard.store.reference_data.lane_stamp_pricing"
assert name not in sys.modules
link, replacement_kind = sys.argv[1:]
replacement = None if replacement_kind == "none" else lambda *args, **kwargs: 7.0
if link == "accessor":
    getattr(accessors, "resolve_use_name_cost")
    accessors.resolve_use_name_cost = replacement
elif link == "resolver":
    accessors._inbound_reference_data_resolvers["use_name_cost"] = replacement
elif link == "catalog":
    lane_catalog.use_name_cost = replacement
elif link == "realtime":
    pricing.realtime_cost = replacement
else:
    pricing._cost = replacement
from spendguard.store.reference_data import lane_stamp_pricing
assert not lane_stamp_pricing.lane_stamp_dispatch_is_genuine(accessors, vars(lane_catalog)), link
'''
    for link in ("accessor", "resolver", "catalog", "realtime", "cost"):
        for replacement_kind in ("none", "callable"):
            subprocess.run([sys.executable, "-c", program, link, replacement_kind], check=True, env=os.environ.copy())
    print("PASS ten fresh-process pre-import replacements reject card dispatch")


if __name__ == "__main__":
    exercise_stamp_preimport_dispatch_identity()


def exercise_stamp_dispatch_origin_matrix():
    """Compare each prefix against origin wiring across replacement timings."""
    program = '''
import ast
import contextlib
import os
import runpy
import sys
from pathlib import Path
from unittest.mock import patch
link, timing, replacement_kind, home, checkout = sys.argv[1:]
helper_path = Path(checkout) / "tests/test_lane_stamp_drain_retry_regressions.py"
sys.path.insert(0, str(helper_path.parent))
sys.argv = [str(helper_path), "--owned-temp-home", home]
helper = runpy.run_path(str(helper_path), run_name="stamp_matrix_helpers")
from spendguard.store.reference_data import lane_catalog, pricing, reference_data_accessors as accessors
assert "spendguard.store.reference_data.lane_stamp_pricing" not in sys.modules
replacement = None if replacement_kind == "none" else lambda *args, **kwargs: 7.0
link_owner, link_name = {
    "accessor": (accessors, "resolve_use_name_cost"),
    "resolver": (accessors._inbound_reference_data_resolvers, "use_name_cost"),
    "catalog": (lane_catalog, "use_name_cost"),
    "realtime": (pricing, "realtime_cost"),
    "cost": (pricing, "_cost"),
}[link]
def replace_link(stack):
    if link == "resolver":
        stack.enter_context(patch.dict(link_owner, {link_name: replacement}))
    else:
        stack.enter_context(patch.object(link_owner, link_name, replacement))
if timing == "before":
    with contextlib.ExitStack() as stack:
        replace_link(stack)
        from spendguard.store.reference_data import lane_stamp_pricing
        assert not lane_stamp_pricing.lane_stamp_dispatch_is_genuine(accessors, vars(lane_catalog))
else:
    from spendguard.store.reference_data import lane_stamp_pricing
source_path = Path(checkout) / "tests/fixtures/lane_catalog_10a805bb.txt"
source = source_path.read_text()
node = next(item for item in ast.parse(source).body if isinstance(item, ast.FunctionDef) and item.name == "use_name_cost")
namespace = dict(vars(lane_catalog))
exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(source_path), "exec"), namespace)
origin_cost = namespace["use_name_cost"]
origin = helper["regression_origin_stamp_module"]()
branch = helper["lane_value"]
row = helper["REGRESSION_ROW"]
def run_case(module, origin_wiring, count):
    with contextlib.ExitStack() as stack:
        if origin_wiring:
            stack.enter_context(patch.object(lane_catalog, "use_name_cost", origin_cost))
            stack.enter_context(patch.dict(accessors._inbound_reference_data_resolvers, {
                "use_name_cost": lambda *args, **kwargs: lane_catalog.use_name_cost(*args, **kwargs)}))
        if timing != "mid":
            replace_link(stack)
        def rows():
            yield row
            if count > 1:
                if timing == "mid":
                    with contextlib.ExitStack() as replacement_stack:
                        replace_link(replacement_stack)
                        yield row
                else:
                    yield row
        return helper["run_regression_stamp"](rows, module)
for count in (1, 2):
    actual = run_case(branch, False, count)
    expected = run_case(origin, True, count)
    assert actual == expected, (link, timing, replacement_kind, count, actual, expected)
'''
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-lane-regression-") as matrix_home:
        for link in ("accessor", "resolver", "catalog", "realtime", "cost"):
            for timing in ("before", "after", "mid"):
                for replacement_kind in ("none", "callable"):
                    subprocess.run([sys.executable, "-c", program, link, timing, replacement_kind, matrix_home, str(STAMP_EQUIVALENCE_CHECKOUT)],
                                   check=True, env=dict(os.environ, SPENDGUARD_HOME=matrix_home))
    print("PASS 30 dispatch scenarios, each matching origin for both row prefixes")


if __name__ == "__main__":
    exercise_stamp_dispatch_origin_matrix()
