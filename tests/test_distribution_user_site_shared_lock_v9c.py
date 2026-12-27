"""All processes targeting one user site share its transaction lock."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-user-site-shared-lock-v9c-")
import multiprocessing
from pathlib import Path
import tempfile
from unittest.mock import patch

from _runner_budget_calibration import effective_runner_budget_scale
from spendguard.platform.distribution_user_site import lock_distribution_user_site_processes

PROCESS_HANG_GUARD_SECONDS = 30
LOCK_CONTENDED_SIGNAL = 'contended'
LOCK_ENTERED_SIGNAL = 'entered'


def _exercise_shared_user_site_lock(site, home, entered, release, order_events, guard):
    from spendguard.platform import setup

    original_flock = setup.fcntl.flock

    def observe_lock_contention(*args, **kwargs):
        try:
            return original_flock(*args, **kwargs)
        except BlockingIOError:
            if order_events is not None:
                order_events.put(LOCK_CONTENDED_SIGNAL)
            raise

    with patch.object(setup.fcntl, 'flock', side_effect=observe_lock_contention):
        with lock_distribution_user_site_processes(site, home):
            hook = Path(site) / 'usercustomize.py'
            previous = hook.read_text() if hook.exists() else ''
            hook.write_text(previous + Path(home).name + '\n')
            if order_events is not None:
                order_events.put(LOCK_ENTERED_SIGNAL)
            entered.set()
            if release is not None:
                assert release.wait(guard), 'first lock holder was never released'


def test_user_site_lock_is_shared_across_homes():
    """The second process observes contention before the first releases the site lock."""
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / 'site').mkdir()
        context = multiprocessing.get_context('spawn')
        entered_first, entered_second, release = (context.Event() for _ in range(3))
        order_events = context.Queue()
        guard = PROCESS_HANG_GUARD_SECONDS * effective_runner_budget_scale()
        first = context.Process(target=_exercise_shared_user_site_lock,
                                args=(root / 'site', root / 'home-a', entered_first, release, None, guard))
        second = context.Process(target=_exercise_shared_user_site_lock,
                                 args=(root / 'site', root / 'home-b', entered_second, None, order_events, guard))
        first.start()
        try:
            assert entered_first.wait(guard), 'first process never acquired the site lock'
            second.start()
            assert order_events.get(timeout=guard) == LOCK_CONTENDED_SIGNAL, \
                'second process entered without observing site lock contention'
            assert not entered_second.is_set(), 'different homes bypassed the site lock'
            release.set()
            assert order_events.get(timeout=guard) == LOCK_ENTERED_SIGNAL, \
                'second process did not acquire the site lock after release'
            assert entered_second.wait(guard), 'second process did not enter after release'
        finally:
            release.set()
            first.join(guard)
            if second.pid is not None:
                second.join(guard)
            order_events.close()
        assert first.exitcode == 0 and second.exitcode == 0
        assert (root / 'site' / 'usercustomize.py').read_text().splitlines() == ['home-a', 'home-b']


if __name__ == '__main__':
    failures = []
    for guard in (test_user_site_lock_is_shared_across_homes,):
        try:
            guard()
        except Exception as error:
            failures.append(guard.__name__)
            print(f'[FAIL] {guard.__name__}: {type(error).__name__}: {error}')
        else:
            print(f'[OK] {guard.__name__}')
    raise SystemExit(bool(failures))
