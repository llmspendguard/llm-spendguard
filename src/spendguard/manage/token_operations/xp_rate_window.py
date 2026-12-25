"""CROSS-PROCESS sliding-window RATE reservation — the twin of dispatch._acquire_xp (which bounds cross-process
CONCURRENCY via flock slots) for the axis concurrency cannot bound: REQUESTS/SECOND and TOKENS/MINUTE.

WHY (the 429-storm root cause + the Prompt 9 panel's #1): the in-process `_Bucket` paces rpm/tpm PER PROCESS and its
token bucket STARTS FULL, so (a) a burst up to rpm is admitted unpaced within one process, and (b) K processes each
pace to 100% of the vendor cap ⇒ aggregate K× over the wall. A concurrency cap (flock) does NOT fix this: at low
latency a few concurrent slots still yield unbounded requests/sec. This module reserves every metered admission from a
SHARED sqlite sliding window with NO burst allowance beyond an explicit per-second sub-cap, so aggregate egress across
ALL processes stays under the vendor's real limits.

MULTI-WINDOW (panel I17): a reservation must satisfy EVERY (window_s, max_count, max_tokens) limit simultaneously — a
1s sub-cap bounds the instantaneous stampede (the thing that 429'd 931× in the replay) AND a 60s cap bounds sustained
rpm/tpm. The shared store is the ledger db (same cross-process BEGIN IMMEDIATE lane_queue.lease relies on).

REFUSE ON INFRA AND RATE: an unavailable shared store cannot prove admission and raises RateWindowStoreFailure with the
infrastructure reason. Transient SQLite errors retry within the deadline; exhausted capacity also refuses at the deadline.
"""
import math
import os
import sqlite3
import time
import uuid

from ... import config

_XP_RATE_KEY = "xp_rate"
_MIN_WAIT_S = 0.02        # floor on a recomputed wait so an over-limit boundary (wait≈0) can never busy-loop


class RateDeadline(Exception):
    """The shared rate window could not admit this call because its deadline was exhausted."""


class RateWindowStoreFailure(Exception):
    """The shared rate store failed for a reason that is not a deadline; the caller must refuse."""


def _xp_rate_off():
    """Disabled by the global cross-process switch OR its own switch. Default ON — this is the storm fix."""
    return (os.environ.get("SPENDGUARD_DISPATCH_XP_OFF") == "1"
            or os.environ.get("SPENDGUARD_DISPATCH_XP_RATE_OFF") == "1")


def _ensure_xp_rate_schema(c):
    """Create or migrate the shared rate-event table for identifiable reservations.

    Existing rows predate the unsent-request lifecycle and must continue to
    constrain capacity until their ordinary window expiry. New rows receive
    independent identifiers because equal keys, estimates and timestamps do
    not imply that two concurrent admissions belong to the same attempt.
    Nullable identifiers permit the migration without manufacturing an owner
    for an old row. A second writer may perform the migration concurrently,
    so an already added column is harmless while other SQLite failures remain
    visible. The unique index protects the return path from ambiguous owners.
    """
    # Old ledgers have rows without identifiers. They still count against the
    # shared window, but cannot be mistaken for a newly returnable admission.
    # The nullable column preserves those rows during migration.
    c.execute("CREATE TABLE IF NOT EXISTS xp_rate(k TEXT NOT NULL, at REAL NOT NULL, tokens INTEGER DEFAULT 0, reservation_id TEXT)")
    if "reservation_id" not in {row[1] for row in c.execute("PRAGMA table_info(xp_rate)")}:
        try:
            c.execute("ALTER TABLE xp_rate ADD COLUMN reservation_id TEXT")
        except sqlite3.OperationalError as error:
            if "duplicate column name" not in str(error).lower():
                raise
    c.execute("CREATE INDEX IF NOT EXISTS xp_rate_k_at ON xp_rate(k, at)")
    # A unique identifier lets the owner return one row without a broad
    # token or timestamp match that might remove another worker's admission.
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS xp_rate_reservation_id ON xp_rate(reservation_id)")


def limits_for(rpm=0, tpm=0, per_second_burst=1.0):
    """Build the multi-window limit set from a vendor's rpm/tpm. Returns [(window_s, max_count, max_tokens), ...]:
      - (60s, rpm, None)        — sustained requests/minute (the vendor's PUBLISHED, hard limit)
      - (1s, ceil(rpm/60 * burst), None) — the per-second sub-cap that bounds the instantaneous stampede
      - (60s, None, tpm)        — sustained tokens/minute
    `per_second_burst` (>=1) is how much bunching to allow above the strict per-second AVERAGE. Default 1.0 = strict
    average (ceil(rpm/60)/s): this SMOOTHS a burst completely while still admitting the full rpm over the minute — the
    safest default, because only the per-MINUTE rpm is published, so assuming the per-second wall is rpm/60 can never
    overshoot it. Raise it only for a vendor known to tolerate short bursts. Empty when neither rpm nor tpm is known."""
    lims = []
    if rpm and rpm > 0:
        lims.append((60.0, int(rpm), None))
        lims.append((1.0, max(1, int(math.ceil(rpm / 60.0 * max(1.0, per_second_burst)))), None))
    if tpm and tpm > 0:
        lims.append((60.0, None, int(tpm)))
    return lims


def _try_reserve(c, key, limits, est, now):
    """ONE atomic attempt inside a BEGIN IMMEDIATE txn (the caller holds the cross-process write lock). Prunes expired
    rows, checks EVERY window, and either RECORDS the admission (returns (True, 0.0)) or returns (False, wait_s) with
    the time until the binding window frees. Pure given `now` — the unit test drives it with a fake clock for
    deterministic window math."""
    est = max(0, int(math.ceil(est or 0)))                       # D: round UP (never truncate a fractional est to 0)
    max_w = max((w for (w, _, _) in limits), default=60.0)
    c.execute("DELETE FROM xp_rate WHERE at < ?", (now - max_w,))  # G: GLOBAL prune of expired rows (any key) — no leak
    any_over = False
    worst_wait = 0.0
    for (w, maxc, maxt) in limits:
        rows = c.execute("SELECT at, tokens FROM xp_rate WHERE k=? AND at >= ?", (key, now - w)).fetchall()
        over = False
        if maxc is not None and len(rows) + 1 > maxc:
            over = True
        if maxt is not None:
            existing = sum((r[1] or 0) for r in rows)            # F: NULL-safe token sum
            if existing + est > maxt:
                # A: a request that cannot fit even an EMPTY window (est >= maxt) runs ALONE — admit ONLY when the
                # window is empty of tokens (unavoidable, cannot split), and it is STILL recorded so the NEXT request
                # paces behind it. Otherwise it is over and waits. This closes the old bypass where every oversized
                # request was admitted unconditionally, defeating tpm for exactly the biggest callers.
                if not (est >= maxt and existing == 0):
                    over = True
        if over:
            any_over = True
            oldest = min((r[0] for r in rows), default=now)
            worst_wait = max(worst_wait, (oldest + w) - now)
    if any_over:                                                 # H: OVER always WAITS — never fall through to INSERT
        return (False, max(worst_wait, _MIN_WAIT_S))
    # Generate identity only when all limits have admitted this attempt.
    c.execute("INSERT INTO xp_rate(k, at, tokens, reservation_id) VALUES(?,?,?,?)",
              (key, now, est, uuid.uuid4().hex))
    return (True, 0.0)


def _commit_rate_window_reservation(key, limits, est_tokens, clock, reservation=None):
    """Execute only the local atomic attempt on the ledger writer.

    The optional handle receives the identity of the row inserted by this
    connection while the write transaction remains open. The caller may later
    return that exact row if execution stopped before the provider callable;
    it must retain the row once the callable is entered. The identifier is
    kept separate from the public result so existing reserve callers keep
    their seconds-waited contract.
    """
    with config.ledger_op(_XP_RATE_KEY, _ensure_xp_rate_schema) as connection:
        from ...ledger_writer import require_ledger_writer_request_live
        require_ledger_writer_request_live()
        connection.execute("BEGIN IMMEDIATE")
        result = _try_reserve(connection, key, limits, est_tokens, clock())
        # Capture the identifier inside the writer transaction, before any
        # other connection can change the table or this connection can commit.
        if result[0] and reservation is not None:
            reservation.identifier = connection.execute(
                "SELECT reservation_id FROM xp_rate WHERE rowid=last_insert_rowid()").fetchone()[0]
        require_ledger_writer_request_live()
        connection.commit()
        return result


def raise_rate_window_ledger_failure(key, error):
    """Preserve the distinction between expired requests and other ledger failures.

    A writer that exhausts its startup budget is an unavailable store: the reservation
    still had time left, so calling it an exhausted reservation hides the real cause.
    """
    from spendguard.store.spend_search.ledger_read_contracts import LedgerReadTimeout, LedgerStartupDeadline
    if isinstance(error, LedgerReadTimeout) and not isinstance(error, LedgerStartupDeadline):
        raise RateDeadline(f"'{key}' shared rate reservation deadline exhausted") from error
    raise RateWindowStoreFailure(f"xp_rate_window.reserve: '{key}' shared rate store failed "
                                 f"({type(error).__name__}: {error})") from error


def reserve(key, limits, est_tokens=0, deadline_s=30.0, clock=time.time, sleep=time.sleep, *,
            elapsed_clock=time.monotonic, reservation=None):
    """Reserve one admission for `key` under the multi-window `limits`, waiting (bounded by deadline_s) until the
    shared window has room. Returns seconds waited. Raises RateDeadline if the aggregate rate stays saturated past the
    deadline. A shared-store infrastructure failure raises RateWindowStoreFailure with the complete reason.
    `clock` supplies wall time for the shared rows; `elapsed_clock` measures elapsed time. Both clocks and `sleep` are
    injectable for tests.

    A caller that owns a metered attempt may provide a reservation handle.
    Its identifier is populated only after the shared writer commits an
    admitted row. The handle does not itself release capacity: the caller
    must prove that execution stopped before entering the SDK request
    callable. Once that boundary has been crossed, the row stays charged
    even if the provider raises or the response cannot be observed.
    Retried requests use fresh admissions so the shared windows still count
    each request that might have reached the provider.
    """
    if _xp_rate_off() or not limits:
        return 0.0
    from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline, LedgerReadError, ledger_sqlite_error_is_transient
    from spendguard.store.spend_search.ledger_read_accessors import resolve_effective_ledger_admission_deadline as effective_ledger_admission_deadline
    local_expiry = time.monotonic() + float(deadline_s)
    try:
        reservation_expiry = effective_ledger_admission_deadline(local_expiry)
    except LedgerReadError as error:
        raise_rate_window_ledger_failure(key, error)
    t0 = elapsed_clock()
    store_was_busy = False

    def raise_rate_reservation_failure(error):
        if (store_was_busy and isinstance(error, LedgerQueryDeadline)
                and reservation_expiry == local_expiry and time.monotonic() >= local_expiry):
            raise RateDeadline("'%s' shared rate window saturated — deadline %.0fs exhausted"
                               % (key, float(deadline_s))) from error
        raise_rate_window_ledger_failure(key, error)

    def remaining_rate_window_budget():
        try:
            effective_ledger_admission_deadline(reservation_expiry)
        except LedgerReadError as error:
            raise_rate_reservation_failure(error)
        return min(float(deadline_s) - (elapsed_clock() - t0), reservation_expiry - time.monotonic())

    while True:
        remaining = remaining_rate_window_budget()
        if remaining <= 0:
            raise RateDeadline("'%s' shared rate window saturated — deadline %.0fs exhausted" % (key, float(deadline_s)))
        try:
            from ...ledger_writer import run_ledger_write
            from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_request_scope as ledger_request_scope
            with ledger_request_scope(deadline_s=remaining):
                ok, wait = run_ledger_write(
                    lambda: _commit_rate_window_reservation(key, limits, est_tokens, clock, reservation)
                    if reservation is not None else _commit_rate_window_reservation(key, limits, est_tokens, clock),
                    deadline_at=reservation_expiry)
        except LedgerReadError as error:
            raise_rate_reservation_failure(error)
        except sqlite3.Error as error:
            if isinstance(error, sqlite3.OperationalError) and ledger_sqlite_error_is_transient(error):
                store_was_busy = True
                sleep(min(_MIN_WAIT_S, max(0.0, remaining_rate_window_budget())))
                continue
            raise RateWindowStoreFailure(f"xp_rate_window.reserve: '{key}' shared rate store failed "
                                         f"({type(error).__name__}: {error})") from error
        if ok:
            return elapsed_clock() - t0
        sleep(min(wait + 0.001, max(0.0, remaining_rate_window_budget())))
