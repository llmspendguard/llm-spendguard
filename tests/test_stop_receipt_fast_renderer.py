"""Regression tests for the isolated Stop-hook receipt renderer."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-stop-receipt-fast-renderer-")
import fcntl
import json
import os
from pathlib import Path
import resource
import statistics
import subprocess
import sys
import time

RENDERER = Path(__file__).resolve().parents[1] / "src/spendguard/analyze/spend_reporting/stop_receipt_renderer.py"
CACHE_NAME = "stop_receipt_cache.json"
LOCK_NAME = "stop_receipt_refresh.lock"
SESSION_ID = "session-test"
STALE_SECONDS = 300
TIMING_RUNS = 5
TIMING_CEILING_SECONDS = 0.20
REFRESH_START_TIMEOUT_SECONDS = 5
REFRESH_POLL_SECONDS = 0.01


def run_stop_renderer(home, executable=sys.executable):
    return subprocess.run([sys.executable, "-S", "-I", str(RENDERER), executable],
                          input=json.dumps({"session_id": SESSION_ID}), text=True, capture_output=True,
                          env={**os.environ, "SPENDGUARD_HOME": str(home)}, check=True)


def stop_receipt_live_worker_process_lines(worker):
    processes = subprocess.run(["ps", "-ww", "-eo", "pid=,args="], text=True, capture_output=True, check=True)  # -ww: unlimited width; Linux procps truncates args to $COLUMNS even when piped.
    return [line for line in processes.stdout.splitlines() if str(worker) in line.split(None, 1)[1]]


def test_stop_renderer_warming_and_stale(tmp_path):
    assert "warming" in json.loads(run_stop_renderer(tmp_path).stdout)["systemMessage"]
    output = {"systemMessage": "receipt and session residency"}
    (tmp_path / CACHE_NAME).write_text(json.dumps({"sessions": {SESSION_ID: {
        "updated_at": time.time() - STALE_SECONDS, "output": output}}}))
    assert "stale" in json.loads(run_stop_renderer(tmp_path).stdout)["systemMessage"]


def test_stop_renderer_preserves_cached_output(tmp_path):
    output = {"systemMessage": "receipt and session residency", "hookSpecificOutput": {
        "hookEventName": "Stop", "additionalContext": "compact"}}
    (tmp_path / CACHE_NAME).write_text(json.dumps({"sessions": {SESSION_ID: {
        "updated_at": time.time(), "output": output}}}))
    assert json.loads(run_stop_renderer(tmp_path).stdout) == output


def test_stop_renderer_isolated_interpreter_and_speed(tmp_path):
    result = subprocess.run([sys.executable, "-S", "-I", "-c",
                             "import runpy,sys; sys.argv=[sys.argv[1],sys.executable]; "
                             "runpy.run_path(sys.argv[0],run_name='__main__'); assert 'spendguard' not in sys.modules", str(RENDERER)],
                            input="{}", text=True, capture_output=True,
                            env={**os.environ, "SPENDGUARD_HOME": str(tmp_path)}, check=True)
    assert "warming" in result.stdout
    elapsed = []
    for _ in range(TIMING_RUNS):
        start = resource.getrusage(resource.RUSAGE_CHILDREN)
        run_stop_renderer(tmp_path)
        end = resource.getrusage(resource.RUSAGE_CHILDREN)
        elapsed.append(end.ru_utime + end.ru_stime - start.ru_utime - start.ru_stime)
    assert statistics.median(elapsed) < TIMING_CEILING_SECONDS


def test_stop_renderer_single_flight(tmp_path):
    marker = tmp_path / "refreshes"
    release = tmp_path / "release-refresh"
    finished = tmp_path / "refresh-finished"
    worker = tmp_path / "worker"
    worker.write_text(f"#!{sys.executable}\nimport pathlib,time\n"
                      f"p=pathlib.Path({str(marker)!r})\n"
                      f"release=pathlib.Path({str(release)!r})\n"
                      f"p.open('a').write('started\\n')\n"
                      f"while not release.exists(): time.sleep({REFRESH_POLL_SECONDS})\n"
                      f"pathlib.Path({str(finished)!r}).touch()\n")
    worker.chmod(0o755)
    try:
        run_stop_renderer(tmp_path, str(worker))
        deadline = time.monotonic() + REFRESH_START_TIMEOUT_SECONDS
        marker_text = ""
        while time.monotonic() < deadline:
            marker_text = marker.read_text() if marker.exists() else ""
            if marker_text.splitlines() == ["started"]:
                break
            time.sleep(REFRESH_POLL_SECONDS)
        assert marker_text.splitlines() == ["started"], f"marker contained: {marker_text!r}"
        with (tmp_path / LOCK_NAME).open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("refresh worker did not retain the single-flight lock")
        run_stop_renderer(tmp_path, str(worker))
        worker_lines = stop_receipt_live_worker_process_lines(worker)
        assert len(worker_lines) == 1, f"found {len(worker_lines)} live workers: {worker_lines}"
        marker_text = marker.read_text()
        assert marker_text.splitlines() == ["started"], f"marker contained: {marker_text!r}"
    finally:
        release.touch()
        if marker.exists():
            deadline = time.monotonic() + REFRESH_START_TIMEOUT_SECONDS
            while not finished.exists() and time.monotonic() < deadline:
                time.sleep(REFRESH_POLL_SECONDS)
            assert finished.exists()


def test_stop_renderer_matches_gated_hook_output(tmp_path):
    executable = Path(sys.executable).with_name("spendguard")
    env = {**os.environ, "SPENDGUARD_HOME": str(tmp_path), "SPENDGUARD_STOP_REFRESH": "1",
           "SPENDGUARD_NO_AUTOINSTALL": "1"}
    payload = json.dumps({"session_id": SESSION_ID})
    old = subprocess.run([str(executable), "receipt", "--stop-hook"], input=payload, text=True,
                         capture_output=True, env=env, check=True)
    fast = run_stop_renderer(tmp_path)
    assert json.loads(fast.stdout) == json.loads(old.stdout)


if __name__ == "__main__":
    import tempfile
    for check in (test_stop_renderer_warming_and_stale, test_stop_renderer_preserves_cached_output,
                  test_stop_renderer_isolated_interpreter_and_speed, test_stop_renderer_single_flight, test_stop_renderer_matches_gated_hook_output):
        with tempfile.TemporaryDirectory() as directory:
            check(Path(directory))
    print("stop receipt fast renderer: 5 checks passed")
