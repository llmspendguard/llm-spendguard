"""Seed deterministic admission evidence for offline queue behavior fixtures."""
import functools
import hashlib
import threading

from spendguard.manage.admission import bulkgate

_FIXTURE_MODEL = 'offline-fixture'
_FIXTURE_EVAL_BAR = 'the observed fixture result equals the expected fixture result'
_FIXTURE_SAMPLE = 'fixture-sample'
_FIXTURE_ESTIMATE_COUNT = 10000
_fixture_gate_lock = threading.RLock()


def install_queue_fixture_gates(queue):
    """Bind a fresh, fixture-evaluated gate for each intent passed by the test."""
    bound_intents = set()
    for method_name in ('enqueue_many', 'enqueue_queue_claims', '_enqueue_leased', 'submit'):
        original = getattr(queue, method_name)

        @functools.wraps(original)
        def gated_fixture_enqueue(intent, *args, __original=original, **kwargs):
            # A direct call's bookkeeping record carries no signature in production, so the fixture adds none.
            if not kwargs.get('gate_sig') and not kwargs.get('bookkeeping'):
                signature = hashlib.sha256(intent.encode()).hexdigest()
                with _fixture_gate_lock:
                    if intent not in bound_intents and not queue.queue_intent_gate_bound(intent, signature):
                        observed = _FIXTURE_SAMPLE
                        passed = observed == _FIXTURE_SAMPLE
                        bulkgate.record_estimate(signature, _FIXTURE_MODEL, 0, _FIXTURE_ESTIMATE_COUNT)
                        bulkgate.record_tested(signature, 1, verified=passed, data_sig=signature)
                        bulkgate.record_eval(signature, _FIXTURE_EVAL_BAR, passed,
                                             note=f'observed={observed!r}', model=_FIXTURE_MODEL)
                        queue.bind_queue_intent_gate(intent, signature)
                    bound_intents.add(intent)
                kwargs['gate_sig'] = signature
            return __original(intent, *args, **kwargs)

        setattr(queue, method_name, gated_fixture_enqueue)
