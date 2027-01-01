"""Offline delivery contracts, with real isolated worktrees and stand-in agent programs."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-agent-delivery-contract-")
import copy
import json
import traceback
from unittest.mock import patch

from test_agentic_executor_turn_completion import (STAND_IN_RUNS, agentic_specs, run_agentic_job)
from spendguard.analyze.measurement import reliability
from spendguard.manage.token_operations import delegate_jobs, delegate_router

DELIVERY_FIXTURE_FILES = {"delivery_one.txt": "one\n", "delivery_two.txt": "two\n"}
DELIVERY_EXPECTED_INPUT = 44537
DELIVERY_EXPECTED_OUTPUT = 3867
ECHO_CONTRACT_MARKERS = (4321, 5678)


def delivery_empty_vendor_script(plan):
    script = copy.deepcopy(STAND_IN_RUNS[plan]["completed"])
    records = [json.loads(line) for line in script["stdout"].splitlines()]
    script["answer"] = ""
    for record in records:
        for field in ("response", "result", "text", "content"):
            if field in record:
                record[field] = ""
        if plan == "gemini":
            record["denied_actions"] = [{"action": "read_file"}, {"action": "run_command"}]
            record["usage"] = {"input_tokens": DELIVERY_EXPECTED_INPUT, "output_tokens": DELIVERY_EXPECTED_OUTPUT}
    script["stdout"] = "".join(json.dumps(record) + "\n" for record in records)
    return script


def test_completed_empty_agents_deliver_real_worktree_patches_and_accounting():
    failures = []
    for spec in agentic_specs():
        try:
            script = delivery_empty_vendor_script(spec["lane"])
            script["files"] = DELIVERY_FIXTURE_FILES
            state, result, _, decisions = run_agentic_job(spec, script, isolate=True)
            assert state == "done", result
            execution = result["execution"]
            assert execution["text"] == "" and "no closing text" in execution["delivery_note"], result
            assert set(result["changed_files"]) == set(DELIVERY_FIXTURE_FILES), result
            assert all(name in execution["worktree"]["patch"] for name in DELIVERY_FIXTURE_FILES), result
            assert decisions and result["receipt"], result
            if spec["lane"] == "gemini":
                assert execution["in_tok"] == DELIVERY_EXPECTED_INPUT, result
                assert execution["out_tok"] == DELIVERY_EXPECTED_OUTPUT, result
                assert all(action in execution["delivery_note"] for action in ("read_file", "run_command")), result
        except AssertionError as error:
            failures.append(f"{spec['lane']}: {error}")
    assert not failures, "\n".join(failures)


def test_denied_actions_are_named_beside_a_closing_text_and_zero_input_stays_an_estimate():
    spec = next(spec for spec in agentic_specs() if spec["lane"] == "gemini")
    script = copy.deepcopy(STAND_IN_RUNS["gemini"]["completed"])
    record = json.loads(script["stdout"])
    assert record["response"].strip(), record
    record["denied_actions"] = [{"action": "read_file"}]
    record["usage"] = {"input_tokens": 0, "output_tokens": DELIVERY_EXPECTED_OUTPUT}
    script["stdout"] = json.dumps(record) + "\n"
    script["files"] = DELIVERY_FIXTURE_FILES
    priced = patch.object(delegate_router, "_served_delegate_model_value",
                          wraps=delegate_router._served_delegate_model_value)
    with priced as served_value:
        state, result, _, _ = run_agentic_job(spec, script, isolate=True)
    assert state == "done" and result["execution"]["text"].strip(), result
    assert "read_file" in result["execution"]["delivery_note"], result
    assert served_value.call_args.args[3] > 0, served_value.call_args


def test_shared_agent_delivery_validator_covers_all_vendor_envelopes():
    failures = []
    for plan in (*STAND_IN_RUNS, "claude-code"):
        for text, changes, status, error, accepted in (
                ("", list(DELIVERY_FIXTURE_FILES), "completed", None, True),
                ("", [], "completed", None, False),
                ("", list(DELIVERY_FIXTURE_FILES), "cancelled", "vendor failed", False),
                ("answer", [], "completed", None, True)):
            execution = {"text": text, "error": error, "execution_started": True,
                         "turn_completion": status, "worktree": {"changed_files": changes}}
            rejection = delegate_jobs.validate_delegate_execution_result(
                execution, classification={"kind": "agentic"}, estimate={"plan": plan})
            if bool(rejection) == accepted:
                failures.append((plan, text, changes, status, rejection))
            if not accepted and rejection:
                assert rejection["reason"] != "delegate_execution_refused", rejection
        refused = delegate_jobs.validate_delegate_execution_result(
            {"error": "program unavailable"}, classification={"kind": "agentic"}, estimate={"plan": plan})
        assert refused["reason"] == "delegate_execution_refused", refused
        oneshot = delegate_jobs.validate_delegate_execution_result(
            {"text": "", "error": None, "worktree": {"changed_files": list(DELIVERY_FIXTURE_FILES)}},
            classification={"kind": "oneshot"}, estimate={"plan": plan})
        assert oneshot and oneshot["reason"] == "delegate_execution_no_result", oneshot
        assert oneshot["why"] == "executor produced no final result", oneshot
    assert not failures, failures


def test_empty_agent_nothing_delivered_and_nonzero_with_patch_are_failed_for_each_vendor():
    failures = []
    for spec in agentic_specs():
        for exit_status, files in ((0, {}), (1, DELIVERY_FIXTURE_FILES)):
            script = delivery_empty_vendor_script(spec["lane"])
            script.update(exit_status=exit_status, files=files, stderr="vendor failed" if exit_status else "")
            try:
                state, result, _, decisions = run_agentic_job(spec, script, isolate=True)
                assert state == "failed" and not decisions, result
                assert result["reason"] != "delegate_execution_refused", result
                if exit_status:
                    assert set(result["changed_files"]) == set(files), result
                    assert all(name in result["execution"]["worktree"]["patch"] for name in files), result
                else:
                    assert result["reason"] == "delegate_execution_no_result", result
            except AssertionError as error:
                failures.append(f"{spec['lane']}: {error}")
    assert not failures, "\n".join(failures)


def test_unsuccessful_vendor_turns_preserve_real_patches_without_becoming_done():
    for spec in agentic_specs():
        for failed_script, fact in STAND_IN_RUNS[spec["lane"]]["incomplete"]:
            script = {**failed_script, "files": DELIVERY_FIXTURE_FILES}
            state, result, _, decisions = run_agentic_job(spec, script, isolate=True)
            assert state == "failed" and not decisions, result
            assert fact in result["why"], result
            assert set(result["changed_files"]) == set(DELIVERY_FIXTURE_FILES), result
            assert result["reason"] != "delegate_execution_refused", result


def test_recovery_retains_completed_empty_agent_delivery_envelopes():
    execution = {"text": "", "turn_completion": "completed", "execution_started": True,
                 "worktree": {"changed_files": list(DELIVERY_FIXTURE_FILES)}}
    payload = {"status": "executed", "execution": execution, "receipt": {}}
    assert delegate_jobs._complete_recovered_delegate_job_result(payload), payload
    assert delegate_jobs._project_recovered_delegate_job_result({"result": payload}) == payload
    recovered = delegate_jobs._project_recovered_delegate_job_result({"envelope": json.dumps(execution)})
    assert recovered and recovered["changed_files"] == list(DELIVERY_FIXTURE_FILES), recovered
    assert not delegate_jobs.validate_delegate_execution_result(
        recovered["execution"], classification={"kind": "agentic"}, estimate={"plan": "codex"}), recovered
    assert "no closing text" in recovered["execution"]["delivery_note"], recovered


def test_route_echo_is_exact_fresh_and_records_expected_private_evidence():
    for marker in ECHO_CONTRACT_MARKERS:
        for reply in (str(marker), str(ECHO_CONTRACT_MARKERS[1 - ECHO_CONTRACT_MARKERS.index(marker)]),
                      f"The answer is {marker}.", f"{marker}{marker}", ""):
            with patch("random.SystemRandom") as source, patch.object(
                    reliability, "_call_acceptance_route", return_value=({"text": reply}, None)) as call:
                source.return_value.randint.return_value = marker
                outcome = reliability.check_route_answers({"route_kind": "subscription", "route": "fixture"})
            assert outcome["state"] == ("passed" if reply == str(marker) else "failed"), outcome
            assert str(marker) in call.call_args.args[1], call.call_args
            if outcome["state"] == "failed":
                assert outcome["evidence"]["expected_value"] == str(marker), outcome
            assert len(call.call_args.args[1].encode()) <= len(reliability.acceptance_answer_prompt_maximum().encode())


if __name__ == "__main__":
    delivery_contract_failures = []
    for delivery_contract_case in (
            test_completed_empty_agents_deliver_real_worktree_patches_and_accounting,
            test_denied_actions_are_named_beside_a_closing_text_and_zero_input_stays_an_estimate,
            test_shared_agent_delivery_validator_covers_all_vendor_envelopes,
            test_empty_agent_nothing_delivered_and_nonzero_with_patch_are_failed_for_each_vendor,
            test_unsuccessful_vendor_turns_preserve_real_patches_without_becoming_done,
            test_recovery_retains_completed_empty_agent_delivery_envelopes,
            test_route_echo_is_exact_fresh_and_records_expected_private_evidence):
        try:
            delivery_contract_case()
        except Exception:
            traceback.print_exc()
            delivery_contract_failures.append(delivery_contract_case.__name__)
    assert not delivery_contract_failures, delivery_contract_failures
