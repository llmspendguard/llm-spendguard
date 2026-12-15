"""Static catalog facts never claim uncertain runtime bindings or types."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-static-ambiguity-")
from pathlib import Path
import tempfile

from spendguard.interface.capability_ast_signature_extraction import (
    capability_annotation_names, capability_annotation_resolve,
)
from spendguard.interface.capability_signature_rows import capability_signature_parameters
from spendguard.interface.capability_static_source_lookup import capability_static_lookup
from spendguard.interface import capability_binding_resolution as resolution
from spendguard.interface.capability_signature_rows import capability_write_signature
from spendguard.interface.capability_sqlite_compiler import CAPABILITY_SQLITE_SCHEMA
from types import SimpleNamespace
import sqlite3

FIXTURE_MODULE = "capability_ambiguity_fixture"
FIXTURE_SOURCE = '''\
from typing import Any as A
from builtins import object as Obj
import typing as t
import builtins as b

def redefined(): pass
def redefined(): pass

def reassigned(): pass
reassigned = factory()

def unpacked(): pass
unpacked, other = factory()

def conditional(): pass
if flag:
    def conditional(): pass

def walrus(): pass
marker = (walrus := factory())

class Rebound:
    def method(self): pass
Rebound.method = factory()

class MetaclassBound(metaclass=Meta):
    def method(self): pass

@decorate
class Decorated:
    def method(self): pass

class Plain:
    def method(self): pass

class Base:
    def __init_subclass__(cls): pass

class Inherited(Base):
    def method(self): pass
setattr(Inherited, "method", replacement)

class ReassignedMember:
    def method(self): pass
    method = replacement

class Aliased:
    def method(self): pass
Alias = Aliased
Alias.method = replacement

class ReassignedClass:
    def method(self): pass
saved_class = ReassignedClass
ReassignedClass = replacement

def aliases(first: t.Any, second: b.object, third: Obj): pass

def original(value: A, uncertain: Unknown, number: int, nested: list["Unknown"]) -> Unknown: pass
saved = original
original = factory()
'''

with tempfile.TemporaryDirectory(prefix="spendguard-agent-static-ambiguity-") as temporary:
    source_root = Path(temporary)
    (source_root / f"{FIXTURE_MODULE}.py").write_text(FIXTURE_SOURCE, encoding="utf-8")
    for name in ("redefined", "reassigned", "unpacked", "conditional", "walrus"):
        try:
            capability_static_lookup(FIXTURE_MODULE, [name], set(), source_root)
        except ValueError as error:
            assert "multiple bindings" in str(error), (name, str(error))
        else:
            raise AssertionError(f"ambiguous binding was resolved: {name}")
    original_root = resolution.CAPABILITY_SOURCE_ROOT
    resolution.CAPABILITY_SOURCE_ROOT = source_root
    try:
        for name in ("Rebound", "MetaclassBound", "Decorated", "Aliased", "saved_class", "Plain",
                     "Inherited", "ReassignedMember"):
            binding = SimpleNamespace(reference=f"{FIXTURE_MODULE}:{name}.method", kind="public_core")
            capability = SimpleNamespace(id=name, parameters=[])
            with sqlite3.connect(":memory:") as connection:
                connection.executescript(CAPABILITY_SQLITE_SCHEMA)
                capability_write_signature(connection, capability, 0, binding)
                actual = connection.execute("SELECT resolved, unresolved_reason FROM core_binding").fetchone()
                assert actual == (0, "UNREVIEWED: class member: runtime identity not established"), (name, actual)
                assert connection.execute("SELECT name FROM parameter_from_signature").fetchall() == [("self",)]
    finally:
        resolution.CAPABILITY_SOURCE_ROOT = original_root
    function = capability_static_lookup(FIXTURE_MODULE, ["aliases"], set(), source_root)
    rows = {row[0]: row for row in capability_signature_parameters(function)}
    assert [rows[name][3] for name in ("first", "second", "third")] == [
        "typing.Any", "builtins.object", "builtins.object",
    ], rows
    function = capability_static_lookup(FIXTURE_MODULE, ["saved"], set(), source_root)
    rows = {row[0]: row for row in capability_signature_parameters(function)}
    assert rows["value"][3] == "typing.Any", rows
    assert rows["uncertain"][3] == "UNREVIEWED: Unknown", rows
    assert rows["number"][3] == "int", rows
    assert rows["nested"][3] == "UNREVIEWED: list['Unknown']", rows
    assert capability_annotation_resolve(function.returns, capability_annotation_names(function))[0] == "UNREVIEWED: Unknown"
print("PASS: static binding and annotation ambiguity")
