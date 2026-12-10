"""Compare test-created home files against the gated interpreter startup baseline."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile

TEST_TIMEOUT_SECONDS = 120
ROOT = Path(__file__).resolve().parents[1]
base = subprocess.check_output(["git", "merge-base", "HEAD", "origin/main"], cwd=ROOT, text=True).strip()
tracked = subprocess.check_output(["git", "diff", "--name-only", base, "--", "tests"], cwd=ROOT, text=True).splitlines()
untracked = subprocess.check_output(["git", "ls-files", "--others", "--exclude-standard", "tests"], cwd=ROOT, text=True).splitlines()
scripts = sorted(path for path in set(tracked + untracked + sys.argv[1:])
                 if Path(path).name.startswith("test_") and path.endswith(".py") and Path(path).resolve() != Path(__file__).resolve())
def collect_home_file_fingerprints(home):
    return {
        str(path.relative_to(home)): (path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())
        for path in home.rglob("*") if path.is_file()
    }


with tempfile.TemporaryDirectory(prefix="spendguard-agent-home-proof-") as temporary:
    root = Path(temporary)
    failures = []
    for index, script in enumerate(scripts):
        home = root / str(index) / "home"
        home.mkdir(parents=True)
        environment = dict(os.environ, HOME=str(home), TMPDIR=str(root),
                           SPENDGUARD_HOME=str(root / str(index) / "spendguard"))
        subprocess.run([sys.executable, "-c", "pass"], cwd=ROOT, env=environment, check=True)
        baseline = collect_home_file_fingerprints(home)
        try:
            result = subprocess.run([sys.executable, script], cwd=ROOT, env=environment,
                                    capture_output=True, text=True, timeout=TEST_TIMEOUT_SECONDS)
            status = str(result.returncode)
        except subprocess.TimeoutExpired:
            status = "timeout"
        after = collect_home_file_fingerprints(home)
        changed = {name: (baseline.get(name), after.get(name))
                   for name in baseline.keys() | after.keys() if baseline.get(name) != after.get(name)}
        print(f"{script}: baseline={baseline} changed={changed} test_exit={status}", flush=True)
        if changed or status != "0":
            failures.append((script, changed, status))
    assert not failures, failures
