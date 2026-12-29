"""Price a ledger stamp using its own snapshot of resolved lane cards."""


def resolve_lane_stamp_card(use_name, lane, parse_use_name, lane_provider):
    """Resolve a lane use-name to its current price card."""
    from . import pricing
    base, _level = parse_use_name(use_name, lane)
    provider = lane_provider(lane)
    try:
        return {**pricing.price(base, provider), "model": base}
    except Exception:
        return None


def resolve_lane_realtime_cost(use_name, in_tok, out_tok, lane, parse_use_name, lane_provider):
    """Price one lane call through the ordinary realtime pricing path."""
    if in_tok is None or out_tok is None:
        return None
    from . import pricing
    base, _level = parse_use_name(use_name, lane)
    provider = lane_provider(lane)
    try:
        return pricing.realtime_cost(base, int(in_tok), int(out_tok), provider=provider)
    except Exception:
        return None


# Origin's accessor delegates through a resolver installed by lane_catalog. That
# resolver reads the catalog function at call time; the catalog function in turn
# delegates to realtime_cost and its private cost primitive. Each link is public
# to monkeypatching in practice. A cached card bypasses those calls, so it may
# only be used while all of them still have their original identity. Check for
# every row: a caller may replace one link while an iterator is being drained.
# Keep the check separate from the cache lookup to cover already-seen keys too.
def lane_stamp_dispatch_is_genuine(accessors, catalog):
    """Check every late-bound link bypassed by the stamp card path."""
    from . import pricing
    with accessors._inbound_reference_data_resolver_lock:
        resolver = accessors._inbound_reference_data_resolvers.get("use_name_cost")
    # Replacing the definition-site constants themselves is outside the dispatch chain.
    return (accessors.resolve_use_name_cost is accessors._GENUINE_USE_NAME_COST_ACCESSOR
            and resolver is catalog["_GENUINE_LANE_COST_RESOLVER"]
            and catalog["use_name_cost"] is catalog["_GENUINE_LANE_USE_NAME_COST"]
            and pricing.realtime_cost is pricing._GENUINE_REALTIME_COST
            and pricing._cost is pricing._GENUINE_PRICING_COST)


def stamp_cached_row_value(accessors, catalog, cards, model, lane, in_tok, out_tok):
    """Price a row using stamp-owned cards keyed by (use-name, lane)."""
    if in_tok is None or out_tok is None:
        return None
    input_tokens, output_tokens = int(in_tok), int(out_tok)
    if not lane_stamp_dispatch_is_genuine(accessors, catalog):
        return accessors.resolve_use_name_cost(model, input_tokens, output_tokens, lane=lane)
    # The inputs determine lane-specific parsing and provider resolution. Two
    # lanes can resolve to the same model and provider without sharing a key.
    # A successful row establishes the snapshot for subsequent matching rows.
    # An absent or unusable card never enters it, allowing the next row to retry.
    key = (model, lane)
    card = cards.get(key)
    if card is None:
        card = accessors.resolve_use_name_price_card(model, lane)
        if card is None:
            return None
        card = dict(card)
        result = accessors.resolve_use_name_card_cost(card, input_tokens, output_tokens)
        if result is not None:
            cards[key] = card
        return result
    return accessors.resolve_use_name_card_cost(card, input_tokens, output_tokens)


def lane_snapshot_card_cost(card, in_tok, out_tok):
    """Apply canonical realtime pricing to an already resolved card."""
    from . import pricing
    return pricing.price_card_token_cost(card, in_tok, out_tok, 0, False)
