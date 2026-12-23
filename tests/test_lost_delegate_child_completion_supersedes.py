"""A codex child that completes its turn after its owner died supersedes the inferred `lost`.

The detached worker (the journal owner) can die while the codex child it launched keeps running. The child
then writes its own completion evidence into the journal directory: the `--json` event stream ends in
`turn.completed`, and `--output-last-message` writes the final message to result.txt. Recovery must treat
that pair as captured completion; anything less — a truncated stream, a failed turn, an empty final message,
or a provider whose stream format is not codex's — must leave the inferred `lost` standing.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

CHILD_COMPLETION_HOME = align_test_startup_home("sg-lost-child-completion-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from spendguard.manage.token_operations import delegate_jobs, execution_journal  # noqa: E402

CHILD_COMPLETION_PROVIDER = "codex"
CHILD_COMPLETION_OWNER_CODE = "import sys; sys.stdin.read()"
CHILD_COMPLETION_OWNER_WAIT_S = 10
CHILD_COMPLETION_THREAD = "child-completion-thread"
CHILD_COMPLETION_FINAL_MESSAGE = "child completed after its owner died\n"
CHILD_COMPLETION_INPUT_TOKENS = 1234
CHILD_COMPLETION_OUTPUT_TOKENS = 56
CHILD_COMPLETION_CHANGED_FILES = ["recovered.txt"]
CHILD_COMPLETION_STARTED_EVENTS = (
    {"type": "thread.started", "thread_id": CHILD_COMPLETION_THREAD},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"id": "item_0", "type": "agent_message",
                                        "text": CHILD_COMPLETION_FINAL_MESSAGE}},
)
CHILD_COMPLETION_COMPLETED_EVENT = {
    "type": "turn.completed",
    "usage": {"input_tokens": CHILD_COMPLETION_INPUT_TOKENS, "output_tokens": CHILD_COMPLETION_OUTPUT_TOKENS}}
CHILD_COMPLETION_FAILED_EVENT = {"type": "turn.failed", "error": {"message": "child turn failed"}}


def child_completion_lost_job(provider, events, final_message, *, live_owner=False):
    """A job whose owner was inferred lost, with the given child artifacts already on disk."""
    if live_owner:
        job_id = delegate_jobs.create_delegate_job(
            kind="agentic", task_fingerprint=__name__, cwd=os.getcwd(), provider=provider,
            intent=None, dirty_before=set(), owner_pid=os.getpid())
    else:
        with subprocess.Popen([sys.executable, "-c", CHILD_COMPLETION_OWNER_CODE],
                              stdin=subprocess.PIPE) as owner:
            try:
                job_id = delegate_jobs.create_delegate_job(
                    kind="agentic", task_fingerprint=__name__, cwd=os.getcwd(), provider=provider,
                    intent=None, dirty_before=set(), owner_pid=owner.pid)
            finally:
                owner.kill()
                owner.wait(timeout=CHILD_COMPLETION_OWNER_WAIT_S)
    execution_id = delegate_jobs._delegate_job_row(job_id)["execution_id"]
    paths = execution_journal.durable_execution_payload_paths(execution_id)
    paths["stdout"].write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    paths["result"].write_text(final_message, encoding="utf-8")
    execution_journal.terminalize_durable_execution(execution_id, "lost")
    return job_id, execution_id


def child_completion_end_events(execution_id):
    directory = execution_journal.durable_execution_payload_paths(execution_id)["result"].parent
    lines = (directory / execution_journal.EXECUTION_EVENTS_FILENAME).read_text().splitlines()
    return [json.loads(line) for line in lines if json.loads(line).get("phase") == "end"]


def test_completed_codex_child_supersedes_inferred_loss():
    job_id, execution_id = child_completion_lost_job(
        CHILD_COMPLETION_PROVIDER, (*CHILD_COMPLETION_STARTED_EVENTS, CHILD_COMPLETION_COMPLETED_EVENT),
        CHILD_COMPLETION_FINAL_MESSAGE)
    with patch.object(delegate_jobs, "recover_delegate_worktree_capture_serialized",
                      return_value={"changed_files": CHILD_COMPLETION_CHANGED_FILES}):
        delegate_jobs.recover_delegate_job_execution(job_id)
        # A second recovery must find nothing left to do and must not flap the terminal.
        delegate_jobs.recover_delegate_job_execution(job_id)
    row = delegate_jobs._delegate_job_row(job_id)
    assert row["state"] == delegate_jobs.DELEGATE_JOB_DONE_STATE, dict(row)
    assert row["terminal_reason"] == delegate_jobs.DELEGATE_JOB_CHILD_COMPLETION_REASON, dict(row)
    result = delegate_jobs.read_delegate_job_result(job_id)
    assert result["execution"]["text"] == CHILD_COMPLETION_FINAL_MESSAGE, result
    assert result["status"] == "executed", result
    assert result["changed_files"] == CHILD_COMPLETION_CHANGED_FILES, result
    assert result["execution"]["thread"] == CHILD_COMPLETION_THREAD, result
    assert result["execution"]["in_tok"] == CHILD_COMPLETION_INPUT_TOKENS, result
    assert result["execution"]["out_tok"] == CHILD_COMPLETION_OUTPUT_TOKENS, result
    # The owner books the receipt; a recovered completion must say it was not booked, never invent one.
    assert result["receipt"]["status"] == "unavailable", result
    assert result["receipt"]["reason"] == delegate_jobs.DELEGATE_JOB_CHILD_COMPLETION_RECEIPT_NOTE, result
    record = execution_journal.recover_durable_execution(execution_id)
    assert record["state"] == "success", record
    assert record["terminal_authority"] == execution_journal.EXECUTION_CAPTURED_AUTHORITY, record
    assert record["exit_code"] is None, record
    ends = child_completion_end_events(execution_id)
    assert [end["state"] for end in ends] == ["success"], ends


def test_incomplete_child_evidence_leaves_loss_standing():
    cases = {
        "stream truncated before turn.completed": (
            CHILD_COMPLETION_PROVIDER, CHILD_COMPLETION_STARTED_EVENTS, CHILD_COMPLETION_FINAL_MESSAGE),
        "turn failed after completing an earlier turn": (
            CHILD_COMPLETION_PROVIDER,
            (*CHILD_COMPLETION_STARTED_EVENTS, CHILD_COMPLETION_COMPLETED_EVENT, CHILD_COMPLETION_FAILED_EVENT),
            CHILD_COMPLETION_FINAL_MESSAGE),
        "empty final message": (
            CHILD_COMPLETION_PROVIDER,
            (*CHILD_COMPLETION_STARTED_EVENTS, CHILD_COMPLETION_COMPLETED_EVENT), ""),
        "provider stream is not codex's": (
            None, (*CHILD_COMPLETION_STARTED_EVENTS, CHILD_COMPLETION_COMPLETED_EVENT),
            CHILD_COMPLETION_FINAL_MESSAGE),
    }
    for case, (provider, events, final_message) in cases.items():
        job_id, execution_id = child_completion_lost_job(provider, events, final_message)
        delegate_jobs.recover_delegate_job_execution(job_id)
        row = delegate_jobs._delegate_job_row(job_id)
        assert row["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE, (case, dict(row))
        record = execution_journal.recover_durable_execution(execution_id)
        assert record["state"] == "lost", (case, record)
        assert record["terminal_authority"] == execution_journal.EXECUTION_INFERENTIAL_AUTHORITY, (case, record)


WARM_COMPLETION_THREAD = "warm-thread"
WARM_UNENCODABLE_THREAD_ID = "root\ud800"
WARM_OTHER_THREAD = "other-thread"
WARM_COMPLETION_TURN = "warm-turn"
WARM_LATER_TURN = "later-turn"
WARM_OTHER_TURN = "other-turn"
WARM_COMPLETION_MESSAGE = "synthetic final reply"
WARM_OTHER_MESSAGE = "another synthetic final reply"
WARM_COMPLETION_INPUT_TOKENS = 17
WARM_COMPLETION_OUTPUT_TOKENS = 8
WARM_OTHER_INPUT_TOKENS = 91
WARM_OTHER_OUTPUT_TOKENS = 37
WARM_THREAD_STARTED_EVENT = "thread/started"
WARM_TURN_STARTED_EVENT = "turn/started"
WARM_TURN_COMPLETED_EVENT = "turn/completed"
WARM_ITEM_COMPLETED_EVENT = "item/completed"
WARM_USAGE_EVENT = "thread/tokenUsage/updated"
WARM_RATE_LIMITS_EVENT = "account/rateLimits/updated"
WARM_WARNING_EVENT = "warning"
WARM_COMPLETED_STATUS = "completed"
WARM_INTERRUPTED_STATUS = "interrupted"
WARM_MESSAGE_TYPE = "agentMessage"
WARM_FINAL_ANSWER_PHASE = "final_answer"


def warm_completion_event(method, turn_id=WARM_COMPLETION_TURN,
                          thread_id=WARM_COMPLETION_THREAD, **params):
    return {"method": method, "params": {"threadId": thread_id,
                                          "turnId": turn_id, **params}}


def warm_completion_stream(status=WARM_COMPLETED_STATUS,
                           include_message=True, include_completion=True):
    events = [warm_thread_started_event(), warm_completion_event(WARM_TURN_STARTED_EVENT,
                                    turn={"id": WARM_COMPLETION_TURN}),
              {"method": WARM_RATE_LIMITS_EVENT, "params": {}},
              {"method": WARM_WARNING_EVENT, "params": {"threadId": None}}]
    if include_message:
        events.append(warm_completion_event(WARM_ITEM_COMPLETED_EVENT,
                                            item={"type": WARM_MESSAGE_TYPE,
                                                  "phase": WARM_FINAL_ANSWER_PHASE,
                                                  "text": WARM_COMPLETION_MESSAGE}))
    if include_completion:
        events.append(warm_completion_event(WARM_TURN_COMPLETED_EVENT,
                                            turn={"id": WARM_COMPLETION_TURN, "status": status}))
    return events


def warm_thread_started_event(thread_id=WARM_COMPLETION_THREAD, parent_thread_id=None):
    return {"method": WARM_THREAD_STARTED_EVENT,
            "params": {"thread": {"id": thread_id, "parentThreadId": parent_thread_id}}}


def warm_subagent_stream(include_completion=True):
    events = [warm_thread_started_event(WARM_OTHER_THREAD, WARM_COMPLETION_THREAD),
              warm_completion_event(WARM_TURN_STARTED_EVENT, WARM_OTHER_TURN, WARM_OTHER_THREAD,
                                    turn={"id": WARM_OTHER_TURN}),
              warm_completion_event(WARM_ITEM_COMPLETED_EVENT, WARM_OTHER_TURN, WARM_OTHER_THREAD,
                                    item={"type": WARM_MESSAGE_TYPE, "phase": WARM_FINAL_ANSWER_PHASE,
                                          "text": WARM_OTHER_MESSAGE}),
              warm_completion_event(WARM_USAGE_EVENT, WARM_OTHER_TURN, WARM_OTHER_THREAD,
                                    tokenUsage={"total": {"inputTokens": WARM_OTHER_INPUT_TOKENS,
                                                          "outputTokens": WARM_OTHER_OUTPUT_TOKENS}})]
    if include_completion:
        events.append(warm_completion_event(WARM_TURN_COMPLETED_EVENT, WARM_OTHER_TURN, WARM_OTHER_THREAD,
                                            turn={"id": WARM_OTHER_TURN, "status": WARM_COMPLETED_STATUS}))
    return events


def warm_completion_lost_job(events, suffix="", *, live_owner=False):
    job_id, execution_id = child_completion_lost_job(
        CHILD_COMPLETION_PROVIDER, events, "", live_owner=live_owner)
    paths = execution_journal.durable_execution_payload_paths(execution_id)
    if suffix:
        with paths["stdout"].open("a", encoding="utf-8") as stream:
            stream.write(suffix)
    return job_id, execution_id


def test_completed_warm_child_promotes_with_its_message_and_usage():
    usage_event = warm_completion_event(
        WARM_USAGE_EVENT, tokenUsage={"total": {"inputTokens": WARM_COMPLETION_INPUT_TOKENS,
                                                "outputTokens": WARM_COMPLETION_OUTPUT_TOKENS}})
    for message, usage, expected_tokens in (
            (WARM_COMPLETION_MESSAGE, [usage_event],
             (WARM_COMPLETION_INPUT_TOKENS, WARM_COMPLETION_OUTPUT_TOKENS)),
            (WARM_OTHER_MESSAGE, [], (None, None))):
        events = warm_completion_stream()
        next(event for event in events if event["method"] == WARM_ITEM_COMPLETED_EVENT)["params"]["item"]["text"] = message
        job_id, execution_id = warm_completion_lost_job(events + usage)
        delegate_jobs.recover_delegate_job_execution(job_id)
        result = delegate_jobs.read_delegate_job_result(job_id)
        assert result["state"] == delegate_jobs.DELEGATE_JOB_DONE_STATE, result
        assert result["execution"]["text"] == message, result
        assert result["execution"]["thread"] == WARM_COMPLETION_THREAD, result
        assert (result["execution"]["in_tok"], result["execution"]["out_tok"]) == expected_tokens, result
        before = dict(delegate_jobs._delegate_job_row(job_id))
        delegate_jobs.recover_delegate_job_execution(job_id)
        assert dict(delegate_jobs._delegate_job_row(job_id)) == before
        assert delegate_jobs.read_delegate_job_result(job_id) == result


def test_incomplete_warm_child_evidence_stays_lost():
    started_later = warm_completion_event(WARM_TURN_STARTED_EVENT,
                                          turn_id=WARM_LATER_TURN, turn={"id": WARM_LATER_TURN})
    without_completion = [event for event in warm_completion_stream()
                          if event["method"] != WARM_TURN_COMPLETED_EVENT]
    mismatched_completion = without_completion + [warm_completion_event(
        WARM_TURN_COMPLETED_EVENT, turn_id=WARM_OTHER_TURN,
        turn={"id": WARM_OTHER_TURN, "status": WARM_COMPLETED_STATUS})]
    mismatched_thread = without_completion + [warm_completion_event(
        WARM_TURN_COMPLETED_EVENT, thread_id=WARM_OTHER_THREAD,
        turn={"id": WARM_COMPLETION_TURN, "status": WARM_COMPLETED_STATUS})]
    cases = {
        "interrupted": warm_completion_stream(status=WARM_INTERRUPTED_STATUS),
        "no completion": warm_completion_stream(include_completion=False),
        "later turn incomplete": warm_completion_stream() + [started_later],
        "conflicting later turn ids": warm_completion_stream() + [warm_completion_event(
            WARM_TURN_STARTED_EVENT, turn_id=WARM_OTHER_TURN, turn={"id": WARM_LATER_TURN})],
        "mismatched turn": mismatched_completion,
        "mismatched thread": mismatched_thread,
        "no message": warm_completion_stream(include_message=False),
    }
    for case, events in cases.items():
        job_id, execution_id = warm_completion_lost_job(events)
        delegate_jobs.recover_delegate_job_execution(job_id)
        assert delegate_jobs._delegate_job_row(job_id)["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE, case
        assert execution_journal.recover_durable_execution(execution_id)["state"] == "lost", case


def test_warm_completed_turn_survives_torn_tail_but_not_terminated_bad_line():
    job_id, _ = warm_completion_lost_job(warm_completion_stream(), suffix="{invalid")
    delegate_jobs.recover_delegate_job_execution(job_id)
    assert delegate_jobs.read_delegate_job_result(job_id)["execution"]["text"] == WARM_COMPLETION_MESSAGE
    bad_job_id, _ = warm_completion_lost_job(warm_completion_stream(), suffix="{invalid\n")
    delegate_jobs.recover_delegate_job_execution(bad_job_id)
    assert delegate_jobs._delegate_job_row(bad_job_id)["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE


def test_warm_final_message_preserves_unicode_line_separators():
    for separator in ("\u2028", "\u2029", "\u0085"):
        commentary = WARM_COMPLETION_MESSAGE
        final_message = f"final{separator}answer"
        events = warm_completion_stream()
        next(event for event in events if event["method"] == WARM_ITEM_COMPLETED_EVENT)["params"]["item"]["text"] = commentary
        events.insert(next(index for index, event in enumerate(events)
                           if event["method"] == WARM_TURN_COMPLETED_EVENT), warm_completion_event(
            WARM_ITEM_COMPLETED_EVENT,
            item={"type": WARM_MESSAGE_TYPE, "phase": WARM_FINAL_ANSWER_PHASE,
                  "text": final_message}))
        job_id, _ = warm_completion_lost_job(events)
        paths = execution_journal.durable_execution_payload_paths(
            delegate_jobs._delegate_job_row(job_id)["execution_id"])
        paths["stdout"].write_text(
            "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events), encoding="utf-8")
        delegate_jobs.recover_delegate_job_execution(job_id)
        result = delegate_jobs.read_delegate_job_result(job_id)
        assert result["state"] == delegate_jobs.DELEGATE_JOB_DONE_STATE, (separator, result)
        assert result["execution"]["text"] == commentary + final_message, (separator, result)


def test_warm_bad_terminated_line_before_completion_stays_lost():
    events = warm_completion_stream()
    job_id, execution_id = warm_completion_lost_job(
        [event for event in events if event["method"] != WARM_TURN_COMPLETED_EVENT], suffix="{invalid\n")
    paths = execution_journal.durable_execution_payload_paths(execution_id)
    with paths["stdout"].open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(next(event for event in events
                                     if event["method"] == WARM_TURN_COMPLETED_EVENT)) + "\n")
    delegate_jobs.recover_delegate_job_execution(job_id)
    assert delegate_jobs.read_delegate_job(job_id)["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE


def test_warm_odd_thread_id_and_surrogate_message_stay_lost():
    for thread_id in ([], {}):
        events = warm_completion_stream()
        next(event for event in events if event["method"] == WARM_THREAD_STARTED_EVENT)["params"]["thread"]["id"] = thread_id
        job_id, _ = warm_completion_lost_job(events)
        delegate_jobs.recover_delegate_job_execution(job_id)
        assert delegate_jobs.read_delegate_job(job_id)["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE

    events = warm_completion_stream()
    next(event for event in events if event["method"] == WARM_ITEM_COMPLETED_EVENT)["params"]["item"]["text"] = "bad\ud83d"
    job_id, execution_id = warm_completion_lost_job(events)
    paths = execution_journal.durable_execution_payload_paths(execution_id)
    paths["stdout"].write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    delegate_jobs.recover_delegate_job_execution(job_id)
    assert delegate_jobs.read_delegate_job(job_id)["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE


def test_warm_surrogate_root_thread_id_stays_lost_without_journal_success():
    events = warm_completion_stream()
    for event in events:
        params = event["params"]
        if "threadId" in params:
            params["threadId"] = WARM_UNENCODABLE_THREAD_ID
        thread = params.get("thread")
        if isinstance(thread, dict):
            thread["id"] = WARM_UNENCODABLE_THREAD_ID
    job_id, execution_id = warm_completion_lost_job(events)

    delegate_jobs.recover_delegate_job_execution(job_id)

    assert delegate_jobs._delegate_job_row(job_id)["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE
    assert execution_journal.recover_durable_execution(execution_id)["state"] == "lost"
    assert all(event["state"] != "success" for event in child_completion_end_events(execution_id))


def test_warm_turn_started_without_string_thread_id_stays_lost():
    events = warm_completion_stream()
    next(event for event in events if event["method"] == WARM_TURN_STARTED_EVENT)["params"]["threadId"] = None
    job_id, _ = warm_completion_lost_job(events)
    delegate_jobs.recover_delegate_job_execution(job_id)
    assert delegate_jobs.read_delegate_job(job_id)["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE


def test_unfinished_warm_stdout_torn_mid_character_stays_lost():
    job_id, execution_id = warm_completion_lost_job(warm_completion_stream(include_completion=False))
    paths = execution_journal.durable_execution_payload_paths(execution_id)
    with paths["stdout"].open("ab") as stream:
        stream.write(b'{"x":"\xe2')
    delegate_jobs.recover_delegate_job_execution(job_id)
    assert delegate_jobs.read_delegate_job(job_id)["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE


def test_warm_completed_turn_survives_missing_shared_stderr_archive(tmp_path):
    job_id, execution_id = warm_completion_lost_job(warm_completion_stream())
    missing = tmp_path / "pruned-stderr.txt"
    execution_journal.reference_durable_execution_stderr(execution_id, missing)
    delegate_jobs.recover_delegate_job_execution(job_id)
    assert delegate_jobs.read_delegate_job_result(job_id)["execution"]["text"] == WARM_COMPLETION_MESSAGE
    recovered = execution_journal.recover_durable_execution(execution_id)
    assert recovered["shared_daemon_stderr_errors"] == [
        {"path": str(missing.resolve()), "exception": "FileNotFoundError"}]


def test_warm_promotion_resumes_after_journal_write():
    job_id, execution_id = warm_completion_lost_job(warm_completion_stream())
    with patch.object(delegate_jobs, "finish_delegate_job", side_effect=RuntimeError("interrupted projection")):
        try:
            delegate_jobs.recover_delegate_job_execution(job_id)
        except RuntimeError:
            pass
        else:
            raise AssertionError("projection interruption was not surfaced")
    assert execution_journal.recover_durable_execution(execution_id)["state"] == "success"
    assert delegate_jobs._delegate_job_row(job_id)["state"] == delegate_jobs.DELEGATE_JOB_RUNNING_STATE
    with patch.object(execution_journal, "_durable_execution_owner_alive", return_value=False):
        delegate_jobs.recover_delegate_job_execution(job_id)
    assert delegate_jobs.read_delegate_job_result(job_id)["execution"]["text"] == WARM_COMPLETION_MESSAGE


def test_unfinished_root_is_not_promoted_by_completed_subagent():
    events = warm_completion_stream(include_completion=False) + warm_subagent_stream()
    job_id, execution_id = warm_completion_lost_job(events)
    delegate_jobs.recover_delegate_job_execution(job_id)
    assert delegate_jobs._delegate_job_row(job_id)["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE
    assert delegate_jobs.read_delegate_job_result(job_id).get("text") != WARM_OTHER_MESSAGE
    assert execution_journal.recover_durable_execution(execution_id)["state"] == "lost"


def test_completed_root_survives_later_open_subagent_turn():
    job_id, _ = warm_completion_lost_job(warm_completion_stream() + warm_subagent_stream(False))
    delegate_jobs.recover_delegate_job_execution(job_id)
    result = delegate_jobs.read_delegate_job_result(job_id)
    assert result["state"] == delegate_jobs.DELEGATE_JOB_DONE_STATE, result
    assert result["execution"]["text"] == WARM_COMPLETION_MESSAGE, result


def test_interleaved_subagent_messages_and_usage_do_not_enter_root_result():
    root = warm_completion_stream()
    root_usage = warm_completion_event(
        WARM_USAGE_EVENT, tokenUsage={"total": {"inputTokens": WARM_COMPLETION_INPUT_TOKENS,
                                                "outputTokens": WARM_COMPLETION_OUTPUT_TOKENS}})
    subagent = warm_subagent_stream()
    root_start = [event for event in root if event["method"] in (WARM_THREAD_STARTED_EVENT,
                                                                   WARM_TURN_STARTED_EVENT)]
    root_middle = [event for event in root if event["method"] not in (
        WARM_THREAD_STARTED_EVENT, WARM_TURN_STARTED_EVENT, WARM_TURN_COMPLETED_EVENT)]
    root_completion = next(event for event in root if event["method"] == WARM_TURN_COMPLETED_EVENT)
    events = root_start + subagent[:3] + root_middle + subagent[3:] + [root_usage, root_completion]
    job_id, _ = warm_completion_lost_job(events)
    delegate_jobs.recover_delegate_job_execution(job_id)
    result = delegate_jobs.read_delegate_job_result(job_id)
    assert result["state"] == delegate_jobs.DELEGATE_JOB_DONE_STATE, result
    assert result["execution"]["text"] == WARM_COMPLETION_MESSAGE, result
    assert (result["execution"]["in_tok"], result["execution"]["out_tok"]) == (
        WARM_COMPLETION_INPUT_TOKENS, WARM_COMPLETION_OUTPUT_TOKENS), result


def test_interrupted_root_is_not_promoted_by_completed_subagent():
    events = warm_completion_stream(status=WARM_INTERRUPTED_STATUS) + warm_subagent_stream()
    job_id, _ = warm_completion_lost_job(events)
    delegate_jobs.recover_delegate_job_execution(job_id)
    assert delegate_jobs._delegate_job_row(job_id)["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE


def test_root_requires_parentless_thread_start_proof():
    root = warm_completion_stream()
    without_start = [event for event in root if event["method"] != WARM_THREAD_STARTED_EVENT]
    for events in (without_start, [warm_thread_started_event(parent_thread_id=WARM_OTHER_THREAD)] + without_start):
        job_id, _ = warm_completion_lost_job(events)
        delegate_jobs.recover_delegate_job_execution(job_id)
        assert delegate_jobs._delegate_job_row(job_id)["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE


def test_live_running_owner_is_not_promoted_by_captured_subagent_completion():
    events = warm_completion_stream(include_completion=False) + warm_subagent_stream()
    job_id = delegate_jobs.create_delegate_job(
        kind="agentic", task_fingerprint=__name__, cwd=os.getcwd(), provider=CHILD_COMPLETION_PROVIDER,
        intent=None, dirty_before=set())
    execution_id = delegate_jobs._delegate_job_row(job_id)["execution_id"]
    paths = execution_journal.durable_execution_payload_paths(execution_id)
    paths["stdout"].write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    execution_journal.adopt_durable_execution_owner(execution_id, os.getpid())
    before = dict(delegate_jobs._delegate_job_row(job_id))
    delegate_jobs.recover_delegate_job_execution(job_id)
    assert dict(delegate_jobs._delegate_job_row(job_id)) == before
    assert execution_journal.recover_durable_execution(execution_id)["state"] == "running"

    promoted_job_id, promoted_execution_id = warm_completion_lost_job(
        warm_completion_stream(), live_owner=True)
    execution_journal.terminalize_durable_execution(
        promoted_execution_id, "success", expected_state="lost", result=WARM_COMPLETION_MESSAGE,
        terminal_reason=delegate_jobs.DELEGATE_JOB_CHILD_COMPLETION_REASON)
    delegate_jobs.recover_delegate_job_execution(promoted_job_id)
    assert delegate_jobs._delegate_job_row(promoted_job_id)["state"] == delegate_jobs.DELEGATE_JOB_RUNNING_STATE


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    sys.exit(run_pytest_style(globals()))
