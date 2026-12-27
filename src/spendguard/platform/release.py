"""The GREEN POINTER: which committed, gate-passing commit the fleet should be serving, and whether THIS
process is behind it.

WHY THIS EXISTS. spendguard's MCP surface runs as a stdio subprocess spawned per Claude session, and the
package is an EDITABLE install — so a FRESH process reads the working tree directly, but a LONG-RUNNING one is
frozen at the code it imported when it spawned. Commit new code and every already-running server keeps serving
the OLD code until it is restarted, with nothing to even show which processes are stale. That is a real
incident, not a hypothetical: seven servers were found each pinned to a different commit, distinguishable only
by reading their process start-times.

THE MODEL (blue/green, reshaped for per-session stdio). A deploy promotes the current git HEAD to the green
pointer at `config.HOME/current_release.json` — but ONLY when the working tree is clean (the code is committed)
and the full gate passes, so "green" (blue/green) == "green" (suite + ruff + name gate). That is the "best" in
"always the latest with the best": the pointer never advances to uncommitted or failing code. Each server
records the SHA it started from; when the pointer moves ahead of it, `stale_vs_green()` is True and the server
hands off to a fresh process at a SAFE point — between requests, nothing in flight (see mcp_server.serve_stdio).

Nothing here decides MEANING — it is a git-SHA comparison and an atomic file write — so there is no LLM and no
regex-as-judgement. The served identity is captured ONCE (the code THIS process is running); the pointer is
read live. On any failure (not a git tree, git missing, unreadable pointer) every accessor degrades to
"unknown", which reads as NOT stale — a server whose version cannot be established keeps running rather than
thrashing.
"""
import datetime
import functools
import os
import pathlib
import subprocess
import threading
import warnings
from typing import Optional, TypedDict

from .. import config
from . import platform_accessors as _platform_accessors

GIT_PROBE_TIMEOUT_SECONDS = config.GIT_PROBE_TIMEOUT_SECONDS

# The green pointer lives in the state home (SPENDGUARD_HOME), beside the ledger and caches — resolved live so a
# test's isolated home is honoured. NOT cached at import: the home can be set after this module loads.
POINTER_NAME = "current_release.json"
# A cache prevents repeated probes after the first result but does not serialize
# concurrent cache misses. Hold this lock outside the cache so only one thread
# captures the identity, including a None result, for the lifetime of a process.
# The lock must be replaced after fork: its owning thread may not exist in the child.
_served_identity_lock = threading.RLock()


def _reset_served_identity_lock_after_fork():
    global _served_identity_lock
    _served_identity_lock = threading.RLock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_served_identity_lock_after_fork)


def pointer_path():
    return pathlib.Path(config.HOME) / POINTER_NAME


def _src_root():
    """The directory the package's code is imported FROM (…/src/spendguard/platform). git run here targets the spendguard
    repo whether or not the process's CWD is inside it."""
    return pathlib.Path(__file__).resolve().parent


def _git_src(*args):
    """Run `git <args>` in the src tree; stdout stripped, or None on ANY failure (git missing, not a repo,
    timeout). Never raises — a version probe must not break a caller."""
    try:
        p = subprocess.run(["git", "-C", str(_src_root()), *args],
                           capture_output=True, text=True, timeout=GIT_PROBE_TIMEOUT_SECONDS,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except Exception:
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def _tracked_dirty():
    """True iff a TRACKED file has an uncommitted change. Untracked-only (scratch and ignored outputs)
    does NOT count as dirty: the committed code is what is served. Asking git to omit untracked entries also
    avoids walking large ignored or scratch trees while resolving the first consumer identity."""
    return bool(_git_src("status", "--porcelain", "--untracked-files=no"))


@functools.lru_cache(maxsize=1)
def _cached_served_identity():
    """The commit this process's code was imported from — captured on the FIRST call and FROZEN for the life of
    the process (memoised write-once; there is deliberately NO refresh). The editable install serves the working
    tree, so HEAD is that identity, with a `dirty` flag when tracked files were uncommitted at startup. Returns
    {sha, short, dirty, describe} only for an editable checkout. A wheel's package directory may be inside a
    foreign git repo, where git -C would return that repo's HEAD; a wheel returns None, so version is the only
    signal. Frozen on purpose: re-reading HEAD later would report a checkout that moved AFTER import — code
    this process is NOT running — the exact confusion this module removes. Tests reset it with
    `served_sha.cache_clear()` after stubbing `_git_src`."""
    from .manifest import MANIFEST_EDITABLE_KIND, inspect_current_interpreter_install_kind

    if inspect_current_interpreter_install_kind().get("install_kind") != MANIFEST_EDITABLE_KIND:
        return None
    sha = _git_src("rev-parse", "HEAD")
    if not sha:
        return None
    return {"sha": sha, "short": sha[:7], "dirty": _tracked_dirty(),
            "describe": _git_src("describe", "--tags", "--always", "--dirty") or sha[:7]}



def served_sha():
    """Return the process identity, single-flighting its cached first resolution."""
    with _served_identity_lock:
        return _cached_served_identity()


served_sha.cache_clear = _cached_served_identity.cache_clear

def green_pointer():
    """The current green pointer dict {sha, short, describe, ts, gate, actor}, or None if none has been
    promoted yet / it is unreadable. Read live (never memoised — it is what changes). Never raises."""
    import json
    p = pointer_path()
    try:
        if not p.exists():
            return None
        d = json.loads(p.read_text() or "{}")
        return d if isinstance(d, dict) and d.get("sha") else None
    except Exception:
        return None


def green_ancestry_relation():
    """Return the served commit's mechanical ancestry relation to green, or unknown on git failure."""
    g = green_pointer()
    s = served_sha()
    served = (s or {}).get("sha")
    green = (g or {}).get("sha")
    if not served or not green:
        return "unknown"
    if served == green:
        return "aligned"
    def ancestor_result(ancestor, descendant):
        try:
            result = subprocess.run(["git", "-C", str(_src_root()), "merge-base", "--is-ancestor",
                                     ancestor, descendant], capture_output=True,
                                    timeout=GIT_PROBE_TIMEOUT_SECONDS, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return result.returncode if result.returncode in (0, 1) else None

    behind = ancestor_result(served, green)
    ahead = ancestor_result(green, served)
    if behind is None or ahead is None:
        return "unknown"
    return "behind" if behind == 0 else "ahead" if ahead == 0 else "diverged"


def stale_vs_green():
    """True only when the served commit is an ancestor of a newer green commit."""
    return green_ancestry_relation() == "behind"


class SourceFreshnessVerdict(TypedDict):
    fresh: Optional[bool]
    mode: str
    loaded_sha: Optional[str]
    source_sha: Optional[str]
    reason: str


def live_matches_current_source(*, loaded_sha=None, mode=None) -> SourceFreshnessVerdict:
    """Compare a loaded identity with the source appropriate to its install mode."""
    from .manifest import MANIFEST_EDITABLE_KIND, inspect_current_interpreter_install_kind

    if mode is None:
        mode = inspect_current_interpreter_install_kind().get("install_kind") or "unknown"
    if loaded_sha is None:
        loaded_sha = (served_sha() or {}).get("sha")
    source = (_git_src("rev-parse", "HEAD") if mode == MANIFEST_EDITABLE_KIND
              else (green_pointer() or {}).get("sha"))
    fresh = loaded_sha == source if loaded_sha and source else None
    target = "checkout HEAD" if mode == MANIFEST_EDITABLE_KIND else "green pointer"
    reason = (f"loaded commit matches {target}" if fresh is True else
              f"loaded commit differs from {target}" if fresh is False else
              f"loaded commit or {target} is unknown")
    return {"fresh": fresh, "mode": mode, "loaded_sha": loaded_sha, "source_sha": source, "reason": reason}


def current_respawn_decision():
    """Return the total, traceable install-aware replacement decision for this process."""
    from spendguard.platform._version import __version__
    from .manifest import (MANIFEST_EDITABLE_KIND, MANIFEST_WHEEL_KIND,
                           inspect_current_interpreter_install_kind)
    install = inspect_current_interpreter_install_kind()
    if install.get("install_kind") == MANIFEST_EDITABLE_KIND:
        verdict = live_matches_current_source(mode=MANIFEST_EDITABLE_KIND)
        return {"should_respawn": verdict["fresh"] is False, "install_kind": MANIFEST_EDITABLE_KIND,
                "reason": verdict["reason"], "running_identity": verdict["loaded_sha"],
                "target_identity": verdict["source_sha"], "target_label": "checkout HEAD"}
    if install.get("install_kind") == MANIFEST_WHEEL_KIND:
        installed_version = install.get("wheel_version")
        differs = bool(installed_version and installed_version != __version__)
        return {"should_respawn": differs, "install_kind": MANIFEST_WHEEL_KIND,
                "reason": ("installed wheel differs from the running package" if differs else
                           "running package already matches the installed wheel"),
                "running_version": __version__, "installed_version": installed_version,
                "running_identity": __version__, "target_identity": installed_version,
                "target_label": "installed wheel"}
    return {"should_respawn": False, "install_kind": install.get("install_kind", "unknown"),
            "reason": install.get("verification_error") or "install kind is unresolved"}


def should_respawn():
    """Return whether a replacement process would load newer code without creating an exit loop."""
    return current_respawn_decision()["should_respawn"]


def exit_if_stale(log=None, *, can_exit=None, on_decision=None):
    """SELF-HEAL for a supervised consumer when its install-aware source has changed.

    Exit so the supervisor (launchd KeepAlive, an MCP client, a run loop) respawns it on the current source.
    The one-liner that generalises the MCP
    fleet's auto-respawn to any daemon — call it periodically or between units of work. Returns False when NOT stale
    (so a caller can `if release.exit_if_stale(): ...` defensively); never returns True (it exits first). A daemon that
    is NOT supervised should NOT call this (nothing would restart it); it appears in `fleet.restart_stale`'s warn list
    instead. $0, never raises except the deliberate SystemExit.

    A consumer with concurrent work passes can_exit. That callback owns the
    admission lock and checks its existing active-work record while holding it.
    If work remains, this tick returns without closing admission, so a busy
    stale process can continue to serve. Once idle, the callback closes
    admission before this function exits. Work arriving after that closure
    receives a pre-admission refusal from the consumer's own transport.
    on_decision lets the consumer expose a pending target during the wait.
    Neither callback changes the source freshness decision itself.
    """
    try:
        decision = current_respawn_decision()
        if on_decision is not None:
            on_decision(decision)
        if not decision["should_respawn"]:
            return False
        if can_exit is not None and not can_exit():
            return False
        if log:
            try:
                log("[spendguard] exit_if_stale: running %s, %s is %s — exiting to respawn"
                    % (decision.get("running_identity"), decision.get("target_label"),
                       decision.get("target_identity")))
            except Exception:
                pass
    except Exception:
        return False
    raise SystemExit(0)                               # supervisor respawns on the current source


def promote_release(sha=None, *, describe=None, gate="", actor="deploy", allow_dirty=False):
    """Advance the green pointer to `sha` (default: current HEAD). Refuses a dirty working tree unless
    allow_dirty (the pointer must name COMMITTED code), and refuses a sha git cannot resolve. Does NOT run the
    gate itself — the deploy command orchestrates gate→promote and records its result in `gate`; this is the
    atomic write, through config.update_json (temp+os.replace, `~` + timestamped backups). Returns the written
    dict, or raises ValueError on refusal."""
    if sha is None:
        upstream = _git_src("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
        if not upstream:
            raise ValueError("promote_release: upstream is unknown; cannot verify checkout freshness")
        if _git_src("fetch") is None:
            warnings.warn("promote_release: fetch failed; checking the last known upstream", stacklevel=2)
        behind = _git_src("rev-list", "--count", "HEAD..@{upstream}")
        if behind is None or not behind.isdecimal():
            raise ValueError(f"promote_release: cannot verify freshness against {upstream}")
        if int(behind):
            raise ValueError(f"promote_release: HEAD is behind upstream {upstream} by {behind} commit(s); "
                             "update the checkout before deploying")
        sha = _git_src("rev-parse", "HEAD")
    if not sha:
        raise ValueError("promote_release: no git HEAD to promote (is this a git checkout?)")
    full = _git_src("rev-parse", f"{sha}^{{commit}}")  # peel and prove the revision names an existing commit
    if not full:
        raise ValueError(f"promote_release: git cannot resolve {sha!r}")
    if _tracked_dirty() and not allow_dirty:
        raise ValueError("promote_release: the working tree has uncommitted changes to tracked files — commit "
                         "first so the pointer names committed code, or pass allow_dirty=True deliberately.")
    rec = {"sha": full, "short": full[:7],
           "describe": describe or _git_src("describe", "--tags", "--always", full) or full[:7],
           "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
           "gate": gate, "actor": actor, "host": os.uname().nodename if hasattr(os, "uname") else ""}
    config.update_json(pointer_path(), lambda _cur: rec, reason="deploy")
    return rec


def release_status():
    """One dict for the version tool / doctor / CLI: what THIS process serves, what the green pointer names, and
    whether they diverge — the $0 signal that answers 'is this server running the latest blessed code?'."""
    # A green CI pointer can still lack release acceptance. Query acceptance
    # for that pointer's commit so the operator sees both independent facts.
    s = served_sha()
    g = green_pointer()
    verdict = live_matches_current_source()
    stale = verdict["fresh"] is False
    note = verdict["reason"]
    respawn = current_respawn_decision()
    from .distribution import release_acceptance_state
    return {"served": s, "green": g, "stale": stale, "respawn": respawn,
            "freshness": verdict, "install_kind": verdict["mode"],
            "served_dirty": bool((s or {}).get("dirty")), "pointer_path": str(pointer_path()), "note": note,
            "acceptance": release_acceptance_state((g or {}).get("sha"))}


def converge_deployed_release(*, check=False, roots=None, dry_run=False, settings=None):
    """Release completion/scheduler entry: return the full fail-closed fleet attestation."""
    from .distribution import distribute_fleet
    return distribute_fleet(check=check, roots=roots, dry_run=dry_run, settings=settings)


_platform_accessors.set__tracked_dirty_resolver(lambda *args, **kwargs: _tracked_dirty(*args, **kwargs))
_platform_accessors.set_exit_if_stale_resolver(lambda *args, **kwargs: exit_if_stale(*args, **kwargs))
_platform_accessors.set_green_pointer_resolver(lambda *args, **kwargs: green_pointer(*args, **kwargs))
_platform_accessors.set_release_status_resolver(lambda *args, **kwargs: release_status(*args, **kwargs))
_platform_accessors.set_served_sha_resolver(lambda *args, **kwargs: served_sha(*args, **kwargs))
_platform_accessors.set_should_respawn_resolver(lambda *args, **kwargs: should_respawn(*args, **kwargs))


# Acceptance is part of the release-facing API, but distribution owns wheel
# construction, installation, and attestation. Resolve these names only when
# used: distribution imports release for fleet convergence, so an eager import
# here would create an import cycle during package startup.
# Keep the export list explicit so misspelled release attributes still raise
# AttributeError. The status path above uses the same distribution record
# reader as the tag verifier, so it cannot invent a separate acceptance state.
ACCEPTANCE_DISTRIBUTION_EXPORTS = frozenset(('RELEASE_ACCEPTANCE_DIRECTORY', 'RELEASE_ACCEPTANCE_RECORD_SUFFIX', 'RELEASE_ACCEPTANCE_BEFORE_PUBLISH', 'RELEASE_ACCEPTANCE_AFTER_DEPLOY', 'RELEASE_ACCEPTANCE_LATEST_RECORD', 'release_acceptance_record_directory', 'release_acceptance_state', 'ACCEPTANCE_RESULT_PREFIX', 'ACCEPTANCE_ENVIRONMENT_PREFIX', 'ACCEPTANCE_CONTENT_DIGEST_FILE_CHARACTERS', 'ACCEPTANCE_TAG_MESSAGE_SUFFIX', 'ACCEPTANCE_PRICE_TOKENS_PER_MILLION', 'ACCEPTANCE_RUNNING_EDGE', 'ACCEPTANCE_WORKER_SOURCE', 'acceptance_rows', 'load_acceptance_promises', 'read_wheel_identity', 'render_acceptance_attestation', 'acceptance_host_facts', 'estimate_acceptance_row', 'schedule_acceptance_rows', 'estimate_release_acceptance', 'run_acceptance_check', 'perform_acceptance_row', 'perform_acceptance_rows', 'check_fleet_is_converged', 'acceptance_record_path', 'write_acceptance_record', 'build_commit_wheel', 'select_acceptance_rows', 'verify_acceptance_attestation', 'run_release_acceptance', 'render_release_acceptance', 'run_release_acceptance_cli'))


def __getattr__(name):
    if name not in ACCEPTANCE_DISTRIBUTION_EXPORTS:
        raise AttributeError(name)
    from . import distribution
    return getattr(distribution, name)
