# Embedding batch output contract

The authoritative consumed-field schemas are `src/spendguard/generate/execution/embed_batch_row_schemas.json`; the collector and
its schema-generated boundary tests read those declarations. OpenAI's [Batch
guide](https://developers.openai.com/api/docs/guides/batch) shows `error: null`
on successful rows. This collector also accepts an absent `error` for backwards
compatibility. A final `EmbedCollectionVerdict` follows all API rows; CLI and MCP
return that same verdict after streaming the rows to staging.

The checked-in `tests/fixtures/synthetic_embed_batch_output.jsonl` is synthetic; it is not a vendor recording. The offline test also accepts a real, previously recorded OpenAI Batch output at `SPENDGUARD_RECORDED_EMBED_BATCH_OUTPUT`. Both files go through the same row-by-row collector assertions; the synthetic fixture additionally exercises errors and malformed rows that a successful vendor batch may not contain. The test makes no live calls.

To record a vendor output, first prepare a JSONL request file containing one `/v1/embeddings` request per line with unique `custom_id` values. Set `REQUEST_JSONL`, `EMBED_MODEL`, `BATCH_CAP` (the approved dollar cap), `BATCH_INTENT`, and `RECORDED_OUTPUT` in the environment. Configure OpenAI credentials and the spendguard gate for this worktree, then verify `./.venv.nosync/bin/spendguard doctor` reports `ENFORCING HERE: YES`. Run these as separate commands and review the estimate before submitting:

```sh
./.venv.nosync/bin/python -c 'import os, spendguard; spendguard.require(); from spendguard.generate.execution.submit import guarded_submit; guarded_submit(os.environ["REQUEST_JSONL"], model=os.environ["EMBED_MODEL"], cap_dollars=float(os.environ["BATCH_CAP"]), endpoint="/v1/embeddings", intent=os.environ["BATCH_INTENT"], submit=False)'
./.venv.nosync/bin/python -c 'import os, spendguard; spendguard.require(); from spendguard.generate.execution.submit import guarded_submit; print("BATCH_ID=", guarded_submit(os.environ["REQUEST_JSONL"], model=os.environ["EMBED_MODEL"], cap_dollars=float(os.environ["BATCH_CAP"]), endpoint="/v1/embeddings", intent=os.environ["BATCH_INTENT"], submit=True))'
```

The second command makes a paid preflight request and submits the batch. Save its returned batch ID as `BATCH_ID`; after the batch completes, download the original vendor JSONL without transforming it:

```sh
./.venv.nosync/bin/python -c 'import os, spendguard; spendguard.require(); from openai import OpenAI; client = OpenAI(); batch = client.batches.retrieve(os.environ["BATCH_ID"]); assert batch.status == "completed" and batch.output_file_id, (batch.status, batch.errors); client.files.content(batch.output_file_id).write_to_file(os.environ["RECORDED_OUTPUT"])'
SPENDGUARD_RECORDED_EMBED_BATCH_OUTPUT="$RECORDED_OUTPUT" ./.venv.nosync/bin/python tests/test_collect_embed_batch.py
```

Retain only output appropriate for local test use; do not commit sensitive inputs or output.
