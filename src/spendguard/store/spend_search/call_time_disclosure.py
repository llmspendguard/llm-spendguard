"""Per-read evidence for the legacy calls timestamp ordering contract."""

import datetime
from collections.abc import Mapping
from dataclasses import asdict, dataclass, is_dataclass, replace

from .ledger_read_contracts import LEDGER_CALLS_TABLE
from . import CALL_TIME_DISCLOSURE_RULE, CALL_TIME_NOT_APPLICABLE

CALL_TIME_NO_DAY = "no day"
CALL_TIME_NULL_BOUND = "null bound"
CALL_TIME_INSTANT_GRANULARITY = "instant"
CALL_TIME_DAY_GRANULARITY = "day"
CALL_TIME_COUNT_SQL = f"SELECT count(*) FROM {LEDGER_CALLS_TABLE} WHERE ts = ?"
CALL_TIME_OPERATORS = (">=", ">", "<=", "<")


@dataclass(frozen=True)
class CallTimeBoundDisclosure:
    parameter: str
    operator: str
    bound_text: str
    day: str
    day_resolution_rows: int | str
    included: object
    granularity: str = CALL_TIME_INSTANT_GRANULARITY


@dataclass(frozen=True)
class CallTimeDisclosure:
    rule_id: str
    bounds: tuple[CallTimeBoundDisclosure, ...]

    @property
    def no_bounds(self):
        return not self.bounds

    def to_dict(self):
        return {"rule_id": self.rule_id, "bounds": [asdict(bound) for bound in self.bounds],
                "no_bounds": self.no_bounds}


class CallTimeDisclosureMissing(LookupError):
    """The supplied value was not returned with a call-time disclosure."""


class CallTimeStreamNotStarted(LookupError):
    """The stream has not yet established its read snapshot."""


class CallTimeDisclosedIterator:
    """Keep snapshot evidence alongside the existing lazy row iterator."""

    def __init__(self, factory):
        self._disclosure = self._unfinished_exposure = None
        self._iterator = factory(self._set_call_time_stream_disclosure)

    def _set_call_time_stream_disclosure(self, disclosure):
        self._disclosure = disclosure

    @property
    def call_time_disclosure(self):
        if self._disclosure is None:
            raise CallTimeStreamNotStarted("stream not started")
        return self._disclosure

    def set_unfinished_exposure(self, exposure):
        self._unfinished_exposure = exposure

    @property
    def unfinished_exposure(self):
        """The unfinished calls this stream leaves out, or None; unknown until its snapshot is open."""
        return self._unfinished_exposure if self.call_time_disclosure else None

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._iterator)

    close = property(lambda self: self._iterator.close)


def empty_call_time_disclosed_stream():
    """Preserve the no-query empty result for an empty lane selection."""
    def iterate_empty_call_time_stream(attach):
        attach(build_call_time_disclosure(None, ()))
        yield from ()
    return CallTimeDisclosedIterator(iterate_empty_call_time_stream)


class CallTimeDisclosedTuple(tuple):
    pass


def _copy_call_time_disclosed_collection(result):
    bare = dict(result) if isinstance(result, dict) else list(result)
    return attach_call_time_disclosure(bare, result.call_time_disclosure)


class CallTimeDisclosedList(list):
    copy = _copy_call_time_disclosed_collection


class CallTimeDisclosedDict(dict):
    copy = _copy_call_time_disclosed_collection


class CallTimeDisclosedInt(int):
    pass


class CallTimeDisclosedFloat(float):
    pass


class CallTimeDisclosedNone:
    """Carry evidence for a successful read whose value is None."""

    def __init__(self, disclosure):
        self.call_time_disclosure = disclosure

    def __bool__(self):
        return False

    def __eq__(self, other):
        return other is None or isinstance(other, CallTimeDisclosedNone)

    def __hash__(self):
        return hash(None)


CALL_TIME_RESULT_TYPES = {tuple: CallTimeDisclosedTuple, list: CallTimeDisclosedList,
                          dict: CallTimeDisclosedDict, int: CallTimeDisclosedInt,
                          float: CallTimeDisclosedFloat}


def _call_time_text_day(bound_text):
    from ..call_corpus import resolve_call_timestamp_contract
    day_length = resolve_call_timestamp_contract().CALL_TIMESTAMP_DAY_LENGTH
    day = bound_text[:day_length]
    try:
        parsed = datetime.date.fromisoformat(day)
    except (TypeError, ValueError):
        return None
    return day if parsed.isoformat() == day else None


def call_time_bound_includes_day(operator, bound_text):
    """Apply the same day-start ordering used by the ledger SQL predicate."""
    from .call_time_boundary import _call_boundary_midnight_day
    if operator not in CALL_TIME_OPERATORS:
        raise ValueError("unsupported calls timestamp operator")
    day = _call_time_text_day(bound_text)
    if day is None:
        return CALL_TIME_NOT_APPLICABLE
    if bound_text == day or _call_boundary_midnight_day(bound_text) is not None:
        return operator in (">=", "<=")
    return operator in ("<=", "<")


def _prepare_call_disclosure_bound(bound):
    parameter, operator, bound_text = bound[:3]
    granularity = bound[3] if len(bound) > 3 else CALL_TIME_INSTANT_GRANULARITY
    bound_text = str(bound_text)
    day = _call_time_text_day(bound_text)
    if granularity == CALL_TIME_DAY_GRANULARITY and day is not None:
        bound_text = day
    return parameter, operator, bound_text, granularity, day


def build_call_time_disclosure(connection, bounds):
    """Probe each bound on the connection that owns the read.

    A NULL comparison and a bound without a parseable day have no day to probe;
    a missing connection likewise leaves the number of matching rows unknown.
    Both cases record the explicit not-applicable count rather than zero.
    """
    entries = []
    for bound in bounds:
        parameter, operator, bound_text, granularity, day = _prepare_call_disclosure_bound(bound)
        count = (connection.execute(CALL_TIME_COUNT_SQL, (day,)).fetchone()[0]
                 if day is not None and connection is not None else CALL_TIME_NOT_APPLICABLE)
        entries.append(CallTimeBoundDisclosure(parameter, operator, bound_text,
            day or CALL_TIME_NO_DAY, count,
            call_time_bound_includes_day(operator, bound_text), granularity))
    return CallTimeDisclosure(CALL_TIME_DISCLOSURE_RULE, tuple(entries))


def attach_call_time_disclosure(result, disclosure):
    """Preserve builtin result behavior while carrying immutable read evidence.

    Other derived builtins (slices, comprehensions, and |) lose evidence and get_call_time_disclosure raises on them.
    """
    if result is None:
        return CallTimeDisclosedNone(disclosure)
    if is_dataclass(result) and isinstance(result, Mapping):
        wrapped = replace(result)
        object.__setattr__(wrapped, "call_time_disclosure", disclosure)
        return wrapped
    result_type = CALL_TIME_RESULT_TYPES.get(type(result))
    if result_type is None:
        raise TypeError("unsupported call-time disclosure result type")
    wrapped = result_type(result)
    wrapped.call_time_disclosure = disclosure
    return wrapped


def _bind_direct_call_disclosure_bound(bound, binder):
    if bound is None or bound == CALL_TIME_NULL_BOUND:
        return bound
    return binder(bound)


def attach_direct_call_time_disclosure(result, connection, parameter, operator, bound, binder, *, available_columns=None,
                                       granularity=CALL_TIME_INSTANT_GRANULARITY):
    """Attach a single optional normalized bound on an already-owned connection."""
    if bound is not None and available_columns is not None and "ts" not in available_columns:
        # The legacy settlement reader explicitly accepts a missing calls schema.
        # Its unchanged result cannot carry a truthful equality-probe disclosure.
        return result
    bound_text = _bind_direct_call_disclosure_bound(bound, binder)
    bounds = () if bound is None else ((parameter, operator, bound_text, granularity),)
    return attach_call_time_disclosure(result, build_call_time_disclosure(connection, bounds))


def get_call_time_disclosure(result):
    if isinstance(result, CallTimeDisclosure):
        return result
    try:
        return result.call_time_disclosure
    except AttributeError as error:
        raise CallTimeDisclosureMissing("result has no call-time disclosure") from error
