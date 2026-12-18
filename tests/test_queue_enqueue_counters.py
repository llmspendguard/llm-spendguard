"""Counters distinguish reuse of a finished claim from new work after collection."""
import os
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-enqueue-counters-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
from _queue_gated_fixture import install_queue_fixture_gates
from spendguard import lane_queue as queue
install_queue_fixture_gates(queue)

COMMON_ENQUEUE_STATEMENT_COUNT = 2
COALESCED_ENQUEUE_STATEMENT_COUNT = 1
CLAIM_JOIN_STATEMENT_COUNT = COALESCED_ENQUEUE_STATEMENT_COUNT + 1


def prove_queue_enqueue_counter_separation():
    intent = "counter-proof"
    claims = queue.enqueue_queue_claims(intent, ["first", "second", "third"])
    joins = queue.enqueue_queue_claims(intent, ["first", "first"])
    assert all(claim["id"] == claims[0]["id"] for claim in joins)
    plain = queue.enqueue(intent, "second")
    assert queue.enqueue(intent, "second") == plain
    assert queue.enqueue(intent, "second") == plain
    leased = queue.lease(1)[0]
    assert leased["id"] == claims[0]["id"]
    assert queue.settle(leased["id"], {"text": "result"})
    finished = queue.enqueue_queue_claims(intent, ["first"])
    queue.acknowledge_collected_results([claims[0], *joins, *finished])
    again = queue.enqueue_queue_claims(intent, ["first", "first"], dedup=False)
    assert len({claim["id"] for claim in again}) == 2
    status = queue.queue_depth()
    assert status["claim_inflight_joins"] == 2, status
    assert status["claim_finished_joins"] == 1, status
    assert status["resubmitted_enqueues"] == 2, status
    assert all(isinstance(value, int) for value in status.values()), status
    from spendguard.interface.capability_cli_parsing import registered_cli_option_token
    from spendguard.interface.capability_registry import CAPABILITIES
    from spendguard.interface.capability_surface_generation import capability_contract_documentation
    from spendguard.interface.capability_cli_help_generation import build_capability_cli_help_root
    capability = next(cap for cap in CAPABILITIES if cap.id == "C220")
    description = registered_cli_option_token("lanes/--queue", "help")
    assert description == capability.description
    assert "outcome-record retention window" in description and "older outcomes are purged" in description
    assert "lower bounds" in description and "plain joins" in description
    assert description in capability_contract_documentation(capability, capability.variants[0])
    parser = build_capability_cli_help_root()
    lanes_parser = next(action for action in parser._actions if hasattr(action, "choices") and action.choices).choices["lanes"]
    queue_action = next(action for action in lanes_parser._actions if "--queue" in action.option_strings)
    assert queue_action.help == description



def prove_queue_common_enqueue_statement_floor():
    import contextlib
    statements = []
    assert queue.enqueue("statement-floor", "warmup") is not None
    original = queue._queue_op
    original_gate = queue._require_queue_gate

    @contextlib.contextmanager
    def traced_queue_operation():
        with original() as connection:
            connection.set_trace_callback(statements.append)
            try:
                yield connection
            finally:
                connection.set_trace_callback(None)

    queue._queue_op = traced_queue_operation
    queue._require_queue_gate = lambda *args: None
    try:
        assert queue.enqueue("statement-floor", "unique-task") is not None
        operations = [statement for statement in statements
                      if statement.split()[0].upper() not in {"BEGIN", "COMMIT", "ROLLBACK"}]
        assert len(operations) == COMMON_ENQUEUE_STATEMENT_COUNT, operations
        statements.clear()
        assert queue.enqueue("statement-floor", "unique-task") is not None
        operations = [statement for statement in statements
                      if statement.split()[0].upper() not in {"BEGIN", "COMMIT", "ROLLBACK"}]
        assert len(operations) == COALESCED_ENQUEUE_STATEMENT_COUNT, operations
        statements.clear()
        assert queue.enqueue_queue_claims("statement-floor", ["unique-task"])
    finally:
        queue._queue_op = original
        queue._require_queue_gate = original_gate
    operations = [statement for statement in statements
                  if statement.split()[0].upper() not in {"BEGIN", "COMMIT", "ROLLBACK"}]
    assert len(operations) == CLAIM_JOIN_STATEMENT_COUNT, operations


if __name__ == "__main__":
    prove_queue_enqueue_counter_separation()
    prove_queue_common_enqueue_statement_floor()
    print("PASS prove_queue_enqueue_counter_separation")
