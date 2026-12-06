import spendguard; spendguard.require()

"""Explicit live governed acceptance; real local and internet HTTP 200 are mandatory.

Run separately from the offline runner with the gated interpreter and this worktree's
PYTHONPATH. Fresh means a newly spawned broker app-server: uncounted exec is refused
by the current production admission contract. No classifier or executor is mocked.
"""
import argparse
import contextlib
import http.server
import json
import os
from pathlib import Path
import tempfile
import threading
from unittest.mock import patch

from spendguard import adapters, config, lane_balance

ACCEPTANCE_BIND_HOST = "127.0.0.1"
ACCEPTANCE_EPHEMERAL_PORT = 0
ACCEPTANCE_POOL_SIZE = "1"
ACCEPTANCE_PHASES = ("fresh-app-server", "warm-app-server")
ACCEPTANCE_FRESH_PHASE, ACCEPTANCE_WARM_PHASE = ACCEPTANCE_PHASES
ACCEPTANCE_SUCCESS = 200
ACCEPTANCE_PROCESS_SUCCESS = 0
ACCEPTANCE_EXPECTED_PAYLOADS = 1
ACCEPTANCE_RESULT_FIELDS = frozenset(("local_http_code", "local_exit_code",
                                      "internet_http_code", "internet_exit_code"))
ACCEPTANCE_SOCKET_NAME = "broker.sock"
ACCEPTANCE_LOCK_PREFIX = "codex-network-acceptance-"
ACCEPTANCE_INTENT = "spendguard:codex-sandbox-network-acceptance"
ACCEPTANCE_CLASSIFIER_LANES = ("gemini",)
ACCEPTANCE_EXECUTOR = "pool"


def parse_codex_network_measurement_payload(text):
    """Parse a fixed JSON result shape from complete app-server message output.

    App-server includes intermediate commentary agentMessages as well as the final
    answer. Inspect every possible object start; refuse missing/ambiguous payloads.
    No evidence is sliced, and every complete result remains in the report.
    """
    decoder = json.JSONDecoder()
    payloads = []
    for offset, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text, offset)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and set(value) == ACCEPTANCE_RESULT_FIELDS:
            if not all(type(code) is int for code in value.values()):
                raise ValueError("network measurement codes must be JSON integers")
            payloads.append(value)
    if len(payloads) != ACCEPTANCE_EXPECTED_PAYLOADS:
        raise ValueError(f"expected one network measurement payload; got {len(payloads)}")
    return next(iter(payloads))


def run_governed_codex_network_acceptance():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", type=Path, required=True)
    parser.add_argument("--external-url", required=True)
    parser.add_argument("--local-timeout", type=float, required=True)
    parser.add_argument("--internet-timeout", type=float, required=True)
    parser.add_argument("--run-timeout", type=float, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--classifier-lane", choices=ACCEPTANCE_CLASSIFIER_LANES, required=True)
    parser.add_argument("--mutation-read-only", action="store_true",
                        help="inject the original agentic policy defect; acceptance must fail")
    args = parser.parse_args()
    hits = []

    class AcceptanceNetworkListener(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(ACCEPTANCE_SUCCESS)
            self.end_headers()

        def log_message(self, format, *values):
            pass

    with tempfile.TemporaryDirectory() as temporary:
        socket_path = Path(temporary) / ACCEPTANCE_SOCKET_NAME
        original_cfg_get = config._cfg_get

        def acceptance_config_lookup(section, key, default=None):
            if (section, key) == ("advisor", "codex_daemon_socket_path"):
                return str(socket_path)
            return original_cfg_get(section, key, default)

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(config, "_cfg_get", acceptance_config_lookup))
            stack.enter_context(patch.dict(os.environ, {
                "SPENDGUARD_CODEX_DAEMON_POOL_SIZE": ACCEPTANCE_POOL_SIZE,
                "SPENDGUARD_CODEX_DAEMON_POOL_ISOLATE_HOMES": "false",
                "SPENDGUARD_ADVISOR_EXECUTOR": ACCEPTANCE_EXECUTOR,
            }))
            from spendguard import codex_daemon, codex_daemon_broker, delegate_router
            stack.enter_context(patch.object(codex_daemon_broker, "_LOCK_NAME",
                                             ACCEPTANCE_LOCK_PREFIX + Path(temporary).name))
            original_lane_delegate = lane_balance.delegate

            def acceptance_subscription_only_delegate(*values, **kwargs):
                kwargs["refuse_billed"] = True
                kwargs["lanes"] = [args.classifier_lane]
                return original_lane_delegate(*values, **kwargs)

            stack.enter_context(patch.object(lane_balance, "delegate", acceptance_subscription_only_delegate))
            original_adapter_call = adapters.call

            def acceptance_pin_subscription_provider(*values, **kwargs):
                kwargs["no_substitution"] = True
                kwargs["no_metered_fallback"] = True
                return original_adapter_call(*values, **kwargs)

            stack.enter_context(patch.object(adapters, "call", acceptance_pin_subscription_provider))
            def acceptance_refuse_metered_client(*values, **kwargs):
                raise RuntimeError("live sandbox acceptance forbids every metered API client")

            import openai
            import anthropic
            stack.enter_context(patch.object(openai, "OpenAI", acceptance_refuse_metered_client))
            stack.enter_context(patch.object(anthropic, "Anthropic", acceptance_refuse_metered_client))
            stack.enter_context(patch.object(adapters, "_oai_compat_client", acceptance_refuse_metered_client))
            listener = http.server.ThreadingHTTPServer(
                (ACCEPTANCE_BIND_HOST, ACCEPTANCE_EPHEMERAL_PORT), AcceptanceNetworkListener)
            serving = threading.Thread(target=listener.serve_forever, daemon=True)
            serving.start()
            local_url = f"http://{ACCEPTANCE_BIND_HOST}:{listener.server_port}/"
            argv_trace = []
            original_spawn = codex_daemon._CodexDaemon._spawn_cmd

            def acceptance_observe_spawn(worker):
                argv = original_spawn(worker)
                argv_trace.append(argv)
                return argv

            stack.enter_context(patch.object(codex_daemon._CodexDaemon, "_spawn_cmd", acceptance_observe_spawn))
            from spendguard.generate.execution import codex_exec
            original_prompt = codex_exec.run_prompt

            def acceptance_inject_read_only(*values, **kwargs):
                kwargs["sandbox"] = config.CODEX_READ_ONLY_SANDBOX_MODE
                return original_prompt(*values, **kwargs)

            if args.mutation_read_only:
                stack.enter_context(patch.object(codex_exec, "run_prompt", acceptance_inject_read_only))
            original_route = delegate_router._route_agentic
            fresh = True

            def acceptance_observe_route(*values, **kwargs):
                nonlocal fresh
                if fresh:
                    codex_daemon.shutdown()
                    fresh = False
                return original_route(*values, **kwargs)

            stack.enter_context(patch.object(delegate_router, "_route_agentic", acceptance_observe_route))
            original_task = delegate_router.delegate_task
            results = []

            def acceptance_capture_result(*values, **kwargs):
                result = original_task(*values, **kwargs)
                results.append(result)
                return result

            stack.enter_context(patch.object(delegate_router, "delegate_task", acceptance_capture_result))
            report = {"local_url": local_url, "external_url": args.external_url, "phases": [],
                      "mutation_read_only": args.mutation_read_only,
                      "scope": "real spendguard delegate CLI; isolated broker namespace; real admission and ledger"}
            try:
                for phase in ACCEPTANCE_PHASES:
                    before_hits = len(hits)
                    before_spawns = len(argv_trace)
                    task = (
                        "Perform this self-contained agentic network verification by running shell commands. "
                        "Do not edit files. Execute both commands and return ONLY one JSON object with keys "
                        "local_http_code, local_exit_code, internet_http_code, internet_exit_code. Codes are integers. "
                        "Use actual stdout and exit status; do not infer success. Commands:\n"
                        f"curl -s -o /dev/null -w '%{{http_code}}' --max-time {args.local_timeout} {local_url}\n"
                        f"curl -s -o /dev/null -w '%{{http_code}}' --max-time {args.internet_timeout} {args.external_url}\n"
                    )
                    exit_code = delegate_router.delegate_cli([
                        task, "--provider", "codex", "--yes", "--intent", ACCEPTANCE_INTENT,
                        "--cwd", str(args.cwd.resolve()), "--timeout", str(args.run_timeout), "--warm",
                    ])
                    result = results[-1]
                    phase_report = {"phase": phase, "cli_exit_code": exit_code, "result": result,
                                    "local_listener_hits": len(hits) - before_hits,
                                    "spawn_argv": argv_trace[before_spawns:]}
                    report["phases"].append(phase_report)
                    args.output.write_text(json.dumps(report, indent=2))
                    if result.get("status") != "executed":
                        raise RuntimeError(f"{phase}: governed delegation did not execute")
                    measured = parse_codex_network_measurement_payload(result["execution"]["text"])
                    phase_report["measured"] = measured
                    args.output.write_text(json.dumps(report, indent=2))
                    if measured["local_http_code"] != ACCEPTANCE_SUCCESS or measured["internet_http_code"] != ACCEPTANCE_SUCCESS:
                        raise RuntimeError(f"{phase}: expected HTTP 200 for both endpoints: {measured}")
                    if measured["local_exit_code"] != ACCEPTANCE_PROCESS_SUCCESS or measured["internet_exit_code"] != ACCEPTANCE_PROCESS_SUCCESS:
                        raise RuntimeError(f"{phase}: curl process failed: {measured}")
                    if not phase_report["local_listener_hits"]:
                        raise RuntimeError(f"{phase}: controlled listener saw no request")
                    if phase == ACCEPTANCE_FRESH_PHASE and not phase_report["spawn_argv"]:
                        raise RuntimeError("fresh acceptance did not spawn an app-server")
                    if phase == ACCEPTANCE_WARM_PHASE and phase_report["spawn_argv"]:
                        raise RuntimeError("warm acceptance unexpectedly spawned a replacement app-server")
            finally:
                codex_daemon.shutdown()
                listener.shutdown()
                listener.server_close()
            print(json.dumps(report, indent=2))


if __name__ == "__main__":
    run_governed_codex_network_acceptance()
