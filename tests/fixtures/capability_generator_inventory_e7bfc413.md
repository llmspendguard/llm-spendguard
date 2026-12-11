# Surface generator baseline at e7bfc413

The file paths below are relative to `src/spendguard/interface/`. Registry import
eagerly reads CLI projection resources (`capability_registry.py:24`), MCP
contracts (`capability_registry.py:64`), and the JSONL registry
(`capability_registry.py:185`, `:223`). The projection loaders read resource
files at `capability_cli_projection_models.py:105`. These are in addition to
the direct inputs noted below.

| Generator | Baseline inputs and existing guard |
| --- | --- |
| API exports, `capability_surface_generation.py:125` | Registry records and core callable signatures (`:89`); surface parity guard. |
| Existing API documentation, `capability_surface_generation.py:158` | Registry variant records and existing function identities; surface parity guard. |
| MCP tools, `capability_surface_generation.py:232` | Registry records, schema and binding factory; registration door and surface parity guard. |
| CLI callable bindings, `capability_cli_callable_generation.py:14` | Registry records; surface parity guard. |
| CLI dispatch, `capability_registry.py:27` | CLI dispatch JSON declaration; surface parity guard. |
| CLI parser projections, `capability_registry.py:24` | CLI argument, manual-option and grammar JSON declarations; CLI help and surface parity guards. |
| Grouped CLI help, `capability_cli_help_generation.py:22` | Grammar declarations plus hand-kept introduction and footer at `:8`; CLI help guard. |
| Root and command parser help, `capability_cli_help_generation.py:139` and `:63` | Grammar, argument, manual-option and MCP contract declarations; CLI help guard. |
| Reference, `capability_documentation.py:46` | Registry records, CLI projections and hand-kept routing guidance at `capability_registry.py:31`; documentation guard compares `docs/CAPABILITY_REFERENCE.md`. |
| Scorecard, `capability_scorecard_rendering.py:4` | SQLite query, but `capability_catalog_connection.py:78` reads source files to determine the catalogue key; scorecard tests and checked-in scorecard. |

The baseline has 11 generator output rows (root and command parser help are
separate rows); none succeeds with all removed sources unavailable. The isolation test runs
each case independently with a precompiled catalogue and the registry and
declaration files removed; it records the first missing file for each row. It
uses a namespace-package shim for generator entrypoints. A separate root-import
row tests ordinary package initialization and also fails on the baseline. The digest test adds complete serialized
projection and text pins to the existing guards, using the baseline fixture.

The API signature pin introspects every generated wrapper. One signature has a
mapping-proxy default containing live callable objects whose string repr embeds
process-specific addresses; the pin preserves all nested contents and records
callables by module and qualified name instead of those unstable addresses. Hooked and hookless Python have separate signature digests:
18 lazy exports have concrete signatures in the hooked process and variadic
signatures in the hookless process. MCP's emitted names, descriptions, schemas, coverage and
the arguments passed to the binding factory are pinned; arbitrary callable
behavior is not a finite generated artifact and is covered by behavioral tests.
