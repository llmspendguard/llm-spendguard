"""`spendguard config` and `spendguard init` — both generated from config_schema.SETTINGS,
so they always match the code. `config` shows resolved values + where each came from; `init`
runs the interview and writes ~/.spendguard/config.json (+ email.json), leaving API keys to env.
"""
from spendguard.generate.execution import execution_accessors as _execution_accessors
from . import platform_accessors as _platform_accessors
from .platform_accessors import _PTH_SENTINEL, _SENTINEL
from .platform_accessors import USER_SITE_DISTRIBUTION_NAME as _SPENDGUARD_DISTRIBUTION_NAME
from .offline_python_build import PYTHON_BUILD_PROJECT_FILENAME

from ..capability_cli_parsing import add_registered_cli_argument, registered_cli_option_token
import os, json
import contextlib
import importlib
import importlib.util
import sys
import fcntl
from pathlib import Path
import threading
import time
from .. import config, config_schema


def manifest_egg_link_exists(distribution_name: str, normalized: str) -> bool:
    """Check interpreter search paths for legacy editable metadata."""
    names = {f"{distribution_name}.egg-link", f"{normalized}.egg-link"}
    return any((Path(entry) / name).is_file() for entry in sys.path if entry for name in names)


def manifest_origin_install_kind(metadata_root, site_root, import_package_name, project_name, egg_suffix, editable_kind, wheel_kind):
    """Resolve install kind and source project from the imported package origin."""
    spec = importlib.util.find_spec(import_package_name)
    origin = Path(spec.origin).resolve() if spec and spec.origin else None
    if not origin:
        return None, None
    source_project = next((root for root in (site_root, site_root.parent)
                           if (root / project_name).is_file()), None)
    if (metadata_root.suffix == egg_suffix
            and origin.is_relative_to(site_root) and source_project is not None):
        return editable_kind, str(source_project)
    return (wheel_kind if origin.is_relative_to(site_root) else editable_kind), None



# THE MARK THAT SAYS WE WROTE THIS FILE. Ownership used to be tested with `"spendguard" in contents`,
# which any file merely MENTIONING spendguard satisfies — including a user's own sitecustomize with a
# comment about it. --uninstall then deleted a hook we never created, and the install path treated it as
# ours to overwrite. A distinctive marker we emit ourselves is the only honest test of authorship, and
# deleting someone else's interpreter hook is not something they can recover from here.
_LEGACY_SITECUSTOMIZE_BODY = '''# Auto-installs the spendguard cost gate for every process in this venv (the `spendguard` package).
# Kill switches checked HERE first, before the import, so disabling works even if the package is broken:
#   GATE_DISABLE=1 (per-run)  OR  `spendguard off` (persistent flag).  Nuclear option: delete this file.
import os, sys
from pathlib import Path
_home = os.environ.get("SPENDGUARD_HOME") or str(Path.home() / ".spendguard")
if os.environ.get("GATE_DISABLE") != "1" and not os.path.exists(os.path.join(_home, "disabled")):
    try:
        import spendguard
        spendguard.install()
    except Exception as _e:  # never let the gate break a process
        sys.stderr.write(f"[sitecustomize] spendguard not installed: {_e}\\n")
'''
_PTH_NAME = "spendguard_gate_hook.pth"
_SITECUSTOMIZE_HOOK_NAME = "sitecustomize.py"
HOOK_FREE_VENV_MARKER = ".spendguard-hook-free"
VENV_VERSION_PIN_MARKER = ".spendguard-version-pin"


def validate_venv_pin_version(value):
    """Validate an unadorned PEP 440 version without modifying it."""
    if not value or value != value.strip():
        raise ValueError("version pin must contain exactly one version")
    distribution_packaging_evaluate("versions", [[value, value]])
    return value


def read_venv_version_pin(venv_path):
    """Read the single PEP 440 version recorded in a venv, or None when absent."""
    marker = Path(venv_path) / VENV_VERSION_PIN_MARKER
    try:
        value = marker.read_text(encoding="utf-8")
    except NotADirectoryError:
        if Path(venv_path).is_file():
            return None
        raise
    except FileNotFoundError as exc:
        if marker.is_symlink():
            raise ValueError(f"malformed version pin at {marker}: dangling symbolic link") from exc
        return None
    try:
        validate_venv_pin_version(value)
    except ValueError as exc:
        raise ValueError(f"malformed version pin at {marker}: {exc}") from exc
    return value


def expected_venv_version(venv_path, release_version):
    """Return the venv's valid pin, or the release when no pin exists."""
    return read_venv_version_pin(venv_path) or release_version


def write_venv_version_pin(venv_path, version):
    """Atomically publish a version pin, or clear the marker when version is None."""
    marker = Path(venv_path) / VENV_VERSION_PIN_MARKER
    if version is None:
        marker.unlink(missing_ok=True)
    else:
        validate_venv_pin_version(version)
        from .distribution_user_site import publish_distribution_private_text
        publish_distribution_private_text(marker, version)


def set_venv_version_pin(venv: str, version: str):
    """Pin a virtual environment to an already installed spendguard version."""
    if not (Path(venv) / "pyvenv.cfg").is_file():
        raise ValueError(f"not a virtual environment: {venv}")
    write_venv_version_pin(venv, version)
    print(f"{venv}: pinned to {version}")
    return {"venv": venv, "version": version, "pinned": True}


def show_venv_version_pin(venv: str):
    """Show the version pin stored in a virtual environment."""
    version = read_venv_version_pin(venv)
    print(f"{venv}: pinned to {version}" if version else f"{venv}: not pinned")
    return {"venv": venv, "version": version, "pinned": version is not None}


def clear_venv_version_pin(venv: str):
    """Clear a virtual environment's version pin."""
    try:
        version = read_venv_version_pin(venv)
    except ValueError:
        version = "malformed"
    if version is None:
        print(f"{venv}: not pinned")
        return {"venv": venv, "version": None, "pinned": False}
    write_venv_version_pin(venv, None)
    print(f"{venv}: cleared pin {version}")
    return {"venv": venv, "version": version, "pinned": False}


def distribution_venv_is_hook_free(venv_path):
    """Recognize declared test roles even before their marker has been written."""
    from .hook_free_venv_roles import HOOK_FREE_TEST_VENV_ROLES

    venv = Path(venv_path)
    return venv.name in HOOK_FREE_TEST_VENV_ROLES.values() or (venv / HOOK_FREE_VENV_MARKER).is_file()


_FILEPROVIDER_XATTR_PREFIX = "com.apple.fileprovider."
_GATED_SDKS = ("openai", "anthropic", "httpx")
_STARTUP_GATE_PROBE_HOME_PREFIX = "spendguard-startup-probe-"
_SPENDGUARD_HOME_ENVIRONMENT_VARIABLE = "SPENDGUARD_HOME"
# A venv may see the base interpreter's user site but does not own it.
_EDITABLE_SITE_PROBE = (
    "import json,site,sys,sysconfig;"
    "p=sysconfig.get_paths(scheme=sysconfig.get_preferred_scheme('user')) "
    "if len(sys.argv)>1 else sysconfig.get_paths();"
    "p['user_site']=site.getusersitepackages() if sys.prefix == sys.base_prefix and site.ENABLE_USER_SITE else None;"
    "p['search_order']=sys.path; print(json.dumps(p))"
)
_EDITABLE_USER_SCHEME_PROBE = '''
import json, os, sys, sysconfig
from pathlib import Path
site = Path(sysconfig.get_paths()["purelib"])
while not site.exists():
    site = site.parent
print(json.dumps(sys.prefix == sys.base_prefix and not os.access(site, os.W_OK)))
'''
_EDITABLE_USER_OPTION = "--user"
_EDITABLE_INSTALL_OPTIONS = ("--no-cache-dir",)
_WHEEL_UPGRADE_OPTION = "-U"
_WHEEL_NO_INDEX_OPTION = "--no-index"
_WHEEL_FIND_LINKS_OPTION = "--find-links"
_PEP517_EDITABLE_INSTALL_OPTION = "--use-pep517"
_NO_BUILD_ISOLATION_OPTION = "--no-build-isolation"
_PIP_NO_INDEX_ENVIRONMENT_VARIABLE = "PIP_NO_INDEX"
_PIP_NO_INDEX_ENABLED_VALUE = "1"
_PIP_FALSE_ENVIRONMENT_VALUES = frozenset(("", "0", "false", "no", "off"))
_SETUPTOOLS_DISTRIBUTION_NAME = "setuptools"
_CONSUMER_PIP_TIMEOUT_ATTEMPTS = 2
_USER_SITE_INSTALL_PROBE_TIMEOUT_SECONDS = 30
_SETUPTOOLS_VERSION_PROBE = (
    "import importlib.metadata as m;"
    "import setuptools;"
    "print(m.version('setuptools'))"
)


def purge_shadowing_in_tree_egg_info(repo_root):
    """Remove only stale package metadata contained by this checkout's source root."""
    import shutil
    from pathlib import Path
    source_root = (Path(repo_root) / "src").resolve()
    removed = []
    for candidate in source_root.glob("*.egg-info"):
        resolved = candidate.resolve()
        if not resolved.is_relative_to(source_root):
            continue
        shutil.rmtree(resolved)
        removed.append(str(resolved))
    return removed


def _declared_setuptools_build_requirement(repo_root):
    """Return this checkout's setuptools build requirement from its pyproject SSOT."""
    import tomllib
    from pathlib import Path
    build_configuration = tomllib.loads((Path(repo_root) / PYTHON_BUILD_PROJECT_FILENAME).read_text())
    build_requirements = build_configuration["build-system"]["requires"]
    for requirement_text, requirement_name in distribution_packaging_evaluate("requirements", build_requirements):
        if requirement_name.lower() == _SETUPTOOLS_DISTRIBUTION_NAME:
            return requirement_text
    raise RuntimeError("pyproject.toml build-system.requires does not declare setuptools")


def _consumer_has_satisfying_setuptools(python_executable, setuptools_requirement, timeout):
    """Mechanically verify that the target interpreter can import the declared setuptools version."""
    import subprocess
    probe_result = subprocess.run(
        [str(python_executable), "-c", _SETUPTOOLS_VERSION_PROBE],
        capture_output=True, text=True, timeout=timeout)
    return (probe_result.returncode == 0
            and distribution_packaging_evaluate("satisfies", [[setuptools_requirement, probe_result.stdout.strip()]])[0])


def _pip_index_is_disabled(environment):
    configured_value = environment.get(_PIP_NO_INDEX_ENVIRONMENT_VARIABLE)
    return (configured_value is not None
            and configured_value.strip().lower() not in _PIP_FALSE_ENVIRONMENT_VALUES)


def consumer_editable_install_options(backend_is_importable, *, wheel_cache=None):
    """Return editable pip options for the available build backend."""
    isolation_options = (_NO_BUILD_ISOLATION_OPTION,) if backend_is_importable else ()
    options = [_PEP517_EDITABLE_INSTALL_OPTION, *isolation_options, *_EDITABLE_INSTALL_OPTIONS]
    if wheel_cache is not None:
        options.extend((_WHEEL_NO_INDEX_OPTION, _WHEEL_FIND_LINKS_OPTION, str(wheel_cache)))
    return options


def _consumer_editable_install_command(python_executable, repo_root, timeout, environment=None, *, wheel_cache=None):
    """Build the editable consumer pip command."""
    setuptools_requirement = _declared_setuptools_build_requirement(repo_root)
    backend_is_importable = _consumer_has_satisfying_setuptools(
        python_executable, setuptools_requirement, timeout)
    if not backend_is_importable and _pip_index_is_disabled(os.environ if environment is None else environment):
        raise RuntimeError(
            "editable build backend unavailable offline: "
            f"{setuptools_requirement} not importable in {python_executable} and no index")
    options = consumer_editable_install_options(backend_is_importable, wheel_cache=wheel_cache)
    import subprocess
    scheme_probe = subprocess.run(
        [str(python_executable), "-c", _EDITABLE_USER_SCHEME_PROBE],
        env=environment, capture_output=True, text=True, timeout=timeout, check=True)
    if json.loads(scheme_probe.stdout):
        options.append(_EDITABLE_USER_OPTION)
    return [str(python_executable), "-m", "pip", "install", "-e", str(repo_root), *options]


def run_consumer_pip_with_timeout_retry(command, timeout, *, environment=None, execute=None):
    """Retry a timed-out pip process once; name exhaustion as retryable."""
    import subprocess
    for attempt in range(_CONSUMER_PIP_TIMEOUT_ATTEMPTS):
        try:
            return (execute or subprocess.run)(command, capture_output=True, text=True, timeout=timeout, **({"env": environment} if environment is not None else {}))
        except subprocess.TimeoutExpired as exc:
            if attempt + 1 == _CONSUMER_PIP_TIMEOUT_ATTEMPTS:
                raise RuntimeError(
                    f"pip install timeout: retryable after {_CONSUMER_PIP_TIMEOUT_ATTEMPTS} "
                    f"attempts of {timeout} seconds each") from exc


def verify_refreshed_editable_records(python_executable, repo_root, expected_version, timeout, environment, *, execute=None, user_scheme=False):
    """Quarantine stale records transactionally and verify the remaining installation."""
    import subprocess
    import tomllib
    from importlib.metadata import PathDistribution
    from . import distribution_user_site
    project = tomllib.loads((Path(repo_root) / PYTHON_BUILD_PROJECT_FILENAME).read_text())["project"]["name"]
    probe_command = [str(python_executable), "-c", _EDITABLE_SITE_PROBE]
    if user_scheme:
        probe_command.append(_EDITABLE_USER_OPTION)
    result = (execute or subprocess.run)(probe_command, env=environment,
                                        capture_output=True, text=True, timeout=timeout, check=True)
    paths = json.loads(result.stdout)
    sites = sorted({Path(paths[key]).resolve() for key in ("purelib", "platlib", "user_site") if paths.get(key)})
    quarantine_root = _platform_accessors.resolve_distribution_config_value(
        distribution_user_site.USER_SITE_QUARANTINE_SETTING)
    with contextlib.ExitStack() as locks:
        for site in sites:
            locks.enter_context(distribution_user_site.lock_distribution_user_site_processes(site, quarantine_root))
        records = []
        seen = set()
        for site in sites:
            artifacts = distribution_user_site.recorded_distribution_user_artifacts(site, project)
            for path in artifacts:
                resolved = path.resolve()
                if path.suffix == ".dist-info" and resolved not in seen:
                    seen.add(resolved)
                    records.append((site, path, PathDistribution(path).version, artifacts))
        matching = [record for record in records if record[2] == expected_version]
        purelib = Path(paths["purelib"]).resolve()
        search_order = [Path(path or ".").resolve() for path in paths.get("search_order", [])]
        search_order.extend(site for site in [purelib, *sites] if site not in search_order)
        if len(matching) > 1:
            matching.sort(key=lambda record: search_order.index(record[0]))
            matching = matching[:1]
        quarantines = []
        committed_quarantines = []
        stale_by_site = {}
        try:
            if len(matching) == 1:
                current_record = PathDistribution(matching[0][1])
                current_owned = {matching[0][0] / str(item) for item in current_record.files or ()}
                for site, path, version, artifacts in records:
                    if path == matching[0][1]:
                        continue
                    owned = {path}
                    for item in PathDistribution(path).files or ():
                        candidate = site / str(item)
                        if candidate in artifacts and candidate not in current_owned:
                            owned.add(candidate)
                    stale_by_site.setdefault(site, set()).update(owned)
                for site, owned in stale_by_site.items():
                    quarantines.append(distribution_user_site.quarantine_distribution_user_artifacts(
                        site, sorted(owned), quarantine_root))
            remaining = {(path.resolve(), PathDistribution(path).version)
                         for site in sites
                         for path in distribution_user_site.recorded_distribution_user_artifacts(site, project)
                         if path.suffix == ".dist-info"}
            if len(remaining) != 1 or next(iter(remaining))[1] != expected_version:
                raise RuntimeError(f"editable install records do not match source version {expected_version}: {remaining}")
            for quarantine in quarantines:
                distribution_user_site.commit_distribution_user_quarantine(quarantine)
                committed_quarantines.append(quarantine)
        except BaseException as failure:
            if committed_quarantines:
                def quarantine_site(quarantine):
                    audit = Path(quarantine) / distribution_user_site.USER_SITE_AUDIT_FILENAME
                    return json.loads(audit.read_text())["site"]
                committed_sites = [quarantine_site(item) for item in committed_quarantines]
                pending_sites = [quarantine_site(item) for item in quarantines if item not in committed_quarantines]
                raise RuntimeError(f"PARTIAL-COMMIT: committed sites: {committed_sites}; pending sites: {pending_sites}") from failure
            for quarantine in reversed(quarantines):
                try:
                    distribution_user_site.restore_quarantined_distribution_user_artifacts(quarantine)
                except BaseException as restore_failure:
                    failure.add_note(f"quarantine restoration failed: {restore_failure}")
            raise
        for site in stale_by_site:
            distribution_user_site.prune_distribution_user_site_backups(
                site, quarantine_root,
                int(_platform_accessors.resolve_distribution_config_value(
                    distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING)))


def refuse_pinned_consumer_refresh(python_executable):
    """Refuse a package refresh when its target venv has any version pin."""
    consumer_root = Path(python_executable).parent.parent
    if (consumer_root / "pyvenv.cfg").is_file():
        try:
            pinned = read_venv_version_pin(consumer_root)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"refusing to refresh {consumer_root}: {exc}") from exc
        if pinned is not None:
            raise RuntimeError(f"refusing to refresh {consumer_root}: pinned to {pinned}")


def refresh_consumer_editable_package(python_executable, repo_root, timeout, *, execute=None, expected_version=None, wheel_cache=None):
    """Install this checkout into a consumer interpreter and remove shadowing source metadata."""
    refuse_pinned_consumer_refresh(python_executable)
    from .offline_python_build import ensure_python_build_backend, ensure_python_build_pip
    from .distribution_user_site import distribution_clean_environment
    environment = distribution_clean_environment()
    if wheel_cache is not None:
        environment[_PIP_NO_INDEX_ENVIRONMENT_VARIABLE] = _PIP_NO_INDEX_ENABLED_VALUE
    pip_was_seeded = ensure_python_build_pip(python_executable=python_executable, timeout=timeout)
    if (pip_was_seeded or (_pip_index_is_disabled(environment)
            and not _consumer_has_satisfying_setuptools(
                python_executable, _declared_setuptools_build_requirement(repo_root), timeout))):
        ensure_python_build_backend(repo_root, python_executable=python_executable, timeout=timeout)
    install_command = _consumer_editable_install_command(
        python_executable, repo_root, timeout, environment, wheel_cache=wheel_cache)
    result = run_consumer_pip_with_timeout_retry(install_command, timeout, environment=environment, execute=execute)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or "pip install failed").strip())
    purge_shadowing_in_tree_egg_info(repo_root)
    if expected_version is not None:
        verify_refreshed_editable_records(python_executable, repo_root, expected_version, timeout, environment,
                                          execute=execute, user_scheme=_EDITABLE_USER_OPTION in install_command)


_WHEEL_FORCE_REINSTALL_OPTION = "--force-reinstall"
_WHEEL_NO_DEPENDENCIES_OPTION = "--no-deps"


def consumer_wheel_install_options(wheel_cache):
    """Return the options used for an offline wheel installation."""
    return [_WHEEL_UPGRADE_OPTION, _WHEEL_NO_INDEX_OPTION, _WHEEL_FIND_LINKS_OPTION, str(wheel_cache)]


def consumer_wheel_install_command(python_executable, wheel_cache, version):
    """Build the pinned, offline consumer install command."""
    wheel_path = Path(wheel_cache)
    if wheel_path.suffix == ".whl":
        requirement = str(wheel_path)
        wheel_cache = wheel_path.parent
    else:
        requirement = f"{_SPENDGUARD_DISTRIBUTION_NAME}=={version}"
    return [str(python_executable), "-m", "pip", "install", *consumer_wheel_install_options(wheel_cache), requirement]


class ConsumerWheelPipFailure(RuntimeError):
    """Preserve complete pip evidence for fleet reporting."""

    def __init__(self, command, result):
        self.pip_result = {"command": command, "returncode": result.returncode,
                           "stdout": result.stdout, "stderr": result.stderr}
        super().__init__((result.stderr or result.stdout or "pip wheel install failed").strip())


def refresh_consumer_wheel_package(python_executable, wheel_cache, version, timeout):
    """Install one cached wheel without consulting an index."""
    refuse_pinned_consumer_refresh(python_executable)
    command = consumer_wheel_install_command(python_executable, wheel_cache, version)
    from .distribution_user_site import distribution_clean_environment
    for options in ((_WHEEL_FORCE_REINSTALL_OPTION, _WHEEL_NO_DEPENDENCIES_OPTION), ()):
        actual_command = [*command, *options]
        result = run_consumer_pip_with_timeout_retry(actual_command, timeout, environment=distribution_clean_environment())
        if result.returncode:
            raise ConsumerWheelPipFailure(actual_command, result)

_FAILCLOSED_FINDER_SOURCE = '''class _SpendguardGateFailclosedFinder:
    _spendguard_gate_failclosed = True

    def __init__(self, gated_modules, gate_failure_reason):
        self._spendguard_gated_modules = gated_modules
        self._spendguard_gate_failure_reason = gate_failure_reason

    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == module_name or fullname.startswith(module_name + ".")
               for module_name in self._spendguard_gated_modules):
            raise ImportError(
                f"[spendguard-gate-hook] gate could not arm "
                f"({self._spendguard_gate_failure_reason}); refusing to import "
                f"'{fullname}' UNGATED. Fix the spendguard checkout, or set "
                "GATE_DISABLE=1 to bypass.")
        return None

if not any(getattr(finder, "_spendguard_gate_failclosed", False) for finder in sys.meta_path):
    sys.meta_path.insert(0, _SpendguardGateFailclosedFinder(%(gated_modules)r, str(_e)))
'''


def _resolved_gated_sdk_modules(gated_modules):
    if gated_modules is None:
        # The CLI can import setup before the normal gate bootstrap has wired its accessor.
        # Importing the owner registers the resolver without weakening the baked finder.
        from spendguard.store.spend_search import ledger_read, ledger_request_cursor  # noqa: F401
        from spendguard.manage.admission import budget, bulkgate, gate  # noqa: F401
        from spendguard.manage.admission.admission_accessors import resolve_gated_sdk_modules as gated_sdk_modules
        return tuple(gated_sdk_modules())
    return tuple(gated_modules)


def _baked_failclosed_finder_source(gated_modules):
    return _FAILCLOSED_FINDER_SOURCE % {
        "gated_modules": _resolved_gated_sdk_modules(gated_modules),
    }


def _sitecustomize_hook_source(inject_src=None, gated_modules=None, prefer_installed=False, own_runtime=False):
    injected_source_line = ""
    installed_import_line = "        import spendguard\n"
    if own_runtime:
        from .distribution_user_site import own_runtime_hook_lookup_source
        injected_source_line = own_runtime_hook_lookup_source(inject_src)
    elif inject_src is not None:
        if prefer_installed:
            installed_import_line = ""
            injected_source_line = f'''        try:
            import spendguard
        except Exception:
            _src = {inject_src!r}
            if os.path.isdir(_src) and _src not in sys.path:
                sys.path.insert(0, _src)
            import spendguard
'''
        else:
            injected_source_line = f"        sys.path.insert(0, {inject_src!r})\n"
    finder_source = "".join(
        f"            {line}\n" if line else "\n"
        for line in _baked_failclosed_finder_source(gated_modules).splitlines()
    )
    return f'''# Auto-installs the spendguard cost gate for every process in this venv (the `spendguard` package).
# spendguard-gate-hook/v1 — this marker is how `install-hook --uninstall` knows the file is ours.
# Kill switches checked HERE first, before the import, so disabling works even if the package is broken:
#   GATE_DISABLE=1 (per-run)  OR  `spendguard off` (persistent flag).  Nuclear option: delete this file.
import os, sys
from pathlib import Path
_home = os.environ.get("SPENDGUARD_HOME") or str(Path.home() / ".spendguard")
if os.environ.get("GATE_DISABLE") != "1" and not os.path.exists(os.path.join(_home, "disabled")):
    try:
{injected_source_line}{installed_import_line}\
        spendguard.install()
    except Exception as _e:  # never let the gate break a process
        sys.stderr.write(f"[sitecustomize] spendguard not installed: {{_e}}\\n")
        try:
{finder_source}        except Exception:
            pass
'''


_HOOK = _sitecustomize_hook_source()

# A .pth executable line is the shadow-proof fallback when an earlier stdlib/site entry owns the
# ``sitecustomize`` import. Keep the kill switches identical to _HOOK. The checkout source directory
# is supplied by the same _pkg_src() derivation used by the editable install, because sitecustomize may
# discard the editable .pth path after site.addpackage processes it.
def _gate_hook_for_checkout_src(checkout_src, gated_modules=None, prefer_installed=False):
    finder_source = "".join(
        f"            {line}\n" if line else "\n"
        for line in _baked_failclosed_finder_source(gated_modules).splitlines()
    )
    source_import_lines = '''        try:
            import spendguard
        except Exception:
            if os.path.isdir(_src) and _src not in sys.path:
                sys.path.insert(0, _src)
            import spendguard
''' if prefer_installed else '''        if os.path.isdir(_src) and _src not in sys.path:
            sys.path.insert(0, _src)
        import spendguard
'''
    hook_source = f'''import sys
from pathlib import Path
_src = {checkout_src!r}
_home = os.environ.get("SPENDGUARD_HOME") or str(Path.home() / ".spendguard")
if os.environ.get("GATE_DISABLE") != "1" and not os.path.exists(os.path.join(_home, "disabled")):
    try:
{source_import_lines}\
        spendguard.install()
    except Exception as _e:
        sys.stderr.write(f"[spendguard-gate-hook] spendguard not installed: {{_e}}\\n")
        try:
{finder_source}        except Exception:
            pass
# {_SENTINEL}
'''
    return f"import os;exec({hook_source!r})  # {_PTH_SENTINEL}\n"


def rendered_gate_hook_prefers_installed(hook_source):
    """Detect the generated import-first hook shape without interpreting its meaning."""
    import ast
    try:
        parsed_source = ast.parse(hook_source)
        if (len(parsed_source.body) == 2 and isinstance(parsed_source.body[1], ast.Expr)
                and isinstance(parsed_source.body[1].value, ast.Call)
                and isinstance(parsed_source.body[1].value.func, ast.Name)
                and parsed_source.body[1].value.func.id == "exec"):
            parsed_source = ast.parse(ast.literal_eval(parsed_source.body[1].value.args[0]))
    except (SyntaxError, ValueError):
        return False
    spendguard_import_lines = [node.lineno for node in ast.walk(parsed_source)
                               if isinstance(node, ast.Import)
                               and any(alias.name == "spendguard" for alias in node.names)]
    source_prepend_lines = [node.lineno for node in ast.walk(parsed_source)
                            if isinstance(node, ast.Call)
                            and isinstance(node.func, ast.Attribute)
                            and node.func.attr == "insert"
                            and node.args and isinstance(node.args[0], ast.Constant)
                            and node.args[0].value == 0]
    return bool(spendguard_import_lines and source_prepend_lines
                and min(spendguard_import_lines) < min(source_prepend_lines))


def interpreter_gate_hook_prefers_installed(python_executable):
    """Read owned generated hooks and report whether either has import-first structure."""
    from pathlib import Path
    purelib = _interpreter_purelib(python_executable)
    if not purelib:
        return False
    for hook_path in (Path(purelib) / _SITECUSTOMIZE_HOOK_NAME, Path(purelib) / _PTH_NAME):
        try:
            hook_source = hook_path.read_text()
        except OSError:
            continue
        if (any(marker in hook_source for marker in (_SENTINEL, _PTH_SENTINEL))
                and rendered_gate_hook_prefers_installed(hook_source)):
            return True
    return False

# A portable rule for any AI coding assistant (Claude Code, Cursor, etc.). `install-rule` drops it into a
# CLAUDE.md so EVERY conversation in that project automatically wires spendguard into whatever it builds.
_RULE_BEGIN = "<!-- spendguard:rule:begin -->"
_RULE_END = "<!-- spendguard:rule:end -->"
_RULE = _RULE_BEGIN + """
## LLM Cost Governance — MANDATORY (llm-spendguard)

Any code in this project that calls an LLM or embeddings API (OpenAI **or** Anthropic) MUST go through
**llm-spendguard**. This is a hard rule that OVERRIDES default behavior — never write or run ungated LLM code.

When you WRITE or RUN code that calls an LLM:
1. **Run it under a gated interpreter.** Use a venv whose `sitecustomize.py` loads the gate (or a python whose
   user-site has the spendguard `usercustomize`). Never bare/system `python3` that isn't gated. Verify with
   **`spendguard doctor`** — it must print `ENFORCING HERE: YES`.
2. **Fail closed.** Put `import spendguard; spendguard.require()` at the top of the script. It raises if the
   gate isn't actually enforcing in that interpreter, so a bypass can't run silently.
3. **Never hardcode prices.** Get $/token only from `spendguard.pricing` (or the repo's `pricing.py`).
4. **Estimate before you spend.** For any paid batch, do a SEPARATE zero-spend estimate run (count + $ est),
   confirm, then submit. Never cancel/kill a running job as cost control — completed requests still bill.
5. Prefer the **Batch API** for non-interactive work; keep a per-job cost estimate + approval for large batches.
6. **Surface the receipt.** After substantive LLM/spend work in a turn, show the contextual spend receipt —
   `spendguard receipt` (scoped to THIS repo + its proportional plan share; `--all` expands to every repo). In the
   desktop/web app there is no auto status line, so this is how the running tally stays visible each turn; in a
   terminal the status line does it automatically.
7. **ALWAYS split billed $ from est-value — NEVER sum them (hard rule, for spendguard AND for me in chat).** A single
   summed cost number causes huge confusion. Whenever cost is shown, display the REAL dollars broken into named
   components, then the est-value as a SEPARATE axis after a `::`:
   `Total $X = $A API + $S Subscription (plan name) + $R Remote (provider)  ::  Est sub value $V`
   where **REAL $ = API (per-token billing) + Subscription (flat plan fee: Anthropic Max, OpenAI Pro, …) + Remote
   compute (Vast.ai, …)** — the actual money out the door — and **Est sub value** = the value of subscription-covered
   usage (Claude Code / claude.ai / Codex plan usage), which is NOT billed and is never added into the real total.
   The subscription is BOTH a real cost (its flat fee) AND the source of the est-value (what it delivered) — show both.
   Example: `$3,376 = $2,189 API + $200 Subscription (Anthropic Max) + $987 Remote (Vast.ai)  ::  Est sub value $21K`.
   Per org, the Subscription line is that org's proportional share (by plan-usage). Never collapse to one mixed total.
8. **Prefer lane-routed comprehension over Claude sub-agents (biggest cost lever when the plan is capped).** For
   batchable comprehension / doc-mining / gap-analysis, run a spendguard-gated script that fans the work across your
   $0 subscription lanes — `spendguard comprehend <globs> --intent <job>` (or `spendguard ask`, or a script calling
   `_execution_accessors.resolve_call(..., reasoning="best-value", intent=...)`) — NOT the coding agent's own sub-agents. A sub-agent runs
   ONLY on the Claude/Anthropic plan: it bills the Max plan (hitting weekly overage) and cannot use the codex / gemini
   / zai plans, whereas a lane-routed script does the same work at $0 on another subscription. Matters most when the
   Claude plan is near its weekly cap (check `spendguard lanes --usage`): spendguard's router already sheds eligible
   tagged intents off an exhausted lane onto the others, but sub-agents never reach that routing.
   **The boundary:** BATCHABLE COMPREHENSION — classify / extract / summarize / gap-find across many files, each an
   INDEPENDENT one-shot prompt — lane-routes; INTERACTIVE code-editing, multi-step tool use, or worktrees do NOT
   (they are not one-shot and can't ride a lane), so a Claude subagent is the right tool THERE. Don't force lane
   routing onto work that needs a real agent. **Auto-route the batchable kind:** set `advisor.default_reasoning`
   to `best-value` (or `SPENDGUARD_DEFAULT_REASONING=best-value`) so a LABELLED `_execution_accessors.resolve_call(intent=…)` that
   didn't pin a model picks the cheapest (model, effort) whose MEASURED quality held — no per-call opt-in.
   **When the Anthropic plan is CAPPED / on paid overage, move even AGENTIC subwork off it — delegate to another
   provider's own CLI, never a Claude Task subagent.** The Claude Code agent and every Task/Agent subagent it spawns
   run ONLY on the Anthropic plan and NO flag redirects them; the only routes onto another provider are (i) the
   lane-routed one-shot comprehension above, or (ii) handing a SELF-CONTAINED sub-task to another provider's plan. The
   ergonomic front-door is **`spendguard delegate "<task>"`** — it classifies the task on a $0 lane (one-shot vs
   agentic vs needs-Claude), routes an agentic one to that provider's agent CLI ONLY when its lane is READY (else it
   names the ready alternatives, never fail-open into the capped Claude call), and prints a SPLIT receipt
   (real-$ / est-value / saved-vs-overage); `--estimate` dry-runs it, `--yes` executes. Under the hood it rides the
   same provider CLIs you can also call directly — `codex exec "<task>"` (OpenAI plan), `agy` (gemini), `kimi`, `zai`
   — collecting the result so the heavy tokens bill THAT subscription instead of the capped Anthropic plan. While capped, also set
   `SPENDGUARD_BULK_LANES=codex,gemini,zai-coding` so bulk work skips the Anthropic lane entirely; `spendguard lanes
   --usage` shows which lanes have room and whether the plan is on overage.

Setup (one-time): `spendguard install-hook --venv <venv>` (or `--user --python <interp>` for system python),
then `spendguard doctor`. Surface the tally: `spendguard install-receipts` (terminal status line) and this rule
(desktop/web). Kill switch: `GATE_DISABLE=1` or `spendguard off`.
""" + _RULE_END + "\n"


# The assistant-rule files install-rule maintains, one per tool convention: Claude Code reads CLAUDE.md, Codex
# and the emerging cross-tool standard read AGENTS.md, Cursor reads .cursorrules. All are markdown/plaintext, so
# the SAME marked block is valid in each — one rule, every assistant in the project.
_RULE_TARGETS = ("CLAUDE.md", "AGENTS.md", ".cursorrules")


def _content_outside_block(text):
    """The file's content with any managed spendguard block (between the BEGIN/END markers) removed — i.e. the
    USER's own content. Used to assert install-rule changes ONLY its own block and never the user's rules."""
    if _RULE_BEGIN in text and _RULE_END in text:
        pre, rest = text.split(_RULE_BEGIN, 1)
        _, post = rest.split(_RULE_END, 1)
        return pre + post
    return text


def _backup_rule_file(path):
    """Copy an existing rule file into ~/.spendguard/rule_backups/ (keyed by name + timestamp) BEFORE it is
    rewritten, so any accidental loss is RECOVERABLE — the trash+count durability pattern for a text file that
    may hold the user's own hand-written rules. Returns the backup path, or None when there was nothing to save."""
    import shutil
    import time as _t
    if not path.exists():
        return None
    bdir = config.HOME / "rule_backups"
    bdir.mkdir(parents=True, exist_ok=True)
    # This is the timestamp in a backup file name.
    b = bdir / f"{path.name}.{int(_t.time())}.bak"
    shutil.copy2(path, b)
    return b


def _write_rule_block(path):
    """Idempotently write the marked rule block into ONE file: replace an existing block in place, else append
    below whatever is already there, else create. Returns (action, backup_path).

    NON-DESTRUCTIVE, THREE WAYS. (1) The BEGIN/END markers bound the only region ever rewritten; everything
    outside them is the user's own content, carried verbatim. (2) Before any overwrite the prior file is backed
    up under ~/.spendguard/rule_backups (recoverable). (3) The invariant is ASSERTED before the write: if the
    content outside the managed block would change at all, refuse LOUDLY rather than risk dropping a user's rules."""
    from pathlib import Path
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.read_text() if path.exists() else ""
    if _RULE_BEGIN in old and _RULE_END in old:                       # replace the existing block in place
        pre, rest = old.split(_RULE_BEGIN, 1)
        _, post = rest.split(_RULE_END, 1)
        new = pre + _RULE.rstrip("\n") + post
        action = "updated"
    else:
        new = (old.rstrip() + "\n\n" if old.strip() else "") + _RULE
        action = "appended to" if old.strip() else "created"
    if _content_outside_block(new).strip() != _content_outside_block(old).strip():
        raise RuntimeError(f"install_rule: refusing to write {path} — it would change content OUTSIDE the "
                           f"managed spendguard block (the user's own rules). Not writing; this is a bug.")
    backup = _backup_rule_file(path) if new != old else None          # only back up when we are actually changing it
    path.write_text(new)
    return action, backup


def install_rule(target=None, glob_=False):
    """Write the spendguard usage rule into the AI-assistant rule files so EVERY assistant conversation in that
     project auto-wires spendguard into whatever it builds — CLAUDE.md (Claude Code), AGENTS.md (Codex + the
     cross-tool standard), and .cursorrules (Cursor). `--project <dir>` (default: cwd) writes all three; `--global`
     (~/.claude) writes the one file with a standard global home, CLAUDE.md. Idempotent: replaces the marked block
     if present, else appends (never clobbering the user's own content; the prior file is backed up first). Re-run
     after `spendguard` upgrades."""
    from pathlib import Path
    if glob_:
        # Only CLAUDE.md has a standard GLOBAL home (~/.claude); AGENTS.md / .cursorrules are per-project.
        targets = [Path.home() / ".claude" / "CLAUDE.md"]
    else:
        base = Path(target or ".").expanduser().resolve()
        targets = [base / name for name in _RULE_TARGETS]
    for path in targets:
        action, backup = _write_rule_block(path)
        print(f"  ✓ {action} {path}" + (f"  (backed up prior → {backup})" if backup else ""))
    print("  every AI-assistant conversation in this project will now be told to route LLM code through spendguard "
          "(and to prefer $0 lanes over Claude sub-agents for batchable comprehension).")
    return 0


def cmd_install_rule(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="spendguard install-rule")
    g = ap.add_mutually_exclusive_group()
    add_registered_cli_argument(g, 'install-rule/setup.cmd_install_rule/g/--global')
    add_registered_cli_argument(g, 'install-rule/setup.cmd_install_rule/g/--project')
    a = ap.parse_args(argv)
    return install_rule(a.project, glob_=a.glob_)


def _probe(interp):
    """(version, has_sdks, enforcing|None) for an interpreter. enforcing=None if it can't even run.
    'enforcing' means the gate is ACTUALLY patched onto the OpenAI SDK in that interpreter's startup."""
    import subprocess
    try:
        ver = subprocess.run([interp, "--version"], capture_output=True, text=True, timeout=10
                             ).stdout.strip().split()[-1]
    except Exception:
        return (None, False, None)
    # "has" = the SDK actually IMPORTS (find_spec lies on arch-mismatched installs, e.g. intel pydantic on arm64).
    chk = ("has=False; enf=None\n"
           "try:\n"
           " import openai; has=True\n"
           " from openai.resources import files as of; enf=bool(getattr(of.Files.create,'_spend_gated',False))\n"
           "except Exception: pass\n"
           "if enf is None:\n"
           " try:\n"
           "  import anthropic; has=True\n"
           "  from anthropic.resources.messages import batches as ab; enf=bool(getattr(ab.Batches.create,'_spend_gated',False))\n"
           " except Exception: pass\n"
           "print(int(has),int(bool(enf)))")
    try:
        out = subprocess.run([interp, "-c", chk], capture_output=True, text=True, timeout=20).stdout.strip().split()
        has, enf = bool(int(out[0])), bool(int(out[1]))
    except Exception:
        has, enf = False, False
    return (ver, has, enf)


_DISTRIBUTION_SCAN_DIRECTORY_BUDGET_DEFAULT = 65536


def classify_distribution_interpreter_structure(python, venv=None):
    """Classify a candidate by venv configuration, retaining venv executable identity."""
    from pathlib import Path
    from .. import consumer_audit

    candidate = Path(python).expanduser().absolute()
    venv_path = Path(venv).expanduser().absolute().resolve() if venv else candidate.parent.parent.resolve()
    if not (venv_path / consumer_audit.CONSUMER_AUDIT_VENV_CONFIGURATION_NAME).is_file():
        return {"python": str(candidate.resolve()), "venv": None, "kind": "framework-python"}
    executable_paths = (*consumer_audit.CONSUMER_AUDIT_POSIX_EXECUTABLE_PATHS,
                        consumer_audit.CONSUMER_AUDIT_WINDOWS_EXECUTABLE_PATH)
    executable = next((venv_path.joinpath(*parts) for parts in executable_paths
                       if venv_path.joinpath(*parts).is_file()), candidate)
    return {"python": str(executable), "venv": str(venv_path), "kind": "venv",
            "hook_free_declared": (venv_path / HOOK_FREE_VENV_MARKER).is_file()}


def discover_distribution_interpreters(roots=None, settings=None, extra=None):
    """Union configured on-disk venvs, host installs and registrations by real identity.

    Filesystem structure defines interpreter identity here; no judgement about source meaning or
    LLM use removes a consumer. Resource or discovery failures are explicit attestation gaps.
    """
    import sys
    from pathlib import Path
    from .. import consumer_audit

    resolved_settings = config.consumer_audit_settings() if settings is None else settings
    exemptions = tuple(Path(value).expanduser().absolute()
                       for value in resolved_settings.get("consumer_audit_exempt", ()))
    candidates, gaps = {}, []

    def retain_distribution_interpreter(python, venv=None, kind="framework-python"):
        classified = classify_distribution_interpreter_structure(python, venv)
        executable = Path(classified["python"])
        venv_path = Path(classified["venv"]) if classified["venv"] else None
        kind = classified["kind"]
        if consumer_audit._consumer_path_is_exempt(None, venv_path or executable, exemptions):
            return
        if not executable.is_file():
            gaps.append({"surface": str(venv_path or executable), "reason": "interpreter missing",
                         "interpreter_absent": True})
            return
        identity = str(executable)
        candidates.setdefault(identity, {"python": identity,
                                         "venv": str(venv_path) if venv_path else None, "kind": kind,
                                         "hook_free_declared": classified.get("hook_free_declared", False)})

    retain_distribution_interpreter(sys.executable,
                                    sys.prefix if sys.prefix != sys.base_prefix else None)
    for discovery_name, discover in (
            ("registered interpreters", _platform_accessors.resolve_registered_interpreters),
            ("host installations", _platform_accessors.resolve_discover_host_spendguard_installations)):
        try:
            discovered = discover()
            rows = discovered.get("installations", ()) if isinstance(discovered, dict) else discovered
            for discovery_gap in discovered.get("gaps", ()) if isinstance(discovered, dict) else ():
                gaps.append({"surface": discovery_gap.get("source", discovery_name),
                             "reason": discovery_gap.get("reason", "discovery unverifiable")})
            for row in rows:
                if discovery_name == "registered interpreters":
                    if _platform_accessors.resolve_interpreter_retirement_candidate(row):
                        continue  # The registry retirement sweep reports these separately.
                retain_distribution_interpreter(row["python_executable"], row.get("venv_root"),
                                                "venv" if row.get("venv_root") else "framework-python")
        except Exception as exc:
            gaps.append({"surface": discovery_name, "reason": f"discovery failed: {exc}"})
    scan_roots = list(resolved_settings.get("workspace_roots", ()) if roots is None else roots)
    scan_roots.extend(resolved_settings.get("workspace_extra_venv_dirs", ()))
    # Use the deploy audit's shallow repository inventory before the bounded deep walk:
    # a large early subtree must not hide sibling repositories from distribution.
    try:
        repositories = consumer_audit.enumerate_consumer_repositories(
            scan_roots, resolved_settings.get("workspace_scan_depth", config.WORKSPACE_SCAN_DEPTH_DEFAULT))
        extra_dirs = tuple(Path(value).expanduser() for value in
                           resolved_settings.get("workspace_extra_venv_dirs", ()))
        for repository in repositories["repositories"]:
            for venv in consumer_audit.enumerate_consumer_venvs(repository, extra_dirs):
                retain_distribution_interpreter(venv / consumer_audit.CONSUMER_AUDIT_BIN_DIRECTORY_NAME /
                                                consumer_audit.CONSUMER_AUDIT_PYTHON_EXECUTABLE_NAME, venv, "venv")
    except OSError as exc:
        gaps.append({"surface": "consumer repository inventory", "reason": f"enumeration failed: {exc}"})
    for value in extra or ():
        candidate = Path(value).expanduser().absolute()
        if candidate.is_file():
            retain_distribution_interpreter(candidate)
        else:
            scan_roots.append(candidate)
    directory_budget = int(resolved_settings.get(
        "distribution_scan_directory_budget", config._cfg_get(
            "distribute", "scan_directory_budget", _DISTRIBUTION_SCAN_DIRECTORY_BUDGET_DEFAULT)))
    visited_directory_realpaths = set()
    for root in sorted({Path(value).expanduser().absolute() for value in scan_roots}):
        if consumer_audit._consumer_path_is_exempt(None, root, exemptions):
            continue
        if not root.is_dir():
            gaps.append({"surface": str(root), "reason": "discovery root missing"})
            continue
        visited_directories = 0

        def record_distribution_walk_failure(error, scan_root=root):
            gaps.append({"surface": str(error.filename or scan_root), "reason": f"enumeration failed: {error}"})

        for directory, names, files in os.walk(root, onerror=record_distribution_walk_failure):
            current = Path(directory)
            try:
                current_realpath = current.resolve(strict=True)
            except OSError as error:
                record_distribution_walk_failure(error)
                names[:] = []
                continue
            if current_realpath in visited_directory_realpaths:
                names[:] = []
                continue
            visited_directory_realpaths.add(current_realpath)
            visited_directories += 1
            if visited_directories > directory_budget:
                gaps.append({"surface": str(root), "reason": "enumeration directory budget exhausted"})
                break
            names[:] = sorted(name for name in names if not consumer_audit._consumer_path_is_exempt(
                None, current / name, exemptions))
            linked_directory_names = []
            for name in tuple(names):
                linked_directory = current / name
                if not linked_directory.is_symlink():
                    continue
                linked_directory_names.append(name)
                try:
                    resolved_directory = linked_directory.resolve(strict=True)
                except OSError as error:
                    gaps.append({"surface": str(linked_directory),
                                 "reason": f"symlink resolution failed: {error}"})
                    continue
                configuration = resolved_directory / consumer_audit.CONSUMER_AUDIT_VENV_CONFIGURATION_NAME
                if not configuration.is_file():
                    continue
                executable_paths = (*consumer_audit.CONSUMER_AUDIT_POSIX_EXECUTABLE_PATHS,
                                    consumer_audit.CONSUMER_AUDIT_WINDOWS_EXECUTABLE_PATH)
                executable = next((resolved_directory.joinpath(*parts) for parts in executable_paths
                                   if resolved_directory.joinpath(*parts).is_file()), None)
                if executable is None:
                    gaps.append({"surface": str(resolved_directory), "reason": "venv interpreter missing",
                                 "interpreter_absent": True})
                else:
                    retain_distribution_interpreter(executable, resolved_directory, "venv")
            names[:] = [name for name in names if name not in linked_directory_names]
            if consumer_audit.CONSUMER_AUDIT_VENV_CONFIGURATION_NAME in files:
                executable_paths = (*consumer_audit.CONSUMER_AUDIT_POSIX_EXECUTABLE_PATHS,
                                    consumer_audit.CONSUMER_AUDIT_WINDOWS_EXECUTABLE_PATH)
                executable = next((current.joinpath(*parts) for parts in executable_paths
                                   if current.joinpath(*parts).is_file()), None)
                if executable is None:
                    gaps.append({"surface": str(current), "reason": "venv interpreter missing",
                                 "interpreter_absent": True})
                else:
                    retain_distribution_interpreter(executable, current, "venv")
    return {"interpreters": sorted(candidates.values(), key=lambda row: row["python"]), "gaps": gaps}


def coverage(extra=None):
    """Show, across EVERY python on this machine (you use 3.11/3.14/…), which can make LLM calls and which
     are actually GATED. The gate is per-interpreter, so this is how you confirm nothing is silently ungated.
     `spendguard gate-coverage [interp_or_venv ...]` (distinct from `coverage`, which reports per-VENV realtime capture)."""
    discovery = discover_distribution_interpreters(extra=extra)
    rows = []
    failed_probes = []
    for interpreter in discovery["interpreters"]:
        c = interpreter["python"]
        ver, has, enf = _probe(c)
        if ver is None:
            failed_probes.append(c)
            continue
        rows.append((c, ver, has, enf))
    print("spendguard coverage — the gate is PER-INTERPRETER; each python/venv must be gated on its own.\n")
    print(f"  {'interpreter':<52}{'ver':<9}{'LLM SDKs':<10}{'GATED'}")
    gap = list(failed_probes)
    for discovery_gap in discovery["gaps"]:
        print(f"  discovery gap: {discovery_gap['surface']}: {discovery_gap['reason']}")
    for c, ver, has, enf in rows:
        mark = ("🟢 yes" if enf else "🔴 NO") if has else "— n/a"
        print(f"  {c[:51]:<52}{ver:<9}{('yes' if has else 'no'):<10}{mark}")
        if has and not enf:
            gap.append(c)
    print()
    if gap:
        print("  ⚠️ these CAN call LLMs but are NOT gated — gate each:")
        for c in gap:
            if "/.venv/" in c or c.endswith("/.venv/bin/python"):
                print(f"     spendguard install-hook --venv {c.rsplit('/bin/python',1)[0]}")
            else:
                print(f"     spendguard install-hook --user --python {c}")
        print("  (or rely on `import spendguard; spendguard.require()` at the top of the script — fail-closed in ANY interpreter.)")
    else:
        print("  ✓ every interpreter that has the LLM SDKs is gated.")
    return 2 if gap or discovery["gaps"] else 0


def cmd_coverage(argv=None):
    return coverage(list(argv or []))


def cmd_gate_discovered_host(argv=None):
    """Offer or apply user-site gating for every discovered installation missing from the fleet registry."""
    apply = registered_cli_option_token('gate-host/--apply') in (argv or [])
    audit = _platform_accessors.resolve_reconcile_registered_host_installations()
    failures = []
    for escape in audit["escapes"]:
        interpreter = escape["python_executable"]
        if not apply:
            print(f"registration escape: {interpreter}; fix: {escape['remediation']}")
            continue
        try:
            install_hook(user=True, python=interpreter)
        except Exception as exc:
            failures.append({"python_executable": interpreter, "error": str(exc)})
    if failures:
        for failure in failures:
            print(f"gate-host failed {failure['python_executable']}: {failure['error']}")
        return 1
    return 0 if apply or audit["complete"] else 2


def _interpreter_purelib(target, timeout=10):
    """Ask *target* for the directory it actually imports pure Python packages from; never infer its version."""
    import subprocess
    import shutil
    import tempfile
    # Query must stay read-only w.r.t. the caller's spendguard home. The target's own site-init may arm a
    # gate hook that imports spendguard and opens the fleet DB; a pathological sitecustomize may even call
    # spendguard.install() unconditionally. We CANNOT use `-S` to skip site-init: in a venv the purelib
    # redirection lives in site.py, so `-S` resolves purelib to the BASE interpreter, not the venv. Instead
    # we let site-init run (purelib correct) but neutralize its side effects — GATE_DISABLE=1 short-circuits
    # a well-formed rendered hook before any import, and a throwaway SPENDGUARD_HOME absorbs any write a
    # worst-case unconditional-install hook still makes, so the caller's real home is never touched.
    throwaway_home = tempfile.mkdtemp(prefix="spendguard-purelib-probe-")
    probe_env = {**os.environ, "GATE_DISABLE": "1", "SPENDGUARD_HOME": throwaway_home,
                 "SPENDGUARD_NO_AUTOINSTALL": "1"}
    try:
        r = subprocess.run([target, "-c", "import sysconfig;print(sysconfig.get_path('purelib'))"],
                           capture_output=True, text=True, check=True, timeout=timeout, env=probe_env)
        path = r.stdout.strip()
        return path or None
    except Exception:
        return None
    finally:
        shutil.rmtree(throwaway_home, ignore_errors=True)


def gate_pth_hidden_diagnosis(target, timeout=10):
    """Describe a macOS-hidden installed gate hook, or return None."""
    import stat
    import sys
    from pathlib import Path

    # This is fixed-format filesystem flag/xattr parsing, not a semantic judgement.
    if sys.platform != "darwin" or not hasattr(stat, "UF_HIDDEN"):
        return None
    purelib = _interpreter_purelib(target, timeout)
    if not purelib:
        return None
    gate_pth_path = Path(purelib) / _PTH_NAME
    try:
        gate_pth_stat = gate_pth_path.stat()
    except OSError:
        return None
    if not hasattr(gate_pth_stat, "st_flags") or not gate_pth_stat.st_flags & stat.UF_HIDDEN:
        return None

    under_fileprovider = False
    try:
        under_fileprovider = any(
            attribute.startswith(_FILEPROVIDER_XATTR_PREFIX)
            for attribute in os.listxattr(gate_pth_path.parent)
        )
    except (AttributeError, OSError):
        pass
    return {
        "hidden": True,
        "path": gate_pth_path,
        "under_fileprovider": under_fileprovider,
    }


def _startup_gate_active(target, timeout=10):
    """True only when startup itself loaded spendguard's existing public install path (no probe-side import)."""
    import subprocess
    import sys
    import tempfile
    code = '''import json, os, site, sys
m = sys.modules.get('spendguard')
active = bool(m is not None and callable(getattr(m, 'install', None)) and
              ('spendguard.gate' in sys.modules or 'spendguard.manage.admission.gate' in sys.modules))
user_site = site.getusersitepackages()
hook = os.path.join(user_site, 'usercustomize.py')
try:
    hook_stat = os.stat(hook)
    hook_info = {'exists': True, 'mtime': hook_stat.st_mtime, 'size': hook_stat.st_size}
except FileNotFoundError:
    hook_info = {'exists': False, 'mtime': None, 'size': None}
except OSError as error:
    hook_info = {'exists': None, 'mtime': None, 'size': None, 'error': str(error)}
print(json.dumps({'active': active, 'sys.executable': sys.executable, 'sys.prefix': sys.prefix,
                  'sys.flags.no_user_site': sys.flags.no_user_site, 'sys.flags.isolated': sys.flags.isolated,
                  'sys.flags.ignore_environment': sys.flags.ignore_environment,
                  'site.ENABLE_USER_SITE': site.ENABLE_USER_SITE, 'site.getusersitepackages()': user_site,
                  'usercustomize': {'path': hook, **hook_info}}))
'''
    argv = [target, "-c", code]
    try:
        with tempfile.TemporaryDirectory(prefix=_STARTUP_GATE_PROBE_HOME_PREFIX) as probe_home:
            probe_environment = os.environ.copy()
            probe_environment[_SPENDGUARD_HOME_ENVIRONMENT_VARIABLE] = probe_home
            r = subprocess.run(argv, capture_output=True, text=True,
                               check=False, timeout=timeout, env=probe_environment)
        try:
            evidence = json.loads(r.stdout)
            active = r.returncode == 0 and isinstance(evidence, dict) and evidence.get("active") is True
        except (ValueError, TypeError):
            active = False
        if not active:
            print(f"  ✗ startup gate probe INACTIVE: argv={argv!r}, interpreter={target!r}, "
                  f"exit code={r.returncode!r}\nstdout={r.stdout!r}\nstderr={r.stderr!r}", file=sys.stderr)
        return active
    except Exception as exc:
        print(f"  ✗ startup gate probe failed: argv={argv!r}, interpreter={target!r}, "
              f"exit code=None\nstdout={getattr(exc, 'stdout', None)!r}\n"
              f"stderr={getattr(exc, 'stderr', None)!r}\nerror={exc!r}", file=sys.stderr)
        return False


def _sdk_gate_states(target, timeout=10):
    """Return each gated SDK's target-interpreter state from a fixed JSON machine response."""
    import subprocess
    code = (
        "import importlib, importlib.util, json\n"
        f"sdk_names = {_GATED_SDKS!r}\n"
        "sdk_gate_states = {}\n"
        "for sdk_name in sdk_names:\n"
        "    if importlib.util.find_spec(sdk_name) is None:\n"
        "        sdk_gate_states[sdk_name] = 'absent'\n"
        "        continue\n"
        "    sdk_patched = False\n"
        "    try:\n"
        "        if sdk_name == sdk_names[0]:\n"
        "            m = importlib.import_module('openai.resources.files')\n"
        "            sdk_patched = bool(getattr(m.Files.create, '_spend_gated', False))\n"
        "        elif sdk_name == sdk_names[1]:\n"
        "            m = importlib.import_module('anthropic.resources.messages.batches')\n"
        "            sdk_patched = bool(getattr(m.Batches.create, '_spend_gated', False))\n"
        "        else:\n"
        "            m = importlib.import_module(sdk_name)\n"
        "            sdk_patched = all(getattr(fn, '_spend_gated', False) for fn in\n"
        "                              (m.Client.send, m.AsyncClient.send))\n"
        "    except Exception:\n"
        "        sdk_patched = False\n"
        "    sdk_gate_states[sdk_name] = 'patched' if sdk_patched else 'present_ungated'\n"
        "print(json.dumps(sdk_gate_states, sort_keys=True, separators=(',', ':')))\n"
    )
    result = subprocess.run([target, "-c", code], capture_output=True, text=True,
                            check=True, timeout=timeout)
    import json
    sdk_gate_states = json.loads(result.stdout)
    valid_states = {"patched", "present_ungated", "absent"}
    if (set(sdk_gate_states) != set(_GATED_SDKS)
            or any(value not in valid_states for value in sdk_gate_states.values())):
        raise ValueError("target returned an invalid SDK gate-state response")
    return sdk_gate_states


def _render_sdk_gate_states(sdk_gate_states):
    labels = {"patched": "ENFORCING", "present_ungated": "NOT gated", "absent": "SDK not installed"}
    return " · ".join(f"{name}: {labels[sdk_gate_states[name]]}" for name in _GATED_SDKS)


def _resolved_sitecustomize(target, timeout=10):
    import subprocess
    try:
        r = subprocess.run([target, "-c", "import sitecustomize,inspect;print(inspect.getfile(sitecustomize))"],
                           capture_output=True, text=True, check=True, timeout=timeout)
        return r.stdout.strip() or None
    except Exception:
        return None


def _pkg_src():
    from pathlib import Path
    return str(Path(__file__).resolve().parents[2])


_PTH_HOOK = _gate_hook_for_checkout_src(_pkg_src())


def install_hook(venv=None, uninstall=False, install_pkg=True, user=False, python=None, prefer_installed=False, expected_version=None):
    """Gate every process in another interpreter:
      --venv <path>            pip-install spendguard + a sitecustomize hook (clean venv).
                               Missing pip/build backend is bootstrapped offline from bundled wheels.
      --user [--python <interp>]  write a PATH-INJECTING usercustomize into that interpreter's user site —
                               NO pip, so it works on PEP668 'externally-managed' pythons (Homebrew/system).
    Closes the system-python bypass. `--uninstall` removes the hook."""
    return _install_hook_source_path(_pkg_src(), venv, uninstall, install_pkg, user, python, prefer_installed, expected_version=expected_version)


def _install_hook_source_path(inject_src, venv=None, uninstall=False, install_pkg=True, user=False,
                              python=None, prefer_installed=False, probe_timeout=None, expected_version=None,
                              own_runtime=False):
    """Serialize user-site hook writes with distribution transactions.

    ``own_runtime``: ``inject_src`` is a staged runtime, and each interpreter starting from this
    user site looks up its own one.
    """
    if not (user or python):
        return _install_hook_source_path_locked(inject_src, venv, uninstall, install_pkg, user, python, prefer_installed, probe_timeout, expected_version=expected_version)
    import subprocess
    import sys
    target = python or sys.executable
    from pathlib import Path
    target_venv = Path(target).expanduser().absolute().parent.parent
    if (target_venv / "pyvenv.cfg").is_file():
        try:
            pin = read_venv_version_pin(target_venv)
        except (OSError, ValueError) as exc:
            print(f"  ✗ {target_venv}: cannot inspect version pin: {exc}")
            return 1
        if pin is not None:
            print(f"  ✗ {target_venv}: pinned to {pin}; use install-hook --venv to refresh its gate")
            return 1
    try:
        site = subprocess.run([target, '-S', '-c', 'import site;print(site.getusersitepackages())'],
                              capture_output=True, text=True, check=True,
                              timeout=probe_timeout if probe_timeout is not None else _USER_SITE_INSTALL_PROBE_TIMEOUT_SECONDS).stdout.strip()
    except Exception as exc:
        print(f"  ✗ couldn't resolve {target}'s user site: {exc}")
        return 1
    try:
        with lock_distribution_user_site_processes(site):
            return _install_hook_source_path_locked(inject_src, venv, uninstall, install_pkg, user, python, prefer_installed, probe_timeout, expected_version=expected_version, own_runtime=own_runtime)
    except TimeoutError as exc:
        print(f"  ✗ {exc}")
        return 1


def _install_hook_consumer_probe_timeout(probe_timeout):
    """Use the caller's timeout or the configured hook probe timeout."""
    return (probe_timeout if probe_timeout is not None else
            config._cfg_get("distribute", "probe_timeout_s", _USER_SITE_INSTALL_PROBE_TIMEOUT_SECONDS))


def _run_user_site_locked_probe(command, *, check=False, probe_timeout=None):
    """Bound a lock-held interpreter probe and kill its whole process group on expiry."""
    import subprocess
    from ..manage.token_operations import run_owned_lane_subprocess
    timeout = _install_hook_consumer_probe_timeout(probe_timeout)
    try:
        return run_owned_lane_subprocess(command, capture_output=True, text=True, check=check, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"user_site_locked_probe_timeout: {command[0]} exceeded {timeout}s") from None



def _preferred_consumer_package_version(target, probe_timeout=None):
    """Read an importable installed package version without checkout injection."""
    import subprocess
    environment = os.environ.copy()
    environment["GATE_DISABLE"] = "1"
    timeout = _install_hook_consumer_probe_timeout(probe_timeout)
    probe = "import importlib.util; print(importlib.util.find_spec('spendguard') is not None)"
    try:
        result = subprocess.run([target, "-I", "-B", "-c", probe], env=environment,
                                capture_output=True, text=True, timeout=timeout)
        if result.returncode or result.stdout.strip() not in ("True", "False"):
            raise RuntimeError(f"couldn't inspect installed spendguard: {result.stderr}")
        if result.stdout.strip() == "False":
            return None
        result = subprocess.run([target, "-I", "-B", "-c",
                                 "import spendguard,importlib.metadata,sys; print(importlib.metadata.version(sys.argv[1]))",
                                 _SPENDGUARD_DISTRIBUTION_NAME], env=environment,
                                capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"couldn't inspect installed spendguard: {exc}") from exc
    if result.returncode:
        raise RuntimeError(f"installed spendguard could not be imported: {result.stderr}")
    version = result.stdout.strip()
    if not version:
        raise RuntimeError("installed spendguard version is unreadable")
    return version


def _install_hook_source_path_locked(inject_src, venv=None, uninstall=False, install_pkg=True, user=False,
                                     python=None, prefer_installed=False, probe_timeout=None, expected_version=None,
                                     own_runtime=False):
    """Install and verify the gate using an explicitly selected source path."""
    from pathlib import Path
    cross = user or python                          # user/python mode = path-injected usercustomize (no pip)
    if cross:
        target = python or __import__("sys").executable
        try:
            sp = _run_user_site_locked_probe([target, "-c", "import site,os;os.makedirs(site.getusersitepackages(),exist_ok=True);"
                                              "print(site.getusersitepackages())"], check=True, probe_timeout=probe_timeout).stdout.strip()
        except Exception as e:
            print(f"  ✗ couldn't resolve {target}'s user site: {e}"); return 1
        hook = os.path.join(sp, "usercustomize.py")
    else:
        venv = os.path.abspath(os.path.expanduser(venv))
        target = os.path.join(venv, "bin", "python")
        if not os.path.exists(target):
            print(f"  ✗ not a venv (no {target}). Create one: python -m venv {venv}"); return 1
        try:
            pin = read_venv_version_pin(venv)
        except (OSError, ValueError) as exc:
            print(f"  ✗ refusing hook changes in {venv}: {exc}"); return 1
        if pin is not None:
            if uninstall:
                print(f"  ✗ refusing to remove the hook from {venv}: pinned to {pin}"); return 1
            try:
                installed_version = _preferred_consumer_package_version(target, probe_timeout)
                if not installed_version:
                    print(f"  ✗ {venv} is pinned to {pin} but has no installed spendguard"); return 1
                if installed_version != expected_venv_version(venv, expected_version):
                    print(f"  ✗ {venv} is pinned to {pin} but installed spendguard is {installed_version}"); return 1
            except RuntimeError as exc:
                print(f"  ✗ cannot refresh pinned venv {venv}: {exc}"); return 1
            print(f"  keeping package in {venv}, pinned to {pin}")
            install_pkg = False
            prefer_installed = True
        sp = _interpreter_purelib(target)
        if not sp:
            print(f"  ✗ couldn't resolve {target}'s active purelib; refusing to guess from lib/python*/site-packages.")
            return 1
        hook = os.path.join(sp, _SITECUSTOMIZE_HOOK_NAME)
    pth_hook = Path(sp) / _PTH_NAME

    # OWNERSHIP IS A SENTINEL WE WROTE, NOT THE WORD "spendguard" APPEARING SOMEWHERE. A user's own
    # sitecustomize that merely mentions spendguard in a comment satisfied the substring test — so
    # --uninstall DELETED a file we never created, and the install path treated it as ours to overwrite.
    # Deleting someone else's interpreter hook is not recoverable from here. The handles are also closed
    # deterministically rather than left to the GC.
    def _reads(path):
        try:
            with open(path, errors="ignore") as fh:
                return fh.read()
        except Exception:
            return ""

    if uninstall:
        refused = False
        for owned_hook in (hook, pth_hook):
            if os.path.exists(owned_hook) and any(
                    marker in _reads(owned_hook) for marker in (_SENTINEL, _PTH_SENTINEL)):
                os.remove(owned_hook); print(f"  ✓ removed gate hook: {owned_hook}")
            elif os.path.exists(owned_hook):
                print(f"  ✗ {owned_hook} exists but carries no spendguard marker — NOT removing someone else's "
                      "hook. Delete it by hand if you are sure it is ours.")
                refused = True
            else:
                print(f"  (no spendguard hook at {owned_hook})")
        return 1 if refused else 0
    if Path(hook).is_symlink():
        print(f"  ✗ {hook} is a symlink; refusing to overwrite it.")
        return 1
    if os.path.exists(hook) and not (
            _reads(hook) == _LEGACY_SITECUSTOMIZE_BODY or any(
                marker in _reads(hook) for marker in (_SENTINEL, _PTH_SENTINEL))):
        print(f"  ✗ {hook} exists and isn't ours — not overwriting. Merge the spendguard.install() snippet manually.")
        return 1

    if cross:                                       # path-injected — no pip (PEP668-safe)
        body = _sitecustomize_hook_source(inject_src=inject_src, prefer_installed=prefer_installed,
                                          own_runtime=own_runtime)
        from .distribution_user_site import publish_distribution_private_text
        publish_distribution_private_text(Path(hook), body)
    else:
        pkg_root = str(Path(__file__).resolve().parents[3])
        from .manifest import MANIFEST_EDITABLE_KIND, inspect_current_interpreter_install_kind
        current_install_kind = inspect_current_interpreter_install_kind().get("install_kind")
        package_present = False
        if prefer_installed and pin is None:
            try:
                package_present = _preferred_consumer_package_version(target, probe_timeout)
            except RuntimeError as exc:
                print(f"  ✗ {exc}"); return 1
            if package_present:
                if expected_version is not None and package_present != expected_venv_version(venv, expected_version):
                    print(f"  ✗ {venv}: installed spendguard {package_present} differs from requested {expected_version}"); return 1
                print(f"  keeping installed spendguard {package_present} in {venv}")
            else:
                print(f"  no installed spendguard in {venv}; falling back to checkout")
        if install_pkg and not package_present and current_install_kind == MANIFEST_EDITABLE_KIND:
            print(f"  pip install -e {pkg_root}  →  {venv}")
            try:
                refresh_consumer_editable_package(target, pkg_root, timeout=None)
            except RuntimeError as exc:
                print("  ✗ pip install failed:\n" + str(exc)); return 1
        from .distribution_user_site import publish_distribution_private_text
        publish_distribution_private_text(Path(hook), _sitecustomize_hook_source(
            inject_src=inject_src, prefer_installed=prefer_installed))

    print(f"  ✓ hook → {hook}")
    if not cross:
        if pth_hook.is_symlink():
            print(f"  ✗ {pth_hook} is a symlink; refusing to overwrite it.")
            return 1
        if os.path.exists(pth_hook) and not any(
                marker in _reads(pth_hook) for marker in (_SENTINEL, _PTH_SENTINEL)):
            print(f"  ✗ {pth_hook} is not ours; refusing to overwrite it.")
            return 1
        publish_distribution_private_text(pth_hook, _gate_hook_for_checkout_src(
            inject_src, prefer_installed=prefer_installed))
        print(f"  ✓ shadow-proof hook → {pth_hook}")
    verification_timeout = {} if probe_timeout is None else {"timeout": probe_timeout}
    active = _startup_gate_active(target, **verification_timeout)
    if not active:
        resolved = _resolved_sitecustomize(target, **verification_timeout)
        why = (f"sitecustomize resolves to {resolved}, not {hook}" if resolved and
               os.path.realpath(resolved) != os.path.realpath(hook)
               else f"the startup hook at {hook} did not load spendguard.install()")
        print(f"  ✗ startup gate INACTIVE: {why}. Fix the interpreter's site configuration or conflicting "
              "sitecustomize, then rerun install-hook.")
        return 1
    try:
        sdk_gate_states = _sdk_gate_states(target, **verification_timeout)
    except Exception as e:
        print(f"  ✗ couldn't verify SDK gate state in {target}: {e}")
        return 1
    print(f"  verify ({target}): {_render_sdk_gate_states(sdk_gate_states)}")
    if "present_ungated" in sdk_gate_states.values():
        print("  ✗ gate hook fired, but a present LLM SDK is NOT gated; refusing to claim this interpreter "
              "is enforcing. Run `spendguard doctor` and repair the SDK gate before use.")
        return 1
    # ensure setup is actually USABLE, not just installed: keys must resolve in this interpreter (the repo-move
    # break was silent because nothing checked this). Reconcile/report are dead without them.
    try:
        kk = _run_user_site_locked_probe([target, "-c", "from spendguard import config as c;"
                         "print('  keys: openai='+('ok' if c.api_key('OPENAI_API_KEY') else 'MISSING')+"
                         "', anthropic='+('ok' if c.api_key('ANTHROPIC_API_KEY') else 'MISSING'))"],
                        probe_timeout=probe_timeout)
    except TimeoutError as exc:
        print(f"  ✗ {exc}")
        return 1
    print(kk.stdout.strip() or ("  keys: (check failed) " + kk.stderr.strip()[-120:]))
    if "patched" in sdk_gate_states.values():
        print("  that interpreter is now gated (kill switch: GATE_DISABLE=1 or `spendguard off`).")
    else:
        print(f"  gate hook wired; no LLM SDK ({'/'.join(_GATED_SDKS)}) present here yet, so there is nothing "
              "to patch — `spendguard doctor` will show NOT ENFORCING until an SDK is installed, at which "
              "point this hook gates it.")
    print(f"  next: `spendguard doctor` — verifies keys + SaaS push readiness for this repo. Add keys to "
          f"{config.KEYS_ENV} (cwd-independent) if MISSING; add a per-repo .spendguard.json to push this repo to the server.")
    return 0


def install_skills(dest=None):
    """Deploy the repo's skills/ as Claude slash-commands (copy into ~/.claude/skills/). They then work
    as /<name> in Claude Code (CLI + the VS Code extension). `spendguard install-skills`."""
    import shutil
    from pathlib import Path
    dest = Path(dest or (Path.home() / ".claude" / "skills"))
    src = Path(__file__).resolve().parents[3] / "skills"
    if not src.is_dir():
        print(f"  no skills/ dir at {src}"); return 1
    dest.mkdir(parents=True, exist_ok=True)
    copied = []
    for d in sorted(src.iterdir()):
        if d.is_dir() and (d / "SKILL.md").exists():
            tgt = dest / d.name
            tgt.mkdir(exist_ok=True)
            shutil.copy2(d / "SKILL.md", tgt / "SKILL.md")
            copied.append(d.name)
    print(f"  ✓ installed {len(copied)} skill(s) → {dest}: {', '.join('/' + c for c in copied)}")
    print("  use them as slash-commands in Claude Code (CLI or the VS Code extension). `spend` is the quick status.")
    return 0


def cmd_install_skills(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="spendguard install-skills")
    add_registered_cli_argument(ap, 'install-skills/setup.cmd_install_skills/ap/--dest')
    a = ap.parse_args(argv)
    return install_skills(a.dest)


def cmd_install_hook(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="spendguard install-hook")
    add_registered_cli_argument(ap, 'install-hook/setup.cmd_install_hook/ap/--venv')
    add_registered_cli_argument(ap, 'install-hook/setup.cmd_install_hook/ap/--user')
    add_registered_cli_argument(ap, 'install-hook/setup.cmd_install_hook/ap/--python')
    add_registered_cli_argument(ap, 'install-hook/setup.cmd_install_hook/ap/--uninstall')
    add_registered_cli_argument(ap, 'install-hook/setup.cmd_install_hook/ap/--no-pkg')
    add_registered_cli_argument(ap, 'install-hook/setup.cmd_install_hook/ap/--prefer-installed')
    a = ap.parse_args(argv)
    if not a.venv and not a.user and not a.python:
        ap.error("give --venv <path>, or --user [--python <interp>]")
    return install_hook(a.venv, uninstall=a.uninstall, install_pkg=not a.no_pkg, user=a.user, python=a.python,
                        prefer_installed=a.prefer_installed)


def _resolve_setting(s):
    """(value, source) for one setting. env always wins; then the file; then the default."""
    env = s.get("env")
    if env and os.environ.get(env) not in (None, ""):
        return os.environ[env], f"env:{env}"
    store = s["store"]
    if store == "env":
        return s["default"], "default"
    if store.startswith("config.json:"):
        remainder = store[len("config.json:"):]
        if "." in remainder:
            sec, key = remainder.split(".", 1)
            v = (config._cfg().get(sec) or {}).get(key)
        else:
            v = config._cfg().get(remainder)
        return (v, "config.json") if v is not None else (s["default"], "default")
    if store.startswith("email.json:"):
        v = config.email_config().get(store[len("email.json:"):])
        return (v, "email.json") if v is not None else (s["default"], "default")
    if store.startswith("saas.json:"):
        v = config.saas_config().get(store[len("saas.json:"):])
        return (v, "saas.json") if v not in (None, "") else (s["default"], "default")
    return s["default"], "default"


def _coerce(ans, kind):
    if ans.lower() in ("null", "none"):
        return None
    if kind.startswith("float"):
        return float(ans)
    if kind == "bool":
        return ans.lower() in ("1", "true", "yes", "y")
    if kind.startswith("enum:"):
        opts = kind[5:].split("|")[0].split(",")
        if ans not in opts:
            print(f"  (warning: '{ans}' not in {opts})")
    if kind.startswith("json"):
        import json as _json
        return _json.loads(ans)          # structured knobs (e.g. subscription.plans) — invalid JSON raises, loudly
    return ans


def _validate_declared_setting_minimum(s, value):
    """Enforce the schema minimum for both interactive and direct configuration."""
    if value is not None and "minimum" in s:
        try:
            valid = (float(value) if s["kind"].startswith("float") else int(value)) >= s["minimum"]
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise ValueError(f"{s['key']} must be at least {s['minimum']}")


def _write_store(s, value):
    """Persist one setting to the file its schema `store` names. Returns (path, note) or raises ValueError for a
    store this command can't own (secrets live in keys.env / the real env, never in config.json)."""
    import json
    store = s["store"]
    _validate_declared_setting_minimum(s, value)
    if store == "config.json:tripwire.declared_metered" and value is not None:
        config.validate_declared_metered_workloads(value)
    if store == "config.json:consumer_audit_declarations" and value is not None:
        config.validate_consumer_declarations(value)
    if s.get("merge_mapping") and value is not None:
        from .lanes import validate_lane_timeout_mapping
        validate_lane_timeout_mapping(value, allow_removal=True)
    if store.startswith("config.json:"):
        remainder = store[len("config.json:"):]
        if (store == "config.json:consumer_audit_exempt" and value is not None
                and (not isinstance(value, list) or any(not isinstance(item, str) for item in value))):
            raise ValueError("consumers.audit_exempt must be a JSON list of absolute path strings")
        p = config.CONFIG_JSON
        try:
            cfg = json.loads(p.read_text()) if p.exists() else {}
        except Exception:
            raise ValueError(f"{p} is not valid JSON — fix or remove it first")
        if "." in remainder:
            sec, key = remainder.split(".", 1)
            cfg.setdefault(sec, {})
            if value is None:
                cfg[sec].pop(key, None)                 # explicit null = unset → fall back to the default
            elif s.get("merge_mapping"):
                previous = cfg[sec].get(key, {})
                if not isinstance(previous, dict):
                    raise ValueError(f"existing {sec}.{key} must be an object before it can be merged")
                merged = dict(previous)
                for lane, timeout in value.items():
                    if timeout is None:
                        merged.pop(lane, None)
                    else:
                        merged[lane] = timeout
                validate_lane_timeout_mapping(merged)
                cfg[sec][key] = merged
            else:
                cfg[sec][key] = value
        elif value is None:
            cfg.pop(remainder, None)
        else:
            cfg[remainder] = value
        p.parent.mkdir(parents=True, exist_ok=True)
        config.update_json(p, lambda _d: cfg,
                           required=True)               # p is CONFIG_JSON (merged settings): a corrupt file RAISES rather
        #                                                 than silently declining and dropping every other setting
        config._cfg._cache = None                       # drop the process cache so a read-back shows the new value
        return p, None
    if store in ("env", "(env only)"):
        raise ValueError(f"{s['key']} is read from the environment"
                         + (f" (${s['env']})" if s.get("env") else "")
                         + (" — put secrets in " + str(config.KEYS_ENV) if s["secret"] else ""))
    raise ValueError(f"{s['key']} lives in {store} — edit that file (or use the command that owns it)")


def cmd_config(argv=None):
    argv = list(argv or [])
    # `config set <dotted.key> <value>` — the documented way to set caps. It was a NO-OP for four releases
    # (argv was never read): the docs-site quickstart's "set caps" step printed a confident config table and
    # changed nothing, on a tool whose whole job is caps. Driven by the SETTINGS registry, so every knob is
    # settable and validated the same way `init` does it.
    if argv and argv[0] == "set":
        if len(argv) < 3:
            print("usage: spendguard config set <section.key> <value>   (value 'null' unsets → default)")
            print("  e.g. spendguard config set caps.per_batch 30 · caps.llm.daily 50 · gate.autotune apply")
            return 2
        dotted, raw = argv[1], " ".join(argv[2:])
        return set_declared_configuration_value(dotted, raw)
    if argv and argv[0] not in ("show", "list"):
        print(f"unknown config subcommand {argv[0]!r} — `config` (show all) or `config set <section.key> <value>`")
        return 2
    return show_declared_configuration()


def set_declared_configuration_value(dotted: str, raw: str) -> int:
    """Write one declared setting using its existing coercion and store policy."""
    entry_prefix = "tripwire.declared_metered."
    if dotted.startswith(entry_prefix):
        intent = dotted[len(entry_prefix):]
        try:
            value = _coerce(raw, "json")
            config.validate_declared_metered_workloads({intent: value})
            def merge_metered_declaration(data):
                declarations = data.setdefault("tripwire", {}).setdefault("declared_metered", {})
                config.validate_declared_metered_workloads(declarations)
                declarations[intent] = value
                return data
            config.update_json(config.CONFIG_JSON, merge_metered_declaration, required=True)
            config._cfg._cache = None
        except (ValueError, TypeError) as e:
            print(f"cannot set {dotted}: {e}")
            return 2
        except Exception as e:
            print(f"cannot set {dotted}: {e}")
            return 1
        print(f"{dotted} = {value}   → {config.CONFIG_JSON}")
        return 0
    by_dotted = {f"{s['section']}.{s['key']}": s for s in config_schema.SETTINGS}
    s = by_dotted.get(dotted)
    if not s:
        import difflib
        near = difflib.get_close_matches(dotted, by_dotted, n=3, cutoff=0.5)
        print(f"unknown setting {dotted!r}" + (f" — did you mean: {', '.join(near)}?" if near else ""))
        print("  `spendguard config` lists every setting with its current value + source.")
        return 2
    try:
        value = _coerce(raw, s["kind"])
        path, _ = _write_store(s, value)
    except ValueError as e:
        print(f"cannot set {dotted}: {e}")
        return 2
    except Exception as e:
        print(f"cannot set {dotted}: {e}")
        return 1
    if s.get("merge_mapping") and value is not None:
        value, _ = _resolve_setting(s)
    shown = "***set***" if s["secret"] else ("(unset → default)" if value is None else value)
    print(f"{dotted} = {shown}   → {path}")
    now, src = _resolve_setting(s)
    if src.startswith("env:"):                      # a live env var still wins — say so, don't pretend
        print(f"  ⚠ an environment variable ({src[4:]}) overrides this at runtime; current effective value: {now}")
    if dotted in {"advisor.codex_daemon_pool_size", "dispatch.global_concurrency",
                  "dispatch.lane_concurrency_codex", "dispatch.lane_concurrency"}:
        print(f"  {config.POOL_SIZING_RESTART_NOTICE}")
    return 0


def undeclared_configuration_file_paths():
    """Find file entries outside schema-owned paths, retaining whole declared mappings."""
    prefix = "config.json:"
    declared = {tuple(setting["store"][len(prefix):].split("."))
                for setting in config_schema.SETTINGS if setting["store"].startswith(prefix)}

    def visit(value, path):
        if path in declared:
            return
        if isinstance(value, dict) and value:
            for key, child in value.items():
                yield from visit(child, (*path, key))
        elif path:
            yield ".".join(path)

    return list(visit(config._cfg(), ()))


def show_declared_configuration() -> int:
    """Display the complete existing declared settings table with secret masking."""
    print(f"spendguard config  (home: {config.HOME})\n")
    for sec, items in config_schema.sections().items():
        print(f"[{sec}]")
        for s in items:
            v, src = _resolve_setting(s)
            if s["secret"] and v:
                disp = "***set***"
            elif v in (None, ""):
                disp = "(unset)"
            else:
                disp = v
            print(f"  {s['key']:<20} {str(disp):<28} {src}")
    undeclared = undeclared_configuration_file_paths()
    if undeclared:
        print("\n[undeclared file keys] (values hidden; secret status is unknown)")
        for dotted in undeclared:
            print(f"  {dotted}  config.json: {config.CONFIG_JSON}")
    print(f"\nfiles: {config.CONFIG_JSON} (config) · {config.KEYS_ENV} (secrets) · {config.saas_path()} · {config.HOME / 'email.json'}")
    print("change one: `spendguard config set <section.key> <value>`  (e.g. config set caps.per_batch 30; 'null' unsets)")
    print("Secrets (LLM / compute / org keys) live in keys.env or the environment — never in the config files.")
    return 0


def _parse_caps_json(text):
    """Tolerantly pull a {llm,compute,total} JSON object of USD monthly caps from the model's reply."""
    import re
    m = re.search(r"\{[^{}]*\}", text or "")
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except Exception:
        return None
    out = {}
    for k in ("llm", "compute", "total"):
        v = d.get(k)
        if isinstance(v, (int, float)) and v > 0:
            out[k] = float(v)
    return out or None


def _chat_caps():
    """Conversational cap setup. Uses YOUR own key for ONE small realtime call, caged under caps.meta (intent
    spendguard:init — separate budget, excluded from the corpus), estimate-first. NEVER the server. Returns
    {llm,compute,total} monthly USD, or None to fall back to the deterministic prompts."""
    if threading.current_thread() is not threading.main_thread():
        return None
    import spendguard.manage.admission.admission_accessors as gate
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    gate.resolve_install()   # ensure the gate is enforcing IN THIS PROCESS so the call is metered under caps.meta
    model = config.advisor_model()
    try:
        ans = input('  Describe your monthly budgets (+ anything about projects), e.g.\n'
                    '  "$2k/mo for LLMs and $800 for GPUs"\n  > ').strip()
    except EOFError:
        return None
    if not ans:
        return None
    sys = ("Extract the user's MONTHLY spend caps as STRICT JSON, USD numbers only, no prose, no code fence. "
           "Keys: llm (LLM/API monthly cap), compute (GPU/remote-compute monthly cap), total (overall ceiling; "
           "if unstated use llm+compute). Omit any key you cannot infer. "
           'Example: {"llm":2000,"compute":800,"total":2800}')
    print(f'\n  (this uses YOUR {model} key for one small call, caged under caps.meta ${config.meta_cap():.2f}/day, est ~$0.001 — never the server)')
    try:
        with _call_corpus_accessors.resolve_calls_context(intent="spendguard:init"):
            r = _execution_accessors.resolve_call(model, ans, sig="spendguard:init", system=sys)
    except Exception as e:
        print(f"  (conversational setup unavailable: {e} — falling back to prompts)")
        return None
    if r.get("error"):
        print(f"  (conversational setup unavailable: {r['error']} — falling back to prompts)")
        return None
    caps = _parse_caps_json(r.get("text", ""))
    if caps and r.get("cost"):
        print(f"  parsed your budgets (caged cost ${r['cost']:.4f}).")
    return caps


def _scaffold_keys_env():
    """Write ~/.spendguard/keys.env with commented placeholders for every secret key (LLM providers, vast.ai,
    the team/org roll-up key) — ONLY if it doesn't already exist, so real keys are never clobbered. chmod 600.
    Returns (path, created?). The file is loaded into the environment on `import spendguard` (config.load_key_files),
    so both spendguard and the user's own openai/anthropic clients pick the keys up. A real env var always wins."""
    import os
    p = config.KEYS_ENV
    if p.exists():
        return p, False
    key_names = [s["env"] for s in config_schema.SETTINGS if s["section"] == "keys" and s.get("env")]
    llm = [k for k in key_names if k != "VAST_API_KEY"]
    lines = [
        "# spendguard secrets — fill the ones you use (blank = that provider/feature is off).",
        "# Loaded into the environment on `import spendguard`; a REAL env var always wins. Keep private (chmod 600).",
        "",
        "# ── LLM provider keys ──",
        *[f"{k}=" for k in llm],
        "",
        "# ── Remote compute ──",
        "VAST_API_KEY=",
        "",
        "# ── Team/org roll-up key from llmspendguard.com (dashboard → keys) ──",
        "SPENDGUARD_SAAS_KEY=",
    ]
    try:
        config.HOME.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(lines) + "\n")
        try:
            os.chmod(p, 0o600)
        except Exception:
            pass
        return p, True
    except Exception:
        return p, False


def _reraise_if_governance_stop(e):
    """Re-raise a GOVERNANCE stop — a spend refusal / dispatch deadline (`gate.resolve_is_deliberate_stop`) or a ledger lock
    (`ledger.LockedError`) — so a best-effort setup step never downgrades it to 'skipped'. The same 'stop or locked'
    concept `provider_tokens._stop_or_locked` uses, delegated to the canonical predicates rather than re-listed. Any
    other exception is left for the caller's broad handler to report."""
    try:
        from .. import ledger
        import spendguard.manage.admission.admission_accessors as gate
        stop = gate.resolve_is_deliberate_stop(e) or isinstance(e, ledger.LockedError)
    except Exception:
        stop = False
    if stop:
        raise e


def _prompt_yn(prompt, default=True, assume=False, eof=None):
    """A [Y/n] prompt. `assume` (the zero-prompt path) returns `default` with NO input; a closed stdin (EOFError —
    a piped `init`, or CI) returns `eof` when given else `default`; an empty line keeps `default`. One place so every
    step's prompt behaves identically."""
    if assume:
        return default
    if threading.current_thread() is not threading.main_thread():
        return default if eof is None else eof
    try:
        ans = input(f"  {prompt} {'[Y/n]' if default else '[y/N]'}\n  > ").strip().lower()
    except EOFError:
        return default if eof is None else eof
    if ans == "":
        return default
    return ans in ("y", "yes", "1", "true")


def _autowire_lanes():
    """Auto-detect installed + logged-in $0 subscription lanes and, when at least one is READY and advisor.executor
    is still the metered default, flip it to 'pool' so realtime meta/best-value calls prefer the plans (billed $0)
    before the metered API. Reuses the detection primitive (`lanes.lanes_status`) and the validated writer
    (`tier_config._write_advisor_cfg`) — no new mechanism. NEVER clobbers an executor the user or the
    SPENDGUARD_ADVISOR_EXECUTOR env already chose. Detection is host state only ($0, no model calls), so it is safe
    under --quick / on CI (no ready lane ⇒ no change). advisor.lane_models is intentionally NOT auto-seeded: without
    the plan's real model a priced guess would UNDERCOUNT the lane's value (a wrong number pointing the wrong way) —
    the user declares it deliberately with `spendguard lanes set-model`, which validates the model is priced."""
    try:
        from .. import lanes as _lanes, tier_config, config as _cfg
        st = _lanes.lanes_status()
    except Exception as e:
        _reraise_if_governance_stop(e)
        print(f"\n  (subscription-lane auto-detect unavailable: {e})")
        return None
    ready = [ln for ln in st["lanes"] if ln.get("auth") == "ok"]
    print("\nSubscription lanes ($0 plan-covered execution for realtime meta prompts + best-value calls):")
    env_exec = os.environ.get("SPENDGUARD_ADVISOR_EXECUTOR")
    stored_exec = _cfg._cfg_get("advisor", "executor", None)
    if ready:
        names = ", ".join(ln["lane"] for ln in ready)
        if env_exec:
            print(f"  detected ready: {names} — but $SPENDGUARD_ADVISOR_EXECUTOR={env_exec} pins the executor; leaving it.")
        elif stored_exec and stored_exec != "api":
            print(f"  detected ready: {names} — advisor.executor already {stored_exec!r}; leaving it.")
        else:
            try:
                tier_config._write_advisor_cfg("executor", "pool")
                print(f"  ✓ detected ready: {names}")
                print("  ✓ set advisor.executor = 'pool' — realtime calls now try these $0 lanes first "
                      "(revert anytime: `spendguard config set advisor.executor api`).")
            except Exception as e:
                _reraise_if_governance_stop(e)             # a lock / refusal from the writer must surface, not 'skip'
                print(f"  (could not set advisor.executor: {e})")
    # the standard per-lane state block (now reflects the executor just set) + the definitive probe hint
    try:
        summary = _lanes.lane_summary_lines()
    except Exception as e:
        _reraise_if_governance_stop(e)
        summary = []
    if summary:
        for line in summary:
            print("  " + line)
        print("  Verify end-to-end: `spendguard lanes --probe` (one tiny plan-billed prompt per lane, $0).")
    elif not ready:
        hint = next((ln["activate"] for ln in st["lanes"] if ln.get("activate")), None)
        print("  none active yet — realtime runs on the metered API. Activate a plan lane to route at $0"
              + (f":\n    {hint}" if hint else " (`spendguard lanes` shows each lane's step)."))
        print("  then re-run `spendguard init` (or `spendguard config set advisor.executor pool`).")
    # re-read so the RETURNED status reflects any executor we just wrote (the closing card must not show the pre-write
    # value) — cheap: lanes_status reads host state + the cached auth artifacts, no model calls.
    try:
        return _lanes.lanes_status()
    except Exception:
        return st


def _run_integration_installers(quick=False, do_all=False):
    """One guided flow that folds the five modular installers together — gate THIS interpreter, register the MCP
    tools, install the in-chat receipt, drop the global assistant rule, install the slash-commands. Each step is
    idempotent + reversible, prints its own result, and is a per-step [Y/n]. Reuses the existing installers (no
    reimplementation): `install_hook`, `mcp_server.register_client`, `receipt.install_cli`, `install_rule`,
    `install_skills`. A governance stop from any step propagates (never downgraded to 'skipped').

    Flag semantics (backward-compatible): plain `--quick` stays CONFIG-ONLY and returns here untouched; `--all`
    opts into the wiring (per-step prompts); `--all --quick` runs every step at its default with NO prompts (the
    one-command full setup); plain interactive asks a single gateway question first, then per-step. Returns the list
    of step labels that were wired (for the closing setup card), or None when the flow was skipped entirely."""
    import sys
    if quick and not do_all:
        return None                                        # preserve the original --quick: config defaults only
    if not do_all:                                         # plain interactive: one gateway question gates the flow
        if not _prompt_yn("Wire spendguard into your dev tools now — gate this Python, MCP tools, in-chat receipt, "
                          "global assistant rule, slash-commands?", default=True, eof=False):
            print("  skipped — wire any later: `spendguard install-hook`, `spendguard mcp --register`, "
                  "`spendguard install-receipts`, `spendguard install-rule --global`, `spendguard install-skills` "
                  "(or `spendguard init --all` for all of them).")
            return None
    print("\nWiring spendguard into your tools (each step optional, idempotent, reversible):")
    wired = []                                             # step labels that actually ran → the closing card
    # 1) gate THIS interpreter so every LLM script it runs is spend-checked
    if _prompt_yn("Gate this Python so LLM scripts here are always spend-checked (recommended)?",
                  default=True, assume=quick):
        try:
            if sys.prefix != sys.base_prefix:              # inside a venv where spendguard already imports → no pip
                install_hook(venv=sys.prefix, install_pkg=False)
            else:                                          # base/system python: PEP668-safe path-injecting usercustomize
                install_hook(user=True, python=sys.executable)
            wired.append("gate")
        except Exception as e:
            _reraise_if_governance_stop(e)
            print(f"  (gate step skipped: {e})")
    # 2) MCP tools in Claude Code
    if _prompt_yn("Register the spendguard MCP tools (model-advisor + spend) in Claude Code?",
                  default=True, assume=quick):
        try:
            from .. import mcp_server
            mcp_server.register_client()
            wired.append("MCP")
        except Exception as e:
            _reraise_if_governance_stop(e)
            print(f"  (MCP step skipped: {e})")
    # 3) always-on in-chat spend receipt
    if _prompt_yn("Install the always-on in-chat spend receipt (Claude Code)?", default=True, assume=quick):
        try:
            from .. import receipt
            receipt.install_cli([])
            wired.append("receipt")
        except Exception as e:
            _reraise_if_governance_stop(e)
            print(f"  (receipt step skipped: {e})")
    # 4) global assistant rule — every project's assistant then routes LLM code through spendguard
    if _prompt_yn("Add the spendguard rule to your global assistant instructions (~/.claude/CLAUDE.md)?",
                  default=True, assume=quick):
        try:
            install_rule(glob_=True)
            wired.append("rule")
        except Exception as e:
            _reraise_if_governance_stop(e)
            print(f"  (rule step skipped: {e})")
    # 5) slash-commands
    if _prompt_yn("Install spendguard slash-commands (/spend, /spendguard-learn, …) for Claude Code?",
                  default=True, assume=quick):
        try:
            install_skills()
            wired.append("skills")
        except Exception as e:
            _reraise_if_governance_stop(e)
            print(f"  (skills step skipped: {e})")
    print("\n  ✓ tool wiring complete — `spendguard doctor` confirms the gate is ENFORCING here.")
    return wired


def _preflight_keys():
    """Report, for EVERY declared provider/compute key (config_schema SETTINGS section=='keys' — the SSOT, not a
    hand-picked openai/anthropic pair), whether it RESOLVES in this interpreter, and for each one NOT set print where
    to GET it (config_schema.KEY_HELP_URLS) so a first-timer isn't left guessing. This is the silent gap that broke
    reconcile/report after a repo move (a cwd-relative .env lost the keys). Data-driven: a new provider key added to
    SETTINGS appears here automatically. Returns (resolved, missing) counts for a caller's summary card."""
    print(f"  key pre-flight — reconcile/report + metered fallback are blind without these (put the ones you use in "
          f"{config.KEYS_ENV}, which is cwd-independent):")
    resolved = missing = 0
    for s in config_schema.SETTINGS:
        # section=='keys' also carries the key_profile SELECTOR (not a credential); only s['secret'] rows are actual
        # provider/compute keys to resolve — filtering on that keeps a non-secret selector out of the pre-flight.
        if s["section"] != "keys" or not s.get("secret") or not s.get("env"):
            continue
        env = s["env"]
        try:
            k = config.api_key(env)
        except Exception:
            k = None
        if k:
            resolved += 1
            print(f"    🟢 {env:<20} resolved")
        else:
            missing += 1
            url = config_schema.KEY_HELP_URLS.get(env)
            print(f"    🔴 {env:<20} not set" + (f"  → get one: {url}" if url else ""))
    print(f"  ({resolved} resolved · {missing} not set — set only the providers you use; blank = that provider is off.)")
    return resolved, missing


def _setup_summary_card(keys_counts, lanes_st, wired):
    """The closing 'you're set up' card: the few facts that answer 'is spendguard actually working HERE', assembled
    from state cmd_init ALREADY computed (no re-probe) — the gate's own enforcing check (gate.resolve__any_patched), the key
    pre-flight counts, the ready $0 lanes from lanes_status, and what the installer flow wired — then the ONE command
    that proves the path end-to-end. The proof is OFFERED, never auto-run: a probe bills plan tokens, and setup must
    not spend on the user's behalf."""
    import spendguard.manage.admission.admission_accessors as _gate
    try:
        enforcing = _gate.resolve__any_patched()
    except Exception:
        enforcing = None
    resolved, missing = keys_counts if keys_counts else (0, 0)
    ready = [ln["lane"] for ln in (lanes_st or {}).get("lanes", []) if ln.get("auth") == "ok"]
    executor = (lanes_st or {}).get("executor", "api")
    bar = "─" * 64
    print("\n" + bar)
    print("spendguard is set up — status here:")
    if enforcing:
        print("  gate       🟢 ENFORCING in this interpreter")
    else:
        print("  gate       🟡 not enforcing in THIS shell — put `import spendguard; spendguard.require()` at the top "
              "of a script (fails closed), or `spendguard install-hook` to gate the interpreter")
    print(f"  keys       {resolved} resolved"
          + (f" · {missing} not set (get-a-key links above)" if missing else "  (all declared keys set)"))
    if ready:
        print(f"  $0 lanes   🟢 {', '.join(ready)}   (advisor.executor = {executor})")
    else:
        print(f"  $0 lanes   none active — realtime runs metered (advisor.executor = {executor})")
    if wired:
        print(f"  wired      {', '.join(wired)}")
    print(bar)
    if ready:
        print("Prove the $0-lane path end-to-end →  spendguard lanes --probe   (one tiny plan-billed prompt per lane, $0)")
    elif resolved:
        print("Prove it end-to-end →  spendguard doctor   (verifies the gate + keys + ledger for this repo)")
    else:
        print("Add a key (links above), then →  spendguard doctor   (verifies everything is wired)")


def _setup_prompts_are_disabled(quick):
    """Keep setup noninteractive for quick mode and background threads."""
    return quick or threading.current_thread() is not threading.main_thread()


def cmd_init(argv=None):
    argv = list(argv or [])
    quick = bool({registered_cli_option_token('init/--quick'), registered_cli_option_token('init/--yes'), registered_cli_option_token('init/-y')} & set(argv))   # fast path: write defaults, zero prompts (CI/onboarding)
    skip_prompts = _setup_prompts_are_disabled(quick)
    do_all = registered_cli_option_token('init/--all') in argv                                # also WIRE the tools (gate/MCP/receipt/rule/skills)
    _mode = "  (--all --quick: full setup, no prompts)" if (quick and do_all) else \
            "  (--quick: writing defaults, no prompts)" if quick else \
            "  (--all: also wiring your tools)" if do_all else ""
    print("spendguard setup" + _mode + "\n")
    print("  spendguard runs FULLY STANDALONE — a local spend gate on this machine, no account needed.")
    print("  Optionally connect to a team/org dashboard (llmspendguard.com) to roll spend up across your team.")
    print("  This also auto-detects your $0 subscription lanes; add `--all` to wire the gate, MCP tools, in-chat "
          "receipt, assistant rule + slash-commands in one go (`--all --quick` = zero prompts).\n")
    connect = registered_cli_option_token('init/--connect') in argv
    if not connect and registered_cli_option_token('init/--local') not in argv and not skip_prompts:
        try:
            connect = input("  Connect to a team/org now? (needs an org key from your admin; or use `spendguard saas link` later) [y/N]\n  > ").strip().lower() in ("y", "yes")
        except EOFError:
            connect = False
    cfgjson = dict(config._cfg())
    ep = config.HOME / "email.json"
    sp = config.saas_path()
    email, saas = {}, {}
    if ep.exists():
        try:
            email = json.loads(ep.read_text())
        except Exception:
            pass
    if sp.exists():
        try:
            saas = json.loads(sp.read_text())
        except Exception:
            pass
    # Two ways to set caps: --chat (one caged LLM call parses your plain-English budgets) or the default
    # deterministic prompts. --chat falls back to prompts if no key / the call fails.
    chat = registered_cli_option_token('init/--chat') in (argv or [])
    chat_set = False
    if chat:
        print("\n  Conversational setup (--chat):")
        got = _chat_caps()
        if got:
            caps = cfgjson.setdefault("caps", {})
            for k in ("llm", "compute", "total"):
                if got.get(k):
                    caps.setdefault(k, {})["monthly"] = got[k]
            print("  → set " + ", ".join(f"caps.{k}.monthly=${int(v)}" for k, v in got.items()))
            chat_set = True
        else:
            print("  (falling back to prompts)")
    if not quick:
        print("\n  Enter keeps the current/default; 'null' clears.\n")
    for s in config_schema.SETTINGS:
        if skip_prompts:
            continue  # --quick: no prompts — every setting keeps its current/default value
        if chat_set and s["section"] != "saas":
            continue  # --chat set the caps; keep defaults for the rest (tune later via `spendguard config set`)
        if s["section"] == "keys" or s["store"] == "env":
            continue  # env-only (API keys, home, prices override) — instructed below, not written
        if not connect and s["section"] == "saas":
            continue  # local-only: skip all team/org connection prompts
        cur, _src = _resolve_setting(s)
        try:
            ans = input(f"{s['section']}.{s['key']}  [{cur}]  — {s['desc']}\n  > ").strip()
        except EOFError:
            ans = ""
        if ans == "":
            continue
        try:
            val = _coerce(ans, s["kind"])
            _validate_declared_setting_minimum(s, val)
        except ValueError as exc:
            print(f"  (invalid value '{ans}': {exc}; skipped)")
            continue
        if s["store"].startswith("config.json:"):
            sec, key = s["store"][len("config.json:"):].split(".", 1)
            cfgjson.setdefault(sec, {})[key] = val
        elif s["store"].startswith("email.json:"):
            email[s["store"][len("email.json:"):]] = val
        elif s["store"].startswith("saas.json:"):
            saas[s["store"][len("saas.json:"):]] = val
    # THROUGH THE ONE SAFE WRITER. `cfgjson` is built from the settings this command is changing, so
    # writing it whole DROPPED every key the command did not touch. Merged into the existing file instead,
    # atomically, with the prior version kept.
    def _merge(cur):
        for sec, kv in cfgjson.items():
            cur.setdefault(sec, {}).update(kv if isinstance(kv, dict) else {})
        return cur
    config.save_config(_merge, reason="setup")
    if email:
        config.update_json(ep, lambda _d: email, quarantine_unparseable=True)   # init writes the user's identity wholesale:
    if saas:                                                                     # recover a corrupt prior file so the new
        config.update_json(sp, lambda _d: saas, quarantine_unparseable=True)     # values persist, never a silent decline reported as "wrote"
    print(f"\nwrote {config.CONFIG_JSON}" + (f" and {ep}" if email else "") + (f" and {sp}" if saas else ""))
    # Contributor identity is a MUST (it's the billable/rollup user). Materialize + show the resolved id now so it's
    # never blank/unattributed; an email here also becomes the alert target.
    try:
        from ..egress import saas_accessors
        ident = saas_accessors.resolve_contributor()
        if config.is_email(ident):
            print(f"Contributor: {ident}  (email — per-user roll-up, billing, AND alerts)")
        else:
            print(f"Contributor: {ident}  (auto anonymous id — attribution works; set an email via `spendguard init` for alerts)")
    except Exception:
        pass
    if connect:
        print("\nTeam/org: put your org key in saas.json (saas.api_key) if you haven't, then run `spendguard saas link` "
              "to approve in the browser + set your verified email.")
    else:
        print("\nRunning LOCAL-ONLY (no account). Connect a team anytime: `spendguard init --connect`, or "
              "`spendguard saas link` once you have an org key.")
    kp, created = _scaffold_keys_env()
    keys = ", ".join(s["env"] for s in config_schema.SETTINGS if s["section"] == "keys")
    print(f"\nSecrets → {kp}" + ("  (scaffolded with placeholders — fill the ones you use)" if created
                                 else "  (already present)"))
    print(f"  holds: {keys}, SPENDGUARD_SAAS_KEY — loaded into the env on `import spendguard`; a real env var wins.")
    # Pre-flight: do the keys actually RESOLVE here? This is exactly the silent gap that broke reconcile/report
    # after a repo move (cwd-relative .env lost the keys). Now data-driven over EVERY declared key, with a get-a-key
    # link for anything not set — same check as `spendguard doctor`, surfaced at setup.
    _keys = _preflight_keys()
    if (cfgjson.get("budget") or {}).get("backend") == "sqlite":
        print(f"SQLite budget ledger will be created at {config.db_path()} on first charge.")
    # Subscription lanes: DETECT the ready ones and auto-route realtime calls through them at $0 (executor='pool'),
    # then show each lane's state + exactly what activates the inactive ones. Supersedes the old print-only block —
    # at call time a dead lane degrades silently to the metered API, so setup is where the routing must be wired.
    _lanes_st = _autowire_lanes()
    # Fold the modular installers into this one command (gate / MCP / receipt / rule / skills). Plain `--quick` stays
    # config-only; `--all` (optionally with --quick) wires the tools; plain interactive asks a single gateway first.
    _wired = _run_integration_installers(quick=quick, do_all=do_all)
    # Cold-start the cost advisor from your OWN history (so day-one recommendations aren't empty).
    print("\nSeed the advisor: `spendguard bootstrap` mines your past provider batches (free retrieval) into a "
          "starter cost+quality corpus — the paid reasoning step is caged by caps.meta + estimate-first (opt-in --run).")
    print("  In Claude Code, the /spendguard-learn skill runs this for you.")
    # Close on the 'you're set up' card + the one command that proves it (assembled from the state above, no re-probe).
    _setup_summary_card(_keys, _lanes_st, _wired)
    return 0


_platform_accessors.set__probe_resolver(lambda *args, **kwargs: _probe(*args, **kwargs))
_platform_accessors.set__startup_gate_active_resolver(
    lambda *args, **kwargs: _startup_gate_active(*args, **kwargs)
)
_platform_accessors.set_gate_pth_hidden_diagnosis_resolver(
    lambda *args, **kwargs: gate_pth_hidden_diagnosis(*args, **kwargs)
)
_platform_accessors.set_install_hook_resolver(lambda *args, **kwargs: install_hook(*args, **kwargs))




_USER_SITE_THREAD_LOCKS = {}
_USER_SITE_THREAD_LOCKS_GUARD = threading.Lock()
_USER_SITE_LOCK_DEPTH = threading.local()
_USER_SITE_LOCK_FILENAME = '.spendguard-user-site.lock'
USER_SITE_LOCK_TIMEOUT_SECONDS = 30
USER_SITE_LOCK_POLL_SECONDS = 0.05


def acquire_distribution_site_file_lock(handle, root, deadline):
    """Bound the cross-process flock wait and name its site on timeout."""
    while True:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"user-site lock straggler: {root}")
            time.sleep(min(USER_SITE_LOCK_POLL_SECONDS, remaining))


@contextlib.contextmanager
def lock_distribution_user_site_processes(site, quarantine_root=None, *, timeout=USER_SITE_LOCK_TIMEOUT_SECONDS):
    """Serialize all writers to a resolved user site, including nested calls."""
    del quarantine_root  # Kept for compatibility with existing callers.
    root = Path(site).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    with _USER_SITE_THREAD_LOCKS_GUARD:
        thread_lock = _USER_SITE_THREAD_LOCKS.setdefault(root, threading.RLock())
    deadline = time.monotonic() + timeout
    if not thread_lock.acquire(timeout=timeout):
        raise TimeoutError(f"user-site lock straggler: {root}")
    try:
        depths = getattr(_USER_SITE_LOCK_DEPTH, 'sites', None)
        if depths is None:
            depths = _USER_SITE_LOCK_DEPTH.sites = {}
        if depths.get(root, 0):
            depths[root] += 1
            try:
                yield
            finally:
                depths[root] -= 1
            return
        lock_descriptor = os.open(root / _USER_SITE_LOCK_FILENAME,
                                  os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(lock_descriptor, 'r') as handle:
            acquire_distribution_site_file_lock(handle, root, deadline)
            depths[root] = 1
            try:
                yield
            finally:
                del depths[root]
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        thread_lock.release()

_platform_accessors.set_lock_distribution_user_site_processes_resolver(lock_distribution_user_site_processes)


DISTRIBUTION_PACKAGING_WHEEL_GLOB = "pip-*.whl"


class DistributionPackagingUnavailable(ImportError):
    """No supported source of packaging is available."""


def distribution_bundled_pip_wheels():
    """Locate the pip wheels shipped with this interpreter, if ensurepip exists."""
    import ensurepip
    directory = Path(getattr(ensurepip, "_WHEEL_PKG_DIR", None) or
                     Path(ensurepip.__file__).parent / "_bundled")
    return directory, list(directory.glob(DISTRIBUTION_PACKAGING_WHEEL_GLOB))


DISTRIBUTION_PACKAGING_SUBPROCESS_TIMEOUT_SECONDS = 30
def evaluate_distribution_packaging_payload(source, operation, payload):
    import importlib
    if operation == "wheels":
        parse = importlib.import_module(source + ".utils").parse_wheel_filename
        result = []
        for item in payload:
            try:
                name, version, _, _ = parse(item)
                result.append([str(name), str(version)])
            except ValueError:
                result.append(None)
        return result
    if operation in ("requirements", "requirements_optional", "satisfies"):
        requirement = importlib.import_module(source + ".requirements").Requirement
        result = []
        for item in payload:
            try:
                parsed = requirement(item[0] if operation == "satisfies" else item)
                result.append(item[1] in parsed.specifier if operation == "satisfies" else [item, parsed.name])
            except ValueError:
                if operation != "requirements_optional":
                    raise
                result.append(None)
        return result
    if operation == "versions":
        version = importlib.import_module(source + ".version").Version
        return [version(actual) >= version(minimum) for actual, minimum in payload]
    raise ValueError("unknown packaging operation: " + operation)


DISTRIBUTION_PACKAGING_SUBPROCESS_SCRIPT = r'''
import json, sys
request = json.load(sys.stdin)
json.dump(evaluate_distribution_packaging_payload("pip._vendor.packaging", request["operation"], request["payload"]), sys.stdout)
'''


def distribution_packaging_evaluate(operation, payload):
    """Evaluate packaging operations and return JSON-compatible data only."""
    import subprocess
    from .distribution_user_site import distribution_clean_environment
    failures = []
    for source in ("packaging", "pip._vendor.packaging"):
        try:
            return evaluate_distribution_packaging_payload(source, operation, payload)
        except ImportError as exc:
            failures.append(f"{source}: {exc}")
    try:
        import inspect
        directory, wheels = distribution_bundled_pip_wheels()
        if len(wheels) != 1:
            raise ImportError(f"expected one pip wheel in {directory}, found {len(wheels)}")
        environment = distribution_clean_environment()
        environment["PYTHONPATH"] = str(wheels[0])
        script = inspect.getsource(evaluate_distribution_packaging_payload) + DISTRIBUTION_PACKAGING_SUBPROCESS_SCRIPT
        result = subprocess.run([sys.executable, "-c", script],
                                input=json.dumps({"operation": operation, "payload": payload}),
                                capture_output=True, text=True, env=environment,
                                timeout=DISTRIBUTION_PACKAGING_SUBPROCESS_TIMEOUT_SECONDS)
        if result.returncode:
            raise ImportError(f"subprocess exit {result.returncode}: {result.stderr}")
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired as exc:
        stderr = exc.stderr or b""
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        failures.append(f"ensurepip bundled wheel: {exc}; stderr: {stderr}")
    except (ImportError, OSError, subprocess.SubprocessError, ValueError) as exc:
        failures.append(f"ensurepip bundled wheel: {exc}")
    raise DistributionPackagingUnavailable("packaging unavailable: " + "; ".join(failures))
