"""Compare the frozen origin stamp with the current stamp at its public boundaries."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-stamp-boundary-matrix-")
import contextlib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

ISOLATION_ARGUMENT = "--owned-temp-home"
ISOLATION_PREFIX = "spendguard-agent-stamp-matrix-"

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
from spendguard.store.reference_data import lane_catalog, pricing, reference_data_accessors
from spendguard.store.spend_search import effective_ledger_admission_deadline, ledger_query_work_scope, ledger_read
from spendguard.store.spend_search.ledger_read_contracts import (
    LedgerReadTimeout, LedgerReadTooLarge, LedgerSettlementIncomplete,
)

config.HOME = owned_home
assert Path(config.db_path()).resolve().is_relative_to(owned_home)

MATRIX_FIXTURE = Path(__file__).parent / "fixtures" / "lane_value_origin_c832723b.txt"
MATRIX_DIGEST = "054afd529f5c2a3746caa9f881e5d6f993fbdd694c653c9878a4680289548b76"
MATRIX_LANE = "codex"
MATRIX_MODEL = "gpt-5"
MATRIX_DATE = "2099-01-01T00:00:00"
MATRIX_ROW = (MATRIX_LANE, MATRIX_DATE, "openai", MATRIX_MODEL, 160, 20, "")
MATRIX_PRICE = 7.0
MATRIX_BUDGET_SECONDS = 5.0
MATRIX_LATE_SECONDS = MATRIX_BUDGET_SECONDS + 1.0
MATRIX_CASES = ("success", "zero rows", "missing ledger", "row cap", "read deadline",
                "pricing deadline", "unknown model", "missing tokens", "catalog replacement",
                "resolver setter", "callable setter", "noncallable catalog", "accessor replacement",
                "realtime replacement", "cost replacement", "mid-stamp cost replacement", "string token replacement",
                "transient resolution failure", "invalid card retry",
                "settlement incomplete", "refresh success")


def matrix_fixed_price(*args, **kwargs):
    return MATRIX_PRICE


def matrix_integer_token_price(use_name, in_tok, out_tok, lane):
    assert isinstance(in_tok, int) and isinstance(out_tok, int)
    return MATRIX_PRICE


def matrix_origin_module():
    source = MATRIX_FIXTURE.read_bytes()
    assert hashlib.sha256(source).hexdigest() == MATRIX_DIGEST
    module = types.ModuleType("spendguard.analyze.treasury.lane_value_matrix_origin")
    module.__package__ = "spendguard.analyze.treasury"
    exec(compile(source, str(MATRIX_FIXTURE), "exec"), module.__dict__)
    return module


def matrix_run_case(module, case):
    writes = []
    clock = [0.0]

    def capture_matrix_write(path, mutate, **kwargs):
        aggregate = {}
        mutate(aggregate)
        writes.append(json.dumps(aggregate, sort_keys=True, separators=(",", ":")).encode())

    def matrix_rows(*args):
        if case == "missing ledger":
            raise FileNotFoundError("missing ledger")
        if case == "row cap":
            raise LedgerReadTooLarge(1, 2)
        if case == "read deadline":
            raise LedgerReadTimeout(MATRIX_BUDGET_SECONDS)
        if case == "settlement incomplete":
            raise LedgerSettlementIncomplete(1, 0)
        if case == "zero rows":
            return
        row = MATRIX_ROW
        if case == "unknown model":
            row = (*row[:3], "unknown-matrix-model", *row[4:])
        if case == "missing tokens":
            row = (*row[:4], None, *row[5:])
        if case == "string token replacement":
            row = (*row[:4], str(row[4]), str(row[5]), *row[6:])
        if case == "pricing deadline":
            with ledger_query_work_scope(deadline_s=MATRIX_BUDGET_SECONDS):
                yield row
                effective_ledger_admission_deadline()
        else:
            yield row
            if case == "invalid card retry":
                yield (row[0], "2099-01-02T00:00:00", *row[2:])
            if case == "mid-stamp cost replacement":
                with patch.object(pricing, "_cost", matrix_fixed_price):
                    yield (row[0], "2099-01-02T00:00:00", *row[2:])

    resolution_count = [0]

    def matrix_transient_card(*args, **kwargs):
        resolution_count[0] += 1
        if resolution_count[0] == 1:
            raise RuntimeError("transient resolution failure")
        return {"in_": MATRIX_PRICE, "out": MATRIX_PRICE, "cached_in": None}

    def matrix_invalid_then_valid_card(*args, **kwargs):
        resolution_count[0] += 1
        return ({"in_": MATRIX_PRICE} if resolution_count[0] == 1 else
                {"in_": MATRIX_PRICE, "out": MATRIX_PRICE})

    def matrix_slow_price(*args, **kwargs):
        clock[0] = MATRIX_LATE_SECONDS
        return MATRIX_PRICE

    with patch.dict(reference_data_accessors._inbound_reference_data_resolvers):
        with contextlib.ExitStack() as stack:
            if module is not lane_value:
                # Origin registers a lambda that looks up the catalog attribute each call.
                reference_data_accessors.set_use_name_cost_resolver(
                    lambda *args, **kwargs: lane_catalog.use_name_cost(*args, **kwargs)
                )
            stack.enter_context(patch.object(module, "ledger_valued_lanes", return_value={MATRIX_LANE}))
            stack.enter_context(patch.object(module, "_subscription_rows", side_effect=matrix_rows))
            stack.enter_context(patch.object(module.config, "update_json", side_effect=capture_matrix_write))
            if case == "catalog replacement":
                stack.enter_context(patch.object(lane_catalog, "use_name_cost", matrix_fixed_price))
            elif case == "resolver setter":
                reference_data_accessors.set_use_name_cost_resolver(matrix_fixed_price)
            elif case == "callable setter":
                reference_data_accessors.set_use_name_cost_resolver(lambda *args, **kwargs: MATRIX_PRICE)
            elif case == "noncallable catalog":
                stack.enter_context(patch.object(lane_catalog, "use_name_cost", None))
            elif case == "accessor replacement":
                stack.enter_context(patch.object(reference_data_accessors, "resolve_use_name_cost", matrix_fixed_price))
            elif case == "realtime replacement":
                stack.enter_context(patch.object(pricing, "realtime_cost", matrix_fixed_price))
            elif case == "cost replacement":
                stack.enter_context(patch.object(pricing, "_cost", matrix_fixed_price))
            elif case == "string token replacement":
                stack.enter_context(patch.object(lane_catalog, "use_name_cost", matrix_integer_token_price))
            elif case == "transient resolution failure":
                stack.enter_context(patch.object(pricing, "price", side_effect=matrix_transient_card))
            elif case == "invalid card retry":
                stack.enter_context(patch.object(pricing, "price", side_effect=matrix_invalid_then_valid_card))
            elif case == "pricing deadline":
                stack.enter_context(patch.object(ledger_read, "time", private_module_time(
                        ledger_read, monotonic=lambda: clock[0])))
                stack.enter_context(patch.object(lane_catalog, "use_name_cost", matrix_slow_price))
                if module is lane_value:
                    original_card_resolver = reference_data_accessors.resolve_use_name_price_card
                    def matrix_slow_card(*args, **kwargs):
                        card = original_card_resolver(*args, **kwargs)
                        clock[0] = MATRIX_LATE_SECONDS
                        return card
                    stack.enter_context(patch.object(reference_data_accessors, "resolve_use_name_price_card", matrix_slow_card))
            try:
                if case == "refresh success":
                    stack.enter_context(patch.object(module, "time", private_module_time(
                            module, time=Mock(return_value=MATRIX_BUDGET_SECONDS))))
                    result = module.refresh_lane_value_if_stale()
                else:
                    result = module.stamp_from_ledger()
                exception = None
            except Exception as error:
                result = None
                exception = (type(error), str(error))
            if case == "invalid card retry":
                assert resolution_count[0] == 2, resolution_count
                record = json.loads(writes[0])["routed_lane_value"][MATRIX_LANE]
                assert record["unpriced_by_day"]["2099-01-01"] == 1, record
                assert record["by_day"]["2099-01-02"] > 0, record
            return result, exception, writes


def run_lane_stamp_boundary_matrix():
    origin = matrix_origin_module()
    for case in MATRIX_CASES:
        expected = matrix_run_case(origin, case)
        actual = matrix_run_case(lane_value, case)
        if case == "settlement incomplete":
            # The origin let one unfinished call stop the whole refresh; now such a read is one more unreadable ledger.
            assert expected[0] is None and expected[1][0] is LedgerSettlementIncomplete and not expected[2], expected
            assert actual == (None, None, []), actual
            continue
        assert expected == actual, f"{case}: origin={expected!r}; branch={actual!r}"
        if case in {"catalog replacement", "resolver setter", "callable setter", "accessor replacement", "realtime replacement", "cost replacement", "string token replacement"}:
            assert expected[0] == {MATRIX_LANE: MATRIX_PRICE}, (case, expected)
        if case in {"missing ledger", "row cap", "read deadline", "pricing deadline"}:
            assert expected == (None, None, []), (case, expected)
        if case in {"unknown model", "missing tokens", "noncallable catalog"}:
            assert expected[0] == {MATRIX_LANE: None}, (case, expected)
        if case == "refresh success":
            assert [tuple(json.loads(write)) for write in expected[2]] == [("routed_lane_value",), ("lane_value_asof",)]
        print(f"PASS {case}: return, exception type and message, aggregate write bytes and order agree")


if __name__ == "__main__":
    run_lane_stamp_boundary_matrix()
