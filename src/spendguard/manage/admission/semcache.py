"""Semantic response cache (opt-in) — serve duplicate / near-duplicate prompts from a local store,
avoiding the LLM call entirely. The one lever here that REDUCES spend rather than just measuring it.

Two tiers, cheapest/safest first (borrowed from GPTCache/Portkey, re-implemented — not a hard dep):
  EXACT     prompt-hash match — zero risk, free; huge on repetitive batch workloads (same concept
            re-typed across chunks).
  SEMANTIC  embedding cosine ≥ threshold — opt-in, conservative (high threshold); catches near-dupes.
            Each miss embeds once (text-embedding-3-small, cheap, gate-metered); a HIT avoids the costly
            generation. Only worth it when duplicates are common — measure with `spendguard cache-stats`.

Wrap your call (no auto-hijack of the gate — explicit + safe):
    out = semcache.cached_call(lambda p: client_call(p), prompt, model, threshold=0.0)
threshold=0.0 → exact-only (default, zero risk). >0 → also semantic. Returns the (possibly cached) text.
"""

from ...capability_cli_parsing import add_registered_cli_argument
import sqlite3, struct, hashlib, threading, datetime
from ... import config
from ...store.configuration import new_fork_reset_ledger_state
from spendguard.store.money_ledger.ledger_write_decorators import best_effort_ledger_function
from ...schema_indexes import ensure_ordered_index_coverage, table_index_coverages

_lock = new_fork_reset_ledger_state(globals(), "_lock", threading.RLock)
_stats = {"exact": 0, "semantic": 0, "miss": 0, "saved": 0.0}
_SEMCACHE_UNIQUE_REPAIR_SAVEPOINT = "semcache_unique_key_repair"
_SEMCACHE_UNIQUE_KEY_COLUMNS = ("model", "prompt_hash")


def _ensure_semcache_schema(c):
    """Create the semcache table + its UNIQUE (model, prompt_hash) index (migrating a legacy dup-carrying db).
    Operation-scoped connections check metadata before attempting the one-time repair."""
    c.execute("""CREATE TABLE IF NOT EXISTS semcache(
        id TEXT PRIMARY KEY, ts TEXT, model TEXT, prompt_hash TEXT, prompt TEXT,
        output TEXT, emb BLOB)""")
    # UNIQUE, NOT JUST INDEXED. put() deletes-then-inserts on (model, prompt_hash), which fixes the duplicate rows a
    # random-uuid PRIMARY KEY used to allow — but only for writes through put(). The SCHEMA is what makes it
    # impossible: without a UNIQUE constraint, any other writer can still create a second row for the same key, and
    # get()'s `LIMIT 1` with no ORDER BY would serve an arbitrary one, so a re-cached prompt could keep returning the
    # OLD output indefinitely. A discipline in one function is not an invariant.
    # Partial indexes do not enforce the key for the whole cache. Inspect physical
    # table coverage rather than trusting a globally named index (which can be squatted).
    whole_unique_indexes = {
        row[1] for row in c.execute("PRAGMA index_list(semcache)").fetchall()
        if row[2] and not row[4]
    }
    if any(columns == _SEMCACHE_UNIQUE_KEY_COLUMNS and unique and name in whole_unique_indexes
           for columns, unique, name in table_index_coverages(c, "semcache")):
        return
    _repair_semcache_unique_key(c)
    c.commit()


def _repair_semcache_unique_key(connection):
    """Make ``(model, prompt_hash)`` unique, keeping one deterministic cache entry per key."""
    key_columns = _SEMCACHE_UNIQUE_KEY_COLUMNS
    connection.execute(f"SAVEPOINT {_SEMCACHE_UNIQUE_REPAIR_SAVEPOINT}")
    try:
        duplicate_keys = connection.execute(
            "SELECT model,prompt_hash FROM semcache GROUP BY model,prompt_hash HAVING COUNT(*)>1"
        ).fetchall()
        for model, prompt_hash in duplicate_keys:
            candidates = connection.execute(
                "SELECT id,ts FROM semcache WHERE model IS ? AND prompt_hash IS ? "
                "ORDER BY ts IS NULL ASC,ts DESC,id DESC",
                (model, prompt_hash),
            ).fetchall()
            # ``id`` is the table's non-null PRIMARY KEY, so descending id deterministically selects one of
            # multiple equally recent, interchangeable cache entries without relying on physical row order.
            survivor_id = candidates[0][0]
            connection.execute(
                "DELETE FROM semcache WHERE model IS ? AND prompt_hash IS ? AND id<>?",
                (model, prompt_hash, survivor_id),
            )
        if connection.execute(
            "SELECT 1 FROM semcache GROUP BY model,prompt_hash HAVING COUNT(*)>1 LIMIT 1"
        ).fetchone():
            raise sqlite3.IntegrityError("semcache duplicate repair left duplicate keys")
        unique_name = ensure_ordered_index_coverage(
            connection, "semcache", key_columns, unique=True
        )
        for columns, is_unique, index_name in table_index_coverages(connection, "semcache"):
            if columns == key_columns and not is_unique and index_name != unique_name:
                connection.execute(f'DROP INDEX "{index_name}"')
        connection.execute(f"RELEASE SAVEPOINT {_SEMCACHE_UNIQUE_REPAIR_SAVEPOINT}")
    except Exception:
        connection.execute(f"ROLLBACK TO SAVEPOINT {_SEMCACHE_UNIQUE_REPAIR_SAVEPOINT}")
        connection.execute(f"RELEASE SAVEPOINT {_SEMCACHE_UNIQUE_REPAIR_SAVEPOINT}")
        raise


def _semcache_db():
    """The semcache table, on the shared pooled ledger connection (config.pooled_ledger_conn, keyed 'semcache') —
    reused, tuned, fork-safe. The module's `_lock` still serializes the read-modify-write sites."""
    return config.pooled_ledger_conn("semcache", _ensure_semcache_schema)


def _hash(s):
    return hashlib.sha256((s or "").encode("utf-8", "ignore")).hexdigest()[:32]


def _pack(vec):
    return struct.pack(f"{len(vec)}f", *vec)


def _unpack(b):
    if not b:
        return None
    try:
        return list(struct.unpack(f"{len(b)//4}f", b))
    except (struct.error, TypeError):
        # A truncated/corrupt emb blob (length not a clean multiple of 4) must not crash the WHOLE semantic
        # lookup — get() skips a None vector (len mismatch), so one bad row is simply ignored, not fatal.
        return None


_SEMCACHE_EMBED_MODEL = "text-embedding-3-small"   # pinned so a cache key stays STABLE across runs (changing it re-keys)


def _embed(text):
    """The semantic-cache key vector via the ONE embedding home (adapters.embed) — gated as META (spend on the meta
    ledger + cap, caged), and fed the WHOLE text: adapters.embed marks an oversized item FAILED (a named gap), it never
    truncates. text[:8000] here would have keyed two different long prompts to the SAME cache entry — a wrong-hit. Returns
    a vector, or None (a failed/oversized item or any error) → the caller treats None as a cache MISS (graceful)."""
    try:
        from ... import adapters, calls
        with calls.context(intent="spendguard:semcache"):
            r = adapters.embed([text], model=_SEMCACHE_EMBED_MODEL)
        return (r.get("vectors") or [None])[0]
    except Exception as e:
        from . import gate as _g
        if _g.is_deliberate_stop(e):
            raise                              # a spend refusal HALTS — never downgraded to a silent cache miss
        return None


def _cos(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return (dot / (na * nb)) if na and nb else 0.0


# The any-model cache scope. A row stored under this sentinel is model-agnostic (a deterministic transform, an
# embedding), so a READ for any concrete model must also match it — the tolerance dedup_jsonl already uses. get()
# honored only an EXACT model, so a cache populated under _SCOPE_ANY was invisible to cached_call and got re-paid:
# the writer (populate/*) and the reader (get concrete) disagreed on the scope.
_SCOPE_ANY = "*"


def get_cached(prompt, model, threshold=0.0):
    """Cached output for an exact (and, if threshold>0, semantic) match — else None. Matches the given model OR
    the any-model sentinel (_SCOPE_ANY = model-agnostic content), so a concrete-model read finds a '*'-scoped
    entry — but a '*' read matches only '*' rows, NOT a real model's entry: reusing model-M's specific output for
    another model would be a cross-model wrong-answer, so the sentinel is one-directional (agnostic→any, not
    any→agnostic). NOTE: the semantic tier only matches entries cached WITH an embedding (a prior threshold>0
    call); an exact-only entry carries none and is invisible to semantic matching — by design, to keep exact free."""
    h = _hash(prompt)
    with config.ledger_op('semcache', _ensure_semcache_schema) as ledger_read_handle:
        row = ledger_read_handle.execute("SELECT output FROM semcache WHERE model IN (?, ?) AND prompt_hash=? LIMIT 1",
                            (model, _SCOPE_ANY, h)).fetchone()
    if row:
        _stats["exact"] += 1
        return row[0]
    if threshold and threshold > 0:
        qv = _embed(prompt)
        if qv:
            with config.ledger_op('semcache', _ensure_semcache_schema) as ledger_read_handle:
                rows = ledger_read_handle.execute("SELECT output, emb FROM semcache WHERE model IN (?, ?) AND emb IS NOT NULL",
                                     (model, _SCOPE_ANY)).fetchall()
            best, bout = threshold, None
            for out, emb in rows:
                v = _unpack(emb)
                if v and len(v) == len(qv):
                    s = _cos(qv, v)
                    if s >= best:
                        best, bout = s, out
            if bout is not None:
                _stats["semantic"] += 1
                return bout
    _stats["miss"] += 1
    return None


def put(prompt, model, output, store_embedding=False):
    emb = _pack(_embed(prompt) or []) if store_embedding else None
    return _persist_semcache_entry(prompt, model, output, emb)


@best_effort_ledger_function
def _persist_semcache_entry(prompt, model, output, emb):
    """Persist an already prepared cache entry; embedding stays outside the writer."""
    import uuid
    with _lock:
        # ATOMIC UPSERT on the (model, prompt_hash) UNIQUE index. The old DELETE-then-INSERT had a window where a
        # concurrent CROSS-PROCESS writer could INSERT between our DELETE and INSERT and then hit the unique index
        # with an unhandled IntegrityError. ON CONFLICT DO UPDATE resolves it in ONE statement (no window),
        # overwrites the stale output, and COALESCE keeps an existing embedding when this put has none — so a
        # later exact-only put never discards a paid-for embedding.
        _semcache_db().execute(
            "INSERT INTO semcache(id, ts, model, prompt_hash, prompt, output, emb) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(model, prompt_hash) DO UPDATE SET "
            "ts=excluded.ts, prompt=excluded.prompt, output=excluded.output, "
            "emb=COALESCE(excluded.emb, semcache.emb)",
            (uuid.uuid4().hex[:16], datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
             model, _hash(prompt), prompt[:2000], output, emb))
        _semcache_db().commit()


def cached_call(fn, prompt, model, threshold=0.0, est_cost=0.0):
    """Return cached output on hit (free), else fn(prompt) → store → return. fn returns the text output."""
    hit = get_cached(prompt, model, threshold=threshold)
    if hit is not None:
        _stats["saved"] += est_cost
        from ... import guard
        guard.record_saving("cache", est_cost)          # guarded: the API cost this cache hit avoided
        return hit
    out = fn(prompt)
    put(prompt, model, out, store_embedding=(threshold and threshold > 0))
    return out


def stats():
    with config.ledger_op('semcache', _ensure_semcache_schema) as ledger_read_handle:
        n = ledger_read_handle.execute("SELECT COUNT(*), COUNT(emb) FROM semcache").fetchone()
    return {**_stats, "cached_entries": n[0], "with_embedding": n[1]}


def _line_prompt(o):
    """The first user message's content, PREFIXED by the system prompt when one is present.

    This is a mechanical canonicalisation for the EXACT dedup tier (a byte-level pre-filter), NOT a semantic
    equivalence judgement — near-duplicate detection is the embedding/SEMANTIC tier's job. Including the system
    prompt fixes the concrete collision the old key had: the same user message under a DIFFERENT system prompt
    is a different request, but the system-blind key hashed them identically and dedup_jsonl dropped one. A bare
    single-user request (no system) still reduces to its raw content, so a batch request stays consistent with an
    interactively-cached string prompt (cached_call hashes the bare string)."""
    body = o.get("body") or o.get("params") or o if isinstance(o, dict) else o
    if not isinstance(body, dict):
        return ""
    first_user = ""
    for m in (body.get("messages") or []):
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            first_user = c if isinstance(c, str) else _json_dumps(c)
            break
    else:
        first_user = body.get("prompt") or (o.get("prompt") if isinstance(o, dict) else "") or ""
    sysp = body.get("system")
    if sysp:
        return "system:" + (sysp if isinstance(sysp, str) else _json_dumps(sysp)) + "\n" + first_user
    return first_user


def _json_dumps(x):
    import json
    return json.dumps(x)


def dedup_jsonl(input_path, out_path, model=_SCOPE_ANY, map_path=None):
    """Collapse a batch jsonl: drop within-batch duplicate prompts AND prompts already in the persistent
    cache (already processed in a prior run/retry — the real saver). Writes the unique requests to
    out_path. NOTE: on FRESH unique-prompt workloads this is ~0%; its win is re-runs/retries/overlap."""
    import json
    total = kept_n = within_dup = cache_hit = 0
    seen = set()
    dup_map = {}
    kept_ids = []
    with open(input_path, errors="ignore") as fin, open(out_path, "w") as fout:
        for ln in fin:
            ln = ln.strip()
            if not ln:
                continue
            try:
                o = json.loads(ln)
            except Exception:
                fout.write(ln + "\n"); kept_n += 1; total += 1; continue
            if not isinstance(o, dict):
                # VALID JSON that isn't an object (a bare string/array/number) would make o.get(...) raise
                # AttributeError and crash the whole run. Pass it through untouched, like an unparseable line.
                fout.write(ln + "\n"); kept_n += 1; total += 1; continue
            total += 1
            cid = o.get("custom_id") or f"i{total}"
            h = _hash(_line_prompt(o))
            if h in seen:
                within_dup += 1
                dup_map.setdefault(h, []).append(cid)
                continue
            with config.ledger_op('semcache', _ensure_semcache_schema) as ledger_read_handle:
                row = ledger_read_handle.execute("SELECT 1 FROM semcache WHERE model IN (?,?) AND prompt_hash=? LIMIT 1",
                                    (model, _SCOPE_ANY, h)).fetchone()
            if row:
                cache_hit += 1
                continue
            seen.add(h); dup_map[h] = [cid]; kept_ids.append(cid)
            fout.write(ln + "\n"); kept_n += 1
    if map_path:
        # raw-write-ok: a fresh per-run OUTPUT path the caller named, not a file this tool reads back.
        import json as _j
        with open(map_path, "w") as _fh:               # closed and FLUSHED: a half-written dedup map is worse
            _j.dump({"kept": kept_ids, "groups": list(dup_map.values())}, _fh)
    ratio = total / kept_n if kept_n else 1.0
    print(f"dedup — {total:,} requests → {kept_n:,} to submit "
          f"({within_dup:,} within-batch dup, {cache_hit:,} already-cached) = {ratio:.2f}x, "
          f"{100*(1-kept_n/total) if total else 0:.0f}% fewer calls")
    # "WERE THERE ANY DUPLICATES" IS PROVABLE; "IS 1.04x SIGNIFICANT" IS NOT. This was gated on
    # `ratio < 1.05`, so a run with 4% real duplication printed "≈no duplication here" DIRECTLY UNDER a
    # line reading "1.04x, 4% fewer calls" — the message contradicting the number above it. A hand-picked
    # cutoff was standing in for a judgement nobody needs to make: the counts are right there, and whether
    # 4% is worth acting on is the reader's call, not a constant's.
    if total == kept_n:
        print("  (no duplication here — every prompt is unique; the win comes on re-runs/retries/overlap.)")
    return dict(total=total, kept=kept_n, within_dup=within_dup, cache_hit=cache_hit, ratio=ratio)


def populate_jsonl(input_path, results_path, model=_SCOPE_ANY):
    """After a batch completes, store prompt→output so a future dedup skips those items (free re-runs)."""
    import json
    prompts = {}
    with open(input_path, errors="ignore") as _fh:            # closed deterministically (was a leaked handle)
        for ln in _fh:
            ln = ln.strip()
            if not ln:
                continue
            try:
                o = json.loads(ln)
            except Exception:
                continue
            prompts[o.get("custom_id")] = _line_prompt(o)
    n = 0
    with open(results_path, errors="ignore") as _fh:          # closed deterministically (was a leaked handle)
        for ln in _fh:
            ln = ln.strip()
            if not ln:
                continue
            try:
                o = json.loads(ln)
            except Exception:
                continue
            cid = o.get("custom_id")
            body = (o.get("response") or {}).get("body") or {}
            out = ((body.get("choices") or [{}])[0].get("message") or {}).get("content")
            if cid in prompts and out:
                put(prompts[cid], model, out)
                n += 1
    print(f"populated {n} prompt→output pairs into the cache — future dedup will skip them (free re-runs).")
    return n


def dedup_main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="spendguard dedup")
    add_registered_cli_argument(ap, 'dedup/semcache.dedup_main/ap/--input')
    add_registered_cli_argument(ap, 'dedup/semcache.dedup_main/ap/--out')
    add_registered_cli_argument(ap, 'dedup/semcache.dedup_main/ap/--map')
    add_registered_cli_argument(ap, 'dedup/semcache.dedup_main/ap/--model', default=_SCOPE_ANY)
    a = ap.parse_args(argv)
    dedup_jsonl(a.input, a.out, model=a.model, map_path=a.map)
    return 0


def populate_main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="spendguard dedup-populate")
    add_registered_cli_argument(ap, 'dedup-populate/semcache.populate_main/ap/--input')
    add_registered_cli_argument(ap, 'dedup-populate/semcache.populate_main/ap/--results')
    add_registered_cli_argument(ap, 'dedup-populate/semcache.populate_main/ap/--model', default=_SCOPE_ANY)
    a = ap.parse_args(argv)
    populate_jsonl(a.input, a.results, model=a.model)
    return 0


def cmd(argv=None):
    s = stats()
    total = s["exact"] + s["semantic"] + s["miss"]
    hr = (s["exact"] + s["semantic"]) / total if total else 0
    print("semantic cache — opt-in response cache (avoids the call on duplicates)")
    print(f"  entries: {s['cached_entries']:,} ({s['with_embedding']:,} with embeddings)")
    print(f"  this process: {s['exact']} exact hits · {s['semantic']} semantic hits · {s['miss']} misses"
          f"  → hit-rate {100*hr:.0f}%   est saved ${s['saved']:.4f}")
    print("  use: semcache.cached_call(fn, prompt, model, threshold=0.97) — threshold 0 = exact-only (zero risk).")
    return 0
