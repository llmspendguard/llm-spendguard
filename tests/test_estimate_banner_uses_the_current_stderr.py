"""The estimate-only banner goes to the stderr in place when it is printed, not the one at import."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-estimate-banner-stream-")

import importlib  # noqa: E402
import io  # noqa: E402
import sys  # noqa: E402
from unittest.mock import patch  # noqa: E402

from spendguard.interface import ui  # noqa: E402


def test_banner_survives_a_closed_import_time_stderr():
    import_time_stream = io.StringIO()
    try:
        with patch.object(sys, "stderr", import_time_stream):
            importlib.reload(ui)
        import_time_stream.close()
        current_stream = io.StringIO()
        with patch.object(sys, "stderr", current_stream):
            ui.estimate_only()
        assert "ESTIMATE ONLY" in current_stream.getvalue()
        chosen_stream = io.StringIO()
        ui.estimate_only(file=chosen_stream)
        assert "ESTIMATE ONLY" in chosen_stream.getvalue()
    finally:
        importlib.reload(ui)


if __name__ == "__main__":
    test_banner_survives_a_closed_import_time_stderr()
