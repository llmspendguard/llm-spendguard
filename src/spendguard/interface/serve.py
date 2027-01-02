"""`spendguard serve` — the cross-LLM ask surface over localhost HTTP, so ANY tool or language (not just Python)
can run an honest, gated, governed cross-LLM query through spendguard.

  POST /ask      {prompt, vendors?, n?, schema?, system?, mode?, budget_usd?, deadline_s?, require?, purpose?}
                 → AskResult.as_dict() (answers carry text; a failed vendor carries its kind, never text)
  POST /embed    {texts (list of str), model?, dimensions?, max_batch?}
                 → adapters.embed dict {vectors (aligned to inputs, None where an item failed), model, dims, n,
                   failed, error} — gate-metered + priced like every embedding call
  GET  /health   → {ok, version}
  GET  /metadata → model-metadata backbone health (the LiteLLM limits cache + measured-cap drift)

Every /ask runs through spendguard.ask → the dispatch governor (bounded concurrency / queue) + estimate-first
budget admission + the Result contract that makes a failure impossible to read as an answer; every /embed runs
through adapters.embed, which the gate meters + prices exactly like an in-process embedding call.

SECURITY. This endpoint SPENDS money and rides your gate/keys, so it is localhost-only by default. Binding a
network-exposed host REQUIRES a Bearer token (SPENDGUARD_SERVE_TOKEN) or it refuses to start — an open one is a
spend-and-exfiltrate hole.
"""

from .capability_cli_parsing import add_registered_cli_argument
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ..platform import release, release_version
from ..egress import redact
from ..store.configuration import logged_web_request
from .mcp_server import DrainableThreadedHTTPServer, serve_http_until_interrupted

WEB_GET_ROUTES = ("/health", "/metadata")
WEB_POST_ROUTES = ("/ask", "/embed")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_MAX_BODY = 2_000_000            # 2 MB request-body cap — a prompt is text, not a file upload


class DrainableAskHTTPServer(DrainableThreadedHTTPServer, ThreadingHTTPServer):
    """Keep in-flight ask and embed requests alive through source replacement.

    The shared admission lock closes the listener only between requests.
    An accepted request after closure receives HTTP 503 before dispatch.
    The caller can retry without duplicating an admitted ask or embed call.
    """


def _requires_token(host):
    """A non-loopback bind is network-exposed, so it MUST carry a Bearer token: this endpoint spends money and
    uses your keys, and an unauthenticated one on a reachable interface is a spend-and-exfiltrate hole."""
    return host not in _LOOPBACK


class _AskHTTPHandler(BaseHTTPRequestHandler):
    def _send_json(self, code, obj):
        self._use_status = code
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        tok = getattr(self.server, "sg_token", None)
        if not tok:
            return True
        return self.headers.get("Authorization", "") == f"Bearer {tok}"

    def log_message(self, *a):   # structured use records live in the configured home
        pass

    @logged_web_request(WEB_GET_ROUTES, version=release_version, error_scrubber=redact)
    def do_GET(self):
        if not self._authed():
            return self._send_json(401, {"error": "unauthorized — Authorization: Bearer <SPENDGUARD_SERVE_TOKEN>"})
        if self.path == "/health":
            import spendguard
            return self._send_json(200, {"ok": True, "version": spendguard.__version__})
        if self.path == "/metadata":
            from .. import metadata_audit
            return self._send_json(200, metadata_audit.backbone_health())
        return self._send_json(404, {"error": f"no route {self.path} — GET /health · /metadata · POST /ask · /embed"})

    @logged_web_request(WEB_POST_ROUTES, version=release_version, error_scrubber=redact, deferred=True)
    def do_POST(self):
        if not self._authed():
            return self._send_json(401, {"error": "unauthorized"})
        if self.path not in WEB_POST_ROUTES:
            return self._send_json(404, {"error": f"no route {self.path} — POST /ask · /embed"})
        n = 0
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > _MAX_BODY:
                self._begin_logged_web_use({"body": {"length": n}})
                return self._send_json(413, {"error": f"body too large (> {_MAX_BODY} bytes)"})
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception as e:
            self._begin_logged_web_use({"body": {"length": n}})
            return self._send_json(400, {"error": f"bad JSON body: {e}"})
        from ..store.configuration import use_argument_metadata
        self._begin_logged_web_use(use_argument_metadata(req) if isinstance(req, dict) else {"body": {"length": n}})
        return self._handle_ask(req) if self.path == "/ask" else self._handle_embed(req)

    def _handle_ask(self, req):
        if not req.get("prompt"):
            return self._send_json(400, {"error": "'prompt' is required"})
        import spendguard
        try:
            r = spendguard.ask(
                req["prompt"], vendors=req.get("vendors"), n=req.get("n"), schema=req.get("schema"),
                system=req.get("system"), purpose=req.get("purpose", "serve:ask"),
                deadline_s=req.get("deadline_s"), budget_usd=req.get("budget_usd"),
                mode=req.get("mode", "all"), require=req.get("require"))
        except spendguard.BudgetRefused as e:
            return self._send_json(402, {"error": str(e), "estimate": e.estimate, "budget": e.budget, "detail": e.detail})
        except ValueError as e:
            return self._send_json(400, {"error": str(e)})
        except Exception as e:
            return self._send_json(500, {"error": f"{type(e).__name__}: {e}"})
        return self._send_json(200, r.as_dict())

    def _handle_embed(self, req):
        texts = req.get("texts")
        if not isinstance(texts, list) or not texts or not all(isinstance(t, str) for t in texts):
            return self._send_json(400, {"error": "'texts' must be a non-empty list of strings"})
        import spendguard
        from .. import adapters
        from .. import gate as _g
        try:
            r = adapters.embed(texts, model=req.get("model"), dimensions=req.get("dimensions"),
                               max_batch=req.get("max_batch"))
        except spendguard.BudgetRefused as e:                 # estimate-first refusal — carries the breakdown
            return self._send_json(402, {"error": str(e), "estimate": e.estimate, "budget": e.budget, "detail": e.detail})
        except _g.deliberate_stop_types() as e:               # a cap breach / spend stop propagates from embed → 402, never a false 200
            return self._send_json(402, {"error": f"spend refused ({type(e).__name__}): {e}"})
        except Exception as e:
            return self._send_json(500, {"error": f"{type(e).__name__}: {e}"})
        # `checkpoint` is a serve-host local path (a durability detail) — never expose it to the HTTP caller
        return self._send_json(200, {k: v for k, v in r.items() if k != "checkpoint"})


def make_server(host=DEFAULT_HOST, port=DEFAULT_PORT, token=None):
    """Build (but do not start) the HTTP server. Refuses a network-exposed host without a token. Exposed for
    tests, which drive it on an ephemeral port in a thread; `serve()` wraps it for the CLI."""
    if _requires_token(host) and not token:
        raise RuntimeError(f"refusing to bind a network-exposed host ({host}) without a token — this endpoint "
                           f"spends money and uses your keys. Set SPENDGUARD_SERVE_TOKEN, or bind 127.0.0.1.")
    httpd = DrainableAskHTTPServer((host, port), _AskHTTPHandler)
    httpd.sg_token = token
    return httpd


def serve(host=DEFAULT_HOST, port=DEFAULT_PORT, token=None):
    """Start the localhost cross-LLM ask server (blocking; Ctrl-C to stop)."""
    import spendguard
    from .. import fleet
    from ..launchd_labels import ASK_SERVE_LAUNCHD_LABEL
    spendguard.require()         # the server SPENDS — fail closed if this interpreter is not gated
    fleet.register_consumer(role=fleet.CONSUMER_ROLE_DAEMON,
                            supervision_mode=fleet.SUPERVISION_LAUNCHD,
                            supervision_ref=ASK_SERVE_LAUNCHD_LABEL)
    httpd = make_server(host, port, token)
    original_service_actions = httpd.service_actions

    def serve_respawn_service_actions():
        release.exit_if_stale(print, can_exit=httpd.close_if_idle)
        original_service_actions()

    httpd.service_actions = serve_respawn_service_actions
    print(f"spendguard ask server on http://{host}:{port}  (POST /ask · GET /health · /metadata)"
          + ("  [Bearer token required]" if token else "  [localhost, no auth]"))
    try:
        serve_http_until_interrupted(httpd)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def cmd(argv=None):
    import argparse
    import sys
    ap = argparse.ArgumentParser(prog="spendguard serve",
                                 description="Cross-LLM ask surface over localhost HTTP (POST /ask).")
    add_registered_cli_argument(ap, 'serve/serve.cmd/ap/--host', default=DEFAULT_HOST)
    add_registered_cli_argument(ap, 'serve/serve.cmd/ap/--port', type=int, default=DEFAULT_PORT)
    a = ap.parse_args(argv)
    try:
        serve(host=a.host, port=a.port, token=os.environ.get("SPENDGUARD_SERVE_TOKEN"))
    except RuntimeError as e:
        print(f"serve: {e}", file=sys.stderr)
        return 1
    return 0
