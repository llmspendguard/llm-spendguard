"""Resolve versioned service targets from explicit launchd executable references."""
import json
import os
import plistlib
import shutil
import subprocess
import shlex
from pathlib import Path
from string import Template
from xml.parsers.expat import ExpatError

from . import host_scheduler_boundary as host_scheduler

DISTRIBUTION_LAUNCHD_PRINT_TIMEOUT_SECONDS = 5
DISTRIBUTION_LAUNCHD_SERVICE_NOT_FOUND = 113


def distribution_service_version_family(venv):
    """Parse a hyphen-delimited numeric version suffix as a path convention."""
    family, delimiter, version = Path(venv).name.rpartition("-")
    if not delimiter or not family or not all(part.isdecimal() for part in version.split(".")):
        return None
    return Path(venv).parent, family


def distribution_service_reference_paths(path):
    """Yield both the declared path and its symlink-resolved location."""
    for component in (path, *path.parents):
        yield component
        resolved = component.resolve(strict=False)
        if resolved != component:
            yield resolved


def distribution_service_wrapper_command(executable, environment, shell_script=False):
    """Resolve a simple shell exec wrapper; reject shell constructs we cannot prove."""
    try:
        with executable.open("rb") as stream:
            prefix = stream.read(2)
            if prefix == b"#!":
                interpreter = stream.readline().decode().strip().split()
                if not interpreter:
                    raise ValueError("missing service wrapper interpreter")
                if Path(interpreter[0]).name == "env" and len(interpreter) == 2:
                    interpreter = interpreter[1:]
                if Path(interpreter[0]).name not in {"sh", "bash", "zsh"}:
                    raise ValueError("unsupported service wrapper interpreter")
                lines = stream.read().decode().splitlines()
            elif shell_script:
                lines = (prefix + stream.read()).decode().splitlines()
            else:
                return None
    except (OSError, UnicodeError):
        raise ValueError("unreadable service wrapper") from None
    commands = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    if len(commands) != 1:
        raise ValueError("unsupported service wrapper")
    tokens = shlex.split(commands[0], posix=False)
    if len(tokens) < 2 or tokens[0] != "exec":
        raise ValueError("unsupported service wrapper")
    for argument in tokens[2:]:
        if argument == '"$@"':
            continue
        if any(character in argument for character in "'\\`$();&|<>*?[]{}~"):
            raise ValueError("unsupported service wrapper argument")
    command_token = tokens[1]
    quoted_command = command_token.startswith('"') and command_token.endswith('"')
    if quoted_command:
        command_token = command_token[1:-1]
    if any(character in command_token for character in "'\\`();&|<>*?[]{}~"):
        raise ValueError("unsupported service wrapper command")
    try:
        command = Template(command_token).substitute(environment)
    except (KeyError, ValueError):
        raise ValueError("unresolved service wrapper command") from None
    if not quoted_command and any(character.isspace() or character in "*?[" for character in command):
        raise ValueError("unresolved shell splitting or globbing")
    if not Path(command).is_absolute():
        search_path = environment.get("PATH")
        resolved = shutil.which(command, path=search_path) if search_path and "/" not in command else None
        if not resolved:
            raise ValueError("unresolved service wrapper command")
        command = resolved
    return Path(command)


def distribution_service_read_declaration(declaration):
    """Read launchd XML using the platform parser when strict XML rejects it."""
    try:
        with Path(declaration).open("rb") as stream:
            return plistlib.load(stream)
    except (ExpatError, plistlib.InvalidFileException):
        parser = shutil.which("plutil")
        if not parser:
            raise ValueError("launchd parser unavailable") from None
        result = subprocess.run([parser, "-convert", "json", "-o", "-", str(declaration)],
                                capture_output=True, check=False)
        if result.returncode:
            raise ValueError("launchd declaration unreadable") from None
        return json.loads(result.stdout)


def distribution_service_family_references(paths, family):
    """Find existing family members named by declared or resolved paths."""
    found = set()
    for path in paths:
        for candidate in distribution_service_reference_paths(path):
            for ancestor in (candidate, *candidate.parents):
                normalized = ancestor.parent.resolve() / ancestor.name
                if distribution_service_version_family(normalized) == family and (ancestor / "pyvenv.cfg").is_file():
                    found.add(normalized)
    return found


def distribution_service_loaded_state(document):
    """Read the declaration's own launchd state; retain scheduler failures as unknown."""
    label = document.get("Label")
    if not isinstance(label, str) or not label:
        return None
    try:
        result = host_scheduler.read_launchd_job_print(os.getuid(), label, DISTRIBUTION_LAUNCHD_PRINT_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired, host_scheduler.HostSchedulerExecutionRefused):
        return None
    if result.returncode == 0:
        return True
    if result.returncode == DISTRIBUTION_LAUNCHD_SERVICE_NOT_FOUND:
        return False
    return None


def classify_versioned_service_target(venv, declarations):
    """Classify sibling versions referenced through launchd paths and simple wrappers.

    Unsupported or unreadable references remain unknown rather than being guessed.
    """
    raw_target = Path(venv).absolute()
    target = raw_target.parent.resolve() / raw_target.name
    family = distribution_service_version_family(target)
    if family is None:
        return None, None
    referenced = {}
    unloaded = {}
    for declaration in declarations:
        try:
            document = distribution_service_read_declaration(declaration)
            if not isinstance(document, dict):
                return "service_reference_unknown", str(declaration)
            arguments = document.get("ProgramArguments", [])
            environment = document.get("EnvironmentVariables", {})
            if not isinstance(arguments, list) or not isinstance(environment, dict):
                return "service_reference_unknown", str(declaration)
            if any(not isinstance(key, str) or not isinstance(value, str) for key, value in environment.items()):
                return "service_reference_unknown", str(declaration)
            program = document.get("Program")
            working_directory = document.get("WorkingDirectory")
            command_values = ([program] if program else []) + arguments + ([working_directory] if working_directory else [])
            values = command_values + [value for key, value in environment.items() if key != "PATH"]
            if any(not isinstance(value, str) for value in values):
                return "service_reference_unknown", str(declaration)
            paths = [Path(value) for value in values if Path(value).is_absolute()]
            direct = distribution_service_family_references(paths, family)
            command_references = distribution_service_family_references(
                [Path(value) for value in command_values if Path(value).is_absolute()], family)
            executable = program or (arguments[0] if arguments else None)
            if not command_references:
                try:
                    if executable and not Path(executable).is_absolute():
                        search_path = environment.get("PATH")
                        executable = shutil.which(executable, path=search_path) if search_path else None
                        if not executable:
                            raise ValueError("unresolved service executable")
                    shell_script = False
                    if executable and Path(executable).name in {"sh", "bash", "zsh"}:
                        if len(arguments) < 2 or not Path(arguments[1]).is_absolute():
                            raise ValueError("unresolved shell invocation")
                        executable = arguments[1]
                        shell_script = True
                    visited = set()
                    while executable:
                        executable_path = Path(executable)
                        resolved = executable_path.resolve(strict=False)
                        if resolved in visited:
                            raise ValueError("cyclic service wrapper")
                        visited.add(resolved)
                        paths.append(executable_path)
                        if not resolved.is_file():
                            raise ValueError("service executable unavailable")
                        executable = distribution_service_wrapper_command(resolved, environment, shell_script=shell_script)
                        shell_script = False
                except (OSError, ValueError, RuntimeError):
                    search_paths = [Path(value) for value in environment.get("PATH", "").split(os.pathsep) if value]
                    for argument in arguments[1:]:
                        argument_path = Path(argument)
                        if not argument_path.is_absolute() or not argument_path.is_file():
                            continue
                        try:
                            wrapped = distribution_service_wrapper_command(argument_path, environment, shell_script=True)
                            if wrapped is not None:
                                search_paths.append(wrapped)
                        except (OSError, ValueError):
                            pass
                    if direct or distribution_service_family_references(paths + search_paths, family):
                        raise
                    continue
                direct = distribution_service_family_references(paths, family)
            if direct:
                state = distribution_service_loaded_state(document)
                if state is None:
                    return "service_reference_unknown", str(declaration)
                destination = referenced if state else unloaded
                for member in direct:
                    destination.setdefault(member, str(declaration))
        except (OSError, ValueError, TypeError, RuntimeError, ExpatError, plistlib.InvalidFileException):
            return "service_reference_unknown", str(declaration)
    if target in unloaded and target not in referenced:
        return "not_loaded_service_venv", unloaded[target]
    if len(referenced) > 1:
        return "service_reference_unknown", ", ".join(sorted(referenced.values()))
    if not referenced:
        return None, None
    active, source = next(iter(referenced.items()))
    return ("active_service_venv" if active == target else "superseded_service_venv"), source
