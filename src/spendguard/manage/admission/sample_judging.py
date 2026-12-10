"""Whole-sample evaluation prompts, chunking, and admission status helpers."""
import json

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
            "\n\nDoes the SAMPLE meet the BAR? Return {pass, score 0..1, rationale}.")



def _eval_chunk_prompt(bar, items):
    return ("STATED BAR:\n" + bar + "\nJudge every item whole. Return its key, a result of pass, fail, or "
            "not applicable per item, and a short finding preserving what the bar needs. "
            "Also return a chunk_verdict.\nITEMS:\n" + json.dumps(items, ensure_ascii=False))


def _eval_combine_prompt(bar, results):
    return ("STATED BAR:\n" + bar + "\nITEM RESULTS:\n" + json.dumps(results, ensure_ascii=False) +
            "\nDecide whether these results preserve everything needed to decide the bar over the entire sample. "
            "Return decidable, and if decidable the whole-sample pass, score and rationale.")



def _eval_chunk_plan(judge, bar, sample, prompt_fits):
    chunks, current = [], []
    for key, item in enumerate(sample):
        entry = {"key": key, "item": str(item)}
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


def _eval_combine_results(judge, bar, results, prompt_fits, judge_eval_part, parse_eval_object):
    prompt = _eval_combine_prompt(bar, results)
    if not prompt_fits(judge, prompt, _EVAL_COMBINE_SCHEMA):
        return None, "item results exceed one combining call"
    obj = parse_eval_object(judge_eval_part(prompt, _EVAL_COMBINE_SCHEMA))
    if not _eval_combine_valid(obj):
        return None, "unparseable combining reply"
    if not obj["decidable"]:
        return None, "bar not decidable from per-item results; sample exceeds one judge call"
    return {"pass": obj["pass"], "score": obj["score"], "rationale": obj["rationale"]}, None


def _judge_eval_chunks(judge, bar, sample, prompt_fits, judge_eval_part, parse_eval_object):
    chunks = _eval_chunk_plan(judge, bar, sample, prompt_fits)
    if chunks is None:
        return None, "single item exceeds one judge call"
    results = []
    for chunk in chunks:
        obj = parse_eval_object(judge_eval_part(_eval_chunk_prompt(bar, chunk), _EVAL_CHUNK_SCHEMA))
        rows = _eval_chunk_rows(obj, chunk)
        if rows is None:
            return None, "unparseable chunk reply"
        results.extend(rows)
    return _eval_combine_results(judge, bar, results, prompt_fits, judge_eval_part, parse_eval_object)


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


def _run_whole_sample_eval(sig, bar, sample, judge, no_metered_fallback, META, prompt_fits, eval_schema, eval_system,
                           verdict_from_result, parse_object, call, calls_context, record, refusal_type, output_cap):
    body = sample if isinstance(sample, str) else "\n---\n".join(str(x) for x in sample)
    prompt = _eval_sample_prompt(bar, body)
    calls = 0
    method = "whole" if prompt_fits(judge, prompt, eval_schema) else "chunked"
    failure = None
    refusal = None
    v = None
    try:
        with calls_context(intent=f"{META}:eval"):
            def judge_eval_part(part_prompt, schema):
                nonlocal calls
                calls += 1
                result = call(judge, part_prompt, system=eval_system, schema=schema,
                    max_tokens=output_cap, no_metered_fallback=no_metered_fallback,
                    no_substitution=no_metered_fallback)
                if isinstance(result, dict) and result.get("error"):
                    raise RuntimeError(result["error"])
                return result

            if method == "whole":
                result = judge_eval_part(prompt, eval_schema)
                v, failure = _eval_whole_reply(result, parse_object, verdict_from_result)
            elif isinstance(sample, str):
                failure = "pre-joined sample exceeds one judge call"
            else:
                v, failure = _judge_eval_chunks(judge, bar, sample, prompt_fits, judge_eval_part, parse_object)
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
