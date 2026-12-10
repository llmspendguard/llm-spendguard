"""Freeze and inspect the exact request bytes sent during batch submission."""
import hashlib
import json
import os
import tempfile
import traceback

from .submission_recovery import SUBMISSION_DIGEST_READ_BYTES


def snapshot_submission_content(jsonl_path):
    """Freeze the request bytes and hash exactly the snapshot sent to the vendor."""
    snapshot = tempfile.TemporaryFile()
    digest = hashlib.sha256()
    try:
        with open(jsonl_path, "rb") as source:
            source_stat = os.fstat(source.fileno())
            for chunk in iter(lambda: source.read(SUBMISSION_DIGEST_READ_BYTES), b""):
                digest.update(chunk)
                snapshot.write(chunk)
            if os.fstat(source.fileno()) != source_stat:
                raise RuntimeError("REFUSED: request file changed while preparing submission")
        snapshot.seek(0)
        return snapshot, source_stat, digest.hexdigest()
    except BaseException:
        snapshot.close()
        raise


def read_submission_preflight(snapshot, deadline_at, logger, deadline_error):
    """Read the first request and always rewind the immutable upload."""
    try:
        for line in snapshot:
            if line.strip():
                return json.loads(line)
    except Exception as exc:
        if deadline_at is not None:
            logger.exception("Batch admission preflight input failed")
            raise deadline_error(
                f"REFUSED: preflight input failed: {exc!r}\n{traceback.format_exc()}") from exc
    finally:
        snapshot.seek(0)
    return None


def run_reserved_submission_preflight(snapshot, deadline_at, endpoint, estimate, read_first, options, invoke):
    """Validate the first request after acquiring its exclusive reservation."""
    first = read_first(snapshot, deadline_at)
    if first is None:
        return
    options(deadline_at, "preflight")
    result = invoke("openai", first, endpoint, **(
        {"deadline_at": deadline_at} if deadline_at is not None else {}))
    if not result["ok"]:
        raise RuntimeError(
            f"PRE-FLIGHT FAILED — NOT submitting {estimate['requests']:,} requests and NOT booking the estimate. "
            f"First request rejected by {endpoint}: {result['error']}{result.get('hint', '')}  "
            f"(set preflight=False to bypass deliberately).")
