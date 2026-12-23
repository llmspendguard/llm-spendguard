"""Replay complete captured sessions against the residency size and cost contract.

Proofs that reported size equals what the model received are added with the change that reads size from the session log.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-residency-real-replay-")

from contextlib import ExitStack, redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import os
import re
import socket
import subprocess
import sys
import uuid

import tiktoken

from spendguard.generate.spend_capture import claudecode
from spendguard.store.configuration import config
from spendguard.platform import setup
from spendguard.store.configuration import config_store
from spendguard.generate.execution import adapters, execution_accessors
from spendguard.manage.admission import admission_accessors, plan_admission, residency_gate

FIXTURE = Path(__file__).parent / "fixtures" / "residency_hook_real_sessions_claude_code.jsonl"
# Keep the encoding in memory before replay replaces the network doors.
ENCODING = tiktoken.get_encoding("o200k_base")
SCALES = (1, 10, 100)
# Timing is undecided; each description can refer to an eligible result.
MESSAGE = re.compile(
    r"spendguard residency: (?P<which>this|the previous|an earlier) (?P<tool>\S+) result added "
    r"(?P<kb>\d+\.\d) KB \(about (?P<tokens>\d{1,3}(?:,\d{3})*) tokens\) to the conversation\."
    r"(?: Keeping it costs (?P<cost>about \$\d+\.\d{2}|less than \$0\.01) if the session runs "
    r"(?P<turns>\d+) more turns\.)?"
)


def _fixture_sessions():
    sessions = {}
    for raw in FIXTURE.read_text().splitlines():
        record = json.loads(raw)
        sessions.setdefault(record["session"], []).append(record)
    return sessions


def _record_lines(record):
    return (record["log_lines_before_this_hook_run"] if record["kind"] == "call"
            else record["log_lines_after_last_hook_run"])


def _matching_results(line, tool_use_id):
    if line.get("type") != "user":
        return []
    return [block for block in line.get("message", {}).get("content", [])
            if isinstance(block, dict) and block.get("type") == "tool_result"
            and block.get("tool_use_id") == tool_use_id]


def _received_text_and_types(result):
    content = result["content"]
    if isinstance(content, str):
        return content, ["string"]
    return ("".join(block.get("text", "") for block in content
                    if isinstance(block, dict) and block.get("type") == "text"),
            [block.get("type") for block in content])


def _result_for_call(records, call_index, tool_use_id):
    matches = [(index, line, result)
               for index, record in enumerate(records) for line in _record_lines(record)
               for result in _matching_results(line, tool_use_id)]
    return matches, [match for match in matches if match[0] > call_index]


def _session_model(records):
    for record in records:
        for line in _record_lines(record):
            if line.get("type") == "assistant" and line.get("message", {}).get("model"):
                return line["message"]["model"]
    raise AssertionError("session has no assistant model")


def _repeat_large_strings(value, threshold, scale):
    if isinstance(value, str):
        return value * scale if len(value.encode("utf-8")) >= threshold else value
    if isinstance(value, list):
        return [_repeat_large_strings(item, threshold, scale) for item in value]
    if isinstance(value, dict):
        return {key: _repeat_large_strings(item, threshold, scale) for key, item in value.items()}
    return value


def _scaled_session(records, scale):
    copied = deepcopy(records)
    threshold = residency_gate._residency_configured_integer("min_result_bytes")
    for index, record in enumerate(copied):
        if record["kind"] != "call":
            continue
        record["hook_input"]["tool_response"] = _repeat_large_strings(
            record["hook_input"]["tool_response"], threshold, scale)
        matches, later = _result_for_call(copied, index, record["facts"]["tool_use_id"])
        assert len(matches) == len(later) == 1, record["case"]
        _, line, result = later[0]
        result["content"] = _repeat_large_strings(result["content"], threshold, scale)
        if "toolUseResult" in line:
            line["toolUseResult"] = _repeat_large_strings(line["toolUseResult"], threshold, scale)
        received, _ = _received_text_and_types(result)
        record["facts"]["model_received_text_bytes"] = len(received.encode("utf-8"))
        record["facts"]["hook_input_bytes"] = len(json.dumps(
            record["hook_input"], ensure_ascii=False).encode("utf-8"))
    return copied


def _replay(records, model_override=...):
    """Run each hook before the client appends its own result line."""
    calls = [record for record in records if record["kind"] == "call"]
    smallest = min((record for session in _fixture_sessions().values() for record in session
                    if record["kind"] == "call"),
                   key=lambda record: record["facts"]["hook_input_bytes"])
    model = _session_model(records) if model_override is ... else model_override
    messages, doors = [], []

    def record_model(name):
        def reached(*args, **kwargs):
            doors.append(name)
            return {"recorded": True}
        return reached

    def record_external(name):
        def blocked(*args, **kwargs):
            doors.append(name)
            raise RuntimeError(name)
        return blocked

    patches = [
        patch.object(claudecode, "context_trajectory", return_value={
            "turns": residency_gate._residency_configured_integer("min_turns"),
            "current": 0, "model": model}),
        patch.object(plan_admission, "ready_meta_model",
                     side_effect=record_model("plan_admission.ready_meta_model")),
        patch.object(plan_admission, "hosting_plan_in_near_cap_band",
                     side_effect=record_model("plan_admission.hosting_plan_in_near_cap_band")),
        patch.object(admission_accessors, "resolve_require",
                     side_effect=record_model("admission_accessors.resolve_require")),
        patch.object(execution_accessors, "resolve_call",
                     side_effect=record_model("execution_accessors.resolve_call")),
        patch.object(execution_accessors, "resolve_structured_reply", return_value={
            "delegable": True, "why": "recorded"}),
        patch.object(adapters, "call", side_effect=record_model("adapters.call")),
        patch.object(adapters, "structured_reply", return_value={"delegable": True, "why": "recorded"}),
    ]
    for owner, names in ((socket.socket, ("connect", "connect_ex")),
                         (socket, ("create_connection",)),
                         (subprocess, ("Popen", "run", "call", "check_call", "check_output")),
                         (os, ("system", "popen", "posix_spawn", "posix_spawnp", "spawnl", "spawnle",
                               "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe",
                               "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp",
                               "execvpe"))):
        for name in names:
            if hasattr(owner, name):
                patches.append(patch.object(owner, name, side_effect=record_external(f"{owner.__name__}.{name}")))

    with TemporaryDirectory(prefix="sg-residency-replay-") as temporary:
        transcript = Path(temporary) / "session.jsonl"
        transcript.touch()
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            for record in records:
                with transcript.open("a") as log:
                    for line in _record_lines(record):
                        log.write(json.dumps(line, ensure_ascii=False) + "\n")
                if record["kind"] == "call":
                    payload = deepcopy(record["hook_input"])
                else:
                    payload = deepcopy(smallest["hook_input"])
                    payload["session_id"] = calls[0]["hook_input"]["session_id"]
                    payload["tool_use_id"] = str(uuid.uuid4())
                payload["transcript_path"] = str(transcript)
                stdout = StringIO()
                with patch.object(sys, "stdin", StringIO(json.dumps(payload, ensure_ascii=False))), redirect_stdout(stdout):
                    assert residency_gate.cmd(["--posttooluse-hook"]) == 0
                result = json.loads(stdout.getvalue())
                system = result.get("systemMessage")
                context = result.get("hookSpecificOutput", {}).get("additionalContext")
                if system and context:
                    assert system == context
                messages.extend(line for line in (system or context or "").splitlines() if line)
    return messages, doors


def _session_failures(check):
    failures = []
    for name, records in _fixture_sessions().items():
        try:
            check(name, records)
        except AssertionError as error:
            failures.append(f"{name}: {error}")
    assert not failures, "\n".join(failures)


def test_residency_fixture_matches_later_model_results():
    """Each call has exactly one later model result and accurate fixture facts."""
    def _validate_fixture_session(name, records):
        assert records[-1]["kind"] == "session_end", name
        for index, record in enumerate(records):
            if record["kind"] != "call":
                continue
            facts = record["facts"]
            matches, later = _result_for_call(records, index, facts["tool_use_id"])
            assert len(matches) == len(later) == 1, f"{record['case']}: result positions {[x[0] for x in matches]}"
            received, types = _received_text_and_types(later[0][2])
            assert len(received.encode("utf-8")) == facts["model_received_text_bytes"], record["case"]
            assert types == facts["model_received_block_types"], record["case"]
            assert len(json.dumps(record["hook_input"], ensure_ascii=False).encode("utf-8")) == facts["hook_input_bytes"], record["case"]
    _session_failures(_validate_fixture_session)


def test_residency_replay_never_reaches_external_doors():
    """No scaled session reaches a model, plan-state check, network, or child process."""
    def _assert_no_external_doors(name, records):
        scale_failures = []
        for scale in SCALES:
            _, doors = _replay(_scaled_session(records, scale))
            if doors:
                scale_failures.append(f"scale {scale}: expected no doors, observed {doors}")
        assert not scale_failures, "; ".join(scale_failures)
    _session_failures(_assert_no_external_doors)


def test_residency_messages_have_only_fixed_shape():
    """All emitted lines have exactly the fixed size and optional cost sentences."""
    total = 0
    def _assert_fixed_messages(name, records):
        nonlocal total
        messages, doors = _replay(records)
        total += len(messages)
        shape_failures = []
        for message in messages:
            if not MESSAGE.fullmatch(message):
                shape_failures.append(message)
        assert not shape_failures, f"expected fixed shape, observed {shape_failures}"
        assert not doors, f"expected no doors, observed {doors}"
    _session_failures(_assert_fixed_messages)
    assert total, "expected at least one message across fixture, observed none"


def test_residency_unknown_models_have_no_price():
    """Unknown and absent models never produce a cost sentence."""
    def _assert_unpriced_messages(name, records):
        for model in (records[0]["hook_input"]["session_id"], None):
            messages, doors = _replay(records, model_override=model)
            for message in messages:
                match = MESSAGE.fullmatch(message)
                assert match and match["cost"] is None, f"model {model}: expected unpriced shape, observed {message}"
            assert not doors, f"model {model}: expected no doors, observed {doors}"
    _session_failures(_assert_unpriced_messages)


def test_residency_retired_settings_remain_undeclared_and_harmless():
    """Retired file and environment settings neither change replay nor fail config listing."""
    records = next(iter(_fixture_sessions().values()))
    baseline = _replay(records)
    retired = {"judge_output_tokens": 1, "judge_rationale_max_chars": 1, "verdict_cache_max": 1}
    environment = {"SPENDGUARD_RESIDENCY_JUDGE_OUTPUT_TOKENS": "1",
                   "SPENDGUARD_RESIDENCY_JUDGE_RATIONALE_MAX_CHARS": "1",
                   "SPENDGUARD_RESIDENCY_VERDICT_CACHE_MAX": "1"}
    with TemporaryDirectory(prefix="sg-residency-retired-config-") as temporary:
        path = Path(temporary) / "config.json"
        path.write_text(json.dumps({"residency_gate": retired}))
        with patch.object(config, "CONFIG_JSON", path), patch.object(config_store, "CONFIG_JSON", path), patch.dict(os.environ, environment):
            config._cfg._cache = None
            try:
                assert _replay(records) == baseline
                output = StringIO()
                with redirect_stdout(output):
                    assert setup.cmd_config([]) == 0
                for key in retired:
                    assert f"residency_gate.{key}" in output.getvalue()
                assert str(path) in output.getvalue()
            finally:
                config._cfg._cache = None


if __name__ == "__main__":
    test_residency_fixture_matches_later_model_results()
    test_residency_replay_never_reaches_external_doors()
    test_residency_messages_have_only_fixed_shape()
    test_residency_unknown_models_have_no_price()
    test_residency_retired_settings_remain_undeclared_and_harmless()
