"""Each batch request is checked against its own model's context window."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-mixed-model-windows-")

import json
from unittest.mock import patch

from spendguard.manage.admission import gate

SMALL_MODEL = "claude-haiku-4-5"
LARGE_MODEL = "claude-sonnet-4-6"
SMALL_INPUT = 100
LARGE_INPUT = 300_000
SMALL_WINDOW = 200_000
LARGE_WINDOW = 1_000_000


def test_mixed_batch_checks_each_model_window():
    def check_window(model, tokens, requests, per_item_max=None):
        limit = {SMALL_MODEL: SMALL_WINDOW, LARGE_MODEL: LARGE_WINDOW}[model]
        return {"model": model} if per_item_max > limit else {}

    rows = [{"params": {"model": model, "messages": [{"content": size}], "max_tokens": 1}}
            for model, size in ((SMALL_MODEL, SMALL_INPUT), (LARGE_MODEL, LARGE_INPUT))]
    openai_rows = [{"url": "/v1/chat/completions", "body": row["params"]} for row in rows]
    with patch.object(gate, "_content_tokens", side_effect=lambda content, **kwargs: content), \
         patch.object(gate, "_warn_implausible", side_effect=check_window), \
         patch.object(gate.pricing, "batch_cost", return_value=1):
        anthropic = gate._estimate_anthropic_requests(rows)
        openai = gate._estimate_openai_jsonl("\n".join(map(json.dumps, openai_rows)).encode())
    assert not anthropic["implausible"]
    assert not openai["implausible"]

    rows[0]["params"]["messages"][0]["content"] = LARGE_INPUT
    with patch.object(gate, "_content_tokens", side_effect=lambda content, **kwargs: content), \
         patch.object(gate, "_warn_implausible", side_effect=check_window), \
         patch.object(gate.pricing, "batch_cost", return_value=1):
        assert gate._estimate_anthropic_requests(list(reversed(rows)))["implausible"]["model"] == SMALL_MODEL
        assert gate._estimate_openai_jsonl("\n".join(map(json.dumps, reversed(openai_rows))).encode())["implausible"]["model"] == SMALL_MODEL


def test_mixed_batch_missing_model_is_not_borrowed():
    rows = [{"params": {"model": SMALL_MODEL, "messages": [], "max_tokens": 1}},
            {"params": {"messages": [], "max_tokens": 1}}]
    for estimate, payload in ((gate._estimate_anthropic_requests, rows),
                              (gate._estimate_openai_jsonl, "\n".join(
                                  json.dumps({"url": "/v1/chat/completions", "body": row["params"]})
                                  for row in rows).encode())):
        try:
            estimate(payload)
        except ValueError:
            pass
        else:
            raise AssertionError("a row without a model must not borrow a prior model")


if __name__ == "__main__":
    test_mixed_batch_missing_model_is_not_borrowed()
    test_mixed_batch_checks_each_model_window()
