"""Accessor bridge for cyclic consumers that need pricing cost math and constants without importing
``pricing`` and re-creating the cycle. Pricing wires its real functions during its eager import."""

_batch_cost = None
_realtime_cost = None
_price = None
_price_unknown_error = None
_cost_or_unpriced = None
_normalize = None
_pricing_source = None
_pricing_verified = None
_price_card_token_cost = None


def set_pricing_accessors(batch_cost, realtime_cost, price, price_unknown_error,
                          cost_or_unpriced, normalize, pricing_source, pricing_verified,
                          price_card_token_cost):
    """Injected once by pricing at its import with its cost math, constants, and unpriced-model error."""
    global _batch_cost, _realtime_cost, _price, _price_unknown_error
    global _cost_or_unpriced, _normalize, _pricing_source, _pricing_verified
    global _price_card_token_cost
    _batch_cost = batch_cost
    _realtime_cost = realtime_cost
    _price = price
    _price_unknown_error = price_unknown_error
    _cost_or_unpriced = cost_or_unpriced
    _normalize = normalize
    _pricing_source = pricing_source
    _pricing_verified = pricing_verified
    _price_card_token_cost = price_card_token_cost


def priced_card_token_cost(card, in_tok, out_tok, cached_in_tok, batch, cache_creation_tok=0,
                           cache_creation_1h_tok=0, cache_creation_12h_tok=0, model=None):
    if _price_card_token_cost is None:
        raise RuntimeError("import spendguard before calculating token cost")
    return _price_card_token_cost(card, in_tok, out_tok, cached_in_tok, batch, cache_creation_tok,
                                  cache_creation_1h_tok, cache_creation_12h_tok, model=model)


def priced_batch_cost(model, in_tok, out_tok=0, cached_in_tok=0, provider=None, cache_creation_tok=0):
    if _batch_cost is None:
        raise RuntimeError("import spendguard before calculating batch cost so pricing can wire its accessors")
    return _batch_cost(model, in_tok, out_tok, cached_in_tok, provider, cache_creation_tok)


def priced_realtime_cost(model, in_tok, out_tok=0, cached_in_tok=0, provider=None, cache_creation_tok=0):
    if _realtime_cost is None:
        raise RuntimeError("import spendguard before calculating realtime cost so pricing can wire its accessors")
    return _realtime_cost(model, in_tok, out_tok, cached_in_tok, provider, cache_creation_tok)


def priced_model_rates(model, provider=None, *, as_of=None):
    if _price is None:
        raise RuntimeError("import spendguard before reading a price so pricing can wire its accessors")
    return _price(model, provider, as_of=as_of)


def price_unknown_error_type():
    if _price_unknown_error is None:
        raise RuntimeError("import spendguard before reading the unpriced-model error type so pricing can wire its accessors")
    return _price_unknown_error


def priced_cost_or_unpriced(model, in_tok, out_tok=0, cached_in_tok=0, batch=True,
                            provider=None, cache_creation_tok=0):
    if _cost_or_unpriced is None:
        raise RuntimeError("import spendguard before calculating a possibly-unpriced cost so pricing can wire its accessors")
    return _cost_or_unpriced(model, in_tok, out_tok, cached_in_tok, batch, provider, cache_creation_tok)


def normalize_priced_model_name(model):
    if _normalize is None:
        raise RuntimeError("import spendguard before normalizing a priced model name so pricing can wire its accessors")
    return _normalize(model)


def pricing_source_url():
    if _pricing_source is None:
        raise RuntimeError("import spendguard before reading the pricing source URL so pricing can wire its accessors")
    return _pricing_source


def pricing_verified_date():
    if _pricing_verified is None:
        raise RuntimeError("import spendguard before reading the pricing verification date so pricing can wire its accessors")
    return _pricing_verified
