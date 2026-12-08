"""Lane-only consumer classification and evidence-keyed persistent verdicts."""
import hashlib
import json
import os
import sqlite3

CONSUMER_CLASSIFICATION_CACHE_FILENAME = "consumer_llm_verdicts.sqlite3"
CONSUMER_CLASSIFICATION_INTENT = "spendguard:consumer-llm-use"
CONSUMER_CLASSIFICATION_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "uses_llm": {"type": "string", "enum": ["yes", "no", "unsure"]},
        "evidence": {"type": "array", "items": {"type": "string"}},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
    "required": ["uses_llm", "evidence", "confidence"],
}
CONSUMER_CLASSIFICATION_PROMPT = (
    "Determine whether this environment uses an LLM. Return JSON with uses_llm "
    "(yes, no, or unsure), evidence (array of strings), and confidence (number 0 to 1). "
    "If the evidence cannot establish the answer, choose unsure. Complete audit evidence follows:\n"
)


def classify_consumer_llm_evidence(evidence, home, call):
    """Return a strict verdict, caching only valid replies against complete evidence."""
    payload = json.dumps(evidence, sort_keys=True, ensure_ascii=False)
    fingerprint = hashlib.sha256(payload.encode()).hexdigest()
    try:
        home.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(home / CONSUMER_CLASSIFICATION_CACHE_FILENAME) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS verdicts (fingerprint TEXT PRIMARY KEY, verdict TEXT NOT NULL)")
            row = connection.execute("SELECT verdict FROM verdicts WHERE fingerprint = ?", (fingerprint,)).fetchone()
            if row:
                return {**json.loads(row[0]), "cached": True, "fingerprint": fingerprint}
            response = call(None, CONSUMER_CLASSIFICATION_PROMPT + payload,
                                     intent=CONSUMER_CLASSIFICATION_INTENT, reasoning="best-value",
                                     schema=CONSUMER_CLASSIFICATION_SCHEMA, no_metered_fallback=True)
            if response.get("error"):
                raise ValueError(str(response["error"]))
            verdict = json.loads(response["text"])
            if (not isinstance(verdict, dict) or set(verdict) != {"uses_llm", "evidence", "confidence"}
                    or verdict["uses_llm"] not in ("yes", "no", "unsure")
                    or not isinstance(verdict["evidence"], list)
                    or not all(isinstance(item, str) for item in verdict["evidence"])
                    or isinstance(verdict["confidence"], bool)
                    or not isinstance(verdict["confidence"], (int, float))
                    or not 0 <= verdict["confidence"] <= 1):
                raise ValueError("invalid consumer classification verdict")
            connection.execute("INSERT OR REPLACE INTO verdicts VALUES (?, ?)", (fingerprint, json.dumps(verdict)))
            return {**verdict, "cached": False, "fingerprint": fingerprint}
    except Exception as exc:
        return {"uses_llm": "unsure", "evidence": [], "confidence": 0,
                "error": f"{type(exc).__name__}: {exc}", "fingerprint": fingerprint, "cached": False}



def resolve_consumer_classification(repository, venv, source_import_facts, repository_llm, probe, consumer_is_exempt,
                                    declaration_for, home, call, classify, undetermined):
    declaration_error = None
    try:
        declaration = declaration_for(venv, repository)
    except ValueError as exc:
        declaration = None
        declaration_error = f"invalid consumer declaration: {exc}"
    classification = None
    llm_calling = repository_llm
    if declaration:
        llm_calling = declaration["status"] == "governed"
        consumer_is_exempt = declaration["status"] == "exempt"
    elif not declaration_error and not consumer_is_exempt and undetermined:
        classification = classify({
            "repository": os.fspath(repository) if repository else None,
            "venv": os.fspath(venv), "source": source_import_facts,
            "interpreter": {key: probe.get(key) for key in
                            ("confirmed", "probe_error", "sdk_imports", "distributions", "entry_points")},
        }, home, call)
        if classification["uses_llm"] == "yes":
            llm_calling = True
        elif classification["uses_llm"] == "no":
            consumer_is_exempt = True
    return declaration, declaration_error, classification, llm_calling, consumer_is_exempt



def consumer_classification_hint(declaration, declaration_error, classification, consumer_is_exempt, inventory_gaps, live_pids, initial, verdicts):
    hint = (declaration["reason"] if declaration else
            "; ".join(classification["evidence"]) if classification and consumer_is_exempt else
            classification.get("error") if classification else None)
    if declaration_error:
        hint = declaration_error
    elif inventory_gaps:
        hint = "; ".join(f"{gap.get('inventory_surface')}: {gap.get('error')}" for gap in inventory_gaps)
    elif live_pids and initial != verdicts["success"]:
        hint = "restart needed; live pids were not modified"
    elif initial == verdicts["no_spendguard"]:
        hint = "install spendguard, then install-hook"
    elif initial == verdicts["behind"]:
        hint = "update the spendguard checkout to the deployed sha"
    elif initial == verdicts["unconfirmed"]:
        hint = "repair or confirm the interpreter"
    elif initial == verdicts["undetermined"]:
        hint = hint or "confirm whether this interpreter calls an LLM"
    if declaration:
        hint = f"declaration {declaration['status']}: {declaration['reason']}" + (f"; {hint}" if hint and hint != declaration["reason"] else "")
    if classification and classification.get("error") and classification["error"] not in (hint or ""):
        hint = f"{hint}; {classification['error']}" if hint else classification["error"]
    return hint


