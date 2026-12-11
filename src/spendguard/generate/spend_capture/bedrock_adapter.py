"""AWS Bedrock coverage — direct boto3 (for teams NOT routing through LiteLLM). Patches botocore's single dispatch
method `BaseClient._make_api_call`, and for bedrock-runtime model invocations records token usage into the SAME
realtime ledger as the SDK gate. Outside a billed ceiling the real call runs untouched and recording is fail-open.
Within a billed ceiling captured model invocations are refused before dispatch.

Scope containment also installs a lightweight dispatch wrapper when capture is not enabled. Both wrappers inspect
the service and operation before dispatch; non-model AWS operations pass through unchanged. A scoped invocation is
refused before botocore sends it because the reservation door does not bound its provider-specific request. The
scope-only wrapper does not enable recording, and existing wrappers are retained to avoid double wrapping.

The predicate uses botocore's service model and operation name, the same dispatch facts that identify calls this
adapter can record. It does not inspect request text or infer intent. Streaming invocations are included because
they may incur cost even when token counts cannot be observed from the response stream. Other AWS services and
other Bedrock operations continue through the original dispatch method.

The lightweight wrapper is installed on the shared BaseClient dispatch method. It is marked separately from the
recording wrapper: either marker prevents installing a duplicate, but only a recording wrapper produces ledger
events. Its refusal callback consults the active context at dispatch time, so calls after leaving a scope behave as
they did before entry, even though the harmless wrapper remains installed.

Opt-in: `spendguard.install_bedrock()` after importing boto3 (botocore is heavy/common, so the startup gate only
auto-wires it if botocore is already imported — never force-imports it for non-AWS users). Patching the ONE class
method covers every boto3 client, created before or after."""
import functools, sys
from ...manage.admission.budget_unpriced_sink import record_unpriced_event

_bedrock_realtime_recorder = None


def set_bedrock_realtime_recorder(recorder):
    """Inject the realtime ledger sink (gate._record_rt) before any captured Bedrock call runs."""
    global _bedrock_realtime_recorder
    _bedrock_realtime_recorder = recorder

_OPS = {"Converse", "InvokeModel"}     # non-stream model invocations whose usage we can read without consuming the body

# THE STREAMING OPERATIONS, WHICH SPEND MONEY AND CANNOT BE METERED HERE. Their usage arrives inside the
# response stream, and reading it to count tokens would CONSUME the body the caller is waiting for — this
# module is fail-open and never alters the real call, so it does not. But "cannot measure" was implemented
# as "do nothing", and a Bedrock streaming call therefore left NO trace at all: not a charge, not a warning,
# not a row. Ungoverned spend that the coverage number counts as fully covered, which is the one thing this
# whole project exists to make impossible. They are now RECORDED AS UNPRICED — the call happened, the
# amount is unknown, and `spendguard receipt` can name them.
_STREAM_OPS = {"ConverseStream", "InvokeModelWithResponseStream"}


def _toks(operation_name, response):
    """(in_tok, out_tok) from a Bedrock response. Converse carries `response['usage']`; InvokeModel returns the counts
    in response HEADERS (so we never read/consume the body StreamingBody the caller needs). Best-effort → (0,0)."""
    if operation_name == "Converse":
        u = (response or {}).get("usage") or {}
        output_count = u.get("outputTokens")
        return int(u.get("inputTokens") or 0), int(output_count) if output_count is not None else None
    hdr = (((response or {}).get("ResponseMetadata") or {}).get("HTTPHeaders") or {})
    output_header_count = hdr.get("x-amzn-bedrock-output-token-count")
    return (int(hdr.get("x-amzn-bedrock-input-token-count") or 0),
            int(output_header_count) if output_header_count is not None else None)




def _wrap(orig):
    @functools.wraps(orig)
    def w(self, operation_name, api_params):
        if not is_captured_bedrock_invocation(self, operation_name, _OPS | _STREAM_OPS):
            return orig(self, operation_name, api_params)          # fast passthrough for all other boto3 traffic
        from .spend_capture_accessors import resolve_refuse_scoped_captured_transport
        resolve_refuse_scoped_captured_transport(
            "bedrock_unreserved", "captured Bedrock invocation cannot be reserved")
        if operation_name in _STREAM_OPS:
            resp = orig(self, operation_name, api_params)          # untouched: the body is the caller's
            try:
                record_unpriced_event("bedrock", (api_params or {}).get("modelId") or "?", "realtime")
            except Exception as e:
                print(f"[spend_gate] WARN bedrock stream capture failed ({e}); call unaffected", file=sys.stderr)
            return resp
        resp = orig(self, operation_name, api_params)              # the real AWS call — untouched, errors propagate
        try:
            model = (api_params or {}).get("modelId") or ""
            in_tok, out_tok = _toks(operation_name, resp)
            _bedrock_realtime_recorder(model, {"model": model}, in_tok, out_tok, provider="bedrock")
        except Exception as e:
            print(f"[spend_gate] WARN bedrock capture failed ({e}); call unaffected", file=sys.stderr)
        return resp
    w._spend_gated = True
    return w




def install(force: bool = False) -> bool:
    """Patch botocore's dispatch so bedrock-runtime usage is captured (idempotent). Only wires if botocore is already
    imported, unless `force` (the explicit `spendguard.install_bedrock()` path). Returns True iff now patched."""
    if not force and sys.modules.get("botocore") is None:
        return False
    try:
        import botocore.client as bc
    except Exception:
        return False
    if getattr(bc.BaseClient._make_api_call, "_spend_gated", False):
        return True
    bc.BaseClient._make_api_call = _wrap(bc.BaseClient._make_api_call)
    return True



def is_captured_bedrock_invocation(client, operation_name, operations):
    try:
        return (client.meta.service_model.service_name == "bedrock-runtime"
                and operation_name in operations)
    except Exception:
        return False
