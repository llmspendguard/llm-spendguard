"""Time limits for tests of the deadletter replay, so a stalled machine cannot change a test's result.

A test about WHAT the replay does must not also depend on how fast the machine is. A wait here ends as soon
as its event happens; the limit only stops a test whose event never comes.
"""
from unittest.mock import patch

from spendguard.store.configuration import config
from spendguard.store.money_ledger import ledger_deadletter

EVENT_THAT_MUST_COME_WAIT_S = 120.0
UNHURRIED_LEDGER_WRITE_S = 600.0
UNHURRIED_STEP_WORK_S = 3600.0


def use_unhurried_ledger_writes():
    """Do not let the limit for one ledger write end a replay on a stalled machine."""
    config.LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S = UNHURRIED_LEDGER_WRITE_S


def use_unhurried_deadletter_steps():
    """Let one step finish its rows, up to the row limit; for tests that count the steps or batches."""
    config.LEDGER_DEADLETTER_STEP_WORK_S = UNHURRIED_STEP_WORK_S


def one_row_deadletter_steps():
    """End every step after the first row it moved forward, as on a machine that stalls after each row."""
    return patch.object(ledger_deadletter, "spend_deadletter_step_is_over",
                        side_effect=lambda progressed_rows, *_limits: bool(progressed_rows))
