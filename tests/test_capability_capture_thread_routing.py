"""Capability captures isolate concurrent handlers without replacing host streams permanently."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-capture-thread-routing-")
import concurrent.futures
import contextlib
import io
import sys
import threading
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.interface import capability_surface_generation as surface

CAPTURE_WAIT_SECONDS = 20
CAPTURE_WORKERS = 2
CAPTURE_VARIANT = SimpleNamespace(result_serializer=None)
CAPTURE_FIRST = "first capture"
CAPTURE_SECOND = "second capture"
CAPTURE_HOST = "host output"


def capture_thread_crossing_case(raise_first=False):
    original_out, original_err = sys.stdout, sys.stderr
    host_out, host_err = io.StringIO(), io.StringIO()
    first_entered, second_entered = threading.Event(), threading.Event()
    release_first, release_second = threading.Event(), threading.Event()

    def crossing_handler(variant, arguments):
        first = arguments["first"]
        (first_entered if first else second_entered).set()
        assert (release_first if first else release_second).wait(CAPTURE_WAIT_SECONDS)
        text = CAPTURE_FIRST if first else CAPTURE_SECOND
        print(text)
        print(text, file=sys.stderr)
        if first and raise_first:
            raise ValueError(text)
        return text

    sys.stdout, sys.stderr = host_out, host_err
    try:
        with patch.object(surface, "invoke_capability_tool_variant", crossing_handler):
            with concurrent.futures.ThreadPoolExecutor(max_workers=CAPTURE_WORKERS) as executor:
                first = executor.submit(surface.capture_capability_tool_call, CAPTURE_VARIANT, {"first": True})
                try:
                    assert first_entered.wait(CAPTURE_WAIT_SECONDS)
                    second = executor.submit(surface.capture_capability_tool_call, CAPTURE_VARIANT, {"first": False})
                    assert second_entered.wait(CAPTURE_WAIT_SECONDS)
                    release_first.set()
                    if raise_first:
                        try:
                            first.result(timeout=CAPTURE_WAIT_SECONDS)
                        except ValueError as error:
                            assert str(error) == CAPTURE_FIRST
                        else:
                            raise AssertionError("handler exception was lost")
                    else:
                        first_result = first.result(timeout=CAPTURE_WAIT_SECONDS)
                    release_second.set()
                    second_result = second.result(timeout=CAPTURE_WAIT_SECONDS)
                finally:
                    release_first.set()
                    release_second.set()
        assert sys.stdout is host_out and sys.stderr is host_err
        print(CAPTURE_HOST)
        print(CAPTURE_HOST, file=sys.stderr)
        assert host_out.getvalue() == CAPTURE_HOST + "\n"
        assert host_err.getvalue() == CAPTURE_HOST + "\n"
        if not raise_first:
            assert first_result == {"result": CAPTURE_FIRST, "stdout": CAPTURE_FIRST + "\n", "stderr": CAPTURE_FIRST + "\n"}
        assert second_result == {"result": CAPTURE_SECOND, "stdout": CAPTURE_SECOND + "\n", "stderr": CAPTURE_SECOND + "\n"}
    finally:
        sys.stdout, sys.stderr = original_out, original_err


def capture_unowned_thread_routing_case(capture_count):
    original_out, original_err = sys.stdout, sys.stderr
    host_out, host_err = io.StringIO(), io.StringIO()
    entered = [threading.Event() for _ in range(capture_count)]
    release = threading.Event()

    def held_capture_handler(variant, arguments):
        entered[arguments["index"]].set()
        assert release.wait(CAPTURE_WAIT_SECONDS)
        print(CAPTURE_FIRST)
        print(CAPTURE_FIRST, file=sys.stderr)
        return CAPTURE_FIRST

    def host_thread_writer():
        print(CAPTURE_HOST)
        print(CAPTURE_HOST, file=sys.stderr)

    sys.stdout, sys.stderr = host_out, host_err
    try:
        with patch.object(surface, "invoke_capability_tool_variant", held_capture_handler):
            with concurrent.futures.ThreadPoolExecutor(max_workers=capture_count + 1) as executor:
                captured = [executor.submit(surface.capture_capability_tool_call, CAPTURE_VARIANT, {"index": index})
                            for index in range(capture_count)]
                try:
                    assert all(event.wait(CAPTURE_WAIT_SECONDS) for event in entered)
                    executor.submit(host_thread_writer).result(timeout=CAPTURE_WAIT_SECONDS)
                finally:
                    release.set()
                results = [future.result(timeout=CAPTURE_WAIT_SECONDS) for future in captured]
        assert sys.stdout is host_out and sys.stderr is host_err
        host_text = CAPTURE_HOST + "\n" if capture_count > 1 else ""
        captured_text = (CAPTURE_HOST + "\n" if capture_count == 1 else "") + CAPTURE_FIRST + "\n"
        assert host_out.getvalue() == ""
        assert host_err.getvalue() == host_text * 2
        assert all(result == {"result": CAPTURE_FIRST, "stdout": captured_text, "stderr": captured_text}
                   for result in results)
    finally:
        sys.stdout, sys.stderr = original_out, original_err


def capture_prechange_reference(variant, arguments):
    output, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
        result = surface.invoke_capability_tool_variant(variant, arguments)
    if variant.result_serializer == "ask_result_as_dict":
        result = result.as_dict()
    elif variant.result_serializer == "overage_attribution_with_evidence":
        result = {"attribution": dict(result), "discarded_evidence": result.discarded_evidence}
    payload = surface.normalize_capability_tool_result(result)
    if output.getvalue() or errors.getvalue():
        return {"result": payload, "stdout": output.getvalue(), "stderr": errors.getvalue()}
    return payload


def capture_single_thread_differential_case():
    def observe_capture_implementation(capture, scenario):
        original_out, original_err = sys.stdout, sys.stderr

        def differential_handler(variant, arguments):
            print(arguments["scenario"])
            print(arguments["scenario"], file=sys.stderr)
            if arguments["scenario"] == "nested":
                return capture(variant, {"scenario": "inner"})
            if arguments["scenario"] == "raises":
                raise ValueError("handler failure")
            if arguments["scenario"] == "exit":
                sys.exit("handler exit")
            return {"value": arguments["scenario"]}

        with patch.object(surface, "invoke_capability_tool_variant", differential_handler):
            try:
                outcome = ("return", capture(CAPTURE_VARIANT, {"scenario": scenario}))
            except BaseException as error:
                outcome = ("exception", type(error), error.args)
        assert sys.stdout is original_out and sys.stderr is original_err
        return outcome

    for scenario in ("normal", "raises", "exit", "nested"):
        assert observe_capture_implementation(surface.capture_capability_tool_call, scenario) == observe_capture_implementation(capture_prechange_reference, scenario)


def capture_cached_routers_case():
    from spendguard.interface.capability_thread_capture import route_capability_thread_streams

    original_out, original_err = sys.stdout, sys.stderr
    host_out, host_err = io.StringIO(), io.StringIO()
    first_out, first_err = io.StringIO(), io.StringIO()
    later_out, later_err = io.StringIO(), io.StringIO()
    sys.stdout, sys.stderr = host_out, host_err
    try:
        with route_capability_thread_streams(first_out, first_err):
            cached_out, cached_err = sys.stdout, sys.stderr
        cached_out.write(CAPTURE_HOST)
        cached_err.write(CAPTURE_HOST)
        assert host_out.getvalue() == CAPTURE_HOST
        assert host_err.getvalue() == CAPTURE_HOST
        with route_capability_thread_streams(later_out, later_err):
            cached_out.write(CAPTURE_SECOND)
            cached_err.write(CAPTURE_SECOND)
        assert later_out.getvalue() == CAPTURE_SECOND
        assert later_err.getvalue() == CAPTURE_SECOND
    finally:
        sys.stdout, sys.stderr = original_out, original_err


def capture_worker_thread_differential_case():
    def observe_worker_capture(capture, scenario):
        original_out, original_err = sys.stdout, sys.stderr
        host_out, host_err = io.StringIO(), io.StringIO()
        active_written, release_late = threading.Event(), threading.Event()
        workers = []

        def worker_write():
            print(CAPTURE_FIRST)
            print(CAPTURE_FIRST, file=sys.stderr)
            active_written.set()
            if scenario == "late":
                assert release_late.wait(CAPTURE_WAIT_SECONDS)
                print(CAPTURE_SECOND)
                print(CAPTURE_SECOND, file=sys.stderr)

        def worker_handler(variant, arguments):
            if scenario == "pool":
                with concurrent.futures.ThreadPoolExecutor(max_workers=CAPTURE_WORKERS) as executor:
                    executor.submit(worker_write).result(timeout=CAPTURE_WAIT_SECONDS)
            else:
                worker = threading.Thread(target=worker_write)
                workers.append(worker)
                worker.start()
                assert active_written.wait(CAPTURE_WAIT_SECONDS)
                if scenario == "joined":
                    worker.join(CAPTURE_WAIT_SECONDS)
                    assert not worker.is_alive()
            return CAPTURE_FIRST

        sys.stdout, sys.stderr = host_out, host_err
        try:
            with patch.object(surface, "invoke_capability_tool_variant", worker_handler):
                try:
                    result = capture(CAPTURE_VARIANT, {})
                finally:
                    release_late.set()
                    for worker in workers:
                        worker.join(CAPTURE_WAIT_SECONDS)
                        assert not worker.is_alive()
            assert sys.stdout is host_out and sys.stderr is host_err
            return result, host_out.getvalue(), host_err.getvalue()
        finally:
            sys.stdout, sys.stderr = original_out, original_err

    for scenario in ("joined", "pool", "late"):
        actual = observe_worker_capture(surface.capture_capability_tool_call, scenario)
        reference = observe_worker_capture(capture_prechange_reference, scenario)
        assert actual == reference
        expected_host = CAPTURE_SECOND + "\n" if scenario == "late" else ""
        assert actual == ({"result": CAPTURE_FIRST, "stdout": CAPTURE_FIRST + "\n", "stderr": CAPTURE_FIRST + "\n"},
                          expected_host, expected_host)


if __name__ == "__main__":
    cases = {
        "crossing": capture_thread_crossing_case,
        "unowned_single": lambda: capture_unowned_thread_routing_case(1),
        "unowned_concurrent": lambda: capture_unowned_thread_routing_case(CAPTURE_WORKERS),
        "exception": lambda: capture_thread_crossing_case(raise_first=True),
        "differential": capture_single_thread_differential_case,
        "worker_differential": capture_worker_thread_differential_case,
        "cached_routers": capture_cached_routers_case,
    }
    selected = sys.argv[1:] or cases
    for case in selected:
        cases[case]()
        print(f"capability capture {case} passed")
