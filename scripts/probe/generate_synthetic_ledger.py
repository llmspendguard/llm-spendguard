"""Create a reproducible synthetic spendguard ledger in a disposable home.

Set HOME, SPENDGUARD_HOME and PYTHONUSERBASE before starting the interpreter.
The target home must be empty; this probe never operates on an existing ledger.
"""
import argparse
import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import random
from unittest.mock import patch

# Amounts are integer nanodollars, matching the ledger's exact money representation.
SYNTHETIC_AMOUNT_NANO_LIMIT = 1_000_000
SYNTHETIC_NANODOLLARS_PER_DOLLAR = 1_000_000_000
SYNTHETIC_SOURCE = "synthetic-ledger-probe"
SYNTHETIC_PROVIDER = "synthetic"
SYNTHETIC_MODEL = "synthetic"


def populate_synthetic_ledger(home, event_count, call_count, project_count, intent_count,
                              day_count, seed, end_day):
    """Populate a new ledger using production schema and batched writes on one connection."""
    if min(event_count, call_count) < 0 or min(project_count, intent_count, day_count) < 1:
        raise ValueError("counts must be nonnegative; dimensions must be positive")
    home = Path(home).resolve()
    if Path(os.environ["SPENDGUARD_HOME"]).resolve() != home:
        raise ValueError("SPENDGUARD_HOME must equal the requested scratch home before Python starts")
    home.mkdir(parents=True, exist_ok=True)
    from spendguard import config, ledger
    from spendguard.store.call_corpus.calls import _ensure_call_observation_schema

    path = Path(config.db_path())
    if path.exists():
        raise FileExistsError(f"refusing to populate an existing ledger: {path}")
    writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
    connection = writer._conn
    try:
        _ensure_call_observation_schema(connection)
        days = tuple((end_day - datetime.timedelta(days=offset)).isoformat()
                     for offset in range(day_count))
        projects = tuple(f"project-{index}" for index in range(project_count))
        intents = tuple(f"intent-{index}" for index in range(intent_count))
        rng = random.Random(seed)

        def synthetic_ledger_dimensions():
            return rng.choice(days), rng.choice(projects), rng.choice(intents)

        def synthetic_ledger_events():
            for index in range(event_count):
                day, project, intent = synthetic_ledger_dimensions()
                nanos = rng.randrange(1, SYNTHETIC_AMOUNT_NANO_LIMIT + 1)
                timestamp = day + "T00:00:00+00:00"
                yield {"id": f"event-{index}", "source": SYNTHETIC_SOURCE,
                       "occurred_at": timestamp, "ts_utc": timestamp, "recorded_at": timestamp,
                       "tz": "UTC", "local_datetime": timestamp, "day": day, "period": day[:7],
                       "project_primary": project, "intent": intent,
                       "realtime_usd": str(Decimal(nanos) / Decimal(SYNTHETIC_NANODOLLARS_PER_DOLLAR))}

        def synthetic_ledger_calls():
            for index in range(call_count):
                day, project, intent = synthetic_ledger_dimensions()
                nanos = rng.randrange(1, SYNTHETIC_AMOUNT_NANO_LIMIT + 1)
                yield (f"call-{index}", day + "T00:00:00+00:00", project, intent,
                       SYNTHETIC_PROVIDER, SYNTHETIC_MODEL, "realtime", SYNTHETIC_SOURCE,
                       "workload", 0, 0, nanos / SYNTHETIC_NANODOLLARS_PER_DOLLAR,
                       nanos, 1, 1, None, None)

        # The production audit writer reads the clock itself; freeze only that
        # source in this synthetic fixture so its hash chain is reproducible.
        audit_time = end_day.isoformat() + "T00:00:00+00:00"
        with patch.object(ledger, "_now_utc", return_value=audit_time), writer.bulk():
            for event in synthetic_ledger_events():
                writer.record_event(event)
        connection.executemany(
            "INSERT INTO calls(id,ts,project,intent,provider,model,kind,caller,call_class,in_tok,out_tok,cost,cost_nano,"
            "settlement_complete,token_usage_complete,input_cost_floor,input_cost_floor_nano) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", synthetic_ledger_calls())
        connection.commit()
        return {"ledger": str(path), "events": event_count, "calls": call_count,
                "projects": project_count, "intents": intent_count, "days": day_count, "seed": seed}
    finally:
        connection.close()


def parse_synthetic_ledger_arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--events", required=True, type=int)
    parser.add_argument("--calls", required=True, type=int)
    parser.add_argument("--projects", required=True, type=int)
    parser.add_argument("--intents", required=True, type=int)
    parser.add_argument("--days", required=True, type=int)
    parser.add_argument("--seed", required=True, type=int)
    parser.add_argument("--end-day", required=True, type=datetime.date.fromisoformat)
    return parser.parse_args()


if __name__ == "__main__":
    arguments = parse_synthetic_ledger_arguments()
    print(json.dumps(populate_synthetic_ledger(arguments.home, arguments.events, arguments.calls,
                                                arguments.projects, arguments.intents, arguments.days,
                                                arguments.seed, arguments.end_day)))
