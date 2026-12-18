"""Offline intent cap opt-out proof partition."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-intent-cap-partition-')
from _intent_cap_recording_off_proof_harness import proof_run_group

if __name__ == '__main__':
    proof_run_group('G', 'default', 'anthropic_batch_default_caller')
