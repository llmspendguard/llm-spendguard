"""Own locally computed plan-usage receipt basis and its capture gaps."""
import os

from ... import config
from .sources import CLAUDE_CODE_SOURCE, CLAUDE_CHAT_SOURCE, CODEX_SOURCE

# The complete set of locally computable receipt basis writers.
PLAN_USAGE_BASIS_WRITERS = {
    CLAUDE_CODE_SOURCE: ("spendguard.generate.spend_capture.claudecode", "stamp_claudecode_plan_basis"),
    CODEX_SOURCE: ("spendguard.generate.spend_capture.codex", "stamp_codex_plan_basis"),
    CLAUDE_CHAT_SOURCE: ("spendguard.generate.spend_capture.chat", "stamp_chat_plan_basis"),
}


def validate_plan_basis_saved_state(path):
    """Do not turn an unreadable saved classification into a fresh empty basis."""
    import json
    try:
        with path.open(encoding="utf-8") as stream:
            json.load(stream)
    except FileNotFoundError:
        pass



def _codex_plan_basis_entry(digest, classifications):
    """Shape one session digest with its saved organization attribution."""
    classification = classifications.get(digest["sid"]) or {}
    return {"day": digest["day"], "spend_micros": round(digest["cost"] * 1_000_000), "billed": False,
            "org": classification.get("org") or "", "team": classification.get("team") or "",
            "project": classification.get("project") or digest["project"]}


def capture_codex_plan_basis(sessions_dir, session_digests):
    """Stamp the full locally parsed history without rendering or network access."""
    validate_plan_basis_saved_state(config.state_path("codex"))
    with os.scandir(sessions_dir()):
        pass
    from ...analyze.spend_reporting import spend_reporting_accessors
    from ...sources import CODEX_SOURCE
    _cls = config.load_state("codex", {"sessions": {}, "cls": {}}).get("cls", {})        # ORG → TEAM → PROJECT, the agentic classification
    spend_reporting_accessors.resolve_stamp_est_value(
        [_codex_plan_basis_entry(d, _cls) for d in session_digests(None)],
        source=CODEX_SOURCE, strict=True)



def capture_chat_plan_basis(st, day_rows):
    """Stamp the full locally parsed history without rendering or network access."""
    validate_plan_basis_saved_state(config.state_path("chat"))
    if st is None:
        st = config.load_state("chat", {"orgs": {}, "convs": {}})
    from ...analyze.spend_reporting import spend_reporting_accessors
    from ...sources import CLAUDE_CHAT_SOURCE
    # ORG → TEAM → PROJECT, the agentic classification (chats already carry it)
    spend_reporting_accessors.resolve_stamp_est_value(
        [{"day": r["day"], "spend_micros": round(r["value"] * 1_000_000), "billed": False,
          "org": r.get("org") or "", "team": r.get("team") or "", "project": r.get("project") or ""}
         for r in day_rows(st, None) if r.get("day")], source=CLAUDE_CHAT_SOURCE, strict=True)



def capture_claudecode_plan_basis(st, projects_dir, read_session_digests):
    """Stamp the full locally parsed history without rendering or network access."""
    validate_plan_basis_saved_state(config.state_path("claudecode"))
    with os.scandir(projects_dir()):
        pass
    if st is None:
        st = config.load_state("claudecode", {"sessions": {}, "ledger": {}})
    digests = read_session_digests()
    if digests is None:
        raise RuntimeError("Claude Code session directory unavailable")
    from ...analyze.spend_reporting import spend_reporting_accessors
    from ...sources import CLAUDE_CODE_SOURCE
    _cls = st.get("cls", {})       # ORG → TEAM → PROJECT, the agentic classification (same as the server push)
    spend_reporting_accessors.resolve_stamp_est_value(
        [{"day": d["day"], "spend_micros": round(d["cost"] * 1_000_000), "billed": False,
          "org": (_cls.get(d["sid"]) or {}).get("org") or "",
          "team": (_cls.get(d["sid"]) or {}).get("team") or "",
          "project": (_cls.get(d["sid"]) or {}).get("project") or d["project"]}
         for d in digests if d.get("day") and d.get("cost", 0) > 0],
        source=CLAUDE_CODE_SOURCE, strict=True)



def receipt_plan_values_with_gaps(project, gaps, tally_estimate, allocation_refused):
    """Read scoped and global plan values, preserving allocation failures and capture gaps."""
    from ...store.spend_search.ledger_read_contracts import LedgerReadError, LedgerReadTimeout
    try:
        est_value = tally_estimate(repo=project) if project else tally_estimate()
        global_value = tally_estimate() if project else est_value
    except LedgerReadError as error:
        detail = (f"ledger read timed out after {error.budget}s" if isinstance(error, LedgerReadTimeout)
                  else f"ledger read unavailable: {error}")
        if project:
            raise allocation_refused(detail) from error
        from ...egress import receipt_error_display
        detail = f"ledger read unavailable: {receipt_error_display(error)}"
        gaps.append(detail)
        return None, None
    if est_value:
        gaps.extend(f"{source}: no writer, last stamped {date}"
                    for source, date in est_value.get("no_writer", {}).items())
    return est_value, global_value




def classify_receipt_basis_freshness(srcs, rew):
    """Identify stale managed sources and sources without a local writer."""
    stale_srcs = [(k, s) for k, s, (_w, fresh) in rew
                  if k in PLAN_USAGE_BASIS_WRITERS and not fresh]   # frozen records, stamped earlier
    stale = bool(stale_srcs)
    # When ANY source is stale the caption must describe the STALE one (its OLDEST date) and name it —
    # reporting the freshest source's as-of would hide exactly the record the reader needs to distrust.
    asof = (min((s.get("asof", "") for _k, s in stale_srcs), default="") if stale
            else max((s.get("asof", "") for s in srcs.values()), default=""))
    names = [k for k, _s in stale_srcs]
    no_writer = {k: s.get("asof", "unknown") for k, s in srcs.items()
                 if k not in PLAN_USAGE_BASIS_WRITERS}
    return stale, asof, names, no_writer
