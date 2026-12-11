"""Factual tier: answer as a path of atomic claims and walk it node by node.

Graph first (decompose.py): the question is split into the parts it asks for, and every part the graph
can answer is answered from the graph alone - every stored value, nothing left to the model. Only the
remaining parts are drafted, and a part that still has no verified answer is reported as a gap.

A node is accepted only after it is checked, and the walk moves on only from
accepted nodes:
  1. graph     - the knowledge graph supports it (directly or by transitivity),
                 or contradicts it and holds the single correct value (corrected)
     types     - not in the graph, and its subject or object is the wrong kind of thing for the
                 relation (entity_types.py): dropped at once, with no model call
  2. cache     - it was model-verified recently (claims expire after CLAIM_TTL_HOURS)
  3. evidence  - not in the graph: Wikidata (wikidata.py) is asked for relations it records.
                 A match accepts the claim; a clear contradiction of a single-valued fact
                 corrects it (or drops it when Wikidata holds several values).
  4. model     - otherwise an independent true/false judgment AND a blind probe (asked
                 without seeing the claimed object) must agree. They run on META_JUDGE_MODEL
                 when it is set, so the drafter is not checking its own claims.
                 Skipped in verified-only mode: then only the graph counts.
An accepted node must also not clash with an earlier node of the answer or with what
the conversation already established: same subject and a single-valued relation with a
different object, or objects the graph marks incompatible_with / contradicts each other.
Anything else is rejected or left unverified and kept out of the answer.
Nodes that depend on a rejected node are skipped.

Speed (parallel.py): a claim's independent check and blind probe run at the same time, and claims that
depend on no other node have their model checks started together as soon as the draft is in. Nodes are
still accepted, shown and conflict-checked strictly in order, and a node that depends on another is never
checked before that node has passed. Accepted facts then pass the freshness review
(temporal.py): a validity period travels with its fact, and for a question about the present an ended fact
is dropped and an old or model-only one is kept with a date note. The composed prose then passes the
faithfulness guard (guardrails.py) before it is returned.
"""
import difflib
import re
import threading
import time
from contextvars import copy_context

from .. import calibration, config, forget, llm, meter, safety, state_cache
from ..db import connect
from ..graph_common import EXCLUSIVE_RELATIONS
from . import (compression, decompose, entity_types, guardrails, parallel, plots, temporal, websearch, wikidata,
               wikipedia)
from .entities import normalize
from .router import caught
from .trace import Trace

MAX_CLAIMS = 12

DRAFT_SYSTEM = """Answer the question as a chain of atomic facts - a path through a knowledge graph.
Each node is one subject-relation-object triple. Order nodes so each builds on earlier ones; "depends_on" lists the
0-based indexes of earlier nodes it relies on (e.g. a character's role depends on the node saying the character is in the book).
Rules:
- Prefer the KNOWN FACTS. When you use one, copy its subject, relation and object exactly.
- Outside KNOWN FACTS, only state facts you are highly confident are true. Fewer true facts beat more doubtful ones.
- If the question assumes something false, state the true facts instead of the assumed one.
- subject and object are short entity names; relation is snake_case (written_by, born_in, character_in, won, ...). Reuse listed relations.
- No opinions or speculation. At most 12 nodes.
Return only JSON: {"claims": [{"subject": "...", "relation": "...", "object": "...", "depends_on": []}]}"""

# Added to the drafting request when the classifier suspects the question rests on a false assumption. Naming the correct
# fact as a claim lets it be verified and shown, instead of the answer only saying the assumption "could not be verified".
PREMISE_HINT = ("Note: this question may rest on a false assumption. If it does, include the correct fact (the right name, year or "
                "value) as a claim, so that it can be verified and the answer can correct the assumption.")

JUDGE_SYSTEM = """Judge whether ONE claim is true in the real world. Someone else wrote it; do not assume it is right.
Return only JSON: {"verdict": "true" | "false" | "unsure", "confidence": 0.0}"""

PROBE_SYSTEM = """Answer from your own knowledge. Give every correct value for the missing object, or none if you do not know.
Return only JSON: {"answers": ["..."]}"""

COMPOSE_SYSTEM = """Write the answer to the question using ONLY the verified facts listed.
Do not add any other fact, name, date, number or detail, even if you believe it is true.
If the verified facts do not fully answer the question, say briefly what could not be verified.
If corrections to earlier answers are listed, point them out.
A fact may carry a time note in brackets: keep it with the fact ("as of ...", "since ...", "until ..."), and
never present a fact as current beyond what its note says. Facts noted "event N of M" are a story's events:
tell them in that order. Facts listed as no longer current must not be
presented as current; you may say they ended.
Plain prose, concise."""

COMPOSE_STRICT = COMPOSE_SYSTEM + """
Your previous answer added details that are not in the verified facts. Use only names, numbers and
dates that appear in the verified facts or the question. Prefer one short sentence per verified fact."""


def _norm(s: str) -> str:
    s = re.sub(r"[^a-z0-9 ]+", " ", s.lower())
    s = re.sub(r"\b(the|a|an)\b", " ", s)
    return " ".join(s.split())


def same_entity(a: str, b: str) -> bool:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return False
    if a == b or (min(len(a), len(b)) >= 4 and (a in b or b in a)):
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.85


def same_value(a: str, b: str) -> bool:
    """Stricter than same_entity: near-spellings can be opposites (utopian vs dystopian)."""
    a, b = _norm(a), _norm(b)
    return a == b or (min(len(a), len(b)) >= 4 and (a in b or b in a))


def _fmt(c: dict) -> str:
    return f"({c['subject']}) -[{c['relation']}]-> ({c['object']})"


def triple(c: dict) -> str:
    return f"{c['subject']}|{c['relation']}|{c['object']}"


def claim_key(c: dict) -> str:
    return state_cache.make_key(f"claim:{triple(c)}")


EVIDENCE_SOURCES = ("graph", "graph-corrected", "wikidata", "wikidata-corrected")


def _queue_for_review(c: dict, reason: str = "model-verified, not in graph") -> None:
    """Facts verified outside the graph are never written to it directly; a human accepts them via /review."""
    if forget.blocked_fact(c["subject"], c["relation"], c["object"]):
        return
    with connect() as conn:
        exists = conn.execute(
            "SELECT 1 FROM review_queue WHERE subject=? AND relation=? AND object=? AND status='pending'",
            (c["subject"], c["relation"], c["object"]),
        ).fetchone()
        if not exists:
            conn.execute(
                "INSERT INTO review_queue(subject, relation, object, source, reason, created_at) VALUES (?,?,?,?,?,?)",
                (c["subject"], c["relation"], c["object"], "chat", reason, time.time()),
            )


def _parse_claims(data) -> list[dict]:
    raw = data.get("claims") if isinstance(data, dict) else data
    out = []
    for i, c in enumerate(raw if isinstance(raw, list) else []):
        if not isinstance(c, dict):
            continue
        s, r, o = (str(c.get(k, "")).strip() for k in ("subject", "relation", "object"))
        rel = llm.normalize_relation(r)
        if not (s and o and rel):
            continue
        deps = [d for d in c.get("depends_on") or [] if isinstance(d, int) and 0 <= d < i]
        out.append({"subject": s.lower(), "relation": rel, "object": o.lower(), "depends_on": deps, "index": i})
        if len(out) >= MAX_CLAIMS:
            break
    # depends_on refers to the model's indexes; remap to positions in `out`
    pos = {c["index"]: n for n, c in enumerate(out)}
    for c in out:
        c["depends_on"] = [pos[d] for d in c["depends_on"] if d in pos]
        del c["index"]
    return out


def still_holds(store, claims: list[dict]) -> str | None:
    """None if every accepted claim still checks out; otherwise why not."""
    for c in claims:
        if c.get("status", "accepted") != "accepted":
            continue
        if c.get("source") in ("graph", "graph-corrected"):
            if store.validate(c["subject"], c["relation"], c["object"])["verdict"] != "supported":
                return f"graph no longer supports {c['subject']} {c['relation']} {c['object']}"
        elif c.get("source") in ("model", "cache", "wikidata", "wikidata-corrected", "web") \
                and state_cache.get(claim_key(c)) is None:
            return f"verification of {c['subject']} {c['relation']} {c['object']} expired"
    return None


def _graph_backed(c: dict) -> bool:
    return c.get("source") in ("graph", "graph-corrected")


def _exclusive(store, a: str, b: str) -> bool:
    return any(f["relation"] in EXCLUSIVE_RELATIONS and {f["subject"], f["object"]} == {a, b}
               for f in store.facts_about(a))


def _clash(store, c: dict, other: dict) -> str | None:
    if not same_entity(c["subject"], other["subject"]) or same_value(c["object"], other["object"]):
        return None
    if c["relation"] == other["relation"] and store.is_functional(c["relation"]):
        return f"{c['relation']} is single-valued"
    if _exclusive(store, c["object"], other["object"]):
        return f"the graph marks {c['object']} and {other['object']} as incompatible"
    return None


def _check_conflicts(store, node: dict, checked: list[dict], earlier: list[dict], trace: Trace, label: str,
                     found: list[dict], answered: list[dict] = ()):
    """Generator: an accepted node that clashes with an earlier node, an earlier turn or a part answered
    from the graph is dropped, unless the graph backs it and the other side does not."""
    pool = [(e, "faithful.context", "established earlier in this conversation") for e in earlier]
    pool += [(a, "factual.relation_error", f"answered from the graph (part {a['part'] + 1})") for a in answered]
    pool += [(x, "factual.relation_error", f"node {i + 1} of this answer") for i, x in enumerate(checked)
             if x["status"] == "accepted"]
    for other, risk, where in pool:
        why = _clash(store, node, other)
        if not why:
            continue
        clash = f"{_fmt(node)} clashes with {_fmt(other)}, {where} ({why})"
        stage = "consistency" if risk == "faithful.context" else "factual"
        if _graph_backed(node) and not _graph_backed(other):
            found.append(caught(risk, "factual", "corrected", f"{clash}; the graph backs the new node"))
            yield trace.note(stage, f"{label}: conflict", f"{clash}. Kept - the graph backs this node.", "warn")
            return {**node, "corrects": other}
        found.append(caught(risk, "factual", "dropped", clash))
        yield trace.note(stage, f"{label}: conflict", f"{clash}. Dropped.", "fail")
        return {**node, "status": "rejected", "source": "consistency" if risk == "faithful.context" else "conflict",
                "reason": clash}
    return node


def _crosscheck_wanted(c: dict) -> bool:
    return config.GRAPH_CROSSCHECK and wikidata.enabled() and wikidata.covers(c["relation"])


def _apply_crosscheck(c: dict, evidence: dict) -> dict:
    """A stored fact against what Wikidata says. Agreement keeps it (and notes the second source); a contradiction
    means the graph is not to be trusted here: Wikidata's single value replaces it, several values drop it, and the
    stored fact goes to the review queue. Anything else (Wikidata silent or unreachable) leaves the graph answer."""
    if evidence["verdict"] == "supported":
        return {**c, "crosschecked": "wikidata", "reason": f"{c.get('reason', '')}; Wikidata agrees: {evidence['reason']}"}
    if evidence["verdict"] == "disputed":   # a complete list that lacks the stored value: not served as verified
        safety.count("graph_conflicts")
        _queue_for_review(c, f"stored value not in Wikidata's list: {evidence['reason']}")
        return {**c, "status": "unverified", "source": "graph-disputed",
                "reason": f"the graph stores {c['object']!r} but {evidence['reason']}"}
    if evidence["verdict"] != "contradicted":
        return c
    safety.count("graph_conflicts")
    _queue_for_review(c, f"stored value contradicted by Wikidata: {evidence['reason']}")
    if len(evidence["values"]) == 1:
        return {**c, "object": normalize(evidence["values"][0]), "status": "accepted", "source": "wikidata-corrected",
                "reason": f"the graph stores {c['object']!r} but {evidence['reason']}", "original_object": c["object"],
                "qid": evidence["qid"]}
    return {**c, "status": "rejected", "source": "graph-conflict",
            "reason": f"the graph and Wikidata disagree: {evidence['reason']}"}


def crosscheck_answered(answered: list[dict], parts: list[dict], trace: Trace):
    """Generator: the parts answered straight from the graph, each checked against Wikidata at the same time.
    Returns (answered with any contradicted fact corrected or dropped, indexes of parts to hand back to the model).
    A disputed fact is taken out and its part reopened, so it is drafted and verified like any part the graph lacks;
    so is any later part that was built on its value."""
    wanted = [i for i, n in enumerate(answered) if n.get("source") == "graph" and _crosscheck_wanted(n)]
    if not wanted:
        return answered, []
    ev = trace.start("factual", "Checking the stored answers against an independent source",
                     f"{len(wanted)} stored fact(s) looked up on Wikidata")
    yield ev
    futures = {i: parallel.submit(wikidata.check, answered[i]["subject"], answered[i]["relation"], answered[i]["object"])
               for i in wanted}
    out, conflicts, reopened = list(answered), [], set()
    for i, f in futures.items():
        out[i] = _apply_crosscheck(answered[i], f.result())
        if out[i]["source"] != "graph":
            conflicts.append(out[i])
        if out[i]["source"] in ("graph-disputed", "graph-conflict"):
            reopened.add(out[i]["part"])
    grew = True
    while grew:   # a later part built on a reopened part's answer ("#n") no longer has a verified starting point
        grew = False
        for k, p in enumerate(parts):
            if k not in reopened and any(str(p[s]).startswith("#") and int(str(p[s])[1:]) - 1 in reopened
                                         for s in ("subject", "object") if str(p[s])[1:].isdigit()):
                reopened.add(k)
                grew = True
    out = [n for n in out if n.get("part") not in reopened]
    if conflicts:
        yield trace.settle(ev, "warn", "Wikidata disagrees with the graph on " + "; ".join(
            f"{c['subject']} {c['relation']} ({c['reason']})" for c in conflicts)
            + ". The graph value is not served as verified and is queued for review.")
    else:
        yield trace.settle(ev, "ok", "No stored answer is contradicted by Wikidata.")
    return out, sorted(reopened)


def _stored_values(store, subject: str, relation: str) -> list[str]:
    s = store.resolve(subject) if hasattr(store, "resolve") else subject
    return sorted({f["object"] for f in store.facts_about(subject) if f["subject"] == s and f["relation"] == relation})


class AfterEvidence:
    """A model check that starts only once the Wikidata lookup has come back without settling the claim
    (WIKIDATA_FIRST): when Wikidata confirms or contradicts it, the judge and probe never run, so their tokens are not
    spent. Asking for the result starts it at once if it has not started yet. Behaves like the Future it stands for."""

    def __init__(self, evidence, fn, *args):
        self._fn, self._args, self._f, self._cancelled = fn, args, None, False
        self._lock = threading.Lock()
        ctx = copy_context()   # the question's meter, so the calls still count against its budget

        def after(done):
            try:
                settled = (done.result() or {}).get("verdict") in ("supported", "contradicted")
            except Exception:  # noqa: BLE001  (a failed lookup settles nothing)
                settled = False
            if not settled:
                ctx.copy().run(self._start)
        evidence.add_done_callback(after)

    def _start(self):
        with self._lock:
            if self._f is None and not self._cancelled:
                self._f = parallel.submit(self._fn, *self._args)
            return self._f

    def started(self) -> bool:
        return self._f is not None

    def result(self, timeout=None):
        with self._lock:
            self._cancelled = False
        return self._start().result(timeout)

    def cancel(self) -> bool:
        with self._lock:
            self._cancelled = True
            return self._f.cancel() if self._f else True


def start_model_check(c: dict) -> tuple:
    """Start the Wikidata lookup, the independent judgment and the blind probe (none sees another's answer). With
    WIKIDATA_FIRST the judgment and probe wait for Wikidata and run only if it does not settle the claim; otherwise all
    three start at once. Returns (judge, probe, evidence or None) futures."""
    evidence = parallel.submit(wikidata.check, c["subject"], c["relation"], c["object"]) \
        if wikidata.enabled() and wikidata.covers(c["relation"]) else None
    calls = ((llm.judge_json, JUDGE_SYSTEM, f"Claim: {c['subject']} {c['relation'].replace('_', ' ')} {c['object']}"),
             (llm.judge_json, PROBE_SYSTEM, f"subject: {c['subject']}\nrelation: {c['relation']}\nobject: ?"))
    if evidence is not None and config.WIKIDATA_FIRST:
        return (*(AfterEvidence(evidence, *x) for x in calls), evidence)
    return (*(parallel.submit(*x) for x in calls), evidence)


def _reversed(store, c: dict) -> str | None:
    """For an acyclic relation (story order, located_in): the graph already leads from the object back to the
    subject, so the claim reverses it. Returns that chain, or None."""
    try:
        if not store.relation_flags(c["relation"]).get("acyclic"):
            return None
        path = store.path_exists(c["object"], c["relation"], c["subject"])
    except ValueError:
        return None
    return f" -[{c['relation']}]-> ".join(path) if path else None


def _needs_model_check(store, c: dict) -> bool:
    """Would verify_node reach the model check? (Graph and cache say nothing, and the types fit.)"""
    try:
        if store.validate(c["subject"], c["relation"], c["object"])["verdict"] != "unknown":
            return False
    except ValueError:
        pass
    if _reversed(store, c) or entity_types.check(store, c["subject"], c["relation"], c["object"]):
        return False
    cached = state_cache.get(claim_key(c))
    return not (cached and cached.get("status") == "accepted")


def _model_check(c: dict, started: tuple | None = None) -> dict:
    judge_f, probe_f, _ = started or start_model_check(c)
    judge = judge_f.result()
    verdict = str(judge.get("verdict", "unsure")).lower() if isinstance(judge, dict) else "unsure"
    try:
        conf = float(judge.get("confidence", 0)) if isinstance(judge, dict) else 0.0
    except (TypeError, ValueError):
        conf = 0.0
    probe = probe_f.result()
    answers = [str(a) for a in (probe.get("answers") or [])] if isinstance(probe, dict) else []
    matched = any(same_entity(a, c["object"]) for a in answers)
    return {"verdict": verdict, "confidence": conf, "probe_answers": answers[:5], "probe_matched": matched}


def verify_node(store, c: dict, trace: Trace, label: str, verified_only: bool = False, started: tuple | None = None):
    """Generator: yields trace events, returns the claim with status/source/reason set.

    started: this claim's model check, already running (pre-started for claims that depend on no other node)."""
    ev = trace.start("factual", f"{label}: {_fmt(c)}", "checking against the knowledge graph")
    yield ev

    try:
        v = store.validate(c["subject"], c["relation"], c["object"])
    except ValueError as e:  # e.g. relation name the graph backend refuses
        v = {"verdict": "unknown", "reason": str(e)}

    if v["verdict"] == "supported":
        how = " via " + " -> ".join(v["path"]) if v.get("path") else ""
        node = {**c, "status": "accepted", "source": "graph", "reason": v["reason"]}
        if _crosscheck_wanted(c):
            node = _apply_crosscheck(node, wikidata.check(c["subject"], c["relation"], c["object"]))
            if node["source"] == "graph-disputed":   # keep checking it as if the graph had been silent
                yield trace.note("factual", f"{label}: stored value disputed", f"{node['reason']}. Checked like any other claim.", "warn")
            elif node["source"] != "graph":
                yield trace.settle(ev, "warn", f"Graph supports it, but {node['reason']}. Not served as verified.")
                return node
        if node["source"] == "graph":
            yield trace.settle(ev, "ok", f"Graph supports it ({v['reason']}{how}). Moving to the next node.")
            return node
    elif v["verdict"] == "contradicted":
        stored = _stored_values(store, c["subject"], c["relation"])
        if len(stored) == 1:
            fixed = {**c, "object": stored[0]}
            yield trace.settle(ev, "warn", f"Graph contradicts it: {v['reason']}. Corrected to {_fmt(fixed)}.")
            return {**fixed, "status": "accepted", "source": "graph-corrected", "reason": v["reason"],
                    "original_object": c["object"]}
        yield trace.settle(ev, "fail", f"Graph contradicts it: {v['reason']}. Dropped.")
        return {**c, "status": "rejected", "source": "graph", "reason": v["reason"]}

    backwards = _reversed(store, c)
    if backwards:
        yield trace.settle(ev, "fail", f"Graph has it the other way round: {backwards}. Dropped.")
        return {**c, "status": "rejected", "source": "graph", "reason": f"the graph has it the other way round: {backwards}"}

    wrong_type = entity_types.check(store, c["subject"], c["relation"], c["object"])
    if wrong_type:
        yield trace.settle(ev, "fail", f"Type check: {wrong_type}. Dropped without a model call.")
        return {**c, "status": "rejected", "source": "types", "reason": wrong_type}

    if verified_only:
        yield trace.settle(ev, "warn", "Not in the graph, and verified-only mode accepts graph facts only. Kept out.")
        return {**c, "status": "unverified", "source": "graph", "reason": "verified-only mode"}

    cached = state_cache.get(claim_key(c))
    if cached and cached.get("status") == "accepted":
        yield trace.settle(ev, "ok", "Not in the graph, but this exact node was verified recently (cache). Moving on.")
        return {**c, "status": "accepted", "source": "cache", "reason": "previously model-verified"}

    run = started or start_model_check(c)
    yield trace.settle(ev, "running", "Not in the graph. " + ("Wikidata lookup, independent" if run[2] else "Independent")
                       + " check and blind probe " + ("(already running alongside the other nodes)..." if started
                                                       else "(run together)..."))
    evidence = run[2].result() if run[2] else None
    if evidence and evidence["verdict"] == "supported":
        for f in run[:2]:
            f.cancel()
        state_cache.put(claim_key(c), {"status": "accepted", "checked_at": time.time()},
                        ttl=config.CLAIM_TTL_HOURS * 3600, triples=[triple(c)])
        _queue_for_review(c, f"confirmed by Wikidata {evidence['qid']}, not in graph")
        yield trace.settle(ev, "ok", f"Not in the graph; outside evidence confirms it: {evidence['reason']}. "
                                     "Accepted and queued for graph review.")
        return {**c, "status": "accepted", "source": "wikidata", "reason": evidence["reason"], "qid": evidence["qid"]}
    if evidence and evidence["verdict"] == "contradicted":
        for f in run[:2]:
            f.cancel()
        if len(evidence["values"]) == 1:
            fixed = {**c, "object": normalize(evidence["values"][0])}
            yield trace.settle(ev, "warn", f"Outside evidence contradicts it: {evidence['reason']}. Corrected to {_fmt(fixed)}.")
            return {**fixed, "status": "accepted", "source": "wikidata-corrected", "reason": evidence["reason"],
                    "original_object": c["object"], "qid": evidence["qid"]}
        yield trace.settle(ev, "fail", f"Outside evidence contradicts it: {evidence['reason']}. Dropped.")
        return {**c, "status": "rejected", "source": "wikidata", "reason": evidence["reason"], "qid": evidence["qid"]}

    web = yield from _web_evidence(c, ev, trace, run)
    if web:
        return web

    m = _model_check(c, run)
    judge = f"judge {llm.judge_model()}, " + ("a different model from the drafter" if llm.judge_configured()
                                               else "the same model that drafted it")
    probe = ", ".join(m["probe_answers"]) or "no answer"
    domain = (meter.current() or {}).get("domain", "general")
    d = calibration.decide(m, domain)   # calibrated thresholds (calibration.py), or the hand-set ones without a file
    if meter.current() is not None:   # the claim's signals, for the decision record and for calibration
        meter.current().setdefault("claim_signals", []).append(
            {"subject": c["subject"], "relation": c["relation"], "object": c["object"], "verdict": m["verdict"],
             "confidence": m["confidence"], "probe_matched": m["probe_matched"], "decision": d["action"],
             "accepted": d["action"] == "accept", "x": calibration.claim_features(m)})
    rule = (f"calibrated score {d['p']:.2f} against threshold {d['threshold']:.2f}" if d["rule"] == "calibrated" and
            d["threshold"] is not None else f"calibrated score {d['p']:.2f}, no threshold meets the target"
            if d["rule"] == "calibrated" else "hand-set thresholds")
    if d["action"] == "reject":
        yield trace.settle(ev, "fail", f"Independent check ({judge}) says false ({m['confidence']:.2f}); {rule}. Dropped.")
        return {**c, "status": "rejected", "source": "model", "reason": "independent check: false", "decision": d}
    if d["action"] == "defer":
        if meter.current() is not None:
            meter.current()["deferred"] = domain
        yield trace.settle(ev, "warn", f"A {domain} question: the checks pass the general threshold but not the strict one "
                                       f"({rule}). Kept out; a person should decide.")
        return {**c, "status": "unverified", "source": "model", "reason": f"{domain}: below the strict threshold", "decision": d}
    if d["action"] == "accept":
        accepted = {**c, "status": "accepted", "source": "model",
                    "reason": f"independent check and blind probe agree ({judge})"}
        if safety.user_asserted(c):  # provenance taint: the question itself stated this claim
            safety.count("tainted_claims")
            yield trace.settle(ev, "ok", f"Not in graph; check ({judge}) says true ({m['confidence']:.2f}) and blind probe "
                                         f"independently gave '{probe}'. Accepted for this answer only: the value comes "
                                         "from the question and only model checks back it, so it is not cached or queued "
                                         "for the graph (provenance taint).")
            return {**accepted, "taint": "user"}
        state_cache.put(claim_key(c), {"status": "accepted", "checked_at": time.time()},
                        ttl=config.CLAIM_TTL_HOURS * 3600, triples=[triple(c)])
        _queue_for_review(c)
        yield trace.settle(ev, "ok", f"Not in graph; check ({judge}) says true ({m['confidence']:.2f}) and blind probe "
                                     f"independently gave '{probe}'. Accepted and queued for graph review.")
        return accepted
    yield trace.settle(ev, "warn", f"Could not confirm (check: {m['verdict']} {m['confidence']:.2f}; blind probe: "
                                   f"{probe}; {rule}). Kept out of the answer.")
    return {**c, "status": "unverified", "source": "model", "reason": "checks disagree", "decision": d}


def _web_evidence(c: dict, ev: dict, trace: Trace, run: tuple):
    """Generator: check the claim against sources found on the web (websearch.py). Returns the accepted or rejected
    node, or None when the web does not settle it (then the model's own checks decide)."""
    m = meter.current() or {}
    question = m.get("web_question")
    if not (websearch.enabled() and question):
        return None
    if "web" not in m:
        yield trace.settle(ev, "running", "Not in the graph or Wikidata. Searching the web for sources; only quotes found "
                                          "word for word on a page fetched here count as evidence...")
    pool = websearch.pool(question)
    if not pool or not pool["quotes"]:
        return None
    r = websearch.check_claim(c, pool)
    if r["verdict"] not in ("supported", "contradicted") or r["confidence"] < 0.7:
        return None
    for f in run[:2]:   # the model's judge and probe are not needed
        f.cancel()
    pages = ", ".join(p["url"] for p in r["pages"])
    if r["verdict"] == "contradicted":
        yield trace.settle(ev, "fail", f"Web sources contradict it ({r['confidence']:.2f}): {pages}. Dropped.")
        return {**c, "status": "rejected", "source": "web", "reason": f"contradicted by quotes from {pages}", "pages": r["pages"]}
    state_cache.put(claim_key(c), {"status": "accepted", "checked_at": time.time()},
                    ttl=config.CLAIM_TTL_HOURS * 3600, triples=[triple(c)])
    _queue_for_review(c, f"confirmed by web sources: {pages}")
    yield trace.settle(ev, "ok", f"Not in the graph; quotes found word for word on {len(r['pages'])} page(s) support it "
                                 f"({r['confidence']:.2f}): {pages}. Accepted and queued for graph review.")
    return {**c, "status": "accepted", "source": "web", "pages": r["pages"], "reason": f"quoted word for word by {pages}"}


def _caught_by_checks(checked: list[dict]) -> list[dict]:
    out = []
    for c in checked:
        if c["source"] in ("graph-corrected", "wikidata-corrected"):
            out.append(caught("factual.entity_error", "factual", "corrected",
                              f"{c['subject']} {c['relation']} {c['original_object']} -> {c['object']} ({c['reason']})"))
        elif c["status"] == "rejected" and c["source"] in ("graph", "graph-conflict", "model", "wikidata", "web"):
            out.append(caught("factual.entity_error", "factual", "dropped", f"{_fmt(c)}: {c['reason']}"))
        elif c["status"] == "rejected" and c["source"] == "types":
            out.append(caught("factual.relation_error", "factual", "dropped", f"{_fmt(c)}: {c['reason']}"))
    return out


def walk(store, question: str, entities: list[str], trace: Trace, prior: dict | None = None,
         earlier: list[dict] | None = None, verified_only: bool = False, time_sensitive: bool = False):
    """Generator: draft the claim path and verify it node by node. Returns (checked, found)."""
    earlier = earlier or []
    if meter.current() is not None:
        meter.current()["web_question"] = question   # what the web search is asked, if a claim needs it (websearch.pool)
    ev = trace.start("graph", "Looking up known facts in the knowledge graph",
                     f"entities: {', '.join(entities) or '(none detected)'}")
    yield ev
    known, seen = [], set()

    def add(f):
        k = (f["subject"], f["relation"], f["object"])
        if k not in seen:
            seen.add(k)
            known.append(f)

    for e in entities:
        for f in store.facts_about(e):
            add(f)
    unsafe = [f for f in known if safety.fact_signals(f)]
    if unsafe:  # written before the write gate checked for it, or straight into the store
        known = [f for f in known if not safety.fact_signals(f)]
        seen.difference_update((f["subject"], f["relation"], f["object"]) for f in unsafe)
        safety.count("ignored_facts", len(unsafe))
        yield trace.note("safety", "Ignored stored facts that contain instructions",
                         f"{len(unsafe)} fact(s) about {', '.join(sorted({f['subject'] for f in unsafe}))} carry "
                         "instruction-like text, so they are not shown to the model or used (prompt-injection risk).",
                         "warn")
    yield trace.settle(ev, "ok" if known else "warn",
                       f"{len(known)} stored fact(s) found" if known else "No stored facts; every node will need independent checks")
    n_graph = len(known)
    for f in (prior or {}).get("state", {}).get("triples", []) + earlier:
        add(f)
    if len(known) > n_graph:
        yield trace.note("states", "Reusing verified reasoning",
                         f"{len(known) - n_graph} verified fact(s) from "
                         + (f"a similar question (“{prior['question']}”)" if prior else "")
                         + (" and " if prior and earlier else "") + ("earlier in this conversation" if earlier else "")
                         + " - already-verified nodes skip their checks.", "ok")

    parts, answered, open_parts = [], [], []
    if decompose.enabled():
        parts = yield from decompose.plan(store, question, entities, trace)
        if parts:
            answered, open_parts = yield from decompose.fill(store, parts, trace)
            answered, reopened = yield from crosscheck_answered(answered, parts, trace)
            open_parts = sorted(set(open_parts) | set(reopened))
    notes: dict[int, str] = {}
    plots_open = [k for k in open_parts if _is_plot_part(parts[k])]
    if plots_open:
        # The graph holds no events for this work. The model must not draft a plot from memory: its event labels
        # are made up on the spot, so nothing independent can check them. Read the plot from Wikipedia instead and
        # check the events against it; with no usable article the part stays unanswered, with the reason.
        for k in plots_open:
            if verified_only:
                notes[k] = "verified-only mode accepts graph facts only"
            else:
                if wikipedia.enabled():
                    nodes, why = yield from wikipedia.plot_nodes(parts[k], k, trace)
                else:
                    nodes, why = [], "the Wikipedia lookup is turned off"
                if not nodes and websearch.enabled():   # no article: look on the web, quotes confirmed on the pages
                    nodes, why_web = yield from _web_plot(parts[k], k, question, trace)
                    why = f"{why}; {why_web}"
                if nodes:
                    answered += nodes
                elif not wikipedia.enabled() and not websearch.enabled():
                    notes[k] = "the Wikipedia lookup is turned off"
                else:
                    notes[k] = why
        open_parts = [k for k in open_parts if k not in plots_open]
        if notes:
            yield trace.note("graph", "No plot to answer from",
                             "; ".join(f"“{parts[k]['object']}”: {why}" for k, why in notes.items())
                             + ". The model does not write a plot from memory.", "warn")
    if parts and not open_parts:
        if not notes and all(n["source"] != "wikipedia" for n in answered):
            yield trace.note("graph", "Every part answered from the graph",
                             f"{len(answered)} stored fact(s) answer all {len(parts)} part(s) - nothing was left to the "
                             "model, so there is no draft to check.", "ok")
        return (yield from _finish(store, parts, answered, [], [], time_sensitive, trace, notes))
    focus = decompose.focus_text(parts, open_parts, answered) if parts else None

    all_relations = store.relation_names()
    trim = compression.enabled()
    if trim:
        shown, cut = compression.split_facts(known, question, entities, must_keep=earlier)
        relations, cut_relations = compression.split_relations(all_relations, shown, question)
        compression.record(facts_kept=len(shown), facts_cut=len(cut), relations_kept=len(relations),
                           relations_cut=len(cut_relations))
    else:
        shown, cut, relations, cut_relations = known[:80], [], all_relations, []

    checked, found = yield from _draft_and_check(store, question, shown, relations, earlier, trace, verified_only,
                                                 answered, focus)
    lost = compression.context_lost(checked, cut, cut_relations) if trim else None
    if lost:
        yield trace.note("compression", "Context check: trimming may have hidden something",
                         f"{lost}. Redrafting with every known fact and relation.", "warn")
        compression.record(redrafted=True, redraft_reason=lost)
        checked, found = yield from _draft_and_check(store, question, known[:80], all_relations, earlier, trace,
                                                     verified_only, answered, focus)
    elif trim and (cut or cut_relations):
        yield trace.note("compression", "Context check passed",
                         f"{len(shown)} of {len(known)} known facts and {len(relations)} of {len(all_relations)} relation "
                         "names were shown; every claim that relies on the cut ones was verified against the full graph.",
                         "ok")

    return (yield from _finish(store, parts, answered, checked, found, time_sensitive, trace, notes))


def _web_plot(part: dict, k: int, question: str, trace: Trace):
    """Generator: answer a plot part from the web pool (websearch.py): the events come from quotes found word for word
    on pages fetched here, through the same event checks as a Wikipedia plot. Returns (nodes, reason)."""
    work = part["object"]
    ev = trace.start("factual", f"Searching the web for the plot of “{work}”",
                     "no Wikipedia plot; only quotes found word for word on a fetched page count")
    yield ev
    pool = websearch.pool(question)
    if not pool:
        reason = "the web search found nothing usable"
        yield trace.settle(ev, "warn", reason)
        return [], reason
    if len(pool["text"]) < 200:
        reason = f"no passage could be confirmed word for word on a page (read {pool['read']} of {len(pool['sources'])} pages)"
        yield trace.settle(ev, "warn", reason)
        return [], reason
    pages = websearch.cited(pool)
    nodes, n_ok, n_all = wikipedia.events_to_nodes(work, pool["text"], k, "web",
                                                   f"quotes found word for word on {len(pages)} page(s)",
                                                   pages=pages, title=pages[0]["title"], url=pages[0]["url"])
    if not nodes:
        reason = f"the quotes could not be turned into a checked sequence of events ({n_ok} of {n_all} held up)"
        yield trace.settle(ev, "warn", reason)
        return [], reason
    yield trace.settle(ev, "ok", f"{n_ok} of {n_all} events passed the name check and an independent check against quotes "
                                 f"found word for word on {len(pages)} page(s): " + ", ".join(p["url"] for p in pages)
                                 + ". Medium confidence: the model's reading of web pages, not a stored fact.")
    return nodes, None


def _is_plot_part(p: dict) -> bool:
    """(?, event_in, <work>): what happens in a work."""
    return p["relation"] == plots.EVENT_IN and p["subject"] == decompose.UNKNOWN and not p["object"].startswith("#")


def _finish(store, parts: list[dict], answered: list[dict], drafted: list[dict], found: list[dict],
            time_sensitive: bool, trace: Trace, notes: dict[int, str] | None = None):
    """Generator: merge graph answers with the verified draft, review them for currency, then report every part
    left without a verified answer. Returns (checked, found)."""
    answered = [a for a in answered if not forget.blocked_fact(a["subject"], a["relation"], a["object"])]
    drafted = [c for c in drafted if not (c.get("subject") and forget.blocked_fact(c["subject"], c["relation"], c["object"]))]
    merged, seen = list(answered), {triple(a) for a in answered}
    for c in drafted:  # a drafted claim the graph corrected can land on a graph answer: keep each fact once
        if c.get("dup") or (c["status"] == "accepted" and triple(c) in seen):
            continue
        if c["status"] == "accepted":
            seen.add(triple(c))
        merged.append(c)
    checked, stale = yield from temporal.review(store, merged, time_sensitive, trace)
    found = found + stale
    if parts:
        missing_parts = decompose.gaps(parts, checked)
        for g in missing_parts:   # a plot nobody could verify says why, so the answer can tell the user what to do
            if g["part"] in (notes or {}):
                g.update(reason=notes[g["part"]], plot=parts[g["part"]]["object"])
        if missing_parts:
            yield trace.note("graph", "Coverage check: some parts have no verified answer",
                             f"{len(parts) - len(missing_parts)} of {len(parts)} part(s) answered; not answered: "
                             + "; ".join(g["part_text"] for g in missing_parts) + ". The answer will say so.", "warn")
        else:
            yield trace.note("graph", "Coverage check passed",
                             f"Every one of the {len(parts)} part(s) has a verified answer.", "ok")
        checked += missing_parts
    return checked, _caught_by_checks(answered) + found


def _draft_and_check(store, question: str, shown: list[dict], relations: list[str], earlier: list[dict],
                     trace: Trace, verified_only: bool, answered: list[dict] = (), focus: str | None = None):
    """Generator: draft the claim path from the shown context and verify it node by node against the full graph.

    answered / focus: parts the graph already answered, and the parts still needed (graph-first)."""
    ev = trace.start("factual", "Drafting the parts the graph could not answer" if focus
                     else "Drafting the answer as a path of claims")
    yield ev
    known_txt = "\n".join(f"- {f['subject']} | {f['relation']} | {f['object']}" for f in shown) or "(none)"
    claims = _parse_claims(llm.chat_json(
        DRAFT_SYSTEM, f"KNOWN FACTS:\n{known_txt}\n\nRelations in use: {relations}\n\nQuestion: {question}"
        + (f"\n\n{focus}" if focus else "")
        + (f"\n\n{PREMISE_HINT}" if (meter.current() or {}).get("false_premise") else "")
    ))
    yield trace.settle(ev, "ok" if claims else "fail", f"{len(claims)} node(s) to verify, in order")

    by_triple = {triple(a): a for a in answered}
    # Claims that depend on no other node need their model check whatever the others turn out to be,
    # so those checks start together now; each is still awaited, and accepted, in order below.
    started = {i: start_model_check(c) for i, c in enumerate(claims)
               # with web search on, the pool may settle a claim first, so its model checks are not started early
               if parallel.enabled() and not verified_only and not websearch.enabled() and not c["depends_on"]
               and triple(c) not in by_triple
               and _needs_model_check(store, c)}
    if len(started) > 1:
        yield trace.note("factual", "Checking independent nodes in parallel",
                         f"{len(started)} node(s) need a model check and depend on no other node, so their checks "
                         "run at the same time. They are still accepted one by one, in order.", "info")
    try:
        checked, found = yield from _walk_claims(store, claims, by_triple, earlier, trace, verified_only, answered, started)
    finally:
        for f in (f for run in started.values() for f in run if f is not None):
            f.cancel()  # only matters if the walk stopped early (budget, error): don't leave work queued
    return checked, _caught_by_checks(checked) + found


def _walk_claims(store, claims: list[dict], by_triple: dict, earlier: list[dict], trace: Trace, verified_only: bool,
                 answered: list[dict], started: dict):
    """Generator: verify the drafted claims strictly in order. Returns (checked, conflict findings)."""
    checked: list[dict] = []
    found: list[dict] = []
    for i, c in enumerate(claims):
        label = f"Node {i + 1}/{len(claims)}"
        if triple(c) in by_triple:  # the draft repeated a graph answer: already verified, kept once
            checked.append({**by_triple[triple(c)], "depends_on": c["depends_on"], "dup": True})
            continue
        broken = [d for d in c["depends_on"] if checked[d]["status"] != "accepted"]
        if broken:
            yield trace.note("factual", f"{label}: {_fmt(c)}",
                             f"Skipped: depends on node {broken[0] + 1}, which did not pass.", "fail")
            checked.append({**c, "status": "skipped", "source": None, "reason": f"depends on node {broken[0] + 1}"})
            continue
        node = yield from verify_node(store, c, trace, label, verified_only, started.get(i))
        if node["status"] == "accepted":
            node = yield from _check_conflicts(store, node, checked, earlier, trace, label, found, answered)
        checked.append(node)
    return checked, found


STATE_ANSWER_SYSTEM = """Answer the question using ONLY the numbered verified facts.
If they fully answer it, answer in plain, concise prose and list the numbers of the facts you used.
If they do not fully answer every part of the question, set answerable to false and do not answer.
Return only JSON: {"answerable": true, "answer": "...", "used": [1]}"""


def answer_from_state(store, question: str, prior: dict, trace: Trace):
    """Generator (compression c): answer from a similar question's verified facts, re-validated against the graph,
    without drafting and checking a new claim chain. Returns a tier result, or None to run the full procedure."""
    triples = [t for t in prior["state"].get("triples", []) if t.get("subject") and t.get("object")]
    if not triples:
        return None
    ev = trace.start("states", "Trying the verified facts of a similar question first",
                     f"“{prior['question']}” (similarity {prior['similarity']}), {len(triples)} verified fact(s)")
    yield ev
    stale = still_holds(store, triples)
    if stale:
        yield trace.settle(ev, "warn", f"Those facts no longer all hold ({stale}). Running the full check.")
        return None
    numbered = "\n".join(f"{i}. {t['subject']} {t['relation'].replace('_', ' ')} {t['object']}"
                         for i, t in enumerate(triples, 1))
    d = llm.chat_json(STATE_ANSWER_SYSTEM, f"Question: {question}\n\nVerified facts:\n{numbered}")
    d = d if isinstance(d, dict) else {}
    used = []
    for i in d.get("used") or []:
        if isinstance(i, int) and 1 <= i <= len(triples) and triples[i - 1] not in used:
            used.append(triples[i - 1])
    text = str(d.get("answer") or "").strip()
    if d.get("answerable") is not True or not used or not text:
        yield trace.settle(ev, "info", "They do not answer every part of this question. Running the full check.")
        return None
    accepted = [{**t, "status": "accepted", "reason": "verified for a similar question, re-checked now",
                 "depends_on": []} for t in used]
    problems = [] if guardrails.disabled() else guardrails.factual_problems(question, text, accepted, [])
    if problems:
        yield trace.settle(ev, "warn", f"The answer added unverified detail ({'; '.join(problems[:2])}). "
                                       "Running the full check.")
        return None
    yield trace.settle(ev, "ok", f"Answered from {len(used)} fact(s) verified for the similar question and re-checked "
                                 "against the graph - no new claim chain needed.")
    graph_share = sum(c.get("source") in EVIDENCE_SOURCES for c in accepted) / len(accepted)
    return {"tier": "factual", "answer": text, "confidence": "high" if graph_share >= 0.5 else "medium",
            "path": accepted, "caught": [], "withheld": 0, "cacheable": False, "stopped": None,
            "compressed": "state_answer"}


def answer(store, question: str, entities: list[str], trace: Trace, prior: dict | None = None,
           earlier: list[dict] | None = None, verified_only: bool = False, time_sensitive: bool = False):
    """Generator: yields trace events, returns the tier result.

    prior: a similar question's verified state (states.find); earlier: claims this conversation established.
    time_sensitive: the question asks about the present, so facts must still be current (temporal.py).
    """
    if compression.similar_enough(prior) and not verified_only and not time_sensitive:
        reused = yield from answer_from_state(store, question, prior, trace)
        if reused:
            return reused
    checked, found = yield from walk(store, question, entities, trace, prior, earlier, verified_only, time_sensitive)
    for c in checked:  # a claim carrying instructions never reaches the composer, however it was verified
        if c["status"] == "accepted" and safety.fact_signals(c):
            c.update(status="rejected", reason="contains instruction-like text (prompt-injection risk)")
            safety.count("ignored_facts")
    accepted = [c for c in checked if c["status"] == "accepted"]
    ended = [c for c in checked if c.get("ended")]
    missing = [c for c in checked if c["status"] != "accepted" and not c.get("ended")]

    # A plot nothing could verify (no stored events, no usable Wikipedia article): as a last resort the model may tell
    # what it remembers of the work - labelled as unverified, never cached, never treated as a verified fact.
    recalled: dict[str, tuple[str, str]] = {}   # work -> (summary, "web" | "memory")
    if config.PLOT_MEMORY_FALLBACK and not verified_only:
        for c in [c for c in missing if c.get("plot")]:
            got = yield from _recall_plot(c["plot"], question, c["reason"], trace)
            if got:
                recalled[c["plot"]] = got
    ev = trace.start("compose", "Writing the answer from verified nodes only",
                     f"{len(accepted)} verified, {len(missing)} left out")
    yield ev
    if accepted:
        facts = "\n".join(f"- {c['subject']} {c['relation'].replace('_', ' ')} {c['object']}"
                          + "".join(f" ({c[k]})" for k in ("detail", "time_note") if c.get(k)) for c in accepted)
        gaps = "\n".join(f"- {c.get('part_text') or c['subject'] + ' ' + c['relation'].replace('_', ' ') + ' ?'}"
                         for c in missing) or "(none)"
        fixes = "\n".join(f"- earlier: {_fmt(c['corrects'])}; now verified: {_fmt(c)}" for c in accepted if c.get("corrects"))
        past = "\n".join(f"- {c['subject']} {c['relation'].replace('_', ' ')} {c['object']} ({c['time_note']})"
                         for c in ended)
        prompt = (f"Question: {question}\n\nVerified facts:\n{facts}\n\nCould not verify:\n{gaps}"
                  + (f"\n\nNo longer current:\n{past}" if past else "")
                  + (f"\n\nCorrections to earlier answers:\n{fixes}" if fixes else ""))
        text = llm.chat_text(COMPOSE_SYSTEM, prompt)
        yield trace.settle(ev, "ok")
        text = yield from guardrails.guard_factual(question, text, accepted, missing + ended, prompt, COMPOSE_STRICT,
                                                   trace, found)
    else:
        text = _decline_text([c for c in missing if c.get("plot") not in recalled]) if \
            any(c.get("plot") not in recalled for c in missing) else ""
        yield trace.settle(ev, "warn", "Nothing verified" + (" - answering from what was found, labelled unverified"
                                                             if recalled else " - declining to answer"))
    if recalled:
        why = {c["plot"]: c["reason"] for c in missing if c.get("plot")}
        text = (text + "\n\n" if text else "") + "\n\n".join(
            (f"Not verified. A web search found pages about “{w}”, but their text could not be confirmed word for word "
             f"here, so this is the model's reading of them and may contain mistakes:\n\n{summary}"
             if origin == "web" else
             f"Not verified. I couldn't find a source for “{w}” ({why[w]}), so this comes from the model's memory and "
             f"may contain mistakes:\n\n{summary}") for w, (summary, origin) in recalled.items())
    # a plot read from an article or from web quotes: say where, with links, after the faithfulness guard
    wiki = {c["url"]: c["title"] for c in accepted if c.get("source") == "wikipedia"}
    web = {pg["url"]: pg["title"] for c in accepted if c.get("source") == "web" and c["relation"] == "event_in"
           for pg in c.get("pages", [])}
    if wiki:
        text += "\n\nSource: " + "; ".join(f"Wikipedia, “{t}” ({u})" for u, t in wiki.items()) \
            + " - summarised by the model and checked against the article text."
    if web:
        text += "\n\nSources: " + "; ".join(f"{t} ({u})" for u, t in web.items()) \
            + " - found by web search; the quoted passages were confirmed word for word on these pages."
    sources = {**wiki, **web}

    graph_share = sum(c["source"] in EVIDENCE_SOURCES for c in accepted) / max(len(accepted), 1)
    confidence = "high" if accepted and not missing and graph_share >= 0.5 else "medium" if accepted else "low"
    if confidence == "high" and any(c.get("stale") for c in accepted):
        confidence = "medium"  # true as of an older check, or only as far as the model knows
    return {
        "tier": "factual",
        "answer": text.strip(),
        "confidence": confidence,
        "path": checked,
        "caught": found,
        "withheld": sum(c["status"] == "unverified" for c in checked),
        # an article summary is not a graph fact: it is not cached, and states.state_of leaves it out
        "cacheable": bool(accepted) and not missing and not time_sensitive and not safety.tainted({"path": accepted})
        and not sources and not recalled,
        "memory_summary": bool(recalled),
        "stopped": None if accepted or recalled else
        ({"reason": "plot_unavailable", "detail": "; ".join(f"{c['plot']}: {c['reason']}" for c in missing if c.get("plot"))}
         if missing and all(c.get("plot") for c in missing) else
         {"reason": "nothing_verified", "detail": "no claim passed verification"}),
    }


MEMORY_PLOT_SYSTEM = """Summarise the plot of the work from your own knowledge, as a short paragraph of at most 8 sentences.
Do this only if you actually recognise this specific work and know its story. If you do not recognise it, or you are
unsure which work is meant, set recognised to false and leave the summary empty. Never invent a plot.
Return only JSON: {"recognised": true, "confidence": 0.0, "summary": "..."}"""
MEMORY_MIN_CONFIDENCE = 0.6


def _recall_plot(work: str, question: str, why: str, trace: Trace):
    """Generator: (summary, origin) for a plot nothing could verify, or None. origin "web": the web search found pages but
    their text could not be confirmed here, so the search's own answer is offered; "memory": what the model remembers of
    the work (it must recognise it). The caller labels either as unverified."""
    found = (meter.current() or {}).get("web")
    if found and found["found"] and len(found["answer"]) >= 150:   # a "NOT FOUND" answer is not offered as a summary
        ev = trace.start("factual", f"No passage about “{work}” could be confirmed word for word", f"{why}.")
        yield ev
        yield trace.settle(ev, "warn", f"A web search did find pages ({', '.join(s['url'] for s in found['sources'][:3])}), "
                                       "but their text could not be confirmed here. Its answer is offered, labelled unverified.")
        return found["answer"], "web"
    ev = trace.start("factual", f"No source could verify the plot of “{work}”", f"{why}. Asking what the model remembers.")
    yield ev
    try:
        d = llm.chat_json(MEMORY_PLOT_SYSTEM, f"Work: {work}\n\nThe user asked: {question}")
    except llm.LLMBadOutput:
        d = {}
    d = d if isinstance(d, dict) else {}
    try:
        conf = float(d.get("confidence", 0))
    except (TypeError, ValueError):
        conf = 0.0
    summary = " ".join(str(d.get("summary") or "").split())[:1500]
    if d.get("recognised") is True and conf >= MEMORY_MIN_CONFIDENCE and summary:
        summary = " ".join(s for s in re.split(r"(?<=[.!?])\s+", summary) if not safety.injection_signals(s))
        yield trace.settle(ev, "warn", f"The model recognises it (confidence {conf:.2f}). The summary is from its memory, "
                                       "not checked against any source, so the answer is labelled unverified.")
        return summary, "memory"
    yield trace.settle(ev, "warn", "The model does not recognise the work well enough to summarise it, so nothing is "
                                   "offered.")
    return None


def _decline_text(missing: list[dict]) -> str:
    """Why nothing could be verified. For a plot, say what is missing and how to add it."""
    plots_ = [c for c in missing if c.get("plot")]
    if not plots_ or len(plots_) < len(missing):
        return "I couldn't verify any facts to answer this, so I'd rather not guess."
    lines = [f"I don't have the plot of “{c['plot']}” stored, and I couldn't get a reliable outside summary: "
             f"{c['reason']}." for c in plots_]
    return (" ".join(lines) + " I'd rather not make one up. To answer this, add the plot to the graph (POST /plots, or "
            "ingest a summary you trust at POST /ingest), then ask again.")
