"""Recheck execution ownership after its directory has been detached."""
import json


def verify_detached_execution_ownership(home, original, pending, owner_locations):
    """Check the original database key and the detached execution state."""
    from spendguard.manage.token_operations import (
        DELEGATE_JOB_LOST_STATE, DELEGATE_JOB_TERMINAL_STATES,
        EXECUTION_STATE_FILENAME, EXECUTION_TERMINAL_STATES,
    )
    from spendguard.platform.home_reclaim_references import (
        ReclaimReferenceRefusal, ReclaimReferenceUnknown, _reclaim_job_states,
    )
    database, _ = owner_locations(home)
    for state in _reclaim_job_states(database, original.name):
        if state == DELEGATE_JOB_LOST_STATE:
            raise ReclaimReferenceUnknown('delegate job owner was lost')
        if state not in DELEGATE_JOB_TERMINAL_STATES:
            raise ReclaimReferenceRefusal(f'unsettled delegate job: {state}')
    state = json.loads((pending / EXECUTION_STATE_FILENAME).read_text(encoding='utf-8'))['state']
    if state == DELEGATE_JOB_LOST_STATE:
        raise ReclaimReferenceUnknown('execution owner was lost')
    if state not in EXECUTION_TERMINAL_STATES:
        raise ReclaimReferenceRefusal(f'unsettled execution: {state}')
