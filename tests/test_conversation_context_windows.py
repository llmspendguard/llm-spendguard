"""Batch conversation windows retain the historical output without retaining transcripts."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-context-windows-")

import json
import os
import tracemalloc
from unittest.mock import patch
from spendguard.analyze.learning import conv


def _reference_conversation_context_windows(paths, run_ids, turns, maxchars):
    out = {}
    fmt = lambda chunk: "\n".join(f"[{r}] {t}" for r, t in chunk)[-maxchars:]
    for path, lines in paths.items():
        seq, hits = [], {}
        for line in lines:
            try:
                obj = json.loads(line)
            except Exception:
                continue
            txt = conv._text_of(obj)
            if not txt:
                continue
            seq.append((obj.get("type") or (obj.get("message") or {}).get("role") or "?", " ".join(txt.split())))
            for bid in set(conv._BID.findall(txt)):
                if bid in run_ids and bid not in hits and bid not in out:
                    hits[bid] = len(seq) - 1
        for bid, h in hits.items():
            out[bid] = {"conv": os.path.splitext(os.path.basename(path))[0],
                        "before": fmt(seq[max(0, h - turns):h]), "at": seq[h][1][:300],
                        "after": fmt(seq[h + 1:h + 1 + turns])[:maxchars]}
    return out


def test_conversation_context_window_equivalence():
    first = "batch_" + "a" * 24
    second = "batch_" + "b" * 24
    many_ids = {"batch_" + format(number, "024x") for number in range(40)}
    run_ids = {first, second} | many_ids
    paths = {
        "one.jsonl": [json.dumps({"type": "user", "message": {"content": text}}) for text in
                      ["intro  text" * 1000, first + " " + second, "middle\ntext" * 1000, first, "end"]] + ["{bad"],
        "two.jsonl": [json.dumps({"message": {"role": "assistant", "content": second}})] +
                     [json.dumps({"message": {"content": bid}}) for bid in sorted(many_ids)],
    }
    for turns in (-2, 0, 1, 2, 10):
        for maxchars in (-5, 0, 5, 3500):
            with patch.object(conv, "build_conversation_event_index", return_value=(dict.fromkeys(paths), None)), \
                 patch.object(conv, "_run_ids", return_value=run_ids), \
                 patch.object(conv, "_stream_transcript_jsonl_lines", side_effect=lambda path: iter(paths[path])):
                actual = conv.batch_contexts(turns=turns, maxchars=maxchars)
            assert actual == _reference_conversation_context_windows(paths, run_ids, turns, maxchars)


def test_conversation_context_window_memory_does_not_scale_with_transcript():
    row_count = 4096
    payload_size = 4096
    path = "stream.jsonl"
    batch_id = "batch_" + "c" * 24
    first_row = json.dumps({"type": "user", "message": {"content": batch_id}})
    row = json.dumps({"type": "user", "message": {"content": "x" * payload_size}})
    with patch.object(conv, "build_conversation_event_index", return_value=({path: {}}, None)), \
         patch.object(conv, "_run_ids", return_value={batch_id}), \
         patch.object(conv, "_stream_transcript_jsonl_lines",
                      side_effect=lambda _: iter([first_row] + [row] * row_count)):
        tracemalloc.start()
        try:
            assert batch_id in conv.batch_contexts()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert peak < row_count * payload_size // 2, peak


if __name__ == "__main__":
    test_conversation_context_window_equivalence()
    test_conversation_context_window_memory_does_not_scale_with_transcript()
