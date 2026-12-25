"""An interpreter excluded from a rollout never holds a real one; a held one says what holds it.

Stand-in interpreter records in temporary directories: the real plan, target grouping, hold and
summary code runs, and only probes, preflight resolution and installers are replaced.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-rollout-excluded-copy-", enabled=__name__ == "__main__")

import contextlib
from pathlib import Path
import tempfile
from unittest.mock import patch

from spendguard.platform import distribution, fleet, host_scheduler_boundary, setup
from test_distribution_inventory_fail_closed import distribution_inventory_fixture

HOLD_OLD_VERSION = "0.1.0"
HOLD_NEW_VERSION = "0.2.0"
HOLD_SHA = "hold-fixture-release"
HOLD_REGISTRATION_REFUSAL = fleet.interpreter_registration_refusal
HOLD_HELD_ACTION = "preflight-held"
HOLD_EXCLUDED_KIND = "development_checkout"


class SharedSiteRollout:
    """Interpreters on disk, each mapped to the site it imports from, with a version per site."""

    def __init__(self, root):
        self.root = root
        self.checkout = root / "main-checkout"
        (self.checkout / ".git" / "worktrees" / "feature").mkdir(parents=True)
        self.worktree = root / "feature-worktree"
        self.worktree.mkdir()
        (self.worktree / ".git").write_text(f"gitdir: {self.checkout / '.git' / 'worktrees' / 'feature'}\n")
        self.interpreters = []
        self.site_of = {}
        self.version_at = {}
        self.editable = {}
        self.installed = []
        self.restart_refusals = {}

    def add_framework(self, prefix, user_site):
        """A whole interpreter without a venv configuration, importing from the per-user site."""
        python = prefix / "bin" / "python3"
        python.parent.mkdir(parents=True)
        python.touch()
        user_site.mkdir(exist_ok=True)
        return self._add(python, None, user_site)

    def add_venv(self, prefix, *, shared_site=None, editable_origin=None):
        (prefix / "bin").mkdir(parents=True)
        (prefix / "pyvenv.cfg").write_text("home = stand-in\n")
        python = prefix / "bin" / "python"
        python.touch()
        site = prefix / "site-packages"
        if shared_site:
            site.symlink_to(shared_site, target_is_directory=True)
        else:
            site.mkdir()
        python = self._add(python, prefix, site)
        if editable_origin:
            self.editable[python] = str(editable_origin)
        return python

    def _add(self, python, venv, site):
        item = setup.classify_distribution_interpreter_structure(python, venv)
        self.interpreters.append(item)
        self.site_of[item["python"]] = str(site.resolve())
        self.version_at.setdefault(str(site.resolve()), HOLD_OLD_VERSION)
        return item["python"]

    def probe(self, python, _policy):
        site = self.site_of[str(python)]
        version = self.version_at[site]
        return {"confirmed": True, "version": version, "metadata_version": version, "dirty": False,
                "sha": HOLD_SHA if version == HOLD_NEW_VERSION else "older-release", "gate_enforcing": True,
                "import_path": str(Path(self.editable.get(str(python), site)) / "spendguard" / "__init__.py"),
                "site_packages": [site], "loaded_from_distribution": True}

    def inspect(self, python, _policy):
        if str(python) in self.editable:
            return {"install_kind": "editable", "editable_origin": self.editable[str(python)]}
        return {"install_kind": "wheel", "wheel_version": self.version_at[self.site_of[str(python)]]}

    def preflight(self, wheel, _check, _dry_run, _target, _policy, wheels, editables, _checkout, _user_sites,
                  _host_pip, candidate_sites):
        for python, item, _install in [*wheels, *editables]:
            if item.get("venv"):
                candidate_sites[python] = self.site_of[python]
        return wheel, {"evaluated": True, "passed": True, "failures": [], "surfaces": []}

    def install(self, python):
        self.installed.append(python)
        self.version_at[self.site_of[python]] = HOLD_NEW_VERSION

    def install_framework(self, python, *_arguments):
        self.install(python)
        return "user-hook-no-pip", None, None, []

    def install_wheel(self, python, *_arguments):
        self.install(python)
        return "wheel-installed", 0

    def attest_services(self, _target, *, restart_refusal=None, **_arguments):
        """Ask, for a service on each interpreter, whether the rollout would refuse its restart."""
        if restart_refusal:
            self.restart_refusals = {item["python"]: restart_refusal({"python_executable": item["python"]})
                                     for item in self.interpreters}
        return []

    def run(self, **mode):
        with distribution_inventory_fixture() as (_root, _state, _workspace, settings), contextlib.ExitStack() as stack:
            for owner, attribute, value in (
                (distribution, "resolve_distribution_target",
                 {"sha": HOLD_SHA, "version": HOLD_NEW_VERSION, "checkout": str(self.checkout)}),
                (distribution, "distribution_policy", {
                    "install_timeout_s": distribution.DISTRIBUTION_INSTALL_TIMEOUT_S,
                    "probe_timeout_s": distribution.DISTRIBUTION_PROBE_TIMEOUT_S}),
                (setup, "discover_distribution_interpreters", {"interpreters": self.interpreters, "gaps": []}),
                (fleet, "interpreter_registration_refusal",
                 lambda python: HOLD_REGISTRATION_REFUSAL(python, temporary_roots=[],
                                                          scratchpad_root=self.root / "scratchpad")),
                (distribution, "distribution_service_declarations", []),
                (distribution, "probe_distribution_interpreter", self.probe),
                (distribution, "inspect_distribution_install", self.inspect),
                (distribution, "compare_distribution_wheel_record", (True, None)),
                (distribution.distribution_user_site, "probe_distribution_user_site",
                 lambda python, _timeout: {"site": self.site_of[str(python)]}),
                (distribution.distribution_user_site, "recorded_distribution_user_artifacts", []),
                (distribution, "prepare_distribution_checkout", str(self.checkout)),
                (distribution, "ensure_distribution_wheel", self.root / "stand-in.whl"),
                (distribution, "evaluate_distribution_preflight", self.preflight),
                (distribution, "converge_editable_dev_venv_after_live_probe", self.install_framework),
                (distribution, "install_distribution_wheel_after_live_probe", self.install_wheel),
                (distribution, "run_distribution_venv_install_preserving_hooks",
                 lambda _venv, install, *arguments: install(*arguments)),
                (distribution, "attest_distribution_api_consumers", self.attest_services),
                (host_scheduler_boundary, "require_host_installation_consistency", None),
            ):
                stack.enter_context(patch.object(owner, attribute, side_effect=value) if callable(value)
                                    else patch.object(owner, attribute, return_value=value))
            result = distribution.distribute_fleet(settings=settings, roots=[], **mode)
        return result, {row["surface"]: row for row in result["surfaces"]}


@contextlib.contextmanager
def shared_site_rollout():
    with tempfile.TemporaryDirectory() as temporary:
        yield SharedSiteRollout(Path(temporary).resolve())


def rollout_with_venv_held_by_checkout_venv(rollout):
    """A venv whose install target is also the site of an editable venv inside a worktree."""
    held = rollout.add_venv(rollout.root / "consumer")
    holder = rollout.add_venv(rollout.worktree / "dev-venv", shared_site=rollout.root / "consumer" / "site-packages",
                              editable_origin=rollout.worktree)
    return held, holder


def test_interpreter_copy_in_checkout_does_not_hold_the_real_interpreter():
    with shared_site_rollout() as rollout:
        user_site = rollout.root / "user-site"
        real = rollout.add_framework(rollout.root / "framework", user_site)
        copy = rollout.add_framework(rollout.worktree / ".build-runtime" / "framework", user_site)
        result, rows = rollout.run()
        assert rollout.installed == [real], (rollout.installed, rows[real])
        assert rows[real]["on_version"] and rows[real]["healthy"] and not rows[real]["straggler_reason"], rows[real]
        assert rows[copy]["kind"] == HOLD_EXCLUDED_KIND, rows[copy]
        assert "development checkout" in rows[copy]["straggler_reason"], rows[copy]
        assert result["exit_code"] == 0 and result["summary"]["pending"] == [], result["summary"]
        # The copy's exclusion must not stop services of the real interpreter from restarting either.
        assert rollout.restart_refusals[real] is None, rollout.restart_refusals
        assert rollout.restart_refusals[copy], rollout.restart_refusals
        checked, checked_rows = rollout.run(check=True)
        assert checked["exit_code"] == 0 and checked_rows[copy]["kind"] == HOLD_EXCLUDED_KIND, checked["summary"]


def test_held_interpreter_is_pending_with_holder_and_way_forward_in_apply_and_check():
    with shared_site_rollout() as rollout:
        held, holder = rollout_with_venv_held_by_checkout_venv(rollout)
        reasons = {}
        for label, mode in (("apply", {}), ("check", {"check": True}), ("dry-run", {"dry_run": True})):
            result, rows = rollout.run(**mode)
            assert rows[held]["action_taken"] == HOLD_HELD_ACTION, (label, rows[held])
            pending = result["summary"]["pending"]
            assert [(entry["surface"], entry["held_by"]) for entry in pending] == [(held, [holder])], (label, pending)
            assert held not in result["summary"]["stragglers"], (label, result["summary"])
            assert result["exit_code"] != 0, (label, result["summary"])
            reason = rows[held]["straggler_reason"]
            assert holder in reason and pending[0]["way_forward"] in reason and "\n" not in reason, (label, reason)
            assert reason in distribution.render_distribution_table(result), label
            reasons[label] = reason
        assert len(set(reasons.values())) == 1, reasons
        assert rollout.installed == [], rollout.installed


def test_converged_interpreter_is_not_reported_as_held():
    with shared_site_rollout() as rollout:
        held, _holder = rollout_with_venv_held_by_checkout_venv(rollout)
        rollout.version_at[rollout.site_of[held]] = HOLD_NEW_VERSION
        for mode in ({}, {"check": True}):
            result, rows = rollout.run(**mode)
            assert rows[held]["on_version"] and not rows[held]["straggler_reason"], (mode, rows[held])
            assert result["exit_code"] == 0 and result["summary"]["pending"] == [], (mode, result["summary"])
        assert rollout.installed == [], rollout.installed


def test_venv_inside_development_checkout_stays_excluded_from_installation():
    with shared_site_rollout() as rollout:
        excluded = rollout.add_venv(rollout.worktree / "dev-venv", editable_origin=rollout.worktree)
        consumer = rollout.add_venv(rollout.root / "consumer")
        result, rows = rollout.run()
        assert rollout.installed == [consumer], rollout.installed
        assert rows[excluded]["kind"] == rows[excluded]["action_taken"] == HOLD_EXCLUDED_KIND, rows[excluded]
        assert rollout.version_at[rollout.site_of[excluded]] == HOLD_OLD_VERSION
        assert result["summary"]["development_checkouts"] == 1 and result["exit_code"] == 0, result["summary"]


if __name__ == "__main__":
    test_interpreter_copy_in_checkout_does_not_hold_the_real_interpreter()
    test_held_interpreter_is_pending_with_holder_and_way_forward_in_apply_and_check()
    test_converged_interpreter_is_not_reported_as_held()
    test_venv_inside_development_checkout_stays_excluded_from_installation()
    print("OK excluded interpreters hold nothing they do not own; held interpreters name their holder")
