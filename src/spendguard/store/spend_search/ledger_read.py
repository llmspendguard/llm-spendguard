"""Bounded, admission-counted, read-only ledger requests shared by every skin."""
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from decimal import Decimal
from fractions import Fraction
import re
import sqlite3
import time
import weakref
import logging
import traceback
import threading
import math
import numbers
import datetime
import functools
import inspect

# Preserve the real datetime type for instance checks when tests or callers replace datetime.datetime.
_LEDGER_DATETIME_TYPE = datetime.datetime

from ... import config
from spendguard.store.call_corpus.call_corpus_accessors import (
    resolve_contained_call_upper_bounds,
    CALL_OBSERVATION_NANO_COLUMNS, set_bind_ledger_time_bound_resolver as set_corpus_time_binder_resolver,
    set_ledger_nullable_call_time_predicate_resolver as set_corpus_nullable_call_time_predicate_resolver,
    set_normalize_ledger_time_bound_resolver as set_corpus_time_normalizer_resolver,
    set_require_ledger_time_bound_resolver as set_corpus_time_requirement_resolver,
    __getattr__ as corpus_accessor_resolver_factory,
)
from .ledger_deadline_polling import LedgerDeadlinePolling
from .ledger_read_accessors import set_ledger_read_accessors
from .ledger_read_contracts import (
    LEDGER_CALLS_TABLE, LEDGER_EVENTS_TABLE, LEDGER_INSIGHTS_TABLE,
    LEDGER_READ_DECIMAL_ARITY, LEDGER_READ_SQLITE_PRIMARY_CODE_MASK, LEDGER_SCHEMA_STARTUP_SCOPE,
    SPEND_EVENT_READ_COLUMNS, LedgerQueryDeadline, LedgerReadError,
    LedgerReadOpenError, LedgerReadCorruptDatabaseError, LedgerReadRequest, LedgerReadSchemaError,
    LedgerReadTableAbsent, LedgerReadTimeout, LedgerReadTooLarge,
    LedgerRequestAbandoned, LedgerSQLReadRequest, UnfinishedCallExposure,
    LedgerSettlementIncomplete as LedgerSettlementIncomplete,
    UNFINISHED_CALL_DISPLAY_ROWS, attach_unfinished_exposure, unfinished_exposure_of,
    set_ledger_read_request_default_resolvers, set_unfinished_call_bounds_resolver, ledger_sqlite_error_is_transient,
)
from ..reference_data.money_scale import NANO_USD_PER_USD, real_usd_to_nano_usd


def _ledger_read_time_boundary_predicate(*args, **kwargs):
    from .call_time_boundary import ledger_time_boundary_predicate
    return ledger_time_boundary_predicate(*args, **kwargs)


def _ledger_read_column_time_predicate(*args, **kwargs):
    from .call_time_boundary import ledger_column_time_predicate
    return ledger_column_time_predicate(*args, **kwargs)


def _ledger_read_table_time_predicate(*args, **kwargs):
    from .call_time_boundary import ledger_table_time_predicate
    return ledger_table_time_predicate(*args, **kwargs)


def _ledger_read_optional_call_time_predicate(*args, **kwargs):
    from .call_time_boundary import ledger_optional_call_time_predicate
    return ledger_optional_call_time_predicate(*args, **kwargs)


def _ledger_read_nullable_call_time_predicate(*args, bound_text=None, **kwargs):
    from .call_time_boundary import ledger_nullable_call_time_predicate, set_call_time_bound_binder
    set_call_time_bound_binder(lambda bound: bind_ledger_time_bound(bound))
    fragment, parameters = ledger_nullable_call_time_predicate(*args, **kwargs)
    return fragment, (bound_text,) if bound_text is not None else parameters


ledger_time_boundary_predicate = _ledger_read_time_boundary_predicate
ledger_column_time_predicate = _ledger_read_column_time_predicate
ledger_table_time_predicate = _ledger_read_table_time_predicate
ledger_optional_call_time_predicate = _ledger_read_optional_call_time_predicate
ledger_nullable_call_time_predicate = _ledger_read_nullable_call_time_predicate


def _applied_call_time_bound(bound):
    """Distinguish an applied SQL NULL from an omitted optional predicate."""
    from .call_time_disclosure import CALL_TIME_NULL_BOUND
    return CALL_TIME_NULL_BOUND if bound is None else bound


class LedgerTimeBoundError(ValueError):
    """A ledger time bound does not have a supported representation."""


class LedgerTimeBoundRequired(LedgerTimeBoundError):
    """A required ledger time bound was omitted."""


_LEDGER_TIME_BOUND_TOKEN = object()
LEDGER_BOUND_MILLISECONDS_PER_SECOND = 1000
LEDGER_BOUND_MICROSECONDS_PER_SECOND = 1000000
LEDGER_BOUND_MICROSECOND_DIGITS = 6
LEDGER_BOUND_DECIMAL_BASE = 10
LEDGER_BOUND_SECONDS_PER_DAY = 86400
LEDGER_BOUND_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
LEDGER_CALL_INTENT_READ_INDEX_NAME = "idx_calls_intent"


class _LedgerNormalizedTimeBound(str):
    """A timestamp prepared for a specific SQL comparison."""

    def __new__(cls, value, operator, token=None):
        if token is not _LEDGER_TIME_BOUND_TOKEN:
            raise TypeError("ledger time bounds must be normalized")
        from .call_time_boundary import set_call_time_bound_binder
        set_call_time_bound_binder(lambda bound: bind_ledger_time_bound(bound))
        instance = super().__new__(cls, value)
        instance.operator = operator
        return instance


def bind_ledger_time_bound(bound, precision="second"):
    """Accept only a normalized absolute-time SQL parameter."""
    if bound is None:
        return None
    if not isinstance(bound, _LedgerNormalizedTimeBound):
        raise TypeError("time comparison requires a normalized ledger time bound")
    if precision not in ("second", "fractional", "utc_ms"):
        raise ValueError("unsupported ledger column precision")
    if precision == "utc_ms":
        if not bound or bound.operator == "=":
            raise ValueError("empty bound or day-label equality has no instant; omit the predicate or keep it on the label")
        if not hasattr(bound, "utc_seconds"):
            raise ValueError("calendar-day bound has no instant; keep the predicate on the label")
        milliseconds = bound.utc_seconds * LEDGER_BOUND_MILLISECONDS_PER_SECOND
        return math.ceil(milliseconds) if bound.operator in (">=", "<") else math.floor(milliseconds)
    if precision == "fractional":
        return getattr(bound, "fractional_text", str(bound))
    return str(bound)


def ledger_time_bound_constrains(bound):
    """Decide whether a normalized bound adds a time predicate."""
    if bound is None:
        return False
    if not isinstance(bound, _LedgerNormalizedTimeBound):
        raise TypeError("time comparison requires a normalized ledger time bound")
    return not (bound.operator in ("<=", "<") and bound == "")


def ledger_utc_instant(value, *, assume_naive_utc=False):
    """Parse an ISO instant or finite epoch into UTC; optionally assume naive strings are UTC."""
    if isinstance(value, str):
        parsed = datetime.datetime.fromisoformat(value)
    elif isinstance(value, _LEDGER_DATETIME_TYPE):
        parsed = value
    elif isinstance(value, numbers.Real) and not isinstance(value, bool) and math.isfinite(value):
        parsed = datetime.datetime.fromtimestamp(value, datetime.timezone.utc)
    else:
        raise ValueError("expected epoch number or ISO-8601 timestamp")
    if (parsed.tzinfo is None or parsed.utcoffset() is None) and assume_naive_utc:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp has no timezone")
    return parsed.astimezone(datetime.timezone.utc)


def ledger_bound_fractional_remainder(fragment):
    """Recover sub-microsecond digits discarded by datetime.fromisoformat."""
    for marker in (".", ","):
        if marker in fragment:
            digits = fragment.split(marker, 1)[1]
            digits = ''.join(character for character in digits if character.isdigit())
            if digits:
                fraction = Fraction(int(digits), LEDGER_BOUND_DECIMAL_BASE ** len(digits))
                retained = Fraction(int(digits[:LEDGER_BOUND_MICROSECOND_DIGITS].ljust(
                    LEDGER_BOUND_MICROSECOND_DIGITS, '0')), LEDGER_BOUND_MICROSECONDS_PER_SECOND)
                return fraction - retained
    return Fraction(0)


def ledger_bound_exact_seconds(value, instant):
    """Preserve all fractional input digits for millisecond predicate rounding."""
    if isinstance(value, (int, float)):
        return Fraction(value)
    delta = instant - LEDGER_BOUND_EPOCH
    seconds = Fraction(delta.days * LEDGER_BOUND_SECONDS_PER_DAY + delta.seconds)
    seconds += Fraction(delta.microseconds, LEDGER_BOUND_MICROSECONDS_PER_SECOND)
    if isinstance(value, str):
        time_part = next((value.split(separator, 1)[1] for separator in ('T', 't', ' ') if separator in value), '')
        offset_position = next((i for i, character in enumerate(time_part) if character in '+-'), len(time_part))
        seconds += ledger_bound_fractional_remainder(time_part[:offset_position])
        if offset_position < len(time_part):
            sign = 1 if time_part[offset_position] == '+' else -1
            seconds -= sign * ledger_bound_fractional_remainder(time_part[offset_position + 1:])
    return seconds


def normalize_ledger_time_bound(value, parameter, operator=">=", precision="second"):
    """Normalize a bound for a second-precision timestamp or canonical calendar-day column.

    Timestamp strings compare as text, including offsets, Z and fractional seconds;
    numeric and aware datetime bounds are converted. Day bounds use the ledger's
    canonical date validation. Stored day labels retain their original lexical
    spelling, including legacy labels. None and empty strings retain their usual meanings.
    Timestamp bounds also carry an exact UTC instant for millisecond binding.
    """
    if operator not in (">=", ">", "<=", "<", "="):
        raise ValueError("unsupported time comparison operator")
    if precision == "day_label":
        # Existing ledger day labels are compared lexically, including legacy labels.
        if value is not None and not isinstance(value, str):
            raise TypeError("stored day bound must be a string or None")
        return None if value is None else _LedgerNormalizedTimeBound(value, operator, _LEDGER_TIME_BOUND_TOKEN)
    if precision == "day":
        from spendguard.store.money_ledger.ledger import validate_ledger_date_bounds
        validate_ledger_date_bounds(since=value)
        return None if value is None else _LedgerNormalizedTimeBound(value, operator, _LEDGER_TIME_BOUND_TOKEN)
    if precision != "second":
        raise ValueError("unsupported ledger column precision")
    if value is None:
        return None
    try:
        if isinstance(value, str):
            if operator == "=":
                # Equality compares the stored day label verbatim, including legacy labels.
                # Readers requiring a calendar date validate it before this boundary.
                return _LedgerNormalizedTimeBound(value, operator, _LEDGER_TIME_BOUND_TOKEN)
            if not value:
                return _LedgerNormalizedTimeBound(value, operator, _LEDGER_TIME_BOUND_TOKEN)
            try:
                day = datetime.date.fromisoformat(value)
            except ValueError:
                date_part = value
                for separator in ("T", "t", " "):
                    if separator in value:
                        date_part = value.split(separator, 1)[0]
                        break
                datetime.date.fromisoformat(date_part)
                parsed = datetime.datetime.fromisoformat(value)
            else:
                parsed = datetime.datetime.combine(day, datetime.time())
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=datetime.timezone.utc)
            bound = _LedgerNormalizedTimeBound(value, operator, _LEDGER_TIME_BOUND_TOKEN)
            bound.utc_seconds = ledger_bound_exact_seconds(value, parsed.astimezone(datetime.timezone.utc))
            return bound
        if operator == "=":
            raise ValueError("day equality requires a calendar date string")
        if not isinstance(value, (int, float, _LEDGER_DATETIME_TYPE)) or isinstance(value, bool):
            raise ValueError("unsupported bound type")
        exact = ledger_utc_instant(value)
        if isinstance(value, (int, float)):
            seconds = math.ceil(value) if operator in (">=", "<") else math.floor(value)
            instant = datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc)
        else:
            instant = ledger_utc_instant(value)
            if instant.microsecond and operator in (">=", "<"):
                instant += datetime.timedelta(seconds=1)
        bound = _LedgerNormalizedTimeBound(instant.isoformat(timespec="seconds"), operator, _LEDGER_TIME_BOUND_TOKEN)
        bound.fractional_text = exact.isoformat()
        bound.utc_seconds = ledger_bound_exact_seconds(value, exact)
        return bound
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        raise LedgerTimeBoundError(
            f"{parameter} must be None, an empty or ISO date/datetime string, "
            "finite epoch seconds, or a timezone-aware datetime"
        ) from exc


def require_ledger_time_bound(bound, parameter):
    """Reject an omitted required bound after normalization."""
    require_ledger_time_bounds(**{parameter: bound})
    return bound


def require_ledger_time_bounds(**bounds):
    """Reject all omitted required bounds after normalization."""
    missing = [parameter for parameter, bound in bounds.items() if bound is None]
    if missing:
        subject = " and ".join(missing)
        raise LedgerTimeBoundRequired(f"{subject} {'is' if len(missing) == 1 else 'are'} required")


def normalize_ledger_bound_or_default(value, parameter, default):
    """Use a lazy legacy default only for missing or empty bounds."""
    if value is None or value == "":
        value = default()
    return normalize_ledger_time_bound(value, parameter)


def ledger_bound_utc_calendar_day(value, parameter):
    """Derive the UTC day of a valid bound; naive datetime strings denote UTC."""
    normalize_ledger_time_bound(value, parameter)
    require_ledger_time_bound(value, parameter)
    if value == "":
        return value
    if isinstance(value, str):
        try:
            datetime.date.fromisoformat(value)
            return value
        except ValueError:
            pass
    try:
        return ledger_utc_instant(value, assume_naive_utc=isinstance(value, str)).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        raise LedgerTimeBoundError(f"{parameter} cannot be represented as a UTC calendar day") from exc


CC_RESIDENCY_SOURCE = "claude-code"
CC_RESIDENCY_LATEST_SQL = "SELECT conv_id FROM spend_events WHERE source=? ORDER BY occurred_at DESC,conv_id DESC LIMIT 1"
CC_RESIDENCY_STREAM_SQL = "SELECT rowid,model,cache_read_tok FROM spend_events WHERE source=? AND conv_id=? ORDER BY occurred_at,rowid"
CC_RESIDENCY_TOKEN_SCALE = 1000000
_cc_residency_logger = logging.getLogger(__name__)

# A complete result must fit ordinary interactive consumers; larger consumers must
# narrow their window or use count/aggregates, never silently consume a head.
# Long enough for local reporting, bounded independently of connection lock waits.


DEFAULT_LEDGER_READ_ROW_CAP = config.LEDGER_READ_ROW_CAP
LEDGER_READ_OVERFLOW_PROBE_ROW_COUNT = 1


DEFAULT_LEDGER_READ_TIME_BUDGET_S = config.LEDGER_READ_TIME_BUDGET_S
DEFAULT_LEDGER_READ_CONNECTION_OPENER = config.open_ledger_connection
# sqlite3.set_progress_handler fires the callback every N SQLite virtual-machine instructions
# (opcodes), NOT N "progress steps" — this is that instruction interval, the wall-clock budget's
# polling granularity. Smaller = more frequent timeout checks at a small per-instruction cost.
DEFAULT_LEDGER_READ_PROGRESS_VM_INSTRUCTIONS = config.LEDGER_READ_PROGRESS_VM_INSTRUCTIONS
LEDGER_READ_DISABLE_PROGRESS_VM_INSTRUCTIONS = 0
# SQLite extended result codes retain their primary result in the low byte.
LEDGER_READ_COUNT_EXPRESSION = "COUNT(*)"
LEDGER_EVIDENCE_SNAPSHOT_SAVEPOINT = "ledger_evidence_snapshot"
_CONSUMER_EMPTY_SPEND_COMPATIBILITY = ContextVar("consumer_empty_spend_compatibility", default=False)
_INTENT_BUDGET_ERROR_SCOPE = ContextVar("intent_budget_error_scope", default=False)


def intent_budget_read_error_boundary(read_projection):
    """Keep non-deadline failures intact across the legacy budget snapshot seam."""
    from functools import wraps

    @wraps(read_projection)
    def read_intent_budget_with_error_scope(*args, **kwargs):
        token = _INTENT_BUDGET_ERROR_SCOPE.set(True)
        try:
            return read_projection(*args, **kwargs)
        except LedgerQueryDeadline as failure:
            cause = failure.__cause__
            if isinstance(cause, LedgerReadError) and not isinstance(cause, LedgerReadTimeout):
                raise cause from failure
            raise
        finally:
            _INTENT_BUDGET_ERROR_SCOPE.reset(token)
    return read_intent_budget_with_error_scope
CONSUMER_EMPTY_LEDGER_MEMORY_PATH = ":memory:"


@contextmanager
def consumer_empty_spend_compatibility():
    """Preserve empty pre-initialization budget totals without creating a write ledger."""
    compatibility_token = _CONSUMER_EMPTY_SPEND_COMPATIBILITY.set(True)
    try:
        yield
    finally:
        _CONSUMER_EMPTY_SPEND_COMPATIBILITY.reset(compatibility_token)


def _provide_consumer_empty_spend_view(connection):
    """Only an absent table gets an empty connection-local view; existing schemas stay authoritative."""
    from ...ledger import SPEND_EVENT_NANO_COLUMNS
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name=?", (LEDGER_EVENTS_TABLE,)).fetchone():
        return
    empty_spend_columns = dict.fromkeys((*SPEND_EVENT_READ_COLUMNS, *SPEND_EVENT_NANO_COLUMNS,
                                        *SPEND_EVENT_NANO_COLUMNS.values()))
    empty_spend_projection = ",".join(f'NULL AS "{column}"' for column in empty_spend_columns)
    connection.execute(f"CREATE TEMP VIEW {LEDGER_EVENTS_TABLE} AS SELECT {empty_spend_projection} WHERE 0")


def consumer_calls_schema_is_uninitialised(connection, call_migration):
    """Recognize an absent calls schema by its missing migration marker."""
    try:
        marker = connection.execute(
            "SELECT version FROM ledger_schema_migrations WHERE migration=?",
            (call_migration,)).fetchone()
    except sqlite3.OperationalError as failure:
        if str(failure) != "no such table: ledger_schema_migrations":
            raise
        return True
    return marker is None


def read_consumer_intent_spend(connection, columns, cut, intent, family, prefer_column, nano_columns, nano_scale,
                               call_migration, *, recheck=True):
    """Read calls spend, recognizing only a proven uninitialized calls schema as empty."""
    from spendguard.store.call_corpus.call_corpus_accessors import query_intent_spend_total
    try:
        connection.execute(f"SELECT ts FROM {LEDGER_CALLS_TABLE} LIMIT 0")   # a missing table or time column surfaces
        unfinished = _read_unfinished_call_exposure(connection, cut, intent=None if family else intent)
    except sqlite3.OperationalError as failure:
        if columns or str(failure) != "no such table: calls" or not _CONSUMER_EMPTY_SPEND_COMPATIBILITY.get():
            raise
        if not consumer_calls_schema_is_uninitialised(connection, call_migration):
            raise LedgerReadSchemaError(
                f"Ledger records calls as created but the table is missing: {type(failure).__name__}: {failure}"
            ) from failure
        if recheck and Path(config.db_path()).exists():
            with _ledger_read_connection() as fresh_connection:
                fresh_path = fresh_connection.execute("PRAGMA database_list").fetchone()[2]
                if not fresh_path:
                    raise LedgerReadOpenError("Real ledger disappeared during intent spend recheck")
                fresh_columns = {column[1] for column in fresh_connection.execute("PRAGMA table_info(calls)")}
                return read_consumer_intent_spend(
                    fresh_connection, fresh_columns, cut, intent, family, prefer_column, nano_columns, nano_scale,
                    call_migration, recheck=False)
        from .call_time_disclosure import attach_call_time_disclosure, build_call_time_disclosure
        disclosure = build_call_time_disclosure(None, (("cut", ">=", cut),))
        disclosure = replace(disclosure, bounds=tuple(replace(bound, day_resolution_rows=0)
                                                       for bound in disclosure.bounds))
        return attach_call_time_disclosure(0.0, disclosure)
    if family:
        unfinished = unfinished.matching(lambda call: (call["intent"] or "").startswith(intent))
    total = query_intent_spend_total(connection, columns, cut, intent, family, prefer_column, nano_columns, nano_scale)
    corrected = float(total) + _completed_estimate_intent_corrections(connection, columns, cut, intent, family, nano_scale)
    return attach_unfinished_exposure(_reattach_corpus_call_time_disclosure(corrected, total), unfinished)


def _completed_estimate_intent_corrections(connection, columns, cut, intent, family, nano_scale):
    """Replace a linked call's provisional cap amount with its audited ledger value.

    The original call remains the usage observation. Its money event and all
    correction deltas carry that call id, so their sum is the current amount.
    Old schemas and call-only fixtures have no such projection to correct.
    """
    from ...ledger import API_PRICE_ESTIMATE_COLUMN, LLM_USD_COLS, SPEND_EVENT_NANO_COLUMNS
    cut = normalize_ledger_time_bound(cut, "cut")
    require_ledger_time_bound(cut, "cut")
    event_columns = {row[1] for row in connection.execute("PRAGMA table_info(spend_events)")}
    if "cost_basis" not in columns or API_PRICE_ESTIMATE_COLUMN not in event_columns:
        return 0.0
    amounts = (*LLM_USD_COLS, API_PRICE_ESTIMATE_COLUMN)
    value = "+".join(f"COALESCE(e.{SPEND_EVENT_NANO_COLUMNS[column]},0)" for column in amounts)
    predicate = "substr(c.intent,1,length(?))=?" if family else "c.intent=?"
    parameters = (intent, intent) if family else (intent,)
    time_predicate, time_parameters = ledger_nullable_call_time_predicate("c.ts", cut)
    result = connection.execute(
        "SELECT SUM((SELECT SUM(" + value + ") FROM spend_events e WHERE e.call_id=c.id) "
        "- COALESCE(c.cost_nano,ROUND(c.cost*?))) FROM calls c "
        "WHERE " + predicate + " AND " + time_predicate + " "
        "AND EXISTS (SELECT 1 FROM spend_events e WHERE e.call_id=c.id)",
        (nano_scale, *parameters, *time_parameters)).fetchone()[0]
    return _attach_corpus_call_time_disclosure(
        float(result or 0) / nano_scale, connection, (("cut", ">=", _applied_call_time_bound(cut)),))


def expired_sqlite_read_exception(error, time_budget):
    """Preserve the existing interrupt-specific deadline exception when a read expires."""
    if getattr(error, "sqlite_errorcode", 0) & LEDGER_READ_SQLITE_PRIMARY_CODE_MASK == sqlite3.SQLITE_INTERRUPT:
        return LedgerQueryDeadline(time_budget)
    return LedgerReadTimeout(time_budget)


def ledger_open_failure_exception(error, time_budget, started):
    """Classify consumer failures by their actual deadline; retain legacy behavior elsewhere."""
    code = getattr(error, "sqlite_errorcode", 0) & LEDGER_READ_SQLITE_PRIMARY_CODE_MASK
    expired = time.monotonic() - started >= time_budget
    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return LedgerReadCorruptDatabaseError(
            f"Ledger read cannot open existing database: {type(error).__name__}: {error}")
    if _INTENT_BUDGET_ERROR_SCOPE.get():
        if expired:
            return expired_sqlite_read_exception(error, time_budget)
        return LedgerReadOpenError(f"Ledger read cannot open existing database: {type(error).__name__}: {error}")
    if code == sqlite3.SQLITE_INTERRUPT:
        return LedgerQueryDeadline(time_budget)
    if code == sqlite3.SQLITE_BUSY or expired:
        return LedgerReadTimeout(time_budget)
    return LedgerReadOpenError(f"Ledger read cannot open existing database: {error}")


def ledger_query_expiry_exception(error, expired, time_budget, started):
    """Keep legacy classifications outside the intent-budget read scope."""
    code = getattr(error, "sqlite_errorcode", 0) & LEDGER_READ_SQLITE_PRIMARY_CODE_MASK
    if not _INTENT_BUDGET_ERROR_SCOPE.get():
        if code == sqlite3.SQLITE_INTERRUPT:
            return LedgerQueryDeadline(time_budget)
        if code == sqlite3.SQLITE_BUSY:
            return LedgerReadTimeout(time_budget)
    if expired or (ledger_sqlite_error_is_transient(error) and time.monotonic() - started >= time_budget):
        return expired_sqlite_read_exception(error, time_budget)
    return None


def _consumer_ledger_read_target(ledger_path):
    """Resolve an empty-installation stand-in only inside the consumer compatibility scope."""
    if _CONSUMER_EMPTY_SPEND_COMPATIBILITY.get() and not ledger_path.exists():
        return CONSUMER_EMPTY_LEDGER_MEMORY_PATH
    return ledger_path.as_uri() + "?mode=ro"


RECENT_CALL_READ_COLUMNS = tuple("id ts chain intent caller provider model kind in_tok out_tok cost latency finish quality executor project effort outcome disposition disposition_reason provider_error retry_after http_status attempts in_tok_basis prompt_consumption".split())
PROMPT_CONSUMPTION_CALL_COLUMNS = ("in_tok_basis", "prompt_consumption")
LEDGER_READ_ALLOWED_TABLES = (LEDGER_EVENTS_TABLE, LEDGER_CALLS_TABLE, LEDGER_INSIGHTS_TABLE)
LEDGER_READ_AGGREGATE_DIMENSIONS = (("provider", "day"), ("intent",), ("model",))
ADVISOR_EVIDENCE_COLUMNS = tuple("provider model intent cost in_tok out_tok quality quality_conf effort".split())
ADVISOR_INTERNAL_INTENT_PATTERN = "spendguard:%"
INVOICE_OVERAGE_SOURCE = "anthropic-invoice"
INVOICE_OVERAGE_INTENT_PATTERN = "anthropic-invoice:cc-overage%"


CALL_COST_NANO_COLUMN = CALL_OBSERVATION_NANO_COLUMNS["cost"]
CALL_COST_COLUMN = next(
    legacy_column for legacy_column, nano_column in CALL_OBSERVATION_NANO_COLUMNS.items()
    if nano_column == CALL_COST_NANO_COLUMN)
CALL_INPUT_COST_FLOOR_NANO_COLUMN = CALL_OBSERVATION_NANO_COLUMNS["input_cost_floor"]
CALL_INPUT_COST_FLOOR_COLUMN = next(
    legacy_column for legacy_column, nano_column in CALL_OBSERVATION_NANO_COLUMNS.items()
    if nano_column == CALL_INPUT_COST_FLOOR_NANO_COLUMN)
_DELEGATE_INVOICED_MONTHS_SQL_TEMPLATE = """SELECT substr(occurred_at,1,7) AS month,
SUM({realtime_nano})/{nano}.0 AS dollars FROM spend_events
WHERE source=? AND intent LIKE ? GROUP BY month"""
DELEGATE_PLAN_SOURCE = "claude-code"
_INVOICE_OVERAGE_MONTH_SQL_TEMPLATE = """SELECT substr(occurred_at,1,7) AS mo,
ROUND(SUM({realtime_nano})/{nano}.0,2) AS amount FROM spend_events
WHERE source=? AND intent LIKE ? GROUP BY mo ORDER BY mo DESC"""
COST_INTEGRITY_CACHE_COLUMNS = ("cache_read_tok", "cache_write_tok")
COST_INTEGRITY_RATE_COLUMNS = ("rate_in", "rate_out", "cache_read_rate", "cache_write_rate")
COST_INTEGRITY_SCHEMA_SQL = "SELECT name FROM pragma_table_info(?)"
COST_INTEGRITY_TIME_BOUNDARY_TOKEN = "__COST_INTEGRITY_TIME_BOUNDARY__"
RECEIPT_LANE_TIME_BOUNDARY_TOKEN = "__RECEIPT_LANE_TIME_BOUNDARY__"
RECEIPT_TRUNCATION_TIME_BOUNDARY_TOKEN = "__RECEIPT_TRUNCATION_TIME_BOUNDARY__"
LEDGER_SQL_BOUNDARY_TOKEN_COUNT = 1
COST_INTEGRITY_BUCKET_SQL = """SELECT model,date(ts) AS d,kind,COUNT(*) AS n,
SUM(cost) AS c,{input_projection} AS i,
CASE WHEN COUNT(out_tok)=COUNT(*) THEN SUM(out_tok) END AS o,
{cache_read_projection} AS cache_read_tok,
{cache_write_projection} AS cache_write_tok,
{rate_in_projection} AS rate_in,{rate_out_projection} AS rate_out,
{cache_read_rate_projection} AS cache_read_rate,{cache_write_rate_projection} AS cache_write_rate FROM calls
WHERE __COST_INTEGRITY_TIME_BOUNDARY__ AND kind IN ('realtime','batch')
AND cost IS NOT NULL AND suspect IS NULL GROUP BY model,date(ts),kind{cache_completeness_group}"""
RECEIPT_LANE_ACTIVITY_SQL = """SELECT executor,COUNT(*) AS n,
CASE WHEN COUNT(in_tok)=COUNT(*) THEN COALESCE(SUM(in_tok),0) END AS in_tok,
CASE WHEN COUNT(out_tok)=COUNT(*) THEN COALESCE(SUM(out_tok),0) END AS out_tok
FROM calls WHERE kind='subscription' AND __RECEIPT_LANE_TIME_BOUNDARY__ GROUP BY executor ORDER BY n DESC"""
RECEIPT_TRUNCATION_GROUPS_SQL = """SELECT model,COUNT(*) AS n,
COALESCE(SUM({cost_nano}),0)/{nano}.0 AS cost FROM calls WHERE finish IN ('max_tokens','length')
AND __RECEIPT_TRUNCATION_TIME_BOUNDARY__ GROUP BY model ORDER BY SUM({cost_nano}) DESC""".format(
    cost_nano=CALL_COST_NANO_COLUMN, nano=NANO_USD_PER_USD)
_CC_SPEND_OVERVIEW_SQL_TEMPLATE = """SELECT
COALESCE(SUM(CASE WHEN source='claude-code' THEN {est_value} ELSE 0 END),0) AS est,
COALESCE(SUM(CASE WHEN source='anthropic-invoice' AND intent LIKE 'anthropic-invoice:cc-overage%' THEN {realtime_nano} ELSE 0 END),0)/{nano}.0 AS over,
COALESCE(SUM(CASE WHEN source='anthropic-invoice' THEN {subscription_nano} ELSE 0 END),0)/{nano}.0 AS sub,
COALESCE(SUM(CASE WHEN source='anthropic-invoice-api' THEN {realtime_nano} ELSE 0 END),0)/{nano}.0 AS api
FROM spend_events"""
_CC_TOP_CONVERSATIONS_SQL_TEMPLATE = """SELECT conv_id,ROUND(SUM({est_nano})/{nano}.0,2) AS v,COUNT(*) AS n,
MAX(COALESCE(in_tok,0)+COALESCE(cache_read_tok,0)+COALESCE(cache_write_tok,0)) AS mx
FROM spend_events WHERE source='claude-code' GROUP BY conv_id ORDER BY SUM({est_nano}) DESC"""
_CC_CONVERSATION_COST_SQL_TEMPLATE = """SELECT
COALESCE(SUM(CASE WHEN source='claude-code' THEN {est_nano} ELSE 0 END),0)/{nano}.0 AS est,
COUNT(CASE WHEN source='claude-code' THEN 1 END) AS n,
COALESCE(SUM(CASE WHEN source='claude-code-overflow' THEN {realtime_nano} ELSE 0 END),0)/{nano}.0 AS over
FROM spend_events WHERE conv_id=?"""
CALL_INTENTS_SQL = "SELECT intent,COUNT(*) AS c FROM calls WHERE intent IS NOT NULL AND intent!='' GROUP BY intent HAVING c>=? ORDER BY c DESC,intent"
CALL_MAX_ROWID_SQL = "SELECT COALESCE(MAX(rowid),0) AS maximum FROM calls"
CALL_FLOW_COLUMNS = ("COUNT(*) AS n", "CASE WHEN COUNT(in_tok)=COUNT(*) THEN COALESCE(SUM(in_tok),0) END AS in_tok", "CASE WHEN COUNT(out_tok)=COUNT(*) THEN COALESCE(SUM(out_tok),0) END AS out_tok", f"COALESCE(SUM({CALL_COST_NANO_COLUMN}),0)/{NANO_USD_PER_USD}.0 AS cost", "MAX(caller) AS caller")
CALL_COST_COLUMNS = ("COALESCE(intent,'(none)') AS intent", "COALESCE(model,'?') AS model", "COUNT(*) AS n", f"COALESCE(SUM({CALL_COST_NANO_COLUMN}),0)/{NANO_USD_PER_USD}.0 AS cost", "SUM(CASE WHEN quality='good' THEN 1 ELSE 0 END) AS good", "SUM(CASE WHEN quality='bad' THEN 1 ELSE 0 END) AS bad")
CALL_EXECUTOR_EXPRESSION = "COALESCE(NULLIF(NULLIF(executor,''),'api'), provider)"
CALL_MODEL_EXPRESSION = "COALESCE(model,'?')"
CALL_OUTCOME_EXPRESSION = "COALESCE(outcome,'')"
CALL_METERED_COLUMNS = ("COALESCE(intent,'(none)') AS intent", "COALESCE(model,'?') AS model", "COUNT(*) AS n", f"COALESCE(SUM({CALL_COST_NANO_COLUMN}),0)/{NANO_USD_PER_USD}.0 AS cost", "CASE WHEN COUNT(in_tok)=COUNT(*) THEN COALESCE(SUM(in_tok),0) END AS in_tok", "CASE WHEN COUNT(in_tok)=COUNT(*) THEN COALESCE(AVG(in_tok),0) END AS avg_in")
LANE_SUBSCRIPTION_READ_COLUMNS = ("executor", "ts", "provider", "model", "in_tok", "out_tok", "project")
CALL_KNOWN_INTENT_COLUMN = ("DISTINCT intent",)
LANE_TOKEN_METRIC_COLUMNS = ("COUNT(*) AS n", "CASE WHEN COUNT(in_tok+out_tok)=COUNT(*) THEN SUM(in_tok+out_tok) END AS total", "CASE WHEN COUNT(in_tok)=COUNT(*) THEN SUM(in_tok) END AS input", "CASE WHEN COUNT(out_tok)=COUNT(*) THEN SUM(out_tok) END AS output")
PROMPT_LINT_READ_COLUMNS = ("intent", "model", "in_tok", "out_tok", "cost", "finish", "prompt_snip", "kind")
LEDGER_ROUTING_METERED_SQL = "cost > 0 AND COALESCE(NULLIF(executor,''),'') IN ('','api')"
LEDGER_ROUTING_EXECUTOR_SQL = "COALESCE(NULLIF(executor,''),'unknown')"
LEDGER_ROUTING_LANE_SQL = "COALESCE(NULLIF(resolved_lane,''),'unknown')"
LEDGER_ROUTING_SERVED_SQL = "COALESCE(NULLIF(served_model,''),'unknown')"
CALIBRATION_CALL_COLUMNS = ("intent", "model", "kind", "in_tok", "out_tok", "cost", "ts")
CALIBRATION_ACTUAL_COLUMNS = ("in_tok", "out_tok", "cost", "ts", "model")
CALIBRATION_CORPUS_PREDICATE = "cost > 0 AND in_tok > 0 AND out_tok > 0 AND model IS NOT NULL"
_CC_OVERFLOW_COLUMNS_TEMPLATE = ("conv_id", "SUM({realtime_nano})/{nano}.0 AS billed")
_CC_ATTRIBUTION_MONTH_COLUMNS_TEMPLATE = ("substr(occurred_at,1,7) AS mo", "SUM({realtime_nano})/{nano}.0 AS billed")
_CC_ATTRIBUTION_WINDOW_COLUMNS_TEMPLATE = ("substr(occurred_at,1,7) AS mo", "conv_id",
                                           "SUM({est_nano})/{nano}.0 AS est")
_CC_ATTRIBUTION_FALLBACK_COLUMNS_TEMPLATE = ("substr(occurred_at,1,7) AS mo", "conv_id", "SUM({est_nano})/{nano}.0 AS est")
CC_CONVERSATION_TURN_COLUMNS = ("conv_id", "occurred_at", "model", "COALESCE(in_tok,0)", "COALESCE(cache_read_tok,0)", "COALESCE(cache_write_tok,0)")
CC_ESTIMATE_PREDICATE = "source='claude-code' AND est_chat_usd IS NOT NULL"
READ_CALL_INTENT_COST_COLUMNS = (f"COALESCE(SUM({CALL_COST_NANO_COLUMN}),0)/{NANO_USD_PER_USD}.0 AS cost",)
COUNT_RECENT_CALL_TESTS_COLUMNS = ("id",)
READ_LANE_RECENT_COUNTS_COLUMNS = ("executor", "COUNT(*) AS n")
READ_INTENT_MODEL_USAGE_COLUMNS = ("model", "COUNT(*) AS n")
READ_BAKEOFF_MEASUREMENTS_COLUMNS = ("model", "quality", "ts")
READ_LANE_FALLBACK_COSTS_COLUMNS = ("fell_from", "COUNT(*) AS n", f"COALESCE(SUM({CALL_COST_NANO_COLUMN}),0)/{NANO_USD_PER_USD}.0 AS cost")
READ_LANE_CUMULATIVE_TOKENS_COLUMNS = ("executor", "CASE WHEN COUNT(in_tok+out_tok)=COUNT(*) THEN SUM(in_tok+out_tok) END AS tokens")
_READ_DELEGATE_OVERAGE_EVIDENCE_COLUMNS_TEMPLATE = ("SUM({est_nano})/{nano}.0 AS value",)
READ_REALIZED_ADOPTIONS_COLUMNS = ("intent", "MIN(ts) AS adopted_ts")
READ_REALIZED_CALL_RATES_COLUMNS = ("AVG(CASE WHEN ts < ? THEN cost END) AS before_rate", "SUM(ts < ?) AS before_n",
         "AVG(CASE WHEN ts >= ? THEN cost END) AS after_rate", "SUM(ts >= ?) AS after_n")
READ_RECORDING_GAP_CELLS_COLUMNS = ("intent", "provider", "model", "date(ts) AS day", f"SUM({CALL_COST_NANO_COLUMN})/{NANO_USD_PER_USD}.0 AS calls_billed")
READ_CALIBRATION_SUMMARY_COLUMNS = ("intent", "model", "kind", "COUNT(*) AS n", f"SUM({CALL_COST_NANO_COLUMN})/{NANO_USD_PER_USD}.0 AS cost")
RECORDED_CALL_NANO_TOTAL_SQL = f"SELECT COALESCE(SUM({CALL_COST_NANO_COLUMN}),0)/{NANO_USD_PER_USD}.0 AS recorded_call_total FROM calls"
RECORDED_CALL_LEGACY_TOTAL_SQL = f"SELECT COALESCE(SUM({CALL_COST_COLUMN}),0) AS recorded_call_total FROM calls"
INCOMPLETE_CALL_REQUIRED_SCHEMA_COLUMNS = ("settlement_complete",)
UNFINISHED_CALL_IDENTITY_COLUMNS = ("id", "ts", "provider", "model", "intent", "kind")
UNFINISHED_CALL_EXPOSURE_COLUMNS = UNFINISHED_CALL_IDENTITY_COLUMNS + (
    "project", "chain", "in_tok", "out_tok", "cache_read_tok", "cache_write_tok", "request_max_tokens",
    CALL_INPUT_COST_FLOOR_COLUMN, CALL_INPUT_COST_FLOOR_NANO_COLUMN, "rowid")
INCOMPLETE_CALL_NANO_TOTALS_SQL = """SELECT COUNT(*) AS n,
SUM(COALESCE({input_floor_nano},0))/{nano}.0 AS input_cost_floor FROM calls WHERE settlement_complete=0""".format(
    input_floor_nano=CALL_INPUT_COST_FLOOR_NANO_COLUMN, nano=NANO_USD_PER_USD)
INCOMPLETE_CALL_LEGACY_TOTALS_SQL = """SELECT COUNT(*) AS n,
SUM({input_floor}) AS input_cost_floor FROM calls WHERE settlement_complete=0""".format(
    input_floor=CALL_INPUT_COST_FLOOR_COLUMN)


@dataclass
class _LedgerReadProcessMetrics:
    """Own the synchronized, process-local ledger reader accounting state."""

    _read_attempt_lock: object = field(default_factory=threading.Lock)
    _read_attempt_count: int = 0
    _read_elapsed_seconds: float = 0.0

    @contextmanager
    def observe_ledger_read_attempt(self):
        observation_started = time.monotonic()
        with self._read_attempt_lock:
            self._read_attempt_count += 1
        try:
            yield
        finally:
            with self._read_attempt_lock:
                self._read_elapsed_seconds += time.monotonic() - observation_started

    def snapshot_ledger_read_process_metrics(self):
        with self._read_attempt_lock:
            return {"open_connections": config.ledger_connection_count(),
                    "read_calls_issued": self._read_attempt_count,
                    "cumulative_read_seconds": self._read_elapsed_seconds}


_LEDGER_READ_PROCESS_METRICS = _LedgerReadProcessMetrics()


def _reset_ledger_read_metrics_in_child():
    global _LEDGER_READ_PROCESS_METRICS
    _LEDGER_READ_PROCESS_METRICS = _LedgerReadProcessMetrics()


if hasattr(config.os, "register_at_fork"):
    config.os.register_at_fork(after_in_child=_reset_ledger_read_metrics_in_child)


@contextmanager
def _ledger_read_observation():
    """Account for one issued read, including setup, failure and cleanup time."""
    with _LEDGER_READ_PROCESS_METRICS.observe_ledger_read_attempt():
        yield


def ledger_read_metrics():
    """Return process-local read attempts, elapsed seconds and managed connections."""
    metrics = _LEDGER_READ_PROCESS_METRICS.snapshot_ledger_read_process_metrics()
    metrics["reconciliation_reads"] = _ledger_read_accessors.read_reconcile_read_evidence(
        config.db_path())
    return metrics


def read_cc_residency_totals(conv_id=None, path=None):
    """Fold every selected ledger row with constant row memory; expose corrupt units."""
    from ... import pricing

    residency_turns = 0
    residency_measured = 0.0
    residency_model = None
    residency_gaps = []
    residency_rates = {}
    try:
        with _ledger_read_connection(path) as residency_connection:
            if conv_id is None:
                residency_latest = residency_connection.execute(
                    CC_RESIDENCY_LATEST_SQL, (CC_RESIDENCY_SOURCE,)).fetchone()
                conv_id = residency_latest[0] if residency_latest else None
            if conv_id is not None:
                for residency_rowid, residency_model, residency_tokens in residency_connection.execute(
                        CC_RESIDENCY_STREAM_SQL, (CC_RESIDENCY_SOURCE, conv_id)):
                    residency_turns += 1
                    try:
                        residency_count = int(residency_tokens or 0)
                        if residency_model not in residency_rates:
                            residency_rates[residency_model] = pricing.price(residency_model)["cached_in"]
                        residency_rate = residency_rates[residency_model]
                        residency_measured += residency_count * residency_rate / CC_RESIDENCY_TOKEN_SCALE
                    except (ValueError, TypeError, KeyError) as residency_error:
                        _cc_residency_logger.exception("Unreadable residency ledger unit %s", residency_rowid)
                        residency_gaps.append({"unit": f"spend_events:{residency_rowid}",
                                               "error": repr(residency_error),
                                               "traceback": traceback.format_exc()})
    except LedgerReadError:
        # Expected containment refusals retain their type for optional status surfaces.
        raise
    except Exception as residency_failure:
        _cc_residency_logger.exception("Residency ledger scan refused")
        raise LedgerReadError(
            f"Residency ledger scan refused: {residency_failure!r}\n{traceback.format_exc()}") from residency_failure
    return {"conv_id": conv_id, "turns": residency_turns, "model": residency_model,
            "measured_recurring_usd": residency_measured, "gaps": residency_gaps}


class LedgerRequestReadScope:
    """Share transport cancellation and distinguish ledger work from request age.

    SQLite interrupt is safe from a watcher thread. The query-owning thread
    always disposes its connection in the bounded reader's finally block.
    Only operation scopes enforce their absolute expiry; ambient scopes supply
    a fresh duration when ledger work starts after unrelated request work.
    """

    def __init__(self, deadline_s, *, parent_scope=None, ledger_operation_budget=False):
        if not math.isfinite(deadline_s) or deadline_s <= 0:
            raise LedgerQueryDeadline(deadline_s)
        self.deadline_at = time.monotonic() + deadline_s
        self.deadline_s = deadline_s
        self.ledger_operation_budget = ledger_operation_budget
        self._parent_read_scope = parent_scope
        self._request_cancelled = threading.Event()
        self._request_connection_lock = threading.Lock()
        self._request_connections = set()
        self._request_cursors = weakref.WeakSet()

    def cancel_ledger_request(self):
        self._request_cancelled.set()
        with self._request_connection_lock:
            for request_connection in self._request_connections:
                request_connection.interrupt()
            pending_cursors = tuple(self._request_cursors)
        for pending_cursor in pending_cursors:
            pending_cursor._release_request_cursor_if_idle()

    def register_request_read_cursor(self, cursor):
        if self._parent_read_scope is not None:
            self._parent_read_scope.register_request_read_cursor(cursor)
        with self._request_connection_lock:
            self.require_ledger_request_live()
            self._request_cursors.add(cursor)

    def release_request_read_cursor(self, cursor):
        if self._parent_read_scope is not None:
            self._parent_read_scope.release_request_read_cursor(cursor)
        with self._request_connection_lock:
            self._request_cursors.discard(cursor)

    def require_ledger_request_live(self):
        if self._parent_read_scope is not None:
            self._parent_read_scope.require_ledger_request_live()
        if self._request_cancelled.is_set():
            raise LedgerRequestAbandoned("Ledger request transport abandoned the read")

    def register_request_read_connection(self, connection):
        if self._parent_read_scope is not None:
            self._parent_read_scope.register_request_read_connection(connection)
        with self._request_connection_lock:
            self.require_ledger_request_live()
            self._request_connections.add(connection)

    def release_request_read_connection(self, connection):
        if self._parent_read_scope is not None:
            self._parent_read_scope.release_request_read_connection(connection)
        with self._request_connection_lock:
            self._request_connections.discard(connection)


_LEDGER_ACTIVE_REQUEST_SCOPE = ContextVar("spendguard_ledger_request_scope", default=None)
_LEDGER_ACTIVE_QUERY_SCOPE = ContextVar("spendguard_ledger_query_scope", default=None)


def current_ledger_request_scope():
    """Return the serving request's cancellation owner for managed SQL reads."""
    return _LEDGER_ACTIVE_REQUEST_SCOPE.get()


@contextmanager
def ledger_query_work_scope(*, deadline_s=None):
    """Budget ledger work freshly while retaining transport cancellation.

    Request age includes classification, queueing and other non-ledger work.
    A query inherits cancellation, never that consumed wall-clock budget.
    Nested reads retain the outer query expiry rather than renewing it.
    """
    active_query = _LEDGER_ACTIVE_QUERY_SCOPE.get()
    if active_query is not None:
        active_query.require_ledger_request_live()
        with ledger_request_scope(deadline_s=deadline_s) as nested_query:
            yield nested_query
        return
    query_budget = config.LEDGER_QUERY_DEADLINE_S if deadline_s is None else deadline_s
    if query_budget is None:
        query_budget = DEFAULT_LEDGER_READ_TIME_BUDGET_S
    query_scope = LedgerRequestReadScope(query_budget, parent_scope=current_ledger_request_scope(),
                                        ledger_operation_budget=True)
    query_scope.require_ledger_request_live()
    request_token = _LEDGER_ACTIVE_REQUEST_SCOPE.set(query_scope)
    query_token = _LEDGER_ACTIVE_QUERY_SCOPE.set(query_scope)
    try:
        yield query_scope
    finally:
        query_scope.cancel_ledger_request()
        _LEDGER_ACTIVE_QUERY_SCOPE.reset(query_token)
        _LEDGER_ACTIVE_REQUEST_SCOPE.reset(request_token)


def intersect_ledger_operation_deadlines(deadline_at, *scopes):
    """Retain operation expiries without charging ledger work for request age."""
    return min((deadline_at, *(scope.deadline_at for scope in scopes
                              if scope is not None and scope.ledger_operation_budget)))


def effective_ledger_admission_deadline(deadline_at=None):
    """Bound admission by ledger operation time while inheriting cancellation.

    This reads context only and takes no locks, so admission keeps its lock order.
    The no-scope, no-deadline result stays ``None`` on purpose: ``open_ledger_connection``
    reads ``deadline_at is None`` as the signal to join connection reclamation
    (``gc.collect``) before refusing a full ceiling, rather than bypass it. Bounding a
    truly unbounded acquire belongs at the acquiring call site, not here.
    """
    scope = current_ledger_request_scope()
    if scope is not None:
        scope.require_ledger_request_live()
        scope_deadline = (scope.deadline_at if scope.ledger_operation_budget
                          else time.monotonic() + scope.deadline_s)
        deadline_at = scope_deadline if deadline_at is None else min(deadline_at, scope_deadline)
        if time.monotonic() >= deadline_at:
            raise LedgerQueryDeadline(scope.deadline_s)
    elif deadline_at is not None and time.monotonic() >= deadline_at:
        raise LedgerQueryDeadline(0)
    return deadline_at


@contextmanager
def ledger_evidence_persistence_scope(*, parent_scope=None, deadline_s=None):
    """Give mandatory charge recovery its own bounded, uncancelled lifetime.

    Recovery defaults to detaching from an expired/abandoned request. Ordinary
    serialized writes supply a cancellation parent and their operation budget;
    they inherit abandonment, never the parent's consumed wall-clock time.
    """
    persistence_scope = LedgerRequestReadScope(
        config.LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S if deadline_s is None else deadline_s,
        parent_scope=parent_scope, ledger_operation_budget=True)
    persistence_scope.require_ledger_request_live()
    persistence_token = _LEDGER_ACTIVE_REQUEST_SCOPE.set(persistence_scope)
    try:
        yield persistence_scope
    finally:
        persistence_scope.cancel_ledger_request()
        _LEDGER_ACTIVE_REQUEST_SCOPE.reset(persistence_token)


_ledger_active_write_scope = ContextVar("ledger_active_write_scope", default=None)


@contextmanager
def ledger_serialized_write_scope(*, deadline_at=None):
    """Start a write budget once, preserving cancellation and nested expiry."""
    active_write = _ledger_active_write_scope.get()
    if active_write is not None:
        if deadline_at is not None:
            active_write.deadline_at = min(active_write.deadline_at, deadline_at)
        yield active_write
        return
    parent = current_ledger_request_scope()
    budget_s = (config.LEDGER_STARTUP_BUDGET_S if LEDGER_SCHEMA_STARTUP_SCOPE.get()
                else config.LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S)
    if parent is not None:
        parent.require_ledger_request_live()
        budget_s = min(budget_s, parent.deadline_s)
    with ledger_evidence_persistence_scope(parent_scope=parent, deadline_s=budget_s) as scope:
        if deadline_at is not None:
            scope.deadline_at = min(scope.deadline_at, deadline_at)
        token = _ledger_active_write_scope.set(scope)
        try:
            yield scope
        finally:
            _ledger_active_write_scope.reset(token)


@contextmanager
def ledger_request_scope(*, deadline_s=None):
    """Bind transport cancellation and the duration available to ledger work.

    Nested dispatch retains its caller's scope; worker dispatch must propagate
    contextvars.copy_context() so cancellation crosses thread boundaries.
    """
    existing_scope = _LEDGER_ACTIVE_REQUEST_SCOPE.get()
    if existing_scope is not None:
        existing_scope.require_ledger_request_live()
        if deadline_s is None:
            yield existing_scope
            return
        if not math.isfinite(deadline_s) or deadline_s <= 0:
            raise LedgerQueryDeadline(deadline_s)
        if time.monotonic() + deadline_s >= existing_scope.deadline_at:
            yield existing_scope
            return
    scope_budget = config.LEDGER_QUERY_DEADLINE_S if deadline_s is None else deadline_s
    if scope_budget is None:
        scope_budget = config.LEDGER_READ_TIME_BUDGET_S
    request_scope = LedgerRequestReadScope(scope_budget, parent_scope=existing_scope,
        ledger_operation_budget=existing_scope is not None and existing_scope.ledger_operation_budget)
    request_token = _LEDGER_ACTIVE_REQUEST_SCOPE.set(request_scope)
    try:
        yield request_scope
    finally:
        request_scope.cancel_ledger_request()
        _LEDGER_ACTIVE_REQUEST_SCOPE.reset(request_token)


def bind_ledger_query_deadline(function):
    """Start a fresh ledger-work budget and preserve tighter nested reads."""
    query_signature = inspect.signature(function)
    query_has_deadline = "deadline_s" in query_signature.parameters
    query_deadline_default = query_signature.parameters["deadline_s"].default if query_has_deadline else None

    @functools.wraps(function)
    def invoke_deadline_bound_ledger_query(*args, **kwargs):
        query_arguments = query_signature.bind(*args, **kwargs)
        query_duration = query_arguments.arguments.get("deadline_s", query_deadline_default)
        with ledger_query_work_scope(deadline_s=query_duration) as query_scope:
            query_remaining = query_scope.deadline_at - time.monotonic()
            if query_remaining <= 0:
                raise LedgerQueryDeadline(query_duration)
            if query_has_deadline and query_duration is not None:
                query_arguments.arguments["deadline_s"] = query_remaining
            query_result = function(*query_arguments.args, **query_arguments.kwargs)
            query_scope.require_ledger_request_live()
            if time.monotonic() >= query_scope.deadline_at:
                raise LedgerQueryDeadline(query_duration)
            return query_result

    return invoke_deadline_bound_ledger_query


@dataclass(frozen=True)
class LedgerReadRow(Mapping):
    """Immutable named values; SQLite cursor/Row objects never escape."""

    columns: tuple[str, ...]
    values: tuple[object, ...]

    def __getitem__(self, key):
        if isinstance(key, int):
            return self.values[key]
        if key not in self.columns:                                 # so `in` and `.get` work on a row
            raise KeyError(key)
        return self.values[self.columns.index(key)]

    def __iter__(self) -> Iterator[str]:
        return iter(self.columns)

    def __len__(self):
        return len(self.columns)


@contextmanager
def _ledger_read_connection(path=None, time_budget=DEFAULT_LEDGER_READ_TIME_BUDGET_S, *, bulk_chunked=False):
    from contextlib import nullcontext
    if not math.isfinite(time_budget) or time_budget <= 0:
        raise ValueError("Ledger read time budget must be finite and positive")
    ambient_scope = current_ledger_request_scope()
    # Offline chunks retain boundary polling without a request owner. An expired
    # ambient request cannot donate its consumed non-ledger wall-clock budget.
    if bulk_chunked and ambient_scope is not None:
        ambient_scope.require_ledger_request_live()
        if time.monotonic() < ambient_scope.deadline_at:
            raise LedgerReadError("Offline chunked reads cannot borrow a request scope")
    with (_ledger_read_observation(),
          nullcontext() if bulk_chunked and ambient_scope is None
          else ledger_query_work_scope(deadline_s=time_budget)):
        with _ledger_bounded_read_handle(path, time_budget, bulk_chunked=bulk_chunked) as connection:
            yield connection


@contextmanager
def _ledger_bounded_read_handle(path, time_budget, *, bulk_chunked=False):
    from ..configuration import ledger_connection
    if not math.isfinite(time_budget) or time_budget <= 0:
        raise ValueError("Ledger read time budget must be finite and positive")
    if DEFAULT_LEDGER_READ_PROGRESS_VM_INSTRUCTIONS <= 0:
        raise LedgerReadError("Ledger read progress instruction interval must be positive")
    started = time.monotonic()
    deadline_at = effective_ledger_admission_deadline(started + time_budget)
    request_scope = _LEDGER_ACTIVE_REQUEST_SCOPE.get()
    if request_scope is not None:
        request_scope.require_ledger_request_live()
    try:
        ledger_path = Path(path if path is not None else config.db_path()).expanduser().resolve()
        remaining = deadline_at - time.monotonic()
        if remaining <= 0:
            raise LedgerReadTimeout(time_budget)
        empty_spend_compatibility = _CONSUMER_EMPTY_SPEND_COMPATIBILITY.get()
        read_path = _consumer_ledger_read_target(ledger_path)
        # Bounded consumer reads own an independent read-only WAL snapshot.
        # They must not queue behind legacy pooled writer handles: hook
        # processes need their first read even while another owner is writing.
        read_open_options = {
            "uri": True,
            "tune": False,
            "timeout": min(config.LEDGER_CONNECT_TIMEOUT_S, remaining),
            "deadline_at": deadline_at,
        }
        if config.open_ledger_connection is not DEFAULT_LEDGER_READ_CONNECTION_OPENER:
            read_owner = closing(config.open_ledger_connection(read_path, **read_open_options))
        else:
            read_owner = closing(ledger_connection.open_ledger_connection(read_path, **read_open_options))
        connection = read_owner.__enter__()
    except TimeoutError as exc:
        raise LedgerReadTimeout(time_budget) from exc
    except (sqlite3.Error, OSError) as exc:
        raise ledger_open_failure_exception(exc, time_budget, started) from exc
    expired = False

    def require_ledger_bulk_chunk_live():
        """Refuse expired offline chunks before any fetched rows are consumed."""
        if time.monotonic() >= deadline_at:
            raise LedgerReadTimeout(time_budget)

    def ledger_read_progress():
        nonlocal expired
        progress_now = time.monotonic()
        expired = progress_now >= deadline_at
        if request_scope is not None and request_scope._request_cancelled.is_set():
            return 1
        if expired:
            return int(expired)
        previous_progress_interval = read_deadline_polling.interval
        next_progress_interval = read_deadline_polling.advance_ledger_deadline_poll(progress_now)
        if next_progress_interval != previous_progress_interval:
            connection.set_progress_handler(ledger_read_progress, next_progress_interval)
        return int(expired)

    try:
        # This disposable read-only owner already supplies a whole-read deadline
        # and teardown. Shared pooled-cursor cleanup must not race its owner.
        connection._ledger_owned_read_deadline = True
        if request_scope is not None:
            request_scope.register_request_read_connection(connection)
        from ...ledger import _DecSum
        connection.create_aggregate("dec_sum", LEDGER_READ_DECIMAL_ARITY, _DecSum)
        if empty_spend_compatibility:
            _provide_consumer_empty_spend_view(connection)
        if request_scope is not None:
            request_scope.require_ledger_request_live()
        polling_started = time.monotonic()
        if polling_started >= deadline_at:
            raise LedgerReadTimeout(time_budget)
        if bulk_chunked:
            # Check both chunk boundaries and SQLite work within a single fetch.
            connection._ledger_bulk_chunk_live = require_ledger_bulk_chunk_live
        read_deadline_polling = LedgerDeadlinePolling(deadline_at, polling_started)
        connection.set_progress_handler(ledger_read_progress, read_deadline_polling.interval)
        yield connection
        if request_scope is not None:
            request_scope.require_ledger_request_live()
        if time.monotonic() >= deadline_at:
            raise LedgerReadTimeout(time_budget)
    except sqlite3.Error as exc:
        if request_scope is not None:
            request_scope.require_ledger_request_live()
        deadline_failure = ledger_query_expiry_exception(exc, expired, time_budget, started)
        if deadline_failure is not None:
            raise deadline_failure from exc
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_ERROR:
            raise LedgerReadSchemaError(f"Ledger read schema unavailable: {type(exc).__name__}: {exc}") from exc
        raise LedgerReadError(f"Ledger read could not obtain a complete answer: {type(exc).__name__}: {exc}") from exc
    finally:
        if request_scope is not None:
            request_scope.release_request_read_connection(connection)
        try:
            # SQLite close can defer native disposal while a failed statement's
            # cursor survives in an exception traceback. Explicitly end this
            # exclusively read-only owner's transaction before deferred close.
            connection.set_progress_handler(None, LEDGER_READ_DISABLE_PROGRESS_VM_INSTRUCTIONS)
            connection.rollback()
        finally:
            read_owner.__exit__(None, None, None)



def _start_ledger_space_cycle(path, time_budget):
    """Capture constant-time space figures and the small ordered schema inventory."""
    import uuid

    ledger_path = Path(path if path is not None else config.db_path())
    with _ledger_read_connection(ledger_path, time_budget) as connection:
        connection.execute("BEGIN")
        page_size = connection.execute("PRAGMA page_size").fetchone()[0]
        page_count = connection.execute("PRAGMA page_count").fetchone()[0]
        free_pages = connection.execute("PRAGMA freelist_count").fetchone()[0]
        available = connection.execute(
            "SELECT 1 FROM pragma_module_list WHERE name = ?", ("dbstat",)
        ).fetchone()
        if not available:
            return {"status": "UNAVAILABLE", "reason": "dbstat UNAVAILABLE"}
        schema = connection.execute(
            "SELECT name, tbl_name, type FROM sqlite_schema "
            "WHERE type IN ('table', 'index') ORDER BY name"
        ).fetchall()
    descriptors = [{"name": name, "table": table, "type": kind} for name, table, kind in schema]
    descriptors.append({"name": "sqlite_schema", "table": "sqlite_schema", "type": "table"})
    descriptors.sort(key=lambda descriptor: descriptor["name"])
    free_bytes = free_pages * page_size
    allocated_bytes = page_count * page_size
    try:
        wal_bytes = Path(str(ledger_path) + "-wal").stat().st_size
    except FileNotFoundError:
        wal_bytes = 0
    return {"cycle_id": str(uuid.uuid4()), "started_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "page_size": page_size, "page_count": page_count, "file_bytes": ledger_path.stat().st_size,
            "wal_bytes": wal_bytes, "free_bytes": free_bytes,
            "free_share": free_bytes / allocated_bytes if allocated_bytes else 0,
            "objects": descriptors, "cursor": 0, "measured_objects": [], "tables": {}, "gaps": [],
            "timed_out_object": None, "phase": "size"}


def _measure_ledger_space_object(path, descriptor, time_budget):
    """Measure exactly one object's pages under a read deadline."""
    with _ledger_read_connection(path, time_budget) as connection:
        row = connection.execute(
            "SELECT pgsize, unused, pageno FROM dbstat WHERE name = ? AND aggregate = TRUE",
            (descriptor["name"],),
        ).fetchone()
        size, unused, pages = row if row else (0, 0, 0)
    return {"name": descriptor["name"], "table": descriptor["table"], "bytes": size,
            "unused_bytes": unused, "pages": pages}


def _measure_ledger_space_rows(path, descriptor, time_budget):
    """Count one table under its own read deadline."""
    quoted_table = '"' + descriptor["name"].replace('"', '""') + '"'
    with _ledger_read_connection(path, time_budget) as connection:
        return connection.execute(f"SELECT COUNT(*) FROM {quoted_table}").fetchone()[0]


def measure_ledger_space(path, time_budget, cycle=None, *, full_tick_available=True):
    """Advance a persisted ledger space cycle through independently bounded units."""
    started = time.monotonic()
    resumed = cycle is not None
    if cycle is None:
        cycle = _start_ledger_space_cycle(path, time_budget)
        if cycle.get("status") == "UNAVAILABLE":
            return cycle
    cursor_at_start = cycle["cursor"]
    phase_at_start = cycle["phase"]
    while cycle["cursor"] < len(cycle["objects"]):
        remaining = time_budget - (time.monotonic() - started)
        if remaining <= 0:
            break
        descriptor = cycle["objects"][cycle["cursor"]]
        phase = cycle["phase"]
        unit_name = f"{descriptor['name']} ({phase})"
        try:
            if phase == "size":
                result = _measure_ledger_space_object(path, descriptor, remaining)
            else:
                result = _measure_ledger_space_rows(path, descriptor, remaining)
        except LedgerReadTimeout:
            if resumed and full_tick_available and cycle["cursor"] == cursor_at_start and phase == phase_at_start:
                if cycle["timed_out_object"] == unit_name:
                    cycle["gaps"].append(f"{unit_name}: exceeds tick budget")
                    cycle["timed_out_object"] = None
                    if phase == "size" and descriptor["type"] == "table":
                        cycle["phase"] = "rows"
                    else:
                        cycle["phase"] = "size"
                        cycle["cursor"] += 1
                else:
                    cycle["timed_out_object"] = unit_name
            break
        table = cycle["tables"].setdefault(descriptor["table"], {"bytes": 0, "rows": None})
        if phase == "size":
            table["bytes"] += result["bytes"]
            cycle["measured_objects"].append(result)
            if descriptor["type"] == "table":
                cycle["phase"] = "rows"
            else:
                cycle["cursor"] += 1
        else:
            table["rows"] = result
            cycle["phase"] = "size"
            cycle["cursor"] += 1
        cycle["timed_out_object"] = None
    report = {key: cycle[key] for key in ("page_size", "page_count", "file_bytes", "wal_bytes", "free_bytes", "free_share")}
    report.update({"measured_count": len(cycle["measured_objects"]), "object_count": len(cycle["objects"]),
                   "gaps": cycle["gaps"]})
    if cycle["cursor"] < len(cycle["objects"]):
        report.update({"status": "in progress", "cycle": cycle})
        return report
    objects = sorted(cycle["measured_objects"], key=lambda item: item["bytes"], reverse=True)
    report.update({"status": "complete", "tables": cycle["tables"], "objects": objects,
                   "reclaim_estimate_bytes": cycle["free_bytes"] + sum(item["unused_bytes"] for item in objects),
                   "reclaim_label": "ESTIMATE"})
    return report


def _prefer_nano_else_legacy_column(available_columns, nano_column, legacy_column):
    """Select the exact nano column when present, otherwise its legacy twin."""
    if nano_column in available_columns:
        return nano_column
    if legacy_column in available_columns:
        return legacy_column
    return None


def _incomplete_settlement_scope(project, intent):
    """Build the project and intent predicate shared by settlement totals and row identities."""
    scope_sql, scope_parameters = "", []
    if project is not None:
        from spendguard.manage.admission.admission_accessors import resolve_normalize_ledger_project_id as normalize_ledger_project_id
        scope_sql += " AND project=?"
        scope_parameters.append(normalize_ledger_project_id(project))
    if intent is not None:
        scope_sql += " AND intent=?"
        scope_parameters.append(intent)
    return scope_sql, scope_parameters


def _read_unfinished_call_identities(connection, since=None, project=None, intent=None, *,
                                     columns=UNFINISHED_CALL_IDENTITY_COLUMNS, limit=UNFINISHED_CALL_DISPLAY_ROWS):
    """Name the oldest unfinished calls in a scope, up to the display bound (limit=None reads them all)."""
    since = normalize_ledger_time_bound(since, "since")
    available = _consumer_calls_columns(connection)
    if "settlement_complete" not in available:
        return ()                                    # an older or empty ledger records no unfinished state
    scope_sql, scope_parameters = _incomplete_settlement_scope(project, intent)
    if since is not None:
        fragment, bound_params = ledger_nullable_call_time_predicate("ts", since)
        scope_sql += " AND " + fragment
        scope_parameters.extend(bound_params)
    identity = ",".join(column if column in available or column == "rowid" else f"NULL AS {column}"
                        for column in columns)
    unfinished_calls = _consumer_read_rows(
        connection, f"SELECT {identity} FROM calls WHERE settlement_complete=0{scope_sql} ORDER BY ts, rowid",
        tuple(scope_parameters))[:limit]
    return _attach_ledger_direct_call_time_disclosure(unfinished_calls, connection, "since", ">=", since,
                                                      bind_ledger_time_bound, available_columns=available)


def _read_unfinished_call_exposure(connection, since=None, project=None, intent=None):
    """Read every unfinished call in a scope, ready to be counted at its conservative upper bound."""
    calls = []
    for row in _read_unfinished_call_identities(connection, since, project, intent,
                                                columns=UNFINISHED_CALL_EXPOSURE_COLUMNS, limit=None):
        call = dict(row)
        if call[CALL_INPUT_COST_FLOOR_NANO_COLUMN] is None and call[CALL_INPUT_COST_FLOOR_COLUMN] is not None:
            call[CALL_INPUT_COST_FLOOR_NANO_COLUMN] = real_usd_to_nano_usd(call[CALL_INPUT_COST_FLOOR_COLUMN])
        calls.append(call)
    return UnfinishedCallExposure(calls)


def _read_incomplete_settlement_totals(connection, since=None, project=None, intent=None):
    """Read explicit completeness metadata, retaining unknown historical state.

    This is the one raw calls read: it reports the gap rather than consuming an
    incomplete settlement as monetary or token evidence. Old schemas have no
    recoverable completeness information and are never backfilled here.
    """
    since = normalize_ledger_time_bound(since, "since")
    if project is not None and since is not None and intent is None:
        from spendguard.store.money_ledger import (receipt_rollups_are_required, read_receipt_settlement_rollup,
                                                  reporting_rollup_open_day)
        if receipt_rollups_are_required():
            from spendguard.manage.admission.admission_accessors import resolve_normalize_ledger_project_id as normalize_ledger_project_id
            projected = read_receipt_settlement_rollup(connection, bind_ledger_time_bound(since),
                                                        normalize_ledger_project_id(project),
                                                        reporting_rollup_open_day(config.spend_daily_rollup_reporting_timezone()))
            available = {column[1] for column in connection.execute("PRAGMA table_info(calls)")}
            return _attach_ledger_direct_call_time_disclosure(projected, connection, "since", ">=", since,
                                                              bind_ledger_time_bound, available_columns=available)
    available = {column[1] for column in connection.execute("PRAGMA table_info(calls)")}
    input_cost_floor_column = _prefer_nano_else_legacy_column(
        available, CALL_INPUT_COST_FLOOR_NANO_COLUMN, CALL_INPUT_COST_FLOOR_COLUMN)
    if (not all(column in available for column in INCOMPLETE_CALL_REQUIRED_SCHEMA_COLUMNS)
            or input_cost_floor_column is None):
        return _attach_ledger_direct_call_time_disclosure({"n": 0, "input_cost_floor": None}, connection,
                                                  "since", ">=", since, bind_ledger_time_bound,
                                                  available_columns=available)
    if input_cost_floor_column == CALL_INPUT_COST_FLOOR_NANO_COLUMN:
        incomplete_sql = INCOMPLETE_CALL_NANO_TOTALS_SQL
    else:
        incomplete_sql = INCOMPLETE_CALL_LEGACY_TOTALS_SQL
    scope_sql, incomplete_parameters = _incomplete_settlement_scope(project, intent)
    incomplete_sql += scope_sql
    if since is not None:
        fragment, bound_params = ledger_nullable_call_time_predicate("ts", since)
        incomplete_sql += " AND " + fragment
        incomplete_parameters.extend(bound_params)
    incomplete_row = connection.execute(incomplete_sql, tuple(incomplete_parameters)).fetchone()
    return _attach_ledger_direct_call_time_disclosure({"n": int(incomplete_row[0]), "input_cost_floor": incomplete_row[1]},
                                              connection, "since", ">=", since, bind_ledger_time_bound)


def read_incomplete_call_settlements(since=None, project=None, path=None, *,
                                    time_budget=DEFAULT_LEDGER_READ_TIME_BUDGET_S):
    """Expose selected settlement gaps and their known input-cost floor to receipts."""
    since = normalize_ledger_time_bound(since, "since")
    with _ledger_read_connection(path, time_budget=time_budget) as incomplete_connection:
        return _read_incomplete_settlement_totals(incomplete_connection, since, project)


def read_unfinished_call_exposure(since=None, project=None, path=None, *,
                                  time_budget=DEFAULT_LEDGER_READ_TIME_BUDGET_S):
    """Read the unfinished calls in a scope, each with its conservative upper bound as an estimate."""
    with _ledger_read_connection(path, time_budget=time_budget) as unfinished_connection:
        return _read_unfinished_call_exposure(unfinished_connection, since, project)


@contextmanager
def _reserved_ledger_evidence_read_owner(connection):
    """Own a whole reserved report so statement cleanup cannot end its snapshot."""
    from ...ledger_writer import require_ledger_writer_request_live
    evidence_scope = current_ledger_request_scope()
    prior_evidence_owner = getattr(connection, "_ledger_owned_read_deadline", False)
    prior_evidence_progress, prior_evidence_interval = getattr(connection, "_ledger_progress", (None, 0))
    evidence_polling = LedgerDeadlinePolling(evidence_scope.deadline_at, time.monotonic())
    evidence_interval = evidence_polling.interval
    if prior_evidence_progress is not None and prior_evidence_interval > 0:
        evidence_interval = min(evidence_interval, prior_evidence_interval)

    def poll_reserved_evidence_deadline():
        try:
            require_ledger_writer_request_live()
        except LedgerReadError:
            return True
        return prior_evidence_progress() if prior_evidence_progress is not None else False

    evidence_scope.register_request_read_connection(connection)
    try:
        connection._ledger_owned_read_deadline = True
        connection.set_progress_handler(poll_reserved_evidence_deadline, evidence_interval)
        try:
            require_ledger_writer_request_live()
            yield
            require_ledger_writer_request_live()
        except sqlite3.Error:
            require_ledger_writer_request_live()
            raise
    finally:
        connection.set_progress_handler(prior_evidence_progress, prior_evidence_interval)
        connection._ledger_owned_read_deadline = prior_evidence_owner
        evidence_scope.release_request_read_connection(connection)


@contextmanager
def _ledger_sql_evidence_snapshot(connection):
    """Isolate evidence and temporary views without owning a reserved writer's transaction."""
    from ...ledger_writer import execute_ledger_savepoint_cleanup
    owns_evidence_transaction = not connection.in_transaction
    connection.execute("BEGIN" if owns_evidence_transaction else
                       f"SAVEPOINT {LEDGER_EVIDENCE_SNAPSHOT_SAVEPOINT}")
    try:
        yield
    finally:
        # Cleanup must work after request expiry and must never commit or roll
        # back the reserved owner's writes. SQLite rolls back TEMP DDL too.
        if connection.in_transaction:
            if owns_evidence_transaction:
                sqlite3.Connection.rollback(connection)
            else:
                execute_ledger_savepoint_cleanup(
                    connection, f"ROLLBACK TO SAVEPOINT {LEDGER_EVIDENCE_SNAPSHOT_SAVEPOINT}")
                execute_ledger_savepoint_cleanup(
                    connection, f"RELEASE SAVEPOINT {LEDGER_EVIDENCE_SNAPSHOT_SAVEPOINT}")


def read_ledger_sql(request: LedgerSQLReadRequest, path=None) -> tuple[LedgerReadRow, ...]:
    """Execute one complete bounded projected report, or raise without returning rows."""
    unfinished = []
    rows = tuple(_iterate_ledger_sql(request, path, streaming=False, unfinished_callback=unfinished.append))
    return attach_unfinished_exposure(rows, unfinished[0]) if unfinished else rows


def stream_ledger_sql(request: LedgerSQLReadRequest, path=None):
    """Stream all projected rows from one protected snapshot, in bounded pages."""
    yield from _iterate_ledger_sql(request, path, streaming=True)


def _shadow_evidence_tables(connection, set_aside, call_index_name=None):
    """Shadow calls and decisions for this read alone: unknown tokens read as NULL, set-aside calls are absent."""
    # Normalize explicit telemetry gaps once, before ANY consumer's SQL.
    # A TEMP view shadows only this disposable reader's calls table; it
    # neither migrates nor changes the monetary settlement axis. Legacy
    # schemas without the flag keep their existing NULL markers.
    telemetry_columns = [column[1] for column in connection.execute("PRAGMA main.table_info(calls)")]
    calls_source = f"main.{LEDGER_CALLS_TABLE}"
    if call_index_name is not None:
        calls_source += f" INDEXED BY {call_index_name}"
    if "token_usage_complete" in telemetry_columns and "out_tok" in telemetry_columns:
        telemetry_projection = ["rowid AS rowid"]
        for telemetry_column in telemetry_columns:
            telemetry_identifier = '"' + telemetry_column.replace('"', '""') + '"'
            telemetry_projection.append(
                f"CASE WHEN token_usage_complete=0 THEN NULL ELSE {telemetry_identifier} END AS {telemetry_identifier}"
                if telemetry_column == "out_tok" else telemetry_identifier)
        connection.execute("CREATE TEMP VIEW calls AS SELECT " + ",".join(telemetry_projection) + f" FROM {calls_source}"
                           + (" WHERE settlement_complete IS NOT 0" if set_aside else ""))
    elif set_aside:
        connection.execute(f"CREATE TEMP VIEW calls AS SELECT rowid AS rowid, * FROM {calls_source} "
                           "WHERE settlement_complete IS NOT 0")
    if set_aside and "call_id" in [column[1] for column in connection.execute("PRAGMA main.table_info(decisions)")]:
        connection.execute("CREATE TEMP VIEW decisions AS SELECT rowid AS rowid, * FROM main.decisions WHERE call_id "
                           "IS NULL OR call_id NOT IN (SELECT id FROM main.calls WHERE settlement_complete=0)")


def _optional_call_intent_index_sql(connection, statement):
    """Use the measured intent index only when this ledger snapshot has it."""
    hinted_source = f" FROM {LEDGER_CALLS_TABLE} INDEXED BY {LEDGER_CALL_INTENT_READ_INDEX_NAME}"
    if hinted_source not in statement:
        return statement
    installed = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND tbl_name=? AND name=?",
        (LEDGER_CALLS_TABLE, LEDGER_CALL_INTENT_READ_INDEX_NAME),
    ).fetchone()
    shadow = connection.execute(
        "SELECT 1 FROM sqlite_temp_master WHERE type='view' AND name=?", (LEDGER_CALLS_TABLE,)
    ).fetchone()
    if shadow is not None:
        return statement.replace(hinted_source, f" FROM {LEDGER_CALLS_TABLE}")
    return statement if installed else statement.replace(hinted_source, f" FROM {LEDGER_CALLS_TABLE}")


def _iterate_ledger_sql(request, path, *, streaming, snapshot_callback=None, request_builder=None,
                        unfinished_callback=None):
    """Share the SQL reader's validation and evidence protections across read modes.

    An unfinished call has no measured cost, so unless the request includes such calls they are set aside from
    `calls` and `decisions` in this snapshot, and unfinished_callback receives them to report beside the result.
    """
    from ...ledger_writer import reserved_ledger_bulk_read_connection
    resolved_path = path or config.db_path()
    if request.row_cap <= 0:
        raise ValueError("Ledger read row cap must be positive")
    # SQL lexical validation is parsing, not a semantic/meaning classification.
    tokens = request.sql.upper().split()
    if not tokens or tokens[0] not in ("SELECT", "WITH"):
        raise ValueError("Ledger read requests require SELECT")
    projection_tokens = "".join(request.sql.upper().split()).replace(LEDGER_READ_COUNT_EXPRESSION, "")
    # A column times an integer scale is arithmetic, not a wildcard projection.
    projection_tokens = re.sub(r"\b[A-Z_][A-Z_0-9]*\*[0-9]+\b", "", projection_tokens)
    if "*" in projection_tokens:
        raise ValueError("Ledger reads require explicit column projections")
    from contextlib import nullcontext
    reserved = reserved_ledger_bulk_read_connection(resolved_path)
    native_reserved = getattr(reserved, "_native_reconcile_connection", reserved)
    maintenance_live = getattr(reserved, "require_reconcile_maintenance_live", None)
    if maintenance_live is not None:
        maintenance_live()
    with (
        ledger_query_work_scope(deadline_s=request.time_budget) if reserved is not None else nullcontext(),
        (nullcontext(native_reserved) if reserved is not None
         else _ledger_read_connection(path, request.time_budget)) as connection,
        (_reserved_ledger_evidence_read_owner(connection) if reserved is not None else nullcontext()),
        _ledger_sql_evidence_snapshot(connection),
    ):
        # Completeness and consumer evidence must share one SQLite snapshot;
        # a concurrent writer cannot insert an incomplete row between them.
        for required_table in request.required_tables:
            if connection.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
                    (required_table,)).fetchone()[0] == 0:
                raise LedgerReadTableAbsent(f"Ledger read table absent: {required_table}")
        unfinished = _read_unfinished_call_exposure(connection)
        set_aside = bool(unfinished.count) and not request.include_unfinished
        index_sql = _optional_call_intent_index_sql(connection, request.sql)
        call_index_name = (LEDGER_CALL_INTENT_READ_INDEX_NAME
                           if f" FROM {LEDGER_CALLS_TABLE} INDEXED BY {LEDGER_CALL_INTENT_READ_INDEX_NAME}" in index_sql
                           else None)
        _shadow_evidence_tables(connection, set_aside, call_index_name)
        if unfinished.count and unfinished_callback is not None:
            unfinished_callback(unfinished)
        if request_builder is not None:
            request = request_builder(connection)
        if reserved is None:
            connection.execute("PRAGMA query_only=ON")
        cursor = connection.execute(_optional_call_intent_index_sql(connection, request.sql), request.parameters)
        if snapshot_callback is not None:
            snapshot_callback(connection)
        columns = tuple(item[0] for item in cursor.description)
        yield from _consume_ledger_sql_cursor(cursor, columns, request, streaming)

    if maintenance_live is not None:
        maintenance_live()


def _consume_ledger_sql_cursor(cursor, columns, request, streaming):
    """Consume all streaming pages or enforce the bounded reader's overflow probe."""
    try:
        if streaming:
            while page := cursor.fetchmany(request.row_cap):
                yield from (LedgerReadRow(columns, tuple(row)) for row in page)
        else:
            rows = cursor.fetchmany(request.row_cap + LEDGER_READ_OVERFLOW_PROBE_ROW_COUNT)
            if request.discard_overflow_probe and len(rows) > request.row_cap:
                rows = rows[:-LEDGER_READ_OVERFLOW_PROBE_ROW_COUNT]
            if len(rows) > request.row_cap:
                raise LedgerReadTooLarge(request.row_cap, len(rows))
            yield from (LedgerReadRow(columns, tuple(row)) for row in rows)
    finally:
        cursor.close()


def read_recorded_call_total(path=None, *, time_budget=DEFAULT_LEDGER_READ_TIME_BUDGET_S,
                             allow_unsettled=False):
    """Return raw SUM(calls.cost), never countable billed spend or an unknown zero.

    Missing/unreadable/locked/corrupt ledgers and missing schema raise
    LedgerReadError. Consumers may explicitly catch that and choose zero or None.
    Unfinished calls have no measured cost, so they are left out of the sum and carried beside it
    (unfinished_exposure_of). allow_unsettled is accepted for compatibility: such calls no longer refuse the read.
    """
    try:
        with _ledger_read_connection(path, time_budget=time_budget) as recorded_connection:
            available = {column[1] for column in recorded_connection.execute("PRAGMA table_info(calls)")}
            unfinished = _read_unfinished_call_exposure(recorded_connection)
            recorded_cost_column = _prefer_nano_else_legacy_column(
                available, CALL_COST_NANO_COLUMN, CALL_COST_COLUMN)
            recorded_total_sql = (RECORDED_CALL_NANO_TOTAL_SQL
                                  if recorded_cost_column == CALL_COST_NANO_COLUMN
                                  else RECORDED_CALL_LEGACY_TOTAL_SQL)
            if unfinished.count:
                recorded_total_sql += " WHERE settlement_complete IS NOT 0"
            recorded_total = recorded_connection.execute(recorded_total_sql).fetchone()[0]
    except config.LedgerConnectionLimitError as exc:
        raise LedgerReadOpenError(f"Recorded-call total connection admission refused: {exc}") from exc
    recorded_total = float(recorded_total)
    return attach_unfinished_exposure(recorded_total, unfinished) if unfinished.count else recorded_total


INTENT_STAGED_RUN_ROW_LIMIT = 20
INTENT_STAGED_REALTIME_KIND = "realtime"
INTENT_ROUTING_CALL_COLUMNS = (
    "intent", "executor", "cost", "in_tok", "out_tok", "latency", "finish", "kind",
    "disposition", "fell_from", "redirect_reason", "requested_model", "served_model",
    "prompt_hash", "resolved_lane",
)


def _consumer_calls_columns(connection):
    """Probe the actual snapshot schema before projecting optional call measures."""
    return {column[1] for column in connection.execute("PRAGMA table_info(calls)")}


def _consumer_call_measure_sum(column, available, *, predicate=None):
    if column not in available:
        return "NULL"
    expression = f"SUM(COALESCE({column},0))"
    return expression if predicate is None else f"SUM(CASE WHEN {predicate} THEN {column} END)"


def _consumer_read_rows(connection, sql, parameters):
    cursor = connection.execute(sql, parameters)
    columns = tuple(description[0] for description in cursor.description)
    return tuple(LedgerReadRow(columns, tuple(row)) for row in cursor)


def read_intent_day_token_costs(intent_prefix, since_day=None, path=None):
    """Read daily intent call tokens and cost, retaining unknown measures as NULL."""
    from spendguard.store.money_ledger.ledger import validate_ledger_date_bounds
    from .call_time_disclosure import CALL_TIME_DAY_GRANULARITY
    validate_ledger_date_bounds(since=since_day)
    since_day = normalize_ledger_time_bound(since_day, "since_day")
    require_ledger_time_bound(since_day, "since_day")
    fragment, bound_params = ledger_nullable_call_time_predicate("ts", since_day)
    with _ledger_read_connection(path) as connection:
        available = _consumer_calls_columns(connection)
        measures = {name: _consumer_call_measure_sum(column, available)
                    for name, column in (("in_tok", "in_tok"), ("out_tok", "out_tok"),
                                         ("cost", "cost"))}
        measures["cost"] = "SUM(cost)" if "cost" in available else "NULL"
        priced = "COUNT(cost)=COUNT(*)" if "cost" in available else "NULL"
        status = "CASE WHEN COUNT(cost)=COUNT(*) THEN 'priced' ELSE 'unknown' END" \
            if "cost" in available else "'unknown'"
        return _attach_ledger_direct_call_time_disclosure(_consumer_read_rows(connection, f"""
            SELECT substr(ts,1,10) AS day, intent, COUNT(*) AS n,
                   {measures['in_tok']} AS in_tok, {measures['out_tok']} AS out_tok,
                   {measures['cost']} AS cost, {priced} AS priced, {status} AS cost_status
            FROM calls WHERE {fragment} AND intent LIKE ?
            GROUP BY substr(ts,1,10), intent ORDER BY day, intent
        """, (*bound_params, intent_prefix)), connection, "since_day", ">=", _applied_call_time_bound(since_day), bind_ledger_time_bound,
            granularity=CALL_TIME_DAY_GRANULARITY)


def read_intent_routing_calls(intent_prefix, since=None, path=None):
    """Read routing evidence for every matching call with NULL for absent columns."""
    since = normalize_ledger_time_bound(since, "since")
    require_ledger_time_bound(since, "since")
    fragment, bound_params = ledger_nullable_call_time_predicate("ts", since)
    with _ledger_read_connection(path) as connection:
        available = _consumer_calls_columns(connection)
        projections = ", ".join(f'{column if column in available else "NULL"} AS {column}'
                                for column in INTENT_ROUTING_CALL_COLUMNS)
        cost_status = "CASE WHEN cost IS NULL THEN 'unknown' ELSE 'priced' END" \
            if "cost" in available else "'unknown'"
        return _attach_ledger_direct_call_time_disclosure(_consumer_read_rows(connection, f"""
            SELECT {projections}, {cost_status} AS cost_status
            FROM calls WHERE {fragment} AND intent LIKE ? ORDER BY ts, rowid
        """, (*bound_params, intent_prefix)), connection, "since", ">=", _applied_call_time_bound(since), bind_ledger_time_bound)


def read_intent_day_model_billed_split(intent_prefix, since=None, path=None):
    """Read billed calls and zero-cost token delivery by intent, day and model."""
    since = normalize_ledger_time_bound(since, "since")
    require_ledger_time_bound(since, "since")
    fragment, bound_params = ledger_nullable_call_time_predicate("ts", since)
    with _ledger_read_connection(path) as connection:
        available = _consumer_calls_columns(connection)
        cost = "SUM(cost)" if "cost" in available else "NULL"
        billed = "SUM(CASE WHEN cost>0 THEN 1 ELSE 0 END)" if "cost" in available else "NULL"
        free_in = _consumer_call_measure_sum("in_tok", available,
                                             predicate="cost=0") if "cost" in available else "NULL"
        free_out = _consumer_call_measure_sum("out_tok", available,
                                              predicate="cost=0") if "cost" in available else "NULL"
        status = "CASE WHEN COUNT(cost)=COUNT(*) THEN 'priced' ELSE 'unknown' END" \
            if "cost" in available else "'unknown'"
        return _attach_ledger_direct_call_time_disclosure(_consumer_read_rows(connection, f"""
            SELECT intent, substr(ts,1,10) AS day, model, COUNT(*) AS n,
                   {cost} AS cost, {billed} AS billed_count,
                   {free_in} AS free_in_tok, {free_out} AS free_out_tok,
                   {status} AS cost_status
            FROM calls WHERE intent LIKE ? AND {fragment}
            GROUP BY intent, substr(ts,1,10), model ORDER BY intent, day, model
        """, (intent_prefix, *bound_params)), connection, "since", ">=", _applied_call_time_bound(since), bind_ledger_time_bound)


def read_gate_eval_history(intent=None, signature=None, path=None):
    """Read recorded gate evaluations, optionally scoped by exact intent and signature."""
    conditions, parameters = [], []
    for column, value in (("intent", intent), ("signature", signature)):
        if value is not None:
            conditions.append(f"{column}=?")
            parameters.append(value)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    with _ledger_read_connection(path) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                  ("gate_eval_history",)).fetchone():
            return []
        history_columns = {row[1] for row in connection.execute("PRAGMA table_xinfo(gate_eval_history)")}
        history_order = "timestamp_utc_ms" if "timestamp_utc_ms" in history_columns else "timestamp"
        return _consumer_read_rows(connection, "SELECT intent,signature,judge_model,bar,status,score,cause,"
                                   "n_sampled,n_judged,n_excluded,timestamp FROM gate_eval_history"
                                   + where + " ORDER BY " + history_order + ", id", parameters)


def read_intent_staged_run_evidence(intent, cap, path=None):
    """Read bounded staged batches and realtime calls for one literal intent."""
    with _ledger_read_connection(path) as connection:
        connection.execute("BEGIN")
        batch_rows = _consumer_read_rows(connection, """
            SELECT n_rows, submitted_ts FROM batch_jobs
            WHERE intent=? AND n_rows>0 AND n_rows<=?
            ORDER BY submitted_ts DESC LIMIT ?
        """, (intent, cap, INTENT_STAGED_RUN_ROW_LIMIT))
        realtime_count, realtime_last_ts = connection.execute("""
            SELECT COUNT(*), MAX(ts) FROM calls WHERE intent=? AND kind=?
        """, (intent, INTENT_STAGED_REALTIME_KIND)).fetchone()
    return {"batch_rows": batch_rows, "realtime_count": realtime_count,
            "realtime_last_ts": realtime_last_ts}


def read_spend_since(since, project=None, conv=None, *, deadline_s=config.LEDGER_QUERY_DEADLINE_S):
    """Return complete countable workload spend from a bounded read-only snapshot.

    Optional project and conversation scopes retain budget.resolve_spent_since semantics;
    no write-ledger initialization or migration is performed.
    """
    import spendguard.manage.admission.admission_accessors as budget
    try:
        return budget.resolve_spent_since(since, project=project, conv=conv,
                                  deadline_s=deadline_s, read_only=True)
    except config.LedgerConnectionLimitError as exc:
        raise LedgerReadOpenError(f"Spend snapshot connection admission refused: {exc}") from exc


def read_conversation_spend_since(since, conv, *, deadline_s=config.LEDGER_QUERY_DEADLINE_S):
    """Thin in-process name for the existing countable conversation aggregate."""
    import spendguard.manage.admission.admission_accessors as budget
    try:
        return budget.resolve_spent_since(since, conv=conv, deadline_s=deadline_s)
    except config.LedgerConnectionLimitError as exc:
        raise LedgerReadOpenError(f"Conversation spend connection admission refused: {exc}") from exc


def read_filtered_ledger_count(table=LEDGER_EVENTS_TABLE, since=None, until=None, where=None, path=None):
    """Count matching records; day rows retain legacy text ordering, identical for numbers and equivalent ISO-second strings."""
    since = normalize_ledger_time_bound(since, "since")
    until = normalize_ledger_time_bound(until, "until", "<=")
    if table not in LEDGER_READ_ALLOWED_TABLES:
        raise ValueError(f"Unsupported ledger table {table!r}")
    columns = SPEND_EVENT_READ_COLUMNS if table == LEDGER_EVENTS_TABLE else RECENT_CALL_READ_COLUMNS
    time_column = "day" if table == LEDGER_EVENTS_TABLE else "ts"
    predicates, parameters = [], []
    for operator, value in ((">=", since), ("<=", until)):
        if ledger_time_bound_constrains(value):
            fragment, bound_params = ledger_table_time_predicate(table, time_column, value, operator)
            predicates.append(fragment)
            parameters.extend(bound_params)
    for column, value in (where or {}).items():
        if column not in columns:
            raise ValueError(f"Unknown ledger count filter {column!r}")
        predicates.append(f"{column} = ?")
        parameters.append(value)
    request = LedgerReadRequest(table=table, columns=columns,
        where_sql=" AND ".join(predicates), parameters=tuple(parameters))
    if table == LEDGER_CALLS_TABLE:
        return read_ledger_count(request, path, call_time_bounds=(("since", ">=", since), ("until", "<=", until if ledger_time_bound_constrains(until) else None)))
    return _attach_corpus_call_time_disclosure(read_ledger_count(request, path), None, ())


def _ledger_request_sql(request):
    if request.table not in LEDGER_READ_ALLOWED_TABLES:
        raise ValueError(f"Unsupported ledger table {request.table!r}")
    sql = f"SELECT {', '.join(request.columns)} FROM {request.table}"
    if request.index_name is not None:
        if request.table != LEDGER_CALLS_TABLE or request.index_name != LEDGER_CALL_INTENT_READ_INDEX_NAME:
            raise ValueError(f"Unsupported ledger read index {request.index_name!r}")
        sql += f" INDEXED BY {request.index_name}"
    if request.where_sql:
        sql += " WHERE " + request.where_sql
    if request.group_by:
        sql += " GROUP BY " + ", ".join(request.group_by)
    if request.order_by:
        sql += " ORDER BY " + ", ".join(request.order_by)
    return sql


def read_ledger_rows(request: LedgerReadRequest, path=None) -> tuple[LedgerReadRow, ...]:
    return read_ledger_sql(LedgerSQLReadRequest(_ledger_request_sql(request), request.parameters, request.row_cap,
                                             request.time_budget, include_unfinished=request.include_unfinished), path)


def _bind_call_disclosure_bound(bound):
    from .call_time_disclosure import CALL_TIME_NULL_BOUND
    return bound if bound == CALL_TIME_NULL_BOUND else bind_ledger_time_bound(bound)


def _read_call_sql_with_disclosure(request, path, bounds, project=tuple, *, bound_texts=None):
    from .call_time_disclosure import attach_call_time_disclosure, build_call_time_disclosure
    disclosures = []
    bound_texts = {} if bound_texts is None else bound_texts
    bounds = tuple((item[0], item[1], bound_texts[item[0]] if item[0] in bound_texts
                    else _bind_call_disclosure_bound(item[2]), *item[3:])
                   for item in bounds if item[2] is not None)
    unfinished = []
    rows = tuple(_iterate_ledger_sql(request, path, streaming=False, unfinished_callback=unfinished.append,
        snapshot_callback=lambda connection: disclosures.append(build_call_time_disclosure(connection, bounds))))
    result = attach_call_time_disclosure(project(rows), disclosures[0])
    return attach_unfinished_exposure(result, unfinished[0]) if unfinished else result


def _null_absent_consumption_columns(request, path):
    """The same request, readable on a ledger that no call has been written to since the upgrade. A read never
    migrates the ledger, so the whole-prompt consumption columns it does not have yet read as NULL."""
    if not set(PROMPT_CONSUMPTION_CALL_COLUMNS) & set(request.columns):
        return request
    schema = read_ledger_sql(LedgerSQLReadRequest(COST_INTEGRITY_SCHEMA_SQL, (request.table,)), path)
    absent = set(PROMPT_CONSUMPTION_CALL_COLUMNS) - {row["name"] for row in schema}
    return replace(request, columns=tuple(
        f"NULL AS {column}" if column in absent else column for column in request.columns))


def _read_call_rows_with_disclosure(request, path, bounds, project=tuple, *, bound_texts=None):
    request = _null_absent_consumption_columns(request, path)
    sql_request = LedgerSQLReadRequest(_ledger_request_sql(request), request.parameters, request.row_cap,
                                       request.time_budget, include_unfinished=request.include_unfinished)
    return _read_call_sql_with_disclosure(sql_request, path, bounds, project, bound_texts=bound_texts)


def _stream_call_rows_with_disclosure(request, path, bounds):
    from .call_time_disclosure import CallTimeDisclosedIterator, build_call_time_disclosure
    bounds = tuple((item[0], item[1], _bind_call_disclosure_bound(item[2]), *item[3:])
                   for item in bounds if item[2] is not None)
    sql_request = LedgerSQLReadRequest(_ledger_request_sql(request), request.parameters,
                                       request.row_cap, request.time_budget)
    disclosed_rows = CallTimeDisclosedIterator(lambda attach: _iterate_ledger_sql(
        sql_request, path, streaming=True,
        unfinished_callback=lambda left_out: disclosed_rows.set_unfinished_exposure(left_out),
        snapshot_callback=lambda connection: attach(build_call_time_disclosure(connection, bounds))))
    return disclosed_rows


def stream_ledger_rows(request: LedgerReadRequest, path=None):
    """Stream a structured ledger request without materializing its complete result."""
    yield from stream_ledger_sql(LedgerSQLReadRequest(_ledger_request_sql(request), request.parameters,
                                                       request.row_cap, request.time_budget), path)


def stream_decision_aggregate_records(columns, since=None):
    """Read the complete decision evidence, or no rows for an absent ledger/table."""
    since = normalize_ledger_time_bound(since, "since")
    if not Path(config.db_path()).exists() or not ledger_read_table_exists("decisions"):
        return
    where = "WHERE day >= ?" if since is not None and since != "" else ""
    parameters = (bind_ledger_time_bound(since),) if since is not None and since != "" else ()
    request = LedgerSQLReadRequest(
        sql=f"SELECT {','.join(columns)} FROM decisions {where} ORDER BY ts DESC",
        parameters=parameters, required_tables=("decisions",))
    yield from stream_ledger_sql(request)


def stream_decision_aggregate_dicts(since=None, *, columns):
    """Expose decision evidence as dictionaries to aggregate consumers."""
    for row in stream_decision_aggregate_records(columns, since):
        yield dict(zip(columns, row.values))


def read_ledger_count(request: LedgerReadRequest | None = None, path=None, *, call_time_bounds=None) -> int:
    request = request if request is not None else LedgerReadRequest()
    sql = "SELECT COUNT(*) AS total FROM (" + _ledger_request_sql(request) + ")"
    # An unfinished call is still a call: counting rows needs no cost.
    if call_time_bounds is not None:
        return _read_call_sql_with_disclosure(LedgerSQLReadRequest(sql, request.parameters,
            time_budget=request.time_budget, include_unfinished=True), path, call_time_bounds,
            lambda rows: int(rows[0]["total"]))
    result = read_ledger_sql(LedgerSQLReadRequest(sql, request.parameters, time_budget=request.time_budget,
                                               include_unfinished=True), path)
    return int(result[0]["total"])


def read_spend_events(since=None, until=None, where=None, category_column=None, limit=None, path=None):
    from ...ledger import USD_COLS, validate_ledger_date_bounds
    validate_ledger_date_bounds(since, until)
    predicates, parameters = [], []
    for column, operator, value in (("day", ">=", since), ("day", "<=", until)):
        if value is not None:
            predicates.append(f"{column} {operator} ?")
            parameters.append(value)
    for column, value in (where or {}).items():
        if column not in SPEND_EVENT_READ_COLUMNS:
            raise ValueError(f"Unknown ledger filter column {column!r}")
        predicates.append(f"{column} = ?")
        parameters.append(value)
    if category_column is not None:
        if category_column not in USD_COLS:
            raise ValueError(f"Unknown ledger category column {category_column!r}")
        predicates.append(f"{category_column} IS NOT NULL")
    request = LedgerReadRequest(where_sql=" AND ".join(predicates), parameters=tuple(parameters),
                                order_by=("day", "id"),
                                row_cap=limit if limit is not None else config.LEDGER_READ_ROW_CAP)
    return read_ledger_rows(request, path)


def _mark_unfinished_call_rows(rows, unfinished):
    """Mark each unfinished call and give its upper bound as an estimate; its measured cost stays unknown."""
    marked = {call["id"]: call for call in unfinished.calls}
    added = ("unfinished", "estimated_usd", "estimate_source")
    return tuple(LedgerReadRow(row.columns + added, row.values + tuple(marked[row["id"]][name] for name in added))
                 if row["id"] in marked else row for row in rows)


def read_ledger_event(event_id, path=None, table=LEDGER_EVENTS_TABLE):
    if table not in (LEDGER_EVENTS_TABLE, LEDGER_CALLS_TABLE):
        raise ValueError(f"Unsupported event table {table!r}")
    columns = RECENT_CALL_READ_COLUMNS if table == LEDGER_CALLS_TABLE else SPEND_EVENT_READ_COLUMNS
    rows = read_ledger_rows(_null_absent_consumption_columns(
        LedgerReadRequest(table, columns, where_sql="id = ?", parameters=(event_id,), include_unfinished=True), path),
        path)
    if table == LEDGER_CALLS_TABLE:
        rows = _mark_unfinished_call_rows(
            rows, unfinished_exposure_of(rows).matching(lambda call: call["id"] == event_id))
    return rows[0] if rows else None


def read_recent_calls(since=None, until=None, where=None, limit=None, path=None):
    from .call_time_boundary import ledger_recent_call_time_seek_predicate
    since = normalize_ledger_time_bound(since, "since")
    until = normalize_ledger_time_bound(until, "until", "<=")
    since_text = bind_ledger_time_bound(since)
    predicates, parameters = [], []
    if since is not None:
        seek_fragment, seek_params = ledger_recent_call_time_seek_predicate("ts", since_text)
        predicates.append(seek_fragment)
        parameters.extend(seek_params)
        fragment, bound_params = ledger_nullable_call_time_predicate("ts", since, ">=", bound_text=since_text)
        predicates.append(fragment)
        parameters.extend(bound_params)
    if ledger_time_bound_constrains(until):
        fragment, bound_params = ledger_nullable_call_time_predicate("ts", until, "<=")
        predicates.append(fragment)
        parameters.extend(bound_params)
    for column, value in (where or {}).items():
        if column not in RECENT_CALL_READ_COLUMNS:
            raise ValueError(f"Unknown call filter column {column!r}")
        predicates.append(f"{column} = ?")
        parameters.append(value)
    rows = _read_call_rows_with_disclosure(LedgerReadRequest(LEDGER_CALLS_TABLE, RECENT_CALL_READ_COLUMNS,
        " AND ".join(predicates), tuple(parameters), ("ts DESC", "id"),
        row_cap=limit if limit is not None else config.LEDGER_READ_ROW_CAP, include_unfinished=True), path,
        (("since", ">=", since), ("until", "<=", until if ledger_time_bound_constrains(until) else None)), bound_texts={"since": since_text})
    returned = {row["id"] for row in rows}
    unfinished = unfinished_exposure_of(rows).matching(lambda call: call["id"] in returned)
    if not unfinished.count:
        return rows
    marked = type(rows)(_mark_unfinished_call_rows(rows, unfinished))
    vars(marked).update(vars(rows))                      # keep the evidence the read itself attached
    return attach_unfinished_exposure(marked, unfinished)


def read_spend_aggregates(group_by=("provider", "day"), since=None, until=None, path=None):
    """Aggregate day rows with legacy text ordering, identical for numbers and equivalent ISO-second strings."""
    since = normalize_ledger_time_bound(since, "since")
    until = normalize_ledger_time_bound(until, "until", "<=")
    from ...ledger import NON_BILLED_FAILURE_KIND, SPEND_EVENT_NANO_COLUMNS, USD_COLS, spend_event_nano_sum_to_decimal
    dimensions = tuple(group_by)
    if dimensions not in LEDGER_READ_AGGREGATE_DIMENSIONS:
        raise ValueError(f"Unsupported ledger aggregate dimensions {dimensions!r}")
    predicates, parameters = [], []
    for operator, value in ((">=", since), ("<=", until)):
        if ledger_time_bound_constrains(value):
            predicates.append(f"day {operator} ?")
            parameters.append(bind_ledger_time_bound(value))
    schema_rows = read_ledger_sql(LedgerSQLReadRequest(COST_INTEGRITY_SCHEMA_SQL, (LEDGER_EVENTS_TABLE,)), path)
    available = {row["name"] for row in schema_rows}
    expressions = []
    for column in USD_COLS:
        nano_column = SPEND_EVENT_NANO_COLUMNS[column]
        selected = _prefer_nano_else_legacy_column(available, nano_column, column)
        legacy_nano = f"{column}*{NANO_USD_PER_USD}"
        expression = f"COALESCE({selected},{legacy_nano})" if selected == nano_column else legacy_nano
        expressions.append(f"SUM({expression}) AS {column}")
    charge_event_count = ("SUM(CASE WHEN "
                          f"COALESCE(cost_type,'') != '{NON_BILLED_FAILURE_KIND}' THEN 1 ELSE 0 END) AS n")
    projections = dimensions + tuple(expressions) + (charge_event_count,)
    rows = read_ledger_rows(LedgerReadRequest(columns=projections, where_sql=" AND ".join(predicates),
        parameters=tuple(parameters), group_by=dimensions, order_by=dimensions), path)
    money_start = len(dimensions)
    return tuple(LedgerReadRow(row.columns, row.values[:money_start] + tuple(
        (Decimal(str(value)) / NANO_USD_PER_USD if isinstance(value, float)
         else spend_event_nano_sum_to_decimal(value))
        for value in row.values[money_start:money_start + len(USD_COLS)]) + row.values[-1:]) for row in rows)


def read_advisor_evidence(as_of=None, intent=None, path=None, *, _stream=False):
    from .call_time_disclosure import CALL_TIME_DAY_GRANULARITY
    as_of = normalize_ledger_time_bound(as_of, "as_of", "<=")
    predicates = ["(intent IS NULL OR intent NOT LIKE ?)"]
    parameters = [ADVISOR_INTERNAL_INTENT_PATTERN]
    if ledger_time_bound_constrains(as_of):
        predicates.append("substr(ts,1,10) <= ?")
        parameters.append(bind_ledger_time_bound(as_of))
    if intent is not None:
        predicates.append("intent=?")
        parameters.append(intent)
    request = LedgerReadRequest(LEDGER_CALLS_TABLE, ADVISOR_EVIDENCE_COLUMNS,
        " AND ".join(predicates), tuple(parameters), order_by=("rowid",))
    bounds = (("as_of", "<=", as_of if ledger_time_bound_constrains(as_of) else None, CALL_TIME_DAY_GRANULARITY),)
    if _stream:
        return _stream_call_rows_with_disclosure(request, path, bounds)
    return _read_call_rows_with_disclosure(request, path, bounds)


def stream_advisor_evidence(as_of=None, intent=None, path=None):
    return read_advisor_evidence(as_of=as_of, intent=intent, path=path, _stream=True)


def read_invoice_overage_months(path=None):
    return read_ledger_sql(LedgerSQLReadRequest(INVOICE_OVERAGE_MONTH_SQL,
        (INVOICE_OVERAGE_SOURCE, INVOICE_OVERAGE_INTENT_PATTERN)), path)


def _substitute_ledger_boundary_token(sql, token, fragment):
    """Fail closed if the SQL template no longer has exactly one boundary slot."""
    if sql.count(token) != LEDGER_SQL_BOUNDARY_TOKEN_COUNT:
        raise ValueError(f"Expected one SQL boundary token: {token}")
    return sql.replace(token, fragment)


def read_cost_integrity_buckets(since_days, path=None):
    """Expose disjoint fresh-input/read/write axes; incomplete legacy buckets retain NULL, never zero.

    Reads do not migrate old ledgers. COUNT(column) prevents SUM from hiding partially missing cache evidence.
    """
    schema = read_ledger_sql(LedgerSQLReadRequest(COST_INTEGRITY_SCHEMA_SQL, (LEDGER_CALLS_TABLE,)), path)
    available = {row["name"] for row in schema}
    projections = tuple(
        f"CASE WHEN COUNT({column})=COUNT(*) THEN SUM({column}) END" if column in available else "NULL"
        for column in COST_INTEGRITY_CACHE_COLUMNS)
    rate_projections = tuple(
        f"CASE WHEN COUNT({column})=COUNT(*) THEN MIN({column}) END" if column in available else "NULL"
        for column in COST_INTEGRITY_RATE_COLUMNS)
    # Split calls.in_tok follows pricing's API: reads are included, writes are separate.
    # Preserve total input for incomplete legacy buckets so their best-effort ceiling stays unchanged.
    read_column = COST_INTEGRITY_CACHE_COLUMNS[0]
    complete_split = " AND ".join(f"COUNT({column})=COUNT(*)" for column in COST_INTEGRITY_CACHE_COLUMNS)
    input_projection = (f"CASE WHEN COUNT(in_tok)<>COUNT(*) THEN NULL WHEN {complete_split} "
                        f"THEN SUM(in_tok-{read_column}) ELSE SUM(in_tok) END"
                        if all(column in available for column in COST_INTEGRITY_CACHE_COLUMNS) else "SUM(in_tok)")
    completeness_group = (",(" + " AND ".join(f"{column} IS NOT NULL" for column in COST_INTEGRITY_CACHE_COLUMNS)
                          + ")" if all(column in available for column in COST_INTEGRITY_CACHE_COLUMNS) else "")
    if all(column in available for column in COST_INTEGRITY_RATE_COLUMNS):
        completeness_group += "," + ",".join(COST_INTEGRITY_RATE_COLUMNS)
    sql = COST_INTEGRITY_BUCKET_SQL.format(input_projection=input_projection, cache_read_projection=projections[0],
                                          cache_write_projection=projections[1],
                                          rate_in_projection=rate_projections[0],
                                          rate_out_projection=rate_projections[1],
                                          cache_read_rate_projection=rate_projections[2],
                                          cache_write_rate_projection=rate_projections[3],
                                          cache_completeness_group=completeness_group)
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=int(since_days))
    bound = normalize_ledger_time_bound(cutoff.isoformat(timespec="seconds"), "cutoff")
    fragment, bound_params = ledger_time_boundary_predicate("ts", bound)
    return _read_call_sql_with_disclosure(LedgerSQLReadRequest(
        _substitute_ledger_boundary_token(sql, COST_INTEGRITY_TIME_BOUNDARY_TOKEN, fragment), bound_params), path,
        (("since_days", ">=", bound),))


def read_receipt_lane_activity(since, path=None):
    since = normalize_ledger_time_bound(since, "since")
    require_ledger_time_bound(since, "since")
    fragment, bound_params = ledger_nullable_call_time_predicate("ts", since)
    return _read_call_sql_with_disclosure(LedgerSQLReadRequest(_substitute_ledger_boundary_token(
        RECEIPT_LANE_ACTIVITY_SQL, RECEIPT_LANE_TIME_BOUNDARY_TOKEN, fragment), bound_params), path,
        (("since", ">=", _applied_call_time_bound(since)),))


def read_receipt_truncation_groups(since, path=None):
    since = normalize_ledger_time_bound(since, "since")
    require_ledger_time_bound(since, "since")
    fragment, bound_params = ledger_nullable_call_time_predicate("ts", since)
    return _read_call_sql_with_disclosure(LedgerSQLReadRequest(_substitute_ledger_boundary_token(
        RECEIPT_TRUNCATION_GROUPS_SQL, RECEIPT_TRUNCATION_TIME_BOUNDARY_TOKEN, fragment), bound_params), path,
        (("since", ">=", _applied_call_time_bound(since)),))


def read_cc_spend_overview(path=None):
    schema_rows = read_ledger_sql(LedgerSQLReadRequest(COST_INTEGRITY_SCHEMA_SQL, (LEDGER_EVENTS_TABLE,)), path)
    overview_available_columns = {row["name"] for row in schema_rows}
    overview_est_column = _prefer_nano_else_legacy_column(
        overview_available_columns, CC_ESTIMATE_NANO_COLUMN, CC_ESTIMATE_LEGACY_COLUMN)
    overview_est_value = overview_est_column
    if overview_est_column == CC_ESTIMATE_NANO_COLUMN:
        overview_est_value = f"{overview_est_column}/{NANO_USD_PER_USD}.0"
        if CC_ESTIMATE_LEGACY_COLUMN in overview_available_columns:
            overview_est_value = f"COALESCE({overview_est_value},{CC_ESTIMATE_LEGACY_COLUMN})"
    overview_substitutions = dict(_SPEND_EVENT_SQL_SUBSTITUTIONS, est_value=overview_est_value)
    overview_sql = _CC_SPEND_OVERVIEW_SQL_TEMPLATE.format(**overview_substitutions)
    return read_ledger_sql(LedgerSQLReadRequest(overview_sql), path)[0]


def read_cc_top_conversations(limit=None, path=None):
    row_cap = limit if limit is not None else config.LEDGER_READ_ROW_CAP
    return read_ledger_sql(LedgerSQLReadRequest(
        CC_TOP_CONVERSATIONS_SQL, row_cap=row_cap, discard_overflow_probe=True), path)


def read_cc_conversation_cost(conv, path=None):
    return read_ledger_sql(LedgerSQLReadRequest(CC_CONVERSATION_COST_SQL, (conv,)), path)[0]


def read_recorded_call_intents(min_calls, limit, path=None):
    return read_ledger_sql(LedgerSQLReadRequest(CALL_INTENTS_SQL, (int(min_calls),), row_cap=int(limit),
                                                include_unfinished=True), path)


def read_call_max_rowid(path=None):
    return int(read_ledger_sql(LedgerSQLReadRequest(CALL_MAX_ROWID_SQL, include_unfinished=True), path)[0][0])


def read_call_flow(since_rowid=0, chain=None, path=None):
    where = "rowid > ?" + (" AND chain=?" if chain else "")
    parameters = (int(since_rowid or 0),) + ((chain,) if chain else ())
    rows = read_ledger_rows(LedgerReadRequest(LEDGER_CALLS_TABLE, CALL_FLOW_COLUMNS, where, parameters), path)
    unfinished = unfinished_exposure_of(rows).matching(
        lambda call: call["rowid"] > parameters[0] and (not chain or call["chain"] == chain))
    return attach_unfinished_exposure(rows[0], unfinished) if unfinished.count else rows[0]


def read_call_intent_cost(intent, since, path=None):
    since = normalize_ledger_time_bound(since, "since")
    require_ledger_time_bound(since, "since")
    fragment, bound_params = ledger_nullable_call_time_predicate("ts", since)
    return _read_call_rows_with_disclosure(LedgerReadRequest(LEDGER_CALLS_TABLE, READ_CALL_INTENT_COST_COLUMNS,
        "intent=? AND " + fragment, (intent, *bound_params)), path, (("since", ">=", _applied_call_time_bound(since)),),
        lambda rows: rows[0][0])


def read_call_cost_summary(intent=None, path=None):
    where = "(intent IS NULL OR intent NOT LIKE ?)" + (" AND intent=?" if intent else "")
    parameters = (ADVISOR_INTERNAL_INTENT_PATTERN,) + ((intent,) if intent else ())
    return read_ledger_rows(LedgerReadRequest(LEDGER_CALLS_TABLE, CALL_COST_COLUMNS, where, parameters,
        (f"SUM({CALL_COST_NANO_COLUMN}) DESC", "intent", "model"), ("intent", "model")), path)


def read_call_output_means(intent, call_class=None, origin_session=None, path=None):
    predicates = ["intent=?", "out_tok IS NOT NULL", "out_tok > 0", "suspect IS NULL"]
    parameters = [intent]
    for column, value in (("call_class", call_class), ("origin_session", origin_session)):
        if value is not None:
            predicates.append(f"{column}=?")
            parameters.append(value)
    columns = (CALL_EXECUTOR_EXPRESSION + " AS executor", CALL_MODEL_EXPRESSION + " AS model",
               "COALESCE(AVG(out_tok),0) AS avg_out", "COUNT(*) AS n")
    return read_ledger_rows(LedgerReadRequest(LEDGER_CALLS_TABLE, columns, " AND ".join(predicates),
        tuple(parameters), order_by=(CALL_EXECUTOR_EXPRESSION, "calls.model"),
        group_by=(CALL_EXECUTOR_EXPRESSION, "model"), index_name=LEDGER_CALL_INTENT_READ_INDEX_NAME), path)


def read_call_lane_outcomes(executor, since=None, call_class=None, path=None, *, explicit_subscription=False):
    since = normalize_ledger_time_bound(since, "since")
    predicates, parameters = ["COALESCE(NULLIF(executor,''), provider)=?"], [executor]
    if explicit_subscription:
        predicates = ["executor=?", "kind=?"]
        parameters = [executor, "subscription"]
    for column, operator, value in (("ts", ">=", since), ("call_class", "=", call_class)):
        if value is not None:
            fragment, bound_params = ledger_column_time_predicate(column, operator, value)
            predicates.append(fragment)
            parameters.extend(bound_params)
    columns = (CALL_MODEL_EXPRESSION + " AS model", CALL_OUTCOME_EXPRESSION + " AS outcome", "COUNT(*) AS n", "MAX(ts) AS last_ts")
    return _read_call_rows_with_disclosure(LedgerReadRequest(LEDGER_CALLS_TABLE, columns, " AND ".join(predicates),
        tuple(parameters), order_by=("model", "outcome"),
        group_by=(CALL_MODEL_EXPRESSION, CALL_OUTCOME_EXPRESSION), include_unfinished=True),
        path, (("since", ">=", since),))


def read_call_metered_intents(since, path=None):
    since = normalize_ledger_time_bound(since, "since")
    require_ledger_time_bound(since, "since")
    fragment, bound_params = ledger_nullable_call_time_predicate("ts", since)
    where = "cost > 0 AND " + fragment + " AND COALESCE(NULLIF(executor,''),'') IN ('','api') AND kind='realtime' AND (intent IS NULL OR intent NOT LIKE ?)"
    return _read_call_rows_with_disclosure(LedgerReadRequest(LEDGER_CALLS_TABLE, CALL_METERED_COLUMNS, where,
        (*bound_params, ADVISOR_INTERNAL_INTENT_PATTERN),
        (f"SUM({CALL_COST_NANO_COLUMN}) DESC", "intent", "model"), ("intent", "model")), path,
        (("since", ">=", _applied_call_time_bound(since)),))


def count_recent_call_tests(intent, since, kinds, model=None, path=None):
    since = normalize_ledger_time_bound(since, "since")
    require_ledger_time_bound(since, "since")
    fragment, bound_params = ledger_nullable_call_time_predicate("ts", since)
    where = "intent=? AND " + fragment + " AND kind IN (" + ",".join("?" for _ in kinds) + ")"
    parameters = (intent, *bound_params, *kinds)
    if model:
        where += " AND model=?"
        parameters += (model,)
    request = LedgerReadRequest(LEDGER_CALLS_TABLE, COUNT_RECENT_CALL_TESTS_COLUMNS, where, parameters)
    sql = "SELECT COUNT(*) AS total FROM (" + _ledger_request_sql(request) + ")"
    return _read_call_sql_with_disclosure(LedgerSQLReadRequest(sql, request.parameters,
        time_budget=request.time_budget, include_unfinished=True), path,
        (("since", ">=", _applied_call_time_bound(since)),), lambda rows: int(rows[0]["total"]))


def read_known_call_intents(include_internal=False, path=None, include_empty=False):
    where = "intent IS NOT NULL" + (" AND intent != ''" if not include_empty else "")
    parameters = ()
    if not include_internal:
        where += " AND intent NOT LIKE ?"
        parameters = (ADVISOR_INTERNAL_INTENT_PATTERN,)
    return read_ledger_rows(LedgerReadRequest(LEDGER_CALLS_TABLE, CALL_KNOWN_INTENT_COLUMN,
        where, parameters, order_by=("intent",), include_unfinished=True), path)


def read_lane_subscription_calls(since, valued, path=None, *, _stream=False):
    since = normalize_ledger_time_bound(since, "since")
    require_ledger_time_bound(since, "since")
    if not valued:
        if _stream:
            from .call_time_disclosure import empty_call_time_disclosed_stream
            return empty_call_time_disclosed_stream()
        from .call_time_disclosure import attach_call_time_disclosure, build_call_time_disclosure
        return attach_call_time_disclosure((), build_call_time_disclosure(None, ()))
    fragment, bound_params = ledger_nullable_call_time_predicate("ts", since)
    where = "kind='subscription' AND executor IN (" + ",".join("?" for _ in valued) + ") AND " + fragment
    request = LedgerReadRequest(LEDGER_CALLS_TABLE, LANE_SUBSCRIPTION_READ_COLUMNS,
        where, (*sorted(valued), *bound_params), order_by=("ts", "rowid"))
    if _stream:
        return _stream_call_rows_with_disclosure(request, path, (("since", ">=", _applied_call_time_bound(since)),))
    return _read_call_rows_with_disclosure(request, path, (("since", ">=", _applied_call_time_bound(since)),))


def stream_lane_subscription_calls(since, valued, path=None):
    return read_lane_subscription_calls(since=since, valued=valued, path=path, _stream=True)


def _read_lane_window_with_disclosure(modifier, where, parameters, columns, group_by, path, project):
    from ..call_corpus import resolve_call_timestamp_contract
    from .call_time_disclosure import attach_call_time_disclosure, build_call_time_disclosure
    disclosures = []
    placeholder = LedgerSQLReadRequest("SELECT 1", ())

    def build_lane_window_request(connection):
        shape = resolve_call_timestamp_contract().CALL_TIMESTAMP_INSTANT_SHAPE
        cutoff = connection.execute("SELECT strftime(?, 'now', ?)", (shape, modifier)).fetchone()[0]
        bound = normalize_ledger_time_bound(cutoff, "since")
        fragment, bound_params = ledger_time_boundary_predicate("ts", bound)
        request = LedgerReadRequest(LEDGER_CALLS_TABLE, columns, where + " AND " + fragment,
                                    (*parameters, *bound_params), order_by=group_by, group_by=group_by)
        disclosures.append(build_call_time_disclosure(connection, (("since", ">=", bound),)))
        return LedgerSQLReadRequest(_ledger_request_sql(request), request.parameters,
                                    request.row_cap, request.time_budget)

    rows = tuple(_iterate_ledger_sql(placeholder, path, streaming=False, request_builder=build_lane_window_request))
    return attach_call_time_disclosure(project(rows), disclosures[0])


def read_lane_recent_counts(hours, path=None):
    return _read_lane_window_with_disclosure(f"-{int(hours)} hours",
        "executor IS NOT NULL AND executor NOT IN ('', 'api')", (), READ_LANE_RECENT_COUNTS_COLUMNS,
        ("executor",), path, tuple)


def read_intent_model_usage(intent, path=None):
    return read_ledger_rows(LedgerReadRequest(LEDGER_CALLS_TABLE, READ_INTENT_MODEL_USAGE_COLUMNS,
        "intent=? AND model IS NOT NULL", (intent,), order_by=("n DESC", "model"), group_by=("model",)), path)


def read_bakeoff_measurements(intent, path=None, *, _stream=False):
    return (stream_ledger_rows if _stream else read_ledger_rows)(LedgerReadRequest(LEDGER_CALLS_TABLE, READ_BAKEOFF_MEASUREMENTS_COLUMNS,
        "caller='bakeoff' AND intent IS ? AND quality IS NOT NULL", (intent,), order_by=("rowid",)), path)


def stream_bakeoff_measurements(intent, path=None):
    return read_bakeoff_measurements(intent=intent, path=path, _stream=True)


def read_lane_fallback_costs(since=None, path=None):
    since = normalize_ledger_time_bound(since, "since")
    fragment, bound_params = ledger_optional_call_time_predicate("ts", since)
    where = "fell_from IS NOT NULL AND fell_from != ''" + fragment
    return _read_call_rows_with_disclosure(LedgerReadRequest(LEDGER_CALLS_TABLE,
        READ_LANE_FALLBACK_COSTS_COLUMNS, where,
        bound_params, order_by=("cost DESC", "fell_from"), group_by=("fell_from",)), path,
        (("since", ">=", since if since != "" else None),))


def read_lane_token_metrics(lane, path=None):
    return read_ledger_rows(LedgerReadRequest(LEDGER_CALLS_TABLE, LANE_TOKEN_METRIC_COLUMNS,
        "executor=?", (lane,)), path)[0]


def read_lane_cumulative_tokens(path=None):
    return read_ledger_rows(LedgerReadRequest(LEDGER_CALLS_TABLE,
        READ_LANE_CUMULATIVE_TOKENS_COLUMNS,
        "executor IS NOT NULL AND executor NOT IN ('','api')",
        order_by=("executor",), group_by=("executor",)), path)


def count_lane_prompts(lane, window_days, path=None):
    return _read_lane_window_with_disclosure(f"-{float(window_days)} days", "executor=?", (lane,),
        (LEDGER_READ_COUNT_EXPRESSION,), (), path, lambda rows: int(rows[0][0]))


def read_prompt_lint_evidence(intent=None, since=None, path=None, *, _stream=False):
    since = normalize_ledger_time_bound(since, "since")
    predicates, parameters = ["intent IS NOT NULL"], []
    for column, operator, value in (("intent", "=", intent), ("ts", ">=", since)):
        if value or (column == "ts" and value is not None and value != ""):
            fragment, bound_params = ledger_column_time_predicate(column, operator, value)
            predicates.append(fragment)
            parameters.extend(bound_params)
    request = LedgerReadRequest(LEDGER_CALLS_TABLE, PROMPT_LINT_READ_COLUMNS,
        " AND ".join(predicates), tuple(parameters), order_by=("ts", "rowid"))
    if _stream:
        return _stream_call_rows_with_disclosure(request, path, (("since", ">=", since if since != "" else None),))
    return _read_call_rows_with_disclosure(request, path, (("since", ">=", since if since != "" else None),))


def stream_prompt_lint_evidence(intent=None, since=None, path=None):
    return read_prompt_lint_evidence(intent=intent, since=since, path=path, _stream=True)


def read_delegate_overage_evidence(path=None):
    invoices = read_ledger_sql(LedgerSQLReadRequest(DELEGATE_INVOICED_MONTHS_SQL,
        (INVOICE_OVERAGE_SOURCE, INVOICE_OVERAGE_INTENT_PATTERN)), path)
    months = tuple(row["month"] for row in invoices if float(row["dollars"] or 0) > 0)
    if not months:
        return invoices, None
    placeholders = ",".join("?" for _ in months)
    value = read_ledger_rows(LedgerReadRequest(LEDGER_EVENTS_TABLE,
        READ_DELEGATE_OVERAGE_EVIDENCE_COLUMNS,
        f"source=? AND substr(occurred_at,1,7) IN ({placeholders})",
        (DELEGATE_PLAN_SOURCE, *months)), path)[0]["value"]
    return invoices, value




def _route_realized_where_clause(intent, since=None, as_of=None):
    since = normalize_ledger_time_bound(since, "since")
    as_of = normalize_ledger_time_bound(as_of, "as_of", "<=")
    predicates = ["intent=?"]
    args = [intent]
    if since is not None:
        fragment, bound_params = ledger_nullable_call_time_predicate("ts", since)
        predicates.append(fragment)
        args.extend(bound_params)
    if ledger_time_bound_constrains(as_of):
        fragment, bound_params = ledger_nullable_call_time_predicate("ts", as_of, "<=")
        predicates.append(fragment)
        args.extend(bound_params)
    return " AND ".join(predicates), args


def _fetch_route_realized_rows(sql, args, bounds=None):
    request = LedgerSQLReadRequest(sql, tuple(args))
    if bounds is not None:
        return _read_call_sql_with_disclosure(request, None, bounds,
            lambda rows: tuple(row.values for row in rows))
    return tuple(row.values for row in read_ledger_sql(request))


def read_realized_adoptions(intent=None, path=None):
    predicates = "intent IS NOT NULL AND (status IS NULL OR status != 'refuted')"
    if intent:
        predicates += " AND intent=?"
    return read_ledger_rows(LedgerReadRequest(LEDGER_INSIGHTS_TABLE, READ_REALIZED_ADOPTIONS_COLUMNS,
        predicates, (intent,) if intent else (), group_by=("intent",)), path)


def read_realized_call_rates(intent, adopted_ts, path=None):
    adopted_ts = normalize_ledger_time_bound(adopted_ts, "adopted_ts", ">=")
    require_ledger_time_bound(adopted_ts, "adopted_ts")
    before_bound = normalize_ledger_time_bound(adopted_ts, "adopted_ts", "<")
    after_bound = normalize_ledger_time_bound(adopted_ts, "adopted_ts", ">=")
    before, before_params = ledger_nullable_call_time_predicate("ts", before_bound, "<")
    after, after_params = ledger_nullable_call_time_predicate("ts", after_bound)
    columns = (f"AVG(CASE WHEN {before} THEN cost END) AS before_rate", f"SUM({before}) AS before_n",
               f"AVG(CASE WHEN {after} THEN cost END) AS after_rate", f"SUM({after}) AS after_n")
    return _read_call_rows_with_disclosure(LedgerReadRequest(LEDGER_CALLS_TABLE,
        columns,
        "intent=? AND cost>0", (*before_params, *before_params, *after_params, *after_params, intent)), path,
        (("adopted_ts", "<", _applied_call_time_bound(before_bound)), ("adopted_ts", ">=", _applied_call_time_bound(after_bound))), lambda rows: rows[0])


def ledger_read_table_exists(table, path=None):
    return bool(read_ledger_sql(LedgerSQLReadRequest(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)), path))


def read_recording_gap_cells(intent_like=None, path=None):
    where = ("intent IS NOT NULL AND cost>0 AND suspect IS NULL "
             "AND (COALESCE(in_tok,0)+COALESCE(out_tok,0))>0")
    if intent_like:
        where += " AND intent LIKE ?"
    return read_ledger_rows(LedgerReadRequest(LEDGER_CALLS_TABLE,
        READ_RECORDING_GAP_CELLS_COLUMNS,
        where, (f"%{intent_like}%",) if intent_like else (),
        order_by=("intent", "provider", "model", "date(ts)"),
        group_by=("intent", "provider", "model", "date(ts)")), path)


def read_represented_call_cell(intent, model, day, path=None):
    from ...ledger import LLM_USD_COLS, SPEND_EVENT_NANO_COLUMNS, SpendLedger
    schema_rows = read_ledger_sql(LedgerSQLReadRequest(COST_INTEGRITY_SCHEMA_SQL, (LEDGER_EVENTS_TABLE,)), path)
    available = {row["name"] for row in schema_rows}
    expressions = []
    for column in LLM_USD_COLS:
        nano_column = SPEND_EVENT_NANO_COLUMNS[column]
        selected = _prefer_nano_else_legacy_column(available, nano_column, column)
        legacy_nano = f"{column}*{NANO_USD_PER_USD}"
        expression = f"COALESCE({selected},{legacy_nano},0)" if selected == nano_column else f"COALESCE({legacy_nano},0)"
        expressions.append(expression)
    represented = (f"COALESCE(SUM(CASE WHEN {SpendLedger._COUNTABLE} THEN "
                   + "+".join(expressions)
                   + f" ELSE 0 END),0)/{NANO_USD_PER_USD}.0 AS represented")
    return read_ledger_rows(LedgerReadRequest(LEDGER_EVENTS_TABLE, (represented,),
        "intent=? AND model=? AND day=?", (intent, model, bind_ledger_time_bound(normalize_ledger_time_bound(day, "day", "=")))), path)[0][0]


def _routing_history_disclosure_bounds(lower, upper):
    # These are optional report bounds, even though the helper receives both arguments.
    optional_lower = lower
    optional_upper = upper
    optional_upper = normalize_ledger_time_bound(optional_upper, "as_of", "<=")
    return (("since", ">=", normalize_ledger_time_bound(optional_lower, "since")),
            ("as_of", "<=", optional_upper if ledger_time_bound_constrains(optional_upper) else None))


def read_routing_history_report(intent, *, since=None, as_of=None, limit=20):
    """Aggregate exact stored routing outcomes for one intent and optional ``ts`` window."""
    where, args = _route_realized_where_clause(intent, since, as_of)
    limit = max(0, int(limit))
    totals_rows = _fetch_route_realized_rows(
        f"""SELECT COUNT(*),
                   COALESCE(SUM(CASE WHEN {LEDGER_ROUTING_METERED_SQL} THEN {CALL_COST_NANO_COLUMN} ELSE 0 END),0)/{NANO_USD_PER_USD}.0,
                   COALESCE(SUM(CASE WHEN {LEDGER_ROUTING_METERED_SQL} THEN 1 ELSE 0 END),0),
                   COALESCE(SUM(CASE WHEN COALESCE(cost,0)<=0 THEN 1 ELSE 0 END),0),
                   COALESCE(SUM(CASE WHEN {LEDGER_ROUTING_EXECUTOR_SQL}='unknown' OR {LEDGER_ROUTING_LANE_SQL}='unknown' THEN 1 ELSE 0 END),0),
                   COALESCE(SUM(CASE WHEN cost>0 THEN 1 ELSE 0 END),0),
                   COALESCE(SUM(CASE WHEN cost>0 THEN {CALL_COST_NANO_COLUMN} ELSE 0 END),0)/{NANO_USD_PER_USD}.0,
                   COALESCE(SUM(CASE WHEN COALESCE(cost,0)<=0
                                     AND {LEDGER_ROUTING_EXECUTOR_SQL} NOT IN ('unknown','api') THEN 1 ELSE 0 END),0)
            FROM calls WHERE {where}""", args,
        _routing_history_disclosure_bounds(since, as_of))
    totals_row = totals_rows[0]
    (jobs, billed_cost, billed_jobs, zero_jobs, unknown_jobs, positive_cost_jobs,
     positive_cost, zero_lane_jobs) = totals_row
    totals = {"jobs": int(jobs), "billed_cost": float(billed_cost or 0),
              "billed_jobs": int(billed_jobs), "zero_cost_jobs": int(zero_jobs),
              "unknown_routing_jobs": int(unknown_jobs)}
    if int(positive_cost_jobs) != int(billed_jobs):
        totals["positive_cost_jobs"] = int(positive_cost_jobs)
        totals["positive_cost"] = float(positive_cost)

    grouped = _fetch_route_realized_rows(
        f"""SELECT {LEDGER_ROUTING_EXECUTOR_SQL}, {LEDGER_ROUTING_LANE_SQL}, COUNT(*),
                   COALESCE(SUM(CASE WHEN {LEDGER_ROUTING_METERED_SQL} THEN {CALL_COST_NANO_COLUMN} ELSE 0 END),0)/{NANO_USD_PER_USD}.0,
                   COALESCE(SUM(CASE WHEN {LEDGER_ROUTING_METERED_SQL} THEN 1 ELSE 0 END),0),
                   COALESCE(SUM(CASE WHEN COALESCE(cost,0)<=0 THEN 1 ELSE 0 END),0),
                   GROUP_CONCAT(DISTINCT NULLIF(served_model,'')),
                   GROUP_CONCAT(DISTINCT NULLIF(requested_model,''))
            FROM calls WHERE {where}
            GROUP BY {LEDGER_ROUTING_EXECUTOR_SQL}, {LEDGER_ROUTING_LANE_SQL}
            ORDER BY COUNT(*) DESC, {LEDGER_ROUTING_EXECUTOR_SQL}, {LEDGER_ROUTING_LANE_SQL}""", args)
    by_executor_lane = [
        {"executor": ex, "resolved_lane": lane, "jobs": int(n), "billed_cost": float(cost or 0),
         "billed_jobs": int(billed), "zero_cost_jobs": int(zero),
         "served_models": sorted(models.split(",")) if models else [],
         "requested_models": sorted(requested.split(",")) if requested else []}
        for ex, lane, n, cost, billed, zero, models, requested in grouped
    ]

    model_rows = _fetch_route_realized_rows(
        f"""SELECT {LEDGER_ROUTING_SERVED_SQL}, COUNT(*),
                   COALESCE(SUM(CASE WHEN {LEDGER_ROUTING_METERED_SQL} THEN {CALL_COST_NANO_COLUMN} ELSE 0 END),0)/{NANO_USD_PER_USD}.0,
                   COALESCE(SUM(CASE WHEN {LEDGER_ROUTING_METERED_SQL} THEN 1 ELSE 0 END),0),
                   COALESCE(SUM(CASE WHEN COALESCE(cost,0)<=0 THEN 1 ELSE 0 END),0)
            FROM calls WHERE {where} GROUP BY {LEDGER_ROUTING_SERVED_SQL}
            ORDER BY COUNT(*) DESC, {LEDGER_ROUTING_SERVED_SQL}""", args)
    by_served_model = [
        {"served_model": model, "jobs": int(n), "billed_cost": float(cost or 0),
         "billed_jobs": int(billed), "zero_cost_jobs": int(zero)}
        for model, n, cost, billed, zero in model_rows
    ]

    drift_rows = _fetch_route_realized_rows(
        f"""SELECT requested_model, served_model, COUNT(*) FROM calls WHERE {where}
            AND NULLIF(requested_model,'') IS NOT NULL AND NULLIF(served_model,'') IS NOT NULL
            AND requested_model != served_model
            GROUP BY requested_model, served_model ORDER BY COUNT(*) DESC, requested_model, served_model""", args)
    model_drift = [{"requested_model": req, "served_model": served, "jobs": int(n)}
                   for req, served, n in drift_rows]

    fell_where = f"{where} AND (NULLIF(fell_from,'') IS NOT NULL OR NULLIF(fell_reason,'') IS NOT NULL)"
    total_fell = _fetch_route_realized_rows(f"SELECT COUNT(*) FROM calls WHERE {fell_where}", args)[0][0]
    fell_reason_rows = _fetch_route_realized_rows(
        f"""SELECT COALESCE(NULLIF(fell_reason,''),'unknown'), COUNT(*),
                   COALESCE(SUM(CASE WHEN {LEDGER_ROUTING_METERED_SQL} THEN {CALL_COST_NANO_COLUMN} ELSE 0 END),0)/{NANO_USD_PER_USD}.0
            FROM calls WHERE {fell_where}
            GROUP BY COALESCE(NULLIF(fell_reason,''),'unknown') ORDER BY COUNT(*) DESC, 1""", args)
    fell_from_rows = _fetch_route_realized_rows(
        f"""SELECT COALESCE(NULLIF(fell_from,''),'unknown'), COUNT(*) FROM calls WHERE {fell_where}
            GROUP BY COALESCE(NULLIF(fell_from,''),'unknown') ORDER BY COUNT(*) DESC, 1""", args)
    redirect_rows = _fetch_route_realized_rows(
        f"""SELECT COALESCE(NULLIF(redirect_reason,''),'unknown'), COUNT(*) FROM calls WHERE {fell_where}
            GROUP BY COALESCE(NULLIF(redirect_reason,''),'unknown') ORDER BY COUNT(*) DESC, 1""", args)
    fell = {
        "total_fell_jobs": int(total_fell),
        "by_fell_reason": [{"fell_reason": reason, "jobs": int(n), "billed_cost": float(cost or 0)}
                           for reason, n, cost in fell_reason_rows],
        "by_fell_from": [{"fell_from": lane, "jobs": int(n)} for lane, n in fell_from_rows],
        "by_redirect_reason": [{"redirect_reason": reason, "jobs": int(n)} for reason, n in redirect_rows],
    }

    # The bounded reader sees the complete projection before the report selects
    # its explicitly labelled display samples; SQL never hides an oversized set.
    sample_rows = _fetch_route_realized_rows(
        f"""SELECT ts, {LEDGER_ROUTING_EXECUTOR_SQL}, {LEDGER_ROUTING_LANE_SQL}, requested_model, served_model, cost,
                   redirect_reason, fell_reason FROM calls INDEXED BY {LEDGER_CALL_INTENT_READ_INDEX_NAME} WHERE {where}
            ORDER BY ts DESC,rowid DESC""", args) if limit else ()
    samples = [dict(zip(("ts", "executor", "resolved_lane", "requested_model", "served_model", "cost",
                         "redirect_reason", "fell_reason"), row)) for row in sample_rows[:limit]]

    caveats = []
    if unknown_jobs:
        caveats.append(f"{int(unknown_jobs)} rows have NULL/empty executor or resolved_lane (legacy) → bucketed as 'unknown'")
    if not jobs:
        caveats.append("no calls found for this intent in the requested ts window")
    if int(positive_cost_jobs) != int(billed_jobs):
        caveats.append("positive-cost rows outside the metered executor predicate are counted separately as positive_cost_jobs")
    shares = {"metered_share_jobs": (int(billed_jobs) / int(jobs)) if jobs else None,
              "metered_share_cost": (float(billed_cost) / float(positive_cost)) if positive_cost else (0.0 if jobs else None),
              "zero_lane_share_jobs": (int(zero_lane_jobs) / int(jobs)) if jobs else None,
              "unknown_share_jobs": (int(unknown_jobs) / int(jobs)) if jobs else None}
    from .call_time_disclosure import attach_call_time_disclosure, get_call_time_disclosure
    return attach_call_time_disclosure({"intent": intent, "window": {"since": since, "as_of": as_of, "field": "ts"}, "totals": totals,
            "by_executor_lane": by_executor_lane, "by_served_model": by_served_model,
            "model_drift": model_drift, "fell": fell, "shares": shares, "samples": samples, "caveats": caveats},
            get_call_time_disclosure(totals_rows))



def read_calibration_calls(meta_pattern, as_of=None, backtest=False, distinct_cells=False, path=None, *, _stream=False):
    as_of = normalize_ledger_time_bound(as_of, "as_of", "<=")
    where = CALIBRATION_CORPUS_PREDICATE
    where += " AND intent IS NOT NULL AND intent NOT LIKE ?" if backtest or distinct_cells else " AND (intent IS NULL OR intent NOT LIKE ?)"
    parameters = (meta_pattern,)
    if backtest:
        where += " AND kind IN ('batch','realtime')"
    if ledger_time_bound_constrains(as_of):
        fragment, bound_params = ledger_nullable_call_time_predicate("ts", as_of, "<=")
        where += " AND " + fragment
        parameters += bound_params
    columns = ("DISTINCT intent", "model", "kind") if distinct_cells else CALIBRATION_CALL_COLUMNS
    call_order = ("ts", "rowid") if ledger_time_bound_constrains(as_of) else ("rowid",)
    request = LedgerReadRequest(LEDGER_CALLS_TABLE, columns, where, parameters,
                                order_by=("intent", "model", "kind") if distinct_cells else call_order)
    if _stream:
        return _stream_call_rows_with_disclosure(request, path, (("as_of", "<=", as_of if ledger_time_bound_constrains(as_of) else None),))
    return _read_call_rows_with_disclosure(request, path, (("as_of", "<=", as_of if ledger_time_bound_constrains(as_of) else None),))


def stream_calibration_calls(meta_pattern, as_of=None, backtest=False, distinct_cells=False, path=None):
    return read_calibration_calls(meta_pattern=meta_pattern, as_of=as_of, backtest=backtest, distinct_cells=distinct_cells, path=path, _stream=True)


def read_calibration_actuals(chain=None, intent=None, since=None, until=None, path=None, *, _stream=False):
    since = normalize_ledger_time_bound(since, "since")
    until = normalize_ledger_time_bound(until, "until", "<=")
    if chain is not None:
        where, parameters = "chain=?", (chain,)
    else:
        require_ledger_time_bounds(since=since, until=until)
        lower, lower_params = ledger_nullable_call_time_predicate("ts", since)
        where, parameters = "intent=? AND " + lower, (intent, *lower_params)
        if ledger_time_bound_constrains(until):
            upper, upper_params = ledger_nullable_call_time_predicate("ts", until, "<=")
            where += " AND " + upper
            parameters += upper_params
    request = LedgerReadRequest(LEDGER_CALLS_TABLE, CALIBRATION_ACTUAL_COLUMNS, where, parameters,
                                order_by=("ts DESC", "rowid DESC"))
    bounds = () if chain is not None else (("since", ">=", _applied_call_time_bound(since)),
                                            ("until", "<=", until if ledger_time_bound_constrains(until) else None))
    if _stream:
        return _stream_call_rows_with_disclosure(request, path, bounds)
    return _read_call_rows_with_disclosure(request, path, bounds)


def stream_calibration_actuals(chain=None, intent=None, since=None, until=None, path=None):
    return read_calibration_actuals(chain=chain, intent=intent, since=since, until=until, path=path, _stream=True)


def read_calibration_summary(meta_pattern, label=None, path=None):
    where = CALIBRATION_CORPUS_PREDICATE + " AND intent IS NOT NULL AND intent NOT LIKE ?"
    parameters = (meta_pattern,)
    if label:
        where += " AND intent=?"
        parameters += (label,)
    return read_ledger_rows(LedgerReadRequest(LEDGER_CALLS_TABLE,
        READ_CALIBRATION_SUMMARY_COLUMNS, where,
        parameters, order_by=("cost DESC", "intent", "model", "kind"),
        group_by=("intent", "model", "kind")), path)




def _read_complete_grouped_report(sql, parameters=(), path=None):
    """Consume bounded pages from one cursor and one SQLite evidence snapshot."""
    cap = DEFAULT_LEDGER_READ_ROW_CAP
    if cap <= 0:
        raise ValueError("Grouped report page size must be positive")
    result = []
    with _ledger_read_connection(path) as connection, _ledger_sql_evidence_snapshot(connection):
        if not connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
                (LEDGER_EVENTS_TABLE,)).fetchone()[0]:
            raise LedgerReadTableAbsent(f"Ledger read table absent: {LEDGER_EVENTS_TABLE}")
        connection.execute("PRAGMA query_only=ON")
        cursor = connection.execute(sql, parameters)
        columns = tuple(item[0] for item in cursor.description)
        try:
            while page := cursor.fetchmany(cap):
                result.extend(LedgerReadRow(columns, tuple(row)) for row in page)
        finally:
            cursor.close()
    return tuple(result)


def read_untyped_money_axis_candidates(model=None, path=None):
    """Read every unambiguous legacy money-axis candidate in bounded pages."""
    from spendguard.store.money_ledger import LEDGER_OCCURRED_AT_UTC_MS_COLUMN
    from ...ledger import USD_COLS
    other_columns = (column for column in USD_COLS if column not in ("realtime_usd", "batch_usd"))
    predicates = ["cost_type IS NULL", *(f"{column} IS NULL" for column in other_columns),
                  "((realtime_usd IS NOT NULL AND batch_usd IS NULL AND "
                  "(batch_id IS NULL OR batch_id = '')) OR "
                  "(batch_usd IS NOT NULL AND realtime_usd IS NULL))"]
    parameters = ()
    if model is not None:
        predicates.append("model = ?")
        parameters = (model,)
    sql = "SELECT * FROM spend_events WHERE " + " AND ".join(predicates) + " ORDER BY day, id"
    rows = _read_complete_grouped_report(sql, parameters, path)
    return tuple(LedgerReadRow(
        tuple(column for column in row.columns if column != LEDGER_OCCURRED_AT_UTC_MS_COLUMN),
        tuple(row[column] for column in row.columns if column != LEDGER_OCCURRED_AT_UTC_MS_COLUMN),
    ) for row in rows)


def read_cc_overage_tally_rows(path=None):
    """Aggregate invoice and billed overflow rows by their reporting dimensions."""
    return _read_complete_grouped_report(
        "SELECT source,provider,substr(occurred_at,1,7) AS month,intent,"
        "SUM(realtime_usd) AS amount FROM spend_events "
        "WHERE (source LIKE ? OR (source LIKE ? AND COALESCE(billed,1)=1)) "
        "AND COALESCE(status,'') NOT IN ('void','reversed') "
        "GROUP BY source,provider,month,intent ORDER BY source,provider,month,intent",
        ("%-invoice", "%-overflow"), path)


def read_cc_overflow_conversations(path=None):
    return _read_complete_grouped_report(
        "SELECT " + ",".join(CC_OVERFLOW_COLUMNS) + " FROM spend_events "
        "WHERE source=? GROUP BY conv_id ORDER BY conv_id",
        ("claude-code-overflow",), path)


def read_cc_attribution_evidence(windows=(), path=None):
    real = _read_complete_grouped_report(
        "SELECT " + ",".join(CC_ATTRIBUTION_MONTH_COLUMNS) + " "
        "FROM spend_events WHERE source=? AND intent LIKE ? GROUP BY mo ORDER BY mo",
        (INVOICE_OVERAGE_SOURCE, INVOICE_OVERAGE_INTENT_PATTERN), path)
    window_predicates = []
    window_parameters = []
    for window_start, window_end in windows:
        window_predicates.append("(occurred_at>=? AND occurred_at<?)")
        window_parameters.extend((
            bind_ledger_time_bound(normalize_ledger_time_bound(
                window_start, "window_start", ">="), precision="fractional"),
            bind_ledger_time_bound(normalize_ledger_time_bound(
                window_end, "window_end", "<"), precision="fractional")))
    projection = ("SELECT " + ",".join(CC_ATTRIBUTION_WINDOW_COLUMNS) + " "
                  "FROM spend_events WHERE " + CC_ESTIMATE_PREDICATE)
    grouping = " GROUP BY mo,conv_id ORDER BY mo,conv_id"
    evidence = ()
    if window_predicates:
        evidence = _read_complete_grouped_report(projection + " AND (" + " OR ".join(window_predicates) + ")" + grouping,
            tuple(window_parameters), path)
    fallback = _read_complete_grouped_report(projection + grouping, (), path)
    return real, evidence, fallback


CC_CONTEXT_EXPRESSION = "COALESCE(in_tok,0)+COALESCE(cache_read_tok,0)+COALESCE(cache_write_tok,0)"
CC_CONTEXT_TRAJECTORY_SQL = f"""WITH turns AS (
 SELECT {CC_CONTEXT_EXPRESSION} AS ctx, COALESCE(cache_read_tok,0) AS cache_read,
 COALESCE(model,'?') AS model, ROW_NUMBER() OVER (ORDER BY occurred_at DESC,rowid DESC) AS rn
 FROM spend_events WHERE source=? AND COALESCE(conv_id,'')=? )
 SELECT COUNT(*) AS turns, COALESCE(MAX(ctx),0) AS maximum, COALESCE(AVG(ctx),0) AS mean,
 MAX(CASE WHEN rn=1 THEN ctx END) AS current,
 MAX(CASE WHEN rn=1 THEN cache_read END) AS cache_read,
 MAX(CASE WHEN rn=1 THEN model END) AS model FROM turns"""
CC_CONTEXT_AGGREGATE_CTE = f"""WITH turns AS (
 SELECT COALESCE(conv_id,'') AS conv_id, occurred_at, {CC_CONTEXT_EXPRESSION} AS ctx,
 COALESCE(cache_read_tok,0) AS cache_read, COALESCE(model,'?') AS model,
 ROW_NUMBER() OVER (PARTITION BY COALESCE(conv_id,'') ORDER BY occurred_at DESC,rowid DESC) AS rn
 FROM spend_events WHERE source=? AND (? IS NULL OR occurred_at>=?) ),
 grouped AS (SELECT conv_id, COUNT(*) AS turns, MAX(ctx) AS maximum, AVG(ctx) AS mean,
 MIN(CASE WHEN rn<=? THEN ctx END) AS recent_min,
 MAX(CASE WHEN rn=1 THEN ctx END) AS current,
 MAX(CASE WHEN rn=1 THEN cache_read END) AS cache_read,
 MAX(CASE WHEN rn=1 THEN model END) AS model FROM turns GROUP BY conv_id) """
CC_CONTEXT_PAGED_SCAN_SQL = CC_CONTEXT_AGGREGATE_CTE + """, scan AS (
 SELECT COUNT(*) AS examined,
 COALESCE(SUM(CASE WHEN turns<? THEN 1 ELSE 0 END),0) AS too_few_turns,
 COALESCE(SUM(CASE WHEN turns>=? AND recent_min<? THEN 1 ELSE 0 END),0) AS below_threshold,
 COALESCE(SUM(CASE WHEN turns>=? AND recent_min>=? THEN 1 ELSE 0 END),0) AS flagged FROM grouped)
 SELECT grouped.conv_id,grouped.turns,grouped.maximum,grouped.mean,grouped.current,
 grouped.cache_read,grouped.model,scan.examined,scan.too_few_turns,scan.below_threshold,scan.flagged
 FROM scan LEFT JOIN grouped ON grouped.turns>=? AND grouped.recent_min>=?
 ORDER BY grouped.conv_id"""
CC_COMPACTION_MEDIAN_SQL = f"""WITH positive AS (
 SELECT COALESCE(conv_id,'') AS conv_id, occurred_at, rowid AS event_id, {CC_CONTEXT_EXPRESSION} AS ctx
 FROM spend_events WHERE source=? AND ({CC_CONTEXT_EXPRESSION})>0),
 previous AS (SELECT ctx,LAG(ctx) OVER (PARTITION BY conv_id ORDER BY occurred_at,event_id) AS prev FROM positive),
 ratios AS (SELECT CAST(prev AS REAL)/ctx AS ratio FROM previous WHERE CAST(prev AS REAL)/ctx>=?),
 ranked AS (SELECT ratio,ROW_NUMBER() OVER (ORDER BY ratio) AS rn,COUNT(*) OVER () AS n FROM ratios)
 SELECT AVG(ratio) AS median,COALESCE(MAX(n),0) AS events FROM ranked
 WHERE rn IN ((n+1)/2,(n+2)/2)"""


def read_cc_context_trajectory(conv_id, path=None):
    """Aggregate one complete conversation without materializing its turns."""
    return read_ledger_sql(LedgerSQLReadRequest(CC_CONTEXT_TRAJECTORY_SQL, (CC_RESIDENCY_SOURCE, conv_id)), path)[0]


def read_cc_compaction_scan(min_context, min_turns, min_day=None, limit=None, path=None):
    """Yield bounded pages from one cursor and one SQLite evidence snapshot."""
    cap = limit if limit is not None else config.LEDGER_READ_ROW_CAP
    if cap <= 0:
        raise ValueError("Compaction scan page size must be positive")
    min_day_bound = bind_ledger_time_bound(normalize_ledger_time_bound(min_day, "min_day"), precision="fractional")
    parameters = (CC_RESIDENCY_SOURCE, min_day_bound, min_day_bound, min_turns, min_turns,
                  min_turns, min_context, min_turns, min_context, min_turns, min_context)
    with _ledger_read_connection(path) as connection, _ledger_sql_evidence_snapshot(connection):
        if not connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
                (LEDGER_EVENTS_TABLE,)).fetchone()[0]:
            raise LedgerReadTableAbsent(f"Ledger read table absent: {LEDGER_EVENTS_TABLE}")
        connection.execute("PRAGMA query_only=ON")
        cursor = connection.execute(CC_CONTEXT_PAGED_SCAN_SQL, parameters)
        columns = tuple(item[0] for item in cursor.description)
        try:
            while page := cursor.fetchmany(cap):
                stats = {name: page[0][columns.index(name)] for name in
                         ("examined", "too_few_turns", "below_threshold", "flagged")}
                rows = tuple(LedgerReadRow(columns, tuple(row)) for row in page if row[0] is not None)
                yield rows, stats
        finally:
            cursor.close()


def read_cc_compaction_median(min_drop, path=None):
    """Median of drops from the previous nonzero context, entirely in SQL."""
    row = read_ledger_sql(LedgerSQLReadRequest(CC_COMPACTION_MEDIAN_SQL, (CC_RESIDENCY_SOURCE, min_drop)), path)[0]
    return row['median'], row['events']


def read_cc_conversation_turns(min_day=None, path=None):
    min_day = normalize_ledger_time_bound(min_day, "min_day")
    where, parameters = "source='claude-code'", ()
    if min_day is not None and min_day != "":
        where += " AND occurred_at>=?"
        parameters = (bind_ledger_time_bound(min_day, precision="fractional"),)
    return read_ledger_rows(LedgerReadRequest(LEDGER_EVENTS_TABLE, CC_CONVERSATION_TURN_COLUMNS,
        where, parameters, order_by=("conv_id", "occurred_at")), path)


# Expose ledger_read's table probe + routing-history read + calls-table name to modules that must not import ledger_read — breaks the route_realized→ledger_read cycle.
set_ledger_read_accessors(ledger_read_table_exists, read_routing_history_report, LEDGER_CALLS_TABLE,
                          read_cost_integrity_buckets, LedgerReadSchemaError,
                          effective_ledger_admission_deadline, LedgerReadError)
set_ledger_read_request_default_resolvers(
    lambda: DEFAULT_LEDGER_READ_ROW_CAP,
    lambda: DEFAULT_LEDGER_READ_TIME_BUDGET_S,
)
set_unfinished_call_bounds_resolver(resolve_contained_call_upper_bounds)

from . import ledger_read_accessors as _ledger_read_accessors

set_corpus_time_binder_resolver(bind_ledger_time_bound)
set_corpus_nullable_call_time_predicate_resolver(ledger_nullable_call_time_predicate)
set_corpus_time_normalizer_resolver(normalize_ledger_time_bound)
set_corpus_time_requirement_resolver(require_ledger_time_bound)
def _attach_ledger_direct_call_time_disclosure(*args, **kwargs):
    from .call_time_disclosure import attach_direct_call_time_disclosure as attach_direct
    return attach_direct(*args, **kwargs)


def _attach_corpus_call_time_disclosure(result, connection, bounds):
    from .call_time_disclosure import attach_call_time_disclosure, build_call_time_disclosure
    applied = tuple((parameter, operator, _applied_call_time_bound(bound))
                    for parameter, operator, bound in bounds)
    return attach_call_time_disclosure(result, build_call_time_disclosure(connection, applied))


def _reattach_corpus_call_time_disclosure(result, source):
    from .call_time_disclosure import attach_call_time_disclosure, get_call_time_disclosure
    return attach_call_time_disclosure(result, get_call_time_disclosure(source))


corpus_accessor_resolver_factory("set_attach_corpus_call_time_disclosure_resolver")(
    _attach_corpus_call_time_disclosure)
_ledger_read_accessors.set__attach_corpus_call_time_disclosure_resolver(_attach_corpus_call_time_disclosure)
_ledger_read_accessors.set__reattach_corpus_call_time_disclosure_resolver(_reattach_corpus_call_time_disclosure)
_ledger_read_accessors.set_bind_ledger_time_bound_resolver(bind_ledger_time_bound)
_ledger_read_accessors.set_normalize_ledger_time_bound_resolver(normalize_ledger_time_bound)
_ledger_read_accessors.set_require_ledger_time_bound_resolver(require_ledger_time_bound)
_ledger_read_accessors.set_ledger_bound_utc_calendar_day_resolver(ledger_bound_utc_calendar_day)
_ledger_read_accessors.set_default_ledger_read_row_cap_resolver(lambda: DEFAULT_LEDGER_READ_ROW_CAP)
_ledger_read_accessors.set_default_ledger_read_time_budget_s_resolver(lambda: DEFAULT_LEDGER_READ_TIME_BUDGET_S)
_ledger_read_accessors.set__consumer_ledger_read_target_resolver(lambda *a, **k: _consumer_ledger_read_target(*a, **k))
_ledger_read_accessors.set__ledger_read_connection_resolver(lambda *a, **k: _ledger_read_connection(*a, **k))
_ledger_read_accessors.set__prefer_nano_else_legacy_column_resolver(lambda *a, **k: _prefer_nano_else_legacy_column(*a, **k))
_ledger_read_accessors.set__read_incomplete_settlement_totals_resolver(lambda *a, **k: _read_incomplete_settlement_totals(*a, **k))
_ledger_read_accessors.set__read_unfinished_call_identities_resolver(lambda *a, **k: _read_unfinished_call_identities(*a, **k))
_ledger_read_accessors.set_read_unfinished_call_exposure_resolver(lambda *a, **k: read_unfinished_call_exposure(*a, **k))
_ledger_read_accessors.set__read_unfinished_call_exposure_resolver(lambda *a, **k: _read_unfinished_call_exposure(*a, **k))
_ledger_read_accessors.set_bind_ledger_query_deadline_resolver(lambda *a, **k: bind_ledger_query_deadline(*a, **k))
_ledger_read_accessors.set_consumer_empty_spend_compatibility_resolver(lambda *a, **k: consumer_empty_spend_compatibility(*a, **k))
_ledger_read_accessors.set_intent_budget_read_error_boundary_resolver(intent_budget_read_error_boundary)
_ledger_read_accessors.set_read_consumer_intent_spend_resolver(read_consumer_intent_spend)
_ledger_read_accessors.set_count_lane_prompts_resolver(lambda *a, **k: count_lane_prompts(*a, **k))
_ledger_read_accessors.set_count_recent_call_tests_resolver(lambda *a, **k: count_recent_call_tests(*a, **k))
_ledger_read_accessors.set_current_ledger_request_scope_resolver(lambda *a, **k: current_ledger_request_scope(*a, **k))
_ledger_read_accessors.set_effective_ledger_admission_deadline_resolver(lambda *a, **k: effective_ledger_admission_deadline(*a, **k))
_ledger_read_accessors.set_ledger_evidence_persistence_scope_resolver(lambda *a, **k: ledger_evidence_persistence_scope(*a, **k))
_ledger_read_accessors.set_ledger_read_metrics_resolver(lambda *a, **k: ledger_read_metrics(*a, **k))
_ledger_read_accessors.set_ledger_read_table_exists_resolver(lambda *a, **k: ledger_read_table_exists(*a, **k))
_ledger_read_accessors.set_ledger_request_scope_resolver(lambda *a, **k: ledger_request_scope(*a, **k))
_ledger_read_accessors.set_ledger_serialized_write_scope_resolver(lambda *a, **k: ledger_serialized_write_scope(*a, **k))
_ledger_read_accessors.set_read_advisor_evidence_resolver(lambda *a, **k: read_advisor_evidence(*a, **k))
_ledger_read_accessors.set_read_bakeoff_measurements_resolver(lambda *a, **k: read_bakeoff_measurements(*a, **k))
_ledger_read_accessors.set_read_calibration_actuals_resolver(lambda *a, **k: read_calibration_actuals(*a, **k))
_ledger_read_accessors.set_read_calibration_calls_resolver(lambda *a, **k: read_calibration_calls(*a, **k))
_ledger_read_accessors.set_read_calibration_summary_resolver(lambda *a, **k: read_calibration_summary(*a, **k))
_ledger_read_accessors.set_read_call_cost_summary_resolver(lambda *a, **k: read_call_cost_summary(*a, **k))
_ledger_read_accessors.set_read_call_flow_resolver(lambda *a, **k: read_call_flow(*a, **k))
_ledger_read_accessors.set_read_call_lane_outcomes_resolver(lambda *a, **k: read_call_lane_outcomes(*a, **k))
_ledger_read_accessors.set_read_call_max_rowid_resolver(lambda *a, **k: read_call_max_rowid(*a, **k))
_ledger_read_accessors.set_read_call_metered_intents_resolver(lambda *a, **k: read_call_metered_intents(*a, **k))
_ledger_read_accessors.set_read_call_output_means_resolver(lambda *a, **k: read_call_output_means(*a, **k))
_ledger_read_accessors.set_read_cc_attribution_evidence_resolver(lambda *a, **k: read_cc_attribution_evidence(*a, **k))
_ledger_read_accessors.set_read_cc_conversation_cost_resolver(lambda *a, **k: read_cc_conversation_cost(*a, **k))
_ledger_read_accessors.set_read_cc_context_trajectory_resolver(lambda *a, **k: read_cc_context_trajectory(*a, **k))
_ledger_read_accessors.set_read_untyped_money_axis_candidates_resolver(read_untyped_money_axis_candidates)
_ledger_read_accessors.set_read_cc_compaction_scan_resolver(lambda *a, **k: read_cc_compaction_scan(*a, **k))
_ledger_read_accessors.set_read_cc_compaction_median_resolver(lambda *a, **k: read_cc_compaction_median(*a, **k))
_ledger_read_accessors.set_read_cc_conversation_turns_resolver(lambda *a, **k: read_cc_conversation_turns(*a, **k))
_ledger_read_accessors.set_read_cc_overage_tally_rows_resolver(lambda *a, **k: read_cc_overage_tally_rows(*a, **k))
_ledger_read_accessors.set_read_cc_overflow_conversations_resolver(lambda *a, **k: read_cc_overflow_conversations(*a, **k))
_ledger_read_accessors.set_read_cc_residency_totals_resolver(lambda *a, **k: read_cc_residency_totals(*a, **k))
_ledger_read_accessors.set_read_cc_spend_overview_resolver(lambda *a, **k: read_cc_spend_overview(*a, **k))
_ledger_read_accessors.set_read_cc_top_conversations_resolver(lambda *a, **k: read_cc_top_conversations(*a, **k))
_ledger_read_accessors.set_read_conversation_spend_since_resolver(lambda *a, **k: read_conversation_spend_since(*a, **k))
_ledger_read_accessors.set_read_delegate_overage_evidence_resolver(lambda *a, **k: read_delegate_overage_evidence(*a, **k))
_ledger_read_accessors.set_read_filtered_ledger_count_resolver(lambda *a, **k: read_filtered_ledger_count(*a, **k))
_ledger_read_accessors.set_read_incomplete_call_settlements_resolver(lambda *a, **k: read_incomplete_call_settlements(*a, **k))
_ledger_read_accessors.set_read_intent_day_model_billed_split_resolver(lambda *a, **k: read_intent_day_model_billed_split(*a, **k))
_ledger_read_accessors.set_read_intent_day_token_costs_resolver(lambda *a, **k: read_intent_day_token_costs(*a, **k))
_ledger_read_accessors.set_read_intent_routing_calls_resolver(lambda *a, **k: read_intent_routing_calls(*a, **k))
_ledger_read_accessors.set_read_intent_staged_run_evidence_resolver(lambda *a, **k: read_intent_staged_run_evidence(*a, **k))
_ledger_read_accessors.set_read_gate_eval_history_resolver(lambda *a, **k: read_gate_eval_history(*a, **k))
_ledger_read_accessors.set_read_invoice_overage_months_resolver(lambda *a, **k: read_invoice_overage_months(*a, **k))
_ledger_read_accessors.set_read_known_call_intents_resolver(lambda *a, **k: read_known_call_intents(*a, **k))
_ledger_read_accessors.set_read_lane_cumulative_tokens_resolver(lambda *a, **k: read_lane_cumulative_tokens(*a, **k))
_ledger_read_accessors.set_read_lane_fallback_costs_resolver(lambda *a, **k: read_lane_fallback_costs(*a, **k))
_ledger_read_accessors.set_read_lane_recent_counts_resolver(lambda *a, **k: read_lane_recent_counts(*a, **k))
_ledger_read_accessors.set_read_lane_subscription_calls_resolver(lambda *a, **k: read_lane_subscription_calls(*a, **k))
_ledger_read_accessors.set_read_lane_token_metrics_resolver(lambda *a, **k: read_lane_token_metrics(*a, **k))
_ledger_read_accessors.set_read_ledger_count_resolver(lambda *a, **k: read_ledger_count(*a, **k))
_ledger_read_accessors.set_read_ledger_event_resolver(lambda *a, **k: read_ledger_event(*a, **k))
_ledger_read_accessors.set_read_ledger_rows_resolver(lambda *a, **k: read_ledger_rows(*a, **k))
_ledger_read_accessors.set_read_ledger_sql_resolver(lambda *a, **k: read_ledger_sql(*a, **k))
_ledger_read_accessors.set_stream_ledger_sql_resolver(lambda *a, **k: stream_ledger_sql(*a, **k))
_ledger_read_accessors.set_stream_decision_aggregate_records_resolver(lambda *a, **k: stream_decision_aggregate_records(*a, **k))
_ledger_read_accessors.set_stream_decision_aggregate_dicts_resolver(lambda *a, **k: stream_decision_aggregate_dicts(*a, **k))
_ledger_read_accessors.set_read_prompt_lint_evidence_resolver(lambda *a, **k: read_prompt_lint_evidence(*a, **k))
_ledger_read_accessors.set_read_realized_adoptions_resolver(lambda *a, **k: read_realized_adoptions(*a, **k))
_ledger_read_accessors.set_read_realized_call_rates_resolver(lambda *a, **k: read_realized_call_rates(*a, **k))
_ledger_read_accessors.set_read_receipt_lane_activity_resolver(lambda *a, **k: read_receipt_lane_activity(*a, **k))
_ledger_read_accessors.set_read_receipt_truncation_groups_resolver(lambda *a, **k: read_receipt_truncation_groups(*a, **k))
_ledger_read_accessors.set_read_recent_calls_resolver(lambda *a, **k: read_recent_calls(*a, **k))
_ledger_read_accessors.set_read_recorded_call_intents_resolver(lambda *a, **k: read_recorded_call_intents(*a, **k))
_ledger_read_accessors.set_read_recorded_call_total_resolver(lambda *a, **k: read_recorded_call_total(*a, **k))
_ledger_read_accessors.set_read_spend_aggregates_resolver(lambda *a, **k: read_spend_aggregates(*a, **k))
_ledger_read_accessors.set_read_spend_events_resolver(lambda *a, **k: read_spend_events(*a, **k))

from ...ledger import SPEND_EVENT_NANO_COLUMNS

_SPEND_EVENT_SQL_SUBSTITUTIONS = {
    "realtime_nano": SPEND_EVENT_NANO_COLUMNS["realtime_usd"],
    "est_nano": SPEND_EVENT_NANO_COLUMNS["est_chat_usd"],
    "subscription_nano": SPEND_EVENT_NANO_COLUMNS["subscription_usd"],
    "nano": NANO_USD_PER_USD,
}
CC_ESTIMATE_NANO_COLUMN = _SPEND_EVENT_SQL_SUBSTITUTIONS["est_nano"]
CC_ESTIMATE_LEGACY_COLUMN = next(legacy_column for legacy_column, nano_column in SPEND_EVENT_NANO_COLUMNS.items()
                                 if nano_column == CC_ESTIMATE_NANO_COLUMN)
_SPEND_EVENT_SQL_SUBSTITUTIONS["est_value"] = f"{CC_ESTIMATE_NANO_COLUMN}/{NANO_USD_PER_USD}.0"
DELEGATE_INVOICED_MONTHS_SQL = _DELEGATE_INVOICED_MONTHS_SQL_TEMPLATE.format(**_SPEND_EVENT_SQL_SUBSTITUTIONS)
INVOICE_OVERAGE_MONTH_SQL = _INVOICE_OVERAGE_MONTH_SQL_TEMPLATE.format(**_SPEND_EVENT_SQL_SUBSTITUTIONS)
CC_SPEND_OVERVIEW_SQL = _CC_SPEND_OVERVIEW_SQL_TEMPLATE.format(**_SPEND_EVENT_SQL_SUBSTITUTIONS)
CC_TOP_CONVERSATIONS_SQL = _CC_TOP_CONVERSATIONS_SQL_TEMPLATE.format(**_SPEND_EVENT_SQL_SUBSTITUTIONS)
CC_CONVERSATION_COST_SQL = _CC_CONVERSATION_COST_SQL_TEMPLATE.format(**_SPEND_EVENT_SQL_SUBSTITUTIONS)
CC_OVERFLOW_COLUMNS = tuple(value.format(**_SPEND_EVENT_SQL_SUBSTITUTIONS)
                            for value in _CC_OVERFLOW_COLUMNS_TEMPLATE)
CC_ATTRIBUTION_MONTH_COLUMNS = tuple(value.format(**_SPEND_EVENT_SQL_SUBSTITUTIONS)
                                     for value in _CC_ATTRIBUTION_MONTH_COLUMNS_TEMPLATE)
CC_ATTRIBUTION_WINDOW_COLUMNS = tuple(value.format(**_SPEND_EVENT_SQL_SUBSTITUTIONS)
                                      for value in _CC_ATTRIBUTION_WINDOW_COLUMNS_TEMPLATE)
CC_ATTRIBUTION_FALLBACK_COLUMNS = tuple(value.format(**_SPEND_EVENT_SQL_SUBSTITUTIONS)
                                        for value in _CC_ATTRIBUTION_FALLBACK_COLUMNS_TEMPLATE)
READ_DELEGATE_OVERAGE_EVIDENCE_COLUMNS = tuple(
    value.format(**_SPEND_EVENT_SQL_SUBSTITUTIONS)
    for value in _READ_DELEGATE_OVERAGE_EVIDENCE_COLUMNS_TEMPLATE)


# Expose ledger_read's table probe + routing-history read + calls-table name to modules that must not import ledger_read — breaks the route_realized→ledger_read cycle.
set_ledger_read_accessors(ledger_read_table_exists, read_routing_history_report, LEDGER_CALLS_TABLE,
                          read_cost_integrity_buckets, LedgerReadSchemaError,
                          effective_ledger_admission_deadline, LedgerReadError)

from ..reference_data import models as _reference_data_models  # noqa: F401,E402


LANE_REFUSAL_LOOKBACK_HOURS = 24
LANE_REFUSAL_BASIS = "lane_refusal"


def _read_lane_refusal_decisions(cutoff_normalized):
    from .ledger_read_accessors import resolve_read_ledger_sql
    cutoff_bound = bind_ledger_time_bound(cutoff_normalized)
    request = LedgerSQLReadRequest(
        "SELECT requested_model, why, COUNT(*) FROM decisions WHERE basis=? AND ts>=? "
        "GROUP BY requested_model, why ORDER BY requested_model, why",
        (LANE_REFUSAL_BASIS, cutoff_bound))
    return resolve_read_ledger_sql(request)


def lane_failure_visibility_lines():
    """Return red diagnostics with the recorded fix and the registered reprobe option."""
    import datetime
    from pathlib import Path
    from ... import config
    from ...store.reference_data import LANE_REPROBE_COMMAND, all_lanes, resolve_lane_unserved_ids
    from ...store.spend_search.ledger_read_accessors import resolve_ledger_read_table_exists
    from .call_time_disclosure import attach_call_time_disclosure, build_call_time_disclosure, get_call_time_disclosure

    lines = []
    for lane in all_lanes():
        for model in resolve_lane_unserved_ids(lane) or []:
            lines.append(f"🔴 lane {lane} model {model} marked unserved; fix: {LANE_REPROBE_COMMAND}")
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=LANE_REFUSAL_LOOKBACK_HOURS)
    cutoff_normalized = normalize_ledger_time_bound(cutoff.isoformat(timespec="seconds"), "cutoff")
    disclosure = build_call_time_disclosure(None, ())
    if Path(config.db_path()).exists() and resolve_ledger_read_table_exists("calls"):
        fragment, parameters = ledger_time_boundary_predicate("ts", cutoff_normalized)
        request = LedgerSQLReadRequest(
            "SELECT COALESCE(NULLIF(disposition_reason,''),'unknown'), executor, model, COUNT(*) "
            f"FROM calls WHERE outcome=? AND {fragment} GROUP BY disposition_reason, executor, model "
            "ORDER BY disposition_reason, executor, model", ("lane_failure", *parameters))
        rows = _read_call_sql_with_disclosure(request, None, (("cutoff", ">=", cutoff_normalized),))
        disclosure = get_call_time_disclosure(rows)
        for row in rows:
            failure_class, lane, model, count = row.values
            lines.append(f"🔴 lane refusal (last {LANE_REFUSAL_LOOKBACK_HOURS} h) [{failure_class}] "
                         f"{lane} {model} ({count})")
    if Path(config.db_path()).exists() and resolve_ledger_read_table_exists("decisions"):
        for row in _read_lane_refusal_decisions(cutoff_normalized):
            model, why, count = row.values
            lines.append(f"🔴 lane refusal (last {LANE_REFUSAL_LOOKBACK_HOURS} h) [unclassified] "
                         f"{model} ({count}): {why}")
    return attach_call_time_disclosure(lines, disclosure)


def print_lane_failure_visibility(indent="", *, output=None):
    """Print lane failure diagnostics on operator surfaces."""
    for line in lane_failure_visibility_lines():
        print(indent + line, file=output)

_ledger_read_accessors.set_stream_advisor_evidence_resolver(lambda *a, **k: stream_advisor_evidence(*a, **k))

_ledger_read_accessors.set_normalize_ledger_bound_or_default_resolver(normalize_ledger_bound_or_default)

_ledger_read_accessors.set_stream_bakeoff_measurements_resolver(lambda *a, **k: stream_bakeoff_measurements(*a, **k))

_ledger_read_accessors.set_stream_lane_subscription_calls_resolver(lambda *a, **k: stream_lane_subscription_calls(*a, **k))

_ledger_read_accessors.set_stream_calibration_calls_resolver(lambda *a, **k: stream_calibration_calls(*a, **k))

_ledger_read_accessors.set_stream_calibration_actuals_resolver(lambda *a, **k: stream_calibration_actuals(*a, **k))

_ledger_read_accessors.set_stream_prompt_lint_evidence_resolver(lambda *a, **k: stream_prompt_lint_evidence(*a, **k))
