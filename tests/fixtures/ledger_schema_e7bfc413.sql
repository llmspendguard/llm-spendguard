-- Source revision: e7bfc413 (schema from its initialized SpendLedger database).
-- Generating command: sqlite3 ledger_schema_e7bfc413.sqlite .schema | sed '/CREATE TABLE sqlite_sequence(name,seq);/d'
CREATE TABLE spend_daily_rollup (day TEXT NOT NULL, grain_key TEXT NOT NULL, is_meta,reconciled,status,cost_basis,currency, batch_usd_nano TEXT,realtime_usd_nano TEXT,est_chat_usd_nano TEXT,remote_compute_usd_nano TEXT,subscription_usd_nano TEXT,external_usd_nano TEXT,base_usd_nano TEXT, event_count INTEGER NOT NULL, max_event_rowid INTEGER NOT NULL, PRIMARY KEY(day,grain_key));
CREATE TABLE rollup_day_fingerprint (day TEXT PRIMARY KEY, fingerprint TEXT NOT NULL);
CREATE TABLE rollup_dirty_day (day TEXT PRIMARY KEY, revision INTEGER NOT NULL);
CREATE TABLE rollup_cache_state (singleton INTEGER PRIMARY KEY, open_day TEXT, timezone TEXT, publishing INTEGER NOT NULL);
CREATE TABLE spend_events (
  -- identity / dedup
  id            TEXT PRIMARY KEY,
  dedup_key     TEXT,
  source        TEXT,
  content_hash  TEXT,
  schema_version INTEGER DEFAULT 6,
  -- time
  ts_utc        TEXT,
  occurred_at   TEXT,                      -- transaction date (UTC)
  recorded_at   TEXT,                      -- posting date (UTC)
  tz            TEXT,
  local_datetime TEXT,
  day           TEXT,                      -- accounting day (reporting tz)
  period        TEXT,                      -- accounting period (reporting tz)
  eligibility_window TEXT,
  window_start  TEXT,
  window_end    TEXT,
  -- money: EXACT DECIMAL USD, stored as TEXT (canonical decimal string), summed with the dec_sum aggregate.
  -- NOT integer micros (truncated sub-micro real costs to $0) and NOT binary float (0.1+0.2!=0.3 over
  -- millions of sums). One category column per spend class keeps the five categories apart structurally.
  currency      TEXT DEFAULT 'USD',
  -- Each money TEXT column has an additive <text_column>_nano INTEGER mirror (including base_usd).
  -- Mirrors assume currency='USD'; other denominations remain NULL with a named migration gap.
  batch_usd             TEXT,
  realtime_usd          TEXT,
  est_chat_usd          TEXT,
  remote_compute_usd    TEXT,
  subscription_usd      TEXT,
  external_usd          TEXT,                  -- non-token external cost: MCP/tool calls + external paid APIs (real $)
  cost_type     TEXT,
  billed        INTEGER DEFAULT 1,
  is_meta       INTEGER DEFAULT 0,
  cost_basis    TEXT,
  amount_confidence REAL,
  rate_in       REAL,
  rate_out      REAL,
  cache_read_rate REAL,
  cache_write_rate REAL,
  fx_rate       REAL,
  base_usd      TEXT,
  -- provider / model
  provider      TEXT,
  model         TEXT,
  model_kind    TEXT,
  finish        TEXT,
  -- metering
  in_tok        INTEGER DEFAULT 0,
  out_tok       INTEGER DEFAULT 0,
  cache_read_tok  INTEGER DEFAULT 0,
  cache_write_tok INTEGER DEFAULT 0,
  reasoning_tok INTEGER DEFAULT 0,
  num_calls     INTEGER DEFAULT 1,
  num_items     INTEGER DEFAULT 0,
  latency       REAL,
  -- attribution result
  org           TEXT,
  team          TEXT,
  projects      TEXT,
  project_primary TEXT,
  member_ref    TEXT,
  -- billing / multi-entity
  key_fp        TEXT,                      -- which API key served the call (per-key spend; carried from charges)
  account_id    TEXT,
  customer_id   TEXT,
  cost_center   TEXT,
  engagement    TEXT,
  billable      INTEGER DEFAULT 0,
  invoice_id    TEXT,
  -- lineage / evidence / links
  conv_id       TEXT,
  seg_id        TEXT,
  call_id       TEXT,
  cwd           TEXT,
  venv          TEXT,
  batch_id      TEXT,
  from_message_ids  TEXT,
  prior_message_ids TEXT,
  post_message_ids  TEXT,
  script        TEXT,
  repo          TEXT,
  host          TEXT,
  prompt_hash   TEXT,
  prompt_snip   TEXT,
  output_snip   TEXT,
  evidence_uri  TEXT,
  -- forensic pair (carried from charges): WHAT the money bought · WHAT RAN IT
  intent        TEXT,                      -- 'review:config.py', 'spendguard:cache-test'
  actor         TEXT,                      -- 'repo_review_panel.py:fan_out:238' (entrypoint:function:line)
  chain         TEXT,                      -- the caller's JOB/RUN tag (spendguard.context(chain=…)); slice "my spend"
                                           --   by JOB, not just intent — two concurrent runs of ONE intent get
                                           --   distinct chains, so a since-window read no longer sweeps them together
  -- attribution audit (snapshot of the determination)
  attr_what     TEXT,
  attr_why      TEXT,
  attr_how      TEXT,
  attr_reason   TEXT,
  attr_confidence REAL,
  attr_source   TEXT,
  attr_model    TEXT,
  attr_ts       TEXT,
  attr_version  TEXT,
  -- record provenance
  recorded_by   TEXT,
  ingest_version TEXT,
  -- lifecycle (mutable until locked; correct-by-reversal after lock)
  status        TEXT DEFAULT 'draft',      -- draft | posted | reconciled | locked | reversed | void
  revision      INTEGER DEFAULT 1,
  locked        INTEGER DEFAULT 0,
  locked_at     TEXT,
  lock_reason   TEXT,
  reverses_id   TEXT,                      -- this entry reverses that one
  adjusts_id    TEXT,                      -- this entry adjusts that one
  superseded_by TEXT,
  -- reconciliation / close
  reconciled    INTEGER DEFAULT 0,
  reconciled_vs TEXT,
  reconciled_at TEXT,
  reconciliation_id TEXT,
  gap_flag      TEXT,
  period_closed INTEGER DEFAULT 0,
  recon_marker  TEXT,
  -- quality / governance
  quality       TEXT,
  quality_src   TEXT,
  quality_conf  REAL,
  cache_hit     INTEGER DEFAULT 0,
  savings_cv    REAL,
  -- free
  tags          TEXT
, batch_usd_nano INTEGER, realtime_usd_nano INTEGER, est_chat_usd_nano INTEGER, remote_compute_usd_nano INTEGER, subscription_usd_nano INTEGER, external_usd_nano INTEGER, base_usd_nano INTEGER);
CREATE TABLE spend_audit (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id  TEXT,
  ts        TEXT,
  actor     TEXT,
  pass      TEXT,                          -- ingest | attribute | reconcile | update | lock | reverse | adjust
  field     TEXT,
  old_value TEXT,
  new_value TEXT,
  reason    TEXT,
  prev_hash TEXT,
  row_hash  TEXT                           -- = sha256(content + prev_hash); the append-only chain
);
CREATE TABLE ledger_locks (
  period    TEXT PRIMARY KEY,              -- YYYY-MM closed; everything <= MAX(period) is locked (the lock date)
  locked_at TEXT,
  reason    TEXT,
  actor     TEXT
);
CREATE INDEX "idx_spend_events_index_org_fe2a1c4f7b0f" ON "spend_events"("org");
CREATE INDEX "idx_spend_events_index_day_be157aa6b0ee" ON "spend_events"("day");
CREATE INDEX "idx_spend_events_index_period_640c73707520" ON "spend_events"("period");
CREATE INDEX "idx_spend_events_index_conv_id_f5c78cdb756e" ON "spend_events"("conv_id");
CREATE INDEX "idx_spend_events_index_source_fe61c3e03918" ON "spend_events"("source");
CREATE INDEX "idx_spend_events_index_batch_id_0dd7d4012157" ON "spend_events"("batch_id");
CREATE INDEX "idx_spend_events_index_dedup_key_f2e8f2db2023" ON "spend_events"("dedup_key");
CREATE INDEX "idx_spend_events_index_reconciled_a097153334cd" ON "spend_events"("reconciled");
CREATE INDEX "idx_spend_events_index_model_kind_8b0ae99dbe5a" ON "spend_events"("model_kind");
CREATE INDEX "idx_spend_events_index_status_b83c727f6270" ON "spend_events"("status");
CREATE INDEX "idx_spend_events_index_source_cost_type_cost_basis_provider_model_intent_434b5f0d8e2a" ON "spend_events"("source", "cost_type", "cost_basis", "provider", "model", "intent");
CREATE INDEX "idx_spend_events_index_source_occurred_at_conv_id_0daece81f4ee" ON "spend_events"("source", "occurred_at", "conv_id");
CREATE INDEX "idx_spend_events_index_source_conv_id_occurred_at_0f265790844e" ON "spend_events"("source", "conv_id", "occurred_at");
CREATE TABLE rollup_trigger_schema (singleton INTEGER PRIMARY KEY, revision INTEGER NOT NULL);
CREATE TRIGGER rollup_dirty_event_insert AFTER INSERT ON spend_events BEGIN INSERT INTO rollup_dirty_day(day,revision) SELECT NEW.day,1 WHERE NEW.day < (SELECT open_day FROM rollup_cache_state WHERE singleton=1) ON CONFLICT(day) DO UPDATE SET revision=revision+1; END;
CREATE TRIGGER rollup_dirty_event_update AFTER UPDATE ON spend_events BEGIN INSERT INTO rollup_dirty_day(day,revision) SELECT OLD.day,1 WHERE OLD.day < (SELECT open_day FROM rollup_cache_state WHERE singleton=1) ON CONFLICT(day) DO UPDATE SET revision=revision+1; INSERT INTO rollup_dirty_day(day,revision) SELECT NEW.day,1 WHERE NEW.day < (SELECT open_day FROM rollup_cache_state WHERE singleton=1) ON CONFLICT(day) DO UPDATE SET revision=revision+1; END;
CREATE TRIGGER rollup_dirty_event_delete AFTER DELETE ON spend_events BEGIN INSERT INTO rollup_dirty_day(day,revision) SELECT OLD.day,1 WHERE OLD.day < (SELECT open_day FROM rollup_cache_state WHERE singleton=1) ON CONFLICT(day) DO UPDATE SET revision=revision+1; END;
CREATE TRIGGER rollup_dirty_cache_update AFTER UPDATE ON spend_daily_rollup WHEN (SELECT publishing FROM rollup_cache_state WHERE singleton=1)=0 BEGIN INSERT INTO rollup_dirty_day(day,revision) VALUES (OLD.day,1) ON CONFLICT(day) DO UPDATE SET revision=revision+1; INSERT INTO rollup_dirty_day(day,revision) VALUES (NEW.day,1) ON CONFLICT(day) DO UPDATE SET revision=revision+1; END;
CREATE TRIGGER rollup_dirty_cache_delete AFTER DELETE ON spend_daily_rollup WHEN (SELECT publishing FROM rollup_cache_state WHERE singleton=1)=0 BEGIN INSERT INTO rollup_dirty_day(day,revision) VALUES (OLD.day,1) ON CONFLICT(day) DO UPDATE SET revision=revision+1; END;
CREATE TRIGGER rollup_dirty_cache_insert AFTER INSERT ON spend_daily_rollup WHEN (SELECT publishing FROM rollup_cache_state WHERE singleton=1)=0 BEGIN INSERT INTO rollup_dirty_day(day,revision) VALUES (NEW.day,1) ON CONFLICT(day) DO UPDATE SET revision=revision+1; END;
CREATE TRIGGER rollup_dirty_fingerprint_update AFTER UPDATE ON rollup_day_fingerprint WHEN (SELECT publishing FROM rollup_cache_state WHERE singleton=1)=0 BEGIN INSERT INTO rollup_dirty_day(day,revision) VALUES (OLD.day,1) ON CONFLICT(day) DO UPDATE SET revision=revision+1; INSERT INTO rollup_dirty_day(day,revision) VALUES (NEW.day,1) ON CONFLICT(day) DO UPDATE SET revision=revision+1; END;
CREATE TRIGGER rollup_dirty_fingerprint_delete AFTER DELETE ON rollup_day_fingerprint WHEN (SELECT publishing FROM rollup_cache_state WHERE singleton=1)=0 BEGIN INSERT INTO rollup_dirty_day(day,revision) VALUES (OLD.day,1) ON CONFLICT(day) DO UPDATE SET revision=revision+1; END;
CREATE TRIGGER rollup_dirty_fingerprint_insert AFTER INSERT ON rollup_day_fingerprint WHEN (SELECT publishing FROM rollup_cache_state WHERE singleton=1)=0 BEGIN INSERT INTO rollup_dirty_day(day,revision) VALUES (NEW.day,1) ON CONFLICT(day) DO UPDATE SET revision=revision+1; END;
CREATE INDEX idx_audit_event ON spend_audit(event_id);
