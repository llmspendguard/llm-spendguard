from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-claude-whole-reply-")

import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from spendguard.generate.execution import adapters, subscription_exec
from spendguard.store.configuration import config
from spendguard.store.reference_data import pricing


PUBLISHED_CEILING = 128_000
CEILING_BELOW_PROGRAM_DEFAULT = 32_000
LAST_MESSAGE = "line two begins\nline three"
WHOLE_MESSAGE = "line one\nline two\nline three"
MODEL_ID = "claude-opus-4-8"


def _standin_claude_script():
    return f"#!{sys.executable}\n" + '''
import json
import os
from pathlib import Path
import sys

Path(os.environ["STANDIN_OBSERVATION_FILE"]).write_text(json.dumps({
    "argv": sys.argv[1:],
    "setting": os.environ.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS"),
}), encoding="utf-8")
scenario = os.environ["STANDIN_SCENARIO"]
usage = {"input_tokens": 9, "output_tokens": 17}
if scenario != "legacy":
    contents = (["line one\\nline two begins", "line two begins\\nline three"]
                if scenario == "split" else ["line one\\nline two\\nline three"])
    for number, content in enumerate(contents):
        print(json.dumps({"type": "assistant", "message": {
            "id": f"message-{number}", "stop_reason": None,
            "content": [{"type": "text", "text": content}],
        }}))
print(json.dumps({"type": "result", "is_error": scenario == "error",
                  "result": "stand-in failure" if scenario == "error" else
                            ("line two begins\\nline three" if scenario == "split"
                             else "line one\\nline two\\nline three"),
                  "stop_reason": "end_turn", "usage": usage}))
'''


def _run_standin(scenario, published_ceiling):
    with tempfile.TemporaryDirectory(prefix="sg-claude-reply-standin-") as directory:
        executable = Path(directory) / "claude"
        executable.write_text(_standin_claude_script(), encoding="utf-8")
        executable.chmod(0o755)
        observation = Path(directory) / "observation.json"
        with patch.dict(os.environ, {
            "SPENDGUARD_CLAUDE_BIN": str(executable),
            "STANDIN_OBSERVATION_FILE": str(observation),
            "STANDIN_SCENARIO": scenario,
        }), patch.object(pricing, "max_output_tokens", return_value=published_ceiling):
            os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
            result = subscription_exec.run_prompt("give the whole reply", model=MODEL_ID)
            observed = json.loads(observation.read_text(encoding="utf-8"))
    return result, observed


def test_split_reply_is_cut_off_through_guard():
    raw, observed = _run_standin("split", PUBLISHED_CEILING)
    assert raw["finish_reason"] == "max_tokens"
    assert raw["text"] == LAST_MESSAGE
    assert raw["error"] is None
    assert observed["setting"] == str(PUBLISHED_CEILING)
    with patch.object(adapters, "call", side_effect=lambda *args, **kwargs: {
        **raw, "executor": "claude-code",
    }):
        result = adapters._call_guarded(MODEL_ID, "give the whole reply", retries=0, _no_sub=True)
    assert result["truncated"] is True
    assert result["text"] is None
    assert result["finish_reason"] == "max_tokens"


def test_one_message_reply_is_whole_and_ceiling_reaches_child():
    result, observed = _run_standin("single", PUBLISHED_CEILING)
    assert result["text"] == WHOLE_MESSAGE
    assert result["in_tok"] == 9 and result["out_tok"] == 17
    assert result["error"] is None and result["finish_reason"] == "end_turn"
    assert observed["setting"] == str(PUBLISHED_CEILING)
    assert observed["argv"][observed["argv"].index("--output-format") + 1] == "stream-json"
    assert "--verbose" in observed["argv"]


def test_unknown_ceiling_is_not_set_in_child():
    with patch.dict(os.environ, {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "inherited"}):
        result, observed = _run_standin("single", None)
    assert result["text"] == WHOLE_MESSAGE
    assert observed["setting"] is None


def test_published_ceiling_below_program_default_does_not_lower_it():
    result, observed = _run_standin("single", CEILING_BELOW_PROGRAM_DEFAULT)
    assert result["text"] == WHOLE_MESSAGE
    assert observed["setting"] is None


def test_single_json_record_remains_supported():
    result, observed = _run_standin("legacy", PUBLISHED_CEILING)
    assert result["text"] == WHOLE_MESSAGE
    assert result["finish_reason"] == "end_turn"
    assert observed["setting"] == str(PUBLISHED_CEILING)


def test_failure_keeps_the_complete_process_output():
    result, _observed = _run_standin("error", PUBLISHED_CEILING)
    assert result["error"] == "stand-in failure"
    assert '"type": "assistant"' in result["stdout"]
    assert '"type": "result"' in result["stdout"]


if __name__ == "__main__":
    test_split_reply_is_cut_off_through_guard()
    test_one_message_reply_is_whole_and_ceiling_reaches_child()
    test_unknown_ceiling_is_not_set_in_child()
    test_published_ceiling_below_program_default_does_not_lower_it()
    test_single_json_record_remains_supported()
    test_failure_keeps_the_complete_process_output()
