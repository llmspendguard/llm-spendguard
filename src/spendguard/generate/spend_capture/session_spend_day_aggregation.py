"""Aggregate classified subscription sessions for the shared daily ledger contract."""

SESSION_SPEND_MICROS_PER_DOLLAR = 1_000_000


def aggregate_session_spend_days(digests, cls, member_ref, org_label, provider, channel):
    """Build daily attributed ledger rows from one provider's session digests."""
    agg = {}
    for d in digests:
        a = cls.get(d["sid"])
        if a is None:
            if org_label:
                continue                                 # org-routed push: skip unclassified (no cross-org pollution)
            a = {}
        org = a.get("org", "")
        # An unstated organization must not enter an organization-routed push.
        if org_label and (org or "").lower() != org_label.lower():
            continue
        team = (a.get("team") or "").lower()
        proj = (a.get("project") or d["project"] or channel).lower()
        model = d.get("model") or ""
        key = f"{team}|{proj}|{model}|{d['day']}"
        e = agg.setdefault(key, {"team": team, "project": proj, "model": model, "day": d["day"],
                                 "cost": 0.0, "in": 0, "out": 0, "cached": 0, "n": 0})
        e["cost"] += d["cost"]; e["in"] += d.get("in_tok", 0); e["out"] += d.get("out_tok", 0)
        e["cached"] += d.get("cached_tok", 0); e["n"] += 1
    return [{"day": e["day"], "provider": provider, "model": e["model"], "kind": "workload",
             "channel": channel, "billed": False, "spend_micros": round(e["cost"] * SESSION_SPEND_MICROS_PER_DOLLAR),
             "calls": e["n"], "in_tokens": e["in"], "out_tokens": e["out"], "cached_in_tokens": e["cached"],
             "member_ref": member_ref, "project": e["project"], "team": e["team"],
             "tags": ("team:" + e["team"]) if e["team"] else ""}
            for e in agg.values() if e["day"]]
