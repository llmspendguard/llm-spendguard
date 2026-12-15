"""Regression proofs for durable, idempotent queue collection claims."""
import datetime
import json
import multiprocessing
import os
import tempfile

from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-claims-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
from _queue_gated_fixture import install_queue_fixture_gates  # noqa: E402
from spendguard import lane_queue as queue  # noqa: E402
from spendguard.manage.token_operations.lane_queue_collection import collect_queue_manifest_results  # noqa: E402
install_queue_fixture_gates(queue)


def roundtrip_queue_manifest_file(entries):
    with tempfile.TemporaryFile(mode="w+") as manifest:
        json.dump(entries, manifest)
        manifest.seek(0)
        return json.load(manifest)


def queue_claim_concurrent_ack(handle, start):
    start.wait()
    queue.acknowledge_collected_results([handle])


def queue_claim_json_child(serialized):
    queue.acknowledge_collected_results([json.loads(serialized)])


def prove_bare_queue_id_refused_without_data_loss():
    handle = queue.enqueue("bare-id-refusal", "task")
    row_id = int(handle)
    leased = queue.lease(1, row_ids=[row_id])[0]
    assert leased["id"] == row_id
    assert queue.settle(leased["id"], {"text": "retained result"})
    response = queue.acknowledge_collected_results([row_id])
    assert response[0]["reason"] == "claim_token_required"
    assert queue.row_results([row_id])[row_id]["result"]["text"] == "retained result"


def prove_queue_claim_json_process_roundtrip():
    claim = queue.enqueue_queue_claims("json-process-claim", ["task"])[0]
    assert type(claim) is dict and set(claim) == {"id", "claim_token"}
    assert type(claim["id"]) is int and type(claim["claim_token"]) is str
    leased = queue.lease(1, row_ids=[claim["id"]])[0]
    assert leased["id"] == claim["id"]
    assert queue.settle(leased["id"], {"text": "result"})
    child = multiprocessing.get_context("spawn").Process(target=queue_claim_json_child, args=(json.dumps(claim),))
    child.start()
    child.join()
    assert child.exitcode == 0
    with queue._queue_op() as connection:
        assert not connection.execute("SELECT id FROM lane_queue WHERE id=?", (claim["id"],)).fetchone()
        assert connection.execute("SELECT id FROM lane_queue_outcome WHERE id=?", (claim["id"],)).fetchone()


def prove_queue_claim_retry():
    a = queue.enqueue_queue_claims("claim-retry", ["task"])[0]
    b = queue.enqueue_queue_claims("claim-retry", ["task"])[0]
    assert a["id"] == b["id"] and a["claim_token"] != b["claim_token"]
    leased = queue.lease(1, row_ids=[a["id"]])[0]
    assert leased["id"] == a["id"]
    assert queue.settle(leased["id"], {"text": "result"})
    queue.acknowledge_collected_results([a])
    queue.acknowledge_collected_results([a])
    assert queue.row_results([b["id"]])[b["id"]]["result"]["text"] == "result"
    with queue._queue_op() as conn:
        assert not conn.execute("SELECT id FROM lane_queue_outcome WHERE id=?", (a["id"],)).fetchone()
    queue.acknowledge_collected_results([b])
    with queue._queue_op() as conn:
        assert not conn.execute("SELECT id FROM lane_queue WHERE id=?", (a["id"],)).fetchone()
        assert conn.execute("SELECT count(*) FROM lane_queue_outcome WHERE id=?", (a["id"],)).fetchone()[0] == 1
    assert queue.acknowledge_collected_results([a])[0]["reason"] == "acknowledged"
    assert queue.acknowledge_collected_results([b])[0]["reason"] == "acknowledged"


def prove_queue_plain_and_claim_submissions_retain_result():
    for order in ("plain_first", "claim_first", "plain_after_finish"):
        intent = "mixed-submitter-" + order
        if order == "plain_first":
            row_id = queue.enqueue(intent, "task")
            claim = queue.enqueue_queue_claims(intent, ["task"])[0]
        else:
            claim = queue.enqueue_queue_claims(intent, ["task"])[0]
            if order == "plain_after_finish":
                leased = queue.lease(1, row_ids=[claim["id"]])[0]
                assert queue.settle(leased["id"], {"text": "retained"})
            row_id = queue.enqueue(intent, "task")
        assert row_id == claim["id"]
        with queue._queue_op() as connection:
            assert connection.execute("SELECT has_plain_submitter FROM lane_queue WHERE id=?", (row_id,)).fetchone()[0] == 1
        if order != "plain_after_finish":
            leased = queue.lease(1, row_ids=[row_id])[0]
            assert queue.settle(leased["id"], {"text": "retained"})
        assert queue.row_results([row_id])[row_id]["result"]["text"] == "retained"
        assert queue.acknowledge_collected_results([claim])[0]["reason"] == "acknowledged"
        assert queue.row_results([row_id])[row_id]["result"]["text"] == "retained"


def prove_queue_legacy_claim_retention():
    a = queue.enqueue_queue_claims("legacy-claims", ["task"])[0]
    with queue._queue_op() as conn:
        conn.execute("UPDATE lane_queue SET claim_tokens=NULL WHERE id=?", (a["id"],))
        conn.commit()
    b = queue.enqueue_queue_claims("legacy-claims", ["task"])[0]
    assert a["id"] == b["id"]
    with queue._queue_op() as conn:
        storage = json.loads(conn.execute("SELECT claim_tokens FROM lane_queue WHERE id=?", (a["id"],)).fetchone()[0])
        assert storage["legacy"] and b["claim_token"] in storage["tokens"]
    leased = queue.lease(1, row_ids=[a["id"]])[0]
    assert leased["id"] == a["id"]
    assert queue.settle(leased["id"], {"text": "result"})
    queue.acknowledge_collected_results([a, b, a])
    assert a["id"] in queue.row_results([a["id"]])
    clock = queue._utcnow
    queue._utcnow = lambda: clock() + datetime.timedelta(days=2)
    try:
        queue.purge(retain_days=1)
        assert a["id"] not in queue.row_results([a["id"]])
    finally:
        queue._utcnow = clock


def prove_queue_foreign_claim_refusal():
    a = queue.enqueue_queue_claims("foreign-claim-a", ["task"])[0]
    b = queue.enqueue_queue_claims("foreign-claim-b", ["task"])[0]
    leased = queue.lease(1, row_ids=[a["id"]])[0]
    assert leased["id"] == a["id"]
    assert queue.settle(leased["id"], {"text": "result"})
    with queue._queue_op() as conn:
        before = conn.execute("SELECT * FROM lane_queue WHERE id=?", (a["id"],)).fetchone()
    result = queue.acknowledge_collected_results(a["id"], b["claim_token"])
    assert result[0]["reason"] == "foreign_claim_token"
    with queue._queue_op() as conn:
        assert conn.execute("SELECT * FROM lane_queue WHERE id=?", (a["id"],)).fetchone() == before
        assert not conn.execute("SELECT id FROM lane_queue_outcome WHERE id=?", (a["id"],)).fetchone()
    assert a["id"] in queue.row_results([a["id"]])
    queue.acknowledge_collected_results([a])
    assert queue.acknowledge_collected_results(a["id"], b["claim_token"])[0]["reason"] == "foreign_claim_token"


def prove_queue_legacy_manifest_collection():
    ids = queue.enqueue_many("legacy-manifest", ["first", "second"])
    manifest = roundtrip_queue_manifest_file(ids)
    for row in queue.lease(len(ids), row_ids=ids):
        assert queue.settle(row["id"], {"text": row["task"]})
    results = collect_queue_manifest_results(queue, manifest)
    assert {results[row_id]["result"]["text"] for row_id in ids} == {"first", "second"}
    assert set(queue.row_results(ids)) == set(ids)
    with queue._queue_op() as connection:
        assert all(not connection.execute("SELECT id FROM lane_queue_outcome WHERE id=?", (row_id,)).fetchone()
                   for row_id in ids)
    clock = queue._utcnow
    queue._utcnow = lambda: clock() + datetime.timedelta(days=2)
    try:
        queue.purge(retain_days=1)
        assert not queue.row_results(ids)
    finally:
        queue._utcnow = clock


def prove_queue_claim_manifest_collection():
    claims = queue.enqueue_queue_claims("claim-manifest", ["first", "second"])
    manifest = roundtrip_queue_manifest_file(claims)
    ids = [claim["id"] for claim in claims]
    for row in queue.lease(len(ids), row_ids=ids):
        assert queue.settle(row["id"], {"text": row["task"]})
    results = collect_queue_manifest_results(queue, manifest)
    assert {results[row_id]["result"]["text"] for row_id in ids} == {"first", "second"}
    assert not queue.row_results(ids)
    with queue._queue_op() as connection:
        assert all(connection.execute("SELECT id FROM lane_queue_outcome WHERE id=?", (row_id,)).fetchone()
                   for row_id in ids)


def prove_queue_concurrent_claims():
    a = queue.enqueue_queue_claims("concurrent-claims", ["task"])[0]
    b = queue.enqueue_queue_claims("concurrent-claims", ["task"])[0]
    assert a["claim_token"] != b["claim_token"]
    leased = queue.lease(1, row_ids=[a["id"]])[0]
    assert leased["id"] == a["id"]
    assert queue.settle(leased["id"], {"text": "result"})
    start = multiprocessing.Event()
    workers = [multiprocessing.Process(target=queue_claim_concurrent_ack, args=(claim, start)) for claim in (a, b)]
    for worker in workers:
        worker.start()
    start.set()
    for worker in workers:
        worker.join()
        assert worker.exitcode == 0
    with queue._queue_op() as conn:
        assert not conn.execute("SELECT id FROM lane_queue WHERE id=?", (a["id"],)).fetchone()
        assert conn.execute("SELECT count(*) FROM lane_queue_outcome WHERE id=?", (a["id"],)).fetchone()[0] == 1


if __name__ == "__main__":
    import sys
    proofs = [sys.argv[1]] if len(sys.argv) > 1 else [
        "prove_bare_queue_id_refused_without_data_loss", "prove_queue_claim_retry", "prove_queue_legacy_claim_retention",
        "prove_queue_foreign_claim_refusal", "prove_queue_concurrent_claims", "prove_queue_claim_json_process_roundtrip",
        "prove_queue_legacy_manifest_collection", "prove_queue_claim_manifest_collection",
        "prove_queue_plain_and_claim_submissions_retain_result"]
    for proof in proofs:
        globals()[proof]()
        print("OK", proof)
