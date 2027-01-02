"""Real request doors retain terminal refusals and the executor's model evidence."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-terminal-model-")

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import spendguard
from spendguard import execution_journal
from spendguard.generate.execution import adapters, antigravity_exec, subscription_cli_results as streams, zcode_exec
from spendguard.interface import cli
from spendguard.manage.token_operations import delegate_router
from spendguard.store.configuration import config
from spendguard.store.configuration import ledger_connection
from spendguard.store.reference_data import models, reference_data_accessors
from test_successor_request_doors import (
    SuccessorDoorTransport, successor_door_offline, successor_door_call,
    SUCCESSOR_DOOR_SCHEDULED, SUCCESSOR_DOOR_NEW, SUCCESSOR_DOOR_BEFORE,
    SUCCESSOR_DOOR_PROMPT, SUCCESSOR_DOOR_INTENT,
    SUCCESSOR_DOOR_EMBED_NEW,
)

TERMINAL_DELEGATE_PLAN = "zai-coding"
TERMINAL_ONESHOT_PLAN = "codex"
TERMINAL_DELEGATE_OLD = "glm-4.5-air"
TERMINAL_DELEGATE_NEW = "glm-5.3-flash"
TERMINAL_GIT_IDENTITY = ("-c", "user.name=Offline Proof", "-c", "user.email=proof@invalid")
GEMINI_SUCCESSOR_PLAN_CASES = tuple(
    (f"{family}-{effort}", f"gemini-helium-{effort}")
    for family, efforts in (("gemini-3.8-flash", ("low", "medium", "high")),
                           ("gemini-4-hydrogen", ("low", "medium", "high", "xhigh")))
    for effort in efforts)


def test_first_chat_and_embedding_request_create_missing_ledger_parent():
    """Both real doors read model facts before any other state writer runs."""
    for door in ('chat', 'embedding'):
        with tempfile.TemporaryDirectory(prefix='sg-missing-ledger-parent-') as directory:
            target = Path(directory) / door / Path(config.db_path()).name
            assert not target.parent.exists()
            transport = SuccessorDoorTransport()
            with successor_door_offline(transport), patch.object(ledger_connection, 'db_path', return_value=str(target)):
                if door == 'chat':
                    result = successor_door_call(SUCCESSOR_DOOR_NEW)
                    assert not result.get('error') and result.get('text'), result
                else:
                    result = adapters.embed([SUCCESSOR_DOOR_PROMPT], model=SUCCESSOR_DOOR_EMBED_NEW)
                    assert not result.get('error') and result.get('vectors'), result
            assert target.is_file() and len(transport.sent) == 1, (target, transport.sent)


def test_gemini_plan_successors_preserve_all_seven_requested_levels():
    """Run the plan adapter and CLI encoder; replace only the subprocess transport."""
    sent = []

    def gemini_successor_process(command, **kwargs):
        sent.append(command[command.index("--model") + 1])
        return subprocess.CompletedProcess(command, 0, json.dumps({
            "status": "SUCCESS", "response": SUCCESSOR_DOOR_PROMPT,
            "usage": {"input_tokens": len(SUCCESSOR_DOOR_PROMPT), "output_tokens": 1}}), "")

    offered = sorted({target for _, target in GEMINI_SUCCESSOR_PLAN_CASES})
    with successor_door_offline(SuccessorDoorTransport()), \
            patch.dict(os.environ, {"SPENDGUARD_ADVISOR_EXECUTOR": "gemini"}), \
            patch.object(config, "lane_exec_env", return_value={}), \
            patch.object(adapters, "_executor", return_value="gemini"), \
            patch.object(antigravity_exec, "_bin", return_value=sys.executable), \
            patch.object(reference_data_accessors, "resolve_lane_listing_model_ids", return_value=offered), \
            patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=offered), \
            patch.object(antigravity_exec, "run_owned_lane_subprocess", side_effect=gemini_successor_process):
        for requested, target in GEMINI_SUCCESSOR_PLAN_CASES:
            result = adapters.call(f"gemini:{requested}", SUCCESSOR_DOOR_PROMPT,
                                   intent=SUCCESSOR_DOOR_INTENT, no_metered_fallback=True,
                                   retries=0, _coalesce_eligible=False)
            assert not result.get("error"), (requested, result)
            assert sent[-1] == target, (requested, sent, result)
            assert result["substitution_notice"]["model_used"] == target, result
    assert sent == [target for _, target in GEMINI_SUCCESSOR_PLAN_CASES], sent


def test_usage_bearing_refusal_is_one_cli_ask_send():
    import httpx
    import openai
    from spendguard.generate.spend_capture.realtime_spend_recorder import realtime_spend_total
    from spendguard.store.reference_data.pricing import estimated_model_token_cost
    sent = []
    def refusal_reply(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": SUCCESSOR_DOOR_INTENT, "object": "chat.completion",
            "created": 0, "model": SUCCESSOR_DOOR_NEW,
            "choices": [{"index": 0, "message": {"role": "assistant", "refusal": "policy refusal",
                "content": json.dumps({"error": {"code": "model_not_found"}})}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    client = openai.OpenAI(api_key=SUCCESSOR_DOOR_INTENT,
                          http_client=httpx.Client(transport=httpx.MockTransport(refusal_reply)))
    before = realtime_spend_total()
    with successor_door_offline(SuccessorDoorTransport()), \
            patch.object(openai, "OpenAI", return_value=client), \
            contextlib.redirect_stdout(io.StringIO()) as output:
        status = cli.main(["ask", SUCCESSOR_DOOR_PROMPT, "--vendors", f"openai:{SUCCESSOR_DOOR_NEW}", "--json"])
    assert len(sent) == 1, (status, output.getvalue(), sent)
    assert "refused" in output.getvalue().lower(), output.getvalue()
    amount, _ = estimated_model_token_cost(SUCCESSOR_DOOR_NEW, "openai", 1, 1)
    assert abs(realtime_spend_total() - before - amount) < 1e-9, output.getvalue()


def test_json_exception_replaces_once_through_chat_door():
    models.clear_fact(SUCCESSOR_DOOR_SCHEDULED, "model_not_found:openai")
    transport = SuccessorDoorTransport(rejected=[SUCCESSOR_DOOR_SCHEDULED], json_rejection=True)
    with successor_door_offline(transport, SUCCESSOR_DOOR_BEFORE):
        result = successor_door_call(SUCCESSOR_DOOR_SCHEDULED)
    assert not result.get("error"), result
    assert [row["model"] for row in transport.sent] == [SUCCESSOR_DOOR_SCHEDULED, SUCCESSOR_DOOR_NEW], result


def test_delegate_notice_uses_executor_model_and_names_planned_model():
    from spendguard.store.money_ledger.ledger import SpendLedger
    SpendLedger()
    original_get = config._cfg_get

    def terminal_delegate_settings(section, key, default=None):
        if (section, key) == ("advisor", "lane_models"):
            return {TERMINAL_DELEGATE_PLAN: TERMINAL_DELEGATE_OLD}
        return original_get(section, key, default)

    def terminal_delegate_transport(command, **kwargs):
        events = [
            {"type": "request", "turnId": SUCCESSOR_DOOR_INTENT,
             "payload": {"iteration": 1, "modelRef": {"modelId": TERMINAL_DELEGATE_OLD}}},
            {"type": streams.ZCODE_TURN_COMPLETED_TYPE, "turnId": SUCCESSOR_DOOR_INTENT,
             "payload": {"resultType": streams.ZCODE_COMPLETED_RESULT_TYPE}},
            {"type": streams.ZCODE_RESULT_TYPE, "turnId": SUCCESSOR_DOOR_INTENT,
             "response": SUCCESSOR_DOOR_PROMPT, "usage": {"inputTokens": len(SUCCESSOR_DOOR_PROMPT), "outputTokens": 1}},
        ]
        return subprocess.CompletedProcess(command, 0, "\n".join(json.dumps(event) for event in events), "")

    with tempfile.TemporaryDirectory(prefix="sg-delegate-model-") as directory:
        workspace = Path(directory)
        for command in (["git", "init", str(workspace)],
                        ["git", "-C", str(workspace), *TERMINAL_GIT_IDENTITY, "commit", "--allow-empty", "-m", "offline workspace"]):
            subprocess.run(command, check=True, capture_output=True)
        with successor_door_offline(SuccessorDoorTransport()), \
                patch.object(config, "_cfg_get", side_effect=terminal_delegate_settings), \
                patch.object(reference_data_accessors, "resolve_lane_listing_model_ids", return_value=[TERMINAL_DELEGATE_NEW]), \
                patch.object(config, "lane_exec_env", return_value={}), \
                patch.object(zcode_exec, "_bin", return_value=sys.executable), \
                patch.object(zcode_exec, "available", return_value=True), \
                patch.object(zcode_exec, "auth_status", return_value={"authed": True}), \
                patch.object(execution_journal, "run_durable_delegate_subprocess", side_effect=terminal_delegate_transport):
            fingerprint = delegate_router.delegate_route_fingerprint(SUCCESSOR_DOOR_PROMPT, provider=TERMINAL_DELEGATE_PLAN)
            delegate_router._write_cached_delegate_verdict(fingerprint, {
                "route": delegate_router.DELEGATE_ROUTE_CODEX, "provider": TERMINAL_DELEGATE_PLAN,
                "self_contained": True, "why": SUCCESSOR_DOOR_INTENT, "kind": "agentic"})
            result = delegate_router.delegate_task(SUCCESSOR_DOOR_PROMPT, provider=TERMINAL_DELEGATE_PLAN,
                                                  execute=True, cwd=str(workspace), intent=SUCCESSOR_DOOR_INTENT)
        assert result["status"] == "executed", result
        assert result["substitution_notice"]["model_used"] == TERMINAL_DELEGATE_OLD, result
        assert result["substitution_notice"]["planned_model"] == TERMINAL_DELEGATE_NEW, result
        first_line = delegate_router._delegate_executed_model_line(result["receipt"], result["estimate"])
        assert first_line == f"model: {TERMINAL_DELEGATE_OLD} (planned {TERMINAL_DELEGATE_NEW})", first_line


def test_delegate_oneshot_notice_uses_adapter_model_evidence():
    from test_approved_catalog_answers import ApprovedCatalogLane, APPROVED_PLAN_MODEL, APPROVED_PLAN_TARGET
    from spendguard.analyze.measurement import reliability
    lane = ApprovedCatalogLane()
    plan = TERMINAL_ONESHOT_PLAN
    original_get = config._cfg_get

    def oneshot_delegate_settings(section, key, default=None):
        if (section, key) == ("advisor", "lane_models"):
            return {plan: APPROVED_PLAN_MODEL}
        return original_get(section, key, default)

    with successor_door_offline(SuccessorDoorTransport()), \
            patch.object(config, "_cfg_get", side_effect=oneshot_delegate_settings), \
            patch.object(reference_data_accessors, "resolve_lane_listing_model_ids", return_value=[APPROVED_PLAN_TARGET]), \
            patch.object(reliability, "health_reds", return_value=[]), \
            patch.object(delegate_router._platform_accessors, "resolve_lanes_status", return_value={
                "lanes": [{"lane": plan, "auth": "ok", "cli": True}]}), \
            patch.object(adapters, "_executor", return_value=plan), \
            patch.object(adapters, "_lane_for", return_value=(plan, lane)), \
            patch.object(adapters, "_authoritative_lane_auth_status", return_value={"authed": True}), \
            patch.object(adapters, "_lane_too_big", return_value=False), \
            patch.object(adapters, "_lane_model_cooling", return_value=False):
        fingerprint = delegate_router.delegate_route_fingerprint(SUCCESSOR_DOOR_PROMPT, provider=plan)
        delegate_router._write_cached_delegate_verdict(fingerprint, {
            "route": delegate_router.DELEGATE_ROUTE_LANE, "provider": plan,
            "self_contained": True, "why": SUCCESSOR_DOOR_INTENT, "kind": "oneshot"})
        result = delegate_router.delegate_task(SUCCESSOR_DOOR_PROMPT, provider=plan,
                                              execute=True, intent=SUCCESSOR_DOOR_INTENT)
    assert result["status"] == "executed", result
    assert lane.models == [APPROVED_PLAN_TARGET], result
    assert result["substitution_notice"]["model_used"] == result["receipt"]["model"] == APPROVED_PLAN_TARGET, result


if __name__ == "__main__":
    from spendguard.manage.admission import gate
    gate.install(register_interpreter=False)
    spendguard.require()
    failures = []
    for check in (test_first_chat_and_embedding_request_create_missing_ledger_parent,
                  test_usage_bearing_refusal_is_one_cli_ask_send,
                  test_json_exception_replaces_once_through_chat_door,
                  test_gemini_plan_successors_preserve_all_seven_requested_levels,
                  test_delegate_notice_uses_executor_model_and_names_planned_model,
                  test_delegate_oneshot_notice_uses_adapter_model_evidence):
        try:
            check()
        except Exception as error:
            failures.append(f"{check.__name__}: {error}")
    assert not failures, "\n".join(failures)
