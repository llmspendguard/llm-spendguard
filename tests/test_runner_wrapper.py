"""`spendguard run -- <cmd>` — gate a process WITHOUT writing a startup hook into anyone's interpreter.

Why this exists: `install-hook` writes sitecustomize/usercustomize into a venv. That mechanism became a security
anti-pattern on 2026-03-24, when litellm 1.82.8 shipped a malicious `litellm_init.pth` that ran a credential
stealer at every interpreter start. Same mechanism class, same product category. The wrapper does what
`ddtrace-run`/`opentelemetry-instrument` do — bootstrap dir on the CHILD's PYTHONPATH — so:
  • nothing is written into site-packages and nothing persists after the process exits;
  • the effect is scoped to ONE command;
  • the bootstrap is generated locally (never downloaded) and printable with `--show` for review;
  • it CHAINS to a host's own sitecustomize instead of shadowing it;
  • it is fail-open — a broken gate must never stop the user's job.
Offline: no network, no model calls; the child is a plain python -c.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-runner-wrapper-")
import os, subprocess, sys, tempfile
import atexit
import contextlib
import io
import shutil
import venv
from unittest.mock import patch

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-runner-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from spendguard import runner

failures = 0
def check(label, cond):
    global failures
    ok = bool(cond)
    if not ok: failures += 1
    print(f"  [{'OK' if ok else 'FAIL'}] {label}")


print("-- the bootstrap is generated locally, reviewable, and self-contained --")
d = runner.bootstrap_dir()
boot = os.path.join(d, "sitecustomize.py")
src = open(boot).read()
check("bootstrap file written under SPENDGUARD_HOME (not site-packages)",
      os.path.isfile(boot) and os.environ["SPENDGUARD_HOME"] in boot)
check("regenerating is idempotent", runner.bootstrap_dir() == d and open(boot).read() == src)
open(boot, "w").write("# tampered\n")
runner.bootstrap_dir()
check("a tampered bootstrap is restored from source on next run", open(boot).read() == src)

print("-- env scoping: PYTHONPATH prepend, nothing global --")
e = runner.child_env({"PATH": "/usr/bin", "PYTHONPATH": "/existing/path"})
check("bootstrap dir is PREPENDED (wins over any other sitecustomize)", e["PYTHONPATH"].startswith(d))
check("an existing PYTHONPATH is preserved, not clobbered", "/existing/path" in e["PYTHONPATH"])
check("marks the child so doctor can explain why it's gated", e.get("SPENDGUARD_VIA_RUN") == "1")
check("os.environ itself is untouched", "SPENDGUARD_VIA_RUN" not in os.environ)
e2 = runner.child_env({"PATH": "/usr/bin"})
check("no prior PYTHONPATH → just the bootstrap dir", e2["PYTHONPATH"] == d)

print("-- END-TO-END: a child process is armed BEFORE its own code runs, only under the wrapper --")
# The suite interpreter can already have a gate hook. Use a clean interpreter
# fixture so the negative control really exercises an unhooked host.
_wrapper_venv = tempfile.mkdtemp(prefix="sg-wrapper-venv-")
atexit.register(shutil.rmtree, _wrapper_venv, ignore_errors=True)
_wrapper_builder = venv.EnvBuilder(with_pip=False, system_site_packages=True)
_wrapper_context = _wrapper_builder.ensure_directories(_wrapper_venv)
_wrapper_builder.create(_wrapper_venv)
_wrapper_python = _wrapper_context.env_exec_cmd
_wrapper_probe_env = dict(os.environ)
_wrapper_probe_env["PYTHONNOUSERSITE"] = "1"
_wrapper_probe_env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.dirname(runner.__file__)))
PROBE = "import sys; print('ARMED' if 'spendguard' in sys.modules else 'BARE')"
bare = subprocess.run([_wrapper_python, "-c", PROBE], capture_output=True, text=True,
                      env=_wrapper_probe_env)
check("without the wrapper the child is NOT gated", bare.stdout.strip() == "BARE")
wrapped = subprocess.run([_wrapper_python, "-c", PROBE], capture_output=True, text=True,
                         env=runner.child_env(_wrapper_probe_env))
check("with the wrapper the gate is armed before user code", wrapped.stdout.strip() == "ARMED")
check("the wrapper adds no stderr noise on a clean run", wrapped.stderr.strip() == "")

broken_gate = tempfile.mkdtemp(prefix="broken-gate-")
open(os.path.join(broken_gate, "spendguard.py"), "w").write("raise RuntimeError('broken gate')\n")
fail_open_env = dict(_wrapper_probe_env)
fail_open_env["PYTHONPATH"] = runner.bootstrap_dir() + os.pathsep + broken_gate
fail_open = subprocess.run([_wrapper_python, "-c", "print('HOST-RAN')"], capture_output=True, text=True,
                           env=fail_open_env)
check("it is fail-OPEN (a broken gate never stops the job)",
      fail_open.returncode == 0 and fail_open.stdout.strip() == "HOST-RAN")

network_attempts = []
def _record_network(*args, **kwargs):
    network_attempts.append((args, kwargs))
    raise AssertionError("bootstrap attempted network access")

with patch.dict(os.environ, {"GATE_DISABLE": "1"}), patch("spendguard.install") as install_probe, patch("socket.socket.connect", _record_network), patch("socket.create_connection", _record_network), \
        patch("urllib.request.urlopen", _record_network):
    exec(compile(open(boot).read(), boot, "exec"), {"__file__": boot, "__name__": "sitecustomize_probe"})
check("bootstrap invokes gate installation", install_probe.call_count == 1)
check("no network/download occurs while executing the bootstrap", not network_attempts)

print("-- the child's own sitecustomize still runs (we chain, never shadow) --")
host = tempfile.mkdtemp(prefix="host-site-")
open(os.path.join(host, "sitecustomize.py"), "w").write("print('HOST-SITECUSTOMIZE-RAN')\n")
env = runner.child_env(_wrapper_probe_env)
env["PYTHONPATH"] = env["PYTHONPATH"] + os.pathsep + host
r = subprocess.run([_wrapper_python, "-c", PROBE], capture_output=True, text=True, env=env)
check("host sitecustomize executed and the gate is still armed",
      r.stdout.splitlines() == ["HOST-SITECUSTOMIZE-RAN", "ARMED"])

print("-- exit codes + argument handling --")
check("no command → usage, exit 2", runner.main([]) == 2)
check("bare `--` → usage, exit 2", runner.main(["--"]) == 2)
check("--show prints the bootstrap, exit 0", runner.main(["--show"]) == 0)
check("missing binary → 127 (shell convention), not a traceback",
      runner.main(["definitely-not-a-real-binary-xyz"]) == 127)

print("-- the CLI exposes it, and a missing prerequisite is ONE clean line (not a traceback) --")
from spendguard import cli
from _script_checks import cli_dispatch_preserves_owner_call
check("`spendguard run` is dispatched",
      cli_dispatch_preserves_owner_call("run", "spendguard.runner:main", "rest"))
def _boom(argv=None):
    raise RuntimeError("OPENAI_API_KEY not found (set it in the environment, or add it to /x/keys.env)")


_real = cli._dispatch
cli._dispatch = _boom
try:
    rc = cli.main(["report"])
finally:
    cli._dispatch = _real
check("a missing key exits 1 cleanly rather than raising", rc == 1)

cli._dispatch = lambda argv=None: (_ for _ in ()).throw(BrokenPipeError())
try:
    rc = cli.main(["report"])
finally:
    cli._dispatch = _real
check("main() survives a broken pipe (`spendguard report | head`)", rc == 0)

print("-- a missing command names the one this host DOES have (macOS has no bare `python`) --")
from spendguard import runner as _rn
buf = io.StringIO()
with patch.object(_rn.os, "execvpe", side_effect=FileNotFoundError), \
        patch.object(_rn, "_near_miss", return_value="python3") as suggestion, \
        contextlib.redirect_stderr(buf):
    rc = _rn.main(["--", "python", "job.py"])
check("exits 127 (the shell's own 'not found' code), never 0", rc == 127)
check("the missing command is passed to the suggestion lookup", suggestion.call_args.args == ("python",))
check("the suggestion prints a complete usable command", buf.getvalue() ==
      "spendguard run: command not found: python\n"
      "  this host has 'python3' — try: spendguard run -- python3 job.py\n")
with patch.object(_rn.os, "execvpe", side_effect=OSError("probe stop")) as exec_probe, \
        contextlib.redirect_stderr(io.StringIO()):
    exec_rc = _rn.main(["requested-binary", "job.py"])
check("but it NEVER substitutes a binary the user didn't name (suggestion only)",
      exec_rc == 126 and exec_probe.call_args.args[:2] ==
      ("requested-binary", ["requested-binary", "job.py"]))
check("a genuinely unknown command gets no invented suggestion",
      _rn._near_miss("zzz-not-a-real-command") is None)

print(f"\n{'[FAIL]' if failures else 'OK'} test_runner_wrapper: {failures} failure(s)")
sys.exit(1 if failures else 0)
