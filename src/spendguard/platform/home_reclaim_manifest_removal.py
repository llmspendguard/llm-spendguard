"""Resume confirmed detached tree removal using durable discovery units."""
import os
import sqlite3
from pathlib import Path
import stat
import time

from spendguard.platform.home_reclaim_allocation_ownership import RECLAIM_STAT_BLOCK_BYTES
from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred
from spendguard.platform.home_reclaim_references import RECLAIM_REMOVING, ReclaimReferenceRefusal, ReclaimReferenceUnknown
from spendguard.platform.home_reclaim_walk_manifest import ReclaimWalkManifest
from spendguard.platform.platform_accessors import sqlite_file_identity_or_oserror

def reclaim_manifest_check_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise ReclaimTickDeferred("reclaim deferred: tick deadline")


def reclaim_manifest_check_open_paths(pending, snapshot, manifest):
    if isinstance(snapshot, ReclaimReferenceUnknown):
        raise snapshot
    identities = None
    for opened in snapshot:
        if isinstance(opened, Path):
            if opened == pending or opened.is_relative_to(pending):
                raise ReclaimReferenceRefusal(f"open file within candidate: {opened}")
        else:
            if identities is None:
                identities = manifest.remaining_identities()
            if (sqlite_file_identity_or_oserror(opened[0]), sqlite_file_identity_or_oserror(opened[1])) in identities:
                raise ReclaimReferenceRefusal("open file identity within candidate")


def reclaim_open_manifest_root_parent(home, root):
    """Open each parent beneath the reclaim home without following symlinks."""
    descriptor = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in root.parent.relative_to(home).parts:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def reclaim_manifest_entry_handle(home, manifest, row):
    relative, _, _, _, _, _, _, _, _, parent, _ = row
    if relative == ".":
        return reclaim_open_manifest_root_parent(home, manifest.root), manifest.root.name
    return manifest._open_manifest_directory(parent), Path(relative).name


def reclaim_manifest_verify_entry(row, info):
    _, device, inode, mode, mtime, size, _, _, _, _, _ = row
    if (sqlite_file_identity_or_oserror(info.st_dev), sqlite_file_identity_or_oserror(info.st_ino), stat.S_IFMT(info.st_mode)) != (
            device, inode, stat.S_IFMT(mode)):
        raise OSError("reclaim manifest entry identity changed")
    if not stat.S_ISDIR(mode) and (info.st_mtime_ns, info.st_size) != (mtime, size):
        raise OSError("reclaim manifest entry changed")


def reclaim_manifest_remove_unit(home, manifest, unit, deadline):
    prepared = []
    absent = []
    for row in unit:
        reclaim_manifest_check_deadline(deadline)
        descriptor, name = reclaim_manifest_entry_handle(home, manifest, row)
        try:
            try:
                info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            except FileNotFoundError:
                if not row[-1]:
                    raise
                absent.append(row[0])
                continue
            reclaim_manifest_verify_entry(row, info)
            credit = (info.st_blocks * RECLAIM_STAT_BLOCK_BYTES
                      if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 else 0)
            prepared.append((row, info, credit))
        finally:
            os.close(descriptor)
    reclaim_manifest_check_deadline(deadline)
    if prepared:
        manifest.record_removal_intents([(row[0], info, credit) for row, info, credit in prepared])
    removed = []
    try:
        for row, evidence, _ in prepared:
            reclaim_manifest_check_deadline(deadline)
            descriptor, name = reclaim_manifest_entry_handle(home, manifest, row)
            try:
                info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                reclaim_manifest_verify_entry(row, info)
                if (info.st_nlink, info.st_blocks) != (evidence.st_nlink, evidence.st_blocks):
                    raise OSError("reclaim manifest allocation evidence changed")
                reclaim_manifest_check_deadline(deadline)
                if stat.S_ISDIR(info.st_mode):
                    os.rmdir(name, dir_fd=descriptor)
                else:
                    os.unlink(name, dir_fd=descriptor)
                removed.append(row[0])
            finally:
                os.close(descriptor)
    finally:
        if removed or (absent and (deadline is None or time.monotonic() < deadline)):
            manifest.commit_removal_rows(absent + removed)


def reclaim_resume_confirmed_manifests(home, policy, selected):
    """Drain confirmed pending candidates before ordinary scan and preparation."""
    from spendguard.platform.home_reclaim_mount_snapshot import reclaim_check_mount_boundaries
    from spendguard.platform.home_reclaim_processing import DELEGATE_EXECUTION_CATEGORY, reclaim_finish_deleted_candidate

    journal = policy["_reclaim_journal"]
    deadline = policy["_reclaim_deadline_at"]
    completed = []
    refusals = []
    failures = []
    for entry in list(journal.entries):
        pending = Path(entry["pending"])
        category = entry.get("category")
        if not (entry.get("confirmed") and entry.get("state") == RECLAIM_REMOVING
                and category != DELEGATE_EXECUTION_CATEGORY and pending in selected.get(category, [])):
            continue
        try:
            reclaim_manifest_check_deadline(deadline)
            if policy.get('_reclaim_privacy_error') is not None:
                raise policy['_reclaim_privacy_error']
            journal.verify_pending(pending)
            reclaim_check_mount_boundaries(pending, policy["_reclaim_mount_points"], ReclaimReferenceUnknown)
            cycle = entry.get("walk_cycle")
            if cycle is None:
                cycle = ReclaimWalkManifest.find_for_root(home, pending)
                if cycle is None:
                    manifest = ReclaimWalkManifest.start(home, pending)
                    cycle = manifest.cycle_id
                    manifest.close_reclaim_walk_manifest()
                entry["walk_cycle"] = cycle
                journal.persist()
            manifest = ReclaimWalkManifest.resume(home, cycle, root=pending)
            try:
                while not manifest.discovery_complete():
                    reclaim_manifest_check_deadline(deadline)
                    manifest.list_next_directory()
                reclaim_manifest_check_deadline(deadline)
                reclaim_manifest_check_open_paths(pending, policy["_reclaim_open_paths"], manifest)
                reclaim_manifest_check_deadline(deadline)
                manifest.prepare_removal_accounting()
                while True:
                    reclaim_manifest_check_deadline(deadline)
                    unit = manifest.deletion_units()
                    if not unit:
                        break
                    reclaim_manifest_remove_unit(home, manifest, unit, deadline)
                credited = manifest.removal_credited_bytes()
                _, error, _ = reclaim_finish_deleted_candidate(pending, pending, journal, entry,
                                                                entry.get("registration"), credited)
                if error:
                    raise error
                manifest.discard()
                manifest = None
                selected[category].remove(pending)
                completed.append((category, credited))
            finally:
                if manifest is not None:
                    manifest.close_reclaim_walk_manifest()
        except ReclaimTickDeferred:
            raise
        except (ReclaimReferenceRefusal, ReclaimReferenceUnknown) as error:
            selected[category].remove(pending)
            refusals.append({"path": str(pending), "reason": str(error)})
        except (OSError, ValueError, sqlite3.DatabaseError) as error:
            selected[category].remove(pending)
            failures.append({"path": str(pending), "reason": str(error)})
    return completed, refusals, failures


def reclaim_recover_missing_manifest_roots(home, journal, deadline):
    """Finish a persisted root unlink without losing its accumulated credit."""
    from spendguard.platform.home_reclaim_allocation_ownership import reclaim_pending_path_missing
    from spendguard.platform.home_reclaim_processing import reclaim_finish_deleted_candidate

    completed, failures = [], []
    for entry in list(journal.entries):
        pending = Path(entry["pending"])
        cycle = entry.get("walk_cycle")
        if not (cycle and entry.get("confirmed") and entry.get("state") == RECLAIM_REMOVING
                and reclaim_pending_path_missing(pending)):
            continue
        try:
            reclaim_manifest_check_deadline(deadline)
            manifest = ReclaimWalkManifest.resume(home, cycle)
            try:
                if manifest.root != pending or not manifest.discovery_complete():
                    raise ValueError("missing reclaim root has incomplete evidence")
                unit = manifest.deletion_units()
                if unit:
                    if len(unit) != 1 or unit[0][0] != "." or not unit[0][-1]:
                        raise ValueError("missing reclaim root has remaining entries")
                    manifest.commit_removal_rows(["."])
                credited = manifest.removal_credited_bytes()
                _, error, _ = reclaim_finish_deleted_candidate(pending, pending, journal, entry,
                                                                entry.get("registration"), credited)
                if error:
                    raise error
                manifest.discard()
                manifest = None
                completed.append((entry.get("category"), credited))
            finally:
                if manifest is not None:
                    manifest.close_reclaim_walk_manifest()
        except (OSError, ValueError, sqlite3.DatabaseError) as error:
            failures.append({"path": str(pending), "reason": str(error)})
    return completed, failures
