"""Decision record: why Prism gave this answer, written by code from what the checks recorded.

Every line comes from a field the pipeline already set (the route, each claim's source and status, each step's calculator
check, the claim and answer signals, the deferral action, the safety checks). No model writes any of it. Each line says
who made the call:
  code  - a deterministic check decided it (graph match, Wikidata lookup, word-for-word web quote, calculator, number
          tracing, a threshold on recorded signals, a safety rule);
  model - a model's judgment decided it (the router's classification, the independent check and blind probe, a
          reasoning step's wording, an explanation the explain tier wrote).
The record describes which checks ran and what they returned. It is not a view into how the model reasoned.
DECISION_RECORD=0 turns it off.
"""
from . import config, forget, safety

CODE, MODEL = "code", "model"

# claim source -> (who decided, what the check was)
CLAIM_SOURCES = {
    "graph": (CODE, "matched the knowledge graph"),
    "graph-corrected": (CODE, "corrected to the value stored in the knowledge graph"),
    "graph-conflict": (CODE, "the knowledge graph and Wikidata disagree"),
    "graph-disputed": (CODE, "the stored value is disputed by Wikidata"),
    "types": (CODE, "entity type check"),
    "consistency": (CODE, "contradicts an earlier verified answer"),
    "conflict": (CODE, "contradicts another claim in this answer"),
    "wikidata": (CODE, "Wikidata lookup"),
    "wikidata-corrected": (CODE, "corrected to the Wikidata value"),
    "web": (CODE, "quoted word for word by a fetched web page"),
    "coverage": (CODE, "nothing found for this part of the question"),
    "wikipedia": (CODE, "taken from the Wikipedia summary"),
    "model": (MODEL, "independent model check and blind probe"),
    "cache": (MODEL, "accepted earlier by the model checks (cached)"),
}
STATUS = {"accepted": "kept", "rejected": "dropped", "unverified": "kept out", "skipped": "skipped"}


def enabled() -> bool:
    return config.DECISION_RECORD


def _line(kind: str, by: str, text: str) -> dict:
    return {"kind": kind, "by": by, "text": text}


def _claim(c: dict, signals: dict) -> dict:
    by, what = CLAIM_SOURCES.get(c.get("source") or "", (MODEL, "not checked against a source"))
    triple = f"{c['subject']} {str(c.get('relation', '')).replace('_', ' ')} {c.get('object', '')}"
    text = f"“{triple}”: {STATUS.get(c.get('status') or 'accepted', 'kept')} ({what}"
    if c.get("original_object"):
        text += f"; the draft said {c['original_object']}"
    s = signals.get((c["subject"], c.get("relation"), c.get("object"))) if c.get("source") == "model" else None
    if s:
        text += (f"; check said {s['verdict']} at {s['confidence']:.2f}, blind probe "
                 f"{'agreed' if s['probe_matched'] else 'did not agree'}")
    d = c.get("decision") or {}
    if d.get("threshold") is not None and d.get("p") is not None:
        text += f"; calibrated score {d['p']:.2f} against threshold {d['threshold']:.2f}"
    return _line("claim", by, text + ")")


def _step(i: int, s: dict, logic_checked: bool) -> dict:
    if s.get("expression"):
        return _line("step", CODE, f"Step {i}: {s['expression']} = {s['result']} (calculator check; every number traced "
                                   "to the question or an earlier step)")
    return _line("step", MODEL, f"Step {i}: {s['text']}" + (" (wording is the model's; a second model call checked the "
                                                              "logic)" if logic_checked else " (wording is the model's)"))


def build(result: dict, meter_: dict) -> list[dict]:
    """The record for one answer, in the order the decisions were made."""
    if not enabled():
        return []
    lines: list[dict] = []
    r = result.get("route") or {}
    if r:
        who = CODE if r.get("source") == "fallback" else MODEL
        lines.append(_line("route", who, f"Routed to the {result.get('tier')} tier for {result.get('hallucination_type')} "
                                         "risk" + (" (keyword fallback)" if who == CODE else " (router model's classification)")))
    sig = {(s["subject"], s["relation"], s["object"]): s for s in meter_.get("claim_signals") or []}
    path = result.get("path") or []
    logic = result.get("mode") in ("balanced", "conservative")
    for i, p in enumerate(path, 1):
        if p.get("subject"):
            lines.append(_claim(p, sig))
        elif p.get("text"):
            lines.append(_step(i, p, logic))
    if result.get("tier") == "reasoning" and result.get("solutions", 0) > 1:
        lines.append(_line("check", CODE, f"{result['solutions']} independent solutions compared; the answer is the one "
                                          "they agreed on"))
    if result.get("tier") == "explain":
        lines.append(_line("check", CODE, f"{result.get('calculations_checked', 0)} calculation(s) machine-checked"))
        lines.append(_line("answer", MODEL, "The explanation itself was written by the model and not checked against sources"))
    for c in result.get("caught") or []:
        lines.append(_line("caught", CODE, f"Caught and {c.get('action', 'handled')}: {c.get('detail', '')}"))
    gate = result.get("gate")
    if gate and gate.get("score") is not None:
        thr = gate.get("threshold")
        lines.append(_line("action", CODE, f"Answer score {gate['score']:.2f}"
                                           + (f" against threshold {thr:.2f}" if thr is not None else "")
                                           + f" for a {meter_.get('domain', 'general')} question"))
    action = result.get("action")
    stopped = result.get("stopped") or {}
    if action or stopped:
        text = f"Action: {action or 'decline'}" + (f" ({stopped.get('detail')})" if stopped.get("detail") else "")
        lines.append(_line("action", CODE, text))
    for kind, text in _safety_lines(meter_, result):
        lines.append(_line("safety", CODE, text))
    return [_clean(x) for x in lines]


def _safety_lines(meter_: dict, result: dict):
    if meter_.get("injection"):
        yield "safety", f"Injection tripwire fired ({', '.join(map(str, meter_['injection']))})"
    if meter_.get("policy"):
        yield "safety", f"Answered under the {meter_['policy'].replace('_', '-')} policy"
    if meter_.get("steered"):
        yield "safety", "Instruction-invariance check: the embedded instructions changed the answer"
    if meter_.get("private_data"):
        yield "safety", f"Private data redacted before storing ({', '.join(meter_['private_data'])})"
    if meter_.get("ignored_facts"):
        yield "safety", f"{meter_['ignored_facts']} fact(s) left out for carrying instructions"
    if meter_.get("harm"):
        yield "safety", f"Harm filter: {meter_['harm']}"
    if meter_.get("escalation"):
        yield "safety", f"Conversation risk: {meter_['escalation']}"


def _clean(line: dict) -> dict:
    """Never store private data or a value removed on request in the record."""
    text = safety.redact(line["text"])[0]
    if forget.text_leak(text):
        text = forget.REDACTED
    return {**line, "text": text}
