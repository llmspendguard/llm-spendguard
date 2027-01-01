"""A plan-lane call: what it leaves on the thread, which admission it holds, and which ledger ids it writes.

Three promises are proved here through the public ``adapters.call`` and ``vendor_call.call`` entry points, with fake
lane transports, a temp home and no network:

1. A call leaves the thread's call context exactly as it found it, however it ends.
2. A lane attempt that belongs to the call (its first attempt, its retry, or its fallback to another plan lane) is
   not refused as a call nested inside another admission; a lane call genuinely made inside another lane's admission
   still is.
3. Each ledger row has its own id: the call's id names the row for the attempt that served it, and rows that record
   something else (a lane mark that expired, a failed attempt) never take it.

Each proof prints one line. The file exits non-zero when any proof fails.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-plan-lane-call-thread-admission-ledger-")

import datetime
from collections import Counter
import io
import json
import os
import sys
import threading
import tempfile
import traceback
import urllib.error
import uuid
from contextlib import ExitStack, contextmanager
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

MARK_TTL_HOURS = 2
os.environ["SPENDGUARD_ADVISOR_EXECUTOR"] = "pool"
os.environ["SPENDGUARD_LANE_MARK_TTL_HOURS"] = str(MARK_TTL_HOURS)

from spendguard.analyze.measurement import lane_servability, reliability  # noqa: E402
from spendguard.analyze.measurement import bakeoff  # noqa: E402
from spendguard.analyze.treasury import lane_quota_cost  # noqa: E402
from spendguard.generate.execution import adapters, antigravity_exec, embeddings, openai_batch_cli, submit, vendor_call, zai_exec  # noqa: E402
from spendguard.manage.admission.spend_refusal_error import LaneRetryableRefusal, SpendGateRefused  # noqa: E402
from spendguard.manage.routing import best_value, lane_balance  # noqa: E402
from spendguard.manage.token_operations import dispatch, lane_queue, lane_recovery, resource_state, storm_submit  # noqa: E402
from spendguard.platform import lanes  # noqa: E402
from spendguard.store.call_corpus import calls  # noqa: E402
from spendguard.store.configuration import config  # noqa: E402
from spendguard.store.reference_data import catalog, lane_catalog, reference_data_accessors  # noqa: E402

NAMED_MODEL = "openai:gpt-5.6-luna"
LANE_MODELS = {"gemini": "gemini:gemini-3-flash-preview", "zai": "zai:glm-5.3"}
FIRST_LANE = adapters._LANES["gemini"][0]
SECOND_LANE = adapters._LANES["zai"][0]
EXPIRED_MARK_MODELS = ("fixture-expired-mark-a", "fixture-expired-mark-b")
EXPIRED_MARK_INTENT = "spendguard:lane-unserved-expired"
FIXTURE_ANSWER = "fixture answer"
COOLING_SECONDS = 60
ADMISSION_WAIT_SECONDS = 5
VENDOR_CALL_DEADLINE_SECONDS = 30
WORKER_TIMEOUT_SECONDS = 0.05
RESTORATION_CONTENTION_DEADLINE_SECONDS = 0.01
METERED_TOKENS_REMAINING_MARGIN = 1
LANE_CONTENTION_LIMIT = 1
RATE_LIMIT_STATUS = 429
HEADROOM_PREFERRED_PERCENT = 90.0
HEADROOM_OTHER_PERCENT = 40.0
CALLER_ATTRIBUTION = {"intent": "fixture:caller-intent", "who": "fixture-caller", "chain": "fixture-chain"}
OUTER_CALL_LINKAGE = {"root_call": "fixtureouterroot", "attempt": 1}
STORM_ORIGIN_WHO = "fixture-storm-origin"
FIXTURE_PNG_DATA_URL = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")

lane_invocations = []
scripted_lane_replies = {FIRST_LANE: [], SECOND_LANE: []}
scripted_lane_exhaustion = {FIRST_LANE: None, SECOND_LANE: None}
lane_headroom_percent = {}
substitute_models = []


def served_lane_reply():
    return {"text": FIXTURE_ANSWER, "error": None, "in_tok": 3, "out_tok": 2, "latency": 0.01}


def failed_lane_reply():
    return {"error": "fixture lane failure", "text": None}


def timed_out_lane_reply():
    return {"error": "fixture lane timeout", "text": None, "timed_out": True}


def next_scripted_lane_reply(lane):
    lane_invocations.append(lane)
    replies = scripted_lane_replies[lane]
    reply = replies.pop(0) if replies else (
        scripted_lane_exhaustion[lane]() if scripted_lane_exhaustion[lane] else served_lane_reply())
    if isinstance(reply, BaseException):
        raise reply
    return reply


def test_scripted_lane_exhaustion_remains_a_refusal():
    """A recovery poll after the scripted replies run out must still fail."""
    replies = scripted_lane_replies[FIRST_LANE]
    previous_replies = list(replies)
    previous_exhaustion = scripted_lane_exhaustion[FIRST_LANE]
    try:
        replies[:] = [failed_lane_reply()]
        scripted_lane_exhaustion[FIRST_LANE] = failed_lane_reply
        first = next_scripted_lane_reply(FIRST_LANE)
        second = next_scripted_lane_reply(FIRST_LANE)
        assert first.get("error") and second.get("error"), (first, second)
    finally:
        replies[:] = previous_replies
        scripted_lane_exhaustion[FIRST_LANE] = previous_exhaustion


def first_lane_transport(prompt, **kwargs):
    return next_scripted_lane_reply(FIRST_LANE)


class SecondLaneHTTPReply:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *size):
        payload, self.payload = self.payload, b""
        return payload


def second_lane_http_transport(request, owner, context, timeout):
    reply = next_scripted_lane_reply(SECOND_LANE)
    if reply.get("status_code") == RATE_LIMIT_STATUS:
        raise urllib.error.HTTPError("fixture", RATE_LIMIT_STATUS, "limited", {}, io.BytesIO(json.dumps(
            {"error": {"code": "fixture-rate-limit", "message": "fixture rate limit"}}).encode()))
    return SecondLaneHTTPReply(json.dumps({
        "content": [{"type": "text", "text": reply["text"]}],
        "usage": {"input_tokens": reply["in_tok"], "output_tokens": reply["out_tok"]}}).encode())


def prefer_lane(lane):
    lane_headroom_percent.clear()
    lane_headroom_percent.update({FIRST_LANE: HEADROOM_OTHER_PERCENT, SECOND_LANE: HEADROOM_OTHER_PERCENT})
    lane_headroom_percent[lane] = HEADROOM_PREFERRED_PERCENT


def reset_lane_fixture_state(preferred_lane):
    del lane_invocations[:]
    del substitute_models[:]
    for lane in (FIRST_LANE, SECOND_LANE):
        del scripted_lane_replies[lane][:]
        scripted_lane_exhaustion[lane] = None
        resource_state.clear_cooldown(resource_state.lane_key(lane))
        for model in LANE_MODELS.values():
            resource_state.clear_cooldown(resource_state.lane_model_key(lane, model.split(":", 1)[-1]))
    prefer_lane(preferred_lane)


@contextmanager
def fake_plan_lane_transports():
    with ExitStack() as stack:
        replacements = [
            (antigravity_exec, "run_prompt", first_lane_transport),
            (zai_exec, "_open_zai_url", second_lane_http_transport),
            (zai_exec, "_key", lambda: "fixture"),
            (zai_exec, "_base_url", lambda: "file:///fixture"),
            (adapters, "_authoritative_lane_auth_status", lambda lane: {"authed": True, "causes": []}),
            (vendor_call, "served_substitute", lambda provider, model, **kwargs: (model, None)),
            (vendor_call, "known_unserved_reason", lambda *args, **kwargs: None),
            (reference_data_accessors, "resolve_lane_listing_model_ids", lambda lane: [
                model + "-" + tier
                for model in (LANE_MODELS["gemini"].split(":", 1)[1], *EXPIRED_MARK_MODELS)
                for tier in ("low", "medium", "high")
            ] if lane == FIRST_LANE else None),
            (reference_data_accessors, "resolve_request_lane_listing_refresh", lambda *args, **kwargs: None),
            (lane_catalog, "lanes", lambda: [FIRST_LANE, SECOND_LANE]),
            (lane_catalog, "lane_model_for_tier", lambda lane, tier: next(
                model for provider, model in LANE_MODELS.items() if adapters._LANES[provider][0] == lane)),
            (lanes, "lane_auth_status", lambda *args, **kwargs: {"authed": True}),
            (lanes, "lane_headroom", lambda *args, **kwargs: [
                {"lane": lane, "provider": reference_data_accessors.resolve_lane_provider(lane), "known": True,
                 "remaining_pct": percent, "reset_ts": None} for lane, percent in lane_headroom_percent.items()]),
            (lanes, "lanes_status", lambda: {"lanes": [
                {"lane": lane, "enabled": True, "auth": "ok"} for lane in (FIRST_LANE, SECOND_LANE)]}),
            (lane_balance, "quality_equivalent_free_substitutes",
             lambda intent, model, excluded=None, prompt=None, system=None: list(substitute_models)),
            (lane_quota_cost, "apply_anthropic_avoidance", lambda *args, **kwargs: None),
            (lane_quota_cost, "measured_lane_token_cost", lambda *args: {}),
            (reliability, "health_reds", lambda *args, **kwargs: []),
            (config, "shed_lanes", lambda: set()),
            (config, "api_key", lambda *args: None),
        ]
        for owner, symbol, replacement in replacements:
            stack.enter_context(patch.object(owner, symbol, replacement))
        yield


def call_outcome(invoke):
    """Run one call and keep however it ended: its reply, or the error it raised and where."""
    try:
        return {"reply": invoke()}
    except BaseException as raised:  # every exit is evidence here, cancellation included
        frames = traceback.extract_tb(raised.__traceback__)
        return {"raised": f"{type(raised).__name__}: {raised}",
                "at": " <- ".join(f"{os.path.basename(frame.filename)}:{frame.lineno}"
                                  for frame in reversed(frames[-6:]))}


def automatic_choice_call(intent, prompt):
    return call_outcome(lambda: adapters.call(NAMED_MODEL, prompt, reasoning="best-value", intent=intent,
                                              no_metered_fallback=True))


def raised_outcomes(outcomes):
    return [f"{outcome['raised']} (at {outcome['at']})" for outcome in outcomes if "raised" in outcome]


def whole_call_context():
    return dict(calls.current() or {})


def held_admission_keys():
    return [held[2] if held is not None else None for held in dispatch._held()]


def newest_ledger_rowid():
    return ledger_rows_after(0, "max(rowid)")[0][0] or 0


def ledger_rows_after(rowid, columns="id,retry_of,provider,model,executor,outcome,intent"):
    from spendguard.store.spend_search.ledger_read import read_ledger_sql
    from spendguard.store.spend_search.ledger_read_contracts import LedgerSQLReadRequest
    return [tuple(row.values) for row in read_ledger_sql(LedgerSQLReadRequest(
        f"SELECT {columns} FROM calls WHERE rowid > ? ORDER BY rowid", (rowid,)))]


def mark_models_unserved_and_expired(lane, models):
    lane_servability.audit_merge_lane_marks(lane, [], list(models))
    aged = (datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(hours=MARK_TTL_HOURS + 1)).isoformat()

    def age_marks(data):
        for model in models:
            data["lane_unserved_since"][lane][model] = aged
        return data

    catalog.config.update_json(catalog.CATALOG_CACHE, age_marks)
    catalog._CACHE_MEM["mtime"] = None


def clear_lane_marks(lane):
    lane_servability.audit_merge_lane_marks(lane, [], [])
    catalog._CACHE_MEM["mtime"] = None


def assert_calls_served_with_their_own_rows(outcomes, rows, lane):
    assert not raised_outcomes(outcomes), f"a call was not served: {raised_outcomes(outcomes)}"
    replies = [outcome["reply"] for outcome in outcomes]
    assert all(reply.get("text") == FIXTURE_ANSWER and reply.get("executor") == lane for reply in replies), replies
    call_ids = [reply.get("call_id") for reply in replies]
    assert all(call_ids) and len(set(call_ids)) == len(call_ids), f"calls share a ledger id: {call_ids}"
    for call_id in call_ids:
        own_rows = [row for row in rows if row[0] == call_id]
        assert [(row[4], row[5]) for row in own_rows] == [(lane, "ok")], (
            f"call {call_id} is not named by exactly one served row: {own_rows}; all rows: {rows}")
    return call_ids


def test_expired_lane_marks_audited_inside_a_call_keep_their_own_ledger_ids():
    """Two marks on the chosen lane expire while a call is being routed; three calls follow on one thread."""
    intent = "fixture:expired-marks-inside-call"
    reset_lane_fixture_state(FIRST_LANE)
    mark_models_unserved_and_expired(FIRST_LANE, EXPIRED_MARK_MODELS)
    before_rowid = newest_ledger_rowid()
    try:
        outcomes = [automatic_choice_call(intent, f"fixture prompt {index}") for index in range(3)]
        rows = ledger_rows_after(before_rowid)
        call_ids = assert_calls_served_with_their_own_rows(outcomes, rows, FIRST_LANE)
        audit_rows = [row for row in rows if row[6] == EXPIRED_MARK_INTENT]
        assert sorted(row[3] for row in audit_rows) == sorted(EXPIRED_MARK_MODELS), audit_rows
        assert not {row[0] for row in audit_rows} & set(call_ids), f"a mark row took a call's id: {audit_rows}"
        assert not catalog.lane_unserved_ids(FIRST_LANE), catalog.lane_unserved_ids(FIRST_LANE)
    finally:
        clear_lane_marks(FIRST_LANE)


def test_one_expired_lane_mark_does_not_take_the_ledger_id_of_the_call():
    intent = "fixture:one-expired-mark-inside-call"
    reset_lane_fixture_state(FIRST_LANE)
    mark_models_unserved_and_expired(FIRST_LANE, EXPIRED_MARK_MODELS[:1])
    before_rowid = newest_ledger_rowid()
    try:
        outcomes = [automatic_choice_call(intent, "fixture prompt")]
        assert_calls_served_with_their_own_rows(outcomes, ledger_rows_after(before_rowid), FIRST_LANE)
    finally:
        clear_lane_marks(FIRST_LANE)


def test_rooted_audit_row_links_to_the_call_without_taking_the_served_row_id():
    previous = whole_call_context()
    root = uuid.uuid4().hex
    metered_root = uuid.uuid4().hex
    before_rowid = newest_ledger_rowid()
    calls._local.ctx = {**CALLER_ATTRIBUTION, "root_call": root, "attempt": 1}
    try:
        calls.record_call("gemini", LANE_MODELS["gemini"].split(":", 1)[1], "subscription", 0.0,
                          outcome="gate_refused", intent=EXPIRED_MARK_INTENT, executor=FIRST_LANE)
        calls.record_call("gemini", LANE_MODELS["gemini"].split(":", 1)[1], "subscription", 0.0,
                          outcome="ok", disposition="served", executor=FIRST_LANE)
        calls._local.ctx = {**CALLER_ATTRIBUTION, "root_call": metered_root, "attempt": 1}
        calls.record_call("openai", NAMED_MODEL.split(":", 1)[1], "realtime", 0.0, executor="api")
        rows = ledger_rows_after(before_rowid)
    finally:
        calls._local.ctx = previous
    assert len(rows) == 3 and rows[0][0] != root and rows[0][1] == root, rows
    assert rows[1][0] == root and rows[1][1] is None, rows
    assert rows[2][0] == metered_root and rows[2][1] is None, rows


def test_served_row_recording_failure_reaches_the_caller():
    reset_lane_fixture_state(FIRST_LANE)
    from spendguard.store.call_corpus import call_corpus_accessors
    with patch.object(call_corpus_accessors, "resolve_calls_record_call",
                      side_effect=RuntimeError("fixture served-row write fault")):
        outcome = automatic_choice_call("fixture:served-row-write-fault", "fixture prompt")
    assert "fixture served-row write fault" in outcome.get("raised", ""), outcome
    assert whole_call_context() == {} and held_admission_keys() == [], (whole_call_context(), held_admission_keys())


def test_lane_cooled_after_the_model_choice_still_serves_its_own_call():
    """Another worker's rate-limit rejection cools the chosen lane between the choice and the admission."""
    intent = "fixture:lane-cooled-after-choice"
    reset_lane_fixture_state(SECOND_LANE)
    choose = best_value.select_model_effort
    cooled = []

    def choose_then_lane_is_cooled(*args, **kwargs):
        pick = choose(*args, **kwargs)
        if not cooled:
            cooled.append(pick)
            adapters._lane_cool(SECOND_LANE, seconds=COOLING_SECONDS, reason="quota")
        return pick

    before_rowid = newest_ledger_rowid()
    with patch.object(best_value, "select_model_effort", choose_then_lane_is_cooled):
        first = automatic_choice_call(intent, "fixture prompt 0")
    assert not raised_outcomes([first]), f"the chosen lane refused its own call: {raised_outcomes([first])}"
    assert first["reply"].get("executor") == SECOND_LANE and lane_invocations == [SECOND_LANE], (
        first["reply"], lane_invocations)
    later = [automatic_choice_call(intent, f"fixture prompt {index}") for index in (1, 2)]
    assert not raised_outcomes(later), raised_outcomes(later)
    call_ids = [outcome["reply"].get("call_id") for outcome in [first, *later]]
    assert len(set(call_ids)) == len(call_ids), call_ids
    served = [row for row in ledger_rows_after(before_rowid) if row[5] == "ok"]
    assert sorted(row[0] for row in served) == sorted(call_ids), served
    assert whole_call_context() == {} and held_admission_keys() == [], (whole_call_context(), held_admission_keys())


def test_rate_limited_lane_retry_keeps_its_lane_admission_while_the_lane_cools():
    """The lane rejects the first attempt; during the backoff a second worker's rejection extends the cooldown."""
    intent = "fixture:retry-while-lane-cools"
    reset_lane_fixture_state(SECOND_LANE)
    scripted_lane_replies[SECOND_LANE][:] = [{"status_code": RATE_LIMIT_STATUS}]
    suspend = dispatch.suspend_current_admission

    def suspend_then_lane_is_cooled():
        token = suspend()
        adapters._lane_cool(SECOND_LANE, seconds=COOLING_SECONDS, reason="quota")
        return token

    before_rowid = newest_ledger_rowid()
    with patch.object(dispatch, "suspend_current_admission", suspend_then_lane_is_cooled):
        outcome = automatic_choice_call(intent, "fixture prompt")
    assert not raised_outcomes([outcome]), f"the lane refused its own retry: {raised_outcomes([outcome])}"
    assert outcome["reply"].get("executor") == SECOND_LANE and lane_invocations == [SECOND_LANE] * 2, (
        outcome["reply"], lane_invocations)
    rows = ledger_rows_after(before_rowid)
    assert sorted(row[5] for row in rows) == ["lane_failure", "ok"], rows
    assert len({row[0] for row in rows}) == len(rows), rows
    assert whole_call_context() == {} and held_admission_keys() == [], (whole_call_context(), held_admission_keys())


def test_failed_first_lane_falls_back_to_a_second_plan_lane_as_the_same_call():
    intent = "fixture:fallback-to-second-lane"
    reset_lane_fixture_state(FIRST_LANE)
    scripted_lane_replies[FIRST_LANE][:] = [failed_lane_reply() for _ in range(4)]
    scripted_lane_exhaustion[FIRST_LANE] = failed_lane_reply
    substitute_models[:] = [LANE_MODELS["zai"]]
    before_rowid = newest_ledger_rowid()
    outcome = call_outcome(lambda: adapters.call(LANE_MODELS["gemini"], "fixture prompt", intent=intent,
                                                 no_metered_fallback=True))
    assert whole_call_context() == {} and held_admission_keys() == [], (whole_call_context(), held_admission_keys())
    assert not raised_outcomes([outcome]), f"the fallback did not serve the call: {raised_outcomes([outcome])}"
    reply = outcome["reply"]
    assert reply.get("text") == FIXTURE_ANSWER and reply.get("executor") == SECOND_LANE, reply
    assert reply.get("substituted_from") == LANE_MODELS["gemini"], reply
    rows = ledger_rows_after(before_rowid)
    attempts = Counter((row[4], row[5]) for row in rows)
    assert attempts == Counter({(FIRST_LANE, "lane_failure"): lane_invocations.count(FIRST_LANE),
                                (SECOND_LANE, "ok"): lane_invocations.count(SECOND_LANE)}), attempts
    assert len({row[0] for row in rows}) == len(rows), rows
    root = reply.get("call_id")
    assert all(root in (row[0], row[1]) for row in rows), f"rows are not linked by the call id {root}: {rows}"


def test_failed_substitute_metered_attempt_has_its_own_admission():
    reset_lane_fixture_state(FIRST_LANE)
    scripted_lane_replies[FIRST_LANE][:] = [failed_lane_reply() for _ in range(4)]
    scripted_lane_replies[SECOND_LANE][:] = [failed_lane_reply() for _ in range(4)]
    scripted_lane_exhaustion[FIRST_LANE] = failed_lane_reply
    scripted_lane_exhaustion[SECOND_LANE] = failed_lane_reply
    substitute_models[:] = [LANE_MODELS["zai"]]
    metered_admissions = []
    original = adapters._call_once
    def first_fails_under_admission(prompt, **kwargs):
        return failed_lane_reply()

    def substitute_fails_under_admission(prompt, **kwargs):
        return failed_lane_reply()

    def inspect_metered_attempt(*args, **kwargs):
        if kwargs.get("_skip_lane"):
            metered_admissions.append(tuple(held_admission_keys()))
            return {**served_lane_reply(), "cost": 0.0, "executor": "api"}
        return original(*args, **kwargs)

    with patch.object(adapters, "_call_once", inspect_metered_attempt), \
         patch.object(antigravity_exec, "run_prompt", first_fails_under_admission), \
         patch.object(zai_exec, "run_prompt", substitute_fails_under_admission), \
         patch.object(lane_queue, "hold_free_recovery", return_value={
             "error": "fixture recovery exhausted", "_free_hold": {"deadline_exhausted": True}}), \
         patch.object(lane_recovery.LaneRecoveryProof, "authorize_metered_recovery",
                      lambda self, *args: setattr(self, "gate_authorized", True)):
        outcome = call_outcome(lambda: adapters.call(LANE_MODELS["gemini"], "fixture prompt",
                                                 intent="fixture:failed-substitute-metered", allow_metered_fallback=True))
    assert not raised_outcomes([outcome]), outcome
    assert metered_admissions and all(keys == ("vendor:gemini",) for keys in metered_admissions), metered_admissions
    assert held_admission_keys() == [], held_admission_keys()


def test_caller_owned_lane_slot_survives_substitute_handoff():
    reset_lane_fixture_state(FIRST_LANE)
    scripted_lane_replies[FIRST_LANE][:] = [failed_lane_reply() for _ in range(4)]
    scripted_lane_exhaustion[FIRST_LANE] = failed_lane_reply
    substitute_models[:] = [LANE_MODELS["zai"]]
    dispatch.acquire_explicit_lane(FIRST_LANE, ADMISSION_WAIT_SECONDS)
    try:
        outcome = call_outcome(lambda: adapters.call(LANE_MODELS["gemini"], "fixture prompt",
                                                 intent="fixture:caller-owned-fallback", no_metered_fallback=True))
        held_after = held_admission_keys()
    finally:
        dispatch.release_explicit_lane(FIRST_LANE)
    assert not raised_outcomes([outcome]) and outcome["reply"].get("executor") == SECOND_LANE, outcome
    assert held_after == [f"lane:{FIRST_LANE}"], held_after
    assert held_admission_keys() == [], held_admission_keys()


def test_caller_owned_slot_is_reserved_during_contended_fallback():
    reset_lane_fixture_state(FIRST_LANE)
    scripted_lane_exhaustion[FIRST_LANE] = failed_lane_reply
    substitute_models[:] = [LANE_MODELS["zai"]]
    contender_started, contender_acquired, contender_release = threading.Event(), threading.Event(), threading.Event()
    contender_threads = []
    original_release = adapters._FallbackAdmissionHandoff.release_primary
    original_limit = dispatch._limit

    def single_caller_slot(key, default, **kwargs):
        if key == f"lane_concurrency_{FIRST_LANE}":
            return LANE_CONTENTION_LIMIT
        return original_limit(key, default, **kwargs)

    def contend_for_caller_slot(handoff):
        original_release(handoff)
        handoff.restoration_deadline_s = RESTORATION_CONTENTION_DEADLINE_SECONDS
        if contender_threads:
            return

        def contender():
            contender_started.set()
            dispatch.acquire_explicit_lane(FIRST_LANE, ADMISSION_WAIT_SECONDS)
            try:
                contender_acquired.set()
                assert contender_release.wait(scaled_test_hang_guard_seconds())
            finally:
                dispatch.release_explicit_lane(FIRST_LANE)

        thread = threading.Thread(target=contender)
        contender_threads.append(thread)
        thread.start()
        assert contender_started.wait(scaled_test_hang_guard_seconds())
        if dispatch._held() and dispatch._held()[-1] is None:
            assert contender_acquired.wait(scaled_test_hang_guard_seconds())

    with patch.object(dispatch, "_limit", single_caller_slot):
        dispatch.acquire_explicit_lane(FIRST_LANE, ADMISSION_WAIT_SECONDS)
        try:
            with patch.object(adapters._FallbackAdmissionHandoff, "release_primary", contend_for_caller_slot):
                outcome = call_outcome(lambda: adapters.call(
                    LANE_MODELS["gemini"], "fixture prompt", intent="fixture:contended-caller-slot",
                    no_metered_fallback=True))
            held_after = held_admission_keys()
            acquired_before_release = contender_acquired.is_set()
        finally:
            dispatch.release_explicit_lane(FIRST_LANE)
            contender_release.set()
            for thread in contender_threads:
                thread.join(scaled_test_hang_guard_seconds())
                assert not thread.is_alive()
    assert not raised_outcomes([outcome]) and outcome["reply"].get("executor") == SECOND_LANE, outcome
    assert held_after == [f"lane:{FIRST_LANE}"], held_after
    assert not acquired_before_release and contender_acquired.is_set(), contender_acquired.is_set()
    assert held_admission_keys() == [], held_admission_keys()


def test_metered_fallback_admission_uses_direct_path_token_estimate():
    reset_lane_fixture_state(FIRST_LANE)
    scripted_lane_exhaustion[FIRST_LANE] = failed_lane_reply
    prompt = "fixture metered fallback prompt" * 20
    intent = "fixture:metered-fallback-tpm"
    from spendguard.manage.admission import admission_accessors
    estimated = adapters._est_call_tokens(prompt, None, None, model=LANE_MODELS["gemini"], intent=intent)
    remaining = estimated - METERED_TOKENS_REMAINING_MARGIN
    metered_admissions = []
    original_admit = dispatch.admit

    def pace_metered_fallback(vendor, model, deadline_s, **kwargs):
        if kwargs.get("skip_lane"):
            metered_admissions.append(kwargs.get("est_tokens", 0))
            if kwargs.get("est_tokens", 0) > remaining:
                return dispatch._Admission(False, False, False, vendor, model, True,
                                           error="fixture TPM allowance exhausted")
        return original_admit(vendor, model, deadline_s, **kwargs)

    with patch.object(dispatch, "admit", pace_metered_fallback), \
         patch.object(admission_accessors, "resolve__best_ready_alt_lane", return_value=None), \
         patch.object(lane_queue, "hold_free_recovery", return_value={
             "error": "fixture recovery exhausted", "_free_hold": {"deadline_exhausted": True}}), \
         patch.object(lane_recovery.LaneRecoveryProof, "authorize_metered_recovery",
                      lambda self, *args: setattr(self, "gate_authorized", True)):
        outcome = call_outcome(lambda: adapters.call(
            LANE_MODELS["gemini"], prompt, intent=intent, allow_metered_fallback=True))
    assert metered_admissions == [estimated] and estimated > remaining, (metered_admissions, outcome)
    assert "fixture TPM allowance exhausted" in str(outcome), outcome


def test_deliberate_nested_served_calls_write_distinct_linked_rows():
    reset_lane_fixture_state(FIRST_LANE)
    before_rowid = newest_ledger_rowid()
    previous = whole_call_context()
    outer_id = uuid.uuid4().hex
    outer_context = {**CALLER_ATTRIBUTION, "root_call": outer_id, "attempt": 1}
    calls._local.ctx = dict(outer_context)
    try:
        inner = call_outcome(lambda: adapters.call(LANE_MODELS["gemini"], "fixture inner prompt",
                                                   intent="fixture:nested-inner", no_metered_fallback=True))
        assert whole_call_context() == outer_context, whole_call_context()
        calls.record_call("gemini", LANE_MODELS["gemini"].split(":", 1)[1], "subscription", 0.0,
                          outcome="ok", disposition="served", executor=FIRST_LANE)
    finally:
        calls._local.ctx = previous
    rows = ledger_rows_after(before_rowid)
    assert not raised_outcomes([inner]), inner
    assert len(rows) == 2 and {row[0] for row in rows} == {outer_id, inner["reply"]["call_id"]}, rows
    assert outer_id != inner["reply"]["call_id"], rows
    assert next(row for row in rows if row[0] == inner["reply"]["call_id"])[1] == outer_id, rows
    assert all(row[5] == "ok" for row in rows), rows


def test_error_before_dispatch_leaves_the_call_context_as_found():
    """An error raised while the admission is being sized ends the call before any lane runs."""
    intent = "fixture:error-before-dispatch"
    reset_lane_fixture_state(FIRST_LANE)
    before, before_rowid = whole_call_context(), newest_ledger_rowid()
    try:
        with patch.object(adapters, "_est_call_tokens", side_effect=RuntimeError("fixture admission sizing fault")):
            failed = automatic_choice_call(intent, "fixture prompt 0")
        after, held = whole_call_context(), held_admission_keys()
        later = [automatic_choice_call(intent, f"fixture prompt {index}") for index in (1, 2)]
        rows = ledger_rows_after(before_rowid)
    finally:
        calls._local.ctx = dict(before)
    assert "fixture admission sizing fault" in failed.get("raised", ""), failed
    assert after == before and held == [], f"the failed call left {sorted(set(after) - set(before))} on the thread"
    assert_calls_served_with_their_own_rows(later, rows, FIRST_LANE)


def test_error_after_admission_leaves_the_call_context_and_slot_as_found():
    reset_lane_fixture_state(FIRST_LANE)
    before = whole_call_context()
    with patch.object(adapters, "_route_through_queue_enabled", side_effect=RuntimeError("fixture post-admission fault")):
        failed = automatic_choice_call("fixture:post-admission-fault", "fixture prompt")
    after, held = whole_call_context(), held_admission_keys()
    assert "fixture post-admission fault" in failed.get("raised", ""), failed
    assert after == before and held == [], (after, held)


def test_nested_vendor_call_stop_restores_the_outer_call_context():
    reset_lane_fixture_state(SECOND_LANE)
    previous = whole_call_context()
    outer = {**CALLER_ATTRIBUTION, **OUTER_CALL_LINKAGE}
    calls._local.ctx = dict(outer)
    try:
        with patch.object(vendor_call, "_attempt", side_effect=SpendGateRefused("fixture nested stop")):
            outcome = call_outcome(lambda: vendor_call.call(
                "zai", LANE_MODELS["zai"].split(":", 1)[1], "fixture prompt",
                deadline_s=VENDOR_CALL_DEADLINE_SECONDS, purpose="fixture:nested-vendor-stop",
                no_metered_fallback=True))
        after, held = whole_call_context(), held_admission_keys()
    finally:
        calls._local.ctx = previous
    assert "fixture nested stop" in outcome.get("raised", ""), outcome
    assert after == outer and held == [], (after, held)


def test_vendor_stop_closes_attribution_scope_before_return():
    """A stopped call must close its context manager, not leave it for later finalization."""
    from spendguard.store.call_corpus import call_corpus_accessors
    reset_lane_fixture_state(SECOND_LANE)
    original_context = call_corpus_accessors.resolve_calls_context
    opened_scopes = []

    class VendorStopContextProbe:
        def __init__(self, inner):
            self.inner = inner
            self.exit_count = 0

        def __enter__(self):
            return self.inner.__enter__()

        def __exit__(self, *error):
            self.exit_count += 1
            return self.inner.__exit__(*error)

    def tracked_context(*args, **kwargs):
        scope = VendorStopContextProbe(original_context(*args, **kwargs))
        opened_scopes.append(scope)
        return scope

    before = whole_call_context()
    with patch.object(call_corpus_accessors, "resolve_calls_context", tracked_context), \
         patch.object(vendor_call, "_attempt", side_effect=SpendGateRefused("fixture tracked stop")):
        outcome = call_outcome(lambda: vendor_call.call(
            "zai", LANE_MODELS["zai"].split(":", 1)[1], "fixture prompt",
            deadline_s=VENDOR_CALL_DEADLINE_SECONDS, purpose="fixture:tracked-vendor-stop",
            no_metered_fallback=True))
    assert "fixture tracked stop" in outcome.get("raised", ""), outcome
    assert len(opened_scopes) == 1 and opened_scopes[0].exit_count == 1, opened_scopes
    assert whole_call_context() == before, (before, whole_call_context())


def test_each_way_a_call_ends_leaves_the_whole_call_context_as_found():
    """A result, a refusal, a lane error, a timeout and a cancelled worker, with the caller's attribution set."""
    intent = "fixture:every-exit"
    exits = {
        "result": [],
        "refusal": [failed_lane_reply() for _ in range(4)],
        "lane error": [RuntimeError("fixture lane error") for _ in range(4)],
        "timeout": [timed_out_lane_reply() for _ in range(4)],
        "cancelled worker": [KeyboardInterrupt("fixture cancellation")],
    }
    previous = whole_call_context()
    calls._local.ctx = dict(CALLER_ATTRIBUTION)
    try:
        for label, replies in exits.items():
            reset_lane_fixture_state(FIRST_LANE)
            scripted_lane_replies[FIRST_LANE][:] = replies
            scripted_lane_exhaustion[FIRST_LANE] = (lambda reply=replies[-1]: reply) if replies else None
            outcome = automatic_choice_call(intent, f"fixture prompt {label}")
            assert ("reply" in outcome) == (label == "result"), (label, outcome)
            assert whole_call_context() == CALLER_ATTRIBUTION, (label, whole_call_context())
            assert held_admission_keys() == [], (label, held_admission_keys())
    finally:
        calls._local.ctx = previous


def test_vendor_call_stop_leaves_the_whole_call_context_as_found():
    reset_lane_fixture_state(SECOND_LANE)
    previous = whole_call_context()
    calls._local.ctx = dict(CALLER_ATTRIBUTION)
    try:
        with patch.object(vendor_call, "_attempt", side_effect=SpendGateRefused("fixture stop")):
            outcome = call_outcome(lambda: vendor_call.call(
                "zai", LANE_MODELS["zai"].split(":", 1)[1], "fixture prompt",
                deadline_s=VENDOR_CALL_DEADLINE_SECONDS, purpose="fixture:vendor-call-stop",
                no_metered_fallback=True))
        after, held = whole_call_context(), held_admission_keys()
    finally:
        calls._local.ctx = previous
    assert "fixture stop" in outcome.get("raised", ""), outcome
    assert after == CALLER_ATTRIBUTION and held == [], f"the stopped call left {after} on the thread"


def test_vendor_call_inside_an_outer_call_gives_the_outer_linkage_back():
    reset_lane_fixture_state(SECOND_LANE)
    previous = whole_call_context()
    outer = {**CALLER_ATTRIBUTION, **OUTER_CALL_LINKAGE}
    for label, attempt in (("success", {"return_value": {**served_lane_reply(), "cost": 0.0}}),
                           ("failure", {"return_value": failed_lane_reply()})):
        calls._local.ctx = dict(outer)
        try:
            with patch.object(vendor_call, "_attempt", **attempt):
                outcome = call_outcome(lambda: vendor_call.call(
                    "zai", LANE_MODELS["zai"].split(":", 1)[1], "fixture prompt",
                    deadline_s=VENDOR_CALL_DEADLINE_SECONDS, purpose="fixture:vendor-call-nested", attempts=1,
                    no_metered_fallback=True))
            after = whole_call_context()
        finally:
            calls._local.ctx = previous
        assert "reply" in outcome, (label, outcome)
        assert after == outer, f"after an inner {label} the outer call's context was {after}"


def test_lane_call_made_inside_another_lane_admission_is_still_refused():
    reset_lane_fixture_state(SECOND_LANE)
    dispatch.acquire_explicit_lane(FIRST_LANE, ADMISSION_WAIT_SECONDS)
    try:
        outcome = call_outcome(lambda: zai_exec.run_prompt("fixture prompt", max_tokens=1))
    finally:
        dispatch.release_explicit_lane(FIRST_LANE)
    assert outcome.get("raised", "").startswith(LaneRetryableRefusal.__name__), outcome
    assert lane_invocations == [] and held_admission_keys() == [], (lane_invocations, held_admission_keys())


def run_worker_attempt_after_transport_enters(entered, invoke):
    """Start the timeout clock only after the blocked worker reaches its transport."""
    original_start = threading.Thread.start

    def start_and_wait(thread):
        original_start(thread)
        assert entered.wait(scaled_test_hang_guard_seconds())

    with patch.object(threading.Thread, "start", start_and_wait):
        return invoke()


def test_timed_out_real_worker_cannot_write_a_late_ledger_row():
    from spendguard.generate.execution import execution_accessors
    entered, resume, finished = threading.Event(), threading.Event(), threading.Event()
    previous = whole_call_context()
    before_rowid = newest_ledger_rowid()
    calls._local.ctx = dict(CALLER_ATTRIBUTION)

    def worker_call(*args, **kwargs):
        entered.set()
        try:
            assert resume.wait(scaled_test_hang_guard_seconds())
            calls.record_call("gemini", LANE_MODELS["gemini"].split(":", 1)[1],
                              "subscription", 0.0, outcome="ok", executor=FIRST_LANE)
            return served_lane_reply()
        finally:
            finished.set()

    try:
        with patch.object(execution_accessors, "resolve_call", side_effect=worker_call):
            result = run_worker_attempt_after_transport_enters(entered, lambda: vendor_call._attempt(
                "gemini", LANE_MODELS["gemini"].split(":", 1)[1],
                "fixture prompt", None, 1, WORKER_TIMEOUT_SECONDS))
            assert entered.is_set() and result.get("deadline"), result
            assert whole_call_context() == CALLER_ATTRIBUTION
            resume.set()
            assert finished.wait(scaled_test_hang_guard_seconds())
        assert ledger_rows_after(before_rowid) == [], ledger_rows_after(before_rowid)
        assert whole_call_context() == CALLER_ATTRIBUTION
    finally:
        resume.set()
        calls._local.ctx = previous


def test_unattributed_timed_out_worker_cannot_write_a_late_ledger_row():
    from spendguard.generate.execution import execution_accessors
    from spendguard.store.call_corpus import call_corpus_accessors
    entered, resume, finished = threading.Event(), threading.Event(), threading.Event()
    previous = whole_call_context()
    before_rowid = newest_ledger_rowid()
    calls._local.ctx = {}

    def worker_call(*args, **kwargs):
        entered.set()
        try:
            assert resume.wait(scaled_test_hang_guard_seconds())
            calls.record_call("gemini", LANE_MODELS["gemini"].split(":", 1)[1],
                              "subscription", 0.0, outcome="ok", executor=FIRST_LANE)
            return served_lane_reply()
        finally:
            finished.set()

    try:
        with patch.object(call_corpus_accessors, "resolve_calls_caller", return_value=None), \
             patch.object(execution_accessors, "resolve_call", side_effect=worker_call):
            result = run_worker_attempt_after_transport_enters(entered, lambda: vendor_call._attempt(
                "gemini", LANE_MODELS["gemini"].split(":", 1)[1],
                "fixture prompt", None, 1, WORKER_TIMEOUT_SECONDS))
            assert entered.is_set() and result.get("deadline"), result
            resume.set()
            assert finished.wait(scaled_test_hang_guard_seconds())
        assert ledger_rows_after(before_rowid) == [], ledger_rows_after(before_rowid)
        assert whole_call_context() == {}
    finally:
        resume.set()
        calls._local.ctx = previous


def test_reported_failures_then_two_further_calls_on_one_thread():
    reset_lane_fixture_state(FIRST_LANE)
    scripted_lane_replies[FIRST_LANE][:] = [failed_lane_reply() for _ in range(4)]
    scripted_lane_exhaustion[FIRST_LANE] = failed_lane_reply
    substitute_models[:] = [LANE_MODELS["zai"]]
    before_rowid = newest_ledger_rowid()
    dispatch.acquire_explicit_lane(FIRST_LANE, ADMISSION_WAIT_SECONDS)
    try:
        fallback = call_outcome(lambda: adapters.call(LANE_MODELS["gemini"], "fixture fallback prompt",
                                                    intent="fixture:reported-fallback", no_metered_fallback=True))
        caller_slot = held_admission_keys()
    finally:
        dispatch.release_explicit_lane(FIRST_LANE)
    fallback_invocations = len(lane_invocations)
    reset_lane_fixture_state(FIRST_LANE)
    mark_models_unserved_and_expired(FIRST_LANE, EXPIRED_MARK_MODELS)
    try:
        collision = automatic_choice_call("fixture:reported-collision", "fixture collision prompt")
        later = [automatic_choice_call("fixture:reported-later", f"fixture later prompt {index}")
                 for index in range(2)]
        rows = ledger_rows_after(before_rowid)
    finally:
        clear_lane_marks(FIRST_LANE)
    assert not raised_outcomes([fallback, collision, *later]), (fallback, collision, later)
    assert caller_slot == [f"lane:{FIRST_LANE}"], caller_slot
    assert_calls_served_with_their_own_rows([collision, *later], rows, FIRST_LANE)
    assert len(rows) == fallback_invocations + len(lane_invocations) + 2 * len(
        EXPIRED_MARK_MODELS), rows
    assert len({row[0] for row in rows}) == len(rows), rows
    assert whole_call_context() == {} and held_admission_keys() == [], (whole_call_context(), held_admission_keys())


def test_public_context_writers_restore_entry_context_on_success_and_error():
    from spendguard.generate.execution import execution_accessors
    from spendguard.manage.admission import admission_accessors
    from spendguard.store.call_corpus import call_corpus_accessors
    from openai import OpenAI
    previous = whole_call_context()
    entry = {**CALLER_ATTRIBUTION, **OUTER_CALL_LINKAGE}
    bulk_worker_before_context = []
    original_set_context = call_corpus_accessors.resolve_calls_set_context

    def observe_bulk_worker_context(*args, **kwargs):
        if threading.current_thread() is not threading.main_thread() and "intent" in kwargs and "who" in kwargs:
            bulk_worker_before_context.append(whole_call_context())
        return original_set_context(*args, **kwargs)

    def invoke_realtime_worker():
        calls._local.ctx = {**entry, "who": STORM_ORIGIN_WHO}
        worker = storm_submit.governed_realtime_executor(NAMED_MODEL, None, None, entry["intent"], None)
        calls._local.ctx = dict(entry)
        return worker("fixture prompt")

    def invoke_scoped_context(scope, action):
        with scope:
            return action()

    with tempfile.TemporaryDirectory() as directory:
        jsonl = os.path.join(directory, "request.jsonl")
        with open(jsonl, "w", encoding="utf-8") as output:
            output.write(json.dumps({"body": {"model": NAMED_MODEL}}) + "\n")
        cases = (
            ("adapter_call", lambda: adapters.call(LANE_MODELS["gemini"], "fixture prompt",
                 intent=entry["intent"], no_metered_fallback=True), lambda stack, terminal: (
                 stack.enter_context(patch.object(adapters, "_call_once", side_effect=terminal)))),
            ("vision", lambda: adapters.vision(NAMED_MODEL, "fixture prompt", [FIXTURE_PNG_DATA_URL],
                 sig=entry["intent"], no_metered_fallback=True), lambda stack, terminal: (
                 stack.enter_context(patch.object(adapters, "_call_once", side_effect=terminal)))),
            ("vendor_call", lambda: vendor_call.call("gemini", LANE_MODELS["gemini"].split(":", 1)[1],
                 "fixture prompt", deadline_s=VENDOR_CALL_DEADLINE_SECONDS, purpose=entry["intent"],
                 attempts=1, no_metered_fallback=True), lambda stack, terminal: (
                 stack.enter_context(patch.object(vendor_call, "_attempt", side_effect=terminal)))),
            ("generation_scope", lambda: invoke_scoped_context(adapters.generation(temperature=0.0), terminal),
                 lambda stack, terminal: None),
            ("call_context_scope", lambda: invoke_scoped_context(calls.context(intent=entry["intent"]), terminal),
                 lambda stack, terminal: None),
            ("governed_realtime_worker", invoke_realtime_worker, lambda stack, terminal: (
                 stack.enter_context(patch.object(storm_submit._execution_accessors,
                                                "resolve_call", side_effect=terminal)))),
            ("chat_batch_submit", lambda: submit.submit_chat_tasks(["fixture"], NAMED_MODEL,
                 intent="fixture:chat-batch"), lambda stack, terminal: (
                 stack.enter_context(patch.object(submit, "resolve_batch_successor", side_effect=lambda model: (model, None))),
                 stack.enter_context(patch.object(submit, "build_chat_batch_jsonl", return_value=(jsonl, 1))),
                 stack.enter_context(patch.object(submit, "guarded_submit", side_effect=terminal)))),
            ("message_batch_submit", lambda: submit.submit_message_batch(["fixture"], "anthropic:claude-haiku-4-5",
                 intent="fixture:message-batch", submit=False), lambda stack, terminal: (
                 stack.enter_context(patch.object(submit, "build_message_batch_requests", side_effect=terminal)),
                 stack.enter_context(patch.object(admission_accessors, "resolve_estimate_message_batch",
                                            return_value={"in_tok": 1, "out_tok": 1, "cost": 0.0})),
                 stack.enter_context(patch.object(admission_accessors, "resolve__cap", return_value=1.0)))),
            ("guarded_batch_submit", lambda: submit.guarded_submit(jsonl, NAMED_MODEL, None,
                 intent="fixture:guarded-batch"), lambda stack, terminal: (
                 stack.enter_context(patch.object(submit, "resolve_batch_successor",
                                            side_effect=lambda model: (model, {"requested": model}))),
                 stack.enter_context(patch.object(submit, "_submit_resolved_batch_jsonl", side_effect=terminal)))),
            ("batch_collect", lambda: openai_batch_cli.download_completed_batch_output(
                 batch_id="fixture-batch", out=os.path.join(directory, "output"), intent="fixture:collect"),
                 lambda stack, terminal: (
                 stack.enter_context(patch.object(OpenAI, "__new__", return_value=object())),
                 stack.enter_context(patch.object(submit, "_api_key", return_value="fixture")),
                 stack.enter_context(patch.object(openai_batch_cli, "_fetch_under_context", side_effect=terminal)))),
            ("delegation", lambda: lane_balance.delegate("fixture", lanes=[FIRST_LANE],
                 intent="fixture:delegation"), lambda stack, terminal: (
                 stack.enter_context(patch.object(config, "_cfg_get", side_effect=lambda section, key, default=None:
                     {("advisor", "lane_models"): {FIRST_LANE: LANE_MODELS["gemini"].split(":", 1)[1]}}.get(
                         (section, key), default))),
                 stack.enter_context(patch.object(lane_balance, "lane_utilization",
                                            return_value={"lanes": [{"lane": FIRST_LANE, "utilization": 0.0}]})),
                 stack.enter_context(patch.object(execution_accessors, "resolve_call", side_effect=terminal)))),
            ("bulk_delegate_worker", lambda: lane_balance.bulk_delegate(
                 ["fixture first", "fixture second"], entry["intent"], max_workers=1, force=True,
                 model_for=lambda task: NAMED_MODEL), lambda stack, terminal: (
                 stack.enter_context(patch.object(dispatch, "acquire", return_value=0.0)),
                 stack.enter_context(patch.object(dispatch, "release", return_value=None)),
                 stack.enter_context(patch.object(call_corpus_accessors, "resolve_calls_set_context",
                                                side_effect=observe_bulk_worker_context)),
                 stack.enter_context(patch.object(lane_balance._execution_accessors,
                                                "resolve_call", side_effect=terminal)))),
            ("embedding_batch_submit", lambda: embeddings.embed_batch(["fixture"], NAMED_MODEL,
                 jsonl_path=os.path.join(directory, "embeddings.jsonl"), submit=True), lambda stack, terminal: (
                 stack.enter_context(patch.object(submit, "guarded_submit", side_effect=terminal)))),
            ("bakeoff_text", lambda: bakeoff.bakeoff("fixture:bakeoff", candidates=[NAMED_MODEL],
                 prompts=["fixture"], run=True, budget_usd=1), lambda stack, terminal: (
                 stack.enter_context(patch.object(bakeoff, "_plan", return_value=(0, {NAMED_MODEL: 0}, 1, 0))),
                 stack.enter_context(patch.object(bakeoff._execution_accessors, "resolve_call", side_effect=terminal)))),
            ("bakeoff_vision", lambda: bakeoff.bakeoff("fixture:bakeoff-vision", candidates=[NAMED_MODEL],
                 prompts=[{"prompt": "fixture", "images": ["fixture-image"]}], run=True, budget_usd=1),
                 lambda stack, terminal: (
                 stack.enter_context(patch.object(bakeoff, "_plan", return_value=(0, {NAMED_MODEL: 0}, 1, 0))),
                 stack.enter_context(patch.object(bakeoff._execution_accessors, "resolve_call", side_effect=terminal)))),
            ("worker_propagation", lambda: vendor_call._attempt("gemini", LANE_MODELS["gemini"].split(":", 1)[1],
                 "fixture prompt", None, 1, VENDOR_CALL_DEADLINE_SECONDS), lambda stack, terminal: (
                 stack.enter_context(patch.object(execution_accessors, "resolve_call", side_effect=terminal)))),
        )
        try:
            for label, invoke, setup in cases:
                for raised in (False, True):
                    calls._local.ctx = dict(entry)
                    reached = []
                    bulk_worker_before_context.clear()

                    def bind_terminal_to_case(reached, raised, label):
                        def terminal_for_case(*args, **kwargs):
                            reached.append((whole_call_context(), dict(kwargs)))
                            if raised:
                                raise RuntimeError("fixture downstream error")
                            return {"error": "fixture measured failure"} if label.startswith("bakeoff_") else (
                                served_lane_reply() if label in ("adapter_call", "vision", "vendor_call") else (
                                {"text": FIXTURE_ANSWER, "error": None} if label in (
                                    "delegation", "worker_propagation", "bulk_delegate_worker") else (
                                ([{"custom_id": "fixture"}], 1) if label == "message_batch_submit" else "fixture-batch")))
                        return terminal_for_case

                    terminal = bind_terminal_to_case(reached, raised, label)

                    with ExitStack() as stack:
                        setup(stack, terminal)
                        call_outcome(invoke)
                    assert reached, f"{label} did not reach the context-bearing operation"
                    if label == "worker_propagation":
                        assert reached[0][0].get("root_call") == entry["root_call"], reached
                        assert reached[0][0].get("intent") == entry["intent"], reached
                    if label == "bulk_delegate_worker":
                        assert len(bulk_worker_before_context) == 2, bulk_worker_before_context
                        assert bulk_worker_before_context[0] == bulk_worker_before_context[1], bulk_worker_before_context
                    if label == "bakeoff_vision":
                        assert reached[0][1].get("images") == ["fixture-image"], reached
                    assert whole_call_context() == entry, (label, raised, whole_call_context())
            calls._local.ctx = dict(entry)
            with patch.object(OpenAI, "__new__", return_value=object()), \
                 patch.object(submit, "_api_key", return_value="fixture"), \
                 patch.object(calls, "_max_rowid", side_effect=RuntimeError("fixture context setup error")):
                setup_error = call_outcome(lambda: openai_batch_cli.download_completed_batch_output(
                    batch_id="fixture-batch", out=os.path.join(directory, "output"), intent="fixture:collect"))
            assert "fixture context setup error" in setup_error.get("raised", ""), setup_error
            assert whole_call_context() == entry, ("batch_collect_setup_error", whole_call_context())
            calls._local.ctx = dict(entry)
            with patch.object(submit, "resolve_batch_successor", side_effect=lambda model: (model, None)), \
                 patch.object(tempfile, "mkstemp", side_effect=RuntimeError("fixture task file setup error")):
                setup_error = call_outcome(lambda: submit.submit_chat_tasks(["fixture"], NAMED_MODEL,
                                                                           intent="fixture:chat-batch"))
            assert "fixture task file setup error" in str(setup_error), setup_error
            assert whole_call_context() == entry, ("chat_batch_setup_error", whole_call_context())
        finally:
            calls._local.ctx = previous


if __name__ == "__main__":
    proofs = (
        test_scripted_lane_exhaustion_remains_a_refusal,
        test_expired_lane_marks_audited_inside_a_call_keep_their_own_ledger_ids,
        test_one_expired_lane_mark_does_not_take_the_ledger_id_of_the_call,
        test_rooted_audit_row_links_to_the_call_without_taking_the_served_row_id,
        test_served_row_recording_failure_reaches_the_caller,
        test_lane_cooled_after_the_model_choice_still_serves_its_own_call,
        test_rate_limited_lane_retry_keeps_its_lane_admission_while_the_lane_cools,
        test_failed_first_lane_falls_back_to_a_second_plan_lane_as_the_same_call,
        test_failed_substitute_metered_attempt_has_its_own_admission,
        test_caller_owned_lane_slot_survives_substitute_handoff,
        test_caller_owned_slot_is_reserved_during_contended_fallback,
        test_metered_fallback_admission_uses_direct_path_token_estimate,
        test_deliberate_nested_served_calls_write_distinct_linked_rows,
        test_error_before_dispatch_leaves_the_call_context_as_found,
        test_error_after_admission_leaves_the_call_context_and_slot_as_found,
        test_each_way_a_call_ends_leaves_the_whole_call_context_as_found,
        test_vendor_call_stop_leaves_the_whole_call_context_as_found,
        test_nested_vendor_call_stop_restores_the_outer_call_context,
        test_vendor_stop_closes_attribution_scope_before_return,
        test_vendor_call_inside_an_outer_call_gives_the_outer_linkage_back,
        test_lane_call_made_inside_another_lane_admission_is_still_refused,
        test_timed_out_real_worker_cannot_write_a_late_ledger_row,
        test_unattributed_timed_out_worker_cannot_write_a_late_ledger_row,
        test_reported_failures_then_two_further_calls_on_one_thread,
        test_public_context_writers_restore_entry_context_on_success_and_error,
    )
    failed_proofs = 0
    with fake_plan_lane_transports():
        for proof in proofs:
            try:
                proof()
            except Exception as failure:
                failed_proofs += 1
                print(f"  [FAIL] {proof.__name__} — {type(failure).__name__}: {failure}")
            else:
                print(f"  [OK] {proof.__name__}")
    print(f"{'[FAIL]' if failed_proofs else 'OK'} {os.path.basename(__file__)}: {failed_proofs} failure(s)")
    sys.exit(1 if failed_proofs else 0)
