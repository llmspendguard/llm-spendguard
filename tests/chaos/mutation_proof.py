"""Runnable mutation contract: each removed production rung must make the same chaos contract red."""
import os
import pathlib
import subprocess
import sys
import tempfile

RETENTION_MUTATION_TIMEOUT_S = 60
RETENTION_DURABILITY_MUTATIONS = ("intact", "skip_archive_fsync", "delete_before_archive_durable")
CHAOS_TYPED_REFUSALS = frozenset(("disable_queue", "allow_ungated_metered"))


def assert_chaos_mutation_proved(proc, mutation, contract):
    if mutation == "intact":
        if proc.returncode == 0:
            return
    elif proc.returncode == 1:
        final_line = proc.stderr.strip().splitlines()[-1:]
        refusal = "spendguard.manage.token_operations.lane_recovery.LaneRecoveryViolation"
        expected = (("AssertionError", refusal) if contract == "lane" and mutation == "disable_retry"
                    else (refusal,) if mutation in CHAOS_TYPED_REFUSALS else ("AssertionError",))
        if final_line and any(final_line[0] == name or final_line[0].startswith(name + ":")
                              for name in expected):
            return
    raise AssertionError(f"mutation not proved: {contract}/{mutation}\n{proc.stdout}\n{proc.stderr}")


def retention_durability_mutation_matrix():
    script = pathlib.Path(__file__).with_name("retention_durability_faults.py")
    matrix = []
    for mutation in RETENTION_DURABILITY_MUTATIONS:
        with tempfile.TemporaryDirectory() as scenario_home:
            env = dict(os.environ, SPENDGUARD_CHAOS_MUTATION=mutation,
                       SPENDGUARD_HOME=scenario_home, SPENDGUARD_TEST_ISOLATED="1")
            proc = subprocess.run([sys.executable, str(script)], env=env, text=True,
                                  capture_output=True, timeout=RETENTION_MUTATION_TIMEOUT_S)
        state = "GREEN" if proc.returncode == 0 else "RED"
        print(f"retention_durability {mutation:32} {state}", flush=True)
        matrix.append((mutation, state))
        assert_chaos_mutation_proved(proc, mutation, "retention")
    return matrix


def lane_mutation_matrix():
    script = pathlib.Path(__file__).with_name("lane_faults.py")
    matrix = []
    for mutation in ("intact", "disable_retry", "disable_shed", "disable_queue", "allow_ungated_metered"):
        # config.HOME is frozen by the gate at interpreter startup.
        with tempfile.TemporaryDirectory() as scenario_home:
            env = dict(os.environ, SPENDGUARD_CHAOS_MUTATION=mutation,
                       SPENDGUARD_HOME=scenario_home, SPENDGUARD_TEST_ISOLATED="1")
            proc = subprocess.run([sys.executable, str(script)], env=env, text=True, capture_output=True, timeout=60)
        state = "GREEN" if proc.returncode == 0 else "RED"
        print(f"{mutation:26} {state}", flush=True)
        matrix.append((mutation, state))
        assert_chaos_mutation_proved(proc, mutation, "lane")
    return matrix


def work_mutation_matrix():
    matrix = []
    for contract, mutations in (
        ("exactly_once_faults", ("intact", "disable_idempotency", "drop_persisted_handle",
                                 "disable_message_idempotency", "drop_message_pending_record",
                                 "disable_terminal_manifest_assertion", "disable_global_ordinals")),
        ("never_lose_work_faults", ("intact", "swallow_persist_failure", "rebuy_expired_hold",
                                    "disable_disposition_assertion")),
    ):
        for mutation in mutations:
            script = pathlib.Path(__file__).with_name(contract + ".py")
            with tempfile.TemporaryDirectory() as scenario_home:
                env = dict(os.environ, SPENDGUARD_CHAOS_MUTATION=mutation,
                           SPENDGUARD_HOME=scenario_home, SPENDGUARD_TEST_ISOLATED="1")
                proc = subprocess.run([sys.executable, str(script)], env=env, text=True, capture_output=True, timeout=60)
            state = "GREEN" if proc.returncode == 0 else "RED"
            print(f"{contract:26} {mutation:26} {state}", flush=True)
            matrix.append((contract, mutation, state))
            assert_chaos_mutation_proved(proc, mutation, contract)
    return matrix


if __name__ == "__main__":
    lane_mutation_matrix()
    work_mutation_matrix()
    retention_durability_mutation_matrix()
