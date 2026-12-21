"""Delegate preserves the model and substitution notice from its adapter."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-delegate-substitution-notice-")

from unittest.mock import patch  # noqa: E402

from spendguard import adapters, config, lane_balance  # noqa: E402

REQUESTED_MODEL = "openai:gpt-5-nano"
USED_MODEL = "gpt-6-luna"
NOTICE = {
    "requested_model": REQUESTED_MODEL,
    "model_used": USED_MODEL,
    "reason": "retired",
    "basis": "catalog successor fact",
    "price_delta_per_mtok": {"input": 0, "output": 0},
}


def test_delegate_returns_adapter_substitution_notice():
    original_config = config._cfg_get

    def delegate_test_config(section, key, default=None):
        if (section, key) == ("advisor", "lane_models"):
            return {"codex": REQUESTED_MODEL.split(":", 1)[1]}
        if (section, key) == ("advisor", "lane_bandit"):
            return False
        return original_config(section, key, default)

    response = {"text": "completed", "model": USED_MODEL, "cost": 0,
                "executor": "codex", "substitution_notice": NOTICE}
    with patch.object(config, "_cfg_get", delegate_test_config), \
         patch.object(lane_balance, "lane_utilization", return_value={"lanes": []}), \
         patch.object(adapters, "call", return_value=response):
        result = lane_balance.delegate("task", lanes=["codex"], intent="test:delegate")
    assert result["model"] == USED_MODEL
    assert result["substitution_notice"] == NOTICE


if __name__ == "__main__":
    test_delegate_returns_adapter_substitution_notice()
