"""A local price entry never hides a sourced catalogue price field.

`spendguard price` (pricing.set_price) stores a price entry in this machine's catalogue layer. A price field
that entry does not set, by omission or by an explicit null, keeps the catalogue's value on every path that
prices tokens: realtime, batch, and the estimated value of plan usage. A field the entry does set still wins.

Every model name and price here is made up, and every file lives in a temporary home.
"""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-local-price-entry-layering-")

import contextlib
import datetime
import json
import math
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

import spendguard
from spendguard.store.configuration import config
from spendguard.generate.spend_capture import claudecode
from spendguard.store.reference_data import catalog_seed_rendering, model_catalog, pricing

LAYERING_MODEL = "layering-fixture-model"
LAYERING_PROVIDER = "layering-fixture-vendor"
LAYERING_CATALOGUE_SOURCE = "made-up vendor price page"
LAYERING_LOCAL_SOURCE = "made-up local price note"
LAYERING_TOKENS = 1_000_000
LAYERING_TODAY = datetime.datetime.now(datetime.timezone.utc).date()
LAYERING_HOME_PREFIX = "sg-local-price-entry-layering-home-"
LAYERING_TRANSCRIPTS_PREFIX = "sg-local-price-entry-layering-transcripts-"
LAYERING_TRANSCRIPTS_ENV = "SPENDGUARD_CC_DIR"
LAYERING_SINGLE_PRICE = "price"
LAYERING_DATED_CARDS = "price_intervals"
LAYERING_UNDATED_SINGLE_PRICE = "price with no date"
LAYERING_ABSENT = object()
LAYERING_FIELD_PROVENANCE = "field_provenance"

# Every numeric price field the catalogue record carries, read from the catalogue's own data contract.
LAYERING_RATE_FIELDS = tuple(sorted(
    name.split(".", 1)[1] for name, (kind, _presence) in model_catalog.MODEL_CATALOG_COMPLETENESS_CONTRACT.items()
    if name.startswith(LAYERING_SINGLE_PRICE + ".") and name.count(".") == 1 and kind == "number"))
# The fields the cost formula reads for each token type; each must be one the contract names.
INPUT_RATE, OUTPUT_RATE, CACHE_READ_RATE = "in_", "out", "cached_in"
BATCH_INPUT_RATE, BATCH_OUTPUT_RATE, BATCH_CACHE_READ_RATE = "batch_in", "batch_out", "batch_cached_in"
assert {INPUT_RATE, OUTPUT_RATE, CACHE_READ_RATE, BATCH_INPUT_RATE, BATCH_OUTPUT_RATE,
        BATCH_CACHE_READ_RATE} <= set(LAYERING_RATE_FIELDS), LAYERING_RATE_FIELDS
# Made-up dollars per million tokens, distinct per field and between the catalogue's cards and the local entry.
LAYERING_CATALOGUE_RATES = {field: 0.125 * (position + 1) for position, field in enumerate(LAYERING_RATE_FIELDS)}
LAYERING_CATALOGUE_EARLIER_RATES = {field: 2.0 + 0.25 * position for position, field in enumerate(LAYERING_RATE_FIELDS)}
LAYERING_LOCAL_RATES = {field: 16.0 + position for position, field in enumerate(LAYERING_RATE_FIELDS)}


def _layering_day(days_ago):
    return (LAYERING_TODAY - datetime.timedelta(days=days_ago)).isoformat()


LAYERING_CATALOGUE_FIRST_VERIFIED = _layering_day(10)
LAYERING_LOCAL_DATED_ENTRY_START = _layering_day(5)
LAYERING_BEFORE_CATALOGUE_RATES_DAY = _layering_day(4)
LAYERING_CATALOGUE_RATES_VERIFIED = _layering_day(2)
LAYERING_LOCAL_SINGLE_ENTRY_VERIFIED = _layering_day(1)


def _layering_catalogue_card(rates, fields=LAYERING_RATE_FIELDS, **dates):
    # This fixture is a shipped-style card; its printed Batch amounts need a basis.
    batch_bases = {field: {"kind": "printed", "cell": f"${rates[field]}"}
                   for field in fields if field.startswith("batch_")}
    state = "published" if {BATCH_INPUT_RATE, BATCH_OUTPUT_RATE} <= set(fields) else "not_stated"
    return {**{field: rates[field] for field in fields}, "source": LAYERING_CATALOGUE_SOURCE,
            "batch_state": {"state": state, "source": LAYERING_CATALOGUE_SOURCE,
                            "verified": dates.get("verified", LAYERING_CATALOGUE_RATES_VERIFIED),
                            "rates": batch_bases}, **dates}


def _layering_catalogue(shape, fields=LAYERING_RATE_FIELDS):
    """A catalogue holding one made-up model whose current price sets exactly ``fields``, in one stored shape."""
    record = {"id": LAYERING_MODEL, "provider": LAYERING_PROVIDER, "aliases": []}
    if shape == LAYERING_UNDATED_SINGLE_PRICE:
        record[LAYERING_SINGLE_PRICE] = _layering_catalogue_card(LAYERING_CATALOGUE_RATES, fields)
    elif shape == LAYERING_SINGLE_PRICE:
        record.update(as_of=LAYERING_CATALOGUE_RATES_VERIFIED)
        record[LAYERING_SINGLE_PRICE] = _layering_catalogue_card(
            LAYERING_CATALOGUE_RATES, fields, verified=LAYERING_CATALOGUE_RATES_VERIFIED)
    else:
        record.update(as_of=LAYERING_CATALOGUE_RATES_VERIFIED)
        record[LAYERING_DATED_CARDS] = [
            _layering_catalogue_card(
                LAYERING_CATALOGUE_EARLIER_RATES, fields, verified=LAYERING_CATALOGUE_FIRST_VERIFIED,
                valid_from=LAYERING_CATALOGUE_FIRST_VERIFIED, valid_until=LAYERING_CATALOGUE_RATES_VERIFIED),
            _layering_catalogue_card(
                LAYERING_CATALOGUE_RATES, fields, verified=LAYERING_CATALOGUE_RATES_VERIFIED,
                valid_from=LAYERING_CATALOGUE_RATES_VERIFIED)]
    return model_catalog.catalog_source_override({"models": {LAYERING_MODEL: record}})


@contextlib.contextmanager
def _layering_home():
    with tempfile.TemporaryDirectory(prefix=LAYERING_HOME_PREFIX) as directory, \
            patch.object(config, "HOME", Path(directory)):
        yield Path(directory)


def _layering_stored_local_record():
    """The local entry exactly as this machine's catalogue layer stores it."""
    return json.loads(Path(model_catalog.catalog_authoring_path()).read_text())["models"][LAYERING_MODEL]


@contextlib.contextmanager
def _layering_price_command_entry(**optional_rates):
    """Run the price command while the catalogue has input and output only; then the catalogue gains every field.

    The shipped catalogue has done exactly this: a record first carried input and output, and a later release
    added its cache-read and batch prices under a newer verified date.
    """
    with _layering_home():
        first_catalogue = {"models": {LAYERING_MODEL: {
            "id": LAYERING_MODEL, "provider": LAYERING_PROVIDER, "aliases": [],
            "as_of": LAYERING_CATALOGUE_FIRST_VERIFIED,
            LAYERING_SINGLE_PRICE: _layering_catalogue_card(
                LAYERING_CATALOGUE_RATES, (INPUT_RATE, OUTPUT_RATE), verified=LAYERING_CATALOGUE_FIRST_VERIFIED)}}}
        with model_catalog.catalog_source_override(first_catalogue):
            pricing.set_price(LAYERING_MODEL, None, LAYERING_LOCAL_RATES[INPUT_RATE],
                              LAYERING_LOCAL_RATES[OUTPUT_RATE], LAYERING_LOCAL_SOURCE,
                              verified=LAYERING_LOCAL_DATED_ENTRY_START, **optional_rates)
        entry_fields = {INPUT_RATE, OUTPUT_RATE, *optional_rates}
        stored_cards = _layering_stored_local_record()[LAYERING_DATED_CARDS]
        stored_fields = [set(card) & set(LAYERING_RATE_FIELDS) for card in stored_cards]
        assert stored_fields[-1] == entry_fields and all(fields <= entry_fields for fields in stored_fields), \
            f"fixture: the stored entry must set {sorted(entry_fields)} only: {stored_cards}"
        with _layering_catalogue(LAYERING_SINGLE_PRICE):
            yield


def _layering_cost(rate_field):
    """Dollars for the fixture token count at one catalogue rate."""
    return LAYERING_TOKENS * LAYERING_CATALOGUE_RATES[rate_field] / pricing.ONE_MILLION


def test_price_command_entry_keeps_catalogue_cache_read_price_for_realtime_cost():
    with _layering_price_command_entry():
        card = spendguard.price(LAYERING_MODEL)
        assert card[INPUT_RATE] == LAYERING_LOCAL_RATES[INPUT_RATE], card
        assert card[OUTPUT_RATE] == LAYERING_LOCAL_RATES[OUTPUT_RATE], card
        assert card.get(CACHE_READ_RATE) == LAYERING_CATALOGUE_RATES[CACHE_READ_RATE], \
            f"cache-read price is not the catalogue's: {card}"
        cost = spendguard.realtime_cost(LAYERING_MODEL, LAYERING_TOKENS, 0, LAYERING_TOKENS)
        assert math.isclose(cost, _layering_cost(CACHE_READ_RATE)), \
            f"{LAYERING_TOKENS} cache-read tokens cost {cost}, catalogue price gives {_layering_cost(CACHE_READ_RATE)}"
        # The layering follows the dates each price is in force: the catalogue's card begins at its verified date.
        in_force = spendguard.price(LAYERING_MODEL, as_of=LAYERING_CATALOGUE_RATES_VERIFIED)
        assert in_force.get(CACHE_READ_RATE) == LAYERING_CATALOGUE_RATES[CACHE_READ_RATE], in_force
        earlier = spendguard.price(LAYERING_MODEL, as_of=LAYERING_BEFORE_CATALOGUE_RATES_DAY)
        assert earlier[INPUT_RATE] == LAYERING_LOCAL_RATES[INPUT_RATE], earlier
        assert earlier.get(CACHE_READ_RATE) is None, earlier


def test_price_command_entry_keeps_catalogue_batch_prices_for_batch_cost():
    with _layering_price_command_entry():
        cached = spendguard.batch_cost(LAYERING_MODEL, LAYERING_TOKENS, 0, LAYERING_TOKENS)
        assert math.isclose(cached, _layering_cost(BATCH_CACHE_READ_RATE)), \
            f"{LAYERING_TOKENS} batch cache-read tokens cost {cached}"
        fresh = spendguard.batch_cost(LAYERING_MODEL, LAYERING_TOKENS, LAYERING_TOKENS)
        assert math.isclose(fresh, _layering_cost(BATCH_INPUT_RATE) + _layering_cost(BATCH_OUTPUT_RATE)), \
            f"{LAYERING_TOKENS} batch input and output tokens cost {fresh}"


def test_saved_batch_price_without_vendor_basis_is_charged():
    saved_card = {field: LAYERING_LOCAL_RATES[field]
                  for field in (INPUT_RATE, OUTPUT_RATE, BATCH_INPUT_RATE, BATCH_OUTPUT_RATE)}
    saved_card.update(source=LAYERING_LOCAL_SOURCE, verified=LAYERING_LOCAL_SINGLE_ENTRY_VERIFIED)
    with _layering_home(), _layering_catalogue(LAYERING_SINGLE_PRICE):
        _layering_store_local_record({LAYERING_SINGLE_PRICE: saved_card})
        charged = pricing.batch_cost(LAYERING_MODEL, LAYERING_TOKENS, LAYERING_TOKENS)
        expected = LAYERING_LOCAL_RATES[BATCH_INPUT_RATE] + LAYERING_LOCAL_RATES[BATCH_OUTPUT_RATE]
        assert math.isclose(charged, expected), (charged, expected)


def test_shipped_card_requires_a_basis_for_every_batch_rate():
    card = _layering_catalogue_card(LAYERING_CATALOGUE_RATES)
    record = {LAYERING_SINGLE_PRICE: card}
    assert not catalog_seed_rendering.catalog_seed_batch_state_problems(LAYERING_MODEL, record)
    card["batch_state"]["rates"].pop(BATCH_INPUT_RATE)
    problems = catalog_seed_rendering.catalog_seed_batch_state_problems(LAYERING_MODEL, record)
    assert problems and all(LAYERING_MODEL in problem for problem in problems), problems
    shipped_document = {"models": {LAYERING_MODEL: {
        "id": LAYERING_MODEL, "provider": LAYERING_PROVIDER, **record}}}
    try:
        catalog_seed_rendering.render_catalog_seed(
            shipped_document, "", provenance_authored=LAYERING_CATALOGUE_SOURCE,
            provenance_sourced=LAYERING_CATALOGUE_SOURCE)
    except ValueError as error:
        assert LAYERING_MODEL in str(error), error
    else:
        raise AssertionError("A shipped batch price without its basis was accepted")


def test_price_command_entry_keeps_catalogue_cache_read_price_for_plan_usage_value():
    with _layering_price_command_entry(), \
            tempfile.TemporaryDirectory(prefix=LAYERING_TRANSCRIPTS_PREFIX) as transcripts, \
            patch.dict(os.environ, {LAYERING_TRANSCRIPTS_ENV: transcripts}):
        session = Path(transcripts) / "layering-fixture-project" / "layering-fixture-session.jsonl"
        session.parent.mkdir()
        usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": LAYERING_TOKENS,
                 "cache_creation_input_tokens": 0}
        session.write_text(json.dumps({
            "type": "assistant", "timestamp": LAYERING_TODAY.isoformat() + "T00:00:00Z",
            "message": {"id": "layering-fixture-message", "role": "assistant", "model": LAYERING_MODEL,
                        "content": [], "usage": usage}}) + "\n")
        state, _summary = claudecode.update({"sessions": {}, "ledger": {}, "counted_ids": {}})
        rows = [row for row in state["ledger"].values() if row.get("model") == LAYERING_MODEL]
        assert len(rows) == 1 and rows[0]["cached_tok"] == LAYERING_TOKENS, rows
        assert math.isclose(rows[0]["cost"], _layering_cost(CACHE_READ_RATE)), \
            f"plan usage of {LAYERING_TOKENS} cache-read tokens valued at {rows[0]['cost']}"


def test_price_command_entry_that_sets_cache_read_price_still_wins():
    with _layering_price_command_entry(cached_in=LAYERING_LOCAL_RATES[CACHE_READ_RATE]):
        card = spendguard.price(LAYERING_MODEL)
        assert card[CACHE_READ_RATE] == LAYERING_LOCAL_RATES[CACHE_READ_RATE], card
        cost = spendguard.realtime_cost(LAYERING_MODEL, LAYERING_TOKENS, 0, LAYERING_TOKENS)
        assert math.isclose(cost, LAYERING_TOKENS * LAYERING_LOCAL_RATES[CACHE_READ_RATE] / pricing.ONE_MILLION), cost


def _layering_store_local_record(price_fields):
    """Store a local record for the fixture model through the catalogue authoring gateway."""
    def _replace_layering_fixture_record(document, _snapshot):
        document.setdefault("models", {})[LAYERING_MODEL] = {
            "id": LAYERING_MODEL, "provider": LAYERING_PROVIDER, **price_fields}

    model_catalog.author_catalog_records(_replace_layering_fixture_record, reason=LAYERING_LOCAL_SOURCE)


def _layering_local_entry(shape, omitted_field, omitted_value):
    """A local entry in one stored shape that sets every price field except one."""
    card = {field: rate for field, rate in LAYERING_LOCAL_RATES.items() if field != omitted_field}
    if omitted_value is not LAYERING_ABSENT:
        card[omitted_field] = omitted_value
    if omitted_field in (BATCH_INPUT_RATE, BATCH_OUTPUT_RATE):
        card.pop(BATCH_INPUT_RATE, None)
        card.pop(BATCH_OUTPUT_RATE, None)
    card["source"] = LAYERING_LOCAL_SOURCE
    card["batch_state"] = {"state": ("not_stated" if omitted_field in (BATCH_INPUT_RATE, BATCH_OUTPUT_RATE)
                                       else "published"), "source": LAYERING_LOCAL_SOURCE,
                           "verified": (LAYERING_LOCAL_SINGLE_ENTRY_VERIFIED if shape == LAYERING_SINGLE_PRICE
                                        else LAYERING_LOCAL_DATED_ENTRY_START)}
    if shape == LAYERING_SINGLE_PRICE:
        return {LAYERING_SINGLE_PRICE: {**card, "verified": LAYERING_LOCAL_SINGLE_ENTRY_VERIFIED}}
    return {LAYERING_DATED_CARDS: [{**card, "verified": LAYERING_LOCAL_DATED_ENTRY_START,
                                    "valid_from": LAYERING_LOCAL_DATED_ENTRY_START}]}


def _layering_rates_used(as_of=None):
    try:
        card = spendguard.price(LAYERING_MODEL, as_of=as_of)
    except pricing.PriceUnknownError as unpriced:
        return type(unpriced).__name__
    return {field: card.get(field) for field in LAYERING_RATE_FIELDS}


def _layering_check_every_unset_field(local_shape):
    """Omit each price field in turn, absent and then null, over each shape the catalogue stores a price in."""
    failures = []
    for catalogue_shape in (LAYERING_SINGLE_PRICE, LAYERING_DATED_CARDS, LAYERING_UNDATED_SINGLE_PRICE):
        with _layering_home(), _layering_catalogue(catalogue_shape):
            for omitted_field in LAYERING_RATE_FIELDS:
                for label, omitted_value in (("absent", LAYERING_ABSENT), ("null", None)):
                    _layering_store_local_record(_layering_local_entry(local_shape, omitted_field, omitted_value))
                    omitted_fields = ((BATCH_INPUT_RATE, BATCH_OUTPUT_RATE)
                                      if omitted_field in (BATCH_INPUT_RATE, BATCH_OUTPUT_RATE)
                                      else (omitted_field,))
                    expected = {**LAYERING_LOCAL_RATES,
                                **{field: LAYERING_CATALOGUE_RATES[field] for field in omitted_fields}}
                    used = _layering_rates_used()
                    kept = isinstance(used, dict) and used[omitted_field] == expected[omitted_field]
                    if not kept or used != expected:
                        failures.append(f"catalogue {catalogue_shape}, {omitted_field} {label}: used {used}, "
                                        f"expected {expected}")
                    if local_shape != LAYERING_DATED_CARDS or catalogue_shape == LAYERING_SINGLE_PRICE:
                        continue
                    # A dated local card that begins before the catalogue's current card takes each day's value.
                    earlier_rates = (LAYERING_CATALOGUE_EARLIER_RATES if catalogue_shape == LAYERING_DATED_CARDS
                                     else LAYERING_CATALOGUE_RATES)
                    expected_earlier = {**LAYERING_LOCAL_RATES,
                                        **{field: (None if catalogue_shape == LAYERING_UNDATED_SINGLE_PRICE
                                                   else earlier_rates[field]) for field in omitted_fields}}
                    if catalogue_shape == LAYERING_UNDATED_SINGLE_PRICE and omitted_field == INPUT_RATE:
                        expected_earlier = pricing.PriceUnknownError.__name__
                    used_earlier = _layering_rates_used(LAYERING_BEFORE_CATALOGUE_RATES_DAY)
                    if used_earlier != expected_earlier:
                        failures.append(f"catalogue {catalogue_shape}, {omitted_field} {label}, on "
                                        f"{LAYERING_BEFORE_CATALOGUE_RATES_DAY}: used {used_earlier}, "
                                        f"expected {expected_earlier}")
    assert not failures, f"{local_shape} entry hid {len(failures)} catalogue price field(s):\n" + "\n".join(failures)


def test_dated_local_entry_leaves_every_unset_or_null_price_field_to_the_catalogue():
    _layering_check_every_unset_field(LAYERING_DATED_CARDS)


def test_single_local_entry_leaves_every_unset_or_null_price_field_to_the_catalogue():
    _layering_check_every_unset_field(LAYERING_SINGLE_PRICE)


def test_inherited_rates_keep_each_catalogue_cards_provenance():
    with _layering_home(), _layering_catalogue(LAYERING_DATED_CARDS):
        _layering_store_local_record(_layering_local_entry(LAYERING_DATED_CARDS, CACHE_READ_RATE, LAYERING_ABSENT))
        for day, catalogue_date in ((LAYERING_BEFORE_CATALOGUE_RATES_DAY, LAYERING_CATALOGUE_FIRST_VERIFIED),
                                    (LAYERING_CATALOGUE_RATES_VERIFIED, LAYERING_CATALOGUE_RATES_VERIFIED)):
            card = spendguard.price(LAYERING_MODEL, as_of=day)
            assert card["_source"] == LAYERING_LOCAL_SOURCE and card["verified"] == LAYERING_LOCAL_DATED_ENTRY_START
            assert card[LAYERING_FIELD_PROVENANCE][CACHE_READ_RATE] == {
                "source": LAYERING_CATALOGUE_SOURCE, "verified": catalogue_date}, card
            assert card[LAYERING_FIELD_PROVENANCE][INPUT_RATE] == {
                "source": LAYERING_LOCAL_SOURCE, "verified": LAYERING_LOCAL_DATED_ENTRY_START}, card


def test_single_price_field_merge_keeps_each_rates_provenance():
    with _layering_home(), _layering_catalogue(LAYERING_SINGLE_PRICE):
        _layering_store_local_record(_layering_local_entry(LAYERING_SINGLE_PRICE, CACHE_READ_RATE, LAYERING_ABSENT))
        card = spendguard.price(LAYERING_MODEL)
        assert card[INPUT_RATE] == LAYERING_LOCAL_RATES[INPUT_RATE], card
        assert card[CACHE_READ_RATE] == LAYERING_CATALOGUE_RATES[CACHE_READ_RATE], card
        assert card[LAYERING_FIELD_PROVENANCE][INPUT_RATE] == {
            "source": LAYERING_LOCAL_SOURCE, "verified": LAYERING_LOCAL_SINGLE_ENTRY_VERIFIED}, card
        assert card[LAYERING_FIELD_PROVENANCE][CACHE_READ_RATE] == {
            "source": LAYERING_CATALOGUE_SOURCE, "verified": LAYERING_CATALOGUE_RATES_VERIFIED}, card


def test_single_local_price_uses_each_dated_catalogue_card_during_its_coverage():
    with _layering_home(), _layering_catalogue(LAYERING_DATED_CARDS):
        entry = _layering_local_entry(LAYERING_SINGLE_PRICE, CACHE_READ_RATE, LAYERING_ABSENT)
        entry[LAYERING_SINGLE_PRICE]["verified"] = LAYERING_LOCAL_DATED_ENTRY_START
        _layering_store_local_record(entry)
        before_local = spendguard.price(LAYERING_MODEL, as_of=LAYERING_CATALOGUE_FIRST_VERIFIED)
        assert before_local[INPUT_RATE] == LAYERING_CATALOGUE_EARLIER_RATES[INPUT_RATE], before_local
        for day, rates, verified in (
                (LAYERING_LOCAL_DATED_ENTRY_START, LAYERING_CATALOGUE_EARLIER_RATES,
                 LAYERING_CATALOGUE_FIRST_VERIFIED),
                (LAYERING_CATALOGUE_RATES_VERIFIED, LAYERING_CATALOGUE_RATES,
                 LAYERING_CATALOGUE_RATES_VERIFIED)):
            card = spendguard.price(LAYERING_MODEL, as_of=day)
            assert card[INPUT_RATE] == LAYERING_LOCAL_RATES[INPUT_RATE], card
            assert card[CACHE_READ_RATE] == rates[CACHE_READ_RATE], card
            assert card[LAYERING_FIELD_PROVENANCE][CACHE_READ_RATE] == {
                "source": LAYERING_CATALOGUE_SOURCE, "verified": verified}, card


def test_undated_catalogue_rate_is_not_inherited_for_historical_date():
    with _layering_home(), _layering_catalogue(LAYERING_UNDATED_SINGLE_PRICE):
        _layering_store_local_record(_layering_local_entry(LAYERING_DATED_CARDS, CACHE_READ_RATE, LAYERING_ABSENT))
        catalogue = _layering_catalogue_card(LAYERING_CATALOGUE_RATES)
        assert model_catalog.price_for_date_from_record({LAYERING_SINGLE_PRICE: catalogue},
                                                        LAYERING_BEFORE_CATALOGUE_RATES_DAY) is None
        historical = spendguard.price(LAYERING_MODEL, as_of=LAYERING_BEFORE_CATALOGUE_RATES_DAY)
        assert historical[INPUT_RATE] == LAYERING_LOCAL_RATES[INPUT_RATE], historical
        assert historical.get(CACHE_READ_RATE) is None, historical
        assert spendguard.price(LAYERING_MODEL)[CACHE_READ_RATE] == LAYERING_CATALOGUE_RATES[CACHE_READ_RATE]


def test_undated_price_does_not_override_same_records_dated_reader_precedence():
    record = {
        LAYERING_SINGLE_PRICE: _layering_catalogue_card(LAYERING_CATALOGUE_RATES),
        LAYERING_DATED_CARDS: [{INPUT_RATE: LAYERING_LOCAL_RATES[INPUT_RATE],
                                "valid_from": LAYERING_CATALOGUE_RATES_VERIFIED}],
    }
    card = model_catalog.price_for_date_from_record(record)
    assert card[INPUT_RATE] == LAYERING_LOCAL_RATES[INPUT_RATE], card
    assert card.get(CACHE_READ_RATE) is None, card


def test_synced_dated_overlay_inherits_catalogue_rate_with_catalogue_provenance():
    floor = {"models": {LAYERING_MODEL: {
        "id": LAYERING_MODEL, "provider": LAYERING_PROVIDER,
        LAYERING_DATED_CARDS: [_layering_catalogue_card(
            LAYERING_CATALOGUE_RATES, verified=LAYERING_CATALOGUE_RATES_VERIFIED,
            valid_from=LAYERING_CATALOGUE_RATES_VERIFIED)]}}}
    synced = {"models": {LAYERING_MODEL: {
        "id": LAYERING_MODEL,
        LAYERING_DATED_CARDS: [{INPUT_RATE: LAYERING_LOCAL_RATES[INPUT_RATE],
                                "source": LAYERING_LOCAL_SOURCE, "verified": LAYERING_LOCAL_SINGLE_ENTRY_VERIFIED,
                                "valid_from": LAYERING_LOCAL_SINGLE_ENTRY_VERIFIED}]}}}
    record = model_catalog._merged_records(json.dumps(floor).encode(), json.dumps(synced).encode(), None)[LAYERING_MODEL]
    card = model_catalog.price_for_date_from_record(record, LAYERING_LOCAL_SINGLE_ENTRY_VERIFIED)
    assert card[INPUT_RATE] == LAYERING_LOCAL_RATES[INPUT_RATE], card
    assert card[CACHE_READ_RATE] == LAYERING_CATALOGUE_RATES[CACHE_READ_RATE], card
    assert card[LAYERING_FIELD_PROVENANCE][CACHE_READ_RATE] == {
        "source": LAYERING_CATALOGUE_SOURCE, "verified": LAYERING_CATALOGUE_RATES_VERIFIED}, card


def test_dated_local_card_without_one_catalogue_card_to_take_from_stays_as_written():
    local_card = {INPUT_RATE: LAYERING_LOCAL_RATES[INPUT_RATE], OUTPUT_RATE: LAYERING_LOCAL_RATES[OUTPUT_RATE],
                  "source": LAYERING_LOCAL_SOURCE, "verified": LAYERING_LOCAL_DATED_ENTRY_START,
                  "batch_state": {"state": "not_stated", "source": LAYERING_LOCAL_SOURCE,
                                  "verified": LAYERING_LOCAL_DATED_ENTRY_START}}
    # Two catalogue cards in force on the same days: neither is taken, and reading the catalogue does not fail.
    overlapping = [_layering_catalogue_card(rates, verified=start, valid_from=start)
                   for rates, start in ((LAYERING_CATALOGUE_EARLIER_RATES, LAYERING_CATALOGUE_FIRST_VERIFIED),
                                        (LAYERING_CATALOGUE_RATES, LAYERING_CATALOGUE_RATES_VERIFIED))]
    catalogue_record = {"id": LAYERING_MODEL, "provider": LAYERING_PROVIDER, "aliases": [],
                        LAYERING_DATED_CARDS: overlapping}
    with _layering_home(), model_catalog.catalog_source_override({"models": {LAYERING_MODEL: catalogue_record}}):
        dated_card = {**local_card, "valid_from": LAYERING_CATALOGUE_RATES_VERIFIED}
        _layering_store_local_record({LAYERING_DATED_CARDS: [dated_card]})
        actual_cards = model_catalog.model_record(LAYERING_MODEL)[LAYERING_DATED_CARDS]
        assert actual_cards == [dated_card], actual_cards
    # A card whose start is not a date string cannot be placed on any day: it is passed through untouched.
    with _layering_home(), _layering_catalogue(LAYERING_SINGLE_PRICE):
        undatable_card = {**local_card, "valid_from": LAYERING_TODAY.toordinal()}
        _layering_store_local_record({LAYERING_DATED_CARDS: [undatable_card]})
        assert model_catalog.model_record(LAYERING_MODEL)[LAYERING_DATED_CARDS] == [undatable_card]


if __name__ == "__main__":
    print(f"spendguard.__file__ = {spendguard.__file__}")
    layering_failures = []
    for layering_case in (
            test_price_command_entry_keeps_catalogue_cache_read_price_for_realtime_cost,
            test_price_command_entry_keeps_catalogue_batch_prices_for_batch_cost,
            test_saved_batch_price_without_vendor_basis_is_charged,
            test_shipped_card_requires_a_basis_for_every_batch_rate,
            test_price_command_entry_keeps_catalogue_cache_read_price_for_plan_usage_value,
            test_price_command_entry_that_sets_cache_read_price_still_wins,
            test_dated_local_entry_leaves_every_unset_or_null_price_field_to_the_catalogue,
            test_single_local_entry_leaves_every_unset_or_null_price_field_to_the_catalogue,
            test_inherited_rates_keep_each_catalogue_cards_provenance,
            test_single_price_field_merge_keeps_each_rates_provenance,
            test_single_local_price_uses_each_dated_catalogue_card_during_its_coverage,
            test_undated_catalogue_rate_is_not_inherited_for_historical_date,
            test_undated_price_does_not_override_same_records_dated_reader_precedence,
            test_synced_dated_overlay_inherits_catalogue_rate_with_catalogue_provenance,
            test_dated_local_card_without_one_catalogue_card_to_take_from_stays_as_written):
        try:
            layering_case()
        except Exception as layering_error:
            layering_failures.append(layering_case.__name__)
            layering_reason = (str(layering_error).splitlines() or [""])[0]
            print(f"[FAIL] {layering_case.__name__}: {type(layering_error).__name__}: {layering_reason}")
            for layering_detail in str(layering_error).splitlines()[1:]:
                print(f"       {layering_detail}")
        else:
            print(f"[PASS] {layering_case.__name__}")
    if layering_failures:
        raise SystemExit(f"local price entry field layering: {len(layering_failures)} FAILED")
    print("local price entry field layering: PASS")
