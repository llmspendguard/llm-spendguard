"""Bridge pytest-fixture-style test files into the repo's subprocess script-runner.

The canonical suite entry is bare ``pytest``, which (per pyproject ``python_files=["test_runner.py"]``
and tests/conftest.py ``pytest_collectstart``) collects ONLY tests/test_runner.py. That runner then
subprocess-runs every other ``tests/test_*.py`` as plain ``python <script>`` in its own isolated
``SPENDGUARD_HOME`` and asserts the process exits 0 with no ``[FAIL]``/``FAIL:`` in stdout.

Some files are written pytest-native — ``def test_x(monkeypatch, tmp_path, ...)`` with bare ``assert``
and no ``__main__`` — so run as a plain script they DEFINE the functions and exit 0 with ZERO assertions
executed (silent false-greens). ``run_pytest_style(ns)`` closes that gap WITHOUT changing the isolation
model: a one-line ``__main__`` in each such file calls it, and it discovers the ``test_*`` functions,
supplies REAL fixtures (``monkeypatch`` via :class:`_pytest.monkeypatch.MonkeyPatch`, ``tmp_path`` via a
fresh temp dir), expands ``@pytest.mark.parametrize``, runs every assertion, prints ``[OK]``/``[FAIL]``,
and returns a nonzero exit code on any failure. An UNKNOWN fixture is a loud failure, never a silent skip.
"""
import hashlib
import inspect
import itertools
import os
import pathlib
import shutil
import sys
import tempfile
import traceback

BRIDGE_OWNED_STARTUP_HOME_ENV = "SPENDGUARD_BRIDGE_OWNED_STARTUP_HOME"
BRIDGE_OWNED_STARTUP_HOME_PID_ENV = "SPENDGUARD_BRIDGE_OWNED_STARTUP_HOME_PID"


def remove_bridge_owned_startup_home(owned_home):
    """Remove only the exact startup home this bridge recorded as its own."""
    if (owned_home and os.environ.get("SPENDGUARD_HOME") == owned_home
            and os.environ.get(BRIDGE_OWNED_STARTUP_HOME_ENV) == owned_home
            and os.environ.get(BRIDGE_OWNED_STARTUP_HOME_PID_ENV) == str(os.getpid())):
        shutil.rmtree(owned_home, ignore_errors=True)


def align_test_startup_home(prefix, *, enabled=True):
    """Preserve runner isolation; re-exec when startup imported config before isolation."""
    if not enabled:
        return os.environ.get("SPENDGUARD_HOME")
    test_home = os.environ.get("SPENDGUARD_HOME")
    if not test_home:
        test_home = tempfile.mkdtemp(prefix=prefix)
        os.environ["SPENDGUARD_HOME"] = test_home
        os.environ[BRIDGE_OWNED_STARTUP_HOME_ENV] = test_home
        os.environ[BRIDGE_OWNED_STARTUP_HOME_PID_ENV] = str(os.getpid())
    owned_home = os.environ.get(BRIDGE_OWNED_STARTUP_HOME_ENV)
    if owned_home == test_home and os.environ.get(BRIDGE_OWNED_STARTUP_HOME_PID_ENV) == str(os.getpid()):
        import atexit
        atexit.register(remove_bridge_owned_startup_home, owned_home)
    cached_config = sys.modules.get("spendguard.config")
    if cached_config is not None and cached_config.HOME != pathlib.Path(test_home):
        os.execv(sys.executable, [sys.executable, *sys.argv])
    return test_home


def _parametrizations(fn):
    """Yield one ``{argname: value}`` dict per parametrized case (one empty dict when not parametrized)."""
    marks = [m for m in (getattr(fn, "pytestmark", []) or [])
             if getattr(m, "name", None) == "parametrize"]
    if not marks:
        return [{}]

    per_mark = []
    for m in marks:
        argnames, argvalues = m.args[0], m.args[1]
        if isinstance(argnames, str):
            names = [a.strip() for a in argnames.split(",") if a.strip()]
        else:
            names = list(argnames)
        cases = []
        for entry in argvalues:
            values = getattr(entry, "values", None)  # unwrap pytest.param(...) (ParameterSet)
            if values is None:
                values = entry if len(names) > 1 else (entry,)
            cases.append(dict(zip(names, values)))
        per_mark.append(cases)

    combined = []
    for combo in itertools.product(*per_mark):
        merged = {}
        for d in combo:
            merged.update(d)
        combined.append(merged)
    return combined


def _call_kwargs(fn, bound, teardowns, unknown_sink):
    """Build kwargs for ``fn``; inject monkeypatch/tmp_path. Record an unknown fixture and return None."""
    kwargs = {}
    for name, param in inspect.signature(fn).parameters.items():
        if name in bound:
            kwargs[name] = bound[name]
        elif name == "monkeypatch":
            from _pytest.monkeypatch import MonkeyPatch

            mp = MonkeyPatch()
            teardowns.append(mp.undo)
            kwargs[name] = mp
        elif name == "tmp_path":
            bridge_tmp_path_owner = tempfile.TemporaryDirectory(prefix="sg-bridge-")
            teardowns.append(bridge_tmp_path_owner.cleanup)
            kwargs[name] = pathlib.Path(bridge_tmp_path_owner.name)
        elif param.default is not inspect.Parameter.empty:
            continue  # not injected, not parametrized, but has a default — let the default stand
        else:
            unknown_sink.append(name)
            return None
    return kwargs


def run_pytest_style(ns):
    """Run every ``test_*`` function in namespace ``ns`` with real fixtures. Return 0 if all pass else 1."""
    module = ns.get("__name__") or "tests"
    tests = sorted((name, obj) for name, obj in ns.items()
                   if name.startswith("test_") and inspect.isfunction(obj))

    ran = 0
    failures = 0
    for name, fn in tests:
        for bound in _parametrizations(fn):
            label = name + ("[" + ",".join(f"{k}={v!r}" for k, v in bound.items()) + "]" if bound else "")
            teardowns = []
            unknown = []
            kwargs = _call_kwargs(fn, bound, teardowns, unknown)
            ran += 1
            try:
                if kwargs is None:
                    failures += 1
                    print(f"[FAIL] {label}: unsupported fixture {unknown[0]!r} "
                          f"(bridge supplies only monkeypatch, tmp_path)")
                    continue
                fn(**kwargs)
                print(f"[OK] {label}")
            except BaseException as exc:  # noqa: BLE001 - surface every failure, never swallow
                failures += 1
                print(f"[FAIL] {label}: {type(exc).__name__}: {exc}")
                print(traceback.format_exc())
            finally:
                for undo in reversed(teardowns):
                    try:
                        undo()
                    except Exception:  # noqa: BLE001 - teardown must not mask the test result
                        pass

    if failures:
        print(f"\n[FAIL] {module}: {failures} failure(s) over {ran} case(s)")
        return 1
    print(f"\n[OK] {module}: {ran} case(s) ran, 0 failures")
    return 0


ROUTE_DEFAULT_HOME_NAME = ".spendguard"
ROUTE_OWNERSHIP_MARKER = ".route-test-owner"
ROUTE_OWNERSHIP_TOKEN_ENV = "SPENDGUARD_ROUTE_TEST_TOKEN"
ROUTE_INHERITED_HOME_ENV = "SPENDGUARD_ROUTE_INHERITED_HOME"


def run_owned_route_child(script, child_args, prefix):
    """Create and attest a fresh child home before launching a ledger-writing test."""
    import secrets
    import subprocess

    with tempfile.TemporaryDirectory(prefix=prefix) as home:
        token = secrets.token_hex()
        (pathlib.Path(home) / ROUTE_OWNERSHIP_MARKER).write_text(token)
        env = dict(os.environ, SPENDGUARD_HOME=home, **{
            ROUTE_OWNERSHIP_TOKEN_ENV: token,
            ROUTE_INHERITED_HOME_ENV: os.environ.get("SPENDGUARD_HOME", ""),
        })
        return subprocess.run([sys.executable, script, *child_args], env=env, check=False).returncode


def require_owned_route_child_home():
    """Refuse an unattested, default, or inherited home before importing project code."""
    home = os.environ.get("SPENDGUARD_HOME")
    token = os.environ.get(ROUTE_OWNERSHIP_TOKEN_ENV)
    inherited = os.environ.get(ROUTE_INHERITED_HOME_ENV)
    if not home or not token or inherited is None:
        raise SystemExit("route child requires an owned home")
    path = pathlib.Path(home).resolve()
    default = pathlib.Path.home() / ROUTE_DEFAULT_HOME_NAME
    if path == default.resolve() or (inherited and path == pathlib.Path(inherited).resolve()):
        raise SystemExit("route child refused default or inherited home")
    try:
        valid = (path / ROUTE_OWNERSHIP_MARKER).read_text() == token
    except OSError:
        valid = False
    if not valid:
        raise SystemExit("route child ownership marker mismatch")
    return str(path)


def snapshot_route_child_home(home):
    """Capture every startup path and each file's content digest."""
    return {str(p.relative_to(home)): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
            for p in home.rglob("*")}


def execute_route_child_with_snapshot(script, child_args, evidence_path):
    """Measure the child's own home immediately before and after running its script."""
    import json
    import runpy

    home = pathlib.Path(os.environ["SPENDGUARD_HOME"])
    before = snapshot_route_child_home(home)
    sys.argv = [script, *child_args]
    try:
        runpy.run_path(script, run_name="__main__")
    finally:
        pathlib.Path(evidence_path).write_text(json.dumps([before, snapshot_route_child_home(home)]))


def verify_route_child_rejects_unowned_home(script, child_args, child_env_overrides):
    """Compare a refused child with interpreter startup in an identical home."""
    import json
    import subprocess

    with tempfile.TemporaryDirectory(prefix="spendguard-route-sentinel-") as root:
        control = pathlib.Path(root) / "control"
        refused = pathlib.Path(root) / "refused"
        marker = "sentinel"
        marker_bytes = b"unchanged"
        for home in (control, refused):
            home.mkdir()
            (home / marker).write_bytes(marker_bytes)
        env = dict(os.environ, **child_env_overrides)
        for key in (ROUTE_OWNERSHIP_TOKEN_ENV, ROUTE_INHERITED_HOME_ENV):
            env.pop(key, None)
        control_result = subprocess.run(
            [sys.executable, "-c", "pass"], env=dict(env, SPENDGUARD_HOME=str(control)), capture_output=True
        )
        evidence_path = pathlib.Path(root) / "child-evidence.json"
        launcher = ("import sys; sys.path.insert(0, sys.argv[1]); "
                    "from _pytest_fixture_bridge import execute_route_child_with_snapshot; "
                    "execute_route_child_with_snapshot(sys.argv[2], sys.argv[4:], sys.argv[3])")
        result = subprocess.run(
            [sys.executable, "-c", launcher, str(pathlib.Path(__file__).parent), script,
             str(evidence_path), *child_args], env=dict(env, SPENDGUARD_HOME=str(refused)), capture_output=True
        )
        control_paths = {p.relative_to(control) for p in control.rglob("*")}
        refused_paths = {p.relative_to(refused) for p in refused.rglob("*")}
        assert control_result.returncode == 0, control_result.stderr
        assert result.returncode != 0 and refused_paths == control_paths, (
            result.returncode, sorted(map(str, control_paths)), sorted(map(str, refused_paths))
        )
        before, after = json.loads(evidence_path.read_text())
        assert before == after, (before, after)
        assert all((home / marker).read_bytes() == marker_bytes for home in (control, refused))
