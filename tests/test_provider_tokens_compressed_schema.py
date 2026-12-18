"""Legacy compressed empty schemas remain eligible for token calibration."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-schema-calibration-")
import base64
import contextlib
import sqlite3
import zlib
from spendguard.analyze.cost_estimation import provider_tokens
from spendguard.store.call_corpus.content_compression import COMPRESSED_TEXT_PREFIX

connection = sqlite3.connect(":memory:")
connection.execute("CREATE TABLE call_io(provider,system,prompt,in_tok,truncated,req_schema,req_schema_empty)")
legacy_empty = COMPRESSED_TEXT_PREFIX + base64.b64encode(zlib.compress(b'""')).decode("ascii")
connection.execute("INSERT INTO call_io VALUES (?,?,?,?,?,?,?)", ("provider", "", "prompt", 10, 0, legacy_empty, None))
@contextlib.contextmanager
def calibration_test_connection(*args):
    yield connection
class CalibrationTestEncoder:
    def encode(self, text):
        return list(text)
provider_tokens.config.ledger_op = calibration_test_connection
provider_tokens._o200k_encoder = CalibrationTestEncoder
provider_tokens._estimate_choice_cost = lambda *args: 0
result = provider_tokens.calibrate(store=False)
assert result["used"] == 1, result
print("OK compressed empty schema included")
