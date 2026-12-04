"""Record-backed user-site convergence preserves every unrelated byte."""
import csv
import json
from pathlib import Path
import tempfile

from spendguard.platform.distribution_user_site import (
    probe_distribution_user_site, quarantine_distribution_user_artifacts,
    recorded_distribution_user_artifacts,
)


def verify_distribution_user_site_convergence():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        site = root / 'site'
        site.mkdir()
        unrelated = {'neighbor.py': b'neighbor\x00', '__editable__.llm_spendguard-foreign.pth': b'foreign',
                     'neighbor.dist-info/METADATA': b'Name: neighbor\n'}
        for name, content in unrelated.items():
            path = site / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        package = site / 'spendguard' / '__init__.py'
        package.parent.mkdir()
        package.write_text('old')
        for version in ('1', '2', '3', '4'):
            metadata = site / f'llm_spendguard-{version}.dist-info'
            metadata.mkdir()
            (metadata / 'METADATA').write_text('Name: llm-spendguard\n')
            pth = site / f'__editable__.llm_spendguard-{version}.pth'
            finder = site / f'__editable___llm_spendguard_{version}_finder.py'
            pth.write_text('old')
            finder.write_text('old')
            with (metadata / 'RECORD').open('w', newline='') as handle:
                writer = csv.writer(handle)
                for path in (pth, finder, package):
                    writer.writerow([str(path.relative_to(site)), '', ''])
        before = {str(p.relative_to(site)): p.read_bytes() for p in site.rglob('*') if p.is_file()}
        artifacts = recorded_distribution_user_artifacts(site)
        assert len(artifacts) == 13
        assert before == {str(p.relative_to(site)): p.read_bytes() for p in site.rglob('*') if p.is_file()}
        quarantine = quarantine_distribution_user_artifacts(site, artifacts, root / 'quarantine')
        assert len(json.loads((quarantine / 'audit.json').read_text())['entries']) == len(artifacts)
        for name, content in unrelated.items():
            assert (site / name).read_bytes() == content
        for path in artifacts:
            assert not path.exists()
            assert (quarantine / path.relative_to(site)).exists()
        stdlib = root / 'stdlib'
        stdlib.mkdir()
        (stdlib / 'EXTERNALLY-MANAGED').touch()
        interpreter = root / 'fixture-python'
        interpreter.write_text('#!/bin/sh\nprintf \'%s\\n\' ' + "'" + json.dumps({'site': str(site), 'stdlib': str(stdlib)}) + "'\n")
        interpreter.chmod(0o755)
        assert probe_distribution_user_site(str(interpreter), 10)['externally_managed']
    print('distribution user-site convergence: PASS')


if __name__ == '__main__':
    verify_distribution_user_site_convergence()
