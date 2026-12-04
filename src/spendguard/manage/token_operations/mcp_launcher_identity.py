"""Parse fixed launcher argument grammars for configured MCP process identities."""
import os
from pathlib import Path

# Each row is a launcher executable, its fixed prefix, and package-selection flags.
MCP_LAUNCHER_EQUIVALENCES = (
    ("npx", (), ("-y", "--yes")),
    ("npm", ("exec",), ("-y", "--yes")),
    ("uvx", (), ()),
    ("pipx", ("run",), ()),
)
MCP_NODE_EXECUTABLE = "node"
MCP_ARG_SEPARATOR = "--"
MCP_PYTHON_FRAMEWORK_EXECUTABLE = ("Resources", "Python.app", "Contents", "MacOS", "Python")
MCP_PYTHON_VENV_CONFIGURATION = "pyvenv.cfg"
MCP_PYTHON_SYSTEM_LAUNCHERS = ("/usr/bin/python3",)
MCP_PYTHON_DEVELOPER_FRAMEWORK_ROOTS = (
    "/Library/Developer/CommandLineTools/Library/Frameworks",
    "/Applications/Xcode.app/Contents/Developer/Library/Frameworks",
)
MCP_PYTHON_INTERPRETER_EQUIVALENCES = ("venv-home-framework", "home-framework", "system-developer-framework")


def _mcp_python_framework_version_directory(executable):
    path = Path(os.path.realpath(executable))
    parts = path.parts
    suffix = MCP_PYTHON_FRAMEWORK_EXECUTABLE
    if tuple(parts[-len(suffix):]) != suffix:
        return None
    version_dir = path.parents[len(suffix) - 1]
    if version_dir.parent.name != "Versions" or not version_dir.parent.parent.name.endswith(".framework"):
        return None
    return version_dir


def _mcp_python_venv_home(executable):
    path = Path(executable)
    for directory in (path.parent, path.parent.parent):
        try:
            lines = (directory / MCP_PYTHON_VENV_CONFIGURATION).read_text().splitlines()
        except (FileNotFoundError, NotADirectoryError):
            continue
        for line in lines:
            key, separator, value = line.partition("=")
            if separator and key.strip() == "home":
                return Path(os.path.realpath(value.strip()))
    return None


def _mcp_python_interpreters_equivalent(configured, observed):
    version_dir = _mcp_python_framework_version_directory(observed)
    if version_dir is None:
        return False
    home = _mcp_python_venv_home(configured)
    system = os.path.realpath(configured) in {os.path.realpath(path) for path in MCP_PYTHON_SYSTEM_LAUNCHERS}
    home_bin = Path(os.path.realpath(version_dir / "bin"))
    executable = Path(os.path.realpath(configured))
    facts = {
        "venv-home-framework": home == home_bin,
        "home-framework": executable.parent == home_bin and executable.name.startswith("python"),
        "system-developer-framework": system and any(
            version_dir.is_relative_to(Path(os.path.realpath(root))) for root in MCP_PYTHON_DEVELOPER_FRAMEWORK_ROOTS),
    }
    return any(facts[row] for row in MCP_PYTHON_INTERPRETER_EQUIVALENCES)


def _mcp_launcher_package_parts(argv):
    if not argv:
        return None
    executable = os.path.basename(argv[0])
    for launcher, prefix, flags in MCP_LAUNCHER_EQUIVALENCES:
        if executable != launcher or tuple(argv[1:1 + len(prefix)]) != prefix:
            continue
        rest = list(argv[1 + len(prefix):])
        while rest and rest[0] in flags:
            rest.pop(0)
        if rest and rest[0] == MCP_ARG_SEPARATOR:
            rest.pop(0)
        if not rest or rest[0].startswith("-"):
            return None
        package = rest.pop(0)
        if rest and rest[0] == MCP_ARG_SEPARATOR:
            rest.pop(0)
        family = "javascript" if launcher in ("npx", "npm") else "python"
        return family, package, tuple(rest)
    return None


def _mcp_package_executable_name(package):
    # A scoped npm package's leading @ is not its version delimiter.
    return package.rsplit("/", 1)[-1].split("@", 1)[0]


def configured_mcp_argv_matches(configured_argv, observed_argv):
    """Match the configured command or a declared equivalent launcher form.

    Node entrypoint matching uses the exact package executable basename and argument
    tail; package version is unavailable in an installed entrypoint's argv.
    """
    if not configured_argv or not observed_argv:
        return False
    if (os.path.realpath(configured_argv[0]) == os.path.realpath(observed_argv[0])
            and tuple(configured_argv[1:]) == tuple(observed_argv[1:])):
        return True
    if (tuple(configured_argv[1:]) == tuple(observed_argv[1:])
            and _mcp_python_interpreters_equivalent(configured_argv[0], observed_argv[0])):
        return True
    configured = _mcp_launcher_package_parts(configured_argv)
    observed = _mcp_launcher_package_parts(observed_argv)
    if configured and observed:
        return configured == observed
    if configured and configured[0] == "javascript" and os.path.basename(observed_argv[0]) == MCP_NODE_EXECUTABLE:
        return (len(observed_argv) > 1
                and os.path.basename(observed_argv[1]) == _mcp_package_executable_name(configured[1])
                and tuple(observed_argv[2:]) == configured[2])
    return False
