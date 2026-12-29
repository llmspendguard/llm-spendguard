"""Insights (confidence-scored learnings) + the temporal learning graph (provenance + evolution).

Both share the SQLite db (config.db_path()). The graph captures how the deterministic evidence
evolved and how the conversation/scripts drove it: nodes (run/decision/conversation_event/
script_version/insight/outcome) + timestamped causal edges. Layer 1 seeds `run` nodes from backfill;
conversation/decision/script nodes + edges come in Layer 2 (mining).
"""
import datetime, threading, json
from ...store.configuration.config_accessors import open_ledger_op, open_pooled_ledger_conn, new_uid
from ...store.configuration import new_fork_reset_ledger_state
from spendguard.store.money_ledger.ledger_write_decorators import serialize_ledger_function

_lock = new_fork_reset_ledger_state(globals(), "_lock", threading.RLock)


def _ensure_insights_schema(c):
    """Create the insights table (+ living-insight migration columns), graph_nodes / graph_edges (+ indexes), and
    seg_attribution (+ migration + index) and model facts. Idempotent; run once per pooled connection by
    config.pooled_ledger_conn. Other modules (history, conv) add their own tables on this same connection."""
    c.execute("""CREATE TABLE IF NOT EXISTS insights(
        id TEXT PRIMARY KEY, ts TEXT, intent TEXT, lesson TEXT,
        evidence TEXT, source TEXT, confidence REAL)""")
    # ── living-insight + applicability columns (migrate older dbs) ──
    # A bare metric isn't reasoning-able or shareable: an insight is a CONDITIONAL rule
    # (IF context THEN action BECAUSE mechanism) that carries the regime it holds in, the
    # quality basis behind it, and a lifecycle so it can be re-validated as data grows.
    have = {r[1] for r in c.execute("PRAGMA table_info(insights)").fetchall()}
    for col, decl in (
        ("task_class", "TEXT"),    # classification | extraction | generation | judging | embedding | reasoning
        ("regime", "TEXT"),        # bulk | interactive
        ("output_shape", "TEXT"),  # short-structured | short-text | long-form
        ("scale", "TEXT"),         # order-of-magnitude bucket (10s / 1000s / 100k+)
        ("condition", "TEXT"),     # the IF
        ("action", "TEXT"),        # the THEN
        ("mechanism", "TEXT"),     # the BECAUSE (why it holds)
        ("quality_basis", "TEXT"), # judged(n) | used | unverified
        ("n_observations", "INTEGER"),
        ("status", "TEXT"),        # candidate | active | superseded | refuted
        ("support", "REAL"),       # corroborating weight
        ("contradiction", "REAL"), # contradicting weight
        ("last_validated", "TEXT"),
        ("version", "INTEGER"),
        ("scope", "TEXT")):        # private | shareable
        if col not in have:
            c.execute(f"ALTER TABLE insights ADD COLUMN {col} {decl}")
    c.execute("""CREATE TABLE IF NOT EXISTS graph_nodes(
        id TEXT PRIMARY KEY, ts TEXT, type TEXT, label TEXT, attrs TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS graph_edges(
        src TEXT, dst TEXT, rel TEXT, ts TEXT, attrs TEXT)""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_ge_rel ON graph_edges(rel)")  # rebuild DELETEs + per-rel counts
    c.execute("CREATE INDEX IF NOT EXISTS idx_ge_src ON graph_edges(src)")  # node→edge joins (review, advisor)
    # ── seg_attribution: the AGENTIC per-subconversation attribution decisions, recorded so we NEVER
    #    redo / re-pay for them. source ∈ prior(free, recomputable — not stored) | llm | human(final, wins).
    #    The convergence loop re-runs only rows that are absent / not-llm-or-human / below confidence τ. ──
    c.execute("""CREATE TABLE IF NOT EXISTS seg_attribution(
        seg_id TEXT PRIMARY KEY, content_hash TEXT, sid TEXT, cwd TEXT, prompt TEXT,
        project TEXT, org TEXT, team TEXT, confidence INTEGER,
        source TEXT, model TEXT, ts TEXT, batch_ids TEXT, determination TEXT)""")
    # remember the LLM's actual DETERMINATION (what it extracted/classified for this conversation·segment),
    # not just the final label — so we never re-pay AND can re-derive / selectively re-run when the model
    # or prompt version changes. (migrate older dbs that predate the column.)
    have_seg = {r[1] for r in c.execute("PRAGMA table_info(seg_attribution)").fetchall()}
    if "determination" not in have_seg:
        c.execute("ALTER TABLE seg_attribution ADD COLUMN determination TEXT")
    c.execute("CREATE INDEX IF NOT EXISTS idx_ins_intent ON insights(intent)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_gn_type ON graph_nodes(type)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_seg_source ON seg_attribution(source)")
    c.execute("CREATE TABLE IF NOT EXISTS user_ask_class "
              "(hash TEXT PRIMARY KEY, is_ask INT, model TEXT, ts TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS evidence_class "
              "(hash TEXT PRIMARY KEY, spend_evidence INT, kind TEXT, cost_lesson INT, model TEXT, ts TEXT)")
    # Model facts use this pooled insights connection. Create their table here so
    # readers can use it before any model-facts writer has run. The primary key
    # replaces an older fact for the same model and fact name.
    c.execute("""CREATE TABLE IF NOT EXISTS model_facts(
        model TEXT, key TEXT, value TEXT, confidence REAL, source TEXT, verified INTEGER, ts TEXT,
        PRIMARY KEY (model, key))""")
    c.commit()


def insights_ledger_op():
    """Own one insights/graph operation on learn's pooled ledger (keyed 'learn', schema ensured). The single entry
    point other modules use instead of reaching through learn's config import."""
    return open_ledger_op('learn', _ensure_insights_schema)


def _insights_db():
    """The insights / graph / seg_attribution tables, on the shared pooled ledger connection (config.pooled_ledger_conn,
    keyed 'learn') — reused, tuned, fork-safe. `_lock` still serializes the module's read-modify-write sites."""
    return open_pooled_ledger_conn("learn", _ensure_insights_schema)


def _uid():
    return new_uid()          # one implementation; callio.py carried a byte-identical copy


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


# ── insights (conditional, context-rich, lifecycle-tracked) ──
_CTX = ("task_class", "regime", "output_shape", "scale", "condition", "action", "mechanism",
        "quality_basis", "n_observations", "scope")


@serialize_ledger_function
def add_insight(intent, lesson, evidence=None, source="manual", confidence=0.5, ctx=None,
                status="candidate", scope="private"):
    """Record a learning. `ctx` carries the applicability (task_class/regime/output_shape/scale) and the
    structured rule (condition/action/mechanism) + quality_basis/n_observations — what makes it reusable
    and (when scrubbed) shareable. New insights start as 'candidate' until validated against the corpus."""
    iid = _uid()
    ctx = dict(ctx or {})
    # `scope` IS ALREADY THE LAST ENTRY OF _CTX (line 85), so listing it here too emitted it TWICE in the
    # column list and twice in the values — a duplicate column in the INSERT. sqlite accepts that silently
    # for as long as the two values agree, which they do today because both come from the same variable; it
    # breaks the moment one of them stops. Named once, from the tuple that defines the context columns.
    cols = ["id", "ts", "intent", "lesson", "evidence", "source", "confidence",
            "status", "support", "contradiction", "last_validated", "version"] + list(_CTX)
    ctx.setdefault("scope", scope)
    vals = [iid, _now(), intent, lesson, evidence, source, float(confidence),
            status, 0.0, 0.0, _now(), 1] + [ctx.get(k) for k in _CTX]
    assert len(cols) == len(vals), f"insight column/value mismatch: {len(cols)} vs {len(vals)}"
    with _lock:
        _insights_db().execute(f"INSERT INTO insights ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
        _insights_db().commit()
    return iid


# status priority for ranking (active learnings beat unproven candidates; refuted sinks)
_STATUS_RANK = "CASE status WHEN 'active' THEN 3 WHEN 'candidate' THEN 2 WHEN 'superseded' THEN 1 ELSE 0 END"


def insights(intent=None, min_conf=0.0, include_refuted=False, scope=None):
    where = ["confidence >= ?"]
    args = [min_conf]
    if intent:
        where.append("intent = ?"); args.append(intent)
    if not include_refuted:
        where.append("(status IS NULL OR status != 'refuted')")
    if scope:
        where.append("scope = ?"); args.append(scope)
    with insights_ledger_op() as ledger_read_handle:
        return ledger_read_handle.execute(
            f"SELECT intent, lesson, source, confidence, evidence FROM insights "
            f"WHERE {' AND '.join(where)} ORDER BY {_STATUS_RANK} DESC, confidence DESC", args).fetchall()


def insights_full(intent=None, include_refuted=False):
    """Rich rows incl. applicability + lifecycle — for validate / review / export."""
    where = [] if include_refuted else ["(status IS NULL OR status != 'refuted')"]
    args = []
    if intent:
        where.append("intent = ?"); args.append(intent)
    w = ("WHERE " + " AND ".join(where)) if where else ""
    with insights_ledger_op() as ledger_read_handle:
        cur = ledger_read_handle.execute(
            f"SELECT id,intent,lesson,evidence,source,confidence,status,support,contradiction,"
            f"last_validated,version,scope,{','.join(_CTX)} FROM insights {w} "
            f"ORDER BY {_STATUS_RANK} DESC, confidence DESC", args)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


@serialize_ledger_function
def update_insight(iid, **fields):
    """Update lifecycle/confidence fields (used by the validate pass)."""
    if not fields:
        return
    # THE COLUMN NAMES GO INTO THE SQL TEXT, SO THEY ARE WHITELISTED. The values are parameterised, but the
    # KEYS were interpolated straight from **fields — a caller passing an attacker-influenced key writes
    # arbitrary SQL into an UPDATE on this table. Callers here are internal today, which is exactly the
    # assumption that stops being true quietly. Read from the live schema so it cannot drift from the table.
    with _lock:
        allowed = {r[1] for r in _insights_db().execute("PRAGMA table_info(insights)")}
    bad = [k for k in fields if k not in allowed or k == "id"]
    if bad:
        raise ValueError(f"update_insight: {bad} are not updatable columns of `insights` "
                         f"(known: {sorted(allowed - {'id'})})")
    keys = ", ".join(f"{k}=?" for k in fields)
    with _lock:
        _insights_db().execute(f"UPDATE insights SET {keys} WHERE id=?", list(fields.values()) + [iid])
        _insights_db().commit()


# ── temporal learning graph ──
@serialize_ledger_function
def add_node(type, label, attrs=None, ts=None, id=None):
    nid = id or _uid()
    with _lock:
        _insights_db().execute("INSERT OR REPLACE INTO graph_nodes VALUES (?,?,?,?,?)",
                      (nid, ts or _now(), type, label, json.dumps(attrs or {})))
        _insights_db().commit()
    return nid


@serialize_ledger_function
def add_edge(src, dst, rel, ts=None, attrs=None):
    with _lock:
        _insights_db().execute("INSERT INTO graph_edges VALUES (?,?,?,?,?)",
                      (src, dst, rel, ts or _now(), json.dumps(attrs or {})))
        _insights_db().commit()


def graph_stats():
    with insights_ledger_op() as ledger_read_handle:
        nodes = ledger_read_handle.execute("SELECT type, COUNT(*) FROM graph_nodes GROUP BY type ORDER BY 2 DESC").fetchall()
    with insights_ledger_op() as ledger_read_handle:
        edges = ledger_read_handle.execute("SELECT rel, COUNT(*) FROM graph_edges GROUP BY rel ORDER BY 2 DESC").fetchall()
    return nodes, edges
