"""The transcript-source PORT + unified discovery (`spendguard sources`).

"How do we support the tool I use?" should be answered by a plugin, not by editing spendguard — the same shape
`gpu_port` already uses for RunPod/Modal/Lambda. And discovery must never interrogate the user: a first-timer
shouldn't have to know what we support in order to tell us what they run.

Invariants pinned here:
  • a third-party source registered through the port shows up in BOTH `sources` and `scan`, with no special-casing;
  • a broken source warns once and is SKIPPED — it can never break the command or the other sources;
  • discovery is local + free: no network, no LLM, and the user's SOURCE CODE is never read (we look at installed
    packages and known session dirs, which answers better and is far less invasive);
  • keys are never returned or printed — only whether one resolves;
  • LLM vs remote-compute stay separate, as they are everywhere else in spendguard;
  • the `scan` empty state does not dead-end: it falls back to this discovery.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-sources-port-")
import os, sys, tempfile

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-sources-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

# Point the built-in transcript readers at EMPTY dirs under the temp home. Otherwise discover_sources()/scan.collect()
# ingest the machine's REAL ~/.claude transcript corpus (gigabytes) on a cold ledger and blow the suite's 120s budget.
# This test is about the PORT (FakeSource registration), not the real readers, so an empty corpus is the correct fixture.
os.environ["SPENDGUARD_CC_DIR"] = os.path.join(os.environ["SPENDGUARD_HOME"], "projects")
os.environ["SPENDGUARD_CC_SESSIONS_DIR"] = os.path.join(os.environ["SPENDGUARD_HOME"], "sessions")
os.environ["SPENDGUARD_CODEX_DIR"] = os.path.join(os.environ["SPENDGUARD_HOME"], "codex")

import io
import contextlib
import builtins
import glob
import pathlib
import socket
import urllib.request
from spendguard import sources, scan

failures = 0
def check(label, cond):
    global failures
    ok = bool(cond)
    if not ok: failures += 1
    print(f"  [{'OK' if ok else 'FAIL'}] {label}")


class FakeSource:
    """A third-party adapter, exactly as the port documents it."""
    NAME = "Aider"

    def detect(self):
        return True

    def read(self, days=None):
        return {"sessions": 7, "days": ["2026-07-01", "2026-07-05"], "total_usd": 12.5,
                "projects": {"acme": 12.5}, "models": {"gpt-5.5": 12.5}}


class BrokenSource:
    NAME = "Broken"

    def detect(self):
        raise RuntimeError("its config is corrupt")

    def read(self, days=None):
        return {}


class AbsentSource:
    NAME = "NotInstalled"

    def detect(self):
        return False

    def read(self, days=None):
        raise AssertionError("read() must never be called for a source that doesn't detect")


print("-- the port: register a source, it appears everywhere, with no special-casing --")
sources._register_builtins()
sources.register("aider", lambda: FakeSource())
sources.register("absent", lambda: AbsentSource())
names = [n for n, _s in sources.transcript_sources()]
check("a registered, detected source is discovered", "aider" in names)
check("a source that does NOT detect is excluded (and read() never called)", "absent" not in names)
d = sources.discover_sources()
check("it lands in discover() with its numbers", any(t.get("name") == "Aider" and t.get("total_usd") == 12.5
                                                     for t in d["tools"]))
col = scan.collect()
out = scan.render(col)
check("scan sees it through the port, with zero scan-side changes",
      "Aider" in col and col["Aider"]["total_usd"] == 12.5 and col["Aider"]["projects"] == {"acme": 12.5})
check("and it is rendered as a source line", f"  {'Aider':<13} {7:>5} sessions · 2 active days · 2026-07-01 → 2026-07-05" in out.splitlines())

print("-- a broken source is skipped with ONE warning, never fatal --")
sources.register("broken", lambda: BrokenSource())
buf = io.StringIO()
with contextlib.redirect_stderr(buf):
    names2 = [n for n, _s in sources.transcript_sources()]
check("the broken source is skipped", "broken" not in names2)
check("the good ones still work", "aider" in names2)
check("one warning names the skipped source",
      buf.getvalue().splitlines() == ["[spendguard] WARN transcript source 'broken' failed to load (skipped): its config is corrupt"])
check("discover() still returns a full picture", isinstance(sources.discover_sources().get("providers"), list))

print("-- discovery is local, free, and never reads the user's code --")
network_attempts = []
def forbidden_network(*args, **kwargs):
    network_attempts.append((args, kwargs))
    raise AssertionError("discovery attempted network access")


saved_socket = socket.socket
saved_create_connection = socket.create_connection
saved_urlopen = urllib.request.urlopen
socket.socket = forbidden_network
socket.create_connection = forbidden_network
urllib.request.urlopen = forbidden_network
try:
    local_discovery = sources.discover_sources()
    check("no network primitives", isinstance(local_discovery, dict) and not network_attempts)
finally:
    socket.socket = saved_socket
    socket.create_connection = saved_create_connection
    urllib.request.urlopen = saved_urlopen

from spendguard import adapters
saved_adapter_call = adapters.call
llm_attempts = []
def forbidden_discovery_llm(*args, **kwargs):
    llm_attempts.append((args, kwargs))
    raise AssertionError("discovery attempted an LLM call")
adapters.call = forbidden_discovery_llm
try:
    free_discovery = sources.discover_sources()
    check("no LLM/adapters call in the discovery path (finding files is mechanical, not agentic)",
          isinstance(free_discovery, dict) and not llm_attempts)
finally:
    adapters.call = saved_adapter_call

source_fixture_dir = tempfile.mkdtemp(prefix="spendguard-user-source-")
source_fixture = pathlib.Path(source_fixture_dir) / "user_module.py"
source_fixture.write_text("raise AssertionError('must not be read')\n")
opened_source_paths = []
globbed_source_patterns = []
saved_open = builtins.open
saved_glob = glob.glob
saved_path_glob = pathlib.Path.glob


def recording_open(file, *args, **kwargs):
    if pathlib.Path(file).resolve() == source_fixture.resolve():
        opened_source_paths.append(str(file))
    return saved_open(file, *args, **kwargs)


def recording_glob(pattern, *args, **kwargs):
    if str(pattern).endswith("*.py"):
        globbed_source_patterns.append(str(pattern))
    return saved_glob(pattern, *args, **kwargs)


def recording_path_glob(path, pattern):
    if pattern == "*.py":
        globbed_source_patterns.append(str(path / pattern))
    return saved_path_glob(path, pattern)


builtins.open = recording_open
glob.glob = recording_glob
pathlib.Path.glob = recording_path_glob
saved_cwd = os.getcwd()
try:
    os.chdir(source_fixture_dir)
    sources.discover_sources()
finally:
    os.chdir(saved_cwd)
    builtins.open = saved_open
    glob.glob = saved_glob
    pathlib.Path.glob = saved_path_glob
check("it does NOT scan the user's source files (no *.py globbing, no import-grepping)",
      not opened_source_paths and not globbed_source_patterns)

print("-- keys: presence only, never the value --")
os.environ["OPENAI_API_KEY"] = "sk-super-secret-do-not-leak"
provs = sources.providers_paid()
blob = repr(provs) + sources.render(sources.discover_sources())
check("the key VALUE never appears in the data or the render", "sk-super-secret-do-not-leak" not in blob)
oai = [p for p in provs if p["provider"] == "openai"]
check("it reports that a key resolves", oai and oai[0]["resolved"] is True)
check("every provider carries an llm/compute kind", all(p["kind"] in ("llm", "compute") for p in provs))
check("vast.ai is classified as remote compute, not an LLM provider",
      all(p["kind"] == "compute" for p in provs if p["provider"] == "vast"))
check("openai/anthropic are LLM", all(p["kind"] == "llm" for p in provs if p["provider"] in ("openai", "anthropic")))
os.environ.pop("OPENAI_API_KEY", None)

print("-- the render keeps the two axes apart and stays honest --")
r = sources.render(sources.discover_sources())
check("real billed $ and plan-covered value are separate sections",
      "PROVIDERS you pay (real billed $):" in r.splitlines()
      and "AGENT TOOLS on this machine (plan-covered work — value, not billed $):" in r.splitlines())
check("ungated interpreters are surfaced with the fix", "INTERPRETERS that can spend:" in r.splitlines())
check("it states the no-source-code boundary to the user, not just in code comments",
      "  (local + free: resolved keys, agent tools on disk, interpreters with an LLM SDK. Your source code is never read.)" in r.splitlines())

print("-- `scan` empty state falls back to this discovery instead of dead-ending --")
from unittest.mock import patch
with patch.object(sources, "discover_sources", return_value={"providers": [], "venvs": [], "ungated": []}) as empty_discovery:
    empty = scan.render({})
check("empty scan invokes source discovery", empty_discovery.call_count == 1)
check("plugin entry point is shown", "  the `spendguard.providers` entry point). Here's what this machine can spend through anyway:" in empty.splitlines())

print("-- wired into the CLI + help --")
from spendguard import cli
from _script_checks import cli_dispatch_preserves_owner_call
check("`spendguard sources` dispatches",
      cli_dispatch_preserves_owner_call("sources", "spendguard.sources:main", "rest"))
check("it is advertised in the grouped help", "  sources         where can this machine spend? providers · agent tools · ungated venvs" in cli.help_text().splitlines())

print(f"\n{'[FAIL]' if failures else 'OK'} test_sources_port: {failures} failure(s)")
sys.exit(1 if failures else 0)
