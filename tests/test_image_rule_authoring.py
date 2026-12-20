"""Measured image rules are accepted only when all evidence is reproduced."""
import copy
import json
from uuid import uuid4

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-image-authoring-")

import pytest
from spendguard import models


def image_measurement_fixture(model):
    return {
        "provider": "openai", "kind": "patch",
        "parameters": {"patch_px": 32, "multiplier": 1.0, "per_image": 1},
        "measured_cap": 30000,
        "measurement": {"plan": {"model": model, "detail": "original"},
                        "baseline": {"ledger_id": "baseline", "input_tokens": 100},
                        "measurements": [{"width": 512, "height": 512,
                                          "input_tokens": 357, "image_input_tokens": 257,
                                          "ledger_id": "call"}]},
    }


def test_image_rule_fact_validates_every_measurement(tmp_path):
    model = uuid4().hex
    value = image_measurement_fixture(model)
    models.add_fact(model, "image_token_rule:original", value)
    record = models.facts(model)["image_token_rule:original"][0]
    assert record["basis"] == "measured"
    assert record["source"] == "baseline,call"
    assert record["measured_points"][0]["image_input_tokens"] == 257
    bad = copy.deepcopy(value)
    bad["measurement"]["measurements"].append({"width": 32, "height": 32,
                                                     "image_input_tokens": 3, "ledger_id": "bad"})
    with pytest.raises(ValueError, match="reproduce"):
        models.add_fact(model, "image_token_rule:original", bad)
    bad = copy.deepcopy(value)
    bad["measurement"]["measurements"][0]["input_tokens"] += 1
    with pytest.raises(ValueError, match="baseline"):
        models.add_fact(model, "image_token_rule:original", bad)
    assert models.facts(model)["image_token_rule:original"][0] == record
    path = tmp_path / "measurement.json"
    path.write_text(json.dumps(value))
    assert models.cmd(["add-fact", model, "image_token_rule:original", str(path)]) == 0


def test_patch_rule_rejects_over_limit_and_handles_extreme_aspect():
    from spendguard.store.reference_data import evaluate_image_patch_rule
    rule = {"parameters": {"patch_px": 32, "multiplier": 1.0, "max_patches": 4}}
    assert evaluate_image_patch_rule(rule, 96, 96) is None
    rule["parameters"] = {"patch_px": 32, "multiplier": 1.0, "patch_budget": 4}
    assert evaluate_image_patch_rule(rule, 1, 100000) is None


def test_measured_tile_rule_reproduces_evidence_and_respects_cap():
    from spendguard.analyze.cost_estimation.content_tokens import image_input_tokens_with_basis

    model = uuid4().hex
    value = image_measurement_fixture(model)
    value.update(kind="openai_tile", parameters={"base": 85, "per_tile": 170, "tile_px": 512,
                                                  "fit_square": 2048, "short_side": 768}, measured_cap=4)
    point = value["measurement"]["measurements"][0]
    point.update(input_tokens=355, image_input_tokens=255)
    models.add_fact(model, "image_token_rule:original", value)
    assert image_input_tokens_with_basis(provider="openai", model=model, detail="original", width=512, height=512) == (255, "measured", "baseline,call")
    assert image_input_tokens_with_basis(provider="openai", model=model, detail="original", width=1536, height=1024) is None
    point["image_input_tokens"] += 1
    point["input_tokens"] += 1
    with pytest.raises(ValueError, match="reproduce"):
        models.add_fact(model, "image_token_rule:original", value)
    point["image_input_tokens"] -= 1
    point["input_tokens"] -= 1
    value["parameters"]["tile_px"] = True
    with pytest.raises(ValueError, match="integers"):
        models.add_fact(model, "image_token_rule:original", value)


if __name__ == "__main__":
    from tempfile import TemporaryDirectory
    from pathlib import Path
    with TemporaryDirectory() as directory:
        test_image_rule_fact_validates_every_measurement(Path(directory))
        test_patch_rule_rejects_over_limit_and_handles_extreme_aspect()
        test_measured_tile_rule_reproduces_evidence_and_respects_cap()
