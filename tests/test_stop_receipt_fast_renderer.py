"""Regression tests for the isolated Stop-hook receipt renderer."""
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time

RENDERER = Path(__file__).resolve().parents[1] / "src/spendguard/analyze/spend_reporting/stop_receipt_renderer.py"
CACHE_NAME = "stop_receipt_cache.json"
SESSION_ID = "session-test"
STALE_SECONDS = 300
TIMING_RUNS = 5
TIMING_CEILING_SECONDS = 0.20
REFRESH_HOLD_SECONDS = 2
REFRESH_START_TIMEOUT_SECONDS = 5


def run_stop_renderer(home, executable=sys.executable):
    return subprocess.run([sys.executable, "-S", "-I", str(RENDERER), executable],
                          input=json.dumps({"session_id": SESSION_ID}), text=True, capture_output=True,
                          env={**os.environ, "SPENDGUARD_HOME": str(home)}, check=True)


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
        start = time.perf_counter()
        run_stop_renderer(tmp_path)
        elapsed.append(time.perf_counter() - start)
    assert statistics.median(elapsed) < TIMING_CEILING_SECONDS


def test_stop_renderer_single_flight(tmp_path):
    marker = tmp_path / "refreshes"
    worker = tmp_path / "worker"
    worker.write_text(f"#!{sys.executable}\nimport pathlib,time\n"
                      f"p=pathlib.Path({str(marker)!r})\n"
                      f"p.open('a').write('started\\n')\ntime.sleep({REFRESH_HOLD_SECONDS})\n")
    worker.chmod(0o755)
    run_stop_renderer(tmp_path, str(worker))
    deadline = time.monotonic() + REFRESH_START_TIMEOUT_SECONDS
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists()
    run_stop_renderer(tmp_path, str(worker))
    assert marker.read_text().splitlines() == ["started"]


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
