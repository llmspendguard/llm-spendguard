"""Coordinate deadline checks for a paced realtime attempt."""
import time
from concurrent.futures import TimeoutError as FutureTimeoutError


def await_realtime_attempt(future, lock, attempt_deadlines, queue_deadline, sequence, timed_out_sequences):
    """Claim an expired attempt under the worker lock; return whether it needs rerouting."""
    with lock:
        deadline = attempt_deadlines.get(sequence, queue_deadline)
    while True:
        try:
            future.result(timeout=max(0.0, deadline - time.monotonic()))
            return False
        except FutureTimeoutError:
            with lock:
                # The attempt can begin between the event wait and lock acquisition.
                deadline = attempt_deadlines.get(sequence, queue_deadline)
                if future.done():
                    return False
                if time.monotonic() >= deadline:
                    timed_out_sequences.add(sequence)
                    return True
        except BaseException:
            return False  # The worker owns its outcome.
