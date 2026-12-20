"""How many INPUT tokens a request's content is worth — images and documents included.

THE BUG THIS EXISTS TO KILL. Every estimator used to `json.dumps()` a message's content list and count the
result as text. For a vision request that means counting the **base64 payload** — roughly one token per two
characters of high-entropy data — instead of what the provider actually charges for the picture. Measured
against real Anthropic billing on 2026-07-30:

    200 panels, 448×448   estimated 10,174,860 in-tok · BILLED 234,300   → 26× over
    100 filmstrips, 2240×448  estimated 11,102,016 in-tok · BILLED 173,556 → 23× over

That is not a cosmetic number. The pre-spend cap is compared against it, so **every image batch is refused**
~25× too early and has to be chunked or waved through — which is exactly the moment a gate stops being used.

Providers do not charge for the bytes, they charge for the PIXELS:

  • **Anthropic** — 28px patches, after resizing to the model tier’s edge and visual-token limits.
  • **OpenAI** — tiles: a flat base plus a per-512px-tile cost, after a fit-to-2048 then shortest-side-768
    rescale. `detail: "low"` is the base cost alone, no tiles.

Dimensions come from the image HEADER — the first few dozen bytes — not from decoding the payload: we
base64-decode a small prefix no matter how large the image is. Reading a `\\x89PNG…IHDR` width field is
mechanical format parsing, not a judgement, so it belongs in code (see CLAUDE.md: regex/parsing is for known
shapes; meaning goes to an LLM).

WHEN DIMENSIONS CANNOT BE READ or the model has no rule, the estimate fails explicitly. We never count the
encoded string as text.
"""
import base64
import binascii
import math
import struct
import sys

from ... import config

# Anthropic bills a PDF page as its rendered image + its extracted text; the published range is roughly
# 1,500–3,000 tokens per page. A gate must not under-estimate, so we take the TOP of that range.
PDF_TOKENS_PER_PAGE = 3000

_HEAD_STEPS = (512, 8192, 262144)  # decode this many base64-derived bytes, growing, until dimensions parse
_warned = set()


def _warn(msg):
    """One line per distinct problem — an estimator that warns on every request in an 800-item batch is an
    estimator people learn to ignore."""
    if msg not in _warned:
        _warned.add(msg)
        print(f"[spend_gate] {msg}", file=sys.stderr)


def _cfg_int(section, key, default):
    try:
        return int(config._cfg_get(section, key, default) or default)
    except Exception:
        return default


def fallback_image_tokens():
    """Per-image estimate when the pixels are genuinely unknowable. Same knob the claude.ai adapter uses
    (`chat.image_tokens`), so one setting governs every 'we cannot see the dimensions' path."""
    return _cfg_int("chat", "image_tokens", 1500)


# ── header parsing (format-known, no decoding of the whole payload) ───────────
def _png_dims(b):
    if b[:8] == b"\x89PNG\r\n\x1a\n" and b[12:16] == b"IHDR":
        return struct.unpack(">II", b[16:24])
    return None


def _gif_dims(b):
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return struct.unpack("<HH", b[6:10])
    return None


def _webp_dims(b):
    if b[:4] != b"RIFF" or b[8:12] != b"WEBP":
        return None
    chunk = b[12:16]
    if chunk == b"VP8X" and len(b) >= 30:
        w = int.from_bytes(b[24:27], "little") + 1
        h = int.from_bytes(b[27:30], "little") + 1
        return w, h
    if chunk == b"VP8 " and len(b) >= 30:
        return struct.unpack("<HH", b[26:30])
    if chunk == b"VP8L" and len(b) >= 25:
        bits = int.from_bytes(b[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    return None


def _jpeg_dims(b):
    """Walk the marker segments to the frame header. EXIF thumbnails push SOF well past the first KB, which
    is why the caller grows the decoded prefix instead of assuming a fixed header size."""
    if b[:2] != b"\xff\xd8":
        return None
    i, n = 2, len(b)
    while i + 9 < n:
        if b[i] != 0xFF:
            i += 1
            continue
        marker = b[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg = struct.unpack(">H", b[i + 2:i + 4])[0]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h, w = struct.unpack(">HH", b[i + 5:i + 9])
            return w, h
        i += 2 + seg
    return None


def dims_from_bytes(b):
    """(width, height) from an image header, or None. Order is cheapest-signature-first."""
    for fn in (_png_dims, _gif_dims, _webp_dims, _jpeg_dims):
        try:
            d = fn(b)
        except Exception:
            d = None
        if d and d[0] and d[1]:
            return int(d[0]), int(d[1])
    return None


def _b64_prefix_bytes(data, nbytes):
    """Decode ~nbytes of a base64 string without touching the rest of it — the whole point is that a 12 MB
    image costs the same to measure as a 12 KB one."""
    chars = (nbytes * 4) // 3 + 4
    chunk = "".join(data[:chars].split())          # tolerate wrapped/whitespaced base64
    chunk = chunk[: len(chunk) - (len(chunk) % 4)]
    try:
        return binascii.a2b_base64(chunk)
    except Exception:
        return b""


def dims_from_b64(data):
    for step in _HEAD_STEPS:
        b = _b64_prefix_bytes(data, step)
        if not b:
            return None
        d = dims_from_bytes(b)
        if d:
            return d
        if len(b) < step:                          # we already hold the whole image; growing won't help
            return None
    return None


def _split_data_url(url):
    """('image/png', '<base64>') for a data: URL, else None. Format-known parsing, not a judgement."""
    if not isinstance(url, str) or not url.startswith("data:"):
        return None
    head, _, payload = url.partition(",")
    if ";base64" not in head:
        return None
    return head[5:].split(";", 1)[0].strip().lower() or "", payload


# ── the provider formulas ─────────────────────────────────────────────────────
class ImageTokenRuleMissing(ValueError):
    """No published or measured image token rule applies to this image."""



def _anthropic_patch_tokens(width, height, params):
    """Apply Anthropic's aspect-preserving, patch-budgeted resize before counting patches."""
    patch = params["patch_px"]
    edge = params["max_edge"]
    budget = params["max_patches"]

    def patches(w, h):
        return math.ceil(w / patch) * math.ceil(h / patch)

    def fits(w, h):
        return math.ceil(max(w, h) / patch) * patch <= edge and patches(w, h) <= budget

    if fits(width, height):
        return patches(width, height)
    long_edge, short_edge = max(width, height), min(width, height)
    aspect = long_edge / short_edge
    lo, hi = 1, long_edge
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if fits(mid, max(round(mid / aspect), 1)):
            lo = mid
        else:
            hi = mid
    return patches(lo, max(round(lo / aspect), 1))


def image_input_tokens_with_basis(*, provider: str, model: str, detail: str, width: int, height: int) -> tuple[int, str, str] | None:
    from spendguard.store import reference_data
    if not provider or not model or width <= 0 or height <= 0:
        return None
    rule = reference_data.image_token_rule_for_identity(provider.strip().lower(), model, (detail or "auto").lower())
    if rule is None:
        return None
    params = rule["parameters"]
    if rule["kind"] == "anthropic_patch":
        tokens = _anthropic_patch_tokens(width, height, params)
    elif rule["kind"] == "patch":
        tokens = reference_data.evaluate_image_patch_rule(rule, width, height)
    elif rule["kind"] == "openai_tile":
        tokens = reference_data.evaluate_image_tile_rule(rule, width, height)
    else:
        return None
    return None if tokens is None else (tokens, rule["basis"], rule["source"])


def image_tokens(w, h, provider=None, detail=None, model=None):
    result = image_input_tokens_with_basis(provider=provider, model=model, detail=detail, width=w, height=h)
    if result is None:
        raise ImageTokenRuleMissing(f"No image token rule for provider={provider!r}, model={model!r}, detail={detail!r}, size={w}x{h}")
    return result[0]


def _pdf_pages(data):
    """Page count from a base64 PDF, or None. Cheap structural parse of a known format: prefer the page
    tree's /Count, fall back to counting /Type /Page objects."""
    try:
        raw = base64.b64decode("".join(data.split()), validate=False)
    except Exception:
        return None
    import re
    counts = [int(m) for m in re.findall(rb"/Count\s+(\d+)", raw)]
    if counts:
        return max(counts)
    n = len(re.findall(rb"/Type\s*/Page[^s]", raw))
    return n or None


# ── the walker ────────────────────────────────────────────────────────────────
def _media_of(node):
    """(media_type, b64_data, detail) if this node IS a media payload, else None. Recognised by SHAPE —
    Anthropic's {type: base64, media_type, data} source, OpenAI's image_url / data: URL — never by guessing
    what a long string 'looks like'."""
    if isinstance(node, str):
        d = _split_data_url(node)
        return (d[0], d[1], None) if d else None
    if not isinstance(node, dict):
        return None
    if node.get("type") == "input_image" and node.get("file_id"):
        return ("image/file-reference", str(node["file_id"]), node.get("detail"))
    if node.get("type") == "base64" and node.get("data") is not None:
        return (str(node.get("media_type") or ""), str(node.get("data") or ""), None)
    iu = node.get("image_url")
    if iu is not None:
        detail = node.get("detail")
        if isinstance(iu, dict):
            detail = iu.get("detail", detail)
            iu = iu.get("url")
        d = _split_data_url(iu) if isinstance(iu, str) else None
        return (d[0], d[1], detail) if d else ("", "", detail)     # remote URL → unknown pixels
    src = node.get("source")
    if isinstance(src, str):
        d = _split_data_url(src)
        return (d[0], d[1], node.get("detail")) if d else None
    if isinstance(src, dict):                       # Anthropic {type: image|document, source: {...}}
        if node.get("type") == "image" and src.get("type") == "file" and src.get("file_id"):
            return ("image/file-reference", str(src["file_id"]), node.get("detail"))
        inner = _media_of(src)
        if inner is not None:
            return (inner[0], inner[1], node.get("detail", inner[2]))
        if src.get("type") == "url":                # a URL we will not fetch → pixels unknown
            return ("", "", node.get("detail"))
    return None


def _walk(node, out):
    """Collect ('text', s) and ('media', (media_type, data, detail)) from ANY content shape. Recursive by
    design: tool_result blocks nest images, and new block types keep appearing — a walker that classifies by
    payload shape keeps working when the schema grows, instead of silently reverting to counting base64."""
    m = _media_of(node)
    if m is not None:
        out.append(("media", m))
        return
    if isinstance(node, str):
        out.append(("text", node))
    elif isinstance(node, dict):
        for v in node.values():
            # Only VALUES. The JSON key names are protocol framing, not prompt: the provider tokenizes the
            # content blocks, not the envelope that carried them. Counting them added a couple of tokens per
            # block — harmless in a total, but it destroys the exact identity
            # `count(text+image) - count(text) == image_tokens(w,h)`, which is what makes this testable.
            _walk(v, out)
    elif isinstance(node, (list, tuple)):
        for v in node:
            _walk(v, out)


def count_tokens(content, provider=None, model=None, text_tokens=None, allow_unknown_images=False):
    """INPUT tokens for a message's `content` (a plain string, or a list of blocks).

    `text_tokens` is the caller's text counter (tiktoken where available) so this module never has to own a
    tokenizer. Returns an int; see `count_detail` for the basis."""
    return count_detail(content, provider=provider, model=model, text_tokens=text_tokens,
                        allow_unknown_images=allow_unknown_images)[0]


def count_detail(content, provider=None, model=None, text_tokens=None, allow_unknown_images=False):
    """(tokens, detail) where detail = {images, images_measured, images_fallback, pdf_pages, text_tokens}.
    The counts are what makes a wrong estimate diagnosable instead of mysterious — `spendguard doctor` and
    the pre-spend line print them."""
    # `is not None`: this asks "did the caller SUPPLY a counter", and `or` answers "is the counter truthy",
    # which is a different question about a different thing. A callable is usually truthy so the gap is
    # narrow — a counter object defining __len__ or __bool__, or a test double — but the correct form costs
    # nothing and the wrong one substitutes a 4-chars-per-token guess for the caller's real tokenizer while
    # reporting the result as a measurement.
    if text_tokens is not None:
        tt = text_tokens
    else:
        from . import provider_tokens                 # default counter is now PROVIDER-AWARE (real BPE × measured
        tt = lambda s: provider_tokens.count_text(s, provider=provider, model=model)   # factor), not chars/4
    parts = []
    _walk(content, parts)
    d = {"images": 0, "images_measured": 0, "images_fallback": 0, "pdf_pages": 0, "text_tokens": 0}
    total = 0
    text_buf = []
    for kind, val in parts:
        if kind == "text":
            text_buf.append(val)
            continue
        media_type, data, detail = val
        if "pdf" in (media_type or "") or (media_type != "image/file-reference" and data and data[:20].startswith("JVBER")):   # %PDF- in base64
            pages = _pdf_pages(data) if data else None
            if not pages:
                pages = 1
                _warn("WARN could not read the PDF page count — estimating ONE page; the real cost scales "
                      "with pages (pass a page count, or split the document)")
            d["pdf_pages"] += pages
            total += pages * PDF_TOKENS_PER_PAGE
            continue
        d["images"] += 1
        dims = dims_from_b64(data) if data and media_type != "image/file-reference" else None
        if dims:
            d["images_measured"] += 1
            total += image_tokens(dims[0], dims[1], provider=provider, detail=detail, model=model)
        else:
            if allow_unknown_images:
                d["images_fallback"] += 1
                d["unruled"] = True
                total += fallback_image_tokens()
            else:
                reference = f", file_id={data!r}" if media_type == "image/file-reference" else ""
                error = ImageTokenRuleMissing(f"Image dimensions unavailable for provider={provider!r}, model={model!r}{reference}")
                error.unknown_dimensions = True
                raise error
    if text_buf:
        d["text_tokens"] = tt("\n".join(text_buf))
        total += d["text_tokens"]
    return total, d


def has_media(content):
    """True if this content carries an image/document payload — lets a caller label an estimate honestly."""
    parts = []
    _walk(content, parts)
    return any(k == "media" for k, _v in parts)
