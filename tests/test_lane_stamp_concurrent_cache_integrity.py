"""Two processes that observe stale lane data leave parseable aggregate cache state."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-stamp-concurrent-cache-integrity-")
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ISOLATION_ARGUMENT = "--owned-temp-home"
ISOLATION_PREFIX = "spendguard-agent-lane-concurrent-"

if len(sys.argv) == 1:
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix=ISOLATION_PREFIX)
    owned_home = os.environ["SPENDGUARD_HOME"]
    try:
        raise SystemExit(subprocess.run(
            [sys.executable, __file__, ISOLATION_ARGUMENT, owned_home],
            env=dict(os.environ, SPENDGUARD_HOME=owned_home), check=False
        ).returncode)
    finally:
        shutil.rmtree(owned_home)

assert len(sys.argv) == 3 and sys.argv[1] == ISOLATION_ARGUMENT
owned_home = Path(sys.argv[2]).resolve(strict=True)
temporary_root = Path(tempfile.gettempdir()).resolve(strict=True)
assert owned_home.parent == temporary_root and owned_home.name.startswith(ISOLATION_PREFIX)
os.environ["SPENDGUARD_HOME"] = str(owned_home)

from spendguard import config  # noqa: E402
from spendguard.analyze.spend_reporting import receipt_tally  # noqa: E402

config.HOME = owned_home
assert Path(config.db_path()).resolve().is_relative_to(owned_home)

WORKER_COUNT = 2
WORKER_WAIT_SECONDS = 20
POLL_INTERVAL_SECONDS = 0.01
WORKER_SOURCE = r'''
import os
import pathlib
import sys
import tempfile
import time
from spendguard import config
from spendguard.analyze.treasury import lane_value

home_arg, worker, count, timeout, poll = sys.argv[1:]
home = pathlib.Path(home_arg).resolve(strict=True)
assert home.parent == pathlib.Path(tempfile.gettempdir()).resolve(strict=True)
assert home == pathlib.Path(os.environ["SPENDGUARD_HOME"]).resolve(strict=True)
config.HOME = home
assert pathlib.Path(config.db_path()).resolve().is_relative_to(home)
waited = False

def coordinated_valued_lanes():
    global waited
    waited = True
    (home / ("ready-" + worker)).touch()
    deadline = time.monotonic() + float(timeout)
    while len(list(home.glob("ready-*"))) < int(count):
        if time.monotonic() > deadline:
            raise RuntimeError("second stale reader did not arrive")
        time.sleep(float(poll))
    return {"fixture-lane"}

lane_value.ledger_valued_lanes = coordinated_valued_lanes
lane_value._subscription_rows = lambda since, valued: iter(())
lane_value.refresh_lane_value_if_stale()
if not waited:
    raise RuntimeError("worker did not observe stale cache")
'''

home = Path(os.environ["SPENDGUARD_HOME"])
path = receipt_tally._receipt_aggregate_cache_path()
assert path.resolve().is_relative_to(owned_home)
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(json.dumps({"unrelated": "preserved"}))
workers = [subprocess.Popen([sys.executable, "-c", WORKER_SOURCE, str(owned_home), str(index), str(WORKER_COUNT),
                             str(WORKER_WAIT_SECONDS), str(POLL_INTERVAL_SECONDS)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
           for index in range(WORKER_COUNT)]
for worker in workers:
    stdout, stderr = worker.communicate(timeout=WORKER_WAIT_SECONDS * WORKER_COUNT)
    assert worker.returncode == 0, (worker.returncode, stdout, stderr)
cache = json.loads(path.read_text())
assert isinstance(cache.get("routed_lane_value"), dict), cache
assert cache.get("unrelated") == "preserved", cache
assert isinstance(cache.get("lane_value_asof"), (int, float)), cache
print("OK both stale processes complete with a valid aggregate cache")
