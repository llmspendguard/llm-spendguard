"""Owner-approved replacement answers, route boundaries and offline dispatch proofs."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-approved-catalog-answers-")

import contextlib
import copy
import datetime
import io
import json
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
import warnings
from unittest.mock import patch

from spendguard.generate.execution import adapters, embeddings, submit, vendor_call
from spendguard.manage.admission import gate
from spendguard.store.configuration import config
from spendguard.store.reference_data import model_catalog, reference_data_accessors

APPROVED_ANSWERS_PATH = Path(__file__).with_name("fixtures") / "approved_successor_answers_20270101.json"
APPROVED_TEST_PROMPT = "offline approved successor proof"
APPROVED_TEST_MODEL = "gpt-5-nano"
APPROVED_TEST_TARGET = "gpt-6-luna"
APPROVED_TEST_LANE = "codex"
APPROVED_PLAN_MODEL = "gpt-5.6-sol"
APPROVED_PLAN_TARGET = "gpt-6.1-sol"
APPROVED_EMBED_MODEL = "text-search-ada-doc-001"
APPROVED_EMBED_TARGET = "text-embedding-3-small"
APPROVED_TEST_DAY = datetime.date(2027, 1, 1)
APPROVED_TEST_NEXT_DAY = datetime.timedelta(days=1)


class ApprovedAvailabilityClock(datetime.datetime):
    """Calendar control without sleeping or changing a host clock."""
    calendar_day = APPROVED_TEST_DAY

    @classmethod
    def now(cls, tz=None):
        return cls.combine(cls.calendar_day, datetime.time(), tzinfo=tz)


class ApprovedCatalogLane:
    """Offline lane transport that preserves the actual dispatched model."""
    MIN_TIMEOUT_S = 1
    TIMEOUT_S = 5

    def __init__(self):
        self.models = []

    def run_prompt(self, prompt, system=None, model=None, **kwargs):
        self.models.append(model)
        return {"text": APPROVED_TEST_PROMPT, "error": None, "in_tok": 1, "out_tok": 1}


def test_approved_answers_cover_known_names_and_reject_new_gaps():
    evidence = json.loads(APPROVED_ANSWERS_PATH.read_text())
    records = model_catalog.catalog_seed_document()["models"]
    # This assertion fails on main on the missing facts, before accessing any new helper.
    for identifier, expected in evidence["answers"].items():
        assert identifier in records, f"{identifier}: add a catalog answer"
        actual = records[identifier]
        assert actual.get("availability") == expected["availability"], identifier
        assert actual.get("successor") == expected.get("successor"), identifier
    known = {row["key"] for row in evidence["known"]}
    document = model_catalog.catalog_seed_document()
    for lane_names in document.get("lane_models", {}).values():
        for identifier in lane_names:
            resolved = model_catalog.model_record(identifier)
            assert resolved, f"{identifier}: add a lane-name answer to model_catalog.json"
            known.add(resolved["id"])
    for identifier in (config.UNNAMED_CALL_DEFAULT_MODEL, config.ADVISOR_REASONING_DEFAULT_MODEL,
                       config.RECALL_DEFAULT_MODEL, config.ADVISOR_ADJUDICATOR_DEFAULT_MODEL):
        resolved = model_catalog.model_record(identifier)
        assert resolved, f"{identifier}: add a default-model answer to model_catalog.json"
        known.add(resolved["id"])
    assert not model_catalog.validate_catalog_answers(records, known_names=known)
    historical = next(key for key, row in records.items()
                      if (row.get("availability") or {}).get("answer_only") and row.get("successor")
                      and row["availability"]["state"] == "retired")
    for field in ("state", "checked", "source", "successor"):
        damaged = copy.deepcopy(records)
        if field == "successor":
            damaged[historical].pop(field)
        else:
            damaged[historical]["availability"].pop(field, None)
        assert any(historical in problem for problem in model_catalog.validate_catalog_answers(damaged)), field
    missing_name = "new-unanswered-vendor-model"
    problems = model_catalog.validate_catalog_answers(records, known_names=known | {missing_name})
    assert any(missing_name in problem and "add availability" in problem for problem in problems)
    incomplete = {**records, missing_name: {"id": missing_name, "provider": "vendor"}}
    assert model_catalog.validate_catalog_answers(incomplete)
    assert not model_catalog.validate_catalog(records)
    assert model_catalog.catalog_floor_document()["models"] == records
    unapplied = {row["id"]: row for row in evidence["unapplied"]}
    for identifier, approved in evidence["approved_20261228"].items():
        if identifier in unapplied:
            assert records[identifier]["availability"]["reason"] == unapplied[identifier]["reason"]
        else:
            target = approved["id"]
            while records[target].get("successor") and not records[target]["availability"].get("conditional_successor"):
                target = records[target]["successor"]["id"]
            assert records[identifier]["successor"]["id"] == target, identifier


def test_approved_targets_are_offered_same_vendor_kind_and_acyclic():
    records = model_catalog.catalog_seed_document()["models"]
    for identifier, record in records.items():
        successor = record.get("successor")
        if not successor:
            continue
        fact = record["availability"]
        route = fact.get("route", "api")
        key = f"{route}/{successor['id']}" if route != "api" else successor["id"]
        target = records[key]
        assert record["provider"] == target["provider"], identifier
        assert fact["kind"] == target["availability"]["kind"], identifier
        assert target["availability"]["state"] in model_catalog.CATALOG_OFFERED_AVAILABILITY_STATES, identifier
        assert not model_catalog.catalog_model_stopped(target), identifier
        assert not target.get("successor") or target["availability"].get("conditional_successor"), identifier
        assert successor["basis"] and successor["decided"], identifier
        if route != "api":
            assert successor["scope"] == "plan_lane", identifier
    cyclic = copy.deepcopy(records)
    cyclic[APPROVED_TEST_TARGET]["successor"] = {
        "id": APPROVED_TEST_MODEL, "basis": "test cycle", "decided": APPROVED_TEST_DAY.isoformat()}
    assert any("loop" in problem for problem in model_catalog.validate_catalog_answers(cyclic))
    unconfirmed = copy.deepcopy(records)
    unconfirmed[APPROVED_TEST_TARGET]["availability"].update(
        state="not_confirmed_stopped", reason="offering not established by supplied evidence")
    assert any("not confirmed offered" in problem for problem in model_catalog.validate_catalog(unconfirmed))
    assert all(not model_catalog.catalog_model_stopped(record)
               for record in model_catalog.all_records(offered_only=True).values())
    assert APPROVED_TEST_MODEL in model_catalog.ids()  # Historical names remain discoverable with their recorded state.


def test_shutdown_dates_keep_the_asked_model_until_the_calendar_boundary():
    records = model_catalog.catalog_seed_document()["models"]
    scheduled = [record for record in records.values()
                 if record["availability"]["state"] == "shutdown_announced"
                 and record["availability"].get("shutdown")]
    assert scheduled
    with patch.object(vendor_call, "served_check", return_value="served"):
        for record in scheduled:
            day = datetime.date.fromisoformat(record["availability"]["shutdown"])
            assert not model_catalog.catalog_model_stopped(record, today=day - APPROVED_TEST_NEXT_DAY)
            assert model_catalog.catalog_model_stopped(record, today=day)
            route = record["availability"].get("route", "api")
            if route != "api":
                continue
            with patch.object(model_catalog.datetime, "datetime", ApprovedAvailabilityClock):
                ApprovedAvailabilityClock.calendar_day = day - APPROVED_TEST_NEXT_DAY
                assert vendor_call.known_unserved_reason(record["provider"], record["id"]) is None, record["id"]
                ApprovedAvailabilityClock.calendar_day = day
                assert vendor_call.known_unserved_reason(record["provider"], record["id"]) == "retired", record["id"]
    ApprovedAvailabilityClock.calendar_day = APPROVED_TEST_DAY
    with patch.object(vendor_call, "served_check", side_effect=lambda vendor, model: (
            "stale" if model == "grok-4.3" else "served")):
        assert vendor_call.known_unserved_reason("xai", "grok-4.3") == "model_not_found"
        used, notice = vendor_call.resolve_unserved_model("xai", "grok-4.3", reason="model_not_found")
        assert used == "grok-4.7" and notice["model_used"] == used
        used, notice = vendor_call.resolve_unserved_model("xai", "grok-3", reason="model_not_found")
        assert used == "grok-4.7" and notice["model_used"] == used


def test_grok_conditional_second_step_is_one_lookup_and_notice():
    records = copy.deepcopy(model_catalog.catalog_seed_document()["models"])
    intermediate = records["grok-4.3"]
    intermediate["availability"].update(state="shutdown_announced", shutdown=APPROVED_TEST_DAY.isoformat())
    with patch.object(model_catalog, "_load_records", return_value=records), \
         patch.object(model_catalog.datetime, "datetime", ApprovedAvailabilityClock), \
         patch.object(vendor_call, "served_check", return_value="served"):
        ApprovedAvailabilityClock.calendar_day = APPROVED_TEST_DAY - APPROVED_TEST_NEXT_DAY
        assert vendor_call.resolve_unserved_model("xai", "grok-3", reason="retired")[0] == "grok-4.3"
        ApprovedAvailabilityClock.calendar_day = APPROVED_TEST_DAY
        used, notice = vendor_call.resolve_unserved_model("xai", "grok-3", reason="retired")
        assert used == "grok-4.7" and notice["model_used"] == used
        assert records["grok-3"]["successor"]["basis"] in notice["basis"]
    ApprovedAvailabilityClock.calendar_day = APPROVED_TEST_DAY


def test_plan_route_resolution_does_not_borrow_the_api_successor():
    with patch.object(vendor_call, "served_check", side_effect=AssertionError("no vendor lookup")):
        used, notice = vendor_call.resolve_unserved_model(
            "openai", APPROVED_PLAN_MODEL, reason="not_served_on_lane", target_lane=APPROVED_TEST_LANE)
        assert used == APPROVED_PLAN_TARGET, notice
        assert model_catalog.model_record(APPROVED_PLAN_MODEL)["successor"]["id"] != used
        for identifier in ("gemini-flash-latest", "gemini-flash-lite-latest", "gemini-pro-latest"):
            assert not model_catalog.catalog_seed_document()["models"][identifier].get("successor")
        for route in ("gemini", "kimi-coding"):
            for record in model_catalog.catalog_seed_document()["models"].values():
                fact = record["availability"]
                if fact.get("route") != f"plan:{route}" or not record.get("successor"):
                    continue
                requested = record["id"].split("/", 1)[1]
                used, notice = vendor_call.resolve_unserved_model(
                    record["provider"], requested, reason="not_served_on_lane", target_lane=route)
                assert used == record["successor"]["id"] and notice, requested


def test_python_cli_and_mcp_dispatch_once_with_the_approved_notice():
    from spendguard.interface import cli, mcp_server

    lane = ApprovedCatalogLane()
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")))
        stack.enter_context(patch.object(vendor_call, "served_check", return_value="served"))
        stack.enter_context(patch.object(reference_data_accessors, "resolve_lane_listing_model_ids", return_value=[APPROVED_TEST_TARGET, APPROVED_PLAN_TARGET]))
        stack.enter_context(patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[APPROVED_TEST_TARGET, APPROVED_PLAN_TARGET]))
        stack.enter_context(patch.object(reference_data_accessors, "resolve_lane_unserved_ids", return_value=[APPROVED_TEST_MODEL, APPROVED_PLAN_MODEL]))
        stack.enter_context(patch.object(adapters, "_executor", return_value=APPROVED_TEST_LANE))
        stack.enter_context(patch.object(adapters, "_lane_for", return_value=(APPROVED_TEST_LANE, lane)))
        stack.enter_context(patch.object(adapters, "_lane_too_big", return_value=False))
        stack.enter_context(patch.object(adapters, "_lane_model_cooling", return_value=False))
        for requested, target in ((APPROVED_TEST_MODEL, APPROVED_TEST_TARGET), (APPROVED_PLAN_MODEL, APPROVED_PLAN_TARGET)):
            arguments = {"model": f"openai:{requested}", "prompt": APPROVED_TEST_PROMPT,
                         "intent": "approved-offline-successor", "no_metered_fallback": True}
            for surface in ("python", "cli", "mcp"):
                lane.models.clear()
                vendor_call._warned_successor_pairs.clear()
                with warnings.catch_warnings(record=True) as notices, contextlib.redirect_stdout(io.StringIO()) as output:
                    warnings.simplefilter("always")
                    if surface == "python":
                        payload = adapters.call(**arguments)
                    elif surface == "cli":
                        status = cli.main(["compare", "--models", arguments["model"], "--prompt", APPROVED_TEST_PROMPT])
                        assert status in (None, 0), status
                        payload = None
                    else:
                        response = mcp_server.handle({"jsonrpc": "2.0", "id": surface, "method": "tools/call",
                            "params": {"name": "capability_compare_adapters_call", "arguments": arguments}})
                        assert "error" not in response, response
                        payload = json.loads(response["result"]["content"][0]["text"])
                        if "result" in payload:
                            payload = payload["result"]
                assert lane.models == [target], (surface, requested, lane.models, output.getvalue(), payload)
                replacement_warnings = [str(w.message) for w in notices if "was replaced by" in str(w.message)]
                assert len(replacement_warnings) == 1, (surface, replacement_warnings)
                assert requested in replacement_warnings[0] and target in replacement_warnings[0]
                if payload is not None:
                    assert payload.get("error") is None, payload
                    notice = payload["substitution_notice"]
                    assert notice["model_used"] == target and notice["price_per_mtok"]


def test_embedding_and_batch_dispatch_share_the_answer_and_notice():
    sent = []

    def create_embedding_response(model, input, **kwargs):
        sent.append(model)
        return SimpleNamespace(data=[SimpleNamespace(index=i, embedding=[float(i)]) for i in range(len(input))])

    client = SimpleNamespace(embeddings=SimpleNamespace(create=create_embedding_response))
    with patch.object(embeddings, "_oai_compat_client", return_value=client), \
         patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")):
        vendor_call._warned_successor_pairs.clear()
        with warnings.catch_warnings(record=True) as notices:
            warnings.simplefilter("always")
            result = adapters.embed([APPROVED_TEST_PROMPT], f"openai:{APPROVED_EMBED_MODEL}")
        assert result["error"] is None and sent == [APPROVED_EMBED_TARGET], result
        assert result["substitution_notice"]["model_used"] == APPROVED_EMBED_TARGET
        assert len([w for w in notices if "was replaced by" in str(w.message)]) == 1
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "embedding-requests.jsonl"
        from test_successor_request_doors import SuccessorDoorTransport, successor_door_offline
        with successor_door_offline(SuccessorDoorTransport()):
            vendor_call._warned_successor_pairs.clear()
            with warnings.catch_warnings(record=True) as notices:
                warnings.simplefilter("always")
                result = adapters.embed_batch([APPROVED_TEST_PROMPT], f"openai:{APPROVED_EMBED_MODEL}",
                                              jsonl_path=path, submit=False)
            assert result["error"] is None and result["substitution_notice"], result
            assert json.loads(path.read_text())["body"]["model"] == APPROVED_EMBED_TARGET
            assert len([w for w in notices if "was replaced by" in str(w.message)]) == 1
    with successor_door_offline(SuccessorDoorTransport()):
        vendor_call._warned_successor_pairs.clear()
        with warnings.catch_warnings(record=True) as notices:
            warnings.simplefilter("always")
            result = submit.submit_chat_tasks([APPROVED_TEST_PROMPT], APPROVED_TEST_MODEL, submit=False,
                                              reasoning=None, intent=APPROVED_TEST_PROMPT)
        assert result["substitution_notice"]["model_used"] == APPROVED_TEST_TARGET
        assert json.loads(Path(result["jsonl"]).read_text())["body"]["model"] == APPROVED_TEST_TARGET
        assert len([w for w in notices if "was replaced by" in str(w.message)]) == 1


if __name__ == "__main__":
    gate.install(register_interpreter=False)
    failures = []
    for case in (test_approved_answers_cover_known_names_and_reject_new_gaps,
                 test_approved_targets_are_offered_same_vendor_kind_and_acyclic,
                 test_shutdown_dates_keep_the_asked_model_until_the_calendar_boundary,
                 test_grok_conditional_second_step_is_one_lookup_and_notice,
                 test_plan_route_resolution_does_not_borrow_the_api_successor,
                 test_python_cli_and_mcp_dispatch_once_with_the_approved_notice,
                 test_embedding_and_batch_dispatch_share_the_answer_and_notice):
        try:
            case()
        except Exception as error:
            import traceback
            traceback.print_exc()
            failures.append((case.__name__, type(error).__name__, str(error)))
    assert not failures, failures
