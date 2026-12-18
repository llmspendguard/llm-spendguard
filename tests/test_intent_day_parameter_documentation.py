"""Keep the day-only reader's published parameter contract accurate."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-intent-day-parameter-documentation-")

from spendguard.interface.capability_registry import CAPABILITIES


LEDGER_CAPABILITY = "ledger_read"
DAY_READER_REFERENCE = "spendguard.ledger_read:read_intent_day_token_costs"
DAY_PARAMETER = "since_day"
DAY_PARAMETER_HELP = "Calendar-date string (YYYY-MM-DD) or legacy empty string."


def assert_intent_day_parameter_help(help_text):
    assert help_text == DAY_PARAMETER_HELP, help_text


def run_intent_day_documentation_guard():
    capability = next(item for item in CAPABILITIES if item.semantic_id == LEDGER_CAPABILITY)
    variant = next(item for item in capability.variants if item.reference == DAY_READER_REFERENCE)
    parameter = next(item for item in variant.parameters if item.name == DAY_PARAMETER)
    assert_intent_day_parameter_help(parameter.help)
    print("Intent day parameter documentation guard: pass")


if __name__ == "__main__":
    run_intent_day_documentation_guard()
