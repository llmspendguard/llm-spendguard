"""Guard (the lesson enforced): no DECLARED schema default, no module-level model-id constant, and no string
literal ANYWHERE under src/spendguard may name a model the model catalog records as SUPERSEDED — unless the
literal is DATA ABOUT that model, exempt through the recorded fixture
(tests/fixtures/superseded_model_literal_exemptions.json) with one reason per (file, literal) entry.

The catalog's own data decides both halves. What is a model id: membership in the catalog's record ids
(model_catalog.all_records) — never a name pattern. What is superseded: the record's `successor` fact (schema:
model_catalog.py 'successor'/'successor.id'; validated by _validate_catalog_successor), the same fact the runtime
successor path (vendor_call.served_substitute) follows.

A MISSING successor is not evidence that a model is current. The catalog writes the fact only when a record is
retired, and its records carry no family, tier or generation field (and almost none a release date), so it cannot
say whether a newer sibling exists. Each catalog id therefore has one of three recorded standings:
  * superseded       — the record has a successor fact.
  * recorded current — another record's successor fact names it (the catalog validator requires that target to be
                       a current record).
  * successor unknown — neither. NOT EVALUABLE: printed by name, never counted as evaluated or as a pass. The
                       wording of an id is never used to guess.

COVERAGE DENOMINATOR — printed every run, reported separately from a pass:
  * schema defaults: every SETTINGS entry whose declared default is a string that IS a catalog model id is
    EVALUATED unless its successor is unknown; every other default (unset, non-string, or a string outside the
    catalog) is counted NOT EVALUABLE.
  * module constants: every module-level `NAME = "<literal>"` assignment under src/spendguard whose literal IS a
    catalog model id is EVALUATED unless its successor is unknown; every other constant is counted NOT EVALUABLE.
  * all literals: every string literal in the full syntax-tree walk of src/spendguard that IS a catalog model id
    is EVALUATED unless its successor is unknown (the superseded subset must be fixed or recorded-exempt); every
    other string literal is counted NOT EVALUABLE.
A model id that is NOT in the catalog cannot be judged here at all (it may be a lane-spelled or composed id) — it is
not claimed as covered."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-builtin-model-defaults-not-superseded-")
import ast
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-builtin-defaults-guard-")
os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
os.environ["SPENDGUARD_NO_AUTOINSTALL"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard.store.reference_data import model_catalog  # noqa: E402
from spendguard.store.configuration.config_schema import SETTINGS  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE_ROOT = REPO_ROOT / "src" / "spendguard"
SUPERSEDED_LITERAL_EXEMPTIONS_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "superseded_model_literal_exemptions.json")

fails = []
SCHEMA_DEFAULT_EVALUATED = []
MODULE_CONSTANT_EVALUATED = []
SUCCESSOR_UNKNOWN_BUILTIN_DEFAULTS = []


def ck(name, cond, extra=""):
    print(("  [OK] " if cond else "  [FAIL] ") + name + (f"  — {extra}" if extra and not cond else ""))
    if not cond:
        fails.append(name)


def _catalog_ids_and_successors():
    records = model_catalog.all_records()
    ids = set(records)
    successors = {record_id: (record.get("successor") or {}).get("id")
                  for record_id, record in records.items() if (record.get("successor") or {}).get("id")}
    return ids, successors


def catalog_successor_standings(records):
    """(superseded, recorded_current, successor_unknown) — disjoint id sets covering `records`, decided only from
    the successor facts."""
    superseded = {record_id for record_id, record in records.items() if (record.get("successor") or {}).get("id")}
    named_as_successor = {records[record_id]["successor"]["id"] for record_id in superseded}
    recorded_current = (named_as_successor & set(records)) - superseded
    return superseded, recorded_current, set(records) - superseded - recorded_current


def _split_successor_unknown(candidates):
    """(judged, unknown) — candidate tuples (model id last) split by whether the catalog can judge the id."""
    _superseded, _current, unknown_ids = catalog_successor_standings(model_catalog.all_records())
    return ([row for row in candidates if row[-1] not in unknown_ids],
            [row for row in candidates if row[-1] in unknown_ids])


def _report_successor_unknown(kind, labelled_models):
    for label, value in labelled_models:
        print(f"  [NOT EVALUABLE] {kind} {label}={value} — successor unknown: the catalog records neither a "
              "successor for it nor that it is current")
        SUCCESSOR_UNKNOWN_BUILTIN_DEFAULTS.append((label, value))


def _schema_default_candidates(ids):
    """(evaluated, not_evaluable) — (section, key, default) triples split by catalog-id membership."""
    evaluated, not_evaluable = [], 0
    for entry in SETTINGS:
        default = entry.get("default")
        if isinstance(default, str) and default in ids:
            evaluated.append((entry["section"], entry["key"], default))
        else:
            not_evaluable += 1
    return evaluated, not_evaluable


def _module_constant_candidates(ids):
    """(evaluated, not_evaluable) — (module, name, value) for module-level string assignments under src/spendguard."""
    evaluated, not_evaluable = [], 0
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in tree.body:
            if not (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
                continue
            if node.value.value in ids:
                evaluated.append((str(path.relative_to(REPO_ROOT)), node.targets[0].id, node.value.value))
            else:
                not_evaluable += 1
    return evaluated, not_evaluable


def test_schema_defaults_not_superseded():
    ids, successors = _catalog_ids_and_successors()
    candidates, not_evaluable = _schema_default_candidates(ids)
    evaluated, unknown = _split_successor_unknown(candidates)
    bad = [(label, value, successors[value]) for label, value in
           ((f"{section}.{key}", value) for section, key, value in evaluated) if value in successors]
    ck("no schema default names a catalog-superseded model", not bad,
       "; ".join(f"{label}={value} (successor {succ})" for label, value, succ in bad))
    _report_successor_unknown("schema default", [(f"{section}.{key}", value) for section, key, value in unknown])
    print(f"  coverage: evaluated {len(evaluated)} of {len(candidates)} schema defaults that are catalog model ids "
          f"({len(unknown)} successor unknown); "
          f"{not_evaluable} schema defaults not evaluable as model ids (unset/non-string/outside the catalog)")
    SCHEMA_DEFAULT_EVALUATED.append(len(evaluated))


def test_module_constants_not_superseded():
    ids, successors = _catalog_ids_and_successors()
    candidates, not_evaluable = _module_constant_candidates(ids)
    evaluated, unknown = _split_successor_unknown(candidates)
    bad = [(module, name, value, successors[value]) for module, name, value in evaluated if value in successors]
    ck("no module-level model-id constant names a catalog-superseded model", not bad,
       "; ".join(f"{module}:{name}={value} (successor {succ})" for module, name, value, succ in bad))
    _report_successor_unknown("module constant", [(f"{module}:{name}", value) for module, name, value in unknown])
    print(f"  coverage: evaluated {len(evaluated)} of {len(candidates)} module-level constants that are catalog "
          f"model ids ({len(unknown)} successor unknown); "
          f"{not_evaluable} module-level string constants not evaluable as model ids")
    MODULE_CONSTANT_EVALUATED.append(len(evaluated))


def _superseded_literal_sites(successors):
    """Every (file, line, literal) under src/spendguard whose string literal IS a catalog-superseded model id —
    the FULL syntax-tree walk, so function-level literals the module-constant scan cannot see are covered too."""
    sites = []
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in successors:
                sites.append((str(path.relative_to(REPO_ROOT)), node.lineno, node.value))
    return sites


def _string_literal_evaluation_counts(ids, unknown_ids):
    """(evaluated, successor_unknown, not_evaluable) — every string literal under src/spendguard, split by catalog-id
    membership and by whether the catalog can judge the id."""
    evaluated = successor_unknown = not_evaluable = 0
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value in unknown_ids:
                    successor_unknown += 1
                elif node.value in ids:
                    evaluated += 1
                else:
                    not_evaluable += 1
    return evaluated, successor_unknown, not_evaluable


def test_superseded_literals_are_fixed_or_recorded():
    """The wide net: a literal that CHOOSES a model (a default, a fallback, a tier or lane seed) must be fixed or
    declared; a literal that is DATA ABOUT that model (catalog/seed, successor tables, price history, historical
    attribution) is exempt only through the recorded fixture, one reason per (file, literal) entry."""
    ids, successors = _catalog_ids_and_successors()
    sites = _superseded_literal_sites(successors)
    fixture = json.loads(SUPERSEDED_LITERAL_EXEMPTIONS_FIXTURE.read_text())
    exemptions = {}
    for entry in fixture["exemptions"]:
        pair = (entry.get("file"), entry.get("literal"))
        ck(f"exemption {pair[0]}:{pair[1]} carries one reason", bool(entry.get("reason")))
        exemptions[pair] = entry
    unrecorded = [(f"{path}:{lineno}", value, successors[value]) for path, lineno, value in sites
                  if (path, value) not in exemptions]
    ck("every superseded model-id literal is fixed (removed) or recorded with a reason", not unrecorded,
       "; ".join(f"{site}={value} (successor {succ})" for site, value, succ in unrecorded))
    live = {(path, value) for path, _lineno, value in sites}
    stale = sorted(set(exemptions) - live)
    ck("every recorded exemption still matches a scanned literal (no stale entries)", not stale,
       "; ".join(f"{path}:{value}" for path, value in stale))
    _superseded, _current, unknown_ids = catalog_successor_standings(model_catalog.all_records())
    evaluated, successor_unknown, not_evaluable = _string_literal_evaluation_counts(ids, unknown_ids)
    print(f"  coverage: evaluated {evaluated} string literals that are catalog model ids "
          f"({len(sites)} superseded sites, {len(exemptions) - len(stale)} recorded-exempt); "
          f"{successor_unknown} not evaluable because the successor is unknown; "
          f"{not_evaluable} string literals not evaluable as model ids")


def test_missing_successor_fact_is_unknown_not_current():
    """A record with no successor fact is current only when another record's fact names it; otherwise unknown."""
    records = {"retired": {"id": "retired", "successor": {"id": "target"}}, "target": {"id": "target"},
               "unlinked": {"id": "unlinked"}}
    ck("a missing successor fact reads as successor unknown, never as current",
       catalog_successor_standings(records) == ({"retired"}, {"target"}, {"unlinked"}))
    live = model_catalog.all_records()
    superseded, recorded_current, unknown = catalog_successor_standings(live)
    ck("the three standings cover every catalog record exactly once",
       len(superseded) + len(recorded_current) + len(unknown) == len(live)
       and superseded | recorded_current | unknown == set(live))
    print(f"  catalog: {len(live)} records = {len(superseded)} superseded + {len(recorded_current)} recorded current "
          f"+ {len(unknown)} successor unknown")
    print(f"  [NOT EVALUABLE] catalog models with successor unknown: {', '.join(sorted(unknown))}")


def test_guard_covers_declared_model_defaults():
    """The default-model settings this guard exists for must be IN the enumerated set — an undeclared setting is
    invisible to it, which is exactly the gap that let the undeclared overrides drift."""
    declared = {(entry["section"], entry["key"]) for entry in SETTINGS}
    for section, key in (("advisor", "default_model"), ("advisor", "embed_model"), ("advisor", "model"),
                         ("advisor", "recall_model"), ("advisor", "adjudicator_model")):
        ck(f"guard enumeration covers the declared {section}.{key}", (section, key) in declared)


def test_coverage_denominator_is_nonzero():
    ck("the guard actually evaluated at least one schema default", (SCHEMA_DEFAULT_EVALUATED or [0])[0] >= 1)
    ck("the guard actually evaluated at least one module constant", (MODULE_CONSTANT_EVALUATED or [0])[0] >= 1)


if __name__ == "__main__":
    test_schema_defaults_not_superseded()
    test_module_constants_not_superseded()
    test_superseded_literals_are_fixed_or_recorded()
    test_missing_successor_fact_is_unknown_not_current()
    test_guard_covers_declared_model_defaults()
    test_coverage_denominator_is_nonzero()
    print(f"\n{'[FAIL]' if fails else 'OK'} test_builtin_model_defaults_not_superseded: {len(fails)} failure(s); "
          f"{len(SUCCESSOR_UNKNOWN_BUILTIN_DEFAULTS)} built-in default(s) or constant(s) NOT EVALUABLE")
    sys.exit(1 if fails else 0)
