"""Antigravity (Gemini) subscription lane — run spendguard's GEMINI-model meta prompts on the Google AI plan
(Antigravity: free / Google One AI Pro / AI Ultra / Workspace AI Ultra for Business) via the Antigravity CLI
(`agy`), mirroring codex_exec (ChatGPT/Codex) and subscription_exec (Anthropic/Max).

  • `agy -p <prompt> --output-format json --disable-slash-commands` — one non-interactive print-mode run that
    emits a SINGLE json object `{status, response, usage:{input_tokens, output_tokens, ...}}`; the text contract
    is `response` and usage is read by field name (mechanical extraction, tolerant of schema drift);
  • GEMINI_API_KEY and GOOGLE_API_KEY are STRIPPED from the child env — the CLI runs on the Antigravity OAuth
    login (cached creds under ~/.gemini), so the call can never silently become a metered API charge (exactly the
    guarantee the claude-code and codex lanes give);
  • accounting stays two-axis: $0 BILLED (kind='subscription', executor 'gemini'); the plan VALUE is the usage the
    CLI reports. NOTE: `agy` is an agent CLI, so `input_tokens` includes its own system/agent scaffolding (~15k
    even for a one-word prompt) — that is plan quota, not billed $, so it never inflates real spend;
  • any failure — CLI missing, timeout, non-zero exit, status != SUCCESS, empty response, quota exhausted —
    returns {error} and the caller falls back (pool → API): the lane can degrade, the advisor cannot break.

Doctrine note: meta work runs in a neutral temporary directory. Explicit agentic delegation uses the supplied
isolated workspace and `--mode auto` for the CLI's tool loop. PRINT-mode (`-p` + --disable-slash-commands) is
headless transport, not a restriction on agent capability. As with
the claude-code and codex lanes. `agy`'s model ids carry the reasoning tier as a suffix (gemini-3.7-flash-high/
-medium/-low, gemini-3.1-pro-high/-low — see `agy models`); a requested id agy does not serve exits non-zero →
API fallback, so the lane never silently answers on a different model than the caller asked for. `agy`'s id
namespace differs from the metered Gemini API's, so to route real advisor calls here set the advisor's gemini
model to an `agy` id; a plain probe (model=None) runs on agy's default and needs no mapping.
"""

import functools
import json
import os
import pathlib
import re
import shutil
import subprocess
from ...manage.token_operations.process_group_reaper import run_owned_lane_subprocess
import tempfile
import time
from ...store.configuration.config import cli_resolver, lane_default_timeout_s

TIMEOUT_S = lane_default_timeout_s("gemini")   # a default for callers that state no timeout, never a cap
MIN_TIMEOUT_S = 30            # agy's real working latency is ~5s (no big cold-start), and its plan quota OSCILLATES
from .lane_work_directories import ANTIGRAVITY_WORK_DIRECTORY_PREFIX
ANTIGRAVITY_AGENT_EXECUTION_MODE = "auto"
#                              (it is the flaky lane) — so bound a lane ATTEMPT to ~30s: a working call answers well
#                              within it, a DOWN/hung agy fails fast and degrades to the metered Gemini API in
#                              seconds instead of the 150s global floor, and the miss then cools the lane. Unlike a
#                              codex COLD start (~75s+), agy has no long warm-up to protect, so this floor is safe.
_USAGE_TTL_S = 300            # /usage (the quota oracle) is re-read at most this often — weekly windows don't move fast
_LANE_FAMILY = "gemini"       # the model family this lane serves; the /usage bucket to consult when a probe has no model
_usage_cache = {"at": 0.0, "val": None}   # {at: last-read unix ts, val: parsed buckets or None} — see usage()
_usage_report_cache = {"at": 0.0, "report": None}
AGY_USAGE_SOURCE = "agy /usage"
AGY_USAGE_UNKNOWN_SAMPLE_COUNT = 0
AGY_USAGE_PRINT_TIMEOUT = "30s"
AGY_USAGE_PROCESS_TIMEOUT_S = 45


_bin = cli_resolver("agy", "SPENDGUARD_AGY_BIN")


def available() -> bool:
    return _bin() is not None


def _parse_agy_models(stdout):
    """The served id from each '<id>\\t<display-name>' row of `agy models` (e.g. 'gemini-3.1-pro-high\\tGemini 3.1
    Pro (High)'). The id is column 1, TAB-delimited. Pure PARSE of a fixed two-column format — the row's SHAPE
    decides, no meaning is judged. The 'Fetching available models…' banner has no TAB and is skipped, so a stray
    non-row line can never masquerade as an id."""
    ids = []
    for line in (stdout or "").splitlines():
        if "\t" not in line:                          # banner / blank line — not a model row
            continue
        tok = line.split("\t", 1)[0].strip()
        if tok:
            ids.append(tok)
    return ids


def model_ids(timeout_s=30):
    """The model ids the agy SUBSCRIPTION lane serves right now, via `agy models`. agy's ids carry a reasoning-tier
    suffix (gemini-3.1-pro-high, gemini-3.7-flash-high, …) and live in a DIFFERENT namespace from the metered
    Gemini API (L18-22) — so this is the ONLY served-set that recognises an agy id; the metered catalog
    (catalog.live_model_ids) never lists them, which is exactly why a served-check on an agy id false-negatives
    against it. Fail-soft: [] when agy is absent/errors, so a served-check simply degrades to the metered
    namespace. PURE (no memo): the CALLER caches it — catalog.pull_live_catalog records it in the catalog cache
    alongside the metered ids, so a served-check reads the cache and this subprocess runs only at pull time, not
    per check. The agy lane also serves non-gemini families (claude-*, gpt-oss-*); the caller filters to the
    family it wants."""
    if not available():
        return []
    try:
        from ... import config
        exe = _bin()
        p = subprocess.run([exe, "models"], capture_output=True, text=True, timeout=timeout_s,
                           env=config.lane_exec_env(exe))
    except Exception:
        return []
    return _parse_agy_models(p.stdout) if p.returncode == 0 else []


def _agy_json_records(text):
    """The JSON objects in a text of one record per line; log lines between them are skipped."""
    from spendguard.platform import iter_jsonl_records
    for line in iter_jsonl_records(text):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            yield record


def _result_obj(stdout):
    """The single json result object from `agy --output-format json`. Robust to any leading log lines: parse the
    whole thing, else the LAST json object line. Absent/unparseable → None (caller returns {error})."""
    raw = (stdout or "").strip()
    if not raw:
        return None
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    return next(reversed(list(_agy_json_records(raw))), None)


AGY_MORE_TEXT_NOTE = "\n\n[More of this text follows in the next message. Reply only OK.]"
AGY_LAST_TEXT_NOTE = ("\n\n[That was the last part. The messages above, joined in order without these notes, are one "
                      "request. Answer it now.]")
AGY_CUT_MARKER = re.compile(r"<truncated (\d+) bytes>\s*NOTE: The output was truncated[^<]*\Z")
AGY_TRANSCRIPT_PARTS = (".system_generated", "logs", "transcript_full.jsonl")


def split_text_at_byte_limit(text, limit_bytes):
    """Pieces of at most `limit_bytes` UTF-8 bytes, cut only between characters; joined they are the text again."""
    encoded = text.encode("utf-8", errors="surrogatepass")
    if limit_bytes < 4:                                  # the longest UTF-8 character
        raise ValueError(f"a message of {limit_bytes} bytes cannot hold every character")
    pieces, start = [], 0
    while start < len(encoded):
        end = min(start + limit_bytes, len(encoded))
        while end < len(encoded) and encoded[end] & 0xC0 == 0x80:      # inside a character
            end -= 1
        pieces.append(encoded[start:end].decode("utf-8", errors="surrogatepass"))
        start = end
    return pieces


def _agy_message_stream(text, limit_bytes):
    """(stdin lines for `--input-format stream-json`, how many messages) carrying `text` in one conversation."""
    note_bytes = max(len(AGY_MORE_TEXT_NOTE.encode()), len(AGY_LAST_TEXT_NOTE.encode()))
    pieces = split_text_at_byte_limit(text, limit_bytes - note_bytes)
    notes = [AGY_MORE_TEXT_NOTE] * (len(pieces) - 1) + [AGY_LAST_TEXT_NOTE if len(pieces) > 1 else ""]
    return "".join(json.dumps({"event": "user", "message": {"role": "user", "content": [
        {"type": "text", "text": piece + note}]}}) + "\n" for piece, note in zip(pieces, notes)), len(pieces)


def _agy_stream_result(stdout, messages):
    """The last turn's result of a streamed conversation; an unanswered or failed earlier turn fails the whole.

    agy runs one turn per message. The last result's usage is the total of the conversation: every message's text is
    counted at least once, uncached, so a total below the text's own size proves a cut.
    """
    results = [event["result"] for event in _agy_json_records(stdout or "")
               if event.get("event") == "result" and isinstance(event.get("result"), dict)]
    if not results:
        return None
    failed = next((result for result in results if result.get("status") != "SUCCESS"), None)
    if failed:
        return failed
    if len(results) < messages:
        return {**results[-1], "status": "INCOMPLETE", "error": f"agy answered {len(results)} of {messages} messages"}
    turns = results[-1].get("num_turns")
    if isinstance(turns, int) and not isinstance(turns, bool) and turns > 0:
        return {**results[-1], "vendor_turns": turns}
    return results[-1]


def _agy_cut_byte_count(conversation_id):
    """Bytes agy says it cut from this conversation's messages, from its own transcript; 0 when it has no record."""
    from spendguard.store.reference_data import lane_spec
    if not conversation_id or os.path.basename(str(conversation_id)) != conversation_id:
        return 0
    transcript = (pathlib.Path(lane_spec("gemini")["creds"][0]).parent / "brain" / conversation_id).joinpath(
        *AGY_TRANSCRIPT_PARTS)
    try:
        text = transcript.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    cut = 0
    for entry in _agy_json_records(text):
        if entry.get("type") == "USER_INPUT":
            marker = AGY_CUT_MARKER.search(str(entry.get("content") or ""))
            cut += int(marker.group(1)) if marker else 0
    return cut


def _usage_from_result(obj):
    """(input_tokens, output_tokens) from agy's `usage` object, by field name; absent → (0, 0), never invented.
    Named for its SOURCE (agy's single result object), parallel to codex_exec._usage_from_events and distinct
    from litellm_adapter._usage(response_obj) — same job family, different inputs, so different names."""
    u = obj.get("usage")
    if not isinstance(u, dict):
        return 0, 0
    def _int(k):
        v = u.get(k)
        return int(v) if isinstance(v, (int, float)) else 0
    # `total_tokens` is input + output + thinking. Take the input it implies when that is larger, so tokens the
    # vendor served from its cache are counted whether or not `input_tokens` already includes them.
    output_tokens = _int("output_tokens")
    implied_input_tokens = _int("total_tokens") - output_tokens - _int("thinking_tokens")
    return max(_int("input_tokens"), implied_input_tokens), output_tokens


def _reset_window_s(text):
    """Seconds until reset, PARSED from a rate/quota envelope's 'resets in Nh/Nm/Ns' (or 'retry after N…') token
    — a fixed-shape DURATION token, like a timestamp or a batch id. This is parsing, NOT a judgement about what
    an error means: there is deliberately no keyword classification of arbitrary error prose ('is this a quota
    error?' is a model's job, not a substring list). A provider states this window ONLY when it is rate/quota
    limiting, so the PRESENCE of a well-formed token is itself the structured signal the caller acts on, and its
    value is how long to back off. None when no such token is present — the caller then treats it as an ordinary
    lane failure, never guessing quota from wording."""
    t = str(text or "")
    # The reset/backoff WINDOW is a fixed-shape token: a temporal preposition ("in"/"after") followed by a
    # compound H/M/S duration — "in 95h39m1s", "after 30m", "in 2 hours". Keying on the TOKEN, not on a growing
    # list of quota verbs (resets / renews / retry / available / try again / …), is what keeps this a PARSE, not a
    # keyword classification of what an error MEANS (the docstring's rule). It also fixes the two real bugs: the
    # old `\d+\s*h\b` never matched the COMPOUND "95h39m1s" (the `h` is followed by a digit), and it only knew two
    # phrasings. A well-formed duration after in/after in an error envelope IS the structured signal; we sum every
    # part and take the largest window. None when no such token is present. A duration from a non-reset error
    # (e.g. a timeout "after 60s") merely cools+retries the lane briefly — transient, never a size limit — which
    # is the correct handling anyway.
    _UNIT = {"h": 3600, "m": 60, "s": 1}
    best = None
    _run = r"(?:\d+\s*(?:h(?:ou)?rs?|hrs?|h|m(?:in(?:ute)?s?)?|s(?:ec(?:ond)?s?)?)\s*)+"
    for seg in re.findall(rf"(?:\bin|\bafter)\s+({_run})", t, re.I):
        total = 0
        for num, unit in re.findall(r"(\d+)\s*([hms])", seg, re.I):
            total += int(num) * _UNIT[unit.lower()]
        if total and (best is None or total > best):
            best = total
    return best


# ── agy /usage as a QUOTA-RESET ORACLE ───────────────────────────────────────────────────────────────────────
# agy reports Gemini quota exhaustion through the print/JSON path as a bare, window-LESS ERROR (status='ERROR',
# empty response), so _reset_window_s finds nothing and the lane would be blind-retried every few minutes. But
# `agy /usage` DOES expose the exact per-bucket weekly reset. Reading it turns that window-less ERROR into the SAME
# structured retry_after_s a parseable "resets in …" carries, so the EXISTING transient path cools the lane until
# its (capped, re-tested) reset instead of guessing — no adapter change needed. $0 (subscription OAuth), cached so
# a burst of failures costs one CLI round-trip, and it FAILS SAFE (any absence/parse gap → None → ordinary handling).
def _parse_usage(text):
    """PARSE (fixed-shape) the /usage table into quota buckets: [{bucket, remaining_pct, reset_ts}]. Each line
    carries a bucket label, an integer PERCENT, and an ISO-8601 reset timestamp; the percent and the timestamp are
    known-shape tokens pulled by regex, the label is the text before them. Extraction, NOT a meaning decision — no
    wording is judged; the % and the ISO stamp ARE the structured signal (mirrors _reset_window_s's parse rule)."""
    import datetime
    out = []
    for line in (text or "").splitlines():
        m_pct = re.search(r"(\d+)\s*%", line)
        m_ts = re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?", line)
        if not (m_pct and m_ts):
            continue
        try:
            reset = datetime.datetime.fromisoformat(m_ts.group(0).replace("Z", "+00:00")).timestamp()
        except Exception:
            continue
        out.append({"bucket": line[:m_pct.start()].strip(), "remaining_pct": int(m_pct.group(1)),
                    "reset_ts": float(reset)})
    return out or None


def _fetch_usage():
    """Run `agy /usage` on the subscription OAuth (metered keys stripped) and parse it → buckets or None. The raw
    fetch behind usage(); lane_quota.cached_usage wraps it with the TTL + reset-boundary freshness bounds."""
    return _fetch_agy_usage_report()["buckets"]


def _fetch_agy_usage_report():
    """Run agy's structured /usage command and preserve the exact transport/parse gap."""
    report = {"buckets": None, "source": AGY_USAGE_SOURCE, "reason": None,
              "n": AGY_USAGE_UNKNOWN_SAMPLE_COUNT, "window": None, "uncertainty": "provider_data_unknown"}
    executable = _bin()
    if not executable:
        report["reason"] = "agy_cli_not_available"
        return report
    from ... import config
    try:
        completed = subprocess.run([executable, "-p", "/usage", "--output-format", "text", "--print-timeout",
                                    AGY_USAGE_PRINT_TIMEOUT], capture_output=True, text=True,
                                   timeout=AGY_USAGE_PROCESS_TIMEOUT_S, env=config.lane_exec_env(executable))
        if completed.returncode != 0:
            report["reason"] = "agy_usage_transport_failed"
            return report
        report["buckets"] = _parse_usage(completed.stdout)
        if not report["buckets"]:
            report["reason"] = "agy_usage_windows_missing"
            return report
        report["uncertainty"] = "provider_reported"
    except Exception as error:
        report["reason"] = f"agy_usage_read_gap:{type(error).__name__}"
    return report


def usage():
    """agy's quota report parsed into buckets [{bucket, remaining_pct, reset_ts}], or None (agy absent / call or
    parse failed → ordinary lane handling). Cached via lane_quota.cached_usage: TTL + reset-boundary invalidation
    (past a cached snapshot's soonest reset the quota has refilled, so a stale-EXHAUSTED read never masks a
    recovered lane), so a burst of lane failures costs ONE $0 CLI round-trip."""
    from ... import lane_quota
    return lane_quota.cached_usage(_usage_cache, _USAGE_TTL_S, _fetch_usage)


def agy_headroom_report():
    """Cached Gemini quota report with provider-specific UNKNOWN reasons."""
    from ... import subscription_headroom_surfaces as surfaces
    return surfaces.cached_subscription_surface_report(_usage_report_cache, _USAGE_TTL_S, _fetch_agy_usage_report)


HEADROOM_REPORT_READER = agy_headroom_report


def _quota_reset_s():
    """Seconds until this account's quota next RESETS, when a quota bucket is EXHAUSTED — else None. Decision-FREE
    by design: it does NOT classify which bucket serves which model (that would be a semantic judgement made
    mechanically); it reads the STRUCTURED quota NUMBERS agy reports and returns the SOONEST reset among buckets at
    0% remaining. The lane consults this ONLY on a real FAILURE, so 'a bucket is exhausted' is strong evidence the
    failure is quota; the 30-min re-test cap (_max_quota_cool_s) means an over-cool from an unrelated exhausted
    bucket costs at most one early re-test, never a wrong answer; and it fails SAFE (no exhausted bucket → None →
    ordinary lane handling). Ground truth from /usage, never error wording."""
    rows = usage()
    if not rows:
        return None
    # The provider reset is an absolute wall-clock instant.
    # This is compared with the provider's absolute reset time.
    now = time.time()
    resets = [float(r.get("reset_ts") or 0) - now for r in rows if int(r.get("remaining_pct", 100)) <= 0]
    resets = [s for s in resets if s > 0]
    return int(min(resets)) if resets else None


def _error_result(text):
    """An error result. When the message carries a parseable reset-window TOKEN (a rate/quota envelope), attach a
    STRUCTURED `retry_after_s` so the caller can demote the lane until it resets — without ever reading this string.
    No inline token → consult /usage (ground truth): if any account quota bucket is exhausted, cool until its reset,
    so agy's window-LESS quota ERROR still demotes the lane. Neither present → a plain error, an ordinary lane miss."""
    out = {"error": text or ""}
    ra = _reset_window_s(text) or _quota_reset_s()
    if ra:
        out["retry_after_s"] = ra
    return out



LANE_SUPPORTS_SCHEMA_OPTION = True


def run_prompt(prompt, system=None, model=None, timeout=TIMEOUT_S, reasoning=None, max_tokens=None,
               *, agentic=False, cwd=None, schema=None):
    """→ {text, in_tok, out_tok, latency, error} from one headless plan-billed Antigravity run. `system` is
    prepended to the prompt (print mode has no separate system slot). `model` IS forwarded to `agy --model` when
    given (an agy id like gemini-3.7-flash-high); an id agy does not serve exits non-zero → API fallback.
    Protocol parameters reasoning/max_tokens remain accepted but not enforced: effort rides the model suffix,
    and agy has no one-shot output cap. Agentic mode changes workspace/tool permissions, not those guarantees."""
    from ... import execution_journal
    from . import execution_accessors
    from spendguard.manage.admission import SpendGateRefused
    antigravity_exec_durable_dispatch_id = execution_journal.current_durable_execution_id()
    antigravity_exec_delegate_process_runner = (execution_journal.run_durable_delegate_subprocess
                               if antigravity_exec_durable_dispatch_id else run_owned_lane_subprocess)
    exe = _bin()
    if agentic and cwd is None:
        return {"error": "agentic Antigravity execution requires an explicit workspace"}
    if not exe:
        return {"error": "agy (Antigravity CLI) not found"}
    full = (f"{system.strip()}\n\n{prompt}" if system else prompt)
    if schema is not None:
        from .schema import plan_cli_prompt_with_schema
        full = plan_cli_prompt_with_schema(full, schema)
    from ... import config
    env = config.lane_exec_env(exe)   # strip EVERY provider's metered key and expose the CLI's co-located runtime; the
    #                                   gemini lane must never carry ANTHROPIC_API_KEY (Claude tokens) or any other
    from . import lane_health
    carriage = lane_health.decide_lane_prompt_carriage("gemini", full, as_argument=True)
    if refusal := lane_health.refuse_uncarriable_lane_prompt("gemini", full, carriage=carriage):
        return refusal
    messages, decode_result, prompt_input = 1, _result_obj, {"stdin": subprocess.DEVNULL}
    if carriage.how == lane_health.PROMPT_AS_MESSAGE_STREAM:
        stream, messages = _agy_message_stream(full, lane_health.lane_message_limit("gemini")[0])
        prompt_input = {"input": stream.encode("ascii")}
        decode_result = functools.partial(_agy_stream_result, messages=messages)
        cmd = [exe, "--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands"]
    else:
        cmd = [exe, "-p", full, "--output-format", "json", "--disable-slash-commands"]
    if agentic:
        cmd += ["--mode", ANTIGRAVITY_AGENT_EXECUTION_MODE]
    if model:
        cmd += ["--model", model.split(":", 1)[-1]]   # forward the requested id; a bad one fails → API fallback
    schema_option_reason = None
    schema_option_used = False
    if schema is not None:
        from .schema import (installed_schema_option_fact, plan_cli_schema_text,
                             rejected_schema_option_diagnostic, PLAN_JSON_SCHEMA_OPTION)
        if installed_schema_option_fact(exe, PLAN_JSON_SCHEMA_OPTION):
            cmd += [PLAN_JSON_SCHEMA_OPTION, plan_cli_schema_text(schema)]
            schema_option_used = True
        else:
            schema_option_reason = "installed Antigravity CLI lacks --json-schema; prompt and local check used"
    t0 = time.monotonic()
    neutral_cwd = None
    try:
        if not agentic:
            neutral_cwd = tempfile.mkdtemp(prefix=ANTIGRAVITY_WORK_DIRECTORY_PREFIX)
        try:
            r = antigravity_exec_delegate_process_runner(cmd, admit_spawn=execution_accessors.admit_prepared_provider_call, capture_output=True, timeout=timeout, env=env,
                               cwd=cwd if agentic else neutral_cwd, **prompt_input)
            from .subscription_cli_results import decode_lane_completed_output
            r = decode_lane_completed_output(r)
            if schema_option_used and rejected_schema_option_diagnostic(exe, PLAN_JSON_SCHEMA_OPTION, r):
                schema_option_reason = "installed Antigravity CLI rejected --json-schema; prompt and local check used"
                r = antigravity_exec_delegate_process_runner(cmd[:-2], admit_spawn=execution_accessors.admit_prepared_provider_call,
                                      capture_output=True, timeout=max(0, timeout - (time.monotonic() - t0)),
                                      env=env, cwd=cwd if agentic else neutral_cwd, **prompt_input)
        except SpendGateRefused:
            raise
        except subprocess.TimeoutExpired as timeout_error:
            if antigravity_exec_durable_dispatch_id:
                raise
            from .subscription_cli_results import lane_timeout_failure_result
            return lane_timeout_failure_result(timeout_error, f"gemini lane timeout ({timeout}s)")
        except Exception as e:
            if antigravity_exec_durable_dispatch_id:
                raise
            return {"error": str(e)}
    finally:
        if neutral_cwd:
            shutil.rmtree(neutral_cwd, ignore_errors=True)
    from .subscription_cli_results import (agent_turn_result, antigravity_agentic_turn,
                                           antigravity_completed_response, decode_lane_completed_output)
    completed = decode_lane_completed_output(r)
    decoded = decode_result(completed.stdout)
    result = {**antigravity_completed_response(completed, t0, decode_result, _usage_from_result, _error_result,
                                               agentic=agentic),
              "prompt_messages": messages}
    if schema_option_reason:
        result["schema_fallback_reason"] = schema_option_reason
    if not agentic and decoded:
        turns = decoded.get("vendor_turns", decoded.get("num_turns"))
        if isinstance(turns, int) and not isinstance(turns, bool) and turns > 0:
            result["vendor_turns"] = turns
    if result.get("error"):
        return result
    cut_bytes = _agy_cut_byte_count(decoded.get("conversation_id"))
    if cut_bytes:
        sent_bytes = lane_health.prompt_byte_count(full)
        return lane_health.lane_prompt_cut_failure(
            result, "gemini", prompt, int(len(full) * max(0, sent_bytes - cut_bytes) / sent_bytes),
            f"{sent_bytes} bytes sent, and agy's own record of the conversation says it cut {cut_bytes} of them")
    if agentic:
        return agent_turn_result(result, *antigravity_agentic_turn(decoded))
    return result


from . import execution_accessors as _execution_accessors

_execution_accessors.set_model_ids_resolver(lambda *a, **k: model_ids(*a, **k))
