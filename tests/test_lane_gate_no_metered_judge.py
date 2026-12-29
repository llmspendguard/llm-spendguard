"""An API-only judge must refuse before an eval can reach metered dispatch."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-gate-no-metered-judge-")
import os
import tempfile

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-gate-judge-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
from spendguard.generate.execution import adapters  # noqa: E402
from spendguard.manage.admission import bulkgate  # noqa: E402
from spendguard.manage.admission.spend_refusal_error import SpendGateRefused  # noqa: E402

bulkgate._eval_prompt_fits = lambda model, prompt, schema: True
judge_model = "openai:gpt-5.5"
adapters._LANES.pop("openai", None)
adapters._lane_for = lambda provider, **_kwargs: None
bulkgate._execution_accessors.resolve_call = lambda model, prompt, **kwargs: adapters._call_once(
    model, prompt, max_tokens=kwargs["max_tokens"], no_metered_fallback=kwargs["no_metered_fallback"])
try:
    bulkgate.eval_job("test-signature", "answer the task", ["sample"], model=judge_model, no_metered_fallback=True)
except SpendGateRefused:
    print("[OK] API-only judge refused before metered dispatch")
else:
    raise AssertionError("API-only judge was not refused")
