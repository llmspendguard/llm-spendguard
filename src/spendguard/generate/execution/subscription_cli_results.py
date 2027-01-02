"""Provider CLI response contracts, independent of workspace and process ownership."""

from spendguard.platform import iter_jsonl_records
from spendguard.store.reference_data import AgentTurn
import json
import time

# Provenance of a lane result's input-token figure (`in_tok_basis`): the vendor's own reported usage, or
# spendguard's estimate for a lane whose program returns no usage.
IN_TOK_VENDOR_REPORTED = "reported"
IN_TOK_SPENDGUARD_ESTIMATE = "estimated"

# Whether the vendor consumed the whole prompt (`prompt_consumption`). "Cannot tell" is its own value, never clean.
CONSUMPTION_VERIFIED_WHOLE = "verified_whole"
CONSUMPTION_NOT_CONSUMED_WHOLE = "not_consumed_whole"
CONSUMPTION_NOT_VERIFIABLE = "not_verifiable"
CONSUMPTION_VERDICTS = (CONSUMPTION_VERIFIED_WHOLE, CONSUMPTION_NOT_CONSUMED_WHOLE, CONSUMPTION_NOT_VERIFIABLE)

GROK_RESULT_TYPE = "result"
GROK_COMPLETED_SUBTYPE = "success"
GROK_COMPLETED_STOP_REASON = "end_turn"
CODEX_COMPLETED_TURN_EVENT = "turn.completed"
CODEX_FAILED_TURN_EVENTS = ("turn.failed", "error")
CODEX_WARM_COMPLETED_TURN_STATUS = "completed"
ANTIGRAVITY_COMPLETED_STATUS = "SUCCESS"
KIMI_META_ROLE = "meta"
KIMI_ASSISTANT_ROLE = "assistant"
KIMI_RUN_ENDED_META_TYPE = "session.resume_hint"
ZCODE_RESULT_TYPE = "result"
ZCODE_TURN_COMPLETED_TYPE = "turn.completed"
ZCODE_PERMISSION_RESOLVED_TYPE = "permission.resolved"
ZCODE_PERMISSION_DENIED_DECISION = "deny"
ZCODE_COMPLETED_RESULT_TYPE = "success"


def vendor_input_token_basis(reported_tokens):
    """"reported" for a positive vendor count. An absent or all-zero usage block counted nothing, so it is None."""
    return IN_TOK_VENDOR_REPORTED if reported_tokens else None


def processed_input_tokens(usage):
    """All input an Anthropic-shape `usage` block says was processed: fresh, cache-write and cache-read tokens.

    `input_tokens` alone leaves out whatever the vendor served from its cache, so a repeated prompt would look
    as if it had not been consumed. None when the block carries no input figure at all.
    """
    parts = [usage.get(key) for key in
             ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")]
    return sum(int(part or 0) for part in parts) if any(part is not None for part in parts) else None


def prompt_consumption_verdict(reported_tokens, basis, counted_tokens, tolerance):
    """Compare the vendor's own input count with spendguard's count of the sent text, less `tolerance`.

    The vendor's scaffold only raises its count, so a count below that minimum proves part of the prompt never
    reached the model. Without a vendor count, or a tokenizer to size the text (`counted_tokens` None), nothing
    is proved either way.
    """
    if basis != IN_TOK_VENDOR_REPORTED or not reported_tokens or counted_tokens is None:
        return CONSUMPTION_NOT_VERIFIABLE
    if reported_tokens >= counted_tokens * (1 - tolerance):
        return CONSUMPTION_VERIFIED_WHOLE
    return CONSUMPTION_NOT_CONSUMED_WHOLE


def decode_lane_completed_output(completed):
    """Decode captured bytes reversibly without universal newline translation."""
    for field in ("stdout", "stderr"):
        value = getattr(completed, field)
        if isinstance(value, bytes):
            setattr(completed, field, value.decode("utf-8", errors="surrogateescape"))
    return completed


def lane_timeout_failure_result(error, message):
    """Keep all output captured before a subprocess deadline expired."""
    evidence = {}
    for field in ("stdout", "stderr"):
        value = getattr(error, field, None)
        evidence[field] = value.decode("utf-8", errors="surrogateescape") if isinstance(value, bytes) else value
    return {"error": message, "timed_out": True, **evidence}


def antigravity_completed_response(completed, started_at, decode_result, decode_usage, error_result, *, agentic=False):
    """Decode the completed CLI transport without changing its provider error/usage contract."""
    evidence = {"stderr": completed.stderr, "stdout": completed.stdout, "exit_status": completed.returncode}
    if completed.returncode != 0:
        return {**error_result(completed.stderr or completed.stdout or "agy exited non-zero"),
                **evidence}
    obj = decode_result(completed.stdout)
    if obj is None:
        return {"error": "agy produced no parseable json result", **evidence}
    if obj.get("status") != ANTIGRAVITY_COMPLETED_STATUS:
        return {**error_result(obj.get("error") or f"agy status={obj.get('status')!r}"), **evidence}
    text = (obj.get("response") or "").strip()
    if not text and not agentic:
        return {"error": "agy produced no response text", **evidence}
    in_tok, out_tok = decode_usage(obj)
    return {"text": text, "in_tok": in_tok, "out_tok": out_tok, "in_tok_basis": vendor_input_token_basis(in_tok),
            "latency": time.monotonic() - started_at, "error": None,
            **(evidence if agentic else {})}


def kimi_warm_prompt_result(full, model, reasoning, timeout, durable_dispatch_id, run_warm, append_evidence,
                            task_deadlines=None, failure_callback=None):
    """Try ACP once; preserve durable evidence, hard refusals, and cold fallback semantics."""
    _t0 = time.monotonic()
    try:
        _r = run_warm(full, model=model, reasoning=reasoning, timeout=timeout)
    except Exception as _e:                            # deliberate refusals must never fall through to another call
        from spendguard.manage.admission import SpendGateRefused
        if isinstance(_e, SpendGateRefused):
            raise
        if durable_dispatch_id:
            raise
        _r = {"error": f"kimi daemon raised: {_e}"}
    if durable_dispatch_id:
        append_evidence(
            durable_dispatch_id, stdout=json.dumps(_r) + "\n")
    if _r.get("text") and not _r.get("error"):
        _txt = _r["text"]
        return {"text": _txt, "in_tok": len(full) // 4, "out_tok": len(_txt) // 4,   # est: the ACP stream has no usage
                "in_tok_basis": IN_TOK_SPENDGUARD_ESTIMATE,
                "latency": round(time.monotonic() - _t0, 2), "error": None}
    if task_deadlines is not None and task_deadlines.task_admitted_at is not None:
        return {**_r, "error": _r.get("error") or "kimi acp failed after admission"}
    if _r.get("tool_error"):
        # A HARD refusal/cancel. A cold `kimi -p` would refuse the same way, so return the error NOW and let the
        # adapter fall back to the metered API + back off the lane. NEVER surface the refusal text as `text`. (A
        # merely TRANSIENT daemon problem — would-not-start / dead pipe / timeout — has no tool_error, so it still
        # falls through to one cold `kimi -p` below.)
        return {**_r, "error": (_r.get("error") or "kimi acp refused the request")}
    if failure_callback is not None:
        failure_callback({**_r, "error": _r.get("error") or "kimi acp failed before admission"})
    return None


def kimi_assistant_response_text(stdout):
    """The final assistant answer from `kimi -p --output-format stream-json`: JSONL where the answer rides
    {"role":"assistant","content":…} and meta/tool events ride role='meta'. Keep the LAST non-empty assistant
    content (the final message, like codex's --output-last-message); content is a string or a list of text blocks.
    Mechanical extraction of a fixed event shape; '' when no assistant message is present."""
    text = ""
    for ln in iter_jsonl_records(stdout or ""):
        s = ln.strip()
        if not s.startswith("{"):
            continue
        try:
            d = json.loads(s)
        except Exception:
            continue
        if d.get("role") != "assistant":
            continue
        c = d.get("content")
        if isinstance(c, list):
            c = "".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") in (None, "text"))
        if isinstance(c, str) and c.strip():
            text = c                                          # keep the latest non-empty assistant message (final answer)
    return text


def agent_turn_result(result, status, detail=None):
    """Attach the shared turn-completion fact; a turn the vendor stopped or refused is also an executor error."""
    refused = status in AgentTurn.REFUSED
    return {**result, "error": detail if refused else result.get("error"),
            AgentTurn.COMPLETION_FIELD: status,
            AgentTurn.DETAIL_FIELD: detail}


def _decoded_json_object_or_empty(payload):
    try:
        decoded = json.loads(payload)
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def grok_agentic_turn(stdout, stderr):
    """Read Grok's ``--output-format json`` result object as (answer, status, detail).

    ``subtype`` stays ``success`` for a refused or token-limited turn, so only ``end_turn`` is a completed one.
    Output that is not that object is returned whole as the answer, with its completion not reported.
    """
    document = _decoded_json_object_or_empty(stdout)
    if document.get("type") != GROK_RESULT_TYPE:
        return (stdout or "").strip(), AgentTurn.NOT_REPORTED, stderr or None
    answer = document.get("result")
    answer = answer.strip() if isinstance(answer, str) else ""
    is_error, subtype, stop_reason = (document.get(field) for field in ("is_error", "subtype", "stopReason"))
    if is_error is False and subtype == GROK_COMPLETED_SUBTYPE and stop_reason == GROK_COMPLETED_STOP_REASON:
        return answer, AgentTurn.COMPLETED, None
    if is_error is not True and (is_error is None or subtype is None or stop_reason is None):
        return answer, AgentTurn.NOT_REPORTED, stderr or None
    detail = (f"grok ended the turn without completing it: subtype={subtype!r}, stopReason={stop_reason!r}, "
              f"error={document.get('error')!r}, stderr={stderr!r}")
    return answer, AgentTurn.CANCELLED, detail


def codex_agentic_turn(last_lifecycle_event, stderr):
    """Read the last turn lifecycle event of ``codex exec --json``, or None, as (status, detail)."""
    event = last_lifecycle_event or {}
    if event.get("type") == CODEX_COMPLETED_TURN_EVENT:
        return AgentTurn.COMPLETED, None
    if event.get("type") in CODEX_FAILED_TURN_EVENTS:
        return (AgentTurn.CANCELLED,
                f"codex ended the turn without completing it: {json.dumps(event, ensure_ascii=False)}, stderr={stderr!r}")
    return AgentTurn.NOT_REPORTED, stderr or None


def codex_warm_turn_completion(turn_status):
    """The daemon returns an answer only with the app-server's own turn status; anything else is not reported."""
    return (AgentTurn.COMPLETED if turn_status == CODEX_WARM_COMPLETED_TURN_STATUS
            else AgentTurn.NOT_REPORTED)


def antigravity_agentic_turn(document):
    """Read the vendor's terminal status, preserving denied actions as detail.

    A denied tool can precede a successful turn; it does not override SUCCESS.
    The job validator separately requires closing text or worktree changes.
    """
    detail = (f"agy denied agent actions: {json.dumps(document['denied_actions'], ensure_ascii=False)}"
              if document.get("denied_actions") else None)
    if document.get("status") == ANTIGRAVITY_COMPLETED_STATUS:
        return AgentTurn.COMPLETED, detail
    return (AgentTurn.PERMISSION_DENIED if detail else AgentTurn.NOT_REPORTED), detail


def kimi_agentic_turn(stdout):
    """Read kimi's stream as (status, detail).

    Kimi writes its session record only after the turn result is ``completed``; every other result exits non-zero.
    A stream whose last assistant message is not followed by that record does not report completion.
    """
    status = AgentTurn.NOT_REPORTED
    for line in iter_jsonl_records(stdout or ""):
        record = _decoded_json_object_or_empty(line)
        if record.get("role") == KIMI_ASSISTANT_ROLE:
            status = AgentTurn.NOT_REPORTED
        elif record.get("role") == KIMI_META_ROLE and record.get("type") == KIMI_RUN_ENDED_META_TYPE:
            status = AgentTurn.COMPLETED
    return status, None


def _zcode_agentic_turn_completion(turn_events, stderr):
    """Keep tool denials as evidence without overturning the main turn's completion."""
    denials = [event["payload"].get("reason") for event in turn_events
               if event.get("type") == ZCODE_PERMISSION_RESOLVED_TYPE
               and event["payload"].get("decision") == ZCODE_PERMISSION_DENIED_DECISION]
    detail = (f"zcode denied {len(denials)} agent tool calls: " + "; ".join(sorted({str(reason) for reason in denials}))
              if denials else None)
    outcomes = [event["payload"].get("resultType") for event in turn_events
                if event.get("type") == ZCODE_TURN_COMPLETED_TYPE]
    if not outcomes or outcomes[-1] is None:
        return (AgentTurn.PERMISSION_DENIED if denials else AgentTurn.NOT_REPORTED), detail or stderr or None
    if outcomes[-1] == ZCODE_COMPLETED_RESULT_TYPE:
        return AgentTurn.COMPLETED, detail
    return (AgentTurn.CANCELLED,
            f"zcode ended the turn without completing it: resultType={outcomes[-1]!r}, stderr={stderr!r}")


def _zcode_main_loop_model(turn_events):
    """The model of the last main agent loop request; only those requests carry ``iteration``."""
    references = [event["payload"].get("modelRef") for event in turn_events if "iteration" in event["payload"]]
    references = [reference for reference in references if isinstance(reference, dict)]
    return references[-1].get("modelId") if references else None


def zcode_agentic_turn(stdout, stderr):
    """Read zcode's ``stream-json`` events as (result document, status, detail, model that ran).

    Subagents share the stream, so completion and model come only from the turn the final result names. Permission
    denials count wherever they were raised.
    """
    events = [_decoded_json_object_or_empty(line) for line in iter_jsonl_records(stdout or "")]
    document = next((event for event in reversed(events) if event.get("type") == ZCODE_RESULT_TYPE), {})
    events = [event for event in events if isinstance(event.get("payload"), dict)]
    turn_id = document.get("turnId")
    own_events = [event for event in events if event.get("type") == ZCODE_PERMISSION_RESOLVED_TYPE
                  or (turn_id and event.get("turnId") == turn_id)]
    status, detail = _zcode_agentic_turn_completion(own_events, stderr)
    return document, status, detail, _zcode_main_loop_model(own_events)
