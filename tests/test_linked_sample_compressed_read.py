"""Linked sample must decode complete retained text before producing previews."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-linked-sample-")
import contextlib
import sqlite3
from spendguard import callio
from spendguard.content_compression import compress_retained_text

PREVIEW_PROMPT = 80
PREVIEW_CONTEXT = 90
BODY = "retained evidence " * 100
connection = sqlite3.connect(":memory:")
connection.execute("CREATE TABLE call_io(intent,model,conv_id,prompt,output,context,ts)")
connection.execute("INSERT INTO call_io VALUES (?,?,?,?,?,?,?)", ("intent", "model", "conversation", *(compress_retained_text(BODY),) * 3, "time"))
@contextlib.contextmanager
def linked_sample_test_connection(*args):
    yield connection
callio.config.ledger_op = linked_sample_test_connection
row = callio.linked_sample()[0]
assert row[3:] == (BODY[:PREVIEW_PROMPT], BODY[:PREVIEW_PROMPT], BODY[:PREVIEW_CONTEXT]), row
print("OK linked compressed previews")
