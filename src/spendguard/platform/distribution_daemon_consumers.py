"""Consumer-specific restart requests and stdio attestation evidence."""

from .. import fleet


def describe_distribution_stdio_consumer(consumer, target):
    served_sha = consumer.get("served_sha")
    stale = consumer.get("stale")
    if served_sha and target.get("sha"):
        stale = served_sha != target["sha"] or bool(consumer.get("dirty"))
    reason = ("stdio consumer serves stale code" if stale is True else
              "stdio consumer staleness is unknown" if stale is None else None)
    return {"surface": consumer.get("surface", f"mcp-process:{consumer.get('pid')}"),
                 "kind": "attestation" if stale is None else "declared-non-probeable",
                 "on_version": None, "healthy": None,
                 "fd_ok": None, "action_taken": "none", "straggler_reason": reason,
                 "evidence": {"transport": "stdio", "served_sha": served_sha, "stale": stale,
                              "reason": "client-owned transport has no independent endpoint"}}


def request_distribution_consumer_restart(consumer, verification, check, dry_run):
    action = "none"
    restart_evidence = None
    restart_ok = True
    if consumer.get("endpoint") and verification is not None:
        restart_evidence = verification
        restart_ok = verification["verified"]
        action = "restart-verified" if restart_ok else "restart-verification-failed"
    elif not check:
        if dry_run:
            action = "would-restart"
        elif consumer.get("pid"):
            result = fleet.restart_stale(apply=True, consumer_id=consumer["pid"], all_supervised=True)
            restart_evidence = result
            restart_ok = bool(result.get(fleet.FLEET_RESTART_REQUESTED_KEY))
            action = "restart-requested" if restart_ok else "restart-request-failed"
        else:
            restart_ok = False
            action = "restart-request-failed"
    return action, restart_evidence, restart_ok


