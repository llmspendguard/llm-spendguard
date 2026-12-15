"""Accessor bridge for cyclic consumers that need config state/value operations.

This dependency-free leaf lets consumers such as ``resource_state`` use config's
``load_state``/``save_state``/``_cfg_get`` without importing ``config`` and
re-creating the cycle. Config wires its real functions during its eager import.
"""

RECLAIM_DELEGATE_ABANDONMENT_AGE_HOURS_DEFAULT = 24

_load_persisted_state = None
_save_persisted_state = None
_get_config_value = None
_db_path = None
_disk_guard_floor_bytes = None
_ledger_op = None
_pooled_ledger_conn = None
_uid = None
_home_getter = None
_ssl_context = None
_api_key = None
_keys_env = None
_warn_once = None


def set_config_accessors(load_state, save_state, cfg_get, db_path, disk_guard_floor_bytes,
                         ledger_op, pooled_ledger_conn, uid, home_getter, ssl_context,
                         api_key, keys_env, warn_once):
    """Injected by config with the existing five functions plus config.ledger_op,
    config.pooled_ledger_conn, config.uid, config.HOME via a live getter, and
    config.ssl_context."""
    global _load_persisted_state, _save_persisted_state, _get_config_value, _db_path, _disk_guard_floor_bytes
    global _ledger_op, _pooled_ledger_conn, _uid, _home_getter, _ssl_context
    global _api_key, _keys_env, _warn_once
    _load_persisted_state = load_state
    _save_persisted_state = save_state
    _get_config_value = cfg_get
    _db_path = db_path
    _disk_guard_floor_bytes = disk_guard_floor_bytes
    _ledger_op = ledger_op
    _pooled_ledger_conn = pooled_ledger_conn
    _uid = uid
    _home_getter = home_getter
    _ssl_context = ssl_context
    _api_key = api_key
    _keys_env = keys_env
    _warn_once = warn_once


def load_persisted_state(name, default=None):
    if _load_persisted_state is None:
        raise RuntimeError("import spendguard before loading persisted state so config can wire its accessors")
    return _load_persisted_state(name, default)


def save_persisted_state(name, obj, loud=True):
    if _save_persisted_state is None:
        raise RuntimeError("import spendguard before saving persisted state so config can wire its accessors")
    return _save_persisted_state(name, obj, loud=loud)


def get_config_value(section, key, default=None):
    if _get_config_value is None:
        raise RuntimeError("import spendguard before reading config values so config can wire its accessors")
    return _get_config_value(section, key, default)


def get_db_path():
    if _db_path is None:
        raise RuntimeError("import spendguard before reading the database path so config can wire its accessors")
    return _db_path()


def get_disk_guard_floor_bytes():
    if _disk_guard_floor_bytes is None:
        raise RuntimeError("import spendguard before reading the disk guard floor so config can wire its accessors")
    return _disk_guard_floor_bytes()


def open_ledger_op(key, ensure_schema, path=None):
    if _ledger_op is None:
        raise RuntimeError("import spendguard before opening a ledger operation so config can wire its accessors")
    return _ledger_op(key, ensure_schema, path)


def open_pooled_ledger_conn(key, ensure_schema, path=None):
    if _pooled_ledger_conn is None:
        raise RuntimeError("import spendguard before opening a pooled ledger connection so config can wire its accessors")
    return _pooled_ledger_conn(key, ensure_schema, path)


def new_uid(n=16):
    if _uid is None:
        raise RuntimeError("import spendguard before creating a uid so config can wire its accessors")
    return _uid(n)


def home_dir():
    if _home_getter is None:
        raise RuntimeError("import spendguard before reading the home directory so config can wire its accessors")
    return _home_getter()


def open_ssl_context():
    if _ssl_context is None:
        raise RuntimeError("import spendguard before opening an SSL context so config can wire its accessors")
    return _ssl_context()


def resolve_provider_api_key(name):
    if _api_key is None:
        raise RuntimeError("import spendguard before resolving a provider API key so config can wire its accessors")
    return _api_key(name)


def config_keys_env_path():
    if _keys_env is None:
        raise RuntimeError("import spendguard before reading the keys environment path so config can wire its accessors")
    return _keys_env


def emit_config_warn_once(msg, prefix=""):
    if _warn_once is None:
        raise RuntimeError("import spendguard before emitting a config warning so config can wire its accessors")
    return _warn_once(msg, prefix)
