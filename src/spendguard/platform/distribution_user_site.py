"""Record-backed retirement of obsolete user-site installations."""
from __future__ import annotations

import csv
import hashlib
from email.parser import Parser
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

USER_SITE_DISTRIBUTION_NAME = "llm-spendguard"

USER_SITE_PROBE = "import json,site,sysconfig;print(json.dumps({'site':site.getusersitepackages(),'stdlib':sysconfig.get_path('stdlib')}))"
EXTERNALLY_MANAGED_MARKER = 'EXTERNALLY-MANAGED'
USER_SITE_AUDIT_FILENAME = 'audit.json'
USER_SITE_STAGING_PREFIX = '.user-site-staging-'
USER_SITE_IDENTITY_PREFIX = '.user-site-identity-'
USER_SITE_FINAL_PREFIX = 'user-site-'
USER_SITE_REMOVAL_AUDIT_FILENAME = 'removal-audit.jsonl'
USER_SITE_QUARANTINE_SETTING = 'user_site_quarantine_root'
USER_SITE_RUNTIME_SETTING = 'user_site_runtime_root'
USER_SITE_BACKUP_RETENTION_SETTING = 'user_site_backup_retention_count'
USER_SITE_RESTORE_TEMP_PREFIX = '.spendguard-restore-'
USER_SITE_RESTORE_PAYLOAD_NAME = 'payload'


_USER_SITE_LOCK_FILENAME = '.spendguard-user-site.lock'


from .platform_accessors import resolve_lock_distribution_user_site_processes as lock_distribution_user_site_processes  # noqa: F401


def probe_distribution_user_site(python, timeout):
    """Read paths from the target itself, without executing its startup hooks."""
    result = subprocess.run([python, '-S', '-c', USER_SITE_PROBE], capture_output=True,
                            text=True, check=True, timeout=timeout)
    paths = json.loads(result.stdout)
    paths['externally_managed'] = (Path(paths['stdlib']) / EXTERNALLY_MANAGED_MARKER).is_file()
    return paths


def recorded_distribution_user_artifacts(site):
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
        if name.lower().replace('_', '-').replace('.', '-') != USER_SITE_DISTRIBUTION_NAME:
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
                if relative.parts[0] == 'spendguard' or (len(relative.parts) == 1 and
                        (relative.name.startswith('__editable__.llm_spendguard-') and relative.suffix == '.pth' or
                         relative.name.startswith('__editable___llm_spendguard_') and relative.name.endswith('_finder.py'))):
                    if entry.is_file() or entry.is_symlink():
                        owned.add(entry)
        owned.add(metadata)
    package_initializer = site / "spendguard" / "__init__.py"
    if package_initializer.exists() and package_initializer not in owned:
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


def write_distribution_restore_audit(audit, state):
    """Publish each recovery transition atomically so interrupted restores resume."""
    staging = audit.with_suffix('.tmp')
    with staging.open('w') as handle:
        handle.write(json.dumps(state, indent=2))
        handle.flush()
        os.fsync(handle.fileno())
    staging.replace(audit)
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
    entry = next((item for item in conflicts if item['original'] == str(path)
                   and not item.get('moved')), None)
    if entry is None:
        entry = {'original': str(path), 'relative': relative,
                 'backup': str(Path('restore-conflicts') / str(len(conflicts)) / relative)}
        conflicts.append(entry)
        write_distribution_restore_audit(audit, state)
    backup = quarantine / entry['backup']
    backup.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        shutil.move(str(path), str(backup))
    entry['moved'] = True
    write_distribution_restore_audit(audit, state)


def quarantine_distribution_user_artifacts(site, artifacts, quarantine_root):
    """Move proven artifacts to a restorable, audited directory; never delete them."""
    root = Path(quarantine_root).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    site_key = hashlib.sha256(str(Path(site).resolve()).encode()).hexdigest()
    identity = root / (USER_SITE_IDENTITY_PREFIX + site_key)
    try:
        identity.symlink_to(Path(site).resolve(), target_is_directory=True)
    except FileExistsError:
        if not identity.is_symlink() or identity.resolve() != Path(site).resolve():
            raise RuntimeError(f'user-site identity mismatch: {identity}')
    staging = Path(tempfile.mkdtemp(prefix=USER_SITE_STAGING_PREFIX + site_key + '-', dir=root))
    quarantine = staging.with_name(USER_SITE_FINAL_PREFIX + staging.name.removeprefix(USER_SITE_STAGING_PREFIX))
    entries = []
    audit = staging / USER_SITE_AUDIT_FILENAME
    hook = Path(site) / 'usercustomize.py'
    hook_backup = quarantine / 'hook-snapshot'
    hook_exists = hook.is_file() or hook.is_symlink()
    state = {'site': str(site), 'entries': entries, 'hook_exists': hook_exists,
             'restored': False, 'state': 'snapshotting'}
    try:
        write_distribution_restore_audit(audit, state)
    except Exception as exc:
        try:
            shutil.rmtree(staging)
        except OSError as cleanup_exc:
            raise RuntimeError(f'quarantine audit gap: {quarantine}: {exc}; cleanup gap: {cleanup_exc}') from exc
        raise RuntimeError(f'quarantine audit gap: {quarantine}: {exc}') from exc
    staging.rename(quarantine)
    descriptor = os.open(root, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    audit = quarantine / USER_SITE_AUDIT_FILENAME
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
    for audit in root.glob(f'*/{USER_SITE_AUDIT_FILENAME}'):
        state = json.loads(audit.read_text())
        if state.get('state') == 'committed' and Path(state['site']).resolve() == Path(site).resolve():
            return True
    return False


def commit_distribution_user_quarantine(quarantine):
    """Retain the verified prior installation as an explicitly committed backup."""
    audit = Path(quarantine) / USER_SITE_AUDIT_FILENAME
    state = json.loads(audit.read_text())
    state['state'] = 'committed'
    state['retention'] = 'retained-backup'
    write_distribution_restore_audit(audit, state)



def record_distribution_quarantine_removal(directory, state, reason):
    """Persist removal intent outside the directory before deleting it."""
    root = directory.parent
    audit = root / USER_SITE_REMOVAL_AUDIT_FILENAME
    with audit.open('a') as handle:
        handle.write(json.dumps({'path': str(directory), 'state': state, 'reason': reason}) + '\n')
        handle.flush()
        os.fsync(handle.fileno())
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
    newest_audit = newest / USER_SITE_AUDIT_FILENAME
    newest_state = json.loads(newest_audit.read_text())
    site = Path(newest_state['site']).resolve()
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
        record_distribution_quarantine_removal(backup, backup_state.get('state'), 'retention limit')
        shutil.rmtree(backup)
        event['state'] = 'deleted'
        write_distribution_restore_audit(newest_audit, newest_state)
    if conflict_gaps:
        raise RuntimeError('restore conflicts awaiting operator review: ' + ', '.join(conflict_gaps))


def prune_distribution_user_site_backups(site, quarantine_root, retention_count):
    """Enforce retention using the newest restorable backup as the audit anchor."""
    if retention_count < 1:
        raise ValueError('user-site backup retention count must be positive')
    root = Path(quarantine_root).expanduser()
    eligible = []
    if not root.exists():
        return
    gaps = []
    staging_prefix = USER_SITE_STAGING_PREFIX + hashlib.sha256(str(Path(site).resolve()).encode()).hexdigest() + '-'
    for directory in sorted(path for path in root.iterdir() if path.is_dir() and not path.is_symlink()):
        audit = directory / USER_SITE_AUDIT_FILENAME
        if directory.name.startswith(staging_prefix):
            record_distribution_quarantine_removal(directory, 'staging', 'incomplete pre-publication snapshot')
            shutil.rmtree(directory)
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


def finish_distribution_restore_temporary(payload, destination, entry, state, audit):
    """Publish the staged object atomically and retire its audited container."""
    payload.replace(destination)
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


def restore_quarantined_distribution_user_artifacts(quarantine, *, remove_replacement=True):
    """Restore the snapshot and retire only replacement paths proven by RECORD."""
    quarantine = Path(quarantine)
    audit = quarantine / USER_SITE_AUDIT_FILENAME
    if not audit.exists():
        return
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
    hook = site / 'usercustomize.py'
    if state.get('hook_exists'):
        staging, temporary = stage_distribution_restore_payload(quarantine / 'hook-snapshot', hook, state, audit)
        if hook.exists() or hook.is_symlink():
            quarantine_distribution_restore_conflict(hook, quarantine, state, audit)
        finish_distribution_restore_temporary(staging, hook, temporary, state, audit)
    elif hook.exists() or hook.is_symlink():
        quarantine_distribution_restore_conflict(hook, quarantine, state, audit)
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


def selected_distribution_wheel_payload(wheel, version):
    """Parse a selected wheel and authenticate every payload against its RECORD."""
    import base64
    import hashlib
    import io
    import zipfile

    with zipfile.ZipFile(wheel) as archive:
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


def prepare_selected_distribution_user_runtime(wheel, version, runtime_root):
    """Unpack the selected wheel once; verify every RECORD hash on every use."""
    import hashlib

    wheel = Path(wheel)
    payload = selected_distribution_wheel_payload(wheel, version)
    wheel_digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    destination = Path(runtime_root).expanduser().resolve() / version / wheel_digest
    if any(parent.is_symlink() for parent in (destination, *destination.parents)):
        raise ValueError('selected runtime path contains a symlink')
    if destination.exists():
        verify_selected_distribution_runtime_payload(destination, payload)
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='selected-wheel-', dir=destination.parent))
    try:
        for name, content in payload.items():
            entry = staging / name
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.write_bytes(content)
            entry.chmod(USER_RUNTIME_READ_ONLY_MODE)
        directories = [entry for entry in staging.rglob('*') if entry.is_dir()]
        for directory in directories:
            directory.chmod(USER_RUNTIME_DIRECTORY_READ_ONLY_MODE)
        staging.chmod(USER_RUNTIME_DIRECTORY_READ_ONLY_MODE)
        staging.rename(destination)
    finally:
        if staging.exists():
            for directory in staging.rglob('*'):
                if directory.is_dir():
                    directory.chmod(USER_RUNTIME_DIRECTORY_WRITABLE_MODE)
            staging.chmod(USER_RUNTIME_DIRECTORY_WRITABLE_MODE)
            shutil.rmtree(staging)
    return destination


def install_selected_distribution_user_hook(python, wheel, version, runtime_root, installer, timeout):
    """Arm a base interpreter with verified selected-wheel code, never orchestrator code."""
    runtime = prepare_selected_distribution_user_runtime(wheel, version, runtime_root)
    code = installer(str(runtime), user=True, python=python, install_pkg=False)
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
    records = list(runtime.glob('*.dist-info/RECORD'))
    if (identity['version'] != version or not Path(identity['file']).is_relative_to(runtime)
            or identity['record'] != records[0].read_text()):
        raise ValueError('armed interpreter selected-wheel version/RECORD identity mismatch')
    return code
