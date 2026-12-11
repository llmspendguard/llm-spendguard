# ACCESS-003 — Unique Names

## Intent

**Status: DRAFT**


> *Names are unique and semantically true* across the repo.

Source: INTENT.md:132.

## Decision

Owner decision, 2026-12-11: each file and each function must have its purpose in the documentation. The global standing `CLAUDE.md`, “File & symbol naming — UNIQUE AND SEMANTIC”, requires unique, truthful names; a genuine, adjudicated protocol is the exception to uniqueness, and uncovered new or growing collision groups fail.

## Functional Requirements

- **ACCESS-003-FR-01**: File and symbol names across the repository are unique and semantically true; a shared symbol name is permitted only for a genuinely uniform protocol with an adjudicated verdict. Module and function names must not shadow each other in the same namespace. Names change when purpose drifts (global standing `CLAUDE.md`, “File & symbol naming — UNIQUE AND SEMANTIC”).
- **ACCESS-003-FR-02**: The purpose of each file and each function is documented (Owner decision, 2026-12-11).

## Acceptance Scenarios

- **ACCESS-003-AS-01**
  - Given: Two unrelated fixture functions share a name without a registry verdict.
  - When: Run the naming guard on the fixture.
  - Then: The guard rejects the unadjudicated collision.
  - Oracle: (FR-001): An isolated repository fixture has exactly two unrelated functions named `record`, in `alpha.py` and `beta.py`, and no registry verdict. Run the naming guard against that fixture: the collision set is exactly `{record: [alpha.record, beta.record]}` and the process exits nonzero.
  - Entry point: Naming guard
  - Proving test: none yet
  - Core gate: yes
  - Reason: Collision enforcement is necessary for unique names.

- **ACCESS-003-AS-02**
  - Given: A uniform protocol has an adjudicated verdict covering exactly two implementations.
  - When: Run the guard before and after adding a third implementation without a verdict.
  - Then: The covered group passes and the expanded group fails.
  - Oracle: (FR-001): A fixture has two implementations of the same uniform `send` protocol and an adjudicated verdict covering exactly those two definitions. The guard reports no uncovered collision and exits zero; adding a third `send` without a new verdict reports exactly that growing group and exits nonzero.
  - Entry point: Naming guard
  - Proving test: none yet

- **ACCESS-003-AS-03**
  - Given: A uniquely named function reads records despite its documented deletion name.
  - When: Review the complete function and documentation, then rename it.
  - Then: The review rejects the misleading name.
  - Oracle: (FR-001): A fixture contains a uniquely named `delete_records` function whose documented and actual behavior reads records only. A semantic review of the complete function and documentation rejects the name and identifies `delete_records`; renaming it `read_records` makes that finding clear. A mechanical collision check alone cannot decide this.
  - Entry point: Semantic naming review
  - Proving test: none yet
  - Core gate: yes
  - Reason: A unique but misleading name breaks semantic truth.

- **ACCESS-003-AS-04**
  - Given: Two different fixture files share the same name.
  - When: Review repository-wide filenames, then give them distinct truthful names.
  - Then: The duplicate file-name group fails review.
  - Oracle: (FR-001): A fixture contains two distinct files named `report.py` in separate directories with different jobs. Repository-wide naming review identifies exactly those two paths as a duplicate file-name group and fails; distinct truthful names clear the group.
  - Entry point: Repository-wide naming review
  - Proving test: none yet

- **ACCESS-003-AS-05**
  - Given: A function changes from reading to deleting records while its name and documentation remain unchanged.
  - When: Review before and after correcting its name and documentation.
  - Then: The stale name and documentation fail review.
  - Oracle: (FR-001/002): A fixture function `read_records` is changed to delete records while its old name and purpose documentation remain. Review rejects both stale name and documentation; after renaming and documenting the deletion, it accepts them.
  - Entry point: Naming and documentation review
  - Proving test: none yet

- **ACCESS-003-AS-06**
  - Given: An installed fixture has an `estimate` module and sibling `estimate_cost` callable.
  - When: Import each, run the real estimate CLI, then introduce a conflicting export.
  - Then: The imports remain distinct and the conflict fails the namespace check.
  - Oracle: (FR-001): In an isolated installed fixture, package `estimate` is a module and its sibling callable is `estimate_cost`. Importing `estimate` returns the module, importing `estimate_cost` returns the callable, and the real estimate CLI produces the independently specified fixture estimate of 12 units. Introducing a package-level function export named `estimate` fails the namespace check and must not silently shadow the module.
  - Entry point: Python imports and estimate CLI
  - Proving test: none yet

- **ACCESS-003-AS-07**
  - Given: A fixture file and function lack purpose documentation.
  - When: Review documentation before and after adding accurate purposes.
  - Then: Both omissions fail review.
  - Oracle: (FR-002): A fixture contains file `reader.py` and function `read_records`, each without purpose documentation. Documentation review reports exactly both omissions and fails; adding accurate file and function purposes clears both.
  - Entry point: Documentation review
  - Proving test: none yet

## Known Gaps

- **ACCESS-003-KG-01** None identified: No PARTIAL, STUB, or VISION module note explicitly covers repository-wide naming. `docs/ARCHITECTURE.md:363` describes the built `estimate_cost` export avoiding module shadowing; it is not proof of the repository-wide guarantee.

## Open Questions

None recorded.

## Traceability

| Scenario | Partial evidence | Limit |
|---|---|---|
| AS-001/002 | `tests/test_names_stay_unique.py:56-81` detects unregistered and growing function collision groups. | Scans only `src/spendguard`, excludes dunders and permits baseline COLLISION entries (`tests/test_names_stay_unique.py:57,64,88-90`; `docs/NAME_REGISTRY.json:2`). It does not demonstrate all fixture verdicts above. |
| AS-003/004/005/007 | NONE identified | Semantic truth, file uniqueness, drift and purpose documentation are not proven. |
| AS-006 | `tests/test_calibrate.py:186-193` exercises the real estimate CLI; `tests/test_reviewed_defects_stay_fixed.py:527-535` protects a historical prediction-name collision. | Partial evidence only; neither establishes all namespace and behavioral assertions above. |

Capability and end-to-end proving-test links: **NONE established**. The architecture citations describe current implementation, not proof of these scenarios.

## Other Context

Each scenario is **UNPROVEN**: no end-to-end proving test has been established. The naming guard command is `./.venv.nosync/bin/python tests/test_names_stay_unique.py`; fixture-driven scenarios describe the required guard behavior, not a claim that the current script accepts fixture roots.
