"""A judge that cannot produce a verdict is not a failed judgment."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-no-verdict-")

from contextlib import nullcontext  # noqa: E402
from spendguard.manage.admission import sample_judging  # noqa: E402

JUDGE = "fixture-unknown-judge"
OUTPUT_CAP = 100
RETRY_DELAY = 17


def test_eval_no_verdict_has_null_score_and_recorded_verdict():
    records = []

    def missing_limit(*_args):
        raise ValueError("unknown_judge_input_limit")

    verdict = sample_judging._run_whole_sample_eval(
        "signature", "bar", ["sample"], JUDGE, True, "meta", missing_limit, {}, "system",
        lambda result: result, lambda result: result, lambda *_args, **_kwargs: None,
        lambda **_kwargs: nullcontext(), lambda *args, **kwargs: records.append((args, kwargs)),
        RuntimeError, OUTPUT_CAP)
    assert verdict["status"] == "could-not-run"
    assert verdict["pass"] is None and verdict["score"] is None
    assert "unknown_judge_input_limit" in verdict["failure"]
    assert verdict["model"] == JUDGE and verdict["error_class"] == "ValueError"
    assert records[0][0][2] is None and records[0][1]["score"] is None


def test_eval_lane_error_retains_class_and_retry():
    verdict = sample_judging._run_whole_sample_eval(
        "signature", "bar", ["sample"], JUDGE, True, "meta", lambda *_args: True, {}, "system",
        lambda result: result, lambda result: result,
        lambda *_args, **_kwargs: {"error": "lane_error", "error_class": "TemporaryLaneError",
                                  "retry_after": RETRY_DELAY},
        lambda **_kwargs: nullcontext(), lambda *_args, **_kwargs: None, ValueError, OUTPUT_CAP)
    assert verdict["status"] == "could-not-run" and verdict["score"] is None
    assert verdict["error_class"] == "TemporaryLaneError" and verdict["retry_after"] == RETRY_DELAY
    assert "TemporaryLaneError" in verdict["failure"] and str(RETRY_DELAY) in verdict["failure"]


def test_eval_real_failing_verdict_keeps_score():
    result = {"pass": False, "score": 0.25, "rationale": "below bar"}
    verdict = sample_judging._run_whole_sample_eval(
        "signature", "bar", ["sample"], JUDGE, True, "meta", lambda *_args: True, {}, "system",
        lambda reply: reply, lambda reply: reply, lambda *_args, **_kwargs: result,
        lambda **_kwargs: nullcontext(), lambda *_args, **_kwargs: None, ValueError, OUTPUT_CAP)
    assert verdict["status"] == "failed" and verdict["score"] == result["score"]


def test_eval_exception_retry_is_recorded():
    class JudgeTemporarilyUnavailable(Exception):
        retry_after = RETRY_DELAY

    def unavailable(*_args, **_kwargs):
        raise JudgeTemporarilyUnavailable("unavailable")

    records = []
    verdict = sample_judging._run_whole_sample_eval(
        "signature", "bar", ["sample"], JUDGE, True, "meta", lambda *_args: True, {}, "system",
        lambda reply: reply, lambda reply: reply, unavailable,
        lambda **_kwargs: nullcontext(), lambda *args, **kwargs: records.append((args, kwargs)),
        ValueError, OUTPUT_CAP)
    assert verdict["status"] == "could-not-run" and verdict["retry_after"] == RETRY_DELAY
    assert "JudgeTemporarilyUnavailable" in records[0][1]["failure"]
    assert f"retry after retry_after: {RETRY_DELAY}" in records[0][1]["failure"]


if __name__ == "__main__":
    test_eval_no_verdict_has_null_score_and_recorded_verdict()
    test_eval_lane_error_retains_class_and_retry()
    test_eval_real_failing_verdict_keeps_score()
    test_eval_exception_retry_is_recorded()
    print("PASS")
