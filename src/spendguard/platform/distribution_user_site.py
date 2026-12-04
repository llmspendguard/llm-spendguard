"""Record-backed retirement of obsolete user-site installations."""
from __future__ import annotations

import csv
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
    entries = [{'original': str(path), 'relative': str(path.relative_to(site))} for path in artifacts]
    (quarantine / USER_SITE_AUDIT_FILENAME).write_text(json.dumps({'site': str(site), 'entries': entries}, indent=2))
    for entry in entries:
        destination = quarantine / entry['relative']
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(entry['original'], destination)
    return quarantine
