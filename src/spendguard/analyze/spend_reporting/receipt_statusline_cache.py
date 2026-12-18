"""Cached tally line used by the receipt status line."""
import time


def _render_cached_statusline(context):
    """The rendered global tally LINE, recomputed at most once per _STATUSLINE_CACHE_S and cached to disk; otherwise
    the cached line is returned. So even the heavy `spendguard receipt --statusline` path does the tally work (ledger
    read + lane-value refresh) at most once per window. The FAST path (the standalone statusline.py the installer
    writes) skips this whole process — it reads the cache directly with no spendguard import."""
    _PREFIX = context["_PREFIX"]
    _STATUSLINE_CACHE_S = context["_STATUSLINE_CACHE_S"]
    _statusline_cache_path = context["_statusline_cache_path"]
    _write_statusline_cache = context["_write_statusline_cache"]
    render_line, tally, config = context["render_line"], context["tally"], context["config"]
    from ...store.money_ledger import receipt_ledger_scope_matches
    if receipt_ledger_scope_matches(config.db_path()):
        # Show live pending state only to its scope; never reuse or publish a
        # cross-scope rendered tally while its inputs are uncommitted.
        return render_line(tally())
    cache = _statusline_cache_path()
    try:
        # This measures age from a file modification time.
        if (time.time() - cache.stat().st_mtime) < float(_STATUSLINE_CACHE_S):
            return cache.read_text()
    except Exception:
        pass
    try:                                          # cache MISS → refresh the ledger-valued lanes, then recompute + store
        from ...analyze.treasury import refresh_receipt_lane_value
        refresh_receipt_lane_value()
    except Exception as error:
        from .receipt_section_output import ReceiptSectionUnavailable
        return f"{_PREFIX}receipt incomplete: lane value refresh unavailable: {ReceiptSectionUnavailable(error).reason}"
    line = render_line(tally())
    _write_statusline_cache(line)
    return line
