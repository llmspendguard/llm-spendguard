"""PostToolUse notice for a large result in a long session.

The hook speaks when ``residency_gate.enabled`` is true, the ``GATE_DISABLE=1``
or ``spendguard off`` kill switch is inactive, the measured text reaches ``residency_gate.min_result_bytes``,
and either session turns reach ``residency_gate.min_turns`` or resident context
tokens reach ``residency_gate.min_resident_tokens``. Claude Code and Codex hosts
use the same gate and notice.

The first sentence is ``spendguard residency: this <tool> result added <size>
KB (about <tokens> tokens) to the conversation.`` Size comes from UTF-8 bytes
of the text in the hook input, displayed in KiB; the rounded token count comes
from tokenizing that text. In this version the hook's measured text can differ
from the text the model receives. When the trajectory names a model with a
catalogue cache-read price, the second sentence is ``Keeping it costs <amount>
if the session runs <turns> more turns.`` The amount uses only that session
model's cache-read price and the measured tokens; the configured
``residency_gate.remaining_turns_est`` is an assumption, always stated in the
sentence. With no trajectory model or no cache-read price for it, the cost
sentence is omitted; another model's price is never substituted.

The hook makes no model call, network request, or child process, and gives no
advice about delegation or plans. Invalid input and unexpected errors fail
open: ``cmd`` prints ``{}`` and exits 0. A context ledger read failure instead
produces the short visible ``context ledger read failed`` message."""

from ...capability_cli_parsing import registered_cli_option_token
import json
import os
import pathlib
import shlex
import shutil
import sys

from ... import config
from spendguard.store.spend_search.ledger_read_contracts import LedgerReadError

from .admission_accessors import (RESIDENCY_HOOK_TIMEOUT_SECONDS_DEFAULT,  # noqa: F401  (public compatibility re-exports)
    RESIDENCY_MIN_CONTEXT_TOKENS_DEFAULT, RESIDENCY_MIN_RESULT_BYTES_DEFAULT,
    RESIDENCY_MIN_TURNS_DEFAULT, RESIDENCY_NUDGE_ENABLED_DEFAULT,
    RESIDENCY_RECEIPT_TOP_CONTRIBUTORS_DEFAULT, RESIDENCY_REMAINING_TURNS_DEFAULT)

_HOOK_SUFFIX = "residency-gate --posttooluse-hook"
RESIDENCY_BYTES_PER_KIB = 1024
RESIDENCY_TOKEN_ROUND_DIGITS = -2
RESIDENCY_DISPLAY_CENT_USD = 0.01


def _residency_configured_boolean(key):
    """Resolve a residency boolean through the declarative config layer and its environment override."""
    from ...config_schema import SETTINGS
    spec = next(s for s in SETTINGS if s.get("section") == "residency_gate" and s.get("key") == key)
    value = os.environ.get(spec.get("env") or "")
    if value is None:
        value = config._cfg_get("residency_gate", key, spec["default"])
    return str(value).strip().lower() not in ("0", "false", "no", "off", "")


def _residency_configured_integer(key):
    """Resolve a residency setting through the declarative config layer, including its registered default."""
    from ...config_schema import SETTINGS
    spec = next(s for s in SETTINGS if s.get("section") == "residency_gate" and s.get("key") == key)
    try:
        v = os.environ.get(spec.get("env") or "")
        if v is None:
            v = config._cfg_get("residency_gate", key, spec["default"])
        return int(v)
    except (TypeError, ValueError):
        return int(spec["default"])


def _result_text(payload):
    """The tool result's text, WHOLE (its size is the measurement). Handles the dict/list/str shapes a tool_response
    takes; '' when absent."""
    r = payload.get("tool_response")
    if r is None:
        r = payload.get("tool_result")
    if isinstance(r, str):
        return r
    if isinstance(r, dict):
        c = r.get("content", r)
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            return " ".join(x.get("text", "") for x in c if isinstance(x, dict))
        return json.dumps(r, ensure_ascii=False)
    if isinstance(r, list):
        return " ".join(x.get("text", "") if isinstance(x, dict) else str(x) for x in r)
    return ""


def residency_nudge_thresholds_met(result_bytes, session_turns, resident_tokens):
    """Mechanical gate: result is large AND the session is long by turns OR current resident context."""
    return (result_bytes >= _residency_configured_integer("min_result_bytes")
            and (session_turns >= _residency_configured_integer("min_turns")
                 or resident_tokens >= _residency_configured_integer("min_resident_tokens")))


def evaluate_posttooluse(payload):
    """Return the threshold-gated size notice and optional session-model cost notice.

    Return an empty dict when disabled, below threshold, or on an unexpected
    error; expose a short message when the context ledger read fails.
    """
    silent = {}
    try:
        if config.disabled() or not _residency_configured_boolean("enabled"):
            return silent
        tool_name = str(payload.get("tool_name") or "")
        session_id = payload.get("session_id") or "unknown-session"
        text = _result_text(payload)
        nbytes = len(text.encode("utf-8", "ignore"))
        from ... import claudecode
        if os.getenv("SPENDGUARD_HOOK_HOST") == "codex":
            from ...codex import codex_hook_context_trajectory
            try:
                trajectory = codex_hook_context_trajectory(payload)
            except (OSError, ValueError):
                return silent
        else:
            trajectory = claudecode.context_trajectory(session_id)
        session_turns = int(trajectory.get("turns") or 0)
        resident_tokens = int(trajectory.get("current") or 0)
        if not residency_nudge_thresholds_met(nbytes, session_turns, resident_tokens):
            return silent
        toks = claudecode._toklen(text)
        rem = _residency_configured_integer("remaining_turns_est")
        model = trajectory.get("model")
        msg = (f"spendguard residency: this {tool_name} result added {nbytes / RESIDENCY_BYTES_PER_KIB:.1f} KB "
               f"(about {round(toks, RESIDENCY_TOKEN_ROUND_DIGITS):,} tokens) to the conversation.")
        try:
            resident = claudecode.residency_block_retention_cost(model, toks, rem) if model else None
        except Exception:
            resident = None
        if resident is not None:
            amount = (f"about ${resident:.2f}" if round(resident, 2) >= RESIDENCY_DISPLAY_CENT_USD
                      else f"less than ${RESIDENCY_DISPLAY_CENT_USD:.2f}")
            msg += f" Keeping it costs {amount} if the session runs {rem} more turns."
        return {"systemMessage": msg,
                "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": msg}}
    except LedgerReadError as error:
        message = f"spendguard residency: context ledger read failed ({type(error).__name__}); nudge unavailable."
        return {"systemMessage": message,
                "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": message}}
    except Exception:
        return silent


def cmd(argv=None):
    """Print the fail-open PostToolUse JSON result and return its CLI exit code."""
    args = list(argv or [])
    if registered_cli_option_token('residency-gate/--posttooluse-hook') not in args:
        print("usage: spendguard residency-gate --posttooluse-hook", file=sys.stderr)
        return 2
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception:
        print(json.dumps({}))                              # bad JSON → silent (fail-open), never a crash
        return 0
    try:
        print(json.dumps(evaluate_posttooluse(payload)))
    except Exception:
        print(json.dumps({}))                              # a nudge must NEVER crash a PostToolUse hook → silent
    return 0


def _res_settings_path():
    return pathlib.Path.home() / ".claude" / "settings.json"


def _res_managed_hook(command):
    return command.endswith(_HOOK_SUFFIX)


def install_residency_gate(settings_path=None, uninstall=False, executable=None):
    """Merge or remove ONLY spendguard's PostToolUse residency nudge; back up before every changed write. Mirrors
    install_agent_gate — same careful, reversible, single-hook merge."""
    path = pathlib.Path(settings_path) if settings_path else _res_settings_path()
    if path.exists():
        try:
            cfg = json.loads(path.read_text())
        except Exception as exc:
            raise RuntimeError(f"{path} is unparseable; refusing to write ({exc})") from exc
    else:
        cfg = {}
    hooks = cfg.get("hooks") or {}
    groups = list(hooks.get("PostToolUse") or [])
    found = any(_res_managed_hook(h.get("command", "")) for group in groups for h in (group.get("hooks") or []))
    if uninstall:
        revised = []
        for group in groups:
            kept = [h for h in (group.get("hooks") or []) if not _res_managed_hook(h.get("command", ""))]
            if kept:
                revised.append({**group, "hooks": kept})
        if not found:
            return "already absent", None
        if revised:
            hooks["PostToolUse"] = revised
        else:
            hooks.pop("PostToolUse", None)
        cfg["hooks"] = hooks if hooks else cfg.pop("hooks", None) or cfg.get("hooks")
        if not hooks:
            cfg.pop("hooks", None)
        action = "uninstalled"
    else:
        if found:
            return "already installed", None
        binary = executable or shutil.which("spendguard") or str(pathlib.Path(sys.prefix) / "bin" / "spendguard")
        command = f"env SPENDGUARD_NO_AUTOINSTALL=1 {shlex.quote(binary)} {_HOOK_SUFFIX}"
        groups.append({"matcher": "*", "hooks": [{"type": "command", "command": command,
                       "timeout": _residency_configured_integer("hook_timeout_seconds")}]})
        hooks["PostToolUse"] = groups
        cfg["hooks"] = hooks
        action = "installed"
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = path.with_suffix(path.suffix + ".residency-gate.bak")
    if path.exists():
        shutil.copy2(path, backup)
    config.update_json(path, lambda _old: cfg, reason="install-residency-gate", required=True)
    return action, (backup if backup.exists() else None)


def install_residency_gate_cli(argv=None):
    args = list(argv or [])
    unknown = [arg for arg in args if arg != registered_cli_option_token('install-residency-gate/--uninstall')]
    if unknown:
        print("usage: spendguard install-residency-gate [--uninstall]", file=sys.stderr)
        return 2
    action, backup = install_residency_gate(uninstall=registered_cli_option_token('install-residency-gate/--uninstall') in args)
    print(f"{action} spendguard PostToolUse residency nudge → {_res_settings_path()}"
          + (f"  ·  backup: {backup}" if backup else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(cmd())


from . import admission_accessors as _admission_accessors
_admission_accessors.set_install_residency_gate_resolver(lambda *a, **k: install_residency_gate(*a, **k))
