"""Compare deterministic scope/context schedules with an independent admission model."""

import asyncio
import contextvars
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.manage.admission import billed_ceiling_door
from spendguard.manage.admission import billed_ceiling_scope as scope_module
from spendguard import config as violation_event_config
from spendguard.config import read_billed_scope_violations
from spendguard.manage.admission.billed_ceiling_scope import (
    BilledBoundViolation,
    BilledCeilingRefused,
    UnboundedBilledRequestRefused,
    billed_request_ceiling,
    current_billed_ceiling_active,
    reserve_billed_request,
    settle_billed_request,
)

INTERLEAVING_SEEDS = (13, 28, 47, 71, 96, 113, 136, 163)
MODEL_CEILINGS = (2, 3, 4)
MODEL_BOUNDS = (1, 2)
MODEL_ACTUALS = (0, 1, 2, 3)
RANDOM_PROGRAM_STEPS = 30
INTERLEAVING_EVENT_TIMEOUT_SECONDS = 10
INTERLEAVING_SINK_WORKERS = 2
MIN_SDK_OUTCOMES_PER_PROGRAM = 1
MODEL_REPLAY_TIMEOUT_SECONDS = 60
MODEL_POOL_WORKERS = 1
EMPTY_DOOR_CEILING = 0
PROBE_BOUND = 1
PROBE_CEILING = 4
PROBE_OVER_BOUND = 2
MODEL_REACH = set()
MODEL_GENERATED_REACH = set()
MODEL_REQUIRED_GENERATED_PROBES = {"sdk", "async", "blocked-sink", "sink-failure", "in-flight-close", "same-label", "spool-recovery", "sequence"}
MODEL_REQUIRED_REACH = {"open", "close", "copy", "admit", "settle", "sdk", "async", "blocked-sink",
                        "first-refuses", "second-refuses", "violated-scope-refuses", "ambiguity-refusal",
                        "late-violation", "in-flight-at-close", "sink-failure", "sdk-success",
                        "sdk-provider_exception", "sdk-timeout", "same-label", "spool-recovery", "sequence"}


class InvalidBilledModelReplay(Exception):
    """A reduced program omitted a required earlier operation."""


class ScopeInterleavingOracle:
    """A deliberately small implementation of the specification, independent of the gate."""

    def __init__(self):
        self.scopes = {}
        self.requests = {}

    def open_scope(self, name, ceiling):
        MODEL_REACH.add("open")
        self.scopes[name] = {"ceiling": ceiling, "open": True, "settled": 0,
                             "outstanding": 0, "requests": [], "violations": 0, "late": 0}

    def admit(self, request, chain, bound):
        MODEL_REACH.add("admit")
        governing = [name for name in reversed(chain) if self.scopes[name]["open"]]
        if not governing:
            governing = [name for name, state in self.scopes.items() if state["open"]]
            if len(governing) > 1:
                MODEL_REACH.add("ambiguity-refusal")
                return False
        for index, name in enumerate(governing):
            state = self.scopes[name]
            if state["violations"]:
                MODEL_REACH.add("violated-scope-refuses")
                return False
            if state["settled"] + state["outstanding"] + bound > state["ceiling"]:
                MODEL_REACH.add("first-refuses" if index == 0 else "second-refuses")
                return False
        for name in governing:
            state = self.scopes[name]
            state["outstanding"] += bound
            state["requests"].append(request)
        self.requests[request] = (governing, bound)
        return True

    def settle(self, request, actual):
        MODEL_REACH.add("settle")
        governing, bound = self.requests[request]
        if actual is None:
            return
        for name in governing:
            state = self.scopes[name]
            state["outstanding"] -= bound
            state["settled"] += actual
            if actual > bound:
                state["violations"] += 1
                state["late"] += not state["open"]
                if not state["open"]:
                    MODEL_REACH.add("late-violation")


def check_scope_model_states(oracle, actual_scopes):
    for name, expected in oracle.scopes.items():
        snapshot = actual_scopes[name].billed_ceiling_snapshot()
        assert [record["intent"] for record in snapshot["requests"]] == expected["requests"], name
        assert snapshot["settled"] == expected["settled"], name
        assert snapshot["outstanding"] == expected["outstanding"], name
        assert snapshot["bound_violation_count"] == expected["violations"], name
        assert snapshot["late_bound_violation_count"] == expected["late"], name
        events = read_billed_scope_violations(snapshot["scope_id"])
        assert [event["sequence"] for event in events] == sorted(event["sequence"] for event in events), name
        assert len(events) == expected["violations"], name
        assert sum(event["late"] for event in events) == expected["late"], name
        if not expected["violations"]:
            assert snapshot["settled"] + snapshot["outstanding"] <= expected["ceiling"], name


def run_billed_scope_model_program(seed, replay=None):
    rng = random.Random(seed)
    schedule_rng = random.Random(seed)
    pool_settles_first, ambiguity_first, nested_settles_first = (
        schedule_rng.choice((True, False)) for _ in range(3))
    oracle = ScopeInterleavingOracle()
    scopes, managers, tokens = {}, {}, {}
    contexts = {"main": contextvars.Context(), "other": contextvars.Context()}
    chains = {"main": [], "other": []}
    history = []

    def open_model_scope(name, context, ceiling=None):
        ceiling = rng.choice(MODEL_CEILINGS) if ceiling is None else ceiling
        history.append(("open", name, context, ceiling))
        manager = billed_request_ceiling(ceiling)
        scopes[name] = contexts[context].run(manager.__enter__)
        managers[name] = (manager, context)
        chains[context].append(name)
        oracle.open_scope(name, ceiling)
        check_scope_model_states(oracle, scopes)

    def close_model_scope(name, with_exception=False):
        MODEL_REACH.add("close")
        history.append(("close", name, with_exception))
        manager, context = managers[name]
        oracle.scopes[name]["open"] = False
        chains[context].remove(name)
        try:
            if with_exception:
                error = LookupError("scope body")
                def close_during_exception():
                    try:
                        raise error
                    except LookupError:
                        manager.__exit__(LookupError, error, None)
                        raise
                try:
                    contexts[context].run(close_during_exception)
                except LookupError as propagated:
                    assert propagated is error
                    if oracle.scopes[name]["violations"]:
                        assert isinstance(propagated.__context__, BilledBoundViolation), name
            else:
                contexts[context].run(manager.__exit__, None, None, None)
        except BilledBoundViolation:
            assert oracle.scopes[name]["violations"] and not with_exception
        else:
            assert with_exception or not oracle.scopes[name]["violations"]
        check_scope_model_states(oracle, scopes)

    def admit_model_request(name, context, pool=False, bound=None):
        bound = rng.choice(MODEL_BOUNDS) if bound is None else bound
        history.append(("admit", name, context, bound, pool))
        expected = oracle.admit(name, [] if pool else chains[context], bound)
        try:
            if pool:
                with ThreadPoolExecutor(max_workers=MODEL_POOL_WORKERS) as executor:
                    token = executor.submit(reserve_billed_request, name, "model", bound).result()
            else:
                token = contexts[context].run(reserve_billed_request, name, "model", bound)
        except (BilledCeilingRefused, UnboundedBilledRequestRefused):
            assert not expected, name
        else:
            assert expected, name
            tokens[name] = token
        check_scope_model_states(oracle, scopes)

    def settle_model_request(name, actual):
        if name not in tokens:
            return
        history.append(("settle", name, actual))
        settle_billed_request(tokens[name], actual, outcome="unknown" if actual is None else "usage")
        oracle.settle(name, actual)
        check_scope_model_states(oracle, scopes)

    try:
        if replay is not None:
            for action in replay:
                kind, *args = action
                if kind == "open":
                    name, context, ceiling = args
                    if context not in contexts or name in scopes:
                        raise InvalidBilledModelReplay()
                    open_model_scope(name, context, ceiling)
                elif kind == "copy":
                    source, target = args
                    if source not in contexts or target in contexts:
                        raise InvalidBilledModelReplay()
                    contexts[target] = contexts[source].copy()
                    chains[target] = chains[source].copy()
                elif kind == "close":
                    name, with_exception = args
                    if name not in managers:
                        raise InvalidBilledModelReplay()
                    _, context = managers[name]
                    if not chains[context] or chains[context][-1] != name:
                        raise InvalidBilledModelReplay()
                    close_model_scope(name, with_exception)
                elif kind == "admit":
                    name, context, bound, pool = args
                    if context not in contexts:
                        raise InvalidBilledModelReplay()
                    admit_model_request(name, context, pool, bound)
                elif kind == "settle":
                    name, actual = args
                    if name not in tokens:
                        raise InvalidBilledModelReplay()
                    settle_model_request(name, actual)
                elif kind == "registry_empty":
                    assert not current_billed_ceiling_active()
                elif kind == "door":
                    if current_billed_ceiling_active():
                        raise InvalidBilledModelReplay()
                    verify_billed_door_admission_open_order()
                elif kind == "probe":
                    if current_billed_ceiling_active():
                        raise InvalidBilledModelReplay()
                    run_generated_billed_probe(*args)
                else:
                    raise InvalidBilledModelReplay()
            return
        open_model_scope("outer", "main")
        contexts["stale"] = contexts["main"].copy()
        chains["stale"] = chains["main"].copy()
        MODEL_REACH.add("copy")
        history.append(("copy", "main", "stale"))
        admit_model_request("pool", "main", pool=True)
        if pool_settles_first:
            settle_model_request("pool", None)
        open_model_scope("inner", "main")
        contexts["partly_stale"] = contexts["main"].copy()
        chains["partly_stale"] = chains["main"].copy()
        history.append(("copy", "main", "partly_stale"))
        if ambiguity_first:
            admit_model_request("ambiguous", "other", pool=True)
        admit_model_request("nested", "main")
        if not pool_settles_first:
            settle_model_request("pool", None)
        if not ambiguity_first:
            admit_model_request("ambiguous", "other", pool=True)
        if nested_settles_first:
            settle_model_request("nested", rng.choice(MODEL_ACTUALS))
            close_model_scope("inner")
        else:
            close_model_scope("inner")
            settle_model_request("nested", rng.choice(MODEL_ACTUALS))
        admit_model_request("partly-stale", "partly_stale")
        settle_model_request("partly-stale", None)
        admit_model_request("after-settlement", "main")
        settle_model_request("after-settlement", None)
        close_model_scope("outer", with_exception=True)
        open_model_scope("replacement", "other")
        admit_model_request("stale", "stale")
        settle_model_request("stale", None)
        close_model_scope("replacement")
        # Generate additional legal operations, including copies that outlive their
        # scopes. The model chooses governance from the state at each admission.
        pending = []
        for step in range(RANDOM_PROGRAM_STEPS):
            operation = rng.choice(("open", "close", "copy", "admit", "settle", "sdk", "async",
                                    "blocked-sink", "sink-failure", "in-flight-close", "same-label",
                                    "spool-recovery", "sequence"))
            context = rng.choice(tuple(contexts))
            if operation == "open" and context in ("main", "other"):
                open_model_scope(f"generated-scope-{step}", context)
            elif operation == "close" and context in ("main", "other") and chains[context]:
                close_model_scope(chains[context][-1], with_exception=rng.choice((True, False)))
            elif operation == "copy":
                copied = f"generated-context-{step}"
                contexts[copied] = contexts[context].copy()
                chains[copied] = chains[context].copy()
                history.append(("copy", context, copied))
            elif operation == "admit":
                request = f"generated-request-{step}"
                admit_model_request(request, context, pool=rng.choice((True, False)))
                if request in tokens:
                    pending.append(request)
            elif operation == "settle" and pending:
                request = pending.pop(rng.randrange(len(pending)))
                settle_model_request(request, rng.choice((*MODEL_ACTUALS, None)))
            elif not current_billed_ceiling_active():
                if operation in MODEL_REQUIRED_GENERATED_PROBES:
                    value = (rng.choice(INTERLEAVING_SEEDS) if operation == "sdk"
                             else rng.choice((*MODEL_ACTUALS, None)))
                    history.append(("probe", operation, value))
                    run_generated_billed_probe(operation, value)
                    MODEL_GENERATED_REACH.add(operation)
        for context in ("main", "other"):
            while chains[context]:
                close_model_scope(chains[context][-1], with_exception=rng.choice((True, False)))
        for request in pending:
            settle_model_request(request, rng.choice((*MODEL_ACTUALS, None)))
        history.append(("registry_empty",))
        assert not current_billed_ceiling_active()
        history.append(("door",))
        verify_billed_door_admission_open_order()
    except BaseException as error:
        if replay is not None:
            raise
        reduced = reduce_billed_model_failure(history, error, sys.argv[1] if len(sys.argv) > 1 else "")
        raise AssertionError(f"seed={seed}; reduced program={reduced!r}") from error


def run_generated_billed_probe(kind, value):
    probes = {"sdk": lambda: verify_model_sdk_outcomes(value),
              "async": verify_billed_async_contexts,
              "blocked-sink": verify_billed_blocked_event_sink,
              "sink-failure": verify_billed_failed_event_sink,
              "in-flight-close": lambda: verify_billed_close_with_inflight_request(value),
              "same-label": verify_billed_same_label_identity,
              "spool-recovery": verify_billed_spool_recovery,
              "sequence": verify_billed_sequence_order}
    probes[kind]()


def verify_billed_door_admission_open_order():
    """Open while an earlier admitted SDK call is in flight, with no timing sleeps."""
    sent, finish, checked, resume = Event(), Event(), Event(), Event()
    lock_owned = []
    original_active = billed_ceiling_door.current_billed_ceiling_active

    def inspect_ordered_door_check():
        lock_owned.append(billed_ceiling_door._billed_ceiling_lock._is_owned())
        active = original_active()
        checked.set()
        if not lock_owned[-1]:
            assert resume.wait(INTERLEAVING_EVENT_TIMEOUT_SECONDS)
        return active

    def fake_provider_send(resource, **request):
        sent.set()
        assert finish.wait(INTERLEAVING_EVENT_TIMEOUT_SECONDS)
        return request

    door = billed_ceiling_door.scoped_sdk_call_wrapper(fake_provider_send, lambda result: None, False)
    with patch.object(billed_ceiling_door, "current_billed_ceiling_active", inspect_ordered_door_check):
        with ThreadPoolExecutor(max_workers=MODEL_POOL_WORKERS) as executor:
            future = executor.submit(door, object())
            assert checked.wait(INTERLEAVING_EVENT_TIMEOUT_SECONDS)
            try:
                if lock_owned[-1]:
                    assert sent.wait(INTERLEAVING_EVENT_TIMEOUT_SECONDS)
                with billed_request_ceiling(EMPTY_DOOR_CEILING) as scope:
                    resume.set()
                    assert sent.wait(INTERLEAVING_EVENT_TIMEOUT_SECONDS)
                    finish.set()
                    assert future.result() == {}
                    assert lock_owned == [True], "door check is outside admission lock"
                    assert scope.billed_ceiling_snapshot()["admitted"] == 0
            finally:
                resume.set()
                finish.set()


def verify_billed_close_with_inflight_request(actual):
    """Close in the owner thread while an admitted worker waits to settle."""
    admitted, release = Event(), Event()
    oracle = ScopeInterleavingOracle()
    oracle.open_scope("concurrent", PROBE_CEILING)
    manager = billed_request_ceiling(PROBE_CEILING)
    scope = manager.__enter__()

    def worker_settles_after_close():
        token = reserve_billed_request("in-flight", "model", PROBE_BOUND)
        admitted.set()
        assert release.wait(INTERLEAVING_EVENT_TIMEOUT_SECONDS)
        settle_billed_request(token, actual, outcome="unknown" if actual is None else "usage")

    with ThreadPoolExecutor(max_workers=MODEL_POOL_WORKERS) as executor:
        future = executor.submit(worker_settles_after_close)
        try:
            assert admitted.wait(INTERLEAVING_EVENT_TIMEOUT_SECONDS)
            assert oracle.admit("in-flight", [], PROBE_BOUND)
            manager.__exit__(None, None, None)
            oracle.scopes["concurrent"]["open"] = False
            MODEL_REACH.add("in-flight-at-close")
        finally:
            release.set()
        future.result()
    oracle.settle("in-flight", actual)
    check_scope_model_states(oracle, {"concurrent": scope})


def verify_billed_exception_attachment():
    """A violation is attached to the original exception on exceptional exit."""
    try:
        with billed_request_ceiling(PROBE_CEILING):
            token = reserve_billed_request("exception", "model", PROBE_BOUND)
            settle_billed_request(token, PROBE_OVER_BOUND, outcome="usage")
            raise LookupError("scope body")
    except LookupError as error:
        assert isinstance(error.__context__, BilledBoundViolation)
    else:
        raise AssertionError("scope body exception did not propagate")


def verify_model_sdk_outcomes(seed):
    """Exercise the SDK wrapper and real reservation with an offline provider."""
    from spendguard.store import reference_data

    rng = random.Random(seed)
    candidates = ("success", "provider_exception", "timeout")
    outcomes = rng.sample(candidates, rng.randint(MIN_SDK_OUTCOMES_PER_PROGRAM, len(candidates)))
    resource = SimpleNamespace(_client=SimpleNamespace(max_retries=0))
    with patch.object(billed_ceiling_door, "_scoped_sdk_provider", return_value="openai"), \
         patch.object(reference_data, "strict_request_billed_bound", return_value=PROBE_BOUND):
        with billed_request_ceiling(PROBE_CEILING) as scope:
            for outcome in outcomes:
                def offline_provider(_resource, *, selected_outcome=outcome, **request):
                    if selected_outcome == "provider_exception":
                        raise ValueError("provider failed")
                    if selected_outcome == "timeout":
                        raise TimeoutError("provider timed out")
                    return request

                door = billed_ceiling_door.scoped_sdk_call_wrapper(offline_provider, lambda result: None, False)
                try:
                    response = door(resource, model="model")
                except (ValueError, TimeoutError):
                    assert outcome != "success"
                else:
                    assert outcome == "success" and response == {"model": "model"}
                MODEL_REACH.add(f"sdk-{outcome}")
            snapshot = scope.billed_ceiling_snapshot()
            assert snapshot["admitted"] == len(outcomes)
            assert snapshot["outstanding"] == len(outcomes) * PROBE_BOUND
            MODEL_REACH.add("sdk")


def verify_billed_async_contexts():
    """Tasks created on either side of entry and executor workers are governed."""
    async def run_async_context_schedule():
        started, proceed = asyncio.Event(), asyncio.Event()

        async def async_reservation(name):
            started.set()
            await proceed.wait()
            token = reserve_billed_request(name, "model", PROBE_BOUND)
            settle_billed_request(token, 0, outcome="usage")

        earlier = asyncio.create_task(async_reservation("before"))
        await started.wait()
        with billed_request_ceiling(PROBE_CEILING) as scope:
            later = asyncio.create_task(async_reservation("after"))
            proceed.set()
            await asyncio.gather(earlier, later)
            loop = asyncio.get_running_loop()
            token = await loop.run_in_executor(None, reserve_billed_request, "executor", "model", PROBE_BOUND)
            settle_billed_request(token, 0, outcome="usage")
            assert {record["intent"] for record in scope.billed_ceiling_snapshot()["requests"]} == {
                "before", "after", "executor"}

    asyncio.run(run_async_context_schedule())
    MODEL_REACH.add("async")


def verify_billed_blocked_event_sink():
    """Blocked persistence cannot hold the registry lock or stop other scopes."""
    from spendguard.store import configuration

    entered, release, progressed = Event(), Event(), Event()
    original_sink = configuration.record_billed_scope_violation

    def blocked_violation_sink(*args, **kwargs):
        entered.set()
        release.wait()
        return original_sink(*args, **kwargs)

    def admit_and_open_other_scope():
        with billed_request_ceiling(PROBE_CEILING):
            token = reserve_billed_request("unrelated", "model", PROBE_BOUND)
            settle_billed_request(token, 0, outcome="usage")
        progressed.set()

    manager = billed_request_ceiling(PROBE_CEILING)
    scope = manager.__enter__()
    try:
        token = reserve_billed_request("blocked", "model", PROBE_BOUND)
        with patch.object(configuration, "record_billed_scope_violation", blocked_violation_sink):
            with ThreadPoolExecutor(max_workers=INTERLEAVING_SINK_WORKERS) as executor:
                future = executor.submit(settle_billed_request, token, PROBE_OVER_BOUND, outcome="usage")
                try:
                    assert entered.wait(INTERLEAVING_EVENT_TIMEOUT_SECONDS)
                    other = executor.submit(admit_and_open_other_scope)
                    assert progressed.wait(INTERLEAVING_EVENT_TIMEOUT_SECONDS), "registry locked during event write"
                    MODEL_REACH.add("blocked-sink")
                finally:
                    release.set()
                future.result()
                other.result()
        assert scope.billed_ceiling_snapshot()["bound_violation_count"] == 1
    finally:
        try:
            manager.__exit__(None, None, None)
        except BilledBoundViolation:
            pass


def verify_billed_failed_event_sink():
    """An SDK response survives a failed violation event with evidence retained."""
    from spendguard.store import configuration, reference_data

    response = SimpleNamespace(usage=object())
    resource = SimpleNamespace(_client=SimpleNamespace(max_retries=0))
    door = billed_ceiling_door.scoped_sdk_call_wrapper(lambda resource, **request: response, lambda result: (1, 1), False)
    manager = billed_request_ceiling(PROBE_CEILING)
    scope = manager.__enter__()
    try:
        with patch.object(billed_ceiling_door, "_scoped_sdk_provider", return_value="openai"), \
             patch.object(reference_data, "strict_request_billed_bound", return_value=PROBE_BOUND), \
             patch.object(reference_data, "realtime_cost", return_value=PROBE_OVER_BOUND), \
             patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("sink failure")):
            assert door(resource, model="model") is response
        failure = scope.billed_ceiling_snapshot()["violation_event_write_failures"]
        assert failure["count"] == 1
        assert "sink failure" in failure["records"][0]["error"]
        assert failure["records"][0]["violation"]["settled"] == PROBE_OVER_BOUND
        MODEL_REACH.add("sink-failure")
    finally:
        try:
            manager.__exit__(None, None, None)
        except BilledBoundViolation:
            pass



def verify_billed_same_label_identity():
    """A later scope with the same display label cannot replace the first scope."""
    from spendguard.store import configuration

    label = "shared-model-label"
    manager = billed_request_ceiling(PROBE_CEILING, label=label)
    first = manager.__enter__()
    try:
        token = reserve_billed_request("first-scope", "model", PROBE_BOUND)
        with patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("first failure")):
            settle_billed_request(token, PROBE_OVER_BOUND, outcome="usage")
    finally:
        try:
            manager.__exit__(None, None, None)
        except BilledBoundViolation:
            pass
    with billed_request_ceiling(PROBE_CEILING, label=label) as second:
        assert first.scope_id != second.scope_id
        failures = scope_module.reachable_billed_scope_failures(first.scope_id)
        assert failures and failures["count"] == 1
        assert not scope_module.reachable_billed_scope_failures(second.scope_id)["count"]
        assert not read_billed_scope_violations(first.scope_id)
        assert not read_billed_scope_violations(second.scope_id)
    MODEL_REACH.add("same-label")


def verify_billed_spool_recovery():
    """Replay a failed late delivery and suppress a committed duplicate."""
    from spendguard.store import configuration
    from spendguard.manage.admission import budget_ledger_access
    from spendguard.store.money_ledger.ledger_deadletter import drain_spend_deadletter_events
    from spendguard.manage.admission import bulkgate

    manager = billed_request_ceiling(PROBE_CEILING)
    scope = manager.__enter__()
    token = reserve_billed_request("spooled", "model", PROBE_BOUND)
    manager.__exit__(None, None, None)
    signature = scope.scope_id
    metadata = (PROBE_CEILING, PROBE_BOUND, 0, PROBE_BOUND, PROBE_BOUND, 0, 0, "[]", scope.label, scope.scope_id)
    bulkgate._record_eval_for_test(signature, "model bar", True, test_identity=None, ceiling_metadata=metadata)
    before = bulkgate.gate_status(signature)
    with patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("model sink failure")):
        settle_billed_request(token, PROBE_OVER_BOUND, outcome="usage")
    assert not read_billed_scope_violations(scope.scope_id)
    assert bulkgate.gate_status(signature)["eval_scope_late_bound_violation_count"] == before["eval_scope_late_bound_violation_count"]
    spool = budget_ledger_access.spend_event_retry_paths()[0]
    payload = next(json.loads(line) for line in spool.read_text().splitlines()
                   if line.startswith('{') and 'billed_violation_delivery_failure' in line
                   and json.loads(line)['billed_violation_delivery_failure']['violation']['scope_id'] == scope.scope_id)
    report = drain_spend_deadletter_events([spool])
    assert report["committed"] >= PROBE_BOUND
    events = read_billed_scope_violations(scope.scope_id)
    assert len(events) == 1 and events[0]["late"]
    assert bulkgate.gate_status(signature)["eval_scope_late_bound_violation_count"] == 1
    failure = payload["billed_violation_delivery_failure"]
    configuration.record_billed_scope_violation(failure["scope_label"], failure["violation"], late=failure["late"])
    assert read_billed_scope_violations(scope.scope_id) == events
    child = subprocess.run(
        [sys.executable, "-c", "import json,sys; from spendguard.config import read_billed_scope_violations; "
         "print(json.dumps(read_billed_scope_violations(sys.argv[1])))", scope.scope_id],
        capture_output=True, text=True, check=True, timeout=MODEL_REPLAY_TIMEOUT_SECONDS)
    assert json.loads(child.stdout.splitlines()[-1]) == events
    MODEL_REACH.add("spool-recovery")


def verify_billed_construction_fallback():
    """A failed first construction cannot discard either nested scope's audit."""
    from spendguard.store.configuration import copy_billed_delivery_fallback

    class UnreadableBilledField(dict):
        def __getitem__(self, key):
            if key == "settled":
                raise ValueError("field unavailable")
            return super().__getitem__(key)

    outer_manager = billed_request_ceiling(PROBE_CEILING)
    inner_manager = billed_request_ceiling(PROBE_CEILING)
    outer = outer_manager.__enter__()
    inner = inner_manager.__enter__()
    original = scope_module._pending_billed_violations
    attempts = []
    expected = {}
    def fail_first_construction(scope, record):
        attempts.append(scope)
        expected[scope.scope_id] = dict(record)
        if len(attempts) == PROBE_BOUND:
            raise OSError("record construction failed")
        return original(scope, record)
    try:
        token = reserve_billed_request("construction", "model", PROBE_BOUND)
        with patch.object(scope_module, "_pending_billed_violations", fail_first_construction):
            settle_billed_request(token, PROBE_OVER_BOUND, outcome="usage")
        for scope in (outer, inner):
            events = read_billed_scope_violations(scope.scope_id)
            assert len(events) == 1 and events[0]["settled"] == PROBE_OVER_BOUND
            assert all(events[0].get(key) == value for key, value in expected[scope.scope_id].items()), events[0]
        original_fields = expected[outer.scope_id]
        fallback = copy_billed_delivery_fallback(UnreadableBilledField(original_fields))
        assert fallback["construction_omitted_fields"] == ["settled"]
        assert all(fallback[key] == value for key, value in original_fields.items() if key != "settled")
    finally:
        for manager in (inner_manager, outer_manager):
            try:
                manager.__exit__(None, None, None)
            except BilledBoundViolation:
                pass


def verify_billed_sequence_order():
    """Concurrent delivery may reverse arrival but readers order settlement sequence."""
    from spendguard.store import configuration

    entered, release = Event(), Event()
    sink = configuration.record_billed_scope_violation
    def reverse_delivery(*args, **kwargs):
        if args[1]["intent"] == "sequence-first":
            entered.set()
            assert release.wait(INTERLEAVING_EVENT_TIMEOUT_SECONDS)
        return sink(*args, **kwargs)

    manager = billed_request_ceiling(PROBE_CEILING)
    scope = manager.__enter__()
    try:
        first = reserve_billed_request("sequence-first", "model", PROBE_BOUND)
        second = reserve_billed_request("sequence-second", "model", PROBE_BOUND)
        with patch.object(configuration, "record_billed_scope_violation", reverse_delivery):
            with ThreadPoolExecutor(max_workers=INTERLEAVING_SINK_WORKERS) as executor:
                pending = executor.submit(settle_billed_request, first, PROBE_OVER_BOUND, outcome="usage")
                try:
                    assert entered.wait(INTERLEAVING_EVENT_TIMEOUT_SECONDS)
                    settle_billed_request(second, PROBE_OVER_BOUND, outcome="usage")
                finally:
                    release.set()
                pending.result()
        records = read_billed_scope_violations(scope.scope_id)
        assert [record["intent"] for record in records] == ["sequence-first", "sequence-second"]
        assert [record["sequence"] for record in records] == [PROBE_BOUND, PROBE_OVER_BOUND]
        assert [record["sequence"] for record in scope.billed_ceiling_snapshot()["bound_violations"]] == [PROBE_BOUND, PROBE_OVER_BOUND]
    finally:
        try:
            manager.__exit__(None, None, None)
        except BilledBoundViolation:
            pass
    MODEL_REACH.add("sequence")


def verify_billed_event_identity_and_upgrade():
    """Legacy rows survive migration and content, not position, identifies events."""
    from spendguard.store.configuration import config as ledger_config
    from spendguard.store import configuration

    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE TABLE billed_violation_events (scope_label TEXT NOT NULL, detail TEXT NOT NULL, late INTEGER NOT NULL)")
        legacy = ({}, {}, {"scope_id": "legacy", "sequence": PROBE_BOUND},
                  {"scope_id": "legacy", "sequence": PROBE_BOUND, "intent": "different"})
        connection.executemany("INSERT INTO billed_violation_events VALUES (?,?,?)",
                               [("legacy", json.dumps(row), 0) for row in legacy])
        ledger_config._ensure_billed_violation_events(connection)
        rows = connection.execute("SELECT event_key FROM billed_violation_events").fetchall()
        assert len(rows) == len(legacy) and all(row[0] is None for row in rows), rows
    finally:
        connection.close()
    manager = billed_request_ceiling(PROBE_CEILING)
    scope = manager.__enter__()
    try:
        token = reserve_billed_request("identity", "model", PROBE_BOUND)
        settle_billed_request(token, PROBE_OVER_BOUND, outcome="usage")
        first = read_billed_scope_violations(scope.scope_id)[0]
        second = dict(first, intent="different")
        configuration.record_billed_scope_violation(scope.label, second, late=second["late"])
        assert len(read_billed_scope_violations(scope.scope_id)) == 2
    finally:
        try:
            manager.__exit__(None, None, None)
        except BilledBoundViolation:
            pass


def verify_billed_replay_rejects_invalid_payload():
    """Bad violation evidence stays in the spool and does not block valid evidence."""
    from pathlib import Path
    from spendguard.store.money_ledger.ledger_deadletter import drain_spend_deadletter_events

    manager = billed_request_ceiling(PROBE_CEILING)
    scope = manager.__enter__()
    try:
        token = reserve_billed_request("replay-validation", "model", PROBE_BOUND)
        settle_billed_request(token, PROBE_OVER_BOUND, outcome="usage")
        valid = read_billed_scope_violations(scope.scope_id)[0]
        failure = {"scope_label": scope.label, "late": valid["late"], "violation": "invalid"}
        bad = json.dumps({"billed_violation_delivery_failure": failure}) + "\n"
        failure["violation"] = valid
        good = json.dumps({"billed_violation_delivery_failure": failure}) + "\n"
        with tempfile.TemporaryDirectory(prefix="spendguard-agent-model-spool-") as directory:
            spool = Path(directory) / "events.jsonl"
            spool.write_text(bad + good)
            report = drain_spend_deadletter_events([spool])
            assert report["committed"] == 1 and spool.read_text() == bad, report
    finally:
        try:
            manager.__exit__(None, None, None)
        except BilledBoundViolation:
            pass


def install_billed_model_mutation(mutation):
    """Reintroduce one historical defect for an isolated mutation-probe process."""
    original = scope_module._effective_billed_scopes
    if mutation == "pool":
        scope_module._effective_billed_scopes = lambda: original() if scope_module._billed_ceiling_context.get() else ()
    elif mutation == "stale":
        scope_module._effective_billed_scopes = lambda: (
            () if scope_module._billed_ceiling_context.get() and
            scope_module._billed_ceiling_context.get()[-1] not in scope_module._active_billed_scopes else original())
    elif mutation == "nested":
        scope_module._effective_billed_scopes = lambda: original()[:1]
    elif mutation == "late":
        original_record = violation_event_config.record_billed_scope_violation
        violation_event_config.record_billed_scope_violation = lambda label, record, *, late: (
            None if late else original_record(label, record, late=late))
    elif mutation == "door":
        def unlocked_wrapper(orig, act_fn, is_async):
            def call_without_admission_lock(resource, *args, **request):
                if not billed_ceiling_door.current_billed_ceiling_active():
                    return orig(resource, *args, **request)
                reservation = billed_ceiling_door._reserve_sdk_billed_request(resource, args, request)
                try:
                    result = orig(resource, *args, **request)
                except BaseException as error:
                    billed_ceiling_door._settle_sdk_billed_failure(reservation, error)
                    raise
                billed_ceiling_door._settle_sdk_billed_result(reservation, result, act_fn)
                return result
            return call_without_admission_lock
        billed_ceiling_door.scoped_sdk_call_wrapper = unlocked_wrapper
    elif mutation == "sink-lock":
        original_delivery = scope_module._record_all_billed_violations
        def delivery_under_registry_lock(entries):
            with scope_module._billed_ceiling_lock:
                return original_delivery(entries)
        scope_module._record_all_billed_violations = delivery_under_registry_lock
    elif mutation == "sink-response":
        def propagate_sink_failure(entries):
            from spendguard.store.configuration import record_billed_scope_violation
            for scope, record, late in entries:
                record_billed_scope_violation(scope.label, record, late=late)
        scope_module._record_all_billed_violations = propagate_sink_failure
        scope_module._deliver_billed_records_safely = lambda pending, error: propagate_sink_failure(pending)
    elif mutation == "construction-drop":
        def drop_failed_construction(entries):
            try:
                return [scope_module._pending_billed_violations(scope, record) for scope, record in entries], []
            except Exception as error:
                return [], [error]
        scope_module._capture_billed_delivery = drop_failed_construction
    elif mutation == "fallback-drops-fields":
        original_capture = scope_module._capture_billed_delivery
        def capture_without_request_fields(entries):
            pending, errors = original_capture(entries)
            if errors:
                pending = [(scope, {key: value for key, value in record.items()
                                    if key not in ("intent", "model")}, late)
                           for scope, record, late in pending]
            return pending, errors
        scope_module._capture_billed_delivery = capture_without_request_fields
    elif mutation == "dedup-delete":
        from spendguard.store.configuration import config as ledger_config
        original_ensure = ledger_config._ensure_billed_violation_events
        def ensure_deleting_legacy_rows(connection):
            original_ensure(connection)
            connection.execute("DELETE FROM billed_violation_events WHERE rowid NOT IN "
                               "(SELECT MIN(rowid) FROM billed_violation_events GROUP BY "
                               "json_extract(detail,'$.scope_id'),json_extract(detail,'$.sequence'))")
        ledger_config._ensure_billed_violation_events = ensure_deleting_legacy_rows
    elif mutation == "positional-key":
        from spendguard.store.configuration import config as ledger_config
        import spendguard.store.configuration as configuration
        def insert_positional_violation(label, record, *, late):
            with ledger_config.ledger_op("billed_violation_events", ledger_config._ensure_billed_violation_events) as connection:
                key = json.dumps((record.get("scope_id"), record.get("sequence")))
                connection.execute("INSERT OR IGNORE INTO billed_violation_events (scope_label,detail,late,event_key) VALUES (?,?,?,?)",
                                   (label, json.dumps(record), int(late), key))
        ledger_config.record_billed_scope_violation = insert_positional_violation
        configuration.record_billed_scope_violation = insert_positional_violation
    elif mutation == "replay-accepts-nonmapping":
        from spendguard.store.money_ledger import ledger_deadletter
        from spendguard.store.configuration import config as ledger_config
        class AcceptedInvalidViolation(str):
            def keys(self):
                return set()
        original_loads = ledger_deadletter.json.loads
        def accept_invalid_replay_json(*args, **kwargs):
            payload = original_loads(*args, **kwargs)
            if isinstance(payload, dict) and "billed_violation_delivery_failure" in payload:
                failure = payload["billed_violation_delivery_failure"]
                if isinstance(failure.get("violation"), str):
                    failure["violation"] = AcceptedInvalidViolation(failure["violation"])
            return payload
        ledger_deadletter.json.loads = accept_invalid_replay_json
        ledger_deadletter.isinstance = lambda value, kind: (
            True if isinstance(value, AcceptedInvalidViolation) and kind is dict else isinstance(value, kind))
        ledger_config.BILLED_VIOLATION_REQUIRED_FIELDS = frozenset()
    elif mutation == "replay-retain":
        from spendguard.store.money_ledger import ledger_deadletter
        original_retention = ledger_deadletter.spend_deadletter_retention_reason
        ledger_deadletter.spend_deadletter_retention_reason = lambda payload, limit: (
            "requires review" if payload.get("billed_violation_delivery_failure") else original_retention(payload, limit))
    elif mutation == "spool-read":
        from spendguard.manage.admission import budget_ledger_access
        original_reader = read_billed_scope_violations
        def reader_with_spool(scope_id):
            for path in budget_ledger_access.spend_event_retry_paths():
                if path.exists():
                    for line in path.read_text().splitlines():
                        json.loads(line)
            return original_reader(scope_id)
        violation_event_config.read_billed_scope_violations = reader_with_spool
    elif mutation == "idempotent-key":
        from spendguard.store.configuration import config as ledger_config
        read_billed_scope_violations("initialize")
        with ledger_config.ledger_op("billed_violation_events", ledger_config._ensure_billed_violation_events) as connection:
            connection.execute("DROP INDEX billed_violation_event_identity")
        ledger_config._ensure_billed_violation_events = lambda connection: None
        def insert_duplicate_violation(label, record, *, late):
            with ledger_config.ledger_op("billed_violation_events", ledger_config._ensure_billed_violation_events) as connection:
                connection.execute("INSERT INTO billed_violation_events (scope_label,detail,late) VALUES (?,?,?)",
                                   (label, json.dumps(record), int(late)))
        ledger_config.record_billed_scope_violation = insert_duplicate_violation
        import spendguard.store.configuration as configuration
        configuration.record_billed_scope_violation = insert_duplicate_violation
    elif mutation == "label-lookup":
        original_lookup = scope_module.reachable_billed_scope_failures
        scope_module.reachable_billed_scope_failures = lambda scope_id: original_lookup("shared-model-label")
    elif mutation == "response-identity":
        original_wrapper = billed_ceiling_door.scoped_sdk_call_wrapper
        def wrapper_discarding_provider_response(*args, **kwargs):
            wrapped = original_wrapper(*args, **kwargs)
            def discard_provider_response(*call_args, **call_kwargs):
                wrapped(*call_args, **call_kwargs)
                return None
            return discard_provider_response
        billed_ceiling_door.scoped_sdk_call_wrapper = wrapper_discarding_provider_response
    elif mutation == "attachment":
        original_exit = scope_module._SingleUseBilledCeiling.__exit__
        def exit_without_violation_attachment(manager, *args):
            result = original_exit(manager, *args)
            if args[1] is not None:
                args[1].__context__ = None
            return result
        scope_module._SingleUseBilledCeiling.__exit__ = exit_without_violation_attachment
    else:
        raise ValueError(f"unknown mutation: {mutation}")


def reduce_billed_model_failure(program, error, mutation):
    """Remove each dispensable operation while retaining the same failure."""
    signature = [type(error).__name__, str(error)]
    reduced = list(program)
    with tempfile.TemporaryDirectory() as ledger_home:
        environment = dict(os.environ, SPENDGUARD_HOME=ledger_home)

        def reproduces(candidate):
            result = subprocess.run(
                [sys.executable, __file__, "--replay", mutation],
                input=json.dumps(candidate), capture_output=True, text=True,
                env=environment, timeout=MODEL_REPLAY_TIMEOUT_SECONDS, check=False,
            )
            if result.returncode:
                raise RuntimeError(f"model replay failed: {result.stderr}")
            return json.loads(result.stdout.splitlines()[-1]) == signature

        # Remove large chunks first; the final scan still establishes the
        # single-operation guarantee even when dependencies cross chunks.
        chunk_size = len(reduced) // 2
        while chunk_size:
            offset = 0
            while offset < len(reduced):
                candidate = reduced[:offset] + reduced[offset + chunk_size:]
                if reproduces(candidate):
                    reduced = candidate
                else:
                    offset += chunk_size
            chunk_size //= 2

        # Every successful removal restarts the scan, giving a deterministic
        # single-operation-minimal program for this particular failure signature.
        index = 0
        while index < len(reduced):
            candidate = reduced[:index] + reduced[index + 1:]
            if reproduces(candidate):
                reduced = candidate
                index = 0
            else:
                index += 1
    return reduced


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--replay":
        if sys.argv[2]:
            install_billed_model_mutation(sys.argv[2])
        try:
            run_billed_scope_model_program(INTERLEAVING_SEEDS[0], json.load(sys.stdin))
        except InvalidBilledModelReplay:
            print(json.dumps(["invalid", ""]))
        except BaseException as replay_error:
            print(json.dumps([type(replay_error).__name__, str(replay_error)]))
        else:
            print(json.dumps(["pass", ""]))
        sys.exit()
    if len(sys.argv) > 1:
        install_billed_model_mutation(sys.argv[1])
    from spendguard.manage.admission import budget_ledger_access
    spool = budget_ledger_access.spend_event_retry_paths()[0]
    spool.parent.mkdir(parents=True, exist_ok=True)
    with spool.open("a") as handle:
        handle.write("{malformed\n")
        handle.write(json.dumps({"realtime_log_gap": True}) + "\n")
    for interleaving_seed in INTERLEAVING_SEEDS:
        run_billed_scope_model_program(interleaving_seed)
        verify_model_sdk_outcomes(interleaving_seed)
    for actual_usage in (0, PROBE_BOUND, PROBE_OVER_BOUND, None):
        verify_billed_close_with_inflight_request(actual_usage)
    verify_billed_exception_attachment()
    verify_billed_async_contexts()
    verify_billed_blocked_event_sink()
    verify_billed_failed_event_sink()
    verify_billed_same_label_identity()
    verify_billed_spool_recovery()
    verify_billed_construction_fallback()
    verify_billed_sequence_order()
    verify_billed_event_identity_and_upgrade()
    verify_billed_replay_rejects_invalid_payload()
    missing_reach = MODEL_REQUIRED_REACH - MODEL_REACH
    assert not missing_reach, f"model seeds did not reach: {sorted(missing_reach)}"
    missing_generated = MODEL_REQUIRED_GENERATED_PROBES - MODEL_GENERATED_REACH
    assert not missing_generated, f"model seeds did not generate: {sorted(missing_generated)}"
    print(f"model reach: {', '.join(sorted(MODEL_REACH))}")
    print(f"generated probes: {', '.join(sorted(MODEL_GENERATED_REACH))}")
    print(f"billed scope interleaving model: PASS ({len(INTERLEAVING_SEEDS)} seeds)")
