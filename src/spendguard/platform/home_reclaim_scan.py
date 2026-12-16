"""Scan and account for home reclamation candidates."""
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
import re

from spendguard.platform.home_reclaim_allocation_ownership import reclaim_refusal_detail

RECLAIM_CAPABILITY_SQLITE_SUFFIX = '.sqlite3'
RECLAIM_CLAUDECODE_STATE_MODULE = "claudecode"
RECLAIM_CLAUDECODE_HISTORY_BATCH_SIZE = 32


def report_reclaim_unreviewed_caches(report, home):
    """Account for cache locations outside the selected home's authority."""
    from spendguard.store.configuration import reclaim_owned_capability_catalog_directory
    report['unreviewed'] = scan_reclaim_unreviewed_caches(home)
    if reclaim_owned_capability_catalog_directory(home) is None:
        report['unreviewed_reasons'] = {'capability_catalog': 'outside_reclaimed_home_or_symlink'}


def scan_reclaim_unreviewed_caches(home):
    """Count cache entries whose consumers cannot be proven from deployment records."""
    from spendguard.platform.distribution_user_site import USER_SITE_RUNTIME_SETTING
    from spendguard.platform.home_reclaim_references import reclaim_home_config_value
    from spendguard.store.configuration import (
        CONFIG_JSON, sections,
    )
    from spendguard.store.configuration import reclaim_owned_capability_catalog_directory

    declaration = next(item for item in sections()['distribute'] if item['key'] == USER_SITE_RUNTIME_SETTING)
    runtime_default = home / Path(declaration['default']).relative_to(CONFIG_JSON.parent)
    runtime_root = Path(reclaim_home_config_value(home, 'distribute', USER_SITE_RUNTIME_SETTING,
                                                  runtime_default)).expanduser()
    catalog_root = reclaim_owned_capability_catalog_directory(home)
    roots = {'capability_catalog': catalog_root, 'user_runtimes': runtime_root}
    counts = {}
    for label, root in roots.items():
        if root is None:
            counts[label] = None
            continue
        try:
            root.lstat()
        except FileNotFoundError:
            counts[label] = 0
            continue
        except OSError:
            counts[label] = None
            continue
        try:
            if root.is_symlink() or not root.is_dir():
                counts[label] = None
            elif label == 'capability_catalog':
                counts[label] = sum(1 for path in root.iterdir() if path.suffix == RECLAIM_CAPABILITY_SQLITE_SUFFIX)
            else:
                counts[label] = sum(1 if version.is_symlink() or not version.is_dir()
                                    else sum(1 for _ in version.iterdir()) for version in root.iterdir())
        except OSError:
            counts[label] = None
    return counts


def reclaim_ranked_state_history(home, module, snapshots, keep):
    """Keep the configured generations, or just the rotated Claude Code backup."""
    ordered = sorted(snapshots, key=lambda item: item[0], reverse=True)
    previous = home / f"{module}_state.json~"
    if module == RECLAIM_CLAUDECODE_STATE_MODULE and previous.is_file() and not previous.is_symlink():
        return [path for _stamp, path in ordered[:RECLAIM_CLAUDECODE_HISTORY_BATCH_SIZE]]
    return [path for _stamp, path in ordered[keep:]]


def reclaim_expired_state_snapshots(home, policy, refusal_type, pending=None, snapshot_name=None):
    """Find snapshots outside their configured retention rank."""
    if not policy["enabled"]:
        return []
    grammar = re.compile(str(policy["pattern"]))
    by_module: dict[str, list[tuple[datetime, Path]]] = defaultdict(list)
    for path in home.iterdir():
        if not path.is_file():
            continue
        match = grammar.fullmatch(snapshot_name if path == pending else path.name)
        if match is None:
            continue
        stamp = datetime.strptime(match.group("stamp"), str(policy["timestamp_format"])).replace(tzinfo=timezone.utc)
        by_module[match.group("module")].append((stamp, path))
    keep = int(policy["keep_per_module"])
    if keep < 0:
        raise refusal_type("state snapshot keep count must be non-negative")
    return [path for module, snapshots in by_module.items()
            for path in reclaim_ranked_state_history(home, module, snapshots, keep)]


def scan_reclaim_category_evidence(category, paths, reclaim_home, policy, now, _contained_tree_size,
                          _check_reclaim_candidate, HomeReclaimRefusal, worktree_category):
    """Scan one selected category and distinguish refusals from evaluation errors.

    Every candidate is sized before its eligibility is checked, so the report
    accounts for refused artifacts as well as those selected for removal.
    """
    from spendguard.platform import home_reclaim_references as reclaim_refs
    from spendguard.platform.home_reclaim_references import (
        ReclaimReferenceRefusal, ReclaimReferenceUnknown,
    )
    from spendguard.platform.home_reclaim_abandoned_delegate_jobs import record_reclaim_scan_abandonment
    refusals = []
    accepted: list[tuple[Path, int]] = []
    held_bytes = refused_bytes = could_not_evaluate = 0
    reasons: dict[str, int] = defaultdict(int)
    abandoned_items = []
    for path in paths:
        size = 0
        try:
            from spendguard.platform.home_reclaim_mount_snapshot import reclaim_check_mount_boundaries
            reclaim_check_mount_boundaries(path, policy['_reclaim_mount_points'], HomeReclaimRefusal)
            snapshot_pattern = (str(policy["state_snapshots"]["pattern"]) if category == "state_snapshots"
                                else policy["ephemeral"].get(category, {}).get("file_pattern"))
            size = _contained_tree_size(path, reclaim_home, policy["protection"],
                                        allowed_live_state_pattern=snapshot_pattern,
                                        protect_nested=category in policy["caches"])
            held_bytes += size
            _check_reclaim_candidate(path, category, reclaim_home, policy, now)
            record_reclaim_scan_abandonment(path, reclaim_home, policy, now, worktree_category,
                                            abandoned_items, reclaim_refs)
            accepted.append((path, size))
        except (HomeReclaimRefusal, ReclaimReferenceRefusal, ReclaimReferenceUnknown, OSError) as error:
            detail = reclaim_refusal_detail(error)
            reason = detail.replace(str(path), "<candidate>")
            if isinstance(error, (OSError, ReclaimReferenceUnknown)):
                could_not_evaluate += 1
            else:
                reasons[reason] += 1
            refused_bytes += size
            refusals.append({"path": str(path), "reason": detail})
    category_bytes = sum(size for _path, size in accepted)
    summary = {
        "count": len(accepted), "bytes": category_bytes, "deleted": 0,
        "compacted": 0, "compacted_bytes_before": 0, "compacted_bytes_after": 0,
        "items": [str(path) for path, _size in accepted],
        "held_bytes": held_bytes, "eligible_bytes": category_bytes,
        "refused_bytes": refused_bytes, "reasons": dict(reasons),
        "could_not_evaluate": could_not_evaluate,
        "abandoned": len(abandoned_items), "abandoned_items": abandoned_items,
    }

    return accepted, summary, refusals


# Background-owned gate audit segments. The lock protects the short rename and
# append operations; compression happens outside it.
GATE_AUDIT_SEGMENT_BYTES = 64 * 1024 * 1024
GATE_AUDIT_FIRST_SEGMENT = 1


def gate_audit_lock(path):
    """Lock the stable sidecar, never the inode that rotation renames."""
    import fcntl
    from contextlib import contextmanager

    path = Path(path)

    @contextmanager
    def locked():
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(path) + ".lock", "a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)
    return locked()


def read_gate_audit_records(path):
    """Read a stable snapshot of all retained segments and the live gate log."""
    from contextlib import ExitStack
    import gzip
    import json

    path = Path(path)
    with ExitStack() as opened:
        with gate_audit_lock(path):
            segments = []
            prefix = path.name + "."
            for candidate in path.parent.iterdir():
                suffix = candidate.name.removeprefix(prefix)
                compressed = suffix.endswith(".gz")
                number = suffix.removesuffix(".gz") if compressed else suffix
                if candidate.name.startswith(prefix) and number.isdecimal():
                    segments.append((int(number), compressed, candidate))
            streams = []
            for candidate in [*(item[2] for item in sorted(segments)), path]:
                if candidate.exists():
                    opener = gzip.open if candidate.suffix == ".gz" else open
                    streams.append(opened.enter_context(opener(candidate, "rt", encoding="utf-8")))
        for stream in streams:
            for line in stream:
                yield json.loads(line)


def compact_gate_audit_log(path, max_bytes=GATE_AUDIT_SEGMENT_BYTES):
    """Rotate a bounded live log and resume compression after interruption."""
    import gzip
    import os
    import shutil
    import tempfile

    path = Path(path)
    with gate_audit_lock(path):
        prefix = path.name + "."
        existing = []
        for candidate in path.parent.iterdir():
            suffix = candidate.name.removeprefix(prefix).removesuffix(".gz")
            if candidate.name.startswith(prefix) and suffix.isdecimal():
                existing.append(int(suffix))
        if path.exists() and path.stat().st_size >= max_bytes:
            number = max(existing, default=GATE_AUDIT_FIRST_SEGMENT - 1) + 1
            path.rename(path.with_name(prefix + str(number)))
        pending = [candidate for candidate in path.parent.iterdir()
                   if candidate.name.startswith(prefix)
                   and candidate.name.removeprefix(prefix).isdecimal()]
    for source in pending:
        target = source.with_name(source.name + ".gz")
        with gate_audit_lock(path):
            if target.exists():
                numbers = [int(candidate.name.removeprefix(prefix).removesuffix(".gz"))
                           for candidate in path.parent.iterdir()
                           if candidate.name.startswith(prefix) and
                           candidate.name.removeprefix(prefix).removesuffix(".gz").isdecimal()]
                new_source = path.with_name(prefix + str(max(numbers) + 1))
                source.rename(new_source)
                source = new_source
                target = source.with_name(source.name + ".gz")
        descriptor, temp_name = tempfile.mkstemp(dir=path.parent, prefix=target.name + ".tmp-")
        try:
            with os.fdopen(descriptor, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb") as compressed, source.open("rb") as original:
                shutil.copyfileobj(original, compressed)
            with open(temp_name, "rb") as durable:
                os.fsync(durable.fileno())
            with gzip.open(temp_name, "rb") as verified, source.open("rb") as original:
                while True:
                    original_chunk = original.read(shutil.COPY_BUFSIZE)
                    if verified.read(shutil.COPY_BUFSIZE) != original_chunk:
                        raise OSError("gate audit compression verification failed")
                    if not original_chunk:
                        break
            with gate_audit_lock(path):
                os.link(temp_name, target)
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                    source.unlink()
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)


GATE_AUDIT_MIGRATION_BATCH = 100


def migrate_legacy_submission_audits(home, batch_size=GATE_AUDIT_MIGRATION_BATCH):
    """Atomically move one batch, refusing any destination collision."""
    import os
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY, SUBMISSION_AUDIT_SUFFIX
    from spendguard.platform.home_reclaim_exclusive_rename import reclaim_rename_without_replacement

    home = Path(home)
    target = home / SUBMISSION_AUDIT_DIRECTORY
    moved = 0
    with os.scandir(home) as entries:
        for entry in entries:
            if moved >= batch_size:
                break
            if not entry.name.endswith(SUBMISSION_AUDIT_SUFFIX) or not entry.is_file(follow_symlinks=False):
                continue
            target.mkdir(exist_ok=True)
            source = Path(entry.path)
            destination = target / entry.name
            try:
                reclaim_rename_without_replacement(source, destination)
            except FileExistsError as error:
                raise FileExistsError(f"legacy submission audit destination collision: {destination}") from error
            moved += 1
    return moved
