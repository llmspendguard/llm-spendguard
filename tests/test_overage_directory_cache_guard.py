"""Directory discovery and attribution cache regression guards; run as a script."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-overage-directory-cache-guard-")
import contextlib
import io
import json
import os
import tempfile
import time
from unittest.mock import patch

os.environ.pop("SPENDGUARD_TEST_ISOLATED", None)
DIRECTORY_AGE_NS = 120_000_000_000
root = tempfile.mkdtemp(prefix="cc-directory-cache-")
os.environ["SPENDGUARD_CC_DIR"] = root
from spendguard import claudecode  # noqa: E402
from spendguard.store.spend_search import ledger_read_accessors  # noqa: E402

project = os.path.join(root, "project")
os.mkdir(project)
first = os.path.join(project, "first.jsonl")
line = json.dumps({"timestamp": "2026-10-02T00:00:00Z", "quotaLimits": {
    "rateLimitType": "seven_day", "resetsAt": 1802000000}}) + "\n"
with open(first, "w") as stream:
    stream.write(line)
# Make the initial directory entries safely older than any racy timestamp window.
old_ns = time.time_ns() - DIRECTORY_AGE_NS
for directory in (root, project):
    os.utime(directory, ns=(old_ns, old_ns))

class DirectoryEvidenceRow:
    def __init__(self, values):
        self.values = values


def directory_evidence(windows):
    assert windows
    return [("2026-10", 10)], [DirectoryEvidenceRow(("2026-10", "first", 2))], []


def directory_attribution():
    with patch.object(ledger_read_accessors, "resolve_read_cc_attribution_evidence", directory_evidence):
        with contextlib.redirect_stdout(io.StringIO()):
            return json.dumps(claudecode.attribute_overage(top=0), sort_keys=True)


def directory_fresh_attribution():
    with patch.dict(os.environ, {"SPENDGUARD_TEST_ISOLATED": "1"}), patch.object(
            claudecode, "_walk_session_files", claudecode._walk_session_files_uncached):
        return directory_attribution()


def directory_fresh_events():
    with patch.dict(os.environ, {"SPENDGUARD_TEST_ISOLATED": "1"}), patch.object(
            claudecode, "_walk_session_files", claudecode._walk_session_files_uncached):
        return claudecode._overage_events()


cold = directory_attribution()
with patch.object(claudecode, "_session_cache_scan", wraps=claudecode._session_cache_scan) as scan:
    warm = directory_attribution()
    assert scan.call_count == 1, ("one scan per attribution", scan.call_count)
assert cold == warm
print("PASS one scan per attribution and cold/warm parity")

real_scandir = os.scandir
real_stat = os.stat
listed = []
statted = []
def count_directory_listing(path):
    listed.append(os.fspath(path))
    return real_scandir(path)

def count_directory_stat(path, *args, **kwargs):
    statted.append(os.fspath(path))
    return real_stat(path, *args, **kwargs)

with patch.object(os, "scandir", side_effect=count_directory_listing), patch.object(os, "stat", side_effect=count_directory_stat):
    claudecode._overage_events()
assert project not in listed and first in statted, ("warm directory reuse and file stat", listed, statted)
print("PASS unchanged directory reused and known file statted")

before = os.stat(project).st_mtime_ns
second = os.path.join(project, "second.jsonl")
with open(second, "w") as stream:
    stream.write(line)
assert os.stat(project).st_mtime_ns != before, "filesystem did not update parent directory mtime on create"
assert claudecode._overage_events() == directory_fresh_events()
assert directory_attribution() == directory_fresh_attribution()
print("PASS new file and warm-after-new-file parity")

with open(first, "a") as stream:
    stream.write(line)
assert claudecode._overage_events() == directory_fresh_events()
assert directory_attribution() == directory_fresh_attribution()
print("PASS append detection and warm-after-append parity")

session = os.path.join(project, "session")
os.mkdir(session)
subagents = os.path.join(session, "subagents")
os.mkdir(subagents)
with open(os.path.join(subagents, "agent.jsonl"), "w") as stream:
    stream.write(line)
assert claudecode._overage_events() == directory_fresh_events()
os.remove(second)
assert claudecode._overage_events() == directory_fresh_events()
print("PASS new subagents directory and deleted file")

# Simulate a create in the same filesystem timestamp tick as the cached scan.
racy_ns = time.time_ns()
os.utime(project, ns=(racy_ns, racy_ns))
claudecode._overage_events()
with open(os.path.join(project, "same-tick.jsonl"), "w") as stream:
    stream.write(line)
os.utime(project, ns=(racy_ns, racy_ns))
assert claudecode._overage_events() == directory_fresh_events()
print("PASS racy same-tick creation")
