"""Offline intent cap proof partition."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='test-intent-cap-recording-off-a-anthropic-batch-and-adapters-call-default-')
from _intent_cap_recording_off_proof_harness import proof_run_group

if __name__ == '__main__':
    proof_run_group('A', 'default', 1)
