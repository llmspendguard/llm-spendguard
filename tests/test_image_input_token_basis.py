"""Published and measured image rules must identify their evidence."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-image-input-token-basis-")

from spendguard.analyze.cost_estimation import content_tokens


def test_image_basis_measured_points_and_cap():
    accessor = content_tokens.image_input_tokens_with_basis
    points = [(1486, 818, 1223), (512, 512, 257), (1024, 1024, 1025), (2000, 400, 820)]
    for width, height, expected in points:
        tokens, basis, source = accessor(provider="openai", model="gpt-6-luna", detail="original", width=width, height=height)
        assert (tokens, basis) == (expected, "measured")
        assert source
    assert accessor(provider="openai", model="gpt-6-luna", detail="original", width=32000, height=32000) is None
    assert accessor(provider="openai", model="gpt-6-luna", detail="high", width=512, height=512) is None


def test_image_basis_unknown_and_published():
    accessor = content_tokens.image_input_tokens_with_basis
    assert accessor(provider="typesafe", model="jev-1.16.0", detail="high", width=512, height=512) is None
    assert accessor(provider="openai", model="unlisted-model", detail="high", width=512, height=512) is None
    tokens, basis, source = accessor(provider="openai", model="gpt-4o", detail="low", width=512, height=512)
    assert (tokens, basis) == (85, "published")
    assert source.startswith("https://")


def test_image_rules_do_not_inherit_pricing_aliases():
    accessor = content_tokens.image_input_tokens_with_basis
    for provider, model in [("openai", "gpt-4o-latest"), ("openai", "gpt-4o-codex"),
                            ("anthropic", "claude-haiku-4-5-latest")]:
        assert accessor(provider=provider, model=model, detail="auto", width=512, height=512) is None


def test_anthropic_published_patch_tiers_and_resize():
    accessor = content_tokens.image_input_tokens_with_basis
    source = "https://platform.claude.com/docs/en/build-with-claude/vision"
    for model, dimensions, expected in [
        ("claude-haiku-4-5", (200, 200), 64),
        ("claude-haiku-4-5", (1000, 1000), 1296),
        ("claude-haiku-4-5", (1920, 1080), 1560),
        ("claude-haiku-4-5", (2000, 1500), 1564),
        ("claude-haiku-4-5", (1075, 1520), 1551),
        ("claude-opus-4-7", (3840, 2160), 4784),
        ("claude-opus-4-6", (3840, 2160), 1560),
    ]:
        assert accessor(provider="anthropic", model=model, detail="auto", width=dimensions[0], height=dimensions[1]) == (expected, "published", source)
    assert accessor(provider="anthropic", model="claude-unknown", detail="auto", width=1000, height=1000) is None
    assert accessor(provider="anthropic", model="claude-haiku-4-5", detail="high", width=1000, height=1000) is None


def test_openai_vision_guide_sizing_table_detail_coverage():
    # https://developers.openai.com/api/docs/guides/images-vision, model sizing table.
    four_details = ("low", "high", "original", "auto")
    three_details = ("low", "high", "auto")
    table = {
        "gpt-6-astra": four_details,
        "gpt-5.6-sol": four_details,
        "gpt-5.6-terra": four_details,
        "gpt-5.6-luna": four_details,
        "gpt-5.5": four_details,
        "gpt-5.4": four_details,
        "gpt-5.4-mini": four_details,
        "gpt-5.4-nano": four_details,
        "gpt-5.2": three_details,
        "gpt-4.1-mini": three_details,
        "gpt-5.1": three_details,
        "gpt-4.1": three_details,
        "gpt-4o": three_details,
        "gpt-4o-mini": three_details,
    }
    accessor = content_tokens.image_input_tokens_with_basis
    for model, details in table.items():
        for detail in details:
            result = accessor(provider="openai", model=model, detail=detail, width=512, height=512)
            assert result is not None, (model, detail)
            assert result[1] == "published" and result[2].endswith("/guides/images-vision")
    assert accessor(provider="openai", model="gpt-5.5", detail="low", width=2048, height=2048)[0] == 308


if __name__ == "__main__":
    test_image_basis_measured_points_and_cap()
    test_image_basis_unknown_and_published()
    test_image_rules_do_not_inherit_pricing_aliases()
    test_anthropic_published_patch_tiers_and_resize()
    test_openai_vision_guide_sizing_table_detail_coverage()
