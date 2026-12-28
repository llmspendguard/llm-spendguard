"""SQL predicates for the ordering of day-resolution calls timestamps."""

import datetime

from ..call_corpus import resolve_call_timestamp_contract

_call_time_bound_binder = None


# The ledger owns bound validation and its opaque bound type.
# The boundary module owns SQL assembly for calls timestamps.
# Injection keeps those responsibilities in their existing modules
# without making either module import the other in both directions.
# Ledger initialization installs a late-binding callable so replacement
# of the ledger binder by existing callers remains observable.
def set_call_time_bound_binder(binder):
    """Install the ledger's normalized-bound binder without a cyclic import."""
    global _call_time_bound_binder
    _call_time_bound_binder = binder


def _assert_call_boundary_day_shape(day):
    timestamp_contract = resolve_call_timestamp_contract()
    if datetime.datetime.strptime(day, timestamp_contract.CALL_TIMESTAMP_DAY_SHAPE).date().isoformat() != day:
        raise AssertionError("calls boundary day must have the canonical date shape")


def _call_boundary_midnight_day(bound):
    """Return the text day for a UTC or timezone-free midnight instant."""
    # Date-only strings remain ordinary text comparisons: their spelling
    # is already equal to the legacy day value. An offset other than zero
    # cannot designate the start of that text day in the UTC ledger.
    # Parsing verifies a fixed ISO timestamp, rather than guessing from
    # a suffix or treating an arbitrary prefix as a calendar date.
    day_length = resolve_call_timestamp_contract().CALL_TIMESTAMP_DAY_LENGTH
    try:
        instant = datetime.datetime.fromisoformat(bound.replace("Z", "+00:00"))
    except ValueError:
        return None
    if (len(bound) <= day_length
            or bound[:day_length] != instant.date().isoformat()
            or instant.utcoffset() not in (None, datetime.timedelta(0))
            or instant.time() != datetime.time.min):
        return None
    day = instant.date().isoformat()
    _assert_call_boundary_day_shape(day)
    return day


def ledger_recent_call_time_seek_predicate(column, bound_text):
    """An indexed lexical floor for an inclusive calls read at UTC midnight.

    The original predicate still runs after the seek: arbitrary timestamp
    spellings between the day and the bound retain their old comparison result.
    """
    return f"{column} >= ?", (_call_boundary_midnight_day(bound_text) or bound_text,)


def ledger_time_boundary_predicate(column, bound):
    """Return SQL and parameters for a normalized calls timestamp comparison."""
    # At UTC midnight the short day string represents the same instant.
    # Include that spelling on the inclusive lower side and exclude it
    # from the exclusive upper side. The remaining operators preserve
    # the ledger's established text comparison and parameter order.
    if _call_time_bound_binder is None:
        raise RuntimeError("ledger call-time bound binder has not been installed")
    text = _call_time_bound_binder(bound)
    if text is None:
        raise ValueError("a calls time predicate requires a bound")
    comparison = f"{column} {bound.operator} ?"
    day = _call_boundary_midnight_day(text)
    # A generated date literal preserves the pinned contract of one binding per bound.
    if day is not None and bound.operator == ">=":
        return f"({comparison} OR {column} = '{day}')", (text,)
    if day is not None and bound.operator == "<":
        return f"({comparison} AND {column} <> '{day}')", (text,)
    return comparison, (text,)


def ledger_column_time_predicate(column, operator, value):
    """Build a timestamp predicate or an ordinary filter for a mixed column loop."""
    # Other fields in this loop are ordinary filters, not calls timestamps.
    if column == "ts":
        return ledger_nullable_call_time_predicate(column, value, operator)
    return f"{column}{operator}?", (value,)


def ledger_table_time_predicate(table, column, bound, operator):
    """Apply calls ordering only to the calls table in a mixed-table reader."""
    # A shared reader also queries tables whose columns have other semantics.
    from .ledger_read_contracts import LEDGER_CALLS_TABLE

    if table == LEDGER_CALLS_TABLE:
        return ledger_nullable_call_time_predicate(column, bound, operator)
    if _call_time_bound_binder is None:
        raise RuntimeError("ledger call-time bound binder has not been installed")
    return f"{column} {operator} ?", (_call_time_bound_binder(bound),)


def ledger_optional_call_time_predicate(column, bound):
    """Return an optional AND clause and parameters for a calls timestamp."""
    # An absent optional filter removes the whole clause, including AND.
    if bound is None or bound == "":
        return "", ()
    fragment, params = ledger_nullable_call_time_predicate(column, bound)
    return " AND " + fragment, params


def ledger_nullable_call_time_predicate(column, bound, operator=">="):
    """Preserve a NULL comparison when an existing reader receives no bound."""
    # Some existing readers pass NULL to SQL rather than omitting a filter.
    # Preserve that behavior and the ledger binder's type validation.
    if _call_time_bound_binder is None:
        raise RuntimeError("ledger call-time bound binder has not been installed")
    if bound is None:
        return f"{column} {operator} ?", (None,)
    if not hasattr(bound, "operator"):
        return f"{column} {operator} ?", (_call_time_bound_binder(bound),)
    if bound.operator != operator:
        raise ValueError("calls time predicate operator disagrees with bound operator")
    return ledger_time_boundary_predicate(column, bound)
