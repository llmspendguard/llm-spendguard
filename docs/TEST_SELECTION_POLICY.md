# Test selection policy

Owner decision, 2026-12-17 17:04: select tests for pull requests and pre-push;
run the full suite on main and nightly. Owner decisions, 2026-12-15 13:02 and
15:06: ship working behavior and simplify iteratively, while making testing
fast enough to stay within the time bounds.

Selection is computed against the merge base with `origin/main`, using the
dependency map published for that exact commit. A full main run records and
publishes a commit-keyed map; nightly runs record one as well. A pull request
with no usable merge-base map runs the full suite. A map is usable only when it
was recorded from a clean tree at that commit and its test inventory matches
the merge-base inventory. Missing, stale, incomplete or malformed map evidence
must never silently narrow a run.

The selected inventory is the explicitly justified invariant core, all tests
whose recorded paths intersect the changes, all tests whose dependency evidence
is incomplete, and every changed or added test. Any unmapped changed path,
unaccounted inventory change, deleted or unsupported path status, or path in
the policy's named always-full set forces the full suite. The set covers CI,
test infrastructure, dependency files, startup hooks, and capability registry
and surface generators. An explicit force-full option also runs the full suite.

CI sizes shards from selected tests and their timing evidence. Full main,
nightly and manually dispatched runs retain full-suite evidence. Release
requires successful full CI for the exact tagged commit. Pre-push computes one
selection and gives it unchanged to the hook-less and hooked legs. Every run
reports the selected and total counts and its reason; CI also writes them to
the job summary. A fallback must print its cause.

The selection contract is exercised by `tests/test_selection_policy.py`;
workflow and runner integration require their own end-to-end proofs.
