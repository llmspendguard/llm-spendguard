"""Dependency-free runtime accessors for the call corpus."""
import threading

import functools
import sys
import types

ATTEMPT_CANCELLED_CONTEXT_KEY = "attempt_cancelled"


class AttemptLedgerCancellation:
    """Serialize attempt cancellation with its final ledger commit."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cancelled = False

    def is_set(self):
        with self._lock:
            return self._cancelled

    def set(self):
        with self._lock:
            self._cancelled = True

    def commit_if_active(self, connection):
        with self._lock:
            if self._cancelled:
                raise RuntimeError("cancelled attempt cannot commit a call row")
            connection.commit()


def _late_bind_call_corpus_module_function(resolver):
    """Preserve module-attribute dispatch while retaining safe callable fallback."""
    resolver_module_name = getattr(resolver, "__module__", None)
    resolver_function_name = getattr(resolver, "__name__", None)
    resolver_qualified_name = getattr(resolver, "__qualname__", None)
    is_top_level_function = (
        isinstance(resolver, types.FunctionType)
        and isinstance(resolver_module_name, str)
        and isinstance(resolver_function_name, str)
        and resolver_function_name != "<lambda>"
        and resolver_qualified_name == resolver_function_name
    )
    if not is_top_level_function:
        return resolver

    @functools.wraps(resolver)
    def call_current_call_corpus_module_function(*args, **kwargs):
        resolver_module = sys.modules.get(resolver_module_name)
        current_resolver = getattr(resolver_module, resolver_function_name, None)
        if not callable(current_resolver):
            current_resolver = resolver
        return current_resolver(*args, **kwargs)

    return call_current_call_corpus_module_function




def _batch_vendor_errors(batch):
    """Return the complete vendor error object in a serializable form."""
    errors = getattr(batch, "errors", None)
    return errors.model_dump() if hasattr(errors, "model_dump") else errors


class BatchNotFinishedError(RuntimeError):
    """The batch is still in progress and can be collected later."""

    def __init__(self, batch_id, state):
        self.batch_id, self.state = batch_id, state
        super().__init__(f"batch {batch_id} is not finished (state={state})")


class BatchTerminalError(RuntimeError):
    """The provider ended a batch without completing it."""

    def __init__(self, batch_id, state, reason, *, yielded=0, failed=0, missing=0, output_available=False):
        self.batch_id, self.state, self.reason = batch_id, state, reason
        self.yielded, self.failed, self.missing = yielded, failed, missing
        self.output_available = output_available
        super().__init__(f"batch {batch_id} ended (state={state}, reason={reason})")



CALL_UPPER_BOUND_NANO_COLUMN = "cost_upper_bound_nano"
CALL_OBSERVATION_NANO_COLUMNS = {column: f"{column}_nano" for column in ("cost", "input_cost_floor")}
_CONF = {"explicit": 1.0, "truncation": 1.0, "judge": 0.95, "used": 0.6, "mined": 0.5}
_local = threading.local()
_calls_module_contract = None
_calls_module_contract_lock = threading.Lock()
_calls_module_contract_consumers = []
_inbound_callio_resolvers = {}
_inbound_callio_resolver_lock = threading.Lock()


def __getattr__(attribute_name):
    """Materialize the generic inbound callio ``set_``/``resolve_`` protocol."""
    if attribute_name.startswith("set_") and attribute_name.endswith("_resolver"):
        symbol_name = attribute_name[len("set_"):-len("_resolver")]

        def set_inbound_callio_resolver(resolver):
            with _inbound_callio_resolver_lock:
                _inbound_callio_resolvers[symbol_name] = _late_bind_call_corpus_module_function(resolver)

        set_inbound_callio_resolver.__name__ = attribute_name
        globals()[attribute_name] = set_inbound_callio_resolver
        return set_inbound_callio_resolver
    if attribute_name.startswith("resolve_"):
        symbol_name = attribute_name[len("resolve_"):]

        def resolve_inbound_callio_symbol(*args, **kwargs):
            with _inbound_callio_resolver_lock:
                resolver = _inbound_callio_resolvers.get(symbol_name)
            if resolver is None:
                raise RuntimeError(f"call_corpus_accessors.{symbol_name} resolver not wired")
            return resolver(*args, **kwargs)

        resolve_inbound_callio_symbol.__name__ = attribute_name
        globals()[attribute_name] = resolve_inbound_callio_symbol
        return resolve_inbound_callio_symbol
    raise AttributeError(attribute_name)


_calls_insert_resolver = None
_calls_insert_resolver_lock = threading.Lock()
_calls_cost_summary_resolver = None
_calls_cost_summary_resolver_lock = threading.Lock()
_calls_record_call_resolver = None
_calls_record_call_resolver_lock = threading.Lock()
_calls__ensure_call_observation_schema_resolver = None
_calls__ensure_call_observation_schema_resolver_lock = threading.Lock()
_calls_call_recording_consent_enabled_resolver = None
_calls_call_recording_consent_enabled_resolver_lock = threading.Lock()
_calls_caller_resolver = None
_calls_caller_resolver_lock = threading.Lock()
_calls_check_output_resolver = None
_calls_check_output_resolver_lock = threading.Lock()
_calls_clear_retry_context_resolver = None
_calls_clear_retry_context_resolver_lock = threading.Lock()
_calls_context_resolver = None
_calls_context_resolver_lock = threading.Lock()
_calls_current_resolver = None
_calls_current_resolver_lock = threading.Lock()
_calls_fell_from_context_resolver = None
_calls_fell_from_context_resolver_lock = threading.Lock()
_calls_finalize_bakeoff_measurement_resolver = None
_calls_finalize_bakeoff_measurement_resolver_lock = threading.Lock()
_calls_flow_agg_resolver = None
_calls_flow_agg_resolver_lock = threading.Lock()
_calls_gate_internal_resolver = None
_calls_gate_internal_resolver_lock = threading.Lock()
_calls_intent_spend_resolver = None
_calls_intent_spend_resolver_lock = threading.Lock()
_calls_lane_model_outcomes_resolver = None
_calls_lane_model_outcomes_resolver_lock = threading.Lock()
_calls_mean_out_by_executor_model_resolver = None
_calls_mean_out_by_executor_model_resolver_lock = threading.Lock()
_calls_metered_realtime_by_intent_resolver = None
_calls_metered_realtime_by_intent_resolver_lock = threading.Lock()
_calls_reconcile_calls_batch_estimate_resolver = None
_calls_reconcile_calls_batch_estimate_resolver_lock = threading.Lock()
_calls_recorded_intents_resolver = None
_calls_recorded_intents_resolver_lock = threading.Lock()
_calls_redirect_context_resolver = None
_calls_redirect_context_resolver_lock = threading.Lock()
_calls_set_context_resolver = None
_calls_set_context_resolver_lock = threading.Lock()
_calls_tested_recently_resolver = None
_calls_tested_recently_resolver_lock = threading.Lock()


def _set_calls_resolver(resolver_name, resolver, resolver_lock):
    with resolver_lock:
        globals()[resolver_name] = _late_bind_call_corpus_module_function(resolver)


def _resolve_calls_provider(resolver_name, resolver_lock, display_name, args, kwargs):
    with resolver_lock:
        resolver = globals()[resolver_name]
    if resolver is None:
        raise RuntimeError(f"calls {display_name} resolver is not wired")
    return resolver(*args, **kwargs)


def set_calls_module_contract(calls_module_contract):
    """Wire the eagerly imported calls module for identity-sensitive compatibility surfaces."""
    global _calls_module_contract
    with _calls_module_contract_lock:
        _calls_module_contract = calls_module_contract
        calls_module_contract_consumers = tuple(_calls_module_contract_consumers)
    for calls_module_contract_consumer in calls_module_contract_consumers:
        calls_module_contract_consumer(calls_module_contract)


def resolve_calls_module_contract():
    """Return the calls module identity without creating an importer edge to it."""
    with _calls_module_contract_lock:
        calls_module_contract = _calls_module_contract
    if calls_module_contract is None:
        raise RuntimeError("calls module contract is not wired")
    return calls_module_contract


def register_calls_module_contract_consumer(calls_module_contract_consumer):
    """Register an identity-sensitive consumer without importing calls there."""
    with _calls_module_contract_lock:
        _calls_module_contract_consumers.append(calls_module_contract_consumer)
        calls_module_contract = _calls_module_contract
    if calls_module_contract is not None:
        calls_module_contract_consumer(calls_module_contract)


def set_calls_insert_resolver(calls_insert_resolver):
    """Wire the resolver for inserting call-corpus rows."""
    global _calls_insert_resolver
    with _calls_insert_resolver_lock:
        _calls_insert_resolver = _late_bind_call_corpus_module_function(calls_insert_resolver)


def resolve_calls_insert(*args, **kwargs):
    """Insert a call-corpus row through the eagerly wired provider."""
    with _calls_insert_resolver_lock:
        calls_insert_resolver = _calls_insert_resolver
    if calls_insert_resolver is None:
        raise RuntimeError("calls insert resolver is not wired")
    return calls_insert_resolver(*args, **kwargs)


def set_calls_cost_summary_resolver(calls_cost_summary_resolver):
    """Wire the resolver for summarizing call-corpus costs."""
    global _calls_cost_summary_resolver
    with _calls_cost_summary_resolver_lock:
        _calls_cost_summary_resolver = _late_bind_call_corpus_module_function(calls_cost_summary_resolver)


def resolve_calls_cost_summary(*args, **kwargs):
    """Summarize call-corpus costs through the eagerly wired provider."""
    with _calls_cost_summary_resolver_lock:
        calls_cost_summary_resolver = _calls_cost_summary_resolver
    if calls_cost_summary_resolver is None:
        raise RuntimeError("calls cost summary resolver is not wired")
    return calls_cost_summary_resolver(*args, **kwargs)


def set_calls_record_call_resolver(calls_record_call_resolver):
    """Wire the resolver for recording call-corpus rows."""
    global _calls_record_call_resolver
    with _calls_record_call_resolver_lock:
        _calls_record_call_resolver = _late_bind_call_corpus_module_function(calls_record_call_resolver)


def resolve_calls_record_call(*args, **kwargs):
    """Record a call-corpus row through the eagerly wired provider."""
    with _calls_record_call_resolver_lock:
        calls_record_call_resolver = _calls_record_call_resolver
    if calls_record_call_resolver is None:
        raise RuntimeError("calls record call resolver is not wired")
    return calls_record_call_resolver(*args, **kwargs)


def set_calls__ensure_call_observation_schema_resolver(resolver):
    _set_calls_resolver("_calls__ensure_call_observation_schema_resolver", resolver, _calls__ensure_call_observation_schema_resolver_lock)

def resolve_calls__ensure_call_observation_schema(*args, **kwargs):
    return _resolve_calls_provider("_calls__ensure_call_observation_schema_resolver", _calls__ensure_call_observation_schema_resolver_lock, "_ensure_call_observation_schema", args, kwargs)

def set_calls_call_recording_consent_enabled_resolver(resolver):
    _set_calls_resolver("_calls_call_recording_consent_enabled_resolver", resolver, _calls_call_recording_consent_enabled_resolver_lock)

def resolve_calls_call_recording_consent_enabled(*args, **kwargs):
    return _resolve_calls_provider("_calls_call_recording_consent_enabled_resolver", _calls_call_recording_consent_enabled_resolver_lock, "call_recording_consent_enabled", args, kwargs)

def set_calls_caller_resolver(resolver):
    _set_calls_resolver("_calls_caller_resolver", resolver, _calls_caller_resolver_lock)

def resolve_calls_caller(*args, **kwargs):
    return _resolve_calls_provider("_calls_caller_resolver", _calls_caller_resolver_lock, "caller", args, kwargs)

def set_calls_check_output_resolver(resolver):
    _set_calls_resolver("_calls_check_output_resolver", resolver, _calls_check_output_resolver_lock)

def resolve_calls_check_output(*args, **kwargs):
    return _resolve_calls_provider("_calls_check_output_resolver", _calls_check_output_resolver_lock, "check_output", args, kwargs)

def set_calls_clear_retry_context_resolver(resolver):
    _set_calls_resolver("_calls_clear_retry_context_resolver", resolver, _calls_clear_retry_context_resolver_lock)

def resolve_calls_clear_retry_context(*args, **kwargs):
    return _resolve_calls_provider("_calls_clear_retry_context_resolver", _calls_clear_retry_context_resolver_lock, "clear_retry_context", args, kwargs)

def set_calls_context_resolver(resolver):
    _set_calls_resolver("_calls_context_resolver", resolver, _calls_context_resolver_lock)

def resolve_calls_context(*args, **kwargs):
    return _resolve_calls_provider("_calls_context_resolver", _calls_context_resolver_lock, "context", args, kwargs)

def set_calls_current_resolver(resolver):
    _set_calls_resolver("_calls_current_resolver", resolver, _calls_current_resolver_lock)

def resolve_calls_current(*args, **kwargs):
    return _resolve_calls_provider("_calls_current_resolver", _calls_current_resolver_lock, "current", args, kwargs)

def set_calls_fell_from_context_resolver(resolver):
    _set_calls_resolver("_calls_fell_from_context_resolver", resolver, _calls_fell_from_context_resolver_lock)

def resolve_calls_fell_from_context(*args, **kwargs):
    return _resolve_calls_provider("_calls_fell_from_context_resolver", _calls_fell_from_context_resolver_lock, "fell_from_context", args, kwargs)

def set_calls_finalize_bakeoff_measurement_resolver(resolver):
    _set_calls_resolver("_calls_finalize_bakeoff_measurement_resolver", resolver, _calls_finalize_bakeoff_measurement_resolver_lock)

def resolve_calls_finalize_bakeoff_measurement(*args, **kwargs):
    return _resolve_calls_provider("_calls_finalize_bakeoff_measurement_resolver", _calls_finalize_bakeoff_measurement_resolver_lock, "finalize_bakeoff_measurement", args, kwargs)

def set_calls_flow_agg_resolver(resolver):
    _set_calls_resolver("_calls_flow_agg_resolver", resolver, _calls_flow_agg_resolver_lock)

def resolve_calls_flow_agg(*args, **kwargs):
    return _resolve_calls_provider("_calls_flow_agg_resolver", _calls_flow_agg_resolver_lock, "flow_agg", args, kwargs)

def set_calls_gate_internal_resolver(resolver):
    _set_calls_resolver("_calls_gate_internal_resolver", resolver, _calls_gate_internal_resolver_lock)

def resolve_calls_gate_internal(*args, **kwargs):
    return _resolve_calls_provider("_calls_gate_internal_resolver", _calls_gate_internal_resolver_lock, "gate_internal", args, kwargs)

def set_calls_intent_spend_resolver(resolver):
    _set_calls_resolver("_calls_intent_spend_resolver", resolver, _calls_intent_spend_resolver_lock)

def resolve_calls_intent_spend(*args, **kwargs):
    return _resolve_calls_provider("_calls_intent_spend_resolver", _calls_intent_spend_resolver_lock, "intent_spend", args, kwargs)

def set_calls_lane_model_outcomes_resolver(resolver):
    _set_calls_resolver("_calls_lane_model_outcomes_resolver", resolver, _calls_lane_model_outcomes_resolver_lock)

def resolve_calls_lane_model_outcomes(*args, **kwargs):
    return _resolve_calls_provider("_calls_lane_model_outcomes_resolver", _calls_lane_model_outcomes_resolver_lock, "lane_model_outcomes", args, kwargs)

def set_calls_mean_out_by_executor_model_resolver(resolver):
    _set_calls_resolver("_calls_mean_out_by_executor_model_resolver", resolver, _calls_mean_out_by_executor_model_resolver_lock)

def resolve_calls_mean_out_by_executor_model(*args, **kwargs):
    return _resolve_calls_provider("_calls_mean_out_by_executor_model_resolver", _calls_mean_out_by_executor_model_resolver_lock, "mean_out_by_executor_model", args, kwargs)

def set_calls_metered_realtime_by_intent_resolver(resolver):
    _set_calls_resolver("_calls_metered_realtime_by_intent_resolver", resolver, _calls_metered_realtime_by_intent_resolver_lock)

def resolve_calls_metered_realtime_by_intent(*args, **kwargs):
    return _resolve_calls_provider("_calls_metered_realtime_by_intent_resolver", _calls_metered_realtime_by_intent_resolver_lock, "metered_realtime_by_intent", args, kwargs)

def set_calls_reconcile_calls_batch_estimate_resolver(resolver):
    _set_calls_resolver("_calls_reconcile_calls_batch_estimate_resolver", resolver, _calls_reconcile_calls_batch_estimate_resolver_lock)

def resolve_calls_reconcile_calls_batch_estimate(*args, **kwargs):
    return _resolve_calls_provider("_calls_reconcile_calls_batch_estimate_resolver", _calls_reconcile_calls_batch_estimate_resolver_lock, "reconcile_calls_batch_estimate", args, kwargs)

def set_calls_recorded_intents_resolver(resolver):
    _set_calls_resolver("_calls_recorded_intents_resolver", resolver, _calls_recorded_intents_resolver_lock)

def resolve_calls_recorded_intents(*args, **kwargs):
    return _resolve_calls_provider("_calls_recorded_intents_resolver", _calls_recorded_intents_resolver_lock, "recorded_intents", args, kwargs)

def set_calls_redirect_context_resolver(resolver):
    _set_calls_resolver("_calls_redirect_context_resolver", resolver, _calls_redirect_context_resolver_lock)

def resolve_calls_redirect_context(*args, **kwargs):
    return _resolve_calls_provider("_calls_redirect_context_resolver", _calls_redirect_context_resolver_lock, "redirect_context", args, kwargs)

def set_calls_set_context_resolver(resolver):
    _set_calls_resolver("_calls_set_context_resolver", resolver, _calls_set_context_resolver_lock)

def resolve_calls_set_context(*args, **kwargs):
    return _resolve_calls_provider("_calls_set_context_resolver", _calls_set_context_resolver_lock, "set_context", args, kwargs)

def set_calls_tested_recently_resolver(resolver):
    _set_calls_resolver("_calls_tested_recently_resolver", resolver, _calls_tested_recently_resolver_lock)

def resolve_calls_tested_recently(*args, **kwargs):
    return _resolve_calls_provider("_calls_tested_recently_resolver", _calls_tested_recently_resolver_lock, "tested_recently", args, kwargs)




# Family accounting reads each matching intent separately because incomplete
# settlements make the entire aggregate unknowable, including when another
# member of the family has a complete and otherwise usable ledger entry.
# The query uses SQLite's prefix comparison to preserve literal prefix matching;
# wildcard characters in an intent do not acquire LIKE-pattern semantics.
# Exact intent accounting retains its original equality predicate.
# Nano-dollar rows take precedence over their legacy floating-point value,
# while older rows fall back to the corresponding legacy cost column.
# Callers supply the schema and conversion factor from the owning corpus so
# this module remains independent of ledger and configuration imports.

def _family_settlement_disclosure_bounds(since, family):
    return (("since", ">=", since),) if family or since is not None else ()


def check_family_intent_settlements(connection, since, intent, family, read_totals, settlement_error,
                                    read_identities=None):
    """Reject a partial settlement for every intent included in the requested window."""
    ledger_nullable_call_time_predicate = __getattr__("resolve_ledger_nullable_call_time_predicate")
    bind_ledger_time_bound = __getattr__("resolve_bind_ledger_time_bound")
    normalize_ledger_time_bound = __getattr__("resolve_normalize_ledger_time_bound")
    require_ledger_time_bound = __getattr__("resolve_require_ledger_time_bound")
    since = normalize_ledger_time_bound(since, "since")
    require_ledger_time_bound(since, "since")
    since_bound = bind_ledger_time_bound(since)
    time_predicate, time_parameters = ledger_nullable_call_time_predicate("ts", since, bound_text=since_bound)
    labels = [intent]
    if family:
        labels = [row[0] for row in connection.execute(
            f"SELECT DISTINCT intent FROM calls WHERE substr(intent, 1, length(?)) = ? AND {time_predicate}",
            (intent, intent, *time_parameters))]
    for label in labels:
        incomplete = read_totals(connection, since=since_bound, intent=label)
        if incomplete["n"]:
            named = (read_identities(connection, since_bound, intent=label),) if read_identities else ()
            raise settlement_error(incomplete["n"], incomplete["input_cost_floor"], *named)
    return __getattr__("resolve_attach_corpus_call_time_disclosure")(
        None, connection, _family_settlement_disclosure_bounds(since_bound, family))



def query_intent_spend_total(connection, available_columns, cut, intent, family, _prefer_nano_else_legacy_column, nano_columns, nano_per_usd):
    ledger_nullable_call_time_predicate = __getattr__("resolve_ledger_nullable_call_time_predicate")
    normalize_ledger_time_bound = __getattr__("resolve_normalize_ledger_time_bound")
    require_ledger_time_bound = __getattr__("resolve_require_ledger_time_bound")
    cut = normalize_ledger_time_bound(cut, "cut")
    require_ledger_time_bound(cut, "cut")
    time_predicate, time_parameters = ledger_nullable_call_time_predicate("ts", cut)
    legacy_cost_column, nano_cost_column = next(iter(nano_columns.items()))
    selected_cost_column = _prefer_nano_else_legacy_column(
        available_columns, nano_cost_column, legacy_cost_column)
    if selected_cost_column is None:
        raise RuntimeError("Calls ledger has no cost column")
    if selected_cost_column == nano_cost_column:
        # A call closed at an operator's upper bound has no measured cost; the cap counts the bound instead.
        upper_bound = f", {CALL_UPPER_BOUND_NANO_COLUMN}" if CALL_UPPER_BOUND_NANO_COLUMN in available_columns else ""
        cost_expression = (
        f"COALESCE({nano_cost_column}, ROUND({legacy_cost_column} * {nano_per_usd}){upper_bound})")
        total_expression = f"COALESCE(SUM({cost_expression}),0)/{nano_per_usd}.0"
    else:
        total_expression = f"COALESCE(SUM({legacy_cost_column}),0)"
    predicate = "substr(intent, 1, length(?)) = ?" if family else "intent=?"
    parameters = (intent, intent, *time_parameters) if family else (intent, *time_parameters)
    total = connection.execute(
        f"SELECT {total_expression} FROM calls WHERE {predicate} AND {time_predicate}", parameters).fetchone()[0]
    return __getattr__("resolve_attach_corpus_call_time_disclosure")(
        total, connection, (("cut", ">=", time_parameters[0]),))
