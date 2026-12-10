"""Compare deterministic scope/context schedules with an independent admission model."""

import contextvars
import json
import os
import random
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from threading import Event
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
MODEL_REPLAY_TIMEOUT_SECONDS = 60
MODEL_POOL_WORKERS = 1
EMPTY_DOOR_CEILING = 0


class InvalidBilledModelReplay(Exception):
    """A reduced program omitted a required earlier operation."""


class ScopeInterleavingOracle:
    """A deliberately small implementation of the specification, independent of the gate."""

    def __init__(self):
        self.scopes = {}
        self.requests = {}

    def open_scope(self, name, ceiling):
        self.scopes[name] = {"ceiling": ceiling, "open": True, "settled": 0,
                             "outstanding": 0, "requests": [], "violations": 0, "late": 0}

    def admit(self, request, chain, bound):
        governing = [name for name in reversed(chain) if self.scopes[name]["open"]]
        if not governing:
            governing = [name for name, state in self.scopes.items() if state["open"]]
            if len(governing) > 1:
                return False
        if any(self.scopes[name]["violations"] or
               self.scopes[name]["settled"] + self.scopes[name]["outstanding"] + bound >
               self.scopes[name]["ceiling"] for name in governing):
            return False
        for name in governing:
            state = self.scopes[name]
            state["outstanding"] += bound
            state["requests"].append(request)
        self.requests[request] = (governing, bound)
        return True

    def settle(self, request, actual):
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


def check_scope_model_states(oracle, actual_scopes):
    for name, expected in oracle.scopes.items():
        snapshot = actual_scopes[name].billed_ceiling_snapshot()
        assert [record["intent"] for record in snapshot["requests"]] == expected["requests"], name
        assert snapshot["settled"] == expected["settled"], name
        assert snapshot["outstanding"] == expected["outstanding"], name
        assert snapshot["bound_violation_count"] == expected["violations"], name
        assert snapshot["late_bound_violation_count"] == expected["late"], name
        events = read_billed_scope_violations(snapshot["label"])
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
        history.append(("close", name, with_exception))
        manager, context = managers[name]
        oracle.scopes[name]["open"] = False
        chains[context].remove(name)
        try:
            if with_exception:
                error = LookupError("scope body")
                contexts[context].run(manager.__exit__, LookupError, error, None)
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
                else:
                    raise InvalidBilledModelReplay()
            return
        open_model_scope("outer", "main")
        contexts["stale"] = contexts["main"].copy()
        chains["stale"] = chains["main"].copy()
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
            operation = rng.choice(("open", "close", "copy", "admit", "settle"))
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
    for interleaving_seed in INTERLEAVING_SEEDS:
        run_billed_scope_model_program(interleaving_seed)
    print(f"billed scope interleaving model: PASS ({len(INTERLEAVING_SEEDS)} seeds)")
