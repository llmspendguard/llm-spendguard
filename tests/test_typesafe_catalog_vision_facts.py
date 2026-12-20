"""TypeSafe published model and image facts remain available in the catalogue."""
import datetime

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard import model_catalog  # noqa: E402


def test_typesafe_catalog_vision_facts():
    document = model_catalog.catalog_seed_document()
    records = document["models"]
    model = records["jev-1.16.0"]
    assert "jev-preview" in model["aliases"]
    assert "jev-preview" not in records["jev-1.14.0"]["aliases"]
    assert model["capabilities"]["released"] == "2026-12-16"
    assert model["capabilities"]["ltsafe_support_until"] == "2028-12-16"
    assert model["context_window"]["value"] == 64000
    assert model["capabilities"]["question_context_tokens"] == 32000
    assert model["capabilities"]["long_context"]["value"] == 262000
    assert model_catalog.price_for_date_from_record(model, "2026-12-31")["in_"] == 0.021
    assert model_catalog.price_for_date_from_record(model, "2027-01-01")["in_"] == 0.042
    assert model_catalog.price_for_date_from_record(model, "2027-01-01")["out"] == 0
    for name in ("jev-1.13.0", "jev-1.14.0", "jev-1.16.0"):
        record = records[name]
        assert record["vision"] is True
        limits = record["capabilities"]["image_input"]
        assert limits["formats"] == ["PNG", "JPEG"]
        assert limits["header"] == {"TypeSafe-Danger-Zone-Images": "true"}
        assert limits["max_image_bytes"] == 16 * 1024 * 1024
        assert limits["min_side_px"] == 280 and limits["max_side_px"] == 1568
        assert limits["min_pixels"] == 78400 and limits["max_pixels"] == 2458624
        assert limits["max_body_bytes"] == 32 * 1024 * 1024
        assert limits["token_rule_basis"] is None
        assert limits["source"]


def test_typesafe_price_timestamp_uses_utc_day():
    model = model_catalog.catalog_seed_document()["models"]["jev-1.16.0"]
    standard_rate = model["price"]["in_"]
    introductory_rate = model["price_intervals"][0]["in_"]
    cases = (
        ("2026-12-31T23:30:00-08:00", standard_rate),
        ("2026-12-31T23:59:59Z", introductory_rate),
        (datetime.datetime.fromisoformat("2026-12-31T23:30:00-08:00"), standard_rate),
        (datetime.datetime.fromisoformat("2026-12-31T23:59:59"), introductory_rate),
    )
    for timestamp, expected in cases:
        assert model_catalog.price_for_date_from_record(model, timestamp)["in_"] == expected


if __name__ == "__main__":
    test_typesafe_catalog_vision_facts()
    test_typesafe_price_timestamp_uses_utc_day()
