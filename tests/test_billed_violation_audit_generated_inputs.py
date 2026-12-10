"""Generated audit records and damaged storage exercise the delivery invariants."""
import inspect
import json
import os
import random
import sqlite3
import sys
from collections import Counter
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from spendguard import bulkgate, config
from spendguard.manage.admission import billed_ceiling_scope as ceiling
from spendguard.manage.admission import budget, admission_accessors
from spendguard.store import configuration
from spendguard.store.configuration import BILLED_VIOLATION_REQUIRED_FIELDS
from spendguard.store.money_ledger import ledger_deadletter
from spendguard.store.money_ledger.ledger_deadletter import drain_spend_deadletter_events
from spendguard.store.configuration import config as audit_ledger_config

AUDIT_GENERATOR_SEEDS = tuple(range(12))
AUDIT_GENERATOR_SWEEP_ENV = "SPENDGUARD_AUDIT_GENERATOR_SEEDS"
AUDIT_GENERATED_SPOOL_NAME = "generated-audit-spool.jsonl"
AUDIT_LONG_STRING_LENGTH = 8192
AUDIT_SCOPE_CEILING = 1
AUDIT_LARGE_FLOAT = 1e200
AUDIT_TINY_FLOAT = 1e-200
AUDIT_INVALID_UTF8_PREFIX = 255
AUDIT_RANDOM_BYTE_COUNT = 8
AUDIT_ARBITRARY_LINE_BYTES = tuple(range(32, 127)) + tuple(range(128, 192))
AUDIT_CATEGORY_NAMES = frozenset(("null", "bool", "number", "string", "array", "object", "nested",
    "empty", "long", "non_ascii", "surrogate", "nul", "large_float", "tiny_float", "missing", "extra",
    "invalid_utf8", "truncated", "empty_line", "non_json", "legacy", "invalid_omissions"))


def generated_audit_values(seed, coverage):
    """Generate each grammar production, then shuffle it deterministically."""
    values = [("null", None), ("bool", bool(seed % 2)), ("number", seed), ("string", str(seed)),
        ("array", [seed]), ("object", {"value": seed}),
        ("invalid_omissions", {"construction_omitted_fields": {"invalid": seed}, "value": seed}),
        ("nested", {"list": [None, True, seed, "text", [], {}]}), ("empty", ""),
        ("long", "x" * AUDIT_LONG_STRING_LENGTH), ("non_ascii", "café"),
        ("surrogate", "\ud800"), ("nul", "\x00"), ("large_float", AUDIT_LARGE_FLOAT),
        ("tiny_float", AUDIT_TINY_FLOAT)]
    random.Random(seed).shuffle(values)
    for category, value in values:
        coverage[category] += 1
        yield value


def install_generated_audit_mutation(mutation):
    """Inject the historical failure at its owning boundary, as in the scope model."""
    if mutation in {"utf8-digest", "text-fetch", "reader-raises"}:
        target = (audit_ledger_config.record_billed_scope_violation if mutation == "utf8-digest"
                  else audit_ledger_config.read_billed_scope_violations)
        source = inspect.getsource(target)
        old, new = {"utf8-digest": ('detail.encode("ascii")', 'detail.encode("utf-8")'),
                    "text-fetch": ('CAST(detail AS BLOB)', 'detail'),
                    "reader-raises": ('ValueError, TypeError, AttributeError, UnicodeDecodeError, RecursionError, MemoryError',
                                      'TypeError, AttributeError, RecursionError, MemoryError')}[mutation]
        # A UTF-8 digest fails only if JSON contains a surrogate, as in the old writer.
        if mutation == "utf8-digest":
            source = source.replace('ensure_ascii=True', 'ensure_ascii=False')
        assert old in source
        namespace = audit_ledger_config.__dict__
        exec(compile(source.replace(old, new), inspect.getsourcefile(target), "exec"), namespace)
        setattr(configuration, target.__name__, namespace[target.__name__])
        if mutation != "utf8-digest":
            config.read_billed_scope_violations = namespace[target.__name__]
    elif mutation == "strict-replay":
        ledger_deadletter.validate_spooled_billed_violation = lambda record: (
            None if BILLED_VIOLATION_REQUIRED_FIELDS <= record.keys()
            else (_ for _ in ()).throw(ValueError("incomplete violation")))
    elif mutation == "write-raises":
        ceiling._deliver_billed_records_safely = lambda pending, errors: ceiling._record_all_billed_violations(pending)
        ceiling._record_all_billed_violations = lambda pending: configuration.record_billed_scope_violation(
            pending[0][0].label, pending[0][1], late=pending[0][2])
    else:
        raise ValueError(f"unknown mutation: {mutation}")


def check_generated_billed_audit(seed_count):
    """Check durable delivery and hostile rows/spools across every generated production."""
    coverage = Counter()
    path = Path(config.db_path()).parent / AUDIT_GENERATED_SPOOL_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    stderr = StringIO()
    with redirect_stderr(stderr), patch.object(budget, "spend_event_retry_paths", return_value=(path,)):
        for seed in range(seed_count):
            for index, value in enumerate(generated_audit_values(seed, coverage)):
                scope = ceiling.BilledCeilingState(AUDIT_SCOPE_CEILING)
                record = {"scope_id": scope.scope_id, "sequence": index, "intent": value,
                    "model": value, "reserved": value, "settled": value, "outcome": value,
                    "late_violation": False, "process_id": os.getpid(), "extra": value}
                # Arbitrary top-level records take the same direct and spooled path.
                ceiling._deliver_billed_records_safely([(scope, value, False)], [])
                with (patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("injected event failure"))):
                    ceiling._deliver_billed_records_safely([(scope, value, False)], [])
                raw_report = drain_spend_deadletter_events([path])
                assert raw_report["committed"] == 1 and raw_report["retained"] == 0, raw_report
                with sqlite3.connect(config.db_path()) as connection:
                    encoded = [json.loads(row[0]) for row in connection.execute(
                        "SELECT CAST(detail AS BLOB) FROM billed_violation_events")]
                assert any((all(item.get(key) == val for key, val in value.items()
                                if key != "construction_omitted_fields") if isinstance(value, dict) else
                            "construction_original_content" in item and item["construction_original_content"] == value)
                           for item in encoded if isinstance(item, dict))
                coverage["extra"] += 1
                assert BILLED_VIOLATION_REQUIRED_FIELDS <= record.keys()
                if index % 3 == 0:
                    del record["process_id"]
                    coverage["legacy"] += 1
                if index % 2:
                    del record["model"]
                    record["construction_omitted_fields"] = ["model"]
                    coverage["missing"] += 1
                # Test both direct delivery and the failure -> spool -> replay path.
                ceiling._deliver_billed_records_safely([(scope, record, False)], [])
                assert config.read_billed_scope_violations(scope.scope_id)
                with patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("injected event failure")):
                    ceiling._deliver_billed_records_safely([(scope, record, False)], [])
                assert path.exists() and path.stat().st_size
                report = drain_spend_deadletter_events([path])
                assert report["committed"] == 1 and report["retained"] == 0, report
                assert config.read_billed_scope_violations(scope.scope_id)
                assert bulkgate.gate_status(scope.scope_id)["unreadable_violation_rows"] >= 0
                with (patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("event failure")),
                      patch.object(admission_accessors, "resolve_append_admission_deadletter", side_effect=OSError("spool failure"))):
                    ceiling._deliver_billed_records_safely([(scope, record, False)], [])
                assert any(item["violation"] == record for item in scope.billed_ceiling_snapshot()["violation_event_write_failures"]["records"])
                assert "spool failure" in stderr.getvalue()
                stderr.seek(0)
                stderr.truncate()
            # Every JSON top-level type occurs both as a stored row and a nested value above.
            byte_random = random.Random(seed)
            arbitrary_bytes = bytes((AUDIT_INVALID_UTF8_PREFIX,)) + bytes(
                byte_random.choice(AUDIT_ARBITRARY_LINE_BYTES)
                for _ in range(AUDIT_RANDOM_BYTE_COUNT))
            with sqlite3.connect(config.db_path()) as connection:
                for value in generated_audit_values(seed, Counter()):
                    connection.execute("INSERT INTO billed_violation_events (scope_label,detail,late) VALUES (?,?,?)",
                                       ("generated", json.dumps(value, ensure_ascii=True), 0))
                connection.execute("INSERT INTO billed_violation_events (scope_label,detail,late) VALUES (?,?,?)",
                                   ("generated", '{"truncated":', 0))
                connection.execute("INSERT INTO billed_violation_events (scope_label,detail,late) VALUES (?,CAST(? AS TEXT),?)",
                                   ("generated", sqlite3.Binary(arbitrary_bytes), 0))
            coverage["invalid_utf8"] += 1
            coverage["truncated"] += 1
            coverage["empty_line"] += 1
            malformed = arbitrary_bytes + b'\n{"truncated":\n\n'
            valid = {"billed_violation_delivery_failure": {"scope_label": scope.label,
                "violation": record, "late": False, "error": "generated"}}
            path.write_bytes(malformed + json.dumps(valid, ensure_ascii=True).encode("ascii") + b"\n")
            report = drain_spend_deadletter_events([path])
            assert report["retained"] == 3 and report["committed"] == 1, report
            assert path.read_bytes() == malformed
            path.unlink()
            stats = {}
            config.read_billed_scope_violations(None, stats=stats)
            assert stats["unreadable_violation_rows"] > 0
            assert bulkgate.gate_status("generated")["unreadable_violation_rows"] == stats["unreadable_violation_rows"]
            with sqlite3.connect(config.db_path()) as connection:
                connection.execute("DELETE FROM billed_violation_events")
    # The serialiser must preserve readable fields when a field is not JSON encodable.
    scope = ceiling.BilledCeilingState(AUDIT_SCOPE_CEILING)
    invalid = {"scope_id": scope.scope_id, "sequence": 0, "intent": object()}
    ceiling._deliver_billed_records_safely([(scope, invalid, False)], [])
    saved = config.read_billed_scope_violations(scope.scope_id)
    assert saved and "intent" in saved[0]["construction_omitted_fields"]
    coverage["non_json"] += 1
    assert AUDIT_CATEGORY_NAMES <= coverage.keys(), (AUDIT_CATEGORY_NAMES - coverage.keys())
    print(f"generated audit: PASS seeds={seed_count} categories={dict(sorted(coverage.items()))}")


if __name__ == "__main__":
    mutation = sys.argv[1] if len(sys.argv) > 1 else None
    if mutation:
        install_generated_audit_mutation(mutation)
    try:
        check_generated_billed_audit(int(os.environ.get(AUDIT_GENERATOR_SWEEP_ENV, len(AUDIT_GENERATOR_SEEDS))))
    except (AssertionError, ValueError, sqlite3.Error, OSError, TypeError) as error:
        if mutation:
            invariant = {"utf8-digest": "A1: lossless violation delivery",
                         "text-fetch": "A3: damaged rows do not hide readable violations",
                         "strict-replay": "A2: replay accepts construction fallbacks",
                         "reader-raises": "A3: damaged rows do not break readers",
                         "write-raises": "A1: delivery failures do not escape"}[mutation]
            raise AssertionError(invariant) from error
        raise
