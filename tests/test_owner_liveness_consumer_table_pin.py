"""Pin real owner consumers with an injected process table and clock.

The fixture is a frozen observation of main commit 4219f228, never regenerated to
make this test pass. A product change that alters a cell edits that row in the
same pull request and explains why.
The no-owner/no-child cells still have execution IDs. Without recorded owner or
child death, maintenance skips them; the ID-less orphan path is separate.
"""
import builtins
import contextlib
import importlib
import datetime
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from _pytest_fixture_bridge import align_test_startup_home

OWNER_TABLE_HOME = align_test_startup_home(prefix="spendguard-agent-owner-home-")

import psutil

OWNER_PID = 101
SERVER_PID = 202
CLAIMANT_PID = 303
BASE_BIRTH = 1000.0
CLOCK_STEP = 100.0
OTHER_BIRTH_OFFSET = 50.0
FIXTURE = Path(__file__).parent / "fixtures" / "owner_liveness_consumers_main_4219f228.json"
VERSION = psutil.__version__
JOB = "job"
EXECUTION = "execution"
LANE = "fixture"
NOW = datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
OLD = NOW - datetime.timedelta(days=365)


class OwnerTableClock(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz else NOW.replace(tzinfo=None)


class OwnerTableStopPolling(Exception):
    pass


class OwnerTableProcess:
    def __init__(self, pid, observed):
        self.pid = pid
        self.observed = observed

    def create_time(self):
        return self.observed

    def environ(self):
        from spendguard.manage.token_operations import warm_stdio_daemon as warm
        if not self.has_owner:
            return {}
        return {warm.WARM_OWNER_PID_ENV: str(OWNER_PID), warm.WARM_OWNER_BOOT_ENV: self.birth,
                warm.WARM_OWNER_PSUTIL_VERSION_ENV: VERSION, warm.WARM_OWNER_LANE_ENV: LANE}


def run_owner_table_cell(case, root):
    from spendguard.manage.token_operations import delegate_jobs as jobs, execution_journal as journal
    from spendguard.manage.token_operations import warm_stdio_daemon as warm
    from spendguard.manage.token_operations import token_operations_accessors as accessors
    scenario = case.get("scenario", "ordinary")
    birth = {"present": BASE_BIRTH, "absent": None, "malformed": "invalid"}[case["birth"]]
    observed = BASE_BIRTH + (CLOCK_STEP if case["clock_step"] else 0)
    if case["observed"] == "different":
        observed += OTHER_BIRTH_OFFSET
    server = OwnerTableProcess(SERVER_PID, observed)
    server.birth = None if birth is None else str(birth)
    server.has_owner = case["owner"]
    record = {"execution_id": EXECUTION, "state": "running", "owner_pid": OWNER_PID if case["owner"] else None,
              "owner_birth": birth, "owner_psutil_version": VERSION, "metadata": {}, "exit_code": None}

    if scenario == "no_owner_child":
        record.update(child_pid=OWNER_PID, child_birth=birth, child_psutil_version=VERSION)
    if scenario == "cancelling_observer":
        record.update(state="cancelling", metadata={"job_id": JOB}, claimant_pid=CLAIMANT_PID,
                      claimant_birth=BASE_BIRTH, claimant_psutil_version=VERSION)
    if scenario == "terminal_execution":
        record["state"] = "success"

    def table_process(pid=None):
        if pid == CLAIMANT_PID:
            return OwnerTableProcess(pid, BASE_BIRTH)
        if pid is not None and not case["lookup_available"]:
            raise RuntimeError("process library unavailable")
        if pid is not None and case["observed"] == "absent":
            raise psutil.NoSuchProcess(pid)
        return OwnerTableProcess(pid or OWNER_PID, observed)

    def create_execution(state):
        directory = root / EXECUTION
        directory.mkdir(exist_ok=True)
        (directory / journal.EXECUTION_LOCK_FILENAME).touch()
        for filename in journal.EXECUTION_PAYLOAD_FILENAMES.values():
            (directory / filename).write_text("")
        (directory / journal.EXECUTION_STATE_FILENAME).write_text(json.dumps(state))
        (directory / journal.EXECUTION_EVENTS_FILENAME).write_text("")

    @contextlib.contextmanager
    def table_connection(**_kwargs):
        connection = sqlite3.connect(root / "jobs.sqlite")
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    with patch.object(psutil, "Process", side_effect=table_process), \
         patch.object(psutil, "process_iter", return_value=[server]), \
         patch.object(journal, "durable_execution_store_root", return_value=root), \
         patch.object(journal, "owned_process_group_alive", return_value=False), \
         patch.object(journal.os, "fsync"), patch.object(journal, "time", private_module_time(
                 journal, sleep=Mock(side_effect=OwnerTableStopPolling))), \
         patch.object(jobs, "_open_delegate_jobs_connection", side_effect=table_connection), \
         patch.object(jobs, "_open_delegate_jobs_readonly_connection", side_effect=table_connection), \
         patch.object(jobs.datetime, "datetime", OwnerTableClock), \
         patch.object(jobs, "prune_delegate_jobs"), \
         patch.object(accessors, "resolve__delegate_job_row", return_value={"state": "running"}), \
         patch.object(accessors, "resolve_recover_delegate_job_execution") as observer_recovery:
        warm_report = warm.reap_orphaned_warm_servers(lane=LANE, execute=False)
        create_execution({**record, "state": "cancelling", "claimant_pid": OWNER_PID if case["owner"] else None,
                          "claimant_birth": birth, "claimant_psutil_version": VERSION})
        claimant = journal.recover_durable_execution(EXECUTION)["state"]
        create_execution(record)
        try:
            journal._observe_durable_execution(EXECUTION, root, 0)
        except OwnerTableStopPolling:
            pass
        member = json.loads((root / EXECUTION / journal.EXECUTION_STATE_FILENAME).read_text())["state"]
        create_execution(record)
        with table_connection() as connection:
            connection.execute("DROP TABLE IF EXISTS delegate_jobs")
            connection.execute("CREATE TABLE delegate_jobs (job_id TEXT, state TEXT, updated_ts TEXT, "
                               "owning_host TEXT, execution_id TEXT, dirty_before TEXT, codex_thread_id TEXT, "
                               "result_payload TEXT, terminal_reason TEXT, error TEXT, provider TEXT, payload_archive_path TEXT)")
            connection.execute("INSERT INTO delegate_jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (JOB, "running", OLD.isoformat(), jobs.socket.gethostname(), EXECUTION,
                                "[]", None, None, None, None, None, None))
        with patch.object(jobs, "_delegate_jobs_maintenance_settings", return_value={
                "stale_running_grace_s": 1, "orphan_running_grace_s": 1, "batch_size": 10}):
            maintenance = jobs.maintain_delegate_job_lifecycle(now=NOW, retain_payloads=False)
        status = jobs.read_delegate_job(JOB)
        return {"warm_action": "orphan" if warm_report["orphans"] else "preserved",
                "observer_recovery": observer_recovery.called,
                "status": status["state"], "status_owner_liveness": status.get("owner_liveness"),
                "warm": warm_report["marked"][0]["owner_state"] if warm_report["marked"] else "unmarked", "claimant": claimant,
                "member": member, "maintenance": "reclaimed" if maintenance["reclaimed"] else "skipped"}


def observe_owner_consumers_without_psutil():
    prefix = "spendguard.manage.token_operations."
    targets = {"warm": "warm_stdio_daemon", "claimant": "execution_journal",
               "member": "execution_journal", "maintenance": "delegate_jobs", "status": "delegate_jobs"}
    original_import = builtins.__import__

    def blocked_psutil_import(name, *args, **kwargs):
        if name == "psutil":
            raise ModuleNotFoundError("injected missing psutil", name=name)
        return original_import(name, *args, **kwargs)

    result = {}
    for consumer, module in targets.items():
        with patch.dict(sys.modules), patch.object(builtins, "__import__", blocked_psutil_import):
            for dependency in (module, "process_group_reaper", "owner_liveness"):
                sys.modules.pop(prefix + dependency, None)
            try:
                importlib.import_module(prefix + module)
            except ModuleNotFoundError as error:
                if error.name != "psutil":
                    raise
                result[consumer] = "ModuleNotFoundError: psutil"
            else:
                result[consumer] = "imported"
    return result


def pin_owner_liveness_consumer_table():
    from spendguard.store.configuration import config_store

    assert Path(OWNER_TABLE_HOME).resolve() != config_store.DEFAULT_SPENDGUARD_HOME.resolve()
    assert config_store.CONFIG_JSON.parent.resolve() == Path(OWNER_TABLE_HOME).resolve(), config_store.CONFIG_JSON
    rows = json.loads(FIXTURE.read_text())
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-owner-table-") as directory:
        root = Path(directory)
        for row in rows:
            observed = (observe_owner_consumers_without_psutil() if row["input"].get("scenario") == "missing_psutil_import"
                        else run_owner_table_cell(row["input"], root))
            assert observed == row["observed"], (row["input"], observed, row["observed"])
    print(f"owner liveness consumer pin: {len(rows)} rows passed")


if __name__ == "__main__":
    pin_owner_liveness_consumer_table()
