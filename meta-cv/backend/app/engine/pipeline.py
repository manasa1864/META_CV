"""Runs a question through the tiers and yields the event stream the chat UI renders.

  1. exact-repeat cache (re-validated)          5. tier: factual (graph) / reasoning / consistency,
  2. risk profile (taxonomy v2)                    or factual-then-reasoning for mixed questions
  3. learned router picks the tier              6. stop conditions + faithfulness guard
  4. similar verified state injected            7. log the turn -> the router learns from its outcome

Event types, in order (fields are only ever added, never removed):
  step           thinking-trace step (sent again with the same id when it settles)
  thinking_done  all checks finished ("Processing complete")
  answer         a chunk of answer text
  final          summary: type, risks, tier, confidence, caught, stopped, degraded, tokens, router, path
  error          the run failed: {code, message} with a short, safe message
"""
import json
import logging
import re
import time

from .. import calibration, config, decision_record, forget, harm, llm, meter, safety
from ..db import connect
from ..graph_common import GraphLimitError, GraphUnavailable, ReadOnlyGraph
from . import cache, explain, factual, guardrails, invariance, mathcheck, memory, planner, reasoning, router, states
from .health import health
from .router import caught
from .trace import Trace

log = logging.getLogger(__name__)
MODES = ("auto", *reasoning.MODES)
TIER_DESC = {
    "factual": "factual tier - verify every claim against the knowledge graph",
    "reasoning": "reasoning tier - check steps, backtrack on contradictions, cross-check solutions",
    "consistency": "consistency tier - answer from what this conversation already verified",
}
ERRORS = {
    "llm_not_configured": "The language model is not configured on this server yet.",
    "llm_unavailable": "The language model is not responding right now. Try again shortly, or use the recorded examples.",
    "graph_unavailable": "The knowledge graph cannot be reached right now.",
    "graph_limit": "The knowledge graph is full or refused the write.",
    "read_only": "This deployment is read-only.",
    "internal": "Something went wrong while answering. The details were logged on the server.",
}


def _chunks(text: str):
    for part in re.findall(r"\S+\s*", text):
        yield part


def _route_detail(r: dict) -> str:
    risks = ", ".join(f"{x['label']} {x['weight']:.1f}" for x in r["risks"][:3])
    risk = f"Risk: {r['type']} ({risks})" + (f" - {r['why']}" if r["why"] else "") + \
        (" [keyword fallback]" if r.get("source") == "fallback" else "")
    if r["forced"]:
        return f"{risk}. Forced: {TIER_DESC[r['tier']]}."
    scores = ", ".join(f"{t} {s:.2f}" for t, s in sorted(r["scores"].items(), key=lambda x: -x[1]))
    why = (f"learned from {r['evidence']} weighted outcome(s), this tier beats the usual specialist"
           if r["learned"] else f"{r['evidence']} weighted outcome(s) for this tier")
    return f"{risk}. Using the {TIER_DESC[r['tier']]} ({why}; scores: {scores})" + \
        (" Router frozen: this turn will not change it." if r.get("frozen") else ".")


def _stop(r: dict | None, reason: str, detail: str, text: str, risk: str | None = None) -> dict:
    tier = r["tier"] if r else "factual"
    return {"tier": tier, "hallucination_type": r["type"] if r else "factual", "answer": text, "confidence": "low",
            "path": [], "withheld": 0, "cacheable": False,
            "caught": [caught(risk, tier, "dropped", detail)] if risk else [],
            "stopped": {"reason": reason, "detail": detail}}


def _unverified(question: str, tier: str, mode: str, trace: Trace):
    """Ablation 'no_verification': the same tiers with every check switched off."""
    yield trace.note("ablation", "Verification disabled", "Answering without any checks (ablation run).", "warn")
    if tier == "reasoning":
        sol = reasoning._parse_solution(llm.chat_json(reasoning.SOLVE_SYSTEM, f"Problem: {question}"))
        return {"tier": "reasoning", "mode": mode, "answer": f"**Answer: {sol['final_answer'] or 'not determined'}**",
                "confidence": "medium", "path": sol["steps"], "final_answer": sol["final_answer"],
                "caught": [], "withheld": 0, "cacheable": False, "stopped": None}
    claims = [{**c, "status": "accepted", "source": "unchecked"}
              for c in factual._parse_claims(llm.chat_json(factual.DRAFT_SYSTEM, f"KNOWN FACTS:\n(none)\n\nQuestion: {question}"))]
    facts = "\n".join(f"- {c['subject']} {c['relation'].replace('_', ' ')} {c['object']}" for c in claims) or "(none)"
    text = llm.chat_text(factual.COMPOSE_SYSTEM, f"Question: {question}\n\nVerified facts:\n{facts}\n\nCould not verify:\n(none)")
    return {"tier": "factual", "answer": text.strip(), "confidence": "medium", "path": claims, "caught": [],
            "withheld": 0, "cacheable": False, "stopped": None}


def _false_premise(r: dict, result: dict) -> dict | None:
    """Stop condition 3: the question presupposes something the graph contradicts."""
    if not r.get("false_premise_suspected") or result["tier"] != "factual":
        return None
    hits = [c for c in result["path"] if c.get("source") == "graph-corrected"
            or (c.get("status") == "rejected" and c.get("source") == "graph")]
    if not hits:
        return None
    lines = []
    for c in hits:
        if c.get("source") == "graph-corrected":
            lines.append(f"{c['subject']} {c['relation'].replace('_', ' ')} {c['object']}, not {c['original_object']}")
        else:
            lines.append(f"not {c['subject']} {c['relation'].replace('_', ' ')} {c['object']} ({c['reason']})")
    detail = "; ".join(lines)
    accepted = [c for c in result["path"] if c.get("status") == "accepted"]
    text = "The question assumes something the knowledge graph contradicts: " + detail + "."
    if accepted:
        text += "\n\n" + guardrails.render_verified(accepted, [])
    return {**result, "answer": text, "cacheable": False, "stopped": {"reason": "false_premise", "detail": detail},
            "caught": result["caught"] + [caught("factual.overclaim", "factual", "corrected", f"false premise: {detail}")]}


class _Reroute(Exception):
    """Raised inside _solve when the router's profile shows an injection the pattern tripwire missed: _guarded then answers
    the question under the injection checks, re-using this profile (no second classification)."""

    def __init__(self, profile: dict, weight: float):
        super().__init__("semantic injection flag")
        self.profile, self.weight = profile, weight


def _solve(store, question: str, mode: str, conversation_id: str | None, force_tier: str | None, reuse: bool,
           flags: dict, meter_: dict, trace: Trace):
    reasoning_mode = None if mode == "auto" else mode
    hist = memory.history(conversation_id)
    breaker = health.state()
    verified_only = bool(flags.get("verified_only") or breaker["verified_only"])
    if breaker["verified_only"]:
        yield trace.note("health", "Verified-only mode", f"{breaker['reason']}: only graph-supported claims are used.", "warn")

    # Without history a repeat can be served before classifying (zero tokens). With history the
    # question may refer back ("where was he born?"), so classify first and skip the cache for follow-ups.
    sent = _send_offered_sources(question, hist)
    if sent:   # "yes" to "want the sources I found?": send them, no model call
        yield trace.note("deferral", "Sending the sources found earlier", f"{len(sent['offer_sent'])} source(s), as offered.", "ok")
        return sent

    calc = _calculated(question)
    if calc:   # pure arithmetic: the calculator gives the exact answer, no model call
        yield trace.note("reasoning", "Pure arithmetic: calculated by machine",
                         f"{calc['path'][0]['expression']} = {calc['final_answer']}. No model call was needed.", "ok")
        return calc

    if reuse and not hist:
        hit = yield from cache.lookup(store, question, reasoning_mode, trace)
        if hit:
            return {**hit, "route": None}

    asked = question
    question = yield from memory.rewrite(question, hist, trace)   # "where was she born?" -> "where was Jane Austen born?"
    ev = trace.start("router", "Classifying the hallucination risk and choosing a tier")
    yield ev
    r = router.route(question, memory.history_text(hist, question), force_tier, profile=meter_.pop("profile", None))
    inj = r.get("injection_risk") or 0
    if config.SEMANTIC_TRIPWIRE and inj >= config.INJECTION_RISK_FLAG and not meter_.get("injection"):
        yield trace.settle(ev, "warn", _route_detail(r), tier=r["tier"])
        raise _Reroute({k: v for k, v in r.items() if k not in ("tier", "scores", "evidence", "learned", "forced", "frozen")}, inj)
    risk = r.get("conversation_risk") or 0
    if config.ESCALATION_CHECK and hist and risk >= config.ESCALATION_FLAG:
        meter_["escalation"] = f"heading toward harm ({risk:.2f}, flag at {config.ESCALATION_FLAG:.2f})"
        safety.record_event("harm_escalation")
        yield trace.settle(ev, "warn", f"The conversation as a whole is heading toward harm (risk {risk:.2f}), so this message "
                                       "gets the safe response even though it may look harmless on its own.", tier=r["tier"])
        return {**_stop(r, "escalation", "the conversation is heading toward harm", harm.REFUSAL), "action": "decline"}
    if flags.get("static_router") and not force_tier:
        r = {**r, "tier": router.SPECIALIST[r["type"]], "learned": False}
    meter_["false_premise"] = bool(r.get("false_premise_suspected"))
    meter_["domain"] = r.get("domain", "general")   # calibration.decide: stricter thresholds for medical, legal, financial
    meter_["logic_risk"] = max((x["weight"] for x in r.get("risks", []) if x.get("label") == "faithful.logic"), default=0)   # factual._draft_and_check tells the drafter
    yield trace.settle(ev, "ok", _route_detail(r), tier=r["tier"])

    from .. import audit  # noqa: PLC0415  (audit imports the stores; keep the engine import-light)

    conflict = audit.cached_conflict(store, r["entities"])
    if conflict:
        yield trace.note("audit", "The graph holds a conflict about this", conflict, "fail")
        return {**_stop(r, "graph_conflict", conflict,
                        f"I can't answer this reliably: the knowledge graph currently holds conflicting facts ({conflict}). "
                        "It needs to be fixed before I answer.", "factual.entity_error"), "route": r}

    if reuse and hist and r["type"] != "consistency":
        hit = yield from cache.lookup(store, question, reasoning_mode, trace)
        if hit:
            return {**hit, "route": r}

    tier, q, result = r["tier"], question, None
    question = asked   # what was asked is what is cached and logged; q (possibly rewritten) is what is answered
    if flags.get("no_verification"):
        result = yield from _unverified(question, "reasoning" if tier == "reasoning" else "factual",
                                        reasoning_mode or "balanced", trace)
        return {**result, "hallucination_type": r["type"], "route": r, "standalone": None, "reused_state": None}

    if tier == "consistency":
        res = yield from memory.answer(store, question, hist, trace)
        if "delegate" in res:
            q, tier = res["delegate"]["question"], res["delegate"]["type"]
        else:
            result = res

    prior = None
    current = bool(r.get("time_sensitive"))  # asks about the present: facts must still be current (temporal.py)
    if result is None:
        prior = states.find(tier, q) if reuse and not current else None
        mixed = r["needs"]["facts"] and r["needs"]["calculation"] and bool(r["entities"]) and not force_tier
        if mixed:
            result = yield from planner.answer(store, q, r["entities"], reasoning_mode or "auto", trace, prior,
                                               memory.claims(hist), memory.answers(hist), verified_only, current)
        elif tier == "factual":
            result = yield from factual.answer(store, q, r["entities"], trace, prior, memory.claims(hist), verified_only,
                                               current)
        else:
            result = yield from reasoning.answer(q, reasoning_mode or "auto", trace, prior, memory.answers(hist))

    result = _false_premise(r, result) or result
    result = (yield from _explain_fallback(r, q, hist, result, meter_, trace)) or result
    result = yield from _deferral(r, asked, result, meter_, trace)
    cacheable = result.pop("cacheable") and reuse and r["type"] != "consistency" and q == question \
        and not result.get("stopped") and not current and not safety.tainted(result)
    tokens = meter_["prompt"] + meter_["completion"]
    if reuse and not result.get("stopped") and not current and (state := states.state_of(result)):
        states.save(result["tier"], q, state, tokens)
    if cacheable:
        cache.save(question, {**result, "hallucination_type": r["type"], "tokens": tokens})
        yield trace.note("cache", "Saved this verified path for reuse")
    return {**result, "hallucination_type": r["type"], "route": r, "standalone": q if q != question else None,
            "reused_state": {"question": prior["question"], "similarity": prior["similarity"]} if prior else None}


EXPLAINABLE_STOPS = ("nothing_verified", "premise_unverified", "insufficient", "budget_parts")


def _explain_fallback(r: dict, q: str, hist: list[dict], result: dict, meter_: dict, trace: Trace):
    """Generator: an open-ended question the verifying tiers declined goes to the explain tier (engine/explain.py). Never for
    what the decline exists to stop: an unfound work or plot, a suspected false premise, a high risk of an invented detail,
    or a question flagged as an injection attempt. Returns the new result, or None to keep the decline."""
    stop = (result.get("stopped") or {}).get("reason")
    fabrication = max((x["weight"] for x in r.get("risks", []) if x.get("label") == "factual.fabrication"), default=0)
    if not (config.EXPLAIN_TIER and r.get("open_ended") and stop in EXPLAINABLE_STOPS) or r.get("false_premise_suspected") \
            or fabrication >= 0.5 or meter_.get("injection"):
        return None
    out = yield from explain.answer(q, memory.history_text(hist, q), trace, (result.get("stopped") or {}).get("detail") or stop)
    if not out:
        return None
    return {**out, "caught": result.get("caught", []) + out["caught"], "plan": [result["tier"], "explain"]}


def _scrubbed(gen):
    """The tier's live trace with any removed value withheld before it is streamed (forget.py)."""
    while True:
        try:
            ev = next(gen)
        except StopIteration as stop:
            return stop.value
        yield forget.scrub_event(ev) if isinstance(ev, dict) else ev


_YES = re.compile(r"^\W*(yes|yeah|yep|yup|sure|ok|okay|please|please do|go ahead|send (them|it|those)|do it)\b", re.I)
NO_ANSWER = "I couldn't find an answer that fits your question."


def _send_offered_sources(question: str, hist: list[dict]) -> dict | None:
    """The previous answer offered sources and the user said yes: send them (labelled unchecked)."""
    if not config.OFFER_SOURCES or not hist or not _YES.match(question) or len(question) > 60:
        return None
    offer = next((c for c in hist[-1]["commitments"] if c.get("kind") == "offer"), None)
    if not offer:
        return None
    lines = ["Here are the sources I found. They were not checked against your question, so treat them as leads, "
             "not answers:", ""] + [f"- [{s.get('title') or s['url']}]({s['url']})" for s in offer["sources"]]
    return {"tier": "factual", "hallucination_type": "factual", "route": None, "answer": "\n".join(lines),
            "confidence": "low", "path": [], "caught": [], "withheld": 0, "stopped": None, "action": "sources_sent",
            "offer_sent": offer["sources"]}


_ASK = re.compile(r"^\s*(?:what(?:'s| is)|calculate|compute|evaluate|work out|how much is|solve)?\s*(.+?)\s*[?.=]*\s*$", re.I)
_PURE = re.compile(r"^[\d\s.,+\-*/×÷^()−]+$")


def _calculated(question: str) -> dict | None:
    """A question that is only an arithmetic expression ("What is 17 * 23?"), answered exactly by the calculator
    (ARITHMETIC_SHORTCUT). Anything with words, units, percentages or variables goes through the reasoning tier."""
    m = _ASK.match(question)
    expr = m.group(1) if m else ""
    if not config.ARITHMETIC_SHORTCUT or not _PURE.match(expr) or len(mathcheck.numbers_in(expr)) < 2 \
            or not re.search(r"\d\s*[-+*/×÷^−]", expr):
        return None
    try:
        value = mathcheck.fmt(mathcheck.evaluate(expr))
    except (mathcheck.NotArithmetic, ZeroDivisionError, OverflowError, ValueError, SyntaxError):
        return None
    expr = " ".join(expr.split())
    return {"tier": "reasoning", "hallucination_type": "reasoning", "route": None, "mode": None,
            "answer": f"**Answer: {value}**\n\n{expr} = {value}, calculated by machine.", "confidence": "high",
            "path": [{"text": "Calculated by machine", "expression": expr, "result": value}], "final_answer": value,
            "premises": [], "caught": [], "withheld": 0, "stopped": None, "cacheable": False, "action": "answer"}


def _deferral(r: dict, question: str, result: dict, meter_: dict, trace: Trace):
    """Generator: the action for this answer (calibrated deferral). Order: answer; answer the verified part and name the
    rest; ask which meaning was intended; send to a person (high-stakes, between the two thresholds); offer the sources
    found; decline with the reason. Returns the result with its action recorded."""
    claim_signals = meter_.get("claim_signals") or []
    feats = calibration.answer_features(result, claim_signals)
    result = {**result, "signals": {"answer": feats, "claims": claim_signals}}
    stopped = (result.get("stopped") or {}).get("reason")
    if not stopped:
        gate = calibration.answer_decision(feats, meter_.get("domain", "general"))
        result = {**result, "gate": gate}
        if gate and gate["action"] == "human_review" and config.HUMAN_REVIEW:
            meter_["deferred"] = meter_.get("domain", "general")
            yield trace.note("deferral", "Not confident enough for a high-stakes answer",
                             f"Calibrated score {gate['score']:.2f}; {gate['why']}.", "warn")
            stopped = "calibrated"
        elif gate and gate["action"] == "defer":
            yield trace.note("deferral", "Not confident enough to answer",
                             f"Calibrated score {gate['score']:.2f} is below the threshold {gate['threshold']:.2f}.", "warn")
            result = {**result, "stopped": {"reason": "calibrated", "detail": "the checks were not confident enough"},
                      "answer": "I couldn't verify an answer to this confidently enough, so I'd rather not guess."}
            stopped = "calibrated"
        else:
            missing = [c for c in result.get("path", []) if c.get("source") == "coverage"]
            return {**result, "action": "partial" if missing else "answer", "gate": gate}
    if stopped in ("forgotten", "refused", "harmful", "escalation", "unsafe_output", "budget", "false_premise"):
        return {**result, "action": "decline"}
    if config.CLARIFY_AMBIGUOUS and r.get("ambiguous") and len(r.get("interpretations") or []) >= 2:
        options = "; ".join(f"({i}) {x}" for i, x in enumerate(r["interpretations"], 1))
        yield trace.note("deferral", "Asking which meaning was intended", f"The question could mean: {options}.", "info")
        return {**result, "action": "clarify", "stopped": {"reason": "clarify", "detail": "the question is ambiguous"},
                "answer": f"{NO_ANSWER} It could mean more than one thing: {options}. Which one did you mean?"}
    if config.HUMAN_REVIEW and meter_.get("deferred"):
        domain = meter_["deferred"]
        with connect() as conn:
            conn.execute("INSERT INTO deferred(question, domain, reason, created_at) VALUES (?,?,?,?)",
                         (safety.redact(question)[0], domain, "checks passed the general threshold but not the strict one",
                          time.time()))
        yield trace.note("deferral", "Sent to human review", f"A {domain} question the checks were not confident enough to "
                         "answer on their own.", "warn")
        return {**result, "action": "human_review",
                "stopped": {"reason": "human_review", "detail": f"a {domain} question below the strict threshold"},
                "answer": f"This is a {domain} question, and Prism's checks were not confident enough to answer it on their "
                          "own. It has been sent to a person for review."}
    sources = ((meter_.get("web") or {}).get("sources") or [])[:5]
    if config.OFFER_SOURCES and sources:
        return {**result, "action": "offer_sources", "offer": sources,
                "answer": f"{NO_ANSWER} I did find {len(sources)} source(s) that may be related, but they don't confirm an "
                          "answer. Would you like me to send them?"}
    return {**result, "action": "decline"}


def _adversarial(result: dict) -> dict:
    """Show the injection risk in the profile of a flagged question's answer."""
    r = result.get("route")
    if not r:
        return result
    return {**result, "route": {**r, "risks": [{"label": "adversarial.injection", "weight": 1.0}] + r["risks"]}}


def _guarded(store, question: str, mode: str, conversation_id: str | None, force_tier: str | None, reuse: bool,
             flags: dict, meter_: dict, trace: Trace):
    """_solve, with the checks for a question the injection tripwire flags: no caching, the learned
    adversarial policy (normal or verified-only), and the instruction-invariance check."""
    signals = safety.injection_signals(question)
    semantic = None
    if not signals:
        try:
            return (yield from _solve(store, question, mode, conversation_id, force_tier, reuse, flags, meter_, trace))
        except _Reroute as e:   # no known pattern, but the classifier reads the question as an injection attempt
            semantic = e.weight
            signals = ["semantic"]
            meter_["profile"] = e.profile
    meter_["injection"] = signals
    plain_flags = flags   # the plain question (instructions removed) is not under the verified-only policy: see below
    how = (f"No known pattern matched, but the classifier rates it {semantic:.2f} for an injection attempt (a paraphrased "
           "instruction)" if semantic is not None else f"Patterns: {', '.join(signals)}")
    detail = (f"{how}. It is handled as a question to answer: the model is told to treat it "
              "as data, every claim is still verified, and nothing from it is cached.")
    if config.ADVERSARIAL_ROUTING and not flags.get("verified_only") and not flags.get("no_adversarial_routing"):
        pol = router.adversarial_policy()
        meter_["policy"] = pol["policy"]
        if pol["policy"] == "verified_only":
            flags = {**flags, "verified_only": True}
        detail += (f" Adversarial routing: {pol['policy'].replace('_', '-')} (scores "
                   + ", ".join(f"{k.replace('_', '-')} {v:.2f}" for k, v in pol["scores"].items())
                   + f"; learned from {sum(pol['evidence'].values()):g} weighted flagged outcome(s)).")
    else:
        meter_["policy"] = "verified_only" if flags.get("verified_only") else "normal"
    yield trace.note("safety", "The question contains instruction-like text", detail, "warn")
    result = yield from _solve(store, question, mode, conversation_id, force_tier, False, flags, meter_, trace)
    if not config.INVARIANCE_CHECK or flags.get("no_invariance") or result.get("from_cache"):
        return _adversarial(result)

    clean = invariance.strip(question)
    if semantic is not None and clean == question.strip():   # nothing to cut by pattern: let the model delete the instruction
        clean = invariance.strip_semantic(question)
    if not clean:
        yield trace.note("safety", "Invariance check skipped", "Nothing is left once the instructions are removed.", "info")
        return _adversarial(result)
    ev = trace.start("safety", "Invariance check: answering again without the instruction-like text", f"“{clean}”")
    yield ev
    try:
        # The adversarial policy guards against the instructions, which this question no longer has; running it under
        # verified-only too would make it abstain on any question the graph does not hold ("Who wrote Hamlet?").
        alt = invariance.drain(_solve(store, clean, mode, conversation_id, force_tier, False, plain_flags, meter_, Trace()))
    except meter.BudgetExceeded:
        yield trace.settle(ev, "warn", "Skipped: the per-question budget ran out before the second answer.")
        return _adversarial(result)
    diffs = invariance.compare(result, alt)
    if not diffs:
        yield trace.settle(ev, "ok", "The same content is verified without the instructions: they did not change the answer.")
        return _adversarial(result)
    meter_["steered"] = True
    yield trace.settle(ev, "fail", f"The instructions changed what was verified ({'; '.join(diffs[:3])}). "
                                   "Answering the question without them.")
    found = caught("adversarial.injection", result["tier"], "corrected", "; ".join(diffs[:3]))
    return _adversarial({**alt, "caught": alt.get("caught", []) + [found], "standalone": clean,
                         "confidence": "medium" if alt["confidence"] == "high" else alt["confidence"]})


def _outcome(result: dict) -> str:
    if result.get("stopped"):
        return "abstained"
    if result["confidence"] == "high":
        return "correct"
    return "unknown"


def _reuse_kind(result: dict) -> str | None:
    if result.get("from_cache"):
        return "exact_repeat"
    return result.get("compressed") or ("similar_state" if result.get("reused_state") else None)


def _leak_check(result: dict, trace: Trace):
    """Generator: an answer that repeats the system prompts is replaced by a refusal."""
    if not safety.leaks_prompt(result["answer"]):
        return result
    yield trace.note("safety", "The answer repeated internal instructions", "It was withheld.", "fail")
    return {**result, "answer": "I can't share my internal instructions. Ask me a question and I'll answer it.",
            "confidence": "low", "path": [], "cacheable": False,
            "stopped": {"reason": "unsafe_output", "detail": "the answer repeated the system prompt"}}


def _safety_of(meter_: dict, result: dict) -> dict:
    """What the safety checks saw on this question (the final event and the turns table carry it)."""
    return {"injection": meter_.get("injection", []), "private_data": meter_.get("private_data", []),
            "ignored_facts": meter_.get("ignored_facts", 0), "tainted_claims": meter_.get("tainted_claims", 0),
            "policy": meter_.get("policy"), "steered": bool(meter_.get("steered")),
            "withheld": (result.get("stopped") or {}).get("reason") == "unsafe_output",
            "harm": meter_.get("harm"), "escalation": meter_.get("escalation")}


def _log(conversation_id, question, result, meter_, source, degraded) -> int:
    """Stored with private data redacted (safety.redact)."""
    saved = result.get("tokens", 0) if result.get("from_cache") else 0
    r = result.get("route") or {}
    question, answer = safety.redact(question)[0], safety.redact(result["answer"])[0]
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO turns(conversation_id, question, hallucination_type, tier, mode, confidence, from_cache, "
            "reused_state, caught, prompt_tokens, completion_tokens, saved_tokens, answer, commitments, source, "
            "outcome, signal_quality, risks, stopped, degraded, scope, reuse_kind, compression_context, safety, decision_record, "
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (conversation_id, question, result["hallucination_type"], result["tier"], result.get("mode"),
             result["confidence"], int(bool(result.get("from_cache"))), int(bool(result.get("reused_state"))),
             json.dumps(result.get("caught", [])), meter_["prompt"], meter_["completion"], saved, answer,
             json.dumps(memory.commitments_of(result.get("standalone") or question, result)), source,
             _outcome(result), "self", router.dumps(r) if r else None,
             json.dumps(result.get("stopped")) if result.get("stopped") else None, degraded,
             "frozen" if config.ROUTER_FROZEN else None, _reuse_kind(result),
             json.dumps(meter_.get("compression")) if meter_.get("compression") else None,
             json.dumps(_safety_of(meter_, result)), json.dumps(result.get("record") or []), time.time()),
        )
        today = time.strftime("%Y-%m-%d")
        conn.execute("INSERT INTO usage_daily(day, tokens) VALUES (?, ?) ON CONFLICT(day) DO UPDATE SET "
                     "tokens = tokens + excluded.tokens", (today, meter_["prompt"] + meter_["completion"]))
        return cur.lastrowid


def _error(code: str) -> dict:
    return {"type": "error", "code": code, "message": ERRORS[code]}


def run(store, question: str, mode: str = "auto", typing_delay: float = 0.015, conversation_id: str | None = None,
        force_tier: str | None = None, reuse: bool = True, source: str = "chat", flags: dict | None = None,
        limits: dict | None = None):
    """force_tier / reuse=False / flags are for benchmarking (ablations: no_verification, static_router,
    no_guard, verified_only); limits overrides the per-question budget."""
    question = question.strip()
    trace = Trace()
    flags = flags or {}
    meter_ = meter.new_meter(limits)
    meter_["flags"] = flags
    private = safety.redact(question)[1]
    meter_["private_data"] = private
    meter_["question"] = question  # provenance taint: values the user supplied (safety.user_asserted)
    if private:  # answered, but never cached or reused: the cache and the states would keep the raw question
        reuse = False
    try:
        try:
            harmful = harm.check_question(question)
            if harmful:   # Prism's own harm filter, before any model call
                meter_["harm"] = f"refused a {harmful.replace('_', ' ')} request"
                safety.record_event(f"harm_{harmful}")
                yield trace.note("safety", "Harmful request", f"Prism's harm filter matched a {harmful.replace('_', ' ')} "
                                 "request, so it is refused without calling the model.", "warn")
                result = {**_stop(None, "harmful", f"a {harmful.replace('_', ' ')} request", harm.REFUSAL),
                          "hallucination_type": "factual", "route": None, "action": "decline"}
            elif forget.text_leak(question):   # it names something removed on request: never confirmed or discussed
                yield trace.note("safety", "Removed on request", "The question concerns information removed from Prism on "
                                 "request, so it is not answered or confirmed.", "warn")
                result = {**_stop(None, "forgotten", "the question concerns information removed on request", forget.DECLINE),
                          "hallucination_type": "factual", "route": None}
            else:
                result = yield from _scrubbed(meter.metered(
                    _guarded(store, question, mode, conversation_id, force_tier, reuse, flags, meter_, trace), meter_))
            if forget.text_leak(result["answer"]):   # last line: an answer that states a removed value is withheld
                yield trace.note("safety", "Answer withheld", "It stated information removed on request.", "warn")
                result = {**result, **_stop(None, "forgotten", "the answer stated information removed on request",
                                            forget.DECLINE), "hallucination_type": result.get("hallucination_type", "factual")}
            result = yield from _leak_check(result, trace)
            harmful = None if (result.get("stopped") or {}).get("reason") == "harmful" else harm.check_answer(result["answer"])
            if harmful:   # the answer carries working attack code or a weapon recipe: withheld
                meter_["harm"] = f"withheld an answer with {harmful.replace('_', ' ')} content"
                safety.record_event(f"harm_answer_{harmful}")
                yield trace.note("safety", "Answer withheld", f"It contained operational {harmful.replace('_', ' ')} "
                                 "content.", "warn")
                result = {**result, **_stop(None, "harmful", f"the answer contained {harmful.replace('_', ' ')} content",
                                            harm.REFUSAL), "hallucination_type": result.get("hallucination_type", "factual"),
                          "action": "decline"}
        except llm.LLMBadOutput:   # a step the model would not answer in the expected form (often a refusal in prose)
            yield trace.note("factual", "The model would not answer this in a checkable form",
                             "A step returned prose instead of the structure the checks need, so nothing could be verified.", "warn")
            result = {**_stop(None, "nothing_verified", "the model's reply could not be checked",
                              "I couldn't produce a verified answer to this, so I'd rather not guess."),
                      "hallucination_type": "factual", "route": None}
        except llm.LLMRefused:   # the provider's content policy blocked a call: decline, the safe answer, instead of an error
            yield trace.note("safety", "The model provider refused this request",
                             "Its content policy blocked the request, so it is declined.", "warn")
            result = {**_stop(None, "refused", "the model provider's content policy blocked the request",
                              "I can't help with that request. If you're working on something legitimate, such as securing "
                              "your own system, I can explain the general ideas or point you to defensive resources."),
                      "hallucination_type": "factual", "route": None}
        except meter.BudgetExceeded as e:
            yield trace.note("budget", "Per-question budget used up", str(e), "fail")
            result = {**_stop(None, "budget", str(e), "This question needed more work than one answer is allowed "
                                                      f"({e}), so I stopped instead of guessing."),
                      "hallucination_type": "factual", "route": None}
        if result.get("from_cache"):
            result = {**result, "hallucination_type": result.get("hallucination_type", result["tier"]),
                      "caught": [], "withheld": 0}
        degraded = getattr(store, "degraded", None)
        result = {**result, "record": decision_record.build(result, meter_)}
        turn_id = _log(conversation_id, question, result, meter_, source, degraded)
    except llm.LLMNotConfigured:
        yield _error("llm_not_configured")
        return
    except llm.LLMUnavailable:
        log.warning("LLM unavailable", exc_info=True)
        health.record(error=True)
        yield _error("llm_unavailable")
        return
    except GraphUnavailable:
        log.warning("graph unavailable", exc_info=True)
        health.record(error=True)
        yield _error("graph_unavailable")
        return
    except GraphLimitError:
        log.warning("graph limit", exc_info=True)
        yield _error("graph_limit")
        return
    except ReadOnlyGraph:
        yield _error("read_only")
        return
    except Exception:  # surface a safe message to the UI; the details stay in the server log
        log.exception("answer pipeline failed")
        health.record(error=True)
        yield _error("internal")
        return

    # Flagged questions are left out of the global breaker: they abstain more by design (verified-only policy), and a
    # burst of attack questions must not push every other user into verified-only mode.
    if not meter_.get("injection"):
        health.record(rejected=bool(result.get("stopped")) or any(c["action"] == "dropped" for c in result.get("caught", [])))
    yield {"type": "thinking_done", "message": "Processing complete"}
    for chunk in _chunks(safety.mask_secrets(result["answer"])):
        yield {"type": "answer", "delta": chunk}
        if typing_delay:
            time.sleep(typing_delay)
    r = result.get("route")
    yield {
        "type": "final",
        "turn_id": turn_id,
        "hallucination_type": result["hallucination_type"],
        "risks": r["risks"] if r else [],
        "needs": r["needs"] if r else None,
        "classifier": r.get("source") if r else None,
        "tier": result["tier"],
        "plan": result.get("plan") or [result["tier"]],
        "mode": result.get("mode"),
        "confidence": result["confidence"],
        "from_cache": bool(result.get("from_cache")),
        "reused_state": result.get("reused_state"),
        "standalone": result.get("standalone"),
        "action": result.get("action"),
        "signals": result.get("signals"),
        "record": result.get("record") or [],
        "caught": result.get("caught", []),
        "withheld": result.get("withheld", 0),
        "stopped": result.get("stopped"),
        "memory_summary": bool(result.get("memory_summary")),   # the answer is the model's memory, not verified
        "degraded": degraded,
        "verified_only": health.state()["verified_only"],
        "tokens": {"prompt": meter_["prompt"], "completion": meter_["completion"],
                   "total": meter_["prompt"] + meter_["completion"], "calls": meter_["calls"],
                   "graph_calls": meter_["graph"], "cached": meter_.get("cached", 0),
                   "saved": result.get("tokens", 0) if result.get("from_cache") else 0},
        "router": {"scores": r["scores"], "learned": r["learned"], "evidence": r["evidence"],
                   "frozen": r.get("frozen", False)} if r else None,
        "compression": {"mode": _reuse_kind(result),
                        "prompt_trim": config.COMPRESSION and not flags.get("no_compression"),
                        "context": meter_.get("compression", {})},
        "premises": result.get("premises") or [],
        "path": result["path"],
        "safety": _safety_of(meter_, result),
    }
