"""Generated audit records and damaged storage exercise the delivery invariants."""
import copy
import inspect
import json
import math
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from contextlib import redirect_stderr
from io import StringIO
from enum import Enum, IntEnum, StrEnum
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard import bulkgate, config
from spendguard.manage.admission import billed_ceiling_scope as ceiling
from spendguard.manage.admission import admission_accessors, budget
from spendguard.store import configuration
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
AUDIT_DEEP_NESTING = 1200
AUDIT_HUGE_INTEGER = 1 << 64
AUDIT_SQLITE_INTEGER_BOUND = 1 << 63
AUDIT_MUTATION_INVARIANTS = {
    "string-subclass-rendered": "Z1: string subclass content",
    "interrupt-swallowed": "Z2: interrupt propagates",
    "snapshot-shares-list": "Z3: snapshot shares mutable state",
    "unreadable-count-zero": "A3: unreadable count",
    "text-fetch": "A3: damaged rows do not hide readable violations",
    "reader-raises": "A3: damaged rows do not break readers",
    "write-raises": "A1: delivery failures do not escape",
    "coercion-bypass": "A0: intent is not primitive",
    "label-unescaped": "A2: label cannot be stored",
    "repr-unguarded": "A1: rendering escaped",
    "empty-mapping-readable": "A3: incomplete mapping readable",
}
AUDIT_VERIFY_MUTATIONS_ARGUMENT = "--verify-mutations"
AUDIT_CATEGORY_NAMES = frozenset(("null", "bool", "number", "string", "array", "object", "nested",
    "empty", "long", "non_ascii", "surrogate", "nul", "large_float", "tiny_float", "mixed_keys",
    "cycle", "bytes", "set", "repr_error", "str_error", "json_error", "deep", "nonfinite",
    "str_enum", "str_mix_enum", "str_subclass", "int_enum", "huge_int", "hostile_repr"))


class GeneratedAuditReprError:
    def __repr__(self):
        raise RuntimeError("generated repr error")


class GeneratedAuditStrError:
    def __str__(self):
        raise RuntimeError("generated str error")

    def __repr__(self):
        return "GeneratedAuditStrError()"


class GeneratedAuditJsonError(dict):
    def items(self):
        raise RuntimeError("generated JSON error")

    def __repr__(self):
        return "GeneratedAuditJsonError(content)"


class GeneratedAuditStrEnum(StrEnum):
    WORK = "work"


class GeneratedAuditMixedStrEnum(str, Enum):
    WORK = "work"


class GeneratedAuditIntEnum(IntEnum):
    WORK = 7


class GeneratedAuditHostileString(str):
    def __str__(self):
        raise RuntimeError("string override")

    def __repr__(self):
        raise RuntimeError("repr override")

    def encode(self, *args, **kwargs):
        raise RuntimeError("encode override")


class GeneratedAuditHostileInt(int):
    def __int__(self):
        raise RuntimeError("int override")


class GeneratedAuditHostileFloat(float):
    def __float__(self):
        raise RuntimeError("float override")


class GeneratedAuditHostileRepr:
    def __repr__(self):
        return GeneratedAuditHostileString("rendered")


class GeneratedAuditEndlessRepr:
    """Reach the interpreter recursion limit at any enclosing depth."""

    def __repr__(self):
        return repr(self)


class GeneratedAuditInterruptRepr:
    def __repr__(self):
        raise KeyboardInterrupt("interrupt must propagate")


def generated_audit_values(seed, coverage):
    """Generate every object category, including cycles and hostile renderers."""
    cycle = []
    cycle.append(cycle)
    deep = GeneratedAuditEndlessRepr()
    for _ in range(AUDIT_DEEP_NESTING):
        deep = [deep]
    values = [("str_enum", GeneratedAuditStrEnum.WORK), ("str_mix_enum", GeneratedAuditMixedStrEnum.WORK),
        ("str_subclass", GeneratedAuditHostileString("work")), ("int_enum", GeneratedAuditIntEnum.WORK),
        ("huge_int", AUDIT_HUGE_INTEGER), ("hostile_repr", GeneratedAuditHostileRepr()), ("null", None), ("bool", bool(seed % 2)), ("number", seed), ("string", str(seed)),
        ("array", [seed]), ("object", {"value": seed}), ("nested", {"list": [None, True, seed]}),
        ("empty", ""), ("long", "x" * AUDIT_LONG_STRING_LENGTH), ("non_ascii", "café"),
        ("surrogate", "\ud800"), ("nul", "\x00"), ("large_float", AUDIT_LARGE_FLOAT),
        ("tiny_float", AUDIT_TINY_FLOAT), ("nonfinite", float("nan")), ("mixed_keys", {1: seed, "value": seed}),
        ("cycle", cycle), ("bytes", bytes([seed % 256])), ("set", {seed}),
        ("repr_error", GeneratedAuditReprError()), ("str_error", GeneratedAuditStrError()),
        ("json_error", GeneratedAuditJsonError(value=seed)), ("deep", deep)]
    random.Random(seed).shuffle(values)
    for category, value in values:
        coverage[category] += 1
        yield category, value


def expected_generated_audit_rendering(value):
    """Compute the specified first successful rendering independently of the writer."""
    if isinstance(value, str):
        rendered = str.__str__(value)
    elif isinstance(value, int) and type(value) is not bool:
        number = int.__int__(value)
        rendered = number if -AUDIT_SQLITE_INTEGER_BOUND <= number < AUDIT_SQLITE_INTEGER_BOUND else str(number)
    elif value is None or type(value) in (bool, float):
        rendered = str(value) if type(value) is float and not math.isfinite(value) else value
    else:
        try:
            rendered = json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
        except Exception:
            try:
                rendered = str.__str__(repr(value))
            except Exception:
                return None
    if isinstance(rendered, str):
        return rendered.encode("utf-8", "backslashreplace").decode("utf-8").replace("\x00", "\\x00")
    return rendered


def install_generated_audit_mutation(mutation):
    """Revert one protection at its owning boundary for mutation testing."""
    if mutation in {"string-subclass-rendered", "interrupt-swallowed"}:
        target = audit_ledger_config.coerce_billed_audit_primitive
        source = inspect.getsource(target)
        old, new = (('if isinstance(value, str):', 'if type(value) is str:')
                    if mutation == "string-subclass-rendered" else
                    ('rendered, method = str.__str__(repr(value)), "repr"\n            except Exception:',
                     'rendered, method = str.__str__(repr(value)), "repr"\n            except BaseException:'))
        assert old in source
        namespace = audit_ledger_config.__dict__
        exec(compile(source.replace(old, new), inspect.getsourcefile(target), "exec"), namespace)
        configuration.coerce_billed_audit_primitive = namespace[target.__name__]
    elif mutation == "snapshot-shares-list":
        target = ceiling.BilledCeilingState.billed_ceiling_snapshot
        source = __import__("textwrap").dedent(inspect.getsource(target))
        old = "return copy.deepcopy({"
        assert old in source
        namespace = ceiling.__dict__
        exec(compile(source.replace(old, "return dict({"), inspect.getsourcefile(target), "exec"), namespace)
        ceiling.BilledCeilingState.billed_ceiling_snapshot = namespace[target.__name__]
    elif mutation == "unreadable-count-zero":
        original = config.read_billed_scope_violations
        def zero_unreadable(*args, **kwargs):
            result = original(*args, **kwargs)
            if kwargs.get("stats") is not None:
                kwargs["stats"]["unreadable_violation_rows"] = 0
            return result
        config.read_billed_scope_violations = zero_unreadable
    elif mutation in {"text-fetch", "reader-raises"}:
        target = audit_ledger_config.read_billed_scope_violations
        source = inspect.getsource(target)
        old, new = {"text-fetch": ('CAST(detail AS BLOB)', 'detail'),
                    "reader-raises": ('ValueError, TypeError, AttributeError, UnicodeDecodeError, RecursionError, MemoryError',
                                      'TypeError, AttributeError, RecursionError, MemoryError')}[mutation]
        if mutation == "text-fetch":
            source = source.replace('detail.decode("utf-8")', 'detail')
        assert old in source
        namespace = audit_ledger_config.__dict__
        exec(compile(source.replace(old, new), inspect.getsourcefile(target), "exec"), namespace)
        setattr(configuration, target.__name__, namespace[target.__name__])
        config.read_billed_scope_violations = namespace[target.__name__]
    elif mutation == "empty-mapping-readable":
        audit_ledger_config.billed_violation_fields_complete = lambda record: isinstance(record, dict)
    elif mutation == "repr-unguarded":
        target = audit_ledger_config.coerce_billed_audit_primitive
        source = inspect.getsource(target)
        old = '            try:\n                rendered, method = str.__str__(repr(value)), "repr"\n            except Exception:'
        new = '            rendered, method = str.__str__(repr(value)), "repr"\n            if False:'
        assert old in source
        namespace = audit_ledger_config.__dict__
        exec(compile(source.replace(old, new), inspect.getsourcefile(target), "exec"), namespace)
        configuration.coerce_billed_audit_primitive = namespace[target.__name__]
    elif mutation in {"coercion-bypass", "label-unescaped"}:
        target = ceiling.reserve_billed_request if mutation == "coercion-bypass" else ceiling.BilledCeilingState.__init__
        source = inspect.getsource(target)
        if mutation == "coercion-bypass":
            old = 'audit_intent, intent_rendering = coerce_billed_audit_primitive(intent)'
            new = 'audit_intent, intent_rendering = intent, None'
        else:
            source = __import__("textwrap").dedent(source)
            old = 'label_value, label_rendering = coerce_billed_audit_primitive(label if label is not None else uuid.uuid4().hex)'
            new = 'label_value, label_rendering = (label if label is not None else uuid.uuid4().hex), None'
        assert old in source
        namespace = ceiling.__dict__
        exec(compile(source.replace(old, new), inspect.getsourcefile(target), "exec"), namespace)
        if mutation == "label-unescaped":
            ceiling.BilledCeilingState.__init__ = namespace["__init__"]
    elif mutation == "write-raises":
        ceiling._deliver_billed_records_safely = lambda pending, errors: ceiling._record_all_billed_violations(pending)
        ceiling._record_all_billed_violations = lambda pending: configuration.record_billed_scope_violation(
            pending[0][0].label, pending[0][1], late=pending[0][2])
    else:
        raise ValueError(f"unknown mutation: {mutation}")


def mutate_generated_snapshot_tree(value):
    """Mutate every mapping and list reachable from a returned snapshot."""
    if isinstance(value, dict):
        for child in list(value.values()):
            mutate_generated_snapshot_tree(child)
        value["snapshot mutation"] = object()
    elif isinstance(value, list):
        for child in value:
            mutate_generated_snapshot_tree(child)
        value.append(object())


def check_billed_audit_interrupt_propagation():
    """A control-flow interrupt must escape the coercion directly."""
    try:
        configuration.coerce_billed_audit_primitive(GeneratedAuditInterruptRepr())
    except KeyboardInterrupt:
        return
    raise AssertionError("Z2: interrupt propagates")


def check_billed_audit_builtin_slots():
    """Built-in slots ignore subclass overrides and preserve their values."""
    for value, expected in ((GeneratedAuditHostileString("work"), "work"),
                            (GeneratedAuditHostileInt(AUDIT_SCOPE_CEILING), AUDIT_SCOPE_CEILING),
                            (GeneratedAuditHostileFloat(AUDIT_LARGE_FLOAT), AUDIT_LARGE_FLOAT)):
        actual, _ = configuration.coerce_billed_audit_primitive(value)
        assert type(actual) is type(expected) and actual == expected, "Z1: built-in slot"
    escaped, marker = configuration.coerce_billed_audit_primitive("\x00")
    literal, literal_marker = configuration.coerce_billed_audit_primitive("\\x00")
    assert escaped == literal and marker == "escaped" and literal_marker is None, "Z4: escape marker"


def check_generated_billed_audit(seed_count):
    """Exercise construction, storage and spool delivery for arbitrary caller objects."""
    coverage = Counter()
    path = Path(config.db_path()).parent / AUDIT_GENERATED_SPOOL_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    stderr = StringIO()
    with redirect_stderr(stderr), patch.object(budget, "spend_event_retry_paths", return_value=(path,)):
        for seed in range(seed_count):
            for category, value in generated_audit_values(seed, coverage):
                scope = ceiling.BilledCeilingState(AUDIT_SCOPE_CEILING, label=value)
                # The active scope is installed directly to exercise the reservation and settlement path.
                with ceiling._billed_ceiling_lock:
                    ceiling._active_billed_scopes.add(scope)
                try:
                    token = ceiling.reserve_billed_request(value, value, AUDIT_SCOPE_CEILING)
                    snapshot = scope.billed_ceiling_snapshot()
                    baseline = copy.deepcopy(snapshot)
                    mutate_generated_snapshot_tree(snapshot)
                    assert scope.billed_ceiling_snapshot() == baseline, "Z3: snapshot shares mutable state"
                    ceiling.settle_billed_request(token, AUDIT_SCOPE_CEILING + 1, outcome="success")
                finally:
                    with ceiling._billed_ceiling_lock:
                        ceiling._active_billed_scopes.remove(scope)
                records = config.read_billed_scope_violations(scope.scope_id)
                assert records, f"A1: missing record for {category}"
                record = records[0]
                for key, item in record.items():
                    if key == "rendering_fallbacks":
                        assert isinstance(item, list) and all(isinstance(part, str) for part in item), "A0"
                    else:
                        assert item is None or type(item) in (bool, int, float, str), f"Z3: snapshot shares mutable state: {key} {category}"
                fallback = ("repr" if category in {"mixed_keys", "cycle", "bytes", "set", "str_error", "json_error", "hostile_repr"}
                            else "type" if category in {"repr_error", "deep"} else None)
                for field in ("label", "intent", "model"):
                    if fallback:
                        assert f"{field}:{fallback}" in record["rendering_fallbacks"], f"A2: fallback metadata {category}"
                if category in {"nul", "surrogate"}:
                    assert all(f"{field}:escaped" in record["rendering_fallbacks"] for field in ("label", "intent", "model")), "Z4: escaping unmarked"
                expected = expected_generated_audit_rendering(value)
                if expected is not None:
                    assert record["intent"] == expected, f"Z1: string subclass content: intent {category}"
                    assert record["model"] == expected, f"A2: model content {category}"
                    with sqlite3.connect(config.db_path()) as connection:
                        label = connection.execute("SELECT scope_label FROM billed_violation_events ORDER BY rowid DESC LIMIT 1").fetchone()[0]
                    assert label == str(expected), f"A2: label content {category}"
                assert bulkgate.gate_status(scope.scope_id)["unreadable_violation_rows"] == 0, "A3: unreadable count"
                with (patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("event failure"))):
                    ceiling._deliver_billed_records_safely([(scope, record, False)], [])
                report = drain_spend_deadletter_events([path])
                assert report["committed"] == 1 and report["retained"] == 0, f"A2: {report}"
                with sqlite3.connect(config.db_path()) as connection:
                    connection.execute("DELETE FROM billed_violation_events")
            with sqlite3.connect(config.db_path()) as connection:
                for content in (b"\xff", b'{"truncated":', b'{}'):
                    connection.execute("INSERT INTO billed_violation_events (scope_label, detail, late) VALUES (?, CAST(? AS TEXT), ?)",
                                       ("generated", sqlite3.Binary(content), False))
            stats = {}
            config.read_billed_scope_violations(None, stats=stats)
            assert stats["unreadable_violation_rows"] == 3, f"A3: unreadable count {stats}"
            with sqlite3.connect(config.db_path()) as connection:
                connection.execute("DELETE FROM billed_violation_events")
        with (patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("event failure")),
              patch.object(admission_accessors, "resolve_append_admission_deadletter", side_effect=OSError("spool failure"))):
            ceiling._deliver_billed_records_safely([(scope, record, False)], [])
        failures = scope.billed_ceiling_snapshot()["violation_event_write_failures"]["records"]
        assert any(item["violation"] == record for item in failures), "A2: dual-store failure lost evidence"
        assert "spool failure" in stderr.getvalue(), "A2: dual-store failure was silent"
        malformed = b'\xff\n{"truncated":\n\n'
        valid = {"billed_violation_delivery_failure": {"scope_label": scope.label,
                 "violation": record, "late": False, "error": "generated"}}
        path.write_bytes(malformed + json.dumps(valid, ensure_ascii=True).encode("ascii") + b"\n")
        report = drain_spend_deadletter_events([path])
        assert report["retained"] == 3 and report["committed"] == 1, f"A3: {report}"
        review = path.with_name(path.name + ".review.jsonl")
        assert path.read_bytes() == b"", "A3: review evidence kept the replay list busy"
        assert [json.loads(row)["row"] for row in review.read_text().splitlines()] == malformed.decode(
            "utf-8", errors="surrogateescape").splitlines(keepends=True)
        path.unlink()
    assert AUDIT_CATEGORY_NAMES <= coverage.keys(), AUDIT_CATEGORY_NAMES - coverage.keys()
    print(f"generated audit: PASS seeds={seed_count} categories={dict(sorted(coverage.items()))}")



def run_generated_audit_contract(mutation):
    try:
        check_billed_audit_interrupt_propagation()
        check_billed_audit_builtin_slots()
        check_generated_billed_audit(int(os.environ.get(AUDIT_GENERATOR_SWEEP_ENV, len(AUDIT_GENERATOR_SEEDS))))
    except (AssertionError, ValueError, sqlite3.Error, OSError, RuntimeError, UnicodeError) as error:
        if mutation:
            raise AssertionError(AUDIT_MUTATION_INVARIANTS[mutation]) from error
        raise


def assert_generated_audit_typeerror_propagates():
    with patch(__name__ + ".check_billed_audit_interrupt_propagation", side_effect=TypeError("injected crash")):
        try:
            run_generated_audit_contract(next(iter(AUDIT_MUTATION_INVARIANTS)))
        except TypeError:
            pass
        else:
            raise AssertionError("generated audit accepted a TypeError as mutation proof")


def verify_generated_audit_mutations():
    """Require each installed mutation to fail its intended invariant in a fresh home."""
    for mutation, invariant in AUDIT_MUTATION_INVARIANTS.items():
        with tempfile.TemporaryDirectory(prefix=f"{__name__}-{mutation}-") as mutation_home:
            env = {**os.environ, "SPENDGUARD_HOME": mutation_home}
            result = subprocess.run([sys.executable, __file__, mutation], env=env, capture_output=True, text=True)
        assert result.returncode != 0 and invariant in result.stderr, (
            f"mutation {mutation} did not fail its invariant: exit={result.returncode}\n"
            f"stdout={result.stdout}\nstderr={result.stderr}"
        )
        print(f"mutation {mutation}: detected")


if __name__ == "__main__":
    assert_generated_audit_typeerror_propagates()
    mutation = sys.argv[1] if len(sys.argv) > 1 else None
    if mutation == AUDIT_VERIFY_MUTATIONS_ARGUMENT:
        verify_generated_audit_mutations()
    else:
        if mutation:
            install_generated_audit_mutation(mutation)
        run_generated_audit_contract(mutation)
