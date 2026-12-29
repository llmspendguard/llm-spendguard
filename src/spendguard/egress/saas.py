"""SaaS client seam — the (zero-dependency) bridge from this local install to the FUTURE separate
spendguard **server** repo (target domain: llmspendguard.com).

Design (decided with the user):
- **Partner, not supervisor.** Every user keeps their OWN ledger + sets their OWN caps locally. The server
  is opt-in *visibility + pooled learnings* roll-up — it NEVER pushes caps down or blocks a user.
- **ONE key is the identity.** The client holds only a `url` + `api_key`; the SERVER maps that key to the
  user→team→org hierarchy. The client stores no team_id/org_id (less to leak, nothing to keep in sync).
- **The server is a SEPARATE repo.** This file is only the client: it reads the connection from
  `~/.spendguard/saas.json` (or env), and speaks a small, documented HTTP contract. Until the server
  exists, every call degrades gracefully ("not connected") instead of erroring.
- **Secrets never hit the repo.** `api_key` lives in `saas.json` (gitignored) or `SPENDGUARD_SAAS_KEY`.
- **Only SCRUBBED data leaves**, and only at the configured `visibility` (private = nothing). Reuses the
  same scrub as `share.py` (abstracts: task_class/regime/model/ratios — never $/intent/prompt text).
- **Cadence is configurable** (`sync_interval`: off|hourly|daily|weekly). `sync(if_due=True)` is safe to call
  from cron / the daily report and only pushes when due; `last_sync` is tracked in `saas_state.json`.

The HTTP contract the server repo will implement (versioned under {url}/v1); identity comes from the Bearer key:
    GET  /v1/health                      -> {"ok": true, "version": "..."}            (ping)
    POST /v1/ledger     {day_totals:[{day,provider,model,kind,channel,spend_micros,calls,member_ref}],...}
                                         -> {"accepted": N}                            (push spend roll-up)
        member_ref = the contributor (this install's dev — their org email) so the server rolls up per user
        → team → org. The key sets the SCOPE (where in the hierarchy); member_ref sets WHO within it.
    POST /v1/insights   {abstracts:[...]} -> {"accepted": N}                           (push scrubbed learnings)
    GET  /v1/insights?scope=team|org     -> {"abstracts": [...]}                       (pull pooled learnings)
All requests send `Authorization: Bearer <api_key>` and `X-Spendguard-Client: <version>`.
"""
from spendguard.generate.execution import execution_accessors as _execution_accessors
from . import saas_accessors as _saas_accessors

from ..capability_cli_parsing import registered_cli_option_token
import json
import datetime
import re
import math
import numbers
import os
import sys
import time
from types import SimpleNamespace
import urllib.request
import urllib.error
import urllib.parse

from .. import config

_INTERVAL_SECONDS = {"off": None, "hourly": 3600, "daily": 86400, "weekly": 604800}
_LEDGER_NONNEGATIVE_NUMBER_FIELDS = (
    "spend_micros", "calls", "in_tokens", "out_tokens", "cached_in_tokens",
)
_STATUS_SERVER_CONTRACT = {
    "source": "src/lib/core.ts:validateStatusPayload",
    "lane_usage": {"array": "by_lane", "max_rows": 16,
        "fields": {"asof": ("nonblank", 40)},
        "row": {"lane": ("nonblank", 64), "provider": ("nonblank", 64), "known": ("bool",),
                "remaining_pct": ("optional_number", 0, 100), "reset_ts": ("optional_string", 40),
                "remaining_abs": ("optional_number", 0, None)}},
    "shed": {"array": "by_route", "max_rows": 12,
        "fields": {"n_sheds": ("count",), "served_free_n": ("count",), "paid_n": ("count",),
                   "avoided_overage_usd": ("amount",), "quota_preserved_usd": ("amount",)},
        "row": {"from_lane": ("nonblank", None), "to_lane": ("nonblank", None),
                "class": ("enum", ("overage", "quota", "proactive")), "n": ("count",),
                "served_free_n": ("count",), "counterfactual_usd": ("amount",)}},
    "decisions": {"array": "by_route", "max_rows": 24, "fields": {"n": ("count",)},
        "row": {"requested_model": ("nullable_string", 64), "requested_effort": ("nullable_string", 64),
                "chosen_model": ("nullable_string", 64), "chosen_effort": ("nullable_string", 64),
                "reason_class": ("enum", ("paid-overage-admission", "proactive-shed", "quota-admission",
                                           "best-value", "substitution", "pinned", "other")),
                "n": ("count",), "billed_usd": ("amount",), "counterfactual_usd": ("amount",),
                "savings_usd": ("number",)}},
    "overage": {"array": "by_month", "max_rows": 6,
        "fields": {"on_overage_now": ("bool",), "observed_windows": ("count",)},
        "row": {"month": ("month",), "billed_overage_usd": ("amount",)}},
}
_STATUS_SAFE_INTEGER_MAX = 2 ** 53 - 1


def saas_connection():
    """Resolved SaaS connection (saas.json overlaid by env). See config.saas_config()."""
    return config.saas_config()


def _client_version():
    try:
        from spendguard.platform._version import __version__
        return __version__
    except Exception:
        return "0"


def ready():
    """(ok, reason). ok only if enabled AND a url is set AND a key is set — i.e. we COULD talk to a server."""
    c = saas_connection()
    if not c.get("enabled"):
        return False, "saas.enabled is off (set it on once the server exists)"
    if not c.get("url"):
        return False, "saas.url is unset (point it at the server, e.g. https://llmspendguard.com)"
    if not c.get("api_key"):
        return False, "saas.api_key is unset (set SPENDGUARD_SAAS_KEY or saas.json)"
    return True, "configured"


def _require_safe_url(base):
    """Refuse to send the Bearer org key anywhere but https or a REAL loopback host. The bug this closes:
    base.startswith("http://localhost") also matches "http://localhost.evil.com" (and "http://127.0.0.1.attacker
    .com" for the 127.0.0.1 prefix), so a planted repo-local `.spendguard.json` `url` could exfiltrate the org
    key in cleartext or SSRF an internal host. Parse the HOST and match it exactly; https is always allowed, http
    only for localhost / 127.0.0.1 / ::1."""
    u = urllib.parse.urlparse(base)
    loopback = (u.hostname or "").lower() in ("localhost", "127.0.0.1", "::1")
    if not (u.scheme == "https" or (u.scheme == "http" and loopback)):
        raise RuntimeError(f"refusing to send the saas key to a non-https url ({base[:40]}…) — set saas.url to "
                           f"https:// (http is allowed only for a loopback host: localhost / 127.0.0.1 / ::1)")


def _sanitize_ledger_day_totals_for_server(payload):
    """Exclude invalid ledger rows using the server's exact non-negative, finite-number contract.

    This is deliberately loud and row-granular: one corrupt row must not make the strict server reject every good
    row in the push, while the excluded evidence (especially real billed spend) must never disappear silently.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("day_totals"), list):
        return payload
    valid_rows = []
    excluded = 0
    for row in payload["day_totals"]:
        violations = []
        if isinstance(row, dict):
            for field in _LEDGER_NONNEGATIVE_NUMBER_FIELDS:
                value = row.get(field)
                if value is not None and (isinstance(value, bool) or not isinstance(value, numbers.Real)
                                          or not math.isfinite(value) or value < 0):
                    violations.append(f"{field}={value!r}")
        if not violations:
            valid_rows.append(row)
            continue
        excluded += 1
        identity = "/".join(str(row.get(k) or "?") for k in
                            ("day", "provider", "model", "channel", "project"))
        consequence = ("this may drop REAL billed spend from this sync" if row.get("billed") is not False
                       else "this drops estimated subscription value from this sync")
        print(f"[spendguard] WARNING: EXCLUDED invalid /v1/ledger row {identity}: "
              f"{', '.join(violations)}; {consequence}. Fix the source data and retry.", file=sys.stderr)
    if not excluded:
        return payload
    sanitized = dict(payload)
    sanitized["day_totals"] = valid_rows
    return sanitized


def _status_contract_rule_valid(value, rule, present=True):
    kind = rule[0]
    if kind.startswith("optional_") and (not present or value is None):
        return True
    if kind == "nullable_string" and value is None:
        return present
    if not present:
        return False
    if kind == "bool":
        return isinstance(value, bool)
    if kind in ("nonblank", "nullable_string", "optional_string"):
        return (isinstance(value, str) and (kind != "nonblank" or bool(value.strip()))
                and (rule[1] is None or len(value.encode("utf-16-le", errors="surrogatepass")) // 2 <= rule[1]))
    if kind == "month":
        return isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}", value) is not None
    if kind == "enum":
        return value in rule[1]
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        return False
    try:
        if not math.isfinite(value):
            return False
    except OverflowError:
        return False
    if kind == "count":
        return value >= 0 and value <= _STATUS_SAFE_INTEGER_MAX and value == int(value)
    if kind == "amount":
        return value >= 0
    if kind == "optional_number":
        return value >= rule[1] and (rule[2] is None or value <= rule[2])
    return kind == "number"


def _status_contract_violations(item, fields):
    if not isinstance(item, dict):
        return ["object: expected object"]
    return [f"{field}={item.get(field)!r}: {rule}" for field, rule in fields.items()
            if not _status_contract_rule_valid(item.get(field), rule, field in item)]


def _sanitize_status_snapshots(payload):
    if not isinstance(payload, dict):
        return payload, []
    result, warnings = dict(payload), []
    for name, contract in _STATUS_SERVER_CONTRACT.items():
        if name == "source" or result.get(name) is None:
            continue
        snapshot = result[name]
        problems = _status_contract_violations(snapshot, contract["fields"])
        rows = snapshot.get(contract["array"]) if isinstance(snapshot, dict) else None
        if not isinstance(rows, list):
            problems.append(f"{contract['array']}: expected array")
        if problems:
            warnings.append(f"EXCLUDED {name} snapshot: {', '.join(problems)}")
            result.pop(name)
            continue
        valid = []
        for index, row in enumerate(rows):
            violations = _status_contract_violations(row, contract["row"])
            if index >= contract["max_rows"]:
                violations.append(f"{contract['array']}: max_rows={contract['max_rows']}")
            if violations:
                warnings.append(f"EXCLUDED {name} row {index} {row!r}: {', '.join(violations)}")
            else:
                valid.append(row)
        result[name] = {**snapshot, contract["array"]: valid}
    for warning in warnings:
        print(f"[spendguard] WARNING: {warning}", file=sys.stderr)
    return result, warnings


def _status_reset_timestamp(value):
    if value is None:
        return None
    if not isinstance(value, (str, numbers.Real)) or isinstance(value, bool):
        raise ValueError("expected epoch number or ISO-8601 timestamp")
    from ..store import ledger_utc_instant
    return ledger_utc_instant(value).isoformat()


def _request(method, path, payload=None, timeout=15):
    """Speak the contract. Raises RuntimeError with a clear message if not ready or the server is unreachable.
    Returns parsed JSON on success."""
    if method == "POST" and path == "/v1/ledger":
        payload = _sanitize_ledger_day_totals_for_server(payload)
    elif method == "POST" and path == "/v1/status":
        payload, status_warnings = _sanitize_status_snapshots(payload)
    ok, reason = ready()
    if not ok:
        raise RuntimeError(f"spendguard SaaS not connected: {reason}")
    c = saas_connection()
    base = c["url"].rstrip("/")
    # The Bearer key (the org identity) rides every request, so the destination must be trusted. `saas_config`
    # overlays a repo-local `.spendguard.json` walking up the tree — a planted `url` could exfiltrate the key or
    # SSRF an internal host. Require https:// (localhost exempt for dev) — never send the key in cleartext / to an IP.
    _require_safe_url(base)
    url = base + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {c['api_key']}")
    req.add_header("X-Spendguard-Client", _client_version())
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=config.ssl_context()) as r:
            body = r.read().decode()
            result = json.loads(body) if body else {}
            if method == "POST" and path == "/v1/status" and status_warnings:
                result["warnings"] = status_warnings
            return result
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"server {e.code} on {method} {path}: {e.read().decode()[:200]}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"server unreachable ({c['url']}): {e.reason} — the server repo may not be running yet")


def ping():
    """Liveness check against the server (GET /v1/health)."""
    return _request("GET", "/v1/health")


def fetch_models(model=None, provider=None, timeout=8):
    """The org-authoritative, daily-fresh model catalog from the server (GET /v1/models) — the "first place to check"
    for a model's capabilities + upper bounds + price + mode (the server's daily LiteLLM cron keeps it current). Returns
    {model_id: row} (row: {provider, mode, max_input_tokens, max_output_tokens, price, capabilities}), or None when the
    server is unconfigured / unreachable so the caller FALLS BACK to the local LiteLLM sync. FAIL-OPEN by design — the
    server is an optional fresher-source, never a dependency; a deliberate spend/deadline stop still propagates. $0 (a
    read). `model` / `provider` narrow the query server-side."""
    import urllib.parse as _up
    q = "&".join(k + "=" + _up.quote(v) for k, v in (("model", model), ("provider", provider)) if v)
    try:
        r = _request("GET", "/v1/models" + ("?" + q if q else ""), timeout=timeout)
    except Exception as e:
        import spendguard.manage.admission.admission_accessors as _g
        if _g.resolve_is_deliberate_stop(e):
            raise                                    # a refusal/deadline is never downgraded to a silent fallback
        return None                                  # unconfigured / unreachable → the caller uses its local sync
    models = r.get("models") if isinstance(r, dict) else None
    if not isinstance(models, list):
        return None
    return {m["model_id"]: m for m in models if isinstance(m, dict) and m.get("model_id")}


def sync_catalog_overlay(timeout=8):
    """Pull the server's spendguard-CURATED catalog overlay (GET /v1/models?curated=1) into the local
    catalog_synced.json that model_catalog._load_records layers ABOVE the shipped floor (the data-plane T2 client
    half). A curated fact the server carries — a new embed batch ceiling, a verified price — then reaches THIS install
    with no package release. FAIL-OPEN: server unconfigured / unreachable → returns 0 and LEAVES the existing overlay
    untouched (never wipes a good overlay with nothing); a deliberate spend/deadline stop propagates. Returns the
    number of curated models written. Each record's embedded, source-owned as_of is preserved verbatim and never
    restamped by this client. $0 (a read)."""
    import spendguard.manage.admission.admission_accessors as _g
    from ..catalog_price_authoring import merge_synced_catalog_layer
    try:
        r = _request("GET", "/v1/models?curated=1", timeout=timeout)
    except Exception as e:
        if _g.resolve_is_deliberate_stop(e):
            raise                                    # a refusal/deadline is never downgraded to a silent skip
        return 0                                     # unconfigured / unreachable → keep the existing overlay
    models = r.get("models") if isinstance(r, dict) else None
    if not isinstance(models, dict) or not models:
        return 0                                     # nothing curated served yet → do NOT overwrite a good overlay with empty
    return merge_synced_catalog_layer(models)


def contributor():
    """Who this install attributes its spend to (member_ref) — the REAL billable/rollup user, identified by the
    email each teammate sets in their repo config (one org key is shared across teammates' repos). NEVER empty:
    explicit email/string → git user.email → a stable persisted anonymous id (`usr_<hex>`). An email doubles as
    the alert target; an auto-id still gives clean per-user attribution + billing. Set your ORG email so the server
    maps you to your SaaS member + can email you alerts. (Set via `spendguard init` or saas.json `contributor`.)"""
    c = saas_connection()
    v = (c.get("contributor") or "").strip()
    if v:
        return v.lower()[:128]
    try:
        import subprocess
        e = subprocess.run(["git", "config", "user.email"], capture_output=True, text=True, timeout=2).stdout.strip()
        if e:
            return e.lower()[:128]
    except Exception:
        pass
    return config.machine_id()   # persisted usr_<hex> — never empty, no user@host leak


def identity_for_org(org, default=None):
    """PER-USER attribution: the contributor (member_ref) for a given ORG. So a spend unit attributed agentically to
    an org also carries the right USER — e.g. a vast.ai box classified to Ensight → ash@ensight.ai, while Healiom
    work → ash@healiom.com — even though one machine pushes both. Config-driven (`identities` map {org: email}); NO
    hardcoding. Falls back to the connection contributor when an org isn't mapped."""
    ids = saas_connection().get("identities") or {}
    if isinstance(ids, dict) and org:
        for k, v in ids.items():
            if str(k).lower() == str(org).lower() and v:
                return str(v).lower()[:128]
    return (default or contributor())


def contributor_ok():
    """(ok, reason) — is the contributor identity adequate for the CURRENT SaaS mode?

    Only matters when enabled AND visibility != private (i.e. per-user spend is actually leaving this machine).
    Then a real EMAIL is REQUIRED: the server bills + rolls up BY contributor email, so an anonymous usr_<hex>
    would create a phantom member and the org would mis-/under-attribute spend. Fix (happy path): `spendguard saas
    link` (verifies + persists your org email). Solo/local dashboards that don't need per-person mapping can opt out
    with SPENDGUARD_ALLOW_ANON=1."""
    import os
    c = saas_connection()
    if not c.get("enabled") or c.get("visibility", "private") == "private":
        return True, "n/a (not pushing per-user data)"
    if os.environ.get("SPENDGUARD_ALLOW_ANON") == "1":
        return True, "anonymous id allowed (SPENDGUARD_ALLOW_ANON=1)"
    if config.is_email(contributor()):
        return True, "contributor email set"
    return False, ("contributor is not an email — the server bills/rolls up by email, so an anon id can't map to "
                   "your member. Fix: `spendguard saas link` (verifies it) or set saas.contributor. "
                   "Solo/local? export SPENDGUARD_ALLOW_ANON=1")


def _persist_contributor(email):
    """Write the verified contributor email to the USER-level ~/.spendguard/saas.json (applies across the user's
    repos; repo-local .spendguard.json can still override). Idempotent."""
    import json as _j
    p = config.saas_path()
    try:
        cfg = _j.loads(p.read_text()) if p.exists() else {}
    except Exception:
        cfg = {}
    cfg["contributor"] = (email or "").lower()[:128]
    try:
        config.HOME.mkdir(parents=True, exist_ok=True)
        p.write_text(_j.dumps(cfg, indent=2))
        return True
    except Exception as e:
        # A FAILED WRITE IS REPORTED, NOT SWALLOWED. link() calls this AFTER a teammate has signed in and
        # approved in the browser, then tells the user they are linked — while the verified email was never
        # persisted. The next command says "not linked" again with nothing to explain it, and the identity
        # this whole attribution model rests on is quietly missing. Returning the outcome lets link() say
        # what actually happened; the exception is still not raised, because losing the approval to a
        # traceback would be worse than losing the file.
        import sys as _sys
        _sys.stderr.write(f"[saas] WARN could NOT persist the verified contributor to {p} "
                          f"({type(e).__name__}: {str(e)[:80]}) — this install will still read as unlinked. "
                          f"Set saas.contributor by hand, or fix the permissions on that path.\n")
        return False


def link(open_browser=True, timeout=900):
    """Device-link this install to the org: start a link with the org key, a teammate approves in the browser
    (Clerk sign-in), then we write their VERIFIED email as the contributor — no hand-editing config. Free, no spend."""
    ok, reason = ready()
    if not ok:
        return {"error": f"not connected: {reason} — set the org key in saas.json/.spendguard.json first"}
    try:
        start = _request("POST", "/v1/link/start", {})
    except Exception as e:
        return {"error": str(e)}
    code, url, dt = start.get("code"), start.get("link_url"), start.get("device_token")
    interval = int(start.get("poll_interval", 3))
    print(f"\n  Approve this device at:\n    {url}\n  (verify the code there matches:  {code} )\n")
    if open_browser:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass
    print("  waiting for approval…  (Ctrl-C to cancel)", flush=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(interval)
        try:
            r = _request("POST", "/v1/link/poll", {"device_token": dt})
        except Exception:
            continue
        st = r.get("status")
        if st == "approved":
            em = r.get("email")
            # "SAVED TO ..." IS ONLY TRUE IF IT SAVED. The teammate has just signed in and approved; telling
            # them it is stored when the write failed sends them away believing the link is done, and every
            # later command reads as unlinked with nothing to explain it.
            if _persist_contributor(em):
                print(f"\n  ✓ linked as {em}\n    saved to {config.saas_path()} — this is now your "
                      f"contributor across all repos.")
                return {"linked": em}
            print(f"\n  ⚠ approved as {em}, but it could NOT be saved to {config.saas_path()}.\n"
                  f"    The approval was real; the record of it was not. Set saas.contributor there by hand, "
                  f"or fix that path's permissions and re-run `spendguard saas link`.")
            return {"linked": em, "persisted": False,
                    "error": f"approved but not persisted to {config.saas_path()}"}
        if st in ("expired", "denied"):
            return {"error": f"link {st} — re-run `spendguard saas link`"}
    return {"error": "timed out waiting for approval"}


def _org_projects(org):
    """All project slugs the shared taxonomy maps to `org` — so a connection pushes EVERY project the AGENTIC
    attribution mints under its org (concept-model, medical-taxonomy, …), not a hand-maintained list that drifts
    from reality (the bug that dropped 80% of the corrected attribution from the push). Empty set on any failure."""
    if not org:
        return set()
    try:
        from .. import attribution
        ptmap = attribution.project_team_map(attribution.taxonomy()[0])
        return {p for p, (o, _t) in ptmap.items() if (o or "").lower() == str(org).lower()}
    except Exception:
        return set()


def _project_filter(c):
    """Which project(s) THIS connection pushes → so one shared ledger can serve several repos/orgs without
    cross-attributing. ORG-BASED when `org` is set (every taxonomy project the AGENTIC attribution maps to that org —
    so newly-minted projects like concept-model/medical-taxonomy are never silently dropped); else the explicit
    `projects`/`project` list (legacy back-compat); None = push all.

    The account OWNER (owns_account) also absorbs the reconciled 'unattributed' residual (provider truth − Σ attributed)
    — the gap belongs to whoever owns the provider account. In legacy static mode it also pulls in spendguard's own
    meta (project 'llm-spendguard', kind='meta'); in ORG mode it does NOT — 'llm-spendguard' is a real project the
    taxonomy assigns to its own org (Ensight), so it rides with THAT org's connection, never leaking cross-org."""
    org = (c.get("org") or "").strip()
    if org:                              # ORG-BASED (authoritative): every project the taxonomy maps to this org
        base = _org_projects(org)
        if c.get("owns_account"):
            base.add("unattributed")     # owner absorbs the residual gap (NOT llm-spendguard — that's Ensight's project)
        return base                      # fail-CLOSED: an empty/typo'd org pushes NOTHING, never cross-org push-all
    # ── legacy static-list mode (no `org` configured) ──
    ps = c.get("projects")
    if isinstance(ps, list) and ps:
        base = set(str(x).strip().lower() for x in ps if x)
    elif c.get("project"):
        base = {str(c["project"]).strip().lower()}
    else:
        return None                      # nothing configured at all → push everything (legacy default)
    if c.get("owns_account"):
        base.add("llm-spendguard")       # spendguard's own meta rides with the account owner in legacy mode
        base.add("unattributed")
    return base


def _row_uid(row):
    """Client-side mirror of the server's core.mjs rowUid — MUST stay byte-identical so a local row and its server
    row share one id (cross-check). key = 'v1|member_ref|project(lower)|day|provider|model|kind|channel' → sha1[:24].
    A `team` (chat rows) is appended as '|team:<lower>' so teamless rows keep their v1 ids (back-compat)."""
    import hashlib
    parts = ["v1", row.get("member_ref") or "", str(row.get("project") or "").lower(),
             row.get("day") or "", row.get("provider") or "", row.get("model") or "",
             row.get("kind") or "workload", row.get("channel") or "batch"]
    if row.get("team"):
        parts.append("team:" + str(row["team"]).lower())
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:24]


# ── PURE transforms (fetch→transform→load): the scrubbing + filter + shaping live here, no network/DB, so they're
#    unit-testable on their own (tests/test_saas_payload.py). The thin shells below do the I/O (budget/guard read,
#    contributor/conn resolve) then hand off; push_rollup does the send. Same map/reduce shape as reconcile/report.

def build_rollup_rows(raw, ref, flt):
    """Ledger dim-rows → scrubbed /v1 day_totals. `flt` = a set of projects this connection owns (None = push all).
    Filters out other projects (no cross-attribution), maps local kind (batch|realtime|meta) → server kind
    (workload|meta) + channel, $ → micros, stamps the contributor `ref` (except the reconciled 'unattributed' gap),
    and computes the cross-check uid. Emits ONLY the contract fields — never prompts/content (scrub by construction)."""
    out = []
    est_excluded = []                     # est-VALUE rows kept OUT of the actual-$ axis — TRACED, never silently dropped
    for r in raw:
        proj = (r.get("project") or "").lower()
        if flt is not None and proj not in flt:
            continue                      # not this connection's project — don't cross-attribute
        k = (r.get("kind") or "workload").lower()
        if k == "est_chat" or r.get("billed") is False:
            # est-VALUE never on the actual-$ axis (defense in depth — by_dims already excludes it in SQL; this
            # guards any other caller / a future est-value source). It is not lost: it rides the est-value axis
            # (chat loop + lane_value). Recorded so the exclusion is observable, not an untraced continue.
            est_excluded.append(f"{proj}/{r.get('provider')}:{r.get('model')}={r.get('cost')}")
            continue
        row = {
            "day": r["day"], "provider": r.get("provider") or "?", "model": r.get("model") or "?",
            "kind": "meta" if k == "meta" else "workload",
            "channel": "realtime" if k == "realtime" else "batch",
            "spend_micros": round(float(r.get("cost", 0)) * 1_000_000),
            "calls": int(r.get("calls", 0)),
            # TOKENS — the server's day_rollups already stores + serves in_tokens/out_tokens/cached_in_tokens (its
            # unit-economics view was starved because this push omitted them). NOT part of the uid (see _row_uid), so
            # adding them never shifts the cross-check id; a re-push UPSERTS the tokens onto the same row.
                          "in_tokens": None if r.get("in_tok") is None else int(r["in_tok"]),
                          "out_tokens": None if r.get("out_tok") is None else int(r["out_tok"]),
                          "cached_in_tokens": None if r.get("cache_read_tok") is None else int(r["cache_read_tok"]),
            "member_ref": "" if proj == "unattributed" else ref,   # reconciled gap has no known contributor
            "project": proj,
        }
        row["uid"] = _row_uid(row)        # per-row id, local↔server cross-check (server recomputes + verifies)
        out.append(row)
    if est_excluded:                      # surface the deliberate exclusion so it is auditable, never invisible
        import sys as _sys
        print(f"[spendguard] build_rollup_rows: kept {len(est_excluded)} est-VALUE row(s) OFF the actual-$ push "
              f"(est-value rides its own axis): {', '.join(est_excluded[:8])}"
              f"{' …' if len(est_excluded) > 8 else ''}", file=_sys.stderr)
    return out


def build_guarded_rows(rows, base):
    """Guarded cumulant rows → scrubbed /v1 guarded_totals. `base` = this connection's project scope:
      · a non-empty set → push only those projects;
      · an EMPTY set    → no scope configured, push ALL of this install's own guarded rows (guarded sources are never
                          meta/unattributed, so it doesn't widen like the ledger filter);
      · **None**        → an org WAS configured but resolved to NO projects (lookup failed / maps nothing) → push
                          NOTHING. None is NOT "push all": that would over-share every project under an unresolved org
                          (the fail-open leak). The empty-set and None cases must never collapse (state-collapse doctrine).
    Cumulants pass through (they add → the server recovers the distribution at any scope)."""
    if base is None:
        return []                                  # org configured but unresolved → refuse to push (never over-share)
    out = []
    out_of_scope = []                              # rows dropped as not-this-connection's-project — TRACED, never a silent continue
    for r in rows:
        proj = (r.get("project") or "").lower()
        if base and proj not in base:
            out_of_scope.append(f"{proj}/{r.get('source')}={r.get('n')}")
            continue
        out.append({"day": r["day"], "project": proj, "source": r["source"], "n": int(r["n"]),
                    "k1": r["k1"], "k2": r["k2"], "k3": r["k3"], "k4": r["k4"]})
    if out_of_scope:                               # surface the deliberate scope filter so it is auditable, never invisible
        import sys as _sys
        print(f"[spendguard] build_guarded_rows: dropped {len(out_of_scope)} guarded row(s) OUTSIDE this "
              f"connection's {len(base)}-project scope: {', '.join(out_of_scope[:8])}"
              f"{' …' if len(out_of_scope) > 8 else ''}", file=_sys.stderr)
    return out


def _conn_project_base(c):
    """The connection's own project scope for the guarded filter (no meta/unattributed widening). Three distinct returns
    that MUST NOT collapse (state-collapse doctrine):
      · a non-empty set → the explicit scope (every taxonomy project under `org`, or the explicit projects/project list);
      · **None**        → an org WAS configured but resolved to NO projects (lookup failed / maps nothing). This is NOT
                          empty-means-all: returning an empty set here would over-share EVERY project under an unresolved
                          org (the fail-open leak). None ⇒ the caller refuses to push (see `_guarded_rows`).
      · an EMPTY set    → NO scope configured at all (no org, no projects, no project) → push this install's own guarded
                          rows (guarded sources are never meta/unattributed, so it doesn't widen like the ledger filter)."""
    org = (c.get("org") or "").strip()
    if org:
        return _org_projects(org) or None    # org set but unresolved → None (refuse), never empty=push-all
    ps = c.get("projects")
    if isinstance(ps, list) and ps:
        return set(str(x).strip().lower() for x in ps if x)
    if c.get("project"):
        return {str(c["project"]).strip().lower()}
    return set()


def _rollup_rows(since=None):
    """I/O shell: read the local ledger (DB) + resolve contributor/filter, then hand to build_rollup_rows (pure). A DB
    READ FAILURE is surfaced LOUD and RE-RAISED (F1) — never an empty result masquerading as an empty ledger (the twin
    of _guarded_rows). push_rollup must not send an incomplete roll-up, and crosscheck must not misread every server
    row as server_only, because the local read hiccuped. The ledger auto-creates, so by_dims returns [] on a fresh
    install; only a genuine locked/corrupt-DB failure reaches the except, and that must fail loud, not push nothing."""
    import sys as _sys
    import spendguard.manage.admission.admission_accessors as budget
    try:
        raw = budget.resolve_by_dims(since=since)
    except Exception as e:
        print(f"[spendguard] _rollup_rows: FAILED to read the local ledger ({e!r}) — refusing to build a roll-up from "
              "an empty read (an empty read is not an empty ledger). Fix the ledger read first.", file=_sys.stderr)
        raise
    return build_rollup_rows(raw, contributor(), _project_filter(saas_connection()))


def _guarded_rows(since=None):
    """I/O shell: read guarded cumulants (DB), resolve the connection's project scope, then hand to build_guarded_rows
    (pure). Two silent-absence traps are closed here:
      · a DB READ FAILURE is surfaced LOUD and RE-RAISED (F1) — an empty result must never masquerade as 'no cumulants'
        (the guarded table auto-creates, so `by_dims_guarded` returns [] on a fresh install; only a genuine
        locked/corrupt-DB failure reaches the except, and that must fail loud, not push an empty guarded set);
      · a None scope (org configured but resolved to NO projects) is a MISCONFIGURATION surfaced loud — the push then
        sends nothing rather than over-sharing every project under an unresolved org (the fail-open leak)."""
    import sys as _sys
    from .. import guard
    try:
        rows = guard.by_dims_guarded(since=since)
    except Exception as e:
        print(f"[spendguard] _guarded_rows: FAILED to read guarded cumulants from the local ledger ({e!r}) — "
              "refusing to push an empty guarded set (an empty push is not 'no cumulants'). Fix the ledger read first.",
              file=_sys.stderr)
        raise
    base = _conn_project_base(saas_connection())
    if base is None:                               # org set but unresolved → refuse to push (loud, not a silent empty)
        print("[spendguard] _guarded_rows: org is configured but resolved to NO projects — NOT pushing guarded "
              "cumulants (refusing to over-share every project under an unresolved org). Check the org↔project map.",
              file=_sys.stderr)
        return []
    return build_guarded_rows(rows, base)


def push_rollup(since=None, dry=False):
    """Push this machine's per-day spend roll-up + GUARDED cumulants (NOT per-call, NOT prompts), stamped with the
    contributor so the server can roll up per user → team → org. Honors visibility: no-op note if private.
    dry=True returns the payload without sending (offline-testable)."""
    c = saas_connection()
    if not c.get("enabled"):
        # contributor_ok() returns (True, "n/a") when the connection is DISABLED — it means "don't check the
        # contributor", NOT "the contributor is adequate". Without this guard, a disabled connection with a
        # non-private visibility would read that True as consent and push an ANONYMOUS contributor. A disabled
        # connection never pushes.
        return {"skipped": "saas connection not enabled — nothing leaves this machine"}
    if c.get("visibility", "private") == "private":
        return {"skipped": "visibility=private — nothing leaves this machine"}
    cok, cwhy = contributor_ok()
    if not cok:
        return {"skipped": cwhy}   # don't push un-attributable rows (phantom member)
    from ..store.spend_search.ledger_read_accessors import resolve_ledger_bound_utc_calendar_day
    savings_since = None
    if since is not None:
        savings_since = resolve_ledger_bound_utc_calendar_day(since, "since")
    rows = _rollup_rows(since=since)
    payload = {"visibility": c.get("visibility"), "day_totals": rows,
               "guarded_totals": _guarded_rows(since=savings_since)}
    if since is None:               # FULL push → declare a complete-set REPLACE per (channel, billed) so the server
        sel = {}                    # prunes this contributor's orphaned rows (from re-classification / re-derivation)
        for r in rows:              # → re-syncs can't re-stack into a double-count. Windowed pushes (since set) don't.
            sel[(r.get("channel") or "batch", bool(r.get("billed", True)))] = True
        payload["replace"] = [{"channel": ch, "billed": b} for (ch, b) in sel]
    if dry:
        return payload
    return _request("POST", "/v1/ledger", payload)


def push_insights():
    """Push SCRUBBED insight abstracts (reuses share.py's scrub). Honors visibility."""
    c = saas_connection()
    if c.get("visibility", "private") == "private":
        return {"skipped": "visibility=private — nothing leaves this machine"}
    cok, cwhy = contributor_ok()
    if not cok:
        return {"skipped": cwhy}
    try:
        from . import share
        abstracts = share.scrubbed_abstracts() if hasattr(share, "scrubbed_abstracts") else []
    except Exception:
        abstracts = []
    try:
        return _request("POST", "/v1/insights", {"abstracts": abstracts})
    except RuntimeError as e:
        # the server may not implement insights yet — don't let it break the spend roll-up sync
        if " 404" in str(e) or " 405" in str(e):
            return {"skipped": "server has no /v1/insights endpoint yet"}
        raise


def push_calibration(cells=None):
    """Push this install's learned-estimator SUFFICIENT STATISTICS — per (label, model, transport,
    quantity) only {n, p50, p90}: aggregate ratios, never prompts, outputs, or raw calls. Labels ride
    through de-id like every text egress. The server aggregates across members so the whole org's
    history becomes each member's PRIOR (`spendguard calibrate fetch`). Honors visibility."""
    c = saas_connection()
    if c.get("visibility", "private") == "private":
        return {"skipped": "visibility=private — nothing leaves this machine"}
    cok, cwhy = contributor_ok()
    if not cok:
        return {"skipped": cwhy}
    if cells is None:
        from .. import calibrate
        cells = calibrate.cell_stats()
    if not cells:
        return {"skipped": "no calibration cells yet — run some gated work first"}
    try:
        return _request("POST", "/v1/calibration", {"member": contributor(), "cells": cells})
    except RuntimeError as e:
        # an older server may not implement calibration yet — never break the sync loop over it
        if " 404" in str(e) or " 405" in str(e):
            return {"skipped": "server has no /v1/calibration endpoint yet"}
        raise


def fetch_calibration():
    """Pull the ORG-AGGREGATED calibration cells (n-weighted across members). The caller
    (calibrate.fetch_shared) caches them; estimate() uses them as the shrinkage PRIOR — the org's
    experience under your local stats, never instead of them."""
    try:
        return _request("GET", "/v1/calibration")
    except RuntimeError as e:
        if " 404" in str(e) or " 405" in str(e):
            return {"skipped": "server has no /v1/calibration endpoint yet", "cells": []}
        raise


def push_workdone(since=None, by="month", dry=False):
    """Push the WORK-DONE roll-up — git commit subjects + LLM batch-intent counts per period·project — so the
    dashboard reads "spent $X, here's what got done." Tier-1: deterministic + FREE (no diffs, no prompts). Honors
    visibility (private → no-op) and the connection's project filter. Monthly periods by default, to match the
    dashboard's current-month view. dry=True returns the payload without sending (offline-testable)."""
    c = saas_connection()
    if c.get("visibility", "private") == "private":
        return {"skipped": "visibility=private — nothing leaves this machine"}
    cok, cwhy = contributor_ok()
    if not cok:
        return {"skipped": cwhy}
    from .. import workdone, deid
    flt = _project_filter(c)
    summaries = {str(k).lower(): v for k, v in workdone.load_summaries().items()}   # scrubbed "what was accomplished"
    work = []
    for r in workdone.rollup_workdone(since=since, by=by):
        proj = (r.get("project") or "").lower()
        if flt is not None and proj not in flt:
            continue                      # not this connection's project — don't cross-attribute
        work.append({
            "period": r["period"], "project": proj,
            "active_days": int(r.get("active_days") or 0),
            "n_commits": int(r.get("n_commits") or 0),
            "n_batch_calls": int(r.get("n_batch_calls") or 0),
            # de-id at the wire: commit subjects are RAW git text and the summary is an LLM digest only
            # *instructed* to scrub — neither is a guarantee, so both pass through the deterministic floor.
            "commits": [deid.redact(str(s)[:200], configuration_value_getter=config._cfg_get) for s in (r.get("commits") or [])][:100],
            "intents": {str(k): int(v) for k, v in (r.get("intents") or {}).items()},
            "summary": deid.redact(summaries.get(proj, ""), configuration_value_getter=config._cfg_get),   # caged on-device digest (empty until `workdone --summarize --run`)
        })
    if not work:
        return {"skipped": "no work in range for this connection's project(s)"}
    if dry:
        return {"work": work}
    try:
        return _request("POST", "/v1/work", {"work": work})
    except RuntimeError as e:
        if " 404" in str(e) or " 405" in str(e):
            return {"skipped": "server has no /v1/work endpoint yet"}
        raise


def _build_status_lane_snapshot():
    from spendguard.platform import platform_accessors
    rows, warnings = [], []
    for row in platform_accessors.resolve_lane_headroom(do_fetch=False):
        if not isinstance(row, dict):
            rows.append(row)
            continue
        clean = {key: row[key] for key in
                 ("lane", "provider", "known", "remaining_pct", "reset_ts", "remaining_abs") if key in row}
        if "reset_ts" in clean:
            try:
                clean["reset_ts"] = _status_reset_timestamp(clean["reset_ts"])
            except (ValueError, OverflowError, OSError) as error:
                warnings.append(f"EXCLUDED lane_usage row {clean.get('lane')!r}: reset_ts: {error}")
                continue
        rows.append(clean)
    if not rows:
        return None, warnings
    return {"asof": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "by_lane": rows}, warnings


def push_status(dry=False):
    """Push this contributor's GATE-COVERAGE + PRICING-DRIFT snapshot → the server's /v1/status. Powers the org
    'X of N seats gated' panel (PRD #3) + the price-drift flag (PRD #6). Scrubbed: a `gated` bool (does THIS
    interpreter auto-enforce the gate at startup — the honest per-seat signal, probed in a clean subprocess so the
    CLI's own install() doesn't mask it), interpreter counts, and {model, pct} drift vs OpenRouter. No paths/$.
    Honors visibility + the contributor-email requirement. Graceful if the server lacks the endpoint."""
    c = saas_connection()
    if c.get("visibility", "private") == "private":
        return {"skipped": "visibility=private — nothing leaves this machine"}
    cok, cwhy = contributor_ok()
    if not cok:
        return {"skipped": cwhy}
    build_warnings = []
    gated, total_g, total = None, 0, 0
    try:
        from spendguard.platform import platform_accessors as _platform_accessors
        import sys as _sys
        _ver, has, enf = _platform_accessors.resolve__probe(_sys.executable)
        if has:
            gated = bool(enf); total = 1; total_g = 1 if enf else 0
    except Exception as error:
        build_warnings.append(f"FAILED gate coverage snapshot builder: {error}")
    drift = []
    try:                                                    # free, read-only OpenRouter price drift; tolerate offline
        rows, _m, _t = _execution_accessors.resolve_cross_check_openrouter()
        for model, oi, ri, oo, ro, flag in rows:
            if flag == "DRIFT":
                base = ri if ri else oi          # reference price, ours as fallback — NOT `... or 1e-9`: a real zero
                if not base:                     # (e.g. embedding out=0) divided by 1e-9 yields a bogus astronomical %
                    continue                     # neither price is meaningful → no drift % to report, skip the row
                drift.append({"model": model, "pct": round(100 * abs((oi or 0) - (ri or 0)) / base)})
    except Exception as error:
        build_warnings.append(f"FAILED pricing drift snapshot builder: {error}")
    shed = decisions = overage_status = lane_usage = None
    try:                                                    # shed-effectiveness snapshot (scrubbed: lane names + counts
        from .. import guard                                 # + $ only, no prompts/paths/$spend). Powers the org "shed
        _s = guard.shed_summary()                           # effectiveness" panel. Upserted per member like the rest.
        if _s.get("n_sheds"):
            shed = {"n_sheds": _s["n_sheds"], "served_free_n": _s.get("served_free_n"), "paid_n": _s.get("paid_n"),
                    "avoided_overage_usd": _s.get("avoided_overage_usd"), "quota_preserved_usd": _s.get("quota_preserved_usd"),
                    "by_route": (_s.get("by_route") or [])}   # bounded — top routes by counterfactual $
    except Exception as error:
        build_warnings.append(f"FAILED shed snapshot builder: {error}")
    try:
        lane_usage, lane_warnings = _build_status_lane_snapshot()
        build_warnings.extend(lane_warnings)
    except Exception as error:
        build_warnings.append(f"FAILED lane_usage snapshot builder: {error}")
    try:
        _d = guard.decision_rollup()
        if _d.get("n"):
            decisions = _d
    except Exception as error:
        build_warnings.append(f"FAILED decisions snapshot builder: {error}")
    try:
        from .. import overage
        _o = overage.current_overage_status()
        by_month = [{"month": month, "billed_overage_usd": dollars}
                    for month, dollars in list((_o.get("real_overage_by_month_usd") or {}).items())]
        if _o.get("on_overage_now") or by_month:
            overage_status = {"on_overage_now": _o.get("on_overage_now", False),
                              "observed_windows": _o.get("observed_overage_windows", 0),
                              "by_month": by_month}
    except Exception as error:
        build_warnings.append(f"FAILED overage snapshot builder: {error}")
    payload = {"member_ref": contributor(), "gated": gated,
               "interpreters": {"gated": total_g, "total": total}, "drift": drift[:50], "client": _client_version()}
    if shed:
        payload["shed"] = shed
    if decisions:
        payload["decisions"] = decisions
    if overage_status:
        payload["overage"] = overage_status
    if lane_usage:
        payload["lane_usage"] = lane_usage
    payload, contract_warnings = _sanitize_status_snapshots(payload)
    for warning in build_warnings:
        print(f"[spendguard] WARNING: {warning}", file=sys.stderr)
    warnings = build_warnings + contract_warnings
    if dry:
        if warnings:
            payload["warnings"] = warnings
        return payload
    try:
        result = _request("POST", "/v1/status", payload)
        if warnings:
            result["warnings"] = warnings + result.get("warnings", [])
        return result
    except RuntimeError as e:
        if " 404" in str(e) or " 405" in str(e):
            return {"skipped": "server has no /v1/status endpoint yet"}
        raise


def pull_insights(scope="team"):
    """Pull pooled (scrubbed) learnings as LOW-TRUST priors needing local corroboration."""
    return _request("GET", f"/v1/insights?scope={scope}")


# ── server-triggered work (PULL model): the server enqueues intents; we drain + run them locally on sync ──
def pull_commands():
    """Pending commands the server enqueued for this key's scope (reconcile / retag / review / full)."""
    return _request("GET", "/v1/commands")


def complete_command(cmd_id, result):
    """Report a command's (scrubbed) outcome and mark it done."""
    return _request("POST", "/v1/commands/complete", {"id": cmd_id, "result": result})


def pull_taxonomy():
    """GET the org's CANONICAL org→team×project taxonomy → cache locally as chat.org_taxonomy (so `chat classify`
    uses the SAME structure as the rest of the org). Returns the server payload {version, taxonomy}."""
    try:
        t = _request("GET", "/v1/taxonomy")
    except Exception as e:
        return {"error": str(e)}
    if t and t.get("taxonomy"):
        import json as _j
        p = config.CONFIG_JSON
        try:
            cfg = _j.loads(p.read_text()) if p.exists() else {}
        except Exception:
            cfg = {}
        cfg.setdefault("chat", {})["org_taxonomy"] = {"version": t.get("version", 1), **(t["taxonomy"] or {})}
        config.HOME.mkdir(parents=True, exist_ok=True)
        p.write_text(_j.dumps(cfg, indent=2))
        config._cfg._cache = None
    return t


def pull_policy():
    """GET the org/team's EFFECTIVE spending caps (server-set, by class × window, each advisory or enforced) → cache
    into config.json `policy` so the gate applies them on the next call: advisory = the org's SUGGESTION (the dev's
    local cap still wins — partner, not supervisor); enforced = a hard ceiling the local config can only tighten,
    never loosen. Best-effort; never raises. Returns the server payload {caps, asof}."""
    try:
        pol = _request("GET", "/v1/policy")
    except Exception as e:
        return {"error": str(e)}
    if isinstance(pol, dict) and "caps" in pol:
        import json as _j, datetime as _dt
        p = config.CONFIG_JSON
        try:
            cfg = _j.loads(p.read_text()) if p.exists() else {}
        except Exception:
            cfg = {}
        cfg["policy"] = {"caps": pol.get("caps") or {}, "asof": pol.get("asof"),
                         "pulled_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")}
        config.HOME.mkdir(parents=True, exist_ok=True)
        p.write_text(_j.dumps(cfg, indent=2))
        config._cfg._cache = None
    return pol


def push_taxonomy():
    """POST the local chat.taxonomy UP as the org canonical (curator action — version bumps server-side)."""
    tx = config._cfg_get("chat", "taxonomy", None)
    if not tx:
        return {"skipped": "no local chat.taxonomy to push (run `spendguard chat discover --run` first)"}
    return _request("POST", "/v1/taxonomy", {"taxonomy": tx, "member_ref": contributor()})


def run_commands(since=None):
    """Drain the server's command queue and run each LOCALLY (the data + context live here), then report a
    SCRUBBED result. FREE today: reconcile (provider-vs-local leak) + deterministic re-tag. The LLM-residual
    re-tag is gated/estimate-first (tag.estimate_llm_retag) and never auto-runs here. `attribute` = an ORG REQUEST
    to run the chat-attribution loop: adopt the org taxonomy + run IF the member already consented (chat.enabled);
    otherwise record the request as awaiting consent (never force-enables a member's personal-session adapter)."""
    ok, reason = ready()
    if not ok:
        return {"skipped": f"not connected: {reason}"}
    try:
        cmds = (pull_commands() or {}).get("commands", [])
    except Exception as e:
        return {"error": str(e)}
    ran = []
    for c in cmds:
        kind = c.get("kind")
        res = {}
        reconciliation_incomplete = False
        try:
            if kind in ("reconcile", "full"):
                from .. import ledger_sync
                rec = ledger_sync.reconcile_into_ledger(since=since)   # writes provider-truth gap into the ledger
                reconciliation_incomplete = not rec.get("complete", False)
                res.update(_saas_reconciliation_command_result(rec))
            if kind in ("retag", "full"):
                from .. import tag
                res["retagged"] = tag.retag_deterministic()
                res["ambiguous"] = tag.ambiguous_count()   # remainder an LLM pass could resolve (gated, separate)
            if kind == "attribute":                        # ORG REQUEST: run the chat-attribution loop (consent-gated)
                from .. import chat as _chat
                pull_taxonomy()                            # adopt the org's canonical taxonomy first
                if _chat._chat_enabled():
                    res["loop"] = _chat.loop(run=True, quiet=True)   # member already consented → run + sync
                    res["status"] = "running"
                else:
                    _set_state(chat_request_pending=True,
                               chat_requested_by=(c.get("params") or {}).get("by") or c.get("requested_by") or "")
                    res["status"] = "awaiting_consent"     # surfaced via `spendguard chat status`; consent = `chat accept`
            if kind in ("reconcile", "retag", "full") and not reconciliation_incomplete:
                push_rollup(since=since)                    # re-push the corrected/reconciled ledger
            complete_command(c["id"], res)
            ran.append({"id": c["id"], "kind": kind, "result": res})
        except Exception as e:
            ran.append({"id": c["id"], "kind": kind, "error": str(e)})
    return {"ran": ran} if ran else {"skipped": "no pending commands"}


def _saas_reconciliation_command_result(rec):
    evidence = {key: rec[key] for key in ("period", "standing_gap")}
    audit = rec.get("audit", rec.get("coverage_audit", {}))
    if "anthropic_standing_gap" in audit:
        evidence["anthropic_standing_gap"] = audit["anthropic_standing_gap"]
        evidence["anthropic_batch_coverage"] = audit.get("anthropic", {})
    if not rec.get("complete", False):
        return {"complete": False, **evidence, "errors": rec.get("errors", {}),
                "audit_errors": {name: source["error"] for name, source in rec.get("audit", {}).items()
                                 if isinstance(source, dict) and "error" in source}}
    return {"complete": True, **evidence, "coverage": rec["coverage"],
            "provider_total": rec["provider_total"], "leak_usd": rec["ungoverned"]}


# ── cadence: how often we push (config saas.sync_interval), tracked in saas_state.json ──
def _state():
    try:
        return json.loads(config.saas_state_path().read_text())
    except Exception:
        return {}


def _set_state(**kw):
    def merge_saas_state_fields(current):
        return {**current, **kw} if isinstance(current, dict) else dict(kw)
    update_saas_state_serialized(merge_saas_state_fields)


def update_saas_state_serialized(mutate):
    """Serialize read-modify-write operations across sync processes."""
    try:
        import fcntl
        path = config.saas_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(path.suffix + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                config.update_json(path, mutate, quarantine_unparseable=True)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    except Exception:
        pass


class SaasCadenceWaitingReason(str):
    """The configured interval has not yet elapsed."""


class SaasCadenceDeferredResult(dict):
    """A sync skipped solely because its next scheduled time has not arrived."""


def due():
    """(is_due, reason). Due if sync_interval != off AND (never synced OR interval elapsed since last_sync)."""
    interval = saas_connection().get("sync_interval", "daily")
    secs = _INTERVAL_SECONDS.get(interval)
    if secs is None:
        return False, "sync_interval=off (manual only)"
    last = _state().get("last_sync", 0)
    # This measures the age of the last sync persisted by an earlier process.
    elapsed = time.time() - last
    if elapsed >= secs:
        return True, ("never synced" if not last else f"{int(elapsed)//3600}h since last sync (interval {interval})")
    return False, SaasCadenceWaitingReason(f"next sync in ~{int((secs - elapsed)//3600)}h (interval {interval})")


SAAS_SYNC_PHASE_NAMES = (
    "plan_usage_basis", "readiness", "instance_history", "prices", "catalog", "balances", "headroom", "due", "contributor",
    "batch_reconciliation", "realtime_reconciliation", "resources", "trust", "rollup", "insights", "workdone",
    "status", "commands", "policy", "truth", "chat", "lane_value", "signal", "validation", "verify", "state",
)
SAAS_SYNC_PHASE = SimpleNamespace(**{name: name for name in SAAS_SYNC_PHASE_NAMES})
SAAS_SYNC_RECONCILIATION_PHASES = (SAAS_SYNC_PHASE.batch_reconciliation, SAAS_SYNC_PHASE.realtime_reconciliation)
SAAS_SCAN_PROGRESS_INTERVAL_SECONDS = 1.0


def measure_saas_reconciliation_phase(durations, phase, operation, **kwargs):
    """Measure an attempted reconciliation, including a failed attempt."""
    started = time.monotonic()
    try:
        import psutil
        identity = {"create_time": repr(psutil.Process(os.getpid()).create_time()), "psutil_version": psutil.__version__}
    except Exception:
        identity = {"create_time": None, "psutil_version": None}
    progress = {"phase": phase, "pid": os.getpid(), "started_at": time.time(), "finished_at": None, **identity}
    record_saas_sync_phase_progress(progress)
    try:
        if operation is refresh_saas_plan_usage_basis:
            last_scan_progress = [0.0]
            def record_plan_scan_progress(files_done, files_total, bytes_read):
                now = time.monotonic()
                if files_done != files_total and now - last_scan_progress[0] < SAAS_SCAN_PROGRESS_INTERVAL_SECONDS:
                    return
                last_scan_progress[0] = now
                progress.update(files_done=files_done, files_total=files_total, bytes_read=bytes_read)
                record_saas_sync_phase_progress(dict(progress))
            kwargs["progress"] = record_plan_scan_progress
        return operation(**kwargs)
    finally:
        if durations is not None:
            durations[phase] = time.monotonic() - started
        record_saas_sync_phase_progress({**progress, "finished_at": time.time()})


def record_saas_sync_phase_progress(progress):
    """Keep the latest attempt for each declared phase in the existing bounded state."""
    def merge_saas_phase_progress(current):
        current = current if isinstance(current, dict) else {}
        history = current.get("sync_phase_history")
        history = {name: value for name, value in history.items() if name in SAAS_SYNC_PHASE_NAMES} if isinstance(history, dict) else {}
        history[progress["phase"]] = progress
        return {**current, "sync_phase": progress, "sync_phase_history": history}
    update_saas_state_serialized(merge_saas_phase_progress)


def sync(if_due=False, since=None):
    """Run the sync with one fresh recovery point for its destructive steps."""
    from spendguard.manage.admission import admission_accessors
    token = admission_accessors._recovery_run.set({})
    try:
        durations = {}
        _set_state(sync_phase_history={})
        result = _sync_with_recovery_scope(if_due=if_due, since=since, phase_durations=durations)
        result["phase_wall_seconds"] = {phase: durations[phase] for phase in SAAS_SYNC_PHASE_NAMES if phase in durations}
        return result
    finally:
        admission_accessors._recovery_run.reset(token)


def _saas_sync_reconciliation_failure(reconciliation):
    if reconciliation.get("errors") or (not reconciliation.get("complete", False) and not reconciliation.get("skipped")):
        return {"skipped": "reconciliation incomplete — push blocked", "reconciliation": reconciliation}
    return None


def _saas_sync_chat_result(chat, run_chat):
    return run_chat() if chat._chat_enabled() else {"skipped": "chat not enabled"}


def refresh_saas_plan_usage_basis(progress=None):
    """Refresh each receipt source independently from its local report computation."""
    import importlib
    from spendguard.generate.spend_capture.plan_usage_basis import PLAN_USAGE_BASIS_WRITERS, CLAUDE_CODE_SOURCE
    from spendguard.analyze.spend_reporting import spend_reporting_accessors
    cache_path = spend_reporting_accessors.resolve__receipt_aggregate_cache_path()
    try:
        records = json.loads(cache_path.read_text()).get("est_value_by_source") or {}
    except FileNotFoundError:
        records = {}
    except Exception as error:
        return {source: {"skipped": f"basis cache unreadable: {error}"} for source in PLAN_USAGE_BASIS_WRITERS}
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    result = {}
    for source, (module_name, writer_name) in PLAN_USAGE_BASIS_WRITERS.items():
        try:
            if (records.get(source) or {}).get("asof") == today:
                result[source] = {"skipped": "basis already current"}
                continue
            writer = getattr(importlib.import_module(module_name), writer_name)
            if source == CLAUDE_CODE_SOURCE and progress is not None:
                writer(progress=progress)
            else:
                writer()
            result[source] = {"stamped": True}
        except Exception as error:
            result[source] = {"skipped": str(error)}
    return result


def sync_provisional_served_catalog_phase(catalog_refresh):
    """Keep the scheduled catalog result even when its cached provisional merge fails."""
    try:
        from ..store.reference_data import catalog_price_authoring as _catalog_price_authoring
        catalog_refresh["provisional_catalog"] = _catalog_price_authoring.sync_provisional_served_catalog_layer()
    except Exception as error:
        catalog_refresh["provisional_catalog"] = {"error": str(error)}


def _sync_with_recovery_scope(if_due=False, since=None, phase_durations=None):
    """Push spend roll-up + insights + work-done. With if_due=True (cron/report), no-op unless the interval has
    elapsed. Always safe: not-connected / private / not-due all return a note instead of raising."""
    def timed_saas_sync_phase(phase, operation, **kwargs):
        return measure_saas_reconciliation_phase(phase_durations, phase, operation, **kwargs)

    plan_usage_basis = timed_saas_sync_phase(SAAS_SYNC_PHASE.plan_usage_basis, refresh_saas_plan_usage_basis)
    ok, reason = timed_saas_sync_phase(SAAS_SYNC_PHASE.readiness, ready)
    if not ok:
        return {"skipped": f"not connected: {reason}", "plan_usage_basis": plan_usage_basis}
    try:                                                  # record GPU instances EVERY run (cheap, free) so a frequent
        from .. import resources as _r                     # scheduler captures short-lived/destroyed instances even
        timed_saas_sync_phase(SAAS_SYNC_PHASE.instance_history, _r.record_instance_history)
    except Exception:
        pass
    prices = {}
    try:                                                  # keep the LiteLLM price layer fresh (self-limits to once per
        from .. import sync as _price_sync                 # pricing.refresh_days) so unit/ft:/new-model rates price
        prices = timed_saas_sync_phase(SAAS_SYNC_PHASE.prices, _price_sync.refresh_if_stale)
    except Exception:
        pass
    catalog_refresh = {}
    try:                                                  # and the live model-catalog (self-limits to once per
        from ..store.reference_data import reference_data_accessors as _reference_data_accessors
        catalog_refresh = timed_saas_sync_phase(SAAS_SYNC_PHASE.catalog, _reference_data_accessors.resolve_refresh_catalog_if_stale)
    except Exception as _ce:
        catalog_refresh = {"error": str(_ce)[:120]}       # SURFACED, never silent — a refresh that didn't happen
    #                                                       must be visible in the sync result (see out["catalog"])
    sync_provisional_served_catalog_phase(catalog_refresh)
    balances_refresh = {}
    try:                                                  # and per-vendor metered balances (self-limits to once per
        from .. import balances as _balances               # balances.refresh_hours) so routing can prefer idle
        balances_refresh = timed_saas_sync_phase(SAAS_SYNC_PHASE.balances, _balances.refresh_balances_if_stale)
    except Exception as _be:
        balances_refresh = {"error": str(_be)[:120]}      # SURFACED in out["balances"], never silent
    headroom_refresh = {}
    try:                                                  # and the per-lane QUOTA HEADROOM snapshot (self-limits to
        from spendguard.platform import platform_accessors as _platform_accessors
        headroom_refresh = timed_saas_sync_phase(SAAS_SYNC_PHASE.headroom, _platform_accessors.resolve_refresh_headroom_if_stale)
    except Exception as _he:
        headroom_refresh = {"error": str(_he)[:120]}      # SURFACED in out["headroom"], never silent
    if if_due:
        d, why = timed_saas_sync_phase(SAAS_SYNC_PHASE.due, due)
        if not d:
            result = {"skipped": why, "plan_usage_basis": plan_usage_basis}
            return SaasCadenceDeferredResult(result) if isinstance(why, SaasCadenceWaitingReason) else result
    cok, cwhy = timed_saas_sync_phase(SAAS_SYNC_PHASE.contributor, contributor_ok)
    if not cok:
        return {"skipped": cwhy, "plan_usage_basis": plan_usage_basis}   # one clear message, not three skip-notes
    try:
        from .. import ledger_sync
        with ledger_sync.reconciliation_anthropic_legacy_refresh_scope():
            reconciliation = timed_saas_sync_phase(SAAS_SYNC_PHASE.batch_reconciliation, ledger_sync.reconcile_into_ledger, since=since)
        reconciliation_failure = _saas_sync_reconciliation_failure(reconciliation)
        if reconciliation_failure:
            return {**reconciliation_failure, "plan_usage_basis": plan_usage_basis}
        timed_saas_sync_phase(SAAS_SYNC_PHASE.realtime_reconciliation, ledger_sync.reconcile_realtime, since=since)
    except Exception as e:
        return {"skipped": "reconciliation failed — push blocked", "reconciliation": {"error": str(e)},
                "plan_usage_basis": plan_usage_basis}
    # work-done needs no gap-fill reconcile: it's re-derived from git + the call corpus (complete, idempotent push).
    try:                                                  # remote-compute (vast.ai GPU) → same org/project as LLM
        from .. import resources as _resources
        res = timed_saas_sync_phase(SAAS_SYNC_PHASE.resources, _resources.sync)
    except Exception as e:
        res = {"skipped": f"resources unavailable: {str(e)[:80]}"}
    # PRE-PUSH TRUST GATE (fail-closed): never push a ledger that's far above provider billing — that's the
    # double-count signature. The 2x prod incident is exactly what this stops at the source.
    tg = {}
    try:
        from .. import trust
        tg = timed_saas_sync_phase(SAAS_SYNC_PHASE.trust, trust.trust_report, since=since, with_server=False)
        if tg.get("ledger_verdict", {}).get("level") == "alarm":
            return {"skipped": "TRUST GATE — push blocked", "trust": tg["ledger_verdict"]["msg"],
                    "plan_usage_basis": plan_usage_basis,
                    "fix": "run `spendguard trust` + `spendguard reconcile-ledger`; do not push until recorded ≈ provider-billed"}
    except Exception:
        pass   # trust check must never *break* the sync — only block a clearly-bad one
    out = {"plan_usage_basis": plan_usage_basis,
           "reconciliation": _saas_reconciliation_command_result(reconciliation),
           "rollup": timed_saas_sync_phase(SAAS_SYNC_PHASE.rollup, push_rollup, since=since),
           "insights": timed_saas_sync_phase(SAAS_SYNC_PHASE.insights, push_insights),
           "workdone": timed_saas_sync_phase(SAAS_SYNC_PHASE.workdone, push_workdone, since=since),
           "status": timed_saas_sync_phase(SAAS_SYNC_PHASE.status, push_status),
           "resources": res, "commands": timed_saas_sync_phase(SAAS_SYNC_PHASE.commands, run_commands, since=since), "trust": tg.get("ledger_verdict"),
           "prices": prices, "catalog": catalog_refresh, "balances": balances_refresh, "headroom": headroom_refresh,
           "policy": timed_saas_sync_phase(SAAS_SYNC_PHASE.policy, pull_policy)}
    try:                                                  # provider-truth totals (keys stay local) → the server's
        from .. import truth as _truth                     # monthly close statement reconciles ledger vs these
        out["truth"] = timed_saas_sync_phase(SAAS_SYNC_PHASE.truth, _truth.push_truth, since=since)
    except Exception as e:
        out["truth"] = {"skipped": f"truth push: {str(e)[:80]}"}
    try:                                                  # claude.ai chat attribution loop (only if opted in)
        from .. import chat as _chat
        out["chat"] = timed_saas_sync_phase(SAAS_SYNC_PHASE.chat, _saas_sync_chat_result,
                                            chat=_chat, run_chat=lambda: _chat.loop(run=True, quiet=True))
    except Exception as e:
        out["chat"] = {"skipped": f"chat loop: {str(e)[:80]}"}
    try:                                                  # ledger-valued lanes (gemini/zai) plan VALUE → the est-value
        from .. import lane_value as _lane_value           # dashboards (the client half of the server's EST_VALUE_CHANNELS)
        out["lane_value"] = timed_saas_sync_phase(SAAS_SYNC_PHASE.lane_value, _lane_value.sync)
    except Exception as e:
        out["lane_value"] = {"skipped": f"lane_value sync: {str(e)[:80]}"}
    try:                                                  # per (project·intent·model) EFFICIENCY SIGNAL — cost + quality
        from . import signal as _signal                   # ($/good-result) + waste + tokens → /v1/signal → the server's
        out["signal"] = timed_saas_sync_phase(SAAS_SYNC_PHASE.signal, _signal.push_signal)
        #                                                   the separate `spendguard signal push`; now it rides the sync
        #                                                   so intent-level cost+quality flows on the normal cadence.
    except Exception as e:
        import spendguard.manage.admission.admission_accessors as _g
        if _g.resolve_is_deliberate_stop(e):
            raise                                         # a spend refusal / deadline HALTS the sync — never downgraded
        out["signal"] = {"skipped": f"signal push: {str(e)[:80]}"}
    try:                                                  # AUTO-FRESH living insights vs the CURRENT corpus every
        from .. import validate as _validate               # sync (cheap, deterministic, NO LLM) — re-checks each
        out["validated"] = timed_saas_sync_phase(SAAS_SYNC_PHASE.validation, _validate.validate, verbose=False)
    except Exception:                                     # so stale advice sinks without a manual `spendguard validate`.
        pass
    try:                                                  # FORENSIC SELF-CHECK rides the sync: with the catalog now
        from .. import verify as _verify                   # fresh, confirm every money path still holds — model ids
        _vd = timed_saas_sync_phase(SAAS_SYNC_PHASE.verify, _verify.verify_system, probe=False)
        _bad = {"bad_model_ids": [r["spec"] for r in _vd["preflight"] if not r["usable"]],
                "broken_failover": [r["lane"] for r in _vd["fallback"] if not r["ok"]],
                "missing_keys": [k["lane"] for k in _vd["keys"] if not k["ok"]]}
        out["verify"] = {"ok": _vd["ok"], **_bad}
        if not _vd["ok"]:                                 # a broken money path is an ALERT, surfaced like uid-drift
            out["verify_alert"] = ("VERIFY FAILED — " + "; ".join(p for p in (
                f"stale/unpriced model ids {_bad['bad_model_ids']}" if _bad["bad_model_ids"] else "",
                f"broken failover {_bad['broken_failover']}" if _bad["broken_failover"] else "",
                f"missing keys {_bad['missing_keys']}" if _bad["missing_keys"] else "") if p)
                + " — run `spendguard verify` for detail")
    except Exception as _ve:
        out["verify"] = {"error": str(_ve)[:120]}         # SURFACED, never silent — a check that didn't run is visible
    # UID-DRIFT early warning: the server recomputes each row's uid (rowUid) and counts disagreements with the client's
    # _row_uid. A nonzero count means the two algorithms have drifted → rows RE-KEY (insert-as-new instead of update)
    # = silent double-count. It otherwise lives only in this transient push response; surface it loudly here so the
    # daily sync / status shows it. The durable guard is the cross-repo parity test (tests/test_uid_parity.py).
    _um = sum(int((out.get(k) or {}).get("uid_mismatches") or 0)
              for k in ("rollup", "resources", "workdone", "chat", "lane_value")
              if isinstance(out.get(k), dict))
    if _um:
        out["uid_mismatches"] = _um
        out["alert"] = (f"uid MISMATCH x{_um}: client _row_uid disagrees with server rowUid — rows may re-key "
                        f"(double-count). The uid algorithms have drifted; check core.mjs rowUid vs saas._row_uid.")
    # This persists the last sync instant for later processes.
    timed_saas_sync_phase(SAAS_SYNC_PHASE.state, _set_state, last_sync=time.time())
    return out


# est-VALUE channels (billed=false): claude-code / claude-ai usage value. These are NOT in the local actual-$ ledger
# (they're re-derived from transcripts + pushed by the chat loop, idempotently), so crosscheck — which models the
# ACTUAL-$ axis (batch · realtime · GPU) — must EXCLUDE them from the server side, else every est-value row reads as
# a false 'server_only' and in_sync is permanently False. The est-value axis is reconciled by the chat loop, not here.
_EST_VALUE_CHANNELS = {"claude-code", "claude-ai"}


def _is_actual_row(row):
    """True if a server ledger row is on the ACTUAL-$ axis (what crosscheck's local set models). Prefer the explicit
    `billed` flag when the server provides it; fall back to the channel convention for older servers (pre-billed-in-GET)."""
    b = row.get("billed")
    if b is not None:
        return bool(b)
    return (row.get("channel") or "") not in _EST_VALUE_CHANNELS


def crosscheck(since=None):
    """Cross-check the LOCAL ACTUAL-$ ledger against the SERVER, row by row, via the per-row uid. GET /v1/ledger (this
    key's scope) and diff vs locally-computed rows → matched · value-drift · local-only (pushed-but-missing or never
    pushed) · server-only (stale, should be pruned). Scoped to the ACTUAL-$ axis (batch · realtime · GPU); est-VALUE
    rows (claude-code/claude-ai, billed=false) are excluded — they're reconciled by the chat loop, not here, so they'd
    otherwise read as false server_only. The trust layer over the sync. Free (no spend)."""
    if since is None or since == "":
        since = config.month_start_utc()
    from spendguard.store.spend_search import bind_ledger_time_bound, normalize_ledger_time_bound
    since = bind_ledger_time_bound(normalize_ledger_time_bound(since, "since"))
    ok, reason = ready()
    if not ok:
        return {"error": f"not connected: {reason}"}
    local = {r["uid"]: r for r in _rollup_rows(since=since)}        # LLM ledger rows (actual-$)
    gpu_ok = True                                                   # can we VERIFY GPU rows this run?
    try:                                                            # + GPU rows (resilient: a vast.ai flake → history)
        from .. import resources
        gpu_rows = resources.sync(dry=True).get("day_totals", [])
        for r in gpu_rows:
            local[r["uid"]] = r
        # GPU source is "dark" only if we derived NOTHING and have no live-or-recorded instance to derive from —
        # then we can't tell a server GPU row from stale, so don't call it server_only (it'd false-fail in_sync).
        if not gpu_rows and not resources._all_instances():
            gpu_ok = False
    except Exception:
        gpu_ok = False
    try:
        resp = _request("GET", "/v1/ledger?" + urllib.parse.urlencode({"since": since}))
    except Exception as e:
        return {"error": str(e)}
    srv = {row["uid"]: row for row in (resp.get("rows") or []) if _is_actual_row(row)}   # ACTUAL-$ axis only
    _is_gpu = lambda row: (row.get("provider") == "vastai") or (row.get("kind") == "gpu")
    matched = 0
    drift, local_only, server_only, gpu_unverified = [], [], [], []
    for uid, lr in local.items():
        if uid in srv:
            sm, lm = int(srv[uid].get("spend_micros") or 0), int(lr.get("spend_micros") or 0)
            if abs(sm - lm) > 1:
                drift.append({"uid": uid, "project": lr.get("project"), "day": lr.get("day"),
                              "local_usd": round(lm / 1e6, 2), "server_usd": round(sm / 1e6, 2), "version": srv[uid].get("version")})
            else:
                matched += 1
        else:
            local_only.append({"uid": uid, "project": lr.get("project"), "day": lr.get("day"),
                               "usd": round(int(lr.get("spend_micros") or 0) / 1e6, 2)})
    for uid, sr in srv.items():
        if uid not in local:
            row = {"uid": uid, "project": sr.get("project"), "day": str(sr.get("day")),
                   "usd": round(int(sr.get("spend_micros") or 0) / 1e6, 2), "version": sr.get("version")}
            # GPU source unreachable this run → can't confirm vastai rows; bucket as UNVERIFIED, never false server_only
            (gpu_unverified if (not gpu_ok and _is_gpu(sr)) else server_only).append(row)
    out = {"since": since, "local_rows": len(local), "server_rows": len(srv),
           "matched": matched, "value_drift": len(drift), "local_only": len(local_only), "server_only": len(server_only),
           "in_sync": not (drift or local_only or server_only),       # gpu_unverified ≠ out-of-sync (couldn't check)
           "samples": {"value_drift": drift[:10], "local_only": local_only[:10], "server_only": server_only[:10]}}
    if gpu_unverified:                                               # surface, don't hide: GPU couldn't be cross-checked
        out["gpu_unverified"] = len(gpu_unverified)
        out["note"] = "GPU source unreachable — vastai rows not cross-checked this run (not counted as drift)"
        out["samples"]["gpu_unverified"] = gpu_unverified[:10]
    return out


def print_saas_status():
    c = saas_connection()
    ok, reason = ready()
    _, why = due()
    print("spendguard SaaS (team/org roll-up) — client seam")
    print(f"  enabled      : {c.get('enabled')}")
    print(f"  url          : {c.get('url') or '(unset)'}")
    print(f"  api_key      : {'***set***' if c.get('api_key') else '(unset)'}  (server maps this key to your team/org)")
    print(f"  visibility   : {c.get('visibility', 'private')}  (private = nothing leaves this machine)")
    cok, cwhy = contributor_ok()
    print(f"  contributor  : {'🟢' if cok else '🔴'} {contributor() or '(unresolved)'}  (member_ref — your org email maps you to your SaaS member)"
          + ("" if cok else f"\n                 ⚠ {cwhy}"))
    print(f"  sync_interval: {c.get('sync_interval', 'daily')}  — {why}")
    print(f"  config file  : {config.saas_path()}")
    print(f"  status       : {'🟢 ' + reason if ok else '⚪ ' + reason}")
    print("  note         : the server is a SEPARATE repo (llmspendguard.com) — this is the ready-to-connect client.")
    return 0


def _saas_period_start_argument(argv):
    token = registered_cli_option_token('saas/--since')
    return next((value for flag, value in zip(argv, argv[1:]) if flag == token), None)


def cmd(argv=None):
    argv = argv or []
    sub = argv[0] if argv else "status"
    if sub in ("status", ""):
        return print_saas_status()
    if sub in ("ping", "test"):
        ok, reason = ready()
        if not ok:
            print(f"not connected: {reason}"); return 1
        try:
            print("server health:", ping()); return 0
        except Exception as e:
            print(f"ping failed: {e}"); return 1
    if sub == "sync":                                 # respects cadence with --if-due (cron/report-safe)
        r = sync(if_due=registered_cli_option_token('saas/--if-due') in argv)
        print("sync:", r)
        return 0 if "skipped" not in r or isinstance(r, SaasCadenceDeferredResult) else 1
    if sub == "push":                                 # force a push now (ignores cadence); --dry = print payload, no send
        if registered_cli_option_token('saas/--dry') in argv:
            print(json.dumps(push_rollup(dry=True), indent=2)); return 0
        try:
            print("rollup:", push_rollup()); print("insights:", push_insights()); return 0
        except Exception as e:
            print(f"push failed: {e}"); return 1
    if sub == "reconcile":                            # reconcile the LOCAL ledger to provider-billed truth (free)
        from .. import ledger_sync
        since = _saas_period_start_argument(argv)
        print("reconcile:", ledger_sync.reconcile_into_ledger(since=since))
        return 0
    if sub == "reattribute":                          # correct charges whose provider disagrees with the registry
        # budget.resolve_reattribute_providers had NO CALLER ANYWHERE. It is the corrective for the gate's old
        # `"anthropic" if model.startswith("claude") else "openai"` inference, which put 695 rows and $30.26
        # of Moonshot and z.ai spend on the OpenAI line — and `saas reconcile` compares the ledger to
        # provider billing PER PROVIDER, so that mis-attribution makes one provider look over-billed and
        # another under-billed forever. The fix existed, was tested, was documented, and could not be run.
        # Dry by default, like every other mutation here: `--apply` to write.
        import spendguard.manage.admission.admission_accessors as budget
        r = budget.resolve_reattribute_providers(apply=registered_cli_option_token('saas/--apply') in argv)
        print(f"reattribute: {r}")
        if not (registered_cli_option_token('saas/--apply') in argv):
            print("  (dry run — nothing written. Re-run with --apply to correct the rows.)")
        return 0
    if sub == "audit":                                # triple-check completeness: every batch accounted (free)
        from .. import ledger_sync
        import json as _j
        since = _saas_period_start_argument(argv)
        result = ledger_sync.audit_completeness(since=since)
        print(_j.dumps(result, indent=2))
        return 0
    if sub in ("crosscheck", "verify"):               # row-by-row local↔server diff via per-row uid (free)
        import json as _j
        print(_j.dumps(crosscheck(), indent=2))
        return 0
    if sub == "link":                                 # device-link: approve in browser → verified email = contributor
        r = link(open_browser=registered_cli_option_token('saas/--no-open') not in argv)
        if "error" in r:
            print("link failed:", r["error"]); return 1
        return 0
    if sub == "commands":                             # drain + run server-enqueued work (reconcile / re-tag)
        print("commands:", run_commands())
        return 0
    if sub == "pull":
        scope = argv[1] if len(argv) > 1 else "team"
        try:
            r = pull_insights(scope); print(f"pulled {len(r.get('abstracts', []))} abstract(s) (scope={scope})"); return 0
        except Exception as e:
            print(f"pull failed: {e}"); return 1
    print("usage: spendguard saas [status|ping|link|sync [--if-due]|push [--dry]|reconcile|audit|crosscheck|commands|pull [team|org]]")
    return 1


_saas_accessors.set__conn_project_base_resolver(lambda *args, **kwargs: _conn_project_base(*args, **kwargs))
_saas_accessors.set__project_filter_resolver(lambda *args, **kwargs: _project_filter(*args, **kwargs))
_saas_accessors.set__request_resolver(lambda *args, **kwargs: _request(*args, **kwargs))
_saas_accessors.set__row_uid_resolver(lambda *args, **kwargs: _row_uid(*args, **kwargs))
_saas_accessors.set__set_state_resolver(lambda *args, **kwargs: _set_state(*args, **kwargs))
_saas_accessors.set__state_resolver(lambda *args, **kwargs: _state(*args, **kwargs))
_saas_accessors.set_contributor_resolver(lambda *args, **kwargs: contributor(*args, **kwargs))
_saas_accessors.set_contributor_ok_resolver(lambda *args, **kwargs: contributor_ok(*args, **kwargs))
_saas_accessors.set_crosscheck_resolver(lambda *args, **kwargs: crosscheck(*args, **kwargs))
_saas_accessors.set_fetch_calibration_resolver(lambda *args, **kwargs: fetch_calibration(*args, **kwargs))
_saas_accessors.set_fetch_models_resolver(lambda *args, **kwargs: fetch_models(*args, **kwargs))
_saas_accessors.set_identity_for_org_resolver(lambda *args, **kwargs: identity_for_org(*args, **kwargs))
_saas_accessors.set_pull_taxonomy_resolver(lambda *args, **kwargs: pull_taxonomy(*args, **kwargs))
_saas_accessors.set_push_calibration_resolver(lambda *args, **kwargs: push_calibration(*args, **kwargs))
_saas_accessors.set_push_taxonomy_resolver(lambda *args, **kwargs: push_taxonomy(*args, **kwargs))
_saas_accessors.set_push_workdone_resolver(lambda *args, **kwargs: push_workdone(*args, **kwargs))
_saas_accessors.set_ready_resolver(lambda *args, **kwargs: ready(*args, **kwargs))
_saas_accessors.set_saas_connection_resolver(lambda *args, **kwargs: saas_connection(*args, **kwargs))
_saas_accessors.set_sync_resolver(lambda *args, **kwargs: sync(*args, **kwargs))
_saas_accessors.set_sync_catalog_overlay_resolver(lambda *args, **kwargs: sync_catalog_overlay(*args, **kwargs))
