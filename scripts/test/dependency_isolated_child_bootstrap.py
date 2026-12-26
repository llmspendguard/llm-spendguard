"""Record a Python child whose options ignore PYTHONPATH, then run its own program.

Command line: ``python OPTIONS this_file RECORD_DIRECTORY POSITION ORIGINAL...`` where
ORIGINAL is the child's own command line after the interpreter name and POSITION is
the index of its ``-c``, ``-m`` or script in the whole original command line.
"""
import sys


def record_isolated_child(directory):
    """Start the recorder as the start-up shim does; a failure is written, never raised."""
    import os
    import importlib.util
    try:
        import fcntl
        import uuid
        location = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'test_dependency_recording.py')
        name = 'spendguard_test_dependency_startup'
        spec = importlib.util.spec_from_file_location(name, location)
        recorder = importlib.util.module_from_spec(spec)
        sys.modules[name] = recorder
        spec.loader.exec_module(recorder)
        # The descriptor stays open so that the lock lasts as long as the process. The name is
        # new and the lock does not wait, so a second recorder in the process cannot block.
        liveness = f'{recorder.DEPENDENCY_WRITER_LIVENESS_PREFIX}{os.getpid()}-{uuid.uuid4().hex}'
        writer = os.open(os.path.join(directory, liveness), os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        coverage = sys.modules.get('coverage')
        tracer = None if coverage is None else coverage.Coverage.current()
        recorder.DEPENDENCY_ACTIVE_RECORD['directory'] = directory
        recorder.start_dependency_process_record(tracer, False)
    except BaseException as error:
        try:
            import json
            with open(os.path.join(directory, f'{os.getpid()}.startup-error.json'), 'w') as stream:
                json.dump({'error': str(error), 'identity': 'isolated child'}, stream)
        except BaseException:
            pass


def isolated_child_import_root(program, mode):
    """Return what the interpreter itself puts first on ``sys.path`` for a program."""
    import os
    if mode == '-c':
        return ''
    return os.getcwd() if mode == '-m' else os.path.dirname(os.path.realpath(program))


def run_isolated_child_program(position, original):
    """Run the original program as ``__main__`` the way the interpreter would."""
    import importlib.machinery
    import io
    import os
    import types
    mode = original[position]
    program = original[position + 1] if mode in ('-c', '-m') else mode
    sys.orig_argv = original
    sys.argv = [mode, *original[position + (2 if mode in ('-c', '-m') else 1):]]
    if not (sys.flags.isolated or getattr(sys.flags, 'safe_path', False)):
        sys.path[0] = isolated_child_import_root(program, mode)
    main = types.ModuleType('__main__')
    main.__dict__.update(__builtins__=sys.modules['builtins'], __annotations__={},
                         __loader__=importlib.machinery.BuiltinImporter)
    sys.modules['__main__'] = main
    if mode == '-m':
        import runpy
        runpy._run_module_as_main(program)
        return
    if mode == '-c':
        source, filename = program, '<string>'
    else:
        # The interpreter names its main script by an absolute, otherwise unchanged path.
        program = os.path.join(os.getcwd(), program)
        with io.open_code(program) as stream:
            source = stream.read()
        filename = program
        main.__dict__.update(__file__=program, __cached__=None,
                             __loader__=importlib.machinery.SourceFileLoader('__main__', program))
    exec(compile(source, filename, 'exec', dont_inherit=True), main.__dict__)


def isolated_child_entry():
    directory, position, original = sys.argv[1], int(sys.argv[2]), [sys.orig_argv[0], *sys.argv[3:]]
    record_isolated_child(directory)
    try:
        run_isolated_child_program(position, original)
    except (SystemExit, KeyboardInterrupt):
        raise
    except BaseException as error:
        # Report the failure without this file's own frames, as the interpreter would.
        trace = error.__traceback__
        while trace is not None and trace.tb_frame.f_code.co_filename == __file__:
            trace = trace.tb_next
        sys.excepthook(type(error), error.with_traceback(trace), trace)
        raise SystemExit(1) from None


if __name__ == '__main__':
    isolated_child_entry()
