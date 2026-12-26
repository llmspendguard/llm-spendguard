"""Dependency evidence written as it happens, and the account of started children.

A process that is killed, that calls ``os._exit`` or that replaces its image never
writes an exit record. Everything it loaded, read, listed or launched before that
moment is already in its journal, and nothing can happen after it.
"""
import json
import os

DEPENDENCY_JOURNAL_SUFFIX = '.journal.jsonl'
DEPENDENCY_JOURNAL_MODES = os.O_WRONLY | os.O_APPEND | getattr(os, 'O_CLOEXEC', 0)
DEPENDENCY_JOURNAL_PATH_KINDS = ('executed', 'opened', 'listed', 'gaps')
DEPENDENCY_IMAGE_REPLACEMENT_KIND = 'os.exec'
DEPENDENCY_FORK_KINDS = frozenset({'os.fork', 'os.forkpty'})
DEPENDENCY_CHILD_PID_KEY = 'child_pid'
# These interpreter options print and exit before any program or start-up module runs.
DEPENDENCY_PROGRAMLESS_OPTIONS = frozenset({'-V', '-VV', '--version', '-h', '--help'})


class DependencyProcessJournal:
    """Append complete evidence lines using the descriptor opened at process start.

    A failed append removes the journal: a missing journal means evidence is incomplete.
    """

    def __init__(self, path, *, open_file=os.open, write=os.write, close=os.close, unlink=os.unlink):
        self.path = os.fspath(path)
        self._write, self._close, self._unlink = write, close, unlink
        self._descriptor = None
        try:
            self._descriptor = open_file(self.path, DEPENDENCY_JOURNAL_MODES | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError:
            return
        self._append({'journal': os.getpid()})

    def _append(self, entry):
        if self._descriptor is None:
            return
        line = json.dumps(entry).encode() + b'\n'
        try:
            complete = self._write(self._descriptor, line) == len(line)
        except OSError:
            complete = False
        if not complete:
            self.close()
            try:
                self._unlink(self.path)
            except OSError:
                pass

    def close(self):
        if self._descriptor is not None:
            descriptor, self._descriptor = self._descriptor, None
            try:
                self._close(descriptor)
            except OSError:
                pass

    def note(self, kind, value):
        self._append({kind: value})


def read_dependency_journal(path, pid):
    """Return one journal's evidence; raise ValueError when any line is not usable."""
    evidence = {kind: set() for kind in DEPENDENCY_JOURNAL_PATH_KINDS}
    evidence.update(launches=[], non_python_launches=[])
    with open(path) as stream:
        entries = [json.loads(line) for line in stream]
    if not entries or entries[0] != {'journal': pid}:
        raise ValueError('journal has no valid first line')
    for entry in entries[1:]:
        (kind, value), = entry.items()
        if kind in DEPENDENCY_JOURNAL_PATH_KINDS and isinstance(value, str):
            evidence[kind].add(value)
        elif kind in ('launches', 'non_python_launches') and isinstance(value, dict):
            evidence[kind].append(value)
        elif kind == DEPENDENCY_CHILD_PID_KEY and type(value) is int:
            evidence['launches'][-1][DEPENDENCY_CHILD_PID_KEY] = value
        else:
            raise ValueError(f'journal has an unknown entry: {kind}')
    return evidence


def dependency_process_may_still_run(directory, prefix, pid):
    """Report whether a process without an exit record could still add evidence."""
    import fcntl

    for writer in directory.glob(f'{prefix}{pid}-*'):
        with writer.open('rb') as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def dependency_launch_runs_no_program(launch):
    """Report whether the recorded command line only prints and exits."""
    arguments = launch.get('argv') if isinstance(launch, dict) else None
    return isinstance(arguments, list) and len(arguments) > 1 and arguments[1] in DEPENDENCY_PROGRAMLESS_OPTIONS


def unstarted_dependency_launches(starts, launches_by_pid):
    """Return ``{pid: launches}`` for processes with a Python launch that left no START.

    A launch whose process id is known needs a START made by that very process. Other
    launches are counted against the children no known launch explains. ``forked``
    marks a START written by a fork before it runs anything else; it says nothing
    about the program that the fork may start afterwards.
    """
    started, forked, children = {}, set(), {}
    for start in starts.values():
        if start.get('forked'):
            forked.add(start['pid'])
        else:
            started[start['pid']] = started.get(start['pid'], 0) + 1
        children.setdefault(start['parent_pid'], set()).add(start['pid'])
    unstarted = {}
    for pid, launches in launches_by_pid.items():
        pending = [launch for launch in launches if not dependency_launch_runs_no_program(launch)]
        known = {launch[DEPENDENCY_CHILD_PID_KEY] for launch in pending
                 if isinstance(launch, dict) and DEPENDENCY_CHILD_PID_KEY in launch}
        kinds = [launch.get('kind') if isinstance(launch, dict) else None for launch in pending
                 if not isinstance(launch, dict) or DEPENDENCY_CHILD_PID_KEY not in launch]
        replacements = kinds.count(DEPENDENCY_IMAGE_REPLACEMENT_KIND)
        forks = sum(kind in DEPENDENCY_FORK_KINDS for kind in kinds)
        others = len(kinds) - replacements - forks
        unexplained = children.get(pid, set()) - known
        # An image that replaced this one starts again under the same process id.
        restarted = started.get(pid, 0) - (pid not in forked)
        if (not known <= started.keys() or replacements > restarted
                or forks > len(unexplained & forked) or others > len(unexplained - forked)):
            unstarted[pid] = launches
    return unstarted
