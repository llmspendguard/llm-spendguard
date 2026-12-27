"""Install-aware release identity and idle MCP recovery without a live service."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-mcp-source-freshness-")
import io
import os
import threading
import subprocess
import time
import tempfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.interface import mcp_server
from spendguard.platform import manifest, platform_accessors, release
from spendguard.generate.execution import adapters


def test_editable_freshness_uses_checkout_head_instead_of_pointer():
    loaded = "loaded-commit"
    pointer = "different-green-commit"
    with patch.object(manifest, "inspect_current_interpreter_install_kind",
                      return_value={"install_kind": manifest.MANIFEST_EDITABLE_KIND}), \
         patch.object(release, "served_sha", return_value={"sha": loaded}), \
         patch.object(release, "green_pointer", return_value={"sha": pointer}), \
         patch.object(release, "_git_src", return_value=loaded):
        status = release.release_status()
        assert status["stale"] is False
        assert status["green"]["sha"] == pointer
        assert status["freshness"]["source_sha"] == loaded
        assert release.should_respawn() is False
    with patch.object(manifest, "inspect_current_interpreter_install_kind",
                      return_value={"install_kind": manifest.MANIFEST_EDITABLE_KIND}), \
         patch.object(release, "served_sha", return_value={"sha": loaded}), \
         patch.object(release, "_git_src", return_value=pointer):
        assert release.should_respawn() is True
        try:
            release.exit_if_stale()
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("stale editable process did not exit")


def test_respawn_log_names_the_checkout_used_for_the_decision():
    loaded = "loaded-commit"
    checkout = "checkout-commit"
    messages = []
    with patch.object(manifest, "inspect_current_interpreter_install_kind",
                      return_value={"install_kind": manifest.MANIFEST_EDITABLE_KIND}), \
         patch.object(release, "served_sha", return_value={"sha": loaded, "short": loaded}), \
         patch.object(release, "green_pointer", return_value={"sha": loaded, "short": loaded}), \
         patch.object(release, "_git_src", return_value=checkout):
        try:
            release.exit_if_stale(messages.append)
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("stale editable process did not exit")
    assert checkout in messages[0]
    assert "checkout HEAD" in messages[0]


def test_idle_stdio_rechecks_freshness_without_a_request(monkeypatch, partial_frame=b""):
    read_fd, write_fd = os.pipe()
    checked = threading.Event()
    monkeypatch.setattr(mcp_server, "MCP_STDIO_FRESHNESS_POLL_SECONDS", 0.01)
    monkeypatch.setattr(mcp_server, "_arm_and_verify_mcp_daemon_gate", lambda: None)
    monkeypatch.setenv("SPENDGUARD_MCP_AUTO_RESPAWN", "1")
    from spendguard.platform import platform_accessors
    monkeypatch.setattr(platform_accessors, "resolve_register_consumer", lambda **kwargs: None)

    def mark_stdio_freshness_check():
        checked.set()
        return True

    monkeypatch.setattr(platform_accessors, "resolve_should_respawn", mark_stdio_freshness_check)
    try:
        if partial_frame:
            os.write(write_fd, partial_frame)
        with os.fdopen(read_fd, "r") as inp:
            mcp_server.serve_stdio(inp, io.StringIO())
        assert checked.is_set()
    finally:
        os.close(write_fd)


IDENTITY_GIT_PROBE_COUNT = 3
IDENTITY_CONCURRENT_CALLERS = 12
IDENTITY_PROBE_DELAY_SECONDS = 0.03


def test_served_identity_single_flights_git_probes():
    calls = []
    barrier = threading.Barrier(IDENTITY_CONCURRENT_CALLERS)

    def record_identity_probe(command, **kwargs):
        calls.append(command)
        time.sleep(IDENTITY_PROBE_DELAY_SECONDS)
        return subprocess.CompletedProcess(command, 0, stdout="fixture-sha")

    def resolve_concurrent_identity():
        barrier.wait()
        return release.served_sha()

    release.served_sha.cache_clear()
    try:
        with patch.object(release, "subprocess", SimpleNamespace(run=record_identity_probe)), \
             patch.object(manifest, "inspect_current_interpreter_install_kind",
                          return_value={"install_kind": manifest.MANIFEST_EDITABLE_KIND}), \
             ThreadPoolExecutor(max_workers=IDENTITY_CONCURRENT_CALLERS) as pool:
            identities = list(pool.map(lambda _: resolve_concurrent_identity(), range(IDENTITY_CONCURRENT_CALLERS)))
        assert len(calls) == IDENTITY_GIT_PROBE_COUNT, (
            f"expected one identity probe sequence, got {len(calls)} git invocations")
        assert all(identity == identities[0] for identity in identities)
    finally:
        release.served_sha.cache_clear()


def test_tracked_dirty_excludes_untracked_and_detects_tracked_changes(tmp_path):
    def git_fixture(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git_fixture("init")
    tracked = tmp_path / "tracked"
    tracked.write_text("original")
    git_fixture("add", tracked.name)
    with patch.object(release, "_src_root", return_value=tmp_path):
        (tmp_path / "untracked").write_text("scratch")
        with patch.object(release, "_git_src", wraps=release._git_src) as probe:
            assert release._tracked_dirty()
            assert probe.call_args.args == ("status", "--porcelain", "--untracked-files=no")
        git_fixture("-c", f"user.name={tmp_path.name}", "-c", f"user.email={tmp_path.name}@localhost", "commit", "-m", tmp_path.name)
        assert not release._tracked_dirty()
        tracked.write_text("modified")
        assert release._tracked_dirty()




def test_consumer_registration_does_not_block_call_path():
    entered = threading.Event()
    release_worker = threading.Event()
    finished = threading.Event()
    previous_pid = adapters._consumer_registration_started_pid
    guard_seconds = scaled_test_hang_guard_seconds()

    def block_registration_for_guard():
        entered.set()
        assert release_worker.wait(guard_seconds)
        finished.set()

    adapters._consumer_registration_started_pid = None
    try:
        with patch.object(platform_accessors, "resolve_register_consumer", block_registration_for_guard), \
             patch.object(platform_accessors, "resolve_consumer_registered_here", return_value=True):
            adapters._start_consumer_registration()
            assert entered.wait(guard_seconds)
            assert not finished.is_set()
            release_worker.set()
            assert finished.wait(guard_seconds)
    finally:
        release_worker.set()
        adapters._consumer_registration_started_pid = previous_pid


if __name__ == "__main__":
    from pytest import MonkeyPatch

    test_consumer_registration_does_not_block_call_path()
    test_served_identity_single_flights_git_probes()
    with tempfile.TemporaryDirectory() as directory:
        test_tracked_dirty_excludes_untracked_and_detects_tracked_changes(Path(directory))
    test_editable_freshness_uses_checkout_head_instead_of_pointer()
    test_respawn_log_names_the_checkout_used_for_the_decision()
    with MonkeyPatch.context() as patcher:
        test_idle_stdio_rechecks_freshness_without_a_request(patcher)
    with MonkeyPatch.context() as patcher:
        test_idle_stdio_rechecks_freshness_without_a_request(patcher, b'{"jsonrpc":')
    print("[OK] editable source freshness and idle stdio recovery")
