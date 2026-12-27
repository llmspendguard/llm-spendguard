"""Streaming and stamp-local price resolution regressions."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-stamp-drain-retry-regressions-", enabled=__name__ == "__main__")
import datetime
import hashlib
import os
import subprocess
import sys
import tempfile
import threading
import types
from pathlib import Path
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

ISOLATION_ARGUMENT = "--owned-temp-home"
ISOLATION_PREFIX = "spendguard-agent-lane-regression-"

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

from spendguard import config  # noqa: E402
from spendguard.analyze.treasury import lane_value  # noqa: E402
from spendguard.store.reference_data import model_catalog, pricing, reference_data_accessors  # noqa: E402

config.HOME = owned_home
assert Path(config.db_path()).resolve().is_relative_to(owned_home)
REGRESSION_LANE = "codex"
REGRESSION_MODEL = "gpt-5"
REGRESSION_AMBIGUOUS_MODEL = "split-model"
REGRESSION_UNKNOWN_MODEL = "unknown-matrix-model"
REGRESSION_AMBIGUOUS_VENDORS = ("openrouter", "together")
REGRESSION_PREFIX_COUNTS = (1, 2, 3)
REGRESSION_DAY = "2099-01-01T00:00:00"
REGRESSION_ROW = (REGRESSION_LANE, REGRESSION_DAY, "openai", REGRESSION_MODEL, 100, 0, "")
REGRESSION_CARD_A = {"in_": 1.0, "out": 1.0, "cached_in": None}
REGRESSION_CARD_B = {"in_": 2.0, "out": 2.0, "cached_in": None}
REGRESSION_ORIGIN_DIGEST = "054afd529f5c2a3746caa9f881e5d6f993fbdd694c653c9878a4680289548b76"
REGRESSION_ROLLOVER_DAYS = (datetime.date(2099, 1, 1), datetime.date(2099, 1, 2))


def run_regression_stamp(rows, module=lane_value):
    writes = []
    def capture_regression_write(path, mutate, **kwargs):
        value = {}
        mutate(value)
        writes.append(value)
    with patch.object(module, "ledger_valued_lanes", return_value={REGRESSION_LANE}), \
         patch.object(module, "_subscription_rows", side_effect=lambda *args: rows()), \
         patch.object(module.config, "update_json", side_effect=capture_regression_write):
        result = module.stamp_from_ledger()
    assert result is not None
    return writes[0]["routed_lane_value"][REGRESSION_LANE]


def exercise_stamp_streaming():
    events = []
    def rows():
        for index in range(2):
            events.append(("pull", index))
            yield REGRESSION_ROW
    def row_cost(*args, **kwargs):
        events.append(("price", len(events)))
        return 1.0
    with patch.object(reference_data_accessors, "resolve_use_name_card_cost", side_effect=row_cost):
        run_regression_stamp(rows)
    assert [event[0] for event in events] == ["pull", "price", "pull", "price"], events
    print("PASS streaming prices each row before pulling the next")


def exercise_stamp_card_replacement():
    card = [REGRESSION_CARD_A]
    calls = []
    def resolver(*args, **kwargs):
        calls.append(card[0])
        return card[0]
    def rows():
        yield REGRESSION_ROW
        card[0] = REGRESSION_CARD_B
        yield REGRESSION_ROW
    with patch.object(pricing, "price", side_effect=resolver):
        first = run_regression_stamp(rows)
        second = run_regression_stamp(lambda: iter((REGRESSION_ROW,)))
    day = REGRESSION_DAY[:10]
    assert len(calls) == 2 and calls == [REGRESSION_CARD_A, REGRESSION_CARD_B], calls
    assert first["by_day"][day] == second["by_day"][day], (first, second)
    print("PASS replacement during stamp retains card; next stamp sees replacement")


def regression_origin_stamp_module():
    fixture = Path(__file__).parent / "fixtures" / "lane_value_origin_c832723b.txt"
    source = fixture.read_bytes()
    assert hashlib.sha256(source).hexdigest() == REGRESSION_ORIGIN_DIGEST
    module = types.ModuleType("spendguard.analyze.treasury.lane_value_regression_origin")
    module.__package__ = "spendguard.analyze.treasury"
    exec(compile(source, str(fixture), "exec"), module.__dict__)
    return module


def exercise_stamp_resolver_replacement():
    origin = regression_origin_stamp_module()
    def scenario(module, first_card, count):
        calls = []
        def first(*args, **kwargs):
            calls.append("first")
            return first_card
        def second(*args, **kwargs):
            calls.append("second")
            return REGRESSION_CARD_B
        def rows():
            yield REGRESSION_ROW
            pricing.price = second
            if count > 1:
                yield REGRESSION_ROW
        with patch.object(pricing, "price", first):
            current = run_regression_stamp(rows, module)
            following = run_regression_stamp(lambda: iter((REGRESSION_ROW,)), module)
        return current, following, calls
    for count in (1, 2):
        expected, expected_next, expected_calls = scenario(origin, None, count)
        actual, actual_next, actual_calls = scenario(lane_value, None, count)
        assert (actual, actual_next, actual_calls) == (expected, expected_next, expected_calls), count
    original, original_next, _ = scenario(origin, REGRESSION_CARD_A, 2)
    snapshot, snapshot_next, calls = scenario(lane_value, REGRESSION_CARD_A, 2)
    assert snapshot != original and snapshot_next == original_next
    assert calls == ["first", "second"], calls
    print("PASS resolver replacement: each prefix before success equals origin; after success snapshots until next stamp")


def exercise_stamp_transient_failure():
    origin = regression_origin_stamp_module()
    def scenario(module, failing_row, count):
        calls = []
        position = [0]
        def resolver(*args, **kwargs):
            calls.append(position[0])
            if position[0] == failing_row:
                raise RuntimeError("transient resolution failure")
            return REGRESSION_CARD_A
        def rows():
            for index in range(count):
                position[0] = index + 1
                yield REGRESSION_ROW
        with patch.object(pricing, "price", side_effect=resolver):
            current = run_regression_stamp(rows, module)
            position[0] = 0
            following = run_regression_stamp(lambda: iter((REGRESSION_ROW,)), module)
        return current, following, calls
    for count in (1, 2):
        expected, expected_next, expected_calls = scenario(origin, 1, count)
        actual, actual_next, actual_calls = scenario(lane_value, 1, count)
        assert (actual, actual_next, actual_calls) == (expected, expected_next, expected_calls), count
    original, original_next, _ = scenario(origin, 2, 2)
    snapshot, snapshot_next, calls = scenario(lane_value, 2, 2)
    assert snapshot != original and snapshot_next == original_next
    assert calls == [1, 0], calls
    print("PASS transient failure: each prefix before success equals origin; after success is deferred to next stamp")


def exercise_stamp_utc_date_rollover():
    day = [REGRESSION_ROLLOVER_DAYS[0]]
    calls = []
    class RolloverClock:
        @staticmethod
        def now(tz):
            assert tz is datetime.timezone.utc
            return datetime.datetime.combine(day[0], datetime.time(), tzinfo=tz)
    def resolver(*args, **kwargs):
        calls.append(day[0])
        return REGRESSION_CARD_A if day[0] == REGRESSION_ROLLOVER_DAYS[0] else REGRESSION_CARD_B
    def rows():
        yield REGRESSION_ROW
        day[0] = REGRESSION_ROLLOVER_DAYS[1]
        yield REGRESSION_ROW
    clock = types.SimpleNamespace(datetime=RolloverClock, timezone=datetime.timezone)
    with patch.object(model_catalog, "datetime", clock), patch.object(pricing, "price", side_effect=resolver):
        record = run_regression_stamp(rows)
        next_record = run_regression_stamp(lambda: iter((REGRESSION_ROW,)))
    assert calls == list(REGRESSION_ROLLOVER_DAYS), calls
    assert record["by_day"][REGRESSION_DAY[:10]] == next_record["by_day"][REGRESSION_DAY[:10]], record
    print("PASS UTC date rollover takes effect at the next stamp")


def exercise_stamp_thread_isolation():
    first_priced = threading.Event()
    second_priced = threading.Event()
    assignment_lock = threading.Lock()
    assignments = []
    calls = []
    errors = []
    def resolver(*args, **kwargs):
        calls.append(threading.get_ident())
        return REGRESSION_CARD_A
    def coordinated_rows(*args):
        with assignment_lock:
            index = len(assignments)
            assignments.append(index)
        if index:
            assert first_priced.wait(scaled_test_hang_guard_seconds())
        yield REGRESSION_ROW
        if index:
            second_priced.set()
        else:
            first_priced.set()
            assert second_priced.wait(scaled_test_hang_guard_seconds())
        yield REGRESSION_ROW
    def worker():
        try:
            assert lane_value.stamp_from_ledger() is not None
        except Exception as error:
            errors.append(error)
    workers = [threading.Thread(target=worker) for _ in range(2)]
    with patch.object(pricing, "price", side_effect=resolver), \
         patch.object(lane_value, "ledger_valued_lanes", return_value={REGRESSION_LANE}), \
         patch.object(lane_value, "_subscription_rows", side_effect=coordinated_rows), \
         patch.object(lane_value.config, "update_json"):
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(scaled_test_hang_guard_seconds())
    assert not errors and not any(worker.is_alive() for worker in workers), errors
    assert len(calls) == 2 and len(set(calls)) == 2, calls
    print("PASS concurrent scopes resolve separately")


if __name__ == "__main__":
    exercise_stamp_streaming()
    exercise_stamp_card_replacement()
    exercise_stamp_resolver_replacement()
    exercise_stamp_transient_failure()
    exercise_stamp_utc_date_rollover()
    exercise_stamp_thread_isolation()


def exercise_stamp_alias_change():
    alias_records = [{"aliases": [REGRESSION_MODEL], "provider": "openai", "price": REGRESSION_CARD_A}]
    calls = []
    original = pricing.price
    def resolver(*args, **kwargs):
        result = original(*args, **kwargs)
        calls.append(result)
        return result
    def rows():
        yield REGRESSION_ROW
        alias_records[0] = {"aliases": [REGRESSION_MODEL], "provider": "openai", "price": REGRESSION_CARD_B}
        yield REGRESSION_ROW
    with patch.object(model_catalog, "model_record", return_value=None), \
         patch.object(model_catalog, "all_records", side_effect=lambda: {"fixture": alias_records[0]}), \
         patch.object(pricing, "price", side_effect=resolver):
        first = run_regression_stamp(rows)
        second = run_regression_stamp(lambda: iter((REGRESSION_ROW,)))
    day = REGRESSION_DAY[:10]
    assert len(calls) == 2 and first["by_day"][day] == second["by_day"][day], (calls, first, second)
    print("PASS alias replacement takes effect on the next stamp")


if __name__ == "__main__":
    exercise_stamp_alias_change()


def exercise_registered_cost_override():
    origin = regression_origin_stamp_module()
    def custom_cost(*args, **kwargs):
        return 7.0
    with patch.dict(reference_data_accessors._inbound_reference_data_resolvers):
        reference_data_accessors.set_use_name_cost_resolver(custom_cost)
        rows = lambda: iter((REGRESSION_ROW, REGRESSION_ROW))
        assert run_regression_stamp(rows) == run_regression_stamp(rows, origin)
    print("PASS registered cost resolver matches origin")


if __name__ == "__main__":
    exercise_registered_cost_override()


def exercise_stamp_constant_resolution_prefixes():
    """Compare each row prefix, including repeatedly unpriced ambiguous names."""
    origin = regression_origin_stamp_module()
    cards = {f"{vendor}/{REGRESSION_AMBIGUOUS_MODEL}": card for vendor, card in
             zip(REGRESSION_AMBIGUOUS_VENDORS, (REGRESSION_CARD_A, REGRESSION_CARD_B))}
    original_price = pricing.price
    with patch.dict(pricing.PRICING, cards):
        for model in (REGRESSION_MODEL, REGRESSION_UNKNOWN_MODEL, REGRESSION_AMBIGUOUS_MODEL):
            row = (*REGRESSION_ROW[:3], model, *REGRESSION_ROW[4:])
            for count in REGRESSION_PREFIX_COUNTS:
                outcomes = []
                for module in (origin, lane_value):
                    with patch.object(pricing, "price", wraps=original_price) as resolver:
                        result = run_regression_stamp(lambda row=row, count=count: iter((row,) * count), module)
                        outcomes.append((result, resolver.call_count))
                assert outcomes[0][0] == outcomes[1][0], (model, count, outcomes)
                if model == REGRESSION_MODEL:
                    assert outcomes[0][1] == count and outcomes[1][1] == 1, (model, count, outcomes)
                else:
                    assert outcomes[0][1] == outcomes[1][1] == count, (model, count, outcomes)
    print("PASS constant priced, unknown and ambiguous model prefixes match origin row by row")


if __name__ == "__main__":
    exercise_stamp_constant_resolution_prefixes()
