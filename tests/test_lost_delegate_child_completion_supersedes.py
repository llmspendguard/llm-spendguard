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
import sys
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

CHILD_COMPLETION_HOME = align_test_startup_home("sg-lost-child-completion-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from spendguard.manage.token_operations import delegate_jobs, execution_journal  # noqa: E402

CHILD_COMPLETION_PROVIDER = "codex"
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


def child_completion_lost_job(provider, events, final_message):
    """A job whose owner was inferred lost, with the given child artifacts already on disk."""
    job_id = delegate_jobs.create_delegate_job(
        kind="agentic", task_fingerprint=__name__, cwd=os.getcwd(), provider=provider,
        intent=None, dirty_before=set())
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
    assert result["text"] == CHILD_COMPLETION_FINAL_MESSAGE, result
    assert result["status"] == "executed", result
    assert result["changed_files"] == CHILD_COMPLETION_CHANGED_FILES, result
    assert result["execution"]["thread"] == CHILD_COMPLETION_THREAD, result
    assert result["execution"]["in_tok"] == CHILD_COMPLETION_INPUT_TOKENS, result
    assert result["execution"]["out_tok"] == CHILD_COMPLETION_OUTPUT_TOKENS, result
    # The owner books the receipt; a recovered completion must say it was not booked, never invent one.
    assert result["receipt"] is None, result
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


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    sys.exit(run_pytest_style(globals()))
