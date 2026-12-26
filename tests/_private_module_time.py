"""Give one module under test its own `time`, leaving the module every thread shares alone.

`patch.object(module.time, "sleep", ...)` reaches through `module` to the one `time` module of
the process, so each other thread (a ledger writer polling for its lease, for example) records
into the stand-in, advances its clock or receives its exception. Replacing the `time` NAME inside
the module under test keeps the stand-in to the code the case is about:

    patch.object(module, "time", private_module_time(module, sleep=record_wait))
"""

import threading
import time
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import patch


def private_module_time(module, **replacements):
    """Copy the `time` that `module` uses now, with the named functions replaced."""
    unknown = replacements.keys() - vars(module.time).keys()
    if unknown:
        raise AttributeError(f"time has no {sorted(unknown)}")
    return SimpleNamespace(**(vars(module.time) | replacements))


def only_on_this_thread(time_function_name, replacement):
    """For code that imports `time` inside its functions, which leaves no module name to replace.

    The patch still reaches the shared module, so the calling thread alone gets the replacement
    and every other thread keeps the real function.
    """
    owner, shared_function = threading.get_ident(), getattr(time, time_function_name)

    def answer_by_thread(*arguments):
        function = replacement if threading.get_ident() == owner else shared_function
        return function(*arguments)
    return answer_by_thread


def run_on_unrelated_thread(time_function_name, *arguments):
    """Stand in for a loaded host: another thread uses the shared `time` while a case runs."""
    raised = []

    def use_shared_time():
        try:
            getattr(time, time_function_name)(*arguments)
        except BaseException as error:  # noqa: BLE001 - reported to the caller, which owns the case
            raised.append(error)

    unrelated = threading.Thread(target=use_shared_time)
    unrelated.start()
    unrelated.join()
    if raised:
        raise AssertionError(f"a stand-in reached an unrelated thread: {raised[0]!r}")


@contextmanager
def ledger_budget_clock(monotonic, *budget_setters):
    """Move the clock of every module that sets or checks one ledger budget, and no other module's.

    A ledger deadline is an absolute monotonic instant handed from the module that sets it to the
    reader, connection, cursor and writer modules, so all of them must read the same clock.
    """
    from spendguard.store.configuration import ledger_connection
    from spendguard.store.money_ledger import ledger_writer
    from spendguard.store.spend_search import ledger_read, ledger_request_cursor

    with ExitStack() as clocks:
        for module in (*budget_setters, ledger_connection, ledger_writer, ledger_read, ledger_request_cursor):
            clocks.enter_context(patch.object(module, "time", private_module_time(module, monotonic=monotonic)))
        yield
