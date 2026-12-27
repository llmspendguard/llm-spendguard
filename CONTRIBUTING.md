# Contributing to llm-spendguard

Thanks for helping. spendguard governs real money, so the bar is: **never break a caller (fail-open),
never report a wrong price, never spend without an estimate.**

## Setup
```bash
git clone https://github.com/llmspendguard/llm-spendguard && cd llm-spendguard
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev,openai,anthropic]"
pytest                       # the whole suite (offline; no network, no spend)
```
Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) first, then the module map in
[src/spendguard/README.md](src/spendguard/README.md).

## Ground rules
- **Fail-open.** Anything on a gated call path must let only `SpendGateRefused` propagate; wrap the rest
  (see `gate._guard`). A bug in spendguard must never abort a user's legitimate job.
- **Never hardcode a price.** Use `pricing.py` / `prices.json`. `spendguard audit --ci` fails the build on
  any stray gpt-5.5/Opus literal — this is the founding-bug guard; keep it green.
- **Estimate-first + caged for our own LLM use.** Any new feature that calls an LLM must (a) print a
  zero-spend estimate and require an explicit `--run`, and (b) run inside `calls.context(intent="spendguard:*")`
  so it hits the meta budget. No unbounded loops/fan-out.
- **Self-contained.** No new *required* dependencies (SDKs/otel/yaml stay optional + lazy-imported inside
  functions). All state under `$SPENDGUARD_HOME`. No coupling to any host repo; paths are parameters.
- **Be honest in output.** If a signal is a heuristic, say so (see `validate`/`cascade`). Don't present an
  estimate as actual or an unverified quality as verified.

## Tests
Tests are standalone scripts under `tests/` (some self-isolate via `os.execv`); `pytest` runs them all via
`tests/test_runner.py` as subprocesses in a temp `SPENDGUARD_HOME`. To add one: write `tests/test_<x>.py`
that prints `[OK]`/`[FAIL]` lines and exits non-zero on failure (or just `assert`); the runner picks it up.
Keep tests **offline** — stub SDKs (see `test_gate.py`), don't make real API calls. New money-critical
logic (pricing/reconcile/estimate/gate) needs a direct test.

## Adding things
- **A CLI command:** add the function + a `main(argv)`/`cmd(argv)` in its module, wire one line in `cli.py`,
  document it in `README.md`'s command reference.
- **A config knob:** add it to `config_schema.SETTINGS` (one entry) — it then appears in `config`/`init`/SETUP
  and validation automatically.
- **A new SDK surface to gate:** `spendguard.register(module, Class, "method", gate_fn)` + a small estimator;
  add its prices to `pricing.py`.
- **A new provider:** `adapters.register_provider(...)` (OpenAI-compatible) + prices.

## Capability registry

After changing the capability registry, run `python scripts/test/regenerate_capability_reference.py`
from the repository root to regenerate its generated reference, scorecard and output digest pins.
Run the same command with `--check` to list stale outputs without updating them. This is a
contributor maintenance tool under `scripts/test`, rather than a product capability: it updates
repository fixtures and documentation and has no runtime CLI, API or MCP surface.
The command uses the current interpreter; supply `--hooked-python` and `--hookless-python`
for both API pins. If only one mode is available, the other existing pin is retained and reported.
Rebuilding a missing or malformed pin fixture requires both interpreter modes.

## Commits & PRs
- Conventional, imperative subject; body explains *why* + what was verified (tests run, audit clean).
- Run `pytest` and `spendguard audit --ci` before pushing. CI tests pull requests on Python 3.11; pushes to main, nightly runs, and manual runs test Python 3.11 and 3.14.
- Sign-off / co-author trailers welcome.

### Local pre-push suite

Run `./.venv.nosync/bin/python scripts/test/prepush_ci_parity_gate.py` before pushing. It runs the shared suite, including the pytest chaos tier, in a cached hook-less editable environment and again in the development venv `spendguard distribute` arms (`distribute.dev_venv` under the main checkout, `.venv.nosync` by default), even when you push from a worktree. Before either leg starts, the gate checks that this interpreter's spendguard startup gate is active. If it is not, the push fails at once and the message names the interpreter. A worktree's own venv is never used for the hooked leg, because distribute disarms it. The first run installs the CI extras; dependency or workflow changes rebuild the cache. Test children use the shared runner's isolated homes, stripped provider keys and dead proxy. A failed leg blocks a successful result and reports the failing files in its suite output. No hook is installed automatically. To opt in from the main checkout or any worktree, run:

```bash
install -m 755 scripts/git-hooks/pre-push "$(git rev-parse --git-common-dir)/hooks/pre-push"
```

This installs into the shared hooks directory, covering the main checkout and every worktree.

- The hook runs the parity gate before every push except pushes that only delete refs. A failing gate blocks the push; a full run takes a few minutes. Use `git push --no-verify` to skip it for one push.
- In a worktree without its own `.venv.nosync`, it symlinks the main checkout's `.venv.nosync` (the name is gitignored). It puts the checkout's own `src` first on `PYTHONPATH` so both legs test the code being pushed.
- It clears git's repository-local variables (`git rev-parse --local-env-vars`, such as `GIT_DIR`) before the suite runs. Without that cleanup, the suite's git subprocesses act on the real repository; one run wrote `core.bare=true` into `.git/config`.
