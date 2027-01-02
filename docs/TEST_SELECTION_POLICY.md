# Test selection policy

Owner decision, 2026-12-17 17:04: select tests for pull requests and pre-push;
run the full suite on main and nightly. Owner decisions, 2026-12-15 13:02 and
15:06: ship working behavior and simplify iteratively, while making testing
fast enough to stay within the time bounds.

Owner decision, 2026-12-26 20:53: a pull request's changed files are the diff
between its head and its merge base with `origin/main`. Changes main made before
that branch point do not count. Selection uses the published map of the nearest
first-parent main commit at or before the merge base. When the map predates the
merge base, it is stale for intervening main changes. This risk is accepted:
main's own complete run covers those changes. A test present at the pull request
head without a record in that map is always selected, including a test main
added after the map commit. A full main run records and publishes a commit-keyed
map; nightly runs record one as well. With no usable map among those ancestors
the full suite runs. A map is usable only when it was recorded
from a clean tree at its commit and its test inventory matches that commit's
inventory. Missing, stale, incomplete or malformed map evidence
must never silently narrow a run.

The selected inventory is the explicitly justified invariant core, all tests
whose recorded paths intersect the changes, all tests that listed a directory
holding a change, all tests whose dependency evidence is incomplete, and every
changed or added test. A changed executable test is selected directly even when
no record lists it as a dependency: the test itself is the coverage. An unmapped added source has no base dependents; its consumers
must be reached through changed importing files and their recorded dependencies.
This assumes consumers change in the same diff; dynamic discovery by unchanged
code is not established by that argument. The exception covers files under
`src/` and Python files elsewhere. A file added under a declared record directory
(`SELECTION_RECORD_DIRECTORIES`: complexity reviews and records, context
assignments, docs, test fixtures) selects every test that read a file in that
directory, because those are the tests that read the directory as a whole. Other
unobserved additions still force FULL.

A changed file selects the tests that read it, whatever kind of file it is.
Whole-tree guards read test files, sources and records as data without importing
them, so a changed test file is looked up in the recorded evidence like any other
path, as well as being selected itself. The recorder stores three things for a
test: the modules it loaded, the files it opened, and the repository directories
it listed (`listed_directories`, covering `os.listdir`, `os.scandir` and what is
built on them: `os.walk`, `glob` and `pathlib` globbing). Rules for listings:

- A changed or added file selects every test that listed the file's directory. A
  file added in a new directory selects the tests that listed its nearest listed
  ancestor, because that is where the new directory appeared.
- Listings made by Python's import machinery to find modules and distributions
  are not recorded; they would tie every test to every import directory.
- A test can also get file names from another program, such as `git ls-files`,
  which the recorder cannot see into. An added file therefore also selects each
  test that launched a non-Python program and opened, without executing, a file
  with the same suffix in the same directory.
- A test whose record has no listing evidence counts as incomplete and is
  selected. A map in which no record has it was made by an older recorder and
  forces the full suite.

A test that only passes a directory name to a non-Python program, and neither
lists the directory nor opens the files itself, is still not observed.

A test whose record is incomplete is always selected, so every process a test
starts must leave its own evidence. A record is complete only when each Python
launch has a START record made by that same process, and each START has either an
exit record or a journal:

- *Journal.* A process appends each loaded module, opened file, listed directory
  and launch to its journal when it happens. A process that is killed, calls
  `os._exit` or replaces its image has no exit record, and its journal is then
  its evidence. The journal does not say which lines ran, so every scope of each
  file the process executed counts as executed. The journal is used only after
  the process has ended. A journal that could not be written is removed, and a
  missing or damaged journal leaves the record incomplete.
- *Changed environment.* The start-up shim knows its own directory, so a child
  without the recorder's variables is recorded. When a launch replaces
  `PYTHONPATH`, or puts another start-up module first, the recorder adds its
  directory in front; the child restores the caller's value before its own code
  runs. An interpreter without coverage is recorded without lines, as above.
- *Options that ignore the environment* (`-S`, `-I`, `-E`). The same interpreter
  and options run `dependency_isolated_child_bootstrap.py`, which starts the
  recorder and then runs the caller's `-c`, `-m` or script as `__main__` with the
  caller's command line, import path and traceback. The child does have the
  recorder's standard-library imports in `sys.modules`.
- *Files that a test wrote, ran and removed.* The path stays in the evidence and
  is not a gap. A missing file that git tracks is still a gap.

These stay incomplete: a child that ended before its recorder started (nothing
shows what it ran), a process still running when the record is made, a launch
through `os.posix_spawn` or `os.exec*` that also hides the recorder, an isolated
interpreter that reads its program from standard input or a directory, and a
listing or relative open whose directory could not be resolved.

A process killed earlier in the recorded run than in a later run has recorded
less than the later run loads. The full run on `main` covers that case.

Every test imports the package version file, so execution cannot tell which
tests use its value. When only the version string changes, the selection takes
the tests that read the file as data and the tests whose own files name the
version. Any other edit to that file selects every test that loads it. A test
that depends on the value only through product code, without naming it, is left
to the full run on `main`, which a release requires for its exact commit.

A full run is either caused by the change (an always-full path, a deletion, an
explicit request) or by missing evidence (no map, a stale map, an unmapped
path). The second kind is a gap: the suite still runs in full, the plan prints
an error, and the `selection-evidence` check fails on the pull request until
the gap is fixed. Pre-push prints a warning for it.

Any unmapped changed existing path,
unaccounted inventory change, deleted or unsupported path status, or path in
the policy's named always-full set forces the full suite. The set covers shared
test infrastructure and selection machinery. Owner decision,
2026-12-20 09:09: local pre-push runs one hook-less CI mode, with selected tests
and a target under five minutes. An explicit force-full option also runs the
full suite.

The always-full paths and their reasons are:

| Path | Reason a test that never reads it can change |
| --- | --- |
| `tests/conftest.py` | Pytest loads its session fixtures and collection hooks for the suite. |
| `tests/test_runner.py` | Pytest's script wrapper launches and judges each test file. |
| `tests/_gate_shard_plan.py` | Shared collection and CI partitioning can change which tests run. |
| `tests/_real_registry_guard.py` | The runner's shared registry check can change any test verdict. |
| `tests/_runner_budget_calibration.py` | The runner uses its calibration for test time budgets. |
| `scripts/test/chunked_suite.py` | The local runner launches tests and collects their dependency evidence. |
| `scripts/test/test_selection_plan.py` | CI uses this plan to select tests from a merge-base map. |
| `scripts/test/test_selection_policy.py` | The policy decides which tests are selected. |
| `scripts/test/test_dependency_recording.py` | The recorder observes test and child process dependencies. |
| `scripts/test/test_dependency_map_reader.py` | Selection interprets recorded paths through this reader. |
| `scripts/test/dependency_execution_coverage.ini` | The recorder uses this coverage configuration while collecting evidence. |
| `scripts/test/dependency_process_journal.py` | The recorder journals process events used to mark evidence complete. |
| `scripts/test/dependency_child_observation.py` | The recorder uses it to make child processes observable. |
| `scripts/test/dependency_isolated_child_bootstrap.py` | Isolated children run through this recorder bootstrap. |

`scripts/test/prepush_ci_parity_gate.py` runs only for the local pre-push hook;
`scripts/test/shadow_test_selection.py` measures local selection and records
pre-push observations. Changes to either use their recorded readers, including
tests that execute or import them. An existing file with no recorded reader
still forces a full run as an unmapped-path gap, so a local helper cannot
silently select zero tests.

Ordinary shared helpers, including `tests/_*.py` outside the named gate set,
are selected through their recorded dependencies. An unobserved helper still
forces FULL; absence from the map is not evidence of independence.
The former always-full test included `scripts/catalog/build_catalog_db.py` in
its global-path tuple. That assertion encoded the old broad `scripts/catalog/*`
rule; the test now verifies selection through recorded dependencies instead.

On push, schedule, and workflow_dispatch, CI records dependency evidence during
the existing full-suite test shards, then checks every expected shard before
publishing the same exact-commit map. The gate-plan job publishes the shared
selection-plan artifact, including timings.json, on each event. A missing shard
or conflicting evidence refuses publication. The aggregate job is required by
tests-passed on those events, allowing a branch dispatch to exercise the complete
map before merge. This implements the owner
directions of 2026-12-15 13:02 (ship working behavior and simplify) and 15:06
(keep testing within its time bounds).

Each complete test shard includes its small JUnit case report in its existing
dependency-map artifact. The published map carries those observed case durations.
The next plan reads the nearest published map and uses its durations in the shard
manifest. That map represents one run: the recent median currently has one sample
per case. When observations are unavailable, the committed timings remain in use.

Each shard captures its commit and dirty status at pytest session start, before
duration records or the JUnit report are generated. The aggregate still rejects
a map whose source tree was dirty at that point. This snapshot supports the
owner's 2026-12-15 13:02 and 15:06 directions above.

The pytest runner uses the same process-group boundary with recording on or off.
On timeout it terminates, then kills the group and bounds pipe collection; the
failure includes captured output even when descendants hold pipes open. Recorded
shards also retain the child PID for dependency aggregation.
With coverage enabled, the runner uses the repository coverage configuration;
an inherited configuration is retained only for an active outer dependency
recorder whose startup module, environment and active tracer configuration match
this repository. A conflicting inherited configuration fails before launching a
test, including when dependency recording is enabled. A nested pytest
sample run clears the outer shard index before selecting its own sample, so
the outer partition cannot discard that sample; it also clears the outer
selection and dependency-map controls. Coverage-only recording selects its
scratch data path through the repository configuration, leaving nested
coverage commands free to select their own data files. These contracts support the
owner's 2026-12-15 13:02 and 15:06 directions above.

Following the owner's 2026-12-15 13:02 and 15:06 directions, coverage startup
must not create or remove files in an interpreter's
site-packages, including in nested controllers. Recording uses coverage's
installed startup support and verifies it before collecting dependency evidence;
an unavailable startup hook must not silently produce a complete map.

Coverage and dependency collection wait within the existing pipe-collection bound for
startup-shim writer locks to be released. A locked writer is named as a gap;
coverage files are withheld while any writer remains locked. A coverage file
that disappears during copying is named as a gap. This also applies to coverage
without a dependency map. A lock scan alone cannot establish that a newly
executed descendant has reached its startup shim; that handoff remains a gap
in the protocol's guarantee.

Aggregation reads each process START and EXIT record and unions evidence by
test. Each pytest worker reuses its source-text and source-scope caches across
test aggregations; the caches are discarded when the worker exits. Missing exit
records use precomputed per-PID counts instead of rescanning all STARTs.
The shard test step uses the same source import path as the serial recorder.
The reusable dependency-map safety comparison reports every lost path and unit
for shared tests, exempting only source paths changed between the clean map
commits. These measures follow the owner's 2026-12-15 13:02 and 15:06
directions to ship working behavior and keep testing within its time bounds.
The comparison also fails for each baseline test still in the candidate commit's
test inventory that is absent from the candidate map; deleted tests are exempt,
and candidate-only tests are reported separately without failing the comparison.
The comparison CLI supports both direct script execution and module execution;
both forms load the same selection policy and validate the same map evidence.
Catalog opens also retain the catalog compiler inputs and all scopes in the
reviewed compiler files, so a warm cache does not omit the cold compile path.
Recording any catalog connection line retains all its scopes. Every test also
retains all scopes in the reviewed ledger cleanup files: garbage collection
may execute them in a test that never otherwise touches the ledger. These
expansions do not establish complete map equivalence; compare complete maps to
detect other omissions.

Untracked editable-install `entry_points.txt` and `direct_url.json` metadata
are represented by the packaging configuration paths in both map envelopes
and safety comparisons; tracked files retain their identity. Every test retains
those configuration paths, which both force full selection. This accounts for
generated entry points and installer provenance even when metadata is absent or
removed between tests. Observing the setup, bounded ledger read, owner liveness,
or expected-output execution files retains all scopes in the observed file:
their branches depend respectively on install state, read progress, observer
scheduling, and prior history. These conservative rules follow the owner's
2026-12-15 13:02 and 15:06 directions above.

Following the owner's 2026-12-15 13:02 and 15:06 directions, test shards create
fresh editable installations, matching the serial recorder's install mode.
The reviewed state-dependent execution files retain all scopes when observed;
the token-operation import group is retained together, and ledger cleanup
files remain unconditional because cleanup can run asynchronously. Map
envelopes and safety comparisons exclude the reviewed runtime artifact
locations (pytest caches, Hypothesis data, duration records, bytecode and
temporary test directories). Tracked files are protected, as are files in the
recorded test's own temporary directory. Temporary-looking untracked source remains an ambiguity of
this convention and must not be treated as independently proven source coverage.

A synthetic full-inventory run on 2026-12-17 merged 1,342 process records
with 100 source references each in 2.716 seconds. It read and parsed 100
distinct sources, with operation counts asserted rather than a wall-clock
limit. In a separate 2.954-second profiled run, globbing accounted for 0.873
seconds and sorting for 0.924 seconds cumulative; process-record and source
reads accounted for 0.296 seconds cumulative. This is a synthetic benchmark,
not the timing of the real full-suite recording. The 2026-12-15 15:06 owner
direction requires the time and space efficiencies to fit their bounds; the
13:02 direction is to ship working behavior and simplify iteratively.

CI sizes shards from selected tests and their timing evidence. Full main,
nightly and manually dispatched runs retain full-suite evidence. Release
requires successful full CI for the exact tagged commit. Pre-push runs the
selection once in the hook-less CI interpreter. It uses `gh`
to find a successful main push at the exact merge base and download its
`test-dependencies-<sha>` artifact; `gh` must be installed and authenticated.
If the artifact or authentication is unavailable, the hook runs the full suite
and prints the reason. The selected count and reason are printed locally; CI
also writes them to the job summary. A fallback must print its cause.

Selection belongs to the runner receiving it: isolated test subprocesses do
not inherit its selection file, because a nested runner may have a different
inventory. This preserves fail-safe validation for each runner while following
the owner directions of 2026-12-15 13:02 (ship working behavior and simplify)
and 15:06 (keep tests within their time bounds).

The selection contract is exercised by `tests/test_selection_policy.py` and, against
a scratch repository, `tests/test_known_path_changes_select_few_tests.py`;
workflow and runner integration require their own end-to-end proofs.

## Partial recording after aggregation change (2026-12-17)

A run at `fa9d9c76` aborted after 442 tests because its runner found the
stable tiktoken cache missing. Aggregating the 1,657 process START records
for those tests, including record reads and per-test merges, took 12.247
seconds and cached 905 source files. It emitted an incomplete map, not a
full-suite selection proof. Final static scanning and map serialization are
outside this measured merge time.

## Replay against the common ancestor (2026-12-17)

Correction: the following cumulative table does not measure per-PR selection.
The independent-diff replay below supersedes it for that purpose. It reuses the
`fa9d9c76` map, which had nine recording failures; it is not an exact-parent
map for these commits and is not a production safety proof. Only
`commit^..commit` paths were passed to the current selector. Inventory and core
checks were retained. All changed executable tests were included. The core check
names `tests/test_gate_timing_currency.py`, absent in these historical trees.
For the last two rows the first trigger is unaccounted inventory additions since
the map base: `tests/test_chunked_suite_tiktoken_cache_preparation.py` and
`tests/test_xp_rate_worker_admission_clock.py` in both, plus
`tests/test_content_retention_writer_contention.py` in #575. This is an
inventory trigger, not a changed-path trigger.

| PR | Independent selection | Changed tests | Mutation check |
| --- | --- | --- | --- |
| #565 `fa9d9c76` | FULL 1,337: missing core test | 3/3 | Not run |
| #566 `cf8f773f` | FULL 1,337: missing core test | 5/5 | Prior scratch run: ledger binding test caught the reverted hunk and passed pristine; full run interrupted |
| #572 `c6127f94` | FULL 1,337: missing core test | 3/3 | Not run |
| #575 `01fed96c` | FULL 1,340: unaccounted inventory | 1/1 | No non-test source hunk |
| #574 `40d68c08` | FULL 1,340: unaccounted inventory | 5/5 | Prior scratch run: lane failure test caught the reverted hunk and passed pristine; four other tests failed in the mutated run |

The earlier runs did not establish the cause of every other failure. They are
not counted as mutation catches. These results do not measure how narrowly an
exact-parent map would select each PR.

The squash commits have intervening main-line changes. The #566 patch applies
to `fa9d9c76`, but the #570, #573 and #574 patches do not apply cleanly there.
The cumulative diff to each actual commit is therefore the safe comparison
against that single ancestor map; it is not an isolated replay of each PR.
The recording completed the inventory, but nine test files failed. Its
3,301 process START records for 1,337 tests took 31.217 seconds to read and
merge, caching 1,849 source files. Final static scanning and serialization
are outside that timing. In a separate remeasurement on the same tree and
map, the static scan took 2.975 seconds and serialization took 3.441 seconds;
these are separate runs, not an end-to-end timing. This does not establish a
clean full-suite map.
The replay uses that map as a conservative input. The three always-FULL
results below are determined before map validation.

| PR (squash) | Cumulative selection | Changed executable tests included | Mutation proof |
| --- | --- | --- | --- |
| #566 (`cf8f773f`) | FULL (1,337): core test missing from current inventory | 5 of 5 | `test_ledger_time_binding_structure.py` caught the reverted ledger hunk; full run interrupted |
| #570 (`e9ad279b`) | FULL (1,337): `scripts/test/prepush_ci_parity_gate.py` | 4 of 4 | Unproven: full run had seven failures; the ledger test also failed pristine, and the targeted bounds test passed on both |
| #573 (`06eb24fd`) | FULL (1,338): `scripts/test/prepush_ci_parity_gate.py` | 3 of 3 | `test_distribution_probe_readonly.py` caught the reverted timeout hunk; full run interrupted |
| #574 (`40d68c08`) | FULL (1,340): `.github/workflows/ci.yml` | 5 of 5 | Caught: `test_lane_failure_categorical_table.py` failed in the full mutated run and passed pristine; four other files failed in the mutated run |

## Evidence (incomplete local replay, 2026-12-17)

At base `cf8f773f`, the recording run executed all 1,337 executable test
files in 954.88 seconds, with four failures. One failure was caused by the
recorder resolving an interpreter path while an isolation test guarded
`Path.stat`; another was a platform process-observation failure. The recorder
was interrupted after 1,832.91 seconds, while repeatedly parsing source during
aggregation, without producing a map. Complete/incomplete coverage is unknown;
this is not a successful CI recording or evidence that selection is safe.

The following are cumulative comparisons from that base, as the merge-base
policy would see them. With no map, the release falls back to full; the other
rows independently force full because they include the named test-infrastructure
path. Full selection includes every changed executable test in those rows.

| First-parent PR commit | Selection | Mutation check |
| --- | --- | --- |
| `58d6628a` | FULL: map unavailable (1,337) | Not run; only source hunk is in prohibited `_version.py` |
| `c94f06c0` | FULL: `scripts/test/prepush_ci_parity_gate.py` (1,337) | Not run |
| `e9ad279b` | FULL: `scripts/test/prepush_ci_parity_gate.py` (1,337) | Not run |
| `c6127f94` | FULL: `scripts/test/prepush_ci_parity_gate.py` (1,337) | Not run |
| `06eb24fd` | FULL: `scripts/test/prepush_ci_parity_gate.py` (1,338) | Not run |

No mutation comparison or outside-selection failure check was completed; no
conclusion about selection misses follows from this replay.

## Exact-parent replay with selector overlay (2026-12-17)

This supersedes the historical selection counts above. The selector and
recorder files and their core tests were overlaid on the PR trees. Overlay-only
new tests were accounted for as added inventory. The maps were recorded on the
exact parents, without the overlays. Neither recording was a clean full-suite
CI run, so these results do not establish a production-qualified map.

| PR | Parent map | Selection | Changed tests | Mutation check |
| --- | --- | --- | --- | --- |
| #566 `cf8f773f` | `fa9d9c76` | FULL 1,339/1,339; changed architecture records have no map entries | 5/5 | Reverting a ledger source hunk caused selected `test_conversation_spend_deadline.py` and `test_ledger_time_binding_structure.py` to fail; both passed pristine. The full mutated run had an incomplete core-test overlay, described below. |
| #575 `01fed96c` | `40d68c08` | 148/1,342 | 1/1 | Not requested; the PR changes a test only. |
| #574 `40d68c08` | `374668be` | Not replayed | Not measured | Not run: neither recorded map is at this PR's parent. |

The #575 parent recording ran 1,340 test files, with five failures: the
recording audit conflicted with the guarded `Path.stat` in the home-isolation
test; the distribution test timed out; the two real-platform reaper tests
could not observe processes in the sandbox; and a storm coordinator watchdog
timed out. Its map has 139 incomplete records. The selector includes incomplete
records conservatively, but a failed recording is not evidence of a clean CI
map.

The #566 selected run initially propagated the outer selection file into nested
runners. A scratch wrapper removed that variable after the outer selection;
the original run is excluded. The corrected run still lacked the current
`tests/_gate_shard_plan.py` and timing manifest required by the overlaid core
currency test, and the overlaid shadow runner expected a newer pre-push helper.
After adding the shard helper and current manifest to the pristine scratch
tree, the currency test passed. The full mutation run was not repeated with
all overlay dependencies repaired, so its aggregate failure list is not a
clean pristine-versus-mutant comparison. Only the two named tests with passing
pristine controls are counted as mutation catches. Real-platform reaper failures
are excluded: this sandbox denies the process enumeration those tests require.

The nine failed files from the `fa9d9c76` recording were rerun once without
recording. Seven passed: `test_billed_ceiling_adapter_integration.py`,
`test_content_tokens.py`, `test_distribution_selected_user_runtime.py`,
`test_gate_embeddings.py`, `test_home_reclaim_isolated_config.py`,
`test_call_timestamp_routing_inventory.py`, and
`test_distribute_refuses_unprovidable_runtime_dependency.py`. The original
home-isolation failure was the recorder's path resolution calling guarded
`Path.stat`; the two last tests had hit the per-file timeout, and the selected
runtime test had hit its interpreter-probe timeout. The other original
failures were a retry-deadline assertion, a token-counter mismatch, and an
embeddings precondition assertion, respectively; their underlying causes were
not established by a passing rerun.

`test_reaper_real_platform_stdio_trio.py` failed again because process
observation is denied in this sandbox. `test_snapshot_retention.py` also failed
again: the retention code compares the entire file stat across an SQLite read,
and on this scratch filesystem the read changes access time. This is a
filesystem-sensitive behavior, not proven to be solely a harness defect.
Those two failures remain unresolved; the pristine scratch suite is not clean.


## Reusing a full run after a squash merge

A push may reuse a completed full CI run from this repository when GitHub records
the same git tree and every configured Python and shard succeeded. Commit messages
and commit IDs do not establish equivalence. Missing, failed, partial, ambiguous,
expired or unavailable evidence runs the full suite. Manual and nightly runs
always run in full; pull request selection is unchanged.

The gate-plan summary and selection-plan artifact name the original run and head
commit. Coverage, readiness and timing evidence come from that run. Its verified
dependency map is published for the new commit, with the original run recorded,
so subsequent pull requests still have exact-commit selection evidence. Pricing,
security and other service-dependent checks continue to run.

Publication still requires a successful main push run for the tagged commit.
The release guard independently follows any reuse reference and verifies the
original full run, artifacts and tree equality again. A reference cannot point
to another reused run.
