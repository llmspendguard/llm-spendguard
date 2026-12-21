"""Whole-sample evaluation prompts, chunking, and admission status helpers."""
import json
from collections.abc import Mapping

_EVAL_DECIDABLE_SCHEMA = {"type": "object", "additionalProperties": False,
                          "properties": {"decidable": {"type": "boolean"},
                                         "criterion": {"type": "string"},
                                         "aggregation": {"type": "string", "enum": ["all", "fraction", "none"]},
                                         "minimum_fraction": {"type": ["number", "null"]},
                                         "allows_exemptions": {"type": "boolean"}},
                          "required": ["decidable", "criterion", "aggregation", "minimum_fraction", "allows_exemptions"]}
_EVAL_EXEMPTION_RESULTS = {False: ["pass", "fail"], True: ["pass", "fail", "not applicable per item"]}
_EVAL_EXEMPTION_PROMPT = {False: "", True: "or not applicable per item, "}
_EVAL_CHUNK_SCHEMA = {"type": "object", "additionalProperties": False,
                      "properties": {"items": {"type": "array", "items": {
                          "type": "object", "additionalProperties": False,
                          "properties": {"key": {"type": "integer"},
                                         "result": {"type": "string", "enum": ["pass", "fail", "not applicable per item"]},
                                         "finding": {"type": "string"}},
                          "required": ["key", "result", "finding"]}}}, "required": ["items"]}


def _eval_shared_prompt(shared_context):
    return "\n\nSHARED INSTRUCTION:\n" + shared_context if shared_context else ""


def _eval_sample_prompt(bar, body, shared_context=""):
    return ("STATED BAR (a passing sample must meet this):\n" + bar + _eval_shared_prompt(shared_context) +
            "\n\nSAMPLE OUTPUTS from the small test run:\n" + body +
            "\n\nWhen an item carries an input and an output, judge the output against that input. "
            "Does the SAMPLE meet the BAR? Return {pass, score 0..1, rationale}.")


def _eval_chunk_prompt(criterion, items, shared_context="", allows_exemptions=True):
    return ("PER-ITEM CRITERION:\n" + json.dumps(criterion, ensure_ascii=False) + _eval_shared_prompt(shared_context) +
            "\nJudge every item whole. Return its key, pass, fail, " +
            _EVAL_EXEMPTION_PROMPT[allows_exemptions] + "and a finding. "
            "When an item carries an input and an output, judge the output against that input.\nITEMS:\n" +
            json.dumps(items, ensure_ascii=False))


def _eval_json_safe_value(value):
    if isinstance(value, Mapping):
        pairs = sorted(((str(key), _eval_json_safe_value(item)) for key, item in value.items()),
                       key=lambda pair: (pair[0], json.dumps(pair[1], ensure_ascii=False, sort_keys=True, default=str)))
        return dict(pairs) if len({key for key, _ in pairs}) == len(pairs) else pairs
    if isinstance(value, (list, tuple)):
        return [_eval_json_safe_value(item) for item in value]
    return value


def _eval_render_item(item):
    return (json.dumps(_eval_json_safe_value(item), ensure_ascii=False, sort_keys=True, default=str)
            if isinstance(item, (Mapping, list)) else str(item))


def _eval_chunk_plan(judge, criterion, sample, prompt_fits, shared_context=""):
    chunks, current = [], []
    for key, item in enumerate(sample):
        entry = {"key": key, "item": _eval_render_item(item)}
        candidate = current + [entry]
        if prompt_fits(judge, _eval_chunk_prompt(criterion, candidate, shared_context), _EVAL_CHUNK_SCHEMA):
            current = candidate
            continue
        if not current or not prompt_fits(judge, _eval_chunk_prompt(criterion, [entry], shared_context), _EVAL_CHUNK_SCHEMA):
            return None
        chunks.append(current)
        current = [entry]
    if current:
        chunks.append(current)
    return chunks


def _eval_chunk_row_valid(row, allows_exemptions):
    return (isinstance(row, dict) and set(row) == {"key", "result", "finding"}
            and type(row["key"]) is int and row["result"] in _EVAL_EXEMPTION_RESULTS[allows_exemptions]
            and isinstance(row["finding"], str))


def _eval_chunk_rows(obj, chunk, allows_exemptions):
    rows = obj.get("items") if isinstance(obj, dict) else None
    if (not isinstance(rows, list) or not all(_eval_chunk_row_valid(row, allows_exemptions) for row in rows)
            or sorted(row["key"] for row in rows) != [entry["key"] for entry in chunk]):
        return None
    return rows


def _eval_decidability_prompt(bar, shared_context=""):
    return ("STATED BAR:\n" + bar + _eval_shared_prompt(shared_context) +
            "\nDetermine whether the bar is decidable by judging each item independently. "
            "Bars requiring relationships between items, ordering, duplicates, consistency across items, "
            "or the sample as a whole are not decidable. Return decidable, the per-item criterion, and the "
            "aggregation rule stated by the bar: all applicable items pass, a stated minimum passing fraction, "
            "or none if no rule is derivable. Return minimum_fraction only for fraction. "
            "Set allows_exemptions true only if the bar itself explicitly permits exempt or not applicable items. "
            "The criterion must be no longer than the bar.")


def _build_sample_judge_requests(judge, bar, sample, prompt_fits, eval_schema, shared_context=""):
    """Plan all calls using a conservative bound on the derived per-item criterion."""
    sample, body = _prepare_eval_sample(sample)
    whole_prompt = _eval_sample_prompt(bar, body, shared_context)
    if prompt_fits(judge, whole_prompt, eval_schema):
        return {"method": "whole", "requests": [{"kind": "whole", "prompt": whole_prompt,
                                                    "schema": eval_schema}], "failure": None}
    plan = {"method": "chunked", "requests": [], "failure": None}
    if isinstance(sample, str):
        return {**plan, "failure": "pre-joined sample exceeds one judge call"}
    criterion_bound = "\x00" * len(bar)
    chunks = _eval_chunk_plan(judge, criterion_bound, sample, prompt_fits, shared_context)
    if chunks is None:
        for index, item in enumerate(sample):
            entry = {"key": index, "item": _eval_render_item(item)}
            if not prompt_fits(judge, _eval_chunk_prompt(criterion_bound, [entry], shared_context), _EVAL_CHUNK_SCHEMA):
                return {**plan, "failure": f"single item {index} exceeds one judge call (named gap)"}
        return {**plan, "failure": "single item exceeds one judge call"}
    preflight = _eval_decidability_prompt(bar, shared_context)
    if not prompt_fits(judge, preflight, _EVAL_DECIDABLE_SCHEMA):
        return {**plan, "failure": "bar preflight exceeds one judge call"}
    plan["requests"].append({"kind": "decidability", "prompt": preflight, "schema": _EVAL_DECIDABLE_SCHEMA})
    plan["requests"].extend({"kind": "chunk", "prompt": _eval_chunk_prompt(criterion_bound, chunk, shared_context),
                             "schema": _EVAL_CHUNK_SCHEMA, "chunk": chunk} for chunk in chunks)
    return plan


def _plan_sample_judge_requests(judge, bar, sample, prompt_fits, eval_schema, shared_context=""):
    try:
        return _build_sample_judge_requests(judge, bar, sample, prompt_fits, eval_schema, shared_context)
    except ValueError as exc:
        if str(exc) != "unknown_judge_input_limit":
            raise
        return {"method": None, "requests": [], "failure": (
            f"unknown_judge_input_limit: catalog context_window fact missing for {judge!r}; "
            "add a sourced context_window fact through the model catalog authoring or sync path")}


def _eval_chunk_criterion(eligibility, bar):
    """Validate the judge's independently decidable rule before evaluating any items."""
    if not eligibility or eligibility.get("decidable") is not True:
        return None, None, "bar not item-decidable"
    criterion = eligibility.get("criterion")
    if not isinstance(criterion, str) or not criterion.strip() or len(criterion) > len(bar):
        return None, None, "invalid or oversized per-item criterion"
    rule, fraction = eligibility.get("aggregation"), eligibility.get("minimum_fraction")
    if rule == "all" and fraction is None:
        return criterion, 1.0, None
    if rule == "fraction" and _eval_valid_passing_fraction(fraction):
        return criterion, fraction, None
    return None, None, "bar has no derivable aggregation rule"


def _eval_valid_passing_fraction(fraction):
    return type(fraction) in (int, float) and 0 <= fraction <= 1


def _eval_aggregate_chunk_rows(results, minimum):
    applicable = [row for row in results if row["result"] != "not applicable per item"]
    if not applicable:
        return {"exempt_count": len(results)}, "no applicable items"
    score = sum(row["result"] == "pass" for row in applicable) / len(applicable)
    rationale = "\n".join(f"Item {row['key']}: {row['finding']}" for row in applicable if row["result"] == "fail")
    return {"pass": score >= minimum, "score": score, "rationale": rationale,
            "exempt_count": len(results) - len(applicable)}, None


def _judge_eval_chunks(judge, bar, plan, prompt_fits, judge_eval_part, parse_eval_object, shared_context=""):
    preflight = plan["requests"][0]
    eligibility = parse_eval_object(judge_eval_part(preflight["prompt"], preflight["schema"]))
    criterion, minimum, failure = _eval_chunk_criterion(eligibility, bar)
    if failure:
        return None, failure
    allows_exemptions = eligibility.get("allows_exemptions")
    if type(allows_exemptions) is not bool:
        return None, "invalid exemption rule"
    results = []
    for request in plan["requests"][1:]:
        import copy
        schema = copy.deepcopy(request["schema"])
        schema["properties"]["items"]["items"]["properties"]["result"]["enum"] = _EVAL_EXEMPTION_RESULTS[allows_exemptions]
        prompt = _eval_chunk_prompt(criterion, request["chunk"], shared_context, allows_exemptions)
        if not prompt_fits(judge, prompt, schema):
            return None, "per-item criterion exceeds planned judge input"
        rows = _eval_chunk_rows(parse_eval_object(judge_eval_part(prompt, schema)), request["chunk"], allows_exemptions)
        if rows is None:
            return None, "unparseable chunk reply"
        results.extend(rows)
    return _eval_aggregate_chunk_rows(results, minimum)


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
                           approved_ceiling_mode=False, shared_context=""):
    calls = 0
    method = None
    failure = None
    refusal = None
    error_class = None
    retry_after = None
    v = None
    try:
        plan = _plan_sample_judge_requests(judge, bar, sample, prompt_fits, eval_schema, shared_context)
        method = plan["method"]
        with calls_context(intent=f"{META}:eval"):
            def judge_eval_part(part_prompt, schema):
                nonlocal calls, error_class, retry_after
                calls += 1
                metered_options = {"metered_only": True} if approved_ceiling_mode else {}
                result = call(judge, part_prompt, system=eval_system, schema=schema,
                    max_tokens=output_cap, no_metered_fallback=no_metered_fallback,
                    no_substitution=no_metered_fallback or approved_ceiling_mode, **metered_options)
                if isinstance(result, dict) and result.get("error"):
                    error_class = result.get("error_class") or result.get("error")
                    retry_after = result.get("retry_after")
                    raise RuntimeError(result["error"])
                return result

            if plan["failure"]:
                failure = plan["failure"]
            elif method == "whole":
                request = plan["requests"][0]
                result = judge_eval_part(request["prompt"], request["schema"])
                v, failure = _eval_whole_reply(result, parse_object, verdict_from_result)
            else:
                v, failure = _judge_eval_chunks(judge, bar, plan, prompt_fits, judge_eval_part, parse_object, shared_context)
    except Exception as exc:
        error_class = error_class or type(exc).__name__
        if retry_after is None:
            retry_after = getattr(exc, "retry_after", None)
        failure = f"judge call error: {error_class}: {exc}"
        if retry_after is not None:
            failure += f"; retry after retry_after: {retry_after}"
        if isinstance(exc, refusal_type):
            refusal = exc
    if failure:
        v = {**(v or {}), "pass": None, "score": None, "rationale": failure}
    v["status"] = "could-not-run" if failure else ("passed" if v["pass"] else "failed")
    if error_class is not None:
        v["error_class"] = error_class
    if retry_after is not None:
        v["retry_after"] = retry_after
    record(sig, bar, v["pass"], score=v.get("score"), note=v.get("rationale"), model=judge,
                method=method, calls=calls, failure=failure, exempt_count=v.get("exempt_count"))
    v.update({"method": method, "calls": calls, "model": judge, "failure": failure})
    if refusal is not None:
        raise refusal
    return v
