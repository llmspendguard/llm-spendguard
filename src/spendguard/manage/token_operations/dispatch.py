"""The DISPATCH GOVERNOR — bounded concurrency + optional rate pacing per vendor/lane, so cross-LLM work at
scale QUEUES instead of thrashing or 429-storming.

Why this exists (the gap `fan_out` alone leaves). `fan_out` spawns one ThreadPoolExecutor per call sized to the
vendor count. That is correct for ONE panel of four. It is wrong the moment a caller runs many panels at once —
honestreview reviews 50 files x 4 vendors, and naive fan-out puts ~200 calls in flight simultaneously. Two
distinct things then break, and neither is a bug in fan_out:
  * the SUBSCRIPTION LANES are subprocess-based (claude-code spawns `claude`, codex spawns `codex`, each paying a
    cold start + a ~14K-token context injection). Fifty concurrent CLI processes on one plan is slower than a
    small pool and trips the plan's own concurrency throttle — measured as lane cooldowns cascading.
  * the METERED vendors hit provider RPM/TPM limits and return 429s, which the transport path then RETRIES,
    turning a rate limit into a latency multiplier.

The fix is an ADMISSION layer that is separate from accounting (the ledger, done) and from the hard-cap refusal
(the gate, done). This is LAYER 3 — SCHEDULING: per (vendor | lane) it bounds how many calls are in flight, and
optionally how many start per minute, and makes the overflow WAIT rather than fire or fail. It is the LiteLLM
Router idea (rpm/tpm/max-parallel per deployment) sized to this codebase — in-process, because the work is one
job's I/O fan-out, not a distributed queue; a broker would be a different product and rebuild what a bounded
semaphore already does.

KEYING. Vendors that ride the SAME subscription lane share ONE budget — one plan, one CLI, one throttle — so the
key is the lane name when `_execution_accessors.resolve__lane_for(vendor)` is active, else the vendor. That is the whole reason a
lane and a vendor cannot share a concurrency counter.

HONESTY UNDER LOAD. Waiting for a slot counts against the caller's deadline (a caller who asks for an answer in
60s means end-to-end, queue time included). If no slot frees within the deadline, acquire() raises
DispatchTimeout, which vendor_call maps to DEADLINE_EXCEEDED — a queued call that never ran is a failure with a
reason, never a silent success. Same invariant as everywhere else here.

Limits are NAMED DEFAULTS + config/env overrides — never a literal at a call site. Conservative by default: the
concurrency bound protects the lanes, RPM pacing is off (0) until a deployment sets a real number, and a
four-vendor panel is unconstrained by either.
"""
from spendguard.generate.execution import execution_accessors as _execution_accessors
import os
import select
import json
import sys
import threading
import time

# ── Default limits (named, overridable via config `dispatch.*` or env `SPENDGUARD_DISPATCH_*`) ───────────────
# A subscription lane is a heavy subprocess (CLI cold-start + context injection); a handful in flight beats a
# swarm. A metered vendor is a plain HTTPS call and tolerates more. Neither number is keyed to a model — they
# are the admission budget for a whole lane / a whole vendor, and a 4-vendor panel touches neither.
DEFAULT_LANE_CONCURRENCY = 8       # max concurrent calls sharing one subscription lane (claude-code/codex/zai).
# MEASURED plan ceilings are ~12 concurrent (codex ≥12 with 0 errors; zai Max ~12, hard 429 at 16), so 8 exploits
# the plan with headroom; a 429/quota still trips the per-lane cooldown (and zai retries 429 with backoff), so
# overshoot self-corrects. Per-lane override: dispatch.lane_concurrency_<lane> (below). Was 3 — a pre-measurement
# floor that throttled the whole cross-lane fan below every plan's real concurrency (the "governor throttle").
# Metered concurrency per vendor is DISCOVERED online (AIMD), not fixed. Providers are stateless HTTP — parallel up to
# EACH vendor's own concurrent-connection limit, which varies wildly (a touchy account 429s at ~4, a tolerant one runs
# dozens) and is only observable via a 429. So a single static cap is wrong for every vendor BY CONSTRUCTION: instead the
# window starts at a FLOOR, additively GROWS toward a generous CEILING on clean success ("push until 429"), and
# multiplicatively backs off on a 429/529. The ceiling is the upper bound (per-vendor tunable: vendor_concurrency_<vendor>);
# the floor is the cold-start admission before anything is learned (kept = the old flat cap, so cold behaviour is unchanged).
DEFAULT_VENDOR_CONCURRENCY_FLOOR = 8      # cold-start concurrent metered calls to one vendor, before the AIMD window learns
DEFAULT_VENDOR_CONCURRENCY_CEILING = 32   # the AIMD grow ceiling per vendor; raise one provider via dispatch.vendor_concurrency_<vendor>
DEFAULT_RPM = 0                    # requests/minute per key; 0 = pacing OFF (only concurrency governs). Opt-in.
DEFAULT_TPM = 0                    # tokens/minute per key (input+output); 0 = pacing OFF. The quantity that ACTUALLY
# 429s on OpenAI/Anthropic (an enqueued-/tokens-per-minute ceiling), which a concurrency or RPM cap cannot bound — a
# handful of big-context calls blow TPM while well under both. Seeded from each provider's real limit via config
# `dispatch.tpm_<vendor>` (never a literal here); 0 until set, then Step-3 self-calibration learns it from 429 headers.
DEFAULT_GLOBAL_CONCURRENCY = 128   # a machine-wide ceiling across ALL keys — the last backstop against a swarm. Set high
# enough that a multi-vendor fan (each vendor up to its own ceiling) is bounded by the PER-VENDOR AIMD caps, not by this
# one slot — a too-low global (was 24: three vendors × 8 saturated it) head-of-lines a healthy vendor behind a busy one.
DISPATCH_POSITIVE_CONCURRENCY_MIN = 1

_ENV_PREFIX = "SPENDGUARD_DISPATCH_"


def codex_pool_sizing_snapshot(pool_size=None, *, strict=False):
    """Resolve the pool size, dispatch caps, and every binding source."""
    from ... import config
    pool_source = "advisor.codex_daemon_pool_size"
    if pool_size is None:
        pool_size = config.codex_daemon_pool_settings()["size"]
        if "SPENDGUARD_CODEX_DAEMON_POOL_SIZE" in os.environ:
            pool_source = "SPENDGUARD_CODEX_DAEMON_POOL_SIZE"
    lane_default = _limit("lane_concurrency", DEFAULT_LANE_CONCURRENCY, strict=strict)
    lane_value, lane_explicit = _limit("lane_concurrency_codex", lane_default, strict=strict, with_presence=True)
    lane_key = "lane_concurrency_codex" if lane_explicit else "lane_concurrency"
    limits = {
        pool_source: int(pool_size),
        _dispatch_sizing_source("global_concurrency"): max(
            DISPATCH_POSITIVE_CONCURRENCY_MIN, _limit("global_concurrency", DEFAULT_GLOBAL_CONCURRENCY, strict=strict)),
        _dispatch_sizing_source(lane_key): max(DISPATCH_POSITIVE_CONCURRENCY_MIN, lane_value),
    }
    effective = min(limits.values())
    binding = ", ".join(source for source, value in limits.items() if value == effective)
    return {"configured_size": int(pool_size), "effective_size": effective,
            "limits": limits, "binding_limit": {"setting": binding, "value": effective}}


def _dispatch_sizing_source(key):
    env_key = _dispatch_limit_env_key(key)
    try:
        int(os.environ[env_key])
    except (KeyError, ValueError):
        return "dispatch." + key
    return env_key


def codex_concurrency_with_reason(pool_size=None, *, strict=False):
    """Return effective Codex capacity and all settings that bind it."""
    sizing = codex_pool_sizing_snapshot(pool_size, strict=strict)
    binding = sizing["binding_limit"]
    return sizing["effective_size"], binding["setting"], binding["value"]


def effective_codex_concurrency(pool_size=None, *, strict=False):
    """Resolve Codex execution capacity without raising any configured safety bound."""
    return codex_concurrency_with_reason(pool_size, strict=strict)[0]


def effective_grok_concurrency(*, strict=False):
    """Resolve the Grok lane capacity from the executor/governor shared config SSOT."""
    from ... import config
    try:
        return config.grok_lane_concurrency()
    except Exception:
        if strict:
            raise
        return config.GROK_LANE_CONCURRENCY_FLOOR


def _off():
    """Kill switch: SPENDGUARD_DISPATCH_OFF=1 makes every acquire a no-op. The safety valve if the governor is
    ever suspected of holding a call — spend discipline must never depend on a scheduler being correct."""
    return os.environ.get(_ENV_PREFIX + "OFF") == "1"


def _dispatch_limit_env_key(key):
    """Environment spelling shared by limit reads and presence checks."""
    return _ENV_PREFIX + key.upper()


def _limit(key, default, *, strict=False, with_presence=False):
    """A dispatch limit: env `SPENDGUARD_DISPATCH_<KEY>` wins, then config `dispatch.<key>`, then the default.
    Parsed as int; malformed config falls back to the default unless strict=True.
    Strict capacity reads propagate config failures so the whole ceiling can use its floor."""
    env = os.environ.get(_dispatch_limit_env_key(key))
    if env is not None:
        try:
            value = int(env)
            return (value, True) if with_presence else value
        except (TypeError, ValueError):
            pass
    try:
        from ... import config
        missing = object()
        v = config._cfg_get("dispatch", key, missing)
        present = v is not missing
        value = int(v if present else default)
        return (value, present) if with_presence else value
    except Exception:
        if strict:
            raise
        value = int(default)
        return (value, False) if with_presence else value


# ── SELF-CALIBRATION — learn a vendor's REAL rate limit from provider 429 headers ─────────────────────────────────
# Admission's whole point is 'no user ever sees a 429', but TPM/RPM pacing only bites once a per-vendor limit EXISTS.
# This closes that gap with zero manual config: when a metered call returns 429, adapters reads the provider's own
# rate-limit headers (x-ratelimit-limit-tokens / anthropic-ratelimit-tokens-limit, and Retry-After) and teaches them
# here — dispatch then PACES to the learned limit, so the first limit-unknown 429 is the LAST. The store is in-memory
# for the per-call hot path AND a JSON file, so it survives restarts and one process's lesson reaches the others.
# Learning a LIMIT is parsing a fixed-format header into an int — never a meaning judgement.
_LEARN_RELOAD_S = 30.0
# ANTI-TRAP (a learned rate must NEVER trap us on a wrong/intermittent reading — two defenses):
#   A. LATEST-WINS: every observation OVERWRITES the prior (learn() SETS, never min-latches), and success headers
#      re-observe the real limit on EVERY call — so a transient/one-off low reading is corrected by the very next
#      normal call. This is what makes an INTERMITTENT bad limit self-heal instead of latching.
#   C. COOLDOWN CAP: a provider's Retry-After is honored but CAPPED (_cool_cap_s below), so a bad/huge value (a
#      misbehaving provider sending Retry-After: 86400) can never wedge a vendor in an endless cooldown.
_COOL_CAP_S_DEFAULT = 300          # 5m ceiling on any single Retry-After cooldown; override dispatch.cooldown_cap_s.


def _warn_learned_io(what, e):
    """Say ONCE (per process, per direction) that learned-rate-limit persistence hit an error. The store is fail-open
    by design — a corrupt/racing file must NEVER break admission (spend discipline cannot depend on the scheduler) —
    but the doctrine here is degrade LOUDLY, not silently: a persistently bad file has to be visible, not a stale limit
    quietly in force. Once, not per-call, so a broken disk never spams the log."""
    flag = f"_warned_{what}"
    if getattr(_LearnedLimits, flag, False):
        return
    setattr(_LearnedLimits, flag, True)
    import sys as _sys
    print(f"[spendguard] dispatch: learned rate-limit {what} failed ({type(e).__name__}: {str(e)[:80]}) — keeping "
          f"the in-memory limits and continuing; fix the file under $SPENDGUARD_HOME/dispatch/", file=_sys.stderr)


class _LearnedLimits:
    """Durable per-vendor {tpm, rpm} learned from provider rate-limit headers. get() serves the hot path from memory
    (reloading the JSON only when its mtime changed, and at most every _LEARN_RELOAD_S); learn() merges + ATOMICALLY
    rewrites the file (temp + os.replace) so a concurrent reader never sees a torn write. Fail-OPEN but LOUD-ONCE: an
    I/O or parse error keeps the in-memory limits and warns once (_warn_learned_io), never breaks admission."""
    __slots__ = ("_d", "_checked", "_lock")
    _warned_read = False        # class flags for the loud-once warnings (not instance slots)
    _warned_write = False

    def __init__(self):
        self._d = {}
        self._checked = 0.0     # monotonic time of the last file read; 0.0 = never loaded (see _maybe_reload)
        self._lock = threading.Lock()

    def _path(self):
        from ... import config
        d = config.HOME / "dispatch"
        d.mkdir(parents=True, exist_ok=True)
        return d / "learned_limits.json"

    def _maybe_reload(self):
        # Re-read the (small) file at most every _LEARN_RELOAD_S — NOT per call, and NOT gated on mtime: a restore/sync
        # can reset an mtime BACKWARD to a value already seen, so 'mtime unchanged' is not 'content unchanged' (the
        # classic staleness trap). Reading the whole small map on the TTL tick is cheap and cannot be fooled that way.
        # `_checked` doubles as the 'loaded at least once' flag (0.0 = never), so no separate state is needed.
        now = time.monotonic()
        if self._checked and (now - self._checked) < _LEARN_RELOAD_S:
            return
        self._checked = now
        try:
            import json as _json
            self._d = _json.loads(self._path().read_text() or "{}") or {}
        except FileNotFoundError:
            pass                                         # absent == empty; _checked is set so we won't re-read until TTL
        except Exception as e:
            _warn_learned_io("read", e)                  # corrupt/racing file → keep memory, say so ONCE (fail-open+loud)

    def for_vendor(self, vendor):
        self._maybe_reload()
        return self._d.get((vendor or "").strip().lower()) or {}

    def learn(self, vendor, tpm=None, rpm=None, conn=None, source=""):
        v = (vendor or "").strip().lower()
        if not v or (not tpm and not rpm and not conn):
            return

        def _stamp_vendor_limits(data):                  # edits the on-disk map in place — preserves OTHER vendors'
            cur = dict((data.get(v) if isinstance(data, dict) else None) or {})   # entries a concurrent process wrote
            if tpm and int(tpm) > 0:
                cur["tpm"] = int(tpm)
            if rpm and int(rpm) > 0:
                cur["rpm"] = int(rpm)
            if conn and int(conn) > 0:
                cur["conn"] = int(conn)     # learned CONCURRENT-CONNECTION cap — a connection-429 has no tpm/rpm header
            # This learned-limit stamp is persisted.
            cur["source"], cur["ts"] = source, time.time()
            data[v] = cur
            return data
        with self._lock:
            self._maybe_reload()
            _prev = self._d.get(v) or {}
            _prev_tpm, _prev_rpm, _prev_conn = _prev.get("tpm"), _prev.get("rpm"), _prev.get("conn")
            _stamp_vendor_limits(self._d)                # MEMORY holds the freshest lesson (always)
            _now = self._d.get(v) or {}
            if _now.get("tpm") == _prev_tpm and _now.get("rpm") == _prev_rpm and _now.get("conn") == _prev_conn:
                return                                   # the LIMIT is unchanged → memory is enough; skip the durable
                #                                          write. success headers repeat the same limit on EVERY call, so
                #                                          this persists ONCE per (vendor, limit), never a per-call backup.
            try:                                         # persist through the ONE backed-up, atomic JSON writer
                from ... import config
                out = config.update_json(self._path(), _stamp_vendor_limits, reason="learn-rate-limit")
                if isinstance(out, dict):
                    self._d = out                        # adopt the merged on-disk state (incl. other processes' vendors)
            except Exception as e:
                import spendguard.manage.admission.admission_accessors as _gate
                if _gate.resolve_is_deliberate_stop(e):
                    raise                                # a spend refusal / ledger LOCK is a DELIBERATE stop — PROPAGATE,
                _warn_learned_io("write", e)             # never downgrade. A transient IO/lock: memory holds the lesson.

    def forget(self, vendor=None):
        """Drop a vendor's learned limits (or ALL when None) from memory AND the persisted file, so the next read
        cold-starts fresh. Backs reset_connection_window (operator reset after a provider limit change / test
        cold-start). Propagates a deliberate stop (ledger lock); otherwise never raises."""
        def forget_limits(data):
            # Slot extent is coordination metadata, not a learned limit. Active holders may
            # occupy high-numbered slots across a reset and a later ceiling reduction.
            result = dict(data or {})
            targets = [vendor.strip().lower()] if vendor else list(result)
            for key in targets:
                entry = result.pop(key, {})
                if key.startswith("lane:") and entry.get("slot_scan_limit"):
                    result[key] = {"slot_scan_limit": entry["slot_scan_limit"]}
            return result

        with self._lock:
            if vendor:
                self._d.pop((vendor or "").strip().lower(), None)
            else:
                self._d = {}
            self._checked = time.monotonic()
            try:
                from ... import config
                p = self._path()
                if not p.exists():
                    return
                config.update_json(p, forget_limits, reason="forget-limits")
            except Exception as e:
                # doctrine: ok — deliberate-refusal containment via the gate's STRUCTURAL isinstance check
                # (gate.deliberate_stop_types()), the sanctioned primitive used across this module (see learn());
                # a spend refusal / ledger lock PROPAGATES, a transient file error is non-fatal (memory cleared above).
                import spendguard.manage.admission.admission_accessors as _g
                if _g.resolve_is_deliberate_stop(e):
                    raise


_LEARNED = _LearnedLimits()

# Reactive back-off: a 429's Retry-After cools THAT vendor's new admissions for that long. Process-local (in-memory) —
# the durable, cross-process half is the learned LIMIT above; this is the immediate 'we are over RIGHT NOW' window.
_COOL_UNTIL = {}
_COOL_LOCK = threading.Lock()
_RATCHET_AT = {}                   # vendor -> monotonic time of the last connection-cap ratchet (DEBOUNCE: a burst of
_RATCHET_LOCK = threading.Lock()   # concurrent connection-429s must step the cap ONCE per wave, not N times down to 1)
_GROW_AT = {}                      # vendor -> monotonic time of the last AIMD grow (debounce the ACK-side increase)
_GROW_WIN = 0.2                    # grow the connection window at most once per this window (RTT-ish additive increase)
LANE_AIMD_DECREASE_PERCENT_DEFAULT = 50
LANE_AIMD_GROW_STEP_DEFAULT = 1
LANE_AIMD_DECREASE_DEBOUNCE_MS_DEFAULT = 50
LANE_AIMD_GROW_DEBOUNCE_MS_DEFAULT = 200
LANE_AIMD_LOCK_TIMEOUT_MS_DEFAULT = 5000
LANE_AIMD_PERCENT_SCALE = 100
LANE_AIMD_MILLISECONDS_PER_SECOND = 1000
LANE_ADMISSION_POLL_MS_DEFAULT = 100
LANE_ADMISSION_POLL_MS_MINIMUM = 1
DISPATCH_RATE_RECHECK_S = 0.1


def _lane_admission_poll_seconds():
    return (max(LANE_ADMISSION_POLL_MS_MINIMUM, _limit("lane_admission_poll_ms", LANE_ADMISSION_POLL_MS_DEFAULT)) /
            LANE_AIMD_MILLISECONDS_PER_SECOND)


def _lane_window_ceiling(key):
    lane = key.removeprefix("lane:")
    return max(DISPATCH_POSITIVE_CONCURRENCY_MIN, _configured_lane_capacity(lane))


def _lane_window_current(key, ceiling):
    # The cached vendor reader has a 30-second TTL; admission must see another process's 429 immediately.
    try:
        data = json.loads(_LEARNED._path().read_text() or "{}")
        return max(1, min(ceiling, int((data.get(key) or {}).get("conn") or ceiling)))
    except FileNotFoundError:
        return ceiling


def _lane_slot_scan_limit(key, ceiling):
    """Remember the largest configured pool so slots held across a ceiling reduction are counted."""
    from ... import config
    try:
        data = json.loads(_LEARNED._path().read_text() or "{}")
    except FileNotFoundError:
        data = {}
    previous = int((data.get(key) or {}).get("slot_scan_limit") or 0)
    if previous >= ceiling:
        return previous

    def record_lane_slot_scan_limit(data):
        data = data or {}
        entry = dict(data.get(key) or {})
        entry["slot_scan_limit"] = max(ceiling, int(entry.get("slot_scan_limit") or 0))
        data[key] = entry
        return data

    return int(config.update_json(_LEARNED._path(), record_lane_slot_scan_limit,
                                  reason="lane-slot-scan-limit")[key]["slot_scan_limit"])


def _adjust_lane_connection_window(key, grow):
    """Atomically update the lane's shared connection window and its cross-process debounce."""
    from ... import config
    ceiling = _lane_window_ceiling(key)
    step = max(1, _limit("lane_aimd_grow_step", LANE_AIMD_GROW_STEP_DEFAULT))
    percent = max(1, min(LANE_AIMD_PERCENT_SCALE, _limit(
        "lane_aimd_decrease_percent", LANE_AIMD_DECREASE_PERCENT_DEFAULT)))
    if grow:
        delay = _limit("lane_aimd_grow_debounce_ms", LANE_AIMD_GROW_DEBOUNCE_MS_DEFAULT)
    else:
        delay = _limit("lane_aimd_decrease_debounce_ms", LANE_AIMD_DECREASE_DEBOUNCE_MS_DEFAULT)
    delay = max(0, delay)
    stamp = "lane_grow_ts" if grow else "lane_decrease_ts"
    now = time.time()

    def record_lane_connection_window(data):
        data = data or {}
        entry = dict(data.get(key) or {})
        current = min(ceiling, int(entry.get("conn") or ceiling))
        if now - float(entry.get(stamp) or 0) >= delay / LANE_AIMD_MILLISECONDS_PER_SECOND:
            entry["conn"] = (min(ceiling, current + step) if grow else
                             max(1, current * percent // LANE_AIMD_PERCENT_SCALE))
            entry[stamp] = now
            entry["source"] = "aimd-grow" if grow else "429-congestion"
            data[key] = entry
        return data

    coordinator = None
    if not _xp_off():
        lock_ms = _limit("lane_aimd_lock_timeout_ms", LANE_AIMD_LOCK_TIMEOUT_MS_DEFAULT)
        try:
            coordinator = _acquire_xp(key + ":window-admission", 1, max(0, lock_ms) / LANE_AIMD_MILLISECONDS_PER_SECOND)
        except DispatchTimeout:
            return
    try:
        data = config.update_json(_LEARNED._path(), record_lane_connection_window, reason="lane-connection-window")
    finally:
        if coordinator is not None:
            coordinator.release()
    if isinstance(data, dict):
        _LEARNED._d = data
        _LEARNED._checked = time.monotonic()


def _cool_vendor(vendor, seconds):
    if not seconds or float(seconds) <= 0:
        return
    v = (vendor or "").strip().lower()
    with _COOL_LOCK:
        _COOL_UNTIL[v] = max(_COOL_UNTIL.get(v, 0.0), time.monotonic() + float(seconds))


def _cooldown_left(vendor):
    v = (vendor or "").strip().lower()
    with _COOL_LOCK:
        return max(0.0, _COOL_UNTIL.get(v, 0.0) - time.monotonic())


def learn_rate_limit(vendor, tpm=None, rpm=None, retry_after_s=None, source="429-header"):
    """Teach the governor a vendor's REAL rate limit, learned from a provider 429. `tpm`/`rpm` (from the provider's
    x-ratelimit-limit-* headers) become that vendor's paced ceiling whenever no explicit dispatch.tpm_/rpm_ is set —
    so the first limit-unknown 429 is the LAST. `retry_after_s` (the 429's Retry-After) cools this vendor's new
    admissions for that long — the immediate back-off while the learned limit takes over. Called by adapters on every
    metered 429; safe with partial data (missing fields ignored), and never raises into the caller."""
    _LEARNED.learn(vendor, tpm=tpm, rpm=rpm, source=source)
    if retry_after_s:
        # defense C: honor the provider's Retry-After but CAP it (dispatch.cooldown_cap_s) so a bad/huge value can't
        # wedge this vendor in an endless cooldown. NOT silent: when it caps, say so — a GENUINELY long cool is not
        # lost, it simply re-cools on the NEXT 429 (each cycle capped), and an operator who sees this can raise
        # dispatch.cooldown_cap_s to honor a real long window fully. So a bad value can't trap us AND a real one isn't
        # silently discarded — it degrades to 'poll every cap seconds' with a visible reason.
        _cap = float(_limit("cooldown_cap_s", _COOL_CAP_S_DEFAULT))
        _ra = float(retry_after_s)
        if _ra > _cap:
            import sys as _sys
            print(f"[spendguard] dispatch: {vendor} asked for a {_ra:.0f}s cooldown (Retry-After) — CAPPING at "
                  f"{_cap:.0f}s (dispatch.cooldown_cap_s); a real long window then re-cools on the next 429, raise "
                  f"the cap to honor it in one shot", file=_sys.stderr)
        _cool_vendor(vendor, min(_ra, _cap))


def _learned_conn(vendor):
    """The learned per-vendor concurrent-connection cap (set by shrink_connection_window), or 0 if none learned yet."""
    return int((_LEARNED.for_vendor(vendor) or {}).get("conn") or 0)


def _vendor_ceiling(vendor):
    """UPPER bound the AIMD connection window grows toward for this metered vendor: per-vendor vendor_concurrency_<v> →
    vendor_concurrency → DEFAULT_VENDOR_CONCURRENCY_CEILING. This is the intuitive 'how many concurrent' knob — raise it
    for a tolerant provider (vendor_concurrency_openai=48) or lower it to hard-cap a touchy one."""
    v = (vendor or "").strip().lower()
    return max(1, _limit(f"vendor_concurrency_{v}", _limit("vendor_concurrency", DEFAULT_VENDOR_CONCURRENCY_CEILING)))


def _vendor_floor(vendor):
    """COLD-START admission for this metered vendor, before the window has learned anything — clamped to never exceed the
    vendor's ceiling, so an explicit low ceiling (e.g. vendor_concurrency_<v>=1) wins over the floor rather than being
    raised past it. Override the floor itself via vendor_concurrency_floor[_<v>]."""
    v = (vendor or "").strip().lower()
    raw = _limit(f"vendor_concurrency_floor_{v}", _limit("vendor_concurrency_floor", DEFAULT_VENDOR_CONCURRENCY_FLOOR))
    return max(1, min(int(raw), _vendor_ceiling(v)))


def shrink_connection_window(vendor):
    """AIMD MULTIPLICATIVE-DECREASE — the LOSS side of the TCP-style window. ANY rate-limit 429/529 is a CONGESTION
    signal (we do NOT try to subtype it — a provider may or may not send a tpm/rpm header, and guessing the kind is a
    meaning decision; backing off concurrency is the SAFE universal response to any 429, and tpm/rpm pacing, when a
    header IS present, is applied independently in learn_rate_limit). So SHRINK this vendor's learned concurrency cap
    (toward the in-flight count that was just refused, floor 1) and let the governor's slot-wait drain the over-cap wave
    on the next admit. Only ever LOWERS the cap (ground truth over an optimistic default); grow_connection_window
    recovers it on success. Debounced so a whole over-cap WAVE's many 429s step the cap ONCE, not N times to 1. No
    time-based cool: the remedy is LOWER CONCURRENCY (the ratchet + the slot-wait), not stalling every task on the clock.
    A deliberate stop (spend refusal / ledger lock surfaced by _LEARNED.learn) PROPAGATES; a transient bookkeeping error
    is swallowed (it must never turn a 429 into a crash). The applied cap is enforced live in Governor._conn_admit."""
    try:
        if (vendor or "").startswith("lane:"):
            _adjust_lane_connection_window(vendor, False)
            return
        v = (vendor or "").strip().lower()
        if not v:
            return
        _dbwin = 0.05                          # DEBOUNCE window: collapse a whole over-cap WAVE's many 429s into ONE
        now = time.monotonic()                 # step (never N steps straight down to 1 for a single wave)
        with _RATCHET_LOCK:
            recently = (now - _RATCHET_AT.get(v, 0.0)) < _dbwin
            if not recently:
                _RATCHET_AT[v] = now
        if not recently:
            cur = _learned_conn(v) or _vendor_floor(v)   # cold 429: the cap in effect was the cold-start floor
            # Target just BELOW the concurrency in flight when the 429 hit (the real ceiling is below it) — precise
            # convergence that does NOT slam to 1 the way a blind halving does. In-flight unknown → fall back to halving.
            _inflight = 0
            try:
                _inflight = int(_GOV._conn_inflight.get("vendor:" + v, 0) or 0)   # the TRUE in-flight connection count
            except Exception:
                _inflight = 0
            new = max(1, min(int(cur), _inflight - 1)) if _inflight > 1 else max(1, int(cur) // 2)
            if new < int(cur):
                _LEARNED.learn(v, conn=new, source="429-congestion")
    except Exception as e:
        import spendguard.manage.admission.admission_accessors as _g
        if _g.resolve_is_deliberate_stop(e):           # a spend refusal / ledger lock PROPAGATES (never fail-open)
            raise
        # else: a transient bookkeeping error must never turn a 429 into a crash


def grow_connection_window(vendor):
    """AIMD ADDITIVE-INCREASE — the ACK side of the TCP-style window: after a clean success, GROW this vendor's learned
    connection cap UP by 1 toward the ceiling, so concurrency RAMPS INTO each vendor's real limit ('push until 429') and
    the window RECOVERS headroom a prior 429 backed off. A vendor that never 429'd SEEDS at the floor on its first clean
    success and then climbs toward the ceiling (so a tolerant provider reaches its full ceiling instead of staying at the
    cold-start floor forever). Capped at the ceiling, debounced to ~once per _GROW_WIN, and it WAKES a waiter to use the
    freed slot. Never raises — an ACK-grow bookkeeping miss must not turn a success into a failure. The applied cap is
    enforced live in Governor._conn_admit (cold admission is _vendor_floor; grown admission is the learned cap)."""
    try:
        if (vendor or "").startswith("lane:"):
            _adjust_lane_connection_window(vendor, True)
            return
        v = (vendor or "").strip().lower()
        if not v:
            return
        cur = _learned_conn(v)
        ceil_default = _vendor_ceiling(v)
        if cur <= 0:
            target = _vendor_floor(v)           # SEED the window at the floor on the first clean success, then climb
        elif cur < ceil_default:
            target = cur + 1                    # ADDITIVE INCREASE toward the ceiling (one step per _GROW_WIN)
        else:
            return                              # already at the ceiling — nothing to grow
        now = time.monotonic()
        with _RATCHET_LOCK:
            if (now - _GROW_AT.get(v, 0.0)) < _GROW_WIN:
                return
            _GROW_AT[v] = now
        _LEARNED.learn(v, conn=target, source="aimd-grow")
        _GOV._conn_wake(v)                      # a slot opened — wake a waiter to use it
    except Exception as e:
        import spendguard.manage.admission.admission_accessors as _g
        if _g.resolve_is_deliberate_stop(e):            # a spend refusal / ledger lock PROPAGATES (never fail-open)
            raise
        # else: a transient ACK-grow bookkeeping error must never turn a success into a failure


def reset_connection_window(vendor=None):
    """Forget the learned connection cap + cooldown + ratchet/grow debounce for a vendor (or ALL when
    None), so subsequent calls cold-start the dynamic connection window afresh. For an operator resetting a vendor after
    a provider limit change, and for tests exercising independent cold starts. Live holders remain counted. Clears
    learned in-process state AND the persisted learned limits. Never raises."""
    try:
        v = (vendor or "").strip().lower()
        with _RATCHET_LOCK:
            if v:
                _COOL_UNTIL.pop(v, None)
                _RATCHET_AT.pop(v, None)
                _GROW_AT.pop(v, None)
            else:
                _COOL_UNTIL.clear()
                _RATCHET_AT.clear()
                _GROW_AT.clear()
        # A reset changes the learned window, not live holders. Removing their
        # counters or semaphores would permit over-admission until they exit.
        _LEARNED.forget(v or None)
    except Exception as e:
        import spendguard.manage.admission.admission_accessors as _g
        if _g.resolve_is_deliberate_stop(e):            # a spend refusal / ledger lock PROPAGATES (never fail-open)
            raise
        # else: a transient reset bookkeeping error is non-fatal


def _catalog_rate(vendor, model):
    """The PROACTIVE cold-cap (rpm, tpm) for (vendor, model) from the model catalog's published limits — the floor the
    governor paces against BEFORE any header is learned, so a cold burst can't storm (the root cause: anthropic had
    rpm=0/tpm=0 and only a concurrency cap, so 6 workers all admitted and blew the real per-minute limit). tpm uses the
    INPUT-tokens/min ceiling (itpm) for a per-family vendor, else the vendor tpm floor. (0,0) when the vendor/model is
    not curated — an uncurated vendor keeps today's behaviour (concurrency-only), never a fabricated cap. Lazy import
    (model_catalog is import-light; avoids a cycle) and fail-safe: a lookup error never breaks admission."""
    try:
        from ... import model_catalog
        cap = model_catalog.rate_limit_for(model, provider=vendor) or {}
    except Exception:
        return 0, 0
    return int(cap.get("rpm") or 0), int(cap.get("itpm") or cap.get("tpm") or 0)


def effective_limits(vendor, model=None):
    """The {rpm, tpm, source} the governor WILL pace this (vendor, model) against RIGHT NOW: explicit config > the
    SELF-LEARNED header limit > the PROACTIVE catalog cold-cap floor. This is the observability the 429-storm guard and
    `doctor` read to answer 'is this vendor actually paced, or admitting unlimited?'. rpm/tpm 0 means genuinely unpaced
    (a $0 lane, or an uncurated vendor). Never raises."""
    vendor = (vendor or "").strip().lower()
    rpm = int(_limit(f"rpm_{vendor}", 0) or 0)
    tpm = int(_limit(f"tpm_{vendor}", 0) or 0)
    source = "config" if (rpm or tpm) else ""
    learned = _LEARNED.for_vendor(vendor) or {}
    if not rpm:
        rpm = int(learned.get("rpm") or 0)
        source = source or (learned.get("source") if rpm else "")
    if not tpm:
        tpm = int(learned.get("tpm") or 0)
        source = source or (learned.get("source") if tpm else "")
    if not rpm or not tpm:
        crpm, ctpm = _catalog_rate(vendor, model)
        rpm, tpm = (rpm or crpm), (tpm or ctpm)
        source = source or ("catalog-cold-cap" if (crpm or ctpm) else "")
    return {"rpm": rpm, "tpm": tpm, "source": source or "unpaced"}


def rate_per_s(vendor, model=None):
    """The vendor's sustainable realtime requests/second = effective rpm / 60 — the ONE place that conversion lives
    (the storm combo sizes its realtime budget from it). None when no rpm is known (an unpaced $0 lane / uncurated
    vendor); the CALLER chooses the policy for 'unknown' — storm_route declines to coalesce (None → direct path),
    submit_storm raises (it cannot size a budget without it). Never raises."""
    rpm = int((effective_limits(vendor, model) or {}).get("rpm") or 0)
    return (rpm / 60.0) if rpm > 0 else None


def learned_limits(vendor=None):
    """The learned per-vendor limits, for observability / a receipt / a test: one vendor's {tpm,rpm,source,ts}, or the
    whole map when vendor is None."""
    if vendor is not None:
        return dict(_LEARNED.for_vendor(vendor))
    _LEARNED._maybe_reload()
    return {k: dict(v) for k, v in _LEARNED._d.items()}


class DispatchTimeout(RuntimeError):
    """No dispatch slot for this key became free within the caller's deadline. Raised, never swallowed — the
    caller (vendor_call.call) turns it into a DEADLINE_EXCEEDED Result so a queued-out call is an honest
    failure, not an empty success."""


# ── Cross-process admission (flock slot-files) ──────────────────────────────────────────────────────────────
# The in-process semaphores bound ONE interpreter. But two separate runs on the same machine — a `spendguard ask`
# and a honestreview panel, or two panels — still share ONE subscription plan per lane (one Max, one Codex, one
# GLM) AND one rate-limited metered account per vendor (one OpenAI org, one Anthropic key), and nothing above
# co-governs them, so both could blast the shared resource at once. flock slot-files close that: `limit` lock files
# per key, one flock held for each call's duration. flock is advisory, tied to the fd, and the OS drops it when the
# process dies — so a crash never leaves a stale slot to reap. BOTH lane keys (the shared subprocess plans) AND
# metered vendor keys (per-provider, so N runs share one cap and don't 429-storm the account) are cross-gated. The
# slot count is that key's `limit` (per-lane / per-vendor tunable). Fail-open where fcntl is absent (non-POSIX) —
# the in-process bound still holds. SPENDGUARD_DISPATCH_XP_OFF=1 disables this whole cross-process layer.
try:
    import fcntl as _fcntl
except ImportError:                              # pragma: no cover - non-POSIX (Windows): in-process bound only
    _fcntl = None

_HELD = threading.local()        # per-thread stack of held cross-process slots (or None): acquire pushes, release pops


class _MeteredRateRowHandle:
    def __init__(self):
        self.identifier = None


class _MeteredRateAttempt:
    """One metered admission, shared by direct calls and lane recovery, including daemon workers."""

    def __init__(self, key, limits, est_tokens, deadline_at):
        self.key, self.limits, self.est_tokens, self.deadline_at = key, limits, est_tokens, deadline_at
        self.initial = _MeteredRateRowHandle()
        self.sent = False
        self.closed = False
        self.lock = threading.Lock()

    def admit_prepared_metered_request(self):
        """Claim one row at the SDK boundary; every later entry reserves its own row."""
        from . import xp_rate_window
        with self.lock:
            if self.closed:
                raise xp_rate_window.RateDeadline("metered admission closed before provider request")
            if self.sent:
                extra = _MeteredRateRowHandle()
                xp_rate_window.reserve(self.key, self.limits, self.est_tokens,
                                       deadline_s=max(0.0, self.deadline_at - time.monotonic()), reservation=extra)
            else:
                self.sent = True

    def finish_metered_rate_attempt(self):
        """Only a request that never entered the SDK request callable returns its reserved row."""
        with self.lock:
            self.closed = True
            never_sent = not self.sent
        if never_sent:
            try:
                self.return_unsent_metered_row(self.initial)
            except Exception as error:
                # A refused cleanup keeps its row charged until window expiry.
                # The caller's pre-send outcome, including an acquire failure,
                # must not be replaced by this cleanup failure.
                print(f"[spendguard] shared rate reservation return failed "
                      f"(key={self.key}, reservation_id={self.initial.identifier}; "
                      f"{type(error).__name__}: {error})", file=sys.stderr)

    def return_unsent_metered_row(self, reservation):
        """Remove only this attempt's unsent row from the cross-process rate window."""
        identifier = reservation.identifier
        if identifier is None:
            return
        from spendguard.store.money_ledger import run_ledger_write
        from .xp_rate_window import _ensure_xp_rate_schema, _XP_RATE_KEY
        from spendguard.store.configuration import config

        def remove_reserved_rate_row():
            with config.ledger_op(_XP_RATE_KEY, _ensure_xp_rate_schema) as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("DELETE FROM xp_rate WHERE k=? AND reservation_id=?", (self.key, identifier))
                connection.commit()

        run_ledger_write(remove_reserved_rate_row)
        reservation.identifier = None


def _held():
    s = getattr(_HELD, "stack", None)
    if s is None:
        s = _HELD.stack = []
    return s


def _pop_held():
    s = _held()
    return s.pop() if s else None


def _xp_off():
    """Cross-process gating disabled — no fcntl (non-POSIX), or SPENDGUARD_DISPATCH_XP_OFF=1."""
    return _fcntl is None or os.environ.get(_ENV_PREFIX + "XP_OFF") == "1"


class _XPSlot:
    """One held cross-process lane slot — an flock on one of the key's slot files. Released on the call's exit,
    or by the OS if this process dies (flock is bound to the fd, so there are no stale slots to reap)."""
    __slots__ = ("fd", "path", "admission_pool", "admission_started")

    def __init__(self, fd, path=None):
        self.fd = fd
        self.path = path
        self.admission_pool = None
        self.admission_started = None

    def release(self):
        if self.admission_pool is not None:
            try:
                _admission_record(self.admission_pool, "released", {"hold_s": time.monotonic() - self.admission_started})
            finally:
                try:
                    os.ftruncate(self.fd, 0)
                finally:
                    try:
                        _fcntl.flock(self.fd, _fcntl.LOCK_UN)
                    finally:
                        os.close(self.fd)
            return
        try:
            _fcntl.flock(self.fd, _fcntl.LOCK_UN)
        finally:
            try:
                os.close(self.fd)
            except OSError:
                pass


def _xp_dir(key):
    import hashlib
    from ... import config
    d = config.HOME / "dispatch" / hashlib.sha1(key.encode()).hexdigest()[:12]
    d.mkdir(parents=True, exist_ok=True)
    return d


def _acquire_xp(key, limit, deadline_s, adaptive=False):
    """Hold one of `limit` cross-process flock slots for `key`, within deadline_s. Returns an _XPSlot, or raises
    DispatchTimeout if every slot is held by OTHER processes for the whole deadline."""
    d = _xp_dir(key)
    t0 = time.monotonic()
    while True:
        if adaptive:
            # Serialize counting and claiming so separate processes cannot both observe the same free capacity.
            coordinator = _acquire_xp(key + ":window-admission", 1, max(0, float(deadline_s) - (time.monotonic() - t0)))
            available = None
            try:
                cap = _lane_window_current(key, min(limit, _lane_window_ceiling(key)))
                occupied = 0
                for i in range(_lane_slot_scan_limit(key, max(1, int(limit)))):
                    fd = os.open(str(d / f"slot-{i}.lock"), os.O_CREAT | os.O_RDWR, 0o644)
                    try:
                        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                    except BlockingIOError:
                        occupied += 1
                        os.close(fd)
                    except BaseException:
                        os.close(fd)
                        raise
                    else:
                        if available is None:
                            available = _XPSlot(fd, d / f"slot-{i}.lock")
                        else:
                            _fcntl.flock(fd, _fcntl.LOCK_UN)
                            os.close(fd)
                if available is not None and occupied < cap:
                    result, available = available, None
                    return result
            finally:
                try:
                    if available is not None:
                        available.release()
                finally:
                    coordinator.release()
            left = float(deadline_s) - (time.monotonic() - t0)
            if left <= 0:
                raise DispatchTimeout(f"'{key}' shared connection window full ({occupied}/{cap})")
            time.sleep(min(_lane_admission_poll_seconds(), left))
            continue
        for i in range(max(1, int(limit))):
            try:
                fd = os.open(str(d / f"slot-{i}.lock"), os.O_CREAT | os.O_RDWR, 0o644)
            except OSError as exc:
                import errno
                if exc.errno in (errno.EMFILE, errno.ENFILE):
                    raise DispatchTimeout("slot lock resource exhausted") from exc
                raise
            try:
                _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                return _XPSlot(fd, d / f"slot-{i}.lock")
            except BlockingIOError:
                os.close(fd)                     # slot held by another process — try the next
            except BaseException:
                os.close(fd)
                raise
        left = float(deadline_s) - (time.monotonic() - t0)
        if left <= 0:
            raise DispatchTimeout(f"'{key}' cross-process lane full ({int(limit)} slots held by other "
                                  f"processes) — deadline {float(deadline_s):.0f}s exhausted")
        time.sleep(min(_lane_admission_poll_seconds(), left))


class _Bucket:
    """One key's admission state: a bounded-concurrency semaphore + optional requests/minute AND tokens/minute token
    buckets. Thread-safe. Both buckets refill continuously from monotonic time — no background thread, no cron."""

    __slots__ = ("key", "limit", "rpm", "tpm", "reserve", "_sem", "_sem_batch", "_lock", "_rate_state",
                 "in_flight", "waiting", "_bounded_fifo", "_waiter_limit")

    def __init__(self, key, limit, rpm, reserve=0, tpm=0, max_waiters=None):
        self.key = key
        self.limit = max(1, int(limit))
        # REALTIME RESERVE: hold back `reserve` of this key's slots for interactive/realtime work so a batch fan can
        # never starve a realtime call of a governor slot (the admission twin of the interactive lane reserve). Capped
        # at limit-1 so batch always keeps ≥1 slot (a reserve == limit would deadlock batch forever). 0 (the default)
        # means NO reservation and the batch path is byte-identical to the realtime path — zero behaviour change.
        self.reserve = max(0, min(int(reserve or 0), self.limit - 1))
        self.rpm = max(0, int(rpm))
        self.tpm = max(0, int(tpm))
        self._sem = threading.BoundedSemaphore(self.limit)                # total concurrency — EVERY caller takes this
        # the batch SUB-limit: a batch caller must take this BEFORE _sem, so at most (limit-reserve) batch calls ever
        # hold _sem and ≥ reserve of _sem's permits stay reachable by realtime. None when reserve==0 (no gate at all).
        self._sem_batch = threading.BoundedSemaphore(self.limit - self.reserve) if self.reserve > 0 else None
        self._lock = threading.Lock()
        self._waiter_limit = max_waiters
        self._bounded_fifo = (threading.Condition(self._lock), []) if max_waiters is not None else None
        if max_waiters is not None and (max_waiters < 0 or self.reserve or self.rpm or self.tpm):
            raise ValueError("bounded FIFO admission requires a nonnegative bound and unpaced, unreserved slots")
        now = time.monotonic()
        self._rate_state = {"lock": threading.Lock(), "rpm": self.rpm, "tpm": self.tpm,
                            "tokens": float(self.rpm), "tpm_tokens": float(self.tpm), "last": now, "tpm_last": now}
        self.in_flight = 0                 # under _lock, for stats/observability
        self.waiting = 0

    def _rpm_wait_s(self):
        """Seconds to wait for one RPM token (0 if a token is available now or pacing is off). Consumes the
        token when it grants immediately; when it must wait, the caller sleeps and re-checks."""
        state = self._rate_state
        with state["lock"]:
            rpm = state["rpm"]
            if rpm <= 0:
                return 0.0
            now = time.monotonic()
            state["tokens"] = min(float(rpm), state["tokens"] + (now - state["last"]) * (rpm / 60.0))
            state["last"] = now
            if state["tokens"] >= 1.0:
                state["tokens"] -= 1.0
                return 0.0
            deficit = 1.0 - state["tokens"]
            return deficit / (rpm / 60.0)

    def _tpm_wait_s(self, tokens):
        """Seconds to wait until `tokens` (this call's estimated input+output) fit under the TPM bucket (0 if capacity
        now or pacing off). RESERVES the tokens when it grants immediately; when it must wait, it reserves nothing —
        the caller sleeps and re-checks (same soft-pacer contract as _rpm_wait_s). A single call LARGER than the whole
        per-minute budget can never fit, so it is admitted immediately (driving the bucket negative, which the next
        calls then wait off) rather than deadlocking forever on a token count it can never reach."""
        t = max(0, int(tokens or 0))
        state = self._rate_state
        with state["lock"]:
            tpm = state["tpm"]
            if tpm <= 0 or t <= 0:
                return 0.0
            now = time.monotonic()
            state["tpm_tokens"] = min(float(tpm), state["tpm_tokens"] + (now - state["tpm_last"]) * (tpm / 60.0))
            state["tpm_last"] = now
            if state["tpm_tokens"] >= t or t > tpm:    # capacity now, OR STRICTLY bigger than the whole budget (can
                state["tpm_tokens"] -= t                    # never fit even a full bucket) → admit now, never deadlock. A
                return 0.0                               # call EQUAL to the budget still paces (waits a full refill).
            deficit = t - state["tpm_tokens"]
            return deficit / (tpm / 60.0)

    def return_unsent_bucket_rate(self, est_tokens, *, rpm=True, tpm=True):
        """Give back the local RPM/TPM debit when no provider request entered its callable."""
        state = self._rate_state
        with state["lock"]:
            now = time.monotonic()
            if rpm and state["rpm"] > 0:
                state["tokens"] = min(float(state["rpm"]), state["tokens"] +
                                      (now - state["last"]) * state["rpm"] / 60.0 + 1.0)
                state["last"] = now
            if tpm and state["tpm"] > 0:
                state["tpm_tokens"] = min(float(state["tpm"]), state["tpm_tokens"] +
                                          (now - state["tpm_last"]) * state["tpm"] / 60.0 +
                                          max(0, int(est_tokens or 0)))
                state["tpm_last"] = now

    def acquire(self, deadline_s, sla_class=None, est_tokens=0, refresh_rate=None):
        """Block until a concurrency slot is free AND (if paced) an RPM token is available, within deadline_s.
        Returns seconds waited. Raises DispatchTimeout if the deadline passes first. sla_class="batch" (with a reserve
        configured) first takes the batch SUB-limit, so it can never consume a realtime-reserved slot; any other value
        (the default) is realtime and uses the full limit. Lock order is fixed (batch: _sem_batch → _sem; realtime:
        _sem only), so the two paths cannot deadlock."""
        t0 = time.monotonic()
        if self._bounded_fifo is not None:
            return self._acquire_codex_fifo(deadline_s)
        _batch = (sla_class == "batch" and self._sem_batch is not None)
        with self._lock:
            self.waiting += 1
        _got_batch = False
        try:
            if _batch:
                if not self._sem_batch.acquire(timeout=max(0.0, float(deadline_s))):
                    raise DispatchTimeout(
                        f"waited {time.monotonic() - t0:.0f}s for a '{self.key}' BATCH sub-slot "
                        f"(batch limit {self.limit - self.reserve} of {self.limit}; {self.reserve} reserved for "
                        f"realtime) — deadline {float(deadline_s):.0f}s exhausted")
                _got_batch = True
            remaining = float(deadline_s) - (time.monotonic() - t0)
            if not self._sem.acquire(timeout=max(0.0, remaining)):
                raise DispatchTimeout(
                    f"waited {time.monotonic() - t0:.0f}s for a '{self.key}' dispatch slot "
                    f"(limit {self.limit}, all in flight) — deadline {float(deadline_s):.0f}s exhausted")
        except BaseException:
            if _got_batch:                              # took the batch sub-slot but not the main slot → hand it back
                try:
                    self._sem_batch.release()
                except ValueError:
                    pass
            raise
        finally:
            with self._lock:
                self.waiting -= 1
        def refresh_waiting_rate(*, rpm_debited=False):
            try:
                if refresh_rate is not None:
                    refresh_rate()
                if time.monotonic() - t0 >= float(deadline_s):
                    raise DispatchTimeout(f"'{self.key}' rate wait exhausted its deadline")
            except BaseException:
                if rpm_debited:
                    self.return_unsent_bucket_rate(est_tokens, tpm=False)
                self._sem.release()
                if _batch:
                    self._sem_batch.release()
                raise

        # Concurrency slot held. Now pace by RPM, still inside the deadline; on timeout, hand BOTH slots back.
        while True:
            wait = self._rpm_wait_s()
            if wait <= 0:
                break
            remaining = float(deadline_s) - (time.monotonic() - t0)
            if remaining <= 0:
                self._sem.release()
                if _batch:
                    try:
                        self._sem_batch.release()
                    except ValueError:
                        pass
                raise DispatchTimeout(
                    f"'{self.key}' rate limit ({self.rpm}/min): no token within deadline "
                    f"{float(deadline_s):.0f}s")
            time.sleep(min(wait, remaining, DISPATCH_RATE_RECHECK_S))
            refresh_waiting_rate()
        # Then pace by TPM (this call's estimated input+output tokens), still inside the deadline — the axis that
        # actually 429s. Same hand-both-slots-back-on-timeout contract as the RPM loop above.
        while True:
            wait = self._tpm_wait_s(est_tokens)
            if wait <= 0:
                break
            remaining = float(deadline_s) - (time.monotonic() - t0)
            if remaining <= 0:
                self.return_unsent_bucket_rate(est_tokens, tpm=False)
                self._sem.release()
                if _batch:
                    try:
                        self._sem_batch.release()
                    except ValueError:
                        pass
                raise DispatchTimeout(
                    f"'{self.key}' token rate limit ({self.tpm}/min): {int(est_tokens)} est tokens did not fit "
                    f"within deadline {float(deadline_s):.0f}s")
            time.sleep(min(wait, remaining, DISPATCH_RATE_RECHECK_S))
            refresh_waiting_rate(rpm_debited=True)
        with self._lock:
            self.in_flight += 1
        return time.monotonic() - t0

    def _acquire_codex_fifo(self, deadline_s):
        """Bound unpaced pool waiters and prevent later arrivals overtaking queued leases."""
        started = time.monotonic()
        condition, queue = self._bounded_fifo
        with condition:
            if not queue and self._sem.acquire(blocking=False):
                self.in_flight += 1
                return time.monotonic() - started
            if len(queue) >= self._waiter_limit:
                raise DispatchTimeout(f"'{self.key}' waiter limit {self._waiter_limit} reached")
            ticket = object()
            queue.append(ticket)
            self.waiting += 1
            condition.notify_all()
            try:
                while True:
                    remaining = float(deadline_s) - (time.monotonic() - started)
                    if remaining <= 0:
                        raise DispatchTimeout(f"'{self.key}' FIFO admission deadline exhausted")
                    if queue[0] is ticket and self._sem.acquire(blocking=False):
                        self.in_flight += 1
                        return time.monotonic() - started
                    condition.wait(remaining)
            finally:
                queue.remove(ticket)
                self.waiting -= 1
                condition.notify_all()

    def release(self, sla_class=None):
        if self._bounded_fifo is not None:
            condition, _ = self._bounded_fifo
            with condition:
                if self.in_flight > 0:
                    self.in_flight -= 1
                    self._sem.release()
                condition.notify_all()
            return
        with self._lock:
            if self.in_flight > 0:
                self.in_flight -= 1
        try:
            self._sem.release()
        except ValueError:
            # BoundedSemaphore over-release: means release() was called without a matching acquire (a caller
            # bug). Swallowing keeps the governor from crashing a call path, and in_flight already stayed sane.
            pass
        if sla_class == "batch" and self._sem_batch is not None:
            try:
                self._sem_batch.release()               # free the batch sub-slot too (pair the sla_class the acquire used)
            except ValueError:
                pass


class Governor:
    """The process-wide set of per-key buckets. One instance (`_GOV`); callers use the module functions."""

    def __init__(self):
        self._buckets = {}
        self._lock = threading.Lock()
        self._global = None
        self._lane_admissions = {}
        # DYNAMIC CONNECTION WINDOW (the live-shrinkable TCP-style window for metered vendors): a per-vendor in-flight
        # CONNECTION count + a Condition, gated against the LIVE learned connection cap (_learned_conn — shrunk by
        # shrink_connection_window, grown by grow_connection_window). Separate from the fixed _Bucket semaphore so the
        # cap can shrink/grow WITHOUT rebuilding a semaphore (which would orphan over-admitted holders). No cap learned
        # ⇒ no wait (zero behaviour change for a vendor that never hit a concurrent-connection 429).
        self._conn_inflight = {}
        self._conn_cvs = {}
        self._conn_meta = threading.Lock()

    def _conn_cv(self, key):
        """The per-key Condition guarding the dynamic connection window (lazily created, once)."""
        cv = self._conn_cvs.get(key)
        if cv is None:
            with self._conn_meta:
                cv = self._conn_cvs.get(key)
                if cv is None:
                    cv = threading.Condition()
                    self._conn_cvs[key] = cv
        return cv

    def _conn_admit(self, key, vendor, deadline_s):
        """WAIT until this metered vendor's in-flight CONNECTION count is below its LIVE learned cap, then count this
        one. The cap is read live on every check, so a shrink (shrink_connection_window) throttles new admits IMMEDIATELY
        and a grow (grow_connection_window) frees one — WITHOUT rebuilding any semaphore, so an over-admitted wave
        DRAINS naturally instead of orphaning holders (the whole bug). cap<=0 (nothing learned yet) ⇒ admit up to the
        cold-start FLOOR — never unbounded — so the vendor bucket's generous ceiling is SAFE: the AIMD window grows INTO
        the limit from the floor rather than cold-starting a whole wave at the ceiling (which would 429-storm)."""
        cv = self._conn_cv(key)
        t0 = time.monotonic()
        with cv:
            while True:
                cap = _learned_conn(vendor)
                if cap <= 0:                     # nothing learned → gate the cold wave at the floor, not the full ceiling
                    cap = _vendor_floor(vendor)
                cur = self._conn_inflight.get(key, 0)
                if cur < cap:
                    self._conn_inflight[key] = cur + 1
                    return
                left = float(deadline_s) - (time.monotonic() - t0)
                if left <= 0:
                    raise DispatchTimeout(f"'{key}' connection window full ({cur}/{cap} in flight) — deadline "
                                          f"{float(deadline_s):.0f}s exhausted")
                cv.wait(timeout=min(left, 0.5))

    def _conn_release(self, key):
        """Free one connection-window slot and wake ONE waiter (a slot just opened)."""
        cv = self._conn_cv(key)
        with cv:
            self._conn_inflight[key] = max(0, self._conn_inflight.get(key, 0) - 1)
            cv.notify()

    def _conn_wake(self, vendor):
        """Wake all waiters on this vendor's connection window (e.g. after an AIMD grow raised the cap)."""
        cv = self._conn_cv("vendor:" + (vendor or "").strip().lower())
        with cv:
            cv.notify_all()

    def _global_sem(self):
        if self._global is None:
            with self._lock:
                if self._global is None:
                    self._global = threading.BoundedSemaphore(max(1, _limit("global_concurrency",
                                                                          DEFAULT_GLOBAL_CONCURRENCY)))
        return self._global

    def _lane_transition_admit(self, key, sla_class, deadline_s):
        """Count holders across bucket replacements, including the batch reservation."""
        with self._lock:
            state = self._lane_admissions.setdefault(key, [threading.Condition(), 0, 0])
        condition = state[0]
        started = time.monotonic()
        with condition:
            while True:
                left = float(deadline_s) - (time.monotonic() - started)
                if left <= 0:
                    raise DispatchTimeout(f"'{key}' lane capacity exhausted during configuration transition")
                limit = max(1, _configured_lane_capacity(key.removeprefix("lane:")))
                batch_limit = limit - self._reserve_for(key, limit)
                window = _lane_window_current(key, limit)
                if state[1] < window and (sla_class != "batch" or state[2] < batch_limit):
                    state[1] += 1
                    if sla_class == "batch":
                        state[2] += 1
                    return state
                condition.wait(min(left, _lane_admission_poll_seconds()))

    def _lane_transition_release(self, state, sla_class):
        with state[0]:
            state[1] -= 1
            if sla_class == "batch":
                state[2] -= 1
            state[0].notify_all()

    def _key_and_limit(self, vendor, model, skip_lane=False, explicit_lane=None):
        """(key, concurrency_limit, rpm, is_lane) for this call. Lane vendors collapse to one key + the lane
        budget; metered vendors key by vendor with the vendor budget. `is_lane` is the AUTHORITATIVE signal
        from _execution_accessors.resolve__lane_for (whether this vendor rides an active subscription lane) — returned as data so
        no caller has to re-derive lane-ness by parsing the key string. Config can override either limit.

        `skip_lane=True` forces the VENDOR key even for a vendor that rides a lane: the caller is deliberately
        taking the METERED path (a lane→metered shed after the lane's own bucket saturated), so it must be gated
        on the metered vendor cap — never re-queued behind the very lane bucket it just timed out of."""
        vendor = (vendor or "").strip().lower()
        lane = explicit_lane
        if lane is None and not skip_lane:
            try:
                got = _execution_accessors.resolve__lane_for(vendor, include_cooling=True)
                lane = got[0] if got else None
            except Exception:
                lane = None
        if lane:
            key = f"lane:{lane}"
            # PER-LANE override → the global lane cap → the default: dispatch.lane_concurrency_<lane> (e.g.
            # lane_concurrency_codex=10) lets a lane that parallelises well run near its own plan ceiling, while a
            # process-bound lane (a cold CLI) can be set lower — one cap no longer forces every plan to the minimum.
            limit = _limit(f"lane_concurrency_{lane}", _limit("lane_concurrency", DEFAULT_LANE_CONCURRENCY))
            if lane == "codex":
                limit = effective_codex_concurrency()
            elif lane == "grok":
                limit = effective_grok_concurrency()
        else:
            key = f"vendor:{vendor}"
            # The per-vendor CEILING (vendor_concurrency_<vendor> → vendor_concurrency → default) — the UPPER bound both the
            # in-process bucket and the cross-process flock cap admit to; the AIMD connection window (below) governs the
            # LIVE cap between the floor and this ceiling. Per-vendor tunable to each provider's real limit — never one
            # hardcoded number for every vendor. This ceiling is also enforced ACROSS processes (acquire()).
            limit = _vendor_ceiling(vendor)
            # NOTE: the learned CONNECTION cap is NOT folded into this (fixed) semaphore limit — it is enforced LIVE by
            # the dynamic connection window in acquire() (_conn_admit), so it can shrink/grow without a semaphore rebuild.
        rpm = _limit(f"rpm_{vendor}", DEFAULT_RPM)     # per-vendor RPM, e.g. SPENDGUARD_DISPATCH_RPM_MOONSHOT=60
        if not rpm and not lane:                       # no explicit rpm on a METERED vendor → use the SELF-LEARNED limit
            rpm = int((_LEARNED.for_vendor(vendor) or {}).get("rpm") or 0)   # from a 429 header (learn_rate_limit); 0 until learned
        if not rpm and not lane:                       # STILL unknown → the PROACTIVE catalog cold-cap floor, so a cold
            rpm = _catalog_rate(vendor, model)[0]      # metered vendor is paced from call #1 (never admits unlimited → storm)
        return key, limit, rpm, bool(lane)

    def _reserve_for(self, key, limit):
        """Realtime-reserved slots for this key: dispatch.realtime_reserve_<lane|vendor> → dispatch.realtime_reserve
        → 0 (off). Capped to the _Bucket invariant (≤ limit-1) HERE too, so the re-key comparison below matches the
        value __init__ actually stores and never re-creates the bucket on every call."""
        short = key.split(":", 1)[-1]
        raw = _limit(f"realtime_reserve_{short}", _limit("realtime_reserve", 0))
        return max(0, min(int(raw or 0), max(1, int(limit)) - 1))

    def _bucket(self, vendor, model, skip_lane=False, explicit_lane=None, resolved=None):
        with self._lock:
            # Resolve at the serialized update, not before a lane waiter slept: an old
            # snapshot must never restore a superseded rate to shared token state.
            current = self._key_and_limit(vendor, model, skip_lane=skip_lane, explicit_lane=explicit_lane)
            if resolved is not None and current[0] != resolved[0]:
                raise DispatchTimeout("dispatch routing changed during admission; retry with the current route")
            key, limit, rpm, _is_lane = current
            reserve = self._reserve_for(key, limit)
            # TPM applies only to metered vendors; lane keys share no TPM budget.
            _vk = key.split(":", 1)[-1]
            tpm = 0 if _is_lane else (_limit(f"tpm_{_vk}", DEFAULT_TPM)
                                      or int((_LEARNED.for_vendor(_vk) or {}).get("tpm") or 0))
            if not tpm and not _is_lane:
                tpm = _catalog_rate(_vk, model)[1]
            b = self._buckets.get(key)
            # Re-key if the configured limit/rpm/tpm/reserve changed since the bucket was made (config edited at
            # runtime): a stale semaphore size or bucket rate would silently ignore the new limit, the exact
            # "measurement looked up under the wrong key" failure this project keeps hitting.
            if (b is None or b.limit != max(1, int(limit)) or b.rpm != max(0, int(rpm))
                    or b.reserve != reserve or b.tpm != max(0, int(tpm))):
                previous = b
                b = _Bucket(key, limit, rpm, reserve, tpm)
                if previous is not None:
                    state = previous._rate_state
                    with state["lock"]:
                        now = time.monotonic()
                        for axis, tokens_key, time_key in (("rpm", "tokens", "last"),
                                                          ("tpm", "tpm_tokens", "tpm_last")):
                            old_rate = state[axis]
                            new_rate = getattr(b, axis)
                            if old_rate > 0:
                                state[tokens_key] = min(float(old_rate), state[tokens_key] +
                                                        (now - state[time_key]) * old_rate / 60.0)
                            elif new_rate > 0:
                                state[tokens_key] = float(new_rate)
                            state[axis] = new_rate
                            state[time_key] = now
                        b._rate_state = state
                self._buckets[key] = b
            return b

    def acquire(self, vendor, model, deadline_s, skip_lane=False, sla_class=None, est_tokens=0, explicit_lane=None):
        """Admit one call. Returns seconds waited (0 when uncontended). Raises DispatchTimeout on deadline.
        Order: per-key in-process slot → cross-process slot (lane keys AND metered vendor keys — a per-provider cap
        shared across processes) → metered connection window → GLOBAL slot LAST. The global machine-wide slot is taken
        AFTER the per-vendor gates, so a call that blocks WAITING on its own vendor never holds a global slot — a
        saturated vendor can no longer head-of-line calls to other, healthy vendors out of the global ceiling (it still
        bounds total in-flight: a call that cleared its vendor gates waits for a global slot holding only its own
        vendor's resources). release() unwinds each; the held cross-process slot rides a per-thread stack that
        release() pops (acquire and release run on the same fan_out worker thread).
        `skip_lane=True` gates on the metered VENDOR key even for a lane vendor (a lane→metered shed); the paired
        release() MUST pass the same skip_lane so it frees the same bucket. `sla_class="batch"` gates on the batch
        SUB-limit of the per-key bucket (when a realtime reserve is configured for that key), so a batch fan can't
        starve realtime of a slot; the paired release() MUST pass the same sla_class. The reserve is IN-PROCESS
        (per-key bucket) only — the global ceiling and the cross-process cap are coarse backstops, not reserved."""
        if _off() or not deadline_s or float(deadline_s) <= 0:
            _held().append(None)                     # keep the acquire/release stack balanced even as a no-op
            return 0.0
        t0 = time.monotonic()
        # REACTIVE COOL: a recent 429 on this vendor (its Retry-After, via learn_rate_limit) holds new admissions off
        # until it clears — bounded by the caller's deadline (a cool longer than the deadline is an honest DispatchTimeout,
        # 'could not run in time', not a silent 429 retry). Held BEFORE any slot, so a cooling vendor's calls wait idle,
        # not holding the global/bucket slots. No _held append yet, so nothing to unwind on this raise.
        _cl = _cooldown_left(vendor)
        if _cl > 0:
            if _cl >= float(deadline_s):
                raise DispatchTimeout(f"'{vendor}' cooling {_cl:.0f}s after a 429 (Retry-After) — deadline "
                                      f"{float(deadline_s):.0f}s exhausted")
            time.sleep(_cl)
        key, got_bucket, xp, conn_admitted, g, g_acquired = None, False, None, False, None, False
        rate_attempt = None
        lane_state = None
        try:
            resolved = self._key_and_limit(vendor, model, skip_lane=skip_lane, explicit_lane=explicit_lane)
            key, limit, _rpm, _is_lane = resolved
            if _is_lane:
                lane_state = self._lane_transition_admit(key, sla_class, float(deadline_s) - (time.monotonic() - t0))
            _b = self._bucket(vendor, model, skip_lane=skip_lane, explicit_lane=explicit_lane, resolved=resolved)
            limit = _b.limit
            _b.acquire(float(deadline_s) - (time.monotonic() - t0), sla_class=sla_class, est_tokens=est_tokens,
                       refresh_rate=lambda: self._bucket(vendor, model, skip_lane=skip_lane,
                                                         explicit_lane=explicit_lane, resolved=resolved))
            got_bucket = True
            if not _is_lane:                         # CROSS-PROCESS RATE (metered vendors): the in-process bucket paces
                # rpm/tpm PER PROCESS and STARTS FULL (burst allowance) — so K processes each admit a burst to one
                # vendor and aggregate K× over the wall (the measured 429 storm; Prompt 9 panel's #1). This shared
                # sqlite sliding window has NO burst allowance beyond an explicit per-second sub-cap, so aggregate
                # egress across ALL processes stays under the vendor's real rpm/tpm. Checked BEFORE the scarce flock
                # slot so a rate-wait does not hold cross-process concurrency. Lanes are excluded (their ceiling is a
                # subscription plan, governed by the flock slots below). Refuses on an infrastructure failure.
                from . import xp_rate_window as _xpr
                try:
                    rate_attempt = _MeteredRateAttempt(
                        key, _xpr.limits_for(rpm=_b.rpm, tpm=_b.tpm), est_tokens, t0 + float(deadline_s))
                    _xpr.reserve(key, rate_attempt.limits, est_tokens=est_tokens,
                                 deadline_s=float(deadline_s) - (time.monotonic() - t0),
                                 reservation=rate_attempt.initial)
                except _xpr.RateDeadline as _e:
                    raise DispatchTimeout(str(_e))   # aggregate vendor rate saturated within the deadline (not a 429)
            if not _xp_off():                        # co-govern ACROSS processes: a lane's shared subscription plan AND
                # a metered vendor's per-provider cap. Previously lane-only — so N concurrent runs each ran up to
                # vendor_concurrency to ONE metered provider (8 in-process × N procs) and 429-STORMED it. Now they share
                # ONE cross-process cap (`limit` slots, per-vendor tunable) and self-throttle instead. _acquire_xp is
                # key-generic (lane:/vendor: alike). SPENDGUARD_DISPATCH_XP_OFF=1 disables this whole cross-process layer.
                remaining = float(deadline_s) - (time.monotonic() - t0)
                xp = (_acquire_xp(key, limit, remaining, adaptive=True) if _is_lane else
                      _acquire_xp(key, limit, remaining))
            if not _is_lane:                         # DYNAMIC CONNECTION WINDOW (metered only; lanes don't hit a
                # concurrent-CONNECTION 429): WAIT until in-flight connections are under the LIVE learned cap, so a
                # ratchet throttles HERE with no semaphore rebuild (no orphaned holders). On timeout it raises and the
                # except below unwinds the bucket/xp/conn already taken; _conn_admit counts ONLY on success, so a
                # timeout here leaves conn_admitted False and nothing to un-count.
                self._conn_admit(key, vendor, float(deadline_s) - (time.monotonic() - t0))
                conn_admitted = True
            # GLOBAL slot LAST — a machine-wide backstop taken only once this call has cleared its own vendor's gates,
            # so a call blocked above (saturated vendor) never holds a global slot and never head-of-lines another
            # vendor. The ceiling still bounds total in-flight: a call that cleared its gates waits HERE for a slot.
            g = self._global_sem()
            if not g.acquire(timeout=max(0.0, float(deadline_s) - (time.monotonic() - t0))):
                raise DispatchTimeout(f"machine-wide dispatch ceiling ({_limit('global_concurrency', DEFAULT_GLOBAL_CONCURRENCY)}) "
                                      f"full — deadline {float(deadline_s):.0f}s exhausted")
            g_acquired = True
            if _is_lane and time.monotonic() - t0 >= float(deadline_s):
                raise DispatchTimeout(f"'{key}' admission deadline exhausted")
        except BaseException:                        # unwind anything already taken, in reverse, then re-raise
            try:
                try:
                    if rate_attempt is not None:
                        rate_attempt.finish_metered_rate_attempt()
                finally:
                    if got_bucket:
                        _b.return_unsent_bucket_rate(est_tokens)
            finally:
                if g_acquired:
                    g.release()
                if conn_admitted:
                    self._conn_release(key)
                if xp is not None:
                    xp.release()
                if got_bucket:
                    _b.release(sla_class=sla_class)
                if lane_state is not None:
                    self._lane_transition_release(lane_state, sla_class)
            raise
        arguments = (vendor, model, skip_lane, sla_class, est_tokens, explicit_lane)
        rate_context_token = _execution_accessors.metered_rate_attempt_context.set(
            getattr(rate_attempt, "admit_prepared_metered_request", lambda: None))
        _held().append((xp, _b, key, conn_admitted, g, sla_class, lane_state,
                        rate_attempt, rate_context_token, arguments))
        return time.monotonic() - t0

    def release(self, vendor, model, skip_lane=False, sla_class=None, explicit_lane=None):
        held = _pop_held()
        if held is None:                             # disabled admission, or no matching acquire
            return
        xp, bucket, key, conn_admitted, global_sem, acquired_sla_class, lane_state, rate_attempt, rate_context_token, _arguments = held
        _execution_accessors.metered_rate_attempt_context.reset(rate_context_token)
        try:
            if rate_attempt is not None:
                try:
                    rate_attempt.finish_metered_rate_attempt()
                finally:
                    if not rate_attempt.sent:
                        bucket.return_unsent_bucket_rate(rate_attempt.est_tokens)
        except Exception as error:
            print(f"[spendguard] shared rate reservation return failed "
                  f"(key={rate_attempt.key if rate_attempt else key}, "
                  f"reservation_id={rate_attempt.initial.identifier if rate_attempt else None}; "
                  f"{type(error).__name__}: {error})", file=sys.stderr)
        if xp is not None:
            try:
                xp.release()
            except Exception:
                pass
        if conn_admitted:
            self._conn_release(key)
        try:
            bucket.release(sla_class=acquired_sla_class)
        finally:
            try:
                global_sem.release()
            except ValueError:
                pass
            if lane_state is not None:
                self._lane_transition_release(lane_state, acquired_sla_class)

_GOV = Governor()


def acquire(vendor, model, deadline_s, skip_lane=False, sla_class=None, est_tokens=0):
    """Admit one dispatch to (vendor, model), blocking up to deadline_s. Returns seconds waited. Raises
    DispatchTimeout if no slot frees in time. Pair with release() in a finally. `skip_lane=True` gates on the
    metered VENDOR cap even for a lane vendor (the lane→metered shed); release() must be given the same flag.
    `sla_class="batch"` admits against the batch SUB-limit so a batch fan can't take a realtime-reserved slot (only
    when dispatch.realtime_reserve[_<key>] is set for that key; off by default); release() must pass the same value.
    `est_tokens` (this call's estimated input+output) paces against the per-vendor TPM ceiling — 0 (the default) or an
    unconfigured tpm means no token pacing, so every existing caller is unchanged."""
    return _GOV.acquire(vendor, model, deadline_s, skip_lane=skip_lane, sla_class=sla_class, est_tokens=est_tokens)


def acquire_or_none(vendor, model, deadline_s, skip_lane=False, sla_class=None, est_tokens=0):
    """acquire(), except a queue-slot TIMEOUT returns None instead of raising DispatchTimeout — everything else about
    it (full deadline, same key, the paired release()) is identical. This is the admission primitive a BULK FAN-OUT
    needs: with hundreds of tasks sharing one lane's slots, a saturated slot on ONE task must become THAT task's
    per-task MISS (contained, then batched/queued/retried), and MUST NOT raise out of its worker to abort the batch
    or crash the caller — the measured failure was a saturated kimi-code lane raising DispatchTimeout out of a
    532-task review fan and killing the whole honestreview process. Only the deadline TIMEOUT is converted; a genuine
    SPEND REFUSAL is a different type and is not caught here (acquire does not raise one anyway). Callers pair it with
    release() in a finally exactly as acquire(); None means 'no slot — do not release, this task did not run'."""
    try:
        return acquire(vendor, model, deadline_s, skip_lane=skip_lane, sla_class=sla_class, est_tokens=est_tokens)
    except DispatchTimeout:
        return None


def release(vendor, model, skip_lane=False, sla_class=None):
    """Return the dispatch slot acquired for (vendor, model). Safe to call once per successful acquire. Pass the
    SAME skip_lane AND sla_class the paired acquire() used, so the freed bucket/sub-slot is the one that was taken."""
    _GOV.release(vendor, model, skip_lane=skip_lane, sla_class=sla_class)


def release_admissions_after(depth):
    """Release only admissions opened after a caller's thread-stack snapshot."""
    while len(_held()) > depth:
        _GOV.release("", "")


def acquire_explicit_lane(lane, deadline_s):
    """Admit a direct executor to its named lane even when routing is disabled."""
    if not lane or not deadline_s or float(deadline_s) <= 0:
        raise DispatchTimeout("explicit lane admission has no remaining deadline")
    return _GOV.acquire("", "", deadline_s, explicit_lane=lane)


def release_explicit_lane(lane):
    """Release the named lane admitted by acquire_explicit_lane on this thread."""
    _GOV.release("", "", explicit_lane=lane)


def holding_explicit_lane(lane):
    """Whether the current admission owns this lane's slot on this thread."""
    stack = _held()
    return bool(stack and stack[-1] is not None and stack[-1][2] == f"lane:{lane}")


def dispatch_disabled():
    """Whether the operator explicitly disabled dispatch admission."""
    return _off()


def suspend_current_admission():
    """Release this thread's admission while preserving the enclosing release pairing."""
    stack = _held()
    if not stack:
        raise RuntimeError("no current dispatch admission")
    held = stack[-1]
    if held is None:
        return None
    arguments = held[-1]
    _GOV.release(arguments[0], arguments[1])
    stack.append(None)
    return arguments


def reacquire_suspended_admission(token, deadline_s):
    """Reacquire a suspended admission, leaving its placeholder on timeout."""
    stack = _held()
    if not stack or stack[-1] is not None:
        raise RuntimeError("no suspended dispatch admission")
    if token is None:
        return True
    if not deadline_s or float(deadline_s) <= 0:
        return False
    stack.pop()
    vendor, model, skip_lane, sla_class, est_tokens, explicit_lane = token
    try:
        _GOV.acquire(vendor, model, deadline_s, skip_lane=skip_lane, sla_class=sla_class,
                     est_tokens=est_tokens, explicit_lane=explicit_lane)
    except DispatchTimeout:
        stack.append(None)
        return False
    except BaseException:
        stack.append(None)
        raise
    return True


def reserve_caller_admission_for_fallback():
    """Detach the caller's stack marker while retaining its physical governor permit."""
    stack = _held()
    if not stack or stack[-1] is None:
        raise RuntimeError("no caller admission to reserve for fallback")
    return stack.pop()


def restore_reserved_caller_admission(token):
    """Return the still-held permit to the caller's stack without competing to reacquire it."""
    if token is None:
        raise RuntimeError("no reserved caller admission to restore")
    _held().append(token)


from . import token_operations_accessors as _dispatch_accessors
_dispatch_accessors.set_acquire_explicit_lane_resolver(acquire_explicit_lane)
_dispatch_accessors.set_release_explicit_lane_resolver(release_explicit_lane)
_dispatch_accessors.set_holding_explicit_lane_resolver(holding_explicit_lane)


def holding():
    """True when THIS thread is already inside an acquire()d dispatch slot (governed / bulk_delegate already admitted
    this logical call). The universal-admission path in _execution_accessors.resolve_call reads it so a call that is ALREADY governed by an
    outer acquire never takes a SECOND slot — one admission per logical call, exactly as _route_guard is one record per
    logical call. Every acquire() (even the OFF/no-deadline no-op) pushes the per-thread stack, so this is authoritative
    for 'am I under the governor right now' without re-deriving it from vendor/model."""
    return bool(_held())


# ── GOVERNED ADMISSION WITH SHED-TO-METERED — the ONE owner of that policy ────────────────────────────────────────
# So vendor_call.call and _execution_accessors.resolve_call(governed=True) SHARE it and can never drift (the exact 'one brain, two
# entries' the capability map is about). A lane vendor SPLITS its deadline (LANE_QUEUE_SHARE): the lane may queue for
# up to this share, and the rest is RESERVED so a saturated-lane shed to the metered twin can still complete.
LANE_QUEUE_SHARE = 0.5


class _Admission:
    """The outcome of admit(): `.ok` (proceed) · `.shed` (run the call metered_only — a saturated $0 lane shed to
    its metered twin) · `.held` (a governor slot is held; release() frees it) · `.error` (the refusal reason when
    not .ok). .release() is idempotent and a no-op when nothing is held (governor OFF / unavailable)."""
    __slots__ = ("ok", "shed", "held", "error", "refusal_kind", "_vendor", "_model", "_skip_lane", "_released")

    def __init__(self, ok, shed, held, vendor, model, skip_lane, error=None, refusal_kind=None):
        self.ok, self.shed, self.held, self.error = ok, shed, held, error
        self.refusal_kind = None if ok else (refusal_kind or _execution_accessors.DEADLINE_EXCEEDED)
        self._vendor, self._model, self._skip_lane, self._released = vendor, model, skip_lane, False

    def release(self):
        if self.held and not self._released:
            self._released = True
            try:
                release(self._vendor, self._model, skip_lane=self._skip_lane)
            except Exception:
                pass


def admit(vendor, model, deadline_s, no_metered_fallback=False, est_tokens=0, shed=True, skip_lane=False):
    """Governed admission for (vendor, model) with the SHED-TO-METERED policy. For a $0 LANE vendor the deadline is
    SPLIT (LANE_QUEUE_SHARE) so a saturated lane's queue wait can't starve the shed; on a lane queue-timeout it
    re-acquires under the metered VENDOR key and returns .shed=True (the caller runs metered_only) — lane-first,
    never a hard fail. A saturated METERED vendor (no cheaper twin) or no_metered_fallback → .ok=False (the caller
    returns a DEADLINE result). An unavailable governor refuses with its infrastructure reason. The explicit
    governor OFF switch still bypasses dispatch. Returns an _Admission (.ok/.shed/.held/.release()).

    `shed=False` DISABLES the lane→metered shed: a saturated $0 lane just queues out (.ok=False) rather than moving the
    call onto the paid API. It is for a MANAGED SERIAL call (universal admission), where silently paying to escape a
    busy lane would be surprise spend on a plain _execution_accessors.resolve_call — a fan WANTS the shed (throughput), a lone call does
    not. With shed=False the lane vendor also gets the FULL deadline (no reserve is held back for a shed that can't
    happen). `skip_lane=True` gates on the metered VENDOR bucket even for a vendor that rides a lane — for a
    metered_only call, which hits the paid API and so must be paced by that vendor's RPM/TPM, not the $0 lane's
    (TPM-less) concurrency bucket."""
    if not deadline_s or float(deadline_s) <= 0:
        return _Admission(True, False, False, vendor, model, False)
    try:
        rode_lane = (not skip_lane) and bool(_execution_accessors.resolve__lane_for(vendor, include_cooling=True))   # skip_lane=True (a metered_only call) →
    except Exception:                                                      # gate on the metered VENDOR bucket (with
        rode_lane = False                                                  # its RPM/TPM), never the $0 lane bucket
    t0 = time.monotonic()
    lane_deadline = (float(deadline_s) * LANE_QUEUE_SHARE) if (rode_lane and shed) else float(deadline_s)
    try:
        try:
            acquire(vendor, model, lane_deadline, skip_lane=skip_lane, est_tokens=est_tokens)
            return _Admission(True, False, True, vendor, model, skip_lane=skip_lane)
        except DispatchTimeout as dt:
            left = float(deadline_s) - (time.monotonic() - t0)
            if shed and rode_lane and not no_metered_fallback and left > 0:
                try:
                    acquire(vendor, model, left, skip_lane=True, est_tokens=est_tokens)   # gate on the metered vendor cap, not the saturated lane
                    return _Admission(True, True, True, vendor, model, skip_lane=True)
                except DispatchTimeout as dt2:
                    return _Admission(False, False, False, vendor, model, False, error=str(dt2),
                                      refusal_kind=_execution_accessors.DEADLINE_EXCEEDED)
            return _Admission(False, False, False, vendor, model, False, error=str(dt),
                              refusal_kind=_execution_accessors.DEADLINE_EXCEEDED)
    except Exception as _ge:
        # An unavailable governor cannot prove admission. Reuse the normal refusal result and retain the
        # complete infrastructure reason; a warning followed by ok=True would silently remove governance.
        return _Admission(False, False, False, vendor, model, False,
                          error=f"dispatch.admit: governor unavailable for {vendor}/{model} "
                                f"({type(_ge).__name__}: {_ge})",
                          refusal_kind=_execution_accessors.GOVERNOR_UNAVAILABLE)


def is_saturated(vendor=None, model=None):
    """TRUE when the governor is under backpressure RIGHT NOW — some admission bucket has callers WAITING for a slot,
    or a bucket is at its in-flight concurrency limit. This is the signal a fan planner reads to decide 'realtime is
    saturated → divert the deferrable remainder to batch' (the storm->batch trigger, observed not guessed). With
    (vendor[, model]) it checks just that key's bucket; with neither, any bucket. $0, read-only, never raises."""
    try:
        with _GOV._lock:
            buckets = list(_GOV._buckets.items())
    except Exception:
        return False
    if vendor:
        try:
            key = _GOV._key_and_limit(vendor, model)[0]
        except Exception:
            key = None
        buckets = [(k, b) for k, b in buckets if key and k == key]
    for _k, b in buckets:
        waiting = getattr(b, "waiting", 0) or 0
        in_flight = getattr(b, "in_flight", 0) or 0
        limit = getattr(b, "limit", 0) or 0
        if waiting > 0 or (limit and in_flight >= limit):
            return True
    return False


def queue_state():
    """Current per-key admission state — {key: {limit, rpm, in_flight, waiting}}. Named uniquely (not `stats`)
    so it never collides with semcache.stats, an unrelated job (NAME_REGISTRY). What a receipt/doctor shows to
    answer 'is anything queued right now'."""
    with _GOV._lock:
        return {k: {"limit": b.limit, "rpm": b.rpm, "tpm": b.tpm, "in_flight": b.in_flight, "waiting": b.waiting}
                for k, b in _GOV._buckets.items()}


def admission_state():
    """The ONE $0 snapshot of the whole ADMISSION + QUEUE + reasoning-cut picture, so the three surfaces render the
    SAME data and can never drift: the CLI (`spendguard dispatch`) and the MCP tool (spendguard_dispatch_state) both
    call this. Assembles the live governor (per-key concurrency/rpm/tpm/in-flight/waiting), the SELF-CALIBRATED
    per-vendor limits (learned from 429 + success headers), the durable QUEUE depth (pending/leased/done/failed +
    PARKED backpressure), and the deadline-cancel counts (the invisible reasoning-cut waste). Each subsystem is pulled
    behind its own try so one being unavailable degrades to a named note, never breaks the snapshot."""
    out = {"manage_all": _managed_all_on(), "governor": queue_state(), "learned_limits": learned_limits()}
    try:
        out["admission"] = _admission_snapshot()
    except Exception as e:
        import spendguard.manage.admission.admission_accessors as _g
        if _g.resolve_is_deliberate_stop(e):
            raise
        out["admission"] = {"error": f"admission bookkeeping error: {type(e).__name__}: {e}"}
    try:
        from . import token_operations_accessors
        out["queue"] = token_operations_accessors.resolve_queue_depth()
    except Exception as e:
        out["queue"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:80])}
    try:
        import spendguard.manage.admission.admission_accessors as bulkgate
        out["deadline_cancels"] = bulkgate.resolve_deadline_cancels()
        out["unhonored_efforts"] = bulkgate.resolve_unhonored_efforts()   # guardrail A: explicit effort pins NOT honored
        out["runaways"] = bulkgate.resolve_runaways()                     # guardrail E: out_tok >> the measured p99 norm
    except Exception as e:
        import spendguard.manage.admission.admission_accessors as _g
        if _g.resolve_is_deliberate_stop(e):
            raise                                                 # never downgrade a deliberate stop to an error note
        out["deadline_cancels"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:80])}
        out["unhonored_efforts"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:80])}
        out["runaways"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:80])}
    try:
        import spendguard.manage.admission.admission_accessors as _g
        out["intent_cap_refusals"] = _g.resolve_intent_cap_refusals()     # guardrail D at the door: per-intent running-cap refusals
        out["ungated_fans"] = _g.resolve_ungated_fans()                   # raw same-intent fans NOT via bulk_delegate
    except Exception as e:
        import spendguard.manage.admission.admission_accessors as _g
        if _g.resolve_is_deliberate_stop(e):
            raise                                                 # never downgrade a deliberate stop to an error note
        out["intent_cap_refusals"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:80])}
        out["ungated_fans"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:80])}
    return out


def _managed_all_on():
    """Whether UNIVERSAL admission is armed (advisor/dispatch.manage_all + not the master OFF) — shown in the snapshot
    so a reader knows if plain calls are being paced at all. Mirrors adapters._manage_all_enabled without importing it
    (avoids a cycle): env SPENDGUARD_DISPATCH_MANAGE_ALL → config dispatch.manage_all → default True, and OFF wins."""
    if _off():
        return False
    v = os.environ.get(_ENV_PREFIX + "MANAGE_ALL")
    if v is not None:
        return v.strip().lower() in ("1", "true", "yes", "on")
    try:
        from ... import config
        return bool(config._cfg_get("dispatch", "manage_all", True))
    except Exception:
        return True


def _configured_lane_capacity(lane, *, strict=False):
    """Configured execution capacity shared by free-slot and ceiling reads."""
    if lane == "codex":
        return effective_codex_concurrency(strict=strict)
    if lane == "grok":
        return effective_grok_concurrency(strict=strict)
    return _limit(f"lane_concurrency_{lane}", _limit(
        "lane_concurrency", DEFAULT_LANE_CONCURRENCY, strict=strict), strict=strict)


def lane_free(lane):
    """Free concurrency slots on a subscription LANE right now = limit − in_flight − waiting. The signal a fan uses
    for LEAST-LOADED dispatch: pick the arm with the MOST free slots so no lane idles while a slow one bottlenecks,
    and a momentarily-slow lane stops attracting new work within the run. A pure READ — never creates a bucket; a
    lane with no bucket yet is FULLY free (its whole cap), so the first tasks fill every empty lane first, which is
    exactly what seeds the cross-vendor SPREAD before the fast lanes start pulling the overflow."""
    key = f"lane:{lane}"
    limit = _configured_lane_capacity(lane)
    with _GOV._lock:
        b = _GOV._buckets.get(key)
        if b is None:
            return max(1, int(limit))
        return max(0, b.limit - b.in_flight - b.waiting)


# ── ADMISSION CONTROL (the non-blocking axis acquire() lacks) ────────────────────────────────────────────────────
# acquire() BLOCKS up to a deadline, so a saturated machine leaves callers spawned-and-WAITING — hundreds of hook
# processes each holding RAM while queued. try_admit() is the missing primitive: a caller checks for a slot and, if
# none is free, SHEDS immediately (never spawns / never waits). Machine-wide (flock), so one shared ceiling bounds
# the whole hook fleet (honestreview / ccwatch / 7thsense) across every process, not per-system.
DEFAULT_ADMIT = 6              # capacity-derived admission floor; explicit operator caps still win
# Bootstrap from 1,146 honestreview completed review durations on 2026-12-03: p50=.568 s.
# This proxy excludes slot overhead and censored reviews; replace it with measured broker holds as they accrue.
ADMISSION_BOOTSTRAP_WAIT_S = 0.568
ADMISSION_MAX_WAIT_S = 15.0
ADMISSION_WINDOW_S = 86400.0
ADMISSION_BUCKET_WIDTH_S = 60
ADMISSION_BUCKET_RETENTION_S = ADMISSION_WINDOW_S + ADMISSION_BUCKET_WIDTH_S
ADMISSION_RECENT_SHEDS_LIMIT = 20
ADMISSION_RECORD_MAX_BYTES = select.PIPE_BUF
_ADMISSION_WRITE_FAILURES = {}
_ADMISSION_WAIT_MEDIANS = {}
ADMISSION_POLL_S = 0.1
ADMISSION_CALLER_TAG_ENV = "SPENDGUARD_ADMISSION_CALLER"


class AdmissionBookkeepingError(RuntimeError):
    """Admission could not be measured; callers must not mistake this for a shed or admission."""


def _admission_event_directory():
    from ... import config
    return config.HOME / "dispatch" / "admission_events"


def _admission_fallback_error(pool, exc, event=None):
    """Keep failure visible without changing admission or relying on another disk write."""
    _ADMISSION_WRITE_FAILURES[pool] = _ADMISSION_WRITE_FAILURES.get(pool, 0) + 1
    print(f"admission bookkeeping error: {type(exc).__name__}: {exc}", file=sys.stderr)


def _admission_record(pool, event, payload):
    """Append exactly one compact, bounded record; telemetry never controls admission."""
    try:
        # This admission event instant is read by other processes.
        now = time.time()
        directory = _admission_event_directory() / pool.encode().hex()
        directory.mkdir(parents=True, exist_ok=True)
        bucket = int(now // ADMISSION_BUCKET_WIDTH_S) * ADMISSION_BUCKET_WIDTH_S
        data = {key: payload.get(key) for key in ("requested_limit", "effective_limit", "derived_capacity",
                "caller_limited", "wait_s", "hold_s") if key in payload}
        data["pid"] = os.getpid()
        record = (json.dumps([now, pool, event, data], separators=(",", ":")) + "\n").encode()
        if len(record) >= ADMISSION_RECORD_MAX_BYTES:
            raise ValueError("admission event exceeds atomic record size")
        fd = os.open(directory / f"{bucket}.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            if os.write(fd, record) != len(record):
                raise OSError("short admission telemetry write")
        finally:
            os.close(fd)
    except (OSError, ValueError, TypeError) as exc:
        _admission_fallback_error(pool, exc, event)


def _admission_events():
    """Read every retained event in the window and delete only fully expired buckets."""
    root = _admission_event_directory()
    # This window cutoff is compared with other processes' event instants.
    now = time.time()
    cutoff = now - ADMISSION_WINDOW_S
    events = []
    try:
        if not root.exists():
            return events
        if not os.access(root, os.R_OK | os.W_OK | os.X_OK):
            raise OSError(f"admission telemetry directory is unreadable or unwritable: {root}")
        for directory in root.iterdir():
            if not directory.is_dir():
                raise OSError(f"invalid admission telemetry directory: {directory}")
            for path in directory.glob("*.log"):
                bucket = int(path.stem)
                if bucket + ADMISSION_BUCKET_WIDTH_S <= now - ADMISSION_BUCKET_RETENTION_S:
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        pass
                    continue
                try:
                    with path.open() as stream:
                        for line in stream:
                            row = json.loads(line)
                            if row[0] >= cutoff:
                                events.append(tuple(row))
                except FileNotFoundError:
                    continue
        return sorted(events, key=lambda row: row[0])
    except (OSError, ValueError, TypeError, IndexError) as exc:
        raise AdmissionBookkeepingError(f"admission telemetry read error: {type(exc).__name__}: {exc}") from exc


def _admission_percentile(values, quantile):
    if not values:
        return None
    values = sorted(values)
    return values[round((len(values) - 1) * quantile)]


def _admission_holders(pool):
    """Read metadata only from occupied slot flocks; stale unlocked files are ignored."""
    holders = []
    for path in _xp_dir(f"admit:{pool}").glob("slot-*.lock"):
        fd = os.open(path, os.O_RDWR)
        try:
            try:
                _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            except BlockingIOError:
                os.lseek(fd, 0, os.SEEK_SET)
                with os.fdopen(os.dup(fd), "r") as stream:
                    try:
                        holder = json.load(stream)
                        os.kill(holder["pid"], 0)
                        # This measures the age of a slot stamped by another process.
                        holder["age_s"] = max(0.0, time.time() - holder["started_at"])
                    except (ValueError, UnicodeError, KeyError, OSError):
                        holder = {"pid": None, "age_s": None, "error": "holder metadata unavailable"}
                holders.append(holder)
            else:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
        finally:
            os.close(fd)
    return holders


def _admission_snapshot():
    try:
        events = _admission_events()
    except AdmissionBookkeepingError as exc:
        return {pool: {"bookkeeping_errors": count, "error": str(exc)}
                for pool, count in _ADMISSION_WRITE_FAILURES.items()} or {"telemetry": {"error": str(exc)}}
    counts = {}
    for _, pool, event, _ in events:
        counts[pool, event] = counts.get((pool, event), 0) + 1
    pools = {pool for _, pool, _, _ in events} | set(_ADMISSION_WRITE_FAILURES)
    result = {}
    for pool in pools:
        rows = [(event, data) for _, name, event, data in events if name == pool]
        attempts = [(event, data) for event, data in rows if event in ("admitted", "shed", "disabled")]
        latest = attempts[-1][1] if attempts else {}
        sheds = counts.get((pool, "shed"), 0)
        total = sum(counts.get((pool, event), 0) for event in ("admitted", "shed", "disabled"))
        durations = [data["hold_s"] for event, data in rows if event == "released"]
        holders = _admission_holders(pool) if _fcntl else []
        _ADMISSION_WAIT_MEDIANS[pool] = _admission_percentile(durations, 0.5)
        result[pool] = {"held": len(holders), "holders": holders, "limit": latest.get("effective_limit"),
                        "derived_capacity": latest.get("derived_capacity"), "caller_limited": latest.get("caller_limited"),
                        "shed_count": sheds, "shed_rate": sheds / total if total else 0.0, "window_s": ADMISSION_WINDOW_S,
                        "disabled_count": counts.get((pool, "disabled"), 0),
                        "hold_p50_s": _admission_percentile(durations, 0.5),
                        "hold_p90_s": _admission_percentile(durations, 0.9),
                        "bookkeeping_errors": _ADMISSION_WRITE_FAILURES.get(pool, 0),
                        "recent_sheds": [data for event, data in rows if event == "shed"][-ADMISSION_RECENT_SHEDS_LIMIT:]}
        if _ADMISSION_WRITE_FAILURES.get(pool):
            result[pool]["error"] = "admission telemetry write failed in this process"
    return result


def _admission_wait_budget(pool):
    from ... import config
    value = os.environ.get(_dispatch_limit_env_key("admit_wait_s"))
    if value is None:
        value = config._cfg_get("dispatch", "admit_wait_s", None)
    if value is None:
        value = _ADMISSION_WAIT_MEDIANS.get(pool)
    if value is None:
        value = ADMISSION_BOOTSTRAP_WAIT_S
    return max(0.0, min(float(value), ADMISSION_MAX_WAIT_S))


class _NoopAdmit:
    """The handle try_admit() returns when cross-process gating is OFF (no fcntl, or XP_OFF) — admits everyone so a
    non-POSIX host is never blocked; .release() is a no-op."""
    __slots__ = ()

    def release(self):
        pass


_NOOP_ADMIT = _NoopAdmit()


def _admit_pool_config_key(pool):
    """The single spelling of a pool admission config key."""
    return f"admit_{pool}"


def _admit_limit(pool):
    """Machine-wide ceiling for a named admission POOL — env SPENDGUARD_DISPATCH_ADMIT_<POOL> wins, then config
    dispatch.admit_<pool>, else DEFAULT_ADMIT. One number the whole fleet shares."""
    return _limit(_admit_pool_config_key(pool), DEFAULT_ADMIT)


def available_capacity(pool="hooks"):
    """Sum full configured capacity of ready lanes, floored at DEFAULT_ADMIT.

    Capacity is currently pool-independent; pool provides signature symmetry.
    Read cached readiness only, counting unknown lanes as ready. Any read failure
    returns the floor; no probe is spawned or refreshed on this hot path.
    """
    try:
        from spendguard.platform import platform_accessors as _platform_accessors
        from spendguard.store.reference_data import reference_data_accessors
        capacity = 0
        for lane in reference_data_accessors.resolve_lanes():
            readiness = _platform_accessors.resolve__last_probe_ok(lane)
            # The cache API returns (ok, timestamp); no timestamp means unknown.
            if isinstance(readiness, tuple):
                probe_ok, probe_timestamp = readiness
                readiness = probe_ok if probe_timestamp else None
            if readiness is not False:
                capacity += _configured_lane_capacity(lane, strict=True)
        return max(DEFAULT_ADMIT, capacity)
    except Exception:
        return DEFAULT_ADMIT


def _resolve_admit_ceiling(pool):
    """An explicit operator cap wins absolutely over derived capacity."""
    key = _admit_pool_config_key(pool)
    if _dispatch_limit_env_key(key) in os.environ:
        return _admit_limit(pool)
    try:
        from ... import config
        absent = object()
        if config._cfg_get("dispatch", key, absent) is not absent:
            return _admit_limit(pool)
        return max(DEFAULT_ADMIT, available_capacity(pool))
    except Exception:
        return DEFAULT_ADMIT


def _try_admit_measured(pool, limit, wait_s):
    """Reserve a shared slot within wait_s, returning a releasable handle or None on recorded saturation.

    None limit selects the configured or derived broker ceiling; None wait selects the configured or measured wait.
    Telemetry failures are reported and counted separately; the slot flock determines admission.
    """
    derived = available_capacity(pool)
    lim = max(1, int(limit) if limit is not None else _resolve_admit_ceiling(pool))
    caller = {"pid": os.getpid(), "argv0": sys.argv[0], "tag": os.environ.get(ADMISSION_CALLER_TAG_ENV)}
    data = {"requested_limit": limit, "effective_limit": lim, "derived_capacity": derived,
            "caller_limited": limit is not None and lim < derived, "caller": caller}
    if _off() or _xp_off():
        data["reason"] = "dispatch disabled" if _off() else "cross-process admission disabled or unavailable"
        _admission_record(pool, "disabled", data)
        return _NOOP_ADMIT
    budget = _admission_wait_budget(pool) if wait_s is None else max(0.0, float(wait_s))
    data["wait_s"] = budget
    deadline = time.monotonic() + budget
    while True:
        try:
            slot = _acquire_xp(f"admit:{pool}", lim, 0.0)
        except DispatchTimeout:
            slot = None
        if slot is not None:
            try:
                # This slot-holder start instant is read by other processes.
                holder = dict(caller, started_at=time.time())
                encoded = json.dumps(holder).encode()
                os.ftruncate(slot.fd, 0)
                os.lseek(slot.fd, 0, os.SEEK_SET)
                os.write(slot.fd, encoded)
                slot.admission_pool = pool
                slot.admission_started = time.monotonic()
            except BaseException:
                slot.release()
                raise
        if slot is not None:
            try:
                _admission_record(pool, "admitted", data)
            except BaseException:
                slot.release()
                raise
            return slot
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            data["holders"] = _admission_holders(pool)
            _admission_record(pool, "shed", data)
            return None
        time.sleep(min(ADMISSION_POLL_S, remaining))


def try_admit(pool="hooks", limit=None, wait_s=None):
    """Acquire a slot, or return None on saturation.

    Telemetry errors never change admission; they are reported on stderr and counted in this process.
    Admission-mechanism failures propagate to the caller.
    """
    return _try_admit_measured(pool, limit, wait_s)
