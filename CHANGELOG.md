# Changelog

All notable changes to **llm-spendguard**. Format loosely follows Keep a Changelog; dates are UTC.

## [0.16.102] — 2027-01-02

### Added
- **Every known model has an answer for the day its vendor stops it.** The catalog names a successor at the same vendor,
  or the reason there is none, for every older chat, plan, embedding and image model. A successor is used only once the
  vendor has stopped the old model, keeps the requested effort level, and the caller is told.

### Fixed
- **Use of a model without a known price counts toward every budget after the call too,** as a labelled estimate. A later
  price or bill replaces it, including an estimate already corrected to a known price. Corrections remain in the record.
- **A refusal or error the vendor charged for is never sent again by itself.** Its usage is recorded once, including
  streaming, vision, embedding and bulk calls, and the caller is told.
- **A vendor's "no such model" code is recognised in every form it is sent,** so the successor is used.
- **Replacement notices stay with batch jobs** submitted through chat and embedding helpers and are repeated after
  a restart. A missing successor is never offered again as its own recovery request.
- **A delegated job names the model that did the work first,** and the planned one when it differs. JSON execution
  returns one document with both models.

## [0.16.101] — 2026-12-31

### Changed
- **Calls at once on a subscription plan are learned, never preset.** The vendor's own refusals lower the number and
  successes raise it again, shared by every program on the computer. A refused call waits and is tried again. A ceiling
  exists only when you save one. Bulk and queued work follows the same rule.
- **Before a plan program starts, memory is checked.** A start can wait a short time for memory; it is never refused.
- **The outcome log describes each change, not the whole waiting list.** Past its limit it is compressed into an archive;
  no record is deleted.

### Fixed
- **Ctrl-C always stops the local web and MCP servers.** Python could discard it when it came at the moment a finished
  helper program was cleaned up; the server then went on.
- **An agent job that made its edits is finished, also when it ends without a closing text.** It was called refused. Actions
  the agent was not allowed to take are named in the result, and only a job that never started is called refused.
- **Codex calls wait while the shared helper changes over.** They were refused at once after every update until the new
  helper had warmed all its workers. The helper now serves first and warms afterwards, repairs a lost connection point,
  and ends in limited time. A call waits only within the time it already has.
- **The release check asks each route for an exact echo** and keeps the expected value with the record, so a model's
  arithmetic no longer decides whether a route works.
- **Use-log records survive rotation races.** Appends retry when the live file changes, and readers rescan when an archive changes during the read.
- **A plan model the vendor no longer lists keeps going to its successor.** The note that a plan does not offer a model no
  longer expires while the vendor's current list still leaves the model out. Ordinary calls, estimates and the release
  check use the same answer.
- **A stuck call no longer holds up a bulk job.** Its worker is replaced, and a task's clock starts when a worker takes it.
- **A paid bulk job with a dollar cap always ends.** When the rest of the cap cannot pay for the next call, the job stops
  and names the cap, the amount used and the estimate that did not fit.
- **One entry that cannot be replayed no longer holds back other records.** It moves to its own file with its reason, and
  catching up runs in short steps that let live calls through. A run killed at any moment loses nothing and records
  nothing twice.

## [0.16.100] — 2026-12-29

### Added
- **Current models and prices for every provider.** Each catalog record carries its vendor page and the date it was
  read, with Batch, cached and long-prompt rates and limits where the vendor states them.
- **A stated successor for retired models.** A call to a retired model goes to the same vendor's recorded successor, and
  the caller is told. The notice never stops the call, even when warnings are errors.

### Changed
- **The request form for a structured reply comes from the catalog.** Claude models that refuse forced tool use get
  `output_config.format`. A model whose vendor states no format uses the prompt and a local check.
- **Plan routes check a prompt against their program's own measured limit before the call,** counting the whole command
  and environment, and on Linux the limit for one argument. Python, the command line and MCP give the same answer.
- **Call and queue searches read only the rows they return.**

### Fixed
- **Catalog kinds now identify embedding, rerank, and Robotics models correctly; release acceptance skips vendors that cannot answer prompts.**
- **A search of the use log finds a record written a moment ago,** also where a file's time lags the clock, as on Linux.
- **A missing Batch rate no longer ends in `KeyError`.** Asking for the rate raises `PriceRateMissingError`, which names
  the model and the rate. A job for that model runs on a marked estimate.

## [0.16.99] — 2026-12-28

0.16.98 was tagged but never published. This release contains everything listed under 0.16.98, and the fix below.

### Fixed
- **Release acceptance matches packages built from the same commit on different machines.** Generated SQLite members
  are identified by their schema and rows, excluding only the compiler's source cache key.

## [0.16.98] — 2026-12-27

0.16.97 was tagged but never published. This release contains everything listed under 0.16.97, and the fixes below.

### Added
- **Every command, MCP tool, and web request records a local use.** Starts and outcomes, safe argument metadata, and linked ledger call IDs are retained in private, compressed JSONL segments; `use-log` reads them across Python, CLI, and MCP.

### Fixed
- **The Claude plan route detects a reply split across messages.** It raises a known model's output ceiling and reports a split reply as cut off instead of returning its last piece as a complete answer.
- **A release with a waived check can be published.** The publish check accepted such a release and then stopped with an
  error while printing the waiver, because the public tag leaves out who waived it.
- **A long reply from a plan route is no longer thrown away.** Most plan routes take no output limit, but a reply whose
  estimated size reached 32,000 tokens, or the model's listed limit, was reported as cut off and its text was dropped.
  A reply now counts as cut off only when the vendor says so or when it reached a limit that was really sent.
- **Tests never receive the host's vendor credentials.** The test runner removed eight named keys and now removes every
  variable whose name ends like a credential.

## [0.16.97] — 2026-12-27

### Fixed
- **A plan route carries a long prompt whole, or refuses it before the call.** Google's command-line tool silently cuts one
  message at 192,000 bytes. A longer prompt now goes as several messages of one conversation, and a cut that the tool
  records is a failure with no reply text. Other routes refuse a prompt over a known limit and name both sizes. A route
  chosen by spendguard must fit the prompt; a vendor the caller named is never swapped.
- **An update no longer stops jobs that are already running.** The process that runs shared Codex jobs, and the MCP and
  ask HTTP services, exited as soon as their source changed, and accepted jobs were lost. Each now keeps serving, shows
  the pending update in its status and exits only when idle. A request is either finished or refused before it starts.
- **An older vendor listing no longer erases a newer refusal,** and one failed row does not stop a reprobe.
- **A price update that leaves out a known rate no longer loses that rate.**
- **Rereading an older batch keeps its recorded amounts** and reports a failed reread as unverified.
- **A retried move of queue rows out of the ledger keeps one copy** and never drops a source that changed.
- **Ledger projection maintenance restores the caller's progress handler** and fails promptly on a held write lock.
- **The process cleaner treats a process it cannot read as uncertain,** and a vanished process does not end its scan.
- **Repository scans skip a file or folder that vanished after it was listed.**
- **A compiled model catalog that does not match its source is no longer used.** The catalog is then read from its source,
  so an old copy can no longer hide newer models or prices. A corrupt compiled copy is handled the same way.
- **`SPENDGUARD_SHED_LANES` now works.** The variable was documented but never read. It overrides the saved list of
  protected plans for one process; the value `none` protects none there. The saved list is unchanged.
- **A streamed reply cut off by the connection is recorded as unfinished,** with an estimated cost. It was recorded as
  finished and billed, with a guessed output count. A stream the caller stops on purpose is a finished call with an
  estimated cost.
- **Calls follow the model names vendors serve today.** A short Anthropic API name resolves to the dated name the vendor
  lists. A Gemini plan model that is no longer listed moves to its catalogued successor, with a notice to the caller.
- **Gemini 4 and Gemini 3.8 Flash use Google's published prices,** and each call is priced by its own date.

### Added
- **A release tag needs a green acceptance run for its exact commit and package.** The run calls real vendors with the
  built package. A paid check starts only when the amount spent plus the most that check could bill fits under the given
  cap. Each paid request is sent once, output is not limited, and output far above the declared amount stops the
  remaining paid checks by name. A model with no known output bound is replaced by one from the same vendor,
  and the estimate and the record name the replacement. The expected output is a setting,
  `release_acceptance.expected_output_tokens`.
- **The acceptance run keeps the evidence of a failed check.** The whole reply is saved in a private file, and the estimate
  names the checks that cannot run before anything is spent.
- **The long-call acceptance check asks for something every model will write.** It asks for numbered lines from a random
  start, instead of an exact code repeated on every line. When the first whole reply is quick, one second call is sized
  from the measured speed and the model's published output maximum. A whole reply at that maximum passes even when it
  takes less than 300 seconds, and the record says that this rule decided it.

### Tests and CI
- A pull request selects tests for its own changes, counted from where its branch started. Main, nightly and manual runs
  use Python 3.14 as well as 3.11.
- A test script cannot read or change files in the account's real store.
- Tests that depended on machine speed now check the order of events.

## [0.16.96] — 2026-12-27

### Fixed
- **A plan-share refusal on one lane moves the call to the next lane.** A call that may run on several plan lanes walks
  them in order. When one lane's single-call share guard refused, the refusal ended the whole call although other lanes
  had room. The refusal now skips only that lane, in the delegation walk, the learned-routing walk, bulk calls, the
  reactive and proactive substitutes and the plan-admission redirect. If every lane refuses, the error names each lane
  and its reason. A call with one lane, or pinned to one lane, is still refused. The guard's threshold, message and
  override are unchanged, and a share refusal is not recorded as a provider failure, a cooldown or a routing loss.
  Learned routing is skipped when the caller names its lanes, and a successful result lists the lanes that were
  skipped. Proven on stand-ins only.
- **An admitted delegate job survives a broker transport timeout while its worker is alive.** The client treated a
  timeout after admission as final and the job was marked failed and "refused" although its worker was still working.
  A transport error after admission is now recorded in the execution journal and the client keeps polling for the
  worker's outcome until the job's deadline plus its grace. Status reports the job as running, with the count of
  re-attachments and the last transport error. A failure after admission has its own reason, separate from a refusal
  before admission. Results and partial patches stay collectable, and a handler whose client disconnected releases its
  slot. Proven on stand-ins only.

### Changed
- **The platform homes and the settings schema load on first use, not at import.** Importing the package reads fewer
  files at start-up.

### Tests and CI
- Test selection: a changed file selects the tests that read it; dependency records of tests whose children hide from
  the recorder or end abruptly are complete; two local helper scripts no longer force every test to run.
- CI plans its test jobs from durations observed on CI, runs the readiness gates as parallel groups and runs the
  pricing check once per run. More than 25 untimed test files now warns instead of failing the run.
- Tests that bounded a real child process with a short deadline use the product's deadline, and 60 test files use their
  own clock instead of a stand-in on the shared time module, so they pass on a loaded machine.

## [0.16.95] — 2026-12-25

### Fixed
- **A launcher that cannot load its runtime no longer holds its siblings during rollout.** On a user site shared by
  several launchers of one Python install, one launcher that failed the isolated runtime import held every launcher on
  that site. A launcher that cannot stage or import its own runtime is now reported as its own row
  (`preflight-refused`, with the real error and a way forward), is never chosen to install the site, and holds no
  sibling whose own runtime passed. An unidentified interpreter and a bad release wheel still hold.
- **Each launcher of a shared user site starts from its own runtime.** A universal build declares one platform for all
  its architectures, so launchers running different architectures resolved the same runtime folder and one of them
  could not load its compiled extensions. The runtime folder identity now includes the architecture the interpreter is
  running as, evaluated by one expression that the rollout and the installed user hook both use. If no own runtime is
  staged for an interpreter, the hook starts from the runtime it was installed with, as before. Proven on stand-in
  launchers; not yet proven on a real host.

### Tests
- The coordinator callback-deadline cases are ordered by events with a private clock instead of short wall-clock
  windows, so they pass on a loaded machine.

### Known limits
- Old user-runtime folders are not retired by any code; they accumulate until removed.
- Rollout check and dry run never stage a runtime; before the first apply they report `runtime_import: undetermined`.

## [0.16.94] — 2026-12-25

### Fixed
- **An unfinished call counts as an upper-bound estimate and never refuses other work.** One call with no final cost used
  to refuse every paid admission and most ledger reads until someone settled it. The daily, intent and family budgets now
  count such a call at its conservative upper bound, as an estimate in its own column; the per-process limit counts
  measured spend only. Ledger readers return the measured total and report the unfinished calls beside it instead of
  raising. `spendguard settle-call` remains the way to replace the estimate with a final amount. `allow_unsettled` is
  still accepted and has no effect, and `LedgerSettlementIncomplete` is still exported and is no longer raised; both are
  removed in a later release. Proven on stand-in ledgers; not yet proven on a real run.
- **A grouped realtime call is sent once and honours its caller's timeout and retries.** A realtime call that joined a
  group could be sent a second time after its caller's deadline, and the group ignored the caller's `retries`. The group
  now carries the caller's timeout and retry count, and a billed reply that arrives after the caller's deadline is
  recorded once with the reason `reply_after_caller_deadline`. Proven on stand-in providers with a fake clock.
- **A direct call's queue record ends as done or failed, never as queued work.** The bookkeeping record of a direct call
  could return to the queue with no gate signature, where nothing could run it and the summary offered a recovery command
  that did not apply. Such a record now settles only as done or failed (`direct_call_failed:<error class>`, or
  `direct_call_owner_gone` when its lease expires), the summary groups rows by intent and real reason, and recovery is
  offered only for signed rows. Proven on stand-in queues.
- **A queue failure reports its original error.** A rollback issued with no open transaction replaced the real error with
  "cannot rollback - no transaction is active". The rollback is now attempted only when a transaction is open, at all four
  sites, and `lease` returns the true error text.
- **A finished receipt refresh is published in its own tick, and failed sections are retried.** The background refresh
  stopped computing early to leave time for the save, then checked the save against the same shortened deadline, so a
  finished snapshot was deferred. The save now runs against the full deadline, a failed section is retried instead of
  reused, and each failed section reports when it failed and its last good value. Proven on stand-in clocks; the real
  save duration against the reserve is not yet measured.
- **The estimate banner uses the current standard error stream.** It held the stream that existed at import time and
  failed with "I/O operation on closed file" after the stream was replaced.
- **An excluded interpreter copy no longer holds the real interpreter during rollout.** A copied framework interpreter
  that rollout excludes still claimed the shared user site, so every real interpreter that shares it was held. An excluded
  interpreter is now never a holder; holds are computed in one function for apply, dry run and check; a held row is
  reported as `pending_until_hold_clears` with the surface, what holds it and the way forward. Proven on stand-in
  interpreters.
- **An expired ledger writer start-up is reported as that, not as an exhausted reservation.** Under load, a caller whose
  wait for the shared ledger writer ran out was told its reservation deadline was exhausted. The refusal now names the
  writer start-up.

### Tests
- Three lane-probe cases and the governance cold-start case are ordered by events on a still clock, so they pass on a
  loaded machine. The queue saturation-retry case is deterministic.
- The rate-limit retry cases record only the retry wait of the call under test, not every thread's sleep, and the
  architecture guard test scans the real package once per gate instead of once per case.

### Known limits
- A realtime call with no timeout and `retries` above zero can still be sent twice; a 429 retransmit ignores `retries`.
- The raw SQL stream omits unfinished calls without a count.
- A cut stream stays unfinished until `settle-call` is run for it.
- A venv whose install target cannot be determined still holds every interpreter during rollout.
- `submit(wait=False, deadline_s=...)` still ignores `deadline_s`.

## [0.16.93] — 2026-12-25

### Added
- **Settle one unfinished call, and list unfinished calls.** A realtime call cut off mid-reply is recorded with its
  input-cost floor and no final cost, and until now nothing could complete it. `spendguard settle-call` closes one named
  call from provider-measured usage (stored as billed) or from a conservative upper bound (kept as an estimate, in its own
  column; the cost stays empty). It is a dry run unless `--apply` is given, needs a written reason, refuses an amount below
  the recorded floor, raises the floor already booked in spend events so the call is counted once, and writes the audit row
  in the same transaction. `spendguard unfinished-calls` lists the calls with no final cost. The refusal caused by an
  unfinished call now names the call and the command that closes it. Both operations are on the CLI, the API and MCP.
- **One declared default model.** Built-in defaults no longer name superseded models; the adjudicator's built-in default is
  the advisor reasoning default.

### Fixed
- **A plan-route call honours the caller's timeout up to the route's ceiling, on every path.** Every plan route cut a call
  at 300 seconds whatever `timeout_s` the caller passed, and said nothing. A stated timeout is now honoured up to a declared
  ceiling per route, and every result and ledger row reports `requested_deadline_s`, `applied_deadline_s`, `deadline_basis`
  and `deadline_ceiling_s`, so a reduced limit is never silent. The warm daemon clocks, the silence watchdog for read-only
  turns, the lane queue lease and the drain heartbeat all derive from the applied deadline, so a slow call is not cut,
  reclaimed or run twice before it. A call that states no timeout keeps the 300 second default. Proven on stand-in routes
  with a fake clock; not yet proven on a real vendor call.
- **A plan-lane reply whose prompt was cut is a typed failure, never ok.** A route that consumed less of the prompt than
  was sent returned success. The result now carries a prompt-consumption verdict and a cut prompt fails with its reason.
- **An agent run that did not complete its turn is a failed job, never done.** A delegated agent job was recorded as done
  when the vendor's agent stopped without completing its turn. Each executor now reports the turn's status, the job
  validator requires a completed turn, and the agent modes for two routes are declared settings.
- **The Z.ai HTTPS handler works on Python 3.12 and later.**
- **Restarted wheel-installed services are confirmed, and the surface manifest is rebuilt after every attested apply.**
- **The complexity ratchet ignores last-digit platform rounding.** The maintainability index is derived with logarithms and
  two platforms can disagree in its last digits for identical source; a difference below 1e-9 is no longer a regression.

### Known limits
- An unfinished call still refuses other paid calls until it is settled. The next release counts it as an upper-bound
  estimate so that it never refuses unrelated calls.
- `submit(wait=False, deadline_s=...)` still ignores `deadline_s`, and a queue drain uses its lease as the lane deadline.

## [0.16.92] — 2026-12-24

### Fixed
- **No package worker pool can hold the process open at exit.** Fourteen places created a standard thread pool whose workers
  the interpreter joins at shutdown, so one slow vendor call could keep a finished program alive for up to a minute. Every
  package pool now comes from one factory. Its workers are not joined at interpreter exit; the package exit coordinator stops
  them in the ledger-workers phase inside the shared exit grace (`runtime.package_exit_grace_s`). Waiters of a stopped pool
  receive a typed error, a call that finishes after the cut-off is counted, and a pool inherited across a fork refuses new
  work. `spendguard doctor` shows the pool count. A guard fails when package code constructs a thread pool any other way.
- **Distribute and its check give one verdict, and services are judged after their restart.** `spendguard distribute`
  reported a long-running service as a straggler because it was judged before the restart it had just requested had taken
  effect; the restart is now confirmed within the declared setting `fleet.restart_confirm_timeout_s` and only a process that
  is still on the old version is restarted at all. A successful apply rewrites the surface manifest, so `distribute --check`
  no longer reports a stale cache as unreviewed. An unsupervised process that started on the old version cannot be restarted
  by spendguard: it is listed as pending with its process id and what moves it, and does not fail the run. Registrations
  whose interpreter no longer exists are pruned on a successful apply and counted in the summary. Every class of row that
  does not fail the run names the step that moves it to the new version.
- **A home-reclaim test no longer depends on inode reuse.** On a filesystem without a file creation time the replace case
  expected the refusal reason that only occurs when the filesystem hands a freed inode to the replacement folder. The case
  now builds the replacement before removing the original, so one outcome is possible on every platform, and both cases also
  run with the no-creation-time path forced.

## [0.16.91] — 2026-12-24

### Fixed
- **A successful delegated job is done whatever the length of its answer.** A job whose execution succeeded was recorded as
  `failed` with the reason `delegate_execution_result_too_long` when its answer had more lines than the declared setting
  `delegate.result_max_lines` (default 9), so the caller saw a failure and collect did not return the answer. The line budget
  is now only what the agent is asked for in its prompt. The job ends `done` and every reader (status, result, collect, the
  MCP tools and the programmatic interface) returns the complete answer.
- **The rollout verdict tells the truth.** `spendguard distribute`, `distribute --check` and `deploy` ended with a failure
  code on every release although every environment that should run the new version did and enforced the gate. One function
  now decides every row for all three commands. Rows skipped on purpose because of their declared class, rows whose
  interpreter or process is proven gone, and temporary-root interpreters are each counted on their own and do not fail the
  run. A row that cannot be determined stays unreviewed and fails the run; a row that should be on the target version or
  enforce the gate and does not is a straggler and fails the run. The exit code is non-zero exactly when `stragglers` or
  `unreviewed` is non-zero.
- **The remaining private exit hooks stop through the one coordinator.** The Kimi warm daemon, the Grok leader pool and the
  consumer-registration wait registered their own exit hooks, so their order depended on import order and they did not share
  the exit grace. They now register with the package exit coordinator. Work submitted after the exit stop is refused with a
  recorded reason; it is never restarted and never run without an owner. State is reset in a forked child.
- **Tests and the local gate.** A reliability test compared an unresolved temporary path with the resolved path the product
  returns. The pre-push gate's shadow step raised an error after its verdict when a leg exited before its first progress
  write; it now prints one named line and records the observation. The Codex worker pool test's waits now outlast the turns
  they wait for.

## [0.16.90] — 2026-12-24

### Fixed
- **Package threads are stopped at interpreter exit.** A background thread that the package started and never stopped could
  wake while the interpreter was finalizing and crash the process. One module, `platform/package_process_lifecycle_hooks`,
  now owns what the package does at process fork and at exit. One exit hook runs the registered stops in a fixed order
  whatever the import order: producers, workers that need the ledger, the ledger writer close, then waiters. Threads that
  only wait are woken and joined (the Codex broker wakes its accept thread by connecting to its own socket). Threads that may
  be inside real work are signalled and share one grace for the whole exit, the new declared setting
  `runtime.package_exit_grace_s` (default 10 seconds), then are left; no unbounded wait is added. A start after the exit stop
  is refused without raising, and state is reset in a forked child.
- **Exit behaviour that improves with it.** Queued emit events drain within the grace instead of being abandoned; a running
  snapshot verification is no longer terminated; dead-letter replay runs before the ledger writer closes; a settlement
  callback cut off at the grace is recorded as abandoned and counted, not recorded as finished.

### Not changed
- Executor pool threads are left as before: the interpreter joins them without a limit before exit hooks run, so a blocked
  callback in a pool can still delay exit. Delegate job workers, the DNS worker, Codex lease threads, broker handler threads
  and vendor attempt threads are deliberately not stopped, because stopping them could cut off paid work in flight.

## [0.16.89] — 2026-12-24

### Fixed
- **A delegated job's status comes from evidence that its executor is alive.** A running job was reported as failed with the
  reason `server-restart-unknown` once its row was older than the global agentic time limit plus a margin (31 minutes with the
  defaults), even while its worker was alive and even when the job had a longer time limit of its own, so
  `delegate --collect --wait` returned early and the answer was never collected. One function now decides the status for every
  reader: a terminal record is reported as recorded; an executor proven alive (same process id and birth time) is `running`
  however old the row is; an executor proven gone with no terminal record is `failed` with the restart reason; when liveness
  cannot be determined the status is `indeterminate` with its own reason, never `failed`. Waiting continues through `running`
  and `indeterminate` and says what it is waiting on.

## [0.16.88] — 2026-12-24

### Fixed
- **A rollout keeps the gate in environments it skips, and reports what a probe found.** `spendguard distribute` removed the
  start-up hooks from every environment it skipped (temporary, scratch and any git worktree, including another project's) and
  reported those rows as on version and healthy without probing them. Skipped environments now keep their hook files; an
  environment inside another repository's worktree is a normal consumer and is upgraded; every row reports what a probe of that
  environment found, and one that cannot be probed is `UNREVIEWED` and counts toward the exit code. Environments that were already
  unarmed are listed in `already_unarmed_skipped`. A failed install restores the hook files it changed, each in one step.
- **The ledger read-expiry thread is stopped and joined before the interpreter exits.** The sweeper waited on a condition with a
  timeout and nothing stopped it at exit, so on a busy machine it could wake while the interpreter was finalizing and end the
  process with a segmentation fault. An exit hook now signals it and joins it after the ledger writer has drained.
- **Test time limits follow the machine's measured speed.** The runner's speed allowance was capped at four times the yardstick and
  several tests used fixed seconds for nested runs, probes and deadlines, so they failed on a busy machine. The cap is removed and
  those limits come from the one calibration or wait on the event they check.
- **Three publication scans take the publication lock.** Scans of quarantine audit files in the user-site distribution path ran
  outside the lock that guards publication, and now run under it.

## [0.16.87] — 2026-12-23

### Fixed
- **A plan-lane fallback leaves the calling thread as it found it.** A plan-lane call that fell back to the metered API could leave
  the calling thread inside an admission, so the next call from that thread was refused as a nested admission or reused a ledger id.
  The fallback is now admitted as its own metered attempt, and the thread's admission state and call id are restored on every exit.
- **An unsent request gives back its rate reservation.** A metered admission reserves its estimated tokens in the shared rate
  window. The reservation is returned only when the request never entered the provider call, and kept otherwise; the direct path and
  the fallback share this one rule. Two requests that share one admission can no longer both pass on a single reservation. If the
  return itself fails, the reservation stays until the window expires, its row id is logged and the caller sees the original error.
- **A detached delegate job keeps its answer.** A detached job could end "done" with no answer text: success was recorded before the
  answer was validated and stored, a failed finish discarded the payload, and a reader or maintenance pass could settle a job whose
  worker was still alive. The handoff from spawn to adoption is now covered by a persisted flag and a lock the worker inherits,
  recovery and live execution use one result validator, and a done row with a missing payload returns the complete journal answer.
- **A local price entry never hides a catalogue price field it does not set.** A local or synced entry stored as dated price cards
  replaced the catalogue's price whole, so a field the entry did not set (cache read, batch rates) was lost and the call was priced at
  another rate or raised. Cards are now layered field by field with the catalogue card in force on the same dates, and each inherited
  field records the catalogue source it came from.
- **Kimi Code agentic delegation uses a command the CLI accepts.** The agentic command passed `--auto` together with `--prompt`,
  which Kimi CLI 2.0.1 refuses, so every agentic task delegated to the Kimi plan failed. The command is now built in prompt mode
  without `--auto`, and the test reads the contract from the CLI's help text instead of pinning a flag tuple.

### Added
- **Three structure counts that may only go down.** The architectural fitness gate now records legacy-name imports, wrong-way layer
  imports and package source files. A counted total above its record fails and names the identities.

### Changed
- **INTENT.md states the agreed money rules.** Real and estimated dollars are separate columns that are never added, and a plan lane
  has an estimated price per input and output token.

## [0.16.86] — 2026-12-23

### Changed
- **The residency hook states size and cost only, and makes no model call.** For a large tool result in a long session it prints
  one line: how large the result is, about how many tokens, and what keeping it costs if the session runs the configured number of
  further turns. The cost is shown only when the session's model has a cache-read price in the catalogue; another model's price is
  never used. The hook no longer asks a model whether the result could have been delegated, keeps no verdict cache and gives no
  advice about subagents or plans. Thresholds, the kill switch and fail-open behaviour are unchanged, and Claude Code and Codex get
  the same line. Sizes are still measured from the hook's own input, which can differ from what the model received, for example
  after an Edit or when another hook replaced the result with a preview.

### Removed
- Settings `residency_gate.judge_output_tokens`, `residency_gate.judge_rationale_max_chars` and `residency_gate.verdict_cache_max`,
  with their environment variables. A config file that still has them causes no error; `spendguard config` lists them as
  undeclared. The file `residency_gate/verdicts.json` in spendguard's home is no longer read or written.

## [0.16.85] — 2026-12-22

### Added
- **A venv can declare the spendguard version it stays on.** `spendguard venv-pin-set`, `venv-pin-show` and `venv-pin-clear`
  manage the pin on the CLI, the API and MCP. Distribute, deploy, fleet refresh and remote startup never change a pinned venv.
  Reports compare it with its own pin; a different installed version or a malformed pin is a named failure.
- `spendguard install-hook --prefer-installed` keeps the package a venv already has and names its version.
- `spendguard fleet deregister` removes a venv from the consumer registry and lists the deleted rows.

### Fixed
- **A plan lane is held back only when its provider says it is nearly used up.** A usable provider quota reading now decides, and the
  declared prompt count is the fallback. GLM was held back with 92% of its quota left. Every reader of stored quota readings uses one
  rule for age (`lanes.headroom_max_usable_age_hours`, default 3), resets and malformed values, and judges several quota windows by the
  lowest usable one.
- Daily sync batch attribution reads only changed transcripts; project attribution is unchanged.
- A file whose modification time, device or inode number does not fit a SQLite integer no longer stops the daily sync. It is read and
  counted but not cached, and home reclaim refuses to remove a file whose times do not fit.
- The daily sync reads only transcripts that changed since the last run, one record at a time. It used to read the whole Claude Code
  history on every run. Session totals are the same. Transcripts that grow or disappear during the run no longer matter to it, and an
  unreadable transcript is reported by name while the rest is counted.
- **Distribute installs exactly the build it targets.** Wheels are stored per commit and the chosen file is installed, so another
  wheel of the same version can no longer be picked. A stored wheel with no recorded commit is rebuilt, not reused.
- **A rollback uses the release's own commit throughout.** `--version` resolves the release tag, builds from that commit when
  needed and checks services against it. A version with no release commit is refused by name.
- Distribute says when the version it installs differs from the version that is running, and the final line names the version.
- The pre-push gate checks installed requirements before it reuses its test environment.
- Remote startup installs with the interpreter it checked, not with whichever `pip` comes first on `PATH`.
- Codex pool shutdown joins recovery threads and names any thread that does not stop.
- **A running sync says what it is doing.** Every sync phase is recorded as it starts and ends, and fleet health names the
  running phase and how long it has run.
- **Damaged transcripts no longer hide records.** Malformed lines are skipped and named in one report per file, with a count
  and the first and last line. A record whose only fault is invalid UTF-8 is recovered.

## [0.16.84] — 2026-12-22

### Fixed
- **The daily sync no longer hangs on large transcripts.** The shared JSON Lines splitter copied the rest of the text for
  every line, so its cost grew with the square of the file size (since #613, 0.16.80). One sync ran for over five hours at
  full CPU without finishing. The splitter now makes one pass, and transcripts are streamed instead of read whole. Every line
  is still read and record boundaries are unchanged. A 600 MB test file takes 1.2 seconds and 71 MB of memory. (#636)

## [0.16.83] — 2026-12-21

### Added
- **Results and typed lane refusals report the deadline that was applied.**
  - `applied_deadline_s`, `deadline_basis` and `deadline_attempts` are on call results, `LaneRetryableRefusal` and
    `LaneUnavailableRefusal`. An unknown provider default is `None` with basis `provider_default_unknown`, never a guess.
  - A metered fallback gets only the time left on the caller's deadline. The fields are not on the ledger row yet. (#633)

### Fixed
- **Subscription lanes are paced host-wide after a 429.** All processes on the host share the lane's wait window. Retries back
  off inside the caller's deadline, and a call gives up its lane slot while it waits. (#632)
- **One deadline bounds the whole Z.ai call,** including name lookup, connect, TLS handshake and a slowly trickling body.
  Before this, each socket read had its own timeout, so a trickling reply could run far past the caller's deadline. A name
  lookup cannot be interrupted, but it can no longer hold the caller or send a request after expiry.
- **Overlapping user-site updates no longer refuse each other.** `spendguard distribute` could fail with
  `quarantine staging audit ownership gap` when it saw another update's staging folder before its audit was written. A
  staging folder that really has no audit is still refused.
- **Two CI failures that passed on re-run:** the delegate wait test hands off by event, and a coverage file with no data is
  reported by name and counted instead of failing the shard. A corrupt file that has data still fails.

## [0.16.82] — 2026-12-21

### Fixed
- **A bulk-gate judge that could not run is its own refusal, not a failed verdict.**
  - An eval is `passed`, `failed` (the judge's verdict missed the bar) or `could-not-run` (no verdict: the judge was
    refused, or its call errored).
  - `could-not-run` still refuses the gate. It names the cause and the fix (ready judges whose catalog facts exist, or
    `retry_after` for a transient judge error), stores no score, and does not block a fresh eval.
  - Every eval run is appended to an eval history with its intent, signature, judge, bar, status, score, cause and sample
    coverage (sampled / judged / excluded). It is readable as `ledger-read gate-eval-history` on the CLI, API and MCP. (#627)
- **The synced catalog overlay no longer hides sourced shipped facts.**
  - Overlay records are layered field by field, so a null or absent field never erases a known shipped fact. On one host this
    had hidden kimi-k3's 1,048,576-token context window, which refused it as a judge, along with context windows on 19
    models and prices on 4 glm models.
  - Sync omits unknown fields instead of writing them as null.
  - A read-only catalog audit names and counts overlay omissions and disagreements. (#628)
- **Chaos, reliability and host-slot tests own their deadlines,** so host load cannot fail them. (#626)

## [0.16.81] — 2026-12-21

### Fixed
- **A failed lane call reports what actually failed.**
  - After admission, a failed lane call raises the typed `LaneRetryableRefusal` or `LaneUnavailableRefusal` (both still
    `SpendGateRefused` subclasses) carrying `.reason=miss:<class>`, `.retry_after`, `.lane_error`, `.fix` and `.causes`.
    It no longer claims that a metered recovery was attempted when none was.
  - A `URLError` wrapping a connect timeout is classified as transient.
  - Each failed attempt writes one classified ledger row; the duplicate empty `transport_error` row is gone.
  - The per-attempt failure fields (`disposition_reason`, `provider_error`, `retry_after`, `http_status`, `attempts`) are
    readable through the ledger read API, and the event lookup finds these rows.
- **Lane deadlines are sized from the prompt.** Without an explicit `timeout_s`, the lane path sizes the deadline with
  `time_budget(..., in_chars=...)`, floored at the lane minimum and capped at the provider cap (Z.ai 300 s). Before this,
  every lane call got a flat 150 s. An explicit `timeout_s` still wins. (#622)

## [0.16.80] — 2026-12-21

### Fixed
- **OpenAI batch submission: priced correctly, read safely, and `force` honoured.**
  - `/v1/responses` rows are priced as generation (input includes `instructions`), not as embeddings.
  - The upload gate and `estimate_submission_jsonl_cost` share one row estimator, and an unknown endpoint is refused by name.
  - Every JSONL reader splits on `\n` only, through one helper, so U+2028/U+2029 inside a string no longer breaks a record.
  - `guarded_submit(force=True)` reaches the bulk gate, and the override is recorded.
  - The eval-judge strict-schema refusal names `approved_eval_billed_usd` as the way through. (#613)
- **The ledger records the reasoning effort that actually ran, with its basis, and reasoning tokens.**
  - Effort sent and effort applied are separate. Applied is the sent value, else the model's catalogue default with its
    basis named, else empty with a named reason.
  - Reasoning tokens are recorded on calls and on spend events.
  - gpt-6-luna reasons by default (corrected from observed evidence).
  - The backfill of past reasoning tokens is estimate-only, because old rows have no exact call id. (#615)
- **Test and codex-pool reliability.**
  - Packaging tests build from a copy of the tracked source only.
  - The codex pool stops and joins its recovery threads at shutdown, so a process no longer aborts at exit.
  - The worker startup bound comes from the lifecycle deadline object. (#616)
- **Spend gates fail closed when they cannot estimate.**
  - Batch and real-time pre-call estimation errors refuse with a recorded cause, and `force` is the recorded override.
    Recording spend after a call stays fail-open.
  - `batches.create` (sync and async) is admitted against the upload booking for its file id.
  - An unknown file id is estimated from the file's own content, or refused.
  - Re-submitting a file never books twice.
  - A non-string intent stays unattributed, while price and budget are still checked.
  - Unpriced calls follow the 2026-12-14 rule on every surface, including token-priced realtime calls. An uncapped call is
    admitted with a warning that its cost is not captured, and no $0 row is written. A call covered by its intent cap, a
    family or scoped cap, or a global daily or monthly budget is refused. This replaces the hard-fail from #65. (#617)
- **A retired or unserved model completes on its successor, and the caller is told.**
  - Applies to metered and lane calls, delegate, bandit delegate and batch submit: `gpt-5-nano` → `gpt-6-luna`.
  - The result and the ledger row carry the requested model, the model used, the reason, the basis and the price change.
  - The successor is priced against the caller's cap.
  - The catalogue successor takes precedence over a cached substitute, and a substitute is chosen only from ids the
    target lane serves.
  - The codex pool's JSON-string `model_not_found` is now read, so the lane is marked unserved.
  - At collect, a failed batch row returns a successor notice and a ready resubmit payload.
  - Queue maintenance errors name their step. An interrupt from the tick's own deadline is recorded as deferred.
    (#618)
- **Lane failures keep their whole error and name their real cause.**
  - Every failed lane attempt keeps its full error, readable through the ledger read API.
  - Failures are classified as rate limited (with retry-after), deadline expired, auth (after a positive check), model
    not served, payload too large, transient or unknown.
  - The fix hint comes from the class. Rate-limited and transient failures get a bounded backoff within the caller's
    deadline.
  - `spendguard lanes` readiness reflects recent real failures, and eval admission re-probes stale readiness.
  - Strict-schema routing decisions are no longer recorded or shown as refusals, and balance reads no longer return
    empty.
  - Gemini input limits come from catalogue facts, and lane ids are checked against what the lane serves.
  - An absent Gemini listing dispatches as unverified and schedules a refresh; a fresh listing clears stale marks.
  - A caller pin to a protected (`advisor.shed_lanes`) lane is refused at admission. (#619)
- **Pre-push judges a test script exactly as CI does.**
  - One shared check fails a script that exits non-zero or prints a failure marker. Before this, the local runner looked
    only at exit codes and let scripts through that printed `[FAIL]` and exited 0.
  - A guard keeps the local and CI checks from drifting apart. (#620)

### Not in this release
- Attribution of product-runtime spend to its project: planned, not started.
- Automatic resubmission of failed async batch rows: a follow-up. Collect returns the successor notice and a ready resubmit
  payload today.

## [0.16.79] — 2026-12-20

### Added
- **Image input tokens carry a stated basis and source.** `content_tokens.image_input_tokens_with_basis(*, provider, model,
  detail, width, height) -> tuple[int, str, str] | None` returns the token count, the rule's basis and its source, or `None`
  when no rule covers the model. No silent default rule applies. The catalogue covers the TypeSafe `jev-1.16.0` entry.
  - Batches estimate images per request, using each request's own model for price, context window and image rule.
  - An image call the gate cannot estimate is recorded as `unestimated` with its reason, never as a fabricated estimate.
  - Images go through the same precheck as text, and the streaming precheck respects `GATE_DISABLE`. (#607)

### Fixed
- **Lane fan: the execution clock starts at admission, and admission happens at most once.**
  - Each task has one immutable deadline set at admission, and the deadline is re-checked just before the provider write.
  - An admitted task is never re-sent, whether by fallback, batch resubmission, lease reclaim, retry, hedge or reconnect.
    Re-sending stays allowed when the provider definitely did not run the request: a 4xx rejection (the generation-knob
    self-heal) and batch rows the provider never processed.
  - Anthropic vision calls get a read timeout of at least 60 s, built with the SDK's own HTTP package. A paid probe on
    2026-12-20 completed 18 of 18 calls, small and large images.
  - When every codex worker is recovering, admission refuses with `codex_pool_unavailable` within the task deadline
    instead of waiting without limit. (#610)
- **Lane refusals name their real cause, and a sweep that measured nothing is never reported healthy.**
  - Health, lanes, doctor and reliability exits come from one outcome function over typed causes.
  - `spendguard lanes` status views exit 0.
  - Every attempt's error is kept, not only the last one.
  - A never-checked eval judge is a warning in `doctor`, not a failure. (#604)
- **launchd health is truthful.**
  - A lock-mechanism failure exits nonzero and shows RED.
  - A snapshot verifier error is published at once and stays until a later run succeeds.
  - Snapshot retention defers instead of failing `queue-manage`. (#605)
- **An unpinned or unready eval judge is refused by name**, with pinning candidates, and `doctor` reports it. (#606)
- The nested test runner inherits its parent's host slot before its watchdog starts, which removes a load flake. (#608)

### Changed
- CI records the dependency map from inside the 33 test shards, and the slowest test script was split. A full PR CI run
  takes about 8–9 minutes. (#603)
- The local pre-push check runs only the selected tests, in one mode. CI's sharded run is the full gate. (#609)
- **Task times are estimates with a configured grace.**
  - A task is cut off at its estimate × (1 + grace). `deadline grace` is a declared setting from 0.2 to 0.5, default 0.3.
  - Each result records the estimate, the elapsed time, and whether it finished within the estimate, within the grace or past the grace.
  - An expired deadline is never retried. Before this release it could re-run up to 10 times. (#611)


### Fixed

- With `SPENDGUARD_NO_LEDGER=1`, calls covered by a per-intent, family, or scoped cap are refused because the cap cannot see spend while ledger rows are off. Unset the opt-out or remove the cap. Calls without such a cap are unchanged.

- A labelled batch keeps its batch id when its cost-and-intent record cannot be written after the provider accepts it. The failure is reported as a capture gap, and that batch is not counted toward its cap.
- A capped call on an image, speech, transcription or tool-fee model with no unit price is refused, and an unknown unit price is never recorded as $0 in the call ledger.

- A per-intent cap no longer refuses calls on an install that has never written a call record. Recording an estimate, running a batch-1 test, registering a batch or getting an HTTP 400 left other bookkeeping rows behind, and every capped call was then refused. If the `calls` table is missing and the ledger has no record of creating it, prior spend for the intent now reads as zero. If the ledger records that the table was created and it is missing, or the ledger is damaged or unreadable, the call is still refused with the real reason. Two limits: spend made before this version with recording off was never recorded and is not counted toward a cap; and a ledger that lost both the `calls` table and its creation record also reads as zero. This replaces the rule from #515 that refused a ledger holding spend but no call records.

- Record cost and intent for metered calls carrying an intent for cap enforcement even when the call corpus opt-in is off.

- A ledger error that is not a timeout is no longer reported as "Ledger read exceeded wall-clock budget N
  seconds" or as a rate deadline. Every affected caller still refuses.
  - Budget reads (`budget_projection_reader`), `SpendLedger` reads (`get`, `history`, `spent_dec`,
    `verify_audit_chain`), `spent_dec`'s reopen on entry (an internal path) and acquiring the reconcile
    maintenance writer converted any ledger error into a deadline. Each now converts only a timeout; a schema
    or open error keeps its own class and text.
  - The bounded read handle reported any SQLite error that arrived after the read budget as a timeout, and a
    corrupt or not-a-database file at open as a query deadline. A schema error now stays a
    `LedgerReadSchemaError` whenever it arrives, and a corrupt file raises the new
    `LedgerReadCorruptDatabaseError` (a `LedgerReadOpenError`) with SQLite's own text. Plan-quota measurement
    treats a corrupt ledger as before: cached maxima, or it refuses.
  - The shared rate window (`xp_rate_window.reserve`) raised `RateDeadline` for a store failure and retried it
    until the deadline. It now raises the new `RateWindowStoreFailure` at once, with the real error's class
    and text, and retries only a busy, locked or interrupted store. A bulk-fan row that hits such a failure is
    recorded as a dispatch failure and retried, not parked as saturated. The row's `error` now carries the
    governor error's class and full text (`dispatch: <class>: <text>`); it was cut to 60 characters, which
    dropped the SQLite class and message.
  - A refusal because the governor itself failed reaches the caller named as that. `vendor_call.call` returns
    the new result kind `governor_unavailable` (it returned `deadline_exceeded`), and `adapters.call`'s error
    reads `dispatch governor_unavailable (...)`. A genuine saturation or timeout keeps `deadline_exceeded`.
    The new kind is a failure kind and is not in `RETRYABLE`: the rate window already retries a busy, locked
    or interrupted store itself, so a retry would only repeat the refusal.
  - `dispatch.admit` with `shed=True` names a rate-store failure during its metered retry the same way; it
    returned that refusal worded as a deadline.
  - `SpendLedger.spent_dec`'s cleanup wrapped a failed reconnect as a query deadline; it now keeps its own
    class and text (an internal path).
  - If you call `dispatch.acquire` directly: a rate-store failure now raises `RateWindowStoreFailure`. It
    used to arrive as `DispatchTimeout`, which is one of `gate.deliberate_stop_types()`; the new class is not.

- Enforce rolling intent-family caps across all matching metered calls.

- Compare the lane drainer interpreter by venv and file identity, accepting equivalent interpreter names.
- Require fresh gate evidence for queued lane work, isolate blocked rows, and report overload skips.
- Report installed spendguard launchd job health and freshness in doctor and receipts.
- Restore legacy CLI dispatch and offline key inspection.
- Prevent ambiguous lane misses from marking models unserved; record structured rejections and reprobe during reliability remediation.

- Make the ledger deadline snapshot mutation proof establish its WAL pin before forcing expiry.
- Prevent background threads from entering admission and setup prompts.

- Make timing-sensitive test fixtures synchronize readiness and measure renderer CPU work independently of host scheduling, including queue-scale reliability and the Codex daemon worker pool.
- Isolate distribution and wrapper fixtures from armed interpreter hooks; the manifest test failure was collateral damage from the distribution fixture.
- Protect legacy egg-link development installs during distribution.
- Dump timed-out test stacks without generating macOS crash reports.

- Preserve documentation readiness failures when an offline judgement is also unreviewed.
- Replace brittle source-text wiring checks with behavioral test coverage.
- Enforce intent admission for ordinary realtime calls when call context is available.
- Preserve and report the effective Codex sandbox policy for warm delegated turns.
- Preserve foundation layer checks with import-linter 2.17 by listing each application package only once.
- Preserve sibling development checkout environments during distribution and report specific host and interpreter proof gaps.
- Restore ledger benchmark baseline lookup in source checkouts and installed wheels.
- Detect test-attributable fleet registry writes outside isolated state homes.

- Converge audited interpreters by structural identity, build wheels from the promoted commit, and preserve complete attestation reporting across transient failures.
- Restore `python -m` execution for legacy module aliases and use the current CLI module in lane drainer launchd declarations.
- Add a usage-shaped measurement bank for retained request contracts, with priced estimates and guarded replay.
- Fix the nightly perf workflow's `actions/setup-python` pin: a two-character typo in the SHA (since #266) made the action unresolvable and failed every nightly run. Correct the trufflehog and pypi-publish pin comments to the tags their SHAs actually are.

- `python -m spendguard` read-only commands (`fleet`, `doctor`, `distribute --check/--dry-run`) no longer install the gate or register the interpreter: runpy launches are now recognised as CLI launches, and those commands wire domain accessor resolvers without gate installation.

- Preserve set-ID permissions on publish: the destination mode is restored after the write (a non-root write or group change clears set-ID bits).

- Harden shared publication against descriptor swaps and preserve destination group ownership.


- Preserve destination permissions and ownership when publishing distribution hooks and state.

- Prevent symlink-following writes in private quarantine journals and restore audits.

- Verify quarantine root ownership before retention and repair distribution probe compatibility.

- Preserve foreign distribution artifacts, restore snapshots exactly, and bound locked user-site probes.
- Isolate wheel builds and validate ownership before replacing local suite timing evidence.

- Restore user-site snapshots through exclusive, audited temporary directories and preserve unrelated staging paths.

- Preserve restore conflicts during backup retention and report abandoned user-site staging directories.

- Audit incomplete user-site snapshots before copying, prune them under the site lock, and report legacy quarantine gaps.

- Retry audited user-site backup retention on every apply and account for the scheduled queue maintenance interval in readiness.

- Fail closed on unreviewed fleet inventory, preserve venv remediation paths, and bound audited user-site backup retention.

- Finalize verified user-site convergence, bound suite and installation waits, and harden fleet and ledger diagnostics.

- Resume interrupted user-site restores, quarantine conflicting artifacts, and serialize user-site writers across homes.

- Restore architecture gates by removing the readiness root import and decomposing readiness and doctor checks; refresh capability reference.

- Scope ledger descriptor accounting to its database, repair transient lifecycle accounting, and include checkout provenance in selfcheck.

- Keep doctor and fleet inventory reads non-mutating, report stale registrations, and verify retirement volume identity.

- Bracket MCP ledger descriptor samples with fresh daemon connection counts and measure SQLite WAL descriptor ownership.

- Restore user-site snapshots after failed convergence; keep fleet status reads free of retirement writes and retain interpreters whose volume availability is unproven.

- Keep doctor and distribution dry runs from registering their own interpreter in the fleet registry.

- Sample MCP ledger descriptors against bracketed connection counts and descriptor headroom without adding locks to connection lifecycle paths.

- Retire provably absent fleet processes and interpreters with a durable audit, isolate manifest probes, and include deploy consumer discovery in distribution coverage.
- Guard manifest probes against startup-hook inventory pollution and assert the expected retirement count in summary coverage.
- Plan and quarantine RECORD-owned user-site artifacts before convergence; route externally managed base interpreters through the user hook without pip.

- Adopt the original spendguard venv hook and always install its shadow-proof startup arm; correct fleet consumer diagnostics and retry timed-out consumer pip installs.
- Correct distribution proof for MCP descriptor headroom, daemon handoffs, client-owned stdio transports, and wheel-backed API consumers.
- Compare API wheel RECORD contents and leave missing MCP ledger descriptor reports unreviewed.

## [0.16.78] — 2026-12-19

### Fixed
- **A ledger write the caller is told was refused never commits.** Before this fix, a write could time out after its
  callback had started. The caller was told it was refused while the row committed, so a caller that retried recorded
  the spend twice. Each write now has a state:
  - A deadline that passes while the write is still queued cancels it before it runs.
  - Once it is running, the caller waits a configured in-flight outcome interval and reports the true result.
  - If the outcome is still unknown after that interval, the caller gets the new `LedgerWriteOutcomeUnknown`, which
    deadline-retry paths do not retry. (#599)
- **Opening a brand-new ledger on a slow disk is no longer refused while healthy.** Writer start-up and first-time
  schema creation run under their own configured start-up budget, and past it raise `LedgerStartupDeadline`. They are
  no longer charged to the caller's 10 s per-write budget, which disk fsync stalls could use up even though the schema
  work takes 20–35 ms. Reproduced on Linux under throttled disk writes. The lock-holder note no longer names a stale
  holder. (#599)

## [0.16.77] — 2026-12-19

### Fixed
- **The receipt shows figures again.** On 0.16.76, a large ledger printed "Receipt not yet computed" because the
  background owner tried to precompute about 35,000 per-project cells and never finished a pass. The owner now
  precomputes only the global cells. The current project's cell is read at render from indexed daily rollups: spend,
  plus a new project-dimensioned daily estimate rollup on the same lease, backfill and change-counter pattern.
  `receipt --all` uses one grouped read per axis. At 35,000 projects: about 2.1 s to publish, CLI render p50 0.90 s,
  `--all` about 17 ms. The independent oracle found zero mismatches on every project and every axis. A temporary
  codex workspace is attributed to the project it came from. (#597)
- **The codex broker survives load.** Pool workers start without MCP. Attaching to a busy broker and starting the
  owner have separate budgets, so a busy broker reports "broker busy" instead of "startup deadline expired". Slot
  backoff and a DEGRADED state feed lane health. Lease bookkeeping rides the ledger dead-letter journal. (#592)
- **Bulk fan no longer exits 26 on a healthy plan.** The first arm is health-aware. $0 lanes hedge under
  `refuse_billed`. The ceiling derives from the plan. A timeout writes completed rows to the existing partial-results
  file, and abandoned rows are recorded as failed. Unknown quota never refuses by itself. The exit statuses, the
  `gate_not_satisfied` refusal shape and the checkpoint format are unchanged. A deadline-rounding stall in the
  coordinator is fixed. (#593, #595)
- **Ledger time comparisons use an integer UTC-ms column**, and restore and projections read stored columns
  only. (#493)
- A test run can no longer open the account's own ledger. (#523)
- `delegate --status` survives a torn phase sidecar, and finished warm codex jobs keep their result. (#524)
- A per-intent cap reads zero spend, rather than refusing, on an install that never created the `calls` table. (#526)
- Distribute proves service venv references before refusing. (#590)
- `release conflicts resolve --keep-live` resolves a restore conflict whose live copy is missing.
  **Output format change:** `release conflicts list` now prints one JSON document. (#591)
- Bounded offline reconcile reads. The codex_exec reaper skips processes whose command line cannot be read. (#594)
- Clean-up runs inside its cap (#589). A pipe-read flake is fixed (#576).

### CI
- **CI ran no tests between #526 and #596.** A duration-regenerator bug inflated per-file timings about 870×. The
  shard plan then exceeded GitHub's 256-job matrix limit, and the test matrix was silently never created. Durations
  are now taken per file. The shard planner refuses past the limit. A new `tests-passed` check fails whenever the
  tests did not run. Every change listed here passed the full suite locally in both pre-push modes, and then the full
  CI suite on `main`. (#596)
- pylint 4.2.0, with duplication re-baselined after a shared-resolver refactor. (#518)

## [0.16.76] — 2026-12-18

### Fixed
- **The receipt finishes on a large live ledger instead of deferring forever.** The render step runs under its own
  share of the maintenance tick, so later steps still get time. Computed cells are kept and the next tick computes
  only the missing ones. Kept cells are discarded when the UTC day changes, when any closed day changes (a new
  `closed_day_change_counter`, bumped by the single ledger writer in the same transaction as every closed-day rollup
  write and every closed-day correction), or when they are older than three maintenance intervals. The published
  `as_of` is the oldest kept cell's time. While it works the receipt reports how many cells are done. (#584)
- **Per-project receipt totals read past days from daily totals.** The daily spend and settlement rollups now carry
  the project, filled by the existing budgeted background backfill. A per-project total reads only today from the
  ledger; a past day not yet filled defers with that day named. On a 900k-event / 930k-call ledger: per-project total
  1.24 s → 49 ms (largest project 52 ms), whole receipt 113 s → 12 s, totals exactly equal to the ledger. (#585)

### Changed
- **Pull requests and pre-push run the tests a change can affect; `main` and the nightly run the full suite.**
  Selection fails safe to the full suite (a hub change selects everything; an unmapped changed test runs directly;
  nested runners never inherit a selection). CI shards target 180 s from refreshed durations. A release tag requires
  a green full `main` run on that commit. (#580)

## [0.16.75] — 2026-12-18

### Fixed
- **Receipt backfill runs in the background, and the receipt says why it is waiting.** Missing per-day rollups are
  filled by a budgeted step of the background maintenance tick, ahead of the receipt snapshot (one writer, resumes
  where it stopped). While closed days are incomplete the receipt defers quickly with a named reason instead of
  scanning the ledger; a ledger with no closed-day work counts as ready. (#577)
- **Provider-truth syncs survive transient network failures.** Provider GETs retry timeouts, resets, SSL unexpected
  EOF, HTTP 5xx and 429 (honouring Retry-After) a bounded number of times within one overall deadline. DNS, connect
  and every read are bounded by that deadline. The true-down check reuses the sync's own listing; a missing listing is
  a named Anthropic error. (#578)
- **Governed calls no longer fail under heavy host load because of content retention.** Retention goes through the
  bounded ledger-writer queue, is prepared before writer admission, uses the executing writer's connection, and
  records a named gap when none is available. It never holds an admission slot. (#574)
- **The process reaper never crashes on, or signals, a process it cannot identify.** A process that exited between
  listing and reading is skipped; one whose arguments cannot be read is recorded as unknown. (#579)
- **A busy rate store past its reservation deadline reports the deadline it actually crossed.** (#579)
- **`spendguard distribute` proves service references through symlinks, wrapper exec lines and plist environment,**
  and a refused row no longer skips arming the others. (#572)
- The rate-window cap check is exact under load, and the distribution interpreter probe timeout is configurable with
  a measured default and a named timeout result. (#573)
- Schema DDL and rollup memo publication go through the single ledger writer. (#570)

### Tests and CI
- Tests that failed only under heavy host load now fail or pass deterministically: the storm fault-isolation
  contract, the daemon singleton, the ledger-read teardown, the lane hedging tests, the flake-rate harness and the
  shadow observation log. The call-timestamp routing inventory analyses each source tree once (it had exceeded its
  CI time budget). (#575, #578, #579)
- The pre-push hooked leg runs the dev venv's distribute arms and refuses an unarmed one at preflight. (#568)

## [0.16.74] — 2026-12-17

### Fixed
- **The receipt renders real figures on a large ledger.** On the 5.3 GB live ledger the 0.16.73 background snapshot
  never completed: each maintenance tick spent its whole 20 s budget re-totalling the month and deferred, so
  `spendguard receipt` printed "Receipt not yet computed". The refresh now reads closed days from per-day rollups and
  only the open day from the ledger, with a day bound. The rollups are kept by the background owner: resumable
  backfill, a fingerprint audit, and dirty-day rebuild for corrections. On a 900k-event/930k-call synthetic ledger the
  refresh takes about 0.4 s, and a full backfill takes 46 ticks at about 0.15 s each. A closed day not yet backfilled is
  read as one bounded day, never by scanning the whole history. (#566)
- **`spendguard ledger-space` completes on a large ledger.** Free space (file bytes, free pages and their share) is
  published on the first tick. Per-table and per-index sizes are measured one object at a time across ticks, resuming
  where they stopped. An object too large for any tick is reported as a named gap. A deferred tick resumes on the next
  tick, not 24 hours later. (#564)
- **Batch spend on Claude Sonnet 5.5 is priced.** The catalog entries for `claude-sonnet-5-5`, `claude-opus-5-5` and
  `gpt-6.2-sol` lacked batch and cache rates. Batch results from them counted as unpriced, which kept reconciliation
  `complete=False` (two December Anthropic batches). Sourced rates are added, each citing its provider pricing page,
  read 2026-12-16. A catalog test now fails when an Anthropic or OpenAI chat model lacks batch rates, or when its batch
  rates are not below standard. An unpriced model is reported as a named gap and never adds $0 to a reconciled
  total. (#565)

### Removed
- A temporary test directory (`tests/tmpycjnbqk3/`) committed by mistake in 0.16.73. It was not in the wheel. (#563)

## [0.16.73] — 2026-12-17

### Fixed
- **Hourly sync can complete again (#557).** Anthropic legacy cache repair now tries the reconcile window's batches
  first, in creation order, and reports how many are left. Before, it took 20 per run from all 1,638 pending records,
  oldest first, so December's 15 batches ($194.74), the only ones blocking completion, were never tried. Anthropic
  keeps batch results for 29 days. An ended batch with no results URL is now recorded as `legacy_results_unavailable`,
  a named gap that is never retried, instead of failing every run.
- **The sync's roll-up push no longer reads all of `spend_events` (#560).** Closed days come from the existing per-day
  rollup. Only open days are read from `spend_events`, with a day bound, and the result is identical. The rollup
  fingerprint audit keeps a cursor and checks a bounded number of days per tick, so an interrupted tick resumes
  instead of starting again.
- **The receipt renders in milliseconds (#561).** Rendering reads only a small snapshot that background maintenance
  writes. It does no ledger scan, takes no queue writer lease, writes nothing and starts no subprocess: 0.18 ms on the
  test fixture, against 3–11 s before. The refresh runs within the tick's deadline. If it runs out of time it records
  `deferred` and keeps the previous snapshot, which the receipt shows with its as-of time. A new snapshot replaces the
  old one atomically. The numbers match the old live receipt cell by cell, with billed $ and est-value still separate.
  The Stop-hook compaction warning works without a snapshot, keeps its per-turn cost, and does not re-warn a
  conversation after upgrade.
- **Distribution install targets make sense (#558).**
  - Declared test venvs are never armed, and spendguard hooks found in them are removed.
  - Only the configured dev venv gets dev treatment, not every venv inside the checkout.
  - Temporary, scratchpad and linked-worktree interpreters are skipped before probing, never armed, and lose hooks
    distribution put there earlier. Gate self-registration is not refused by path.
  - A shared user site is one target. A launchd service's superseded venv is skipped when the service references it
    directly.
  - Every row names the rule that decided it.
- **The legacy batch-audit index is compact (#556).** It stores lookup keys and archive member names, not record
  bodies: 21.9 MB → 1.1 MB per 10,000 records. An existing body-carrying index is rebuilt beside the old one,
  verified record by record and swapped in atomically, in one pass that starts only when the tick has the time.
- **`comprehend` (#555).**
  - Lanes use their configured `advisor.lane_models` model.
  - Refusals are grouped by reason, and a run that serves nothing exits non-zero and says why.
  - The deadline scales with item size, up to a declared cap.
  - Failures are written to `--out`, and an empty `--question` is refused.
  - `--gate` / `--gate-sig` are bound to the question and template.
  - A too-big item names the prompt size, the estimated tokens and the fix.

### Added
- **Ledger space report (#559): `spendguard ledger-space` (also API and MCP).**
  - Background maintenance measures, at most once per interval and within its deadline: free pages, bytes per table
    with its indexes, rows, and an estimated compaction reclaim.
  - Reading the report never opens the ledger.
  - It says `not yet measured` until the first measurement, and `deferred` when a tick ran out of time.

## [0.16.72] — 2026-12-16

### Fixed
- **Background maintenance survives contention and reports failure (#551).** Maintenance writes use short
  transactions with bounded retries inside the tick budget; a step that still cannot get the lock records
  `lock_contention` and yields. Each step runs and records independently, so the call-content migration no longer
  blocks the `call_io` metadata backfill. `queue-manage` exits non-zero when any step errored.
- **Oversized archive rows (#551).** A queue archive row larger than the 1 MiB segment bound is written truncated and
  marked (original length, SHA-256, full-copy path); the full row is kept compressed, verified before the source is
  removed, and returned on request. The legacy split's cursor never regresses; interrupted index builds resume or
  restart and are reported in maintenance status.
- **Batch gate audit records are packed (#551).** Records go into verified, indexed compressed segments instead of one
  file each (1,540 files/s in a local 10k-file run); a legacy `batch-gate-audits-*.tar.gz` is indexed as a read-only
  store by input-file name.
- **Hourly sync no longer exceeds the ledger read budget (#552).** Reconciliation's month-window reads use the `day`
  index instead of walking all history; the read deadline interrupts a running query; each bulk read's name, elapsed
  time and rows are persisted in the ledger read metrics.
- **External interpreters converge without host package installs (#553).** Each external interpreter's distribution
  runtime carries spendguard's required dependencies from an interpreter-matched wheel cache, ahead of host packages.

## [0.16.71] — 2026-12-16

### Changed

- Background maintenance runs on schedule in the queue owner, to a time budget per tick (many short transactions, rate
  recorded): the call-content migration, rollup-journal drain, batch gate-file move and redundant state-generation
  cleanup. New C297 maintenance status shows each migration's progress, rate and last error. A full snapshot is pruned
  only after a newer one is verified (#545).
- Archive lookups read a small index and one bounded unit instead of unpacking history: queue archive segments (active
  archive rotates at 1 MiB; the legacy archive is split into verified segments), gate audits, delegate archives and
  true-down restore points (listable via C298). Readers never scan on a request path; rebuilds are background,
  resumable and time-budgeted (#547).

### Fixed

- Compressed columns stay searchable: SQL filters on uncompressed metadata stored at write time, bodies decode only in
  their accessors, and the global text decoder on every ledger connection is gone. Token calibration no longer drops
  rows; the compression backfill compresses only when smaller. Added indexes for call_io time and intent filters. A
  test-time guard catches any compressed-column read outside its accessor (#548).

## [0.16.70] — 2026-12-15

### Changed

- True-down keeps a compressed row-level restore point instead of a full 4.66 GB ledger copy; a full snapshot runs at
  most once per 24 h; restore is capability C296. State saves are atomic and keep the previous generation without copying
  bytes (#541).
- Call content is stored once per distinct body, compressed; the unused rollup change journal stops and drains in
  bounded batches (#539).
- The lane-queue archive and gate log rotate into compressed segments that are never overwritten; the cold
  capability-catalog cache is pruned inside its own home; batch gate files leave the home root in bounded batches (#542).

### Fixed

- The hourly sync repricing legacy Anthropic batch cache entries in bounded runs; an unavailable batch is a named gap
  instead of a blocked push (#540).
- Deploy refuses a checkout behind its upstream; the editable refresh installs and verifies the same user site; hook-free
  test venvs are never armed (#543).

## [0.16.69] — 2026-12-15

### Changed

- Delegate execution records are compacted into one verified archive each instead of being deleted for age; one
  accessor reads a record whether it is a folder or an archive (#537).

### Fixed

- Reclaim archives the unsaved work of a delegate worktree whose job lost its owner more than 24 hours ago, then removes
  it; a younger owner-lost item is reported as waiting instead of failing the run (#536).

## [0.16.68] — 2026-12-15

### Fixed

- The lane queue stays small. A gate-blocked task's prompt is kept for one day by default (a declared setting); after that its body is cleared and the row becomes `prompt_expired` — the refusal record is kept, the row can never be released, leased, batched or collected, and a waiting caller is told to resubmit. Finished rows past retention are deleted with their outcomes kept. The background queue owner then shrinks the file in place (`auto_vacuum=INCREMENTAL`, bounded steps), never on a request path and never by swapping the file.
- Only the worker holding a queue row's lease can change it: a late write from a worker whose lease expired changes nothing and is reported as a lost lease.
- Batch submission re-reads each queue row and sends the row's stored text; an empty or non-sendable row is refused with its reason.

## [0.16.67] — 2026-12-15

### Fixed

- `spendguard distribute` holds back only the runtimes that share an unproven runtime's install target. A runtime whose spendguard import fails now still reports its site-packages, so one broken environment no longer holds every other runtime; when the target truly cannot be determined, the held rows say so.
- `spendguard reclaim --apply` reports a candidate that its own owner deleted between listing and removal as "already removed by its owner": printed with its path, counted separately, credited no bytes, and no longer a failure (exit 0). Any other missing file is still a failure.
- The lane queue deletes a finished entry once its result has been handed to its submitter and its outcome recorded, so finished work no longer accumulates.
- The receipt never drops a section silently: each section shows its content or a visible "unavailable" line, and totals name what they exclude.

## [0.16.66] — 2026-12-15

### Fixed

- `spendguard reclaim --apply` frees aged home artifacts again. Each removal is captured by renaming the item to a per-run pending name, then verified after the rename (identity, age, unchanged since the eligibility check by the filesystem's own clock, owner and finished-job state, snapshot rank, mount, open files) before anything is deleted; anything that fails a check is restored without replacing what is there. An interrupted run is resumed from its journal, entries without a capture record are restored, and every item not removed is printed with its reason. The exit status is non-zero when an item could not be evaluated or a restore failed.
- Elapsed time and deadlines are measured on the monotonic clock across the package, so a wall-clock step can no longer end a deadline early, empty the realtime burst window, or distort a recorded latency. Values shared between processes stay on the wall clock.
- A ledger error that is not a deadline (a missing table, a schema error, an abandoned request, a corrupt file) is reported as itself instead of as "exceeded wall-clock budget" or a rate deadline.
- Scheduled jobs: `spendguard saas sync --if-due` exits 0 when the sync is simply not due yet, and the reconcile ownership step takes its full-ledger safety copy before the writer's time budget starts, so the hourly jobs no longer report false failures in `spendguard doctor`.
- A detached delegate worker recorded before journal ownership was tracked is matched to its running execution journal, so the orphan reaper no longer stops it; if the store cannot be read, nothing is stopped.

## [0.16.65] — 2026-12-14

### Fixed

- The batch pre-flight probe always carries its 16-token output cap, including for a prebuilt request that names no output cap; before, such a probe was an unbounded generation. The submitted batch is unchanged.
- A batch submit that declares no per-request output no longer inherits the declaration of an earlier submit on the same thread; before, its create-time check could use that unrelated figure. Applies to the OpenAI and Anthropic batch paths.

- The batch pre-flight probe keeps its tiny output cap through the gate in every mode. With `SPENDGUARD_AUTOTUNE=apply` the gate raised the probe's 16-token cap to 32,000 or more: the Anthropic SDK then refused the call ("Streaming is required for operations that may take longer than 10 minutes"), so every Anthropic batch was refused before submission, and the OpenAI probe was sent as a real generation. The Anthropic probe is also made on the streaming transport. The batch body is unchanged and callers change nothing.
- The pre-flight "did you mean" hint is offered only when the provider says the model is unknown, and never repeats the id that was requested.
- OpenAI batch admission uses the caller's declared per-request output (`avg_out_tokens`) at the create-time check, as the Anthropic batch path does with `expected_out_tokens`; both checks report the basis `declared`, and `submit_chat_tasks` returns its pre-submit estimate.
- The first capped submit on a ledger that has never recorded any spend is admitted instead of being refused with a false "wall-clock budget" timeout, on the OpenAI batch, Anthropic batch and realtime paths. A ledger that holds spend but no call records, or whose schema is damaged, is still refused and the refusal names the real cause. (#515)

## [0.16.64] — 2026-12-13

### Fixed

- Distribute per runtime: one runtime that cannot take a required dependency no longer stops distribution to every other runtime, and each refused runtime reports only its own missing requirements. A passing interpreter that shares an install target with a refused or unproved one is held back and names it; a registry entry whose interpreter no longer exists holds nothing. A failure in every runtime still touches nothing, and any refused or held runtime keeps the exit code non-zero. (#510)
- Distribute installs once per install target when one environment is registered under several interpreter names, instead of running concurrent installs into the same directory; consumers of a runtime that was not installed are not restarted. (#510)
- Distribute reports a running service as converged when it runs from the promoted checkout at the target version and commit. A consumer's runtime is identified by its install target (exact interpreter path, then the environment's directory, then the attested promoted checkout), so a host that runs its daemon from the promoted checkout can report success again and distribute restarts that daemon itself. Consumers of a refused or held target are still not restarted, and the reason names why.
- The release workflow's archive check runs with the source path and after setuptools is installed; the first 0.16.63 release run failed there before uploading anything. (#509)

## [0.16.63] — 2026-12-13

### Fixed

- Judge reconciliation completeness for the reconciled period. Older unpriceable batches appear as a named standing gap with unknown cost; all surfaces use the same batch-completeness verdict, and Anthropic batch coverage is checked and named. (#479, #481, #491)
- Refuse an omitted required ledger time bound with a named error; treat an empty upper bound as no upper filter, and normalize time bounds at ten more sites. (#484, #490, #489)
- Have doctor name unowned or undeterminable states, including missing scheduled jobs, residency refresh, receipt basis ownership and inconclusive tripwire results. (#471)
- Refuse an unprovidable runtime dependency before touching consumers, including under pip 26.3's error wording; leave one install record after editable self-heal; install scheduled fleet jobs even when unrelated consumer gaps remain. (#474, #498, #487)
- Name provider reconciliation beside the API figure in the receipt. (#499)
- Leave a bounded, readable log when a scheduled fleet job fails; doctor names the log and a check command beside the job's last exit. (#495)
- Order a date-only `calls.ts` ledger row as the start of its UTC day in every bounded read, and disclose such rows; backfill writes the provider's full creation instant where one exists; a new undeclared date-only timestamp is refused; the lane recent-window counts use an instant-shaped cutoff. (#485)
- Measure a call's total deadline, backoff cap, recorded latency and fan-out wait on the monotonic clock, so a host sleep or a stepped wall clock no longer exhausts a deadline or skews learned time budgets. (#497)
- Delegate: the orphan reaper no longer kills a detached worker whose journal is still running; lost-owner worktree recovery is serialized and records an empty capture instead of failing on a git index lock; a codex child's own completed turn supersedes an inferred lost verdict. (#496, #488, #492)
- Keep per-file complexity records out of the wheel. They were added and removed between releases and were never in a published release, so this changes nothing for installed users. (#501, #504, #503)

### Changed (internal architecture)

- Add dependency recording and shadow test selection, account for child launches, and add a test flake-rate harness with descriptor-budgeted launches. (#478, #480, #483, #486, #502)
- An incomplete dependency record names the launch and the child that lost the evidence; the failed-vendor serve test no longer depends on retry timing. (#507, #494)
- Record the decided effort and gate-error rules; store complexity records and domain context assignments per file and guard their integrity. (#482, #500, #501, #503)

## [0.16.46] — 2026-12-04

- Start Codex pool recovery threads under the pool lock before publishing them to readers.

- Fix a git-subprocess herd on the governed-call hot path that starved concurrent realtime calls. The first call in each
  process registered the consumer synchronously, and that resolved the served identity with three `git` probes. The
  identity cache did not single-flight, so N concurrent first callers each ran git: a 100-thread fan spawned 300 git
  processes. And `git status --porcelain` walked every untracked and ignored file (~35K in a large checkout: 47 s for
  100 concurrent probes, against 0.33 s with `-uno`). Realtime storm callbacks then missed their deadlines and were
  rerouted to batch (`test_storm_submit` served=0 in the main checkout's full suite and the deploy gate).

- Keep reviewed dynamic-import identities stable across unrelated line moves while reporting current locations.

- Run consumer registration in the background, single-flight served identity probes, and skip untracked files
  when checking tracked changes; wait at exit within a bounded budget and report abandoned registrations.

- Measure connection-storm test duration and adapter connection-retry deadlines with a monotonic clock, so wall-clock
  changes do not falsify elapsed-time checks.

## [0.16.45] — 2026-12-04

- Declare Python 3.11 as the measured complexity minor; other minors report unreviewed.

Removes a hardcoded exemption from the protected-lane leak tripwire and replaces it with declared data.

### Protected-lane leak tripwire — declared metered workloads
- Extracted declared-metered configuration validation to restore the configuration store maintainability ratchet.
- A metered call to a protected plan lane's provider is a leak unless its intent is **declared metered-by-design** in
  `tripwire.declared_metered`. Each declaration carries an owner and a reason, plus an optional `rate_per_hour`.
- The `spendguard:reliability-sweep` exemption moves out of the tripwire source into a shipped default declaration.
  The tripwire no longer contains any intent literal, and an AST guard keeps it that way.
- The probe ceiling is now `rate_per_hour × --hours`, and the output prints the arithmetic. It was a fixed 2 calls per
  window, so a 6-hour window failed on harmless health pings.
- Rows billed to the protected executor are always leaks, declared or not. The output now prints an explicit
  `EXECUTOR LEAKS: n` line, 0 included.
- Declared metered spend is reported next to the verdict (calls, API $, owner, reason) and is never silently dropped.
- Each undeclared intent gets a per-entry command:
  `spendguard config set tripwire.declared_metered.<intent> '{"owner":…,"reason":…}'`.
  - The command merges one entry, so it is safe in any order and safe to repeat.
  - Placeholder owner or reason values are rejected if the command is run unedited.
- Guards cover: declared versus undeclared intents; executor leaks despite a declaration; a ceiling that scales with
  the window; printed commands applied in forward and reverse order; placeholder rejection.

### Storm coalescer — realtime no longer starved by scheduling latency
- Each realtime callback's budget now starts when its attempt begins, not when the coordinator is entered. Under
  CPU contention every item was rerouted to batch before any realtime callback ran (`served=0`), which failed the
  deploy gate for 0.16.44. Workers that never start stay bounded by the pacing + pool-wave queue allowance, and a
  hung callback is still rerouted. Guard: `tests/test_storm_coalescer_scheduling_latency_starvation.py`.

## [0.16.44] — 2026-12-04

An operations release. Makes the Stop-hook receipt, the hook broker, the context-cost tools, the health sweep and the
warm codex pool fast and honest. Adds an in-repo MCP/lane orphan reaper that decides leaked versus live from the
owning side, and routes every write of host-global scheduler state through one guarded boundary (#369).

### Host-global state — one guarded scheduler boundary
- Fixes an incident: a live test run from a temporary home made the codex broker client rewrite the host-wide
  `com.spendguard.codex-broker-owner` LaunchAgent to point at a worktree interpreter. The broker client now only
  connects to, or kickstarts, an existing job. A missing plist is a named "not installed — run `spendguard deploy`"
  error, and `spendguard deploy` installs it.
- `platform/host_scheduler_boundary` is the only module that runs `launchctl`/`crontab`/`schtasks` or writes
  LaunchAgents. A mutation needs:
  - operator authority minted by the CLI;
  - the canonical account home, read from the OS rather than `$HOME`;
  - an interpreter that imports spendguard from the same source tree.

  Tests redirect it through `SPENDGUARD_LAUNCHAGENTS_DIR`, and execution is refused while redirected. The broker,
  fleet, schedule (including Windows) and mcp-http installers all go through it, and their plist and crontab bytes are
  unchanged in the canonical case.
- Consumer-audit auto-arm, distribution convergence and the deploy gate refresh apply the same canonical-home and
  source-tree checks.
- `chunked_suite` gives every child its own `HOME`, `SPENDGUARD_HOME`, `TMPDIR` and scheduler redirect, so no test
  can reach the real `~/.claude`, `~/.codex`, `~/.spendguard` or `~/Library/LaunchAgents`.

### `spendguard reap-orphans` — leaked versus live, decided from the owner side
- The configured-MCP and lane-orphan sections run independently, each with a named status:
  - **LIVE** when the owning parent is alive or an external process holds the stdin pipe;
  - **LEAKED** only when that is proven;
  - **UNDETERMINED** otherwise.

  It never signals on uncertainty. `--execute` re-checks a fresh snapshot and group containment before signalling;
  volatile RSS is excluded from that comparison.
- A ppid-1 process becomes a lane-orphan candidate only by positive attribution: a provenance record whose pid and
  create_time match, or the inherited `SPENDGUARD_LANE_OWNER` marker. Other ppid-1 processes, such as macOS services,
  app helpers and terminal shells, are reported only as `unattributed_ppid1_count`. Every lane spawn (codex exec,
  delegate router, warm stdio daemon) goes through one spawn-and-record boundary, with a guard on it.
- On Darwin, all group signal, liveness and membership operations go through one helper (`killpg(pgid, 0)` on a
  zombie-only group returns EPERM). Exact argv is read from the kernel.
- Closes the race between delegate cancel and recovery: cancel claims `cancelling` under the journal lock, and terminal
  writes are expected-state compare-and-set.

### Speed and honesty
- Stop-hook receipt: a fast renderer (p50 116 ms) backed by a periodic leak-cache producer.
- Hook broker: derives its capacity, waits on the measured hold time, and records every shed.
- `context_trajectory`, `compaction_candidates` and `measured_compaction_ratio` aggregate in SQL instead of hitting the
  row-read cap. Overage attribution resumes append-only transcripts from a per-file cache: warm runs went from 44.9 s
  to 1.4 s.
- Health sweep: probes run in parallel within a bounded deadline, and SDK import time is reported separately as
  `cold_start_s`. Lane timeouts are reported as timeouts, never as login failures. Live: 25.2 s wall time, lanes 6/6,
  metered 7/7.
- Warm codex pool: keeps workers that still respond (only a wedged transport retires one), launches codex without
  stdio MCP servers, and holds no lock across session delete. `codex_mcp_configuration` is the one validated reader of
  `mcp_servers`.
- CLI help is generated from the capability registry. The doctor names metadata lag, and a mypy crash is reported as
  UNREVIEWED, never green.

### Test-suite integrity
- A static gate checks that each test file's direct run reaches its defined cases. Turning it on exposed 4 hidden
  failures in `test_queue_manager.py`, which are fixed. The `/var` versus `/private/var` containment comparison is now
  canonicalised.

## [0.16.43] — 2026-12-03

A feature release. Adds the public consumer **ledger-read accessors** a wheel-pinned consumer (honestreview) needs
so it can stop opening `spend.db` directly, exposed at CLI/API/MCP parity under the C009 capability SSOT, plus the
reviewed architectural baselines that record them.

### store/spend_search — consumer read-boundary accessors A1–A5 (#368)
- Five public, schema-tolerant ledger reads that each run on an independent `mode=ro` WAL snapshot (so a caller never
  manages a connection nor races the writer): `read_intent_day_token_costs` (A1, per-`(day,intent)` token+cost
  rollup), `read_intent_routing_calls` (A2, one row per call with routing/disposition columns),
  `read_intent_day_model_billed_split` (A3, per-`(intent,day,model)` billed-vs-free split),
  `read_intent_staged_run_evidence` (A4, batch-jobs + realtime evidence for one intent) and
  `read_recorded_call_total` (A5, whole-ledger `SUM(calls.cost)` with `allow_unsettled`). Every read surfaces a
  `cost_status` (`priced` / `unknown`) rather than coercing an absent cost to a false `0`, and tolerates an older
  ledger missing the `cost` column.
- A4/A5 raise typed errors (`LedgerSettlementIncomplete`, `LedgerReadError`) instead of returning a silently wrong
  number.

### interface — CLI/API/MCP parity for the new reads under the C009 SSOT (#368)
- The accessors are declared once in the capability registry and generated onto all three surfaces: the Python API,
  the `ledger_read` CLI, and the multiplexed `spendguard_ledger_read(operation=…)` MCP tool. The generated capability
  reference doc is regenerated to match.
- The MCP dispatcher consumes the four new reads through the existing late-binding `resolve_*` bridge (same path as
  its eight sibling reads), so no new cross-context import edge is introduced.

### architecture — record the reviewed complexity + boundary baselines for the above (#368)
- Records the measured architectural-complexity baseline for the MCP `ledger_read` operation dispatcher under a
  reviewed justification, and keeps the context-boundary baseline unchanged (the bridge refactor removes the edge
  rather than recording it).

## [0.16.42] — 2026-12-02

A patch release. Two correctness fixes in the money-ledger writer and in owner-liveness classification, plus the
measured complexity baseline that records them.

### ledger — bound the no-request-scope writer-lock admission, name the holder on contention (#365)
- The money-ledger writer-lock admission path taken when a write carries **no request scope** could wait on the
  cross-process write lease **without a deadline**; it is now bounded by the same wall-clock budget as every other
  admission, so a wedged holder can no longer hang an un-scoped writer indefinitely.
- A `LedgerQueryDeadline` raised under lease contention now **names the current lease holder** (via a PEP 678
  `add_note`, read from the on-disk `*.writer.lock.holder` sidecar), at **both** raise sites — the writer thread's
  lease poll and the caller-side `remaining_writer_deadline()` race — so a contention timeout is diagnosable instead
  of surfacing an empty-noted deadline. The annotation is dedup-guarded (added at most once).

### manage/token_operations — fix psutil create_time version-skew owner-liveness misclassification (#364)
- Judging whether a recorded owner PID is still the same live process compared psutil `create_time`, which can
  **skew in representation across psutil/platform versions** and misclassify a live owner as dead (or vice-versa).
  The check is now routed through a shared, version-aware `owner_liveness` classifier applied across the
  token_operations / platform sites that previously each resolved it independently.
- Records the measured architectural-complexity baseline for the new `owner_liveness` module and the one-branch
  `codex_daemon` MI delta (CC unchanged), under a reviewed justification.

### tests — make the raw-door storm COMBO test deterministic (eliminate a timing flake)
- `test_storm_route_both_doors.py` asserted the storm coalescer bounds the realtime share and diverts the overflow to
  batch, but the test's `FakeProvider` realtime wall drains instantly, so on a fast runner small sub-budget cohorts
  could each ride realtime and nothing overflowed — the COMBO check (`0 < realtime < N and batch > 0`) flaked. The
  test now holds its planner until the full concurrent fan is queued before the first cohort drains — mirroring a
  saturated rate wall — so the split is a stable `realtime=40 batch=60` every run. The guarantee under test is
  unchanged; only the harness timing was made deterministic.

## [0.16.41] — 2026-11-18

A patch release. Makes per-vendor metered concurrency adaptive — discovered online instead of a flat cap — so a
tolerant provider runs many calls in parallel while a touchy one still self-throttles, and a cross-provider fan is
no longer head-of-lined behind one vendor.

### dispatch — two-sided AIMD connection window (floor → grow → ceiling) per metered vendor
- The per-vendor metered cap is now a **ceiling the window grows toward**, not a fixed limit. A vendor's connection
  window starts at a cold-start **floor** (`dispatch.vendor_concurrency_floor`, default 8 = the prior flat cap, so
  cold behaviour is unchanged), **additively grows** by one per `_GROW_WIN` toward its **ceiling**
  (`dispatch.vendor_concurrency`, default raised 8 → 32; per-vendor `vendor_concurrency_<vendor>`), and
  **multiplicatively backs off** on any 429/529. A vendor that never 429s now ramps into its real limit ("push until
  429") instead of staying pinned at 8; a touchy vendor converges down exactly as before.
- `_conn_admit` cold-admits only up to the floor (never unbounded), so a generous ceiling is safe — the window grows
  *into* the limit rather than cold-starting a whole wave at the ceiling and 429-storming it.
- The floor is clamped to never exceed the vendor's ceiling, so an explicit low cap (`vendor_concurrency_<v>=1`) still
  hard-caps at one.
- `dispatch.global_concurrency` default raised 24 → 128, so a multi-vendor fan is bounded by the per-vendor AIMD caps
  rather than by the machine-wide slot (three vendors × 8 used to saturate 24 and head-of-line a healthy vendor).
- New config key `dispatch.vendor_concurrency_floor` (+ per-vendor `_<vendor>`) declared in the config schema.
- **Head-of-line fix:** the machine-wide global slot is now acquired **last**, after a call clears its own vendor's
  gates — so a call parked waiting on a saturated vendor holds only that vendor's resources, never a global slot, and
  can no longer starve calls to other healthy vendors out of the global ceiling. (Previously the global slot was taken
  first; a backlog behind one busy vendor held N global slots.) The global ceiling still bounds total in-flight.
- Proven offline: the connection-storm gate stays green (cold start still bounded to the floor, touchy vendors still
  converge), a new gate (`test_adaptive_cross_provider_concurrency`) shows a tolerant vendor reaching live concurrency
  of 16 (= its ceiling) under a 300-call burst with zero 429s, and `test_dispatch_head_of_line_fairness` proves a
  saturated vendor's parked backlog no longer blocks a healthy vendor from a global slot (and fails under the old
  global-first order).

## [0.16.40] — 2026-11-18

A patch release. Makes the Grok subscription lane genuinely parallel and lean for one-shot completion work.

### lanes — bounded warm Grok leaders sustain parallel one-shot completions
- A single `dispatch.lane_concurrency_grok` setting, with a measured floor of 10, now sizes both Grok governor
  admission and a process-wide bounded pool of distinct leader sockets. Socket identities are reused to keep leaders
  warm, overflow waits for a pool lease, and an exit reaper stops the pool leaders and removes their temporary home.
- Non-agentic Grok calls disable web search, subagents, planning, and built-in tools. Agentic workspace calls retain
  their prior command and tool behavior. Offline concurrency tests prove distinct leases, back-pressure, warm reuse,
  command isolation, and equality between the executor pool and governor capacity.

## [0.16.39] — 2026-11-18

A patch release. Makes the grok lane fast by default; no public CLI, API, or MCP surface changes, parity unchanged.

### lanes — grok lane runs at `grok-4.7 --reasoning-effort low` by default
- The **grok** lane now flows a reasoning-effort level through to the Grok CLI. Its lane-registry `reasoning` quirk
  becomes `{"style": "param", "levels": ("low", "medium", "high", "xhigh"), "default": "low"}`, so an omitted level
  uses **low** (the measured ~12s standard) and an explicit level (including the Grok-only `xhigh`) is passed through.
  `grok_exec.run_prompt` maps the standard reasoning floor to Grok's own floor and appends `--reasoning-effort
  <level>` to the headless `grok -p` command. `max_tokens` stays accepted-but-unsupported (Grok `-p` exposes no
  output-cap flag), now documented rather than silently dropped.
- Data-driven lane test asserts the omitted-effort default and an explicit pin both reach the CLI, exercising the
  real command build under the suite's offline guard.

## [0.16.38] — 2026-11-18

A feature release. Adds one new $0 subscription reviewer lane; existing public CLI, programmatic API, and MCP
surfaces are unchanged and remain at parity.

### lanes — add grok (grok-4.7 / xai) as a $0 subscription reviewer lane
- Wires **grok** into the subscription-lane surface alongside codex / gemini / kimi-code, driven by the authenticated
  Grok CLI (`~/.grok/bin/grok`, provider/family `xai`). The SuperGrok proxy serves one-shot completions at **$0** on
  the subscription. A new `grok_exec` lane executor mirrors the existing CLI-lane protocol (`_bin` via
  `config.resolve_cli`, one headless `grok -p/-m` run on a neutral cwd, fail-closed model-alias lookup against the
  CLI's `~/.grok/models_cache.json`, reader-wired UNKNOWN usage — the CLI exposes no quota endpoint, so the lane
  stays non-blocking). `spendguard lanes --usage` surfaces `grok` as a ready lane once the CLI is authenticated.
- Catalog carries `grok-4.5`, `grok-4.6`, and `grok-4.7` (provider `xai`), authored through the single catalog
  gateway so the JSON source, rendered SQL, and SQLite floor stay in parity. The router can therefore prefer the
  cheaper **4.5 / 4.6** over **4.7** for an intent when they are more cost-effective. A metered `api.x.ai` fallback
  provider is registered for the non-subscription path.
- Boundary, name-uniqueness, and per-interpreter complexity baselines updated for the new module; the shared CLI
  search path gained `~/.grok/bin`. Woven into the data-driven lane-activation and probe tests.

## [0.16.37] — 2026-11-16

A correctness patch release. One fix; the public CLI, programmatic API, and MCP surfaces are unchanged and remain
at parity.

### adapters — self-heal generation-knob 400s on the determinism-forced metered path
- A metered call that pins a determinism knob (`temperature` / `top_p` / `seed`) against an openai-dialect model that
  rejects it (e.g. `gpt-6-luna`, which accepts only the default temperature) no longer 400-loops. The openai heal path
  now routes a provider rejection whose **typed** `.param` is a generation knob to a dedicated rung that drops that
  knob and retries, instead of falling through to the token-dialect ladder (which re-sent a legacy `max_tokens`
  spelling and produced the misleading secondary 400 that defeated the prior fixes). Only a **successful** retry proves
  the knob was the cause: the fact is then recorded as a measured `gen_unsupported:<knob>` via
  `models.mark_gen_unsupported` (so the determinism SSOT self-heals and drops the knob up-front on later calls), a
  `config.warn_once` is emitted, and the dropped knob is surfaced on the result as `gen_params_dropped`. The decision
  is made by **retry outcome**, never by matching the provider's prose (which would mis-drop a knob rejected for an
  unrelated reason). Caller-critical params such as `response_format` keep their existing behaviour and are never
  silently dropped. Guarded by `tests/test_generation_knob_400_self_heal.py` (offline, parametrized over
  temperature/top_p/seed; asserts drop-and-retry, no bare `max_tokens`, and fact persistence across calls).

## [0.16.36] — 2026-11-16

A correctness patch release. Two fixes; the public CLI, programmatic API, and MCP surfaces are unchanged and remain
at parity.

### adapters — output-cap param-name authority (#338)
- An openai-dialect model whose output-cap parameter is `max_completion_tokens` (e.g. `gpt-6-luna`) no longer fails
  with HTTP 400 on a `max_tokens` key. The catalog-selected output-cap parameter name now flows through the single
  `models.tokens_param` / `apply_call_params` authority on **every** path, including the reactive recovery/fallback
  legs, so a recovery call can no longer re-introduce a duplicate or wrong-dialect cap keyword. Guarded by
  `tests/test_catalog_cap_wire_authority.py` (three wire-body guards).

### distribute — recognize and preserve `--prefer-installed` wheel-mode venvs (#339)
- `spendguard distribute --check` and convergence now recognize a venv armed with the opt-in `--prefer-installed`
  ("wheel-mode") hook (shipped in 0.16.35): such a venv running its own installed wheel at the current version is
  reported **converged**, not mislabeled `still_editable` / `wrong_version`, and is **not** re-armed with a
  src-injecting hook that would undo wheel-mode. The interpreter purelib probe used to target the hook was also made
  read-only (it no longer persists a `fleet.db` into the caller's home) and resolves a venv's true `site-packages`
  without `-S` (which, by disabling site-init, had resolved to the base interpreter's path). Guarded by
  `tests/test_distribution_wheel_convergence.py` and `tests/test_distribution_probe_readonly.py`.

## [0.16.35] — 2026-11-14

### install-hook
- `spendguard install-hook` gains an opt-in `--prefer-installed` ("wheel-mode") flag. By default the cross-interpreter
  hook (`--user`/`--python`) still injects the checkout `src` path first, so the gate runs live source and is
  never-stale **by construction**. With `--prefer-installed`, the generated hook imports an already-installable
  `spendguard` first and only falls back to injecting `src` when none is importable — so a venv that carries its own
  installed wheel (including a `system-site-packages` venv that would otherwise inherit a base interpreter's
  src-injecting gate) runs the **wheel**, while a bare interpreter with no installed package still falls back to src
  and stays gated. This trades never-stale-by-construction for never-stale-**by-convergence** (a stale venv is caught
  by `distribute --check`'s `wrong_version`), which is why it is opt-in and the default is unchanged. The fail-closed
  import finder is embedded in both modes.

## [0.16.34] — 2026-11-14

A catalog-completeness and correctness release, following 0.16.33's SSOT build. The public CLI, programmatic API,
and MCP surfaces are unchanged and remain at parity; no caller code needs to change.

### Catalog completeness (G1)
- Filled the model-catalogue completeness cells so the catalogue is gap-free, authored atomically through the one
  seam so the SQLite SSOT, `catalog_seed.sql`, and `model_catalog.json` stay in parity. Retired `kimi-k2.6`
  (superseded by `kimi-k3`) and dropped the synthetic `stub-vlm`.

### Routing correctness
- An unnamed (`model=None`) call now defaults to the cheapest priced chat model spendguard can actually **route**.
  Previously an attribution-only/self-hosted provider's chat model with no registered adapter (e.g. `typesafe`'s
  `jev-1.13.0`, a bare `custom` AWQ id) could be the cheapest priced chat model and was chosen as the default,
  crashing every unnamed call at dispatch when `provider_for()` could not resolve it. `_chat_default_model()` now
  requires routability; an empty/broken catalogue still raises `ModelSelectionContractRefused` loudly rather than
  falling back to a hardcoded id.

### Integrity restores
- Restored the measured per-model `embed_max_batch` ceilings (gemini=100, text-embedding-3-small/large=2048) that
  the completeness fill had overwritten — silent SSOT data loss the completeness audit could not see.

## [0.16.33] — 2026-11-13

A correctness, durability, and architecture release. The public CLI, programmatic API, and MCP surfaces are
unchanged and remain at parity; no caller code needs to change.

### Catalog SSOT
- The model catalogue is a single SQLite store behind one accessor (`model_catalog.py`), built from a reviewable
  seed — no second physical access path (#315, #316, #325). Output caps route through a single `tokens_param`
  authority with model-synonym resolution (#327). TypeSafe jev decision models are priced in the shipped SSOT (#308).

### Delegate / jobs durability
- Active lifecycle maintenance: stale rows are reaped, `result_payload` is bounded, the batch-cap is honest (#304).
- Durable work is recovered from a lost job's retained worktree (#306); oversized `delegate_jobs` payloads are
  offloaded with retention + VACUUM, the deadletter drain is durable, and contention is reported honestly (#326).
- Dead-launcher delegate jobs (dead launcher, no child) are reclaimed instead of stuck `running` (#331).

### Codex broker / pool robustness
- Reaper delete retries are bounded and the pool self-heals on FD exhaustion / EMFILE (#303, #307); the explicit
  turn sandbox policy carries `networkAccess` (#313, #319).

### Lane routing correctness
- `no_metered_fallback` is a seam-wide $0-or-raise invariant and best-value prefers an eligible $0 lane (#314); the
  best-value sentinel resolves to a concrete effort and fails loud otherwise (#305). Per-call `executor=` scoping on
  `resolve_call` / `bulk_delegate` is thread-safe with no `os.environ` mutation (#312).

### Doctor / observability
- The doctor advisor-cap red is magnitude-gated (#331). Provider 400 rejections are recorded as non-billed $0
  observability rows, excluded from spend aggregates (#329). Honest-unresolvable inventory gaps (pipx unavailability,
  a malformed journal row) are reported rather than raised (#330).

### Embeddings
- Embedding input bounds are catalog-token based with a configured character fallback (#328).

### Readiness / CI / perf
- The env-parity readiness gate is armed with clean-room catalog + keys checks (#309). The CI critical path is
  roughly halved — more shards, a parallel readiness tail, and the release reuses green CI (#310). The daily-rollup
  guard runs on representative rows (39.8s → 2.8s) (#311). Wall-clock deadline-test ceilings and the queue throughput
  floor scale by the runner budget rather than absolute values (#321, #323). Superseded, uncalled
  `route_horizon.should_batch_fan` / `chunk_for_batch` are removed; the storm→Batch fix is served by
  `storm_submit.submit_storm` (#322).

### Dependencies
- Grouped action and dev-dependency bumps: codeql-action, trufflehog, mkdocs-material, setup-uv, dev group
  (#287, #286, #299, #317, #320).

## [0.16.32] — 2026-11-09

A correctness + docs-integrity release on the restructured trunk. The public CLI, programmatic API, and MCP
surfaces are unchanged and remain at parity; no caller code needs to change.

### Fixed (#302)
- `doctor`: the exit code binds to **install-integrity invariants only** (stale install, consumer-install drift,
  startup-gate gap) — a healthy install diagnosed from an ungated shell reports `ENFORCING HERE: NO` and still
  exits 0, so `doctor` is runnable from anywhere. A prior `not enforcing` term had made a fresh install exit
  nonzero from an offline/ungated runner; the contract is restored and pinned by test.
- `doctor`: costless-catalogue gap is recorded through the named-gap reporter instead of raising.
- `ledger`: rollup-trigger schema convergence — `converge_rollup_dirty_trigger_schema()` makes the daily-rollup
  dirty-trigger schema idempotently self-healing (the cause behind a deadletter capture gap).
- packaging: a single canonical console entry point (removes an ambiguous duplicate).

### Changed / Docs (#301)
- All hand-written docs refreshed to the post-restructure import paths (e.g. `spendguard.platform._version`),
  with a test asserting doc code-paths resolve to live source.
- New **agentic doc-currency readiness guard** (`assess_document_currency_readiness`): it FAILs when a doc
  references a moved/deprecated import, and reports **UNREVIEWED** offline (its deprecated-import judgement needs
  a reachable LLM lane). The offline CI/release runners tolerate that UNREVIEWED exactly as they already tolerate
  `wheel-source-module-conformance`; a real doc-currency regression still FAILs on operator machines and is never
  tolerated.

## [0.16.31] — 2026-11-09

First release cut from the domain-taxonomy restructured trunk, which is now `main`. This is an **internal
architecture** release: the public CLI, programmatic API, and MCP surfaces are unchanged and remain at parity
(enforced by the capability-SSOT conformance gate), so no caller code needs to change.

### Changed (internal architecture)
- **Phase 3 — structural move.** Relocated modules into bounded-context packages (e.g. `store/spend_search`),
  with compatibility shims re-exporting every moved symbol from its prior import path.
- **Phase 4 — acyclicity.** Dissolved import-cycle strongly-connected components across admission, platform,
  reconciliation, measurement, learning, delegate, and spend-capture via accessor/leaf seams; recorded the
  remaining reviewed cyclic magnitude as a shrink-only ratchet with no new cyclic edges admitted.
- **Phase 5 — god-module carves.** Split the `config`, `adapters`, `budget`, and `receipt` hubs into
  bounded-context leaves (ledger-connection, provider-keys, cli-resolution, lane-subprocess-env, provider/schema/
  embedding/lane-health surfaces, quarantine and unpriced-write lifecycles, receipt tally/render/emit/cli), each a
  thin facade preserving behavior.
- Re-baselined the SQUARE architectural-readiness ratchets (context boundaries, complexity, duplication, dead-code,
  type scope) for the new structure; every re-baseline carries a recorded review and no ratchet was relaxed
  without one. The offline readiness job tolerates the wheel-conformance gate's UNREVIEWED (its `uv venv` cannot
  build a wheel offline); the real wheel build + bidirectional module-set equality runs in the sharded `test` job.

### Fixed (ported onto the restructured trunk)
- `delegate`: retain handed-back worktrees for a configurable TTL (#295); attach the authoritative payload to
  journal terminalization so crash-recovery is complete.
- `doctor`: correct `install-hook` and drift remediation for non-editable (wheel) installs.
- `ledger`: bounded hook-time reads on an independent WAL snapshot (#294).
- `chat`: whole-evidence digest (#290, #292).
- `release`: deploy-pointer seam repointed to the relocated `platform._version` SSOT (#297).

## [0.16.28] — 2026-11-02

The ambient request-scope deadline no longer refuses ledger operations centrally, at the two root gates (#291) —
the last fix in the #288→#289→#291 arc, closing the live `spendguard delegate` wedge for every entry path rather
than one caller at a time. The MCP `do_POST` opens an ambient `ledger_request_scope` whose absolute 5s deadline
spans the *whole* request, including a multi-second classify LLM call unrelated to the ledger. After that span,
`effective_ledger_admission_deadline()` (connection-open / content-retention / dead-letter admission) and
`require_ledger_writer_request_live()` (raw writer-lease acquisition), and independently the managed cursor's
connection-tuning SQL, all refused instantly with `LedgerQueryDeadline` — the printed 5.0s being the scope
CONSTANT, an instant refusal, not elapsed op time. This is unsatisfiable by design: a request legitimately spends
seconds in non-ledger work before any ledger op begins.

Fix (Option 1, central): the gates distinguish ambient *cancellation ownership* from *ledger-operation budgets*.
Admission and managed statements start a fresh per-operation budget (`now + budget`) after non-ledger work; query,
serialized-write, and persistence scopes keep their own absolute expiry; raw writer-lease acquisition is bounded by
its own lease+write time without binding a context scope across a borrowed connection's lifetime. A new execute on
a reused cursor starts a fresh statement budget while continuation fetches retain their original expiry. This fixes
all four entry classes (budget read, write-lease, connection-open/content-retention, dead-letter drain) at once,
without moving the classify call or patching retention/dead-letter callers individually.

Both real protections remain, each with a negative control: genuine request abandonment (client disconnect /
explicit cancel) still aborts in-flight work; a genuinely slow read still trips its progress handler and a blocked
write still fails its own lease/write timeout. A durable spend write that genuinely cannot complete is retained as
dead-letter evidence for retry, never dropped because a timer elapsed. A new readiness gate
`ambient-scope-never-refuses-ledger-ops` (manifest item 27) makes this un-regressable, with a RED→GREEN guard
(4/11 checks fail on pre-fix main → 11/11 pass) covering all four entry classes plus the negative controls.

## [0.16.27] — 2026-11-02

Ledger writes budget their own operation time, not the ambient MCP request scope's absolute wall-clock (#289) —
completes the read-path fix from #288 and closes the live `spendguard delegate` wedge at the root. The MCP
`do_POST` opens an ambient `ledger_request_scope` whose absolute 5s deadline bounded the *whole* request, including
a multi-second classify LLM call that has nothing to do with the ledger. A serialized durable write reached after
that span (the dead-letter drain, dispatch/accounting writes) then refused via the write-lease liveness gate
`require_ledger_writer_request_live()` with `LedgerQueryDeadline` — an unsatisfiable design, since the request
legitimately spends seconds in non-ledger work before any write. `run_ledger_write` now opens a fresh,
uncancellable per-operation budget (the `ledger_evidence_persistence_scope` pattern the terminal accounting read
already used); nested writes inherit its expiry; the write is bounded by its own lease+write time, never the stale
request lifetime.

Genuine request abandonment (client disconnect / explicit cancel) still aborts the write — that protection is
preserved and covered by a negative control. A durable spend write that genuinely cannot complete is retained as
dead-letter evidence for retry, never dropped because a timer elapsed. A new readiness gate
`ledger-write-never-refused-on-expired-ambient-scope` (manifest item 26) makes this un-regressable, with a RED→GREEN
guard proving both the expired-ambient write completes and genuine cancellation still aborts.

## [0.16.26] — 2026-11-02

Ledger reads never spuriously refuse with `LedgerQueryDeadline` (#288). A read no longer refuses merely because a
plain writer transaction is open on its handed connection, or because the ambient MCP request scope's absolute
wall-clock budget was already consumed by non-ledger work (classification, estimate, queue wait) — both cases now
serve the last-committed read-only `query_only=ON` WAL snapshot, which is the correct basis for a cap/attribution
read. The deadline budgets actual ledger-query time via the progress handler, not the request lifetime, so a read
that starts late but runs in milliseconds succeeds. This closes the wedge where governed `spendguard delegate`
dispatch admission reads refused instantly under writer contention. Genuine failures (corruption, interrupt, a
truly over-budget query) still raise.

The surgical fix preserves every pre-existing read invariant: deferred-commit bulk scopes still read their own
pending events on the owner/reserved connection, a pending total never survives a bulk rollback, reserved
settlement reads restore the owner's progress handler and keep the outer transaction and its writes intact, and
non-busy opens still error. A new readiness gate `ledger-read-never-spurious-refuse` (manifest item 25) makes the
spurious refusal un-regressable, with a RED→GREEN guard that opens a writer txn / expires the scope and asserts
every public cap and dispatch-admission read returns the committed snapshot in well under the budget.

## [0.16.25] — 2026-11-01

Arm the effort learn-loop readiness gate with all six offline frontier, best-value selection, bakeoff,
titration, recorded-effort and panel auto-application checks. A RED→GREEN regression requires the manifest
entry, runs the real checks to PASS and proves an injected failing script makes the gate FAIL. Correct the
stale quality-at-best-cost challenge row to describe the wired bakeoff loop and its readiness guard.

## [0.16.24] — 2026-11-01

Fix queue maintenance's silent incremental-vacuum no-op on legacy auto-vacuum NONE databases. Maintenance
uses full VACUUM when these files exceed the freelist policy, preserving retained rows and failing safely
on writer contention. A real temporary-file RED→GREEN
regression proves a manager tick shrinks the file and restores maintenance readiness. The existing deployment
installer's queue schedule gains emitted-plist and update coverage.

## [0.16.23] — 2026-11-01

Arm the protected-lane leak tripwire in the capability readiness manifest. Selfcheck now fails on protected
subscription-lane or metered-provider leaks, preserves inconclusive and failed probes as UNREVIEWED, and reports
an absent ledger honestly for offline CI. Temporary-ledger regression tests cover all terminal states.

## [0.16.22] — 2026-11-02

Theme: the codex-daemon-broker OFFLINE flake family is closed at the root — a reclamation cleanup race, not the broker.

### Stop the execution observer resurrecting a reclaimed archive lock (#282)
The intermittent offline-CI failure surfaced as a codex-daemon-broker WARNING ("offline server died after producing
work; refusing request"), but that warning was incidental. The real exit-1 (recovered from the original failed CI
job log) was `shutil.rmtree` cleanup raising `OSError: Directory not empty` on a completed execution's directory.
Root cause: `_locked_durable_execution` opened the per-execution lock with mode `"a"`, which *creates* the file when
absent, so the detached execution observer's poll re-created `execution.lock` mid-`rmtree` and `rmdir` then hit a
non-empty directory.

- The lock now opens `"r+"` (requires an existing file) — acquisition can never resurrect a reclaimed execution.
- `begin_durable_execution` `touch()`es the lock exactly once at init; initialization solely owns lock creation.
- The observer returns cleanly on `FileNotFoundError` — if reclamation removed either file there is nothing left to
  observe and no file may be recreated. Ordinary persistence errors still surface; broker behaviour is unchanged.
- Un-regressable deterministic guard (`tests/test_execution_observer_reclamation_boundary.py`) forces the exact
  observer↔rmtree ordering with events (no sleeps); proven RED before the fix (ENOTEMPTY) and GREEN after. The
  original adversarial partial-evidence test is unchanged.

## [0.16.21] — 2026-11-02

Theme: the busy-connection / ledger-read-expiry timing flake family is closed at the root and made un-regressable.

### Close the busy-connection/read-expiry timing flake family (#281)
One root cause underlay a recurring CI flake + production-log-spam family: wall-clock ledger read/expiry deadlines
sized for a quiet machine were crossed under CPU starvation (a packed CI runner or a busy box), so tests asserting a
timing upper bound flaked and a benign background expiry sweep spammed WARNING logs. Fixed in three layers, made
un-regressable:

- **Observability** — the self-healing managed-read-expiry deferral ("deferred: connection busy; retry scheduled")
  logs at DEBUG, not WARNING, via a module-level SSOT message constant
  (`MANAGED_READ_EXPIRY_DEFERRED_LOG_MESSAGE`). Terminal `LedgerQueryDeadline`/`LedgerReadTimeout` paths are
  unchanged and still surface.
- **Budget SSOT** — the read-family budgets derive from the one base `config.LEDGER_READ_TIME_BUDGET_S`; the
  genuinely-independent connect/write/busy/WAL/read-busy/disconnect knobs are marked deliberate so they are not
  collapsed into the base.
- **Starvation-tolerant tests** — the raced promptness upper bounds across the ledger-timing family scale by the
  existing `runner_budget_scale` calibration; lower, typed-error and behavioral assertions are retained. An AST
  ratchet (`tests/test_no_raced_wallclock_timing_bounds.py`) forbids a new un-scaled raced wall-clock bound with a
  shrink-only allowlist, and two deterministic proofs lock in the scale and the DEBUG-vs-WARNING contract.

## [0.16.18] — 2026-10-31

Theme: a completed codex delegation is never reported failed by the request-lifetime 5s ledger-read deadline.

### Span the request-lifetime read scope across a warm/agentic turn (#264)
The recurring "Ledger read exceeded wall-clock budget 5.0 seconds" that marked COMPLETED codex delegations as
failed was neither a write-queue gap nor a WAL misconfig. It was a request-lifetime 5s ABSOLUTE ledger-read
deadline, fixed at scope-open, wrongly spanning a minutes-long warm/agentic turn.

- **The job-failing raise (broker + pool).** `codex_daemon_broker._serve_one` and `codex_daemon.pool_run_warm`
  opened their peer-abandonment cancellation scope with the 5s ledger-read default; a warm turn legitimately runs
  for minutes, so a serving-path ledger op after 5s raised `LedgerQueryDeadline`, which the broker re-wrapped as
  "codex broker request refused: …", failing a job whose work had already landed. The scope is now sized to the
  call's own budget (caller timeout, else the daemon's `CALL_TIMEOUT_S`), read at runtime off `self._local` — no
  import edge, no hardcode; the pool sizes to its lease budget, never shorter than the old default. Explicit
  peer-abandonment cancellation is unchanged.
- **Silently-lost accounting + the MCP surface.** The terminal success-accounting in
  `delegate_router._assemble_delegate_execution_result` runs after the turn under the serving surface's now-expired
  request scope. The overage-ratio READ and the decision/saving WRITE now run under
  `ledger_evidence_persistence_scope()` (a fresh, uncancellable budget), so the counterfactual and the value-proof
  row survive the expired ambient scope that the MCP `do_POST` lifetime still opens.
- **Defense-in-depth.** `maintain_ledger_wal_if_due` now SKIPS (never raises) under an expired admission deadline:
  best-effort WAL maintenance must never abort the serving operation that triggered it. SQLite's own
  `wal_autocheckpoint` still bounds the WAL, and a later unpressured open runs the checkpoint.

The deliberate read deadline itself is unchanged — a genuine serving-path read still refuses under an expired scope.
Only the scope's lifetime on long-running serving surfaces, and the mandatory accounting's budget, are corrected.
Prove-it-can-fail guards: `tests/test_broker_ledger_lifetime_spans_call.py` (new),
`tests/test_ledger_wal_maintenance.py`, `tests/test_broker_ledger_abandonment.py`.

## [0.16.17] — 2026-10-31

Theme: CI determinism and an offline-reconcile correctness fix. A load-sensitive gate no longer false-fails on a
busy runner, the offline ledger reconcile opens its estimate-read without a managed-dispatch step that could trip
the correction guard under concurrency, and the radon complexity ratchet baseline is now mechanically regenerable
instead of hand-typed.

### Bound every worker-cohort wait so a dying peer can't deadlock CI (#260)
- `test_delegate_worktree_isolation` and five siblings waited unboundedly on a peer in the worker cohort; a peer
  that died left the wait hanging until the CI job timed out. Every cohort wait is now bounded, so a dead peer
  surfaces as a prompt test failure rather than a job-level deadlock.

### Dispatch-free offline-reconcile estimate-read (#261)
- `config.managed_ledger_read_connection` ran its `PRAGMA busy_timeout` setup via `connection.execute(...)`. On a
  `_CountedLedgerConnection` the default cursor routes through
  `ManagedRequestCursorState.dispatch_managed_request_cursor_step` before the read deadline is owned, so a
  connection-SETUP pragma dispatched as a managed request step. Offline `true_down` correction runs under a guard
  that forbids that dispatch, and under concurrency one caller's owner-context window overlapped another caller's
  estimate-read open and tripped (`offline correction used managed request dispatch`).
- Fix: the counted-vs-raw setup idiom `budget_ledger_connection_memory` already used is extracted into one helper,
  `run_ledger_setup_pragmas(connection, pragmas)`, which for a counted connection honors
  `require_ledger_home_alignment` then runs each pragma on a raw `sqlite3.Cursor` (never managed dispatch), and
  uses `connection.execute` otherwise. Both setup sites call it. Stress (16 workers × 800 iters under 10 CPU
  hogs): 730/800 failures before, 0/800 after; managed-read behavior is unchanged.

### Mechanically-regenerable complexity ratchet baseline (#261)
- The radon CC/MI ratchet compared against a frozen per-interpreter baseline that could only be updated by
  hand-typing a float. `architectural_fitness.regenerate_architectural_complexity_baseline` now re-measures and
  records only the files whose measurement regresses the stored baseline — via a shared
  `architectural_complexity_metrics_regress` predicate the gate reads too (one SSOT) — fails closed without a
  reviewer justification, is idempotent across the two interpreter runs under one `reviewed_*` key, and writes
  through `config.update_json(keep_backups=0)` so the write stays atomic and backed up (`path~`) without leaving
  an undeclared timestamped `.json` in the package dir. It is never wired into CI; CI still compares the committed
  baseline, so the ratchet is preserved and a human runs the regenerator for a reviewed change. A
  prove-it-can-fail test covers surgical scope, fail-closed, idempotent no-op, idempotent-shared-key vs
  different-text, and that a new injected regression still fails the gate.
- Doctor-bounded load-scale: the capability readiness gate threads a measured `runner_budget_scale` into the
  isolated-script runner so a loaded machine cannot false-fail the offline readiness-evidence step.

## [0.16.16] — 2026-10-31

Theme: the ledger WAL-contention cluster — a recurring `$inf` false-refusal, the checkpoint that caused its own
busy, and the full-heap scan behind both — plus bounding `~/.codex` disk growth. The gate no longer manufactures
an infinite cap when a read races a writer; budget/cap reads stop scanning the whole 2.1 GB ledger; and codex
exec sessions are reaped on a grace after their job finishes.

### `$inf` LedgerQueryDeadline false-refusal — one snapshot seam for all budget/cap/flow reads (#255)
- A busy WAL checkpoint / writer txn in flight made budget-projection reads race the writer and resolve to a
  degenerate `('ledger-query-deadline', inf, inf)`, which the gate turned into a pre-HTTP `SpendGateRefused`
  (`$inf`) that billed `$0` — a false-refusal/availability bug. Prior fixes converted one read site at a time
  (`budget.exceeded`; `_persist_health`); the realtime precheck was the 3rd site.
- `budget.budget_projection_reader` — one snapshot-aware seam (reusing `ledger_read._ledger_read_connection`)
  routes all six read roots (`spent_since` / `spent_by_job` / `spent_all_time` / `external_spent_since` /
  `meta_spent_since`; `calls.intent_spend`). It reads the committed WAL snapshot, never emits a non-finite
  projection, and a genuine read failure/timeout still raises (fail-closed) — no cap-raise, no `inf` sentinel.
- Guard: `test_budget_projection_seam_guard.py` + readiness line `budget-projection-snapshot-seam` fail if any
  budget/cap/flow read bypasses the seam or a projection can go non-finite.

### WAL checkpoint hygiene — bounded lock wait, explicit autocheckpoint, reader busy_timeout (#256)
- The 60 s maintenance checkpoint ran `PRAGMA wal_checkpoint(TRUNCATE)` with `busy_timeout=0`, so a concurrent
  writer/reader made it return BUSY instantly (frames flushed; only the file truncate failed). Now a **bounded**
  lock wait (config SSOT `wal_checkpoint_busy_timeout_ms`, default 100 ms, validated `>0` and `≤10%` of cadence);
  `wal_autocheckpoint_pages` made explicit (= prior implicit default, no behavior change); the snapshot/read-only
  connection gets an explicit `read_busy_timeout_ms`. Durability (`synchronous=NORMAL`) and logged-BUSY/no-inline-
  retry preserved.

### Per-day spend rollup + precise dirty-marker — end the full-heap scan on budget/cap reads (#257)
- The grand-total reads full-scanned the ~692k-row, ~2.1 GB `spend_events` heap via `_cat_dec` on every call —
  the long scan that held the WAL read-mark the checkpoint raced. New derived `spend_daily_rollup`
  (`ledger_daily_rollup.py`) at grain `day × is_meta × reconciled × status × cost_basis × currency` — 797 rollup
  rows vs 692,046 heap rows (~868× smaller). Money reuses the existing `_cat_dec` nano-USD mirror so the rollup is
  exact to the cent (reconciliation delta `0E-9`); a missing/stale/corrupt cache fails closed to the exact heap.
- Precise dirty-marker invalidation (`rollup_dirty_day`, transactional triggers): TODAY writes mark nothing; only
  backdated writes dirty that one day; reads recompute only dirty days (compare-and-clear so a racing backdated
  mutation is never lost). Post-TODAY-write first read 1.269 s → 2.42 ms, 0 closed days recomputed, 0 busy. Full
  fingerprint sweep demoted to an off-hot-path periodic audit on the WAL-maintenance daemon
  (`daily_rollup.audit_interval_seconds`, default 3600 s). Readiness line `spend-daily-rollup-reconciles-to-heap`.
- `spent_by_job` stays on the heap (insufficient compression); `intent_spend` stays on `calls`. The nano-USD
  integer money-*format* migration remains out of scope.

### Codex session reaper — bound `~/.codex` disk growth (#254)
- Codex CLI persists every `exec` session (`state_5.sqlite`, `thread_history_1.sqlite`, rollout `.jsonl`) with no
  native retention (~12 GB/day under the warm pool). A completion-driven reaper keeps sessions resumable then reaps
  each a configurable grace after its delegate job goes terminal (success 5 min / failed 10 min) via
  `codex delete <uuid> --force` — probe-proven to clear all three stores in one call; deleting frees sqlite pages
  for reuse (`auto_vacuum=INCREMENTAL`) and returns the rollout files to the OS immediately. The one-time backlog
  reclaim is a separate owner-triggered step.

## [0.16.15] — 2026-10-30

Theme: close the delegate governance-bypass cluster and the silent-misroute defects surfaced by the aggregate-TODO
triage. A CLI-launched delegate now survives its launcher, has real controls and a machine-readable contract,
routes agentic work only to providers that can actually do it, and runs isolated in a git worktree — so the raw
`codex exec` workaround (which bypasses the gate entirely) is no longer necessary. Three more defects that each let
the operator believe they were governed when they were not are fixed and mutation-proven.

### Delegate governed lifecycle — detached worker, controls, unified contract, stream split (#250)
- **D2:** a CLI-launched delegate ran its executor on an in-process `daemon=True` thread, so the one-shot CLI exit
  killed the "detached" job at ~15–77s — true detachment only worked inside the long-lived MCP host. The CLI path
  now reuses that same executor + execution journal in an **OS-detached worker** (`delegate_worker.py`), preserving
  worker/child PID + birth identity so `--collect/--status/--recover` work after the launcher exits; also fixes an
  ownership-transfer recovery race.
- **D8:** governed `--cancel`/`--kill <job-id>` (terminates the real worker + records a terminal row), blocking
  `--collect --wait [--timeout-s N]`, and a durable terminal-state finish signal; warm cancel terminates the leased
  worker and prevents restart.
- **H3:** `state` is canonical across `--status` and `--collect` (legacy `status` retained); `--execute` alias and
  `--warm` added, help expanded; capability registry + generated surfaces regenerated.
- **D19:** diagnostics/receipts go to stderr, stdout carries the result cleanly; `--mixed-stream` preserves the old
  combined stream.

### Fail-loud lane config, SDK-named require() refusal, estimate-divergence crash (#251)
- **L4:** `config._cfg()` swallowed any config read/parse error and cached an empty `{}`, so every lane read as
  disabled and `_executor()` silently fell back to the paid metered path — the exact failure spendguard exists to
  prevent. A read/parse error is now distinguished from a legitimately-absent config, surfaced, and not cached, so
  an unreadable config can no longer silently reroute $0-lane work to metered.
- **G4:** `require()`'s not-enforcing refusal now names the specific unpatched SDK/module/client + remediation.
- **H6:** `estimate_divergence` crashed (`dict(pair)` over a summary return) so the check was dead — it now reads
  the paired rows `calibrate` persists; `estimate_literals` takes `repo_root` instead of a hardcoded self-path.

### comprehend input surface, plan-aware residency nudge, fleet repo-affinity (#252)
- **F2:** `comprehend` gains `--items` (explicit set, read whole), `--vendors` (pin lane vendors), and `--panel`
  (multi-reviewer fan-out), wired through the capability registry + generated surfaces.
- **F4:** the residency nudge no longer hardcodes "prefer a subagent" — when the plan is capped/near-cap it
  recommends off-plan delegation (reusing the existing overage/headroom policy via `plan_admission`); the agentic
  delegability judgement is unchanged.
- **G7:** `fleet.registered_interpreters()` accepts an optional `repo_root` filter over recorded venv paths; the
  no-arg default inventory is unchanged.

### Per-provider agentic truth + git-worktree isolation (#253)
- **D15:** provider agentic capability now matches reality — codex, agy/Gemini and Kimi use real edit-capable agent
  modes for agentic delegates; z.ai is HTTP-completion-only and is explicitly recorded non-agentic and excluded from
  agentic routing. No provider is advertised agentic while running read-only.
- **D17:** agentic delegates no longer edit the shared editable checkout in place (which collided under concurrency
  and leaked in-flight edits into the live fleet import). `delegate_worktrees.py` gives each concurrent agentic job
  its own git worktree seeded with uncommitted inputs; the complete diff is collected, successful worktrees removed
  and failures retained; the D2 journal + PID lifecycle stays intact under isolation.

Every behavior above has a targeting test with a mutation proof (RED-when-mutated → GREEN-restored). Across the four
PRs: chunked suite 792/792; selfcheck Coverage 19/19, passing 19/19, no UNREVIEWED; clean py3.11 + py3.12 checks.

## [0.16.14] — 2026-10-30

Theme: make `budget.spent_since` a real spend control on both of its axes — close the two sharp edges where a
consumer could believe a spend read was governed when it was not.

### `spent_since` is consumer-safe without opt-in (writer-handoff gap, fail-CLOSED) (#249)
- A consumer process reading the shared ledger previously fell through to the writer `_ledger()` path unless it
  passed `read_only=True`, so under a concurrent writer transaction it could hit `LedgerQueryDeadline` and, worse,
  initialize/migrate the write ledger. A consumer context (no already-initialized writer) now **auto-routes to the
  bounded read-only snapshot**, generalizing the existing "consumers must never initialize/migrate" rule from "a
  `conv` was passed" to "this process is a consumer." `read_only=True` still forces the snapshot; the owner fast
  path and its numbers are unchanged. The spend-since reads are exposed on the generated public surface.

### A timestamp `since`/`until` fails loud instead of silently dropping same-day spend (fail-OPEN) (#249)
- `_where` compares `since`/`until` against the date-granular `day` column (`YYYY-MM-DD`). A full ISO timestamp
  sorted lexically after the date and silently excluded every same-day row — reading ~$0 until the date rolled
  over, so a budget cap could silently never fire. `validate_ledger_date_bounds` (a shared chokepoint in `_where`
  and `read_spend_events`) now raises `LedgerDateBoundaryError` on a non-date boundary with an actionable message;
  valid `YYYY-MM-DD` and `None`/empty bounds are unchanged.
- Both fixes are proven un-regressable by mutation (removing the consumer routing → RED at prohibited write-ledger
  init; removing the date guard → RED, same-day spend reads 0). selfcheck 19/19; full suite green.

## [0.16.13] — 2026-10-29

Theme: make "square" a structural property, not a claim. One capability SSOT now generates every user-facing
surface, a versioned readiness checklist is deterministically gated and CI hard-blocks a release on it, and the
timing tests that guard deadline-cancellation are deterministic under load so a flake can never again read as a
red build.

### Capability SSOT — CLI/API/MCP generated from one registry (parity + docs by construction) (#246)
- Every user-facing capability is declared exactly once in an in-repo registry (`capability_registry.py` +
  `capability_registry_data.jsonl`): id, typed parameters, the bound core callable, and per-surface exposure (the
  name/alias it appears as, or `ABSENT·DELIBERATE` with a reviewed reason). The CLI, the programmatic API, and the
  MCP surface are GENERATED from that one declaration, so cross-surface parity and discoverable per-surface docs
  hold by construction rather than by hand-maintenance.
- A conformance test reads the registry and asserts parity (present on every surface except declared-absent) and
  non-trivial help/docs per surface, with a coverage denominator so "cannot tell" is never counted as clean.

### Readiness checklist + `spendguard selfcheck` as a blocking CI gate (#247)
- `docs/READINESS.md` + `capability_readiness_manifest.json` declare the squareness checklist; each item binds to a
  deterministic offline gate. `spendguard selfcheck` prints `Coverage X/Y`, exits nonzero on any FAIL or UNREVIEWED,
  and is wired into CI as a blocking job — a release cannot ship unless the full checklist is green for the exact
  commit. Result: 19/19, 0 UNREVIEWED, on Python 3.11 and 3.12.
- External-standards section (PyPA packaging, clig.dev, Diátaxis, OpenSSF Scorecard/Best-Practices) as honest
  offline-subset gates labeled "reviewed offline subset; external certification is not claimed"; genuine gaps fixed
  (least-privilege workflow `permissions:`, SHA-pinned actions, a hash-enforced build-backend wheel waiver).
- Architectural-quality section (ISO/IEC 5055-grounded fitness functions): import-cycle, layer-boundary,
  complexity, duplication, dead-code and type-integrity gates, each a MEASURED ratchet baseline stored as data
  (no hardcoded grade) that fails only on regression, plus the existing name-uniqueness and surface-parity gates.
  Every new gate was proven RED-before/GREEN-after; real existing debt is recorded honestly and tracked in
  `docs/READINESS-FOLLOWUP.md`, not faked green.

### Deadline/cancellation tests made deterministic under parallel CI load (#248)
- `test_call_deadline_bounds_hang`, `test_deadline_cancel_waste` and `test_durable_delegate_evidence` asserted on a
  real wall-clock deadline and could flake under parallel CI load even though cancellation worked. A controlled
  timeline (`tests/deadline_test_timeline.py`) now drives the behavior on an injected clock instead of racing the
  host, while still proving the deadline error, client closure, the zero-cost/zero-usage ledger row, and
  exactly-once terminalization. Mutation proof: broken-closure and doubled-deadline mutations go RED, restored code
  GREEN; 20/20 repeated parallel runs on 3.11 and 3.12. Production deadline/ledger semantics unchanged.

## [0.16.12] — 2026-10-29

Theme: a telemetry ledger write must never crash its caller. One decorator flip closes the last `serialize` outlier
among the reachability-cache writers, so a contended health-cache write warns-once instead of stalling a commit.

### Reliability — `_persist_health` is best-effort, not fatal (stops a telemetry write from killing its caller)
- `reliability._persist_health` caches the last reachability sweep (one `lane_health` row per resource) so the
  receipt + notifier can surface a red lane for $0 with no fresh sweep. It is pure telemetry, yet it was the lone
  `@serialize_ledger_function` (raises on failure) among its eight sibling reachability-cache writers — the other
  seven are `@best_effort_ledger_function`. Under ledger-writer contention (warm daemon + MCP server + a pre-commit
  hook all hitting the single writer at once) its write raised `LedgerQueryDeadline` uncaught out of the CLI health
  path (`reliability.py:768`) and stalled a commit chain. Fix: flip it to `@best_effort_ledger_function` so a
  contended telemetry write warns-once and returns, never propagating; drop the now-unused `serialize_ledger_function`
  import. Durable spend/money writers are untouched — the two-decorator split (required mutations raise, optional
  bookkeeping is best-effort) is exactly the point, and this write belongs on the best-effort side.
- Guard: `tests/test_optional_writer_dispatch_contract.py` now exercises `_persist_health` alongside the other
  optional writers — a malformed ledger or a dispatch `LedgerQueryDeadline` must warn and return, while a deliberate
  gate stop must still propagate. Proven to FAIL against the old `@serialize_ledger_function` decorator.
- Fixed two pre-existing `tests/test_reliability.py` failures that predated the `_metered_target` dependency-preference
  layer (`model_preflight.configured_specs`): the test neutralized `probe_models` but not that later layer, so the
  derivation blocks saw this install's real configured openai model instead of the catalog-derived default. The test
  now stubs `configured_specs` empty to isolate the derivation path, and adds an assertion covering the
  dependency-preference layer itself so it is guarded too.

## [0.16.11] — 2026-10-29

Theme: fix the nano-USD migration regression that turned CI red (a backfill read mis-routed to the deadline-bounded
cursor while its own write savepoint was open), make the migration one-shot, and parallelize the two pipeline steps
that were still serial. PyPI goes 0.16.9 → 0.16.11, so this wheel also carries 0.16.10's probe-snapshot allowlist.

### Reliability — nano migration reads run writer-owned, and the migration is now one-shot (fixes `LedgerQueryDeadline`)
- 0.16.9's `_initialize_spend_event_nano_schema` runs inside the caller's write savepoint, but its backfill SELECT
  and per-row read-back were routed by `_HomeAlignedLedgerCursor` to the separate managed read cursor with a 5s
  wall-clock deadline. That cursor cannot see the savepoint's uncommitted writes and defers against the in-flight
  writer ("connection busy") until the deadline fires → `LedgerQueryDeadline: Ledger read exceeded wall-clock budget
  5.0 seconds`. It is data-dependent (only when a legacy `spend_events` table actually has rows to backfill), which
  is why it surfaced on the 0.16.10 release gate and left ci.yml red, not in ordinary runs. The calls-table backfill
  (`_backfill_call_observation_nano_columns`) had the identical latent pattern, escaping only because the calls table
  is created fresh with nano columns. Fix: a new `src/spendguard/ledger_schema_migrations.py` wraps both migrations
  with `own_spend_ledger_schema_reads`, which runs their reads directly on the migrating writer via the EXISTING
  `_ledger_owned_read_deadline` mechanism (the 0.16.8 writer-handoff path) — home-alignment still enforced, the 5s
  deadline that protects normal app reads untouched.
- The migration is now ONE-SHOT. Previously the nano init + backfill scan ran on every ledger open, so even a fully
  migrated DB re-scanned `WHERE {nano} IS NULL AND {legacy} IS NOT NULL` on every open. Completion is now recorded
  per-table in a `ledger_schema_migrations` table (separate records for `spend_events` and `calls`, since a
  calls-only DB has no spend table); a completed migration short-circuits to a cheap version check. A pre-gate DB
  already migrated by 0.16.9 (nano columns present + backfilled) is recognized as complete via a single bounded
  `LIMIT 1` pending probe and stamped, without a full re-scan. Populated nano mirrors (including intentional
  differences from their legacy representation) are preserved; partial migrations are repaired without double-count.
  Guards in `tests/test_spend_event_nano_schema_gap.py` (12 cases, incl. both tables reproduce the deadline against
  the old code) and `tests/test_call_observation_nano_dual_representation.py`.

### Pipeline speed — the release gate and the distribute editable path were the last serial steps
- The release workflow's test gate ran `pytest` SERIALLY (~12 min) and re-proved exactly what ci.yml already runs
  sharded + `-n auto` in ~2 min on the same commit. Fixed to `pytest -n auto` (pytest-xdist is already in the `dev`
  extra the gate installs), and the gate's `setup-python` now reuses the pip wheel cache across runs (pip-path parity
  with CI's uv cache). No source or published-artifact change — the build job keeps full build isolation. The release
  gate also now asserts the pushed tag equals `spendguard._version.__version__` before any expensive step, so a
  file↔tag version drift can never publish a mismatched wheel.
- `distribute` converged WHEEL consumers in parallel (`ThreadPoolExecutor`) but reinstalled each editable DEV venv
  SERIALLY in the row-build loop; on a multi-dev-venv fleet that serial `_refresh_editable_install` was the wall-time
  floor while the wheel path beside it was already parallel. Factored the dev-venv convergence into
  `converge_editable_dev_venv_after_live_probe` and run it through a bounded `ThreadPoolExecutor` sized from the same
  `distribution.max_workers`, mirroring the wheel worker; the row-build loop now reads per-venv results. Editable
  convergence also no longer skips when the wheel build errors (dev venvs reinstall from the checkout, not the wheel).
  Guard: `test_distribution_editable_pool_concurrency_and_failure_isolation` (proves pool concurrency + per-venv
  failure isolation).

## [0.16.10] — 2026-10-29

Theme: complete the distribution probe-snapshot leak fix — 0.16.9 (c365037) excluded the configured ledgers but
still copied ledger BACKUP dirs into every probe base.

### Distribution — probe snapshot allowlists policy files (completes 0.16.9's leak fix)
- c365037 excluded the configured `spend.db`/`lane_queue.db` from the isolated probe snapshot, but the `copytree`
  still copied ledger backup directories that live at other paths under `SPENDGUARD_HOME` — `snapshots/`
  (`budget.snapshot_once` recovery copies) and `.reclaim-quarantine-*/` (ledger-reclaim quarantines). Observed on
  this host: after a green-pointer promotion changed the fingerprint, `distribute --check` rebuilt a 7.8G probe base
  because it had copied a 6.4G `.reclaim-quarantine-*/consistent/` (spend.db 4.7G + lane_queue.db 1.4G) wholesale;
  `shutil.copytree` writes real blocks, so each rebuild burned multi-GB of real disk. Fix: `distribution_snapshot_`
  `excluded` is inverted from a denylist to an ALLOWLIST — the probe base retains ONLY the bounded policy files a
  probe needs (`config.json`, the gate flag, the release pointer; file-checked) and excludes everything else at home
  root plus all nested entries, so a newly-named backup kind can never leak in. The installed package lives in the
  probe venv (not `SPENDGUARD_HOME`), so policy+flag+pointer is sufficient to prove the install. Additionally,
  `sweep_stale_distribution_probe_base_builds` now reclaims sibling cached bases (including the TMPDIR cache) whose
  owner is proven dead, and a reused base refreshes its owner marker so it is not swept while live. Guards in
  `tests/test_distribution_probe_disk_leak.py` / `tests/test_distribution_snapshot_cache_guards.py` assert the base
  holds only the allowlisted files and none of the ledgers, queue, recovery snapshot, or an arbitrary seeded backup.

## [0.16.9] — 2026-10-29

Themes: three follow-up fixes completing what 0.16.8 started — the spend_events half of the nano-USD migration,
the distribution-probe disk leak, and a wheel-build hygiene gap that let a removed source reship to the fleet.

### Reliability — spend_events nano columns (completes 0.16.8's nano-USD SSOT)
- 0.16.8 added nano-USD mirror columns and legacy-safe readers, but the `spend_events` table was never migrated
  on existing DBs and two of its readers referenced the nano columns UNCONDITIONALLY. On a pre-migration DB
  `read_spend_aggregates` and `read_represented_call_cell` raised
  `sqlite3.OperationalError: no such column: realtime_usd_nano` → `LedgerReadSchemaError`, which broke
  `spendguard delegate` on this and any un-migrated host. Fix: both readers now probe the available columns and
  use `_prefer_nano_else_legacy_column` with a `COALESCE(<nano>, <legacy>*NANO_USD_PER_USD)` fallback, so they
  return correct values on a legacy DB and prefer nano after migration, and never hard-fail on a missing nano
  column. A new additive `_initialize_spend_event_nano_schema` ALTERs in the missing `*_usd_nano` columns and
  backfills each from its legacy `*_usd` column (shared rounding via `real_usd_to_nano_usd` /
  `assert_nano_total_matches`), invoked on ledger open beside the calls-table init; idempotent, preserves
  already-populated nano. Guards in `tests/test_spend_event_nano_schema_gap.py` (6 cases).

### Distribution — probe-snapshot disk leak
- `distribute` built its isolated probe snapshot by deep-copying the configured ledgers into every per-fingerprint
  base (and into the fingerprint itself), so default-located ledgers (~1.8G + 1.4G here) forced a full multi-GB
  rebuild on every run, and a killed rebuild orphaned `base.building-<pid>` dirs that were never reclaimed (~20G
  recovered after the fix). Fix: `distribution_configured_ledger_paths()` now resolves the effective
  `config.db_path()` and `config.lane_queue_db_path()` (plus `-wal`/`-shm`/`-journal` sidecars) and excludes them
  by path identity regardless of location; the base build writes its owner marker before copytree and
  `sweep_stale_distribution_probe_base_builds` reclaims abandoned builds while preserving live owners. Guards in
  `tests/test_distribution_probe_disk_leak.py` (3 cases).

### Distribution — wheel-build hygiene
- `pip wheel --no-build-isolation` reuses in-place setuptools state, so a file removed from src that still sat in
  a stale `build/lib/` was repackaged into every fleet wheel; `prepare_distribution_checkout`'s cleanliness gate
  (`git status --untracked-files=no`) ignored the untracked `build/`, so the stale leaf slipped through. Observed
  on 0.16.8: 5 converged venvs carried the removed `spendguard/prices.json`. Fix:
  `purge_stale_build_artifacts_in_checkout` removes `<checkout>/build` and root/src `*.egg-info` (regenerable
  only, symlink-guarded) before the build; `--no-build-isolation` is retained. Guard:
  `test_catalog_ssot_distribution_wheel_excludes_stale_removed_leaf` plants a stale build leaf and asserts the
  wheel excludes it while retaining `model_catalog.json`.

## [0.16.8] — 2026-10-28

Themes: an integer nano-USD money SSOT with legacy-safe readers so every cost read is exact and never silently
zero; codex warm-lease reclaim by progress rather than a flat deadline; a ledger read/write concurrency fix so a
cap/receipt read can no longer be refused merely because a write is in flight; and distribution-probe exclusion by
provenance rather than by name.

### Reliability — ledger read/write concurrency
- A budget/cap/flow read no longer raises `LedgerQueryDeadline` just because a PLAIN write transaction is in
  flight on the same thread. `_ledger()` hands a read the thread's writer connection when one is active, and
  `spent_dec` previously refused instantly (`self._conn.in_transaction`) to avoid a reader's interrupt rolling
  back the pending write — which made `budget.exceeded` fail closed and block the gated call (observed blocking
  `spendguard delegate`). `own_spend_ledger_read_scope` now detects a plain pending writer and routes the read
  to the existing separate committed-snapshot reader, so cap/all-time/flow reads return the last-committed
  total instead of refusing. Preserved: deferred-commit bulk scopes still read PENDING spend, a genuinely
  expired/contended read still raises, and the cap still fails closed on a REAL read failure. This was a
  concurrency refusal, NOT read slowness — the countable sum over the full ledger measures ~0.2s. Regression
  tests in `tests/test_ledger_query_deadline.py` reproduce the in-flight-writer case and the deferred-pending
  invariant.

### Distribution & registration
- `distribute` decides snapshot exclusion by spendguard OWNERSHIP, never by name/glob (#243): a top-level
  entry is omitted from the isolated probe snapshot only when it is a configured ledger (by resolved-path
  identity, including `-wal`/`-shm`/`-journal`) or a directory carrying the `.spendguard-ephemeral` marker
  written via `mark_distribution_ephemeral_dir`. Unknown entries are INCLUDED, and an unresolvable configured
  ledger fails loud — replacing the previous `snapshot_excludes` + `fnmatch` name/glob matching.
- Embed resume checkpoints are written into a marker-tagged `embed-checkpoints` directory so probe snapshots
  exclude them by provenance (#244): `embed()` / `embed_batch()` write under `EMBED_CHECKPOINT_DIRNAME` via
  `_embed_checkpoint_dir()` (which marks the dir), `gc_embed_checkpoints` scans the marked dir and drains any
  legacy top-level checkpoints, and the directory is excluded by the #243 ownership rule with no change to
  `distribution.py`.

### Money storage — integer nano-USD SSOT
- Every REAL-dollar amount is now mirrored in an integer `*_nano` twin alongside its legacy TEXT/REAL column, so
  sums are exact (no float drift) while legacy readers keep working. Added the nano-USD SSOT scale, exact
  converters, and a nano↔raw equivalence drift guard; dual-write + backfill mirror `spend_events` amounts,
  `calls.cost` + `input_cost_floor`, the auxiliary REAL amount tables, and `measurements.spend_usd`, each with the
  existing readers unchanged at write time.
- The money readers then cut over to a native integer nano-USD `SUM` on the `SpendLedger` core, in `ledger_read.py`,
  and the last three readers — so aggregates are computed in integer space end-to-end.
- Legacy-safe reads close the migration gap: `read_recorded_call_total`, `intent_spend` (per-intent running cap),
  `_cat_dec` (category aggregate), and `read_cc_spend_overview` now probe the schema and prefer the nano twin,
  `COALESCE`-ing to the legacy column for any NULL-nano / un-backfilled row rather than returning 0 or raising —
  so a read against a pre-migration row yields the correct amount.
- Restored the settlement money-guards that the migration had weakened: `read_recorded_call_total` and
  `intent_spend` now REFUSE (raise `LedgerSettlementIncomplete`, surfaced as a gate refusal) when an incomplete
  provider settlement is in the window, instead of summing a floor-free total that could silently bypass the
  configured cap. Regression coverage in `tests/test_partial_provider_usage.py` and the nano drift guard.

### Codex warm-lease reclaim by progress
- Warm codex leases are reclaimed by PROGRESS rather than a flat 180s deadline, so a lease still making progress
  is not killed mid-flight, and a codex request nested inside a lease is diverted to a tracked cold exec. The
  watchdog contract is explicit: the no-progress branch reports `"no-progress deadline expired"` and the absolute
  backstop branch reports `"absolute backstop expired"`. Covered by `tests/test_codex_pool_admission_bounds.py`
  and `tests/test_broker_ledger_abandonment.py`.

## [0.16.5] — 2026-10-27

Registration / distribution / efficiency hardening. The theme is making the distribution system correctly
built, wired, used, tested, and efficient: consumers now run a pinned wheel (not a shared editable checkout),
every daemon self-heals onto current code without a blocking poll, and the diagnostic/ledger paths that made
attestation time out or bloat were fixed at the source.

### Performance
- `spendguard doctor` / the `distribute --check` host probe no longer recompute overage and residency live on
  the diagnostic path — they serve the cache-only path, so attestation completes well under the probe timeout
  instead of timing out (92s → ~2.9s on the real ledger).
- Ledger: ordered-index coverage for the hot analytic queries (calls, spend_events, decisions).
- Content: retained request/response bodies are losslessly compressed (zlib+base64, legacy-plaintext read kept)
  and `call_content.call_id` is indexed (SCAN → SEARCH). A resumable `spendguard compress-content` backfill
  reclaims existing rows (call_content ~3.4GB → ~0.21GB on this host).

### Distribution & registration
- Complete, eagerly-persisted surface manifest is the single source of truth for `distribute --check`;
  install kind (editable vs wheel) is determined specifically for this distribution, never by a global `.pth`
  scan. `spendguard manifest build|show`.
- Consumers converge onto a **pinned wheel** (`pip install -U --no-index --find-links <local cache>
  llm-spendguard==<version>`), built once locally and reused idempotently with a filename-version cross-check;
  the single development venv stays editable, identified by its editable origin resolving to the canonical
  checkout/repo (never a hardcoded path). Rollback installs a cached prior version (`distribute --version`).
  The shared local-home invariant is unchanged.
- Attestation is install-kind aware (`still_editable`, `wheel_missing`, `wrong_version`,
  `dev_editable_not_green`); `distribute --json` is a single pure JSON document.
- Every long-running supervised daemon self-respawns onto current code (previously only the MCP server). The
  respawn trigger is install-kind aware (editable → green HEAD; wheel → installed version differs from the
  running one; unknown → never) and inspects this process in-process without forking. The blocking
  launchd re-registration poll is removed: a restart is requested and convergence is confirmed by a later
  non-blocking `distribute --check`.
- Fleet supervision discovers the launchd label from the running environment and reaps by verified pid
  identity; `spendguard delegate --collect` handles a scalar JSON result without crashing.

### Tests
- Test runs no longer leak per-test temp homes; a session guard fails the suite on a spendguard-owned temp leak.

## [0.16.4] — 2026-10-27

Supersedes the never-published 0.16.3 (its fixes ship here too). The theme is the ledger-connection
disaster family (B0–B7) plus a fleet convergence + attestation capstone that proves every surface is
on-version and GOVERNED, so an ungoverned host or a leaked ledger handle can no longer pass unseen.

### Added
- **`spendguard distribute` / `distribute --check` — fleet convergence + attestation.** `distribute`
  force-converges every local surface (each consumer venv + framework python, the running MCP daemon
  process, API importers, the host) to the deployed SHA/version and PROVES each on-version AND healthy,
  exiting nonzero on any straggler; `--check` is the verify-only release attestation (same enumeration +
  proof, no mutation) that exits 0 only when the whole fleet is proven green. The daemon proof is a live
  JSON-RPC probe bound to the daemon's OWN ledger (fd sanity included); the host and API proofs require
  the gate is actually enforcing, not merely that `doctor` exited 0. Straggler lists are never truncated.
- **`spendguard health`** — one bounded command for per-lane + per-provider reachability (shared
  `_tool_health`), degrading to named-unhealthy rather than crashing.

### Fixed
- **B0 — serialized ledger connection lifecycle.** A single WAL-safe serialized writer (one owner +
  cross-process flock), a bounded read pool, fd self-heal, deadletter drain, deadline-bounded admission,
  and fork-safe lock reset close the connection-leak class that caused weeks of silent breakage.
- **B1 — two-axis settlement.** Monetary completeness (a known cost never blocks spend) is now independent
  of token completeness: an unknown output-token count persists as NULL and propagates as unknown, never a
  false zero.
- **B2+B3 — durable delegate evidence + exactly-once terminal ledger state.** Every delegate/exec path
  persists partial output before parsing; a single terminal-write seam with authority-ordering means a
  captured exit supersedes an inferential watchdog, with no lost output and an honest persist-failure.
- **B5 — residency index.** `doctor`/`receipt` stop re-scanning the whole transcript corpus; a
  signature-checksum-bound session-membership index rebuilds on any corruption so the warm result always
  equals a full cold scan (no silent residency undercount).
- **B6+B7 — honest process + lane health.** The codex descendant scan no longer logs a traceback for the
  normal end-of-run root exit; per-lane probe/sweep isolation keeps one failing lane a named row while the
  others stay healthy, and a deliberate spend-stop still propagates.
- **Capstone false-green hardening.** Every attestation path that could exit 0 while a real straggler
  existed was closed, each with a load-bearing test: a directory-symlinked venv is now a named gap; a
  denied inventory fails closed; the daemon fd proof binds to the daemon's own ledger home; `--check`
  performs zero filesystem mutation (no import-time state, no gate hydration before the verify-only
  dispatch); a row-processing error is a named gap; host/API health require the gate to be enforcing (the
  running process's own recorded enforcement, not a fresh re-probe); and the aggregation decision,
  enumeration sub-guards, and daemon identity proofs are each individually load-bearing.
- **model=None no longer crashes `provider_for`** — it resolves to the catalog's cheapest chat model.

## [0.16.3] — 2026-10-27

### Fixed
- **The codex-exec approval/sandbox boundary is now a durable, repo-wide invariant.**
  `_run_agentic_codex_exec` no longer combines the sandbox and agentic approval flags rejected by codex-cli;
  `_validate_codex_exec_approval_boundary` rejects any constructed argv containing both, and a repo-wide AST test
  discovers every codex-exec argv construction under `src/spendguard` and enforces the same absence invariant.
- **`spendguard delegate` surfaces its own editable state.** A tracked-dirty or green-pointer-stale spendguard
  checkout now emits a one-line served-vs-green warning from the existing release-status machinery, without
  refusing the delegation.
- **The ungoverned fallback is named honestly.** A failed codex delegation now preserves the underlying error while
  explaining that the governed route is unavailable and raw `codex exec` runs outside spendguard's gate and ledger,
  losing attribution; failed detached jobs record a structured result payload so `collect` reports the reason.
  (#237)

## [0.16.2] — 2026-10-27

### Fixed
- **Codex plan headroom is read through the owned warm-pool channel.** The reader previously launched an app-server
  proxy and dialed a standalone `$CODEX_HOME/ipc/ipc.sock` that the running system never created, because the warm
  stdio pool uses a private transport; every `account/rateLimits/read` therefore reported UNKNOWN, and ccwatch's
  fail-closed digest daemon skipped cycles. Rate-limit reads now use the warm-pool daemon's correlated JSON-RPC
  channel through its owned `codex-daemon.sock`, and the dead proxy path and constants are removed. All unreadable
  outcomes — an unavailable daemon, transport failure, configured `advisor.codex_headroom_read_timeout_s` expiry,
  malformed or empty responses, and missing windows — still return UNKNOWN with a precise named gap, never
  fabricated headroom or fail-open behavior. (#235)

## [0.16.1] — 2026-10-27

### Fixed
- **Interrupted SDK-patch recovery leaves no stale submodules.** When the gate's post-import surface patch is
  interrupted (e.g. KeyboardInterrupt) mid-import, the aborted import previously left the package's already-loaded
  submodules cached in `sys.modules` while the top-level package was removed; the registered retry then re-imported
  the parent without re-executing or rebinding those submodules, so `openai.lib` (and any other submodule) was left
  unbound. Modern `openai` (>=3.3x) dereferences `openai.lib` on the first line of `chat.completions.create()`,
  which surfaced the latent gap as an `AttributeError` in the lazy-SDK enforcement test. Recovery now removes the
  package and every `<package>.`-prefixed submodule before re-raising, so the retry re-imports cleanly. No `openai`
  version pin — the fix works against the current `openai` on Python 3.11 and 3.12. (#231)
- **Offline reconcile reads no longer trip on managed-request dispatch.** The reconcile offline-correction suite was
  intermittently failing CI with `offline correction used managed request dispatch`: a home-aligned ledger
  connection's setup PRAGMAs, and its owned bounded-deadline reads, routed through the managed-request cursor path
  while an owned reconcile-maintenance connection held the class-wide guard that forbids exactly that. Connection
  setup on a `_CountedLedgerConnection` now validates home alignment and runs its PRAGMAs on a raw base cursor, and
  owned-deadline reads execute natively at the home-aligned cursor layer — so no step of a bounded reconcile read
  counts as a managed request. Plain and reconcile-maintenance connections are unchanged. (#233)

## [0.16.0] — 2026-10-24

### Added
- **Operator and periodic orphan reaping.** `spendguard reap-orphans` provides a dry-run-first view of structurally
  marked Codex/Kimi warm servers and can reap only provably dead-owner groups; deploy now installs a bounded-log
  periodic sweep so orphan cleanup still runs when no warm pool is alive. (#177)
- **Self-pacing lane-queue manager.** A periodic owner reclaims expired leases, structurally retires stale work,
  purges retained terminal rows, and conditionally performs one bounded, load-gated drain; the same lifecycle is
  exposed through the dry-run-first `spendguard queue-manage` command. (#178)
- **Durable async-work visibility and safe queue-manager installation.** Retired jobs remain queryable through the
  live queue or archive via CLI and MCP, async submissions return row handles and lookup instructions, and a first
  periodic-job install performs cleanup without executing a pre-existing backlog. (#179)
- **Axis-4 audit closures.** The bootstrap dry-run conservation claim now has a spend-sensitive negative control,
  and bakeoff call rows persist requested/served model, resolved lane, and redirect provenance without overwriting
  evidence already recorded. (#182)
- **Self-registering interpreter fleet and complete deploy verification.** Every enforcing interpreter registers in
  the fleet database; doctor exposes discovered registration escapes; and deploy discovers, reconciles, and then
  verifies those escapes alongside every already-registered interpreter against code, metadata, and catalog identity.
  Deploy cannot succeed while an in-scope host installation remains escaped, stale, or unreachable. (#183)
- **Fleet deregistration and identity-based freshness.** Operators can idempotently forget an exact interpreter
  path, while current non-editable user installs can verify fresh without weakening rejection of shadowed, absent,
  foreign, or mismatched installations. (#184)

### Changed
- **SQLite concurrency posture is now measurement-proven.** Cross-process stress through the configured maximum
  waiter count produced no busy/locked failures or lost writes, establishing that the existing WAL, busy-timeout,
  and synchronous settings hold without adding a single-writer serializer. (#187)

### Fixed
- **Per-file test temp isolation.** The deploy gate and test runner give each test file its own `TMPDIR` and clean it
  up, eliminating cross-test shared-temp races while preserving startup-time spendguard-home isolation. (#174)
- **Correct MCP notification response.** The warm HTTP MCP daemon returns `202 Accepted` with an empty body for
  JSON-RPC notifications, preventing clients from parsing a zero-byte `200` response as JSON and reconnecting in a
  loop. (#175)
- **Offline tokenizer cache and AF_UNIX capacity under isolated temp roots.** Gate children preserve an inherited
  Tiktoken cache (or use the ambient cache), create short scratch paths, and validate that the longest broker socket
  remains within Darwin's path limit. (#176)
- **Actionable consumer-install and broker-attach diagnosis.** Deploy refreshes stale registered editable installs,
  doctor fails loudly on unresolved skew, and broker attach/import or protocol failures are distinguished from an
  unreachable socket with the actual runtime and checkout evidence. (#181)
- **Path-injected user gates verify fresh.** Fleet probing now treats an absent distribution as an explicit outcome
  and verifies a managed source-injected interpreter from code and catalog identity, without attempting a PEP 668-
  incompatible pip refresh or accepting a foreign checkout. (#185)
- **Owned scratch-file lifecycles.** Production batch envelopes, scripts, fixture bridges, and subprocess test homes
  now use scoped or explicit owners so every repository-created `mkdtemp`/`mkstemp` artifact is reaped on success and
  failure paths. (#186)
- **Fail-closed SQLite confinement and singleton locking.** Isolated tests reject database opens outside authorized
  scratch/import roots (with an exact coverage-data exemption), and an unavailable lock primitive or lockfile now
  refuses the protected operation instead of admitting multiple owners. (#187)
- **Lane-queue writes fail loudly.** `enqueue_many` and `lease` propagate guard, lock, and programming failures;
  only genuine transient SQLite operational errors degrade to an empty result, with an explicit diagnostic. (#188)

## [0.15.0] — 2026-10-22

### Added
- **Dedicated launchd-supervised Codex broker owner.** spendguard is now the sole owner of the host-wide Codex
  broker socket/pool via a `com.spendguard.codex-broker-owner` launchd job (RunAtLoad + KeepAlive). Consumers are
  structurally barred from owning: `_become_owner_if_available()` grants ownership only on an exact
  PID+create_time marker match, so a consumer facade attaches (or requests the owner's startup) and never builds an
  incidental pool that is later orphaned — the dominant cause of the intermittent "codex broker unavailable" wedge.
  On a non-launchd platform the prior shared in-process single-owner model is preserved (a host may build/share the
  one local warm daemon under the role lock). No ungoverned fallback: an unreachable owner returns a refusal, never
  a silent uncounted local pool. `fleet.restart_stale(apply=True)` installs + kickstarts the owner, so
  `spendguard deploy` brings it up. (#172)
- **Protected-lane leak tripwire** — the hourly leak-detection script that was referenced but never existed; its
  exit codes now distinguish a real leak from inconclusive, closing a silently-unmonitored lane. (#170)

### Changed
- **`spendguard deploy` is now bulletproof.** Self-heals editable-install drift before gating
  (`pip install -e . --no-cache-dir`, fails closed if drift remains); `--no-cache-dir` on every deploy-time
  editable reinstall; a hermetic gate with a child-only tmp `SPENDGUARD_HOME` so ambient local state (a live
  `~/.spendguard`, running daemons, a busy WAL) cannot cause a false gate failure; and a loud terminal verdict on
  every exit path (🟢 DEPLOY SUCCEEDED — promoted &lt;sha&gt; / 🔴 DEPLOY FAILED — &lt;reason&gt; (pointer NOT
  advanced)). (#171)

### Fixed
- **Authoritative Codex-logout banner.** Lane auth is read fresh (uncached, `ttl=0`) and a logout is surfaced only
  on the checker's exact `authed is False`; a stale cached verdict can no longer cry "codex lane LOGGED OUT" while
  Codex is logged in. `lanes.lane_auth_status` gains a `use_cache` parameter. (#171)
- **`no_metered_fallback` honored on the strict-schema→enforce reroute** — a strict-schema call that pins a lane and
  forbids metered fallback is no longer silently rerouted to a metered path. (#168)
- **Recycle-proof fleet identity.** Stale-daemon detection keys on (pid, create_time), so a recycled pid is never
  mistaken for a live daemon (no false STALE) and a recycled pid is never kickstarted. (#169)

### Tests / Reliability
- Proof that an abandoned request-path ledger scan cannot starve the next pool lease or ledger read; per-platform
  broker-owner invariants (macOS dedicated-owner attach-only vs non-launchd shared-owner fallback) are both
  asserted offline. (#172)

## [0.14.0] — 2026-10-22

### Added
- **Cross-session orphan reaper for leaked Codex warm app-servers.** When a pool's host process dies by
  SIGKILL/crash (bypassing `atexit`), the app-servers it spawned are orphaned and nothing reclaimed them. The warm
  daemon now stamps an owner marker (pid + process `create_time` + lane) on each server's env at spawn, and
  `reap_orphaned_warm_servers()` reaps ONLY marker-carrying servers whose owner is provably dead (a gone pid, or a
  recycled pid whose `create_time` no longer matches). Selection is structural — never a command-line guess — so a
  live pool's servers and the user's own codex/kimi processes are never touched; unknown/unreadable identity is
  never conflated with dead (can only under-reap). The Codex pool runs it at startup and on every health tick. (#166)
- Capacity-derived hooks admission ceiling, replacing the previously frozen limit. (#164)
- Floating `g-flash` alias that tracks the latest Gemini Flash base model. (#153)

### Changed
- **Codex warm-daemon pool default raised to 20**, fleet-wide via `config.CODEX_POOL_SIZE_DEFAULT`; an explicit
  `advisor.codex_daemon_pool_size` / `SPENDGUARD_CODEX_DAEMON_POOL_SIZE` still wins per host. (#166, building on #150)
- **Ledger read row-cap now resolves at request-build time** from one live global instead of freezing into
  dataclass/arg defaults at import, so the reconcile-containment gate test is fast regardless of import order;
  production behavior is unchanged (the cap is never rebound at runtime). (#166)
- Price catalog collapsed to a single in-memory-derived SSOT with an enforcement guard. (#149)

### Fixed
- Honest 3-state lane headroom with Kimi/Zai readers — no false "no quota API". (#156)
- Require execution evidence before a Codex delegation is counted successful. (#152)
- Request-path ledger reads self-bound and release their transaction, ending a WAL-pin choke. (#151)

### Performance / CI
- Deploy gate parallelized and timing-sharded (≈398s → ≈101s; CI ≈6m → ≈2.5m), with per-file durations self-recorded
  and calibrated to measured runner compute; untimed tests weighted at the median without crashing sharding. (#154,
  #155, #160, #162, #165)
- `import spendguard` reduced from ≈3.2s to ≈2ms via lazy SDK patching; offline tests fail fast (no SDK retry backoff
  or lane-recovery sleeps); gate test-isolation made hermetic by construction; accidental real I/O removed from gate
  tests. (#157, #158, #161, #163)

## [0.13.0] — 2026-10-20

### Added
- Subscription-plan quota governance across lane fan-outs, with cached quota snapshots for single-call admission.
- Host-wide Codex app-server broker and parallel warm worker pool, including leased-turn watchdogs, isolated
  worker recycling, bounded admission waits, and authentication failover.
- Realized executor/lane routing surfaces through the API, MCP, and CLI; bounded ledger connection pooling,
  consumer read surfaces, and fail-closed reclamation.
- Consumer editable-install refresh and native Codex spawn/residency hook support.
- **Caller-supplied wall-clock query deadline on ledger budget reads.** `spent_since` / `spent_by_job` /
  `spent_all_time` / `spent_dec` accept a progress-bounded deadline (a SQLite progress handler fires on a monotonic
  wall-clock, removed in `finally`), surfaced from the budget entrypoint with a named `LEDGER_QUERY_DEADLINE_S`
  config default (legacy `None` = unbounded) and `LEDGER_QUERY_PROGRESS_VM_INSTRUCTIONS` granularity. A hit raises a
  typed `LedgerQueryDeadline` — never a silently-partial result — treated fail-closed (deadline-exceeded budget check
  = over-budget/refuse); writes, OUTCOME marking and exactly-once are untouched (the deadline is read-only). The
  thread-local counted-ledger handle is recovered/evicted after an interrupt. (#142)

### Fixed
- Hardened quota-aware routing, scheduler admission, governance fail-closed paths, lane queue result handling,
  and post-dedup realtime/agentic demand handling.
- Corrected lane-value reporting, metered fallback disclosure on receipts, budget-mode disclosure in doctor,
  and internal classification output-budget handling.
- Verified install-hook enforcement against the interpreter's actual package directory; sanitized ledger sync
  rows and corrected Claude Code cache-creation billing through the pricing source of truth.
- Isolated offline test fixtures and chaos scenarios to prevent cross-test state and work loss.
- **Warm-daemon request-path wedge (P0).** A consumer's request-path spend/budget aggregate ran an uncancellable
  whole-ledger SQLite scan over the multi-GB ledger; when the caller abandoned (rather than cancelled) its worker,
  abandoned scans accumulated until the executor was exhausted (HTTP-000 wedge). The new read deadline bounds every
  budget aggregate so an over-long scan fails fast and fail-closed instead of wedging. (#142)
- **Reconcile estimate-stage membership.** Typed realtime/meta/subscription rows carrying a NULL batch amount, and
  legacy untyped rows, are filtered correctly so they no longer poison the per-provider/model reconcile aggregate;
  unpriced rows are preserved (never dropped). (#141)
- **Reconciliation gap-row provider ownership.** Settled/gap rows now carry provider ownership (SSOT = the existing
  `spend_events.provider` column), with a snapshotted, `BEGIN IMMEDIATE`, idempotent legacy migration that derives
  each row's owner from its own evidence (a strict `provider:YYYY-MM` invoice, else the `pricing.PROVIDERS` catalog)
  and leaves ambiguous rows as explicit named gaps — never guessed; the gap-rebuild refuses only when genuinely
  unowned rows remain. (#144)
- **Receipt residency-axis containment.** The receipt's residency display routed through a second uncontained
  whole-ledger read (distinct from the one #139 fixed) that tripped `DEFAULT_LEDGER_READ_ROW_CAP` on a large ledger;
  it now reuses the streamed residency totals, so the figures are complete — bounded by containment, not a row cap. (#145)
- **Test-ledger home isolation.** Synthetic test rows could reach the real `~/.spendguard` ledger when a fixture
  changed `SPENDGUARD_HOME` *after* the startup hook had cached the default home; writes aimed back at the stale
  default home after an explicit redirect are now refused with a typed `LedgerHomeIsolationError` across every write
  path (calls, default/explicit ledger, pooled handle, retained cursor, `executemany`/`executescript`, `commit`,
  context exit), decided by structural home identity — never by model-name matching. (#143)

### Changed
- Consolidated configuration/state paths and established the symbol naming registry.
- CI now targets Python 3.11 and newer, matching package metadata; refreshed GitHub Actions dependencies,
  including the pinned PyPI trusted-publishing action.

### Performance
- **Ledger home-isolation check made O(1) per operation.** The per-operation home-alignment guard caches the
  resolved live/default/request home identities (cache key includes live HOME, default, request, tilde and cwd, so a
  redirect invalidates it), keeping the isolation decision byte-identical while removing the dominant per-row
  `Path.resolve` cost (the reconcile-read containment test: 134.3s → ~98s). (#143)

### Known limitations
- **Output-token (`max_tokens`) right-sizing is advisory, not automatic.** The receipt surfaces calls that ended at
  `max_tokens`/length with the measured p99 bound and a per-class `spendguard maxtokens <sig>` remediation, and
  `gate.autotune=apply` raises a cap the caller already set below the model's published maximum — but spendguard does
  not auto-size an *absent* cap (where no cap was sent, there is nothing to tune). Set caps per call class from the
  surfaced measurement. (recommendation; not a code change in this release)

## [0.12.22] — 2026-10-16

### Fixed
- **Recurring false "codex lane LOGGED OUT (re-login)" banner — root-caused and fixed.** The banner was a false
  positive: codex authenticates on a ~10-day `access_token` and `codex exec` / `login status` keep returning rc=0 even
  with the hourly `id_token` long expired, so the lane is never actually logged out. `reliability.note_lane_auth_down`
  alarmed on the *first* transient auth-status miss, and that miss is a race — under concurrent fan-outs codex's
  periodic `auth.json` refresh-rewrite leaves the file momentarily unreadable, so a concurrent lane check reads a false
  logout. **F2:** `note_lane_auth_down` now alarms only on a *sustained* logout (the row was already an unresolved
  `event-auth` down and reported logged-out again with no success clearing it between), reusing `note_lane_down`'s
  proven shared-row state-read anti-flap rule; a lone blip is recorded but not alarmed. `sustained_only=False` lets an
  authoritative sweep notify on first detection. **F1:** a durable `fell_reason` column on `calls`, stamped with the
  lane's own classified miss reason at the fallover site — the metered twin succeeds so `provider_error` is NULL, so
  the lane's reason was previously discarded; the fallover is now self-diagnosing. Guards:
  `test_lane_auth_sustained_guard.py`, `test_fell_from_ledger.py`. (A host-wide `codex app-server` singleton — F3 — is
  tracked separately; it needs a new IPC broker.) (#83)
- **Four cost/routing defects closed, each with an enforcing guard.** From the 2026-10-16 defect sweep. (#80)

### Changed
- **`model=None` resolution made explicit and safe.** An unnamed call resolves to the cheapest priced chat model
  (metered-capable by construction, so $0 lane CLIs are excluded and `metered_only` is honoured); only an unnamed
  *measurement* is refused (`ModelSelectionContractRefused`). No hardcoded model id. (#82)

### Performance
- **Lazy CLI startup.** `--help` and every subcommand `--help` resolve before package hydration, gate install, SDK
  imports, and ledger access; cold `--help` / `scan` / `doctor` no longer pay the heavy startup. `import spendguard`
  still eagerly installs the gate. (#81)

### Added
- **Honest per-row catalog provenance (client half).** Curated model records accept source-owned `as_of` dates for
  the last tracked price/capability change; one change-aware writer keeps no-op, untouched, and editorial-only dates
  stable. Capability sync reports changed vs observed/no-op rows, overlay sync preserves server dates, and a gated,
  dry-run-first Git-history migration proposes bootstrap dates. Cache `_fetched`, generator time, and server ingest
  time remain separate. Until the reviewed bootstrap is published, unresolved rows stay explicitly unknown legacy
  rows rather than receiving a fabricated current date. The public read path is the anonymous `/catalog` page and
  `/api/public/catalog`; local standalone operation and optional SaaS telemetry remain separate.

## [0.12.21] — 2026-10-15

### Added
- **Weekly cap-guard.** Fast offline PreToolUse check that catches plan-cap spawn leaks before they bill. (#76)

### Changed
- **Lane→metered crosswalk consolidated into the catalog SSOT.** The model catalog is now the single authoring source
  for the static lane→metered crosswalk; runtime only adds the live dated-alias upgrade and the Gemini reasoning
  parameter. A lane model must be catalogued; an uncatalogued lane model is now refused. (#75)
- **Truthful caller-facing routing/cost docs and docstrings.** Documentation only; no behavior change. (#77)
- **Best-value model-pick verdict cache persists across interpreters.** A durable L2 store behind the existing
  in-process `_verdict_cache`, keyed by `(intent, quality_target, evidence_fingerprint)`, prevents a fresh-interpreter
  hook from re-paying the advisor ranker on every call; bounded retention prunes stale-fingerprint rows. No new paid
  LLM call. (#78)

### Fixed
- **Three pre-existing test failures.** Added a real WHERE clause and `idx_gatecalls_truncated_model` on
  `gate_calls(truncated, model)` for the truncation-remedy path, AST-based SQL extraction in the SQL index audit, and
  scoped recovery-ladder test isolation. (#74)

## [0.12.20] — 2026-10-15

### Changed
- **Structured-output routing is capability-aware — callers no longer set `metered_only=True` for strict schemas.**
  A strict (`needs_enforcement`) schema picked for a prompt-only lane whose vendor is strict-capable (anthropic/openai)
  now proactively routes to that vendor's strict metered path — vendor preserved — instead of churning on the lane and
  then reactively falling back. Compat vendors (zai/moonshot/deepseek/gemini), which have no strict meter, keep the $0
  lane with `json_object` + local validation and are never silently swapped; a vendor-pinned miss records an honest
  coverage miss. `schema_capability` is one SSOT read by both `json_schema_request` and the router so they cannot
  drift. (#72)

### Added
- **Lenient-JSON lane-side corrective re-ask.** A lenient-schema lane reply that fails local validation (off-shape or
  unparseable JSON) now gets one same-lane corrective re-ask — the whole prompt and schema re-sent — before any
  metered failover. The count is config (`recovery_setting("lane_json_reask", 1)`); `0` preserves the prior behavior
  exactly. The attempt is recorded (a `json_reask` rung), never a silent retry. (#72)
- **Fault-injection chaos tier extended to the EXACTLY-ONCE and NEVER-LOSE-WORK P0 guarantees**, mutation-proven to go
  red when the guarantee breaks. (#70)
- **`scripts/reap_leaked_mcp_servers.py`** — a backstop reaper for leaked stdio MCP-server strays: exact kernel-argv
  identity match, launchd-PID protection, keep-newest / min-age holds, fail-closed on an unreadable config. (#71)

## [0.12.18] — 2026-10-10

### Fixed
- **Shedding a capped/shed-from plan is now availability-based and provider-agnostic — no learning-gate, no bandaid.**
  `plan_admission.decide()` only redirected a capped plan's SUBSTITUTABLE call to a *pre-confirmed* substitute, so an
  **unproven** intent on a capped plan **errored** ("no confirmed READY substitute"); and `_ready()` excluded every
  lane whose CLI has no status probe (gemini/zai/kimi read `auth='unknown'`), leaving only codex able to absorb a shed
  (measured 2026-10-10 under claude-code paid overage). The proper fix:
  - `_ready()` is **optimistic**: `'ok'` AND `'unknown'` are try-able; only a confirmed-down / missing / unreadable
    lane is excluded (an unknown lane that is actually down fails over via the reactive ladder).
  - `decide()` prefers a proven substitute, but with none it **serves the call on the best ready ALTERNATIVE lane**
    (shared `_best_ready_alt_lane`, the same availability core `ready_meta_model` uses, ranked by headroom/least-loaded)
    rather than refusing. It refuses ONLY when nothing ready can serve. Config-gated by
    `plan_admission.availability_fallback` (default on).
  - `advisor.shed_lanes` — **proactively** shed off ANY provider (listed lane treated as at-risk even when not capped,
    to preserve its quota). A proactively-shed lane with no ready alternative **keeps** serving (it is available —
    shedding is a preference, not exhaustion); a truly capped lane refuses.
  Pinned / `no_substitution` / measurement calls never reach `decide()` (the `not _caller_model_pin` gate in
  `adapters.call`), so the exact-model contract is unchanged. Guarded by `tests/test_shed_availability_routing.py`.

## [0.12.17] — 2026-10-10

### Added
- **Update propagation — every long-lived spendguard consumer gets onto the latest code.** A long-lived process loads
  spendguard once at startup and runs that code until it restarts; a later `pip install` / PyPI release / green-pointer
  promotion does NOT touch it (measured 2026-10-10: pre-fix 7thsense daemons false-fired the codex "LOGGED OUT" toast
  for DAYS after the fix shipped, because they had loaded the old `codex_exec` at startup — the real reason "fixed"
  bugs kept recurring). New `fleet.py` registry built on `release.served_sha()` (the EXACT commit a process imported,
  not a start-time guess):
  - `fleet.register_consumer()` — each process self-registers (pid, version, served_sha, cmdline) on its first LLM
    call (wired into `adapters.call`) and from daemon entrypoints; once per process, never raises.
  - `fleet.running_consumers()` — the live fleet, each flagged STALE when its served_sha != the green pointer; dead
    pids pruned on read.
  - `fleet.restart_stale()` — `launchctl kickstart -k` the stale launchd-MANAGED consumers (they respawn onto latest);
    an unsupervised stale process is WARNed, never killed.
  - `spendguard deploy` now calls `restart_stale(apply=True)` after promoting (so one deploy reloads the whole estate,
    not just the self-respawning MCP fleet); `spendguard fleet [--restart] [--json]` shows/acts on it; and
    `release.exit_if_stale()` lets any daemon self-exit→respawn (generalises the MCP fleet's auto-respawn).
  Guarded by `tests/test_fleet_update_propagation.py`.

## [0.12.16] — 2026-10-10

### Fixed
- **Storm coalescer no longer chokes large replies into NO-REPLY.** `storm_route` sized the realtime executor's per-call
  timeout from the 30s urgency HORIZON, so a reply that legitimately took longer was killed, rerouted to batch, and came
  back `text=None` (measured 2026-10-10 — a graph-vs-text bakeoff's text arm hit NO-REPLY on exactly its large replies).
  The horizon sizes realtime CAPACITY, not a per-call reply deadline; the executor now gets `timeout_s=None` so
  `adapters.call` derives the real per-prompt, output-budget-aware deadline from `deadline_for` (which sizes up for a
  large expected reply).
- **A coalescer error is no longer returned as a COMPLETED call.** `adapters.call` returned every non-None routed result
  early, bypassing failure-ledger recording — a NO-REPLY (`text=None`/error) looked like a completed (empty) call and was
  recorded nowhere. Now a routed SUCCESS returns home; a routed ERROR is recorded as a `disposition='failed'` outcome and
  returned as the failure it is — never re-run (double-spend-safe: the coalescer already billed), never counted as
  completed. (The two original "cannot-tell" review flags — `bulk_delegate` metered-on-saturation and `vendor_call`
  persistent-401-retried — were audited and are NOT bugs: saturation returns an unbilled miss, and 401 is classified
  permanent `PAYLOAD_REJECTED`.) Guarded by `tests/test_storm_coalescer_timeout_and_failure.py`.
- **Content-addressed dedup is now enforced at the DRAIN (consumer side), not only at enqueue.** The 0.12.15 dedup
  only fired when the ENQUEUING process ran 0.12.15; measured 2026-10-10, the live enqueuers were long-lived
  pre-0.12.15 processes in other venvs (honestreview, 7thsense) still inserting NULL-fingerprint rows that bypassed
  it — 371 pending rows, all NULL-fp, 11 already duplicating a done result. New `lane_queue.dedup_pending_against_done()`
  (1) BACKFILLS a NULL-fingerprint row's fingerprint from its OWN stored columns (intent/task/system/reasoning) and
  (2) SETTLES any pending row whose fingerprint already has a completed result FROM that result ($0, `content-addressed-dedup`,
  billed=0) instead of re-executing it. The drain calls it before leasing, throttled (`advisor.queue_dedup_interval_s`,
  default 60s), so re-buy is prevented regardless of the enqueuer's version — un-regressable at the point of spend.
  `lease` also claims at most ONE row per fingerprint, leaving same-fingerprint twins pending to be coalesced from the
  leased row's result ($0) — closing the residual same-batch re-buy for pending-pending duplicates that have no done
  result yet. The fingerprint is `SHA-256(intent, task, system, reasoning)` — verified to be exactly the content the
  drain sends to `bulk_delegate` (the full task + system + reasoning), with `intent` kept because it selects the model
  via routing, so a coalesce can never return a wrong answer. Guarded by `tests/test_queue_dedup_consumer_side.py`.

## [0.12.15] — 2026-10-09

### Added
- **Content-addressed queue dedup — the lane_queue never re-buys work it already has.** `enqueue`/`enqueue_many` now
  carry a `fingerprint` = SHA-256 of the result-determining inputs (intent, task, system, reasoning) and, by default
  (`dedup=True`), COALESCE an identical task onto an existing non-failed row instead of inserting a re-execution —
  preferring a DONE row (its result is reused for $0) over an in-flight pending/leased one; duplicates within one
  `enqueue_many` call coalesce too. `settle` then coalesces every other PENDING row of the same fingerprint from the
  result ($0), closing the concurrent-enqueue race and draining any pre-existing duplicates. A caller that wants
  independent repeats passes `dedup=False`; a FAILED row is never coalesced onto (new work gets a fresh attempt).
  Motivated by a measured ~20× content-duplicate backlog (one intent: 4,698 metered calls for ~239 unique tasks,
  2026-10-09) that, undeduped, would have re-executed finished work on drain. New index `lane_queue_fingerprint`.
  Guarded by `tests/test_queue_content_addressed_dedup.py`.

## [0.12.14] — 2026-10-09

### Fixed
- **lane_queue moved OUT of the spend.db money ledger into its own database.** Measured 2026-10-08, the lane_queue
  table was 2.76GB = 63% of a 4.4GB ledger; the drain's `purge()` ran every cycle inside `BEGIN IMMEDIATE` (exclusive
  ledger lock) with no index on `updated_ts`, scanning all 137k terminal rows — producing ~4-min 100%+ CPU drains, a
  1.3GB WAL that never checkpointed, 3.3→4.4GB ledger growth, a 21GB snapshot dir (each snapshot 63% queue), and tool
  calls stalling on the lock. The queue now uses `config.lane_queue_db_path()` (`~/.spendguard/lane_queue.db`);
  `config.pooled_ledger_conn`/`fresh_ledger_conn`/`ledger_op` take an optional `path`. `spendguard lanes
  --migrate-queue-db` moves live rows + drops the old table (reclaims ~2.7GB).
- **Drain purge is bounded + decoupled.** New `(state, updated_ts)` index; chunked set-wise delete (short txns that
  release the lock, bounded memory); `purge_due()` runs purge at most hourly (`advisor.queue_purge_min_interval_s`)
  instead of every drain cycle.
- **WAL no longer grows unbounded.** `journal_size_limit=64MB` added to `tune_ledger_connection`, so a checkpoint
  truncates the `-wal` file instead of leaving it at its high-water mark.
- **Drain non-overlap.** The drain takes a non-blocking single-instance `fcntl` lock; a second drain is refused rather
  than run concurrently.
- **codex lane false "LOGGED OUT" toast closed for the ABSENT-file case.** `codex_exec.auth_status` treated a
  momentarily-absent `~/.codex/auth.json` as a confirmed logout, firing the macOS toast under heavy concurrent codex
  use and at the hourly token refresh (the CLI rewrites auth.json non-atomically) while the token was in fact valid
  for days (measured 2026-10-09; ledger showed codex serving 1458 calls/$0 that day, ~$0.10 real fallback). An absent
  OR unreadable auth.json is now CONFIRMED over a short bounded window (`_ABSENT_CONFIRM_TRIES`); only a persistently
  absent file or a present-but-expired token is a real logout. The earlier `margin=0` fix only covered the unreadable
  case. Guarded by `tests/test_codex_auth_absent_flicker.py`.
- **`spendguard deploy` is single-instance.** Generalised the drain's lock into reusable
  `config.single_instance_lock(name)` (non-blocking cross-process count-1 semaphore via `flock`, released on fd close
  so a crash leaves no stale lock); the deploy command holds it across the whole gate+promote. Two concurrent gates
  each spawned a full `chunked_suite` and starved each other's CPU, flaking the receipt/timeout-sensitive tests
  (measured 2026-10-09); a second invocation now fails fast with a clear message instead of piling on.
- **Log spam.** The operator lane summary + fallback/eligibility alerts are suppressed in `--drain` (daemon) mode, and
  the best-value advisory routes through `warn_once` (it had written a 15MB `lane-drain.log`).
- **`lane_queue_archive.jsonl` is bounded** (rotated past `advisor.queue_archive_max_mb`, default 64MB; was 820MB).
- **`.corrupt` quarantine copies bounded** (`safety.corrupt_keep`, default 3 per base file; 142 had accumulated), and
  **`config.update_json` stages each write in a unique per-writer tmp file** — the shared `<name>.tmp` let concurrent
  processes interleave and promote torn JSON, the root cause of the 140 `resource_state` corruptions.
- **Embed resume-checkpoint dir bounded** (`gc_embed_checkpoints`, age + total-GB; 19.65GB had accumulated).
- **Ledger snapshots throttled** to one/day (`safety.snapshot_min_interval_hours`), `safety.snapshot_keep` 4→2.
- **Evidence-truncation fixes**: `estimate_literals` sends the whole enclosing function to the price adjudicator;
  `conv.classify_evidence` / `attribution` and `realtime_find_batch` send whole chunks packed by budget, not a head cut.

## [0.12.13] — 2026-10-07

### Added
- **Plan-axis admission — a $0 subscription call is now governable.** Billed-$ caps (`caps.intent_caps`,
  `caps.llm.daily`, caller `*_SESSION_USD`) are structurally blind to plan burn because a plan-lane call books $0, so
  a capped plan could drain unchecked (measured: 139 `claude-code` calls / 12.3M input tok / `$0.0000`, `deferred:
  0`). New `plan_admission.decide()` governs plan burn in its OWN axis (plan quota / paid-overage), NOT dollars: a
  labelled, UNPINNED `adapters.call` whose plan lane is capped or on paid overage is redirected to a pre-confirmed
  READY substitute lane, or REFUSED (`PlanAdmissionRefused`) when none is ready — never failing open onto the
  exhausted plan. Caller pins (`no_substitution` / `metered_only` / `measurement`) bypass admission entirely — the
  hard substitution contract is unchanged. Threshold is config (`plan_admission.remaining_pct` /
  `SPENDGUARD_PLAN_ADMISSION_REMAINING_PCT`). `spendguard doctor` and `receipt` surface the plan axis as a
  first-class risk line, kept separate from billed dollars.

### Fixed
- **A redirected call now records WHY.** Lane/model redirects wrote `fell_from=NULL`, `retry_of=NULL` and were
  indistinguishable from a genuine request for the served model — the reason a 48h substitution drift was invisible.
  The calls ledger gains `requested_model` / `served_model` / `resolved_lane` / `redirect_reason` (additive columns,
  not overloading `fell_from`), populated for bandit / load-balance / fallback-ladder / lane-unavailable / tier-
  mapping / plan-admission redirects. Caller attribution now walks PAST the worker-thread trampoline
  (`thread.py`/`threading.py`/`concurrent.futures`) to the real originating frame, so a burst is attributable to the
  code that caused it rather than `thread.py:run`. Guard: `tests/test_plan_admission_and_redirect_provenance.py`.
- **Codex lane auth uses the token's own exp as authoritative** (carried from `55b8459`): a non-zero `codex login
  status` while the on-disk token is unexpired is a transient (a status subprocess racing a token refresh), not a
  logout, so it no longer fires a false "re-login" banner on a valid token.
- **An un-honorable effort pin AUTOTRANSLATES instead of crashing the call.** Guardrail A used to `raise
  EffortNotHonored` when a caller pinned a model (`no_substitution`) that cannot express the requested `reasoning`
  (e.g. `minimal` on a model whose floor is `none`). That refusal crashed every commit's honestreview precommit
  review once a plan hit paid overage and `advisor_model` resolved to such a model. spendguard now floors the effort
  to the model's supported value, records the mismatch loudly (`note_unhonored_effort` + the ledger's real-effort
  row + guardrail-D's dollar cap — the doctrine's "never silent" requirement), and PROCEEDS. A measurement that needs
  exact effort reads requested!=applied and discards. Internal confinement pins already floored; a direct
  `no_substitution`/`metered_only` now floors the same way (path-independent).

## [0.12.12] — 2026-10-07

### Fixed
- **Codex lane flapped to a false "logged out" banner under process contention.** A single non-zero
  `codex login status` (many codex spawns racing on the auth/refresh file) was reported as a confirmed logout,
  firing a persistent "re-login" banner that re-notified every 30 min until a successful call cleared it — while the
  ChatGPT plan token was in fact valid. Now `codex_exec.auth_status` CONFIRMS a non-zero exit with one re-check
  before reporting `authed=False` (a real logout stays non-zero on both; a transient recovers; `None` still on
  timeout/exception), and `lanes.lane_auth_status` clears a stale `event-auth` banner the moment it observes
  `authed=True`, so a re-login (or any positive re-check) self-heals on the spot rather than only on a later served
  call. This keeps the $0 codex lane usable instead of falling back to the metered API on a phantom logout.
- **The deployed-posture check in the consensus-panel test treated "no live config" as a failure**, reddening
  release CI on keyless runners while passing locally; absence of a deployed `~/.spendguard/config.json` is now a
  genuine n/a (the code behaviour checks still gate; the deployed checks still fire where a config exists).

## [0.12.11] — 2026-10-07

### Fixed
- **Warm codex lane hung 45s on every turn, so no codex call ever succeeded.** The warm `codex app-server` turn
  waiter keyed on a `(thread_id, turn_id)` that a tiny turn's `item/completed` notification can reach BEFORE the
  `turn/start` response that reveals the turn id — so the completion was dropped (no waiter installed yet) and the
  turn waited out `CALL_TIMEOUT_S`. Racing notifications are now retained in `_pending_turn_notifications` and
  replayed the moment correlation exists (`_correlate_turn_waiter`). A headless app-server also no longer boots the
  user's 8 MCP servers on the thread (`-c orchestrator.mcp.enabled=false`). A consequence: a "codex lane logged out"
  health banner self-heals again — it clears only on a *successful* codex call, which the hang had been preventing.
- **Bandit denylist drift silently unprotected a cross-vendor consensus panel.** An external writer could replace
  `advisor.bandit_denylist` without updating `advisor.bandit_denylist_sources`, dropping a source-credited pin. The
  reader now self-heals: `_effective_bandit_denylist()` is the UNION of the list and the sources-map keys, so every
  source-credited pin stays effective regardless of drift. `register_critical` remains the writer; the empty-list
  optout default is preserved.
- **Receipt invented `0%/0%` cache axes when a scope had no cache-token data.** `_cache_split_line` now gates on
  actual cache-read/cache-write token evidence and states "no measured token data for this scope" instead of
  rendering a measured-looking zero. (Recording was already wired end-to-end: `adapters._call_once` →
  `cache_read_tok`/`cache_write_tok` ledger columns → `budget.input_cache_split`.)
- **Compaction nudge fired every turn and claimed a false "~1x cheaper" saving.** The Stop-hook nudge now fires once
  per threshold crossing (debounced, re-firing only after context grows materially), and the unsupported savings
  multiplier is gone — it reads `⚠ NNNK tok/turn · /compact (guided)`.
- **PreCompact hook emitted a schema-invalid payload** (`hookSpecificOutput` is not allowed on PreCompact). It now
  emits only `{"suppressOutput": true}` and the post-compaction preservation digest is re-injected via the
  SessionStart(`source=compact`) hook, which does support `additionalContext`.
- **Delegated provider spawns inherited an untrusted cwd and an open stdin**, guaranteeing a 300s hang for the
  capped-plan escape hatch. All cold provider spawns now set `stdin=DEVNULL`, the exec/daemon layer no longer reads
  ambient `os.getcwd()`, and agentic/workspace-write delegations require an explicit absolute cwd.
- **Batch doors could submit N requests that all 400, and could book phantom spend.** Two fixes. (1) **One param-name
  authority** — the OpenAI output-budget parameter name now comes from `models.tokens_param()`, read by BOTH the
  realtime path (`adapters._call_once`) and the Batch builder (via `apply_call_params`). It returns
  `max_completion_tokens` for every chat / OpenAI-compatible model, **regex-independent**, so an unlisted family
  (gpt-6.1-sol — or kimi-k3 / glm-5.2, which match no family rule) can no longer inherit the legacy `max_tokens` and
  hard-400. This closes the drift that 400'd **1,930/1,930** requests of a real gpt-6.1-sol batch (realtime sent
  `max_completion_tokens`; the batch door sent `max_tokens`). (2) **Mandatory one-request pre-flight at every batch
  door** — `submit.guarded_submit` (OpenAI chat + embeddings) and `submit.submit_message_batch` (Anthropic) now send
  the FIRST built request live and require a 2xx **before** `.batches.create` and **before** the cost estimate is
  booked, so a model-wrong param / rejected reasoning_effort / unservable `response_format` / auth failure / stale id
  surfaces as ONE clear error — not N — and a 0-success "completed" batch can never settle as phantom spend. A
  stale/unknown id carries the agentic "did you mean" hint (`vendor_call.closest_served`). Opt out with
  `preflight=False`.

### Added
- **Agent-spawn gate** — a near-cap Anthropic plan reroutes a reroutable `Agent`/`Task` spawn off the capped lane
  instead of silently billing overage.
- **Warm codex daemon rewired to `codex app-server`** (codex 0.160.1 removed the `mcp-server` subcommand), the
  substrate for the warm-lane turn fix above.

## [0.12.10] — 2026-10-06

### Fixed
- **`embed()` false "batch rejected" on a group smaller than the batch size** — `adapters.embed` compared the largest
  successful sub-group `w` to the batch size `_n`, so a fully-successful group with FEWER inputs than `_n` (a 1-input
  query embed, or any partial final chunk) read as a provider rejection: it logged "batches of N were rejected; the
  workable size here was <w> — running the rest at <w>/request" and spuriously shrank `_n`, though nothing was
  rejected. Now compares `w` to the size actually attempted, `len(grp)` — a real rejection is `w < len(grp)` (the
  group had to bisect) — and the warning reports that attempted size. No cross-call state is involved; the batch size
  is per-call, and `text-embedding-3-large` already carries `capabilities.embed_max_batch = 2048`.
- **SDK-surface gate test no longer flakes on run-order** — `test_every_sdk_surface_that_spends_is_gated` now arms the
  gate (idempotent `gate.install()`) before asserting, so a sibling test that reloads an SDK submodule can't leave a
  surface transiently unwrapped and red the gate by chunk-order.
- **`spendguard doctor` no longer live-pulls on its default path** — the metadata-backbone health check (whose
  capability-completeness leg fetches the org `/v1/models`) and its empty-cache auto-heal `sync()` ran on the DEFAULT
  `doctor` path, so whenever that server was slow/unreachable `doctor` blocked ~1.4–2.6s and blew its own `<2s`
  health-check budget — the single test that reliably reddened the deploy gate. Now, like the ledger-leak check beside
  it, the full networked backbone audit + auto-heal run only under `doctor --live`; the default path reads the LOCAL
  cache freshness alone (`metadata_audit._cache_health`, $0, no network, no mutation). `test_gate_cli` is hardened
  from a flaky `<2s` timing proxy into a deterministic assertion that the default path makes no backbone pull, so the
  blind guard that let this latent live-pull ship cannot do so again.

## [0.12.9] — 2026-10-06

Delegate agentic-readiness fix + warm Codex daemon default — makes `spendguard delegate` **correct** (no false refusal
of an authenticated agent) and **warm** (~5s, not a >75s cold start). Fixes the false-negative observed live: an authed
`codex exec` was refused as "unavailable" merely because the $0 one-shot lane probe was down.

### Fixed
- **Delegate agentic false-negative** — `delegate_router.delegation_lanes_ready` now splits readiness by ROUTE KIND.
  An agentic route (runs the provider's agent CLI via `codex_exec.run_prompt`) is ready iff that CLI is present AND
  authed — reusing the executor's own `codex_exec.available()` + `auth_status()`, not inventing a second probe — NOT
  the $0 one-shot lane probe, which remains the readiness test for the one-shot route only. `delegate_task` classifies
  FIRST, then checks readiness for that route kind. An authenticated agent CLI is never refused because the $0 one-shot
  lane is down; a genuinely unauthenticated CLI still gets the typed refusal (never fail-open onto the capped Claude
  plan). The doctor line now reports both route kinds.

### Changed
- **Warm Codex daemon default-on** — the persistent `codex mcp-server` (`codex_daemon`) is now the default for the
  codex lane (opt out via `SPENDGUARD_CODEX_DAEMON` / `advisor.codex_daemon`), so an agentic delegation is ~5s warm
  instead of a >75s cold start. `run_warm` now serves workspace-write with an explicit per-call `cwd` (verified live:
  it writes files, not a no-op) and reclaims the idle subprocess after a timeout. Any daemon failure falls through to
  a cold `codex exec` — latency changes, never availability.

## [0.12.8] — 2026-10-05

Ledger attribution + ensure-success routing — the accounting-trust + cost-safety follow-up to a heavy real workload's
forensics. Makes "whose votes are these?" answerable, settles the `metered_only` question (no leak), and guarantees a
task always succeeds while never billing silently.

### Added
- **Ledger attribution dimensions** — `calls.call_class` (`workload` / `gate_internal` / `probe`) and
  `calls.origin_session` (per-process id), additive (NULL on legacy rows). spendguard's own meta calls stamp
  `gate_internal` even under a workload intent, so a caller's votes, gate-internal calls, and another session's work
  are no longer conflated under one shared intent tag. Groupable/filterable in the spend views.
- **Lane-quota capture + headroom-aware shedding** — remaining quota is captured per lane where the provider exposes
  it (honest `unknown` for kimi/zai, never fabricated), surfaced in `spendguard lanes --usage`; the router prefers a
  ready lane with more measured headroom.
- **`spendguard overage` CLI** — parity with the `spendguard_overage_status` MCP tool (was MCP-only; the CLI used to
  mis-suggest the unrelated `coverage`).
- **`--refuse-billed`** on `ask` / `delegate` / `comprehend` / bulk — an explicit opt-in "$0-or-fail" guard.

### Changed
- **Ensure-success routing** — a lane miss never silently fails and never silently bills. A FUNGIBLE call substitutes
  only to a $0 lane whose MEASURED quality holds (the advisor's agentic `meets_bar` verdict, no proxy/cutoff),
  exhausting quality-equivalent $0 lanes before a metered last resort; a PINNED call
  (`model_for` / `no_substitution` / `metered_only`) keeps its EXACT model and runs it metered if its lane is down.
  Any metered fallback is loud and carries `fell_from` — never a silent charge.

### Fixed
- **Batch booking** — a REFUSED submit now books zero rows (kills a confirmed $12.77 double-book); `collect`
  reconciles the submit-time estimate to the measured actuals in place.
- **`metered_only` audit** — confirmed NO lane leak: a `metered_only` call records `executor=NULL`, never a lane
  (direct and bulk, happy path and lane-down).

## [0.12.7] — 2026-10-05

**`spendguard delegate`** — the 2-hop that offloads a self-contained sub-task off a capped Claude plan onto a cheaper
or $0 subscription — plus a batch-submit 404 fix.

### Added
- **`spendguard delegate "<task>"`** (CLI) + **`spendguard_delegate`** (MCP tool): classify the task on a $0 lane
  (oneshot | agentic | needs_claude; provider from `advisor.lane_models`), then route — oneshot → `lane_balance.delegate`,
  agentic → the provider's agent CLI (`codex_exec` workspace-write) — or refuse `needs_claude` (never fail-open into the
  capped Claude call). Estimate-first dry-run by default; `--yes` / `execute=True` runs it. The receipt splits
  real-API-$ / plan est-value / avoided-overage-$ (ledger-measured rate) and never sums them.
- **Lane readiness**: `delegate_router.delegation_lanes_ready()` + a `spendguard doctor` line showing which delegation
  lanes are installed + authed, so a user with only some provider CLIs is routed to what they actually have (and told
  how to add more). Nothing is hardcoded to one machine's plans.
- `codex_exec.run_prompt(sandbox=…)` — an opt-in `workspace-write` agentic run (the read-only default is unchanged).

### Fixed
- **Batch builders 404** (`submit.build_message_batch_requests` + `build_chat_batch_jsonl`): the provider-prefixed model
  id (e.g. `anthropic:claude-haiku-4-5`) was sent to the vendor API verbatim, so every batch request 404'd. Both now
  strip to the bare id — the same strip every realtime path already does — while keeping the full id for pricing facts.
  Regression-guarded in both batch tests.

### Changed
- A shared CLI option-parser (`cli_arguments`) de-duplicates the `cli.py` / `lanes.py` option lookups.

## [0.12.6] — 2026-10-05

Reliability — the complete **429 storm → batch** system at the one admission chokepoint (`adapters.call → dispatch`),
building on 0.12.3's connection-window: a bulk fan is now **paced or diverted to the Batch API before it can storm**,
and implicit-fan coalescing (4b) is safely **default-on**. Validated live on the real metered API through both
admission doors (0 surfaced 429s, caller always served). No caller-side `metered_only`/`batch` tuning required.

### Added
- **Proactive cold cap** — the governor seeds `rpm`/`tpm` from the catalog's published limits
  (`model_catalog.rate_limit_for`), so a cold metered vendor is paced from call #1 (anthropic `0/0 → 1000 rpm / 2M
  tpm`) instead of admitting an unpaced burst.
- **`StormCoalescer` pace+batch combo + both admission doors** — `storm_submit.submit_storm` (explicit async entry,
  typed backpressure) and `storm_route` (the implicit raw-`adapters.call`-fan door, **default-on**, kill switch
  `SPENDGUARD_STORM_COALESCE=0`). Safe-on because it routes only the raw fan: explicit fans
  (`bulk_delegate`/`submit_storm`) pass `_coalesce_eligible=False`. Registry idle-TTL (120s) + cap (256) eviction so
  default-on can't grow one planner thread per call-shape.
- **Durable, crash-resumable, exactly-once batch** — `durable_batch_executor` on `lane_queue` + `batch_tracker`
  (`kill -9` proven); `row_results` now returns the originating prompt with each result, so an ordinal-into-a-candidate
  -list reply stays parseable hours later / in a fresh post-crash process.
- **`scripts/probe/live_validate_no_429_storm.py`** — both-doors live validation on the real metered path (honest
  intent+rowid ledger evidence; passes only when `rows_recorded >= N`, so a blind read can't pass vacuously).

### Changed
- Output-aware admission: `est_tokens` uses the learned `expected_output.expect` so OTPM isn't under-paced; AIMD
  (decrease-on-429 / increase-on-success) refines the floor; deadline-driven batch (`route_horizon.should_batch_fan`)
  + auto-chunk to the provider batch limits.
- `install-rule` §8 doctrine: when the Anthropic plan is capped, delegate agentic subwork to the codex/gemini/zai
  CLIs (regenerates the global + per-repo rule files).

### Fixed
- Internal 429s on the incident replay **931 → 0** (the shared cross-process sliding window has no burst allowance, so
  a fan ≤ rpm is paced from the first call — the per-request `_Bucket` that started full could not).
- DRY: one rate resolver (`dispatch.rate_per_s`), one governed-realtime executor
  (`storm_submit.governed_realtime_executor`), one advisor-knob reader (`config._advisor_coerced`).

## [0.12.5] — 2026-10-02

Adds `POST /embed` to `spendguard serve` — the embeddings analogue of `/ask`, so a non-Python caller (e.g. a
Node/Vercel app) can route **embeddings** through the gate (metered + priced + ledgered), not just chat.

### Added
- **`POST /embed` on `spendguard serve`** → `adapters.embed` (gate-metered, priced, chunked + durable). Request
  `{texts: [str], model?, dimensions?, max_batch?}`; response is `adapters.embed`'s contract — `{vectors (aligned to
  inputs, None where an item failed), model, dims, n, failed, error}`, so a partial failure is a usable `200`, never a
  silently-short list. A deliberate spend refusal (`BudgetRefused` / any `SpendGateRefused` cap breach) returns `402` —
  never a false `200`; invalid `texts` → `400`; the host-local `checkpoint` path is stripped from the response.
  `do_POST` was split into `_handle_ask` / `_handle_embed` (shared body read); `/ask`, `/health`, `/metadata` and the
  network-bind-needs-a-token guard are unchanged.

## [0.12.4] — 2026-10-01

Adds `spendguard keys-audit` — a static scan that catches a repo `.env` holding a provider key that would shadow the
keys.env SSOT at `load_dotenv()` time, the shadow `doctor` cannot see (it reads the live `os.environ`, not the files).
This is the gap behind the "warden 401": a rotated key stays stale in a repo `.env` and a real env var wins in
`api_key()`.

### Added
- **`spendguard keys-audit [path...] [--strict] [--json]`.** Reads `.env`-family files directly and, for each key whose
  name keys.env ITSELF declares, compares the file value to the SSOT: `differ` (the dangerous active-when-loaded shadow →
  exit 1) or `dup` (identical value, redundant → exit 1 only under `--strict`). A directory scans its root `.env` /
  `.env.local` / … ; an explicit file is read directly. Last-4 only — values are compared in memory, never printed.
  Whether a var is a provider key is keys.env's own declaration (a fact), never inferred from a `_KEY`/`_TOKEN` suffix,
  so an app secret like `CSRF_TOKEN` is never mis-flagged. New `config.dotenv_key_shadow_report` /
  `config._dotenv_scan_files` (reusing `config._iter_env_file`); `config.key_shadow_report` (runtime os.environ) is
  unchanged. No change to any existing command.

Reliability — ends the Anthropic concurrent-connection **429 storms** that had made batch/fan runs unreliable since
2026-09-28. The 429s were a concurrent-CONNECTION cap ("Number of concurrent connections has exceeded your rate limit"),
not tokens/min or requests/min — so they carry no `x-ratelimit` header, the rate learner had nothing to learn, the
per-vendor cap never ratcheted, and the api-path 429 was never retried (`attempts`/`retry_after` were NULL on all
recorded 429s). No public API change; callers do not need to set `metered_only` or retry params to get reliable fan-out.

### Fixed
- **One unified TCP-style congestion window per vendor (`dispatch.Governor`).** `_conn_admit` / `_conn_release` gate
  admission against the LIVE learned per-vendor connection cap (a `Condition` + counter, read per-admit), so a
  shrink/grow takes effect immediately WITHOUT rebuilding the bucket semaphore — the old rebuild orphaned over-admitted
  holders, kept in-flight high, and left the storm unending (the real bug).
- **AIMD on any 429/529 — no 429 subtyping.** `adapters._call_guarded` shrinks the window on any rate-limit/overload
  (multiplicative-decrease toward in-flight−1, debounced per wave) and grows it on a clean success (additive-increase
  toward the configured default). Classifying connection-vs-token would be a meaning decision, so it is not done; tpm/rpm
  pacing still rides the header independently when present.
- **Bounded re-admit retry on every path.** The fan (`lane_balance._run_task_on_api`) and serial (`adapters.call`,
  guarded by `dispatch.holding()` so it never double-retries inside a fan's slot) both re-admit under the tightened
  window until served or the caller's deadline; a deadline-spent miss is signaled, never silent; base-fallback is
  skipped for any 429.
- **Fail-closed handlers.** The window's shrink / grow / reset / forget re-raise deliberate stops before swallowing a
  transient; `reset_connection_window` is a durable empty-rewrite of the learned limits, never a file delete.
- **Window bookkeeping is safe for unregistered models.** `_call_guarded` resolves the vendor once in a guarded lookup
  (None when the model has no provider, e.g. a test `fake-model`) and skips the window update — `provider_for()` no
  longer raises mid-call.

### Tests
- New `tests/test_connection_storm_reliability.py` — burst fan-out at concurrency against a stub enforcing a connection
  ceiling (the load-induced-storm test that was missing; the prior queue test drives self-clearing faults and
  structurally cannot reproduce a storm). RED before (client-visible failures) → GREEN after (0 client failures, the
  window converges to the ceiling, bounded re-admits).

## [0.12.2] — 2026-10-01

Dependency-resolution hardening — `pip install llm-spendguard[openai|anthropic]` can no longer resolve into a broken set.
No runtime code change; the public API and behavior are identical to 0.12.1.

### Fixed
- **Pin `pydantic>=2` on the `[openai]`, `[anthropic]`, and `[all]` extras.** The openai (>=1) and anthropic SDKs are
  pydantic-2-based, but a loose/backtracking pip resolve could pull pydantic 1.x into the install — which breaks
  `import anthropic` at import time (its `httpx2.Timeout` is a pydantic dataclass; under pydantic 1.x the
  `Timeout(timeout=600, connect=5.0)` call raises *"must either include a default, or set all four parameters
  explicitly"*). spendguard imports no pydantic itself — the floor just stops the SDKs' own requirement from being
  silently downgraded. Also pinned in the `ci` + `release` workflow install steps so both resolve deterministically.
- **`test_version_dunder`'s pre-3.11 fallback no longer false-fails.** The `tomllib`-absent path string-scanned
  `pyproject.toml` and read the `[tool.setuptools.dynamic]` `version = {attr=…}` derivation line as a static
  `[project]` literal — reddening ci on 3.9/3.10 while 3.11/3.12 (and the 3.12 release gate) passed. It now parses the
  TOML structurally on every version (`tomllib` → `tomli` backport), with a corrected mechanical check only if neither
  parser exists.

## [0.12.1] — 2026-10-01

Batch cost-ESTIMATE basis fix. The estimate — the number that AUTHORIZES spend — no longer uses the model's output
ceiling × request count (~100x over), which made a $ cap unusable (a $126 job demanded an ~$11,823 cap) and trained
fail-open bypasses. What we SEND stays the ceiling (billed on ACTUAL tokens); what we ESTIMATE is what the job will
PLAUSIBLY emit.

### Fixed
- **Batch output-token estimate used the ceiling and labelled it the lying 'caller-cap'.** Now a measured/declared/
  ceiling basis, named honestly in `out_basis` (`expected_output.batch_output_estimate`), on BOTH providers
  (gate._estimate_anthropic_requests + _estimate_openai_jsonl + submit.estimate_jsonl_cost):
  - MEASURED — the per-intent learned p90 → the model-wide measured p90 (`measured:<intent>` / `measured:model`). No
    caller input; improves as the ledger grows.
  - DECLARED — a new `expected_out_tokens` (per request) on `submit_message_batch`, threaded to the gate's at-create
    estimate via the recording context; labelled `declared`, it beats the broad model-history (intent-specific) and lets
    a cold-intent job authorize without the ceiling's ~100x. `max_out` is no longer silently dropped — a passed max_out
    is pointed at `expected_out_tokens`.
  - CEILING — only the last-resort basis for a truly cold class, labelled `ceiling` (never the old `caller-cap` lie).
- **The ceiling is kept as a SEPARATE worst-case guard**, not the primary cap. The per-batch cap now bounds the realistic
  estimate; a distinct, much-higher worst-case cap (`gate._worst_case_check`; `SPENDGUARD_WORST_CASE_CAP`, default
  max(GATE_CAP × 100, $10k)) still refuses a genuinely runaway request set. Two thresholds, not one guard with the wrong
  number.
- **A cap refusal names BOTH caps + which bound.** `submit_message_batch` states the caller `cap_dollars` AND the global
  GATE_CAP and which binds — a pass here can no longer be followed by a surprise gate refusal citing the other.
- **The provisional cost row booked at submit is now the realistic estimate** (not the ceiling), so an uncollected/
  expired batch can't leave a ~100x overstatement in the ledger; $-truth is reconciled to provider billing as before,
  and `collect_message_batch` records the REAL per-result usage (both token axes).
- **EstimateNotGrounded is now a deliberate-stop type** (`gate.deliberate_stop_types()`), so a fail-open estimate handler
  propagates a refusal-to-ground instead of swallowing it into an uncapped 'allow'.

Guard: tests/test_batch_estimate_basis.py (measured / cold-ceiling / declared basis + honest labels, the worst-case
guard, the dual-cap message, the realistic provisional, max_out guidance). Full offline suite green.

## [0.12.0] — 2026-10-01

Anthropic Message Batch path + the collective data-plane's client overlay. spendguard's batch surface now spans BOTH
providers (OpenAI chat batches + Anthropic Message Batches), and a curated catalog fact the server carries reaches an
install without a package release.

### Added
- **Anthropic Message Batches — submit + collect + exactly-once offload** (the Messages-API twin of the OpenAI chat
  batch). `submit.submit_message_batch(tasks, model, …)` builds the INLINE requests through the one
  `models.apply_call_params` authority and submits via `client.messages.batches.create`, which the gate already
  intercepts (`_gate_anthropic`) for the global/daily/monthly + per-batch caps and the provisional, intent-attributed
  cost row — so there is no second, looser chokepoint. `callio.collect_message_batch(batch_ids, intent, model)` is the
  settle twin, keyed by custom_id (joined text, or a forced-tool/schema result's `tool_use.input` as JSON), recording
  REAL usage on BOTH token axes (fresh + cache_read, matching the realtime convention). REFUSE-NEVER-DEGRADE: over the
  cap it returns {error, estimate} and a gate refusal propagates — it never silently falls back to realtime.
- **Provider-aware batch offload + collect.** `batch_tracker.submit_offload` + `lane_queue.collect_batched` derive the
  provider from `batch_model` and route Anthropic through the Messages Batch path. Anthropic batches carry NO
  server-side metadata (unlike OpenAI), so exactly-once rides each request's globally-unique custom_id + a LOCAL pending
  record (written before the paid create, confirmed after); a crash-after-accept is recovered by scanning the provider
  for a batch carrying these rows' custom_ids, and an unconfirmable in-flight create is HELD (never a double-pay) — keyed
  to our own record, bounded by the completion window, and never blocking on an unrelated batch. Fail-closed throughout
  (an unreadable pending record refuses rather than blind-submits). Guards: tests/test_message_batch_{submit,collect}.py,
  test_offload_exactly_once_anthropic.py, test_collect_batched_dispatch.py (offline, shared tests/_fake_anthropic.py).
- **Client data-plane overlay (T2).** `model_catalog._load_records` layers the shipped floor → a server-synced
  `catalog_synced.json` → local overrides (content-keyed, never stale on a restore/rsync/touch), and
  `saas.sync_catalog_overlay` (wired into `spendguard sync-catalog`, fail-open) pulls the server's spendguard-CURATED
  catalog so a measured fact (an embed ceiling, a verified price) reaches this install with no package release. See
  docs/DATA_PLANE.md. Guards: tests/test_catalog_overlay*.py.

### Fixed
- **Two receipt/codex suite tests were calendar-fragile at the UTC month boundary.** They mixed local `date.today()`
  with the receipt's UTC windows (`_utc_today`), so they failed only on a month/week-boundary day — not a code bug (the
  receipt windows in UTC to match how providers bill, and keeps real-$ and est-value separate). Now UTC-consistent and
  robust to window coincidence.

## [0.11.4] — 2026-09-30

Packaging fix — ship the curated catalog so 0.11.3's embedding batch clamp actually works on a `pip install`.

### Fixed
- **`model_catalog.json` (the curated catalog SSOT) now ships in the wheel.** It was never in `package-data` (only
  `prices.json` + `py.typed`), so on a pip install `model_catalog._load_records()` found no catalog and the curated
  accessors — `embed_batch_ceiling`, `embedding_models`, curated capabilities/context/reasoning — silently degraded to
  the litellm breadth / defaults. Concretely the 0.11.3 per-provider embedding batch **clamp was INERT for pip users**
  (`embed_batch_ceiling` → None), and since litellm carries no embedding batch-cap data there was no fallback. Now
  shipped, so a pip install matches the tested editable/dev config. Pricing is unchanged — `prices.json` (the generated
  projection) already shipped and agrees with the catalog. Guard: `tests/test_packaging_data_files.py` (every runtime
  data file in the package dir must be declared in `package-data`).

## [0.11.3] — 2026-09-30

Correctness fix — per-provider embedding batch ceilings (a provider-enforced limit is now the catalog SSOT, not one
global literal shared across vendors).

### Fixed
- **`adapters.embed()` applied ONE global batch size to every OpenAI-compatible embedding provider.** Gemini's
  `batchEmbedContents` caps at 100 inputs/request, and because a too-large batch 400s the WHOLE chunk, a 5,768-text
  run on `gemini-embedding-001` returned **5,760/5,768 unembedded**. The ceiling is now a catalog SSOT
  (`capabilities.embed_max_batch`, MEASURED by live bisection 2026-09-30 — gemini=100, OpenAI text-embedding-3-*=2048,
  voyage-3.5=1000) read via `model_catalog.embed_batch_ceiling()`, and `embed()` CLAMPS every chunk to
  `min(requested, ceiling)` so a caller cannot exceed it. For an UNCURATED provider, a still-rejected batch is
  BISECTED empirically (the provider's accept/reject is the oracle — no error text is parsed) until the inputs fit,
  so all inputs embed instead of all failing — no double-pay (the rejected request billed nothing). Guard:
  `tests/test_embed_batch_ceiling.py`; the
  measurement tool: `scripts/reliability/embed_ceiling_probe.py`; the postmortem: `docs/INCIDENTS.md`.

## [0.11.2] — 2026-09-30

Onboarding release — make `spendguard init` a true one-command setup: a new user is wired into their whole stack in
one step, their $0 subscription lanes are detected and used automatically, and a first-timer is never left guessing
where a key comes from. No breaking changes; plain `spendguard init --quick` stays config-only.

### Added
- **`spendguard init` auto-detects your $0 subscription lanes** and, when at least one CLI is installed + logged in,
  sets `advisor.executor = pool` so realtime meta/best-value calls prefer your plans (billed $0) before the metered
  API. Never clobbers an executor you — or `$SPENDGUARD_ADVISOR_EXECUTOR` — already chose; no ready lane ⇒ no change
  (safe on CI). Intentionally does NOT auto-seed `advisor.lane_models`: without the plan's real model a priced guess
  would undercount lane value, so you declare it via `spendguard lanes set-model` (which validates it is priced).
- **`spendguard init --all`** folds the five installers into one guided flow — gate hook · MCP tools · in-chat
  receipt · global assistant rule · slash-commands — each a per-step [Y/n]; `--all --quick` runs them all zero-prompt.
  A governance stop (spend refusal / ledger lock) from any step propagates, never downgraded to "skipped".
- **Key pre-flight over EVERY declared provider/compute key** (not just openai/anthropic), with a get-a-key link for
  each one not set — from a new `config_schema.KEY_HELP_URLS` table (schema-driven, not a literal in setup logic).
- **A closing setup card** — gate enforcing here, keys resolved, ready $0 lanes + `advisor.executor`, what was
  wired — then the one `$0` command that proves the path end-to-end (`spendguard lanes --probe`), offered never
  auto-run (a probe bills plan tokens; setup must not spend for you).
- Discoverability: `spendguard --help` and the first-run nudge lead with the quickstart
  (`pip install llm-spendguard[all] && spendguard init --all`); the README gains a one-command setup block.

## [0.11.1] — 2026-09-30

Reliability + correctness release — ledger-truth, schema robustness, and embedding fixes that public consumers
(`llm-spendguard[openai,anthropic]`, e.g. via honestreview) need. 26 commits since 0.11.0.

### Fixed
- **Token-count integrity — a metered call no longer records a FABRICATED ceiling estimate.** A call routed through
  `chat.completions.with_raw_response.create` (used to read the vendor's rate-limit headers) returns a wrapper with no
  `.usage`; the usage extractor read `None` and the recorder fell back to the model's published OUTPUT CEILING as the
  token count — recording e.g. a 35/16-token deepseek reply as `in=5 / out=393,216 / $0.47`, a ~9,000× over-record on
  EVERY OpenAI-compatible call, poisoning the ledger, cost advice, and estimates. The chat/responses/anthropic usage
  extractors now reach through the raw-response wrapper via `.parse()` (cached — one parse, no re-read).
- **gemini / voyage embeddings crashed** with `int(None)` when a provider returns `index=None`; now keyed by the
  stamped index when present, else the enumeration position (exact per the OpenAI-compat input-order guarantee).
- **Schema validation** — UNION types (`["number","null"]`) no longer raise (the real healiom-investor-score crash); a
  malformed contract is refused cleanly BEFORE billing (was an opaque `TypeError`, answer billed then discarded); and
  declared value constraints (enum / const / bounds / `additionalProperties`) are enforced, not just type/required.
- **The data-integrity guard is never blind** — an impossible per-call `out_tok` is flagged even for a model with no
  published ceiling (resolves output-ceiling → context-window → a universal bound).
- Realtime capture lands under the caller's INTENT (not `sig`) and honors `store_prompts`; an explicit `timeout_s` no
  longer breaks the Anthropic VISION path; `bulk_delegate`'s lane path delivers the resolved prompt, not the raw key;
  `experiment.py` routes output-budget + reasoning through the canonical homes (kills the 1500/400 hardcodes).

### Added
- **Embedding models are a CATALOG** (`model_catalog.embedding_models`) — the SSOT for "which models embed" (records
  marked `mode: embedding`); gemini-embedding-001 + voyage-3.5 added; `_embed_default_model` / `embed_compare` and the
  reliability harness all DERIVE from it — no hardcoded embedding-model ids anywhere.
- Model capabilities (vision, `response_schema`, output ceilings) sourced from the LiteLLM breadth cache with a daily
  freshness + completeness audit. `fell_from` on the calls ledger (which $0 lane a metered call fell over FROM) with a
  `spendguard lanes --fallback-spend` rollup. Batch exactly-once offload (reconcile-before-submit) + >25K auto-chunking.
  The OVERLOADED (429/529) retryable failure class covered end-to-end. A logged-out lane surfaces its exact re-login
  command. A consumer×provider SEAM smoke matrix (`scripts/reliability/consumer_provider_smoke.py`, measure-then-project).

### Changed
- Call-path lane chatter is OPERATOR-opt-in (off by default) — a consumer never sees "lane" on the call path; a down
  lane still fails over silently to its metered twin.
- Attribution evidence is sent WHOLE (no silent `[:6000]` cut; input bounded only at the provider window); GPU-relevance
  and other meaning classifications are LLM decisions, not regex gates.

## [0.11.0] — 2026-09-26

### Added
- **The whole-job contract — hand spendguard a SET of calls + a GOAL; it plans, budget-gates, runs, and returns.**
  New `whole_job.run_jobs(jobs, goal)` / `plan_jobs` / `collect_jobs`, the CLI `spendguard submit-jobs`
  (PLAN + estimate by default, $0; `--execute` runs it and REQUIRES `--budget`; `--collect` settles async batch
  handles), and the spend-safe `spendguard_run_jobs` MCP tool (no budget → plan-only, never an unbounded fan). It
  groups by intent, picks batch-vs-lane-vs-metered per group at TRUE marginal cost, capability-matches each call's
  schema to a path that can deliver the shape, enforces the budget **estimate-first + fail-closed** (an over-estimate
  OR an unpriceable group under a budget is refused, with a structured `refused_code`), and never loses paid work
  (durable batch handles, tracked persist/submit failures). The recommended way to run any cost-sensitive batch.
  `docs/WHOLE-JOB.md`, `tests/test_whole_job.py`.
- **Capability-aware auto-route — a strict schema goes to a path that can ENFORCE it, automatically.** A schema that
  declares `required`/`nonempty` cannot be guaranteed by a prompt-only subscription lane (a CLI can only ask, and
  wraps its JSON in prose); spendguard now routes such a call to the vendor's metered path (Anthropic forced-tool /
  OpenAI strict `response_format`; every OpenAI-compatible vendor's `json_object`) instead of churning on the lane and
  falling back reactively. Lenient schemas still ride the $0 lanes. `adapters.schema_capability` /
  `output_contract.needs_enforcement`, `tests/test_capability_auto_route.py`.
- **The team roll-up push now carries TOKENS and the per-intent efficiency signal** — the two dimensions the org
  dashboard could use but wasn't receiving. `saas` roll-up rows now include `in_tokens`/`out_tokens`/
  `cached_in_tokens` (COUNTS only, no content — feeds unit economics: $/token, cache-hit rate), and `spendguard saas
  sync` now also pushes the per (project·intent·model) signal (cost + quality $/good-result + waste), so spend
  "by intent" (the WHAT-KIND axis) flows on the normal cadence instead of only via a separate command.
  `ledger.sum_by` gains a token `int_cols` sum; `tests/test_saas_payload.py`.

### Changed
- **A DOWN lane always fails over — even under `--refuse-billed` / `no_metered_fallback`.** A lane whose executor
  errored (login/token expired, CLI crash, rejected model) is INFRASTRUCTURE failure, not a task the free lane found
  too hard — so it now applies the ladder (reroute to another $0 lane, then the metered twin) and surfaces the exact
  re-login step, rather than silently returning an empty. `no_metered_fallback` still suppresses metered for a genuine
  TASK miss (empty/off-shape); `budget_usd` remains the hard $0 cap for a caller that must never bill. Closes the
  "a logged-out lane silently dropped work" gap. `tests/test_lane_down_overrides_refuse_billed.py`.

### Fixed
- **Ledger reconcile — real metered spend the gate recorded but never wrote to the money ledger is now booked.**
  `reconcile_calls` fills the money-of-record from local `calls` telemetry for RECORDING_GAP cells, sized against what
  `spent_dec` already counts (so an `estimate` row already standing in for the spend is never double-counted), booked
  as `billed`, reversible (`source='reconcile-calls'`), idempotent. Impossible per-call output-token counts are
  flagged `suspect` and excluded rather than trusted. `decisions.why` records the specific routing reason for
  post-hoc analysis. `scripts/diag/reconcile_divergence_diagnose.py`, `src/spendguard/reconcile_calls.py`.
- **`adapters.call(governed=…)` was reject-flagged BEFORE it was popped — the documented governor kwarg was
  unreachable.** The ensure-success unknown-kwarg reject loop ran before the `aliases.pop("governed")` at the
  dispatch-governor step, so `call(..., governed=True)` (the concurrent-fan path) AND every `call(..., governed=False)`
  single call raised `TypeError: got an unexpected keyword 'governed'`. That broke every consumer forwarding
  `governed=` — e.g. warden's `spendrails.call`, i.e. ALL its describe/classify/preflight/doctrine-review calls — a
  break the hermetic mocked tests never exercised. Fix: skip `governed` (a real feature kwarg carried via `**aliases`,
  honored at the governor step) in the reject loop. Guard: `test_call_normalises_caller_kwargs.py` now asserts
  `call(governed=False)` does not raise while an unknown kwarg (e.g. `temperature=`) still fails loudly.

### Added
- **Canonical lane↔metered REASONING-EQUIVALENCE map — the atomic (lane, metered) pair is now PROVABLE, not hoped.**
  New `src/spendguard/reasoning_equivalence.py`: for every lane (Claude/codex/agy-Gemini/zai) × model × reasoning
  level, it derives the SAME-provider metered call at the **equal model + equal-or-greater reasoning**, verifies it
  is priced+served (`availability` = yes/unverified/no), and carries a status + provenance. It unifies what was
  scattered across `models.normalize_reasoning`, `codex_exec._codex_effort`, `lane_catalog.REASONING_QUIRK` and
  `adapters.metered_fallback_id`, so "is the lane→metered fallback faithful?" can finally be READ and PROVEN. A pin
  is a **provider + a reasoning FLOOR**: fallback stays same-provider (a pinned agy/Gemini call can never fall to
  codex) at equal → bake-off-proven-lesser → round-up-to-greater; never under-reasons, never crosses vendor. A
  cheaper `proven_lesser` is trusted ONLY on an affirmative agentic verdict (`record_equivalence` refuses free-text —
  "equally good" is a MEANING judgement). Persisted (`~/.spendguard/reasoning_equivalence.json`, learnings maintained
  across re-derivations). Surfaced by `spendguard lanes --reasoning-map`. `docs/GATED_BULK_LANES.md` §4,
  `tests/test_reasoning_equivalence.py`.
- **Lane REACHABILITY probe — a declared lane model reads 🟢 only if its CLI actually ACCEPTS + SERVES it.**
  `tier_config.reachability_probe` / `cached_reachability` dispatch a tiny pinned $0 probe (`no_substitution` +
  `no_metered_fallback`, so a miss is an error row, never a metered call) through the PRODUCTION path for each enabled
  lane's declared tier model; a mapped-but-CLI-rejected id reads 🔴 (silently meters). Surfaced by
  `spendguard tiers --probe` and in `spendguard doctor`. Closes the "declared + priced + mapped, but the lane CLI
  rejects the id → silent metered fallback" gap. `tests/test_lane_model_reachability.py`.
- **Realtime surfaces the ADMIN-FREE reconstruction as an ESTIMATE in `reconcile all`, never a false "UNKNOWN".**
  `RealtimeSource` + `ledger_sync.realtime_reconstruction_estimate` present spendguard's reconstructed realtime $
  (from conversation token records, no admin key) as a clearly-labelled reconstructed **estimate**; a stale/absent
  cache reads an accurate "reconstruction stale — run the find" note instead of the misleading "bill could not be read
  (key/network)"; the completeness verdict reads `ESTIMATED (reconstructed, admin-free)`. A corrupt cache is a surfaced
  failure, not silent absence. `tests/test_realtime_reconstruction_surface.py`.

### Fixed
- **A pinned `gemini:gemini-3.8-flash` SILENTLY METERED — agy rejects the bare base id.** agy (the Gemini lane CLI)
  serves ONLY tier-suffixed ids and rejects the bare base, so a pinned base id fell through to the metered API.
  `adapters._compose_gemini_reasoning` now resolves a bare base id to the lane's DEFAULT served tier (`…-flash-medium`,
  from `lane_catalog.quirk`). `tests/test_lane_model_reachability.py`, `tests/test_gemini_reasoning_namespace.py`.
- **`spendguard reconcile` dumped a raw urllib traceback on a provider HTTP error (e.g. a 401).** The CLI caught
  `RuntimeError`, but `urllib.error.HTTPError` (an `OSError`) slipped past. `reconcile_openai.fetch_batches` now raises a
  typed `BatchFetchError(RuntimeError)` carrying the status + OpenAI's own body reason — so a 401 self-diagnoses
  (`[OpenAI: Incorrect API key provided]` = replace the key, vs `Missing scopes` = re-scope it) and the command exits
  cleanly instead of crashing. `tests/test_reconcile_openai.py`.
- **A pinned claude-haiku fallback would STRAND (the equal model wasn't callable on the metered API).** The Claude
  CLI accepts the bare alias `claude-haiku-4-5`, but the metered API serves only the dated id
  `claude-haiku-4-5-20251001` — so a lane miss had no equal-model to fall back to. `adapters.metered_fallback_id` now
  resolves a stale bare alias to its served dated variant ($0, from the served-list cache; the `-YYYYMMDD` date
  suffix is a fixed-format parse). The old `lane_catalog.audit_lane_fallback` missed this because it only checked each
  lane's single default (strong) model; the new map checks every model × level.
- **A pinned agy/Gemini call at `reasoning="minimal"` UNDER-reasoned on fallback.** The agy lane runs its default
  tier (medium) for a value it has no suffix for, but the metered fallback normalized `minimal`→`none` — less
  reasoning than the lane. `adapters._call_once`'s lane→metered fallback now routes through
  `reasoning_equivalence.resolve_metered`, guaranteeing the same-provider metered call at equal-or-greater reasoning.
- **Vision/reasoning calls truncated at ~7–28 tokens — the auto-heal had POISONED a model's learned max_output.**
  The output-budget auto-heal halves `max_completion_tokens` on a 400 and records the accepted value as the model's
  max_output. A 400 from a NON-budget cause (a malformed vision request, a transient error) ALSO drove the halving,
  and with no lower bound it recorded an absurd ceiling — MEASURED: gpt-5-mini learned max_output=**7**, so every
  call was clamped to ~7 output tokens, gpt-5-mini's hidden reasoning consumed the budget, and bulkgate showed
  **51% of the class truncating**. (A direct SDK call worked because it bypassed the clamp.) Fixed: the halving now
  stops at `_MIN_LEARNED_MAX_OUTPUT` (1024) and never learns a ceiling below it — no chat model caps output in the
  hundreds, so a sub-floor "success" is a non-budget 400, not a real limit; the poisoned gpt-5-mini fact is cleared
  (→ falls back to the 32K floor and self-heals correctly). New `models.clear_fact`; the halving is extracted to the
  unit-testable `adapters._heal_token_budget`. Guard: `tests/test_token_budget_heal_floor.py`.
- **No double-usage: a subscription LANE subprocess can no longer carry ANY provider's metered key — a non-Claude
  lane can never spend Claude tokens.** `keys.env` is loaded into `os.environ` at import, so a codex/gemini/claude-code
  subprocess inherited EVERY provider key while each lane stripped only its OWN (codex dropped `OPENAI_API_KEY` but
  still carried `ANTHROPIC_API_KEY`, etc.). New `config.lane_plan_env(keep=())` builds a child env with every metered
  key AND flat-fee plan token removed (names from the provider registry + the auth-token/base-url variants), except
  what a lane explicitly owns; all four subprocess lanes (subscription_exec, codex_exec, codex_daemon,
  antigravity_exec) now use it. Structural guarantee that a lane rides its plan login and cannot make a metered call
  of any provider. Guard: `tests/test_lane_no_double_usage.py` (incl. capturing the env the codex subprocess receives).
- **honestreview high+medium sweep across the changed files.** Fixed, each verified: `calls.enabled()` now FAILS
  CLOSED (`SPENDGUARD_CALLS=False`/`off`/typo no longer silently ENABLES prompt/output recording — privacy);
  `_link_used` matches the full stored snippet with a length floor (was an 80-char prefix that false-labelled outputs
  'used' on shared boilerplate); `tested_recently` guards empty `kinds` (was invalid `IN ()` SQL); `lane_value`
  marks its cache fresh only on a SUCCESSFUL stamp (a failed stamp no longer goes stale for `max_age_s`); the lane
  dispatch wraps `run_prompt` so a lane that raises/returns a non-dict degrades to the API instead of crashing
  `call()`, and requires real text for success; `adapters` strips the `provider:` prefix before `pricing.max_output`
  (a qualified id missed its output cap); `codex_exec._usage_from_events` descends into ARRAYS (array-nested usage no
  longer reads 0) and the module contract is honest that the warm-daemon path ESTIMATES tokens; `codex_daemon.shutdown`
  now `wait()`s + kills (no zombie children on restart); `cli` passes `--since` to `reconcile all` (was dropped),
  guards `quarantine --since` with no value (was an uncaught IndexError), and warns instead of silently swallowing a
  failed `gate.install()`; `receipt` closes the gate-blocks file handle, and `_all_repos` reads the est-value `cells`'
  team/project (it read a `repos` key that is never written, so plan-value-only repos vanished from `--all`); and
  removing the Claude Code receipt hook now strips only OUR hook, not the whole Stop group (no deleting a user's
  unrelated hooks). Guards updated/added in `test_codex_daemon.py`, `test_receipt_repo_est_scope.py`,
  `test_cli_reconcile_dispatch.py`.
- **Per-repo receipts showed the GLOBAL plan value under every repo (honestreview HIGH).** `tally(project=repo)`
  scoped the billed API-$ to the repo but `est_value` was always computed globally, so each per-repo line showed its
  own spend beside the WHOLE plan total — and `_sum_repos` (the "+ N more repos" summary) added that global est once
  PER repo, an N× over-count. `_est_tally` now takes a `repo` scope (a cell counts if its TEAM or its PROJECT equals
  the repo — the same mapping the per-repo project breakdown already uses), and `tally(project=…)` passes it. The
  global tally stays global; a repo with no classified plan value now honestly shows $0 instead of the global total.
  Guard: `tests/test_receipt_repo_est_scope.py`.
- **Warm Codex daemon hardened (honestreview 5-vendor pass on the diff).** Multi-vendor review found three real
  robustness gaps in the `codex mcp-server` client: (a) the spawn handshake's `_mcp_send` sat outside any try/except,
  so a server dying between `Popen` and the initialize write raised `BrokenPipeError` out of `ensure_running()` and
  **crashed the caller** — the whole handshake is now guarded (→ None, a startup failure the lane degrades on);
  (b) `_read_until` used blocking `readline()` after `select()`, which could **hang past its deadline** on a partial
  line the server wrote then stalled on — while holding the shared lock, wedging the lane — now non-blocking `os.read`
  on a binary pipe with our own line-splitting, so the deadline is always honored (and a line buffered below `select`
  can't be missed); (c) `_spawn` matched the initialize reply against the GLOBAL `_rpc_id` instead of the captured id.
  Also `codex_exec.run_prompt` now wraps the `run_warm` call so a daemon EXCEPTION can never bypass the exec/API
  fallback. Guards: `tests/test_codex_daemon.py` (real-pipe deadline + spawn-never-raises + exception-safety).
- **Per-flow receipt could report a $0 subscription flow as billed spend.** `emit_flow` used `actual if actual else
  cost`, so a MEASURED $0 (a plan-served flow) fell back to the ESTIMATED cost — showing plan-covered work as real
  money. Now `actual if actual is not None else cost`: a measured $0 is the truth; the estimate is used only when
  actual could not be measured at all.
- **Codex lane recorded a rejection (400) as a $0 SUCCESS — the error body was handed downstream as content.**
  A `codex mcp-server` tools/call result carries `isError: true` when the tool fails (e.g. the plan rejecting a model:
  "gpt-5-mini is not supported when using Codex with a ChatGPT account"), but `codex_daemon._extract`/`run_warm`
  ignored the flag and returned the error text as `text` — so spendguard recorded a $0 `subscription` "success" and
  the caller got the error prose instead of an answer (surfacing downstream as "missing/empty chunks"). Now
  `run_warm` checks `isError` → `{error, tool_error}`; `codex_exec.run_prompt` propagates a `tool_error` as an error
  (the adapter falls back to the metered API) instead of cold-retrying a `codex exec` that hits the same 400.
- **A subscription lane re-intercepted a model it can't serve on EVERY call.** `_learn_from_fallback` learned only a
  SIZE ceiling, so a model rejection (within a proven-good prompt size, where the API then answers) was classed
  "unsuitable" and the lane kept grabbing that model forever. Added a per-`(lane, model)` backoff (`_lane_model_cool`):
  a model-specific rejection cools THAT model on THAT lane (self-healing, expires), while the lane stays available for
  the models it does serve (gpt-5.5 keeps riding codex). Decision is the API-fallback OUTCOME, never the error text.
  Guards: `tests/test_codex_daemon.py` (isError round-trip), `tests/test_lane_model_backoff.py`.
  NB: `SPENDGUARD_ADVISOR_EXECUTOR=api` (force the metered API, no lanes) already works — verified — but is per-process
  env; the cross-process persistent switch is `spendguard config set advisor.executor api`.
- **Codex lane cold-start — `codex exec` now skips the two per-call setup costs (>75s → single-digit seconds).**
  MEASURED 2026-08-19: a real one-shot `codex exec` took >75s because each call re-set-up (a) the writable-workspace
  sandbox and (b) all enabled plugins/MCP servers. A headless completion needs neither, so `codex_exec.run_prompt`
  now passes `-s read-only` and disables every enabled plugin for the invocation (`_plugin_disable_flags` reads the
  live `~/.codex/config.toml`, no hardcoded names; `-c 'plugins={}'` does NOT work — the per-plugin tables win).
  Clean runs drop to ~3–7s (gpt-5.5 and the default codex model both answer). NB: residual per-call variance remains
  (periodic marketplace/session refresh), so for *reliably* fast + $0 codex delegation the real fix is a **warm codex
  daemon** (`codex mcp-server` / `app-server daemon`, set up once → ~sub-1–2s) — a separate build; until then codex
  stays out of the default `delegate` lane set, and gemini(low)/zai remain the reliable fast lanes.

### Added
- **Lane visibility & value — subscription lanes are now RECORDED by name, PRICED, and SHOWN inline.** The inline
  receipt (the Claude Code Stop-hook line the desktop app surfaces each turn) previously showed only totals — you
  could not see WHICH plan served your work, and two of the four lanes' plan value was invisible. Now:
  - **Recorded:** every lane-served call stores its `executor` (claude-code / codex / gemini / zai-coding) and
    `project` on the ledger row — the `calls` table gains two migrated columns (backward-compatible ALTER). A stored
    fact, not a provider-guess. (`calls.record(..., executor=, project=)`, passed from the adapter lane path.)
  - **Priced:** lanes with NO session-log miner (gemini, zai-coding) are now valued from the ledger — new module
    `lane_value` prices their `kind='subscription'` calls at API-equivalent rates (`pricing.realtime_cost`) and
    stamps per-lane est-value, so their plan value stops reading as $0 (which also un-blinds the load-balancer's
    utilization brain). WHICH lanes are ledger-valued is DERIVED — every lane minus those a session miner already
    covers (`receipt._SOURCE_REFRESH`) — never a hardcoded list. New command `spendguard lanevalue`; auto-refreshed
    (staleness-gated, ~$0) on the receipt render path.
  - **Shown:** `render_line` (the one-line widget) and the footer name the lanes serving your work
    (`… :: est value $X/mo · lanes: codex 12× · gemini 3× ($0)`); the full `spendguard receipt` splits **plan value
    by lane** and lists which lanes served the work. The two axes are still never summed — lane usage is $0 billed,
    plan-served, and the est-value split sits on the est-value axis only.
  Guarded by `tests/test_lane_visibility.py` (persists executor+project; prices ONLY miner-less lanes, never
  double-counting the session-mined ones; renders the lane inline in the widget, footer, and full table).
- **Warm Codex lane via a persistent `codex mcp-server` (`codex_daemon`) — the GPT/Codex plan is now a fast $0
  delegation lane.** Instead of cold-starting `codex exec` per call (>75s), spendguard reuses ONE `codex mcp-server`
  per process (set up once; each request is a warm `tools/call`). PROVEN live: `delegate(lanes=['codex'])` →
  gpt-5.5, **$0 on-plan, 5s** (was >75s / intermittent hang). **Self-healing** — `ensure_running()` lazy-starts and
  restarts a dead server, `atexit` tears it down (the "starts when spendguard is there, restarted as needed" ask).
  **Context-capable** — the `codex` tool returns a `threadId`; `codex_daemon.run_warm(thread=…)` uses `codex-reply`
  to CONTINUE the conversation (proven: recalled a prior word), so a series of delegations can build on each other.
  Wired into the codex lane behind `advisor.codex_daemon` / `SPENDGUARD_CODEX_DAEMON` (default OFF in code — the
  per-call exec stays the safe default; armed in the user's config). Guarded by `tests/test_codex_daemon.py`.
  (Cross-*invocation* warmth would use `codex app-server daemon`, which needs the standalone-codex install —
  documented upgrade.)
- **`lane_balance.delegate(task)` + `spendguard lanes --delegate "<task>"` — offload work to an idle plan at $0.**
  From an orchestrator that itself can't move plans (e.g. a Claude Code session — it *is* Claude), delegate one task
  to the cheapest VIABLE idle subscription lane and get the answer back: the heavy tokens run **$0 on the idle plan**,
  the orchestrator spends only coordination. Picks from `advisor.delegate_lanes` (default `gemini`, `zai` — **codex
  EXCLUDED**, its CLI is agent-slow), **least-utilised first**, at **low** reasoning (gemini-high returns empty);
  EMPTY or errored output **falls through** to the next lane, and a metered-API answer is flagged `billed=True`
  (never a silent charge). Proven live — a task ran **$0 on `gemini-3.7-flash-low` from inside a Claude session**.
  Guarded by `tests/test_delegate.py`.
- **Selectable reasoning on the Codex lane — `codex_exec` `reasoning=` → `-c model_reasoning_effort`.** The Codex
  plan model's reasoning scale is `none|low|medium|high|xhigh|max` and has **no `minimal`** (MEASURED 2026-08-19:
  sending `minimal` is a hard 400) — a concrete instance of the cross-provider naming gap. `codex_exec.run_prompt`
  now takes `reasoning=` and threads `-c model_reasoning_effort=<v>` with the standard ordinal mapped to that scale
  (`minimal→none`; the rest pass through, codex validates). `reasoning` is now a protocol-uniform arg on all four
  lane `run_prompt`s (Gemini's effort rides its model suffix; Claude/z.ai accept-and-ignore for now), threaded from
  the one `adapters._call_once` lane call site. Guarded by `tests/test_codex_reasoning.py`. (NB: measured — even at
  codex 0.148.0 with `low`, `codex exec` on a real prompt stays >75s; the CLI *agent* overhead, not reasoning, so
  gemini(low)/zai remain the fast $0 delegation lanes.)
- **Standard cross-provider reasoning knob (OpenAI half) — `models.normalize_reasoning`.** One ordinal
  `reasoning=minimal|low|medium|high` now maps to each OpenAI model's VERIFIED effort value, hiding the gpt
  family's inconsistent naming (gpt-5.5 wants `none`, gpt-5-mini/nano + o-series want `minimal` — only the FLOOR
  varies; low/medium/high are the API's universal values). Non-reasoning models drop the param (no 400). Wired
  into the OpenAI send path. Anthropic (thinking BUDGET, conflicts with a forced-tool schema) and Gemini (model-id
  SUFFIX) use different mechanisms and return None here until MEASURED — never guessed (the models.py doctrine).
  Guarded by `tests/test_reasoning_normalize.py`. Learned-best-default, cost-per-level, and the Anthropic/Gemini
  halves are the next increments (a measured pass, which also exercises those lanes).
- **Load-balancing completed — EFFECTIVE-UTILISATION routing + REACTIVE failover (`lane_balance` + `adapters`).**
  `route_decision` now aims at effective utilisation rather than only saturation: it proactively routes an intent to
  the LEAST-utilised acceptable plan whenever that plan sits more than `advisor.lane_balance_margin` below the
  primary's utilisation — so the idle paid plans actually get FILLED, not just used as a safety valve. And REACTIVE
  failover is wired: when a lane FAILS (plan exhausted), `_call_once` routes to a confirmed substitute PLAN *before*
  the metered API, cools the failed lane, and records the substitution — a one-hop `_sub_guard` (thread-local) stops
  a substitute from itself substituting. New config: `advisor.lane_balance_margin` (routing sensitivity),
  `advisor.lane_models` (candidate model per plan), `advisor.lane_idle_ratio`/`lane_hot_ratio` (display). Needs
  `advisor.executor = pool` (all lanes active) so a substitute lands on the idle plan, not the metered API. Guarded
  by `tests/test_lane_substitution.py` (now incl. the reactive-dispatch path).
- **Cross-plan substitution — an idle plan absorbs a hot plan's work (`lane_balance` + `adapters`, Part 2 stages
  2–3).** When a call's INTENT has a CONFIRMED substitute and its primary plan is HOT while an acceptable substitute's
  plan is IDLE, `_call_guarded` now runs the substitute model instead — resolved through the SAME guarded path so it
  gets its own output budget + input check, and RECORDED as the model that answered (with `substituted_from`
  provenance; never silent). Authorization is **model-proposes-you-confirm-once**: `propose_substitutes()` — an
  agentic cheap-model judge decides which idle-lane candidate models are acceptable for the intent → PENDING — then
  `confirm_substitute()` makes one usable. `route_decision()` is PURE (registry + utilisation, no LLM in the hot
  path), never routes onto a cooling lane, and is **default OFF** (no confirmed substitute → every call unchanged;
  proven by the full suite passing with the hot-path change in place). Stage 3: `adapt_system()` agentically rewrites
  the instruction for the target model WITHOUT changing the task, recorded per (intent, target) and applied
  mechanically by dispatch (`prompt_adapted` flagged) — and since a substitute on a new model is a new sig, the eval
  gate still validates it before scale (adaptation can't quietly change the task). CLI: `spendguard lanes --balance |
  --propose <intent> <model> | --confirm <intent> <substitute>`. Candidates come from config `advisor.lane_models`
  (no hardcoded model list). Guarded by `tests/test_lane_substitution.py`. Remaining increment: reactive
  lane-exhaustion failover (route on a lane error, not only proactively).
- **Proactive lane-utilisation brain (`lane_balance`) — stage 1 of load-balancing across subscription plans.**
  `lane_utilization()` reports per-plan **est-value ÷ plan fee this month** so the coming router — and the user via
  `format_utilization()` / (planned) `spendguard lanes --balance` — can see which flat-fee plans are **HOT** (shed
  from) vs **IDLE** (absorb overflow): on the live ledger, claude-code **9.98×** vs codex/gemini/zai **0.00×**.
  Reuses the receipt's own per-source cache + re-windowing, so the numbers MATCH the receipt and inherit its
  stale-cache guard. HONEST by construction: this is est-VALUE utilisation, **not** the provider's true remaining
  quota (Anthropic Max weekly/5h limits aren't API-exposed) — a capacity-pacing signal, with the reactive lane
  error as the hard exhaustion backstop. Thresholds are config (`advisor.lane_hot_ratio` / `lane_idle_ratio`);
  per-lane fee is exact via `subscription.lane_plans` else an even split of the plan total (flagged, never shown as
  exact). Sensing only — the routing decision, the `_call_once` dispatch wiring, and the model-proposes-you-confirm-
  once substitute registry are the next stages. Guarded by `tests/test_lane_balance.py`.
- **Lifecycle EVAL gate — the quality checkpoint above the shape-test (`bulkgate`).** The test-first gate now
  enforces the full **estimate → test → EVAL → run** lifecycle: a scale run (est ≥ `gate.bulk_min_usd`, default
  lowered 0.50 → **$0.25**, AND multi-unit so there is a sample) is authorized only when the call-class sig has a
  fresh estimate, a shape-verified test, AND a fresh **passing eval** — a STATED bar plus an **agentic verdict** on
  the test sample (an LLM judge = `config.advisor_judge_model` / `gate.eval_model`, caged as the `spendguard:eval`
  meta intent). The eval VERDICT is a judgement (the LLM decides it, never a keyword); the gate's CHECK ("does a
  fresh passing eval exist?") is the only mechanical part. A bar is REQUIRED (an empty bar is refused — no
  rubber-stamp); an unparseable judge reply is FAIL-SAFE (treated as FAIL); a failing eval keeps scale blocked until
  a passing one exists (iteration is free). New surface: `record_eval` · `eval_job` · `gated_batch().eval(bar=…)`;
  new columns on `gate_ledger` (additive). Config: `gate.require_eval` (default on; set false to keep the
  estimate+test-only gate while a repo adopts evals) and `gate.eval_model`. Rollout unchanged —
  `SPENDGUARD_ENFORCE=warn` (default) logs would-block, `block` enforces. Guarded by
  `tests/test_lifecycle_eval_gate.py` (offline gating) and proven end-to-end by `scripts/lifecycle/demo_eval_gate.py`
  (a real Haiku judge PASSES a good sample and FAILS a bad one against the SAME bar — an agentic verdict, not a
  rubber-stamp).
- **Gemini subscription lane** — spendguard's own Gemini-model meta prompts can ride the Google **Antigravity**
  plan (the `agy` CLI) at $0 billed, mirroring the existing `claude-code` and `codex` lanes: `GEMINI_API_KEY` +
  `GOOGLE_API_KEY` are stripped from the child so a plan call can never silently become a metered charge, usage
  is read by field name, and any failure (CLI missing, quota, parse mismatch) degrades to the metered API — the
  lane can break, the advisor cannot. Set `advisor.executor` to `gemini`/`pool`; `spendguard doctor` and
  `spendguard lanes --probe` show activation. (Antigravity replaces the individual Gemini CLI login retired
  2026-06-18.)
- **`spendguard.llm_files` — an input-completeness guarantee, the twin of the max_tokens/output guard.**
  `attach_whole(path)` / `attach_many(paths)` read a WHOLE file (by PATH, so a caller cannot pre-truncate),
  stamp a header the model also sees (`sha256`, line + byte count, `COMPLETE`), and reconstruct the source
  byte-for-byte before returning — raising `PartialFileError` (fail closed) or `FileNotFoundError` rather than
  ever emitting a starved prompt. Reachable through the one sanctioned path, `adapters.call(model, prompt,
  files=[…])`, which assembles the prompt through it. Symmetric to the output guarantee (a reply is never read
  as a short answer when it was truncated); the two are cross-referenced in code so they stay discoverable
  together.
- **Input bounded by the model's real context window on BOTH call paths.** The SDK-adapter guard
  (`adapters._input_fits`) now bounds the prompt by `pricing.max_input_tokens` — the model's published input
  window — instead of only the mostly-empty measured char ceiling, matching what `vendor_call.call` already
  enforced. Both paths count the window with the same accurate, image-aware tokenizer the gate uses (was a
  `chars//4` proxy in `vendor_call`), so a large prose document that actually fits is no longer false-refused,
  and an over-window prompt is refused with the real numbers before it bills. INPUT and OUTPUT are now stated as
  INDEPENDENT axes throughout the token-handling code (input↔`max_input_tokens`, output↔`max_output_tokens`;
  neither constrains the other), with a behavioural guard test (same payload refused under a small window and
  accepted under a large one; output budget identical for a tiny vs a huge fitting input) — to end the recurring
  confusion of reading an OUTPUT figure (the 32k floor, a 4k estimate constant) as an INPUT cap. Stale
  `max_tokens=512` / `else 2048` comments that no longer matched the code were corrected.

### Fixed
- **Realtime-oracle hardening** (from a 4-vendor honestreview of the realtime-reconstruction feature, findings
  verified against the code): Anthropic **cache-creation tokens are now priced** — `pricing.cost_or_unpriced` /
  `realtime_cost` / `batch_cost` gained an optional `cache_creation_tok` (billed at `CACHE_WRITE_5M_MULTIPLIER` ×
  input; default 0, so every existing caller is unchanged), and the realtime oracle passes it — they were dropped
  before, undercounting the recorded realtime $. The paged admin-usage fetch now **fails loud at its page cap**
  instead of silently truncating (a truncated slice reads as "less spend"). A malformed usage bucket (no
  `starting_at`) or a segment with no session id is **skipped with a trace**, never KeyError-aborting the whole
  oracle. Guarded by `tests/test_realtime_oracle_hardening.py`.
- **The z.ai GLM Coding Plan lane now appears in `spendguard doctor` / `lanes` / `--probe`.** It was routable
  (executor `zai-coding` / `pool`) but invisible in the activation surface, because `lanes.status()` assumed a
  host CLI and the z.ai lane is key-based (an HTTP endpoint + key, no binary). A lane now declares CLI-vs-key by
  whether it exposes `_bin`; the z.ai lane reports readiness from its plan key (`ZAI_CODING_API_KEY`, or the
  account's `ZAI_API_KEY`) and renders as `🟢 ready (zai key)`. Guarded in `tests/test_lanes.py`.
- The Gemini lane's usage extractor is named `_usage_from_result` (it had collided with `litellm_adapter._usage`),
  the lane-status test now exercises every subscription lane (not just claude-code/codex), and the shared
  lane-protocol method names (`_bin`/`available`/`run_prompt`) were re-adjudicated **agentically** as PROTOCOL in
  the name registry now that a fourth lane implements them (`_bin` moved COLLISION → PROTOCOL).

## [0.10.0] — 2026-08-15

A large release: an exact-Decimal single-ledger cutover, a stable cross-LLM surface, and a 4-LLM self-review
of the whole client that fixed 16 verified-HIGH and ~50 verified-MEDIUM defects — each confirmed against the
code and regression-tested.

### Added
- **`spendguard.ask` — the ONE stable cross-LLM surface.** Ask N models the same prompt and get an HONEST
  `AskResult` (only OK results carry text; a failure can never be read as an answer), with estimate-first budget
  admission (`budget_usd` → `BudgetRefused` before spend) and a caller-chosen panel size (`n=`). CLI:
  `spendguard ask "…" --vendors a:m,b:m --n 2 --json`.
- **`spendguard serve`** — the ask surface over localhost HTTP (`POST /ask`, `GET /health`, `GET /metadata`) for
  any tool/language. Safe by default: localhost-only; a network-exposed bind refuses to start without a token.
- **Dispatch governor** — bounded per-vendor/lane concurrency + optional RPM + cross-process lane co-governance
  (flock slots), wired into the one `vendor_call` chokepoint so fan-outs queue instead of thrashing or 429-storming.
- **Full failure detail on every non-ok `Result`** (for external consumers like honestreview): `http_status`,
  `provider_error` (the provider's own body), `attempts`, `text_head`, serialized under stable names
  (`elapsed_s`, `finish_reason`, …). Two new failure kinds — **`overloaded`** (429/529, transient) and
  **`payload_rejected`** (400/413/4xx, permanent) — split off from `transport_error`, and transient classes
  now **auto-retry with jittered backoff** honoring `Retry-After`, never past the total deadline.
- **Error-aware subscription lanes** for the panel vendors — the API *outcome* decides lane-unsuitable
  (learn a size ceiling, keep the lane) vs lane-down (cool it), instead of one opaque cooldown.
- **Chunked test runner** (`scripts/test/chunked_suite.py`) — the suite runs in chunks with real per-file exit
  codes, so a green result can never be masked behind a pipe.

### Changed
- **Money is now EXACT DECIMAL in a single ledger (`spend_events`, schema v6).** The old `charges` table and
  micro-integer money were retired via a faithful, sum-proven migration; `budget` is a thin facade over
  `spend_events`, and every reader/writer was repointed. (Fixes the rounding-drift class F6/F7.)
- **Anthropic batch cost is cache-aware, end to end.** The reconcile re-price computed cost from input/output
  tokens ALONE, silently dropping `cache_read_input_tokens` + `cache_creation_input_tokens` and undercounting
  cache-heavy spend; the breakdown is now stored and re-priced. The invented batch cache-read rate (three
  independent copies) was replaced with the provider-published rate, in the pricing table, once.
- **Estimates in library code take their output size from measurement** (`expected_output`), never a literal
  `max_tokens` — an unused cap is free and a low one only destroys the answer, so it was never an expected cost.

### Fixed
- **4-LLM self-review → 16 verified-HIGH defects**, e.g.: private `scope="private"` insights were still pushed
  (`and False` dead guard); a SaaS host check matched a *prefix* not the host (`localhost.evil.com`); the
  spend-event writer was fail-OPEN (now dead-letters) and shared a `_conn` across a fork; `schedule` wiped the
  crontab on an ambiguous `crontab -l` failure; a sqlite↔GIL **deadlock** in the money ledger under concurrent
  fan-out; `spendguard migrate` after the cutover would EMPTY the ledger (now refuses).
- **~50 verified-MEDIUM defects** across ~40 files (worked line-by-line off the finding texts): swallowed
  exceptions on spend/trust paths; leaked file/db handles; honest CLI dispatch + exit codes (a failed
  provider-billing fetch is `unknown`, exits non-zero, never a silent `ok`); one bad JSONL line no longer aborts
  a whole batch; semcache atomic upsert + legacy-dup migration + system-aware dedup key; deterministic
  provider routing by longest prefix; deid maps floor entity names to Presidio's; realtime attribution split an
  hour PROPORTIONALLY across active projects instead of winner-take-all; `estimate-divergence` refuses when a
  verdict is UNJUDGED, not just when it's wrong.
- Deleted Codex sessions are pruned from state (stale est-value no longer accrues forever); `brief`'s computed
  quality-bar is actually returned; the fail-closed `REQUIRE` probe covers litellm / google-genai / vertex, not
  just openai/anthropic.

## [0.9.0] — 2026-08-04

### Fixed — the estimator no longer reads `max_tokens` as "expected output"
- `max_tokens` had three readers, each meaning something different by it: the API a hard ceiling, a pipeline a
  truncation risk, **the estimator an expected cost**. That last one was always wrong — you are billed on tokens
  GENERATED, never on the cap — but it stayed invisible while everyone set a cap. Remove the cap (the correct fix
  for a different problem) and the estimate collapsed: `out_tok 0`, so an 800-page job with a true cost of
  **$28.16 estimated at $4.16**. Under-estimating is the sign that walks past a cap unchallenged.
- **`expected_output.py`** decides it from measurement instead: the class's learned **p90** of COMPLETE outputs →
  the caller's `max_tokens` as their own hard bound → the model's published `max_output_tokens` → **UNKNOWN, said
  out loud, never 0**. Wired through all six estimator paths (realtime chat · Responses · Anthropic messages ·
  both batch estimators · the submit gate), each proved by what it RETURNS rather than by what its source says.
- **p90, not p99×1.5.** The cap-sizing recommendation is a worst case whose job is to size a termination bound;
  using it as the expected cost over-states ~4× (measured on a real class: p90 2,419 vs recommend 9,422). Two
  numbers, two jobs — the same separation, one level down.
- **A published ceiling equal to the context window is rejected as unpublished.** 961 of 2,572 upstream entries
  copy `max_input_tokens` into `max_output_tokens`; returning that would assume a 1M-token response and inflate
  every estimate. A field meaning one thing read as another — the same root as base64-as-tokens.
- The estimate line now states the output basis where a cap decision is actually read: `⚠ output: UNKNOWN … this
  is a FLOOR`, or the ceiling named as a worst case.

### Fixed — truncation measurement was a ratchet pointing the wrong way
- `maxtokens()` computed percentiles over ALL outputs including truncated ones. A truncated output was cut AT its
  cap, so it measures the cap, not the work: the more a class truncated, the lower its measured p99 went, and the
  lower the advice went with it. Percentiles now come from COMPLETE outputs only, and the recommendation is
  floored above any cap that already truncated. On a real class this moved the advice from chasing itself
  downward to **9,422**.
- The truncation warning fired **once per truncated call** — 327 identical lines on one real class, which is a
  warning nobody reads. It now announces once per class and again at decade boundaries, carrying the **rate**
  (the actionable number) and the fix.

## [0.8.9] — 2026-08-04

### Fixed — Moonshot batch was under-priced by 17%
- Batch rates fall back to 50% of realtime when upstream publishes none — the OpenAI/Anthropic convention. **Moonshot
  bills 60%** (https://platform.kimi.ai/docs/pricing/batch.md), so every batch-capable Moonshot model was recorded at
  0.5× where the truth is 0.6×. Under-pricing is the dangerous direction for a spend gate. `sync` now applies a
  per-provider batch fraction; only providers with a PUBLISHED multiplier are listed, and an explicitly published
  batch rate still wins over any fraction.

### Added — kimi-k3 is priced, from the vendor's own page
- `$3.00/1M` in (cache-miss), `$15.00/1M` out, `$0.30/1M` cache-hit — from
  https://platform.kimi.ai/docs/pricing/chat-k3.md, recorded with that URL as its stored `_source`. Its batch rates
  are set to STANDARD, not discounted: Moonshot's Batch API does not support kimi-k3 at all, so a discount there
  would price a mode the model cannot use.

## [0.8.8] — 2026-08-04

### Fixed — an unknown price no longer records as $0
- A model spendguard cannot price (e.g. `kimi-k3`, absent from all 2,391 synced entries) recorded its calls at
  **$0 with a stderr warning**. The warning scrolls away; the ledger then says $0 forever — and $0 is a claim
  that the work was free, which is the one thing we know it wasn't. Such calls are now recorded **UNPRICED**:
  tokens kept, excluded from every total (so nothing reads as free), and named on the receipt with the exact
  command that fixes them. It is the mirror of quarantine — that holds money which cannot be real, this holds
  real usage whose price is unknown.
- **122 upstream entries carried a ZERO token rate, and those were worse**: `price()` SUCCEEDED on them, so
  real spend recorded at $0.00 with no warning at all. `sync` no longer caches an entry whose rates are
  non-positive — a zero is a MISSING price, not a free one — and reports how many it skipped.
- **`spendguard price <model> --in <$/1M> --out <$/1M> --source '<url>'`** supplies a verified rate.
  `--source` is mandatory and stored with the entry: spendguard never invents a price (an invented glm-5.2 stub
  once under-priced a model ~40%), so provenance is the price of entry. Non-positive rates are refused for the
  same reason `sync` now skips them.

## [0.8.7] — 2026-08-04

### Added — realtime output contracts (the batch check, for a lane that cannot be gated)
- `with spendguard.context(intent=..., contract=["patient_id", "findings"])` validates EVERY realtime response
  against the declared shape as it is recorded. A batch can be refused before spending; a realtime loop cannot
  — the money goes call by call — so this reports **early and loudly** instead of gating: the first failure
  prints while the loop is still running, naming the call number and the reason, and the flow receipt reports
  the tally. Opt-in and free when unused; a contract that raises can never break the caller's loop.

### Added — realtime is now cross-checked BOTH ways, with NO admin key
- The comparator is the gate's **own call log**, written locally at call time. It is a floor, not a bill, but it
  proves the thing nothing was checking: that the ledger does not claim MORE than the gate ever observed
  (invented money), and that logged calls are not vanishing before the ledger (dropped recording). Admin keys
  stay a DEV-only cross-check — real use must never need one, and this path never touches them.
- Its first run compared a month of ledger against an all-time log and reported $226 missing that was never
  missing. The window is now required to match, and the docstring says why: an alarm that cries wolf is worse
  than no alarm, because the next real one gets ignored.

### Fixed — a spread artifact is no longer labelled as a finding
- `reconcile-ledger`'s per-day rows called days "over-covered"/"under-covered" when reconcile had merely spread
  backfill across provider-usage days rather than the days the gate recorded on. Days carrying backfill are now
  named not-comparable, and only stand-alone days get a verdict. The NET remains the number that means
  something.

### Fixed
- A flow's contract tally no longer leaks past its own `with` block (nested flows keep their own).

## [0.8.6] — 2026-08-04

### Fixed — lane parity (the asymmetry the last release introduced)
- The impossibility rail shipped in 0.8.4 covered the two BATCH estimators only. **Realtime now carries it too**
  (one request, so the bound is `in_tok` vs the context window). This matters because realtime records from
  actual usage when the SDK returns it and falls back to the ESTIMATE when it does not — the same path that
  produced the invented $54.51 — and the rail also catches a misread `usage` field, which no estimator fix
  would.
- **Remote compute had no plausibility rail at all.** `gpu_port` now rejects derived rate rows that cannot
  describe real usage: negative durations, more than 24h attributed to one instance-day, and start timestamps
  in the future (the seconds-vs-milliseconds mistake). Provider-BILLED rows are never judged — their number
  outranks any derivation of ours.
- **Stream accounting failed SILENTLY.** The stream done-handler swallowed every exception, so a broken
  recorder dropped a call's realtime spend with nothing said. Still fail-open — a recorder must not break the
  user's stream — but now loud about exactly what was not recorded.

### Added — basis labels: every number says what KIND of number it is
- `charges.basis` ∈ `estimate · billed · assumed · reconstructed`, stamped at write time by the writer (who
  knows) rather than inferred by the reader (who cannot). Batch submits are `estimate` — a max_tokens ceiling
  until true-down; realtime is `billed` when the provider returned usage and `estimate` when we fell back;
  reconciliation rows are `billed`. Rows written before the column read as **unlabelled**, never quietly as
  billed. The receipt shows the breakdown under the total: *"basis of the Actual $: billed $X · estimate
  (ceiling until reconciled) $Y · unlabelled $Z"*.

### Added — a behavioural matrix over every cost aggregator
- `tests/test_ledger_marker_matrix.py` pins WHICH rows each of the eleven aggregators counts — quarantined,
  reconciled, true-down, meta — by seeding distinct power-of-two amounts and decomposing each total. Not by
  grepping for a marker name, which a query can mention without using. The right answer genuinely differs per
  reader (the push payload needs backfill; `gate_batch_cells` must exclude true-down or it nets twice), so the
  matrix is the reviewed answer and the arithmetic enforces it. New aggregators fail the test until declared.
- It immediately found a real bug in the repair tool from 0.8.5: `charges.ts` has SECOND granularity and up to
  six charges share one second, so `quarantine --ts` could have tagged five innocent rows. It now targets by
  **rowid** and REFUSES an ambiguous timestamp instead of guessing.

## [0.8.5] — 2026-08-04

### Added — the test that authorizes a bulk run now has to PROVE something
- `test_job`'s verifier was optional, and `verify_fn=None` recorded `verified=1` ("None → trust that it ran").
  A full paid batch could therefore be authorized by a sample that proved only that the API returned something
  — the same DONE-not-CORRECT shape as counting base64 as tokens, and as a leak check that watched one
  direction. **No contract and no verifier is now recorded UNVERIFIED**, with a stderr line saying so. The run
  is still allowed under `warn`/`off` and via `GATE_FORCE=1`; the gate simply stops claiming a verification
  that never happened.
- **`output_contract.py`** — declare the shape once, check it against a real sample:
  required keys · `"json"` · a JSON-Schema-lite dict (`type`/`required`/`properties`/`items`) · any callable.
  **Every item** of the sample is checked, not just the first: the failure that costs money is item 1 parsing
  and item 400 arriving with a sentence before the JSON. Output that only parses after stripping a code fence
  or preamble is counted as **salvaged**, never silently as clean — the downstream parser may not cope, and you
  would find out mid-batch.
- **The test is bound to its contract AND its data.** `gate_ledger` now stores the contract's identity, a
  fingerprint of the sample's inputs, and what the sample actually did (parsed / salvaged / failed / the first
  real failure). Change the contract and the authorization expires ("tested v1, ran v2"); test on three toy rows
  and it will not authorize a run over the real corpus. `check_bulk`'s block message names which of those
  failed and quotes the actual failure.
- Format only, by design: this decides whether output parses into the declared shape. Whether an answer is
  *correct* is a judgement and stays with the agentic quality path.

## [0.8.4] — 2026-08-04

### Fixed — the leak check now watches BOTH directions
- `reconcile-ledger` reported "✓ no material leak" on a ledger claiming **235% of what the provider billed**. It
  only ever measured provider-truth-not-in-the-ledger; money the ledger *invented* had nothing looking at it, which
  is how an impossible $54.51 sat unnoticed for three days. `_compute` now also measures **overhang**
  (accounted − provider), at the same materiality bar, and both the report and the one-line status say so. Some
  overhang is expected — batch estimates are max_tokens ceilings until `true_down` nets them — so the message
  names that first and points at reconcile; what survives a reconcile was never real.
- **Quarantine reached only two of eight cost aggregators.** The first pass fixed `spent_since` and
  `by_provider_day` and missed `by_day` (what the leak check reads — so the leak view still counted the invented
  $54.51) and `by_dims` (the SaaS push payload — so the org dashboard would have received it). All eight now
  exclude it, and a guard test scans the module for any `SUM(cost) FROM charges` query that doesn't, rather than
  trusting a list someone has to maintain.

### Added — the impossible-estimate rail (the other half of the base64 bug)
- Fixing the estimator stopped NEW bad numbers; it did nothing about the one already recorded. A batch went into
  a real ledger at **48,110,544 input tokens for 10 requests** — 4.8M each against a 1M context window — became a
  **$54.51 charge** on a real project, and nothing objected. `reconcile-ledger` stayed quiet too: its leak check
  only ever looked for money that was MISSING, never money that was INVENTED.
- **`gate._implausible_estimate`** now rejects that class outright. A request larger than the model's published
  context window is refused by the provider, so an estimate implying one describes a broken estimator, not a
  batch — a physical bound, not a tuned threshold. When the limit is unknown it says nothing rather than invent
  one. Limits come from the LiteLLM table spendguard already syncs (it is literally
  `model_prices_and_context_window.json`; `sync` now passes the context fields through, same gap `unit_models`
  had) and are read via `pricing.max_input_tokens`.
- A caught estimate is **recorded and QUARANTINED**, never dropped: the row keeps its amount for forensics but is
  excluded from `spent_since`, from `by_provider_day` (so reconcile compares like with like), and from the
  receipt total — where it is **shown as an explicit exclusion** rather than silently vanishing.
- **`spendguard quarantine`** lists batch charges with the per-request arithmetic beside each one, and
  `--ts <ts> --reason <why>` tags a single row. Operator-driven on purpose: the request count behind an old
  batch row is not always recoverable, and a repair that guessed the denominator would repeat the bug it is
  repairing. The change is written to `spend_audit` with its before/after.

## [0.8.3] — 2026-08-04

### Fixed
- **The pre-spend estimate counted base64 image bytes as tokens — every vision batch was refused ~25–50× too
  early.** Each estimator `json.dumps()`'d a message's content and counted the result as text, so a vision
  request was charged for its ENCODED PAYLOAD instead of its pixels. Measured against real Anthropic billing:
  200 448×448 panels estimated 10,174,860 input tokens against **234,300 billed** (26×); a 100-image filmstrip
  batch was 23× over. An 800-page chunk estimated **$71.40** where the true cost is ~$2.17. A cap compared
  against that number blocks work that costs pennies, which is how a gate stops being used.
  New `content_tokens.py` counts what providers actually charge for — pixels, not bytes: Anthropic
  `(w×h)/750` after the ≤1568px downscale, OpenAI's base+tiles after its rescale (with `detail: low` and the
  published gpt-4o-mini multiplier). Dimensions come from the image HEADER — a ~96-byte decode regardless of
  file size — so a 12 MB image costs the same to measure as a 12 KB one. PDFs are counted by PAGE, not by
  byte. When pixels are genuinely unknowable (a remote URL we won't fetch) it falls back to a documented flat
  per-image estimate and says so; it never falls back to measuring the payload.
  Wired into **every** estimator — realtime chat, the Responses API, OpenAI batch `.jsonl`, Anthropic batch
  requests, and the standalone submit gate — so no path is left counting bytes. `estimate_jsonl_cost` now also
  reports `media` / `media_units`.
- **The receipt reported LAST month's plan value under the heading "spend this month."** `stamp_est_value` froze
  today/week/month at stamp time, so a receipt rendered weeks later replayed the stale window as current — on this
  machine, $8,935 (June) where July was $6,758. The cache now keeps 40 days of per-day detail and the reader
  re-buckets against ITS OWN windows, so the number is right however old the stamp is. A pre-0.8.3 frozen record
  can't be re-bucketed, so it is labelled `⚠ STALE`, with its age and the command that re-stamps that specific
  source (`spendguard cc` / `codex` / `chat` — never an invented one). The marker hangs off the PLAN USAGE row,
  not TOTAL: actual $ is read live from the ledger every render and is not stale.
- `spendguard run -- python job.py` (the line in every quick-start) dies on macOS, which ships `python3` and no
  bare `python` — the first copy-paste a new user makes hit a bare "command not found". It now names the binary
  this host actually has and echoes back the corrected command with their own args. Still a SUGGESTION only: the
  runner never execs a binary the user didn't name (same fail-loud-at-the-pin rule as `config.resolve_cli`).
- CHANGELOG dates for 0.8.0–0.8.2 said 2026-07-16; all three were tagged 2026-07-30. Corrected to the tag dates.

## [0.8.2] — 2026-07-30

### `spendguard sources` — one discovery, three signals, no interrogation
- "How do I get my tool supported?" now has an answer that isn't "wait for us": a **transcript-source PORT**
  (`sources.register`, same shape `gpu_port` uses for RunPod/Modal/Lambda). A source declares `NAME` / `detect()`
  / `read()`, registers from a `spendguard.providers` entry point, and appears in **both** `sources` and `scan`
  with zero changes on our side. A broken source warns once and is skipped — never fatal. Documented as Level 4
  in docs/PROVIDERS.md; `scan` now goes through the port instead of hardcoding two readers.
- **`spendguard sources`** answers "where can this machine spend?" from three signals it can see without asking:
  providers with a resolvable key (split LLM vs remote compute — both real $, different caps and reconcilers),
  agent tools on disk, and interpreters with an LLM SDK installed (gated or not, reusing `coverage.audit`).
  Local, free, no LLM, ~1.4s. **It never reads your source code** — checking installed packages and known session
  dirs answers better than grepping repos for `import openai`, and is far less invasive. Keys are reported as
  present/absent; the value never appears in output or JSON.
- `scan`'s empty state no longer dead-ends: a machine with no agent transcripts now sees its providers and its
  ungated venvs, with the next command, instead of "nothing to scan yet".
  Guard: `tests/test_sources_port.py` (24 checks incl. a third-party source appearing end-to-end, a broken source
  being skipped, and the no-source-code / no-network / no-key-leak boundaries).

## [0.8.1] — 2026-07-30

### Fixed — three deferred findings, all of them "the number changes depending on how you ask"
- **UTC/local month-boundary drift.** Every ledger day-key is written in UTC, but all **15** default `since`
  windows were built from `date.today()` — LOCAL. West of UTC that makes the month boundary wrong for 7-8 hours
  around the 1st, so `trust`, `close` and the leak check computed a residual that **changed with the time of day
  and then silently self-corrected** — the hardest possible bug to chase in an accounting tool. One helper
  (`config.month_start_utc()` / `today_utc()`), used by all 7 modules; a guard fails if any module ever derives a
  money window from local time again.
- **Unpriced units were silently $0 in the PRE-SPEND path.** `_est_usd_images` / `_est_usd_speech` returned $0 on
  an unknown model with no warning, while their `_act_*` twins warned. That estimate feeds the CAP check — so an
  unpriced image/TTS model could never trip a cap, and the user was told only *after* the money was gone. Exactly
  backwards for a pre-spend gate. Both now warn (deduped per model), still returning $0 rather than a guess.
- **`--help` / `--version` didn't exist.** The 9-line module docstring — 10 of 60+ commands — printed for every
  help request, every version request and every typo, always exiting 1. Now: grouped help by task (start here ·
  see the money · spend less · teams · setup), `--version`, exit 0 for explicit help, exit 2 + did-you-mean for a
  typo. A guard asserts every advertised command really dispatches, so help can't drift from the code.
  Guard: `tests/test_deferred_fixes.py` (28 checks).

## [0.8.0] — 2026-07-30

### Fixed — plugin discovery WARNed on every import under Python 3.9 (our own minimum)
- `entry_points(group=…)` is 3.10+; on 3.9 it raises TypeError, so `[spendguard] WARN provider-plugin discovery
  failed` printed on **every import** for anyone on the minimum supported version. Now falls back to the 3.9
  dict API. Found by the new "a fresh import is silent" assertion, not by reading the code — which is the whole
  argument for that assertion existing.

### Import-name shadowing is reported in `doctor` (quietly), and a stale artifact removed
- `src/spendguard.egg-info` — a leftover from the v0.2.0 dist rename — was still claiming the `spendguard` import
  name in the source tree, and every interpreter that loads this repo's `src/` saw it. Deleted (it is a build
  artifact and already gitignored). That is what the check found on its very first run.
- `spendguard.which_package()` / `shadowing_dists()` report which distributions provide the import name;
  `spendguard doctor` shows a line only when something other than llm-spendguard claims it. **Deliberately silent
  at import** — the first version printed an ambient stderr warning on every interpreter start, which fired during
  unrelated work in another repo for what was a stale build artifact. Diagnostics belong in the diagnostic command.
- README documents the `chat` extra properly instead of leaving it to be guessed at: opt-in twice, exactly which
  cookie entries it reads, that the AES key comes from your own Keychain (which prompts you and which spendguard
  cannot bypass), that the token is never logged/printed/pushed, the 0600 cache + TTL, and how to skip it.
  Naming stays as decided: dist `llm-spendguard`, import + CLI `spendguard`, domain llmspendguard.com.
  Guard: `tests/test_import_name_shadow.py` (13 checks, incl. "a fresh import is silent").

### `spendguard scan` — a first run that costs nothing and takes 10 seconds
- The front door was `pip install` → `install-hook` → `doctor` → edit your script → run it gated: four steps and a
  venv mutation before a single number. And `report`, the obvious first command, does a live provider-billing pull
  measured at **over three minutes** on a keyless install — a first impression that hangs is worse than none.
- `spendguard scan` reads the Claude Code / Codex transcripts already on disk and prints what that work costs at
  API rates. **No key, no network, no LLM call, no writes outside SPENDGUARD_HOME** — safe to run via
  `uvx --from llm-spendguard spendguard scan` on a machine you don't own. Measured 8.7s cold on 970 sessions.
  It presents the EXISTING readers rather than re-parsing transcripts, and keeps the two axes separate: est plan
  value is labelled as such, shown beside a $0.00 billed line, and never summed.
  Guard: `tests/test_scan_firstrun.py` (21 checks incl. no-network/no-LLM assertions on the module source).
- `ACCURACY.md`: the error rate against provider truth, with a reproducible worked example (batch exact; realtime
  +4.4% over two months) and an explicit **what we do NOT capture** list. Nobody else in this category publishes
  one — the best of them tell you to check an invoice by hand.
- README front door rewritten: `uvx` scan first, the four things nobody else does, a **"what leaves your machine"**
  table (local-only default; LLM attribution and team sync both opt-in), and the stale
  `pip install llm-spendguard # once published to PyPI` line finally removed — it had been on PyPI for 12 releases.
  GitHub description + topics set (the repo card was blank).

### README split: 50K → 13K, nothing dropped
- The README was 49,879 chars / 44 headings — a stranger decides in under 30 seconds, and the one genuinely novel
  capability sat below heading 30. The CLI reference moved to **docs/CLI.md** and the knob-by-knob configuration +
  subsystem prose to **docs/REFERENCE.md** (both in the docs-site nav); the README keeps the pain, the first
  command, the four differentiators, what-leaves-your-machine, install, safety and a "where to go next" table.
- Three claims corrected while moving them: the gate is no longer described as auto-installing via
  `sitecustomize.py` (that's the opt-in now — the wrapper is the default), the team dashboard is **live** rather
  than "in development", and a `#configuration` anchor that no longer resolved now points into the reference.

### `spendguard run -- <cmd>` is the new default way to gate (startup hooks are no longer step one)
- `install-hook` writes `sitecustomize`/`usercustomize` into a venv. On **2026-03-24 litellm 1.82.8 shipped a
  malicious `litellm_init.pth`** that ran a credential stealer at every interpreter start; startup-hook abuse is
  now MITRE T1546.018, endpoint tools ship detections for site-customize file creation, and PEP 648 (which would
  have blessed a sanctioned version) was rejected. A cost tool in the same category as the compromised package
  should not ask strangers to let it write startup hooks as step one.
- `spendguard run -- python job.py` does what `ddtrace-run` / `opentelemetry-instrument` do: a generated bootstrap
  dir on the CHILD's PYTHONPATH, then exec. Nothing is written into site-packages, nothing persists after the
  process exits, the effect is scoped to that one command, and not using the wrapper is the complete uninstall.
  It CHAINS to a host's own sitecustomize instead of shadowing it, is fail-open, and `spendguard run --show`
  prints the exact bytes that will execute (generated locally — never downloaded). `install-hook` remains
  supported and is still the most complete option for a machine you own; it is now the documented opt-in.
- A missing prerequisite is now ONE clean line instead of a traceback: `cli.main` wraps the dispatch and catches
  RuntimeError (the `KeyMissing` base) — `spendguard report` on a fresh install used to dump 14 lines ending in
  `KeyMissing` while the reconcile branch handled the identical condition properly. Also handles broken pipes
  (`spendguard report | head`) and Ctrl-C.
  Guard: `tests/test_runner_wrapper.py` (24 checks incl. an end-to-end proof that a child is armed before its own
  code runs, only under the wrapper, and that a host sitecustomize still executes).

### The gate's cost warning is a budget signal again (reported ~27× over)
- A batch that billed $0.60 warned at ~$16. The RATE was right (batch_cost); the OUTPUT assumption was not — both
  estimators sum each request's `max_tokens` as if every request runs to the limit, while real fill is ~40-55%.
  The gate now attaches the LEARNED expectation (`calibrate`'s already-measured fill/opi quantiles) and every
  human-facing line leads with it: `~$0.60 likely · $1.10 p90 (learned from 1,666 obs @model) · ceiling $16.20`.
  The CAP still compares the ceiling on purpose — a cap must bound what COULD be spent — and the over-cap prompt
  now says "could reach $X if every request runs to its max_tokens (likely ~$Y)". No calibration → the ceiling is
  shown and NAMED a ceiling; a fabricated "likely" is never invented, and a failing learner never reaches the gate.

### Key-missing errors name keys.env, not the legacy .env
- Four user-facing messages (gate doctor, both reconcilers, the install-hook tail) told users to add keys to
  `~/.spendguard/.env` — the LEGACY path, still read for back-compat but created by nothing — while `init`
  scaffolds `keys.env`. Users were sent to write a file the tool doesn't make. All four now print the resolved
  `config.KEYS_ENV`, and a guard fails if any source file ever prints legacy-.env instructions again.
  Guard: `tests/test_estimate_signal.py` (21 checks).

### `spendguard config set` works (it was a documented NO-OP) + honest subscription line
- `config set <section.key> <value>` was documented in four places — including step 5 "Set caps that matter" of
  the docs-site quickstart — and did nothing: `cmd_config` never read argv, so it printed the config table and
  exited 0. A new user "set" three caps on a caps tool and set none. Now registry-driven: writes the store each
  setting's schema names, coerces + validates by `kind`, `null` unsets (back to the default), did-you-mean on a
  typo, refuses secrets (→ keys.env) and knobs another file owns, and warns when a live env var still overrides.
- The receipt's two-axis table DROPPED the `subscription_assumed` flag: an ASSUMED $400 default was printed as
  fact in the column headed **Actual $**, and hardcoded "Subscription (Max + Pro)" even for someone on a single
  $20 plan. Now the row + TOTAL carry `*` with a footnote naming the exact fix command, and the label is built
  from the RESOLVED plans. New registered knobs `subscription.plan_usd` / `subscription.plans` — the footnote's
  fix command previously pointed at a setting `config set` couldn't set.
  Guard: `tests/test_config_set.py` (24 checks, sweeping all 59 registered knobs).

### Moonshot / Kimi is a first-class provider — and vendor-hosted ids finally price
- **Kimi**: `MOONSHOT_API_KEY` + `https://api.moonshot.ai/v1` (OpenAI-compatible). Prefixes cover the whole
  family (`kimi*`, `moonshot-*`), so kimi-k2.5 / k2.6 / kimi-latest — and any future Kimi id — route and
  price themselves the day the synced table carries them: no code change, no hardcoded rate. Mainland-China
  accounts override the base_url with `register_provider()`.
- **The bug that made "breadth" a lie**: the synced LiteLLM table keys most non-first-party models as
  `vendor/model` (`moonshot/kimi-k2.5`, `zai/glm-4.6`) while callers pass the bare id their SDK takes — so
  `price()` raised "no canonical price" for EVERY GLM and Kimi id with a real published rate sitting in the
  cache. `price(model, provider=None)` now resolves bare ids against vendor-qualified keys (raw first, so
  `kimi-latest` isn't eaten by the `-latest` alias strip), accepts `provider:model` / `provider=` to pin a
  vendor exactly, ignores deep reseller paths (`bedrock/<region>/…`, `cloudflare/@cf/…` are a different
  vendor's resale rate), and RAISES on vendors that disagree on price rather than picking one.
- **Removed a fabricated price**: prices.json shipped a hand-typed `glm-5.2` STUB (0.6/2.2) that overrode the
  live layer and under-priced the real z.ai 5-series (glm-5 = 1.0/3.2) by ~40% — a guessed number beating
  real data in an accounting tool. The zai block is now empty by policy; unpriced ids fail LOUD.
  Guard: `tests/test_pricing_vendor_ids.py` (30 checks).

### Lane activation text warns about the API-key trap
- The claude CLI's onboarding offers to use a detected ANTHROPIC_API_KEY — choosing Yes silently meters
  every Claude Code call to the API instead of the plan (hit live during activation). The init/doctor/
  `lanes` activation instructions now say to choose No and sign in with the subscription account, and
  note that login links are one-time CLI-generated (no static URL exists to print).

## [0.7.2] — 2026-07-16

### Lane activation is now PROMPTED, not discovered (`spendguard lanes [--probe]`)
- A plan lane that isn't installed/logged in degrades silently to the metered API at call time (by
  design — never break) — which meant a user could set `advisor.executor = pool` and never learn why
  their plans weren't carrying the work. Now `spendguard init` (tail) and `spendguard doctor` print a
  per-lane activation block whenever the executor covers a lane: CLI found or the install step, login
  verified or the exact command (`claude` → `/login` / `codex` sign-in), plus the consequence line
  ("until active, prompts fall back to the metered API — billed"). `spendguard lanes --probe` verifies
  end-to-end with one tiny plan-billed prompt per enabled lane ($0).
- Auth detection is artifact-based and honest about its limits: a macOS keychain item alone reads
  🟡 unverified, never 🟢 — it can belong to the desktop app while the CLI is logged out (found live).
  Only the CLI's own credentials file (or the probe) proves a lane. Guard: `tests/test_lanes.py`.

## [0.7.1] — 2026-07-16

### Fixed
- `spendguard.__version__` reported "0.3.0" — a hardcoded literal never bumped for four releases. It now
  reads the installed package metadata (single source: pyproject.toml; source-tree fallback 0.0.0.dev0).
  Guard: `tests/test_version_dunder.py` fails on any future drift.

## [0.7.0] — 2026-07-16

### N subscriptions at once: Codex lane + executor pool (`advisor.executor = codex | pool`)
- New `codex_exec` lane runs OPENAI-model meta prompts headlessly on the ChatGPT plan (`codex exec
  --json --output-last-message`), mirroring the claude-code lane's guarantees: OPENAI_API_KEY stripped
  from the child (a plan call can never silently become metered), $0 on the billed axis
  (kind='subscription', executor 'codex'), plan value on the est-value axis via the codex pipeline,
  and {error} → fallback on ANY mismatch. Usage parses by field name from the event stream (tolerant
  of CLI schema drift; absent usage = 0 tokens, never a guess). VERIFIED LIVE: a pool call answered on
  the ChatGPT plan at $0 with real usage captured. Note the CLI's own harness adds ~13K input tokens
  per call — plan tokens, fine at meta volume.
- CLI resolution for daemons (`config.resolve_cli`): launchd/cron run with a minimal PATH that misses
  nvm/~/.local installs, so the lanes resolve their CLIs via $SPENDGUARD_CLAUDE_BIN/$SPENDGUARD_CODEX_BIN
  pin → PATH → well-known user-local dirs (newest executable wins). An explicit pin that doesn't exist
  fails LOUD — never a silent substitute. (The desktop app's embedded claude-code-vm binary is a Linux
  VM executable, not host-runnable — only real host installs count; the claude lane needs a one-time
  `claude /login` on a fresh CLI install.)
- `pool` enables BOTH plan lanes at once, provider-respecting by design: anthropic-model prompts ride
  the Anthropic plan, openai-model prompts ride the ChatGPT plan, never cross-provider substitution —
  the recorded model is always the model that answered. A lane failure (window exhausted, CLI missing)
  cools that lane for `advisor.pool_cooldown_s` (default 900s) so bursts go straight to the API.
  Guards: `tests/test_codex_exec.py`, `tests/test_executor_pool.py`.

### Per-repo keys: profiles, and per-key spend attribution
- KEY PROFILES: one global `keys.env` holds every workspace/project-scoped key as `<VAR>__<profile>`
  entries; a repo's `.spendguard.json` `key_profile` (or $SPENDGUARD_KEY_PROFILE) selects them.
  Precedence: real environment → profile entry → unsuffixed entry; suffixed entries never leak without
  their profile. Pairs with provider-side scoping (OpenAI project keys / Anthropic workspace keys) so
  the provider's own billing splits per repo and reconcile can cross-check each repo against its own
  workspace truth. (`config.load_key_files` now runs at the END of the config module so profile
  resolution can read the repo config — importers still get keys before any client is constructed.)
- KEY FINGERPRINT: every charge is stamped with the serving key's `sha256[:8]:last4` (env-resolved
  proxy, documented; LOCAL-ONLY — the roll-up push never selects it). `budget.by_key()` +
  `spendguard keys` show $ and calls per (provider, key); reconcile/true-down marker rows carry no
  key. Guard: `tests/test_key_profiles.py`.

### Subscription executor honors the chosen model tier (plan-window smartness)
- `advisor.executor = claude-code` used to run every meta prompt on the CLI's DEFAULT model (the top
  tier), silently upgrading haiku-class classify/judge prompts and burning the scarcest plan window.
  The executor now maps the requested API model to the matching `--model haiku|sonnet|opus` family
  alias — the advisor's cheapest-adequate-tier choice holds on the plan exactly as it does on the API.
  Unknown family → CLI default (degrade, never error). Guard: tier checks in
  `tests/test_subscription_exec.py`.

### Prices keep themselves fresh (`pricing.refresh_days`) + per-UNIT rates now flow from LiteLLM
- `sync.refresh_if_stale()` runs at the top of every `saas sync` (which the installed `spendguard
  schedule` agent already runs on a cadence): re-fetches the LiteLLM price cache only when it is older
  than `pricing.refresh_days` (default 1; env `SPENDGUARD_PRICES_REFRESH_DAYS`; 0 = manual only) — an
  hourly agent still refreshes at most once a day. Strictly fail-open (a failed fetch keeps the existing
  cache + curated prices.json) and reloads the in-process table so the same run already prices with
  fresh rates. No dedicated price scheduler — it rides the sync, like the true-down rides the reconcile.
- Fixed the missing pipe for unit billing: `pricing._load_units` reads a `unit_models` section the sync
  never wrote (unit-billed entries have no token rate and were dropped entirely). `sync-prices` now
  passes through per-unit cost fields ($/second, $/character, $/image — 353 models), so transcription /
  TTS / flat-rate image capture price themselves; curated `unit_prices` still win, and truly unpriced
  units still fail loud, never guessed. Guard: `tests/test_price_refresh.py` (16 checks).

### Estimate→actual TRUE-DOWN at reconcile (`ledger_sync.true_down`, rides the daily cadence)
- The gate records a batch's cost at SUBMIT time — an estimate (the batch id doesn't exist yet). The
  provider later bills the actuals per batch. Reconcile now nets the two: per (provider, model), the
  over-estimate Δ = estimates − billed (from the per-batch reconcile caches, both providers) is written
  as NEGATIVE correction rows spread proportionally across the estimate cells (project × day). Original
  estimate rows are NEVER mutated (forensic: the ledger keeps what we thought AND what it billed);
  corrections carry the REAL model + a `(true-down)` conv_id sentinel, so `by_dims` NETS them per
  dimension before any SaaS push (the server clamps negative cost — netted rows never trip it).
  Idempotent per window (cleared + rebuilt from current billed truth each run): a re-run is a no-op and
  an in-flight batch that trues down today self-heals when its actuals land. A provider whose billed
  fetch FAILED is skipped — unknown must never read as $0 billed. Under-estimates stay the gap
  machinery's job (two one-way valves meeting at billed truth). Runs FIRST inside
  `reconcile_into_ledger`, so the gap/attribution math sees corrected numbers; summary gains a
  `true_down` block. No new scheduler — it rides the existing daily reconcile.
- Trust check is now APPLES-TO-APPLES, axis by axis (`trust._ledger_llm_total`): batch = gate estimates
  netted with true-downs ↔ provider-billed batch; realtime = gate-live rows ↔ the gate's own realtime
  log. `budget.by_day(exclude_reconciled=True)` now excludes ALL reconcile mirror markers (provider-batch
  + realtime history/oracle/reconstructed), killing the phantom drift where mirror rows inflated only the
  recorded side. Fixes the standing ALARM (recorded 1.40× billed) that fail-closed blocked `saas sync`.
- Guard: `tests/test_true_down.py` (24 checks — netting, proportional attribution, idempotence,
  in-flight self-heal, failed-fetch skip, marker drift, trust verdict flip, full reconcile integration).

## [0.6.0] — 2026-07-14

### Autotune: learned max_tokens applied at call time (`gate.autotune = off|suggest|apply`)
- What `spendguard maxtokens` measures becomes a default you can't forget: at call time the gate
  compares the caller's `max_tokens` with the call-class's OBSERVED output distribution. `suggest`
  (default) prints the delta once per class; `apply` SHRINKS a wasteful cap to the measured p99×1.5 —
  never raises a cap, never adds one, vetoed under 30 observations or by ANY truncation history (one
  truncation permanently backs the class off — the recorded truncation counter IS the backoff state),
  per-call opt-out `autotune=False`, every application logged. No counterfactual "saving" is recorded:
  the value is accurate estimates + runaway-output protection. Guard: `tests/test_gate_autotune.py` (12).

### Subscription executor (`advisor.executor = api|claude-code`)
- spendguard's OWN meta prompts (insight synthesis, auto-fresh, judging) can ride the flat-fee plan:
  a one-shot headless `claude -p --output-format json --max-turns 1` (no agent loop, no tools; the
  provider key env var is stripped from the child so a plan call can never silently become metered).
  Recorded at $0 on the BILLED axis (kind=`subscription`); plan value lands on the est-value axis via
  the existing claude-code pipeline. Any failure falls back to the caged API path — degrade, never
  break. Guard: `tests/test_subscription_exec.py` (12).

### Run-rate month-end forecast in `spendguard close`
- Open month with ≥5 observed days: "month-end ~$X (p50) … $Y (p90)" = MTD + remaining days × the
  month's own daily median/p90 — labeled an extrapolation, never shown for closed months or thin data.
  (The org statement on the server gained the same line.) Guard: forecast block in `test_auto_fresh.py`.

## [0.5.0] — 2026-07-13

### Every remaining spend channel captured (ft / units / tool fees / raw HTTP / Gemini embeddings)
- **Fine-tuned models priced correctly**: `ft:BASE:org::job` resolves to the table's `ft:BASE` entry (or a
  dated LiteLLM-layer variant); an unpriced ft id fails LOUDLY — the base price is never a substitute
  (ft inference bills above base). Guard: test_pricing ft block (5).
- **Gemini embeddings**: `google.genai embed_content` (sync+async) joins the vertex capture — per-embedding
  `statistics.token_count`, provider='google', fail-open. Guard: `tests/test_vertex_embed.py` (7).
- **Non-token surfaces**: images.generate, audio.transcriptions (token-billing 4o-transcribe AND
  per-second whisper), audio.speech (per-character), fine_tuning.jobs.create (recorded as a LOUD
  unestimated submission — its $ lands at reconcile) — all budget-enforced via a new $-direct precheck.
  Unit prices come from a new `pricing.unit_price()` (curated `unit_prices` + LiteLLM per-unit fields);
  the SHIPPED table carries no invented numbers — unpriced units record at $0 with a per-model warn.
  Guard: `tests/test_gate_units.py` (15).
- **Per-call tool fees**: web-search invocations (Responses `web_search_call` items, Anthropic
  `server_tool_use.web_search_requests`) are counted and recorded as their OWN fee row — token usage
  never contains them. Vector-store/file storage stays reconcile-absorbed (day-level), documented.
- **Raw-HTTP capture** (`http_capture.py`): httpx/requests calls straight at provider hosts are parsed
  for usage (chat/messages/embeddings shapes) into the same realtime ledger; unparseable provider
  responses log a LOUD `raw_http_unmetered` event. SDK-originated traffic is suppressed via a
  ContextVar around every gated call — no double count. Capture-first: never blocks, never alters a
  request. Knob `SPENDGUARD_HTTP_CAPTURE=off`. Guard: `tests/test_http_capture_toolfees.py` (14).

### GPU-provider port + RunPod / Modal / Lambda adapters (remote compute beyond vast.ai)
- **`gpu_port.py`** — the explicit port every GPU provider implements (`GPUProvider`: `configured()`,
  normalized `instances()`), with the per-UTC-day dph×hours splitting math EXTRACTED from the vast.ai
  implementation into one shared helper (`day_slices` / `cost_by_day`); `resources.py` now calls it, behavior
  identical (its tests pass unchanged, plus an explicit equivalence check). Includes the GPU-source REGISTRY
  `reconcile.all_sources` iterates — vast.ai (`"gpu"`) and every adapter ride `spendguard reconcile all`
  through the same loop, and third-party plugins join via `gpu_port.register_source` from their existing
  `spendguard.providers` entry-point `activate()`.
- **Adapters against DOCUMENTED provider APIs** — RunPod (`RUNPOD_API_KEY`, GraphQL `myself{pods}`, RunPod's
  own `costPerHr`), Modal (`MODAL_TOKEN_ID`+`MODAL_TOKEN_SECRET`, the documented `modal.billing`
  workspace report — per-app per-day BILLED $, which is also the account truth), Lambda (`LAMBDA_API_KEY`,
  `GET /api/v1/instances`, Lambda's own `price_cents_per_hour`). Never a hardcoded $/hr table.
- **Honesty over coverage** — an unconfigured provider is silently skipped (never an error, never fake data);
  a row the API doesn't price is `{"unpriced": true}`; a runtime the API doesn't expose (Lambda's listing has
  no launch timestamp; RunPod's stopped pods) is `{"untimed": true}` — visible UNKNOWN, never $0-clean; a
  provider with no billing endpoint reconciles with truth `unknown`, never "covered". Attribution mirrors
  vast: instance label → project via config `resources.<provider>.label_map` (empty default — no guessing).
  Guard: `tests/test_gpu_port.py` (55 checks, offline against documented payload shapes — fixture doc-URLs
  cited inline; NOT live-verified); the runner now also strips the new provider keys. Recipe:
  `docs/PROVIDERS.md` §GPU.

### Embeddings: fully captured (two blind spots closed)
- **Realtime `client.embeddings.create` is now intercepted** (sync + async): estimated from the input
  (strings, lists, or pre-tokenized id arrays), checked against the realtime budget like any other call,
  accounted at the table price (out=0), and recorded to the corpus. Previously invisible: not patched,
  not recorded, and not provider-reconcilable without an admin key.
- **Batch JSONL bodies carrying `input`** (embeddings / Responses-style) are now estimated — they used
  to count $0 input, so the pre-spend cap could never see an embeddings batch coming (actuals were
  already trued up at reconcile; now the GATE sees them too, priced at the batch rate).
  Guard: `tests/test_gate_embeddings.py` (12).

## [0.4.0] — 2026-07-12

### SQLite index audit — every query planned, every hot path indexed, drift impossible
- Audited every extractable SQL statement in the codebase with `EXPLAIN QUERY PLAN` against the full
  schema. Added the missing indexes at each table's creation site (existing installs upgrade on next
  open): `calls(ts)` (as_of/since range reads), `gate_calls(model)` (model-level fill observations),
  `graph_edges(rel)`+`(src)` (rebuild deletes, node joins), `charges(conv_id)` (chat↔charge
  attribution joins), `cost_predictions(paired_ts)` (pair scans). Verified on the live corpus: the
  four former table-scans now run as indexed SEARCHes. Guard: `tests/test_sql_index_audit.py` —
  asserts the required index inventory AND plans ~40 extracted queries, failing on any unindexed scan
  of a growth-prone table unless it is a registered whole-corpus aggregate.

### Fast doctor + suite speed/offline gates (incident #25)
- **`spendguard doctor` is instant**: the leak verdict is read from `leak_line.json`, written as a
  byproduct wherever `leak_line()` already computes (daily report / reconcile / close) and shown WITH
  ITS AGE ("as of 2.1h ago"); no cache = honest "leak status UNKNOWN — run reconcile", never a silent
  skip; `--live` forces the full ~30-day provider pull (previously the default: 3.5 min per doctor).
- **Test suite 23 min → ~25 s** and un-regressable: the runner injects a dead proxy + strips provider
  keys (an accidental live call inside the "offline" suite — the very bug that hid doctor's provider
  pull for weeks — now fails in milliseconds, loudly), runs `pytest -n auto`, and enforces a per-file
  30s wall budget every run (a future hog fails the suite the day it appears). Direct collection of a
  script-style test (`pytest tests/test_x.py`) errors immediately with the canonical command instead
  of hanging. Guards: `tests/test_gate_cli.py` (doctor <2s + cached/UNKNOWN wording), `test_runner.py`
  budget assert, `tests/conftest.py`.

### Learned cost estimator (`spendguard calibrate`)
- **`calibrate.py`** — predicts a planned job's $ from YOUR captured history, correcting the naive
  estimate (input≈len/4 · output=max_tokens · flat realtime price) where it predictably misses:
  models rarely fill max_tokens, tokenizers drift, batch ≠ realtime, caching lands. Learns quantile
  distributions per (activity label, model) — FILL (out÷max_tokens, from the existing `gate_calls`
  truncation telemetry), OUT_PER_IN, $ RESIDUAL vs the pricing table, and IN_RATIO (from paired
  predictions) — with empirical-Bayes shrinkage across an exact→model→global hierarchy; sparse cells
  borrow strength, zero data degrades to the naive answer. Every prediction returns `{p50_usd,
  p90_usd, level, n_obs, basis, naive_usd}` — confidence is part of the answer. Pure sqlite
  statistics: zero LLM spend per estimate; prices only via `pricing.py`.
- **Prediction↔actual loop** — `calibrate.record_estimate(job_id, …)` logs a caller's prediction
  (distinct from `bulkgate.record_estimate`, which authorizes worst-case spend); the gate captures
  the actuals; `calibrate pair` joins them (exact via `calls.context(chain=job_id)`, else
  label+model inside the pairing window; a closed window with no actuals stays visible as expired —
  UNKNOWN never reads as $0). The daily report auto-pairs. Consumers wire in with three calls:
  `estimate(...)` before, `record_estimate(...)` at submit, `calls.context(intent=label,
  chain=job_id)` around the run — no spendguard changes needed per consumer.
- **Ship gate met (backtest on the real corpus)** — `spendguard calibrate backtest` time-splits each
  cell 70/30 and scores held-out median abs % error, naive vs learned, with naive given PERFECT input
  knowledge: overall 18%→10%; worst naive cells corrected 2978%→23%, 5427%→385%, 124%→12%; the one
  regressed cell is printed, not hidden. Surfaced in `spendguard estimate --label` and `advise`.
- **Org-shared learning (`calibrate push|fetch`)** — members share SUFFICIENT STATISTICS only
  (`{n, p50, p90}` per cell; labels de-identified; never prompts/outputs/$) via `POST /v1/calibration`;
  `fetch` caches the n-weighted org aggregate and `estimate()` shrinks toward it: the org's experience
  is the PRIOR, local stats always on top (an exact-label org cell outranks local cross-model pools,
  never local cell evidence). Auto push+fetch+pair ride the daily report; `visibility=private` shares
  nothing. Also fixed in this arc: the `spendguard estimate` CLI dispatch was silently broken
  (`__init__`'s `pricing.estimate` re-export shadowed the submodule) — fixed + regression-guarded.
  Guard: `tests/test_calibrate.py` (32).

## [0.3.1] — 2026-07-06

### Realized efficiency + loss-led guarded framing (#47)
- **`spendguard realized [--sync]`** — MEASURED before/after $ per call around each insight's adoption
  (the corpus that priced the calls is the ruler): realized = Δrate × after_calls, regressions shown, not
  hidden. `--sync` records new positive deltas into the guarded pipeline as **source=`realized`**
  (incremental + idempotent via `realized_state.json`) — the dashboard's "≥ certain" floor now includes
  measured wins, and the panel headline is loss-led ("would have cost ~$X MORE without the guardrails").
  The daily report syncs automatically. Guard: `tests/test_realized.py` (12).
- **Auto-fresh Learnings (#49)** — `advisor.auto_fresh` = `off|weekly|daily` (default weekly): the daily
  report now runs a SMALL caged review (top-3 intents, caps.meta-bounded, estimate-first) when due, so
  Learnings track recent activity without manual `review --run`. State in `review_state.json`; a refresh
  failure never breaks the report. Guard: `tests/test_auto_fresh.py`.
- **`spendguard close --account`** — the account-level reconciliation view for SHARED provider accounts:
  account-wide truth + the machine accounted-vs-provider line, with the explicit caveat that each org's
  statement residual includes its siblings (the honest lens incident #23 pointed at).


## [0.3.0] — 2026-07-06

### Prompt-efficiency loop (`spendguard prompts` + pluggable judges)
- **`spendguard prompts`** — zero-spend lint over the call corpus, per intent (≥5 calls), ranked by
  measured $ at stake: `boilerplate` (a shared prefix ≥60 chars re-sent every call → cache/template it),
  `context_spread` (input p95 ≥ 3× p50 → stuffing), `truncation` (finish=length → max_tokens ≈ p99×1.5),
  `model_mix` (the intent already runs ≥2× cheaper elsewhere → measured cascade candidate). Every finding
  carries its exact next command; prices from pricing.py only. Guard: `tests/test_prompt_lint.py`.
- **Pluggable equivalence judges** — `equivalence.grade` (and `spendguard experiment --semantic`) now
  accepts `custom:<module.fn>`: your own callable `(ref, out) -> 0..1` (wrap promptfoo assertions, schema
  validators, domain checks). The custom score rides the same promote/keep decision as the built-in ladder.
- **The documented loop** — `docs/PROMPT-EFFICIENCY.md`: lint → batch-1 of the same shape → graduated A/B
  (`experiment`, caged + estimate-first) → promote-and-keep with the insight lifecycle re-validating wins.

### Monthly close (`spendguard close`) + truth in the daily sync
- **`spendguard close [--month YYYY-MM] [--csv]`** — the client half of the monthly close: provider-truth
  totals per provider for the month (same numbers `truth --push` syncs), the ledger leak line for the open
  month, CSV export, and a pointer to the org server's full attributed statement (`/statements`: real-$
  classes, projects, teams, and the ledger-vs-truth residual NAMED per provider; est plan value on its own
  axis, never summed). Guard: `tests/test_close.py`.
- **`saas sync` now pushes provider truth automatically** (`out["truth"]`), so a daily-synced org gets
  statement variance with zero extra steps — fail-open, visibility-gated, keys stay local.

### Provider-truth sync (`spendguard truth`)
- **Per-day provider totals → the org server; keys never leave the machine.** `truth.rows()` reuses the
  report's own fetchers (openai/anthropic/vastai) and `spendguard truth --push` sends only {day, provider,
  usd} to `POST /v1/truth` (visibility-gated; a server without the endpoint yet → friendly skip). This is
  the client half of API-based invoice-grade reconciliation — the server's monthly close statement will
  show variance vs these numbers. Guard: `tests/test_truth_sync.py`.

### Daily anomaly detection (the automated gut check)
- **The daily report now z-scores TODAY against each source's own history** (median/MAD — robust to prior
  legit spikes) and prints `ANOMALY` lines (email included) when a day is statistically wild (z≥3.5) AND
  material (≥$5, ≥1.5× median — both real double-count P0s were ~1.8–2× systematic inflation, so a 2× gate
  would have missed them). A synthesized TOTAL series catches a spike hiding in a source too new to judge
  alone. A failed check prints UNKNOWN, never silence. Guard: `tests/test_anomaly.py` (14 checks incl. the
  report wiring). New module: `anomaly.py` — pure, zero new data plumbing.

### Provider plugin API (community-sized provider additions)
- **`pip install spendguard-provider-<x>` is now all a user does.** New `spendguard.providers` entry-point
  group: `spendguard.install()` discovers installed plugin packages and activates each (zero-arg, idempotent
  `activate()`), FAIL-OPEN per plugin — a broken plugin warns once and is skipped, never breaking the gate,
  other plugins, or the user's calls (`provider_plugins.py`). Recipe: `docs/PROVIDERS.md` (3 levels:
  pricing-only / `register_provider` adapter / full `gate.register` interception).
- **Conformance kit** (`spendguard.provider_kit`): third-party provider packages prove themselves in their
  own CI — `assert_conformance(activate, name=..., sample_model=...)` checks registration, pricing via
  `pricing.price()` (never hardcoded), idempotence, and loader fail-open containment. Guard:
  `tests/test_provider_plugin.py`.



### Configuration — two files, placeholder secrets, documented enums
- **`spendguard init` now scaffolds `~/.spendguard/keys.env`** (chmod 600) with a blank placeholder for every
  secret — LLM provider keys, `VAST_API_KEY` (remote compute), and `SPENDGUARD_SAAS_KEY` (the team/org roll-up key).
  The file is **loaded into the environment on `import spendguard`** (`config.load_key_files`), so a user's own
  `openai.OpenAI()` / `anthropic.Anthropic()` calls pick the keys up too — a real env var always wins and blank
  placeholders are skipped (prod / CI / secret-managers are never clobbered). Legacy `~/.spendguard/.env` still honored.
- **`gate.enforce` (the estimate→test→run rail) and `VAST_API_KEY` are now in the config registry** (`config_schema`),
  so `spendguard config` lists them and the enum is documented in one place: `gate.enforce` = `off | warn | block`.
- README **Configuration** section now documents the two files + an enum table (`gate.enforce`, `deid.engine`,
  `saas.visibility`, `saas.sync_interval`, `budget.backend`). Guard: `tests/test_keys_env.py`.

### Providers
- **z.ai / Zhipu GLM** — `glm-*` models route to the new OpenAI-compatible `zai` provider; the key is
  `ZAI_API_KEY` (goes in keys.env, scaffolded automatically). glm-5.2 ships a clearly-flagged **STUB** price in
  `prices.json` — replace it with z.ai's published per-1M rates before relying on its cost numbers.

### De-identification of egress text (privacy)
- **Every text field that leaves this machine now passes through a deterministic de-id floor at the wire.** New
  `spendguard.deid` module: a typed denylist (email, US phone, SSN, credit-card w/ Luhn, IPv4/IPv6, common API-key
  & bearer/JWT shapes, PEM private-key blocks) + the legacy `$`-amount scrub — while generalizable signal (ratios
  like "26x", model names) is KEPT. Wired into **all three** prose egress paths: insight abstracts (`share`), and
  the work-done **commit subjects** and **caged summary** (`saas.push_workdone`) — the latter two were previously
  pushed with only an LLM *instruction* to scrub, never a guarantee.
- **Client-configurable + opt-in NER.** `deid.engine` = `regex` (default, zero-dep floor) · `presidio` (floor +
  Microsoft Presidio for names/locations/dates — `pip install llm-spendguard[deid]`, degrades to the floor and
  warns once if absent, never blocks egress) · `off` (no redaction — a deliberate footgun for trusted data).
  `deid.entities` restricts which types are masked. De-id is a SAFETY/extraction step (regex+NER), not a meaning
  decision — the agentic boundary (project/intent/quality → LLM) is untouched. Fails open toward privacy; never
  raises. Guard: `tests/test_deid.py` (every class masked, signal survives, Presidio-absent fallback, and the
  egress **wiring** — `share._scrub_text` + `push_workdone` commits/summary actually route through deid).

### Central caps (org/team policy → client)
- **The gate now applies org/team spending caps pulled from the dashboard.** `spendguard saas sync` pulls the
  scope's effective caps from `GET /v1/policy` (set per org/team in the dashboard's Caps tab) into config.json
  `policy`. `config.class_cap()` then applies them: an **enforced** cap is a hard ceiling — effective = min(local,
  enforced), applied even with no local cap, and a dev's local config may only *tighten* it, never loosen (the
  Enterprise lock). An **advisory** cap is the org's *suggestion* only — surfaced (via `policy_caps()`) but it never
  changes the effective cap, preserving "partner, not supervisor" for the OSS/Community path. Guard:
  `tests/test_central_caps.py` (enforced ceiling, advisory-is-suggestion, env interplay, pull persistence, fail-open).

### Provider breadth
- **Azure OpenAI — covered for free.** `AzureOpenAI` / `AsyncAzureOpenAI` reuse the same `openai.resources` classes
  the gate patches, so their `.create` IS the gated method — no Azure-specific code. Locked by
  `tests/test_provider_coverage.py` so it can't silently regress.
- **LiteLLM coverage (`spendguard.install_litellm()`).** Captures spend for ANY provider LiteLLM normalizes
  (Bedrock, Vertex/Gemini, Cohere, Mistral, …) via LiteLLM's native success-callback — recorded into the SAME
  realtime ledger as the SDK gate (priced through `pricing.py`), so it rolls up + reconciles identically. SKIPS
  openai/azure (already captured by the SDK gate) to avoid double-counting; fail-open; idempotent. Heavy/optional,
  so the startup gate only auto-wires it if `litellm` is already imported — LiteLLM users add the one-liner after
  `import litellm`. Records LiteLLM's OWN computed cost (`response_cost`) so exotic providers are priced even when
  `prices.json` doesn't carry them.
- **Direct AWS Bedrock (`spendguard.install_bedrock()`).** Patches botocore's dispatch and records bedrock-runtime
  usage — Converse from `response['usage']`, InvokeModel from response headers (no body consumption) — for teams on
  boto3 directly (not via LiteLLM). Capture-focused, strictly fail-open (never alters/blocks the AWS call).
- **Direct Google Gemini / Vertex (`spendguard.install_vertex()`).** Patches google-genai `generate_content`
  (sync + async), recording `usage_metadata`, labelled `provider=google`. Same fail-open contract.
- **Unpriced models degrade gracefully.** `_record_rt` now accepts an explicit cost + provider, and a model missing
  from `prices.json` records its TOKENS at $0 with a visible warn (never a guessed price, never a silent drop) — add
  the sourced rate to `prices.json`, or route through LiteLLM for automatic cross-provider pricing. Guarded by
  `tests/test_provider_coverage.py` (21 checks: Azure-free · LiteLLM record/skip/fail-open · Bedrock · Vertex).

### Security / hardening
- **Gate fail-open hardening + property/fuzz tests.** The gate sits in the call path of every LLM call, so it now
  upholds two invariants under fuzzing (`tests/test_gate_properties.py`, Hypothesis): **passthrough** — it returns
  the underlying call's result unchanged (same object for non-stream; same chunks, in order, for a stream); and
  **fail-open** — only a deliberate enforcement decision (`SpendGateRefused` / `GateBlocked`) may raise into the
  caller, while ANY other internal error (estimator bug, precheck hiccup, accounting failure, stream-proxy error) is
  swallowed and the call proceeds. The realtime wrapper got explicit pre-call (`_rt_precheck_guard`) and post-call
  (`_account_failopen`) guards to match the batch path's `_guard`, and the streaming proxy now guards per-chunk usage
  capture so a usage-parsing bug can never drop a chunk. The fuzzer caught both gaps before they could ship.
- **Signed releases + SBOM.** `release.yml` now publishes to PyPI with **PEP 740 attestations** (Sigstore-backed
  provenance), signs the sdist+wheel with **Sigstore** (keyless, via the GitHub OIDC identity → `*.sigstore.json`
  bundles on the GitHub Release), and attaches a **CycloneDX SBOM** (`sbom.cdx.json`) covering the full dependency
  surface incl. `[all]` extras. Release notes include the `sigstore verify` command.

### Testing
- **Coverage pass on the money-critical core + a scoped CI gate.** New offline tests for `tag.py` (attribution
  cascade, 0→100%), `guard.py` (the guarded-spend lognormal cumulants, 43→100%), `signal.py` (efficiency roll-up,
  0→49%), `pricing.py` (now also `freshness`/`providers`/`_load`/`main`, 54→75%), `reconcile.py` (`all_sources`/
  `report`/base `Source`, 61→92%), and `gate.py` (`realtime_by_day` + the CLI surface, 56→67%). CI now enforces
  **two floors**: a whole-package regression floor (40%) AND a **78% floor on the money-critical core** (gate,
  ledger, reconcile, pricing, attribution, …) — today 81%. The package number is held lower on purpose: I/O-adapter
  modules (chat→claude.ai, saas push, transcript parsers, paid-call tools) are integration-tested, not unit-tested.

### Fixed
- **Est-value buckets by REPO (git-root), not cwd basename — the attribution-quality fix.** Claude Code / Codex
  est-value was keyed by the session's cwd *basename*, so one repo's work fragmented across its subdirs
  (`lmm/scripts/fanout` → `fanout`) and incidental dirs leaked in — `--all` showed ~80 buckets. Now `_project_of`
  resolves the **git-root basename** (cached, via `config.git_root_project`), matching how actual-$ is tagged; a
  non-repo cwd falls back to its basename. Re-bucket existing data with `spendguard cc show --rebuild` /
  `codex show --rebuild` (collapsed ~80 → ~dozen real repos in practice; `lmm` reabsorbed its subdirs).
- **Local receipt is now ORG → TEAM → PROJECT (the attribution model, matches the dashboard).** Est-value is stamped
  as flat cells keyed `org|team|project` from the agentic classifier (`cls[sid]` — the SAME org→team×project the
  server rolls up), and `spendguard receipt` renders the nested tree under a global billed/plan header (`render_tree`
  / `_est_tree` / `_est_tally(org, team, project)`). `--all` = every org, `--org X` = one, default = the connection's
  org (falls back to all if its taxonomy org differs). e.g. `healiom → clinical-ai → concept-model / lmm-port`,
  `ensight → engineering → llm-spendguard / omega`. The status line / Stop hook stay a one-line global tally.
- **OpenAI Codex models priced (parity with the Claude family).** `gpt-5.5-codex` / `gpt-5-codex` now normalize to
  their base GPT's published rates (codex bills at the base model — a verified alias, not a guess), so a Codex
  session on a `-codex` model id no longer `KeyError`s into a silent $0. `price()` tries an exact PRICING entry
  first, so a verified codex/o-series entry can still override. `-latest` is also stripped.

### Added
- **Contextual + proportional receipt (no MCP needed).** `spendguard receipt` now defaults to **this conversation's
  repo(s)** (collapsed, via the ledger's `conv_id` + cwd) and `--all` expands to **every repo, ranked by spend** with
  the long tail summarized. Each repo shows its **proportional plan share** — est-value as a % of total plan usage,
  plus the **$ slice** of the flat plan when a price is set (`subscription.plan_usd` / `SPENDGUARD_PLAN_USD`). The
  in-chat hooks now run with `SPENDGUARD_NO_AUTOINSTALL=1` so the read-only receipt **skips patching the SDKs** —
  **0.6s → ~0.05s** (it never needed the gate). And `spendguard install-rule` now tells the assistant to surface the
  receipt each turn — the desktop/web answer, since statusLine is terminal-only. (We chose NOT to ship an MCP server:
  it adds per-machine install complexity and still can't auto-display every turn off-CLI — net negative here.)
- **Enforce the gate on remote/distributed compute — `spendguard remote {onstart|verify|sync}`** (`remote.py`). The
  gate only governs the interpreter it's loaded in, so a freshly-spun-up vast.ai box's `python3` is UNGATED until
  provisioned. `remote onstart` emits the secret-free boot snippet that installs + hooks spendguard so EVERY python3
  on the box is gated from boot (bake into the instance onstart — covers all scripts, not one). `remote verify --ssh
  '<prefix>'` is a FAIL-CLOSED check (exit≠0 if the box isn't `ENFORCING`, so the orchestrator aborts rather than
  spend ungated). `remote sync --ssh '<prefix>' --project X` pulls the box's realtime ledger and rolls it into the
  local ledger under that project — IDEMPOTENTLY (keyed by `conv_id=remote:<label>`; re-sync replaces, never
  double-counts). Principle: **gate at provision, verify before spend, sync before teardown.**
- **Full OpenAI + Codex parity — accounting works the same for both providers and both coding agents.** New
  `codex.py` (+ `spendguard codex show|classify|sync`) mines `~/.codex/sessions/**` into est-value (channel=codex,
  billed=false — Codex on a ChatGPT/Codex plan is plan-covered, exactly like Claude Code), classified
  org→team×project and **summed into the same receipt/tally** as Claude Code + claude.ai (per-source, never
  clobbering). The token total comes from the cumulative `token_count` events; the model from `turn_context`. The
  gate now also intercepts the OpenAI **Responses API** (`client.responses.create`, sync + async) — previously only
  Chat Completions was gated, so modern OpenAI realtime (incl. Codex-style `responses` calls) was an un-gated
  actual-$ gap; now estimated pre-call + recorded post-call (incl. `input_tokens_details.cached_tokens`) like every
  other surface.
- **Receipts scope to the relevant repo/conversation.** The tally is no longer a global sum — `tally(project, conv)`
  scopes BOTH axes to the current repo (and conversation, via the ledger's `project`/`conv_id` columns + per-project
  est-value buckets). The status line scopes to its session's cwd, the Stop hook + per-flow receipts to the running
  repo; `spendguard receipt --project X` / `--cwd P` scope manually (no arg = global overview). Scope is shown as
  `[project]`. NOTE: `statusLine`/Stop-hook are **terminal-CLI features** — they do not render in the desktop/web
  app; there, use the inline per-flow receipt, `spendguard receipt`, or a file sink.
- **`python -m spendguard …`** (`__main__.py`) — identical to the console script, but works where the script isn't
  on PATH (e.g. gating an ephemeral GPU box: `pip install llm-spendguard && python3 -m spendguard install-hook …`).
- **Configurable receipt surfacing.** `receipts.sinks` / `SPENDGUARD_RECEIPTS_SINK` = `stderr` (default) | `stdout`
  | `file:<path>` (comma-separated) controls WHERE the auto-emitted receipt goes — a **file sink** lets any host
  without an in-chat hook (Codex, an editor, a tmux/menubar widget) display the tally by tailing the log.
  `spendguard install-receipts [--host claude-code|codex] [--remove]` installs/removes the always-on surfacing
  reproducibly (idempotent; backs up `settings.json`) instead of hand-editing it.
- **Inline spend receipts + an always-on tally (`receipt.py`, `spendguard receipt`).** After every gated FLOW
  (a `with spendguard.context(...)` block, a batch submit at the gate, or a CLI command) spendguard emits a compact
  receipt — what ran · in/out tokens · est→actual · the running **today / 7d / month** tally — so what it tracked is
  visible AS IT HAPPENS. The two axes stay SEPARATE and are never summed: **actual-$** (billed, from the gate ledger)
  vs **est-value** (Claude Code + claude.ai plan usage, stamped per-source so they sum, with an as-of date). Per-FLOW,
  never per-call. Verbosity via `receipts.level` / `SPENDGUARD_RECEIPTS` = `off | footer | flow | verbose` (default
  `flow`); auto-emit → stderr (never corrupts piped stdout), `spendguard receipt` → stdout. Zero LLM, no admin key.
  Two Claude Code hook protocols built in: `receipt --statusline` (always-on footer: `cwd · model · ctx% · tally`)
  and `receipt --stop-hook` (a per-turn `systemMessage` line in the transcript).
- **`spendguard schedule [--daily] [--remove]`** (`schedule.py`) — installable cross-platform scheduler (macOS
  launchd · Linux crontab · Windows schtasks) that runs `saas sync --if-due` on a cadence; idempotent, zero deps.
  `saas sync` now snapshots vast.ai GPU every run so a frequent schedule captures short-lived/destroyed instances.
- **Worklog / 4(+2)-category model** (`scripts/slack/worklog_canvas.py`, server `worklog_pull.mjs`) — per-org,
  two-part (finance + team) rollup over the canonical model: ① LLM API (provider×model) · ② remote compute
  (provider×machine) · ⑥ infra/B2 = hard $; ③ est chat value · ④ est code-chat value (·⑤ cowork) = plan-covered
  estimate; + subscription line. Periods day/week/month/quarter/ytd, scope org/team/user. Sourced from the prod
  rollup + taxonomy (no stubs). Slack Canvas push prototyped via MCP.
- **Shared classifier** (`attribution.py`) — one `org → team × project` classifier + taxonomy for chat AND code
  (claudecode now classifies sessions per-content, not by cwd). `resources.snapshot()` records vast.ai instances so
  destroyed ones stay reconstructable; instance label→project via config `resources.vastai.label_map`.
- **Unified reconcile loop** (`reconcile.py`) — every spend source (LLM + GPU; subscription/storage as adapters are
  added) runs the SAME loop via a `Source` adapter: truth_total − captured = gap → agentic attribution (a caged LLM
  reads the conversations) → residual, **account-anchored** (only `owns_account` reconciles a shared account) with
  the unrecoverable remainder surfaced as an **explicit residual** (never dumped on a project/org). `reconcile all`
  prints the unified view. GPU destroyed-box recovery is now part of this: `resources discover [--agentic]` mines
  transcripts for instance identity + attribution. (Replaced the earlier conversation-alignment gap-spread, which
  could leak a shared account's gap cross-org.)
- **claude.ai chat adapter** (`spendguard chat test|show|discover|classify|work|story|sync|enable`, `chat.py`) —
  **OPT-IN, on-device, macOS** (Path 2). The desktop app caches no conversations locally (it fetches live), so this
  decrypts *your* `sessionKey` cookie (macOS Keychain → PBKDF2 → AES-128-CBC, Chromium format) and calls claude.ai's
  internal API to digest your conversations into the same **work-done + usage-value** rows (channel=`claude-ai`,
  billed=`false` — chat is on your plan). Incremental **watermark** by `updated_at`; 0600 cookie cache (no Keychain
  re-prompt). **Value counts ALL content** — uploaded files reviewed (input), files generated/edited via tools +
  thinking (output), not just the (often-empty) message text — attributed **per message-day** with a caching-aware
  per-turn model (prior context at the cache-read rate). **Agentic, generic attribution** (nothing hardcoded):
  `chat discover` reads your corpus and PROPOSES an `org → team × project` taxonomy (seeds with your current one,
  prints a diff for periodic review) → `chat classify` assigns each conversation `{org, team, allocation:[{project,
  pct}]}` (segmentation: a conversation's value SPLITS across the projects it touched → additive, no double-count).
  `org → team` is the additive scope tree; `project[]` is the orthogonal/multi dimension. `chat work` = rows by
  period, `chat story --run` = caged narrative + private work-insights. Both `discover`/`classify` are caged
  (`spendguard:categorize`, estimate-first). ⚠️ unofficial + ToS-grey; **push gated** behind `chat.enabled`, runs
  only on `chat sync`, org-routed to the matching connection. Token never logged / never leaves the machine.
- **Chat attribution LOOP + activation** (`chat loop|status|accept|push-taxonomy`) — one engine behind two
  activations. **User self-serve**: `chat enable` → `chat loop` (fetch new → classify unclassified → periodic
  discover/reallocate → sync), folded into `saas sync --if-due` so it runs on the existing cadence. **Org-requested**:
  the org enqueues an `attribute` command (dashboard) → the client pulls it on sync → `chat status` surfaces it →
  `chat accept` **consents** (enables + pulls the org's canonical taxonomy via `/v1/taxonomy`). The loop NEVER
  force-enables — org *requests*, member *consents*; it runs on the member's machine/session and only org→team×project
  *value* rolls up. Periodic taxonomy review (`chat.discover_days`, `chat.auto_taxonomy`) proposes + reallocates.
  `push-taxonomy` publishes a curator's local taxonomy as the org canonical (members then classify consistently).
- **`claude-code work --by day|week|month|quarter`** — the *real* work-done: conversation-derived ROWS (what was
  **asked** + value + tools/files per session), bucketed by period. Replaces the shallow git-commit count as "what
  the spend bought."
- **`claude-code story --by … [--run]`** — caged synth over the work rows → a narrative **story** + private
  **work-insights** (findings/decisions/gotchas/next — the WORK/domain knowledge, distinct from cost-efficiency
  learnings; never pooled). Estimate-first, capped by caps.meta.
- **Claude Code adapter** (`spendguard claude-code show|sync`, `claudecode.py`) — mines `~/.claude/projects/*.jsonl`
  into **spend + work-done**, so Claude Code usage shows next to API/batch/GPU even on a subscription (CC meters
  tokens regardless of billing). Per (project, model, day) cost ≈ tokens × canonical pricing (project = the session
  cwd) + work-done (tool counts: Edit/Write/Bash/…, files touched). **Incremental + idempotent**: a per-session
  **watermark** (`{lines, mtime}`) reads only NEW turns; a local per-day accumulator means `sync` pushes correct
  full-day totals (channel=`claude-code`) that upsert cleanly as conversations grow. (Note: on a plan the $ is
  usage *value* / API-equivalent, not literal billing.)

### Fixed
- **Deep-review pass** (portability + correctness): `resources.DEFAULT_LABEL_MAP` is now **empty** (the shipped
  vision/nlp-pipeline defaults silently mis-attributed a stranger's GPU); `iso_period` gained the missing **`ytd`**
  branch (was advertised but fell through to month) and is shared (was triplicated); `attribution.classify_items`
  prompt now requests `confidence` (was read but never asked → always 0); `_toklen("")` → 0 (was 1); genericized
  real project/org names leaked in `resources.py` docstrings; `claudecode.load_cls()` replaces hardcoded state-file
  reads; the reconcile gap is **spread across actual usage days** (was lumped on the reconcile day → daily≈monthly).
- **Token counts were stored as 0 server-side** for `claude-code` (and would be for `claude-ai`) — the adapters sent
  `in_tok`/`out_tok` but the ingest expects `in_tokens`/`out_tokens`, so token columns silently zeroed (spend/$ was
  always correct). Adapters now send the canonical names. Server `/v1/ledger` channel allowlist gains `claude-ai`.
- **`saas sync` now also pushes vast.ai GPU** (`resources.sync` folded in) — it was LLM-only, so remote-compute was
  never reconciled unless you ran `resources sync` separately. And `resources.sync` no longer 422s when a project
  has no attributed GPU (e.g. unlabeled instances) — it skips with a message pointing at the real fix (label vast.ai
  instances per project / set `resources.vastai.label_map`; destroyed instances are unrecoverable per-project).

## [0.2.8] — 2026-06-20

### Added
- **Coverage + pricing-drift push** (`saas.push_status`, in `sync`) — each contributor reports a scrubbed snapshot
  to the server's `/v1/status`: a `gated` bool (does this interpreter *auto*-enforce the gate at startup, probed in
  a clean subprocess so the CLI's own install doesn't mask it) and `{model, pct}` price-table drift vs OpenRouter.
  Powers the org dashboard's "X of N seats gated" panel + drift flag. Honors visibility + the contributor-email
  requirement; graceful if the server lacks the endpoint.
- **Batch-1 gate** — before a *large* batch for an intent that has **no recent realtime/batch-1 test of the same
  shape**, the gate now WARNS (prompts if interactive) — or hard-refuses with `GATE_REQUIRE_BATCH1`. The cost cap
  can only stop *over-spend*; it can't catch a prompt/tool bug in a correctly-sized batch — and the #1 batch waste
  is exactly that (a 1–5 item realtime test would've caught it for ~$0). This mechanizes the "PROMPT-CHECK →
  batch-1 before you scale" discipline instead of relying on it. Heuristic + opt-out so it never breaks a legit
  job by default. Signal = a recent realtime call for the same intent in the call corpus (`calls.tested_recently`).
  Knobs: `GATE_BATCH1_MIN` (req count = "large", default 50) · `GATE_BATCH1_USD` (or ≥ this $, default 5) ·
  `GATE_BATCH1_DAYS` (look-back, default 14) · `GATE_REQUIRE_BATCH1` (refuse non-interactive) · `GATE_NO_BATCH1`
  (off) · `GATE_ALLOW=1` bypasses.

## [0.2.7] — 2026-06-20

### Added
- **`import spendguard` now actually gates** — closes the #1 adoption gap ("pip install ≠ gated"). Previously, the
  common `pip install llm-spendguard` + `import spendguard` path patched *nothing*, so spend went ungated SILENTLY
  while the user thought they were protected. Importing the guard now installs it (idempotent, fail-open).
  - `SPENDGUARD_NO_AUTOINSTALL=1` — opt out of the import-time install (you call `install()`/`require()` yourself).
  - `SPENDGUARD_REQUIRE=1` — **refuse loudly when ungated**: upgrade the import to fail-closed, so if an LLM SDK is
    present but the gate can't enforce here (wrong interpreter, or `spendguard off`), the import RAISES instead of
    letting you spend ungated. Lets a team enforce with one env var, zero per-script edits. No-SDK contexts (e.g.
    running the `spendguard` CLI) stay a no-op.
- **`spendguard init --quick`** (`--yes`/`-y`) — non-interactive setup: writes sensible defaults with zero prompts
  (CI / fast onboarding). Implies local-only unless `--connect` is also passed.
- **Key pre-flight in `spendguard init`** — after setup, init now reports whether `OPENAI_API_KEY` /
  `ANTHROPIC_API_KEY` actually RESOLVE in this interpreter (🟢/🔴), the same check as `spendguard doctor`. This is
  exactly the silent gap that blinded reconcile/report after a repo move (cwd-relative `.env` lost the keys).
- **Louder estimate-only banners** — every caged, estimate-first command (`optimize`/`mine`/`reconstruct`/`review`/
  `experiment`/`promote`/`conv`/`cache-test`/`cascade`/`bootstrap`) now prints one consistent, hard-to-miss
  "🟡 ESTIMATE ONLY — nothing was spent · re-run with --run" banner (with projected $ when known) instead of a quiet
  one-liner, so a dry run is never mistaken for a real one. (`spendguard.ui.estimate_only`.)
- **Contributor-email requirement when pushing to a team** — when SaaS is enabled and `visibility` isn't `private`,
  the client now REFUSES to push un-attributable rows if the contributor isn't an email (the server bills/rolls up
  by email; an anon `usr_<hex>` would create a phantom member). `push_rollup`/`push_workdone`/`push_insights`/`sync`
  skip with a clear one-line fix (`spendguard saas link`); `saas status` + `doctor` show a 🔴 flag. Solo/local
  dashboards opt out with `SPENDGUARD_ALLOW_ANON=1`.
- **`spendguard workdone --push`** now feeds the server's `/v1/work` (`saas.push_workdone`) — the work-done roll-up
  (git commit subjects + LLM batch-intent counts per month·project) lands on the team/org dashboard next to spend.
  Monthly periods, filtered to the connection's project(s), visibility-honored, graceful if the server lacks the
  endpoint. (Previously `--push` called a non-existent function and crashed.) Configure your repos via
  `workdone.repos` in `saas.json` — `DEFAULT_REPOS` is intentionally empty in the public repo.
- **`reconcile_realtime` + everything in `sync`** — `reconcile_realtime` backfills the gate's realtime history
  (`realtime_log.jsonl`) into the ledger as `realtime` rows = `max(0, log − gate-recorded)` per (provider, day),
  idempotent — closing the gap where realtime logged before the sqlite ledger backend never reached the roll-up.
  `sync()` now reconciles **realtime alongside batch** and pushes **work-done** too, so batch + realtime spend and
  work-done all roll up to the org automatically on every sync — no manual `--push`. (`record_reconciled`/
  `clear_reconciled` generalized to take a marker; realtime markers `(realtime-history)` rebuild idempotently.)

### Fixed
- **Cross-account misattribution in `reconcile_into_ledger`.** A connected client now only reconciles the shared
  provider-account gap when it **owns** the account (`owns_account=true`). Previously *any* connected repo that ran
  reconcile claimed the whole OpenAI/Anthropic account's no-evidence batch spend under its own project — so a repo
  sharing the account (e.g. a vision pipeline) absorbed another repo's LLM batch. Non-owning connections now skip
  the gap entirely (the owner connection absorbs it); standalone/unconnected use still reconciles fully.

### Changed
- Corrected stale SaaS URLs in docs / examples / skill / comments (`llmseg.ai` and the Vercel preview URL →
  the canonical `https://llmspendguard.com`). No behavior change — the client default URL was already correct.

## [0.2.6] — 2026-06-18

First public release. Same gate + advisor; this cut genericizes the repo for open source.

### Added
- **`spendguard init --chat`** — optional conversational setup: ONE small realtime call on YOUR own key, caged
  under `caps.meta` (intent `spendguard:init`, estimate-first, never the server), parses plain-English budgets
  ("$2k/mo for LLMs and $800 for GPUs") into `caps.llm/compute/total`. Falls back to the deterministic prompts
  if no key / the call fails. Default `init` stays deterministic + zero-LLM.
- **`init` now points to the corpus bootstrap** (`spendguard bootstrap` / the `/spendguard-learn` skill) to seed
  the advisor from past provider history on day one.
- **Coverage 19% → 35%.** The subprocess test runner supports `SPENDGUARD_COVERAGE=1`; coverage now attaches at
  interpreter **startup** via a `process_startup()` `.pth` hook + `COVERAGE_PROCESS_START`, so code the gated
  venv's sitecustomize imports before the tracer would otherwise attach is counted (`__init__` 0→100%, pricing
  17→54%, gate 44→55%). New **offline** unit tests for the formerly-untested CLI/mining/advisor modules —
  `adapters`/`audit`/`backfill`/`bootstrap` 100%, `ledger_sync`/`advise` 98%, `workdone` 97%, `reconcile_openai`
  87%, `reconcile_anthropic` 82% (every provider/network call stubbed — no spend). CI floor raised `15 → 30`.
- **More gate fail-closed tests** (`tests/test_gate_failclosed.py`) — `require()` refuses when disabled / not
  enforcing; the real-time precheck refuses over `GATE_RT_BUDGET`, honors `GATE_ALLOW`, and `GATE_DISABLE` passes
  through (kill switch). All offline (SDK create methods stubbed; no network, no spend).
- **Docs site** — MkDocs Material (`mkdocs.yml`), home is a 60-second [quickstart-as-tutorial](docs/index.md);
  Architecture / Using-with-Claude / Learning-advisor / Roadmap wired into the nav with Mermaid + dark mode.
  **Brand-skinned to match llmspendguard.com** (`docs/stylesheets/extra.css`): warm cream + teal palette,
  editorial Newsreader serif headlines over a system-sans body, shield logo. Published to GitHub Pages via
  `.github/workflows/docs.yml` (strict build); deps pinned in `requirements-docs.txt`.
- **Ruff** lint in CI (`select = ["F","B"]`) — correctness/bug lints; format intentionally *not* imposed (keeps
  the dense, deliberate one-liner style readable). **Release workflow** (`release.yml`) publishes to PyPI on a
  `v*` tag via trusted publishing.
- **ARCHITECTURE.md** rewritten around the extensibility seams (extend, don't fork), with diagrams.
- **Public-release cleanup** — genericized all internal example references (project tags, org names, sample
  emails) to neutral placeholders (`nlp-pipeline` / `vision-pipeline` / `acme` / `you@example.com`); project
  auto-detection keyword maps are now generic illustrations to customize. Behavior unchanged; full suite green.

## [0.2.5] — 2026-06-16

Split caps by resource class + a public-consumption documentation pass.

### Added
- **Split caps by resource class.** Cumulative caps are now per class, each with a `daily` and `monthly`
  window: `caps.llm.{daily,monthly}` (**HARD — gate-enforced**, OpenAI + Anthropic), `caps.compute.{daily,monthly}`
  (**alert-only** — remote-compute / vast.ai launches don't pass through the gate, surfaced in the report +
  dashboard), and `caps.total.{daily,monthly}` (the overall LLM + compute ceiling). Env overrides for each:
  `GATE_LLM_DAILY` · `GATE_LLM_MONTHLY` · `GATE_COMPUTE_DAILY` · `GATE_COMPUTE_MONTHLY` · `GATE_TOTAL_DAILY` ·
  `GATE_TOTAL_MONTHLY` (`config.class_cap`, `config_schema.py`, `resources.compute_exceeded`). The **legacy flat
  `caps.daily` / `caps.monthly` still work** and are honored as the total ceiling.

### Changed
- **Public-docs pass** (no logic changes): `llmspendguard.com` links throughout (README hook, docs index,
  pyproject `Homepage`); a new **"Why llm-spendguard?"** section; explicit **SaaS-status clarity** (the client
  is production-ready and standalone; the team/org server is a separate repo in development) in the README,
  ROADMAP, and the `/spend` skill; a **"Smart attribution"** subsection (WHO `org→team→contributor` × WHAT
  `project·intent·resource`); a stronger **conversational `spendguard init` / set-up-with-Claude** story; a
  clearer **extend-to-any-SDK** path (`register` + adapters + emit, zero deps, fail-open); a **"Getting help"**
  community footer (Issues, Discussions, site); and the PyPI install path alongside `pip install -e .`.
- **New `scripts/README.md`** documenting `bootstrap-remote.sh` (configuring a remote/ephemeral GPU box to
  gate + attribute + push), with prerequisites and an example.
- Code comments noting that the example project→path mappings (`workdone.py`) and project-detection keyword
  patterns (`conv.py`) are tuned to the author's machine and should be customized.

## [0.2.4] — 2026-06-14

Stand the repo on its own + simplify the SaaS seam.

### Changed
- **Relocated out of the consumer-repo tree** to its own directory (`~/Documents/claude/llm-spendguard`). It was
  always its own git repo, but was physically nested in a consumer repo and the gate hooks hardcoded that path.
  Re-pointed the editable install, both `usercustomize` hooks (system + intel python), the batch helper, and the docs/memory.
- **SaaS config simplified to ONE key.** Dropped `team_id`/`org_id` from the client — the server maps the
  Bearer `api_key` to the user→team→org hierarchy. Less to leak, nothing to keep in sync.

### Added
- **`saas.sync_interval`** (`off`|`hourly`|`daily`|`weekly`, default `daily`) — configurable push cadence.
  `spendguard saas sync --if-due` is cron-safe (pushes only when the interval elapsed; `last_sync` tracked in
  `saas_state.json`) and is wired into the daily `report` so the roll-up goes up on schedule automatically.

## [0.2.3] — 2026-06-14

Multi-interpreter coverage + the team/org SaaS client seam (ready to connect to the future server repo).

### Added
- **`spendguard coverage`** — the gate is per-interpreter, and most people run several pythons (3.11, 3.14,
  venvs). This scans every interpreter on the machine (bounded — no recursive `$HOME` walk), reports which
  can actually **import** the LLM SDKs and which are **GATED**, and prints the exact `install-hook` line for
  any gap. "has SDKs" now means *importable* (arch-mismatched installs like intel pydantic on arm64 no
  longer show false positives). Exit 2 if any gap.
- **SaaS client seam** (`saas.py`, `spendguard saas`, `saas.example.json`) — points at the future SEPARATE
  server repo (llmspendguard.com). Config in `~/.spendguard/saas.json` (gitignored) or env: `enabled`, `url`,
  `api_key` (secret), `team_id`, `org_id`, `visibility`. Speaks a documented `/v1` contract
  (`health`/`ledger`/`insights`) with Bearer auth; **degrades gracefully until the server exists**;
  `visibility=private` = nothing leaves the machine. Partner, not supervisor — never overrides local caps.
  New `saas`/`coverage` config section + `saas.json` store wired through `config`/`init`.

### Changed
- `scripts/batch_llm.py`: `estimate_both` → **`multi_llm_estimate`** (it always took N models, not 2);
  `estimate_both`/`dual_estimate` kept as back-compat aliases.

## [0.2.2] — 2026-06-14

Close the **generation-time** bypass: make assistants write gated code, and gate PEP668 system pythons.

### Added
- **`spendguard install-rule [--global | --project DIR]`** — writes a standing rule into `CLAUDE.md` (a
  marked, idempotent block) so **every** Claude/Cursor conversation in that scope is told to route the LLM
  code it builds through spendguard (gated interpreter + `require()` + canonical pricing + estimate-first).
  New doc: [`docs/USING-WITH-CLAUDE.md`](docs/USING-WITH-CLAUDE.md).
- **`install-hook --user --python <interp>`** — gate another interpreter's user site via a **path-injecting
  `usercustomize`** with **no pip**, so it works on PEP668 "externally-managed" pythons (Homebrew/system).
  Fixes the real-world `--user` failure on managed system python.

### Changed
- `install-hook` verification now reports `ENFORCING` (checks the SDK method is actually patched) for the
  target interpreter, not just "importable".

## [0.2.1] — 2026-06-14

Hardening pass after an adversarial code review (three independent reviewers).

### Fixed
- **Fail-open** (critical): gate_fns now run via `_guard` — only `SpendGateRefused` propagates; any other
  error (e.g. `database is locked` under fleet concurrency) logs and lets the call proceed. Also protects
  third-party `register()`'d gate_fns.
- **Anthropic real-time cost** was undercounted ~2× — `input_tokens` excludes cache reads, so the cost
  formula double-subtracted them. Normalized to OpenAI token semantics before pricing.
- **Provider classification** — by `startswith("claude")`, so o-series/embeddings attribute to OpenAI.
- **Cage via CLI** — `cli.main()` now calls `install()` so the advisor's own LLM calls are caged even
  when run via the CLI outside a gated venv.
- **Real-time-budget "allow"** now bypasses only the RT budget (process-local flag), not the per-batch /
  daily / monthly caps.
- **CI price audit** now actually gates the build (removed `|| true`, fixed the call, audit skips its own
  examples); CI runs the full `pytest`.
- **Cost math** clamps cached tokens ≤ input (a bad usage object can no longer inflate cost).

### Added / changed
- Tests for the money-critical core: `pricing`, `reconcile`, `submit`/`estimate` (now 16 test modules).
- `--semantic embed|rubric` equivalence now applies to JSON too (was silently skipped).
- Honest types on the public API (`py.typed` is no longer a lie); honest output in `validate`/`cascade`
  about which signals are coarse heuristics vs proven.
- **Docs:** `docs/ARCHITECTURE.md` (diagrams) + `CONTRIBUTING.md`.

## [0.2.0] — 2026-06-14

The release that turns the cost *gate* into a cost *governor* — it now learns the cheapest config
that keeps quality, and helps you find + prove efficiency wins.

### Added — learning advisor (#6/#7)
- **Per-call corpus** (`calls`): opt-in cost+quality record per call/intent, deferred quality
  (implicit "used" / explicit `feedback`), `spendguard calls` → cost-per-good-result.
- **Advisor** — `advise`/`backtest` (deterministic, no spend), and caged LLM ops `mine` (insights),
  `optimize` (recommendation), `review` (practice audit). All tagged `intent=spendguard:*` and capped
  by a **separate meta budget** (`caps.meta`, default $2/day), excluded from the corpus they analyze.
- **Living insights** (`validate`): conditional, context-rich, lifecycle-tracked (candidate→active→
  refuted/superseded) — re-validated as data grows.
- **Collective learning** (`insights export/import`): opt-in, **scrubbed** (abstracted) rules in,
  low-trust community priors out — corroborated locally before they sway the advisor.
- **History mining** (`mine-history`, `mine-conv`): reconstruct intents from repo artifacts + a graph;
  mine session transcripts for the cost playbook.
- **`bootstrap`**: one cold-start command that mines all history into a ready corpus.

### Added — quality corpus & efficiency lab
- **`fetch-io`**: recover real prompt+output from providers (OpenAI batch files / Anthropic results),
  free, into a bounded `call_io` sample → makes `good%` / `$/good` real.
- **`experiment`**: A/B/n lab — variants vs a baseline on real samples, measuring cost **and**
  output-equivalence (graded `equivalence` ladder: exact→scalar→text; opt-in `--semantic` embed/rubric),
  **graduated** (pilot→kill losers cheap→expand→report ±stderr) to beat the law of small numbers.
- **`promote`**: run a winning config and KEEP the output as production (work-not-wasted); realtime or
  `--batch` (Batch API, 50% off) for large chunks. Workload-tagged.
- **Per-model learnings** (`models`): family rules + verified facts auto-applied on every call
  (gpt-5.5→reasoning='none', mini/nano→'minimal', cache minimums) with self-heal; a **soft denylist**
  (a model killed at the pilot is auto-skipped for that intent, `--reconsider` to retest).

### Added — cost levers & integrations
- **Prompt caching**: `cache-audit` (find reusable prefixes), `cache-test` (prove it engages + measure).
- **Semantic cache / dedup** (`semcache`, `dedup`): opt-in response cache + batch dedup (within-batch +
  cross-run/retry) — avoid re-paying for completed work.
- **Cascade routing** (`cascade`): cheap→verify→escalate (FrugalGPT-style), denylist-aware.
- **Observability**: OTel **GenAI semantic conventions** (metrics + spans) → any OTLP backend
  (Langfuse / Helicone / Phoenix); webhook + in-process callback.
- **Pricing**: `cross-check` vs OpenRouter's public JSON (table now cross-checked by LiteLLM + OpenRouter).

### Packaging
- Renamed distribution to **`llm-spendguard`**; full metadata, classifiers, `py.typed`, optional extras
  (`openai`/`anthropic`/`otel`/`all`/`dev`), `pytest` runner over the suite.

## [0.1.0]

- Pre-spend **gate** (OpenAI/Anthropic SDK overlay) with hard caps + human approval + kill switch.
- Canonical **pricing** table (gpt-5.5 $5/$30 realtime · $2.50/$15 batch; opus-4.8 $5/$25 · $2.50/$12.50),
  layered from LiteLLM + curated + override, with a price-literal audit.
- **Reconcile** (OpenAI/Anthropic batch), daily/weekly/monthly **report** + email, cross-process
  SQLite budgets, declarative config registry + guided setup.
