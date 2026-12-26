"""Make a Python child observable when its environment or options hide the recorder.

Only the start-up of the child changes. A child whose ``PYTHONPATH`` was replaced gets
the recorder's directory back and removes it again before its own code runs. A child
started with options that ignore ``PYTHONPATH`` runs its own program through
``dependency_isolated_child_bootstrap.py`` with the same options. A launch that fits
neither form is left alone and stays unobserved.
"""
import json
import os
import shutil

# Holds ``[original PYTHONPATH or null, earlier value of this variable or null]`` as JSON.
# A recorded test may itself record a child, and then each recorder adds its own layer.
DEPENDENCY_ORIGINAL_PYTHONPATH_ENV = 'SPENDGUARD_TEST_DEPENDENCY_ORIGINAL_PYTHONPATH'
DEPENDENCY_CHILD_BOOTSTRAP = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                          'dependency_isolated_child_bootstrap.py')
DEPENDENCY_SCRIPT_SUFFIX = '.py'
DEPENDENCY_PROGRAM_OPTIONS = ('-c', '-m')
DEPENDENCY_OPTIONS_WITH_SEPARATE_VALUE = ('-W', '-X', '--check-hash-based-pycs')
DEPENDENCY_INTERPRETER_SCRIPT_MARK = b'#!'


def dependency_is_interpreter_image(candidates):
    """Report whether the first runnable candidate is a program image, not a script."""
    for candidate in candidates:
        resolved = shutil.which(os.fsdecode(candidate))
        if resolved is not None:
            with open(resolved, 'rb') as stream:
                return stream.read(len(DEPENDENCY_INTERPRETER_SCRIPT_MARK)) != DEPENDENCY_INTERPRETER_SCRIPT_MARK
    return False


def dependency_program_position(arguments):
    """Return the index of ``-c``, ``-m`` or a script in a command line, else None."""
    index = 1
    while index < len(arguments):
        argument = arguments[index]
        if argument in DEPENDENCY_PROGRAM_OPTIONS:
            return index if index + 1 < len(arguments) else None
        if not argument.startswith('-'):
            return index if argument.endswith(DEPENDENCY_SCRIPT_SUFFIX) else None
        index += 2 if argument in DEPENDENCY_OPTIONS_WITH_SEPARATE_VALUE else 1
    return None


def dependency_recorder_loads_first(environment, shim_directory):
    """Report whether the child finds the recorder before any other start-up module."""
    entries = (os.environb if environment is None
               else dict(entry.split(b'=', 1) for entry in environment))
    first = os.fsdecode(entries.get(b'PYTHONPATH', b'')).split(os.pathsep)[0]
    return bool(first) and os.path.realpath(first) == os.path.realpath(shim_directory)


def dependency_environment_with_recorder(environment, shim_directory):
    """Return an environment whose PYTHONPATH starts with the recorder's directory."""
    entries = (dict(os.environb) if environment is None
               else dict(entry.split(b'=', 1) for entry in environment))
    original = entries.get(b'PYTHONPATH')
    marker = DEPENDENCY_ORIGINAL_PYTHONPATH_ENV.encode()
    replaced = [None if value is None else os.fsdecode(value) for value in (original, entries.get(marker))]
    entries[marker] = json.dumps(replaced).encode()
    entries[b'PYTHONPATH'] = os.pathsep.encode().join(filter(None, (os.fsencode(shim_directory), original)))
    return [key + b'=' + value for key, value in entries.items()]


def observable_dependency_launch(arguments, flags, shim_directory):
    """Return ``fork_exec`` arguments under which the child records itself."""
    command, candidates, environment = arguments[0], arguments[1], arguments[5]
    if not isinstance(flags, dict) or not dependency_is_interpreter_image(candidates):
        return arguments
    changed = list(arguments)
    if flags['no_site'] or flags['ignore_environment']:
        # os.fsdecode is only defined for these types; anything else keeps its own error.
        if any(type(item) not in (str, bytes) for item in command):
            return arguments
        words = [os.fsdecode(item) for item in command]
        position = dependency_program_position(words)
        # A recorder that started twice in one process adjusts the launch only once.
        if position is None or words[position:position + 2] == [DEPENDENCY_CHILD_BOOTSTRAP, os.fspath(shim_directory)]:
            return arguments
        changed[0] = [*words[:position], DEPENDENCY_CHILD_BOOTSTRAP, os.fspath(shim_directory),
                      str(position), *words[1:]]
    elif not dependency_recorder_loads_first(environment, shim_directory):
        changed[5] = dependency_environment_with_recorder(environment, shim_directory)
    else:
        return arguments
    return tuple(changed)


def restore_original_python_path(shim_directory):
    """Undo ``dependency_environment_with_recorder`` inside the started child."""
    import sys

    marker = os.environ.pop(DEPENDENCY_ORIGINAL_PYTHONPATH_ENV, None)
    if marker is None:
        return
    for name, value in zip(('PYTHONPATH', DEPENDENCY_ORIGINAL_PYTHONPATH_ENV), json.loads(marker), strict=True):
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    shim = os.path.realpath(shim_directory)
    sys.path[:] = [entry for entry in sys.path if os.path.realpath(entry or os.curdir) != shim]
