"""Offline regressions through public request doors; only vendor transports are replaced."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-successor-doors-")

import contextlib
import datetime
import io
import json
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import warnings

import spendguard
from spendguard.generate.execution import adapters, embeddings, submit, vendor_call
from spendguard.store.reference_data import model_catalog, pricing, reference_data_accessors
from spendguard.store.configuration import config

SUCCESSOR_DOOR_OLD = "gpt-5-nano"
SUCCESSOR_DOOR_NEW = "gpt-6-luna"
SUCCESSOR_DOOR_SCHEDULED = "gpt-4o"
SUCCESSOR_DOOR_EMBED_OLD = "text-embedding-ada-002"
SUCCESSOR_DOOR_EMBED_NEW = "text-embedding-3-small"
SUCCESSOR_DOOR_PROMPT = "offline complete successor transport proof"
SUCCESSOR_DOOR_INTENT = "successor-request-door-proof"
SUCCESSOR_DOOR_DAY = datetime.date(2027, 1, 14)
SUCCESSOR_DOOR_BEFORE = datetime.date(2027, 1, 1)
SUCCESSOR_DOOR_SCHEMA = {"type": "object", "properties": {"answer": {"type": "string", "minLength": 4}},
                         "required": ["answer"], "additionalProperties": False}
SUCCESSOR_DOOR_PLAN = "codex"
SUCCESSOR_DOOR_PLAN_OLD = "gpt-5.6-sol"
SUCCESSOR_DOOR_PLAN_NEW = "gpt-6.1-sol"
SUCCESSOR_DOOR_OMITTED_LIST = ["gpt-6.2-sol"]
SUCCESSOR_DOOR_SPEECH = ("openai:whisper-1", "xai:grok-voice-2.0")
SUCCESSOR_DOOR_REFUSAL_DEADLINE_S = 1
SUCCESSOR_DOOR_RETRY_AFTER_S = 60
SUCCESSOR_DOOR_UNKNOWN_VENDOR = "successor-door-vendor"
SUCCESSOR_DOOR_UNKNOWN_MODEL = "successor-door-unpriced"
SUCCESSOR_DOOR_CAP_MARGIN = 2


class SuccessorDoorRejection(Exception):
    def __init__(self, code, param=None):
        self.body = {"error": {"code": code, "param": param}}
        self.status_code = 404 if code == "model_not_found" else 400
        self.response = SimpleNamespace(status_code=self.status_code, headers={})
        super().__init__(json.dumps(self.body))


class SuccessorDoorTransport:
    def __init__(self, rejected=(), reply=SUCCESSOR_DOOR_PROMPT, reject_setting=False, json_rejection=False):
        self.rejected, self.reply, self.reject_setting = set(rejected), reply, reject_setting
        self.json_rejection = json_rejection
        self.sent, self.uploaded = [], []
        self.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=self.chat)),
            embeddings=SimpleNamespace(create=self.embed),
            files=SimpleNamespace(create=self.upload), batches=SimpleNamespace(create=self.batch))

    def check(self, kwargs):
        self.sent.append(dict(kwargs))
        if kwargs["model"] in self.rejected:
            if self.json_rejection:
                raise RuntimeError(json.dumps({"error": {"code": "model_not_found"}}))
            raise SuccessorDoorRejection("model_not_found")

    def chat(self, **kwargs):
        self.check(kwargs)
        if self.reject_setting and "reasoning_effort" in kwargs:
            raise SuccessorDoorRejection("unsupported_parameter", "reasoning_effort")
        if "response_format" in kwargs:
            raise SuccessorDoorRejection("unsupported_parameter", "response_format")
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.reply, refusal=None),
                                                       finish_reason="stop")],
                               usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1))

    def embed(self, **kwargs):
        self.check(kwargs)
        vector = [float(kwargs["model"] == SUCCESSOR_DOOR_EMBED_NEW)]
        return SimpleNamespace(data=[SimpleNamespace(index=i, embedding=vector)
                                     for i, _ in enumerate(kwargs["input"])])

    def upload(self, file, **kwargs):
        self.uploaded.extend(json.loads(line) for line in file if line.strip())
        return SimpleNamespace(id=SUCCESSOR_DOOR_INTENT)

    def batch(self, **kwargs):
        return SimpleNamespace(id=SUCCESSOR_DOOR_INTENT)


@contextlib.contextmanager
def successor_door_offline(transport, day=SUCCESSOR_DOOR_DAY):
    import openai
    from spendguard.generate.execution import execution_accessors
    stopped = getattr(model_catalog, "catalog_model_stopped", None)
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(openai, "OpenAI", side_effect=lambda **kwargs: transport.client))
        admission = execution_accessors.bulk_fan_admission_context.set(None)
        stack.callback(execution_accessors.bulk_fan_admission_context.reset, admission)
        stack.enter_context(patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")))
        stack.enter_context(patch.object(config, "api_key", return_value=SUCCESSOR_DOOR_INTENT))
        stack.enter_context(patch.object(vendor_call, "served_check", return_value="served"))
        stack.enter_context(patch.object(adapters, "_executor", return_value="api"))
        stack.enter_context(patch.object(embeddings, "_oai_compat_client", return_value=transport.client))
        if stopped is not None:
            stack.enter_context(patch.object(model_catalog, "catalog_model_stopped",
                                            side_effect=lambda record, **kwargs: stopped(record, today=day)))
        stack.enter_context(warnings.catch_warnings())
        warnings.simplefilter("ignore")
        yield


def successor_door_call(model=SUCCESSOR_DOOR_OLD, **kwargs):
    return adapters.call(f"openai:{model}", SUCCESSOR_DOOR_PROMPT, intent=SUCCESSOR_DOOR_INTENT,
                         retries=0, _coalesce_eligible=False, **kwargs)


def test_successor_pinned_and_cli_ask_use_the_replacement():
    from spendguard.interface import cli
    transport = SuccessorDoorTransport()
    with successor_door_offline(transport):
        result = successor_door_call(SUCCESSOR_DOOR_SCHEDULED, no_substitution=True)
        assert result.get("substitution_notice", {}).get("model_used") == SUCCESSOR_DOOR_NEW, result
        transport.sent.clear()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            status = cli.main(["ask", SUCCESSOR_DOOR_PROMPT, "--vendors", f"openai:{SUCCESSOR_DOOR_SCHEDULED}",
                               "--json"])
        assert status in (None, 0), output.getvalue()
        assert [row["model"] for row in transport.sent] == [SUCCESSOR_DOOR_NEW], output.getvalue()
        assert "substitution_notice" in output.getvalue(), output.getvalue()


def test_successor_typed_missing_retries_once_even_when_pinned_and_remembers():
    transport = SuccessorDoorTransport(rejected=[SUCCESSOR_DOOR_SCHEDULED])
    with successor_door_offline(transport, SUCCESSOR_DOOR_BEFORE):
        result = successor_door_call(SUCCESSOR_DOOR_SCHEDULED, no_substitution=True)
        assert [row["model"] for row in transport.sent] == [SUCCESSOR_DOOR_SCHEDULED, SUCCESSOR_DOOR_NEW], result
        assert result.get("substitution_notice", {}).get("reason") == "model_not_found", result
        transport.sent.clear()
        successor_door_call(SUCCESSOR_DOOR_SCHEDULED, no_substitution=True)
        assert [row["model"] for row in transport.sent] == [SUCCESSOR_DOOR_NEW]
        transport.sent.clear()
        transport.rejected.add(SUCCESSOR_DOOR_NEW)
        result = successor_door_call(SUCCESSOR_DOOR_SCHEDULED, no_substitution=True)
        assert [row["model"] for row in transport.sent] == [SUCCESSOR_DOOR_NEW], result
        assert result.get("error") and result.get("substitution_notice"), result
        from spendguard.store.reference_data import models
        models.clear_fact(SUCCESSOR_DOOR_NEW, "model_not_found:openai")


def test_successor_failed_schema_keeps_notice_and_effort_is_observable():
    transport = SuccessorDoorTransport(reply=json.dumps({"answer": "x"}), reject_setting=True)
    with successor_door_offline(transport):
        result = successor_door_call(schema=SUCCESSOR_DOOR_SCHEMA)
        assert result.get("error"), result
        assert result.get("substitution_notice", {}).get("model_used") == SUCCESSOR_DOOR_NEW, result
        transport.sent.clear()
        result = successor_door_call(reasoning="high")
        assert any(row.get("reasoning_effort") == "high" for row in transport.sent) or result.get("effort_unhonored"), result
        assert result.get("effort_unhonored") and result.get("requested_effort") == "high", result
        assert result.get("setting_warnings"), result
    supported = SuccessorDoorTransport()
    with successor_door_offline(supported):
        result = successor_door_call(reasoning="high")
        assert not result.get("error"), result
        assert [row.get("reasoning_effort") for row in supported.sent] == ["high"], supported.sent
        assert not result.get("effort_unhonored"), result


def test_successor_chat_refuses_all_declared_non_chat_kinds_before_transport():
    transport = SuccessorDoorTransport()
    with successor_door_offline(transport):
        records = model_catalog.all_records()
        models = set(SUCCESSOR_DOOR_SPEECH)
        for record in records.values():
            if (record.get("availability") or {}).get("kind") in {"speech", "image", "video", "live"}:
                models.add(f"{record['provider']}:{record['id']}")
        for model in sorted(models):
            try:
                result = adapters.call(model, SUCCESSOR_DOOR_PROMPT, intent=SUCCESSOR_DOOR_INTENT, retries=0)
            except ValueError as exc:
                assert "cannot" in str(exc), exc
            else:
                assert result.get("error") and not result.get("substitution_notice"), result
        assert not transport.sent, transport.sent


def test_successor_embedding_checkpoint_never_reuses_another_models_vectors():
    from spendguard.store.reference_data import models
    models.clear_fact(SUCCESSOR_DOOR_EMBED_OLD, "model_not_found:openai")
    transport = SuccessorDoorTransport()
    with tempfile.TemporaryDirectory() as directory, successor_door_offline(transport, SUCCESSOR_DOOR_BEFORE):
        checkpoint = Path(directory) / "vectors.jsonl"
        first = embeddings.embed([SUCCESSOR_DOOR_PROMPT], SUCCESSOR_DOOR_EMBED_OLD, checkpoint=checkpoint)
        assert not first.get("error"), first
        original = checkpoint.read_bytes()
        transport.rejected.add(SUCCESSOR_DOOR_EMBED_OLD)
        result = embeddings.embed([SUCCESSOR_DOOR_PROMPT, SUCCESSOR_DOOR_INTENT], SUCCESSOR_DOOR_EMBED_OLD,
                                  checkpoint=checkpoint)
        assert result.get("model") == SUCCESSOR_DOOR_EMBED_NEW and not result.get("error"), result
        assert result["vectors"] == [[1.0], [1.0]], result
        assert checkpoint.read_bytes() == original and Path(result["checkpoint"]) != checkpoint, result
        assert "stored vectors" in json.dumps(result).lower(), result
        assert result.get("substitution_notice"), result


def test_successor_admission_refusal_keeps_the_model_notice():
    from spendguard.manage.token_operations import dispatch
    transport = SuccessorDoorTransport()
    previous = dict(dispatch._COOL_UNTIL)
    try:
        dispatch.learn_rate_limit("openai", retry_after_s=SUCCESSOR_DOOR_RETRY_AFTER_S)
        with successor_door_offline(transport):
            result = successor_door_call(governed=True, metered_only=True,
                                         timeout_s=SUCCESSOR_DOOR_REFUSAL_DEADLINE_S)
        assert result.get("error"), result
        assert not transport.sent, transport.sent
        assert result.get("substitution_notice", {}).get("model_used") == SUCCESSOR_DOOR_NEW, result
    finally:
        with dispatch._COOL_LOCK:
            dispatch._COOL_UNTIL.clear()
            dispatch._COOL_UNTIL.update(previous)


def test_successor_embedding_accepts_a_structured_json_exception():
    from spendguard.store.reference_data import models
    models.clear_fact(SUCCESSOR_DOOR_EMBED_OLD, "model_not_found:openai")
    transport = SuccessorDoorTransport()
    send = transport.client.embeddings.create

    def reject_json_embedding(**kwargs):
        if kwargs["model"] == SUCCESSOR_DOOR_EMBED_OLD:
            transport.sent.append(kwargs)
            raise RuntimeError(json.dumps({"error": {"code": "model_not_found"}}))
        return send(**kwargs)

    transport.client.embeddings.create = reject_json_embedding
    with successor_door_offline(transport, SUCCESSOR_DOOR_BEFORE):
        result = embeddings.embed([SUCCESSOR_DOOR_PROMPT], SUCCESSOR_DOOR_EMBED_OLD)
    assert not result.get("error") and result.get("model") == SUCCESSOR_DOOR_EMBED_NEW, result
    assert [row["model"] for row in transport.sent] == [SUCCESSOR_DOOR_EMBED_OLD, SUCCESSOR_DOOR_EMBED_NEW]
    assert result.get("substitution_notice", {}).get("reason") == "model_not_found", result


def test_successor_native_chat_and_embedding_batch_retry_real_preflight():
    from itertools import product
    for embedding, json_rejection in product((False, True), repeat=2):
        old = SUCCESSOR_DOOR_EMBED_OLD if embedding else SUCCESSOR_DOOR_SCHEDULED
        new = SUCCESSOR_DOOR_EMBED_NEW if embedding else SUCCESSOR_DOOR_NEW
        transport = SuccessorDoorTransport(rejected=[old], json_rejection=json_rejection)
        with tempfile.TemporaryDirectory() as directory, successor_door_offline(transport, SUCCESSOR_DOOR_BEFORE):
            from spendguard.store.reference_data import models
            models.clear_fact(old, "model_not_found:openai")
            path = Path(directory) / "requests.jsonl"
            if embedding:
                result = embeddings.embed_batch([SUCCESSOR_DOOR_PROMPT], old, jsonl_path=path,
                                                submit=True, preflight=True)
                assert not result.get("error") and result.get("substitution_notice"), result
            else:
                path.write_text(json.dumps({"custom_id": SUCCESSOR_DOOR_INTENT, "method": "POST",
                    "url": "/v1/chat/completions", "body": {"model": old,
                    "messages": [{"role": "user", "content": SUCCESSOR_DOOR_PROMPT}], "max_tokens": 1}}) + "\n")
                result = submit.guarded_submit(path, old, cap_dollars=None, submit=True, preflight=True)
                assert getattr(result, "substitution_notice", None), result
            assert [row["model"] for row in transport.sent] == [old, new], transport.sent
            assert {row["body"]["model"] for row in transport.uploaded} == {new}, transport.uploaded


def test_successor_plan_omission_refuses_without_transport_or_login_hint():
    from test_approved_catalog_answers import ApprovedCatalogLane
    transport = SuccessorDoorTransport()
    lane = ApprovedCatalogLane()
    with successor_door_offline(transport), \
         patch.object(adapters, "_executor", return_value=SUCCESSOR_DOOR_PLAN), \
         patch.object(adapters, "_lane_for", return_value=(SUCCESSOR_DOOR_PLAN, lane)), \
         patch.object(reference_data_accessors, "resolve_lane_listing_model_ids", return_value=SUCCESSOR_DOOR_OMITTED_LIST):
        result = successor_door_call(SUCCESSOR_DOOR_PLAN_OLD, no_metered_fallback=True)
        assert result.get("error") and not transport.sent and not lane.models, result
        assert SUCCESSOR_DOOR_PLAN_OLD in result["error"] and SUCCESSOR_DOOR_PLAN_NEW in result["error"], result
        assert "login" not in result["error"].lower(), result
        assert result.get("substitution_notice"), result


def test_successor_delegate_unknown_price_estimates_instead_of_blocking():
    from spendguard.store.money_ledger.ledger import SpendLedger
    SpendLedger()
    from spendguard.analyze.measurement import reliability
    from spendguard.manage.token_operations import delegate_router
    original_get, original_price = config._cfg_get, pricing.price

    def successor_door_config(section, key, default=None):
        if (section, key) == ("advisor", "lane_models"):
            return {SUCCESSOR_DOOR_PLAN: SUCCESSOR_DOOR_PLAN_OLD}
        return original_get(section, key, default)

    def successor_door_unknown_price(model, provider=None):
        if model.split(":")[-1] == SUCCESSOR_DOOR_PLAN_NEW:
            raise pricing.PriceUnknownError(model)
        return original_price(model, provider)

    with successor_door_offline(SuccessorDoorTransport()), \
         patch.object(config, "_cfg_get", side_effect=successor_door_config), \
         patch.object(pricing, "price", side_effect=successor_door_unknown_price), \
         patch.object(reference_data_accessors, "resolve_lane_listing_model_ids", return_value=[SUCCESSOR_DOOR_PLAN_NEW]), \
         patch.object(reliability, "health_reds", return_value=[]), \
         patch.object(delegate_router._platform_accessors, "resolve_lanes_status", return_value={"lanes": [
             {"lane": SUCCESSOR_DOOR_PLAN, "auth": "ok", "cli": True}]}):
        fingerprint = delegate_router.delegate_route_fingerprint(SUCCESSOR_DOOR_PROMPT, provider=SUCCESSOR_DOOR_PLAN)
        delegate_router._write_cached_delegate_verdict(fingerprint, {"route": delegate_router.DELEGATE_ROUTE_LANE,
            "provider": SUCCESSOR_DOOR_PLAN, "self_contained": True, "why": SUCCESSOR_DOOR_INTENT, "kind": "oneshot"})
        result = delegate_router.delegate_task(SUCCESSOR_DOOR_PROMPT, provider=SUCCESSOR_DOOR_PLAN, execute=False)
        assert not result.get("error"), result
        assert "estimated" in json.dumps(result).lower(), result
        other_vendor_cards = {name: card for name, card in pricing.PRICING.items()
                              if card.get("provider") != "openai"}
        with patch.object(pricing, "PRICING", other_vendor_cards):
            unpriced = delegate_router.delegate_task(SUCCESSOR_DOOR_PROMPT, provider=SUCCESSOR_DOOR_PLAN, execute=False)
        assert unpriced["status"] == "estimate", unpriced
        assert unpriced["estimate"]["est_value_usd"] > 0, unpriced
        assert "whole catalogue" in unpriced["estimate"]["price_basis"], unpriced
    from spendguard.interface.crossllm import ask
    transport = SuccessorDoorTransport()
    with successor_door_offline(transport), patch.object(pricing, "price", side_effect=successor_door_unknown_price):
        result = ask(SUCCESSOR_DOOR_PROMPT, vendors=[f"openai:{SUCCESSOR_DOOR_PLAN_NEW}"],
                     purpose=SUCCESSOR_DOOR_INTENT)
        assert result.complete, result.as_dict()
        assert "estimated" in json.dumps(result.as_dict().get("estimate_basis")), result.as_dict()


def test_successor_unknown_vendor_estimate_obeys_the_real_ask_budget():
    from spendguard.interface.crossllm import ask, BudgetRefused
    transport = SuccessorDoorTransport()
    vendor_spec = {**adapters.PROVIDERS["openai"], "prefixes": [SUCCESSOR_DOOR_UNKNOWN_MODEL]}
    vendor = f"{SUCCESSOR_DOOR_UNKNOWN_VENDOR}:{SUCCESSOR_DOOR_UNKNOWN_MODEL}"
    with successor_door_offline(transport), patch.dict(adapters.PROVIDERS,
            {SUCCESSOR_DOOR_UNKNOWN_VENDOR: vendor_spec}):
        uncapped = ask(SUCCESSOR_DOOR_PROMPT, vendors=[vendor], purpose=SUCCESSOR_DOOR_INTENT).as_dict()
        amount = uncapped["estimate"]
        assert amount > 0 and "whole catalogue" in uncapped["estimate_basis"][SUCCESSOR_DOOR_UNKNOWN_VENDOR], uncapped
        transport.sent.clear()
        try:
            ask(SUCCESSOR_DOOR_PROMPT, vendors=[vendor], purpose=SUCCESSOR_DOOR_INTENT,
                budget_usd=amount / SUCCESSOR_DOOR_CAP_MARGIN)
        except BudgetRefused as error:
            assert error.estimate > error.budget and not error.unpriced and "estimated" in str(error), error
        else:
            raise AssertionError("unknown vendor exceeded the ask budget")
        assert not transport.sent, transport.sent
        result = ask(SUCCESSOR_DOOR_PROMPT, vendors=[vendor], purpose=SUCCESSOR_DOOR_INTENT,
                     budget_usd=amount * SUCCESSOR_DOOR_CAP_MARGIN)
        record = result.as_dict()
        assert result.complete and transport.sent, record
        assert record["estimate"] > 0, record
        assert "estimated" in record["estimate_basis"][SUCCESSOR_DOOR_UNKNOWN_VENDOR], record
        assert "whole catalogue" in record["estimate_basis"][SUCCESSOR_DOOR_UNKNOWN_VENDOR], record


if __name__ == "__main__":
    from spendguard.manage.admission import gate
    gate.install(register_interpreter=False)
    spendguard.require()
    failures = []
    for successor_door_test in (
            test_successor_unknown_vendor_estimate_obeys_the_real_ask_budget,
            test_successor_pinned_and_cli_ask_use_the_replacement,
            test_successor_typed_missing_retries_once_even_when_pinned_and_remembers,
            test_successor_failed_schema_keeps_notice_and_effort_is_observable,
            test_successor_admission_refusal_keeps_the_model_notice,
            test_successor_embedding_accepts_a_structured_json_exception,
            test_successor_chat_refuses_all_declared_non_chat_kinds_before_transport,
            test_successor_embedding_checkpoint_never_reuses_another_models_vectors,
            test_successor_native_chat_and_embedding_batch_retry_real_preflight,
            test_successor_plan_omission_refuses_without_transport_or_login_hint,
            test_successor_delegate_unknown_price_estimates_instead_of_blocking):
        try:
            successor_door_test()
        except Exception as exc:
            import traceback
            traceback.print_exc()
            failures.append((successor_door_test.__name__, type(exc).__name__, str(exc)))
    assert not failures, failures
