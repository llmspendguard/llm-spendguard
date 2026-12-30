"""Base configuration-store paths, knobs, and persistence helpers."""
from __future__ import annotations

import contextlib
import datetime
import errno
import fcntl
import json
import math
import os
import pathlib as _pathlib
import tempfile
import threading
import time
import uuid
from pathlib import Path

from spendguard.store.configuration import new_fork_reset_ledger_state


DEFAULT_SPENDGUARD_HOME = Path.home() / ".spendguard"
HOME = Path(os.getenv("SPENDGUARD_HOME") or DEFAULT_SPENDGUARD_HOME)
# Resolve paths without creating state during import. Writers create their own
# parent directories; verify-only CLI startup must also work with no state root.

# Built-in MODEL defaults declared in config_schema.py — named once so the schema entry, the runtime readers, and
# the superseded-default guard test share one spelling (never a repeated literal). They live in THIS bottom module:
# both config.py (the facade) and config_schema.py already import config_store, so no import edge is added. The
# guard test fails when a built-in default names a model the catalog records as superseded (its successor fact),
# and reports a default whose successor is unknown separately, as not evaluable.
UNNAMED_CALL_DEFAULT_MODEL = "gpt-6-luna"
ADVISOR_REASONING_DEFAULT_MODEL = "claude-opus-5-5"
# The recall pass classifies the whole corpus (cheap yes/no), so its default is the catalog's SUCCESSOR to the
# retired nano default — the same current cheapest tier, never the retired id. The adjudicator is deliberately
# OPUS-tier (it rules only the calls the cheap screen flags), so its built-in default IS the advisor reasoning
# default: one spelling, and the two Opus-tier defaults cannot drift apart when one of them moves.
RECALL_DEFAULT_MODEL = "gpt-6-luna"
ADVISOR_ADJUDICATOR_DEFAULT_MODEL = ADVISOR_REASONING_DEFAULT_MODEL


def sync_published_directory(directory):
    """Persist directory entry changes after publishing a durable file."""
    directory_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def ordered_atomic_sidecar_paths(path, side_suffix):
    """List only published timestamp-and-UUID sidecars in admission order."""
    source = Path(path)
    published = []
    for sidecar in source.parent.glob(source.name + side_suffix + "*"):
        sequence, separator, identifier = sidecar.name.removeprefix(source.name + side_suffix).partition("-")
        if not separator or not sequence.isdecimal() or len(identifier) != len(uuid.UUID(int=0).hex):
            continue
        try:
            if uuid.UUID(hex=identifier).hex == identifier:
                published.append(sidecar)
        except ValueError:
            continue
    return sorted(published)


@contextlib.contextmanager
def bounded_file_admission(path, *, coordinator_suffix, main_lock_suffix, wait_s, poll_s,
                           sidecar_paths, directory_mode):
    """Admit a writer to the main file briefly or direct it to a sidecar."""
    source = Path(path)
    source.parent.mkdir(mode=directory_mode, parents=True, exist_ok=True)
    with open(str(source) + coordinator_suffix, "a") as coordinator:
        fcntl.flock(coordinator.fileno(), fcntl.LOCK_EX)
        try:
            if sidecar_paths(source):
                yield None
                return
            with open(str(source) + main_lock_suffix, "a") as main_lock:
                deadline = time.monotonic() + wait_s
                while True:
                    try:
                        fcntl.flock(main_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            yield None
                            return
                        time.sleep(min(remaining, poll_s))
                try:
                    yield source
                finally:
                    fcntl.flock(main_lock.fileno(), fcntl.LOCK_UN)
        finally:
            fcntl.flock(coordinator.fileno(), fcntl.LOCK_UN)


def publish_atomic_json_sidecar(path, payload, *, side_suffix, sequence_width, sidecar_paths):
    """Publish one durable JSON row while the caller owns admission."""
    source = Path(path)
    existing = sidecar_paths(source)
    sequence = max(time.monotonic_ns(),
                   int(existing[-1].name.rsplit(side_suffix, 1)[1].split("-", 1)[0]) + 1 if existing else 0)
    sidecar = source.with_name(source.name + side_suffix + f"{sequence:0{sequence_width}d}-{uuid.uuid4().hex}")
    descriptor, temporary = tempfile.mkstemp(dir=source.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write((json.dumps(payload) + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, sidecar)
        sync_published_directory(source.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return sidecar


def append_complete_jsonl_record(path, payload):
    """Durably append one JSON record without joining a prior torn line."""
    with open(path, "a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell():
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
        stream.write((json.dumps(payload) + "\n").encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())


@contextlib.contextmanager
def locked_file_path_until_request_deadline(path, *, lock_suffix, directory_mode,
                                            request_scope, require_live, poll_divisor):
    """Lock a file until its caller's deadline, checking liveness on each wait."""
    source = Path(path)
    source.parent.mkdir(mode=directory_mode, parents=True, exist_ok=True)
    with open(str(source) + lock_suffix, "a") as lock_handle:
        scope = request_scope()
        if scope is None:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        else:
            while True:
                require_live()
                try:
                    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(max(0, scope.deadline_at - time.monotonic()) / poll_divisor)
        try:
            require_live()
            yield source
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


class SingleInstanceLockUnavailableError(RuntimeError):
    """A singleton lock could not establish cross-process exclusion."""



FLAG = HOME / "disabled"                      # persistent kill switch (touch to disable)
LOG = HOME / "gate_log.jsonl"                 # batch-gate audit trail
USE_LOG_FILENAME = "use_log.jsonl"
USE_LOG_MAX_BYTES_DEFAULT = 8 * 1024 * 1024
USE_LOG_MAX_BYTES_ENVIRONMENT_KEY = "SPENDGUARD_USE_LOG_MAX_BYTES"
ANTHROPIC_CACHE = HOME / "anthropic_usage_cache.json"
RT_LOG = HOME / "realtime_log.jsonl"          # real-time spend log (per-day-per-model rollup)


CONFIG_JSON = HOME / "config.json"             # operational (non-secret) config: caps, budget, emit

SETTLEMENT_CALLBACK_ABANDONED_CAP_DEFAULT = 16


CODEX_POOL_SIZE_DEFAULT = 20   # warm codex app-servers kept ready per host, fleet-wide default (was 12). The
#   warm lane is the fast path (~5s warm vs >75s cold); a larger floor absorbs concurrent delegate/review fan-out
#   without cold-start churn. An explicit advisor.codex_daemon_pool_size / SPENDGUARD_CODEX_DAEMON_POOL_SIZE still
#   wins per host. Orphaned app-servers from dead hosts are reclaimed by the warm-server reaper, not left to leak.
CODEX_BROKER_ATTACH_TIMEOUT_DEFAULT_S = 2.0
CODEX_BROKER_OWNER_START_TIMEOUT_DEFAULT_S = 15.0
CODEX_DAEMON_MAX_WAITERS_DEFAULT = 32
CODEX_DAEMON_REQUEST_READ_TIMEOUT_DEFAULT_S = 5.0
CODEX_DAEMON_RECYCLE_ON_TIMEOUT_DEFAULT = True
# Agentic delegates need network access for URLs, package indexes, and live hosts.
CODEX_WORKSPACE_WRITE_NETWORK_ACCESS_DEFAULT = True
CODEX_WORKSPACE_WRITE_NETWORK_ACCESS_ENV = "SPENDGUARD_CODEX_WORKSPACE_WRITE_NETWORK_ACCESS"
# Read-only comprehension operates on supplied text, so network access is denied by default.
CODEX_READ_ONLY_NETWORK_ACCESS_DEFAULT = False
CODEX_READ_ONLY_NETWORK_ACCESS_ENV = "SPENDGUARD_CODEX_READ_ONLY_NETWORK_ACCESS"
CODEX_READ_ONLY_SANDBOX_MODE = "read-only"
CODEX_WORKSPACE_WRITE_SANDBOX_MODE = "workspace-write"
CODEX_SANDBOX_MODES = (CODEX_READ_ONLY_SANDBOX_MODE, CODEX_WORKSPACE_WRITE_SANDBOX_MODE)
CODEX_DAEMON_LEASE_IDLE_S_DEFAULT = 120  # Reclaim a leased worker after this long without progress.
CODEX_DAEMON_LEASE_MAX_S_DEFAULT = 1800  # Reclaim a progressing lease at this absolute runaway backstop.
CODEX_POOL_ISOLATE_DEFAULT = False
CODEX_POOL_HEALTH_INTERVAL_DEFAULT_S = 25.0
CODEX_POOL_HEALTH_STATE_NAME = "codex_pool_health"
CODEX_POOL_RESPAWN_BACKOFF_DEFAULT_S = 1.0
CODEX_POOL_RESPAWN_BACKOFF_MULTIPLIER = 2
CODEX_POOL_RESOURCE_EXHAUSTION_BACKOFF_DEFAULT_S = 5.0
CODEX_POOL_RESOURCE_EXHAUSTION_RESTART_THRESHOLD_DEFAULT = 3
CODEX_POOL_OWNER_MARKER_FILENAME = ".spendguard-owner.json"
CODEX_POOL_HOME_STALE_AGE_DEFAULT_S = 3600.0
CODEX_POOL_TRUE_VALUES = frozenset(("1", "true", "yes", "on"))
GROK_WARM_LEADER_POOL_SIZE_DEFAULT = 10
GROK_LANE_CONCURRENCY_ENV = "SPENDGUARD_DISPATCH_LANE_CONCURRENCY_GROK"
EXPLICIT_TRUE_VALUES = (True, "true", "1", 1)
WORKSPACE_ROOTS_DEFAULT = ()
WORKSPACE_EXTRA_VENV_DIRS_DEFAULT = ("~/.venvs",)
WORKSPACE_SCAN_DEPTH_DEFAULT = 2
CONSUMER_AUDIT_EXEMPT_DEFAULT = ()



def is_explicit_true(value):
    """The calls-ledger config rule: only canonical explicit values enable a switch."""
    return value in EXPLICIT_TRUE_VALUES


def month_start_utc():
    """First day of the CURRENT month in UTC, as 'YYYY-MM-DD' — the default `since` for every money window.

    Every ledger day-key is written in UTC (budget.record_charge, gate, ledger, receipt, report all use
    datetime.now(timezone.utc)), but the default windows used to be built from `date.today()` — LOCAL time. West
    of UTC that makes the month boundary wrong for 7-8 hours around the 1st: `trust`, `close` and the leak check
    computed a residual that CHANGED depending on what time of day you ran them, and then silently self-corrected
    — the hardest possible bug to chase in an accounting tool. One helper, used everywhere, kills the class."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-01")


def today_utc():
    """Today in UTC, as 'YYYY-MM-DD' — the same reason as month_start_utc()."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def read_json_cache_entry(path, key):
    """Return a shallow copy of a dict cache entry, or None on any cache read failure."""
    try:
        import json as _json
        cached = _json.loads(_pathlib.Path(path).read_text())
        value = cached.get(key)
        return dict(value) if isinstance(value, dict) else None
    except Exception:
        return None


def _backup_json_before_replace(path, reason, keep_backups):
    """Keep the previous record and configured history before replacement."""
    import datetime as _dt
    # `path~` — the previous version, ALWAYS, before anything replaces it. Cheap, bounded (one copy), and
    # it is the file you actually want at 2am: not a timestamped archive to hunt through, just "what it was
    # a moment ago", exactly where Emacs puts it.
    if path.exists():
        try:
            _pathlib.Path(str(path) + "~").write_bytes(path.read_bytes())
        except Exception:
            pass                                  # a failed backup must not block a legitimate write
    if keep_backups is None:
        keep_backups = keep_backups_default()
    if keep_backups and path.exists():
        stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        tag = "".join(c if c.isalnum() or c in "-_" else "-" for c in (reason or "save"))[:32]
        try:
            (path.parent / f"{path.stem}.{stamp}.{tag}{path.suffix}").write_text(path.read_text())
            for old in sorted(path.parent.glob(f"{path.stem}.2*{path.suffix}"))[:-keep_backups]:
                old.unlink(missing_ok=True)
        except Exception:
            pass                                  # a failed backup must not block a legitimate write


def _rotate_json_previous_generation(path, staging_path):
    """Preserve the old inode without copying bytes or removing the readable destination."""
    previous = _pathlib.Path(str(path) + "~")
    try:
        os.link(path, staging_path)
    except FileNotFoundError:
        if path.exists():
            raise
        return
    try:
        os.replace(staging_path, previous)
    finally:
        staging_path.unlink(missing_ok=True)


def update_json(path, mutate, reason="", keep_backups=None, required=False, quarantine_unparseable=False,
                replace_existing=False, rotate_previous=False, first_line_key=None,
                durable=False, before_replace=None):
    """The ONE way this package rewrites a whole JSON file. Every such write goes through here.

    A SWEEP ON 2026-08-10 FOUND 29 WHOLE-FILE JSON WRITES ACROSS 20 MODULES, exactly ONE of them atomic and
    five of them carrying the destructive read:

        try:    data = json.load(open(p))
        except: data = {}                 # <- an unreadable file becomes an EMPTY one
        ...
        p.write_text(json.dumps(data))    # <- and is then replaced by it

    That is not a style problem. It is how ~/.spendguard/config.json went from 9KB of settings to a 26-byte
    probe value with nothing raised and nothing logged, and the same shape sits in the caps registry, the
    receipt cache and the lane state. Each site was individually plausible; the pattern was the defect.

    WHAT THIS GUARANTEES
      * unless `replace_existing` explicitly supplies a complete replacement, an existing file that will
        not PARSE is never silently replaced — `required=True` raises, otherwise the file is left alone
      * the write is ATOMIC (temp file in the same directory + os.replace), so a crash or a full disk
        leaves the previous file whole rather than truncated
      * EMACS-STYLE BACKUP ON EVERY WRITE, not on request. `path~` always holds the immediately-previous
        version, and `keep_backups` timestamped copies hold deeper history (default from config
        `safety.keep_backups`, 3). This used to default to ZERO — the capability existed and almost every
        caller left it off, which is why "every destructive mutation backs up first" came back ABSENT from
        a whole-repo invariant check even after this function was written. A safety default that has to be
        remembered is one that will be forgotten; that is the same failure that lost config.json in the
        first place, one level up. Pass keep_backups=0 to keep only `path~`.

    `mutate(data)` edits in place or returns a new object. With `replace_existing`, the caller supplies
    a complete replacement and the old contents are not read for mutation. Returns the written object,
    or None if the write was declined."""
    import json as _json
    path = _pathlib.Path(path)

    cur = {}
    # A complete replacement does not depend on the previous record parsing.
    # Leave even corrupt bytes in place until the staged replacement is ready;
    # the backup below can preserve them and a failed write leaves them intact.
    # This opt-in is for records whose entire value is supplied by the caller,
    # not for read-modify-write updates that must retain existing settings.
    # In particular, quarantining first would create a window with no record
    # and would lose the old destination if staging or replacement failed.
    # The ordinary default remains fail-closed on unreadable JSON.
    if path.exists() and not replace_existing:
        try:
            cur = _json.loads(path.read_text() or "{}")
        except Exception as e:
            msg = (f"{path} exists but does not parse ({type(e).__name__}: {str(e)[:60]}) — REFUSING to "
                   f"rewrite it, because doing so would replace its whole contents with this one change.")
            if quarantine_unparseable:
                # SETTINGS AND CACHES NEED OPPOSITE ANSWERS HERE, and only the caller knows which it holds.
                # Refusing forever is right for config.json — those settings exist nowhere else, so a
                # corrupt file must be repaired by a human, not overwritten. It is wrong for an adapter's
                # state file, which is REBUILDABLE from the transcripts: refusing there wedges the adapter
                # permanently, every later save failing on damage that will never repair itself. So the
                # damaged file is MOVED ASIDE (kept, for forensics) and a fresh one written. Nothing is
                # destroyed either way; the difference is whether recovery is automatic.
                import sys as _sys
                stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                bad = path.with_suffix(path.suffix + f".corrupt.{stamp}")
                try:
                    os.replace(path, bad)
                    _sys.stderr.write(f"[spendguard] WARN {path} did not parse — moved to {bad.name} and "
                                      f"rebuilding. Nothing was deleted.\n")
                    # BOUND the quarantine: these are REBUILDABLE caches kept for forensics, not forever. Unpruned,
                    # 142 `resource_state_state.json.corrupt.*` copies had accumulated (2026-10-09) — a recurring
                    # corruption leaking disk. Keep the most recent N per base file (stamp sorts lexically); drop
                    # the rest. Scoped to THIS base name so one cache's churn never prunes another's.
                    _kc = keep_corrupt_default()
                    _sibs = sorted(path.parent.glob(path.name + ".corrupt.*"))
                    for _old in (_sibs[:-_kc] if _kc else _sibs):
                        try:
                            _old.unlink()
                        except OSError:
                            pass
                except Exception:
                    _sys.stderr.write(f"[spendguard] WARN {msg}\n")
                    return None
                cur = {}
            else:
                if required:
                    raise ValueError(msg)
                import sys as _sys
                _sys.stderr.write(f"[spendguard] WARN {msg}\n")
                return None

    out = mutate(cur)
    if out is None:
        out = cur

    path.parent.mkdir(parents=True, exist_ok=True)
    if not rotate_previous:
        _backup_json_before_replace(path, reason, keep_backups)
    # UNIQUE staging file per writer. A FIXED `<name>.tmp` was SHARED by every process writing this path, and these
    # state files are written CONCURRENTLY across processes (resource_state._save fires on the hot dispatch path from
    # the scheduled reconcile, lane-drain, MCP servers and hook subprocesses; the per-process threading.Lock does not
    # reach across them). Two writers open the same `.tmp`, their write_text calls interleave (each open truncates),
    # and os.replace then promotes the MIXED bytes → a torn JSON the next reader quarantines. That is what produced
    # 140 resource_state_state.json.corrupt.* copies (2026-10-09). A per-writer staging name (pid + random) makes
    # every os.replace promote a COMPLETE file — last writer wins, every intermediate state parses.
    tmp = path.parent / f"{path.name}.{os.getpid()}.{uid(8)}.tmp"
    try:
        if first_line_key is not None and isinstance(out, dict) and first_line_key in out:
            first = _json.dumps({first_line_key: out[first_line_key]}, separators=(",", ":"), ensure_ascii=True)
            rest = {key: value for key, value in out.items() if key != first_line_key}
            encoded = first[:-1] + ",\n" + _json.dumps(rest, indent=2)[1:] if rest else first
        else:
            encoded = _json.dumps(out, indent=2)
        tmp.write_text(encoded)
        if rotate_previous or durable:
            with tmp.open("rb") as staged:
                os.fsync(staged.fileno())
        if before_replace is not None:
            before_replace()
        if rotate_previous:
            _rotate_json_previous_generation(path, path.parent / f"{tmp.name}.backup")
        os.replace(tmp, path)                    # atomic: readers never see a half-written file
        if rotate_previous or durable:
            sync_published_directory(path.parent)
    finally:
        try:
            tmp.unlink()                          # only still here if write/replace failed — never leak a staging file
        except OSError:
            pass
    return out


def save_config(mutate, reason=""):
    """The ONLY safe way to change config.json. Read-modify-write, but with the three things the three
    hand-rolled copies of this were missing.

    WHAT WENT WRONG WITHOUT IT (2026-08-10). setup.py, chat.py x2 and pricing.set_price each opened the
    file with `except Exception: cfg = {}` and then rewrote it whole — so ONE unreadable byte replaced
    every setting with whatever key that caller happened to be setting. Separately, a test wrote the path
    directly and reduced ~9KB of settings to 26 bytes. There was no backup, and the loss was silent: the
    tool kept running on schema defaults, `calls.enabled` quietly became False, and the next review wave's
    independent ledger cross-check read $0.00 as a consequence.

    THE THREE GUARANTEES
      1. AN UNREADABLE FILE IS NEVER OVERWRITTEN. If it exists and will not parse, this raises. Refusing to
         save one setting is recoverable; replacing every setting is not.
      2. THE WRITE IS ATOMIC. Written to a temp file in the same directory and os.replace()d, so a crash or
         a full disk leaves the previous file intact rather than a truncated one.
      3. THE PREVIOUS VERSION IS KEPT. A rolling set of timestamped backups, because "I set that last week"
         has to be answerable.

    `mutate` receives the parsed dict and modifies it in place (or returns a new one)."""
    import json as _json
    import os as _os
    import datetime as _dt

    cur = {}
    if CONFIG_JSON.exists():
        try:
            cur = _json.loads(CONFIG_JSON.read_text())
        except Exception as e:
            raise ValueError(
                f"{CONFIG_JSON} exists but does not parse ({type(e).__name__}: {str(e)[:80]}). REFUSING to "
                f"write, because saving would replace every setting in it with just this change. Fix or "
                f"move that file first — a copy of the last good version is in {CONFIG_JSON.parent}.")
        if not isinstance(cur, dict):
            raise ValueError(f"{CONFIG_JSON} does not contain a JSON object — refusing to overwrite it.")

    out = mutate(cur)
    if out is None:
        out = cur
    if not isinstance(out, dict):
        raise ValueError("save_config: the mutate function must leave a dict")

    HOME.mkdir(parents=True, exist_ok=True)
    if CONFIG_JSON.exists():                       # keep the version we are about to replace
        stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        tag = "".join(c if c.isalnum() or c in "-_" else "-" for c in (reason or "save"))[:32]
        try:
            (CONFIG_JSON.parent / f"config.{stamp}.{tag}.json").write_text(CONFIG_JSON.read_text())
            olds = sorted(CONFIG_JSON.parent.glob("config.2*.json"))[:-10]
            for f in olds:
                f.unlink(missing_ok=True)
        except Exception:
            pass                                   # a failed backup must not block a legitimate save
    tmp = CONFIG_JSON.with_suffix(".json.tmp")
    tmp.write_text(_json.dumps(out, indent=2))
    _os.replace(tmp, CONFIG_JSON)                  # atomic: never a half-written config
    cfg_invalidate()
    return out


def cfg_invalidate():
    """Drop the config cache. Call after WRITING config.json in-process.

    _cfg() cached on first read and never re-checked, so a `config set` followed by a read in the SAME
    process returned the value from before the write — the CLI wrote the file, reported success, and then
    acted on the old setting. A cache with no invalidation is a fact frozen at whatever time it was first
    needed."""
    _cfg._cache = None
    _cfg._mtime = None


class ConfigurationReadError(RuntimeError):
    """Configuration could not be read; defaults must not authorize metered fallback."""


def _cfg():
    """~/.spendguard/config.json (cached, and re-read when the file changes on disk)."""
    import json as _json
    # THE MTIME IS PART OF THE CACHE KEY. Another process (or `config set` in this one) can rewrite the
    # file at any time, and a stale read of a settings file is how a knob appears not to work.
    try:
        _m = CONFIG_JSON.stat().st_mtime
    except FileNotFoundError:
        _m = None
    except Exception as error:
        cfg_invalidate()
        raise ConfigurationReadError(
            f"Cannot inspect spendguard config {CONFIG_JSON}: {error}. "
            "Restore readable configuration before routing work; metered fallback is refused."
        ) from error
    if getattr(_cfg, "_mtime", "unset") != _m:
        _cfg._cache = None
    if getattr(_cfg, "_cache", None) is None:
        c = {}
        try:
            if _m is not None:
                c = _json.loads(CONFIG_JSON.read_text())
            if not isinstance(c, dict):
                raise ValueError("configuration must be a JSON object")
        except Exception as error:
            cfg_invalidate()
            raise ConfigurationReadError(
                f"Cannot read spendguard config {CONFIG_JSON}: {error}. "
                "Repair the configuration before routing work; metered fallback is refused."
            ) from error
        _cfg._cache = c
    _cfg._mtime = _m                       # commit only a successful read (or confirmed absence)
    return _cfg._cache


def _cfg_get(section, key, default=None):
    return (_cfg().get(section) or {}).get(key, default)


_declared_settings_registry = None


def set_declared_settings_registry(registry):
    """Inject the configuration schema's SETTINGS provider. Dependency inversion, the same pattern as
    config_accessors.set_config_accessors: config_schema imports config_store (never the reverse — the
    import-cycle ceiling in tests/test_architectural_fitness_guards.py), so it registers its SETTINGS provider
    here and declared_setting_value resolves declared settings without config_store importing the schema."""
    global _declared_settings_registry
    _declared_settings_registry = registry


def declared_setting_value(section, key):
    """Resolve one DECLARED setting through the configuration schema (the SSOT): its registered environment
    variable (a non-empty value), then config.json, then the declared default. Reading an UNDECLARED
    (section, key) raises ValueError — an undeclared read is exactly the drift the schema registry exists to
    eliminate. The config.json read goes through _cfg() directly, NOT _cfg_get: the SETTINGS spec is resolved
    first, so the read is structurally incapable of an undeclared read — it must not wear the name the
    undeclared-read ratchet (tests/test_configuration_read_declarations.py) counts as an unreviewed dynamic
    site."""
    if _declared_settings_registry is None:
        raise RuntimeError(
            "declared settings registry not wired: import spendguard.store.configuration.config_schema first")
    spec = {(entry["section"], entry["key"]): entry
            for entry in _declared_settings_registry()}.get((section, key))
    if spec is None:
        raise ValueError(f"undeclared setting {section}.{key} — declare it in config_schema.py")
    env_value = os.environ.get(spec.get("env") or "")
    return env_value or (_cfg().get(section) or {}).get(key, spec["default"])


def consumer_audit_settings(checkout_path=None):
    """Resolve consumer-audit roots without embedding a machine-specific workspace path."""
    checkout = Path(checkout_path or Path(__file__).resolve().parents[2]).resolve()
    configured_roots = _cfg().get("workspace_roots", WORKSPACE_ROOTS_DEFAULT)
    configured_extras = _cfg().get("workspace_extra_venv_dirs", WORKSPACE_EXTRA_VENV_DIRS_DEFAULT)
    configured_exempt = _cfg().get("consumer_audit_exempt", CONSUMER_AUDIT_EXEMPT_DEFAULT)
    scan_depth = int(_cfg().get("workspace_scan_depth", WORKSPACE_SCAN_DEPTH_DEFAULT))
    roots = configured_roots or (str(checkout.parent),)
    return {
        "workspace_roots": tuple(Path(value).expanduser().resolve() for value in roots),
        "workspace_extra_venv_dirs": tuple(Path(value).expanduser().resolve() for value in configured_extras),
        "consumer_audit_exempt": tuple(Path(value).expanduser().resolve() for value in configured_exempt),
        "workspace_scan_depth": scan_depth,
    }


CODEX_SESSION_REAP_DEFAULTS = {
    "enabled": True, "success_grace_s": 300, "failure_grace_s": 600,
    "max_per_pass": 200, "delete_timeout_s": 30, "max_delete_attempts": 3,
}


def codex_session_reap_settings():
    """Resolve and validate completion-driven retention through the config SSOT."""
    settings = {key: _cfg_get("codex_session_reap", key, value)
                for key, value in CODEX_SESSION_REAP_DEFAULTS.items()}
    if not isinstance(settings["enabled"], bool):
        raise ValueError("codex_session_reap.enabled must be boolean")
    for key in ("success_grace_s", "failure_grace_s", "delete_timeout_s"):
        settings[key] = float(settings[key])
        if not math.isfinite(settings[key]) or settings[key] < 0:
            raise ValueError(f"codex_session_reap.{key} must be finite and nonnegative")
    for key in ("max_per_pass", "max_delete_attempts"):
        cap = settings[key]
        if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
            raise ValueError(f"codex_session_reap.{key} must be a positive integer")
    if settings["delete_timeout_s"] <= 0:
        raise ValueError("codex_session_reap.delete_timeout_s must be positive")
    return settings


def codex_daemon_pool_settings():
    """Pool settings, with explicit environment overrides taking precedence over advisor config."""
    size = int(os.getenv("SPENDGUARD_CODEX_DAEMON_POOL_SIZE",
                         _cfg_get("advisor", "codex_daemon_pool_size", CODEX_POOL_SIZE_DEFAULT)))
    if size <= 0:
        raise ValueError("advisor.codex_daemon_pool_size must be positive")
    isolated = os.getenv("SPENDGUARD_CODEX_DAEMON_POOL_ISOLATE_HOMES")
    if isolated is None:
        isolated = _cfg_get("advisor", "codex_daemon_pool_isolate_homes", CODEX_POOL_ISOLATE_DEFAULT)
    if isinstance(isolated, str):
        isolated = isolated.lower() in CODEX_POOL_TRUE_VALUES
    health_interval_s = float(os.getenv(
        "SPENDGUARD_CODEX_DAEMON_POOL_HEALTH_INTERVAL_S",
        _cfg_get("advisor", "codex_daemon_pool_health_interval_s", CODEX_POOL_HEALTH_INTERVAL_DEFAULT_S)))
    if not math.isfinite(health_interval_s) or health_interval_s <= 0:
        raise ValueError("advisor.codex_daemon_pool_health_interval_s must be positive and finite")
    respawn_backoff_s = float(_cfg_get("advisor", "codex_daemon_pool_respawn_backoff_s",
                                     CODEX_POOL_RESPAWN_BACKOFF_DEFAULT_S))
    if not math.isfinite(respawn_backoff_s) or respawn_backoff_s <= 0:
        raise ValueError("advisor.codex_daemon_pool_respawn_backoff_s must be positive and finite")
    resource_backoff_s = float(_cfg_get(
        "advisor", "codex_daemon_pool_resource_exhaustion_backoff_s",
        CODEX_POOL_RESOURCE_EXHAUSTION_BACKOFF_DEFAULT_S))
    if not math.isfinite(resource_backoff_s) or resource_backoff_s <= 0:
        raise ValueError("advisor.codex_daemon_pool_resource_exhaustion_backoff_s must be positive and finite")
    restart_threshold = _cfg_get(
        "advisor", "codex_daemon_pool_resource_exhaustion_restart_threshold",
        CODEX_POOL_RESOURCE_EXHAUSTION_RESTART_THRESHOLD_DEFAULT)
    if isinstance(restart_threshold, bool) or not isinstance(restart_threshold, int) or restart_threshold <= 0:
        raise ValueError("advisor.codex_daemon_pool_resource_exhaustion_restart_threshold must be a positive integer")
    return {"size": size, "isolate_homes": bool(isolated), "health_interval_s": health_interval_s,
            "respawn_backoff_s": respawn_backoff_s, "resource_exhaustion_backoff_s": resource_backoff_s,
            "resource_exhaustion_restart_threshold": restart_threshold}


def grok_lane_concurrency():
    """Return only the person's explicit Grok call cap, if one exists."""
    configured = os.getenv(GROK_LANE_CONCURRENCY_ENV,
                           _cfg_get("dispatch", "lane_concurrency_grok", None))
    return max(1, int(configured)) if configured is not None else None


def grok_warm_leader_pool_size():
    """Size reusable helpers independently of the number of calls admitted."""
    return max(1, int(_cfg_get("advisor", "grok_warm_leader_pool_size",
                                GROK_WARM_LEADER_POOL_SIZE_DEFAULT)))


def codex_daemon_admission_settings():
    """Bound admission and enable deadline recovery; environment overrides advisor settings."""
    max_waiters = int(os.getenv("SPENDGUARD_CODEX_DAEMON_MAX_WAITERS", _cfg_get(
        "advisor", "codex_daemon_max_waiters", CODEX_DAEMON_MAX_WAITERS_DEFAULT)))
    read_timeout = float(os.getenv("SPENDGUARD_CODEX_DAEMON_REQUEST_READ_TIMEOUT_S", _cfg_get(
        "advisor", "codex_daemon_request_read_timeout_s", CODEX_DAEMON_REQUEST_READ_TIMEOUT_DEFAULT_S)))
    if max_waiters < 0:
        raise ValueError("advisor.codex_daemon_max_waiters must be nonnegative")
    if not math.isfinite(read_timeout) or read_timeout <= 0:
        raise ValueError("advisor.codex_daemon_request_read_timeout_s must be positive and finite")
    recycle = os.getenv("SPENDGUARD_CODEX_DAEMON_RECYCLE_ON_TIMEOUT", _cfg_get(
        "advisor", "codex_daemon_recycle_on_timeout", CODEX_DAEMON_RECYCLE_ON_TIMEOUT_DEFAULT))
    if isinstance(recycle, str):
        recycle = recycle.lower() in CODEX_POOL_TRUE_VALUES
    lease_idle_s = float(os.getenv("SPENDGUARD_CODEX_DAEMON_LEASE_IDLE_S", _cfg_get(
        "advisor", "codex_daemon_lease_idle_s", CODEX_DAEMON_LEASE_IDLE_S_DEFAULT)))
    lease_max_s = float(os.getenv("SPENDGUARD_CODEX_DAEMON_LEASE_MAX_S", _cfg_get(
        "advisor", "codex_daemon_lease_max_s", CODEX_DAEMON_LEASE_MAX_S_DEFAULT)))
    if not math.isfinite(lease_idle_s) or lease_idle_s <= 0:
        raise ValueError("advisor.codex_daemon_lease_idle_s must be positive and finite")
    if not math.isfinite(lease_max_s) or lease_max_s <= 0:
        raise ValueError("advisor.codex_daemon_lease_max_s must be positive and finite")
    return {"max_waiters": max_waiters, "request_read_timeout_s": read_timeout,
            "recycle_on_timeout": bool(recycle), "lease_idle_s": lease_idle_s,
            "lease_max_s": lease_max_s}


def validate_codex_sandbox_mode(sandbox):
    """Reject sandbox modes that spendguard does not deliberately support."""
    if sandbox not in CODEX_SANDBOX_MODES:
        raise ValueError(f"Unrecognized Codex sandbox mode {sandbox!r}; recognized modes: {CODEX_SANDBOX_MODES!r}")
    return sandbox


def codex_network_access_enabled_for_sandbox(sandbox):
    """Return the env-first network setting for a Codex per-turn sandbox mode."""
    sandbox = validate_codex_sandbox_mode(sandbox)
    if sandbox == CODEX_WORKSPACE_WRITE_SANDBOX_MODE:
        env = CODEX_WORKSPACE_WRITE_NETWORK_ACCESS_ENV
        key = "codex_workspace_write_network_access"
        default = CODEX_WORKSPACE_WRITE_NETWORK_ACCESS_DEFAULT
    else:
        env = CODEX_READ_ONLY_NETWORK_ACCESS_ENV
        key = "codex_read_only_network_access"
        default = CODEX_READ_ONLY_NETWORK_ACCESS_DEFAULT
    value = os.getenv(env)
    if value is None:
        value = _cfg_get("advisor", key, default)
    return value if isinstance(value, bool) else value.strip().lower() in CODEX_POOL_TRUE_VALUES


def codex_daemon_worker_home_stale_age_s():
    """Minimum dead-owner worker-home age before orphan reclamation."""
    value = os.getenv("SPENDGUARD_CODEX_DAEMON_HOME_STALE_AGE_S", _cfg_get(
        "advisor", "codex_daemon_home_stale_age_s", CODEX_POOL_HOME_STALE_AGE_DEFAULT_S))
    age_s = float(value)
    if not math.isfinite(age_s) or age_s < 0:
        raise ValueError("advisor.codex_daemon_home_stale_age_s must be nonnegative and finite")
    return age_s


def _advisor_coerced(name, default, coerce):
    """Read an `advisor.<name>` config knob and coerce it with `coerce` (e.g. float, or type(default)), defaulted —
    the ONE place the advisor-knob read + fallback logic lives, so no caller keeps a divergent copy. Uses `v is None`,
    NOT `v or default`: a value the operator deliberately set to 0 is falsy, so `... or default` would silently
    replace an explicit 0 with the default. None (unset) → the coerced default; a bad value → the default unchanged."""
    v = _cfg_get("advisor", name, None)
    try:
        return coerce(default if v is None else v)
    except (TypeError, ValueError):
        return default


def advisor_float(name, default):
    """An `advisor.<name>` knob as a FLOAT, defaulted (lane_balance and lane_bandit delegate here — no divergent
    copies). Explicit-0 / unset / bad-value rules: see _advisor_coerced."""
    return _advisor_coerced(name, default, float)


def advisor_num(name, default):
    """An `advisor.<name>` knob coerced to the DEFAULT'S type — an int default → int, a float default → float —
    defaulted. For callers whose knob has a declared integer OR float type (the lane_queue parameters), so an int
    knob is not silently widened to float. Same explicit-0 / unset / bad-value rules as advisor_float; see
    _advisor_coerced."""
    return _advisor_coerced(name, default, type(default))


def escalation_ratio():
    """Maximum metered->metered escalation multiple. Env wins over config."""
    raw = os.getenv("SPENDGUARD_ESCALATION_RATIO")
    if raw is None:
        raw = _cfg_get("caps", "escalation_ratio", 3.0)
    try:
        value = float(raw)
        return value if value > 0 else 3.0
    except (TypeError, ValueError):
        return 3.0


def escalation_baseline_epsilon():
    """Baseline dollars at or below which the relative gate defers to the absolute cap."""
    raw = os.getenv("SPENDGUARD_ESCALATION_BASELINE_EPSILON")
    if raw is None:
        raw = _cfg_get("caps", "escalation_baseline_epsilon", 0.000001)
    try:
        value = float(raw)
        return value if value >= 0 else 0.000001
    except (TypeError, ValueError):
        return 0.000001


PROTECT_NO_LANE = "none"


def shed_lanes():
    """The SET of lanes the operator marked to PROACTIVELY shed from (`advisor.shed_lanes`, a comma list) — the ONE
    place this knob is parsed, so EVERY router honours the SAME shed directive and they can never drift. A shed lane
    is held out of DISCRETIONARY routing (substitutable work goes to the other free lanes) to preserve this plan's
    quota — provider-agnostic, works for any lane. Empty set = shed only when a lane is actually capped/on overage.
    Readers: plan_admission._shed_set (the admission-control shed) AND route_utility.rank_lanes (the bandit/load-
    balance destination ranking) — before this was the SSOT, the bandit ignored the directive and kept routing ONTO a
    shed lane, defeating the shed for every fungible call. Never raises — a shed read must not break routing.
    The declared environment variable overrides the saved list for one process and its children; the value `none`
    protects no lane there, because an empty variable means unset."""
    try:
        # Before the schema is wired the saved list still applies: an early read must never drop the protection.
        raw = (_cfg_get("advisor", "shed_lanes", "") if _declared_settings_registry is None else
               declared_setting_value("advisor", "shed_lanes"))
        return {s.strip() for s in str(raw or "").split(",") if s.strip()} - {PROTECT_NO_LANE}
    except Exception:
        return set()


_GITROOT_CACHE = {}


def git_root_project(cwd):
    """Repo name for a cwd = the git-root basename, lowercased (so a session's SUBDIR — lmm/scripts/fanout —
    collapses to the repo, `lmm`, instead of fragmenting into `fanout`). Matches how the gate tags actual-$ charges
    (budget._project). Cached per dir; returns None when cwd isn't inside a git repo (caller falls back to basename)."""
    if not cwd:
        return None
    key = str(cwd)
    if key in _GITROOT_CACHE:
        return _GITROOT_CACHE[key]
    out = None
    try:
        import subprocess
        root = subprocess.run(["git", "-C", key, "rev-parse", "--show-toplevel"],
                              capture_output=True, text=True, timeout=2).stdout.strip()
        if root:
            out = os.path.basename(root).strip().lower() or None
    except Exception:
        out = None
    _GITROOT_CACHE[key] = out
    return out


def cap():
    """Per-batch hard cap ($). env GATE_CAP → config.json caps.per_batch → 75."""
    v = os.getenv("GATE_CAP")
    return float(v) if v is not None else float(_cfg_get("caps", "per_batch", 75))


def rt_budget():
    """Cumulative real-time cap ($). env GATE_RT_BUDGET → config.json caps.realtime → 50."""
    v = os.getenv("GATE_RT_BUDGET")
    return float(v) if v is not None else float(_cfg_get("caps", "realtime", 50))


def _policy_cap(cls, window):
    """The org/team's SERVER-pushed cap for (cls, window): {"usd", "mode"} or None. Cached in config.json `policy`
    by `spendguard saas sync` (saas.pull_policy). mode = advisory | enforced."""
    try:
        node = ((_cfg().get("policy") or {}).get("caps") or {}).get(cls) or {}
        v = node.get(window)
        if isinstance(v, dict) and v.get("usd") is not None:
            return {"usd": float(v["usd"]), "mode": v.get("mode", "advisory")}
    except ConfigurationReadError:
        raise
    except Exception:
        pass
    return None


def policy_caps():
    """The full server-pushed policy {caps:{cls:{window:{usd,mode}}}, asof, pulled_at} — for doctor/receipt to
    surface an advisory org suggestion or an enforced ceiling. Empty dict when none pulled."""
    return _cfg().get("policy") or {}


def class_cap(cls, window):
    """Resource-class spend cap ($) — cls in {total, llm, compute}, window in {daily, monthly}. None = off.
    LOCAL order: env GATE_{CLS}_{WINDOW} (e.g. GATE_LLM_DAILY) → nested config caps.{cls}.{window} → (total only)
    legacy flat caps.{window}. Then the SERVER policy (central caps): an ENFORCED org/team cap is a hard ceiling —
    effective = min(local, enforced), applied even with no local cap (local may only TIGHTEN it, never loosen). An
    ADVISORY policy cap is a suggestion only (surfaced by doctor/receipt) — it does NOT change the effective cap
    (partner, not supervisor)."""
    local = None
    env = os.getenv(f"GATE_{cls.upper()}_{window.upper()}")
    if env is not None:
        local = float(env)
    else:
        caps = _cfg().get("caps") or {}
        flat = caps.get(f"{cls}.{window}")                    # how init/config stores it: caps["llm.daily"]
        if flat is not None:
            local = float(flat)
        else:
            node = caps.get(cls)                              # nested form: caps["llm"]["daily"]
            if isinstance(node, dict) and node.get(window) is not None:
                local = float(node[window])
            elif cls == "total" and caps.get(window) is not None:   # legacy flat caps.daily/monthly == total ceiling
                local = float(caps[window])
    pol = _policy_cap(cls, window)
    if pol and pol.get("mode") == "enforced":                 # org-enforced ceiling; local may only tighten it
        return pol["usd"] if local is None else min(local, pol["usd"])
    return local


def daily_cap():    return class_cap("total", "daily")          # back-compat: the total daily ceiling
def monthly_cap():  return class_cap("total", "monthly")


def meta_cap():
    """Separate daily $ cap for spendguard's OWN advisor LLM use (intent spendguard:*). Default $2/day."""
    v = os.getenv("GATE_META_BUDGET")
    return float(v) if v is not None else float(_cfg_get("caps", "meta", 2.0))


# Process-local, visible to dispatch worker threads. Each scope owns a token so overlapping
# same-intent runs can exit in either order without restoring another run's stale value.
_scoped_intent_cap_overrides = {}
_scoped_intent_cap_lock = new_fork_reset_ledger_state(globals(), "_scoped_intent_cap_lock", threading.RLock)


@contextlib.contextmanager
def scoped_intent_cap(intent, usd):
    """Tighten the existing door ceiling for one intent (or a shared set of phase intents).

    Flow/chain receipts are opt-in and are not reliably propagated through every batch/lane
    executor. Conservatively include prior same-intent spend in the configured window instead
    of subtracting a receipt baseline that could omit paid work. No in-flight work is cancelled.
    """
    if usd is None:
        yield
        return
    intents = tuple(dict.fromkeys((intent,) if isinstance(intent, str) else (intent or ())))
    intents = tuple(label for label in intents if label)
    budget = float(usd)
    if not math.isfinite(budget) or budget < 0:
        raise ValueError("budget_usd must be finite and nonnegative")
    token = object()
    with _scoped_intent_cap_lock:
        for label in intents:
            existing = intent_cap(label)
            effective = budget if existing is None else min(budget, existing)
            _scoped_intent_cap_overrides.setdefault(label, {})[token] = (effective, budget, intents)
    try:
        yield
    finally:
        with _scoped_intent_cap_lock:
            for label in intents:
                entries = _scoped_intent_cap_overrides[label]
                del entries[token]
                if not entries:
                    del _scoped_intent_cap_overrides[label]


def scoped_intent_authorizations(intent):
    """Snapshot active (effective cap, authorized budget, shared phase intents) at the door."""
    with _scoped_intent_cap_lock:
        return tuple(_scoped_intent_cap_overrides.get(intent, {}).values())


def intent_cap(intent):
    """The per-intent running-$ ceiling (guardrail D, enforced at the CALL DOOR so it holds on EVERY path — a single
    call, a hand-rolled fan, or bulk_delegate), or None when none is set for this intent. Resolution: scoped → env
    $GATE_INTENT_CAP_<INTENT> (uppercased, non-alnum→_) → caps.intent_caps[intent] (a {intent: usd} map in config).
    None means no per-intent cap (the global daily/monthly + RT caps still apply). This is what turns 'budget_usd only
    inside bulk_delegate' into a control every metered caller is subject to."""
    scoped = scoped_intent_authorizations(intent)
    if scoped:
        return min(entry[0] for entry in scoped)
    if not intent:
        return None
    env = os.getenv("GATE_INTENT_CAP_" + "".join(c if c.isalnum() else "_" for c in intent).upper())
    if env is not None:
        try:
            return float(env)
        except ValueError:
            return None
    v = (_cfg_get("caps", "intent_caps", {}) or {}).get(intent)
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def intent_cap_window_s():
    """The rolling window (seconds) over which the per-intent running cap sums ACTUAL spend. Default 24h.
    env $GATE_INTENT_CAP_WINDOW_S → caps.intent_cap_window_s → 86400."""
    v = os.getenv("GATE_INTENT_CAP_WINDOW_S")
    try:
        return int(v) if v is not None else int(_cfg_get("caps", "intent_cap_window_s", 86400))
    except (TypeError, ValueError):
        return 86400


def external_cap():
    """Separate daily $ cap for non-token EXTERNAL spend (MCP/tool calls + external paid APIs). None = NO cap
    (opt-in — external gating does nothing until a cap is set). env GATE_EXTERNAL_DAILY → config.json
    caps.external.daily → None."""
    v = os.getenv("GATE_EXTERNAL_DAILY")
    if v is None:
        v = _cfg_get("caps", "external.daily", None)
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def advisor_model():
    """Model for the advisor's REASONING (insight synthesis + `optimize`). Realtime; capped by caps.meta.
    Configurable: env SPENDGUARD_ADVISOR_MODEL > config.json advisor.model > the built-in default
    (ADVISOR_REASONING_DEFAULT_MODEL — the same constant the advisor.model schema entry declares, so the reader
    and the registry can never drift; the successor the catalog records for its retired opus records)."""
    return os.getenv("SPENDGUARD_ADVISOR_MODEL") or _cfg_get("advisor", "model", ADVISOR_REASONING_DEFAULT_MODEL)


def advisor_judge_catalog_default(*, read_only=False):
    """Read the shipped advisor judge independently of user overrides."""
    from spendguard.store import reference_data

    seed = reference_data.catalog_seed_document(read_only=True)
    return seed["advisor_defaults"]["judge_model"]


def advisor_judge_schema_default():
    """Avoid recovering an interrupted catalog while loading configuration metadata."""
    from spendguard.store import reference_data

    seed = reference_data.catalog_seed_document(read_only=True, allow_pending=True)
    return seed["advisor_defaults"]["judge_model"] if seed is not None else None


def advisor_judge_model(*, read_only=False):
    """Model for BULK quality reconstruction / judging, with environment and config overrides."""

    env_model = os.getenv("SPENDGUARD_ADVISOR_JUDGE_MODEL")
    if env_model:
        return env_model
    configured_model = _cfg_get("advisor", "judge_model", None)
    if configured_model is not None:
        return configured_model
    return advisor_judge_catalog_default(read_only=True) if read_only else advisor_judge_catalog_default()


def advisor_adjudicator_model():
    """Model for the OPUS-tier ADJUDICATOR in the two-tier requirement judge: the screen (advisor_judge_model, Haiku)
    rules the CLEAR calls, and this stronger model rules only the ones the screen flags as NOT confident. Realtime,
    capped by caps.meta. Configurable: env SPENDGUARD_ADVISOR_ADJUDICATOR_MODEL > config.json advisor.adjudicator_model
    > the built-in default (ADVISOR_ADJUDICATOR_DEFAULT_MODEL — the same constant the advisor.adjudicator_model
    schema entry declares, so the reader and the registry can never drift)."""
    return os.getenv("SPENDGUARD_ADVISOR_ADJUDICATOR_MODEL") or _cfg_get(
        "advisor", "adjudicator_model", ADVISOR_ADJUDICATOR_DEFAULT_MODEL)


def recall_model():
    """Model for the AGENTIC RECALL pass (conv.classify_evidence — "is this chunk spend evidence / a cost lesson?").
    A high-volume, simple yes/no classification over the whole corpus, so default to the CHEAPEST capable model:
    RECALL_DEFAULT_MODEL, the catalog's recorded successor to the retired nano default — whole-corpus recall stays
    in the cents, which is what lets it replace the keyword pre-filters everywhere (incl. the old 'free' index
    stages) instead of preserving them. Classifications are cached by content hash, never keyed to the model id,
    so moving the default rewrites no history. Capped by caps.meta. Configurable: env SPENDGUARD_RECALL_MODEL >
    config.json advisor.recall_model > the built-in default (the same constant the advisor.recall_model schema
    entry declares, so the reader and the registry can never drift)."""
    return os.getenv("SPENDGUARD_RECALL_MODEL") or _cfg_get("advisor", "recall_model", RECALL_DEFAULT_MODEL)


def budget_backend():
    return _cfg_get("budget", "backend", "memory")


LEDGER_HOME_ENVIRONMENT_KEY = "SPENDGUARD_HOME"
LEDGER_HOME_EXPANSION_ENVIRONMENT_KEY = "HOME"


def active_spendguard_home():
    """Return the live configured state home, including post-import test isolation."""
    return Path(os.environ.get(LEDGER_HOME_ENVIRONMENT_KEY) or HOME)


def lane_queue_db_path():
    """The lane_queue's OWN database file — deliberately NOT the spend.db money ledger. The queue is transient work
    state (leased/parked/done/failed task rows with large task/result TEXT), not money-of-record; co-locating it in
    spend.db made it 63% of a 4.4GB ledger (2.76GB of queue rows), so every drain's purge ran a multi-GB scan under
    the ledger's write lock, every pre-reconcile snapshot and B2 backup copied 2.76GB of transient data, and the WAL
    could never find a quiet moment to checkpoint (measured 2026-10-08). Its own file isolates all of that from the
    ledger. Config budget.lane_queue_db_path overrides; default HOME/lane_queue.db."""
    p = _cfg_get("budget", "lane_queue_db_path", None)
    return p if p else str(HOME / "lane_queue.db")


@contextlib.contextmanager
def single_instance_lock(name, *, path=None, directory=False):
    """NON-BLOCKING cross-process single-instance (mutex / count-1 semaphore) guard, held for the `with` body.

    flock(LOCK_EX|LOCK_NB) on HOME/<name>.lock: the FIRST process into the body holds it and yields True (proceed);
    a SECOND process finds it held and yields False (do NOT start a duplicate — the caller bails). The OS drops the
    lock when this process exits (flock is bound to the fd), so a crash leaves NO stale lock to reap. Fails closed
    and loudly when locking is unavailable or the lockfile cannot be opened: proceeding without exclusion could
    create two owners while falsely reporting singleton protection.

    This is the SSOT for process-singleton locking (e.g. `spendguard deploy`, whose two concurrent gate runs each
    spawn a full test suite and starve each other's CPU → the flaky-timeout failures). lane_queue's own
    `_acquire_drain_lock` is the same mechanism specialised to the drain; this is the general, reusable form.
    An explicit path locks an existing file without creating it; directory=True opens an existing directory read-only."""
    try:
        import fcntl as _fcntl
    except ImportError as error:
        raise SingleInstanceLockUnavailableError("cross-process singleton locking requires fcntl.flock") from error
    try:
        lock_path = Path(path) if path is not None else HOME / f"{name}.lock"
        flags = os.O_RDONLY if directory else (os.O_RDWR if path is not None else os.O_CREAT | os.O_RDWR)
        fd = os.open(str(lock_path), flags, 0o644)
    except OSError as error:
        raise SingleInstanceLockUnavailableError(
            f"cannot open singleton lockfile: {lock_path}"
        ) from error
    try:
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    except OSError as error:
        try:
            os.close(fd)
        except OSError:
            pass
        if path is not None and error.errno not in (errno.EAGAIN, errno.EACCES):
            raise SingleInstanceLockUnavailableError(f"cannot lock singleton file: {lock_path}") from error
        yield False                                          # another instance holds it → caller must not start a 2nd
        return
    try:
        yield True
    finally:
        try:
            os.close(fd)                                     # closing the fd drops the flock, even on an exception
        except OSError:
            pass


def ssl_context():
    """SSL context that works under bare venvs too (urllib otherwise can't find CA certs on macOS)."""
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def email_config():
    """SMTP/recipient config from ~/.spendguard/email.json, overlaid by env. Secrets stay here
    (gitignored) or in env — never in the repo."""
    import json as _json
    cfg = {}
    p = HOME / "email.json"
    try:
        if p.exists():
            cfg.update(_json.loads(p.read_text()))
    except Exception:
        pass
    for key, env in (("host", "SPENDGUARD_SMTP_HOST"), ("port", "SPENDGUARD_SMTP_PORT"),
                     ("user", "SPENDGUARD_SMTP_USER"), ("password", "SPENDGUARD_SMTP_PASS"),
                     ("from_", "SPENDGUARD_EMAIL_FROM"), ("to", "SPENDGUARD_EMAIL_TO"),
                     ("provider", "SPENDGUARD_EMAIL_PROVIDER"), ("api_key", "SPENDGUARD_RESEND_KEY")):
        v = os.environ.get(env)
        if v:
            cfg[key] = v
    return cfg


def _project_saas():
    """Repo-local SaaS overlay: nearest `.spendguard.json` found walking up from CWD (stop at $HOME / fs root).
    Lets DIFFERENT repos on one machine push to different orgs/teams (e.g. nlp-pipeline→Acme/NLP, vision-pipeline→its org).
    Keep it gitignored — it holds the org/team api_key. Overlays the global saas.json; env still wins."""
    import json as _json
    try:
        d = Path.cwd().resolve()
    except Exception:
        return {}
    home = Path.home().resolve()
    for _ in range(40):
        p = d / ".spendguard.json"
        try:
            if p.exists():
                return _json.loads(p.read_text())
        except Exception:
            return {}
        if d == home or d.parent == d:
            break
        d = d.parent
    return {}


def saas_config():
    """SaaS / team roll-up connection. Precedence: global ~/.spendguard/saas.json < repo-local .spendguard.json
    (so each repo can target its own org/team) < env. Secrets (api_key) stay in those gitignored files or env —
    never the repo source. The key is the identity: the server maps it to user/team/org.
    Returns: enabled(bool), url, api_key, visibility, sync_interval, contributor."""
    import json as _json
    cfg = {}
    p = HOME / "saas.json"
    try:
        if p.exists():
            cfg.update(_json.loads(p.read_text()))
    except Exception:
        pass
    for k, v in _project_saas().items():       # repo-local overlay wins over the global config
        if v is not None and v != "":
            cfg[k] = v
    for key, env in (("enabled", "SPENDGUARD_SAAS"), ("url", "SPENDGUARD_SAAS_URL"),
                     ("api_key", "SPENDGUARD_SAAS_KEY"), ("visibility", "SPENDGUARD_VISIBILITY"),
                     ("sync_interval", "SPENDGUARD_SYNC_INTERVAL"), ("contributor", "SPENDGUARD_CONTRIBUTOR"),
                     ("project", "SPENDGUARD_PROJECT")):
        v = os.environ.get(env)
        if v is not None and v != "":
            cfg[key] = v
    cfg["enabled"] = str(cfg.get("enabled", "")).lower() in ("1", "true", "yes", "y")
    cfg.setdefault("visibility", "private")
    cfg.setdefault("sync_interval", "daily")
    cfg.setdefault("url", "https://llmspendguard.com")   # the only roll-up destination (the hosted aggregator)
    return cfg


def identity_path(): return HOME / "identity.json"


def machine_id():
    """Stable, persisted anonymous contributor id (`usr_<hex>`) for this user/machine — the fallback identity when
    no email is set, so spend is NEVER unattributed and per-user roll-up + billing always have someone to count.
    Generated once, written to ~/.spendguard/identity.json, reused forever. (Replaces the old user@host fallback,
    which leaked the OS username + wasn't a stable id.)"""
    import json as _json
    p = identity_path()
    try:
        if p.exists():
            v = (_json.loads(p.read_text()).get("contributor") or "").strip()
            if v:
                return v
    except Exception:
        pass
    import uuid
    v = "usr_" + uuid.uuid4().hex[:12]
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        p.write_text(_json.dumps({"contributor": v}))
    except Exception:
        pass
    return v


def is_email(s):
    """True if the contributor string is an email (→ it can double as the alert target). Else it's an anonymous id."""
    import re
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", (s or "").strip()))


def saas_path(): return HOME / "saas.json"
def saas_state_path(): return HOME / "saas_state.json"   # last_sync timestamp (not the config; written each sync)


def disabled(): return os.getenv("GATE_DISABLE") == "1" or FLAG.exists()
def allow():    return os.getenv("GATE_ALLOW") == "1"


def api_get(url, headers, timeout=90):
    """Authenticated GET → parsed JSON. The ONE place an HTTP read to a provider happens.

    There were three: resources._get (timeout, context manager, SSL context — correct), report._paged
    (timeout + context manager, NO SSL context) and reconcile_anthropic._get, which passed NO TIMEOUT and
    returned the raw response object for the caller to json.load. That last one is how a provider stall
    becomes a hung reconcile with no error and no output: urlopen without a timeout waits forever, and the
    socket was never closed either, so a paged walk leaked one connection per page.
    """
    import json as _json
    return _json.loads(api_get_text(url, headers, timeout))


PROVIDER_GET_MAX_ATTEMPTS = 3
PROVIDER_GET_BACKOFF_S = 0.25
PROVIDER_GET_READ_SIZE = 65536
PROVIDER_GET_BACKOFF_MULTIPLIER = 2
PROVIDER_GET_MIN_REMAINING_S = 0.001
_PROVIDER_RESOLUTION_LOCK = new_fork_reset_ledger_state(globals(), "_PROVIDER_RESOLUTION_LOCK", threading.Lock)
_PROVIDER_RESOLUTIONS = new_fork_reset_ledger_state(globals(), "_PROVIDER_RESOLUTIONS", dict)


def provider_get_remaining_timeout(deadline, per_operation):
    """Return a socket timeout that cannot extend the request deadline."""
    remaining = deadline - time.monotonic()
    if remaining < PROVIDER_GET_MIN_REMAINING_S:
        raise TimeoutError("provider GET deadline exhausted")
    return min(per_operation, remaining)


def provider_get_resolve_host(host, deadline, per_operation):
    """Resolve with one daemon worker per host, including after caller timeout."""
    import socket

    with _PROVIDER_RESOLUTION_LOCK:
        resolution = _PROVIDER_RESOLUTIONS.get(host)
        if resolution is None:
            resolution = {"done": threading.Event()}
            _PROVIDER_RESOLUTIONS[host] = resolution

            def resolve_provider_host_worker():
                try:
                    resolution["addresses"] = socket.getaddrinfo(host, None, 0, socket.SOCK_STREAM)
                except BaseException as error:
                    resolution["error"] = error
                finally:
                    with _PROVIDER_RESOLUTION_LOCK:
                        resolution["done"].set()
                        del _PROVIDER_RESOLUTIONS[host]

            threading.Thread(target=resolve_provider_host_worker, daemon=True).start()
    if not resolution["done"].wait(provider_get_remaining_timeout(deadline, per_operation)):
        raise TimeoutError("provider GET DNS resolution timed out")
    if "error" in resolution:
        raise resolution["error"]
    return resolution["addresses"]


def provider_get_connect(address, timeout, source_address, *, deadline, per_operation):
    """Connect resolved addresses while spending from the same overall deadline."""
    import socket
    host, port = address
    addresses = provider_get_resolve_host(host, deadline, per_operation)
    last_error = None
    for family, kind, protocol, _, sockaddr in addresses:
        sock = socket.socket(family, kind, protocol)
        try:
            sock.settimeout(provider_get_remaining_timeout(deadline, per_operation))
            if source_address:
                sock.bind(source_address)
            sock.connect((sockaddr[0], port, *sockaddr[2:]))
            sock.settimeout(provider_get_remaining_timeout(deadline, per_operation))
            return sock
        except OSError as error:
            last_error = error
            sock.close()
    if last_error is not None:
        raise last_error
    raise OSError("provider GET DNS returned no addresses")


def provider_get_deadline_socket(sock, deadline, per_operation):
    """Refresh the remaining budget for HTTP headers, proxy tunnels and writes."""
    import io
    import socket

    class ProviderDeadlineRawReader(socket.SocketIO):
        def __init__(self, connection):
            super().__init__(connection, "r")
            connection._io_refs += 1

        def readinto(self, buffer):
            self._sock.settimeout(provider_get_remaining_timeout(deadline, per_operation))
            return super().readinto(buffer)

    class ProviderDeadlineSocket:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def sendall(self, data, *args):
            self.connection.settimeout(provider_get_remaining_timeout(deadline, per_operation))
            return self.connection.sendall(data, *args)

        def makefile(self, mode="r", buffering=None, **kwargs):
            if mode != "rb" or kwargs or buffering not in (None, -1):
                raise ValueError("unsupported provider GET socket file mode")
            return io.BufferedReader(ProviderDeadlineRawReader(self.connection))

    return ProviderDeadlineSocket(sock)


def provider_get_open(request, *, deadline, per_operation, context):
    """Open through request-local handlers; retain urllib proxy and redirect behavior."""
    import functools
    import http.client
    import urllib.request

    def connect_provider_with_deadline(*args):
        sock = provider_get_connect(*args, deadline=deadline, per_operation=per_operation)
        return provider_get_deadline_socket(sock, deadline, per_operation)

    def make_provider_connection(connection_class, *args, **kwargs):
        connection = connection_class(*args, **kwargs)
        connection._create_connection = connect_provider_with_deadline
        return connection

    class ProviderHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(functools.partial(make_provider_connection, http.client.HTTPConnection), req)

    class ProviderHTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            http.client.HTTPConnection.connect(self)
            self.sock.settimeout(provider_get_remaining_timeout(deadline, per_operation))
            server_hostname = self._tunnel_host or self.host
            secure_socket = self._context.wrap_socket(self.sock.connection, server_hostname=server_hostname)
            self.sock = provider_get_deadline_socket(secure_socket, deadline, per_operation)

    class ProviderHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(functools.partial(make_provider_connection, ProviderHTTPSConnection), req,
                                context=context)

    opener = urllib.request.build_opener(ProviderHTTPHandler(), ProviderHTTPSHandler(context=context))
    return opener.open(request, timeout=provider_get_remaining_timeout(deadline, per_operation))


def api_get_text(url, headers, timeout=90):
    """Budget DNS, connection, retries and body reads together."""
    import datetime
    import email.utils
    import random
    import socket
    import ssl
    import sys
    import urllib.error
    import urllib.parse
    import urllib.request

    deadline = time.monotonic() + timeout
    parsed = urllib.parse.urlsplit(url)
    request = urllib.request.Request(url, headers=headers or {})
    for attempt in range(PROVIDER_GET_MAX_ATTEMPTS):
        remaining = deadline - time.monotonic()
        provider_get_remaining_timeout(deadline, timeout)
        try:
            attempt_timeout = remaining / (PROVIDER_GET_MAX_ATTEMPTS - attempt)
            attempt_deadline = min(deadline, time.monotonic() + attempt_timeout)
            with provider_get_open(request, deadline=attempt_deadline, per_operation=attempt_timeout,
                                   context=ssl_context()) as response:
                chunks = []
                while True:
                    remaining = min(deadline, attempt_deadline) - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("provider GET deadline exhausted while reading body")
                    # urllib's HTTPResponse exposes the connected socket here. Refresh its
                    # timeout before every blocking read so progress cannot extend the deadline.
                    raw = getattr(getattr(response, "fp", None), "raw", None)
                    connection = getattr(raw, "_sock", None)
                    if connection is not None:
                        connection.settimeout(remaining)
                    chunk = response.read1(PROVIDER_GET_READ_SIZE) if hasattr(response, "read1") else response.read(PROVIDER_GET_READ_SIZE)
                    if not chunk:
                        return b"".join(chunks).decode()
                    chunks.append(chunk)
        except (urllib.error.URLError, TimeoutError, ConnectionResetError, ssl.SSLEOFError) as error:
            retry_after = 0.0
            if isinstance(error, urllib.error.HTTPError):
                retryable = error.code == 429 or 500 <= error.code < 600
                if error.code == 429 and error.headers:
                    value = error.headers.get("Retry-After")
                    if value:
                        try:
                            retry_after = max(0.0, float(value))
                        except ValueError:
                            try:
                                date = email.utils.parsedate_to_datetime(value)
                                retry_after = max(0.0, (date - datetime.datetime.now(datetime.timezone.utc)).total_seconds())
                            except (TypeError, ValueError, OverflowError):
                                retry_after = 0.0
            else:
                reason = error.reason if isinstance(error, urllib.error.URLError) else error
                retryable = isinstance(reason, (TimeoutError, ConnectionResetError, ssl.SSLEOFError, socket.timeout))
            if not retryable or attempt + 1 >= PROVIDER_GET_MAX_ATTEMPTS:
                raise
            delay = max(retry_after, random.uniform(0, PROVIDER_GET_BACKOFF_S * (PROVIDER_GET_BACKOFF_MULTIPLIER ** attempt)))
            if delay >= deadline - time.monotonic():
                raise
            reported_error = error.reason if isinstance(error, urllib.error.URLError) and not isinstance(error, urllib.error.HTTPError) else error
            print(f"[spendguard] retry provider GET {parsed.hostname} {parsed.path}: {type(reported_error).__name__}",
                  file=sys.stderr, flush=True)
            time.sleep(delay)


import json as _json_mod


def keep_backups_default():
    """Timestamped copies retained per rewritten JSON file (config `safety.keep_backups`, env
    SPENDGUARD_KEEP_BACKUPS). The `<file>~` previous-version backup is unconditional and not counted here."""
    import os as _os
    v = _os.environ.get("SPENDGUARD_KEEP_BACKUPS")
    if v is None:
        v = _cfg_get("safety", "keep_backups", 3)
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 3


def keep_corrupt_default():
    """Quarantined `<file>.corrupt.<stamp>` copies retained PER BASE FILE (config `safety.corrupt_keep`, env
    SPENDGUARD_CORRUPT_KEEP). These are REBUILDABLE caches moved aside on a parse failure (update_json) and kept
    for forensics — but bounded: 142 `resource_state_state.json.corrupt.*` copies had accumulated unpruned
    (2026-10-09). Env wins so a corrupt config.json can never wedge the bound; 0 disables pruning."""
    import os as _os
    v = _os.environ.get("SPENDGUARD_CORRUPT_KEEP")
    if v is None:
        v = _cfg_get("safety", "corrupt_keep", 3)
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 3


def state_path(name):
    """Path of an adapter's state file under HOME. One naming rule, so `chat`, `claudecode`, `codex`,
    `realized` and the rest cannot drift apart on where they keep it."""
    return HOME / f"{name}_state.json"


def load_state(name, default=None):
    """An adapter's persisted state, or `default` if it is missing OR unreadable. Distinguishing those two
    is the caller's business — save_state refuses to overwrite a file it could not read."""
    try:
        return _json_mod.loads(state_path(name).read_text())
    except Exception:
        return dict(default) if isinstance(default, dict) else (default if default is not None else {})


def save_state(name, obj, loud=True, rotate_previous=False):
    """Persist an adapter's state ATOMICALLY. Returns True on success.

    THERE WERE FIVE COPIES OF THIS, three of them byte-identical:

        try:
            config.HOME.mkdir(parents=True, exist_ok=True)
            _state_path().write_text(json.dumps(st, indent=0))
        except Exception:
            pass

    Both halves are wrong. `write_text` is not atomic, so a crash or a full disk mid-write leaves a
    TRUNCATED state file — and these files are read back with a bare `except: return {}`, so the truncation
    presents as "no state" rather than as damage. And `except: pass` means a save that never happened looks
    exactly like one that did. For claudecode that state holds `counted_ids`, the set that stops resume and
    branch replays from counting the same message.id repeatedly; losing it silently re-inflates est-value by
    roughly 2.4x, and nothing anywhere says so.
    """
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        return update_json(state_path(name), lambda d: obj, reason=f"{name} state",
                           quarantine_unparseable=True, rotate_previous=rotate_previous) is not None
    except Exception as e:
        if loud:
            import sys as _sys
            _sys.stderr.write(f"  ⚠ could not save {name} state ({type(e).__name__}: {str(e)[:70]}). The next "
                              f"run will re-read from the last saved watermark, which may double-count.\n")
        return False


def uid(n=16):
    """A short random identifier. callio and learn each carried a byte-identical private copy of this."""
    import uuid
    return uuid.uuid4().hex[:n]


def content_hash(data, length):
    """The ONE content-hash primitive: a stable, truncated SHA-256 hex id of `data` (already-encoded bytes).

    Callers pass BYTES so each keeps its OWN normalization (conv._chash: raw UTF-8 of the text; measurement._meas_sha/
    item_id: \\x00-domain-separated, str()-coerced, errors='replace') — those byte encodings are NOT interchangeable, so
    the shared part is only the sha256+truncate, not the encoding. `length` = hex chars kept, and it is the caller's
    EXPLICIT, fixed choice: changing it RE-KEYS every id built at that length (conv segment hashes, measurement sample/
    reading ids), so check every reader before changing a length. Replaces the two independent truncated-sha256
    implementations conv._chash (20) and measurement.item_id (16) once shared."""
    import hashlib
    return hashlib.sha256(data).hexdigest()[:length]


_WARNED_ONCE = set()
CODEX_LEASE_ACTIVE_ENV = "SPENDGUARD_CODEX_LEASE_ACTIVE"


def warn_once(msg, prefix=""):
    """Print a warning the FIRST time this exact message appears, then never again.

    deid and gate each had their own copy plus their own `_WARNED` set. Two sets means a message crossing
    between them warns twice, and — worse — the reason this pattern exists at all is that an 800-request
    batch warning 800 times is a warning nobody reads. One registry, one line per distinct problem."""
    import sys as _sys
    line = (prefix + msg) if prefix else msg
    if line not in _WARNED_ONCE:
        _WARNED_ONCE.add(line)
        _sys.stderr.write(line + "\n")


CODEX_EXEC_WORK_DIRECTORY_PREFIX = "spendguard-codex-"
TEMPFILE_RANDOM_NAME_LENGTH = 8
TEMPFILE_RANDOM_NAME_CHARACTERS = "abcdefghijklmnopqrstuvwxyz0123456789_"
WORKSPACE_ORIGIN_DATABASE = "workspace-project-origins.sqlite"
WORKSPACE_UNKNOWN_PROJECT = "spendguard-workspaces"


def record_workspace_project_origin(workspace, origin_cwd):
    """Persist a workspace's project before a session can refer to its cwd."""
    import sqlite3
    project = project_of_cwd(origin_cwd, WORKSPACE_UNKNOWN_PROJECT) if origin_cwd else WORKSPACE_UNKNOWN_PROJECT
    identity = os.path.abspath(os.path.expanduser(os.fspath(workspace)))
    HOME.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(HOME / WORKSPACE_ORIGIN_DATABASE)) as connection:
        with connection:
            connection.execute("CREATE TABLE IF NOT EXISTS workspace_origins (path TEXT PRIMARY KEY, project TEXT NOT NULL)")
            connection.execute("INSERT OR REPLACE INTO workspace_origins VALUES (?, ?)", (identity, project))


def _workspace_origin_project(cwd):
    import sqlite3
    database = HOME / WORKSPACE_ORIGIN_DATABASE
    if not database.is_file():
        return None
    path = Path(os.path.abspath(os.path.expanduser(os.fspath(cwd))))
    with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        for ancestor in (path, *path.parents):
            row = connection.execute("SELECT project FROM workspace_origins WHERE path = ?", (str(ancestor),)).fetchone()
            if row:
                return row[0]
    return None


def _legacy_codex_workspace_project(cwd):
    """Recognize the fixed tempfile path created by earlier Codex executions."""
    import tempfile
    root = Path(tempfile.gettempdir()).resolve()
    path = Path(cwd).resolve()
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return None
    if not parts:
        return None
    name = parts[0]
    if not name.startswith(CODEX_EXEC_WORK_DIRECTORY_PREFIX):
        return None
    suffix = name[len(CODEX_EXEC_WORK_DIRECTORY_PREFIX):]
    if (len(suffix) != TEMPFILE_RANDOM_NAME_LENGTH
            or any(character not in TEMPFILE_RANDOM_NAME_CHARACTERS for character in suffix)
            or (root / name / ".git").exists()):
        return None
    return WORKSPACE_UNKNOWN_PROJECT


def project_of_cwd(cwd, default):
    """Bucket a session cwd to its REPO (git-root basename) so subdirs collapse to the repo and match how
    actual-$ is tagged, instead of fragmenting est-value across dozens of cwd names. `default` is the
    adapter's own fallback label — the ONLY thing that differed between claudecode's and codex's copies."""
    import os as _os
    if not cwd:
        return default
    return _workspace_origin_project(cwd) or _legacy_codex_workspace_project(cwd) or git_root_project(cwd) or _os.path.basename(str(cwd).rstrip("/")).lower() or default


# Keep a filesystem reserve before bulk writes. Bytes only: no ambiguous size suffixes.
DISK_GUARD_FLOOR_DEFAULT_BYTES = 5 * 1024 ** 3
DISK_GUARD_FLOOR_ENV = "SPENDGUARD_DISK_GUARD_FLOOR_BYTES"


def disk_guard_floor_bytes():
    """Positive integer reserve; environment overrides config.json disk_guard.floor_bytes."""
    value = os.environ.get(DISK_GUARD_FLOOR_ENV)
    if value is None:
        value = _cfg_get("disk_guard", "floor_bytes", DISK_GUARD_FLOOR_DEFAULT_BYTES)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("disk_guard.floor_bytes must be a positive integer byte count")
    floor = int(value)
    if floor <= 0:
        raise ValueError("disk_guard.floor_bytes must be a positive integer byte count")
    return floor


SPEND_DAILY_ROLLUP_WRITE_TIMEOUT_S = 0.0


def spend_daily_rollup_reporting_timezone():
    """Accounting-day timezone shared with ledger event normalization."""
    return os.environ.get("SPENDGUARD_REPORTING_TZ") or "UTC"


SPEND_DAILY_ROLLUP_AUDIT_INTERVAL_DEFAULT_SECONDS = 3600


def spend_daily_rollup_audit_interval_seconds():
    """Positive maintenance cadence from environment or daily_rollup config."""
    value = os.environ.get("SPENDGUARD_DAILY_ROLLUP_AUDIT_INTERVAL_SECONDS")
    if value is None:
        value = _cfg_get("daily_rollup", "audit_interval_seconds",
                         SPEND_DAILY_ROLLUP_AUDIT_INTERVAL_DEFAULT_SECONDS)
    interval = float(value)
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("daily_rollup.audit_interval_seconds must be positive and finite")
    return interval
