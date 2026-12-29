"""Manage lane and (lane, model) cooling windows, size-watermark servability and fallback learning, and operator-facing lane down, authentication, and logout surfacing."""

import contextlib
import contextvars
import dataclasses
import errno
import math
import os
import platform
import subprocess
import sys
import threading as _threading
import time as _time_surface
from functools import lru_cache

from ... import config, resource_state

def _pool_cooldown_s():
    import os as _os
    try:
        return float(_os.environ.get("SPENDGUARD_POOL_COOLDOWN_S")
                     or config._cfg_get("advisor", "pool_cooldown_s", 900))
    except Exception:
        return 900.0


def _max_quota_cool_s():
    """Cap on how long a QUOTA/reset-window failure cools a lane. A provider may STATE a huge window ("resets in
    95h"), but a plan whose quota OSCILLATES (agy's Starter quota serves some calls even while reporting a 95h
    reset) must be RE-TESTED periodically, not bypassed for days — the first call after this cap IS the re-test,
    and a success clears the cool. Config advisor.max_quota_cool_s (default 1800s = 30m); env override."""
    import os as _os
    try:
        return float(_os.environ.get("SPENDGUARD_MAX_QUOTA_COOL_S")
                     or config._cfg_get("advisor", "max_quota_cool_s", 1800))
    except Exception:
        return 1800.0


def _lane_cooling(lane):
    return resource_state.cooling(resource_state.lane_key(lane))


def _lane_cool(lane, seconds=None, reason=""):
    """Cool a whole lane for `seconds` (default the pool cooldown), tagged with `reason` (quota / down / failover).
    A quota exhaustion passes its (capped) reset window so the lane stays down until it resets, instead of being
    retried every 900s only to re-fail. Delegates to the unified resource_state store — which persists it so a
    FRESH bulk process honours a still-active cool (a quota exhaustion must outlive the process that hit it)."""
    resource_state.cool(resource_state.lane_key(lane), float(seconds) if seconds is not None else _pool_cooldown_s(), reason)
    # EVENT-DRIVEN health: only a 'down' (the lane AND its metered-API fallback BOTH failed to serve this call) is a
    # candidate for a "this lane needs you" alert — and reliability CONFIRMS it with a bounded probe before alarming,
    # so a TRANSIENT blip under load (that recovers on the next call) never toasts. A 'failover' is deliberately NOT
    # alarmed: a substitute lane CARRIED the work, so the call SUCCEEDED gracefully — the brief backoff cool above is
    # all that's warranted; toasting "lane failing" when the work just succeeded via fallback is a false alarm (the
    # exact flapping the user hit under load). 'quota'/model-miss are transient too (the cool + reset handle them).
    # The reason codes are the ones THIS function was passed (mechanical), never a judgement about an error. Fail-safe.
    if reason == "down":
        try:
            from ... import reliability
            reliability.note_lane_down(lane, reason)
        except Exception:
            pass


class _LaneAnnounceThrottle:
    """Announce a lane's outage to the user ONCE per lane per window (not once per failed task), with STALENESS: a
    later outage after the window re-surfaces. State (per-lane last-announce ts + its lock) is ENCAPSULATED here — a
    method reaches it via `self`, so nothing mutates a hidden module global. Bounded: one entry per lane (the fixed
    registry set). Window matches reliability._EVENT_NOTIFY_THROTTLE_S so the inline line and the macOS notify agree."""

    def __init__(self, window_s=1800.0):
        self._window_s = window_s
        self._at = {}
        self._lock = _threading.Lock()

    def take(self, lane):
        """True (and records `now`) if `lane` may be announced now; False if announced within the window (stale re-fires)."""
        now = _time_surface.monotonic()
        with self._lock:
            last = self._at.get(lane)
            if last is not None and (now - last) < self._window_s:
                return False
            self._at[lane] = now
            return True


_lane_announce = _LaneAnnounceThrottle()


def _surface_lane_down(lane, err):
    """OPERATOR-only, opt-in: a lane could not serve. A lane is spendguard's INTERNAL $0-routing detail — a CONSUMER of
    the library must never see it on the call path (the call fails over to metered and SUCCEEDS; which route served is
    not the consumer's concern). So this is OFF by default and prints nothing; the down lane is still recorded for the
    OPERATOR by _lane_cool → reliability.note_lane_down (surfaced by `spendguard doctor` / `lanes`), and work is never
    lost. An operator watching a live batch can opt in with advisor.lane_call_alerts=on. Best-effort, never raises."""
    try:
        from ... import config as _cfg
        if str(_cfg._cfg_get("advisor", "lane_call_alerts", "off")).lower() not in ("on", "1", "true", "yes", "warn"):
            return                                        # DEFAULT OFF — the consumer never sees a lane on the call path
        if not _lane_announce.take(lane):
            return                                        # already surfaced within the window (a stale entry re-surfaces)
        import sys as _sysd
        from ... import reliability
        hint = reliability.lane_login_hint(lane)
        msg = (f"[spendguard] {lane} lane could not serve (the executor errored): {str(err)[:80]} — cooled and "
               f"rerouting (other $0 lanes first, then metered) so work is not lost.")
        if hint:
            msg += f" If it is a login/token expiry, re-activate: {hint}."
        msg += " Run `spendguard reliability --run --remediate` for the exact fix."
        print(msg, file=_sysd.stderr)
    except Exception:
        pass


def _lane_chatter(msg):
    """OPERATOR-only, opt-in call-path lane commentary — which $0 plan served a call, a fallback to the metered API, a
    lane cooled/rerouted. A lane is spendguard's INTERNAL routing detail: a CONSUMER of the library never needs to see
    it (the call SUCCEEDS regardless of which route served, and cost is reported separately), so this is OFF by default.
    The operator's durable view of lane health is `spendguard doctor` / `lanes` + the recorded lane_health rows
    (reliability.note_lane_*). An operator watching a live batch opts in with advisor.lane_call_alerts=on. Never raises."""
    try:
        from ... import config as _cfg
        if str(_cfg._cfg_get("advisor", "lane_call_alerts", "off")).lower() not in ("on", "1", "true", "yes", "warn"):
            return
        import sys as _sysc
        print(msg, file=_sysc.stderr)
    except Exception:
        pass


def _surface_lane_auth(lane, cmd):
    """OPERATOR-only, opt-in: a $0 lane is CONFIRMED LOGGED OUT. Like _surface_lane_down, a logged-out lane is an
    internal $0-routing detail, not a CONSUMER concern — the call falls back to the metered API and SUCCEEDS. So this is
    OFF by default; the logout is recorded for the OPERATOR by reliability.note_lane_auth_down (a persistent lane_health
    row + a throttled one-time macOS alert that SELF-HEALS on the lane's next success) and shown by `spendguard doctor`.
    An operator can opt into live call-path alerts with advisor.lane_call_alerts=on. Best-effort, never raises."""
    try:
        from ... import config as _cfg
        if str(_cfg._cfg_get("advisor", "lane_call_alerts", "off")).lower() not in ("on", "1", "true", "yes", "warn"):
            return                                        # DEFAULT OFF — the consumer never sees a lane on the call path
        if not _lane_announce.take(lane):
            return
        import sys as _sysd
        msg = (f"[spendguard] ⚠ {lane} lane is LOGGED OUT — its calls now fall back to the METERED API (billed) "
               f"until you re-login.")
        if cmd:
            msg += f" Restore $0: {cmd}"
        else:
            from ... import reliability
            hint = reliability.lane_login_hint(lane)
            if hint:
                msg += f" Re-activate: {hint}"
        print(msg, file=_sysd.stderr)
    except Exception:
        pass


def _authoritative_lane_auth_status(lane):
    """Read current lane auth without the routing cache; logout alerts must never consume stale state."""
    try:
        from spendguard.platform import platform_accessors as _platform_accessors
        return _platform_accessors.resolve_lane_auth_status(lane, ttl=0)
    except Exception as error:
        return {"authed": None, "cmd": "", "causes": [{"kind": "unreviewed", "source": "lane_auth_status",
                "reason": f"lane auth status failed: {type(error).__name__}: {error}",
                "exception_type": type(error).__name__, "exception_message": str(error)}]}


def _surface_confirmed_lane_logout(lane, auth_status):
    """Emit and persist logout only for the authoritative checker's exact False verdict."""
    if not isinstance(auth_status, dict) or auth_status.get("authed") is not False:
        return False
    relogin_command = auth_status.get("cmd") or ""
    _surface_lane_auth(lane, relogin_command)
    try:
        from ... import reliability
        reliability.note_lane_auth_down(lane, relogin_command)
    except Exception:
        pass
    return True


def _lane_model_cooling(lane, model):
    return resource_state.cooling(resource_state.lane_model_key(lane, model))


def _lane_model_cool(lane, model):
    """Back off ONE (lane, model) after the lane failed for it WITHIN a proven-good size and the API then answered
    — a MODEL/content mismatch (e.g. codex 400s gpt-5-mini on a ChatGPT plan: "not supported with a ChatGPT
    account"), not the lane being down. Per-model so gpt-5.5 keeps riding codex the whole time; self-healing (it
    expires) so a model the plan later serves is retried. Without this the lane re-intercepts the rejected model on
    EVERY call — the '_learn_from_fallback' size axis alone can't see a model rejection. Its own cooldown axis in
    the resource_state store (a distinct key from the whole-lane cool), tagged 'model-miss'."""
    resource_state.cool(resource_state.lane_model_key(lane, model), _pool_cooldown_s(), "model-miss")


# A lane failure is NOT always the lane being down. A CLI that ran the prompt as an AGENT and hit its turn limit,
# or a prompt that overran the plan model's context, is a PROMPT-vs-lane MISMATCH — the lane is fine for other
# prompts — so cooling the WHOLE lane for 900s (metering even small prompts after it) is the wrong response.
# Measured on a 4-LLM code review: one big file's claude-code result came back error_max_turns and cooled the
# lane. Rather than parse each lane's error TEXT to guess which kind it was (fragile, and every lane words it
# differently), the SYSTEM uses the fact it already has: it falls back to the API anyway, so the API OUTCOME on
# the SAME prompt settles it — the API answered where the lane did not ⇒ the lane was UNSUITABLE for this prompt
# (keep it, and route prompts this size straight to API); the API failed too ⇒ a real problem (cool the lane).
# One signal, every lane, and no interpretation of an error string.
def _lane_note_ok(lane, prompt):
    """Record that the lane ANSWERED a prompt of this size — the proven-good watermark below which an 'unsuitable'
    failure is content-specific, not a size limit, so a small anomaly can never disable a lane that demonstrably
    handles that size. Lives in the resource_state store's size_ceiling axis (persistent, survives processes)."""
    resource_state.note_proven_good(resource_state.lane_key(lane), len(prompt or ""))
    try:                                             # a SERVED call RESOLVES any event-down for this lane — the recovery
        from ... import reliability                     # signal that clears the health row + makes the next down a fresh
        reliability.note_lane_ok(lane)               # blip (not read as a sustained outage). Best-effort; never blocks a call.
    except Exception:
        pass


def _lane_too_big(lane, prompt):
    """True when a prompt this size already provoked a GENUINE size failure on this lane (above its proven-good
    size) — route it straight to the API rather than pay the lane's cold start to fail again. The learned ceiling
    lives in the resource_state store, persisted with a RE-TEST window, so a one-off failure never bypasses the
    lane forever and a real limit is not re-learned from scratch each process (the old in-memory ceiling was)."""
    ceil = None if _measuring_lane_carriage.get() else resource_state.size_ceiling(resource_state.lane_key(lane))
    return ceil is not None and len(prompt or "") >= ceil


PROMPT_AS_ONE_MESSAGE = "one_message"
PROMPT_AS_ARGUMENT = "argument"
PROMPT_AS_MESSAGE_STREAM = "message_stream"
PROMPT_NOT_CARRIED = "not_carried"
CARRYING_LIMIT_NOT_MEASURED = "not measured"
CODEX_VERSION_PROBE_TIMEOUT_S = 5
SYSTEM_PROMPT_SEPARATOR_BYTES = len("\n\n")    # what every executor that joins the two texts puts between them
ARGUMENT_POINTER_BYTES = 8                     # the kernel also counts one pointer per argument and variable
LINUX_ARGUMENT_LIMIT_PAGES = 32                # Linux MAX_ARG_STRLEN, execve(2): no sysconf name reports it
ARGUMENT_HEADROOM_BYTES_DEFAULT = 16384
DEFAULT_PROMPT_BYTES_PER_CHARACTER = 1
_measuring_lane_carriage = contextvars.ContextVar("measuring_lane_carriage", default=False)


@dataclasses.dataclass(frozen=True)
class LanePromptCarriage:
    """How one plan route would carry one prompt, with the numbers behind the answer."""
    lane: str
    how: str                   # PROMPT_AS_ONE_MESSAGE | PROMPT_AS_MESSAGE_STREAM | PROMPT_NOT_CARRIED
    prompt_bytes: int          # everything handed over: system text, separator and prompt
    limit_bytes: int | None    # None = no limit is known for this route
    limit_source: str
    prompt_chars: int = 0
    limit_chars: int | None = None
    limit_unit: str = "bytes"


@dataclasses.dataclass(frozen=True)
class LaneRoutePromptCeiling:
    """The effective route ceiling and the facts needed for an exact carriage check."""
    lane: str
    value: int | None
    unit: str
    source: str
    way: str
    limits: tuple
    message_limit_bytes: int | None
    message_source: str
    argument_total_bytes: int | None
    argument_single_bytes: int | None
    estimated_characters: int | None


@contextlib.contextmanager
def measuring_lane_carriage():
    """Mark a carrying measurement: what earlier calls learned does not refuse it, and a cut reply keeps its text."""
    token = _measuring_lane_carriage.set(True)
    try:
        yield
    finally:
        _measuring_lane_carriage.reset(token)


def prompt_byte_count(text):
    return len((text or "").encode("utf-8", errors="surrogatepass"))


def _argument_space_limit(text_bytes, longest_argument_bytes, capacities=None):
    """(limit, source) of the operating system limit these arguments break, or None when they fit."""
    space, single = _argument_space_capacities() if capacities is None else capacities
    if space is not None and text_bytes > space:
        return space, "the operating system limit for a program's arguments and environment (SC_ARG_MAX)"
    if single is not None and longest_argument_bytes > single:
        return single, "the operating system limit for one program argument (MAX_ARG_STRLEN)"
    return None


def _argument_space_capacities():
    """Bytes available for all arguments and for one argument; unknown axes are None."""
    try:
        total = os.sysconf("SC_ARG_MAX")
        page = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):       # a system that reports no limit
        return None, None
    headroom = int(config._cfg_get("lane_carrying", "argument_headroom_bytes", ARGUMENT_HEADROOM_BYTES_DEFAULT))
    environment = sum(len(os.fsencode(name)) + len(os.fsencode(value)) + 2 + ARGUMENT_POINTER_BYTES
                      for name, value in os.environ.items())
    space = max(0, total - environment - headroom) if total > 0 else None
    single = LINUX_ARGUMENT_LIMIT_PAGES * page - 1      # the closing NUL counts
    return space, single if sys.platform.startswith("linux") else None


def lane_message_limit(lane):
    """(bytes one message carries whole, where the number comes from); (None, "not measured") when nobody knows."""
    from spendguard.store.reference_data import lane_spec
    configured = config._cfg_get("lane_carrying", "message_limit_bytes", {}) or {}
    if lane in configured:
        limit = configured[lane]
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError(f"lane_carrying.message_limit_bytes[{lane!r}] must be a positive whole number of bytes")
        return limit, "the setting lane_carrying.message_limit_bytes"
    measured = resource_state.measured_lane_carriage(lane)
    if measured.get("message_limit_bytes") and not _measuring_lane_carriage.get():
        return measured["message_limit_bytes"], f"measured {measured.get('message_limit_measured_at')}"
    row = lane_spec(lane) or {}
    if row.get("message_limit_bytes"):
        return row["message_limit_bytes"], row["message_limit_evidence"]
    return None, CARRYING_LIMIT_NOT_MEASURED


def _codex_program_path():
    from spendguard.store.reference_data import lane_spec
    reference = (lane_spec("codex") or {}).get("program_limit") or {}
    executable = reference.get("executable")
    environment_key = reference.get("executable_env")
    return config.cli_resolver(executable, environment_key)() if executable and environment_key else None


@lru_cache(maxsize=None)
def _codex_program_version_at_path(executable, modified_ns):
    """Read the installed program version without starting a model turn."""
    try:
        result = subprocess.run([executable, "--version"], capture_output=True, text=True,
                                timeout=CODEX_VERSION_PROBE_TIMEOUT_S, env=config.lane_exec_env(executable))
    except (OSError, subprocess.TimeoutExpired, config.IsolatedCliLaunchError):
        return None
    parts = result.stdout.strip().split() if result.returncode == 0 else ()
    return parts[-1] if parts else None


def codex_installed_program_version():
    executable = _codex_program_path()
    if not executable:
        return None
    try:
        modified_ns = os.stat(executable).st_mtime_ns
    except OSError:
        return None
    return _codex_program_version_at_path(executable, modified_ns)


def lane_program_limit(lane, program_version=None):
    """The program's character ceiling, with a measured version-specific override."""
    from spendguard.store.reference_data import lane_spec
    reference = (lane_spec(lane) or {}).get("program_limit") or {}
    measured = resource_state.measured_lane_carriage(lane)
    version = program_version
    if version is None and lane == "codex" and measured.get("program_limit_chars"):
        version = codex_installed_program_version()
    if (measured.get("program_version") == version and measured.get("program_limit_chars")
            and not _measuring_lane_carriage.get()):
        return measured["program_limit_chars"], f"measured {measured.get('program_limit_measured_at')} ({version})"
    if reference.get("unit") == "characters" and (version is None or version == reference.get("version")):
        return reference["value"], reference["source"]
    return None, CARRYING_LIMIT_NOT_MEASURED


def lane_size_reference_rows():
    """Registry rows needed by the execution size answer."""
    from spendguard.store.reference_data import all_lanes, lane_spec
    return ((lane, lane_spec(lane)) for lane in all_lanes())


def lane_size_measurement(lane):
    """Measured carriage facts for the execution size answer."""
    return resource_state.measured_lane_carriage(lane)


def record_codex_program_refusal(maximum_chars, actual_chars, program_version):
    """Learn a structured Codex character refusal for this installed version."""
    from datetime import datetime, timezone
    from spendguard.manage.token_operations import LANE_PROMPT_OVER_CARRYING_LIMIT
    if program_version:
        measurement = resource_state.measured_lane_carriage("codex")
        resource_state.record_measured_lane_carriage("codex", {
            **measurement, "program_version": program_version, "program_limit_chars": maximum_chars,
            "program_limit_measured_at": datetime.now(timezone.utc).isoformat(),
            "program_limit_source": "codex app-server input_too_large envelope",
        })
    return {"reason": LANE_PROMPT_OVER_CARRYING_LIMIT, "prompt_chars": actual_chars,
            "carrying_limit_chars": maximum_chars, "carrying_limit_unit": "characters",
            "error": (f"codex refused {actual_chars} characters; its program limit is {maximum_chars} "
                      "characters. Split the prompt or use another permitted OpenAI route")}


def _prompt_travels_as_argument(row, model, agentic):
    declared = row.get("agentic_prompt_argument" if agentic else "completion_prompt_argument", False)
    if isinstance(declared, str):
        found = _lane_health_accessors.resolve__lane_for(row["provider"], executor="pool", include_cooling=True)
        return getattr(found[1], declared)(model) if found else True    # unloadable: judge it by the stricter limit
    return declared


def _program_argument_environment_capacity(row, model, program_version):
    """Prompt bytes left in a measured program stack after the real command and child environment."""
    reference = row.get("program_limit") or {}
    if reference.get("unit") != "argument and environment bytes":
        return None
    executable = config.cli_resolver(reference["executable"], reference["executable_env"])()
    command_path = executable or reference["executable"]
    resolved = _lane_health_accessors.resolve__lane_for(row["provider"], executor="pool", include_cooling=True)
    builder = getattr(resolved[1], reference["argument_command_builder"], None) if resolved else None
    if builder is None:
        return None
    command = builder(command_path, "", model)
    if not isinstance(command, (tuple, list)):
        return None
    environment = config.lane_plan_env()
    if executable:
        directory = os.path.dirname(os.path.abspath(executable))
        environment["PATH"] = directory + (os.pathsep + environment["PATH"] if environment.get("PATH") else "")
    argument_bytes = sum(len(os.fsencode(arg)) + 1 + ARGUMENT_POINTER_BYTES for arg in command)
    environment_bytes = sum(len(os.fsencode(key)) + len(os.fsencode(value)) + 2 + ARGUMENT_POINTER_BYTES
                            for key, value in environment.items())
    measured_platform = f"{sys.platform}-{platform.machine()}"
    verified = (program_version == reference["version"] and measured_platform == reference["platform"]
                and executable is not None)
    source = f"program argument and environment limit measured {reference['measured_at']} ({reference['source']})"
    if not verified:
        source += "; estimate for unverified program version, platform, or executable"
    return max(0, reference["value"] - argument_bytes - environment_bytes), source


def _lane_route_prompt_limits(lane, row, model, program_version, as_argument, system_bytes):
    """Collect route facts once; a stream bypasses per-message and argument limits."""
    limits = []
    character_limit, character_source = lane_program_limit(lane, program_version)
    if character_limit is not None:
        limits.append((character_limit, "characters", character_source, False))
    measured = resource_state.measured_lane_carriage(lane)
    if measured.get("prompt_limit_bytes") and not _measuring_lane_carriage.get():
        limits.append((measured["prompt_limit_bytes"], "UTF-8 bytes",
                       f"measured {measured.get('prompt_limit_measured_at')} over several messages", False))
    message_limit, message_source = lane_message_limit(lane)
    argument_total, argument_single = (None, None)
    if not row.get("several_messages"):
        if message_limit is not None:
            limits.append((message_limit, "UTF-8 bytes", message_source, False))
        program_capacity = _program_argument_environment_capacity(row, model, program_version)
        if program_capacity is not None:
            source = program_capacity[1] + ("; pipe carriage beyond this limit is unproved" if not as_argument else "")
            limits.append((program_capacity[0], "UTF-8 bytes", source, False))
        if as_argument:
            argument_total, argument_single = _argument_space_capacities()
            if argument_total is not None:
                limits.append((argument_total, "UTF-8 bytes", "operating system argument space", True))
            if argument_single is not None:
                limits.append((argument_single + system_bytes, "UTF-8 bytes",
                               "operating system single argument", True))
    elif as_argument:
        argument_total, argument_single = _argument_space_capacities()
    return tuple(limits), message_limit, message_source, argument_total, argument_single


def _effective_prompt_limit(fact, system_characters, system_bytes):
    limit, unit, _, _ = fact
    overhead = system_characters if unit == "characters" else system_bytes
    return max(0, limit - overhead)


def _route_ceiling_system_overhead(row, system):
    system_text = (system or "") if row.get("system_argument") else (system or "").strip()
    joined = bool(system_text) and not row.get("system_argument")
    system_bytes = prompt_byte_count(system_text)
    return (system_bytes, system_bytes + (SYSTEM_PROMPT_SEPARATOR_BYTES if joined else 0),
            len(system_text) + (len("\n\n") if joined else 0))


def _selected_route_prompt_limit(limits, sample, system_characters, system_bytes):
    sample_bytes = prompt_byte_count(sample) if sample else 0
    ratio = (sample_bytes / len(sample)) if sample_bytes else DEFAULT_PROMPT_BYTES_PER_CHARACTER
    limiting = min(limits, key=lambda fact: _effective_prompt_limit(
        fact, system_characters, system_bytes) / (ratio if fact[1] != "characters" else 1),
                   default=None)
    value = _effective_prompt_limit(limiting, system_characters, system_bytes) if limiting else None
    estimated = (int(value if limiting[1] == "characters" else value / ratio) if limiting else None)
    return limiting, value, estimated


def lane_route_prompt_ceiling(lane, *, model=None, agentic=False, as_argument=None,
                              program_version=None, system=None, sample=None):
    """One route's whole-prompt ceiling: value, unit, source and available sending way.

    A sample sets the bytes-per-character conversion for comparing byte and character facts. The exact decision
    checks the complete prompt against the original facts, without using this estimated conversion.
    """
    from spendguard.store.reference_data import lane_spec
    row = lane_spec(lane) or {}
    travels_as_argument = (_prompt_travels_as_argument(row, model, agentic)
                           if as_argument is None else as_argument)
    system_bytes, system_overhead_bytes, system_characters = _route_ceiling_system_overhead(row, system)
    limits, message_limit, message_source, argument_total, argument_single = _lane_route_prompt_limits(
        lane, row, model, program_version, travels_as_argument, system_bytes)
    limiting, value, estimated_characters = _selected_route_prompt_limit(
        limits, sample, system_characters, system_overhead_bytes)
    way = (PROMPT_AS_MESSAGE_STREAM if row.get("several_messages") else
           PROMPT_AS_ARGUMENT if travels_as_argument else PROMPT_AS_ONE_MESSAGE)
    return LaneRoutePromptCeiling(
        lane, value, limiting[1] if limiting else "unbounded",
        limiting[2] if limiting else CARRYING_LIMIT_NOT_MEASURED, way, limits,
        message_limit, message_source, argument_total, argument_single, estimated_characters)


def _broken_route_prompt_limit(ceiling, prompt_chars, prompt_bytes):
    for limit, unit, source, requires_exact in ceiling.limits:
        if requires_exact:
            continue  # argument capacities need the exact per-argument check below
        actual = prompt_chars if unit == "characters" else prompt_bytes
        if actual > limit:
            return limit, unit, source
    return None


def _route_prompt_dimensions(row, prompt, system):
    prompt_bytes = prompt_byte_count(prompt)
    system_text = (system or "") if row.get("system_argument") else (system or "").strip()
    system_bytes = prompt_byte_count(system_text)
    joined = system_bytes and not row.get("system_argument")
    total = prompt_bytes + system_bytes + (SYSTEM_PROMPT_SEPARATOR_BYTES if joined else 0)
    characters = len(prompt or "") + len(system_text) + (len("\n\n") if joined else 0)
    longest = total if joined or not system_bytes else max(prompt_bytes, system_bytes)
    return total, characters, longest


def _refused_route_carriage(lane, total, characters, broken):
    limit, unit, source = broken
    unit = "bytes" if unit == "UTF-8 bytes" else unit
    return LanePromptCarriage(lane, PROMPT_NOT_CARRIED, total,
                              limit if unit != "characters" else None, source, characters,
                              limit if unit == "characters" else None, unit)


def _streamed_route_carriage(lane, total, characters, ceiling, argument_broken):
    message_broken = ceiling.message_limit_bytes is not None and total > ceiling.message_limit_bytes
    if ceiling.way != PROMPT_AS_MESSAGE_STREAM or not (message_broken or argument_broken):
        return None
    limit, source = ((ceiling.message_limit_bytes, ceiling.message_source) if message_broken else argument_broken)
    return LanePromptCarriage(lane, PROMPT_AS_MESSAGE_STREAM, total, limit, source, characters)


def _accepted_route_carriage(lane, total, characters, ceiling):
    if ceiling.unit == "characters" and ceiling.message_limit_bytes is None:
        raw_character_limit = next(limit for limit, unit, _, _ in ceiling.limits if unit == "characters")
        return LanePromptCarriage(lane, PROMPT_AS_ONE_MESSAGE, total, None, ceiling.source,
                                  characters, raw_character_limit, "characters")
    return LanePromptCarriage(lane, PROMPT_AS_ONE_MESSAGE, total, ceiling.message_limit_bytes,
                              ceiling.message_source, characters)


def decide_lane_prompt_carriage(lane, prompt, system=None, *, model=None, agentic=False, as_argument=None,
                                program_version=None):
    """The ONE decision whether, and how, a plan route carries this text whole. It makes no call.

    `as_argument` is given by an executor that is about to build its command; everyone else leaves it out and the
    lane registry answers.
    """
    from spendguard.store.reference_data import lane_spec
    row = lane_spec(lane) or {}
    total, prompt_chars, longest = _route_prompt_dimensions(row, prompt, system)
    ceiling = lane_route_prompt_ceiling(lane, model=model, agentic=agentic, as_argument=as_argument,
                                        program_version=program_version, system=system, sample=prompt)
    broken = _broken_route_prompt_limit(ceiling, prompt_chars, total)
    argument_broken = (ceiling.argument_total_bytes is not None or ceiling.argument_single_bytes is not None) and (
        _argument_space_limit(total, longest, (ceiling.argument_total_bytes, ceiling.argument_single_bytes)))
    if broken is None and argument_broken and ceiling.way != PROMPT_AS_MESSAGE_STREAM:
        broken = argument_broken[0], "bytes", argument_broken[1]
    if broken:
        return _refused_route_carriage(lane, total, prompt_chars, broken)
    streamed = _streamed_route_carriage(lane, total, prompt_chars, ceiling, argument_broken)
    if streamed:
        return streamed
    return _accepted_route_carriage(lane, total, prompt_chars, ceiling)


def refuse_uncarriable_lane_prompt(lane, prompt, system=None, *, carriage=None, **route):
    """None when the route carries the text, else the typed refusal that replaces the call. Nothing was started."""
    from spendguard.manage.token_operations import LANE_PROMPT_OVER_CARRYING_LIMIT
    carriage = carriage or decide_lane_prompt_carriage(lane, prompt, system, **route)
    if carriage.how != PROMPT_NOT_CARRIED:
        return None
    count = carriage.prompt_chars if carriage.limit_unit == "characters" else carriage.prompt_bytes
    limit = carriage.limit_chars if carriage.limit_unit == "characters" else carriage.limit_bytes
    return {"text": None, "reason": LANE_PROMPT_OVER_CARRYING_LIMIT, "prompt_bytes": carriage.prompt_bytes,
            "prompt_chars": carriage.prompt_chars, "carrying_limit_bytes": carriage.limit_bytes,
            "carrying_limit_chars": carriage.limit_chars, "carrying_limit_unit": carriage.limit_unit,
            "carrying_limit_source": carriage.limit_source,
            "error": (f"{lane} was not called: the prompt is {count} {carriage.limit_unit} and this route carries "
                      f"{limit} ({carriage.limit_source}). Split the prompt or name another route")}


def lane_carries_prompt(lane, prompt, system=None, **route):
    """Whether a chooser may pick this route for this text. No text known yet means no reason to exclude it."""
    if prompt is None:
        return True
    return (not _lane_too_big(lane, prompt)
            and decide_lane_prompt_carriage(lane, prompt, system, **route).how != PROMPT_NOT_CARRIED)


def lane_prompt_cut_failure(result, lane, prompt, consumed_chars, detail):
    """The typed failure for a reply whose prompt was cut: no text, and the consumed size becomes the ceiling."""
    from spendguard.manage.token_operations import LANE_PROMPT_NOT_CONSUMED_WHOLE
    from .subscription_cli_results import CONSUMPTION_NOT_CONSUMED_WHOLE
    resource_state.set_size_ceiling(resource_state.lane_key(lane), min(consumed_chars, len(prompt)))
    withheld = {"withheld_text": result.get("text")} if _measuring_lane_carriage.get() else {}
    return {**result, **withheld, "text": None, "prompt_consumption": CONSUMPTION_NOT_CONSUMED_WHOLE,
            "reason": LANE_PROMPT_NOT_CONSUMED_WHOLE,
            "_admitted_no_retry": True,   # the vendor ran it: the at-most-once rule applies
            "error": f"{lane} did not consume the whole prompt: {detail}"}


def check_lane_consumed_whole_prompt(result, lane, provider, system, prompt):
    """The ONE check every lane reply passes: did the vendor consume all the text it was sent?

    Returns the reply with its `prompt_consumption` verdict. A reply the vendor's own usage proves partial becomes
    a typed failure without its text, and the consumed size becomes the lane's learned size ceiling.
    """
    from spendguard.analyze.cost_estimation import smallest_tokenizer_count
    from spendguard.manage.token_operations import prompt_consumption_tolerance
    from . import subscription_cli_results as consumption
    if result.get("error") or not (result.get("text") or "").strip():
        return result
    reported, basis = result.get("in_tok"), result.get("in_tok_basis")
    sent = "".join(filter(None, (system, prompt)))
    tolerance = prompt_consumption_tolerance()
    counted = smallest_tokenizer_count(sent, provider) if basis == consumption.IN_TOK_VENDOR_REPORTED else None
    verdict = consumption.prompt_consumption_verdict(reported, basis, counted, tolerance)
    if verdict != consumption.CONSUMPTION_NOT_CONSUMED_WHOLE:
        if (result.get("vendor_turns") is not None
                and result["vendor_turns"] > result.get("prompt_messages", 1)):
            verdict = consumption.CONSUMPTION_NOT_VERIFIABLE
        return {**result, "prompt_consumption": verdict}
    consumed_chars = int(len(sent) * reported / counted)   # scaffold included, so never an understatement
    return lane_prompt_cut_failure(
        result, lane, prompt, consumed_chars, f"{len(sent)} characters sent, {reported} input tokens reported by the "
        f"vendor, at least {math.ceil(counted * (1 - tolerance))} expected")


def judge_lane_prompt_fits(model, prompt, system=None):
    """Whether the selected model's lane carries this judge prompt whole."""
    from . import execution_accessors
    provider = execution_accessors.resolve_provider_for(model)
    lane = execution_accessors.resolve__LANES().get(provider, (None, None))[0]
    return not lane or lane_carries_prompt(lane, prompt, system, model=model)


def _learn_from_fallback(lane_name, prompt, api_failed, model=None, transient=False):
    """The auto-route decision from the API-fallback OUTCOME (never the lane's error string). The REASON for the
    miss decides what is learned — throwing the reason away is exactly what let a quota miss disable a lane:
      api_failed=True  → the API ALSO failed ⇒ a real problem: cool the lane. Returns "down".
      transient=True   → the lane failed with a STRUCTURED quota/rate signal (a parsed reset window) ⇒ NOT a size
                         or content limit. The lane was already cooled UNTIL its reset window, so learn NOTHING
                         about suitability and never pin a size ceiling. Returns "transient". (THE FIX: a quota
                         miss used to be indistinguishable from "prompt too big" and permanently bypassed the lane.)
      otherwise the API answered where the lane did not ⇒ unsuitable for THIS prompt. A SIZE ceiling is learned
      ONLY when the failing size is LARGER than a size the lane has PROVEN it can answer (proven_good > 0) — a
      genuine size signal. Without a proven-good baseline the miss is ambiguous (schema/content/a not-yet-parsed
      transient), so back off THIS model on THIS lane (retryable) rather than pin a PERMANENT size ceiling from the
      very first miss — the poison that starved a whole working lane. The signals are FACTS (did the API answer? a
      structured quota token?), never a keyword read of the prose."""
    if api_failed:
        _lane_cool(lane_name, reason="down")
        return "down"
    if transient:
        return "transient"
    n = len(prompt or "")
    _ok = resource_state.proven_good(resource_state.lane_key(lane_name))
    if _ok > 0 and n > _ok:                         # failure ABOVE a proven-good size ⇒ a genuine size limit
        resource_state.set_size_ceiling(resource_state.lane_key(lane_name), n)   # min-ratchet + re-test window
        return "unsuitable"
    if model:                                       # no proven-good baseline (or within it) ⇒ model/content miss,
        # A REPEAT within the cooldown window is a CONFIRMED miss (the first was already backed off and the window has
        # not expired, yet the SAME (lane,model) failed again) — promote THIS specific id into the lane's unserved set
        # so the dispatch PREFLIGHT substitutes it (lane_served_substitute, strong-tier-first — no downgrade) next time
        # instead of re-attempting + bleeding to metered+unpriced on the ~cooldown cycle forever. maybe_refresh_on_failure
        # re-measures the lane's CONFIGURED models, so a caller-supplied id that was never a configured lane model (e.g.
        # glm-5.3-flashx requested on zai-coding, which serves glm-5.3) is otherwise NEVER recorded unserved. First miss
        # stays retryable (no poison from a fluke); the servability RECOVERY probe un-promotes it if the lane serves it
        # again. $0 (a cooling read + a catalog merge); never fails over this bookkeeping.
        _lane_model_cool(lane_name, model)  # Ambiguous misses cannot establish model unavailability.
        try:                                        # a REPEATED model-miss may be a PERMANENT plan drop (codex 0.160.1
            from ... import lane_servability as _ls_fb  # dropped gpt-5.6-sol) — re-measure this lane's servability so the
            _ls_fb.maybe_refresh_on_failure(lane_name)  # drop is recorded + shouted within a throttle window, not all day
        except Exception:
            pass                                    # the trigger is a bonus; a miss must never fail over it
    return "model-cooled"                           # size ceiling from an ambiguous first miss




def _raise_no_metered_fallback_refusal(lane_name, refusal_reason, model=None, allow_metered=False, **details):
    """Record and decide every transition from a lane to the metered provider."""
    from .vendor_call import _record_lane_metering_transition
    return _record_lane_metering_transition(lane_name, refusal_reason, model, allow_metered, **details)


from . import execution_accessors as _lane_health_accessors

_lane_health_accessors.set_lane_metering_refusal_resolver(
    lambda *args, **kwargs: _raise_no_metered_fallback_refusal(*args, **kwargs)
)


def _codex_auth_failure(exc):
    """Name descriptor exhaustion while retaining the inconclusive auth result."""
    if isinstance(exc, OSError) and exc.errno in (errno.EMFILE, errno.ENFILE):
        return {"authed": None, "error": f"codex auth pipe descriptor exhaustion refused: {exc}"}
    return {"authed": None}
