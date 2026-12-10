"""Compare test-created home files against the gated interpreter startup baseline."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile

TEST_TIMEOUT_SECONDS = 120
ISOLATED_TEST_MARKERS = {
    "SPENDGUARD_EMBED_TEST_CHILD": "1",
    "SPENDGUARD_WRITER_TEST_CHILD": "1",
    "SPENDGUARD_SURFACE_TEST_CHILD": "1",
    "SPENDGUARD_CLI_TEST_ISOLATED": "1",
    "SPENDGUARD_PUBLICATION_TEST_CHILD": "1",
}
ROOT = Path(__file__).resolve().parents[1]
base = subprocess.check_output(["git", "merge-base", "HEAD", "origin/main"], cwd=ROOT, text=True).strip()
tracked = subprocess.check_output(["git", "diff", "--name-only", base, "--", "tests"], cwd=ROOT, text=True).splitlines()
untracked = subprocess.check_output(["git", "ls-files", "--others", "--exclude-standard", "tests"], cwd=ROOT, text=True).splitlines()
scripts = sorted(path for path in set(tracked + untracked + sys.argv[1:])
                 if Path(path).name.startswith("test_") and path.endswith(".py") and (ROOT / path).resolve() != Path(__file__).resolve())
def collect_home_file_fingerprints(home):
    return {
        str(path.relative_to(home)): (path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())
        for path in home.rglob("*") if path.is_file()
    }


if os.environ.get("SPENDGUARD_HOME_PROOF_CHILD") != "1":
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-home-check-") as directory:
        root = Path(directory)
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()
        env = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(root / "spendguard"),
                   SPENDGUARD_HOME_PROOF_CHILD="1")
        subprocess.run([sys.executable, "-c", "pass"], cwd=work, env=env, check=True)
        baseline = collect_home_file_fingerprints(home)
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
                                cwd=work, env=env, check=False)
        after = collect_home_file_fingerprints(home)
        print(f"{Path(__file__).name}: baseline={baseline} after={after} test_exit={result.returncode}", flush=True)
        assert baseline == after and result.returncode == 0
    raise SystemExit


with tempfile.TemporaryDirectory(prefix="spendguard-agent-home-proof-") as temporary:
    root = Path(temporary)
    failures = []
    for index, script in enumerate(scripts):
        home = root / str(index) / "home"
        home.mkdir(parents=True)
        work = root / str(index) / "work"
        work.mkdir()
        environment = dict(os.environ, HOME=str(home), TMPDIR=str(root),
                           SPENDGUARD_HOME=str(root / str(index) / "spendguard"),
                           SPENDGUARD_TEST_ISOLATED="1", SPENDGUARD_NO_AUTOINSTALL="1",
                           **ISOLATED_TEST_MARKERS)
        subprocess.run([sys.executable, "-c", "pass"], cwd=work, env=environment, check=True)
        baseline = collect_home_file_fingerprints(home)
        try:
            result = subprocess.run([sys.executable, str(ROOT / script)], cwd=work, env=environment,
                                    capture_output=True, text=True, timeout=TEST_TIMEOUT_SECONDS)
            status = str(result.returncode)
            if result.returncode:
                print(result.stdout, result.stderr, flush=True)
        except subprocess.TimeoutExpired:
            status = "timeout"
        after = collect_home_file_fingerprints(home)
        changed = {name: (baseline.get(name), after.get(name))
                   for name in baseline.keys() | after.keys() if baseline.get(name) != after.get(name)}
        print(f"{script}: baseline={baseline} changed={changed} test_exit={status}", flush=True)
        if changed or status != "0":
            failures.append((script, changed, status))
    assert not failures, failures
