"""Regression guards for resumable complete-line transcript caching."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-overage-offset-resume-")
import contextlib
import io
import json
import os
import tempfile
from unittest.mock import patch

os.environ.pop("SPENDGUARD_TEST_ISOLATED", None)
os.environ["SPENDGUARD_CC_DIR"] = tempfile.mkdtemp()
from spendguard import claudecode  # noqa: E402
from spendguard.store.spend_search import ledger_read_accessors  # noqa: E402

path = os.path.join(os.environ["SPENDGUARD_CC_DIR"], "session.jsonl")
line = json.dumps({"timestamp": "2026-10-02T00:00:00Z", "quotaLimits": {
    "rateLimitType": "seven_day", "resetsAt": 1802000000}}).encode() + b"\n"
with open(path, "wb") as stream:
    stream.write(line)
original = claudecode._parse_overage_transcript


def scan_with_probe():
    calls = []
    def probe(*args, **kwargs):
        calls.append(kwargs.get("offset", 0))
        return original(*args, **kwargs)
    with patch.object(claudecode, "_parse_overage_transcript", side_effect=probe):
        result = claudecode._overage_events()
    return result, calls


def fresh():
    result = original(path)
    result["weekly_resets"] = sorted(set(result["weekly_resets"]))
    return result


cold, _ = scan_with_probe()
with open(path, "ab") as stream:
    stream.write(line)
appended, calls = scan_with_probe()
assert calls == [len(line)] and appended == fresh(), ("append resume", calls)
print("PASS append resume")
with open(path, "ab") as stream:
    stream.write(line[:len(line) // 2])
partial, calls = scan_with_probe()
assert partial == appended and calls == [len(line) * 2], "partial line"
with open(path, "ab") as stream:
    stream.write(line[len(line) // 2:])
completed, calls = scan_with_probe()
assert completed == fresh() and calls == [len(line) * 2] and len(completed["weekly_hits"]) == 3
print("PASS partial trailing line")
with open(path, "r+b") as stream:
    stream.write(line.replace(b"seven_day", b"five_hour"))
rewritten, calls = scan_with_probe()
assert calls == [0] and rewritten == fresh() and claudecode.OVERAGE_CACHE_STATS.get("prefix_changed") == 1
print("PASS rewrite detection")
with open(path, "wb") as stream:
    stream.write(line)
truncated, calls = scan_with_probe()
assert calls == [0] and truncated == fresh() and claudecode.OVERAGE_CACHE_STATS.get("truncated") == 1
replacement = path + ".new"
with open(replacement, "wb") as stream:
    stream.write(line * 2)
os.replace(replacement, path)
replaced, calls = scan_with_probe()
assert calls == [0] and replaced == fresh() and claudecode.OVERAGE_CACHE_STATS.get("inode_replaced") == 1
print("PASS truncation and inode replacement")

# A duplicate event changes the transcript but not the observed window or attribution.
class EvidenceRow:
    def __init__(self, values):
        self.values = values


def evidence_for_windows(windows):
    assert windows
    return [("2026-10", 10)], [EvidenceRow(("2026-10", "session", 2))], []


def attribution():
    with patch.object(ledger_read_accessors, "resolve_read_cc_attribution_evidence", evidence_for_windows):
        with contextlib.redirect_stdout(io.StringIO()):
            return json.dumps(claudecode.attribute_overage(top=0), sort_keys=True)

os.remove(claudecode._overage_events_cache_path())
first = attribution()
second = attribution()
with open(path, "ab") as stream:
    stream.write(line)
third = attribution()
assert first == second == third and json.loads(first) == {"session": 10.0}
print("PASS attribution cold warm append parity")
