# Fleet update propagation

Installing a new wheel, changing an editable checkout, or promoting the green pointer does not rewrite Python objects already loaded into a running process. A long-lived consumer continues executing the modules it imported at startup until it exits and imports them again. `served_sha()` therefore freezes the first observed source commit for the life of the process, while `green_pointer()` is read live; refreshing the served SHA would incorrectly describe the checkout rather than the code in memory ([`src/spendguard/platform/release.py:96`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/platform/release.py#L96), [`src/spendguard/platform/release.py:111`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/platform/release.py#L111)).

## Registry and stale detection

`register_consumer()` records the current PID, package version, frozen served SHA, dirty flag, command line, optional launchd label, and registration time in `fleet.db`. Registration is once per process and deliberately never raises onto the LLM call path ([`src/spendguard/platform/fleet.py:419`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/platform/fleet.py#L419), [`src/spendguard/platform/fleet.py:462`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/platform/fleet.py#L462)). `adapters.call()` invokes it on entry, and daemon entry points may register explicitly, so consumers become visible when they actually use spendguard ([`src/spendguard/generate/execution/adapters.py:426`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/generate/execution/adapters.py#L426)).

`running_consumers()` removes dead PIDs by default and compares each live consumer's frozen `served_sha` with the current green SHA. The result is:

- `stale: true` when both SHAs are known and differ;
- `stale: false` when both are known and equal;
- `stale: null` when the comparison cannot be established, for example with no green pointer or a non-Git/pinned install.

Unknown is not treated as stale, preventing restart loops based on incomplete evidence ([`src/spendguard/platform/fleet.py:553`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/platform/fleet.py#L553), [`src/spendguard/platform/release.py:125`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/platform/release.py#L125)). `spendguard fleet` displays this view; `spendguard fleet --json` emits it as JSON ([`src/spendguard/interface/cli.py:556`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/interface/cli.py#L556)).

## Holding a venv on a version

Use the generated commands below with the target venv and a PEP 440 version. Setting the pin records a version; it does not install it. Install and verify the intended package and enforcing gate before relying on the pin.

```sh
spendguard venv-pin-set --venv VENV_PATH --version VERSION
spendguard venv-pin-show --venv VENV_PATH
spendguard venv-pin-clear --venv VENV_PATH
```

The `.spendguard-version-pin` file is stored in the venv, so it survives registry loss and moves with the venv. `clear` reports an absent pin and can remove a malformed one. A gated run re-registers the venv without clearing its pin. `fleet --stale` names a pinned consumer and shows its pinned and installed versions.

`distribute`, `distribute --check` and `distribute --dry-run` leave a pinned venv's package and hook alone and report both versions. A matching version with an enforcing gate is healthy; a different or missing package, a malformed pin, or a gate that does not enforce is a named problem. Distribution does not repair those problems. Clear or correct the pin and deliberately restore the intended package or gate when intervention is needed.

The other paths treat the pin as follows:

- Explicit `install-hook --venv` may refresh the gate hook using the installed package, but does not replace that package; removing the hook from a pinned venv is refused.
- Import auto-install and the command bootstrap arm the in-process gate; they do not install a package into the venv. Editable-package self-heal and shared package refresh refuse a pinned target by name.
- Release convergence and the fleet reports compare a pinned venv with its own pin, not with the release. A venv that holds its pinned version counts as converged and gets no upgrade advice. A venv whose installed version differs from its pin, and a malformed pin, are named failures.
- Generated remote startup and the standalone remote bootstrap skip package and hook installation for a pinned interpreter, then check the gate with doctor. A failed pin-state probe refuses startup installation.

## Restart and self-exit

`restart_stale(apply=False)` is a dry run. For each confirmed-stale consumer, it resolves a launchd label and reports the `launchctl kickstart -k` it would issue. With `apply=True`, launchd-managed consumers are kickstarted and allowed to respawn onto current code. An unsupervised stale process is never killed because spendguard cannot guarantee it will return; it is placed in the `warn` list for manual restart. Consumers with unknown version status are also warnings, not restart targets ([`src/spendguard/platform/fleet.py:647`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/platform/fleet.py#L647)).

A supervised daemon can instead call `release.exit_if_stale()` periodically or between units of work. It exits only if `should_respawn()` proves both that the loaded code is stale and that a new process would start from the green SHA. This live-HEAD check prevents an exit loop when the checkout and green pointer differ. Unsupervised processes must not use this helper ([`src/spendguard/platform/release.py:136`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/platform/release.py#L136), [`src/spendguard/platform/release.py:150`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/platform/release.py#L150)). The MCP stdio server performs the equivalent handoff after flushing a response, between requests, so no in-flight request is dropped ([`src/spendguard/interface/mcp_server.py:832`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/interface/mcp_server.py#L832)).

## Deploy integration

`spendguard distribute` targets the green pointer, even when the running source is newer or otherwise different.
Its output identifies the target version alongside the convergence summary. When the running version or known
commit differs, the first line and summary also show both identities and the `spendguard deploy` promotion command;
JSON exposes the same information in `running_source_drift` (or null when no difference is established). When
present, its `running` and `target` objects each contain `version` and `sha`; `promote_command` names the command. Deploy
promotes the checkout's current HEAD, so run it from the intended checkout after verifying its HEAD.

Distribution leaves existing startup hooks intact in temporary and scratch environments and in spendguard's own
development worktrees. A venv in another repository's linked worktree is a normal consumer target. Each existing
interpreter gets a post-run probe, including skipped environments. The report names an unarmed interpreter and its
observed version; `summary.already_unarmed_skipped` lists skipped environments that were already unarmed. A skipped
interpreter whose probe cannot run is UNREVIEWED with the probe reason and makes the command exit nonzero, including
under `--check` — except a declared temporary-root interpreter, whose attrition between enumeration and probe is
expected: it is counted in `summary.temporary_roots` and does not fail the run. Deliberately skipped classes
(`summary.development_checkouts`, `summary.hook_free_declared`, `summary.superseded_service_venvs`,
`summary.temporary_roots`) and proven-gone rows (`summary.retired_gone`) are counted in the summary and never make
the exit code nonzero; stragglers, unreviewed rows and held interpreters do. Failed or refused installs retain the
previous hook files. Declared hook-free and superseded service
environments retain their explicit hook-removal behavior.

A running process (an `api:` row) is judged by `distribute` and `distribute --check` on one fact both
commands observe: whether the process is running the target version's code, plus whether anything
supervises it. A restart is requested only for a process that has not converged, and a supervised
service is judged on the registration observed after its restart, bounded by the declared
`fleet.restart_confirm_timeout_s` wait — never on the pre-restart snapshot. Every restart is requested
first and all of them share that one wait. A restart is confirmed by a different process (pid plus
create time) registering under the same label on the target: by commit for an editable install, by
version for a wheel install, which registers no commit. Confirmation only observes the restart; the
new registration then passes the same installation, gate and liveness proof as any other row, and for a
wheel that includes comparing the installed files with the target wheel's record. If the restart cannot be
requested, or the service is not observed on the target within the wait, the row is a straggler with
the named reason. A running process nothing supervises that still runs the earlier code is never
killed: its verdict is `pending_until_process_ends` — it moves to the new version when the process
ends, and nothing supervises it, so the rollout cannot restart it — decided by the single mapping in
`rollout_row_verdict`. Both commands list each such process in `summary.pending` by pid and command
name only (never arguments); a pending process never makes the exit code nonzero.

An interpreter that is not on the target because another one shares, or may share, its install target is
held: its verdict is `pending_until_hold_clears`. `distribute`, `--dry-run` and `--check` compute the hold with
one function, name the holders and the way forward in the row reason, and list the row in `summary.pending`
with `held_by` and `way_forward`. A held interpreter keeps the exit code nonzero, because someone must repair or
remove its holder. An interpreter already converged is not reported as held. A framework interpreter excluded
from installation (for example a copy of one inside a development checkout) never holds the user site it shares
with installable interpreters; an excluded venv still protects its own site.

One install can have launchers that run different architectures and share one user site. Each launcher has its own
staged runtime. The folder name ends in a key that the interpreter itself reports: its cache tag, declared
platform, SOABI and running machine (`platform.machine()`). A universal build declares one platform for all its
architectures, so the running machine is the fact that separates them. The user hook holds no single runtime path.
At start-up it computes the same key in the running interpreter and starts from that interpreter's own folder. When
none is staged there, it starts from the runtime the hook was installed with, as hooks of earlier releases always
did. A hook written by an earlier release keeps its fixed path until the next apply rewrites it, and no automatic
step deletes the old folder: home reclamation only counts runtime folders.

A launcher that cannot stage or import its own runtime (no loadable dependency wheel, no pip, a failed import) does
not hold a sibling whose own runtime passed. The site moves with the siblings, and their services may restart. The
failing launcher keeps its own row with action `preflight-refused`, the failure (`own_runtime_error`) and the way
forward. It is a straggler, so the exit code stays nonzero. A launcher observed running a sibling's runtime is
reported the same way in every mode, even when its own probe imports the target version. An interpreter that could
not be identified, or a refused release wheel, still holds the whole target. `--dry-run` and `--check` import a
runtime that is already staged and never stage one. Before the first apply of a release there is none, and the
preflight entry says `runtime_import: undetermined`.

Every other class that is neither converged nor a
straggler nor unreviewed carries the path that moves it to the new version in its row reason and in
`summary.class_paths`. Every apply run that reached attestation, whatever its exit code (never `--check`
or `--dry-run`, which stay read-only), rebuilds the surface manifest cache through its one writer,
`build_surface_manifest`, so the cache carries the running version. The report's `manifest_cache` says
`rebuilt` with the writer version, or `failed` with the reason, and a failed rebuild is also an unreviewed
row. The same run retires each registration whose interpreter is proven
absent through the one registry writer, reporting the count as
`summary.absent_registrations_pruned` — a re-created environment registers itself again on its next
gated run, so the next run lists none. `--check` reports a stale cache as an unreviewed row whose
reason names the remedy, `spendguard manifest build`, and keeps listing absent registrations as
proven-gone rows without pruning them.

Distribution stores and selects wheels in a commit-specific cache directory. It only reuses a wheel when its
recorded build commit matches the target; an unattributed wheel is rebuilt from that commit. The installer receives
only the selected commit's wheel, and installed content is checked against that wheel. A rollback resolves the
requested version's release tag and verifies the version in that commit; it fails if the release commit cannot be
established. The green version and commit remain separate for the drift notice.

Owner 2026-12-15 12:45, 13:02 and 15:06: retain records, ship working behaviour and keep request paths within time
bounds; wheel verification is reused within a distribution run.

The pre-push clean interpreter is reused only when its fingerprint matches and its installed metadata satisfies the
declared requirements, including the installed extras. An incomplete reused environment is rebuilt; an incomplete
fresh install fails without recording a fingerprint and identifies its unsatisfied requirements.

The default HEAD promotion fetches the configured Git upstream and refuses a checkout behind that upstream, or
one whose upstream or ancestry cannot be established. If fetch fails, it warns and checks the last locally known
upstream; this permits offline deployment while making the freshness limit visible. Explicit-commit promotion is
separate from the deploy command. Owner 2026-12-15 12:45, 13:02 and 15:06: preserve records, ship working
behaviour, and keep request paths within time bounds; this Git check runs during deployment, not on requests.

`spendguard deploy` holds a non-blocking single-instance deploy lock, runs the full gate unless `--no-gate` is supplied, and promotes only after the gate succeeds. The green pointer names committed code; dirty promotion requires the explicit `--allow-dirty` escape hatch ([`src/spendguard/interface/cli.py:522`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/interface/cli.py#L522), [`src/spendguard/platform/release.py:163`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/platform/release.py#L163)).

After promotion, deploy calls `restart_stale(apply=True)` by default. It prints each launchd restart and emits warnings for stale consumers it cannot safely restart. `--no-restart` suppresses this fleet step. Deploy then uses the same structural PATH/pipx discovery as doctor to find in-scope host installations that escaped the persistent registry. Unless `--no-refresh` was requested, each escape is passed through the existing user-gate installation path and the host inventory is reconciled again. Out-of-scope pipx applications are not discovered, registered, or changed: the existing classifier accepts only a pipx environment whose declared main package is `llm-spendguard`. Registered interpreters are refreshed when allowed and re-probed; a pin refuses an automatic package refresh. An install failure, a remaining escape, or any stale or unreachable registered interpreter fails deploy closed ([`src/spendguard/interface/cli.py`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/interface/cli.py), [`src/spendguard/platform/fleet.py`](https://github.com/llmspendguard/llm-spendguard/blob/main/src/spendguard/platform/fleet.py)). This yields the operational sequence:

1. Gate and promote the new green SHA.
2. Compare registered consumers' loaded SHAs with green.
3. Restart launchd-managed stale consumers.
4. Warn about unsupervised or uncomparable consumers so an operator can restart or inspect them.
5. Discover and reconcile registry-escaped in-scope host installations.
6. Verify or refresh every registered interpreter, including newly reconciled escapes, and fail closed on any gap.
7. Let supervised consumers using `exit_if_stale()` hand off at their next safe point.

Promotion alone completes only step 1. A deployment is not fully propagated until stale long-lived consumers have restarted or safely self-exited.

## Periodic orphan sweep

Deploy also installs and kickstarts the registered `com.spendguard.codex-orphan-reap` LaunchAgent. Every 15 minutes
it runs `spendguard reap-orphans --execute --json`, logging to `codex-orphan-reap.log` under the configured spendguard
home. The CLI rotates the log before an append would exceed `FLEET_LOG_MAX_BYTES` (5 MiB) and retains the single
`FLEET_LOG_KEEP` generation; launchd stdout/stderr go to the null device, so its append handling cannot bypass that
bound. This closes the interval when no warm pool is running, and therefore no pool health tick exists to notice
app-servers left behind by a crashed owner.

The job delegates selection and signalling to `warm_stdio_daemon.reap_orphaned_warm_servers`: only a process carrying
spendguard's owner marker whose recorded `(pid, create_time)` is provably dead can be reaped. A live pool's workers and
the user's unmarked codex/kimi processes are never candidates. Exit 0 means the scan ran cleanly (including finding no
orphans, a dry run that finds orphans, or an execute that reaps all of them); exit 1 means a process group remained
alive after the SIGKILL grace. Cross-uid permission denials are counted as proven non-candidates; other unreadable
environments remain visible in a bounded JSON sample with an exact total and are nonfatal.
