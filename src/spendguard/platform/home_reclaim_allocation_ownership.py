"""Protect owned worktrees and establish filesystem evidence for reclaim.

Open-file evidence is taken again after a candidate is detached.  A failed
listing cannot authorize deletion: the pending path must instead be restored
or retained in the durable journal.  Inode identities supplement paths so a
process holding a hard link is still observed.  The pending-tree check protects
resumption from replacement or modification after the original rename.
"""
import json
import os
from pathlib import Path
import stat
import time

from spendguard.platform.home_reclaim_references import RECLAIM_PENDING_PREFIX, ReclaimReferenceUnknown
from spendguard.platform.home_reclaim_tree_traversal import reclaim_walk_entries
from spendguard.platform.platform_accessors import sqlite_file_identity_or_oserror

RECLAIM_STAT_BLOCK_BYTES = 512
RECLAIM_NANOSECONDS_PER_SECOND = 1_000_000_000
RECLAIM_OTHER_USER_TRAVERSE_BITS = stat.S_IXGRP | stat.S_IXOTH
RECLAIM_LSOF_RESERVE_SECONDS_DEFAULT = 2.0
_reclaim_lsof_peak_seconds = 0.0


def verify_reclaim_private_roots(home):
    """Require a private component in each existing root's resolved path."""
    from spendguard.manage.token_operations import DELEGATE_WORKTREE_DIRECTORY
    from spendguard.platform.home_reclaim_references import (
        _reclaim_local_config_path, _reclaim_owner_locations, reclaim_home_config_value,
    )

    _, executions = _reclaim_owner_locations(home)
    worktrees = _reclaim_local_config_path(
        home, reclaim_home_config_value(home, "delegate", "worktree_root", None),
        DELEGATE_WORKTREE_DIRECTORY, relative_to_home=False,
    )
    for root in (home, executions, worktrees):
        try:
            resolved = root.resolve(strict=True)
        except FileNotFoundError:
            continue
        components = (resolved, *resolved.parents)
        modes = [component.stat().st_mode for component in components]
        if all(mode & RECLAIM_OTHER_USER_TRAVERSE_BITS for mode in modes):
            raise ReclaimReferenceUnknown(f"could not evaluate: home is accessible to other users: {root}")



def reclaim_unlink_pending_tree(pending, journal=None):
    """Remove bottom-up and return credited blocks and any interruption."""
    from spendguard.platform.home_reclaim_handle_walk import reclaim_handle_tree
    from spendguard.platform.home_reclaim_records import reclaim_require_confirmation
    reclaim_require_confirmation(next((entry for entry in journal.entries if entry["pending"] == str(pending)), None) if journal is not None else None)
    try:
        context = getattr(journal, "capture_gate_context", None)
        deadline = context[1].get("_reclaim_deadline_at") if context else None
        return reclaim_handle_tree(pending, True, RECLAIM_STAT_BLOCK_BYTES, journal, deadline_at=deadline)
    except (OSError, ReclaimReferenceUnknown) as error:
        return 0, error


def reclaim_owned_worktree(execution, home):
    """Resolve an execution's associated worktree from its ownership sidecar."""
    from spendguard.manage.token_operations import DELEGATE_WORKTREE_METADATA_FILENAME
    from spendguard.platform.home_reclaim_references import _reclaim_owner_locations

    _, journal = _reclaim_owner_locations(home)
    if execution.parent.resolve() != journal.resolve():
        return None
    sidecar = execution / DELEGATE_WORKTREE_METADATA_FILENAME
    if not sidecar.exists():
        return None
    try:
        worktree = Path(json.loads(sidecar.read_text())["path"]).expanduser().resolve()
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ReclaimReferenceUnknown(f"worktree owner record unavailable: {error}") from error
    return worktree



def reclaim_worktree_retention_reason(path, home, accepted_worktrees):
    worktree = reclaim_owned_worktree(path, home)
    if worktree is not None and worktree not in accepted_worktrees and (
        worktree.exists() or any(p.name.endswith("-" + worktree.name)
                                 for p in worktree.parent.glob(RECLAIM_PENDING_PREFIX + "*"))
    ):
        return "its worktree is retained"
    return None


def reclaim_filter_retained_executions(accepted_by_category, report_categories, reclaim_home, accepted_worktrees):
    refusals = []
    total_bytes = 0
    for category, items in accepted_by_category.items():
        for path, size in list(items):
            try:
                reason = reclaim_worktree_retention_reason(path, reclaim_home, accepted_worktrees)
            except ReclaimReferenceUnknown as error:
                reason = str(error)
                report_categories[category]["could_not_evaluate"] += 1
            if reason:
                items.remove((path, size))
                summary = report_categories[category]
                summary["count"] -= 1
                summary["bytes"] -= size
                summary["eligible_bytes"] -= size
                summary["refused_bytes"] += size
                summary["items"].remove(str(path))
                summary["abandoned_items"] = [item for item in summary.get("abandoned_items", [])
                                              if item["path"] != str(path)]
                summary["abandoned"] = len(summary["abandoned_items"])
                summary["reasons"][reason] = summary["reasons"].get(reason, 0) + 1
                total_bytes -= size
                refusals.append({"path": str(path), "reason": reason})
    return total_bytes, refusals



def reclaim_refusal_detail(error):
    if isinstance(error, OSError):
        return f"could not evaluate filesystem entries: {error}"
    return str(error)


def capture_reclaim_open_paths(executable, *, deadline_at=None, roots=None, metrics=None, minimum_allowance=0.0):
    """Capture this user's open paths once; a failed listing makes every check unknown."""
    import subprocess
    from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown
    from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred
    try:
        timeout = {} if deadline_at is None else {"timeout": max(0.0, deadline_at - time.monotonic())}
        if deadline_at is not None and timeout["timeout"] < minimum_allowance:
            raise ReclaimTickDeferred("open-file listing reserve")
        if deadline_at is not None and not timeout["timeout"]:
            raise ReclaimTickDeferred("open-files snapshot exceeded its allowance")
        listing_started = time.monotonic()
        try:
            if deadline_at is not None:
                timeout["timeout"] = max(0.0, deadline_at - time.monotonic())
                if timeout["timeout"] < minimum_allowance:
                    raise ReclaimTickDeferred("open-file listing reserve")
                if not timeout["timeout"]:
                    raise ReclaimTickDeferred("open-files snapshot exceeded its allowance")
            completed = subprocess.run(
                [executable, "-n", "-P", "-F0ntDi", "-u", str(os.getuid())],
                capture_output=True, check=False, **timeout,
            )
        finally:
            if metrics is not None:
                metrics["lsof_duration_seconds"] = (metrics.get("lsof_duration_seconds", 0.0)
                                                    + time.monotonic() - listing_started)
        if deadline_at is not None and time.monotonic() >= deadline_at:
            raise ReclaimTickDeferred("open-files snapshot exceeded its allowance")
        if completed.returncode or completed.stderr or not completed.stdout:
            return ReclaimReferenceUnknown(f"open-file listing failed or unreadable: exit {completed.returncode}; "
                                           f"{os.fsdecode(completed.stderr)}")
        paths = parse_reclaim_lsof_fields(completed.stdout, roots=roots)
        if deadline_at is not None and time.monotonic() >= deadline_at:
            raise ReclaimTickDeferred("open-files snapshot exceeded its allowance")
        return paths
    except subprocess.TimeoutExpired as error:
        raise ReclaimTickDeferred("open-files snapshot exceeded its allowance") from error
    except ReclaimTickDeferred:
        raise
    except (OSError, UnicodeError, TypeError, AttributeError, ValueError) as error:
        return ReclaimReferenceUnknown(f"open-file listing unavailable: {error}")


def capture_reclaim_budgeted_open_paths(executable, policy):
    """Defer a snapshot that cannot fit its configured or observed reserve."""
    from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred
    global _reclaim_lsof_peak_seconds
    deadline = policy.get("_reclaim_deadline_at")
    started = time.monotonic()
    reserve = max(float(policy.get("lsof_reserve_seconds", RECLAIM_LSOF_RESERVE_SECONDS_DEFAULT)),
                  _reclaim_lsof_peak_seconds)
    if deadline is not None and deadline - started < reserve:
        raise ReclaimTickDeferred("open-file listing reserve")
    try:
        options = {"metrics": policy}
        if deadline is not None:
            options["deadline_at"] = deadline
            options["minimum_allowance"] = reserve
        if policy.get("_reclaim_open_roots") is not None:
            options["roots"] = policy["_reclaim_open_roots"]
        return capture_reclaim_open_paths(executable, **options)
    finally:
        duration = time.monotonic() - started
        _reclaim_lsof_peak_seconds = max(_reclaim_lsof_peak_seconds, duration)


def capture_reclaim_journal_open_paths(executable, journal):
    """Use the scheduled deadline for every listing during journal recovery."""
    context = getattr(journal, "capture_gate_context", None)
    return capture_reclaim_budgeted_open_paths(executable, context[1] if context else {})



def parse_reclaim_lsof_fields(output, *, roots=None):
    """Parse complete lsof fields including device and inode identities."""
    from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown
    fields = output.split(b"\0")
    paths = set()
    root_names = None if roots is None else tuple(os.path.normpath(os.fspath(root)) for root in roots)
    readable = False
    device = inode = file_type = None
    for field in fields:
        field = field.lstrip(b"\n")
        if field.startswith(b"f"):
            device = inode = file_type = None
        elif field.startswith(b"t"):
            file_type = field[1:]
        elif field.startswith(b"D"):
            device = int(field[1:], 0)
        elif field.startswith(b"i"):
            inode = int(field[1:])
        elif field.startswith(b"n"):
            name = os.fsdecode(field[1:])
            if os.path.isabs(name):
                readable = True
                if file_type in (b"REG", b"DIR") and (device is None or inode is None):
                    return ReclaimReferenceUnknown("open-file listing lacks file identity")
                normalized = os.path.normpath(name)
                if root_names is None or any(normalized == root or normalized.startswith(root.rstrip(os.sep) + os.sep)
                                             for root in root_names):
                    paths.add(Path(normalized))
                if device is not None and inode is not None:
                    paths.add((sqlite_file_identity_or_oserror(device), sqlite_file_identity_or_oserror(inode)))
    if not readable:
        return ReclaimReferenceUnknown("open-file listing has no readable absolute paths")
    return paths

def check_reclaim_open_paths(path, snapshot):
    """Protect a candidate when any captured open path is inside it."""
    from spendguard.platform.home_reclaim_references import ReclaimReferenceRefusal, ReclaimReferenceUnknown
    if isinstance(snapshot, ReclaimReferenceUnknown):
        raise snapshot
    identities = {(sqlite_file_identity_or_oserror(item[0]), sqlite_file_identity_or_oserror(item[1]))
                  for item in snapshot if isinstance(item, tuple)}
    candidate = path.resolve()
    for opened in snapshot:
        if isinstance(opened, Path) and (opened == candidate or opened.is_relative_to(candidate)):
            raise ReclaimReferenceRefusal(f"open file within candidate: {opened}")
    def raise_reclaim_open_walk_error(error):
        raise error
    entries = [path]
    if path.is_dir() and not path.is_symlink():
        for root, directories, files in reclaim_walk_entries(path, onerror=raise_reclaim_open_walk_error):
            entries.extend(Path(root) / name for name in (*directories, *files))
    for entry in entries:
        info = entry.lstat()
        if (sqlite_file_identity_or_oserror(info.st_dev), sqlite_file_identity_or_oserror(info.st_ino)) in identities:
            raise ReclaimReferenceRefusal(f"open file within candidate: {entry}")

def reclaim_lsof_owner_output(path, executable, refusal_type):
    """Refuse an artifact when lsof reports ownership or an unclean check."""
    import subprocess

    try:
        completed = subprocess.run([executable, str(path)], capture_output=True, text=True, check=False)
    except OSError as error:
        raise refusal_type(f"owner check unavailable for {path}: {error}") from error
    output = "\n".join(part.strip() for part in (completed.stdout, completed.stderr) if part.strip())
    if output:
        raise refusal_type(f"live owner or unclean owner check for {path}: {output}")
    return output


def check_reclaim_owner_and_age(path, category, home, policy, now, refusal_type, *, evidence=None):
    """Check the configured age and ownership evidence for ephemeral units."""
    from spendguard.platform import home_reclaim_references as reclaim_refs
    from spendguard.platform.home_reclaim_abandoned_delegate_jobs import reclaim_delegate_abandonment
    if reclaim_delegate_abandonment(home, path, now, reclaim_refs):
        return
    if category not in policy["ephemeral"]:
        return
    seconds_per_day = 24 * 60 * 60
    cutoff = now.timestamp() - float(policy["ephemeral"][category]["max_age_days"]) * seconds_per_day
    from spendguard.platform.home_reclaim_abandoned_delegate_jobs import reclaim_tree_under_age
    if evidence.under_age if evidence is not None else reclaim_tree_under_age(path, cutoff):
        raise refusal_type("under age bound")




def reclaim_pending_tree_entries(pending):
    """List descendants of the detached object without following links."""
    def walk_error(error):
        raise error
    paths = []
    if pending.is_dir():
        for root, directories, files in reclaim_walk_entries(pending, onerror=walk_error):
            paths.extend(Path(root) / name for name in (*directories, *files))
    return paths


def verify_reclaim_pending_tree(entries, pending: Path):
    from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown
    entry = next((item for item in entries if item["pending"] == str(pending)), None)
    if entry is None:
        raise ReclaimReferenceUnknown("could not evaluate unjournaled pending directory")
    info = pending.lstat()
    birth = getattr(info, "st_birthtime", None)
    if ((info.st_dev, info.st_ino, birth) != (entry["device"], entry["inode"], entry.get("birthtime"))
            or "rename_time_ns" not in entry or not (pending.is_dir() or pending.is_file()) or pending.is_symlink()):
        raise ReclaimReferenceUnknown("could not evaluate: pending removal changed since it was journaled")





def reclaim_pending_block_state(path, journal):
    """Protect the recreated original and identify pending restore retries."""
    from spendguard.platform.home_reclaim_references import RECLAIM_RESTORE_BLOCKED, ReclaimReferenceUnknown
    for entry in journal.entries:
        if entry.get("state") == RECLAIM_RESTORE_BLOCKED:
            if entry["original"] == str(path):
                raise ReclaimReferenceUnknown(f"restore blocked: original path exists: {path}")
            if entry["pending"] == str(path):
                return True
    return False


def reclaim_pending_path_missing(path):
    """Only an explicit absence can finish an unfinished removal."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False

def reclaim_verify_detached_open_paths(pending, journal, executable):
    """Restore a detached candidate whenever current evidence cannot authorize removal."""
    from spendguard.platform.home_reclaim_references import ReclaimReferenceRefusal, ReclaimReferenceUnknown
    from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred
    try:
        check_reclaim_open_paths(pending, capture_reclaim_journal_open_paths(executable, journal))
    except (ReclaimReferenceRefusal, ReclaimReferenceUnknown, ReclaimTickDeferred, OSError) as error:
        unknown = not isinstance(error, ReclaimReferenceRefusal)
        reason = "open-file evidence unavailable" if unknown else "in use"
        original = journal.original_path(pending)
        from spendguard.platform.home_reclaim_references import RECLAIM_RESTORE_BLOCKED
        try:
            from spendguard.platform.home_reclaim_exclusive_rename import reclaim_rename_without_replacement
            reclaim_rename_without_replacement(pending, original)
        except OSError as restore_error:
            journal.set_reclaim_state(pending, RECLAIM_RESTORE_BLOCKED)
            raise ReclaimReferenceUnknown(
                f"restore blocked: original path exists or rename failed: {original}; pending: {pending}: {restore_error}"
            ) from restore_error
        next(entry for entry in journal.entries if entry["pending"] == str(pending))["outcome"] = f"restored: {reason}"
        journal.persist()
        journal.finish(pending)
        if isinstance(error, ReclaimTickDeferred):
            raise error
        exception = ReclaimReferenceUnknown if unknown else ReclaimReferenceRefusal
        raise exception(reason) from error
