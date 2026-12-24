"""Development source identity must protect a sibling worktree."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-development-checkout-protection-")
import tempfile
from unittest.mock import patch
from pathlib import Path

from spendguard.platform import distribution


def exercise_sibling_editable_checkout_protection():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        main = root / "main"
        sibling = root / "sibling"
        common = main / ".git"
        linked = common / "worktrees" / "sibling"
        linked.mkdir(parents=True)
        sibling.mkdir()
        (sibling / ".git").write_text(f"gitdir: {linked}\n")
        install = {"install_kind": "editable", "editable_origin": str(sibling)}
        status, error = distribution.distribution_dev_venv_status(install, {"checkout": str(main)}, sibling / "venv")
        assert (status, error) == ("development_checkout", None), (status, error)


exercise_sibling_editable_checkout_protection()
print("OK sibling editable checkout protected")


def exercise_disagreeing_editable_provenance():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        venv = root / "venv"
        site = venv / "lib" / "python" / "site-packages"
        site.mkdir(parents=True)
        marker = site / "__editable__.llm_spendguard-test.pth"
        source = root / "source"
        marker.write_text(str(root / "other" / "src") + "\n")
        record = {"install_kind": "editable", "editable_origin": str(source)}
        with patch("spendguard.platform.manifest.inspect_interpreter_install_kind", return_value=record), \
             patch.object(distribution.setup, "interpreter_gate_hook_prefers_installed", return_value=False):
            inspected = distribution.inspect_distribution_install(venv / "bin" / "python", {})
        status, reason = distribution.distribution_dev_venv_status(inspected, {"checkout": str(source)}, venv)
        assert status is None and reason == "editable_pth_direct_url_disagree", (status, reason)
        old_record = {key: value for key, value in inspected.items() if key != "editable_provenance_error"}
        old_status, old_reason = distribution.distribution_dev_venv_status(old_record, {"checkout": str(source)}, venv)
        assert (old_status, old_reason) != (status, reason), "old provenance behavior survived"


exercise_disagreeing_editable_provenance()
print("OK conflicting editable provenance is named")


def exercise_legacy_egg_link_checkout_protection():
    import subprocess
    import sys

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        main = root / "main"
        sibling = root / "sibling"
        linked = main / ".git" / "worktrees" / "sibling"
        linked.mkdir(parents=True)
        source = sibling / "src"
        package = source / "spendguard"
        metadata = source / "llm_spendguard.egg-info"
        package.mkdir(parents=True)
        metadata.mkdir()
        (sibling / ".git").write_text(f"gitdir: {linked}\n")
        (package / "__init__.py").write_text("")
        (metadata / "PKG-INFO").write_text("Metadata-Version: 2.1\nName: llm-spendguard\nVersion: 1.0\n")
        venv = root / "venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
        site = next((venv / "lib").glob("python*/site-packages"))
        (site / "llm-spendguard.egg-link").write_text(f"{source}\n../\n")
        (site / "easy-install.pth").write_text(f"{source}\n")
        python = venv / "bin" / "python"
        with patch.object(distribution.setup, "interpreter_gate_hook_prefers_installed", return_value=False):
            installed = distribution.inspect_distribution_install(python, {})
        status = distribution.distribution_dev_venv_status(installed, {"checkout": str(main)}, venv)
        assert status == ("development_checkout", None), (installed, status)


exercise_legacy_egg_link_checkout_protection()
print("OK legacy egg-link checkout protected")


def exercise_distribution_own_checkout_containment():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        main = root / 'main'
        own = root / 'own'
        other = root / 'other'
        for checkout in (main, own, other):
            (checkout / '.git').mkdir(parents=True)
            (checkout / 'src' / 'spendguard').mkdir(parents=True)
        link = root / 'linked'
        link.symlink_to(own, target_is_directory=True)
        target = {'checkout': str(main)}
        for venv, source, expected in (
            (own / 'venv', own, True),
            (root / 'venv', own, False),
            (own / 'venv', other, False),
            (link / 'venv', own, True),
        ):
            site = venv / 'site-packages'
            site.mkdir(parents=True, exist_ok=True)
            probe = {'confirmed': True, 'import_path': str(source / 'src' / 'spendguard' / '__init__.py'),
                     'site_packages': [str(site)]}
            install = {'install_kind': 'editable', 'editable_origin': str(source)}
            with patch.object(distribution, 'inspect_distribution_install', return_value=install), \
                 patch.object(distribution, 'probe_distribution_interpreter', return_value=probe), \
                 patch.object(distribution.fleet, 'interpreter_registration_refusal', return_value=None):
                planned = distribution.plan_distribution_interpreter_sources(
                    {str(venv / 'bin' / 'python'): {'kind': 'venv', 'venv': str(venv)}}, {}, target)
            rows = []
            distribution.append_distribution_interpreter_rows(planned, True, False, None, {}, {}, {}, None, None, {}, target, rows)
            if expected:
                assert (rows[0]['kind'] == 'development_checkout'
                        and rows[0]['straggler_reason'].startswith('UNREVIEWED: interpreter probe unavailable:')
                        and rows[0]['probe']['confirmed'] is False), rows
            else:
                assert 'foreign_source:' in rows[0]['straggler_reason'], rows


exercise_distribution_own_checkout_containment()
print('OK own checkout containment')
