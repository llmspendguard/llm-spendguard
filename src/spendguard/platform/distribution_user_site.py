"""Record-backed retirement of obsolete user-site installations."""
from __future__ import annotations

import contextlib
import csv
import fcntl
import hashlib
from email.parser import Parser
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

USER_SITE_DISTRIBUTION_NAME = "llm-spendguard"

USER_SITE_PROBE = "import json,site,sysconfig;print(json.dumps({'site':site.getusersitepackages(),'stdlib':sysconfig.get_path('stdlib')}))"
EXTERNALLY_MANAGED_MARKER = 'EXTERNALLY-MANAGED'
USER_SITE_AUDIT_FILENAME = 'audit.json'
USER_SITE_QUARANTINE_SETTING = 'user_site_quarantine_root'
USER_SITE_RUNTIME_SETTING = 'user_site_runtime_root'


@contextlib.contextmanager
def lock_distribution_user_site_processes(site, quarantine_root):
    """Serialize all processes mutating the same resolved user-site directory."""
    root = Path(quarantine_root).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(str(Path(site).resolve()).encode()).hexdigest()
    with (root / f'user-site-{key}.lock').open('a') as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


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


def quarantine_distribution_user_artifacts(site, artifacts, quarantine_root):
    """Move proven artifacts to a restorable, audited directory; never delete them."""
    if not artifacts:
        return None
    root = Path(quarantine_root).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    quarantine = Path(tempfile.mkdtemp(prefix='user-site-', dir=root))
    entries = []
    audit = quarantine / USER_SITE_AUDIT_FILENAME
    try:
        for path in artifacts:
            entry = {'original': str(path), 'relative': str(path.relative_to(site))}
            destination = quarantine / entry['relative']
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(entry['original'], destination)
            entries.append(entry)
            audit.write_text(json.dumps({'site': str(site), 'entries': entries}, indent=2))
    except BaseException:
        restore_quarantined_distribution_user_artifacts(quarantine)
        raise
    return quarantine


def restore_quarantined_distribution_user_artifacts(quarantine):
    """Restore only artifacts actually moved, replacing partial installation output."""
    audit = Path(quarantine) / USER_SITE_AUDIT_FILENAME
    if not audit.exists():
        return
    for entry in reversed(json.loads(audit.read_text())['entries']):
        source = Path(quarantine) / entry['relative']
        destination = Path(entry['original'])
        if destination.is_dir() and not destination.is_symlink():
            shutil.rmtree(destination)
        elif destination.exists() or destination.is_symlink():
            destination.unlink()
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(source, destination)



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
