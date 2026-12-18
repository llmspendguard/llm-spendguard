"""Project recorded Codex transport events into attributable timing evidence."""
import io
import json

DELEGATE_PHASE_SIDECAR_SUFFIX = ".phases.json"


def read_delegate_process_phase_sidecar(sidecar):
    """Keep a malformed sidecar visible without hiding the remaining transport evidence."""
    from .delegate_execution_record_store import read_delegate_record_text
    # The sidecar is optional; preserve its failure separately from stdout timings.
    try:
        phases = json.loads(read_delegate_record_text(sidecar.parent, sidecar.name))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        return {"phase_sidecar_error": {"path": str(sidecar), "exception": type(error).__name__}}
    return phases if isinstance(phases, dict) else {
        "phase_sidecar_error": {"path": str(sidecar), "exception": "TypeError"}}


def write_delegate_process_phase_evidence(stdout_path, evidence):
    """Persist process-level timings beside this execution’s transport evidence."""
    from .warm_stdio_daemon import config
    path = stdout_path.with_name(stdout_path.name + DELEGATE_PHASE_SIDECAR_SUFFIX)
    config.update_json(path, lambda _previous: evidence,
                       reason="delegate process phase evidence", replace_existing=True)



def summarize_delegate_phase_evidence(stdout_path, thread_id):
    """Return observed timings for one thread; missing evidence remains unknown."""
    from .delegate_execution_record_store import delegate_record_member_exists, read_delegate_record_text
    directory = stdout_path.parent
    if not delegate_record_member_exists(directory, stdout_path.name):
        return None
    sidecar = stdout_path.with_name(stdout_path.name + DELEGATE_PHASE_SIDECAR_SUFFIX)
    # Transport events remain readable even when the sidecar was torn during a write.
    process_phases = (read_delegate_process_phase_sidecar(sidecar)
                      if delegate_record_member_exists(directory, sidecar.name) else {})
    hooks = []
    starts = {}
    command_ms = 0
    command_count = 0
    thread_start = turn_start = turn_end = first_token = None
    mcp_times = []
    malformed = 0
    with io.StringIO(read_delegate_record_text(directory, stdout_path.name, errors="surrogateescape")) as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                malformed += 1
                continue
            if not isinstance(event, dict):
                continue
            params = event.get("params") or {}
            thread = params.get("thread") or {}
            if (params.get("threadId") or thread.get("id")) != thread_id:
                continue
            method = event.get("method")
            at = event.get("emittedAtMs")
            if method == "thread/started":
                thread_start = at
            elif method == "turn/started":
                turn_start = at
            elif method == "turn/completed":
                turn_end = at
            elif method == "mcpServer/startupStatus/updated" and isinstance(at, (int, float)):
                mcp_times.append(at)
            elif method == "item/agentMessage/delta" and first_token is None:
                first_token = at
            elif method == "hook/completed":
                run = params.get("run") or {}
                duration = run.get("durationMs")
                if isinstance(duration, (int, float)):
                    hooks.append({"id": run.get("id"), "event": run.get("eventName"),
                                  "duration_ms": duration})
            elif method in ("item/started", "item/completed"):
                item = params.get("item") or {}
                if item.get("type") == "commandExecution" and isinstance(at, (int, float)):
                    key = item.get("id")
                    if method == "item/started":
                        starts[key] = at
                    elif key in starts:
                        command_ms += at - starts.pop(key)
                        command_count += 1
    def elapsed(start, end):
        return end - start if isinstance(start, (int, float)) and isinstance(end, (int, float)) else None
    return {**process_phases, "thread_start_ms": elapsed(thread_start, turn_start),
            "turn_ms": elapsed(turn_start, turn_end),
            "mcp_startup_observed_ms": elapsed(min(mcp_times), max(mcp_times)) if mcp_times else None,
            "hooks": hooks, "hook_duration_sum_ms": sum(hook["duration_ms"] for hook in hooks) if hooks else None,
            "command_duration_sum_ms": command_ms if command_count else None,
            "first_token_ms": elapsed(turn_start, first_token),
            "model_ms": None,
            "unobservable_reasons": {
                "setup_ms": "process startup timings were not recorded for this job",
                "spawn_ms": "process spawn timing was not recorded for this job",
                "handshake_ms": "the cold CLI does not expose a separate handshake",
                "completion_ms": "process completion timing was not recorded for this job",
                "mcp_startup_observed_ms": "MCP startup events were not recorded for this thread",
                "hook_duration_sum_ms": "hook completion durations were not recorded",
                "command_duration_sum_ms": "paired command events were not recorded",
                "first_token_ms": "timestamped agent message delta was not recorded",
                "model_ms": "model computation is not independently recorded",
                "thread_start_ms": "timestamped thread and turn start events are required",
                "turn_ms": "timestamped turn start and completion events are required",
            },
            "timing_note": "Hook and command durations may overlap; model time is not independently recorded.",
            "malformed_event_lines": malformed}
