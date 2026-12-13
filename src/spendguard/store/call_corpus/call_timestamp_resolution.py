"""Fixed write-side timestamp shapes for calls ledger rows."""

import datetime

CALL_TIMESTAMP_DAY_RESOLUTION = "day"
CALL_TIMESTAMP_INSTANT_RESOLUTION = "instant"
CALL_TIMESTAMP_DAY_SHAPE = "%Y-%m-%d"
CALL_TIMESTAMP_DAY_LENGTH = 10
CALL_TIMESTAMP_INSTANT_SHAPE = "%Y-%m-%dT%H:%M:%S+00:00"
CALL_TIMESTAMP_LEGACY_NAIVE_SHAPE = "%Y-%m-%dT%H:%M:%S"
CALL_TIMESTAMP_SECONDS_PRECISION = "seconds"
CALL_CREATION_INSTANT_CACHE_KEY = "created_at_instant"
CALL_CREATION_DAY_CACHE_KEY = "created_at"
CALL_CACHE_COST_KEY = "cost"
CALL_CACHE_BY_MODEL_KEY = "by_model"
CALL_CACHE_INPUT_TOKENS_KEY = "in"
CALL_CACHE_OUTPUT_TOKENS_KEY = "out"
CALL_INSERT_TIMESTAMP_KEY = "ts"
CALL_INSERT_RESOLUTION_KEY = "ts_resolution"


def canonicalize_call_creation_instant(created_at):
    """Convert a provider epoch or offset-aware RFC3339 creation time to UTC seconds."""
    if isinstance(created_at, bool):
        raise ValueError("creation instant must be epoch seconds or aware RFC3339")
    if isinstance(created_at, (int, float)):
        parsed = datetime.datetime.fromtimestamp(created_at, datetime.timezone.utc)
    elif isinstance(created_at, str):
        parsed = datetime.datetime.fromisoformat(created_at)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("creation instant requires a timezone")
        parsed = parsed.astimezone(datetime.timezone.utc)
    else:
        raise ValueError("creation instant must be epoch seconds or aware RFC3339")
    return parsed.isoformat(timespec=CALL_TIMESTAMP_SECONDS_PRECISION)


class BackfillCreationRow(tuple):
    """Seven positional ledger fields plus a real creation instant when known."""

    def __new__(cls, values, creation_instant=None):
        row = super().__new__(cls, values)
        row.creation_instant = creation_instant
        return row


def backfill_creation_row(values, created_at):
    """Attach a provider's actual creation instant to its seven ledger fields."""
    return BackfillCreationRow(values, canonicalize_call_creation_instant(created_at))


def backfill_cached_row(provider, model, cost, usage, cache_entry, batch_id):
    """Attach an instant only when the cache contains that field."""
    values = (provider, model, cost, usage.get(CALL_CACHE_INPUT_TOKENS_KEY, 0),
              usage.get(CALL_CACHE_OUTPUT_TOKENS_KEY, 0), cache_entry.get(CALL_CREATION_DAY_CACHE_KEY), batch_id)
    return BackfillCreationRow(values, optional_cached_call_creation_instant(cache_entry))


def call_creation_cache_fields(created_at):
    """Return the UTC day and complete instant for an Anthropic batch cache entry."""
    creation_instant = canonicalize_call_creation_instant(created_at)
    return {
        CALL_CREATION_DAY_CACHE_KEY: creation_instant[:CALL_TIMESTAMP_DAY_LENGTH],
        CALL_CREATION_INSTANT_CACHE_KEY: creation_instant,
    }


def creation_cache_record(created_at, cost, by_model):
    """Build the reconciler's complete cached batch record."""
    return {**call_creation_cache_fields(created_at), CALL_CACHE_COST_KEY: cost,
            CALL_CACHE_BY_MODEL_KEY: by_model}


def optional_cached_call_creation_instant(cache_entry):
    """Keep legacy day-only cache entries free of invented creation times."""
    creation_instant = cache_entry.get(CALL_CREATION_INSTANT_CACHE_KEY)
    if creation_instant is None:
        return None
    return canonicalize_call_creation_instant(creation_instant)


def backfill_timestamp_fields(row, day):
    """Choose the recorded timestamp and declared resolution, checking its UTC day."""
    creation_instant = getattr(row, "creation_instant", None)
    if creation_instant is None:
        return {CALL_INSERT_TIMESTAMP_KEY: day, CALL_INSERT_RESOLUTION_KEY: CALL_TIMESTAMP_DAY_RESOLUTION}
    if creation_instant[:CALL_TIMESTAMP_DAY_LENGTH] != day:
        raise ValueError("batch creation instant and UTC day disagree")
    return {CALL_INSERT_TIMESTAMP_KEY: creation_instant, CALL_INSERT_RESOLUTION_KEY: None}


def prepare_call_insert_timestamp(timestamp, declared_resolution):
    """Supply the current instant when absent and validate the insertion contract."""
    if timestamp is None:
        timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec=CALL_TIMESTAMP_SECONDS_PRECISION)
    validated_call_timestamp_resolution(timestamp, declared_resolution)
    return timestamp


def validated_call_timestamp_resolution(timestamp, declared_resolution):
    """Validate the live shapes and the explicit declaration required for day rows."""
    try:
        actual_resolution = classify_call_timestamp_resolution(timestamp)
    except ValueError:
        if not is_legacy_naive_call_instant(timestamp):
            raise
        actual_resolution = CALL_TIMESTAMP_INSTANT_RESOLUTION
    if actual_resolution == CALL_TIMESTAMP_DAY_RESOLUTION and declared_resolution != CALL_TIMESTAMP_DAY_RESOLUTION:
        raise ValueError("day-resolution calls timestamp requires explicit declaration")
    if declared_resolution is not None and declared_resolution != actual_resolution:
        raise ValueError("calls timestamp resolution declaration disagrees with value")
    return actual_resolution


def classify_call_timestamp_resolution(timestamp):
    """Classify exactly the live UTC instant or UTC day shape; reject every other shape."""
    if not isinstance(timestamp, str):
        raise ValueError("calls timestamp must be text")
    for shape, resolution in (
        (CALL_TIMESTAMP_INSTANT_SHAPE, CALL_TIMESTAMP_INSTANT_RESOLUTION),
        (CALL_TIMESTAMP_DAY_SHAPE, CALL_TIMESTAMP_DAY_RESOLUTION),
    ):
        try:
            parsed = datetime.datetime.strptime(timestamp, shape)
        except ValueError:
            continue
        if parsed.strftime(shape) == timestamp:
            return resolution
    raise ValueError(f"unsupported calls timestamp shape: {timestamp!r}")


def is_legacy_naive_call_instant(timestamp):
    """Recognize timezone-free fixture instants retained for unchanged historical tests."""
    if not isinstance(timestamp, str):
        return False
    try:
        parsed = datetime.datetime.strptime(timestamp, CALL_TIMESTAMP_LEGACY_NAIVE_SHAPE)
    except ValueError:
        return False
    return parsed.strftime(CALL_TIMESTAMP_LEGACY_NAIVE_SHAPE) == timestamp
