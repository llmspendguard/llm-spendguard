"""Record-backed retirement of obsolete user-site installations.

Ownership threat model: defend against other users and accidental collisions in
shared locations. Spendguard's private home and a current-uid-owned probe-cache
namespace that is not group- or world-writable are trusted. Deliberate forgery
by the same uid inside those namespaces is outside the model; legacy state
there may be adopted by owner, mode, and containment.
"""
from __future__ import annotations


import csv
import contextlib
import ctypes
import difflib
import getpass
import errno
import fcntl
import hashlib
from email.parser import Parser
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import struct
import sys
import tempfile
import time
import uuid

from .platform_accessors import USER_SITE_DISTRIBUTION_NAME

USER_SITE_PROBE = "import json,site,sysconfig;print(json.dumps({'site':site.getusersitepackages(),'stdlib':sysconfig.get_path('stdlib')}))"
EXTERNALLY_MANAGED_MARKER = 'EXTERNALLY-MANAGED'
USER_SITE_AUDIT_FILENAME = 'audit.json'
USER_SITE_STAGING_PREFIX = '.user-site-staging-'
USER_SITE_IDENTITY_PREFIX = '.user-site-identity-'
USER_SITE_FINAL_PREFIX = 'user-site-'
USER_SITE_REMOVAL_AUDIT_FILENAME = 'removal-audit.jsonl'
USER_SITE_INTENT_JOURNAL_FILENAME = 'staging-intents.jsonl'
USER_SITE_QUARANTINE_SETTING = 'user_site_quarantine_root'
USER_SITE_CONFLICT_DIRECTORY = 'restore-conflicts'
USER_SITE_CONFLICT_DIFF_BYTES = 1024 * 1024
USER_SITE_RUNTIME_SETTING = 'user_site_runtime_root'
USER_SITE_BACKUP_RETENTION_SETTING = 'user_site_backup_retention_count'
USER_SITE_RESTORE_TEMP_PREFIX = '.spendguard-restore-'
COLLECTION_STAGE_PREFIX = '.spendguard-collection-'
USER_SITE_RESTORE_PAYLOAD_NAME = 'payload'
USER_SITE_OWNERSHIP_MARKER = '.spendguard-ownership.json'
USER_SITE_ROOT_MARKER = '.spendguard-quarantine-root.json'
USER_SITE_ROOT_MODE = 0o700
USER_SITE_UNSAFE_MODE = 0o022
USER_SITE_CONFLICT_PREFIX = 'conflict-'
USER_SITE_RENAME_EXCL = 0x00000004
USER_SITE_RENAME_NOREPLACE = 1
USER_SITE_AT_FDCWD = -100
USER_SITE_STATX_BTIME = 0x0800
USER_SITE_STATX_NOFOLLOW = 0x0100
USER_SITE_STATX_BUFFER_BYTES = 256
USER_SITE_STATX_BTIME_OFFSET = 80
USER_SITE_NANOSECONDS_PER_SECOND = 1_000_000_000


_USER_SITE_LOCK_FILENAME = '.spendguard-user-site.lock'


from .platform_accessors import resolve_lock_distribution_user_site_processes as lock_distribution_user_site_processes  # noqa: F401


def distribution_clean_environment():
    """Prevent the caller's PYTHONPATH from disguising the target installation."""
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    return environment


def probe_distribution_user_site(python, timeout):
    """Read paths from the target itself, without executing its startup hooks."""
    result = subprocess.run([python, '-S', '-c', USER_SITE_PROBE], capture_output=True,
                            text=True, check=True, timeout=timeout)
    paths = json.loads(result.stdout)
    paths['externally_managed'] = (Path(paths['stdlib']) / EXTERNALLY_MANAGED_MARKER).is_file()
    return paths


def distribution_record_contains_package_artifact(relative, distribution_name):
    """Match only package files and editable loaders belonging to the declared project."""
    normalized = distribution_name.replace('-', '_').replace('.', '_')
    return ((distribution_name == USER_SITE_DISTRIBUTION_NAME and relative.parts[0] == 'spendguard')
            or (len(relative.parts) == 1 and
                (relative.name.startswith(f'__editable__.{normalized}-') and relative.suffix == '.pth'
                 or relative.name.startswith(f'__editable___{normalized}_') and relative.name.endswith('_finder.py'))))


def recorded_distribution_user_artifacts(site, distribution_name=USER_SITE_DISTRIBUTION_NAME):
    """Identify only records owned by exact distribution metadata, confined to the site."""
    site = Path(site)
    owned = set()
    if not site.is_dir():
        return []
    for metadata in site.glob('*.dist-info'):
        metadata_file = metadata / 'METADATA'
        record = metadata / 'RECORD'
        if not metadata_file.is_file() or not record.is_file():
            continue
        name = Parser().parsestr(metadata_file.read_text()).get('Name', '')
        if name.lower().replace('_', '-').replace('.', '-') != distribution_name.lower().replace('_', '-').replace('.', '-'):
            continue
        with record.open(newline='') as handle:
            for row in csv.reader(handle):
                if not row:
                    continue
                relative = Path(row[0])
                if relative.is_absolute() or '..' in relative.parts or not relative.parts:
                    continue
                entry = site / relative
                if not entry.resolve().is_relative_to(site.resolve()):
                    raise ValueError(f"user-site RECORD escapes site: {entry}")
                if relative.parts[0] == metadata.name:
                    continue
                if distribution_record_contains_package_artifact(relative, distribution_name):
                    if entry.is_file() or entry.is_symlink():
                        owned.add(entry)
        owned.add(metadata)
    package_initializer = site / "spendguard" / "__init__.py"
    if distribution_name == USER_SITE_DISTRIBUTION_NAME and package_initializer.exists() and package_initializer not in owned:
        raise ValueError(f"user-site package ownership is unproven: {package_initializer}")
    return sorted(owned)


def snapshot_distribution_artifact_tree(paths, site):
    """Capture paths, file hashes, and symlink targets for exact rollback verification."""
    snapshot = {}
    for root in paths:
        if not root.exists() and not root.is_symlink():
            continue
        members = [root, *root.rglob('*')] if root.is_dir() and not root.is_symlink() else [root]
        for member in members:
            name = str(member.relative_to(site))
            if member.is_symlink():
                snapshot[name] = ['symlink', str(member.readlink())]
            elif member.is_dir():
                snapshot[name] = ['directory']
            else:
                snapshot[name] = ['file', hashlib.sha256(member.read_bytes()).hexdigest()]
    return snapshot


def write_distribution_validated_in_place(path, content, destination):
    """Write only to the regular inode observed before opening."""
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as error:
        raise RuntimeError(f'distribution publish ownership gap: {path}: {error}') from error
    with os.fdopen(descriptor, 'w') as handle:
        opened = os.fstat(handle.fileno())
        if (not stat.S_ISREG(opened.st_mode) or
                (opened.st_dev, opened.st_ino) != (destination.st_dev, destination.st_ino)):
            raise RuntimeError(f'distribution publish descriptor identity gap: {path}')
        flags = fcntl.fcntl(handle.fileno(), fcntl.F_GETFL)
        fcntl.fcntl(handle.fileno(), fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
        os.ftruncate(handle.fileno(), 0)
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())


def publish_distribution_private_text(path, content):
    """Publish text while preserving existing ownership and permissions."""
    try:
        destination = path.lstat()
    except FileNotFoundError:
        destination = None
    if destination is not None and not stat.S_ISREG(destination.st_mode):
        raise RuntimeError(f'distribution publish non-regular destination gap: {path}')
    if destination is not None and destination.st_uid != os.geteuid():
        write_distribution_validated_in_place(path, content, destination)
        return
    # Exclusive creation lets the kernel apply umask without changing it.
    temporary = path.parent / f'.{path.name}-{uuid.uuid4().hex}'
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(descriptor, 'w') as handle:
            if destination is not None:
                if os.fstat(handle.fileno()).st_gid != destination.st_gid:
                    try:
                        os.fchown(handle.fileno(), -1, destination.st_gid)
                    except OSError as error:
                        if error.errno != errno.EPERM:
                            raise
                        write_distribution_validated_in_place(path, content, destination)
                        return
            handle.write(content)
            handle.flush()
            # Restore the mode AFTER the write: a non-root write (and a group change) clears set-ID bits.
            if destination is not None:
                os.fchmod(handle.fileno(), stat.S_IMODE(destination.st_mode))
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def append_distribution_private_text(path, content):
    """Serialize private audit updates and reject symlinked destinations."""
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if path.is_symlink():
            raise RuntimeError(f'private audit symlink ownership gap: {path}')
        existing = path.read_text() if path.exists() else ''
        publish_distribution_private_text(path, existing + content)
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def write_distribution_restore_audit(audit, state):
    """Publish each recovery transition atomically so interrupted restores resume."""
    publish_distribution_private_text(audit, json.dumps(state, indent=2))
    descriptor = os.open(audit.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def snapshot_distribution_candidate_paths(site, artifacts):
    """Identify existing fixed-format install targets not already protected by RECORD."""
    owned = set(artifacts)
    candidates = []
    if not site.is_dir():
        return candidates
    for path in site.iterdir():
        if path.name == 'spendguard' and path.is_dir() and not path.is_symlink():
            candidates.extend(member for member in path.rglob('*')
                              if (member.is_file() or member.is_symlink()
                                  or (member.is_dir() and not any(member.iterdir())))
                              and member not in owned)
        elif path.name == 'spendguard' and path.is_symlink():
            candidates.append(path)
        elif (path.name.startswith('__editable__.llm_spendguard-')
              or path.name.startswith('__editable___llm_spendguard_')
              or (path.name.startswith('llm_spendguard-') and path.name.endswith('.dist-info'))):
            if path not in owned:
                candidates.append(path)
    return sorted(candidates)


def distribution_user_owned_roots(site):
    """Enumerate fixed-format names belonging to the distribution and its hook."""
    site = Path(site)
    if not site.is_dir():
        return []
    return sorted(path for path in site.iterdir() if (
        path.name in ('spendguard', 'usercustomize.py')
        or path.name.startswith('__editable__.llm_spendguard-')
        or path.name.startswith('__editable___llm_spendguard_')
        or (path.name.startswith('llm_spendguard-') and path.name.endswith('.dist-info'))))


def quarantine_distribution_restore_conflict(path, quarantine, state, audit):
    """Move a conflicting artifact aside with a durable intent before mutation."""
    relative = str(path.relative_to(Path(state['site'])))
    conflicts = state.setdefault('restore_conflicts', [])
    conflict_root = quarantine / 'restore-conflicts'
    conflict_root.mkdir(exist_ok=True)
    container = Path(tempfile.mkdtemp(prefix=USER_SITE_CONFLICT_PREFIX, dir=conflict_root))
    backup = container / path.name
    entry = {'original': str(path), 'relative': relative,
             'backup': str(backup.relative_to(quarantine))}
    conflicts.append(entry)
    write_distribution_restore_audit(audit, state)
    if path.exists() or path.is_symlink():
        publish_distribution_restore_exclusive(path, backup)
    entry['moved'] = True
    write_distribution_restore_audit(audit, state)


def distribution_conflict_root(quarantine_root):
    """Resolve the configured quarantine directory without creating it."""
    if quarantine_root is None:
        from . import platform_accessors
        quarantine_root = platform_accessors.resolve_distribution_config_value(USER_SITE_QUARANTINE_SETTING)
    return Path(quarantine_root).expanduser()


def distribution_conflict_digest(path):
    """Hash a complete filesystem tree, including names and symlink targets."""
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_file() and not path.is_symlink():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    digest = hashlib.sha256()
    members = [path, *sorted(path.rglob('*'))] if path.is_dir() and not path.is_symlink() else [path]
    for member in members:
        relative = str(member.relative_to(path))
        if member.is_symlink():
            kind, payload = 'symlink', os.fsencode(member.readlink())
        elif member.is_dir():
            kind, payload = 'directory', b''
        elif member.is_file():
            kind, payload = 'file', member.read_bytes()
        else:
            raise RuntimeError(f'unsupported conflict item: {member}')
        for part in (kind.encode(), os.fsencode(relative), payload):
            digest.update(len(part).to_bytes(8, 'big'))
            digest.update(part)
    return digest.hexdigest()


def distribution_conflict_items_locked(root):
    """Match every on-disk conflict to its durable audit entry with staging publication excluded."""
    if not root.exists():
        return []
    if root.is_symlink() or not root.is_dir():
        raise RuntimeError(f'invalid quarantine root: {root}')
    items = []
    for audit in sorted(root.glob(f'*/{USER_SITE_AUDIT_FILENAME}')):
        state = json.loads(audit.read_text())
        conflicts = audit.parent / USER_SITE_CONFLICT_DIRECTORY
        if conflicts.is_symlink() or (conflicts.exists() and not conflicts.is_dir()):
            raise RuntimeError(f'invalid conflict directory: {conflicts}')
        if not conflicts.exists():
            continue
        entries = {str(audit.parent / entry['backup']): entry for entry in state.get('restore_conflicts', [])}
        for container in sorted(conflicts.iterdir()):
            if container.is_symlink() or not container.is_dir():
                raise RuntimeError(f'invalid conflict container: {container}')
            children = list(container.iterdir())
            if len(children) != 1 or str(children[0]) not in entries:
                raise RuntimeError(f'conflict audit mismatch: {container}')
            entry = entries[str(children[0])]
            original = Path(entry['original'])
            site = Path(state['site'])
            if original != site / entry['relative'] or not original.is_relative_to(site) or '..' in Path(entry['relative']).parts:
                raise RuntimeError(f'conflict original path mismatch: {container}')
            items.append((audit, state, entry, children[0]))
    return items


def describe_distribution_conflict(audit, entry, moved):
    """Describe a conflict using filesystem facts and an optional text diff."""
    live = Path(entry['original'])
    live_exists = live.exists() or live.is_symlink()
    if not live_exists:
        classification = 'live-missing'
    elif moved.is_dir() and not moved.is_symlink() and not any(p.is_file() or p.is_symlink() for p in moved.rglob('*')):
        classification = 'empty-tree'
    elif distribution_conflict_digest(live) == distribution_conflict_digest(moved):
        classification = 'identical'
    else:
        classification = 'differs'
    diff = None
    if (live_exists and live.is_file() and moved.is_file() and not live.is_symlink() and not moved.is_symlink()
            and max(live.stat().st_size, moved.stat().st_size) <= USER_SITE_CONFLICT_DIFF_BYTES):
        try:
            live_text = live.read_text().splitlines(keepends=True)
            moved_text = moved.read_text().splitlines(keepends=True)
            diff = ''.join(difflib.unified_diff(live_text, moved_text, fromfile=str(live), tofile=str(moved)))
        except UnicodeDecodeError:
            pass
    size = sum(p.lstat().st_size for p in moved.rglob('*') if not p.is_dir()) if moved.is_dir() and not moved.is_symlink() else moved.lstat().st_size
    return {'id': f'{audit.parent.name}/{moved.parent.name}', 'backup': str(audit.parent),
            'original': str(live), 'moved': str(moved), 'size': size, 'mtime': moved.lstat().st_mtime,
            'live_exists': live_exists, 'classification': classification, 'diff': diff}


def list_distribution_restore_conflicts(quarantine_root=None):
    """List unresolved restore conflicts and their filesystem evidence."""
    root = distribution_conflict_root(quarantine_root)
    if not root.exists():
        return []
    with lock_distribution_quarantine_publication(root):
        return [describe_distribution_conflict(audit, entry, moved)
                for audit, _state, entry, moved in distribution_conflict_items_locked(root)]


def resolve_distribution_restore_conflict(conflict_id, choice, quarantine_root=None):
    """Resolve one restore conflict and record the operator's explicit choice."""
    if choice not in ('keep-live', 'restore-quarantined'):
        raise ValueError(f'unknown conflict resolution choice: {choice}')
    root = distribution_conflict_root(quarantine_root)
    descriptor = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        root_id = verify_distribution_quarantine_root(root, locked=True)
        verify_distribution_quarantine_audits_locked(root, root_id)
        matches = [(audit, state, entry, moved) for audit, state, entry, moved in distribution_conflict_items_locked(root)
                   if f'{audit.parent.name}/{moved.parent.name}' == conflict_id]
        if len(matches) != 1:
            raise ValueError(f'unknown conflict id: {conflict_id}')
        audit, state, entry, moved = matches[0]
        live = Path(entry['original'])
        pending = [record for record in state.get('restore_conflict_resolutions', [])
                   if record.get('id') == conflict_id and record.get('status') == 'pending']
        if pending:
            raise RuntimeError(f'incomplete conflict resolution in {audit}; inspect pending record and its staged path')
        live_hash = distribution_conflict_digest(live)
        moved_hash = distribution_conflict_digest(moved)
        # This record timestamp is persisted.
        resolution = {'id': conflict_id, 'original': str(live), 'choice': choice, 'who': getpass.getuser(),
                      'when': time.time(), 'live_sha256': live_hash, 'quarantined_sha256': moved_hash,
                      'status': 'pending'}
        if choice == 'restore-quarantined' and live_hash is not None:
            resolution['staged_live'] = str(live.parent / f'{USER_SITE_RESTORE_TEMP_PREFIX}{uuid.uuid4().hex}')
        state.setdefault('restore_conflict_resolutions', []).append(resolution)
        write_distribution_restore_audit(audit, state)
        if choice == 'restore-quarantined':
            displaced = Path(resolution['staged_live']) if live_hash is not None else None
            if live_hash is not None:
                publish_distribution_restore_exclusive(live, displaced)
            live.parent.mkdir(parents=True, exist_ok=True)
            try:
                publish_distribution_restore_exclusive(moved, live)
            except BaseException:
                if live_hash is not None:
                    publish_distribution_restore_exclusive(displaced, live)
                raise
            if live_hash is not None:
                if displaced.is_dir() and not displaced.is_symlink():
                    shutil.rmtree(displaced)
                else:
                    displaced.unlink()
        else:
            if moved.is_dir() and not moved.is_symlink():
                shutil.rmtree(moved)
            else:
                moved.unlink()
        moved.parent.rmdir()
        state['restore_conflicts'].remove(entry)
        resolution['status'] = 'resolved'
        write_distribution_restore_audit(audit, state)
        return resolution
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def verify_distribution_quarantine_root(root, *, create=False, locked=False):
    """Authenticate the root before any quarantine mutation or retention."""
    from .host_scheduler_boundary import configured_distribution_quarantine_home

    root = Path(root).expanduser()
    home = configured_distribution_quarantine_home()
    if create:
        root.parent.mkdir(parents=True, exist_ok=True)
    creation_lock = lock_distribution_quarantine_publication(root.parent) if create else contextlib.nullcontext()
    with creation_lock:
        created = False
        if not root.exists() and create:
            try:
                root.mkdir(mode=USER_SITE_ROOT_MODE)
            except FileExistsError:
                pass
            else:
                created = True
        if root.is_symlink() or not root.is_dir():
            raise RuntimeError(f'quarantine root ownership gap: invalid directory: {root}')
        stat = root.stat()
        if stat.st_uid != os.getuid() or stat.st_mode & USER_SITE_UNSAFE_MODE:
            raise RuntimeError(f'quarantine root ownership gap: unsafe owner or mode: {root}')
        lock = contextlib.nullcontext() if locked else lock_distribution_quarantine_publication(root)
        with lock:
            return verify_distribution_quarantine_root_marker(root, home, created)


def verify_distribution_quarantine_root_marker(root, home, created):
    """Authenticate or adopt the marker while quarantine publication is excluded."""
    marker_path = root / USER_SITE_ROOT_MARKER
    adopted = False
    if not marker_path.exists():
        if not created and not root.resolve().is_relative_to(home):
            raise RuntimeError(f'quarantine root ownership gap: missing marker: {root}')
        if not created:
            verify_distribution_legacy_quarantine(root)
        # This record timestamp is persisted.
        marker = {'home': str(home), 'created_at': time.time(), 'root_id': uuid.uuid4().hex}
        with marker_path.open('x') as handle:
            json.dump(marker, handle)
            handle.flush()
            os.fsync(handle.fileno())
        descriptor = os.open(root, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        adopted = not created
    try:
        marker = json.loads(marker_path.read_text())
        valid = (not marker_path.is_symlink() and marker.get('home') == str(home)
                 and isinstance(marker.get('created_at'), (int, float))
                 and uuid.UUID(hex=marker.get('root_id', '')).hex == marker['root_id'])
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        valid = False
    if not valid:
        raise RuntimeError(f'quarantine root ownership gap: invalid marker: {root}')
    if adopted:
        adopt_distribution_quarantine_audits(root, marker['root_id'])
    return marker['root_id']


def verify_distribution_legacy_quarantine(root):
    """Reject conflicting evidence before marking or migrating a legacy root."""
    from spendguard.platform import iter_jsonl_records

    for directory in root.iterdir():
        if (directory.is_dir() and not directory.is_symlink()
                and directory.name.startswith(USER_SITE_STAGING_PREFIX)
                and not (directory / USER_SITE_AUDIT_FILENAME).is_file()):
            raise RuntimeError(f'quarantine staging audit ownership gap: {directory}')
    for audit in root.glob(f'*/{USER_SITE_AUDIT_FILENAME}'):
        try:
            state = json.loads(audit.read_text())
        except (OSError, ValueError) as exc:
            raise RuntimeError(f'quarantine legacy audit gap: {audit}: {exc}') from exc
        if audit.is_symlink() or audit.parent.is_symlink() or 'root_id' in state:
            raise RuntimeError(f'quarantine legacy audit ownership gap: {audit}')
    journal = root / USER_SITE_INTENT_JOURNAL_FILENAME
    if journal.is_symlink():
        raise RuntimeError(f'quarantine legacy intent ownership gap: {journal}')
    if journal.exists():
        for line in iter_jsonl_records(journal.read_text()):
            if 'root_id' in json.loads(line):
                raise RuntimeError(f'quarantine legacy intent ownership gap: {journal}')


def adopt_distribution_quarantine_audits(root, root_id):
    """Bind legacy audits and journal records within the trusted home to the new root."""
    from spendguard.platform import iter_jsonl_records

    for audit in root.glob(f'*/{USER_SITE_AUDIT_FILENAME}'):
        state = json.loads(audit.read_text())
        if 'root_id' not in state:
            state['root_id'] = root_id
            write_distribution_restore_audit(audit, state)
    journal = root / USER_SITE_INTENT_JOURNAL_FILENAME
    if journal.exists():
        events = [json.loads(line) for line in iter_jsonl_records(journal.read_text())]
        for event in events:
            event.setdefault('root_id', root_id)
        publish_distribution_private_text(
            journal, ''.join(json.dumps(event) + '\n' for event in events))


@contextlib.contextmanager
def lock_distribution_quarantine_publication(root):
    """Exclude scans while a staging audit is being published across sites."""
    descriptor = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def verify_distribution_quarantine_audits(root, root_id):
    """Preflight all audited directories before touching any of them."""
    with lock_distribution_quarantine_publication(root):
        verify_distribution_quarantine_audits_locked(root, root_id)


def verify_distribution_quarantine_audits_locked(root, root_id):
    """Inspect audits with staging publication excluded."""
    for directory in root.iterdir():
        if (directory.is_dir() and not directory.is_symlink()
                and directory.name.startswith(USER_SITE_STAGING_PREFIX)
                and not (directory / USER_SITE_AUDIT_FILENAME).is_file()):
            raise RuntimeError(f'quarantine staging audit ownership gap: {directory}')
    for audit in root.glob(f'*/{USER_SITE_AUDIT_FILENAME}'):
        try:
            state = json.loads(audit.read_text())
        except (OSError, ValueError) as exc:
            raise RuntimeError(f'quarantine audit ownership gap: {audit}: {exc}') from exc
        if audit.parent.is_symlink() or audit.is_symlink() or state.get('root_id') != root_id:
            raise RuntimeError(f'quarantine audit root id gap: {audit}')


def append_distribution_staging_intent(root, event):
    """Durably append staging lifecycle evidence before changing the staging path."""
    event['root_id'] = verify_distribution_quarantine_root(root)
    append_distribution_private_text(root / USER_SITE_INTENT_JOURNAL_FILENAME,
                                     json.dumps(event) + '\n')
    descriptor = os.open(root, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def active_distribution_staging_intents(root):
    """Replay the durable intent journal without discarding malformed evidence."""
    from spendguard.platform import iter_jsonl_records

    journal = root / USER_SITE_INTENT_JOURNAL_FILENAME
    active = {}
    if journal.exists():
        for line in iter_jsonl_records(journal.read_text()):
            event = json.loads(line)
            if event.get('root_id') != verify_distribution_quarantine_root(root):
                raise RuntimeError(f'quarantine intent root id gap: {journal}')
            if event['event'] == 'intent':
                active[event['path']] = event
            elif event['event'] == 'retired':
                active.pop(event['path'], None)
            else:
                raise ValueError('unknown staging intent journal event')
    return active


def retire_distribution_staging_intent(root, path):
    append_distribution_staging_intent(root, {'event': 'retired', 'path': str(path)})


def quarantine_distribution_user_artifacts(site, artifacts, quarantine_root):
    """Move proven artifacts to a restorable, audited directory; never delete them."""
    root = Path(quarantine_root).expanduser()
    root_id = verify_distribution_quarantine_root(root, create=True)
    verify_distribution_quarantine_audits(root, root_id)
    site_key = hashlib.sha256(str(Path(site).resolve()).encode()).hexdigest()
    identity = root / (USER_SITE_IDENTITY_PREFIX + site_key)
    try:
        identity.symlink_to(Path(site).resolve(), target_is_directory=True)
    except FileExistsError:
        if not identity.is_symlink() or identity.resolve() != Path(site).resolve():
            raise RuntimeError(f'user-site identity mismatch: {identity}')
    staging = root / (USER_SITE_STAGING_PREFIX + site_key + '-' + uuid.uuid4().hex)
    # This record timestamp is persisted.
    intent = {'event': 'intent', 'path': str(staging), 'site': str(Path(site).resolve()),
              'attempt': staging.name, 'created_at': time.time()}
    append_distribution_staging_intent(root, intent)
    quarantine = staging.with_name(USER_SITE_FINAL_PREFIX + staging.name.removeprefix(USER_SITE_STAGING_PREFIX))
    marker = {'attempt': staging.name, 'site': str(Path(site).resolve())}
    entries = []
    audit = staging / USER_SITE_AUDIT_FILENAME
    hook = Path(site) / 'usercustomize.py'
    hook_backup = quarantine / 'hook-snapshot'
    hook_exists = hook.is_file() or hook.is_symlink()
    state = {'root_id': root_id, 'site': str(site), 'ownership': marker, 'entries': entries, 'hook_exists': hook_exists,
             'restored': False, 'state': 'snapshotting'}
    staging_collision = None
    with lock_distribution_quarantine_publication(root):
        try:
            os.mkdir(staging)
        except FileExistsError as exc:
            staging_collision = exc
        else:
            descriptor = os.open(root, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            with (staging / USER_SITE_OWNERSHIP_MARKER).open('x') as marker_file:
                marker_file.write(json.dumps(marker))
                marker_file.flush()
                os.fsync(marker_file.fileno())
            try:
                write_distribution_restore_audit(audit, state)
            except Exception as exc:
                raise RuntimeError(f'quarantine audit gap: {staging}: {exc}') from exc
            staging.rename(quarantine)
            descriptor = os.open(root, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    if staging_collision is not None:
        retire_distribution_staging_intent(root, staging)
        raise RuntimeError(f'user-site staging destination exists gap: {staging}') from staging_collision
    retire_distribution_staging_intent(root, staging)
    audit = quarantine / USER_SITE_AUDIT_FILENAME
    try:
        if hook_exists:
            shutil.copy2(hook, hook_backup, follow_symlinks=False)
        candidates = snapshot_distribution_candidate_paths(Path(site), artifacts)
        for path in candidates:
            backup = quarantine / path.relative_to(site)
            backup.parent.mkdir(parents=True, exist_ok=True)
            if path.is_dir() and not path.is_symlink():
                shutil.copytree(path, backup, symlinks=True)
            else:
                shutil.copy2(path, backup, follow_symlinks=False)
            entries.append({'original': str(path), 'relative': str(path.relative_to(site)), 'copied': True})
    except Exception as exc:
        exc.args = (f'{exc}; quarantine copy failed; leftover audit: {audit}, state: {state["state"]}',)
        raise
    snapshot = snapshot_distribution_artifact_tree(distribution_user_owned_roots(site), Path(site))
    site_listing = sorted(path.name for path in Path(site).iterdir()) if Path(site).exists() else []
    state.update({'site_listing': site_listing, 'snapshot': snapshot,
                  'snapshot_roots': [str(path) for path in [*artifacts, *candidates]],
                  'state': 'pending'})
    write_distribution_restore_audit(audit, state)
    completed = False
    try:
        for path in artifacts:
            entry = {'original': str(path), 'relative': str(path.relative_to(site))}
            destination = quarantine / entry['relative']
            destination.parent.mkdir(parents=True, exist_ok=True)
            entries.append(entry)
            write_distribution_restore_audit(audit, state)
            shutil.move(entry['original'], destination)
        completed = True
    finally:
        if not completed:
            restore_quarantined_distribution_user_artifacts(quarantine, remove_replacement=False)
    return quarantine


def has_committed_distribution_user_backup(site, quarantine_root):
    """Identify a retained backup for this site without resuming it."""
    root = Path(quarantine_root).expanduser()
    if not root.exists():
        return False
    root_id = verify_distribution_quarantine_root(root)
    with lock_distribution_quarantine_publication(root):
        verify_distribution_quarantine_audits_locked(root, root_id)
        for audit in root.glob(f'*/{USER_SITE_AUDIT_FILENAME}'):
            state = json.loads(audit.read_text())
            if state.get('state') == 'committed' and Path(state['site']).resolve() == Path(site).resolve():
                return True
    return False


def commit_distribution_user_quarantine(quarantine):
    """Retain the verified prior installation as an explicitly committed backup."""
    audit = Path(quarantine) / USER_SITE_AUDIT_FILENAME
    root_id = verify_distribution_quarantine_root(audit.parent.parent)
    verify_distribution_quarantine_audits(audit.parent.parent, root_id)
    state = json.loads(audit.read_text())
    state['state'] = 'committed'
    state['retention'] = 'retained-backup'
    write_distribution_restore_audit(audit, state)



def record_distribution_quarantine_removal(directory, state, reason, resolutions=None):
    """Persist removal intent outside the directory before deleting it."""
    root = directory.parent
    audit = root / USER_SITE_REMOVAL_AUDIT_FILENAME
    append_distribution_private_text(
        audit, json.dumps({'path': str(directory), 'state': state, 'reason': reason,
                           'restore_conflict_resolutions': resolutions or []}) + '\n')
    descriptor = os.open(root, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def prune_committed_distribution_user_backups(quarantine, retention_count):
    """Audit and prune older committed or verified-restored backups for the site."""
    if retention_count < 1:
        raise ValueError('user-site backup retention count must be positive')
    newest = Path(quarantine)
    root_id = verify_distribution_quarantine_root(newest.parent)
    newest_audit = newest / USER_SITE_AUDIT_FILENAME
    newest_state = json.loads(newest_audit.read_text())
    site = Path(newest_state['site']).resolve()
    with lock_distribution_quarantine_publication(newest.parent):
        verify_distribution_quarantine_audits_locked(newest.parent, root_id)
        committed = []
        for audit in newest.parent.glob(f'*/{USER_SITE_AUDIT_FILENAME}'):
            state = json.loads(audit.read_text())
            if (state.get('state') == 'committed' or state.get('restored') is True) and Path(state['site']).resolve() == site:
                committed.append(audit.parent)
    older = sorted((path for path in committed if path != newest),
                   key=lambda path: (path.stat().st_mtime_ns, path.name), reverse=True)
    conflict_gaps = []
    for backup in older[retention_count - 1:]:
        conflicts = backup / 'restore-conflicts'
        if conflicts.is_symlink() or (conflicts.exists() and (not conflicts.is_dir() or any(conflicts.iterdir()))):
            conflict_gaps.append(str(conflicts))
            continue
        event = {'backup': str(backup), 'state': 'pending'}
        newest_state.setdefault('pruned_backups', []).append(event)
        write_distribution_restore_audit(newest_audit, newest_state)
        backup_state = json.loads((backup / USER_SITE_AUDIT_FILENAME).read_text())
        record_distribution_quarantine_removal(backup, backup_state.get('state'), 'retention limit',
                                               backup_state.get('restore_conflict_resolutions'))
        shutil.rmtree(backup)
        event['state'] = 'deleted'
        write_distribution_restore_audit(newest_audit, newest_state)
    if conflict_gaps:
        raise RuntimeError('restore conflicts awaiting operator review; run '
                           '`spendguard release conflicts list`: ' + ', '.join(conflict_gaps))


def distribution_staging_birth_time(directory):
    """Return immutable creation time, or fail closed when the filesystem cannot prove it."""
    stat = directory.stat(follow_symlinks=False)
    if hasattr(stat, 'st_birthtime'):
        return stat.st_birthtime
    if sys.platform != 'linux':
        return None
    libc = ctypes.CDLL(None, use_errno=True)
    if not hasattr(libc, 'statx'):
        return None
    buffer = ctypes.create_string_buffer(USER_SITE_STATX_BUFFER_BYTES)
    result = libc.statx(USER_SITE_AT_FDCWD, os.fsencode(directory), USER_SITE_STATX_NOFOLLOW,
                        USER_SITE_STATX_BTIME, buffer)
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(directory))
    if not struct.unpack_from('=I', buffer.raw)[0] & USER_SITE_STATX_BTIME:
        return None
    seconds, nanoseconds = struct.unpack_from('=qI', buffer.raw, USER_SITE_STATX_BTIME_OFFSET)
    return seconds + nanoseconds / USER_SITE_NANOSECONDS_PER_SECOND


def valid_distribution_staging_ownership(directory, audit, site):
    """Require the creation marker and durable attempt audit to agree."""
    try:
        marker = json.loads((directory / USER_SITE_OWNERSHIP_MARKER).read_text())
        staged_state = json.loads(audit.read_text())
        return (marker == staged_state.get('ownership') and marker.get('attempt') == directory.name
                and marker.get('site') == str(Path(site).resolve()))
    except (OSError, ValueError, TypeError):
        return False


def prune_distribution_quarantine_directories(site, root, intents, eligible, gaps):
    """Inspect and retire eligible directories after ownership preflight."""
    staging_prefix = USER_SITE_STAGING_PREFIX + hashlib.sha256(str(Path(site).resolve()).encode()).hexdigest() + '-'
    for directory in sorted(path for path in root.iterdir() if path.is_dir() and not path.is_symlink()):
        audit = directory / USER_SITE_AUDIT_FILENAME
        if directory.name.startswith(staging_prefix):
            intent = intents.get(str(directory))
            birth_time = distribution_staging_birth_time(directory) if intent is not None else None
            intent_valid = (intent is not None and birth_time is not None and intent['site'] == str(Path(site).resolve())
                            and intent['attempt'] == directory.name
                            and birth_time >= intent['created_at'])
            if not (valid_distribution_staging_ownership(directory, audit, site) or intent_valid):
                gaps.append(f'{directory}: staging ownership gap')
                continue
            record_distribution_quarantine_removal(directory, 'staging', 'incomplete pre-publication snapshot')
            shutil.rmtree(directory)
            descriptor = os.open(root, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            if intent is not None:
                retire_distribution_staging_intent(root, directory)
            continue
        if directory.name.startswith(USER_SITE_STAGING_PREFIX):
            continue
        if not audit.exists():
            size = sum(path.lstat().st_size for path in directory.rglob('*') if path.is_file() or path.is_symlink())
            gaps.append(f'{directory}: {size} bytes; not proven unused')
            continue
        state = json.loads(audit.read_text())
        if Path(state['site']).resolve() != Path(site).resolve():
            continue
        if state.get('state') == 'snapshotting':
            state['retention'] = 'removal-pending: incomplete snapshot; originals untouched'
            write_distribution_restore_audit(audit, state)
            record_distribution_quarantine_removal(directory, state['state'], 'incomplete snapshot; originals untouched')
            shutil.rmtree(directory)
        elif state.get('state') == 'committed' or state.get('restored') is True:
            eligible.append(directory)


def prune_distribution_user_site_backups(site, quarantine_root, retention_count):
    """Enforce retention using the newest restorable backup as the audit anchor."""
    if retention_count < 1:
        raise ValueError('user-site backup retention count must be positive')
    root = Path(quarantine_root).expanduser()
    eligible = []
    if not root.exists():
        return
    root_id = verify_distribution_quarantine_root(root)
    verify_distribution_quarantine_audits(root, root_id)
    gaps = []
    intents = active_distribution_staging_intents(root)
    prune_distribution_quarantine_directories(site, root, intents, eligible, gaps)
    for path, intent in intents.items():
        if intent['site'] == str(Path(site).resolve()) and not Path(path).exists():
            retire_distribution_staging_intent(root, path)
    if eligible:
        newest = max(eligible, key=lambda path: (path.stat().st_mtime_ns, path.name))
        prune_committed_distribution_user_backups(newest, retention_count)
    if gaps:
        raise RuntimeError('legacy quarantine gaps: ' + '; '.join(gaps))

def identify_distribution_restore_temporary_tree(directory):
    """Capture identities of every member, without following symbolic links."""
    members = [directory, *directory.rglob('*')]
    identities = {}
    for member in members:
        stat = member.lstat()
        identities[str(member.relative_to(directory))] = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mode]
    return identities


def clean_distribution_restore_temporaries(state, site, audit):
    """Preflight every leftover before deleting any audited temporary."""
    entries = state.setdefault('restore_temporaries', [])
    recorded = {entry['path']: entry for entry in entries}
    found = {str(path) for path in site.rglob(USER_SITE_RESTORE_TEMP_PREFIX + '*')} if site.exists() else set()
    gaps = []
    for name in sorted(found | set(recorded)):
        path = Path(name)
        entry = recorded.get(name)
        if not path.exists() and not path.is_symlink():
            continue
        if (entry is None or path.is_symlink() or not path.is_dir()
                or identify_distribution_restore_temporary_tree(path) != entry['identity']):
            gaps.append(name)
    if gaps:
        raise RuntimeError('user-site restore temporary ownership gap: ' + ', '.join(gaps))
    for entry in entries:
        path = Path(entry['path'])
        if path.exists():
            shutil.rmtree(path)
    if entries:
        state['restore_temporaries'] = []
        write_distribution_restore_audit(audit, state)


def stage_distribution_restore_payload(source, destination, state, audit):
    """Create an exclusive same-directory staging tree and persist its identity."""
    directory = Path(tempfile.mkdtemp(prefix=USER_SITE_RESTORE_TEMP_PREFIX, dir=destination.parent))
    entry = {'path': str(directory), 'identity': identify_distribution_restore_temporary_tree(directory)}
    state.setdefault('restore_temporaries', []).append(entry)
    write_distribution_restore_audit(audit, state)
    payload = directory / USER_SITE_RESTORE_PAYLOAD_NAME
    if source.is_dir() and not source.is_symlink():
        shutil.copytree(source, payload, symlinks=True)
    else:
        shutil.copy2(source, payload, follow_symlinks=False)
    entry['identity'] = identify_distribution_restore_temporary_tree(directory)
    write_distribution_restore_audit(audit, state)
    return payload, entry


def publish_distribution_restore_exclusive(source, destination, *, allow_hardlink=True):
    """Atomically publish only when the destination does not exist, including directories."""
    libc = ctypes.CDLL(None, use_errno=True)
    source_bytes, destination_bytes = os.fsencode(source), os.fsencode(destination)
    if hasattr(libc, 'renamex_np'):
        result = libc.renamex_np(source_bytes, destination_bytes, USER_SITE_RENAME_EXCL)
    elif hasattr(libc, 'renameat2'):
        result = libc.renameat2(USER_SITE_AT_FDCWD, source_bytes, USER_SITE_AT_FDCWD,
                                destination_bytes, USER_SITE_RENAME_NOREPLACE)
    elif allow_hardlink and (not source.is_dir() or source.is_symlink()):
        try:
            os.link(source, destination, follow_symlinks=False)
        except FileExistsError as exc:
            raise RuntimeError(f'user-site publication destination conflict gap: {destination}') from exc
        source.unlink()
        return
    else:
        raise RuntimeError('user-site exclusive publication unavailable gap')
    if result:
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise RuntimeError(f'user-site publication destination conflict gap: {destination}')
        raise OSError(error, os.strerror(error), str(destination))


def _write_distribution_collection_group(output, item, on_write_failure, *, group_start=None, failed=None, gap=False):
    """Write one complete group or roll it back to its starting offset."""
    custom_id, line = item if on_write_failure else (None, item)
    start = os.lseek(output.fileno(), 0, os.SEEK_CUR) if group_start is None else group_start
    if line is None:
        return 0
    try:
        payload = line.encode('utf-8')
        if output.write(payload) != len(payload):
            raise OSError('short collection staging write')
    except (MemoryError, RecursionError, OverflowError, OSError) as error:
        os.ftruncate(output.fileno(), start)
        os.lseek(output.fileno(), start, os.SEEK_SET)
        if on_write_failure is None or (isinstance(error, OSError) and not gap):
            raise
        if failed is not None:
            failed.append(True)
        line = on_write_failure(custom_id, error, True) if gap else on_write_failure(custom_id, error)
        if line is None:
            return 0
        try:
            payload = line.encode('utf-8')
            if output.write(payload) != len(payload):
                raise OSError('short collection gap staging write')
        except (MemoryError, RecursionError, OverflowError, OSError) as gap_error:
            os.ftruncate(output.fileno(), start)
            os.lseek(output.fileno(), start, os.SEEK_SET)
            on_write_failure(custom_id, gap_error, True)
            return 0
    return line.count('\n')


def _stream_distribution_collection_rows(output, lines, on_write_failure):
    """Stream records and roll back the current ID when its output fails."""
    rows = 0
    previous_id = object()
    group_start = 0
    group_rows = 0
    group_failed = False
    for line in lines:
        if on_write_failure is None:
            rows += _write_distribution_collection_group(output, line, None)
            continue
        custom_id, text, serialization_failed = line
        if custom_id != previous_id:
            previous_id = custom_id
            group_start = os.lseek(output.fileno(), 0, os.SEEK_CUR)
            group_rows = 0
            group_failed = False
        if group_failed:
            continue
        if serialization_failed:
            os.ftruncate(output.fileno(), group_start)
            os.lseek(output.fileno(), group_start, os.SEEK_SET)
            rows -= group_rows
            group_rows = 0
        failed = []
        count = _write_distribution_collection_group(output, (custom_id, text), on_write_failure,
                                                       group_start=group_start, failed=failed, gap=serialization_failed)
        if failed:
            rows -= group_rows
            group_rows = 0
        rows += count
        group_rows += count
        group_failed = serialization_failed or bool(failed)
    return rows


def publish_distribution_stream_exclusive(destination, lines, partial, partial_name_pattern, *, on_write_failure=None):
    """Stage complete lines and retain paid data if writing or publication fails."""
    destination = Path(destination)
    prefix = COLLECTION_STAGE_PREFIX + hashlib.sha256(os.fsencode(destination.name)).hexdigest() + '-'
    directory_fd = os.open(destination.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        try:
            descriptor, temporary = tempfile.mkstemp(dir=destination.parent, prefix=prefix)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            stage_lock = os.dup(descriptor)
        finally:
            fcntl.flock(directory_fd, fcntl.LOCK_UN)
    except BaseException:
        os.close(directory_fd)
        raise
    rows = 0
    published = False
    try:
        with os.fdopen(descriptor, 'wb', buffering=0) as output:
            rows = _stream_distribution_collection_rows(output, lines, on_write_failure)
            output.flush()
            os.fsync(output.fileno())
        os.fsync(directory_fd)
        if any(reason.get('code') == 'INDEX_FAILURE' for reason in partial.get('reasons', [])):
            os.unlink(temporary)
            return None, rows
        if partial.get('state') not in ('COMPLETE', 'INCOMPLETE'):
            raise RuntimeError('Collection verdict missing or invalid; publication refused')
        if partial.get('state') == 'INCOMPLETE':
            destination = destination.with_name(partial_name_pattern.format(name=destination.name, state=partial['state']))
        publish_distribution_restore_exclusive(Path(temporary), destination, allow_hardlink=False)
        published = True
        os.fsync(stage_lock)
        os.fsync(directory_fd)
    except Exception as error:
        if published:
            raise RuntimeError(f'Collection published at {destination}; durability unconfirmed: {error}') from error
        if Path(temporary).exists():
            raise RuntimeError(f'Collection failed; staging file retained at {temporary}: {error}') from error
        raise
    finally:
        os.close(stage_lock)
        os.close(directory_fd)
    return destination, rows


def finish_distribution_restore_temporary(payload, destination, entry, state, audit):
    """Publish the staged object atomically and retire its audited container."""
    publish_distribution_restore_exclusive(payload, destination)
    directory = payload.parent
    entry['identity'] = identify_distribution_restore_temporary_tree(directory)
    write_distribution_restore_audit(audit, state)
    directory.rmdir()
    state['restore_temporaries'].remove(entry)
    write_distribution_restore_audit(audit, state)


def restore_distribution_snapshot_entries(state, quarantine, site, audit):
    """Replay each persisted snapshot entry, preserving conflicting replacements."""
    for entry in reversed(state['entries']):
        if entry.get('restored'):
            continue
        source = quarantine / entry['relative']
        destination = Path(entry['original'])
        if not source.exists() and not source.is_symlink():
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        if (destination.exists() or destination.is_symlink()) and (
                snapshot_distribution_artifact_tree([source], quarantine)
                == snapshot_distribution_artifact_tree([destination], site)):
            entry['restored'] = True
            write_distribution_restore_audit(audit, state)
            continue
        staging, temporary = stage_distribution_restore_payload(source, destination, state, audit)
        if destination.exists() or destination.is_symlink():
            quarantine_distribution_restore_conflict(destination, quarantine, state, audit)
        finish_distribution_restore_temporary(staging, destination, temporary, state, audit)
        entry['restored'] = True
        write_distribution_restore_audit(audit, state)


def restore_distribution_user_hook(state, quarantine, site, audit):
    """Restore the hook only when it differs from its snapshot."""
    hook = site / 'usercustomize.py'
    hook_backup = quarantine / 'hook-snapshot'
    hook_matches = (hook.is_symlink() and hook_backup.is_symlink() and hook.readlink() == hook_backup.readlink()) or (
        hook.is_file() and not hook.is_symlink() and hook_backup.is_file() and not hook_backup.is_symlink()
        and hook.read_bytes() == hook_backup.read_bytes())
    if state.get('hook_exists') and not hook_matches:
        staging, temporary = stage_distribution_restore_payload(quarantine / 'hook-snapshot', hook, state, audit)
        if hook.exists() or hook.is_symlink():
            quarantine_distribution_restore_conflict(hook, quarantine, state, audit)
        finish_distribution_restore_temporary(staging, hook, temporary, state, audit)
    elif not state.get('hook_exists') and (hook.exists() or hook.is_symlink()):
        quarantine_distribution_restore_conflict(hook, quarantine, state, audit)


def restore_quarantined_distribution_user_artifacts(quarantine, *, remove_replacement=True):
    """Restore the snapshot and retire only replacement paths proven by RECORD."""
    quarantine = Path(quarantine)
    audit = quarantine / USER_SITE_AUDIT_FILENAME
    if not audit.exists():
        return
    root_id = verify_distribution_quarantine_root(quarantine.parent)
    verify_distribution_quarantine_audits(quarantine.parent, root_id)
    state = json.loads(audit.read_text())
    if state.get('state') == 'snapshotting':
        raise RuntimeError(f'incomplete snapshot requires retention: {quarantine}')
    if state.get('restored') or state.get('state') == 'committed':
        return
    site = Path(state['site'])
    clean_distribution_restore_temporaries(state, site, audit)
    # Move the entire current owned namespace aside before replaying the snapshot.
    # The intent list is persisted before any move so a killed restore can resume.
    if not state.get('replacement_removed'):
        if 'replacement_paths' not in state:
            state['replacement_paths'] = ([str(path) for path in distribution_user_owned_roots(site)]
                                          if remove_replacement else [])
            write_distribution_restore_audit(audit, state)
        while state['replacement_paths']:
            path = Path(state['replacement_paths'][0])
            quarantine_distribution_restore_conflict(path, quarantine, state, audit)
            state['replacement_paths'].pop(0)
            write_distribution_restore_audit(audit, state)
        state['replacement_removed'] = True
        write_distribution_restore_audit(audit, state)
    restore_distribution_snapshot_entries(state, quarantine, site, audit)
    restore_distribution_user_hook(state, quarantine, site, audit)
    roots = distribution_user_owned_roots(site)
    # Older audits recorded only RECORD-owned paths rather than whole root trees.
    if snapshot_distribution_artifact_tree(roots, site) != state.get('snapshot'):
        raise RuntimeError('user-site restoration snapshot verification failed')
    state['restored'] = True
    write_distribution_restore_audit(audit, state)



USER_RUNTIME_READ_ONLY_MODE = 0o444
USER_RUNTIME_DIRECTORY_READ_ONLY_MODE = 0o555
USER_RUNTIME_DIRECTORY_WRITABLE_MODE = 0o755
USER_RUNTIME_METADATA_SUFFIX = '.dist-info/METADATA'
USER_RUNTIME_RECORD_SUFFIX = '.dist-info/RECORD'
USER_RUNTIME_INSTALLER_METADATA = frozenset({'INSTALLER', 'REQUESTED', 'direct_url.json', 'RECORD'})


def selected_distribution_wheel_payload(wheel, version, *, wheel_content=None):
    """Parse a selected wheel and authenticate every payload against its RECORD."""
    import base64
    import hashlib
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(wheel_content) if wheel_content is not None else wheel) as archive:
        names = archive.namelist()
        metadata_names = [name for name in names if name.endswith(USER_RUNTIME_METADATA_SUFFIX)]
        record_names = [name for name in names if name.endswith(USER_RUNTIME_RECORD_SUFFIX)]
        if len(metadata_names) != 1 or len(record_names) != 1:
            raise ValueError('selected wheel must have exactly one distribution metadata and RECORD')
        metadata = Parser().parsestr(archive.read(metadata_names[0]).decode())
        if metadata.get('Name') != USER_SITE_DISTRIBUTION_NAME or metadata.get('Version') != version:
            raise ValueError('selected wheel distribution/version mismatch')
        rows = list(csv.reader(io.StringIO(archive.read(record_names[0]).decode())))
        if {row[0] for row in rows} != {name for name in names if not name.endswith('/')}:
            raise ValueError('selected wheel RECORD does not cover its entire payload')
        payload = {}
        for name, digest, size in rows:
            relative = Path(name)
            if relative.is_absolute() or '..' in relative.parts:
                raise ValueError(f'selected wheel entry escapes runtime: {name}')
            content = archive.read(name)
            if digest:
                algorithm, encoded = digest.split('=', 1)
                actual = base64.urlsafe_b64encode(hashlib.new(algorithm, content).digest()).rstrip(b'=').decode()
                if actual != encoded or len(content) != int(size):
                    raise ValueError(f'selected wheel RECORD hash mismatch: {name}')
            elif name != record_names[0]:
                raise ValueError(f'selected wheel has unhashed payload: {name}')
            payload[name] = content
        return payload


def verify_selected_distribution_runtime_payload(destination, payload):
    """Reject missing, altered, extra or symlinked runtime payload before injection."""
    entries = list(destination.rglob('*'))
    if destination.is_symlink() or any(entry.is_symlink() for entry in entries):
        raise ValueError('selected runtime contains a symlink')
    actual_files = {str(entry.relative_to(destination)) for entry in entries if entry.is_file()}
    if actual_files != set(payload):
        raise ValueError('selected runtime RECORD file set mismatch')
    for name, content in payload.items():
        if (destination / name).read_bytes() != content:
            raise ValueError(f'selected runtime RECORD mismatch: {name}')


def verify_distribution_runtime_installed_records(destination, selected_payload):
    """Verify all installed files against their distribution RECORD and selected wheel."""
    import base64

    entries = list(destination.rglob('*'))
    if destination.is_symlink() or any(entry.is_symlink() for entry in entries):
        raise ValueError('selected runtime contains a symlink')
    covered = set()
    for record in destination.glob('*.dist-info/RECORD'):
        with record.open(newline='') as handle:
            for name, digest, size in csv.reader(handle):
                relative = Path(name)
                entry = destination / relative
                # pip's target scheme records relocated scripts relative to its temporary scheme.
                parts = relative.parts
                if parts and parts[0] == '..':
                    if len(parts) > 2 and all(part == '..' for part in parts[:-2]) and parts[-2] == 'bin':
                        entry = destination.joinpath(*parts[-2:])
                if not entry.resolve().is_relative_to(destination.resolve()) or not entry.is_file():
                    raise ValueError(f'runtime RECORD entry missing or escapes runtime: {name}')
                installer_metadata = entry.parent == record.parent and entry.name in USER_RUNTIME_INSTALLER_METADATA
                bytecode = entry.suffix == '.pyc' and entry.parent.name == '__pycache__'
                if installer_metadata or bytecode:
                    covered.add(entry.resolve())
                    continue
                if digest:
                    algorithm, encoded = digest.split('=', 1)
                    content = entry.read_bytes()
                    actual = base64.urlsafe_b64encode(hashlib.new(algorithm, content).digest()).rstrip(b'=').decode()
                    if actual != encoded or len(content) != int(size):
                        raise ValueError(f'runtime dependency RECORD hash mismatch: {name}')
                elif entry != record:
                    raise ValueError(f'runtime dependency has unhashed payload: {name}')
                covered.add(entry.resolve())
    if covered != {entry.resolve() for entry in entries if entry.is_file()}:
        raise ValueError('runtime dependency RECORD file set mismatch')
    for name, content in selected_payload.items():
        relative = Path(name)
        if relative.parent.name.endswith('.dist-info') and relative.name in USER_RUNTIME_INSTALLER_METADATA:
            continue  # Installation may rewrite its own metadata.
        if not (destination / name).is_file() or (destination / name).read_bytes() != content:
            raise ValueError(f'selected runtime RECORD mismatch: {name}')


# The one expression that names an interpreter's own runtime. The rollout evaluates it inside each
# interpreter and the installed user hook evaluates it at start-up, so both find the same folder. A
# universal build declares one platform for all its architectures; platform.machine() is the running one.
USER_RUNTIME_INTERPRETER_KEY_MODULES = 'hashlib, json, platform, sys, sysconfig'
USER_RUNTIME_INTERPRETER_KEY_EXPRESSION = (
    'hashlib.sha256(json.dumps([sys.implementation.cache_tag, sysconfig.get_platform(), '
    'sysconfig.get_config_var("SOABI"), platform.machine()]).encode()).hexdigest()')


def own_runtime_hook_lookup_source(runtime):
    """Write the hook lines that find the running interpreter's own runtime of the installed release.

    An interpreter for which none is staged starts from ``runtime``, the one the hook was installed with.
    """
    runtime = Path(runtime)
    release_prefix = str(runtime.with_name(runtime.name.rpartition('-')[0] + '-'))
    return f"""        import {USER_RUNTIME_INTERPRETER_KEY_MODULES}
        _own_runtime = {release_prefix!r} + {USER_RUNTIME_INTERPRETER_KEY_EXPRESSION}
        sys.path.insert(0, _own_runtime if os.path.isdir(_own_runtime) else {str(runtime)!r})
"""


class DistributionRuntimeImportFailure(ValueError):
    """An interpreter ran the isolated import of a staged runtime and could not import it."""

    def __init__(self, detail, runtime):
        self.runtime = Path(runtime)
        super().__init__(f'isolated runtime import failed: {detail}')


def probe_distribution_runtime_imports(python, destination, timeout, *, published=None):
    """Import the selected runtime and its installed top-level packages in isolation.

    A failure names the runtime by its published path, also while its files are still being staged.
    """
    probe = """import importlib, importlib.machinery, importlib.metadata, pathlib, sys
from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.utils import canonicalize_name
root = pathlib.Path(sys.argv[1]).resolve()
sys.path[:] = [str(root)] + [p for p in sys.path if 'site-packages' not in p and 'dist-packages' not in p]
distributions = {canonicalize_name(d.metadata['Name']): d for d in importlib.metadata.distributions(path=[str(root)])}
selected = distributions[canonicalize_name(sys.argv[2])]
for specification in selected.requires or ():
    requirement = Requirement(specification)
    if requirement.marker and not requirement.marker.evaluate({'extra': ''}):
        continue
    dependency = distributions[canonicalize_name(requirement.name)]
    names = dependency.read_text('top_level.txt')
    modules = set(names.split()) if names else set()
    if not modules:
        for item in dependency.files or ():
            parts = item.parts
            if len(parts) == 2 and parts[1] == '__init__.py':
                modules.add(parts[0])
            elif len(parts) == 1 and item.suffix == '.py':
                modules.add(item.stem)
            elif len(parts) > 2 and item.suffix == '.py' and not parts[0].endswith(('.dist-info', '.data')):
                modules.add(parts[0])
            elif len(parts) == 1:
                for suffix in importlib.machinery.EXTENSION_SUFFIXES:
                    if parts[0].endswith(suffix):
                        modules.add(parts[0][:-len(suffix)])
    for module in sorted(modules):
        imported = importlib.import_module(module)
        origin = getattr(imported, '__file__', None)
        locations = [origin] if origin else list(getattr(imported, '__path__', ()))
        if not locations or any(not pathlib.Path(p).resolve().is_relative_to(root) for p in locations):
            raise RuntimeError('runtime import escaped: ' + module)
import spendguard
if not pathlib.Path(spendguard.__file__).resolve().is_relative_to(root):
    raise RuntimeError('spendguard import escaped runtime')
"""
    result = subprocess.run([str(python), '-I', '-s', '-B', '-c', probe, str(destination),
                             USER_SITE_DISTRIBUTION_NAME], capture_output=True, text=True, timeout=timeout,
                            env=distribution_clean_environment())
    if result.returncode:
        raise DistributionRuntimeImportFailure(result.stderr.strip(), published or destination)


def distribution_interpreter_runtime_path(python, runtime_root, version, wheel_digest, timeout):
    """Name an interpreter's own runtime from the build and running architecture it reports."""
    key = subprocess.run([str(python), '-I', '-s', '-B', '-c',
                          f'import {USER_RUNTIME_INTERPRETER_KEY_MODULES}; '
                          f'print({USER_RUNTIME_INTERPRETER_KEY_EXPRESSION})'],
                         capture_output=True, text=True, check=True, timeout=timeout,
                         env=distribution_clean_environment()).stdout.strip()
    return Path(runtime_root).expanduser().resolve() / version / f'{wheel_digest}-{key}'


def probe_staged_distribution_user_runtime(python, runtime_root, version, wheel_digest, timeout):
    """Import an already staged runtime without staging one; None when none is staged for it."""
    release_runtimes = Path(runtime_root).expanduser().resolve() / version
    if next(release_runtimes.glob(f'{wheel_digest}-*'), None) is None:
        return None
    runtime = distribution_interpreter_runtime_path(python, runtime_root, version, wheel_digest, timeout)
    if not runtime.exists():
        return None
    probe_distribution_runtime_imports(python, runtime, timeout)
    return runtime


def prepare_selected_distribution_user_runtime(wheel, version, runtime_root, *, python=None, wheel_cache=None, timeout=None, wheel_content=None, wheel_digest=None):
    """Prepare a verified runtime; target interpreters receive their own cached dependencies."""
    wheel = Path(wheel)
    if wheel_content is None:
        wheel_content = wheel.read_bytes()
    payload = selected_distribution_wheel_payload(wheel, version, wheel_content=wheel_content)
    if wheel_digest is None:
        wheel_digest = hashlib.sha256(wheel_content).hexdigest()
    destination = Path(runtime_root).expanduser().resolve() / version / wheel_digest
    if python is not None:
        destination = distribution_interpreter_runtime_path(python, runtime_root, version, wheel_digest, timeout)
        if wheel_cache is None:
            raise ValueError('runtime dependency wheel cache is required for target interpreter')
    if any(parent.is_symlink() for parent in (destination, *destination.parents)):
        raise ValueError('selected runtime path contains a symlink')
    if destination.exists():
        if python is None:
            verify_selected_distribution_runtime_payload(destination, payload)
        else:
            verify_distribution_runtime_installed_records(destination, payload)
            probe_distribution_runtime_imports(python, destination, timeout)
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='selected-wheel-', dir=destination.parent))
    try:
        if python is None:
            for name, content in payload.items():
                entry = staging / name
                entry.parent.mkdir(parents=True, exist_ok=True)
                entry.write_bytes(content)
        else:
            result = subprocess.run([str(python), '-I', '-B', '-m', 'pip', '--isolated', 'install', '--target', str(staging),
                                     '--no-index', '--find-links', str(wheel_cache), '--only-binary', ':all:',
                                     '--no-compile', '--no-warn-script-location', str(wheel)], capture_output=True,
                                    text=True, timeout=timeout, env=distribution_clean_environment())
            if result.returncode:
                raise ValueError(f'runtime dependency wheel cache cannot satisfy selected distribution: {result.stderr.strip()}')
            verify_distribution_runtime_installed_records(staging, payload)
            probe_distribution_runtime_imports(python, staging, timeout, published=destination)
        for entry in staging.rglob('*'):
            if entry.is_file():
                entry.chmod(USER_RUNTIME_READ_ONLY_MODE)
            elif entry.is_dir():
                entry.chmod(USER_RUNTIME_DIRECTORY_READ_ONLY_MODE)
        staging.chmod(USER_RUNTIME_DIRECTORY_READ_ONLY_MODE)
        try:
            staging.rename(destination)
        except OSError:
            if not destination.exists():
                raise
            if python is None:
                verify_selected_distribution_runtime_payload(destination, payload)
            else:
                verify_distribution_runtime_installed_records(destination, payload)
                probe_distribution_runtime_imports(python, destination, timeout)
    finally:
        if staging.exists():
            for directory in staging.rglob('*'):
                if directory.is_dir():
                    directory.chmod(USER_RUNTIME_DIRECTORY_WRITABLE_MODE)
            staging.chmod(USER_RUNTIME_DIRECTORY_WRITABLE_MODE)
            shutil.rmtree(staging)
    return destination


def install_selected_distribution_user_hook(python, wheel, version, runtime_root, installer, timeout, *, wheel_cache=None, wheel_content=None, wheel_digest=None):
    """Arm a base interpreter with verified selected-wheel code, never orchestrator code."""
    runtime = prepare_selected_distribution_user_runtime(
        wheel, version, runtime_root, python=python if wheel_cache is not None else None,
        wheel_cache=wheel_cache, timeout=timeout, wheel_content=wheel_content, wheel_digest=wheel_digest)
    code = installer(str(runtime), user=True, python=python, install_pkg=False, probe_timeout=timeout,
                     own_runtime=wheel_cache is not None)
    if code:
        return code
    probe = """import json,sys,spendguard
from pathlib import Path
from importlib.metadata import distribution
spendguard.require()
print(json.dumps({'version':spendguard.__version__,'file':spendguard.__file__,
                  'record':distribution('llm-spendguard').read_text('RECORD')}))
"""
    result = subprocess.run([python, '-c', probe], capture_output=True, text=True, check=True, timeout=timeout)
    identity = json.loads(result.stdout)
    selected = [path for path in runtime.glob('*.dist-info')
                if Parser().parsestr((path / 'METADATA').read_text()).get('Name') == USER_SITE_DISTRIBUTION_NAME]
    if (len(selected) != 1 or identity['version'] != version or not Path(identity['file']).is_relative_to(runtime)
            or identity['record'] != (selected[0] / 'RECORD').read_text()):
        raise ValueError('armed interpreter selected-wheel version/RECORD identity mismatch')
    return code
