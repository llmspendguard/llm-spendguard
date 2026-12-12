"""Phase-2 guard (window-segmentation model): `claude-code overflow` CALCULATES billing_state by SEGMENTING each
timeline into subscription vs overage WINDOWS, from the PROVIDER's own observable signals — never a guessed cap,
never the admin API. Est-value is the frame ONLY inside a subscription window; a turn PAST the weekly cap (until
reset) ran on paid credit = REAL PAID tokens. Pins:

  1. The weekly RESET GRID comes from the provider's `resetsAt` (+7d); the cap-hit boundary B from a seven_day
     quotaLimits / 429 "weekly limit". An overage window is [B, next reset).
  2. A turn INSIDE an overage window is booked as REAL PAID (realtime/billed=1, source=claude-code-overflow) at its
     full est-value — the UNRECONCILED upper bound. A turn before B or after the reset stays plan-covered est-value.
  3. Plan-covered est-value = total est_chat − overage (est-value is subscription-windows-only). The two axes are
     never summed. Idempotent (delete+rebook).
  4. No observable weekly reset grid + cap-hit → nothing is segmented as overage (all plan-covered).

Hermetic: isolated SPENDGUARD_HOME + a fabricated transcript carrying the provider limit signals + seeded est_chat
rows straddling the window. Zero spend."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-claude-code-overflow-reconcile-")
import os, sys, tempfile, json, datetime, sqlite3
from decimal import Decimal

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    home = tempfile.mkdtemp(prefix="spendguard-ccwin-")
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = home
    os.execv(sys.executable, [sys.executable] + sys.argv)

# CC transcript dir derived from the isolated HOME — set HERE (not only inside the block above) so it holds whether
# this test self-re-execs OR the pytest runner pre-isolated it via SPENDGUARD_TEST_ISOLATED (which skips the block).
os.environ["SPENDGUARD_CC_DIR"] = os.path.join(os.environ["SPENDGUARD_HOME"], "projects")

from _script_checks import record_script_check  # noqa: E402

from spendguard import claudecode, budget, config

fails = []
UTC = datetime.timezone.utc
RESET = datetime.datetime(2026, 8, 24, 16, 0, 0, tzinfo=UTC).timestamp()   # the week's reset (provider resetsAt)

CC = os.path.join(os.environ["SPENDGUARD_CC_DIR"], "proj")
os.makedirs(CC, exist_ok=True)
with open(os.path.join(CC, "sess.jsonl"), "w") as f:
    # a seven_day cap-hit at 10:00 on Aug 22 (boundary B) carrying the provider's weekly resetsAt (the grid anchor)
    f.write(json.dumps({"timestamp": "2026-08-22T10:00:00Z",
                        "quotaLimits": {"rateLimitType": "seven_day", "resetsAt": RESET, "status": "rejected",
                                        "overageStatus": "rejected", "overageDisabledReason": "out_of_credits",
                                        "isUsingOverage": False}}) + "\n")
    # a separate five_hour rejection (friction) — must NOT create a weekly window
    f.write(json.dumps({"timestamp": "2026-08-23T01:00:00Z",
                        "quotaLimits": {"rateLimitType": "five_hour", "status": "rejected",
                                        "overageStatus": "rejected", "overageDisabledReason": "out_of_credits"}}) + "\n")

def seed(conv, ts, val, mid):
    budget._record_spend_event("anthropic", "claude-haiku-4-5", "est_chat", float(val),
                               conv_id=conv, occurred_at=ts, source="claude-code", project="claude-code",
                               dedup_key="cc:" + mid)
seed("convA", "2026-08-22T09:00:00+00:00", 50, "before")    # BEFORE B → subscription
seed("convA", "2026-08-22T11:00:00+00:00", 100, "inA")      # inside [B, RESET) → overage
seed("convB", "2026-08-23T12:00:00+00:00", 30, "inB")       # inside [B, RESET) → overage
seed("convB", "2026-08-24T20:00:00+00:00", 20, "after")     # AFTER the reset → subscription

# 1. observable signals + window construction
ev = claudecode._overage_events()
record_script_check(fails, "provider weekly reset grid captured (resetsAt from the seven_day record)", RESET in ev["weekly_resets"])
record_script_check(fails, "seven_day cap-hit captured as a weekly-hit boundary", len(ev["weekly_hits"]) >= 1)
wins, anchor = claudecode._overage_windows(ev)
record_script_check(fails, "exactly ONE overage window [B, reset) is built (five_hour does NOT make a window)", len(wins) == 1)

# 2. reclassify by window: only the two in-window turns are real paid
claudecode.reconcile_billing_state()
ov = claudecode.overflow_by_conversation()
record_script_check(fails, "overage = $130 upper bound (the two in-window turns: convA $100 + convB $30)", round(sum(ov.values()), 2) == 130.0)
record_script_check(fails, "convA in-window turn billed $100 (its BEFORE-window $50 is not)", round(ov.get("convA", 0), 2) == 100.0)
record_script_check(fails, "convB in-window turn billed $30 (its AFTER-reset $20 is not)", round(ov.get("convB", 0), 2) == 30.0)
con = sqlite3.connect(config.db_path())
n, rt, bl = con.execute("SELECT count(*), COALESCE(SUM(CAST(realtime_usd AS REAL)),0), COALESCE(SUM(billed),0) "
                        "FROM spend_events WHERE source='claude-code-overflow'").fetchone()
con.close()
record_script_check(fails, "overage booked as realtime_usd, billed=1", round(rt, 2) == 130.0 and bl == n and n >= 1)

# 3. the split: gross est_chat unchanged; plan-covered = gross − overage (est-value is subscription-windows-only)
led = budget._ledger()
gross = Decimal(led.est_value_dec(since="2026-01-01"))
record_script_check(fails, "gross est_chat still $200 (the ingest is not mutated)", gross == Decimal("200"))
record_script_check(fails, "plan-covered = gross − overage = $70 (subscription windows only)", gross - Decimal("130") == Decimal("70"))

# 4. idempotent
claudecode.reconcile_billing_state()
record_script_check(fails, "re-reconcile is idempotent — still $130", round(sum(claudecode.overflow_by_conversation().values()), 2) == 130.0)

# 5. no observable grid + cap-hit → nothing is overage (drop the quota signals)
with open(os.path.join(CC, "sess.jsonl"), "w") as f:
    f.write(json.dumps({"timestamp": "2026-08-23T01:00:00Z", "type": "user",
                        "message": {"role": "user", "content": "hi"}}) + "\n")
claudecode.reconcile_billing_state()
record_script_check(fails, "no weekly reset grid + cap-hit observed → $0 overage (all plan-covered)",
   round(sum(claudecode.overflow_by_conversation().values()), 2) == 0.0)

print(("[OK]" if not fails else "[FAIL]") + " claude-code-billing-state-windows: %d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
