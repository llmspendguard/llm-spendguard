"""Bundled image token rules and locally authored measurement facts."""
import functools
import json
from pathlib import Path


@functools.lru_cache(maxsize=1)
def _bundled_image_token_rules():
    path = Path(__file__).with_name("image_token_rules.json")
    return {(r["provider"], r["model"], r["detail"]): r for r in json.loads(path.read_text())}


def image_token_rule_for_identity(provider, model, detail):
    from .models import facts

    found = _bundled_image_token_rules().get((provider, model, detail))
    if found is not None:
        return found
    fact = facts(model).get(f"image_token_rule:{detail}")
    if fact:
        rule, _confidence, _source, verified = fact
        if verified and isinstance(rule, dict) and (rule.get("provider"), rule.get("model"), rule.get("detail")) == (provider, model, detail):
            return rule
    return None
