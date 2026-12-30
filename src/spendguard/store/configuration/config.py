"""Central config for spendguard — paths, knobs, key loading.

Decoupled from any host repo so the package is portable. Data (gate log, kill-switch
flag, reconcile cache) lives under SPENDGUARD_HOME (default ~/.spendguard). API keys
resolve from the environment first, then SPENDGUARD_ENV or ./.env.
"""

SESSION_FACT_CHUNK_BYTES_DEFAULT = 4 * 1024 * 1024
SESSION_FACT_BATCH_SECONDS_CONFIG_DEFAULT = 1.0
SESSION_FACT_LOCK_WAIT_SECONDS_CONFIG_DEFAULT = 1.0

POOL_SIZING_RESTART_NOTICE = "Restart the pool owner for sizing changes to take effect."
BULK_LANE_DEFAULT_TOKENS_PER_SECOND = 20.0
BULK_LANE_DEADLINE_CEILING_S = 1800.0
LANE_DEFAULT_TIMEOUT_S = 300       # wait for a direct executor call that states no timeout
LEDGER_SPACE_INTERVAL_SECONDS_DEFAULT = 24.0 * 60.0 * 60.0
LEDGER_DEADLETTER_DRAIN_MAX_ROWS = 1024
LEDGER_DEADLETTER_STEP_WORK_S = 0.2
LEDGER_DEADLETTER_LIVE_LOCK_WAIT_S = 0.1
LEDGER_DEADLETTER_SIDE_SUFFIX = ".side."
LEDGER_DEADLETTER_HANDOFF_SEQUENCE = 0
LEDGER_DEADLETTER_OUTCOME_MAX_BYTES = 64 * 1024 * 1024
LEDGER_DEADLETTER_RETRY_LIMIT = 3

from spendguard.store.configuration.config_store import (  # absolute so runpy.run_path(config.__file__) can re-exec this module
    ordered_atomic_sidecar_paths as ordered_atomic_sidecar_paths,
    bounded_file_admission as bounded_file_admission,
    publish_atomic_json_sidecar as publish_atomic_json_sidecar,
    locked_file_path_until_request_deadline as locked_file_path_until_request_deadline,
    append_complete_jsonl_record as append_complete_jsonl_record,
    DEFAULT_SPENDGUARD_HOME as DEFAULT_SPENDGUARD_HOME,
    HOME as HOME,
    FLAG as FLAG,
    LOG as LOG,
    ANTHROPIC_CACHE as ANTHROPIC_CACHE,
    RT_LOG as RT_LOG,
    CONFIG_JSON as CONFIG_JSON,
    CODEX_POOL_SIZE_DEFAULT as CODEX_POOL_SIZE_DEFAULT,
    SETTLEMENT_CALLBACK_ABANDONED_CAP_DEFAULT as SETTLEMENT_CALLBACK_ABANDONED_CAP_DEFAULT,
    CODEX_BROKER_ATTACH_TIMEOUT_DEFAULT_S as CODEX_BROKER_ATTACH_TIMEOUT_DEFAULT_S,
    CODEX_BROKER_OWNER_START_TIMEOUT_DEFAULT_S as CODEX_BROKER_OWNER_START_TIMEOUT_DEFAULT_S,
    CODEX_DAEMON_MAX_WAITERS_DEFAULT as CODEX_DAEMON_MAX_WAITERS_DEFAULT,
    CODEX_DAEMON_REQUEST_READ_TIMEOUT_DEFAULT_S as CODEX_DAEMON_REQUEST_READ_TIMEOUT_DEFAULT_S,
    CODEX_DAEMON_RECYCLE_ON_TIMEOUT_DEFAULT as CODEX_DAEMON_RECYCLE_ON_TIMEOUT_DEFAULT,
    CODEX_WORKSPACE_WRITE_NETWORK_ACCESS_DEFAULT as CODEX_WORKSPACE_WRITE_NETWORK_ACCESS_DEFAULT,
    CODEX_WORKSPACE_WRITE_NETWORK_ACCESS_ENV as CODEX_WORKSPACE_WRITE_NETWORK_ACCESS_ENV,
    CODEX_READ_ONLY_NETWORK_ACCESS_DEFAULT as CODEX_READ_ONLY_NETWORK_ACCESS_DEFAULT,
    CODEX_READ_ONLY_NETWORK_ACCESS_ENV as CODEX_READ_ONLY_NETWORK_ACCESS_ENV,
    CODEX_READ_ONLY_SANDBOX_MODE as CODEX_READ_ONLY_SANDBOX_MODE,
    CODEX_WORKSPACE_WRITE_SANDBOX_MODE as CODEX_WORKSPACE_WRITE_SANDBOX_MODE,
    CODEX_SANDBOX_MODES as CODEX_SANDBOX_MODES,
    CODEX_DAEMON_LEASE_IDLE_S_DEFAULT as CODEX_DAEMON_LEASE_IDLE_S_DEFAULT,
    CODEX_DAEMON_LEASE_MAX_S_DEFAULT as CODEX_DAEMON_LEASE_MAX_S_DEFAULT,
    CODEX_POOL_ISOLATE_DEFAULT as CODEX_POOL_ISOLATE_DEFAULT,
    CODEX_POOL_HEALTH_INTERVAL_DEFAULT_S as CODEX_POOL_HEALTH_INTERVAL_DEFAULT_S,
    CODEX_POOL_HEALTH_STATE_NAME as CODEX_POOL_HEALTH_STATE_NAME,
    CODEX_POOL_RESPAWN_BACKOFF_DEFAULT_S as CODEX_POOL_RESPAWN_BACKOFF_DEFAULT_S,
    CODEX_POOL_RESPAWN_BACKOFF_MULTIPLIER as CODEX_POOL_RESPAWN_BACKOFF_MULTIPLIER,
    CODEX_POOL_RESOURCE_EXHAUSTION_BACKOFF_DEFAULT_S as CODEX_POOL_RESOURCE_EXHAUSTION_BACKOFF_DEFAULT_S,
    CODEX_POOL_RESOURCE_EXHAUSTION_RESTART_THRESHOLD_DEFAULT
    as CODEX_POOL_RESOURCE_EXHAUSTION_RESTART_THRESHOLD_DEFAULT,
    CODEX_POOL_OWNER_MARKER_FILENAME as CODEX_POOL_OWNER_MARKER_FILENAME,
    CODEX_POOL_HOME_STALE_AGE_DEFAULT_S as CODEX_POOL_HOME_STALE_AGE_DEFAULT_S,
    CODEX_POOL_TRUE_VALUES as CODEX_POOL_TRUE_VALUES,
    GROK_WARM_LEADER_POOL_SIZE_DEFAULT as GROK_WARM_LEADER_POOL_SIZE_DEFAULT,
    GROK_LANE_CONCURRENCY_ENV as GROK_LANE_CONCURRENCY_ENV,
    grok_warm_leader_pool_size as grok_warm_leader_pool_size,
    EXPLICIT_TRUE_VALUES as EXPLICIT_TRUE_VALUES,
    WORKSPACE_ROOTS_DEFAULT as WORKSPACE_ROOTS_DEFAULT,
    WORKSPACE_EXTRA_VENV_DIRS_DEFAULT as WORKSPACE_EXTRA_VENV_DIRS_DEFAULT,
    WORKSPACE_SCAN_DEPTH_DEFAULT as WORKSPACE_SCAN_DEPTH_DEFAULT,
    CONSUMER_AUDIT_EXEMPT_DEFAULT as CONSUMER_AUDIT_EXEMPT_DEFAULT,
    codex_network_access_enabled_for_sandbox as codex_network_access_enabled_for_sandbox,
    validate_codex_sandbox_mode as validate_codex_sandbox_mode,
    CODEX_SESSION_REAP_DEFAULTS as CODEX_SESSION_REAP_DEFAULTS,
    _GITROOT_CACHE as _GITROOT_CACHE,
    _scoped_intent_cap_overrides as _scoped_intent_cap_overrides,
    # NOTE: _scoped_intent_cap_lock is deliberately NOT re-exported. It is a fork-reset
    # mutable (new_fork_reset_ledger_state rebinds config_store's own global in the child);
    # a facade re-import would go stale after fork and defeat the ledger-fork-lock inventory.
    # Consumers reach it only via config.scoped_intent_cap(), which reads it bare in config_store.
    _WARNED_ONCE as _WARNED_ONCE,
    CODEX_LEASE_ACTIVE_ENV as CODEX_LEASE_ACTIVE_ENV,
    DISK_GUARD_FLOOR_DEFAULT_BYTES as DISK_GUARD_FLOOR_DEFAULT_BYTES,
    DISK_GUARD_FLOOR_ENV as DISK_GUARD_FLOOR_ENV,
    SPEND_DAILY_ROLLUP_WRITE_TIMEOUT_S as SPEND_DAILY_ROLLUP_WRITE_TIMEOUT_S,
    SPEND_DAILY_ROLLUP_AUDIT_INTERVAL_DEFAULT_SECONDS as SPEND_DAILY_ROLLUP_AUDIT_INTERVAL_DEFAULT_SECONDS,
    _json_mod as _json_mod,
    LEDGER_HOME_ENVIRONMENT_KEY as LEDGER_HOME_ENVIRONMENT_KEY,
    LEDGER_HOME_EXPANSION_ENVIRONMENT_KEY as LEDGER_HOME_EXPANSION_ENVIRONMENT_KEY,
    ConfigurationReadError as ConfigurationReadError,
    SingleInstanceLockUnavailableError as SingleInstanceLockUnavailableError,
    is_explicit_true as is_explicit_true,
    month_start_utc as month_start_utc,
    today_utc as today_utc,
    read_json_cache_entry as read_json_cache_entry,
    update_json as update_json,
    save_config as save_config,
    cfg_invalidate as cfg_invalidate,
    _cfg as _cfg,
    _cfg_get as _cfg_get,
    declared_setting_value as declared_setting_value,
    UNNAMED_CALL_DEFAULT_MODEL as UNNAMED_CALL_DEFAULT_MODEL,
    ADVISOR_REASONING_DEFAULT_MODEL as ADVISOR_REASONING_DEFAULT_MODEL,
    RECALL_DEFAULT_MODEL as RECALL_DEFAULT_MODEL,
    ADVISOR_ADJUDICATOR_DEFAULT_MODEL as ADVISOR_ADJUDICATOR_DEFAULT_MODEL,
    consumer_audit_settings as consumer_audit_settings,
    codex_session_reap_settings as codex_session_reap_settings,
    codex_daemon_pool_settings as codex_daemon_pool_settings,
    grok_lane_concurrency as grok_lane_concurrency,
    codex_daemon_admission_settings as codex_daemon_admission_settings,
    codex_daemon_worker_home_stale_age_s as codex_daemon_worker_home_stale_age_s,
    _advisor_coerced as _advisor_coerced,
    advisor_float as advisor_float,
    advisor_num as advisor_num,
    escalation_ratio as escalation_ratio,
    escalation_baseline_epsilon as escalation_baseline_epsilon,
    shed_lanes as shed_lanes,
    git_root_project as git_root_project,
    cap as cap,
    rt_budget as rt_budget,
    _policy_cap as _policy_cap,
    policy_caps as policy_caps,
    class_cap as class_cap,
    daily_cap as daily_cap,
    monthly_cap as monthly_cap,
    meta_cap as meta_cap,
    scoped_intent_cap as scoped_intent_cap,
    scoped_intent_authorizations as scoped_intent_authorizations,
    intent_cap as intent_cap,
    intent_cap_window_s as intent_cap_window_s,
    external_cap as external_cap,
    advisor_model as advisor_model,
    advisor_judge_model as advisor_judge_model,
    advisor_adjudicator_model as advisor_adjudicator_model,
    recall_model as recall_model,
    budget_backend as budget_backend,
    active_spendguard_home as active_spendguard_home,
    lane_queue_db_path as lane_queue_db_path,
    single_instance_lock as single_instance_lock,
    ssl_context as ssl_context,
    email_config as email_config,
    _project_saas as _project_saas,
    saas_config as saas_config,
    identity_path as identity_path,
    machine_id as machine_id,
    is_email as is_email,
    saas_path as saas_path,
    saas_state_path as saas_state_path,
    disabled as disabled,
    allow as allow,
    api_get as api_get,
    api_get_text as api_get_text,
    keep_backups_default as keep_backups_default,
    keep_corrupt_default as keep_corrupt_default,
    state_path as state_path,
    load_state as load_state,
    save_state as save_state,
    uid as uid,
    content_hash as content_hash,
    warn_once as warn_once,
    project_of_cwd as project_of_cwd,
    record_workspace_project_origin as record_workspace_project_origin,
    disk_guard_floor_bytes as disk_guard_floor_bytes,
    spend_daily_rollup_reporting_timezone as spend_daily_rollup_reporting_timezone,
    spend_daily_rollup_audit_interval_seconds as spend_daily_rollup_audit_interval_seconds,
)

from spendguard.store.configuration.declared_metered_config import (
    DECLARED_METERED_WORKLOADS_DEFAULT as DECLARED_METERED_WORKLOADS_DEFAULT,
    DECLARED_METERED_PLACEHOLDERS as DECLARED_METERED_PLACEHOLDERS,
    declared_metered_workloads as declared_metered_workloads,
    validate_declared_metered_workloads as validate_declared_metered_workloads,
)

from spendguard.store.configuration.ledger_connection import (  # absolute so runpy.run_path(config.__file__) can re-exec this module
    ISOLATED_TEST_ENVIRONMENT_KEY as ISOLATED_TEST_ENVIRONMENT_KEY,
    ISOLATED_TEST_ENABLED_VALUE as ISOLATED_TEST_ENABLED_VALUE,
    SQLITE_CONNECT_AUDIT_EVENT as SQLITE_CONNECT_AUDIT_EVENT,
    SQLITE_MEMORY_DATABASE_NAME as SQLITE_MEMORY_DATABASE_NAME,
    SQLITE_FILE_URI_SCHEME as SQLITE_FILE_URI_SCHEME,
    SQLITE_MEMORY_MODE_QUERY_KEY as SQLITE_MEMORY_MODE_QUERY_KEY,
    SQLITE_MEMORY_MODE_QUERY_VALUE as SQLITE_MEMORY_MODE_QUERY_VALUE,
    ISOLATED_SQLITE_ROOT_ENVIRONMENT_KEYS as ISOLATED_SQLITE_ROOT_ENVIRONMENT_KEYS,
    COVERAGE_DATA_FILE_ENVIRONMENT_KEY as COVERAGE_DATA_FILE_ENVIRONMENT_KEY,
    COVERAGE_DEFAULT_DATA_FILE_NAME as COVERAGE_DEFAULT_DATA_FILE_NAME,
    ISOLATED_SQLITE_IMPORT_HOME_ROOT as ISOLATED_SQLITE_IMPORT_HOME_ROOT,
    IsolatedSQLitePathError as IsolatedSQLitePathError,
    isolated_sqlite_target_path as isolated_sqlite_target_path,
    is_coverage_data_file_path as is_coverage_data_file_path,
    validate_isolated_sqlite_open_path as validate_isolated_sqlite_open_path,
    isolated_sqlite_connect_audit_hook as isolated_sqlite_connect_audit_hook,
    db_path as db_path,
    LEDGER_MAX_CONNECTIONS_DEFAULT as LEDGER_MAX_CONNECTIONS_DEFAULT,
    LEDGER_READ_POOL_CAP_DEFAULT as LEDGER_READ_POOL_CAP_DEFAULT,
    LEDGER_POOL_IDLE_TIMEOUT_DEFAULT_S as LEDGER_POOL_IDLE_TIMEOUT_DEFAULT_S,
    LEDGER_CACHE_BUDGET_KIB as LEDGER_CACHE_BUDGET_KIB,
    LEDGER_MMAP_BUDGET_BYTES as LEDGER_MMAP_BUDGET_BYTES,
    LEDGER_CONNECT_TIMEOUT_S as LEDGER_CONNECT_TIMEOUT_S,
    LEDGER_WRITE_TIMEOUT_S as LEDGER_WRITE_TIMEOUT_S,
    LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S as LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S,
    LEDGER_WRITE_IN_FLIGHT_OUTCOME_BUDGET_S as LEDGER_WRITE_IN_FLIGHT_OUTCOME_BUDGET_S,
    LEDGER_STARTUP_BUDGET_S as LEDGER_STARTUP_BUDGET_S,
    LEDGER_QUERY_PROGRESS_VM_INSTRUCTIONS as LEDGER_QUERY_PROGRESS_VM_INSTRUCTIONS,
    LEDGER_READ_TIME_BUDGET_S as LEDGER_READ_TIME_BUDGET_S,
    LEAK_CACHE_REFRESH_READ_TIME_BUDGET_S as LEAK_CACHE_REFRESH_READ_TIME_BUDGET_S,
    LEDGER_QUERY_DEADLINE_S as LEDGER_QUERY_DEADLINE_S,
    LEDGER_READ_ROW_CAP as LEDGER_READ_ROW_CAP,
    LEDGER_READ_PROGRESS_VM_INSTRUCTIONS as LEDGER_READ_PROGRESS_VM_INSTRUCTIONS,
    LEDGER_BUSY_TIMEOUT_MS as LEDGER_BUSY_TIMEOUT_MS,
    LEDGER_WAL_CHECKPOINT_INTERVAL_DEFAULT_S as LEDGER_WAL_CHECKPOINT_INTERVAL_DEFAULT_S,
    LEDGER_WAL_CHECKPOINT_BUSY_TIMEOUT_MS as LEDGER_WAL_CHECKPOINT_BUSY_TIMEOUT_MS,
    LEDGER_WAL_CHECKPOINT_CADENCE_WAIT_FRACTION as LEDGER_WAL_CHECKPOINT_CADENCE_WAIT_FRACTION,
    LEDGER_TIMEOUT_MS_PER_S as LEDGER_TIMEOUT_MS_PER_S,
    LEDGER_WAL_AUTOCHECKPOINT_PAGES as LEDGER_WAL_AUTOCHECKPOINT_PAGES,
    LEDGER_READ_BUSY_TIMEOUT_MS as LEDGER_READ_BUSY_TIMEOUT_MS,
    LEDGER_REQUEST_DISCONNECT_POLL_S as LEDGER_REQUEST_DISCONNECT_POLL_S,
    LEDGER_JOURNAL_LIMIT_BYTES as LEDGER_JOURNAL_LIMIT_BYTES,
    LEDGER_HOME_IDENTITY_CACHE_SIZE as LEDGER_HOME_IDENTITY_CACHE_SIZE,
    LedgerHomeIsolationError as LedgerHomeIsolationError,
    require_ledger_home_alignment as require_ledger_home_alignment,
    LedgerConnectionLimitError as LedgerConnectionLimitError,
    ledger_connection_limit as ledger_connection_limit,
    ledger_read_pool_settings as ledger_read_pool_settings,
    ledger_wal_checkpoint_interval_s as ledger_wal_checkpoint_interval_s,
    ledger_wal_checkpoint_busy_timeout_ms as ledger_wal_checkpoint_busy_timeout_ms,
    ledger_wal_autocheckpoint_pages as ledger_wal_autocheckpoint_pages,
    ledger_read_busy_timeout_ms as ledger_read_busy_timeout_ms,
    ledger_connection_count as ledger_connection_count,
    run_ledger_setup_pragmas as run_ledger_setup_pragmas,
    budget_ledger_connection_memory as budget_ledger_connection_memory,
    open_ledger_connection as open_ledger_connection,
    ensure_ledger_schema as ensure_ledger_schema,
    tune_ledger_connection as tune_ledger_connection,
    recycle_idle_ledger_connections as recycle_idle_ledger_connections,
    managed_ledger_read_connection as managed_ledger_read_connection,
    open_ledger_maintenance_connection as open_ledger_maintenance_connection,
    report_ledger_connection_counts as report_ledger_connection_counts,
    pooled_ledger_conn as pooled_ledger_conn,
    rollback_ledger_conn as rollback_ledger_conn,
    reset_ledger_conn as reset_ledger_conn,
    ledger_op as ledger_op,
    with_ledger_read_lease as with_ledger_read_lease,
    fresh_ledger_conn as fresh_ledger_conn,
)

PACKAGE_EXIT_GRACE_DEFAULT_S = LEDGER_WRITE_TIMEOUT_S
PACKAGE_EXIT_GRACE_CONFIG_SECTION = "runtime"
PACKAGE_EXIT_GRACE_CONFIG_KEY = "package_exit_grace_s"

import os as os

from spendguard.store.configuration.cli_resolution import resolve_cli as resolve_cli
from spendguard.store.configuration.cli_resolution import cli_resolver as cli_resolver
from spendguard.store.configuration.config_accessors import set_config_accessors
from spendguard.store.configuration.lane_subprocess_env import (
    lane_plan_env as lane_plan_env,
    lane_exec_env as lane_exec_env,
    lane_exec_env_for_size_check as lane_exec_env_for_size_check,
    refuse_isolated_cli_launch as refuse_isolated_cli_launch,
    IsolatedCliLaunchError as IsolatedCliLaunchError,
    CLI_TEST_OFFLINE_ENVIRONMENT_KEY as CLI_TEST_OFFLINE_ENVIRONMENT_KEY,
    CLI_TEST_OFFLINE_ENABLED_VALUE as CLI_TEST_OFFLINE_ENABLED_VALUE,
)
from spendguard.store.configuration.ledger_connection_accessors import set_ledger_connection_accessors
from spendguard.store.configuration.provider_keys import (  # absolute so runpy.run_path(config.__file__) can re-exec this module
    KEYS_ENV as KEYS_ENV,
    _key_profile as _key_profile,
    api_key as api_key,
    dotenv_key_shadow_report as dotenv_key_shadow_report,
    key_fingerprint as key_fingerprint,
    key_shadow_report as key_shadow_report,
    key_source as key_source,
    load_key_files as load_key_files,
    provider_key_status as provider_key_status,
)


# ── per-adapter state files ──────────────────────────────────────────────────────────────────────────────


# Expose config's state/value accessors to modules that must not import config — breaks the
# resource_state/route_realized/disk_guard→config cycles (all read via the config_accessors leaf).
set_config_accessors(load_state, save_state, _cfg_get, db_path, disk_guard_floor_bytes, ledger_op, pooled_ledger_conn, uid,
                     lambda: HOME, ssl_context, api_key, KEYS_ENV, warn_once)


def read_declared_package_exit_grace_s():
    """Read the declared package-exit grace for the exit coordinator's shared deadline.

    Configuration is the declared-grace home but must not import upward into
    platform: the exit coordinator's grace reader is installed by the
    platform-side registration seam, which reads the value through the
    configuration surface.
    """
    # Literal section/key: the configuration read ratchet
    # (tests/test_configuration_read_declarations.py) counts constant-fed reads as
    # unreviewed dynamic reads; the setting is declared in config_schema.SETTINGS.
    return _cfg_get("runtime", "package_exit_grace_s", PACKAGE_EXIT_GRACE_DEFAULT_S)


set_ledger_connection_accessors(
    open_ledger_connection, db_path, ledger_wal_checkpoint_interval_s,
    ledger_wal_checkpoint_busy_timeout_ms, LEDGER_READ_TIME_BUDGET_S,
    LEDGER_TIMEOUT_MS_PER_S, LEDGER_QUERY_PROGRESS_VM_INSTRUCTIONS,
    LedgerConnectionLimitError,
)


# Cache publication never waits behind a spend writer; the authoritative heap is available.


# Cached provider verdicts older than this are reported as stale.
LEAK_CACHE_STALE_AFTER_SECONDS = 24 * 60 * 60
QUEUE_MANAGE_LAUNCHD_INTERVAL_S = 300


# Shared budget for individual Git identity probes.
GIT_PROBE_TIMEOUT_SECONDS = 3


def matching_intent_family_caps(intent):
    """Configured :* families covering this intent, including family-specific env overrides."""
    import os
    from spendguard.store.configuration import config_store
    caps = config_store._cfg_get("caps", "intent_caps", {}) or {}
    result = {}
    for key, value in caps.items():
        if isinstance(key, str) and key.endswith(":*") and intent.startswith(key[:-1]):
            env_key = "GATE_INTENT_CAP_" + "".join(c if c.isalnum() else "_" for c in key).upper()
            result[key] = float(os.getenv(env_key, value))
    return result


def validate_consumer_declarations(declarations):
    """Validate and index reasoned declarations by their resolved absolute path."""
    from pathlib import Path
    if not isinstance(declarations, list):
        raise ValueError("consumer_audit_declarations must be a list")
    indexed = {}
    for declaration in declarations:
        if not isinstance(declaration, dict):
            raise ValueError("consumer declaration must be an object")
        path, status, reason = (declaration.get(key) for key in ("path", "status", "reason"))
        if (not isinstance(path, str) or not Path(path).is_absolute()
                or status not in ("exempt", "governed") or not isinstance(reason, str) or not reason.strip()):
            raise ValueError("consumer declaration requires an absolute path, exempt/governed status and reason")
        resolved = Path(path).resolve()
        if resolved in indexed:
            raise ValueError(f"duplicate consumer declaration: {resolved}")
        indexed[resolved] = {"path": str(resolved), "status": status, "reason": reason}
    return indexed


def consumer_declaration_for(venv, repository=None):
    """Resolve a reasoned operator declaration, preferring the exact venv over its repository."""
    from pathlib import Path
    indexed = validate_consumer_declarations(_cfg().get("consumer_audit_declarations", []))
    for candidate in (venv, repository):
        if candidate is not None and Path(candidate).resolve() in indexed:
            return indexed[Path(candidate).resolve()]
    return None


BILLED_VIOLATION_REQUIRED_FIELDS = frozenset((
    "intent", "model", "reserved", "settled", "outcome", "sequence", "scope_id", "late_violation",
))


def billed_violation_fields_complete(record):
    """Recognize a complete writer-produced violation record."""
    return isinstance(record, dict) and BILLED_VIOLATION_REQUIRED_FIELDS <= record.keys()


BILLED_SQLITE_INTEGER_MIN = -(1 << 63)
BILLED_SQLITE_INTEGER_MAX = (1 << 63) - 1


def coerce_billed_audit_primitive(value):
    """Close a caller value over JSON and SQLite-safe audit primitives."""
    import decimal
    import json
    import math
    if value is None or type(value) is bool:
        return value, None
    if isinstance(value, int):
        number = int.__int__(value)
        return (number if BILLED_SQLITE_INTEGER_MIN <= number <= BILLED_SQLITE_INTEGER_MAX else str(decimal.Decimal(number))), None
    if isinstance(value, float):
        number = float.__float__(value)
        return (number if math.isfinite(number) else str(number)), None
    if isinstance(value, str):
        rendered, method = str.__str__(value), None
    else:
        try:
            rendered = str.__str__(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
            method = "json"
        except Exception:
            try:
                rendered, method = str.__str__(repr(value)), "repr"
            except Exception:
                try:
                    kind = type(value)
                    rendered = type.__getattribute__(kind, "__module__") + "." + type.__getattribute__(kind, "__qualname__")
                except Exception:
                    rendered = "unknown"
                rendered, method = rendered + " (rendering failed)", "type"
    safe = rendered.encode("utf-8", "backslashreplace").decode("utf-8").replace("\x00", "\\x00")
    if safe != rendered:
        method = f"{method},escaped" if method and method != "json" else "escaped"
    return safe, method


def billed_audit_rendering_fallbacks(fields):
    """Describe failed renderers and lossy character escapes for each field."""
    return [f"{field}:{part}" for field, method in fields for part in (method or "").split(",")
            if part in ("repr", "type", "escaped")]


def encode_audit_json(value):
    """Losslessly encode structured metadata; bodies are never passed to this function."""
    import json
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _ensure_billed_violation_events(connection):
    connection.execute("CREATE TABLE IF NOT EXISTS billed_violation_events ("
                       "scope_label TEXT NOT NULL, detail TEXT NOT NULL, late INTEGER NOT NULL)")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(billed_violation_events)")}
    if "event_key" not in columns:
        connection.execute("ALTER TABLE billed_violation_events ADD COLUMN event_key TEXT")
    index_columns = list(connection.execute("PRAGMA index_info(billed_violation_event_identity)"))
    if index_columns and index_columns[0][2] != "event_key":
        connection.execute("DROP INDEX billed_violation_event_identity")
    connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS billed_violation_event_identity ON "
                       "billed_violation_events(event_key) WHERE event_key IS NOT NULL")


def record_billed_scope_violation(label, record, *, late):
    """Record every violation durably and announce it even without a scope listener."""
    import hashlib
    import json
    import sys

    try:
        print(f"[spend_gate] BILLED BOUND VIOLATION scope={label} late={late}: {record}", file=sys.stderr)
    except Exception:
        pass
    with ledger_op("billed_violation_events", _ensure_billed_violation_events) as connection:
        detail = json.dumps(record, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
        event_key = hashlib.sha256(detail.encode("ascii")).hexdigest()
        connection.execute("INSERT OR IGNORE INTO billed_violation_events (scope_label,detail,late,event_key) "
                           "VALUES (?,?,?,?)", (label, detail, int(late), event_key))


def read_billed_scope_violations(scope_id, *, stats=None):
    """Read persisted violation evidence for a unique scope."""
    import json

    with ledger_op("billed_violation_events", _ensure_billed_violation_events) as connection:
        rows = connection.execute("SELECT CAST(detail AS BLOB), CASE WHEN late THEN 1 ELSE 0 END "
                                  "FROM billed_violation_events").fetchall()
    events, unreadable = [], 0
    for detail, late in rows:
        try:
            record = json.loads(detail.decode("utf-8"))
        except (ValueError, TypeError, AttributeError, UnicodeDecodeError, RecursionError, MemoryError):
            record = None
        if not billed_violation_fields_complete(record):
            unreadable += 1
        elif scope_id is not None and record.get("scope_id") == scope_id:
            events.append({**record, "late": bool(late)})
    if stats is not None:
        stats["unreadable_violation_rows"] = unreadable
    return sorted(events, key=lambda event: event.get("sequence") if isinstance(event.get("sequence"), int) else 0)


def _declared_lane_seconds(setting, declared, lane, default):
    """One lane's entry in a {lane: seconds} advisor setting, else `default`; an unusable value is refused by name.

    ConfigurationReadError, not ValueError: lane lookup treats any other import failure as "no lane", which would
    send plan work to the metered API because of a typing mistake in a settings file."""
    import math
    value = declared.get(lane) if isinstance(declared, dict) else declared
    value = default if value is None else value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ConfigurationReadError(f"{setting} for lane {lane!r} must be a positive number of seconds, got {value!r}")
    return value


def lane_default_timeout_s(lane):
    """Seconds a lane call may wait when its caller states no timeout (advisor.lane_default_timeouts_s).

    It never limits a timeout the caller stated; lane_deadline_ceiling_s does."""
    return _declared_lane_seconds("lane_default_timeouts_s", _cfg_get("advisor", "lane_default_timeouts_s", None) or {},
                                  lane, LANE_DEFAULT_TIMEOUT_S)


def lane_deadline_ceiling_s(lane):
    """The longest deadline any call on `lane` may be given, whether the caller asked for it or it was sized.

    advisor.lane_deadline_ceilings_s[lane], else the one default advisor.bulk_deadline_ceiling_s."""
    return float(_declared_lane_seconds(
        "lane_deadline_ceilings_s", _cfg_get("advisor", "lane_deadline_ceilings_s", None) or {}, lane,
        _cfg_get("advisor", "bulk_deadline_ceiling_s", BULK_LANE_DEADLINE_CEILING_S)))


def resolve_config_schema_lazy_export(name, base_settings, config):
    """Resolve schema exports without importing catalogue settings during gate startup."""
    from .capability_catalog_settings import CAPABILITY_CATALOG_SETTING

    def resolved_settings():
        if CAPABILITY_CATALOG_SETTING not in base_settings:
            base_settings.append(CAPABILITY_CATALOG_SETTING)
        return base_settings

    def configured_agent_near_cap_threshold():
        declared = next(item for item in resolved_settings()
                        if item["section"] == "agent_spawn_gate" and item["key"] == "near_cap_remaining_pct")
        return float(config._cfg_get("agent_spawn_gate", "near_cap_remaining_pct", declared["default"]))

    def sections():
        out = {}
        for setting in resolved_settings():
            out.setdefault(setting["section"], []).append(setting)
        return out

    return {"SETTINGS": resolved_settings, "configured_agent_near_cap_threshold": lambda: configured_agent_near_cap_threshold,
            "sections": lambda: sections}[name]()
