"""Subscription executor — run spendguard's OWN meta prompts on the flat-fee plan, not metered API.

The advisor's work (insight synthesis, weekly auto-fresh, quality judging) is low-volume, batched and
latency-tolerant — exactly what an Anthropic Max plan covers at zero marginal cost. With
`advisor.executor = claude-code`, adapters.call routes those prompts through a ONE-SHOT headless
Claude Code session instead of the SDK:

  • `claude -p … --output-format stream-json --verbose --max-turns 1` — a pure completion: no agent loop, no tools,
    no persistent conversation (nothing polluted, nothing retained beyond the normal session log);
  • ANTHROPIC_API_KEY is STRIPPED from the child env — the CLI runs on the PLAN login, so the call
    can never silently become a metered API charge;
  • accounting stays two-axis and honest: the call is recorded in the corpus at $0 BILLED
    (kind='subscription'); its plan VALUE is counted by the existing claude-code est-value pipeline
    from the session transcript — value is never summed into real $;
  • any failure (CLI missing, timeout, non-zero exit, plan window exhausted) returns {error} and the
    caller FALLS BACK to the caged API path — the executor can degrade, the advisor cannot break.

Doctrine note: prompt-mode ONLY. The meta tasks keep meaning→LLM / mechanics→code — deterministic
code reads the corpus and writes the sqlite; this executor never gets tool access to do so itself.
"""

import json
import shutil
import subprocess
from ...manage.token_operations.process_group_reaper import run_owned_lane_subprocess
import tempfile
import time
from ...store.configuration.config import cli_resolver, lane_default_timeout_s

TIMEOUT_S = lane_default_timeout_s("claude-code")   # a default for callers that state no timeout, never a cap
from .lane_work_directories import SUBSCRIPTION_WORK_DIRECTORY_PREFIX
from .subscription_cli_results import IN_TOK_SPENDGUARD_ESTIMATE, processed_input_tokens, vendor_input_token_basis
# MINIMAL COLD START — the claude CLI reloads MCP server schemas + settings sources on EVERY `-p` spawn, which the $0
# plan pays for. Suppressing them is a MEASURED ~58% cut of the per-call cache-WRITE (2026-10-08 A/B: 18,874 → 7,866
# tok; total in 48,655 → 37,647) with the OAuth plan login INTACT and the reply unchanged. EXCLUDED on purpose, with
# evidence: `--bare` cuts more but forces ANTHROPIC_API_KEY/apiKeyHelper auth ("OAuth and keychain are never read"),
# which breaks the $0 plan lane; `--exclude-dynamic-system-prompt-sections` BUSTED the prompt cache (cache-read
# 29,771 → 0, so everything became a fresh cache-WRITE → net WORSE). `{"mcpServers":{}}` is the empty-but-VALID config
# (`{}` is rejected: "mcpServers: Invalid input"). Nothing here touches auth or the cached agent base.
# There is NO warm-pool path for this lane (unlike codex_daemon / kimi_daemon), BY GROUNDING not omission: the
# claude CLI's stream-json input mode is ONE growing conversation — the binary (v2.1.270) has no start/reset-session
# subtype (only fork_conversation=copies history, end_session=kills the process), so it cannot serve INDEPENDENT
# prompts at a fixed cold-start the way codex thread/start and kimi acp session/new do. The minimal cold-start below
# is therefore the only honest win here; a warm path was deliberately not faked. See docs/WARM_LANE_POOL.md.
_MINIMAL_COLD_START = ["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", ""]
_USAGE_TTL_S = 300            # `claude /usage` is re-read at most this often (the shared cache adds reset-boundary invalidation)
_AUTH_RECHECK_BACKOFF_S = 0.75  # a single `loggedIn: false` is confirmed once (a transient OAuth-refresh flap vs a real
#                                 logout) before authed=False — mirrors codex_exec, so a refresh blip never false-toasts
_usage_cache = {"at": 0.0, "val": None}


# The desktop app's embedded claude-code-vm binary is a Linux VM executable, not host-runnable.
_bin = cli_resolver("claude", "SPENDGUARD_CLAUDE_BIN")


def available() -> bool:
    """Is this lane's CLI on the host? codex_exec.available is the identical check for its own binary — the
    duplication is the two-line body, and it stays two lines because each resolves a DIFFERENT binary."""
    return _bin() is not None


def auth_status(timeout=20):
    """DEFINITIVE plan-login state from the CLI's OWN status command → {"authed": True|False|None}. `claude auth
    status` prints JSON carrying a `loggedIn` BOOLEAN — a STRUCTURAL field, read directly (never a regex on error
    prose). True/False when the CLI answers; None when it can't be determined (CLI absent, timeout, unparseable) so
    a can't-check is NEVER mistaken for a positive logout. Run on the plan LOGIN env (metered keys stripped) so it
    reflects exactly the auth the lane's run_prompt uses. $0 — a pure status command, no model call. Never raises."""
    exe = _bin()
    if not exe:
        return {"authed": None}

    def _logged_in():
        """The CLI's own loggedIn bool from one `claude auth status`, or None (unparseable/error/absent field)."""
        from ... import config
        r = subprocess.run([exe, "auth", "status"], capture_output=True, text=True,
                           timeout=timeout, env=config.lane_exec_env(exe))
        li = json.loads((r.stdout or "").strip()).get("loggedIn")   # `claude auth status` emits JSON (a fixed shape)
        return li if isinstance(li, bool) else None

    try:
        li = _logged_in()
        if li is True:
            return {"authed": True}
        if li is None:
            return {"authed": None}                        # can't read loggedIn → inconclusive, never a false logout
        # li is False: a SINGLE loggedIn:false can be a transient flap while the Claude OAuth token refreshes — confirm
        # ONCE before reporting a logout (mirrors codex_exec.auth_status). A real logout stays false on the re-check; a
        # refresh blip recovers to True; an unreadable re-check is inconclusive (None), never escalated to the banner.
        time.sleep(_AUTH_RECHECK_BACKOFF_S)
        li2 = _logged_in()
        if li2 is True:
            return {"authed": True}
        if li2 is False:
            return {"authed": False}
        return {"authed": None}
    except Exception:
        return {"authed": None}


def _model_alias(model):
    """Requested API model id → Claude Code `--model` family alias (mechanical substring extraction, not a
    meaning decision). PLAN-WINDOW SMARTNESS: the advisor already picks the cheapest adequate tier for each
    meta task on the API path — the executor must honor that same tier, or every meta prompt silently runs on
    the CLI's DEFAULT model (the top tier) and burns the scarcest plan window. Unknown family → None (CLI
    default), so a new model family degrades to today's behavior rather than erroring."""
    m = (model or "").lower()
    for family in ("haiku", "sonnet", "opus"):
        if family in m:
            return family
    return None


# ── claude /usage as this lane's QUOTA surface (a pure status command, $0) ────────────────────────────────────
# Claude Code exposes real plan limits in print mode: `claude -p "/usage"` prints, per window, "<label>: N% used ·
# resets <date>". USED %, so remaining = 100 - N. Parsed into the shared bucket shape so the cross-lane headroom
# view and (later) routing read every lane the same way. STATUS-POLL like agy — no model call, no metered spend.
def _parse_reset(text):
    """Best-effort unix ts from a Claude /usage 'resets …' phrase ('Aug 28 at 12:10am (America/Los_Angeles)',
    'Sep 3 at 9am (…)'). A PARSE of a known human-date shape (month, day, clock time, optional tz); the YEAR is
    absent so the NEXT occurrence is taken. None on any gap — remaining_pct (the primary signal) never needs it."""
    import re
    import datetime
    m = re.search(r"resets\s+([A-Za-z]{3,9})\s+(\d{1,2})\s+at\s+(\d{1,2})(?::(\d{2}))?\s*([ap]m)?\s*(?:\(([^)]+)\))?",
                  text, re.I)
    if not m:
        return None
    mon_s, day_s, hh_s, mm_s, ampm, tzname = m.groups()
    try:
        month = datetime.datetime.strptime(mon_s[:3].title(), "%b").month
        hh = int(hh_s) % 12 + (12 if (ampm or "").lower() == "pm" else 0)
        tz = None
        if tzname:
            try:
                from zoneinfo import ZoneInfo
                tz = ZoneInfo(tzname)
            except Exception:
                tz = None
        nowdt = datetime.datetime.now(tz)
        cand = datetime.datetime(nowdt.year, month, int(day_s), hh, int(mm_s or 0), tzinfo=tz)
        if cand < nowdt - datetime.timedelta(days=1):     # the date already well past → it is next year's occurrence
            cand = cand.replace(year=nowdt.year + 1)
        return cand.timestamp()
    except Exception:
        return None


def _parse_usage_claude(text):
    """PARSE (fixed-shape) Claude Code's /usage into buckets [{bucket, remaining_pct, reset_ts}]. Each quota line is
    '<label>: <N>% used[ · resets <date>]'; the percent is USED, so remaining = 100 - used. Extraction of known
    tokens (a percent, a date) from a fixed layout, NOT a wording judgement (mirrors antigravity_exec._parse_usage)."""
    import re
    out = []
    for line in (text or "").splitlines():
        m = re.search(r"([^:]+):\s*(\d+)%\s*used", line)
        if not m:
            continue
        out.append({"bucket": m.group(1).strip(), "remaining_pct": max(0, 100 - int(m.group(2))),
                    "reset_ts": _parse_reset(line)})
    return out or None


def _fetch_usage():
    """Run `claude -p /usage` on the plan LOGIN (metered keys stripped) and parse it → buckets or None. The raw
    fetch behind usage(); lane_quota.cached_usage adds the TTL + reset-boundary freshness bounds."""
    exe = _bin()
    if not exe:
        return None
    from ... import config
    r = subprocess.run([exe, "-p", "/usage"], capture_output=True, text=True, timeout=45,
                       env=config.lane_exec_env(exe))
    return _parse_usage_claude((r.stdout or "") + "\n" + (r.stderr or "")) if r.returncode == 0 else None


def usage():
    """This lane's plan quota parsed into buckets [{bucket, remaining_pct, reset_ts}], or None (claude CLI absent /
    call or parse failed → quota UNKNOWN, ordinary handling). Cached via lane_quota.cached_usage (TTL +
    reset-boundary invalidation). $0 — a pure status command, no model call."""
    from ... import lane_quota
    return lane_quota.cached_usage(_usage_cache, _USAGE_TTL_S, _fetch_usage)


LANE_SUPPORTS_SCHEMA_OPTION = True


def run_prompt(prompt, system=None, model=None, timeout=TIMEOUT_S, reasoning=None, max_tokens=None,
               schema=None):   # reasoning + max_tokens: protocol-uniform; the Claude CLI has no one-shot effort/output-cap flag → accepted, not enforced
    """→ {text, in_tok, out_tok, latency, error} from one headless plan-billed completion. `model` = the
    API model id the caller would have used — mapped to the matching plan tier so subscription execution
    never upgrades a haiku-class meta prompt to the default (top) tier."""
    from ... import execution_journal
    from . import execution_accessors
    from .schema import plan_cli_prompt_with_schema
    from spendguard.manage.admission import SpendGateRefused
    subscription_exec_durable_dispatch_id = execution_journal.current_durable_execution_id()
    subscription_exec_delegate_process_runner = (execution_journal.run_durable_delegate_subprocess
                               if subscription_exec_durable_dispatch_id else run_owned_lane_subprocess)
    exe = _bin()
    if not exe:
        return {"error": "claude CLI not found"}
    if schema is not None:
        system = plan_cli_prompt_with_schema(system or "", schema)
    from .lane_health import refuse_uncarriable_lane_prompt
    if refusal := refuse_uncarriable_lane_prompt("claude-code", prompt, system, as_argument=True):
        return refusal
    cmd = [exe, "-p", prompt, "--output-format", "stream-json", "--verbose", "--max-turns", "1",
           *_MINIMAL_COLD_START]
    alias = _model_alias(model)
    if alias:
        cmd += ["--model", alias]
    if system:
        cmd += ["--append-system-prompt", system]
    schema_option_reason = None
    schema_option_used = False
    if schema is not None:
        from .schema import (installed_schema_option_fact, plan_cli_schema_text,
                             rejected_schema_option_diagnostic, PLAN_JSON_SCHEMA_OPTION)
        if installed_schema_option_fact(exe, PLAN_JSON_SCHEMA_OPTION):
            cmd += [PLAN_JSON_SCHEMA_OPTION, plan_cli_schema_text(schema)]
            schema_option_used = True
        else:
            schema_option_reason = "installed Claude CLI lacks --json-schema; prompt and local check used"
    from . import adapters
    env = adapters.claude_plan_child_env(exe, model)   # strip EVERY provider's metered key/auth-token/base-url and expose its runtime
    #                                   serves this; the claude-code lane must never fall back onto a metered
    #                                   ANTHROPIC key (that would bill Claude for "$0 plan" work), nor carry another
    #                                   provider's key. (config.lane_plan_env centralizes what _PLAN_STRIP_ENV did.)
    t0 = time.monotonic()
    neutral_cwd = None
    try:
        neutral_cwd = tempfile.mkdtemp(prefix=SUBSCRIPTION_WORK_DIRECTORY_PREFIX)
        try:
            r = subscription_exec_delegate_process_runner(cmd, admit_spawn=execution_accessors.admit_prepared_provider_call, capture_output=True, timeout=timeout, env=env,
                               stdin=subprocess.DEVNULL, cwd=neutral_cwd)
            from .subscription_cli_results import decode_lane_completed_output
            r = decode_lane_completed_output(r)
            if schema_option_used and rejected_schema_option_diagnostic(exe, PLAN_JSON_SCHEMA_OPTION, r):
                schema_option_reason = "installed Claude CLI rejected --json-schema; prompt and local check used"
                r = subscription_exec_delegate_process_runner(cmd[:-2], admit_spawn=execution_accessors.admit_prepared_provider_call,
                                      capture_output=True, timeout=max(0, timeout - (time.monotonic() - t0)),
                                      env=env, stdin=subprocess.DEVNULL, cwd=neutral_cwd)
        except SpendGateRefused:
            raise
        except subprocess.TimeoutExpired as timeout_error:
            if subscription_exec_durable_dispatch_id:
                raise
            from .subscription_cli_results import lane_timeout_failure_result
            return lane_timeout_failure_result(timeout_error, f"subscription executor timeout ({timeout}s)")
        except Exception as e:
            if subscription_exec_durable_dispatch_id:
                raise
            return {"error": str(e)}
    finally:
        if neutral_cwd:
            shutil.rmtree(neutral_cwd, ignore_errors=True)
    from .subscription_cli_results import decode_lane_completed_output
    r = decode_lane_completed_output(r)
    if r.returncode != 0:
        return {"error": r.stderr or r.stdout or "claude exited non-zero", "stderr": r.stderr,
                "stdout": r.stdout, "exit_status": r.returncode}
    try:
        d, split = adapters.claude_plan_stream_result(r.stdout)
    except Exception:
        return {"error": "unparseable claude -p output", "stdout": r.stdout, "stderr": r.stderr,
                "exit_status": r.returncode}
    if d.get("is_error"):
        return {"error": str(d.get("result") or "claude reported an error"), "stdout": r.stdout,
                "stderr": r.stderr, "exit_status": r.returncode}
    text = d.get("result") or ""
    if not text.strip():
        return {"error": "claude produced no response text", "stdout": r.stdout, "stderr": r.stderr,
                "exit_status": r.returncode}
    u = d.get("usage") or {}
    # The Claude CLI reports the model's REAL processed input SPLIT across three fields — input_tokens (fresh),
    # cache_creation_input_tokens (cache WRITE, the bulk on a cold call), cache_read_input_tokens (cache READ, the
    # bulk on a warm repeat). The original code read ONLY input_tokens, so it recorded in=2 for a call that actually
    # processed ~23K tokens (the CLI also injects its own agent scaffolding into every -p prompt, which the plan
    # genuinely pays for). Sum all three for the true read-side input — mirroring the API path's fresh+cache_read,
    # plus the cache_creation the lane also sees. Trust the CLI's own counts when present (they are what the plan
    # metered); fall back to a provider-aware content count ONLY when the CLI reports nothing (measured: it
    # sometimes returns an all-zero usage block), marking the row tok_estimated so the cost×token cross-check and
    # est-value never treat a fallback as an exact figure. (The CLI also reports a top-level total_cost_usd — the
    # plan-equivalent est-value of this $0 lane call — deliberately NOT surfaced here yet: wiring it needs a ledger
    # column + a decision on whether claude-code est-value moves off transcript-mining onto this ground truth.
    # Tracked as a P0 follow-up.)
    _in_cli = processed_input_tokens(u) or 0
    _out_cli = int(u.get("output_tokens") or 0)
    _estimated = False
    if _in_cli > 0:
        _in = _in_cli
    else:
        from ... import content_tokens as _ct
        _in = _ct.count_tokens((system + "\n\n" + prompt) if system else prompt, provider="anthropic", model=alias)
        _estimated = True
    if _out_cli > 0:
        _out = _out_cli
    else:
        from ... import content_tokens as _ct
        _out = _ct.count_tokens(text, provider="anthropic", model=alias)
        _estimated = True
    res = {"text": text, "in_tok": _in, "out_tok": _out, "latency": time.monotonic() - t0, "error": None,
           "in_tok_basis": vendor_input_token_basis(_in_cli) or IN_TOK_SPENDGUARD_ESTIMATE}
    res.update(adapters.claude_plan_finish_reason_fields(d, split))
    if schema_option_reason:
        res["schema_fallback_reason"] = schema_option_reason
    if _estimated:
        res["tok_estimated"] = True
    return res
