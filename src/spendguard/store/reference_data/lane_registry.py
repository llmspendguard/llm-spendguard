"""THE single, data-driven registry of every $0 subscription lane — one row per lane, the source everything reads.

Adding a lane is ONE entry here (+ its `<name>_exec.py` module). adapters routing (`_LANES`), lanes.py activation /
probe / creds / auth, and lane_catalog reasoning ALL DERIVE from this — no module enumerates lanes independently.
(Learned adding the Kimi lane: a scattered lane set meant one new lane broke six tests and five source sites; this
table makes a lane DATA, not code — the user's "config in one place" rule.)

Each row (a plain dict — pure data, no imports of adapters/lanes so this stays a leaf both can import):
  lane        — the lane / executor name (e.g. 'kimi-code'); what the ledger records as `executor`.
  provider    — the metered PROVIDER it stands in for (adapters.PROVIDERS key); the routing + pricing key.
  exec        — the `<name>_exec` module that drives it (imported lazily BY NAME, never at module load).
  kind        — 'cli' (a host binary + a login artifact) or 'key' (an HTTP endpoint + a plan key).
  agentic     — whether this executor has a governed workspace edit/command path. Host-subagent routing remains
                separate; a coding-plan key alone does not confer an agent CLI or tool loop.
  creds       — for a CLI lane, the login-artifact path(s) that prove login; () for a key lane.
  keychain    — optional macOS keychain service whose mere presence is INCONCLUSIVE ('unknown', not 'ok').
  probe_tier  — the model tier `spendguard lanes --probe` pings it with; None = the lane's own default model.
  reasoning   — how the lane expresses reasoning effort (style / levels / default) — the per-lane CLI/API quirk.
  completion_prompt_argument — whether a one-shot completion hands the prompt to its program as a command-line
                argument: True, False, or the name of the executor function that answers it for one model.
  agentic_prompt_argument — the same for delegated agent work.
  system_argument — whether that program takes the system text as a second argument instead of joined to the prompt.
  message_limit_bytes — UTF-8 bytes of caller text one message of this route carries whole; None = never measured.
                Setting lane_carrying.message_limit_bytes and a dated measurement both take precedence.
  message_limit_evidence — where that number comes from; '' when there is none.
  program_limit — documented ceiling in the program's own unit, independent of message bytes and model tokens.
  argument_acceptance — observed successful argument size; a floor, not an additional ceiling.
  several_messages — whether the executor can carry one prompt as several messages of one conversation.
  login       — the exact activation step init / doctor / lanes print when the lane is not ready (prose).
  relogin_cmd — the ONE copy-pasteable shell command that re-authenticates a lane that was working and logged OUT
                (e.g. 'claude auth login'), or '' when the lane has no single command (a key lane, or an
                interactive-only CLI). Distinct from `login` (the full first-time activation prose): this is what a
                logged-out surface shows so the user fixes it in one line. Authored here so the fix lives in ONE place.

(Which lanes are SESSION-mined for broader plan value is NOT here — receipt._SOURCE_REFRESH only maps optional
miner commands; lane_value prices every lane in this registry from calls.) A test isolates artifacts by repointing a row's `creds` at a temp path
— lane_registry.lane_spec(name)["creds"] = (tmp,) — so no suite reads the host's real login.
"""
from pathlib import Path


def _home_path(*parts):
    return Path.home().joinpath(*parts)


# The agy CLI (1.6.4) cuts one user message at 192,000 UTF-8 bytes: 1,599 cut conversations between 2026-11-17 and
# 2026-12-24 all stop there. It adds 418 bytes of its own around the text, so 191,582 fit; 1,582 of those stay unused
# because that wrapper holds text whose length varies (local time, model name).
AGY_MESSAGE_LIMIT_BYTES_DEFAULT = 190_000
CODEX_TURN_TEXT_CHARACTER_LIMIT = 1_048_576
CODEX_TURN_TEXT_LIMIT_SOURCE = ("https://github.com/openai/codex/blob/rust-v0.160.1/"
                                "codex-rs/protocol/src/user_input.rs")
CODEX_TURN_TEXT_ENFORCEMENT_SOURCE = ("https://github.com/openai/codex/blob/rust-v0.160.1/"
                                      "codex-rs/app-server/src/request_processors/turn_processor.rs")
CODEX_EXEC_STDIN_SOURCE = ("https://github.com/openai/codex/blob/rust-v0.160.1/"
                           "codex-rs/exec/src/lib.rs")

LANES = [
    {"lane": "claude-code", "provider": "anthropic", "exec": "subscription_exec", "kind": "cli",
     "subagent_host": True, "agentic": False,
     "completion_prompt_argument": True, "agentic_prompt_argument": False,
     "system_argument": True,
     "message_limit_bytes": None, "message_limit_evidence": "", "several_messages": False,
     "argument_acceptance": {"prompt_bytes": 1_046_000, "version": "2.1.270", "platform": "darwin-arm64",
                             "measured_at": "2026-12-28", "source": "unsigned-in local CLI probes at seven sizes up to 1,046,000 bytes"},
     "creds": (_home_path(".claude", ".credentials.json"),), "keychain": "Claude Code-credentials", "probe_tier": "haiku",
     "reasoning": {"style": "thinking", "levels": (), "default": None},
     "login": ("run `claude` then `/login`, sign in with your SUBSCRIPTION account — and if it offers to use a "
               "detected ANTHROPIC_API_KEY, choose No: Yes meters every call to the API instead of your plan"),
     "relogin_cmd": "claude auth login"},
    {"lane": "codex", "provider": "openai", "exec": "codex_exec", "kind": "cli",
     "agentic": True,
     "completion_prompt_argument": False, "agentic_prompt_argument": True,
     "system_argument": False,
     "message_limit_bytes": None, "message_limit_evidence": "", "several_messages": False,
     "program_limit": {"value": CODEX_TURN_TEXT_CHARACTER_LIMIT, "unit": "characters",
                       "version": "0.160.1", "source": CODEX_TURN_TEXT_LIMIT_SOURCE,
                       "enforcement_source": CODEX_TURN_TEXT_ENFORCEMENT_SOURCE,
                       "stdin_source": CODEX_EXEC_STDIN_SOURCE,
                       "executable": "codex", "executable_env": "SPENDGUARD_CODEX_BIN"},
     "creds": (_home_path(".codex", "auth.json"),), "keychain": None, "probe_tier": None,
     "reasoning": {"style": "param", "levels": ("none", "low", "medium", "high", "xhigh", "max"), "default": None},
     "login": "run `codex` and sign in with your ChatGPT account (not an API key)",
     "relogin_cmd": "codex login"},
    {"lane": "gemini", "provider": "gemini", "exec": "antigravity_exec", "kind": "cli",
     "agentic": True,
     "completion_prompt_argument": True, "agentic_prompt_argument": True,
     "system_argument": False,
     "message_limit_bytes": AGY_MESSAGE_LIMIT_BYTES_DEFAULT,
     "message_limit_evidence": "the agy CLI cuts one message at 192,000 bytes, measured 2026-12-24",
     "several_messages": True,
     # agy's OAuth path DRIFTS across versions — accept ANY known artifact (current + legacy) so a renamed token
     # never reports a logged-in lane as inactive.
     "creds": (_home_path(".gemini", "antigravity-cli", "antigravity-oauth-token"),
               _home_path(".gemini", "oauth_creds.json")),
     "keychain": None, "probe_tier": None,
     "reasoning": {"style": "suffix", "levels": ("low", "medium", "high"), "default": "medium"},
     "login": ("install the Antigravity CLI (`curl -fsSL https://antigravity.google/cli/install.sh | bash`), then "
               "run `agy` and sign in with your Google account — decline any API-key option (a key meters every "
               "call to the Gemini API instead of your Antigravity plan)"),
     "relogin_cmd": "agy"},   # agy has no login subcommand — running it re-triggers the cached Antigravity OAuth
    {"lane": "zai-coding", "provider": "zai", "exec": "zai_exec", "kind": "key",
     "agentic": True,  # completion rides zai_exec (HTTP); agentic rides zcode_exec (the authenticated ZCode coding-plan CLI).
     "agentic_exec": "zcode_exec",
     "completion_prompt_argument": False, "agentic_prompt_argument": True,
     "system_argument": False,
     "message_limit_bytes": None, "message_limit_evidence": "", "several_messages": False,
     "creds": (), "keychain": None, "probe_tier": None,
     "reasoning": {"style": "none", "levels": (), "default": None},
     "login": ("add a z.ai GLM Coding Plan key to keys.env — `ZAI_CODING_API_KEY` (or your account's `ZAI_API_KEY` "
               "on an active plan); this lane is a key + endpoint, not a CLI login"),
     "relogin_cmd": ""},   # key lane: no login command — a 401 means regenerate ZAI_CODING_API_KEY at the z.ai console
    {"lane": "kimi-code", "provider": "moonshot", "exec": "kimi_exec", "kind": "cli",
     "agentic": True,
     "completion_prompt_argument": "kimi_prompt_travels_as_argument", "agentic_prompt_argument": True,
     "system_argument": False,
     "message_limit_bytes": None, "message_limit_evidence": "", "several_messages": False,
     "program_limit": {"value": 911_700, "safety_margin_bytes": 16_384,
                       "safety_margin_reason": "one memory page on the measured machine",
                       "unit": "argument and environment bytes", "version": "2.0.1",
                       "platform": "darwin-arm64", "measured_at": "2026-12-28",
                       "source": "unsigned-in local CLI scan: 93 sizes from 884,100 to 911,700 in 300-byte steps "
                                 "passed in both a small environment and one 40 KB larger; first crash at 912,000 "
                                 "in both; sizes above it alternate between passing and crashing through 924,000, "
                                 "and all tested sizes from 924,000 up crashed",
                       "executable": "kimi", "executable_env": "SPENDGUARD_KIMI_BIN",
                       "argument_command_builder": "kimi_prompt_command"},
     "creds": (_home_path(".kimi-code", "credentials"),), "keychain": None, "probe_tier": None,
     "reasoning": {"style": "none", "levels": (), "default": None},
     "login": ("run `kimi` then `/login` and choose Kimi Code OAuth (your subscription) — NOT the Moonshot API "
               "key, which meters every call to the API instead of your plan"),
     "relogin_cmd": "kimi"},   # interactive: run `kimi` then `/login` — no single non-interactive re-auth command
    {"lane": "grok", "provider": "xai", "exec": "grok_exec", "kind": "cli",
     "agentic": True,
     "completion_prompt_argument": True, "agentic_prompt_argument": True,
     "system_argument": False,
     "message_limit_bytes": None, "message_limit_evidence": "", "several_messages": False,
     "argument_acceptance": {"prompt_bytes": 1_046_000, "version": "1.0.106", "platform": "darwin-arm64",
                             "measured_at": "2026-12-28", "source": "unsigned-in local CLI probes at seven sizes up to 1,046,000 bytes"},
     "creds": (_home_path(".grok", "models_cache.json"),), "keychain": None, "probe_tier": None,
     "reasoning": {"style": "param", "levels": ("low", "medium", "high", "xhigh"), "default": "low"},
     "login": "run `grok login` and sign in with the SuperGrok subscription account (not an xAI API key)",
     "relogin_cmd": "grok login"},
]

_BY_LANE = {r["lane"]: r for r in LANES}


class AgentTurn:
    """How an agentic executor's result says the vendor's agent ended its turn, from what the vendor CLI reports."""

    COMPLETION_FIELD = "turn_completion"
    DETAIL_FIELD = "turn_completion_detail"
    COMPLETED = "completed"
    CANCELLED = "cancelled"                  # the CLI reports a turn that stopped before its normal end
    PERMISSION_DENIED = "permission_denied"  # the turn ended, but the CLI reports tool calls it refused to run
    NOT_REPORTED = "not_reported"            # the CLI output says nothing about how the turn ended
    REFUSED = (CANCELLED, PERMISSION_DENIED)


def all_lanes():
    """Every lane name, sorted — the ONE list to iterate (never a hardcoded set)."""
    return sorted(_BY_LANE)


def lane_spec(lane):
    """The full row for a lane, or None. (Returns the live dict so a test can repoint its `creds`.)"""
    return _BY_LANE.get(lane)


def provider_lane_map():
    """{provider: (lane, exec_module_name)} — the shape adapters._LANES needs, derived from this table."""
    return {r["provider"]: (r["lane"], r["exec"]) for r in LANES}


def probe_tiers():
    """{lane: probe_tier} — the tier `spendguard lanes --probe` pings each lane with (None = its own default)."""
    return {r["lane"]: r["probe_tier"] for r in LANES}


def reasoning_quirk(lane):
    """How a lane expresses reasoning effort (style / levels / default), or None if unregistered."""
    r = _BY_LANE.get(lane)
    return dict(r["reasoning"]) if r else None


# Guards (loud, at import): one lane per provider — the routing invariant adapters._LANES relies on (a duplicate
# provider would silently drop a lane from the derived map), and unique lane names.
assert len({r["provider"] for r in LANES}) == len(LANES), "lane_registry: two lanes share a provider"
assert len(_BY_LANE) == len(LANES), "lane_registry: two rows share a lane name"
