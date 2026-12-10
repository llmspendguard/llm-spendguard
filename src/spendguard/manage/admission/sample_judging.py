"""Whole-sample evaluation prompts, chunking, and admission status helpers."""
import json
from collections.abc import Mapping

_EVAL_DECIDABLE_SCHEMA = {"type": "object", "additionalProperties": False,
                          "properties": {"decidable": {"type": "boolean"}}, "required": ["decidable"]}
_EVAL_CHUNK_SCHEMA = {"type": "object", "additionalProperties": False,
                      "properties": {"items": {"type": "array", "items": {
                          "type": "object", "additionalProperties": False,
                          "properties": {"key": {"type": "integer"},
                                         "result": {"type": "string", "enum": ["pass", "fail", "not applicable per item"]},
                                         "finding": {"type": "string"}},
                          "required": ["key", "result", "finding"]}},
                                     "chunk_verdict": {"type": "string"}},
                      "required": ["items", "chunk_verdict"]}
_EVAL_COMBINE_SCHEMA = {"type": "object", "additionalProperties": False,
                        "properties": {"decidable": {"type": "boolean"}, "pass": {"type": "boolean"},
                                       "score": {"type": "number"}, "rationale": {"type": "string"}},
                        "required": ["decidable", "pass", "score", "rationale"]}


def _eval_sample_prompt(bar, body):
    return ("STATED BAR (a passing sample must meet this):\n" + bar +
            "\n\nSAMPLE OUTPUTS from the small test run:\n" + body +
            "\n\nWhen an item carries an input and an output, judge the output against that input. "
            "Does the SAMPLE meet the BAR? Return {pass, score 0..1, rationale}.")



def _eval_chunk_prompt(bar, items):
    return ("STATED BAR:\n" + bar + "\nJudge every item whole. Return its key, a result of pass, fail, or "
            "not applicable per item, and a short finding preserving what the bar needs. "
            "When an item carries an input and an output, judge the output against that input. "
            "Also return a chunk_verdict.\nITEMS:\n" + json.dumps(items, ensure_ascii=False))


def _eval_combine_prompt(bar, results, verdicts):
    return ("STATED BAR:\n" + bar + "\nITEM RESULTS:\n" + json.dumps(results, ensure_ascii=False) + "\nCHUNK VERDICTS:\n" +
            json.dumps(verdicts, ensure_ascii=False) +
            "\nDecide whether these results preserve everything needed to decide the bar over the entire sample. "
            "Return decidable, and if decidable the whole-sample pass, score and rationale.")



def _eval_render_item(item):
    if isinstance(item, Mapping):
        item = dict(item)
    return json.dumps(item, ensure_ascii=False, sort_keys=True) if isinstance(item, (dict, list)) else str(item)


def _eval_chunk_plan(judge, bar, sample, prompt_fits):
    chunks, current = [], []
    for key, item in enumerate(sample):
        entry = {"key": key, "item": _eval_render_item(item)}
        candidate = current + [entry]
        if not prompt_fits(judge, _eval_chunk_prompt(bar, candidate), _EVAL_CHUNK_SCHEMA):
            if not current:
                return None
            chunks.append(current)
            current = [entry]
            if not prompt_fits(judge, _eval_chunk_prompt(bar, current), _EVAL_CHUNK_SCHEMA):
                return None
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks



def _eval_chunk_row_valid(row):
    return (isinstance(row, dict) and set(row) == {"key", "result", "finding"}
            and type(row["key"]) is int and row["result"] in ("pass", "fail", "not applicable per item")
            and isinstance(row["finding"], str))


def _eval_chunk_rows(obj, chunk):
    if not obj or not isinstance(obj.get("chunk_verdict"), str):
        return None
    rows = obj.get("items")
    if not isinstance(rows, list) or not all(_eval_chunk_row_valid(row) for row in rows):
        return None
    if sorted(row["key"] for row in rows) != [entry["key"] for entry in chunk]:
        return None
    return rows


def _eval_combine_valid(obj):
    return (isinstance(obj, dict) and isinstance(obj.get("decidable"), bool)
            and isinstance(obj.get("pass"), bool) and type(obj.get("score")) in (int, float)
            and isinstance(obj.get("rationale"), str))


def _eval_combine_results(judge, bar, results, verdicts, prompt_fits, judge_eval_part, parse_eval_object):
    if not results:
        return None, "no per-item results to combine"
    prompt = _eval_combine_prompt(bar, results, verdicts)
    if not prompt_fits(judge, prompt, _EVAL_COMBINE_SCHEMA):
        return None, "item results exceed one combining call"
    obj = parse_eval_object(judge_eval_part(prompt, _EVAL_COMBINE_SCHEMA))
    if not _eval_combine_valid(obj):
        return None, "unparseable combining reply"
    if not obj["decidable"]:
        return None, "bar not decidable from per-item results; sample exceeds one judge call"
    return {"pass": obj["pass"], "score": obj["score"], "rationale": obj["rationale"]}, None


def _eval_decidability_prompt(bar):
    return ("STATED BAR:\n" + bar + "\nCan this bar be decided by judging each item independently "
                 "and aggregating per-item pass/fail and short findings? Bars requiring relationships, ordering, "
                 "duplicates, consistency across items, or information those results cannot carry are not decidable. "
                 "Return decidable.")


def _plan_sample_judge_requests(judge, bar, sample, prompt_fits, eval_schema):
    """Plan retry-free judging; the combining prompt depends on earlier replies.

    Returns method, requests (kind, prompt, schema, and chunk where applicable),
    and failure. A combining descriptor has prompt=None until results exist.
    """
    sample, body = _prepare_eval_sample(sample)
    whole_prompt = _eval_sample_prompt(bar, body)
    if prompt_fits(judge, whole_prompt, eval_schema):
        return {"method": "whole", "requests": [{"kind": "whole", "prompt": whole_prompt,
                                                    "schema": eval_schema}], "failure": None}
    plan = {"method": "chunked", "requests": [], "failure": None}
    if isinstance(sample, str):
        return {**plan, "failure": "pre-joined sample exceeds one judge call"}
    chunks = _eval_chunk_plan(judge, bar, sample, prompt_fits)
    if chunks is None:
        return {**plan, "failure": "single item exceeds one judge call"}
    preflight = _eval_decidability_prompt(bar)
    if not prompt_fits(judge, preflight, _EVAL_DECIDABLE_SCHEMA):
        return {**plan, "failure": "bar not decidable from per-item results; sample exceeds one judge call"}
    plan["requests"].append({"kind": "decidability", "prompt": preflight, "schema": _EVAL_DECIDABLE_SCHEMA})
    plan["requests"].extend({"kind": "chunk", "prompt": _eval_chunk_prompt(bar, chunk),
                             "schema": _EVAL_CHUNK_SCHEMA, "chunk": chunk} for chunk in chunks)
    plan["requests"].append({"kind": "combining", "prompt": None, "schema": _EVAL_COMBINE_SCHEMA})
    return plan


def _judge_eval_chunks(judge, bar, plan, prompt_fits, judge_eval_part, parse_eval_object):
    preflight = plan["requests"][0]
    eligibility = parse_eval_object(judge_eval_part(preflight["prompt"], preflight["schema"]))
    if not eligibility or eligibility.get("decidable") is not True:
        return None, "bar not decidable from per-item results; sample exceeds one judge call"
    results, verdicts = [], []
    for request in plan["requests"][1:-1]:
        obj = parse_eval_object(judge_eval_part(request["prompt"], request["schema"]))
        rows = _eval_chunk_rows(obj, request["chunk"])
        if rows is None:
            return None, "unparseable chunk reply"
        results.extend(rows)
        verdicts.append({"chunk_verdict": obj["chunk_verdict"]})
    return _eval_combine_results(judge, bar, results, verdicts, prompt_fits, judge_eval_part, parse_eval_object)


def _gate_status_failure_reason(fresh, est_ok, test_ok, verified, c_match, d_match, need_eval, eval_fresh, eval_verdict, eval_bar):
    checks = ((not fresh and not est_ok, "estimate stale/missing"),
              (not test_ok, "test stale/missing"),
              (not verified, "the sample output did NOT match the declared contract"),
              (not c_match, "the output contract CHANGED since the test"),
              (not d_match, "the test ran on DIFFERENT data"),
              (need_eval and not eval_fresh, "no eval yet — a STATED bar + an agentic verdict on the sample is required"),
              (need_eval and not eval_verdict, "the eval FAILED its stated bar (a failing eval keeps scale blocked until a passing one exists)"),
              (need_eval and not eval_bar, "the eval has no STATED bar"))
    if fresh:
        return ""
    return next((reason for failed, reason in checks if failed), "")


def _eval_whole_reply(result, parse_object, verdict_from_result):
    obj = parse_object(result)
    if (not obj or type(obj.get("pass")) is not bool or
        type(obj.get("score")) not in (int, float) or not isinstance(obj.get("rationale"), str)):
        return None, "unparseable whole reply"
    return verdict_from_result(result), None


def _prepare_eval_sample(sample):
    """Materialize once so prompt sizing cannot consume an iterator before judging.

    Pre-joined text remains text; structured items retain their JSON rendering in
    both whole and chunked paths. Empty input cannot support a positive verdict.
    """
    sample = sample if isinstance(sample, str) else list(sample)
    if not sample:
        raise ValueError("empty sample")
    body = sample if isinstance(sample, str) else "\n---\n".join(_eval_render_item(x) for x in sample)
    return sample, body


def _run_whole_sample_eval(sig, bar, sample, judge, no_metered_fallback, META, prompt_fits, eval_schema, eval_system,
                           verdict_from_result, parse_object, call, calls_context, record, refusal_type, output_cap,
                           approved_ceiling_mode=False):
    calls = 0
    method = None
    failure = None
    refusal = None
    v = None
    try:
        plan = _plan_sample_judge_requests(judge, bar, sample, prompt_fits, eval_schema)
        method = plan["method"]
        with calls_context(intent=f"{META}:eval"):
            def judge_eval_part(part_prompt, schema):
                nonlocal calls
                calls += 1
                metered_options = {"metered_only": True} if approved_ceiling_mode else {}
                result = call(judge, part_prompt, system=eval_system, schema=schema,
                    max_tokens=output_cap, no_metered_fallback=no_metered_fallback,
                    no_substitution=no_metered_fallback or approved_ceiling_mode, **metered_options)
                if isinstance(result, dict) and result.get("error"):
                    raise RuntimeError(result["error"])
                return result

            if plan["failure"]:
                failure = plan["failure"]
            elif method == "whole":
                request = plan["requests"][0]
                result = judge_eval_part(request["prompt"], request["schema"])
                v, failure = _eval_whole_reply(result, parse_object, verdict_from_result)
            else:
                v, failure = _judge_eval_chunks(judge, bar, plan, prompt_fits, judge_eval_part, parse_object)
    except Exception as exc:
        failure = f"judge call error: {exc}"
        if isinstance(exc, refusal_type):
            refusal = exc
    if failure:
        v = {"pass": False, "score": 0.0, "rationale": failure}
    record(sig, bar, v["pass"], score=v.get("score"), note=v.get("rationale"), model=judge,
                method=method, calls=calls, failure=failure)
    v.update({"method": method, "calls": calls, "model": judge, "failure": failure})
    if refusal is not None:
        raise refusal
    return v


def assign_legacy_gate_test_identities(connection):
    """Identify existing tests without retroactively binding their older eval verdicts."""
    import uuid
    rows = connection.execute("SELECT sig FROM gate_ledger WHERE tested_at IS NOT NULL AND test_identity IS NULL")
    for (signature,) in rows.fetchall():
        connection.execute("UPDATE gate_ledger SET test_identity=? WHERE sig=? AND test_identity IS NULL",
                           (uuid.uuid4().hex, signature))


def resolve_gate_ledger_status(sig, contract, data_sig, config, ensure_schema, lock, fresh_timestamp, require_eval,
                               contract_hash):
    """{estimated, tested, verified, fresh, contract, …} for this sig — freshness-aware.

    Pass the CURRENT `contract` / `data_sig` and freshness additionally requires that they MATCH what was
    tested. A test proves something about a shape and a data distribution; carrying it over to a different
    shape or a different corpus is the "tested v1, ran v2" hole the sig already closes for the prompt."""
    with config.ledger_op("bulkgate", ensure_schema) as db, lock:
        r = db.execute("SELECT model,estimated_at,est_usd,est_count,tested_at,test_n,verified,"
                          "contract,contract_hash,data_sig,test_parsed,test_salvaged,test_failed,test_failure,"
                          "eval_at,eval_bar,eval_verdict,eval_score,eval_note,eval_model,eval_method,eval_calls,eval_failure,"
                          "test_identity,eval_test_identity,eval_approved_billed_usd,eval_planned_strict_usd,"
                          "eval_scope_settled_usd,eval_scope_outstanding_usd,eval_scope_admitted,eval_scope_refused "
                          "FROM gate_ledger WHERE sig=?", (sig,)).fetchone()
    if not r:
        return {"sig": sig, "estimated": False, "tested": False, "verified": False, "eval_ok": False,
                "eval_required": require_eval(), "fresh": False,
                "contract": "", "contract_match": False, "data_match": False,
                "eval_approved_billed_usd": None, "eval_planned_strict_usd": None,
                "eval_scope_settled_usd": None, "eval_scope_outstanding_usd": None,
                "eval_scope_admitted": None, "eval_scope_refused": None,
                "reason": "never estimated or tested"}
    return _derive_gate_ledger_status(sig, r, contract, data_sig, fresh_timestamp, require_eval, contract_hash)


def _derive_gate_ledger_status(sig, r, contract, data_sig, fresh_timestamp, require_eval, contract_hash):
    est_ok, test_ok = fresh_timestamp(r[1]), fresh_timestamp(r[4])
    c_match, d_match = _match_gate_test_contract(r, contract, data_sig, contract_hash)
    # EVAL: a fresh, PASSING verdict against a STATED bar. Folded into `fresh` only when require_eval() is on, so a
    # repo still on the estimate+test gate is unaffected; eval_ok is reported either way so the caller can see it.
    eval_fresh, eval_bar, eval_verdict, eval_ok, reason, fresh, need_eval = _assess_gate_eval_binding(
        r, est_ok, test_ok, c_match, d_match, fresh_timestamp, require_eval)
    return _format_gate_ledger_status(sig, r, est_ok, test_ok, fresh, c_match, d_match, eval_ok, need_eval,
                                      eval_bar, eval_verdict, eval_fresh, reason)


def _format_gate_ledger_status(sig, r, est_ok, test_ok, fresh, c_match, d_match, eval_ok, need_eval,
                               eval_bar, eval_verdict, eval_fresh, reason):
    return {"sig": sig, "model": r[0], "estimated": est_ok, "est_usd": r[2], "est_count": r[3],
            "tested": test_ok, "test_n": r[5], "verified": bool(r[6]), "fresh": fresh,
            "contract": r[7] or "", "contract_match": c_match, "data_match": d_match, "data_sig": r[9] or "",
            "parsed": r[10] or 0, "salvaged": r[11] or 0, "failed": r[12] or 0, "failure": r[13] or "",
            "eval_ok": eval_ok, "eval_required": need_eval, "eval_bar": eval_bar, "eval_verdict": eval_verdict,
            "eval_score": r[17], "eval_note": r[18] or "", "eval_model": r[19], "eval_fresh": eval_fresh,
            "eval_method": r[20], "eval_calls": r[21], "eval_failure": r[22] or "",
            "eval_approved_billed_usd": r[25], "eval_planned_strict_usd": r[26],
            "eval_scope_settled_usd": r[27], "eval_scope_outstanding_usd": r[28],
            "eval_scope_admitted": r[29], "eval_scope_refused": r[30], "reason": reason}


def _match_gate_test_contract(r, contract, data_sig, contract_hash):
    want_c = contract_hash(contract) if contract is not None else None
    c_match = True if want_c is None else (want_c == (r[8] or ""))
    d_match = True if not data_sig else (str(data_sig) == (r[9] or ""))
    return c_match, d_match


def _assess_gate_eval_binding(r, est_ok, test_ok, c_match, d_match, fresh_timestamp, require_eval):
    eval_fresh, eval_bar, eval_verdict, eval_bound, eval_ok = _gate_eval_record_validity(r, fresh_timestamp)
    need_eval = require_eval()
    fresh = est_ok and test_ok and bool(r[6]) and c_match and d_match and (eval_ok or not need_eval)
    reason = _gate_eval_binding_reason(r, fresh, est_ok, test_ok, c_match, d_match, need_eval,
                                       eval_fresh, eval_verdict, eval_bar, eval_bound)
    return eval_fresh, eval_bar, eval_verdict, eval_ok, reason, fresh, need_eval


def _gate_eval_record_validity(r, fresh_timestamp):
    eval_fresh, eval_bar, eval_verdict = fresh_timestamp(r[14]), (r[15] or ""), bool(r[16])
    eval_bound = bool(r[23]) and r[23] == r[24]
    eval_ok = eval_fresh and eval_verdict and bool(eval_bar) and bool(r[20]) and eval_bound
    return eval_fresh, eval_bar, eval_verdict, eval_bound, eval_ok


def _gate_eval_binding_reason(r, fresh, est_ok, test_ok, c_match, d_match, need_eval,
                              eval_fresh, eval_verdict, eval_bar, eval_bound):
    reason = _gate_status_failure_reason(fresh, est_ok, test_ok, r[6], c_match, d_match, need_eval,
                                         eval_fresh, eval_verdict, eval_bar)
    if not fresh and need_eval and eval_fresh and eval_verdict and (not r[20] or not eval_bound):
        reason = "eval method or test binding missing/mismatched — re-run the eval for the current test"
    return reason
