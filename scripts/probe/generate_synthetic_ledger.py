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
from types import SimpleNamespace
from unittest.mock import patch

# Amounts are integer nanodollars, matching the ledger's exact money representation.
SYNTHETIC_AMOUNT_NANO_LIMIT = 1_000_000
SYNTHETIC_NANODOLLARS_PER_DOLLAR = 1_000_000_000
SYNTHETIC_SOURCE = "synthetic-ledger-probe"
SYNTHETIC_PROVIDER = "synthetic"
SYNTHETIC_MODEL = "synthetic"
SYNTHETIC_CALL_BATCH_SIZE = 500
SYNTHETIC_RECONCILIATION_MARKER = "(provider-batch)"


def synthetic_project_schedule(rng, projects, *, skew):
    """Visit each project once, then sample a reproducible rank-weighted tail."""
    from itertools import accumulate
    cumulative = tuple(accumulate((index + 1) ** -skew for index in range(len(projects))))
    yield from projects
    while True:
        yield rng.choices(projects, cum_weights=cumulative, k=1)[0]


def populate_synthetic_ledger(home, event_count, call_count, project_count, intent_count,
                              day_count, seed, end_day, incomplete_share=0, external_share=0, meta_share=0,
                              project_skew=0, estimate_per_project=0, zero_spend_project=False,
                              estimate_sources=None, reconciliation_per_project=0):
    """Populate a new ledger using production schema and batched writes on one connection."""
    if min(event_count, call_count) < 0 or min(project_count, intent_count, day_count) < 1:
        raise ValueError("counts must be nonnegative; dimensions must be positive")
    if project_skew < 0 or (project_skew and event_count + call_count < project_count):
        raise ValueError("project skew must be nonnegative and the population must fit in the rows")
    if not (0 <= incomplete_share <= 1 and 0 <= external_share <= 1 and 0 <= meta_share <= 1
            and external_share + meta_share <= 1):
        raise ValueError("shares must be between zero and one; external and meta shares must sum to at most one")
    if estimate_per_project < 0 or reconciliation_per_project < 0 or (zero_spend_project and project_count < 2):
        raise ValueError("estimate must be nonnegative and a zero-spend project needs another project")
    home = Path(home).resolve()
    if Path(os.environ["SPENDGUARD_HOME"]).resolve() != home:
        raise ValueError("SPENDGUARD_HOME must equal the requested scratch home before Python starts")
    home.mkdir(parents=True, exist_ok=True)
    from spendguard import config, ledger
    from spendguard.store.call_corpus import calls, routing_audit
    from spendguard.store.money_ledger.ledger_writer import close_ledger_writers, ledger_writer_bulk_transaction

    path = Path(config.db_path())
    if path.exists():
        raise FileExistsError(f"refusing to populate an existing ledger: {path}")
    writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
    connection = writer._conn
    try:
        days = tuple((end_day - datetime.timedelta(days=offset)).isoformat()
                     for offset in range(day_count))
        projects = tuple(f"project-{index}" for index in range(project_count))
        estimate_sources = tuple(estimate_sources or (SYNTHETIC_SOURCE,))
        active_projects = projects[:-1] if zero_spend_project else projects
        intents = tuple(f"intent-{index}" for index in range(intent_count))
        rng = random.Random(seed)
        project_schedule = synthetic_project_schedule(rng, active_projects, skew=project_skew) if project_skew else None

        def synthetic_ledger_dimensions():
            return rng.choice(days), next(project_schedule) if project_schedule else rng.choice(active_projects), rng.choice(intents)

        def synthetic_ledger_events():
            for index in range(event_count):
                day, project, intent = synthetic_ledger_dimensions()
                nanos = rng.randrange(1, SYNTHETIC_AMOUNT_NANO_LIMIT + 1)
                timestamp = day + "T00:00:00+00:00"
                kind = rng.random()
                amount_field = "external_usd" if kind < external_share else "realtime_usd"
                is_meta = external_share <= kind < external_share + meta_share
                yield {"id": f"event-{index}", "source": SYNTHETIC_SOURCE,
                       "occurred_at": timestamp, "ts_utc": timestamp, "recorded_at": timestamp,
                       "tz": "UTC", "local_datetime": timestamp, "day": day, "period": day[:7],
                       "project_primary": project, "intent": intent,
                       "is_meta": int(is_meta),
                       amount_field: str(Decimal(nanos) / Decimal(SYNTHETIC_NANODOLLARS_PER_DOLLAR))}

        def synthetic_ledger_calls():
            for index in range(call_count):
                day, project, intent = synthetic_ledger_dimensions()
                nanos = rng.randrange(1, SYNTHETIC_AMOUNT_NANO_LIMIT + 1)
                yield (f"call-{index}", day, project, intent, nanos, rng.random() < incomplete_share)

        # The production audit writer reads the clock itself; freeze only that
        # source in this synthetic fixture so its hash chain is reproducible.
        audit_time = end_day.isoformat() + "T00:00:00+00:00"
        with patch.object(ledger, "_now_utc", return_value=audit_time), writer.bulk():
            for event in synthetic_ledger_events():
                writer.record_event(event)
            timestamp = end_day.isoformat() + "T00:00:00+00:00"
            for index, project in enumerate(projects):
                zero_project = zero_spend_project and project == projects[-1]
                if estimate_per_project or zero_project:
                    amount = ({"realtime_usd": str(Decimal(1) / SYNTHETIC_NANODOLLARS_PER_DOLLAR),
                               "is_meta": 1} if zero_project else
                              {"est_chat_usd": str(estimate_per_project), "billed": 0})
                    writer.record_event({"id": f"estimate-{project}", "source": estimate_sources[index % len(estimate_sources)],
                        "occurred_at": timestamp, "ts_utc": timestamp, "recorded_at": timestamp,
                        "tz": "UTC", "local_datetime": timestamp, "day": end_day.isoformat(),
                        "period": end_day.isoformat()[:7], "project_primary": project, **amount})
                if reconciliation_per_project and not zero_project:
                    writer.record_event({"id": f"reconciliation-{project}", "source": SYNTHETIC_SOURCE,
                        "occurred_at": timestamp, "ts_utc": timestamp, "recorded_at": timestamp,
                        "tz": "UTC", "local_datetime": timestamp, "day": end_day.isoformat(),
                        "period": end_day.isoformat()[:7], "project_primary": project,
                        "reconciled": 1, "recon_marker": SYNTHETIC_RECONCILIATION_MARKER,
                        "batch_usd": str(reconciliation_per_project)})
        class SyntheticProbeClock:
            current = None

            @classmethod
            def now(cls, tz=None):
                return cls.current

        clock = SimpleNamespace(datetime=SyntheticProbeClock, timezone=datetime.timezone)
        call_rows = iter(synthetic_ledger_calls())
        from itertools import islice
        with patch.object(calls, "datetime", clock), patch.object(routing_audit, "datetime", clock):
            while batch := tuple(islice(call_rows, SYNTHETIC_CALL_BATCH_SIZE)):
                with ledger_writer_bulk_transaction(path):
                    for call_id, day, project, intent, nanos, incomplete in batch:
                        SyntheticProbeClock.current = datetime.datetime.fromisoformat(day + "T00:00:00+00:00")
                        calls.record_call(SYNTHETIC_PROVIDER, SYNTHETIC_MODEL, "realtime",
                                          None if incomplete else nanos / SYNTHETIC_NANODOLLARS_PER_DOLLAR,
                                          input_cost_floor=nanos / SYNTHETIC_NANODOLLARS_PER_DOLLAR if incomplete else None,
                                          intent=intent, project=project, who=SYNTHETIC_SOURCE,
                                          call_id=call_id)
        return {"ledger": str(path), "events": event_count, "calls": call_count,
                "projects": project_count, "intents": intent_count, "days": day_count, "seed": seed,
                "project_skew": project_skew, "estimate_per_project": estimate_per_project,
                "zero_spend_project": zero_spend_project,
                "estimate_events": (project_count - int(zero_spend_project) if estimate_per_project else 0)
                + int(zero_spend_project)}
    finally:
        close_ledger_writers()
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
    parser.add_argument("--incomplete-share", type=float, default=0)
    parser.add_argument("--external-share", type=float, default=0)
    parser.add_argument("--meta-share", type=float, default=0)
    parser.add_argument("--project-skew", type=float, default=0)
    parser.add_argument("--estimate-per-project", type=float, default=0)
    parser.add_argument("--zero-spend-project", action="store_true")
    parser.add_argument("--estimate-sources", nargs="+")
    parser.add_argument("--reconciliation-per-project", type=float, default=0)
    return parser.parse_args()


if __name__ == "__main__":
    arguments = parse_synthetic_ledger_arguments()
    print(json.dumps(populate_synthetic_ledger(arguments.home, arguments.events, arguments.calls,
                                                arguments.projects, arguments.intents, arguments.days,
                                                arguments.seed, arguments.end_day, arguments.incomplete_share,
                                                arguments.external_share, arguments.meta_share,
                                                arguments.project_skew, arguments.estimate_per_project,
                                                arguments.zero_spend_project, arguments.estimate_sources,
                                                arguments.reconciliation_per_project)))
