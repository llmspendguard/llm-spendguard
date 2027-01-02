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
from types import SimpleNamespace

import spendguard
from spendguard import execution_journal
from spendguard.generate.execution import adapters, antigravity_exec, subscription_cli_results as streams, zcode_exec
from spendguard.interface import cli
from spendguard.manage.token_operations import delegate_router, delegate_worktrees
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
    from spendguard.store.spend_search.ledger_read_accessors import resolve__ledger_read_connection
    from spendguard.store.money_ledger.ledger import SpendLedger
    SpendLedger()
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
    with resolve__ledger_read_connection() as connection:
        prior = (connection.execute('SELECT COUNT(*) FROM calls').fetchone()[0]
                 if connection.execute("SELECT 1 FROM sqlite_master WHERE name='calls'").fetchone() else 0)
    with successor_door_offline(SuccessorDoorTransport()), \
            patch.object(openai, "OpenAI", return_value=client), \
            contextlib.redirect_stdout(io.StringIO()) as output:
        status = cli.main(["ask", SUCCESSOR_DOOR_PROMPT, "--vendors", f"openai:{SUCCESSOR_DOOR_NEW}", "--json"])
    assert len(sent) == 1, (status, output.getvalue(), sent)
    with resolve__ledger_read_connection() as connection:
        usage_rows = connection.execute('SELECT in_tok,out_tok,cost FROM calls ORDER BY rowid').fetchall()[prior:]
    assert len(usage_rows) == 1 and tuple(usage_rows[0][:2]) == (1, 1), (list(map(tuple, usage_rows)), output.getvalue())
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
        with successor_door_offline(SuccessorDoorTransport()), \
                patch.object(delegate_worktrees, "run_isolated_delegate", side_effect=lambda executor, cwd, **kw: executor(cwd)), \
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



TERMINAL_USAGE_DEADLINE_S = 30


def test_usage_errors_are_terminal_and_accounted_at_all_request_doors():
    import httpx
    import openai
    from spendguard.generate.execution import vendor_call, embeddings, execution_accessors
    from spendguard.generate.spend_capture.realtime_spend_recorder import realtime_spend_total
    from spendguard.interface import mcp_server
    from spendguard.store.call_corpus import calls
    from spendguard.manage.routing import lane_balance
    from spendguard.store.reference_data.pricing import estimated_model_token_cost
    from spendguard.store.spend_search.ledger_read_accessors import resolve__ledger_read_connection
    failures = []
    for door in ('adapter', 'vendor', 'ask', 'mcp', 'bulk', 'stream', 'embedding', 'plan'):
        for status in (500, 400):
            sent = []
            model = SUCCESSOR_DOOR_EMBED_NEW if door == 'embedding' else SUCCESSOR_DOOR_NEW
            def terminal_usage_http(request, sent=sent, model=model, status=status, door=door):
                sent.append(json.loads(request.content))
                return httpx.Response(status, json={'model': model,
                    'error': {'code': 'unsupported_parameter' if status == 400 else 'server_error',
                              'param': 'reasoning_effort', 'message': 'Unsupported parameter: reasoning_effort'},
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 0 if door == 'embedding' else 1}})
            client = openai.OpenAI(api_key=SUCCESSOR_DOOR_INTENT, max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(terminal_usage_http)))
            def terminal_plan_usage(prompt, sent=sent, status=status, **kwargs):
                sent.append(kwargs)
                return {"error": "terminal provider rejection", "status_code": status,
                        "in_tok": 1, "out_tok": 1}
            def terminal_plan_send(prompt, **kwargs):
                return execution_accessors.admit_prepared_provider_call(terminal_plan_usage, prompt, **kwargs)
            before = realtime_spend_total()
            with resolve__ledger_read_connection() as connection:
                prior = (connection.execute('SELECT COUNT(*) FROM calls').fetchone()[0]
                 if connection.execute("SELECT 1 FROM sqlite_master WHERE name='calls'").fetchone() else 0)
            with calls.context(intent=SUCCESSOR_DOOR_INTENT), successor_door_offline(SuccessorDoorTransport()), \
                    patch.object(openai, 'OpenAI', return_value=client), \
                    patch.object(embeddings, '_oai_compat_client', return_value=client), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                try:
                    if door == 'plan':
                        with (
                            patch.object(adapters, '_executor', return_value=TERMINAL_ONESHOT_PLAN),
                            patch.object(adapters, '_lane_for', return_value=(TERMINAL_ONESHOT_PLAN,
                                SimpleNamespace(run_prompt=terminal_plan_send))),
                            patch.object(adapters, '_lane_too_big', return_value=False),
                            patch.object(adapters, '_lane_model_cooling', return_value=False),
                            patch.object(adapters, '_authoritative_lane_auth_status', return_value={'authed': True}),
                        ):
                            result = adapters.call('openai:'+model, SUCCESSOR_DOOR_PROMPT,
                                intent=SUCCESSOR_DOOR_INTENT, retries=0, no_substitution=True, _coalesce_eligible=False)
                    elif door == 'adapter':
                        result = successor_door_call(model)
                    elif door == 'vendor':
                        result = vendor_call.call('openai', model, SUCCESSOR_DOOR_PROMPT,
                            purpose=SUCCESSOR_DOOR_INTENT, attempts=3, backoff_s=0, deadline_s=TERMINAL_USAGE_DEADLINE_S)
                    elif door == 'ask':
                        result = cli.main(['ask', SUCCESSOR_DOOR_PROMPT, '--vendors', 'openai:'+model, '--json'])
                    elif door == 'mcp':
                        result = mcp_server.handle({'jsonrpc': '2.0', 'id': SUCCESSOR_DOOR_INTENT,
                            'method': 'tools/call', 'params': {'name': 'capability_compare_adapters_call',
                            'arguments': {'model': 'openai:'+model, 'prompt': SUCCESSOR_DOOR_PROMPT,
                                          'intent': SUCCESSOR_DOOR_INTENT, 'retries': 0}}})
                    elif door == 'bulk':
                        result = lane_balance.bulk_delegate([SUCCESSOR_DOOR_PROMPT], intent=SUCCESSOR_DOOR_INTENT,
                            force=True, max_workers=1, model_for=lambda task, model=model: 'openai:'+model, metered_only=True)
                    elif door == 'embedding':
                        result = adapters.embed([SUCCESSOR_DOOR_PROMPT], model=model)
                    else:
                        result = list(client.chat.completions.create(model=model,
                            messages=[{'role': 'user', 'content': SUCCESSOR_DOOR_PROMPT}], stream=True))
                except openai.APIStatusError as error:
                    result = str(error)
            expected, _ = estimated_model_token_cost(model, 'openai', 1, 0 if door == 'embedding' else 1)
            if door == 'plan':
                expected = 0  # Subscription use is not metered API spend.
            with resolve__ledger_read_connection() as connection:
                rows = connection.execute('SELECT in_tok,out_tok,cost FROM calls ORDER BY rowid').fetchall()[prior:]
            try:
                assert len(sent) == 1, (door, status, sent, result)
                if door == 'plan':
                    assert result['status_code'] == status and result['_usage_recorded'], result
                    assert result['executor'] == TERMINAL_ONESHOT_PLAN and not result['served_by_metered_api'], result
                    assert 'terminal provider rejection' in result['error'], result
                assert abs(realtime_spend_total() - before - expected) < 1e-9, (door, realtime_spend_total(), before, expected, result)
                assert len(rows) == 1 and rows[0][0] == 1 and rows[0][1] == (0 if door == 'embedding' else 1), (door, rows)
                assert 'usage' in (str(getattr(result, 'error', result))+output.getvalue()).lower(), (door, result)
            except AssertionError as error:
                failures.append(str(error))
    assert not failures, '\n'.join(failures)


TERMINAL_ANTHROPIC_MODEL = "claude-opus-4-8"
TERMINAL_VISION_MODEL = "gpt-5.6-luna"
TERMINAL_COMPAT_MODEL = "glm-5.3-flash"
TERMINAL_USAGE_IMAGE = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


def test_usage_errors_share_accounting_for_anthropic_compat_vision_and_async():
    import asyncio
    import anthropic
    import httpx
    import httpx2
    import openai
    from spendguard.generate.spend_capture.realtime_spend_recorder import realtime_spend_total
    from spendguard.store.reference_data.pricing import estimated_model_token_cost
    from spendguard.store.spend_search.ledger_read_accessors import resolve__ledger_read_connection
    from spendguard.store.call_corpus import calls
    cases = (("anthropic", TERMINAL_ANTHROPIC_MODEL, "chat"),
             ("anthropic", TERMINAL_ANTHROPIC_MODEL, "vision"),
             ("zai", TERMINAL_COMPAT_MODEL, "chat"),
             ("openai", TERMINAL_VISION_MODEL, "vision"),
             ("anthropic", TERMINAL_ANTHROPIC_MODEL, "async-stream"),
             ("openai", SUCCESSOR_DOOR_NEW, "async-stream"),
             ("anthropic", TERMINAL_ANTHROPIC_MODEL, "stream-event"),
             ("openai", SUCCESSOR_DOOR_NEW, "stream-event"),
             ("anthropic", TERMINAL_ANTHROPIC_MODEL, "async-event"),
             ("openai", SUCCESSOR_DOOR_NEW, "async-event"))
    for provider, model, door in cases:
        sent = []
        http = httpx2 if provider == "anthropic" else httpx
        def neighboring_usage_transport(request, model=model, sent=sent, http=http, door=door, provider=provider):
            sent.append(json.loads(request.content))
            if door in ("stream-event", "async-event"):
                facts = {"model": model, "type": "api_error", "message": SUCCESSOR_DOOR_INTENT,
                         "usage": {"input_tokens": 1, "output_tokens": 1}}
                event = {"type": "error", "error": facts, **facts} if provider == "anthropic" else {"error": facts}
                return http.Response(200, headers={"content-type": "text/event-stream"},
                    content="event: error\ndata: "+json.dumps(event)+"\n\n")
            return http.Response(500, json={"model": model, "type": "error",
                "error": {"type": "api_error", "code": "server_error", "message": SUCCESSOR_DOOR_INTENT},
                "usage": {"input_tokens": 1, "output_tokens": 1}})
        factory = anthropic.Anthropic if provider == "anthropic" else openai.OpenAI
        client = factory(api_key=SUCCESSOR_DOOR_INTENT, max_retries=0,
            http_client=http.Client(transport=http.MockTransport(neighboring_usage_transport)))
        before = realtime_spend_total()
        with resolve__ledger_read_connection() as connection:
            prior = connection.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
        with calls.context(intent=SUCCESSOR_DOOR_INTENT), successor_door_offline(SuccessorDoorTransport()), \
                patch.object(anthropic, "Anthropic", return_value=client), \
                patch.object(openai, "OpenAI", return_value=client), \
                patch.object(adapters, "_oai_compat_client", return_value=client):
            if door in ("async-stream", "async-event"):
                async def neighboring_async_request(provider=provider, model=model, transport=neighboring_usage_transport, http=http):
                    factory = anthropic.AsyncAnthropic if provider == "anthropic" else openai.AsyncOpenAI
                    async with factory(api_key=SUCCESSOR_DOOR_INTENT, max_retries=0,
                            http_client=http.AsyncClient(transport=http.MockTransport(transport))) as async_client:
                        if provider == "anthropic":
                            async with async_client.messages.stream(model=model, max_tokens=1,
                                    messages=[{"role": "user", "content": SUCCESSOR_DOOR_PROMPT}]) as stream:
                                await stream.get_final_message()
                        else:
                            stream = await async_client.chat.completions.create(model=model, stream=True,
                                messages=[{"role": "user", "content": SUCCESSOR_DOOR_PROMPT}])
                            async for _ in stream:
                                pass
                try:
                    asyncio.run(neighboring_async_request())
                except (openai.APIError, anthropic.APIError) as error:
                    result = str(error)
                else:
                    raise AssertionError("A usage-bearing vendor error must remain an error")
            elif door == "stream-event":
                try:
                    if provider == "anthropic":
                        with client.messages.stream(model=model, max_tokens=1,
                                messages=[{"role": "user", "content": SUCCESSOR_DOOR_PROMPT}]) as stream:
                            stream.get_final_message()
                    else:
                        list(client.chat.completions.create(model=model, stream=True,
                            messages=[{"role": "user", "content": SUCCESSOR_DOOR_PROMPT}]))
                except (openai.APIError, anthropic.APIError) as error:
                    result = str(error)
                else:
                    raise AssertionError("The stream's vendor error must remain an error")
            elif door == "vision":
                result = adapters.vision(provider+":"+model, SUCCESSOR_DOOR_PROMPT+":"+door, [TERMINAL_USAGE_IMAGE], retries=0)
            else:
                result = adapters.call(provider+":"+model, SUCCESSOR_DOOR_PROMPT,
                    intent=SUCCESSOR_DOOR_INTENT, retries=0, _coalesce_eligible=False)
        expected, _ = estimated_model_token_cost(model, provider, 1, 1)
        with resolve__ledger_read_connection() as connection:
            rows = connection.execute("SELECT in_tok,out_tok FROM calls ORDER BY rowid").fetchall()[prior:]
        assert len(sent) == 1, (provider, door, sent, result)
        assert len(rows) == 1 and tuple(rows[0]) == (1, 1), (provider, door, rows, result)
        assert abs(realtime_spend_total() - before - expected) < 1e-9, (provider, door, result)
        assert "usage" in str(result).lower(), (provider, door, result)


def test_delegate_execute_json_is_one_document_with_actual_and_planned_models():
    classification = {'kind': 'oneshot', 'provider': TERMINAL_DELEGATE_PLAN, 'self_contained': True,
                      'route': 'lane', 'why': SUCCESSOR_DOOR_INTENT}
    estimate = {'plan': TERMINAL_DELEGATE_PLAN, 'model': TERMINAL_DELEGATE_NEW, 'input_tokens': 1,
                'output_tokens': 1, 'real_api_usd': 0, 'est_value_usd': 0, 'saved_overage_usd': None}
    def terminal_json_process(command, **kw):
        events = [{'type': 'request', 'turnId': SUCCESSOR_DOOR_INTENT,
                   'payload': {'iteration': 1, 'modelRef': {'modelId': TERMINAL_DELEGATE_OLD}}},
                  {'type': streams.ZCODE_TURN_COMPLETED_TYPE, 'turnId': SUCCESSOR_DOOR_INTENT,
                   'payload': {'resultType': streams.ZCODE_COMPLETED_RESULT_TYPE}},
                  {'type': streams.ZCODE_RESULT_TYPE, 'turnId': SUCCESSOR_DOOR_INTENT,
                   'response': SUCCESSOR_DOOR_PROMPT, 'usage': {'inputTokens': 1, 'outputTokens': 1}}]
        return subprocess.CompletedProcess(command, 0, '\n'.join(map(json.dumps, events)), '')
    with tempfile.TemporaryDirectory() as directory, successor_door_offline(SuccessorDoorTransport()), \
            patch.object(delegate_router, 'classify_task', return_value=classification), \
            patch.object(delegate_router, 'delegation_lanes_ready', return_value={'ready': [TERMINAL_DELEGATE_PLAN]}), \
            patch.object(delegate_router, '_estimate_route', return_value=estimate), \
            patch.object(delegate_router, '_delegate_release_state_warning', return_value=None), \
            patch.object(zcode_exec, '_bin', return_value=sys.executable), \
            patch.object(zcode_exec, 'available', return_value=True), \
            patch.object(zcode_exec, 'auth_status', return_value={'authed': True}), \
            patch.object(config, 'lane_exec_env', return_value={}), \
            patch.object(execution_journal, 'run_durable_delegate_subprocess', side_effect=terminal_json_process), \
            patch.object(delegate_router.lane_balance, 'delegate', side_effect=lambda *a, **kw: zcode_exec.run_prompt(
                SUCCESSOR_DOOR_PROMPT, model=TERMINAL_DELEGATE_NEW, cwd=directory, agentic=True)), \
            contextlib.redirect_stdout(io.StringIO()) as output:
        status = delegate_router.delegate_cli([SUCCESSOR_DOOR_PROMPT, '--provider', TERMINAL_DELEGATE_PLAN, '--yes', '--json'])
    result = json.loads(output.getvalue())
    assert status == 0 and result['status'] == 'executed', result
    assert result['receipt']['model'] == TERMINAL_DELEGATE_OLD, result
    assert result['estimate']['model'] == TERMINAL_DELEGATE_NEW, result


if __name__ == "__main__":
    from spendguard.manage.admission import gate
    gate.install(register_interpreter=False)
    spendguard.require()
    failures = []
    for check in (test_usage_bearing_refusal_is_one_cli_ask_send,
                  test_json_exception_replaces_once_through_chat_door,
                  test_gemini_plan_successors_preserve_all_seven_requested_levels,
                  test_delegate_notice_uses_executor_model_and_names_planned_model,
                  test_delegate_oneshot_notice_uses_adapter_model_evidence,
                  test_usage_errors_are_terminal_and_accounted_at_all_request_doors,
                  test_usage_errors_share_accounting_for_anthropic_compat_vision_and_async,
                  test_delegate_execute_json_is_one_document_with_actual_and_planned_models,
                  test_first_chat_and_embedding_request_create_missing_ledger_parent):
        try:
            check()
        except Exception as error:
            failures.append(f"{check.__name__}: {error}")
    assert not failures, "\n".join(failures)
