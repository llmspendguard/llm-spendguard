"""The declarative registry of EVERY spendguard setting — the single source of truth that
drives `spendguard config`, `spendguard init`, SETUP.md, and validation.

Add a knob here (with its store, default, options, and whether it's secret) and it automatically
appears in the setup interview, the config dump, and the docs. This is what lets a human — or Claude
reading the repo — enumerate exactly what's configurable, what the valid options are, and drive setup.

`store` says where the value lives:
  env                      -> environment variable only (e.g. provider API keys)
  config.json:<dotpath>    -> ~/.spendguard/config.json (operational, non-secret)
  email.json:<key>         -> ~/.spendguard/email.json (email config; may be secret)
Environment variable (`env`) always overrides the file when set.
"""

import tempfile
from pathlib import Path

from . import config
from .config_store import advisor_judge_schema_default, set_declared_settings_registry
from .config import CODEX_POOL_SIZE_DEFAULT
from spendguard.manage.admission.admission_accessors import WEEKLY_CAP_GUARD_BLOCKED_SPAWN_TOOLS_DEFAULT, WEEKLY_CAP_GUARD_ENABLED_DEFAULT, WEEKLY_CAP_GUARD_ON_UNKNOWN_DEFAULT, WEEKLY_CAP_GUARD_THRESHOLD_DEFAULT
from spendguard.manage.admission.admission_accessors import RESIDENCY_HOOK_TIMEOUT_SECONDS_DEFAULT, RESIDENCY_MIN_CONTEXT_TOKENS_DEFAULT, RESIDENCY_MIN_RESULT_BYTES_DEFAULT, RESIDENCY_MIN_TURNS_DEFAULT, RESIDENCY_NUDGE_ENABLED_DEFAULT, RESIDENCY_RECEIPT_TOP_CONTRIBUTORS_DEFAULT, RESIDENCY_REMAINING_TURNS_DEFAULT, RESIDENCY_SUBAGENT_RETURN_TOKENS_DEFAULT

from .config import DISK_GUARD_FLOOR_DEFAULT_BYTES, DISK_GUARD_FLOOR_ENV
from spendguard.platform.platform_accessors import FLEET_RESTARTS_ENABLED_DEFAULT, FLEET_RESTARTS_ENABLED_ENV
from spendguard.platform import (
    RECLAIM_DEFAULT_CACHE_DIRECTORIES,
    RECLAIM_DEFAULT_EPHEMERAL_DIRECTORIES,
    RECLAIM_DEFAULT_PROTECTION,
    RECLAIM_DEFAULT_ROTATED_LOGS,
    RECLAIM_DEFAULT_STATE_SNAPSHOTS,
    RECLAIM_LSOF_EXECUTABLE_DEFAULT,
    RECLAIM_FREE_SPACE_TOLERANCE_BYTES_DEFAULT,
)

from spendguard.platform.platform_accessors import RECLAIM_DELEGATE_ABANDONMENT_AGE_HOURS_DEFAULT

GROK_AGENTIC_PERMISSION_MODE_DEFAULT = "bypassPermissions"   # headless Grok cannot ask, so it refuses anything less
GROK_AGENTIC_SANDBOX_PROFILE_DEFAULT = "workspace"
ZCODE_AGENTIC_MODE_DEFAULT = "build"
RELEASE_ACCEPTANCE_MAX_ROW_AGE_SECONDS_DEFAULT = 604800
# The existing breaker factor is backed by recorded small-call output evidence;
# acceptance uses the same scale for its post-row output check. Reasoning
# tokens are output too, so the check uses the provider's complete usage count.
# The factor is configurable beside the other release acceptance settings.
from spendguard.manage.admission.bulkgate import RUNAWAY_FACTOR_DEFAULT as RELEASE_ACCEPTANCE_OUTPUT_RUNAWAY_MULTIPLE_DEFAULT
# The fallback is the same recorded billed output count used by the curated catalog rows.
# Metered checks use it when a host's local model has no acceptance declaration.
# It is an expected usage baseline for the breaker, not an output limit sent to a provider.
# A larger promise estimate still wins; a model declaration also wins when it is larger.
# The single setting keeps unknown and non-reasoning defaults on the same conservative scale.
# Plan-lane accounting remains a separate path and does not consume this setting.
# Release operators can inspect the selected basis in each row's estimate.
# Changing this value changes expected usage only; the catalog still supplies the maximum bound.
RELEASE_ACCEPTANCE_EXPECTED_OUTPUT_TOKENS_DEFAULT = 11176
RELEASE_ACCEPTANCE_EXPECTED_OUTPUT_BASIS = (
    "Conservative release-check declaration from the 11,176 billed output tokens for a normal glm-5.2 "
    "reasoning reply recorded in generate/execution/adapters.py; the one-word answer still consumes reasoning tokens."
)

_CONFIG_SCHEMA_BASE_SETTINGS = [
    # A row can be measured separately from its peers and reused while fresh.
    # The same age limit applies to every measured state, including failures.
    # Evaluate age at the annotated tag's creation time; a slow publish cannot
    # expire a release whose measurements were fresh when the tag was created.
    # The registry makes the runner and the tag judge resolve the same limit.
    dict(section="release_acceptance", key="max_row_age_seconds", store="config.json:release_acceptance.max_row_age_seconds",
         env="SPENDGUARD_RELEASE_ACCEPTANCE_MAX_ROW_AGE_SECONDS", default=RELEASE_ACCEPTANCE_MAX_ROW_AGE_SECONDS_DEFAULT,
         kind="int", minimum=0, secret=False, desc="Maximum row age in seconds at tag creation."),
    dict(section="release_acceptance", key="output_runaway_multiple",
         store="config.json:release_acceptance.output_runaway_multiple",
         env="SPENDGUARD_RELEASE_ACCEPTANCE_OUTPUT_RUNAWAY_MULTIPLE",
         default=RELEASE_ACCEPTANCE_OUTPUT_RUNAWAY_MULTIPLE_DEFAULT, kind="float", minimum=1,
         secret=False, desc="Stop later metered rows when measured output exceeds this multiple of declared output."),
    dict(section="release_acceptance", key="expected_output_tokens",
         store="config.json:release_acceptance.expected_output_tokens",
         env="SPENDGUARD_RELEASE_ACCEPTANCE_EXPECTED_OUTPUT_TOKENS",
         default=RELEASE_ACCEPTANCE_EXPECTED_OUTPUT_TOKENS_DEFAULT, kind="int", minimum=1,
         secret=False, desc=RELEASE_ACCEPTANCE_EXPECTED_OUTPUT_BASIS),
    dict(section="session_facts", key="batch_bytes", store="config.json:session_facts.batch_bytes",
         env="SPENDGUARD_SESSION_FACT_BATCH_BYTES", default=config.SESSION_FACT_CHUNK_BYTES_DEFAULT,
         kind="int", minimum=1, secret=False, desc="Minimum accumulated transcript bytes before a batch checkpoint."),
    dict(section="session_facts", key="batch_seconds", store="config.json:session_facts.batch_seconds",
         env="SPENDGUARD_SESSION_FACT_BATCH_SECONDS", default=config.SESSION_FACT_BATCH_SECONDS_CONFIG_DEFAULT,
         kind="float", minimum=0, secret=False, desc="Maximum elapsed seconds before a batch checkpoint."),
    dict(section="session_facts", key="lock_wait_seconds", store="config.json:session_facts.lock_wait_seconds",
         env=None, default=config.SESSION_FACT_LOCK_WAIT_SECONDS_CONFIG_DEFAULT,
         kind="float", minimum=0, secret=False, desc="Seconds to wait for session fact cache ownership before streaming."),
    dict(section="advisor", key="task_deadline_grace", store="config.json:advisor.task_deadline_grace",
         env="SPENDGUARD_TASK_DEADLINE_GRACE", default=0.3, kind="float", secret=False,
         desc="Execution estimate grace fraction, from 0.2 through 0.5 inclusive."),
    dict(section="delegate", key="jobs_db_path", store="config.json:delegate.jobs_db_path",
         env=None, default=None, kind="path|null", secret=False,
         desc="Optional delegate jobs database path; defaults to the database in the spendguard home."),
    dict(section="delegate", key="execution_store", store="config.json:delegate.execution_store",
         env="SPENDGUARD_EXECUTION_STORE", default=None, kind="path|null", secret=False,
         desc="Optional delegate execution journal directory; defaults to the store in the spendguard home."),
    dict(section="delegate", key="result_max_lines", store="config.json:delegate.result_max_lines",
         env=None, default=9, kind="int", minimum=1, secret=False,
         desc="Maximum lines in a delegated executor's final answer."),
    dict(section="delegate", key="grok_permission_mode", store="config.json:delegate.grok_permission_mode",
         env=None, default=GROK_AGENTIC_PERMISSION_MODE_DEFAULT,
         kind="enum:default,acceptEdits,auto,dontAsk,bypassPermissions,plan", secret=False,
         desc="Grok CLI --permission-mode for delegated agentic jobs. A headless run cannot ask for approval, so a "
              "mode that asks makes Grok refuse the tool call."),
    dict(section="delegate", key="grok_sandbox_profile", store="config.json:delegate.grok_sandbox_profile",
         env=None, default=GROK_AGENTIC_SANDBOX_PROFILE_DEFAULT, kind="string", secret=False,
         desc="Grok CLI --sandbox profile for delegated agentic jobs. 'workspace' limits writes to the job's working "
              "copy, Grok's own folder and temp folders; a profile name from Grok's sandbox.toml also works."),
    dict(section="delegate", key="zcode_mode", store="config.json:delegate.zcode_mode",
         env=None, default=ZCODE_AGENTIC_MODE_DEFAULT, kind="enum:build,edit,plan,yolo", secret=False,
         desc="ZCode CLI --mode for delegated agentic jobs. A headless run cannot ask for approval: ZCode denies a "
              "tool call the mode would ask about, and the job is recorded as failed."),
    # Operator declarations overlay shipped metered-workload defaults.
    # Validation rejects placeholders before a declaration can be persisted.
    dict(section="tripwire", key="declared_metered", store="config.json:tripwire.declared_metered",
         env=None, default=config.DECLARED_METERED_WORKLOADS_DEFAULT, kind="json", secret=False,
         desc="Metered-by-design intents: JSON object mapping intent to owner, reason, and optional rate_per_hour. "
              "Configured entries overlay shipped defaults; rates bound probe calls per hour."),
    # Ledger connection policy is owner-tunable through the same registry as
    # setup/config, rather than hidden in connection-specific PRAGMA literals.
    # The reset wait is independently constrained against the live maintenance
    # cadence; changing this setting never authorizes an unbounded checkpoint.
    # Readers use a separate wait because snapshot acquisition and writer lock
    # acquisition have different latency requirements. Neither timeout changes
    # the committed WAL snapshot or permits a failed read to fabricate a value.
    # Automatic checkpoints retain SQLite's prior page threshold by default;
    # making that threshold visible is not a change to drain or durability policy.
    # The default lock waits intentionally change latency, while genuine failures
    # remain visible in checkpoint reports and in the existing read error path.
    *[dict(section="ledger", key=key, store="config.json:ledger." + key,
           env="SPENDGUARD_LEDGER_" + key.upper(), default=default, kind=kind, secret=False, desc=desc)
      for key, default, kind, desc in (
          ("wal_checkpoint_busy_timeout_ms", config.LEDGER_WAL_CHECKPOINT_BUSY_TIMEOUT_MS, "int",
           "Positive WAL reset lock wait in milliseconds; at most one tenth of the maintenance cadence."),
          ("wal_autocheckpoint_pages", config.LEDGER_WAL_AUTOCHECKPOINT_PAGES, "int",
           "Positive writer automatic checkpoint page threshold; the default preserves SQLite's existing behavior."),
          ("read_busy_timeout_ms", config.LEDGER_READ_BUSY_TIMEOUT_MS, "int",
           "Positive managed snapshot reader lock wait in milliseconds; genuine read failures remain fail-closed."),
      )],
    *[dict(section="distribute", key=key, store="config.json:distribute." + key,
           env=None, default=default, kind=kind, secret=False, desc=desc)
      for key, default, kind, desc in (
          ("dev_venv", ".venv.nosync", "str",
           "Development virtual environment path, relative to the distribution checkout unless absolute."),
          ("user_site_runtime_root", str(config.HOME / "distribution-user-runtimes"), "str",
           "Immutable version and wheel-content addressed runtimes injected into base interpreters."),
          ("user_site_quarantine_root", str(config.HOME / "distribution-user-site-quarantine"), "str",
           "Restorable audit and artifacts retired from interpreter user sites."),
          ("user_site_backup_retention_count", 5, "int",
           "Maximum committed user-site backups retained per site; pending restores are always preserved."),
          ("probe_cache_dirname", "distribution-probe-cache", "str",
           "Spendguard-home directory containing the content-addressed probe base snapshot."),
          ("probe_cache_root", str(Path(tempfile.gettempdir()) / "spendguard-distribution-probe-cache"), "str",
           "Persistent root outside spendguard home for per-home distribution probe snapshots."),
          ("probe_cache_base_name", "base", "str", "Directory name of the cached probe base snapshot."),
          ("probe_cache_record_name", "fingerprint.json", "str",
           "Atomic JSON record holding the cached probe snapshot fingerprint."),
          ("probe_temp_prefix", "spendguard-distribution-probe-", "str",
           "Prefix identifying spendguard-owned disposable probe roots in the system temporary directory."),
          ("probe_temp_marker_name", ".spendguard-probe", "str",
           "Marker that proves a temporary root belongs to the distribution probe lifecycle."),
          ("enumeration_cache_ttl_s", 86400, "int",
           "Maximum age in seconds for cached interpreter enumeration when scan-root mtimes are unchanged."),
          ("audit_cache_ttl_s", 300, "int",
           "Maximum age in seconds for install-state audit rows whose interpreter, dist-info, and writer version match."),
      )],
    dict(section="fleet", key="restarts_enabled", store="config.json:fleet.restarts_enabled",
         env=FLEET_RESTARTS_ENABLED_ENV, default=FLEET_RESTARTS_ENABLED_DEFAULT, kind="bool", secret=False,
         desc="Allow the fleet control plane to restart declared launchd-supervised consumers."),
    dict(section="fleet", key="restart_confirm_timeout_s", store="config.json:fleet.restart_confirm_timeout_s",
         env=None, default=30.0, kind="float", minimum=0, secret=False,
         desc="Bounded wait in seconds for a requested supervised restart to be observed running the target "
              "code before the requesting rollout judges the row; zero judges on the pre-restart observation."),
    # Null derives trusted roots from the current operator and OS; an empty list disables legacy retirement.
    dict(section="fleet", key="retire_legacy_trusted_roots", store="config.json:fleet.retire_legacy_trusted_roots",
         env=None, default=None, kind="json", secret=False,
         desc="Trusted root paths for retiring missing legacy environments; null uses the runtime home and temporary roots."),
    dict(section="disk_guard", key="floor_bytes", store="config.json:disk_guard.floor_bytes",
         env=DISK_GUARD_FLOOR_ENV, default=DISK_GUARD_FLOOR_DEFAULT_BYTES, kind="int", secret=False,
         desc="Positive free-byte reserve required before bulk ledger copies; unsafe writes deliberately refuse."),
    dict(section="runtime", key="package_exit_grace_s", store="config.json:runtime.package_exit_grace_s",
         env=None, default=config.PACKAGE_EXIT_GRACE_DEFAULT_S, kind="float", minimum=0, secret=False,
         desc="Shared interpreter-exit grace in seconds: one deadline bounds stopping and joining "
              "every package-started thread."),
    # ── core ──
    dict(section="core", key="home", store="env", env="SPENDGUARD_HOME", default="~/.spendguard",
         kind="path", secret=False,
         desc="Directory for logs, kill-switch flag, price cache, spend db, and config files."),

    dict(section="consumers", key="audit_exempt", store="config.json:consumer_audit_exempt",
         env=None, default=[], kind="json", secret=False,
         desc="Absolute paths of consumer repos/venvs deliberately OUT of llm-spendguard scope; `spendguard deploy` "
              "reports each as EXEMPT (distinct from SUCCESS, never auto-armed, not a gap). Matched by path "
              "containment (repo OR venv within an exempt path), never by name/keyword. JSON list of absolute path "
              "strings."),
    dict(section="consumers", key="audit_declarations", store="config.json:consumer_audit_declarations",
         env=None, default=[], kind="json", secret=False,
         desc="Operator declarations as a JSON list of objects with absolute path, status (exempt or governed), "
              "and nonempty reason. An exact venv declaration takes precedence over a repository declaration "
              "and either takes precedence over automated classification."),

    *[dict(section="lane_recovery", key=key, store="config.json:lane_recovery." + key,
           env="SPENDGUARD_LANE_" + key.upper(), default=default, kind=kind, secret=False, desc=desc)
      for key, default, kind, desc in (
          ("attempts", 2, "int", "Bounded lane attempts before confirming unavailable."),
          ("backoff_s", 1.2, "float", "Initial free lane retry delay in seconds."),
          ("backoff_multiplier", 2.0, "float", "Multiplier between bounded retry delays."),
          ("queue_deadline_s", 15.0, "float", "Free recovery hold deadline; never cancels in-flight work."),
          ("prompt_consumption_tolerance", 0.25, "float",
           "Fraction, at least 0 and below 1, by which a vendor's reported input tokens may fall below spendguard's "
           "own token estimate of the prompt before the reply is refused as answering only part of the prompt."),
          ("queue_poll_s", 1.0, "float", "Delay between queued free recovery probes."),
          ("chaos_callers", 2, "int", "Concurrent callers for the explicitly approved live-fidelity probe."),
      )],
    dict(section="lane_carrying", key="message_limit_bytes", store="config.json:lane_carrying.message_limit_bytes",
         env=None, default={}, kind="json", secret=False,
         desc="Per plan lane, the UTF-8 bytes of caller text one message carries whole, as {lane: bytes}. Overrides "
              "the dated measurement and the default declared in the lane registry. A longer prompt goes as several "
              "messages where the route supports that, and is refused before the call everywhere else."),
    dict(section="lane_carrying", key="argument_headroom_bytes",
         store="config.json:lane_carrying.argument_headroom_bytes", env=None, default=16384, kind="int", secret=False,
         desc="Bytes kept free, below the operating system's limit for a program's arguments and environment, for "
              "the flags a plan route adds beside the prompt."),
    # ── caps (per-call / cumulative) ──
    dict(section="caps", key="per_batch", store="config.json:caps.per_batch", env="GATE_CAP", default=75,
         kind="float", secret=False,
         desc="Hard-stop any single batch whose projected cost exceeds this many dollars."),
    dict(section="caps", key="realtime", store="config.json:caps.realtime", env="GATE_RT_BUDGET", default=50,
         kind="float", secret=False,
         desc="Cumulative real-time spend cap ($) before the gate refuses further calls."),
    dict(section="caps", key="intent_caps", store="config.json:caps.intent_caps", env=None, default={},
         kind="json", secret=False,
         desc="Per-intent running-$ ceilings {intent: usd} — guardrail D at the CALL DOOR (holds on every path: a "
              "single call, a hand-rolled fan, or bulk_delegate). A call whose intent's windowed spend + this call "
              "would cross the ceiling is REFUSED (typed deliberate stop). env: GATE_INTENT_CAP_<INTENT>."),
    # Visibility uses the same configurable threshold for receipt and doctor.
    dict(section="caps", key="intent_cap_warn_fraction", store="config.json:caps.intent_cap_warn_fraction",
         env=None, default=0.8, kind="float", secret=False,
         desc="Fraction of an intent family cap at which visibility reports NEAR."),
    dict(section="caps", key="intent_cap_window_s", store="config.json:caps.intent_cap_window_s",
         env="GATE_INTENT_CAP_WINDOW_S", default=86400, kind="int", secret=False,
         desc="Rolling window (seconds) the per-intent running cap sums ACTUAL spend over. Default 24h."),
    # Resource-class caps: a TOTAL ceiling + per-class sub-caps (LLM vs remote-compute), each daily & monthly.
    # null = off. Require budget.backend=sqlite. LLM caps are hard (gate-enforced); compute caps are alert/soft
    # (vast.ai launches don't hit the gate — see resources.compute_exceeded). Legacy flat caps.daily/caps.monthly
    # are still honored as the TOTAL ceiling.
    dict(section="caps", key="total.daily", store="config.json:caps.total.daily", env="GATE_TOTAL_DAILY", default=None,
         kind="float|null", secret=False, desc="DAILY total spend ceiling ($), LLM + remote-compute. null = off."),
    dict(section="caps", key="total.monthly", store="config.json:caps.total.monthly", env="GATE_TOTAL_MONTHLY", default=None,
         kind="float|null", secret=False, desc="MONTHLY total spend ceiling ($), LLM + remote-compute. null = off."),
    dict(section="caps", key="llm.daily", store="config.json:caps.llm.daily", env="GATE_LLM_DAILY", default=None,
         kind="float|null", secret=False, desc="DAILY LLM (OpenAI+Anthropic) sub-cap ($) — HARD, gate-enforced. null = off."),
    dict(section="caps", key="llm.monthly", store="config.json:caps.llm.monthly", env="GATE_LLM_MONTHLY", default=None,
         kind="float|null", secret=False, desc="MONTHLY LLM sub-cap ($) — HARD, gate-enforced. null = off."),
    dict(section="caps", key="external.daily", store="config.json:caps.external.daily", env="GATE_EXTERNAL_DAILY", default=None,
         kind="float|null", secret=False, desc="DAILY non-token EXTERNAL (MCP/tool + external-API) sub-cap ($) — HARD "
         "for a wrapper that calls spendguard.gate_external() before the paid call. null = off (opt-in)."),
    dict(section="caps", key="on_breach", store="config.json:caps.on_breach", env="SPENDGUARD_ON_BREACH", default="refuse",
         kind="str", secret=False, desc="On a cap breach: 'refuse' (default, fail-closed — the gate hard-stops) or "
         "'downgrade' (opt-in — the refusal names the cheapest idle $0 lane to route to instead)."),
    dict(section="caps", key="compute.daily", store="config.json:caps.compute.daily", env="GATE_COMPUTE_DAILY", default=None,
         kind="float|null", secret=False, desc="DAILY remote-compute (vast.ai GPU) sub-cap ($) — alert/soft. null = off."),
    dict(section="caps", key="compute.monthly", store="config.json:caps.compute.monthly", env="GATE_COMPUTE_MONTHLY", default=None,
         kind="float|null", secret=False, desc="MONTHLY remote-compute sub-cap ($) — alert/soft. null = off."),
    dict(section="caps", key="meta", store="config.json:caps.meta", env="GATE_META_BUDGET", default=2.0,
         kind="float", secret=False,
         desc="Daily $ cap for spendguard's OWN advisor LLM use (intent spendguard:*) — separate from workload caps."),

    # ── gate enforcement: the estimate → test → run rail for big batches ──
    dict(section="gate", key="autotune", store="config.json:gate.autotune", env="SPENDGUARD_AUTOTUNE", default="suggest",
         kind="enum:off,suggest,apply", secret=False,
         desc="Learned max_tokens at call time: suggest prints the measured delta (p99×1.5 vs your cap) once per "
              "call-class; apply SHRINKS a wasteful cap to the measured bound — never raises or adds one, vetoed "
              "by <30 observations or ANY truncation history (one truncation permanently backs the class off), "
              "per-call opt-out kw autotune=False. Every application is logged."),
    dict(section="gate", key="http_capture", store="(env only)", env="SPENDGUARD_HTTP_CAPTURE", default="on",
         kind="enum:on,off", secret=False,
         desc="Raw-HTTP visibility net: parse usage from httpx/requests calls made straight at provider hosts "
              "(no SDK) into the realtime ledger; unparseable provider responses log a loud unmetered event. "
              "Capture-only (never blocks); SDK calls are suppressed (no double count)."),
    dict(section="gate", key="enforce", store="config.json:gate.enforce", env="SPENDGUARD_ENFORCE", default="block",
         kind="enum:off,warn,block", secret=False,
         desc="Lifecycle enforcement for batches over the size threshold (the estimate → test → eval → run sequence): "
              "block (default) = hard-require the fresh estimate → test → eval before the batch runs; off and warn "
              "are explicit opt-outs, with warn logging a 'would-block'."),
    dict(section="gate", key="require_eval", store="config.json:gate.require_eval", env="SPENDGUARD_REQUIRE_EVAL",
         default=True, kind="bool", secret=False,
         desc="Does a gated scale run also require a fresh PASSING eval (a STATED bar + an AGENTIC verdict on the test "
              "sample), on top of estimate+test? Default on — the eval is the lifecycle's quality checkpoint. Set "
              "false to fall back to the estimate+test-only gate while a repo adopts evals."),
    dict(section="gate", key="eval_model", store="config.json:gate.eval_model", env="SPENDGUARD_EVAL_MODEL",
         default=None, kind="str|null", secret=False,
         desc="Explicit model for the eval judge. Unset uses the catalog default judge."),

    # ── subscription (flat plan fees — a REAL cost line, and the denominator the est-value axis sits against) ──
    dict(section="subscription", key="plan_usd", store="config.json:subscription.plan_usd", env="SPENDGUARD_PLAN_USD",
         default=None, kind="float|null", secret=False,
         desc="Your total MONTHLY subscription fee (Claude Max / ChatGPT Pro / seats). Until set, the receipt "
              "shows an ASSUMED default marked with * — an assumed number is never presented as an actual charge. "
              "Set this and the * disappears. (Per-plan breakdown: `subscription.plans` = [{name, usd}, …].)"),
    dict(section="subscription", key="plans", store="config.json:subscription.plans", default=None,
         kind="json|null", secret=False,
         desc="Optional per-plan breakdown [{\"name\":\"Claude Max\",\"usd\":200}, …] — sums to the subscription "
              "line and NAMES it on the receipt (the label is built from these, never hardcoded)."),
    dict(section="subscription", key="pace", store="config.json:subscription.pace", default=None,
         kind="json|null", secret=False,
         desc="{lane: {\"policy\": ...}} — per-plan VALUE policy for the pace router. policy=\"maximize\" (default for "
              "any unlisted lane): fill this plan toward 100% of its window; behind-pace boosts it, ahead-pace just "
              "eases off. policy=\"protect\" (or \"conservative\"): once this plan is AHEAD of pace, SHED discretionary "
              "work off it entirely — preserve its remaining allowance for the work only IT can do (e.g. a Claude Max "
              "weekly reserved for interactive coding, so background/fungible calls go to other plans or metered). "
              "A protected plan that is BEHIND pace still absorbs work. General: every user declares which of their "
              "own plans to protect; nothing here is specific to one setup. e.g. {\"claude-code\":{\"policy\":\"protect\"}}. "
              "Optional per-lane \"reserve_frac\" (0..0.99): the router SHEDS the lane once its remaining window "
              "capacity is at/below this — the HARD CAP that makes 'use to ~100%, never over' real. Default 0 (use "
              "fully; shed only at exactly 0%). e.g. {\"gemini\":{\"reserve_frac\":0.05}} stops with 5% held back."),
    dict(section="subscription", key="pace_reserve_frac", store="config.json:subscription.pace_reserve_frac",
         env="SPENDGUARD_PACE_RESERVE_FRAC", default=0.0, kind="float", secret=False,
         desc="GLOBAL fallback for the per-lane subscription.pace[lane].reserve_frac — the fraction of ANY lane's "
              "window to hold back before the router sheds it (the hard cap enforcing 'never over'). 0.0 = use every "
              "plan fully, shedding only at exactly 0% remaining (the plan's own boundary); a positive value (e.g. "
              "0.03) stops a little early to avoid overage from a stale headroom reading on a plan that BILLS past "
              "100% instead of blocking. Clamped to [0, 0.99]."),

    # ── pricing freshness (the LiteLLM breadth layer; curated prices.json always wins) ──
    dict(section="pricing", key="refresh_days", store="config.json:pricing.refresh_days", env="SPENDGUARD_PRICES_REFRESH_DAYS",
         default=1, kind="float", secret=False,
         desc="Auto-refresh the LiteLLM price cache when older than this many days, at the top of every `saas sync` "
              "(the installed `spendguard schedule` agent runs sync on a cadence, so prices stay current with no "
              "dedicated price scheduler; an hourly agent still refreshes at most once per this window). Fail-open: "
              "a failed fetch keeps the existing cache + curated prices.json. 0 = never auto-refresh (manual "
              "`spendguard sync-prices` only)."),

    # ── model-catalog freshness (live /models validation; grounds a dispatch against what the provider serves) ──
    dict(section="catalog", key="refresh_hours", store="config.json:catalog.refresh_hours",
         env="SPENDGUARD_CATALOG_REFRESH_HOURS", default=12, kind="float", secret=False,
         desc="Auto-refresh the live model-catalog cache when older than this many hours, at the top of every "
              "`saas sync`. Feeds the pre-dispatch check that catches a stale/rotated model id with the nearest "
              "live ids instead of a mystery provider 404. Fail-open: a failed fetch keeps the existing cache. "
              "0 = never auto-refresh (manual `spendguard sync-catalog` only)."),

    # ── metered prepay balances (per-vendor "how much is available", for load-balancing metered spend) ──
    dict(section="balances", key="refresh_hours", store="config.json:balances.refresh_hours",
         env="SPENDGUARD_BALANCES_REFRESH_HOURS", default=6, kind="float", secret=False,
         desc="Auto-refresh the per-vendor metered balance cache when older than this many hours, at the top of "
              "every `saas sync`. Balances move with usage, so a shorter TTL than the model catalog. Fail-open: a "
              "failed fetch keeps the existing cache. 0 = never auto-refresh (manual `spendguard balances` only)."),

    # ── bulk resilience (the chunk-never-single-shot rule, enforced at the bulk entrypoint) ──
    dict(section="bulk", key="resilience_min_units", store="config.json:bulk.resilience_min_units",
         env="SPENDGUARD_BULK_RESILIENCE_MIN_UNITS", default=1000, kind="int", secret=False,
         desc="Above this many units, bulk_delegate REFUSES a single-shot run that lacks crash-resilience — no "
              "checkpoint (a crash/transient stall would lose the whole run) or chunk_size >= the unit count (not "
              "actually chunked, so one bad unit or a momentary full-lane pass can wedge everything). This is the "
              "durable half of the chunk-never-single-shot rule: it makes the 54k-unit-single-shot mistake "
              "un-submittable, not just discouraged. Pass force=True to override and own the risk. 0 = disable "
              "the gate (never refuse on size)."),

    # ── learning advisor (Layer 2 — its own LLM use, caged by caps.meta + intent spendguard:*) ──
    dict(section="advisor", key="settlement_callback_abandoned_cap",
         store="config.json:advisor.settlement_callback_abandoned_cap", env=None,
         default=config.SETTLEMENT_CALLBACK_ABANDONED_CAP_DEFAULT, kind="int", secret=False,
         desc="Maximum abandoned settlement callback threads before callback execution is suspended."),
    dict(section="advisor", key="model", store="config.json:advisor.model", env="SPENDGUARD_ADVISOR_MODEL",
         default=config.ADVISOR_REASONING_DEFAULT_MODEL, kind="string", secret=False,
         desc="Model for the advisor's REASONING (insight synthesis + `optimize`). Realtime; must exist in pricing.py. "
              "The built-in default is the successor the model catalog records for its retired opus records."),
    dict(section="advisor", key="default_model", store="config.json:advisor.default_model",
         env="SPENDGUARD_DEFAULT_MODEL", default=config.UNNAMED_CALL_DEFAULT_MODEL, kind="string", secret=False,
         desc="The model used when the caller names none (an unnamed adapters.call / vision). Must resolve to a "
              "priced, routable CHAT model in the model catalog; when it is not usable on this host, an unnamed "
              "call falls back to the catalog's cheapest priced routable chat model and says which model was used "
              "and why (model_default_reason + a one-time warning)."),
    dict(section="advisor", key="embed_model", store="config.json:advisor.embed_model",
         env="SPENDGUARD_EMBED_MODEL", default=None, kind="string|null", secret=False,
         desc="The embedding model used when the caller names none. Unset keeps the catalog resolution: the "
              "catalog's cheapest OpenAI embedding model (model_catalog.embedding_models), then the last-resort "
              "built-in fail-safe when the catalog curates none."),
    dict(section="advisor", key="recall_model", store="config.json:advisor.recall_model",
         env="SPENDGUARD_RECALL_MODEL", default=config.RECALL_DEFAULT_MODEL, kind="string", secret=False,
         desc="Model for the agentic RECALL pass (conv.classify_evidence) — a high-volume yes/no classification "
              "over the whole corpus. The built-in default is the model catalog's recorded successor to the "
              "retired nano default; classifications are cached by content hash, not keyed to the model id."),
    dict(section="advisor", key="adjudicator_model", store="config.json:advisor.adjudicator_model",
         env="SPENDGUARD_ADVISOR_ADJUDICATOR_MODEL", default=config.ADVISOR_ADJUDICATOR_DEFAULT_MODEL,
         kind="string", secret=False,
         desc="Model for the OPUS-tier ADJUDICATOR in the two-tier requirement judge (bakeoff/effort-titration "
              "--requirement-aware): the cheap screen rules the confident calls, this stronger model rules the "
              "rest. Realtime; must exist in pricing.py."),
    dict(section="advisor", key="full_snapshot_verify_max_seconds",
         store="config.json:advisor.full_snapshot_verify_max_seconds", env=None,
         default=None, kind="float", secret=False,
         desc="Maximum duration of one background full-snapshot verification attempt; unset uses the built-in limit."),
    dict(section="advisor", key="full_snapshot_verify_initial_seconds",
         store="config.json:advisor.full_snapshot_verify_initial_seconds", env=None,
         default=None, kind="float", secret=False,
         desc="Initial verification budget before throughput is measured; unset uses the queue's configured budget."),
    dict(section="advisor", key="full_snapshot_verify_growth",
         store="config.json:advisor.full_snapshot_verify_growth", env=None,
         default=None, kind="float", secret=False,
         desc="Multiplier for interrupted verification budgets and measured throughput estimates."),
    dict(section="advisor", key="full_snapshot_verification_budget_seconds",
         store="config.json:advisor.full_snapshot_verification_budget_seconds", env=None,
         default=None, kind="float", secret=False,
         desc="Background queue budget for starting full-snapshot verification; unset uses the built-in limit."),
    dict(section="advisor", key="full_snapshot_retry_initial_seconds",
         store="config.json:advisor.full_snapshot_retry_initial_seconds", env=None,
         default=None, kind="float", secret=False,
         desc="Initial delay before retrying a transient full-snapshot verification failure."),
    dict(section="advisor", key="full_snapshot_retry_max_seconds",
         store="config.json:advisor.full_snapshot_retry_max_seconds", env=None,
         default=None, kind="float", secret=False,
         desc="Maximum delay between retries of a transient full-snapshot verification failure."),
    dict(section="advisor", key="full_snapshot_retry_growth",
         store="config.json:advisor.full_snapshot_retry_growth", env=None,
         default=None, kind="float", secret=False,
         desc="Multiplier for successive transient full-snapshot verification retry delays."),
    dict(section="advisor", key="full_snapshot_removals_per_tick",
         store="config.json:advisor.full_snapshot_removals_per_tick", env=None,
         default=None, kind="int", secret=False, minimum=1,
         desc="Maximum verified-older full snapshots removed by one background retention tick."),
    dict(section="advisor", key="full_snapshot_backlog_limit",
         store="config.json:advisor.full_snapshot_backlog_limit", env=None,
         default=None, kind="int", secret=False,
         desc="Prunable verified-older snapshot count above which retention health is RED."),
    dict(section="advisor", key="full_snapshot_deferral_count_limit",
         store="config.json:advisor.full_snapshot_deferral_count_limit", env=None,
         default=None, kind="int", secret=False,
         desc="Consecutive full-snapshot verification deferrals that trigger a health warning."),
    dict(section="advisor", key="full_snapshot_deferral_age_limit_seconds",
         store="config.json:advisor.full_snapshot_deferral_age_limit_seconds", env=None,
         default=None, kind="float", secret=False,
         desc="Age of a full-snapshot verification deferral streak that triggers a health warning."),
    dict(section="advisor", key="default_reasoning", store="config.json:advisor.default_reasoning",
         env="SPENDGUARD_DEFAULT_REASONING", default=None, kind="string", secret=False,
         desc="Set to 'best-value' to make DELEGATED calls opt into best-value routing automatically: a LABELLED "
              "call (carries intent/sig) that did NOT pin a model or set an explicit reasoning is routed to the "
              "cheapest (model, effort) whose MEASURED quality holds for the intent — lanes-first, metered fallback. "
              "OFF by default (unset). Never overrides an explicit reasoning, a pinned (no_substitution) call, a "
              "probe, or an UNLABELLED call; degrades to the caller's own model when there is no measured evidence, "
              "so it can only ever pick a measured-equal-or-better arm — never a blind swap. Opt-in per repo/agent, "
              "reversible; watch `spendguard savings` (did it save?) and `spendguard advise` good% (did quality hold?)."),
    dict(section="advisor", key="weekly_cap_guard.enabled",
         store="config.json:advisor.weekly_cap_guard.enabled", env=None,
         default=WEEKLY_CAP_GUARD_ENABLED_DEFAULT, kind="bool", secret=False,
         desc="Enable the Claude Code weekly-cap PreToolUse guard. The global GATE_DISABLE kill switch also disables it."),
    dict(section="advisor", key="weekly_cap_guard.block_below_frac_left",
         store="config.json:advisor.weekly_cap_guard.block_below_frac_left", env=None,
         default=WEEKLY_CAP_GUARD_THRESHOLD_DEFAULT, kind="float", secret=False,
         desc="Deny configured on-plan spawn tools and raw codex exec below this Anthropic weekly fraction-left (0..1)."),
    dict(section="advisor", key="weekly_cap_guard.on_unknown",
         store="config.json:advisor.weekly_cap_guard.on_unknown", env=None,
         default=WEEKLY_CAP_GUARD_ON_UNKNOWN_DEFAULT, kind="enum:block,warn", secret=False,
         desc="Whether an unavailable Anthropic weekly quota reading blocks guarded spawns or only warns."),
    dict(section="advisor", key="weekly_cap_guard.blocked_spawn_tools",
         store="config.json:advisor.weekly_cap_guard.blocked_spawn_tools", env=None,
         default=WEEKLY_CAP_GUARD_BLOCKED_SPAWN_TOOLS_DEFAULT, kind="json", secret=False,
         desc="Claude Code tool names that create on-plan subagents and are eligible for weekly-cap denial."),
    dict(section="advisor", key="route_through_queue", store="config.json:advisor.route_through_queue",
         env="SPENDGUARD_ROUTE_THROUGH_QUEUE", default=True, kind="bool", secret=False,
         desc="Route EVERY labelled synchronous adapters.call through the durable lane_queue: each call gets a leased "
              "queue row (observability + crash-recovery + priority/SLA metadata) settled when it returns, run via its "
              "NORMAL path (model + lane preference UNCHANGED -- this RECORDS + manages the call, it does not "
              "re-execute it). ON by default now that the queue write is POOLED (~46us/call): recording every call is "
              "cheap and a non-deliberate record failure runs the call UNRECORDED (never gates the result). Never "
              "routes the internal _no_guard recursion, a probe, an UNLABELLED call, or a call already inside a routed "
              "record (no double-record, no loop). Opt OUT with false / SPENDGUARD_ROUTE_THROUGH_QUEUE=0, reversible."),
    dict(section="advisor", key="auto_fresh", store="config.json:advisor.auto_fresh", env="SPENDGUARD_AUTO_FRESH",
         default="weekly", kind="enum:off,weekly,daily", secret=False,
         desc="Auto-refresh Learnings from RECENT activity (caged review of the top intents, caps.meta-bounded) "
              "when the daily report runs. off = manual `spendguard review --run` only."),
    dict(section="advisor", key="judge_model", store="config.json:advisor.judge_model", env="SPENDGUARD_ADVISOR_JUDGE_MODEL",
         default=advisor_judge_schema_default(), kind="string", secret=False,
         desc="Model for BULK quality reconstruction/judging. Batch API; must exist in pricing.py."),
    dict(section="advisor", key="lane_models", store="config.json:advisor.lane_models", default=None,
         kind="json|null", secret=False,
         desc="{lane: model} — the representative model each subscription plan offers, e.g. "
              "{\"codex\":\"gpt-5.5\",\"gemini\":\"gemini-3.7-flash-high\",\"zai-coding\":\"glm-4.6\"}. The "
              "load-balancer's substitute CANDIDATES (lane_balance.candidate_models); unset → nothing to propose."),
    dict(section="advisor", key="provider_base_model", store="config.json:advisor.provider_base_model", default=None,
         kind="json|null", secret=False,
         desc="{provider: model} — an OPERATOR OVERRIDE of each provider's RELIABLE BASE model (the SSOT default is "
              "model_catalog.provider_base, flagged per provider in the catalog). The base is the LAST-RESORT tier-3 "
              "fallback when a chosen model's $0 lane AND its metered API both fail, so a vendor slot still yields "
              "SOME answer (LABELLED base_fallback) rather than an error. This map WINS over the catalog for the "
              "providers it names; a provider named in neither -> no tier-3 for it (the chain ends at metered). The "
              "code never guesses or hardcodes a model id. Same-provider only, so a consensus panel keeps its vendor "
              "identity."),
    dict(section="advisor", key="base_fallback_default", store="config.json:advisor.base_fallback_default",
         env="SPENDGUARD_BASE_FALLBACK_DEFAULT", default=True, kind="bool", secret=False,
         desc="Whether the tier-3 provider-base fallback is ON by default for a normal call (so a vendor slot yields "
              "SOME answer when the chosen model's lane AND metered API both fail). Default true. It is ALWAYS off "
              "for a pinned/measurement call (no_substitution / metered_only — where the model IS the measurement) "
              "and for a tiny probe; those rely on transient retry + a measured deadline instead. Set false to make "
              "every call opt IN explicitly (adapters.call base_fallback=True)."),
    dict(section="advisor", key="tiers", store="config.json:advisor.tiers", default=None,
         kind="json|null", secret=False,
         desc="{group: [models YOU declare interchangeable for it]} — named ROUTING GROUPS a fungible caller can "
              "request instead of pinning a model, e.g. {\"cheap\":[\"glm-5.3\",\"gpt-5.6-luna\"],\"strong\":"
              "[\"gpt-5.6-sol\",\"claude-opus-4-8\"]}. YOU decide which of your own models belong in a group (the "
              "capability judgement is yours, made once here — the code asserts nothing); route_utility.rank_for_tier "
              "then water-fills that group across whichever $0 lane / cheapest credit is best RIGHT NOW (pace-aware). "
              "A lane serves a group when its advisor.lane_models base is in the group's list. Unset → no group "
              "routing. This is how a 7thsense-style caller asks for 'my cheap group' and gets the best-value one."),
    dict(section="reliability", key="lane_timeouts_s", store="config.json:reliability.lane_timeouts_s",
         env=None, default={}, kind="json", secret=False, merge_mapping=True,
         desc="Per-lane probe timeouts in seconds as a JSON object; entries merge by lane, with null removing an override."),
    dict(section="reliability", key="health_stale_hours", store="config.json:reliability.health_stale_hours",
         env="SPENDGUARD_RELIABILITY_HEALTH_STALE_HOURS", default=48, kind="float", secret=False,
         desc="Age in hours after which a cached health result is labelled stale."),
    dict(section="reliability", key="probe_models", store="config.json:reliability.probe_models", default=None,
         kind="json|null", secret=False,
         desc="{provider: model} — pin the exact model `spendguard reliability --run` / the spendguard_health MCP "
              "tool probes for a provider, so the check verifies the id you DEPEND on (e.g. "
              "{\"moonshot\":\"kimi-k3\"}) rather than the cheapest served one. Unset → prefer a configured model, "
              "else the cheapest served with output pricing."),
    dict(section="advisor", key="compaction_context_tokens", store="config.json:advisor.compaction_context_tokens",
         env="SPENDGUARD_COMPACTION_CONTEXT_TOKENS", default=100000, kind="int", secret=False,
         desc="Re-read context size (in_tok + cache_read + cache_write, per turn) above which a Claude Code "
              "conversation is a COMPACTION CANDIDATE — every turn re-reads this much context at the cache-read rate, "
              "so a session sustaining it is expensive to keep alive. This THRESHOLD only pre-filters which sessions "
              "`claude-code context` surfaces; whether the retained context is still worth its per-turn cost is an "
              "agentic judgement, never decided by this number. Absolute (the re-read COST is absolute), not a "
              "fraction of any model's window."),
    dict(section="advisor", key="compaction_min_turns", store="config.json:advisor.compaction_min_turns",
         env="SPENDGUARD_COMPACTION_MIN_TURNS", default=5, kind="int", secret=False,
         desc="How many of a conversation's most-recent turns must ALL exceed compaction_context_tokens before it is "
              "flagged — so a single large turn is not mistaken for a sustained large context. Configurable."),
    dict(section="residency_gate", key="enabled", store="config.json:residency_gate.enabled",
         env="SPENDGUARD_RESIDENCY_NUDGE", default=RESIDENCY_NUDGE_ENABLED_DEFAULT, kind="bool", secret=False,
         desc="Master kill switch for the non-blocking PostToolUse residency nudge; GATE_DISABLE also disables it."),
    dict(section="residency_gate", key="min_result_bytes", store="config.json:residency_gate.min_result_bytes",
         env="SPENDGUARD_RESIDENCY_MIN_RESULT_BYTES", default=RESIDENCY_MIN_RESULT_BYTES_DEFAULT, kind="int", secret=False,
         desc="Minimum PostToolUse result size eligible for a residency warning."),
    dict(section="residency_gate", key="min_turns", store="config.json:residency_gate.min_turns",
         env="SPENDGUARD_RESIDENCY_MIN_TURNS", default=RESIDENCY_MIN_TURNS_DEFAULT, kind="int", secret=False,
         desc="Session-turn threshold for the residency warning's long-session gate."),
    dict(section="residency_gate", key="min_resident_tokens", store="config.json:residency_gate.min_resident_tokens",
         env="SPENDGUARD_RESIDENCY_MIN_RESIDENT_TOKENS", default=RESIDENCY_MIN_CONTEXT_TOKENS_DEFAULT, kind="int", secret=False,
         desc="Current resident-context threshold that can satisfy the long-session gate when min_turns is not met."),
    dict(section="residency_gate", key="remaining_turns_est", store="config.json:residency_gate.remaining_turns_est",
         env="SPENDGUARD_RESIDENCY_REMAINING_TURNS_EST", default=RESIDENCY_REMAINING_TURNS_DEFAULT, kind="int", secret=False,
         desc="Assumed remaining turns used to price keeping a tool result in the conversation."),
    dict(section="residency_gate", key="subagent_return_tokens", store="config.json:residency_gate.subagent_return_tokens",
         env="SPENDGUARD_RESIDENCY_SUBAGENT_RETURN_TOKENS", default=RESIDENCY_SUBAGENT_RETURN_TOKENS_DEFAULT, kind="int", secret=False,
         desc="Bounded return size used in the subagent cost counterfactual."),
    dict(section="residency_gate", key="receipt_top_n", store="config.json:residency_gate.receipt_top_n",
         env="SPENDGUARD_RESIDENCY_RECEIPT_TOP_N", default=RESIDENCY_RECEIPT_TOP_CONTRIBUTORS_DEFAULT, kind="int", secret=False,
         desc="Maximum resident contributors rendered by receipt and doctor."),
    dict(section="residency_gate", key="hook_timeout_seconds", store="config.json:residency_gate.hook_timeout_seconds",
         env="SPENDGUARD_RESIDENCY_HOOK_TIMEOUT_SECONDS", default=RESIDENCY_HOOK_TIMEOUT_SECONDS_DEFAULT,
         kind="int", secret=False, desc="Host hook timeout for the fail-open PostToolUse residency advisory."),
    dict(section="advisor", key="precompact_guidance_file", store="config.json:advisor.precompact_guidance_file",
         env="SPENDGUARD_PRECOMPACT_GUIDANCE_FILE", default=None, kind="string|null", secret=False,
         desc="Path to the PreCompact PRESERVATION-GUIDANCE text spendguard injects on every compaction (task goal + "
              "[DONE]/[NEXT] markers, every decision+rationale, all paths/ids/numbers, next action, open questions) — "
              "it cuts the measured ~19% auto-compaction loss. Unset → the compaction review's generated "
              "compaction_review/precompact_guidance.txt if present, else a small bundled fallback. Re-running the "
              "review regenerates the file; nothing here is hardcoded."),
    dict(section="advisor", key="compact_snippet_file", store="config.json:advisor.compact_snippet_file",
         env="SPENDGUARD_COMPACT_SNIPPET_FILE", default=None, kind="string|null", secret=False,
         desc="Path to the ready-to-paste EFFECTIVE '/compact <instructions>' one-liner that `spendguard claude-code "
              "compact` prints (preserve goal/decisions/paths, collapse exploration). Unset → the review's "
              "compaction_review/compact_snippet.txt if present, else a bundled fallback. The PreCompact hook injects "
              "the same intent automatically, so this is for an explicit manual /compact or the model's use."),
    dict(section="advisor", key="lane_pace_weight", store="config.json:advisor.lane_pace_weight",
         env="SPENDGUARD_LANE_PACE_WEIGHT", default=2.0, kind="float", secret=False,
         desc="How strongly BEHIND-pace plans are preferred in lane ranking. A plan that has spent less than its "
              "elapsed window fraction (lane_economics.pace_by_lane > 0) gets score += pace × this weight, so "
              "discretionary work fills a plan that would otherwise waste its allowance at reset. 0 = ignore pace "
              "(rank on headroom alone); higher = chase 100%-of-window utilisation harder."),
    dict(section="advisor", key="lane_balance_margin", store="config.json:advisor.lane_balance_margin",
         env="SPENDGUARD_LANE_BALANCE_MARGIN", default=0.5, kind="float", secret=False,
         desc="Load-balance sensitivity: proactively route an intent to an idle substitute plan when that plan sits "
              "more than this many x-of-fee BELOW the primary's utilisation. Higher = shed only big imbalances; "
              "lower = spread more aggressively. The margin that stops thrashing once plans are even."),
    dict(section="advisor", key="lane_idle_ratio", store="config.json:advisor.lane_idle_ratio", default=0.5,
         kind="float", secret=False,
         desc="Below this x-of-fee est-value a plan reads as IDLE in `spendguard lanes --balance` (display only)."),
    dict(section="advisor", key="lane_hot_ratio", store="config.json:advisor.lane_hot_ratio", default=1.5,
         kind="float", secret=False,
         desc="Above this x-of-fee est-value a plan reads as HOT in `spendguard lanes --balance` (display only)."),
    dict(section="routing", key="max_plan_fraction", store="config.json:routing.max_plan_fraction",
         env="SPENDGUARD_MAX_PLAN_FRACTION", default=0.05, kind="float", secret=False,
         desc="Maximum fraction of a measured plan allowance one call or fan may consume without explicit auth."),
    dict(section="routing", key="avoid_claude_lane", store="config.json:routing.avoid_claude_lane",
         env="SPENDGUARD_AVOID_CLAUDE_LANE", default=True, kind="bool", secret=False,
         desc="Exclude Anthropic subscription lanes when another ready lane can serve; refuse sole-lane use without auth."),
    dict(section="agent_spawn_gate", key="near_cap_remaining_pct",
         store="config.json:agent_spawn_gate.near_cap_remaining_pct",
         env="SPENDGUARD_AGENT_GATE_NEAR_CAP_REMAINING_PCT", default=25, kind="float", secret=False,
         desc="Deny reroutable Agent/Task spawns when the hosting plan has at most this percentage remaining. "
              "Paid overage always activates the gate regardless of this threshold."),
    dict(section="agent_spawn_gate", key="plan_lane", store="config.json:agent_spawn_gate.plan_lane",
         env="SPENDGUARD_AGENT_GATE_PLAN_LANE", default=None, kind="string|null", secret=False,
         desc="Subscription lane consumed by Agent/Task spawns. Unset uses the lane_registry row marked "
              "subagent_host; set this for a different hosting plan without changing source."),
    dict(section="plan_admission", key="remaining_pct", store="config.json:plan_admission.remaining_pct",
         env="SPENDGUARD_PLAN_ADMISSION_REMAINING_PCT", default=0.0, kind="float", secret=False,
         desc="Refuse or redirect labelled, substitutable adapters.call traffic when its plan lane has at most this "
              "percentage remaining. Paid overage always activates admission. 0 means enforce at the plan boundary."),
    dict(section="plan_admission", key="availability_fallback", store="config.json:plan_admission.availability_fallback",
         default=True, kind="bool", secret=False,
         desc="When a capped/shed-from plan has NO pre-confirmed substitute for a SUBSTITUTABLE call, serve it on the "
              "best ready ALTERNATIVE lane (availability-based) instead of refusing. The proven substitute is still "
              "preferred; this is the fallback. False restores the conservative proven-only posture (a call errors when "
              "no proven substitute exists). Pinned/measurement calls are unaffected (they never reach plan admission)."),
    dict(section="advisor", key="shed_lanes", store="config.json:advisor.shed_lanes", env="SPENDGUARD_SHED_LANES",
         default="", kind="str", secret=False,
         desc="Comma list of lanes to PROACTIVELY shed substitutable work off — treated as at-risk even when NOT "
              "capped, so work routes to the other free lanes to preserve this plan's quota (e.g. 'claude-code' to keep "
              "the weekly window for the agent). Provider-agnostic. A proactively-shed lane that has no ready "
              "alternative KEEPS serving (it is available — shedding is a preference, not exhaustion). Empty = shed only "
              "when actually capped/on overage. The environment variable overrides the saved list for one process; "
              "`none` there protects no lane."),
    dict(section="advisor", key="codex_daemon_broker_attach_timeout_s",
         store="config.json:advisor.codex_daemon_broker_attach_timeout_s", env=None,
         default=config.CODEX_BROKER_ATTACH_TIMEOUT_DEFAULT_S, kind="float", secret=False,
         desc="Seconds allowed to attach to the running Codex broker; defaults to the legacy connect setting if set."),
    dict(section="advisor", key="codex_daemon_broker_owner_start_timeout_s",
         store="config.json:advisor.codex_daemon_broker_owner_start_timeout_s", env=None,
         default=config.CODEX_BROKER_OWNER_START_TIMEOUT_DEFAULT_S, kind="float", secret=False,
         desc="Separate seconds allowed to launch the Codex broker owner when its lock is available."),
    dict(section="advisor", key="codex_daemon_socket_path", store="config.json:advisor.codex_daemon_socket_path",
         env=None, default=None, kind="str|null", secret=False,
         desc="Override the single host-wide Codex broker socket path."),
    dict(section="advisor", key="codex_delegate_mcp_allowlist",
         store="config.json:advisor.codex_delegate_mcp_allowlist", env=None, default=[], kind="list", secret=False,
         desc="Names of configured Codex MCP servers permitted in delegated workers; empty disables all."),
    dict(section="advisor", key="codex_daemon_pool_size", store="config.json:advisor.codex_daemon_pool_size",
         env="SPENDGUARD_CODEX_DAEMON_POOL_SIZE", default=CODEX_POOL_SIZE_DEFAULT, kind="int", secret=False,
         desc="Always-warm exclusive Codex workers behind the single host broker; one restores single-child capacity."),
    dict(section="advisor", key="codex_workspace_write_network_access",
         store="config.json:advisor.codex_workspace_write_network_access",
         env=config.CODEX_WORKSPACE_WRITE_NETWORK_ACCESS_ENV,
         default=config.CODEX_WORKSPACE_WRITE_NETWORK_ACCESS_DEFAULT,
         kind="bool", secret=False,
         desc="Set networkAccess on the explicit per-turn workspace-write sandbox policy used by agentic delegates. "
              "An explicit policy replaces the config.toml-derived policy, so this field must always be sent or "
              "Codex defaults it to false. Set false to deny agentic delegates network access."),
    dict(section="advisor", key="codex_read_only_network_access",
         store="config.json:advisor.codex_read_only_network_access",
         env=config.CODEX_READ_ONLY_NETWORK_ACCESS_ENV, default=config.CODEX_READ_ONLY_NETWORK_ACCESS_DEFAULT,
         kind="bool", secret=False,
         desc="Set networkAccess on the explicit per-turn read-only sandbox policy used by the one-shot "
              "comprehension lane. An explicit policy replaces the config.toml-derived policy, so this field must "
              "always be sent or Codex defaults it to false. Set true to allow comprehension turns network access."),
    dict(section="advisor", key="codex_daemon_lease_idle_s",
         store="config.json:advisor.codex_daemon_lease_idle_s",
         env="SPENDGUARD_CODEX_DAEMON_LEASE_IDLE_S", default=config.CODEX_DAEMON_LEASE_IDLE_S_DEFAULT,
         kind="float", secret=False,
         desc="Reclaim a leased Codex worker after this many seconds without progress."),
    dict(section="advisor", key="codex_daemon_lease_max_s",
         store="config.json:advisor.codex_daemon_lease_max_s",
         env="SPENDGUARD_CODEX_DAEMON_LEASE_MAX_S", default=config.CODEX_DAEMON_LEASE_MAX_S_DEFAULT,
         kind="float", secret=False,
         desc="Absolute runaway backstop for a Codex lease, in seconds."),
    dict(section="advisor", key="codex_daemon_pool_isolate_homes",
         store="config.json:advisor.codex_daemon_pool_isolate_homes",
         env="SPENDGUARD_CODEX_DAEMON_POOL_ISOLATE_HOMES", default=False, kind="enum:true,false", secret=False,
         desc="Give each Codex worker a private home with copied auth/config; default shares the existing Codex home."),
    dict(section="advisor", key="codex_daemon_pool_health_interval_s",
         store="config.json:advisor.codex_daemon_pool_health_interval_s",
         env="SPENDGUARD_CODEX_DAEMON_POOL_HEALTH_INTERVAL_S", default=25.0, kind="float", secret=False,
         desc="Positive interval between poll-only worker health checks and independent restarts."),
    dict(section="advisor", key="codex_daemon_pool_home_root", store="config.json:advisor.codex_daemon_pool_home_root",
         env="SPENDGUARD_CODEX_DAEMON_POOL_HOME_ROOT", default=None, kind="str|null", secret=False,
         desc="Optional root for isolated worker homes; otherwise stored under the spendguard home."),
    dict(section="advisor", key="executor", store="config.json:advisor.executor", env="SPENDGUARD_ADVISOR_EXECUTOR",
         default="api", kind="enum:api,claude-code,codex,zai-coding,pool", secret=False,
         desc="Where spendguard's OWN meta prompts run: api = metered API under caps.meta (default); "
              "claude-code = one-shot headless `claude -p` on the Anthropic plan (anthropic-model prompts only); "
              "codex = headless `codex exec` on the ChatGPT plan (openai-model prompts only); "
              "zai-coding = z.ai GLM Coding Plan over its Anthropic-compatible endpoint (zai-model prompts only, "
              "key ZAI_CODING_API_KEY); pool = ALL lanes, "
              "each serving its own provider — a prompt never runs on a different provider's plan than the model "
              "the advisor chose ($0 billed; value on the est-value axis; the provider key env var is stripped "
              "from the child so a plan call can never silently become metered). Any lane failure cools that "
              "lane (advisor.pool_cooldown_s) and falls back to the API path."),
    dict(section="advisor", key="lane_bandit", store="config.json:advisor.lane_bandit", env="SPENDGUARD_LANE_BANDIT",
         default=False, kind="enum:true,false", secret=False,
         desc="Enable the LEARNED cross-lane router (a decaying bandit): `delegate` picks the lane it has learned "
              "wins for an intent (equal-start → bake-off-judge → exploit), and the MAIN path sheds allow-listed "
              "intents (advisor.bandit_intents) to the learned lane. Relearns as models change. Default off. See "
              "`spendguard lanes --learn` / `--bakeoff` / `--estimate`."),
    dict(section="advisor", key="bandit_intents", store="config.json:advisor.bandit_intents", default=None,
         kind="json|null", secret=False,
         desc="Allowlist of intents the MAIN-path bandit may redirect to another lane — ONLY name intents SAFE to "
              "run on a different model (never work that needs a specific model, e.g. a gpt-5-mini batch). "
              "Empty/unset ⇒ main-path routing stays inert (delegate still learns). e.g. [\"classify\",\"summarize\"]. "
              "Used only when advisor.bandit_mode=allowlist."),
    dict(section="advisor", key="bandit_mode", store="config.json:advisor.bandit_mode", default="allowlist",
         kind="enum:allowlist,optout", secret=False,
         desc="Main-path shedding posture. allowlist (default, conservative): the bandit redirects ONLY intents in "
              "advisor.bandit_intents. optout: it redirects EVERY intent except META and advisor.bandit_denylist — the "
              "'use the idle plans by default' setting that drives non-Claude lane usage up. Either way the arms "
              "exclude the primary lane and quality stays bake-off-learned; deny an intent that needs the primary model."),
    dict(section="advisor", key="bandit_denylist", store="config.json:advisor.bandit_denylist", default=None,
         kind="json|null", secret=False,
         desc="In optout mode, intents the bandit must NEVER redirect off the primary (claude) lane — work that "
              "genuinely needs that model. Ignored in allowlist mode. e.g. [\"vision:extract\",\"legal:review\"]."),
    dict(section="advisor", key="bandit_judge_model", store="config.json:advisor.bandit_judge_model", default=None,
         kind="string", secret=False,
         desc="Cheap model that judges bake-offs (which lane's output is better). Unset → advisor.judge_model "
              "(haiku). ~$0.004 per bake-off; bake-offs run only while an intent is cold or at rate ε."),
    dict(section="advisor", key="queue_lease_s", store="config.json:advisor.queue_lease_s", default=300.0,
         kind="float", secret=False,
         desc="Durable lane QUEUE (lane_queue): how long a drainer's lease on a task holds before it is reclaimed "
              "as a crashed worker (returned to pending, or failed if attempts are exhausted). `spendguard lanes "
              "--enqueue` adds work at any utilization; `--drain` runs it onto idle lanes at $0."),
    dict(section="advisor", key="queue_batch", store="config.json:advisor.queue_batch", default=0,
         kind="int", secret=False,
         desc="Tasks a drain round leases at once. 0 ⇒ the dispatch global-concurrency default (never a second "
              "hardcoded number). The batch fans across lanes via bulk_delegate (governor-bounded)."),
    dict(section="advisor", key="queue_max_attempts", store="config.json:advisor.queue_max_attempts", default=10,
         kind="int", secret=False,
         desc="Durable retry budget: how many times a queued task with a TRANSIENT failure (vendor_call.RETRYABLE — "
              "transport/overloaded) is re-enqueued before it is marked failed — the home of the retry-to-10 "
              "reliability guarantee, spent ONLY on transient outcomes. A DETERMINISTIC failure fails fast and does "
              "not consume this budget; a capacity block (dispatch_saturated) is NOT a failure and PARKS instead "
              "(queue_max_parks / queue_park_backoff_s)."),
    dict(section="advisor", key="queue_park_backoff_s", store="config.json:advisor.queue_park_backoff_s", default=10.0,
         kind="float", secret=False,
         desc="PARKING backpressure (Step 4): a queued task that could not get a governor slot (dispatch_saturated) "
              "never ran, so it is DEFERRED this many seconds and retried when capacity frees — NOT failed, and NOT "
              "immediately re-leased into the same saturation. Bounded by queue_max_parks and by the task's own SLA "
              "deadline (a park never pushes a call past the deadline it promised). This is what keeps 'no user sees a "
              "429' true under the durable queue at high utilization."),
    dict(section="advisor", key="queue_max_parks", store="config.json:advisor.queue_max_parks", default=50,
         kind="int", secret=False,
         desc="A no-SLA task gives up (→ failed) after this many capacity deferrals, the safety ceiling so a "
              "permanently-saturated vendor can't park a task forever. An SLA task is bounded first by its deadline."),
    dict(section="advisor", key="queue_idle_rounds", store="config.json:advisor.queue_idle_rounds", default=2,
         kind="int", secret=False,
         desc="A foreground `--drain` stops after this many consecutive EMPTY leases (the backlog is drained). "
              "`--drain --forever` (a daemon) ignores this and waits for new work instead."),
    dict(section="advisor", key="queue_idle_sleep", store="config.json:advisor.queue_idle_sleep", default=2.0,
         kind="float", secret=False,
         desc="Seconds a drainer waits between empty leases and between load-ceiling re-checks."),
    dict(section="advisor", key="queue_load_ceiling", store="config.json:advisor.queue_load_ceiling", default=0.0,
         kind="float", secret=False,
         desc="LOCAL-machine guard: pause leasing while the 1-min load average exceeds this (subprocess lanes on a "
              "thrashing box only make it worse). 0 ⇒ off. The lane-saturation case is handled separately by the "
              "dispatch governor; this is the CPU-saturation case."),
    dict(section="advisor", key="queue_retain_days", store="config.json:advisor.queue_retain_days", default=7.0,
         kind="float", secret=False,
         desc="Terminal queue rows (done/failed) older than this are archived to lane_queue_archive.jsonl (a "
              "reviewable log) and removed from the live queue, so it never accumulates forever. Recent terminal "
              "rows stay for `spendguard lanes --queue`. A drain purges at most hourly (queue_purge_min_interval_s); "
              "`--purge` runs it on demand."),
    dict(section="advisor", key="queue_vacuum_pages", store="config.json:advisor.queue_vacuum_pages", default=8192,
         kind="int", secret=False, desc="Maximum free queue pages reclaimed by each incremental-vacuum pass."),
    dict(section="advisor", key="ledger_space_interval_seconds", store="config.json:advisor.ledger_space_interval_seconds",
         default=config.LEDGER_SPACE_INTERVAL_SECONDS_DEFAULT, kind="float", secret=False,
         desc="Minimum seconds between background ledger space measurement attempts."),
    dict(section="advisor", key="queue_blocked_retention_days", store="config.json:advisor.queue_blocked_retention_days",
         default=1.0, kind="float", secret=False, desc="Days to retain prompts on gate-blocked queue rows."),
    dict(section="advisor", key="queue_reclaim_min_free_pages", store="config.json:advisor.queue_reclaim_min_free_pages",
         default=128, kind="int", secret=False, desc="Free-page threshold for background queue compaction."),
    dict(section="advisor", key="queue_size_limit_bytes", store="config.json:advisor.queue_size_limit_bytes",
         default=2147483648, kind="int", secret=False,
         desc="Selfcheck fails when lane_queue.db exceeds this configured byte limit."),
    dict(section="advisor", key="queue_freelist_ratio_limit", store="config.json:advisor.queue_freelist_ratio_limit",
         default=0.40, kind="float", secret=False,
         desc="Selfcheck fails when free pages exceed this fraction of all lane_queue.db pages."),
    dict(section="advisor", key="queue_old_terminal_limit", store="config.json:advisor.queue_old_terminal_limit",
         default=0, kind="int", secret=False,
         desc="Selfcheck fails when more terminal rows than this remain past queue_retain_days."),
    dict(section="advisor", key="queue_purge_min_interval_s", store="config.json:advisor.queue_purge_min_interval_s",
         default=3600.0, kind="float", secret=False,
         desc="Minimum seconds between queue purges during draining. Purge is O(terminal rows); leasing is O(batch). "
              "Running the archive+delete every drain cycle (every 300s) scanned the whole terminal set under the "
              "queue write lock and was the lane-drain's 4-minute CPU (measured 2026-10-08). Now a drain purges at "
              "most this often; 0 = every cycle (old behaviour)."),
    dict(section="advisor", key="queue_purge_chunk", store="config.json:advisor.queue_purge_chunk",
         default=2000, kind="int", secret=False,
         desc="Terminal rows purged per transaction. Purge deletes in bounded chunks — each a short BEGIN IMMEDIATE "
              "that releases the write lock between chunks — so clearing a large backlog never holds the lock for "
              "minutes or fetches the whole match-set into memory. The (state, updated_ts) index makes each chunk a "
              "bounded range scan."),
    dict(section="advisor", key="queue_archive_max_mb", store="config.json:advisor.queue_archive_max_mb",
         default=64.0, kind="float", secret=False,
         desc="Size at which purge rotates the live queue archive into a retained compressed numbered segment. "
              "0 disables rotation."),
    dict(section="advisor", key="queue_dedup_interval_s", store="config.json:advisor.queue_dedup_interval_s",
         default=60.0, kind="float", secret=False,
         desc="Minimum seconds between the drain's consumer-side content-addressed dedup passes "
              "(dedup_pending_against_done: fingerprint NULL-fp rows from their own columns, then settle dups-of-done "
              "from cache for $0). Enforced at the DRAIN so re-buy is prevented even when the ENQUEUER runs older code "
              "that inserts NULL-fingerprint rows bypassing enqueue-time dedup (measured 2026-10-10). 0 = every cycle."),
    dict(section="advisor", key="lane_handshake_timeout_s", store="config.json:advisor.lane_handshake_timeout_s",
         default=25, kind="int", secret=False,
         desc="One-time warm-daemon startup/initialize handshake budget for a subscription lane CLI (codex / kimi / "
              "the shared warm_stdio base). Was a hard 60s: a DOWN lane blocked a pool thread for 60s per retry before "
              "falling back to the metered API, so a drain churned on an unavailable lane. 25s fails an unreachable "
              "lane ~2.4x faster while a live lane's cold handshake stays well under it. Raise it if a genuinely slow "
              "cold start needs more."),
    dict(section="lanes", key="headroom_max_usable_age_hours", store="config.json:lanes.headroom_max_usable_age_hours",
         default=3.0, kind="float", secret=False,
         desc="Maximum age in hours of a persisted provider headroom reading used for prompt-lane reservation. "
              "The hourly refresh can miss a run or two; a reading is also unusable after its provider reset. "
              "Non-finite or non-positive values use the default."),
    dict(section="advisor", key="bulk_lanes", store="config.json:advisor.bulk_lanes", env="SPENDGUARD_BULK_LANES",
         default=None, kind="str|null", secret=False,
         desc="CSV subset of lanes a bulk `--tier` fan (spendguard lanes --describe / bulk_delegate) is CONFINED to — "
              "e.g. 'codex,gemini,zai-coding' keeps bulk work OFF the Anthropic (claude-code) lane so it never burns "
              "the Max plan. The env SPENDGUARD_BULK_LANES or `--lanes` still override per-run; this makes it a "
              "persistent default instead of an export in every shell/LaunchAgent. null = all enabled lanes."),
    dict(section="callio", key="snip_chars", store="config.json:callio.snip_chars", env="SPENDGUARD_CALLIO_SNIP",
         default=800, kind="int", secret=False,
         desc="Chars kept per recovered prompt / output in the call_io corpus. 800 is sized for the caged JUDGE "
              "(enough to rate an answer) and is the storage-bounded default. It is NOT enough to REPLAY a call: "
              "a prompt cut at 800 chars is a different task, so a replay built on truncated rows measures "
              "something other than the work it names. Raise it and re-run `spendguard callio fetch` for a "
              "full-fidelity refill — the provider input/output files are downloadable, so it costs no tokens."),
    dict(section="callio", key="capture_live", store="config.json:callio.capture_live", env="SPENDGUARD_CAPTURE_LIVE",
         default=False, kind="bool", secret=False,
         desc="Record each SERVED realtime/lane workload call's prompt+output into the call_io replay corpus, so "
              "bakeoff / effort-titrate / advise have real tasks to sample for realtime/lane-only intents (no "
              "provider batch to fetch). OPT-IN — full bodies are privacy-sensitive. `callio.store_prompts` is an "
              "accepted synonym for this."),
    dict(section="callio", key="store_prompts", store="config.json:callio.store_prompts", env=None,
         default=False, kind="bool", secret=False,
         desc="Synonym for callio.capture_live — enables storing call_io prompts for replay. NOTE: distinct from "
              "calls.store_prompts, which gates the SEPARATE calls-table snippet corpus, not the call_io replay corpus."),
    dict(section="launchd_health", key="churn_window_seconds", store="config.json:launchd_health.churn_window_seconds",
         env=None, default=300, kind="float", secret=False,
         desc="Observation window in seconds for launchd restart churn."),
    dict(section="launchd_health", key="churn_restart_threshold", store="config.json:launchd_health.churn_restart_threshold",
         env=None, default=3, kind="int", secret=False,
         desc="Restart count within the observation window that signals churn."),
    dict(section="launchd_health", key="churn_stability_seconds", store="config.json:launchd_health.churn_stability_seconds",
         env=None, default=300, kind="float", secret=False,
         desc="Restart-free observation period required to clear a churn warning."),
    dict(section="content_retention", key="enabled", store="config.json:content_retention.enabled", env=None,
         default=True, kind="bool", secret=False,
         desc="Retain complete governed-call prompts, systems, and responses in the machine-local ledger. Default ON; "
              "set false to opt out. This content is age-purged and is never selected by SaaS push paths."),
    dict(section="content_retention", key="retention_days", store="config.json:content_retention.retention_days", env=None,
         default=30, kind="int", secret=False,
         desc="Days to retain complete governed-call content locally. Growth is bounded by age, never by truncating "
              "prompts or responses."),
    dict(section="advisor", key="pool_cooldown_s", store="config.json:advisor.pool_cooldown_s", env="SPENDGUARD_POOL_COOLDOWN_S",
         default=900, kind="float", secret=False,
         desc="After a subscription lane fails (plan window exhausted, CLI missing), skip that lane for this many "
              "seconds (in-process) so bursts of meta prompts go straight to the API instead of hammering a dead lane."),
    dict(section="advisor", key="lane_refusal_error_inline_bytes",
         store="config.json:advisor.lane_refusal_error_inline_bytes", env=None,
         default=1024, kind="int", secret=False,
         desc="Maximum UTF-8 bytes of a lane error kept inline in a refusal decision; larger errors retain a verified "
              "compressed full copy referenced by the decision."),
    dict(section="dispatch", key="lane_concurrency", store="config.json:dispatch.lane_concurrency",
         env="SPENDGUARD_DISPATCH_LANE_CONCURRENCY", default=3, kind="int", secret=False,
         desc="Max concurrent calls sharing ONE subscription lane (all anthropic vendors on claude-code, all "
              "openai on codex, all zai on the GLM plan). A lane is a heavy subprocess (CLI cold-start + context "
              "injection); a small pool beats a swarm and avoids the plan's own concurrency throttle. The dispatch "
              "governor (dispatch.py) queues overflow instead of firing it; a 4-vendor panel touches no limit."),
    dict(section="dispatch", key="lane_admission_poll_ms", store="config.json:dispatch.lane_admission_poll_ms",
         env="SPENDGUARD_DISPATCH_LANE_ADMISSION_POLL_MS", default=100, kind="int", secret=False,
         desc="Milliseconds between cross-process slot and in-process lane window admission checks; bounded by the remaining deadline."),
    dict(section="delegate", key="agentic_timeout_s", store="config.json:delegate.agentic_timeout_s",
         env=None, default=1800, kind="float", secret=False,
         desc="Default deadline in seconds for agentic delegation when the caller does not provide one."),
    dict(section="dispatch", key="lane_aimd_decrease_percent", store="config.json:dispatch.lane_aimd_decrease_percent",
         env="SPENDGUARD_DISPATCH_LANE_AIMD_DECREASE_PERCENT", default=50, kind="int", secret=False,
         desc="Percentage of the shared lane concurrency window retained after a provider rate-limit rejection."),
    dict(section="dispatch", key="lane_aimd_grow_step", store="config.json:dispatch.lane_aimd_grow_step",
         env="SPENDGUARD_DISPATCH_LANE_AIMD_GROW_STEP", default=1, kind="int", secret=False,
         desc="Slots added to the shared lane concurrency window after a successful call."),
    dict(section="dispatch", key="lane_aimd_decrease_debounce_ms", store="config.json:dispatch.lane_aimd_decrease_debounce_ms",
         env="SPENDGUARD_DISPATCH_LANE_AIMD_DECREASE_DEBOUNCE_MS", default=50, kind="int", secret=False,
         desc="Minimum milliseconds between shared lane window decreases."),
    dict(section="dispatch", key="lane_aimd_grow_debounce_ms", store="config.json:dispatch.lane_aimd_grow_debounce_ms",
         env="SPENDGUARD_DISPATCH_LANE_AIMD_GROW_DEBOUNCE_MS", default=200, kind="int", secret=False,
         desc="Minimum milliseconds between shared lane window increases."),
    dict(section="dispatch", key="lane_aimd_lock_timeout_ms", store="config.json:dispatch.lane_aimd_lock_timeout_ms",
         env="SPENDGUARD_DISPATCH_LANE_AIMD_LOCK_TIMEOUT_MS", default=5000, kind="int", secret=False,
         desc="Maximum milliseconds to wait for the shared lane window admission lock during an update."),
    dict(section="dispatch", key="lane_concurrency_grok", store="config.json:dispatch.lane_concurrency_grok",
         env=config.GROK_LANE_CONCURRENCY_ENV, default=config.GROK_LANE_CONCURRENCY_FLOOR,
         kind="int", secret=False,
         desc="Shared Grok admission and warm-leader pool capacity. Values below the measured concurrency floor "
              "are raised to that floor so admission never throttles the executor pool."),
    dict(section="dispatch", key="lane_concurrency_codex", store="config.json:dispatch.lane_concurrency_codex",
         env="SPENDGUARD_DISPATCH_LANE_CONCURRENCY_CODEX", default=None, kind="int|null", secret=False,
         desc="Codex lane concurrency ceiling; unset falls back to dispatch.lane_concurrency."),
    dict(section="dispatch", key="vendor_concurrency", store="config.json:dispatch.vendor_concurrency",
         env="SPENDGUARD_DISPATCH_VENDOR_CONCURRENCY", default=32, kind="int", secret=False,
         desc="CEILING on concurrent metered calls to ONE vendor — the upper bound an adaptive (AIMD) connection window "
              "grows toward. Concurrency is DISCOVERED per vendor: it starts at vendor_concurrency_floor, additively "
              "climbs toward this ceiling on clean success ('push until 429'), and backs off on a 429/529 — so a tolerant "
              "provider runs many in parallel while a touchy one self-throttles, with no single hardcoded cap. Enforced "
              "BOTH in-process AND ACROSS processes (flock slot-files). PER-VENDOR override: dispatch.vendor_concurrency_"
              "<vendor> (e.g. vendor_concurrency_openai=48 to let OpenAI go higher, or =1 to hard-cap a vendor at one). "
              "Per-vendor RPM pacing is separate and OFF by default (env SPENDGUARD_DISPATCH_RPM_<VENDOR>). "
              "SPENDGUARD_DISPATCH_XP_OFF=1 drops cross-process."),
    dict(section="dispatch", key="vendor_concurrency_floor", store="config.json:dispatch.vendor_concurrency_floor",
         env="SPENDGUARD_DISPATCH_VENDOR_CONCURRENCY_FLOOR", default=8, kind="int", secret=False,
         desc="COLD-START concurrent metered calls to one vendor, before the adaptive window has learned anything — the "
              "AIMD window grows INTO each vendor's real limit from here rather than cold-starting a whole wave at the "
              "ceiling (which would 429-storm). Clamped to never exceed the vendor's ceiling, so an explicit low "
              "vendor_concurrency_<vendor> wins. PER-VENDOR override: dispatch.vendor_concurrency_floor_<vendor>."),
    dict(section="dispatch", key="global_concurrency", store="config.json:dispatch.global_concurrency",
         env="SPENDGUARD_DISPATCH_GLOBAL_CONCURRENCY", default=128, kind="int", secret=False,
         desc="Machine-wide ceiling on in-flight LLM calls across ALL vendors/lanes — the last backstop against a "
              "runaway fan-out, set high enough that a multi-vendor fan is bounded by the per-vendor AIMD caps rather "
              "than head-of-lined behind one busy vendor at this global slot. SPENDGUARD_DISPATCH_OFF=1 disables the "
              "governor entirely (every acquire a no-op). Lane concurrency is also co-governed ACROSS processes via "
              "flock slot-files; SPENDGUARD_DISPATCH_XP_OFF=1 disables just that cross-process layer."),
    dict(section="dispatch", key="lane_hedge_ms", store="config.json:dispatch.lane_hedge_ms",
         env="SPENDGUARD_DISPATCH_LANE_HEDGE_MS", default=0, kind="int", secret=False,
         desc="TAIL-HEDGING window in ms; 0 = OFF (the shipped default — hedging spends an extra $0 plan call, so it "
              "is opt-in). When set, a bulk_delegate task that has not returned a served row within this many ms "
              "fires a DUPLICATE on the most-free OTHER lane and takes whichever answers first — rescuing a single "
              "stalled CALL (dynamic dispatch balances LANES; this rescues one slow call). SPARE-CAPACITY-GATED: it "
              "only fires when another lane has a genuinely free slot, so on a saturated bulk fan NO hedge fires (never "
              "a pile-on) and it self-limits to small fans with idle capacity. The hedge is always $0 (no_metered_"
              "fallback). Set it WELL ABOVE the intent's measured p90 (too low wastes plan calls hedging non-"
              "stragglers); a caller may override per-call via bulk_delegate(hedge_ms=…). MEASURED here: honestreview "
              "per-call p90≈11s / p95≈16s / p99≈34s, so 12000 races its slowest ~10% (the tail that dominates a "
              "per-edit fan) while leaving the rest untouched."),
    dict(section="dispatch", key="manage_all", store="config.json:dispatch.manage_all",
         env="SPENDGUARD_DISPATCH_MANAGE_ALL", default=True, kind="bool", secret=False,
         desc="UNIVERSAL ADMISSION: pace EVERY labelled adapters.call through the governor (concurrency + RPM + TPM), "
              "not just governed=True / bulk_delegate fans. This is what makes 'with a managed queue, no user ever "
              "sees a 429' real — otherwise a serial caller (or a consumer's own thread pool) blows a provider's "
              "tokens/minute ceiling because nothing gated it. ON by default and cheap when uncontended: it only "
              "WAITS once a real per-vendor rate is set — RPM via dispatch.rpm_<vendor>, TPM (the tokens/minute axis "
              "that actually 429s) via dispatch.tpm_<vendor> (e.g. SPENDGUARD_DISPATCH_TPM_OPENAI=2000000); both 0 = "
              "concurrency-only. A managed serial call NEVER sheds a $0 lane to the paid API (shed=False — no surprise "
              "spend); it queues within its deadline. SPENDGUARD_DISPATCH_OFF=1 disables all admission underneath."),
    dict(section="dispatch", key="admit_wait_s", store="config.json:dispatch.admit_wait_s",
         env="SPENDGUARD_DISPATCH_ADMIT_WAIT_S", default=None, kind="float", secret=False,
         desc="Shared admission wait budget in seconds. When unset, use the pool's measured median hold time; "
              "until measurements exist, use the documented review-duration bootstrap. Explicit per-call wait_s "
              "overrides this setting."),
    dict(section="dispatch", key="cooldown_cap_s", store="config.json:dispatch.cooldown_cap_s",
         env="SPENDGUARD_DISPATCH_COOLDOWN_CAP_S", default=300, kind="int", secret=False,
         desc="Ceiling (seconds) on any single vendor cooldown set from a 429's Retry-After (self-calibration). The "
              "provider's Retry-After is honored but capped here so a bad/huge value (a misbehaving provider sending "
              "Retry-After: 86400) can never wedge a vendor in an endless cooldown. The learned tokens/minute LIMIT "
              "itself self-heals differently — every success re-observes the real limit and overwrites a transient "
              "reading (latest-wins), so an intermittent bad limit is corrected by the next normal call."),
    dict(section="bulkgate", key="reasoning_out_estimate", store="config.json:bulkgate.reasoning_out_estimate",
         env="SPENDGUARD_BULKGATE_REASONING_OUT_ESTIMATE", default=4000, kind="int", secret=False,
         desc="Output-token estimate SEED for a REASONING model's call-class that has NO measurements yet. Reasoning "
              "(thinking) tokens bill as OUTPUT, so an estimate sized from the visible answer under-counts them badly "
              "(measured: a per_out=160 estimate came in ~9x low on gpt-5.5). bulkgate.maxtokens(sig, model=...) returns "
              "this reasoning-inclusive floor instead of None until real calls land, then the measured p99 (which "
              "already includes reasoning tokens) replaces it. Conservative by design — leans over, never naive-under."),
    dict(section="bulkgate", key="runaway_factor", store="config.json:bulkgate.runaway_factor",
         env="SPENDGUARD_BULKGATE_RUNAWAY_FACTOR", default=3.0, kind="float", secret=False,
         desc="Guardrail E per-call RUNAWAY multiple: a completed call whose out_tok exceeds this factor x the MEASURED "
              "p99 for its class (or its model, when the class is cold) is recorded as a runaway (bulkgate.check_runaway "
              "→ note_runaway → runaways(), shown on `spendguard dispatch`). A reasoning model can emit thousands of "
              "tokens that bill as output while the loose reasoning ceiling never truncates them (the gpt-5.5 incident: "
              "~4,249 out tok vs a ~121 norm). Measured norm only — never a guessed absolute — so it can't accuse a "
              "class whose real outputs are large; it never aborts (a cut reasoning call still bills), only surfaces, "
              "with budget_usd (guardrail D) as the $ backstop. Needs >= 20 measured outputs before it will accuse."),
    dict(section="advisor", key="bulk_lane_tokens_per_second", store="config.json:advisor.bulk_lane_tokens_per_second",
         default={}, kind="json", secret=False,
         desc="Per-lane assumed input tokens per second for sizing bulk call deadlines."),
    dict(section="advisor", key="bulk_default_tokens_per_second", store="config.json:advisor.bulk_default_tokens_per_second",
         default=config.BULK_LANE_DEFAULT_TOKENS_PER_SECOND, kind="float", secret=False,
         desc="Assumed input tokens per second when no lane-specific bulk throughput is declared."),
    dict(section="advisor", key="bulk_deadline_ceiling_s", store="config.json:advisor.bulk_deadline_ceiling_s",
         default=config.BULK_LANE_DEADLINE_CEILING_S, kind="float", secret=False,
         desc="Maximum seconds a lane call deadline may be — the ONE default ceiling for every lane call: a "
              "size-adjusted bulk deadline and a plan-route caller timeout_s are "
              "honoured only up to this ceiling. Per-lane overrides: advisor.lane_deadline_ceilings_s."),
    dict(section="advisor", key="lane_deadline_ceilings_s", store="config.json:advisor.lane_deadline_ceilings_s",
         default={}, kind="json", secret=False, merge_mapping=True,
         desc="Per-lane overrides of advisor.bulk_deadline_ceiling_s as a JSON object {lane: seconds}; entries merge "
              "by lane, with null removing an override. A lane without an entry uses the one default ceiling."),
    dict(section="advisor", key="lane_default_timeouts_s", store="config.json:advisor.lane_default_timeouts_s",
         default={}, kind="json", secret=False, merge_mapping=True,
         desc="The longest a lane call may wait when its caller states no timeout, as a JSON object "
              f"{{lane: seconds}}; a lane without an entry waits {config.LANE_DEFAULT_TIMEOUT_S}. It never limits a "
              "timeout the caller stated: advisor.lane_deadline_ceilings_s does. Read when the lane's executor loads."),
    dict(section="advisor", key="reasoning_deadline_floor_s", store="config.json:advisor.reasoning_deadline_floor_s",
         env="SPENDGUARD_ADVISOR_REASONING_DEADLINE_FLOOR_S", default=90, kind="int", secret=False,
         desc="Deadline floor (seconds) for a REASONING model's call-class that has NO latency measurement yet. A "
              "reasoning model needs time to THINK before it writes; until measured, a tight caller deadline would cut "
              "it MID-reasoning — the provider bills the reasoning tokens, no output returns, the local ledger records "
              "$0 (bulkgate.note_deadline_cancel). vendor_call.time_budget floors the unmeasured deadline here so the "
              "first calls finish; the measured p99 (and the deadline-hit floor, which pushes the budget UP after a "
              "cut) replace it once observations land. Only lifts UP, clamped to the ceiling. TIME twin of "
              "bulkgate.reasoning_out_estimate (the TOKEN seed)."),
    dict(section="ask", key="default_vendors", store="config.json:ask.default_vendors",
         env="SPENDGUARD_ASK_DEFAULT_VENDORS", default=None, kind="string|null", secret=False,
         desc="Default cross-LLM panel for `spendguard.ask` / `spendguard ask` when the caller names none — a "
              "comma-separated 'vendor:model' list (e.g. anthropic:claude-opus-4-8,openai:gpt-5.5,moonshot:kimi-k3,"
              "zai:glm-5.3). No model ids are hardcoded in code; a deployment sets its own panel here once, then "
              "callers can omit `vendors` and just pick HOW MANY to use with n=. Unset → the caller must pass vendors."),
    dict(section="keys", key="key_profile", store=".spendguard.json:key_profile", env="SPENDGUARD_KEY_PROFILE",
         default=None, kind="string|null", secret=False,
         desc="Per-repo key selection: with key_profile=<name>, provider keys resolve from `<VAR>__<name>` entries "
              "in ~/.spendguard/keys.env (e.g. ANTHROPIC_API_KEY__lmm) instead of the unsuffixed defaults — so one "
              "global keys.env holds every workspace/project-scoped key and each repo picks its own. A REAL "
              "environment variable always wins. Pair with provider-side scoping (OpenAI project keys / Anthropic "
              "workspace keys) to get per-repo billing truth from the provider itself."),
    dict(section="safety", key="keep_backups", store="config.json", env="SPENDGUARD_KEEP_BACKUPS",
         default="3", kind="int", secret=False,
         desc="How many TIMESTAMPED copies of a rewritten JSON file to retain, on top of the Emacs-style "
              "`<file>~` that always holds the immediately-previous version. Every whole-file JSON write in "
              "this package goes through config.update_json, which backs up before replacing — the default "
              "used to be 0 and almost every caller left it there, which is how ~/.spendguard/config.json "
              "went from 9KB of settings to a 26-byte probe value with no copy of it anywhere. Set 0 to keep "
              "only `<file>~`; raise it if you edit settings often and want deeper history."),
    dict(section="safety", key="corrupt_keep", store="config.json", env="SPENDGUARD_CORRUPT_KEEP",
         default="3", kind="int", secret=False,
         desc="How many quarantined `<file>.corrupt.<stamp>` copies to retain PER BASE FILE. When a REBUILDABLE "
              "cache (resource_state, catalog, balances, lane registries, …) fails to parse, config.update_json "
              "moves it aside with a timestamp and rebuilds — kept for forensics, but nothing pruned them, so 142 "
              "`resource_state_state.json.corrupt.*` copies had accumulated (2026-10-09, a recurring corruption "
              "leaking disk). After each quarantine only the most recent N per base file are kept. Set 0 to keep "
              "all (the old unbounded behaviour)."),
    dict(section="safety", key="snapshot_keep", store="config.json", env="SPENDGUARD_SNAPSHOT_KEEP",
         default="2", kind="int", secret=False,
         desc="How many LOCAL full-ledger recovery snapshots (budget.snapshot, taken before a destructive "
              "reconcile/clear) to retain in ~/.spendguard/snapshots. These are copies of the WHOLE spend.db "
              "(~650MB each), so a large keep is pure disk bloat — measured 2026-09-15, keep=20 = 12GB. The DEEP "
              "history lives off-machine in B2 (spendguard-full, the daily consistent LIVE-DB copy), so local only "
              "needs a day or two of recovery points; with snapshot_min_interval_hours throttling to one/day, "
              "default 2 ≈ 2 days. Raise it only if B2 is not running."),
    dict(section="safety", key="snapshot_min_interval_hours", store="config.json",
         env="SPENDGUARD_SNAPSHOT_MIN_INTERVAL_H", default="24", kind="float", secret=False,
         desc="Minimum hours between LOCAL full-ledger snapshots (budget.snapshot). A snapshot is a full-DB copy, and "
              "the scheduled reconcile's reattribute took one on EVERY run — so a full backup landed ~every 45 min "
              "and keep=4 rotated through in ~3h (measured 2026-10-08). A ROUTINE mutation only needs a recent "
              "recovery point, so within this window it REUSES the newest snapshot instead of making a fresh copy; "
              "default 24 → one per day. A destructive DELETE (clear/reattribute via snapshot_once) forces a fresh "
              "one regardless. Set 0 to snapshot on every mutation (the old behaviour)."),
    dict(section="safety", key="embed_checkpoint_max_age_days", store="config.json",
         env="SPENDGUARD_EMBED_CKPT_MAX_AGE_DAYS", default="7", kind="float", secret=False,
         desc="How long an `embed_<model>_<hash>.jsonl` resume checkpoint (adapters.embed, written for any "
              "multi-chunk run) stays before adapters.gc_embed_checkpoints prunes it. A checkpoint is keyed by "
              "sha256(text), so while it exists a re-run of the same corpus re-pays NOTHING — which is why these "
              "are kept for a window rather than deleted on success. Nothing pruned them at all until "
              "2026-10-08, when 1,016 files / 19.65 GiB had built up in ~/.spendguard (1,014 in one month). "
              "Raise it if you re-run the same corpora on a longer cycle and want the no-re-pay window wider."),
    dict(section="safety", key="embed_checkpoint_max_gb", store="config.json",
         env="SPENDGUARD_EMBED_CKPT_MAX_GB", default="5", kind="float", secret=False,
         desc="Total disk cap for embed resume checkpoints that SURVIVE the age bound. Over it, "
              "gc_embed_checkpoints evicts oldest-first until under the cap, so a month of heavy embedding cannot "
              "fill the disk even when every checkpoint is still recent (the age bound alone would not have "
              "stopped the 19.65 GiB build-up). The in-flight run's own checkpoint is never evicted."),
    *[dict(section="safety", key="reclaim." + key, store="config.json:safety.reclaim." + key,
           env=None, default=default, kind="json" if not isinstance(default, str) else "str", secret=False,
           desc=desc)
      for key, default, desc in (
          ("ephemeral", RECLAIM_DEFAULT_EPHEMERAL_DIRECTORIES,
           "Per-category enabled flag, spendguard-home directory name, and stale age in days for ephemeral job units."),
          ("caches", RECLAIM_DEFAULT_CACHE_DIRECTORIES,
           "Per-category enabled flag and spendguard-home directory name for fully regenerated cache contents."),
          ("rotated_logs", RECLAIM_DEFAULT_ROTATED_LOGS,
           "Enabled flag and filename grammar for rotated logs; the live unnumbered log never matches."),
          ("state_snapshots", RECLAIM_DEFAULT_STATE_SNAPSHOTS,
           "Enabled flag, timestamp grammar/format, and newest-per-module retention for state snapshots."),
          ("protection", RECLAIM_DEFAULT_PROTECTION,
           "Exact live filenames, protected directory roots, and live JSON grammar that reclamation must refuse."),
          ("lsof_executable", RECLAIM_LSOF_EXECUTABLE_DEFAULT,
           "Owning-side executable used to prove an ephemeral unit has no live process before deletion."),
          ("free_space_tolerance_bytes", RECLAIM_FREE_SPACE_TOLERANCE_BYTES_DEFAULT,
           "Maximum difference between credited allocation and observed free-space change without a discrepancy notice."),
          ("delegate_abandonment_age_hours", RECLAIM_DELEGATE_ABANDONMENT_AGE_HOURS_DEFAULT,
           "Hours since the newest write before a lost-owner delegate job is considered abandoned."),
      )],
    dict(section="calibrate", key="pair_horizon_hours", store="(env only)", env="SPENDGUARD_PAIR_HORIZON_H",
         default="24", kind="int", secret=False,        # "number" was a one-off; every other numeric is int/float
         desc="Learned-estimator pairing window: a logged job prediction (`calibrate.record_estimate`) collects "
              "its captured actuals for this many hours (chain==job_id matches pair regardless). After it closes "
              "with no actuals the prediction is marked expired — visible UNKNOWN, never $0."),

    # ── budget backend ──
    dict(section="budget", key="backend", store="config.json:budget.backend", env=None, default="memory",
         kind="enum:memory,sqlite", secret=False,
         desc="memory = per-process real-time cap; sqlite = cross-process daily/monthly caps (a shared ledger)."),
    # NOT "<home>/spend.db": nothing in this registry or its loader expands "<home>", so the default
    # shipped as a LITERAL path — a consumer taking it at face value would create a directory called
    # "<home>" wherever it happened to be running.
    dict(section="budget", key="db_path", store="config.json:budget.db_path", env=None, default="~/.spendguard/spend.db",
         kind="path", secret=False,
         desc="Location of the SQLite spend ledger (used when backend=sqlite)."),
    dict(section="budget", key="lane_queue_db_path", store="config.json:budget.lane_queue_db_path", env=None,
         default="~/.spendguard/lane_queue.db", kind="path", secret=False,
         desc="Location of the lane_queue database — deliberately SEPARATE from the spend ledger. The queue is "
              "transient work state (task/result rows), not money-of-record; co-locating it in spend.db made it 63% "
              "of a 4.4GB ledger, so every drain's purge scanned multi-GB under the ledger write lock, every snapshot "
              "and B2 backup copied it, and the WAL could not checkpoint (measured 2026-10-08). Its own file isolates "
              "all of that. `spendguard lanes --migrate-queue-db` performs the one-time move + reclaim."),

    # ── observability ──
    dict(section="emit", key="webhook", store="config.json:emit.webhook", env="SPENDGUARD_WEBHOOK", default=None,
         kind="url|null", secret=False,
         desc="POST each gated event as JSON to this URL (Slack, your collector, …). null = off."),
    dict(section="emit", key="otel", store="config.json:emit.otel", env="SPENDGUARD_OTEL", default=False,
         kind="bool", secret=False,
         desc="Emit an OpenTelemetry cost counter per event (needs opentelemetry-sdk)."),

    # ── email (daily report delivery) ──
    dict(section="email", key="provider", store="email.json:provider", env="SPENDGUARD_EMAIL_PROVIDER", default=None,
         kind="enum:resend,smtp|null", secret=False,
         desc="Email backend for the daily report. null = no email (report still prints + delivers in-app)."),
    dict(section="email", key="to", store="email.json:to", env="SPENDGUARD_EMAIL_TO", default=None,
         kind="email", secret=False, desc="Report recipient address."),
    dict(section="email", key="from_", store="email.json:from_", env="SPENDGUARD_EMAIL_FROM", default=None,
         kind="email", secret=False,
         desc="Sender. A verified domain address, or onboarding@resend.dev to self-send (lands in spam)."),
    dict(section="email", key="api_key", store="email.json:api_key", env="SPENDGUARD_RESEND_KEY", default=None,
         kind="string", secret=True, desc="Resend API key (re_…) when provider=resend."),
    dict(section="email", key="host", store="email.json:host", env="SPENDGUARD_SMTP_HOST", default=None,
         kind="string", secret=False, desc="SMTP host (e.g. smtp.gmail.com) when provider=smtp."),
    dict(section="email", key="user", store="email.json:user", env="SPENDGUARD_SMTP_USER", default=None,
         kind="string", secret=False, desc="SMTP username when provider=smtp."),
    dict(section="email", key="password", store="email.json:password", env="SPENDGUARD_SMTP_PASS", default=None,
         kind="string", secret=True, desc="SMTP app password when provider=smtp."),

    # ── call context log (cost + quality corpus) ──
    dict(section="calls", key="enabled", store="config.json:calls.enabled", env="SPENDGUARD_CALLS", default=False,
         kind="bool", secret=False,
         desc="Enable opt-in corpus features and storage of prompt/output-derived content. Metered calls carrying an intent have cost-and-intent rows written for intent caps; SPENDGUARD_NO_LEDGER=1 disables all rows."),
    dict(section="calls", key="store_prompts", store="config.json:calls.store_prompts", env=None, default=False,
         kind="bool", secret=False,
         desc="Also store prompt/output SNIPPETS — enables implicit 'used' detection + optimize. Privacy-sensitive."),
    dict(section="calls", key="snippet_len", store="config.json:calls.snippet_len", env=None, default=200,
         kind="int", secret=False,                     # a CHARACTER COUNT; float invited a fractional cap
         desc="Max characters of prompt/output snippet to store."),

    # ── de-identification (client-side redaction of the text that leaves on the opt-in sync paths) ──
    dict(section="deid", key="engine", store="config.json:deid.engine", env="SPENDGUARD_DEID_ENGINE",
         default="regex", kind="enum:regex,presidio,off", secret=False,
         desc="Redact PII/PHI from the text that leaves this machine (insight abstracts, work summaries, commit "
              "subjects). regex = built-in deterministic floor (email/phone/SSN/credit-card/IP/keys/$, zero deps); "
              "presidio = floor + Microsoft Presidio NER for names/locations/dates (needs `pip install "
              "llm-spendguard[deid]`; falls back to the floor if absent); off = NO redaction (footgun, trusted data only)."),
    dict(section="deid", key="entities", store="config.json:deid.entities", env="SPENDGUARD_DEID_ENTITIES", default=None,
         kind="string|null", secret=False,
         desc="Comma-list restricting which entity types are redacted (e.g. EMAIL,PHONE,SSN,API_KEY). null = all."),

    # ── saas / team roll-up (client seam — points at the FUTURE separate server repo, llmspendguard.com) ──
    # ONE key is the identity: the server resolves user→team→org hierarchy from it. The client holds no ids.
    dict(section="saas", key="enabled", store="saas.json:enabled", env="SPENDGUARD_SAAS", default=False,
         kind="bool", secret=False,
         desc="Sync this machine's ledger/insights to a spendguard server for team/org roll-up. Off until the server exists."),
    dict(section="saas", key="url", store="saas.json:url", env="SPENDGUARD_SAAS_URL", default=None,
         kind="url|null", secret=False,
         desc="Base URL of the spendguard server (e.g. https://llmspendguard.com). The server is a SEPARATE repo."),
    dict(section="saas", key="api_key", store="saas.json:api_key", env="SPENDGUARD_SAAS_KEY", default=None,
         kind="string", secret=True,
         desc="Your spendguard server key (Bearer). The SERVER maps this key to your user/team/org — the client "
              "stores no team_id/org_id. Secret — env or saas.json only."),
    dict(section="saas", key="visibility", store="saas.json:visibility", env="SPENDGUARD_VISIBILITY", default="private",
         kind="enum:private,team,org", secret=False,
         desc="How far this user's SCRUBBED insights/spend roll up. private = nothing leaves. Partner, not supervisor."),
    dict(section="saas", key="sync_interval", store="saas.json:sync_interval", env="SPENDGUARD_SYNC_INTERVAL",
         default="daily", kind="enum:off,hourly,daily,weekly", secret=False,
         desc="How often `saas sync --if-due` (and the daily report) push the roll-up. off = manual only."),
    dict(section="saas", key="contributor", store="saas.json:contributor", env="SPENDGUARD_CONTRIBUTOR", default=None,
         kind="string|null", secret=False,
         desc="Who this install attributes spend to (member_ref) for per-user → team → org roll-up + billing. Use "
              "your ORG EMAIL (recommended — maps you to your SaaS member AND lets the server email you alerts). "
              "Leave blank to fall back to git user.email, then a stable auto-generated anonymous id (usr_…) — "
              "spend is never unattributed, but alerts need a real email."),
    dict(section="saas", key="project", store="saas.json:project", env="SPENDGUARD_PROJECT", default=None,
         kind="string|null", secret=False,
         desc="Project tag for this repo's charges (the WHAT, next to org/team/user). The roll-up push only sends "
              "rows for this project, so one machine's ledger can feed multiple orgs. Defaults to the git repo name."),

    # ── pricing ──
    dict(section="pricing", key="prices_override", store="env", env="SPENDGUARD_PRICES", default=None,
         kind="path|null", secret=False, desc="Path to a custom prices.json/.yaml override (highest precedence)."),

    # ── provider API keys (for `compare` and pricing those providers' calls) ──
    dict(section="keys", key="OPENAI_API_KEY", store="env", env="OPENAI_API_KEY", default=None, kind="string", secret=True, desc="OpenAI."),
    dict(section="keys", key="ANTHROPIC_API_KEY", store="env", env="ANTHROPIC_API_KEY", default=None, kind="string", secret=True, desc="Anthropic."),
    dict(section="keys", key="GEMINI_API_KEY", store="env", env="GEMINI_API_KEY", default=None, kind="string", secret=True, desc="Gemini (compare)."),
    dict(section="keys", key="DEEPSEEK_API_KEY", store="env", env="DEEPSEEK_API_KEY", default=None, kind="string", secret=True, desc="DeepSeek (compare)."),
    dict(section="keys", key="DASHSCOPE_API_KEY", store="env", env="DASHSCOPE_API_KEY", default=None, kind="string", secret=True, desc="Qwen / Alibaba Model Studio (compare)."),
    dict(section="keys", key="ZAI_API_KEY", store="env", env="ZAI_API_KEY", default=None, kind="string", secret=True, desc="z.ai / Zhipu (GLM family: glm-5.x, glm-4.x) — OpenAI-compatible; rates from the synced breadth layer."),
    dict(section="keys", key="MOONSHOT_API_KEY", store="env", env="MOONSHOT_API_KEY", default=None, kind="string", secret=True, desc="Moonshot AI / Kimi (kimi-k2.x, kimi-latest, and future kimi-* ids) — OpenAI-compatible; rates from the synced breadth layer. Mainland-China accounts: register_provider() with api.moonshot.cn."),

    # ── remote-compute keys (metered into the same ledger; go in keys.env like the LLM keys) ──
    dict(section="keys", key="VAST_API_KEY", store="env", env="VAST_API_KEY", default=None, kind="string", secret=True, desc="Vast.ai remote GPU compute — meters vast.ai spend into the same ledger."),
    dict(section="keys", key="RUNPOD_API_KEY", store="env", env="RUNPOD_API_KEY", default=None, kind="string", secret=True,
         desc="RunPod remote GPU compute — meters pod spend (RunPod's own costPerHr via GraphQL myself.pods) into the same ledger."),
    dict(section="keys", key="MODAL_TOKEN_ID", store="env", env="MODAL_TOKEN_ID", default=None, kind="string", secret=True,
         desc="Modal token id (pairs with MODAL_TOKEN_SECRET) — meters Modal's workspace billing report into the same ledger."),
    dict(section="keys", key="MODAL_TOKEN_SECRET", store="env", env="MODAL_TOKEN_SECRET", default=None, kind="string", secret=True,
         desc="Modal token secret (pairs with MODAL_TOKEN_ID)."),
    dict(section="keys", key="LAMBDA_API_KEY", store="env", env="LAMBDA_API_KEY", default=None, kind="string", secret=True,
         desc="Lambda (lambdalabs.com GPU cloud) — lists instances + their provider-priced $/hr into the same ledger."),
]



def __getattr__(name):
    if name in ("SETTINGS", "configured_agent_near_cap_threshold", "sections"):
        return config.resolve_config_schema_lazy_export(name, _CONFIG_SCHEMA_BASE_SETTINGS, config)
    raise AttributeError(name)


# Wire the declared-setting reader (config_store.declared_setting_value, published to other contexts on the
# spendguard.store.configuration surface) to this registry: the reader lives in config_store (its complexity
# record has the headroom) and may not import this module, so this module — the importer — registers its
# SETTINGS provider instead.
def declared_setting_entries():
    """Return every declared setting; published on the context surface so start-up can defer loading this module."""
    return config.resolve_config_schema_lazy_export("SETTINGS", _CONFIG_SCHEMA_BASE_SETTINGS, config)


set_declared_settings_registry(declared_setting_entries)


# Where to GET each provider / compute key — public console URLs. STABLE REFERENCE DATA (the same for every user, not
# a per-environment value), kept as a named table next to the key SETTINGS above rather than inline in setup logic —
# `spendguard init`'s key pre-flight reads it to point a first-timer straight at the key page for anything not yet set.
# Keyed by the env var in SETTINGS; a key with no entry simply prints no URL. SSOT for "where do I get this key".
KEY_HELP_URLS = {
    "OPENAI_API_KEY": "https://platform.openai.com/api-keys",
    "ANTHROPIC_API_KEY": "https://console.anthropic.com/settings/keys",
    "GEMINI_API_KEY": "https://aistudio.google.com/apikey",
    "DEEPSEEK_API_KEY": "https://platform.deepseek.com/api_keys",
    "DASHSCOPE_API_KEY": "https://bailian.console.aliyun.com/?tab=model#/api-key",
    "ZAI_API_KEY": "https://z.ai/manage-apikey/apikey-list",
    "MOONSHOT_API_KEY": "https://platform.moonshot.ai/console/api-keys",
    "VAST_API_KEY": "https://cloud.vast.ai/account/",
    "RUNPOD_API_KEY": "https://www.runpod.io/console/user/settings",
    "MODAL_TOKEN_ID": "https://modal.com/settings/tokens",
    "MODAL_TOKEN_SECRET": "https://modal.com/settings/tokens",
    "LAMBDA_API_KEY": "https://cloud.lambdalabs.com/api-keys",
}
