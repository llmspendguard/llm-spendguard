"""Dependency-free identity contracts for bounded ledger reads."""

from dataclasses import dataclass, field
from contextvars import ContextVar

import functools
import math
import shlex
import sqlite3


LEDGER_EVENTS_TABLE = "spend_events"
LEDGER_CALLS_TABLE = "calls"
LEDGER_INSIGHTS_TABLE = "insights"
LEDGER_READ_DECIMAL_ARITY = 1
LEDGER_READ_SQLITE_PRIMARY_CODE_MASK = 0xFF
SPEND_EVENT_READ_COLUMNS = tuple("""id dedup_key source content_hash schema_version ts_utc occurred_at recorded_at tz local_datetime day period eligibility_window window_start window_end currency batch_usd realtime_usd est_chat_usd remote_compute_usd subscription_usd external_usd cost_type billed is_meta cost_basis amount_confidence rate_in rate_out cache_read_rate cache_write_rate fx_rate base_usd provider model model_kind finish in_tok out_tok cache_read_tok cache_write_tok reasoning_tok num_calls num_items latency org team projects project_primary member_ref key_fp account_id customer_id cost_center engagement billable invoice_id conv_id seg_id call_id cwd batch_id from_message_ids prior_message_ids post_message_ids script repo host prompt_hash prompt_snip output_snip evidence_uri intent actor chain attr_what attr_why attr_how attr_reason attr_confidence attr_source attr_model attr_ts attr_version recorded_by ingest_version status revision locked locked_at lock_reason reverses_id adjusts_id superseded_by reconciled reconciled_vs reconciled_at reconciliation_id gap_flag period_closed recon_marker quality quality_src quality_conf cache_hit savings_cv tags""".split())

LEDGER_CONSUMER_READ_BUDGET_OVERRIDE = ContextVar("ledger_consumer_read_budget_override", default=None)
LEDGER_SCHEMA_STARTUP_SCOPE = ContextVar("ledger_schema_startup_scope", default=False)

def ledger_sqlite_error_is_transient(error):
    """Identify SQLite lock contention and interrupted operations by primary result code."""
    code = getattr(error, "sqlite_errorcode", None)
    return code is not None and (code & LEDGER_READ_SQLITE_PRIMARY_CODE_MASK) in (
        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_INTERRUPT)


_ledger_read_row_cap_default_resolver = None
_ledger_read_time_budget_default_resolver = None
_unfinished_call_bounds_resolver = None


def set_unfinished_call_bounds_resolver(bounds_resolver):
    """Wire the call corpus's one conservative bound without importing that domain."""
    global _unfinished_call_bounds_resolver
    _unfinished_call_bounds_resolver = bounds_resolver


def set_ledger_read_request_default_resolvers(row_cap_resolver, time_budget_resolver):
    """Wire live configuration defaults without importing the configuration domain."""
    global _ledger_read_row_cap_default_resolver, _ledger_read_time_budget_default_resolver
    _ledger_read_row_cap_default_resolver = row_cap_resolver
    _ledger_read_time_budget_default_resolver = time_budget_resolver


def _default_ledger_read_row_cap():
    if _ledger_read_row_cap_default_resolver is None:
        raise RuntimeError("import spendguard before constructing a ledger read request")
    return _ledger_read_row_cap_default_resolver()


def _default_ledger_read_time_budget():
    override = LEDGER_CONSUMER_READ_BUDGET_OVERRIDE.get()
    if override is not None:
        return override
    if _ledger_read_time_budget_default_resolver is None:
        raise RuntimeError("import spendguard before constructing a ledger read request")
    return _ledger_read_time_budget_default_resolver()


class LedgerReadError(RuntimeError):
    """A ledger consumer could not obtain a complete answer."""


SETTLE_CALL_COMMAND = "settle-call"
SETTLEABLE_CALL_KIND = "realtime"
UNFINISHED_CALL_DISPLAY_ROWS = 3


def describe_unfinished_call(call):
    """Name one unfinished call and the exact command that closes it."""
    identity = (f"unfinished call {call['id']} at {call['ts']}, provider {call['provider']}, "
                f"model {call['model']}, intent {call['intent'] or '(none)'}")
    if call["kind"] != SETTLEABLE_CALL_KIND:
        return f"{identity}: a {call['kind']} row, completed when its results are collected"
    return (f"{identity}: close it with `spendguard {SETTLE_CALL_COMMAND} --call-id {shlex.quote(str(call['id']))} "
            f"--provider {shlex.quote(str(call['provider']))} --model {shlex.quote(str(call['model']))} "
            "--reason '<why>'` (uses the most the call can have cost; add --input-tokens and --output-tokens when the "
            "provider's usage record is known). This is a dry run until --apply is added")


class UnfinishedCallExposure:
    """The unfinished calls inside one read, each counted at the most it can have cost.

    An unfinished call has no measured cost. It is an estimate beside a measured total, never part of one, and it
    never stops the read. The bounds are computed only when they are asked for, so a read that no caller asks
    about pays for the rows alone.
    """

    def __init__(self, calls=(), booked_floor_usd=0.0):
        self.rows = tuple(dict(call) for call in calls)
        self.booked_floor_usd = float(booked_floor_usd)

    @property
    def count(self):
        return len(self.rows)

    @functools.cached_property
    def calls(self):
        """Every unfinished call, marked, with its bound in the estimate field."""
        if _unfinished_call_bounds_resolver is None:
            raise RuntimeError("import spendguard before estimating unfinished calls")
        return tuple({**row, "unfinished": True, "estimated_usd": bound["estimated_usd"],
                      "estimate_source": bound["estimate_source"]}
                     for row, bound in zip(self.rows, _unfinished_call_bounds_resolver(self.rows)))

    @property
    def estimated_usd(self):
        """What the unfinished calls can add to the measured total, whose booked input floors are not repeated."""
        return max(0.0, math.fsum(call["estimated_usd"] for call in self.calls) - self.booked_floor_usd)

    def matching(self, selects):
        """The same exposure narrowed to the calls `selects` accepts."""
        return UnfinishedCallExposure(row for row in self.rows if selects(row))

    def report_fields(self):
        """The two fields every surface shows beside a measured total."""
        return {"unfinished_count": self.count, "unfinished_estimated_usd": self.estimated_usd}

    def refusal_detail(self):
        """Name the calls that contribute most to a refused budget, with the command that closes each."""
        if not self.count:
            return ""
        largest = sorted(self.calls, key=lambda call: -call["estimated_usd"])[:UNFINISHED_CALL_DISPLAY_ROWS]
        lines = [f"${self.estimated_usd:.6f} of this is an estimate for {self.count} unfinished call(s), "
                 "each counted at the most it can have cost"]
        lines.extend(f"{describe_unfinished_call(call)}; counted at ${call['estimated_usd']:.6f} "
                     f"({call['estimate_source']})" for call in largest)
        if self.count > len(largest):
            lines.append(f"and {self.count - len(largest)} more unfinished")
        return "\n  " + "\n  ".join(lines)


class MeasuredSpendTotal(float):
    """A measured total that also carries the unfinished calls it does not contain."""


class MeasuredLedgerRows(tuple):
    """Measured rows that also carry the unfinished calls of the ledger they were read from."""


def attach_unfinished_exposure(result, exposure):
    """Carry the exposure beside a result without changing its value."""
    if type(result) in (int, float):
        result = MeasuredSpendTotal(result)
    elif type(result) is tuple:
        result = MeasuredLedgerRows(result)
    object.__setattr__(result, "unfinished_exposure", exposure)
    return result


def unfinished_exposure_of(result):
    """The exposure carried by a result, or an empty one."""
    return getattr(result, "unfinished_exposure", None) or UnfinishedCallExposure()


class LedgerSettlementIncomplete(LedgerReadError):
    """No longer raised: an unfinished call is counted as an estimate (UnfinishedCallExposure).

    Kept so that code which imports or catches this name keeps working.
    """

    def __init__(self, incomplete_count, input_cost_floor, unfinished_calls=()):
        self.incomplete_count = incomplete_count
        self.input_cost_floor = input_cost_floor
        self.unfinished_calls = tuple(unfinished_calls)
        self.receipt_summary = (
            f"Calls ledger has {incomplete_count} incomplete settlements; "
            f"known input-cost floor {input_cost_floor!r}; total spend and output tokens are unknown")
        lines = [self.receipt_summary]
        lines.extend(describe_unfinished_call(call) for call in self.unfinished_calls)
        unnamed = incomplete_count - len(self.unfinished_calls)
        if self.unfinished_calls and unnamed > 0:
            lines.append(f"and {unnamed} more unfinished")
        super().__init__("\n  ".join(lines))


class LedgerReadTooLarge(LedgerReadError):
    """The complete matching result exceeds its explicitly named bound."""

    def __init__(self, cap, total_at_least):
        self.cap = cap
        self.total_at_least = total_at_least
        super().__init__(f"Ledger read exceeds row cap {cap}: total at least {total_at_least}; narrow filters or count")


class LedgerReadTimeout(LedgerReadError):
    """SQLite exhausted the consumer's wall-clock budget."""

    def __init__(self, budget):
        self.budget = budget
        super().__init__(f"Ledger read exceeded wall-clock budget {budget} seconds")


class LedgerQueryDeadline(LedgerReadTimeout):
    """A request-path spend aggregate could not finish within its caller deadline."""


class LedgerWriteOutcomeUnknown(LedgerReadTimeout):
    """The in-flight write may have committed, but its outcome is unknown."""

    def __init__(self, budget):
        self.budget = budget
        LedgerReadError.__init__(self, f"Ledger write outcome unknown after {budget} seconds; the write may have committed")


class LedgerStartupDeadline(LedgerQueryDeadline):
    """The ledger writer or its schema exceeded the startup budget."""

    def __init__(self, budget):
        self.budget = budget
        LedgerReadError.__init__(self, f"Ledger writer or schema startup exceeded its budget of {budget} seconds")


class LedgerRequestAbandoned(LedgerReadError):
    """The serving transport abandoned its request; no complete answer exists."""


class LedgerReadSchemaError(LedgerReadError):
    """An existing ledger lacks the requested schema; reads never migrate it."""


class LedgerReadOpenError(LedgerReadSchemaError):
    """The ledger could not be opened before any consumer query ran."""


class LedgerReadCorruptDatabaseError(LedgerReadOpenError):
    """An existing ledger is corrupt or is not a SQLite database."""


class LedgerReadTableAbsent(LedgerReadSchemaError):
    """A required table is absent in the same snapshot as the consumer read."""


@dataclass(frozen=True)
class LedgerReadRequest:
    table: str = LEDGER_EVENTS_TABLE
    columns: tuple[str, ...] = SPEND_EVENT_READ_COLUMNS
    where_sql: str = ""
    parameters: tuple = ()
    order_by: tuple[str, ...] = ()
    group_by: tuple[str, ...] = ()
    row_cap: int = field(default_factory=_default_ledger_read_row_cap)
    time_budget: float = field(default_factory=_default_ledger_read_time_budget)
    include_unfinished: bool = False
    index_name: str | None = None


@dataclass(frozen=True)
class LedgerSQLReadRequest:
    """Internal compatibility request for existing projected reporting queries."""

    sql: str
    parameters: tuple = ()
    row_cap: int = field(default_factory=_default_ledger_read_row_cap)
    time_budget: float = field(default_factory=_default_ledger_read_time_budget)
    discard_overflow_probe: bool = False
    required_tables: tuple[str, ...] = ()
    # Row listings and call counts show an unfinished call; cost evidence leaves it out, because its cost is unknown.
    include_unfinished: bool = False
