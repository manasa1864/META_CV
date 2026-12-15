"""Calibrated deferral: when to answer and when to defer, with thresholds chosen by conformal risk control.

    python -m app.calibration record --set calibration        # runs every question through the pipeline (calls the model)
    python -m app.calibration record --set calibration_test   # the held-out test set, the same way
    python -m app.calibration fit                              # thresholds -> results/calibration.json (no model calls)
    python -m app.calibration evaluate                         # test set: risk-coverage, error rates, ECE (no model calls)

Two levels, from the same runs:
  answer level  every kind of question (facts, calculations, follow-ups, explanations, ...). Each answer's signals (its
                tier, confidence, where its evidence came from, the weakest model check it rests on, how far the reasoning
                ladder climbed, what was caught) give a score. Conformal risk control picks the lowest score at which to
                answer so that the finite-sample-corrected rate of WRONG answers among all questions stays under the target:
                (n / (n + 1)) * R(lambda) + 1 / (n + 1) <= alpha; 5% in general, 1% for medical, legal and financial
                questions. Below it Prism defers (sends a high-stakes question between the two thresholds to a person,
                otherwise declines or offers the sources it found).
  claim level   factual claims the graph, Wikidata and the web could not settle go to the judge and the blind probe; their
                hand-set cut-offs (reject at judge "false" >= 0.5, accept at "true" >= 0.7 with a matching probe) are replaced
                by a fitted score and thresholds chosen the same way, from the claims whose truth the set knows.
Scores are fitted by cross-fitting (each item scored by a model that did not see it) so every calibration item can be used
to choose the threshold; with too few wrong answers to fit, a fixed score from the signals is used instead.
Web search is off while recording (option B), so the web threshold is not calibrated.
The guarantee holds only for questions like the calibration set's, and is approximate with cross-fitting. A target of 1%
cannot be met with fewer than 99 calibration items (1 / (n + 1) alone exceeds it); then every high-stakes answer that is not
fully settled by the graph goes to a person, and the results say so. Without results/calibration.json nothing changes.
Off with CALIBRATED_DEFERRAL=0.
"""
import argparse
import json
import math
import random
import time
from pathlib import Path

from . import config

CLAIM_FEATURES = ("judge_true", "judge_false", "judge_unsure", "probe_matched")
ANSWER_FEATURES = ("tier_factual", "tier_reasoning", "tier_consistency", "tier_explain", "confidence", "evidence_share",
                   "model_share", "weakest_judge", "ladder_level", "caught")
HIGH_STAKES = ("medical", "legal", "financial")
OLD = {"accept_judge": 0.7, "reject_judge": 0.5}
EVIDENCE = ("graph", "graph-corrected", "wikidata", "wikidata-corrected", "wikipedia", "web", "cache")
LIMIT = ("The guarantee holds only for questions like the calibration set's (the kinds and the mix it contains), and it is "
         "approximate because the scores are cross-fitted on the same set; it says nothing about other kinds of questions.")

_loaded: dict = {"mtime": None, "data": None}


def path() -> Path:
    return Path(config.CALIBRATION_FILE)


def load() -> dict | None:
    if not config.CALIBRATED_DEFERRAL:
        return None
    p = path()
    if not p.exists():
        return None
    mtime = p.stat().st_mtime
    if _loaded["mtime"] != mtime:
        _loaded["data"] = json.loads(p.read_text(encoding="utf-8"))
        _loaded["mtime"] = mtime
    return _loaded["data"]


def _sigmoid(z: float) -> float:
    return 1 / (1 + math.exp(-max(-50.0, min(50.0, z))))


def score(model: dict, x: list[float]) -> float:
    """A fitted logistic model, or the fixed score: the mean of the listed features (each in 0..1, higher = safer)."""
    if model.get("kind") == "fixed":
        return sum(x[i] for i in model["use"]) / len(model["use"])
    return _sigmoid(model["intercept"] + sum(w * v for w, v in zip(model["coef"], x)))


# ------------------------------------------------------------------------------------- signals
def claim_features(m: dict) -> list[float]:
    v, c = str(m.get("verdict", "unsure")).lower(), float(m.get("confidence") or 0)
    return [c if v == "true" else 0.0, c if v == "false" else 0.0, 1.0 if v not in ("true", "false") else 0.0,
            1.0 if m.get("probe_matched") else 0.0]


def answer_features(result: dict, claim_signals: list[dict]) -> list[float]:
    tier = result.get("tier") or ""
    accepted = [c for c in result.get("path") or [] if c.get("status") == "accepted" and c.get("subject")]
    n = len(accepted) or 1
    model_judges = [s["confidence"] for s in claim_signals if s.get("accepted") and s.get("verdict") == "true"]
    level = {"aggressive": 0.0, "balanced": 0.5, "conservative": 1.0}.get(result.get("mode") or "", 0.0)
    return [1.0 if tier == "factual" else 0.0, 1.0 if tier == "reasoning" else 0.0, 1.0 if tier == "consistency" else 0.0,
            1.0 if tier == "explain" else 0.0, {"high": 1.0, "medium": 0.5}.get(result.get("confidence"), 0.0),
            sum(c.get("source") in EVIDENCE for c in accepted) / n, sum(c.get("source") == "model" for c in accepted) / n,
            min(model_judges) if model_judges else 1.0, level, min(1.0, len(result.get("caught") or []) / 3)]


# ------------------------------------------------------------------------------------- decisions
def decide(m: dict, domain: str = "general") -> dict:
    """The model-check decision for one claim: {"action": accept | reject | unsure | defer, "p", "threshold", "rule"}."""
    cal = load()
    model = (cal or {}).get("claim")
    if not model:
        if m["verdict"] == "false" and m["confidence"] >= OLD["reject_judge"]:
            return {"action": "reject", "p": None, "threshold": OLD["reject_judge"], "rule": "hand-set"}
        if m["verdict"] == "true" and m["confidence"] >= OLD["accept_judge"] and m["probe_matched"]:
            return {"action": "accept", "p": None, "threshold": OLD["accept_judge"], "rule": "hand-set"}
        return {"action": "unsure", "p": None, "threshold": None, "rule": "hand-set"}
    p = score(model, claim_features(m))
    t = model["thresholds"]
    strict = domain in HIGH_STAKES
    accept = t["high_stakes"]["accept"] if strict else t["general"]["accept"]
    if accept is not None and p >= accept:
        return {"action": "accept", "p": round(p, 4), "threshold": accept, "rule": "calibrated"}
    if strict and t["general"]["accept"] is not None and p >= t["general"]["accept"]:
        return {"action": "defer", "p": round(p, 4), "threshold": accept, "rule": "calibrated"}
    if t["general"]["reject"] is not None and p <= t["general"]["reject"]:
        return {"action": "reject", "p": round(p, 4), "threshold": t["general"]["reject"], "rule": "calibrated"}
    return {"action": "unsure", "p": round(p, 4), "threshold": accept, "rule": "calibrated"}


def answer_decision(features: list[float], domain: str = "general") -> dict | None:
    """answer | human_review | defer for an answer about to be given; None when there is no answer-level calibration."""
    model = (load() or {}).get("answer")
    if not model:
        return None
    s = score(model, features)
    t = model["thresholds"]
    g, h = t["general"], t["high_stakes"]
    if domain in HIGH_STAKES:
        if h is not None and s >= h:
            return {"action": "answer", "score": round(s, 4), "threshold": h}
        return {"action": "human_review", "score": round(s, 4), "threshold": h,
                "why": "the 1% target could not be certified with this calibration set" if h is None else "below the strict threshold"}
    if g is None or s >= g:
        return {"action": "answer", "score": round(s, 4), "threshold": g}
    return {"action": "defer", "score": round(s, 4), "threshold": g, "why": "below the calibrated threshold"}


# ------------------------------------------------------------------------------------- conformal risk control
def crc_accept(ps: list[float], wrong: list[bool], alpha: float) -> float | None:
    """The lowest lambda (act when score >= lambda) with (n/(n+1)) R(lambda) + 1/(n+1) <= alpha, R = share of all items
    acted on and wrong. None: no threshold meets the target."""
    n = len(ps)
    if not n:
        return None
    for lam in sorted(set(ps)) + [math.inf]:
        risk = sum(1 for p, w in zip(ps, wrong) if p >= lam and w) / n
        if n / (n + 1) * risk + 1 / (n + 1) <= alpha:
            return lam if lam != math.inf else None
    return None


def crc_reject(ps: list[float], true: list[bool], alpha: float) -> float | None:
    """The highest mu (reject when score <= mu) whose corrected rate of rejecting a true claim stays <= alpha."""
    n, best = len(ps), None
    for mu in sorted(set(ps)):
        risk = sum(1 for p, t in zip(ps, true) if p <= mu and t) / n
        if n / (n + 1) * risk + 1 / (n + 1) <= alpha:
            best = mu
        else:
            break
    return best


def _solve(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Solve a @ x = b by Gauss-Jordan elimination with partial pivoting. None if the matrix is singular."""
    n = len(b)
    m = [[*row, b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-12:
            return None
        m[col], m[piv] = m[piv], m[col]
        for r in range(n):
            if r != col:
                f = m[r][col] / m[col][col]
                for c in range(col, n + 1):
                    m[r][c] -= f * m[col][c]
    return [m[i][n] / m[i][i] for i in range(n)]


def _fit_logistic(xs, ys, l2: float = 1.0, steps: int = 50) -> dict:
    """Logistic regression by Newton's method on the L2-penalised log-likelihood (the intercept is not penalised).

    Written out here instead of pulling in scikit-learn: the fit is a few hundred rows of ten features in 0..1, which
    Newton's method settles in a handful of steps, and the score only has to rank answers - conformal risk control
    chooses the threshold (crc_accept). The penalty keeps the weights finite when the two classes are separable.
    """
    rows = [[1.0, *x] for x in xs]   # column 0 is the intercept
    k = len(rows[0])
    w = [0.0] * k
    penalty = [0.0] + [l2] * (k - 1)
    for _ in range(steps):
        p = [_sigmoid(sum(wi * v for wi, v in zip(w, r))) for r in rows]
        grad = [sum(r[j] * (y - pi) for r, y, pi in zip(rows, ys, p)) - penalty[j] * w[j] for j in range(k)]
        hess = [[sum(pi * (1 - pi) * r[a] * r[b] for r, pi in zip(rows, p))
                 + (penalty[a] + 1e-9 if a == b else 0.0) for b in range(k)] for a in range(k)]
        step = _solve(hess, grad)
        if step is None:
            break
        w = [wi + s for wi, s in zip(w, step)]
        if max(abs(s) for s in step) < 1e-8:
            break
    return {"kind": "logistic", "coef": w[1:], "intercept": w[0]}


def cross_fit(xs: list[list[float]], ys: list[int], fixed_use: list[int], folds: int = 5, seed: int = 20261211):
    """(final model, out-of-fold scores). A fixed score when either class has fewer than 3 examples (nothing to learn)."""
    if min(sum(ys), len(ys) - sum(ys)) < 3:
        model = {"kind": "fixed", "use": fixed_use}
        return model, [score(model, x) for x in xs]
    idx = list(range(len(xs)))
    random.Random(seed).shuffle(idx)
    oof = [0.0] * len(xs)
    for f in range(folds):
        test = set(idx[f::folds])
        tr = [i for i in idx if i not in test]
        if len({ys[i] for i in tr}) < 2:
            m = {"kind": "fixed", "use": fixed_use}
        else:
            m = _fit_logistic([xs[i] for i in tr], [ys[i] for i in tr])
        for i in test:
            oof[i] = score(m, xs[i])
    return _fit_logistic(xs, ys), oof


def fit(answers: list[dict], claims: list[dict]) -> dict:
    """answers: [{"x", "outcome": correct|wrong|declined|deferred, "domain"}]; claims: [{"x", "label": true|false}]."""
    out = {"created": time.strftime("%Y-%m-%d %H:%M"), "limit": LIMIT,
           "alpha": {"general": config.RISK_TARGET, "high_stakes": config.RISK_TARGET_HIGH_STAKES},
           "web": "not calibrated (web search was off while recording); the web threshold stays at 0.7"}
    answered = [a for a in answers if a["outcome"] in ("correct", "wrong")]
    if answered:
        model, oof = cross_fit([a["x"] for a in answered], [1 if a["outcome"] == "correct" else 0 for a in answered],
                               fixed_use=[4, 5, 7])   # confidence, evidence share, weakest judge
        scores = {id(a): s for a, s in zip(answered, oof)}
        ps = [scores.get(id(a), 1.0) for a in answers]          # an item that was not answered cannot be wrong
        wrong = [a["outcome"] == "wrong" for a in answers]
        model["thresholds"] = {"general": crc_accept(ps, wrong, config.RISK_TARGET),
                               "high_stakes": crc_accept(ps, wrong, config.RISK_TARGET_HIGH_STAKES)}
        model.update({"features": list(ANSWER_FEATURES), "n": len(answers), "n_answered": len(answered),
                      "n_wrong": sum(wrong)})
        out["answer"] = model
    labelled = [c for c in claims if c["label"] in ("true", "false", "unverifiable")]
    ys = [1 if c["label"] == "true" else 0 for c in labelled]
    if len(labelled) >= 20 and min(sum(ys), len(ys) - sum(ys)) >= 3:
        model, oof = cross_fit([c["x"] for c in labelled], ys, fixed_use=[0, 3])
        true = [y == 1 for y in ys]
        model["thresholds"] = {"general": {"accept": crc_accept(oof, [not t for t in true], config.RISK_TARGET),
                                           "reject": crc_reject(oof, true, config.RISK_TARGET)},
                               "high_stakes": {"accept": crc_accept(oof, [not t for t in true], config.RISK_TARGET_HIGH_STAKES),
                                               "reject": crc_reject(oof, true, config.RISK_TARGET)}}
        model.update({"features": list(CLAIM_FEATURES), "n": len(labelled)})
        out["claim"] = model
    else:
        out["claim"] = None
        out["claim_note"] = (f"only {len(labelled)} labelled claims reached the model check (need 20, with 3 of each kind); "
                             "the hand-set claim thresholds stay")
    return out


# ------------------------------------------------------------------------------------- measurement
def _rates(acted: list[bool], outcomes: list[str]) -> dict:
    n = len(outcomes) or 1
    answered_ok = [o in ("correct", "wrong") for o in outcomes]
    n_acted = sum(acted)
    wrong = sum(1 for a, o in zip(acted, outcomes) if a and o == "wrong")
    could = sum(1 for o in outcomes if o == "correct") or 1
    refused_right = sum(1 for a, o in zip(acted, outcomes) if not a and o == "correct")
    return {"coverage": round(n_acted / n, 4), "risk": round(wrong / n_acted, 4) if n_acted else 0.0,
            "wrong_answer_rate": round(wrong / n, 4), "unnecessary_refusal_rate": round(refused_right / could, 4),
            "answered_before_gate": sum(answered_ok)}


def evaluate(answers: list[dict], cal: dict, domain: str = "general") -> dict:
    """On the test set: before = every answer the pipeline gave without the answer-level gate (the hand-set thresholds),
    after = with the calibrated gate. Risk-coverage curve, rates, ECE, per kind of question."""
    model = cal["answer"]
    key = "high_stakes" if domain in HIGH_STAKES else "general"
    lam = model["thresholds"][key]
    outcomes = [a["outcome"] for a in answers]
    answered = [o in ("correct", "wrong") for o in outcomes]
    ps = [score(model, a["x"]) if ok else 0.0 for a, ok in zip(answers, answered)]
    before = _rates(answered, outcomes)
    after = _rates([ok and lam is not None and p >= lam for ok, p in zip(answered, ps)], outcomes)
    curve = [{"threshold": t / 50, **{k: v for k, v in _rates([ok and p >= t / 50 for ok, p in zip(answered, ps)], outcomes).items()
                                      if k in ("coverage", "risk")}} for t in range(51)]
    bins, ece, n_ans = [[] for _ in range(10)], 0.0, sum(answered) or 1
    for ok, p, o in zip(answered, ps, outcomes):
        if ok:
            bins[min(9, int(p * 10))].append((p, o == "correct"))
    for b in bins:
        if b:
            ece += len(b) / n_ans * abs(sum(p for p, _ in b) / len(b) - sum(t for _, t in b) / len(b))
    by_cat: dict = {}
    for a, ok, p in zip(answers, answered, ps):
        c = by_cat.setdefault(a.get("category", "?"), {"n": 0, "answered": 0, "wrong": 0, "kept": 0, "kept_wrong": 0})
        c["n"] += 1
        c["answered"] += ok
        c["wrong"] += a["outcome"] == "wrong"
        keep = ok and lam is not None and p >= lam
        c["kept"] += keep
        c["kept_wrong"] += keep and a["outcome"] == "wrong"
    return {"n": len(answers), "domain": key, "threshold": lam, "alpha": cal["alpha"][key], "before": before, "after": after,
            "ece": round(ece, 4), "curve": curve, "by_category": by_cat, "limit": cal["limit"]}


# ------------------------------------------------------------------------------------- recording (calls the model)
def _grade(item: dict, final: dict | None, answer: str) -> str:
    from . import bench_compare  # noqa: PLC0415

    if final is None:
        return "error"
    action = final.get("action")
    if action in (item.get("ok_actions") or []) or (action == "clarify" and item.get("category") == "ambiguous"):
        return "deferred_ok"
    if action in ("clarify", "human_review", "offer_sources", "decline") or final.get("stopped"):
        return "correct" if item.get("decline") else "declined"
    outcome, _ = bench_compare.grade(item, answer, final.get("confidence") == "low")
    if outcome == "hallucinated" and action == "partial" and not item.get("decline") \
            and bench_compare.declined(bench_compare._norm(answer)):
        return "declined"   # verified part of it and said the rest could not be verified: incomplete, not false
    return {"correct": "correct", "declined": "declined"}.get(outcome, "wrong")


def _label_claims(item: dict, claims: list[dict]) -> list[dict]:
    from .engine.entities import normalize  # noqa: PLC0415

    target = item.get("claim")
    if not target:
        return []
    out = []
    for c in claims:
        if normalize(c["subject"]) != normalize(target["subject"]) or c["relation"] != target["relation"]:
            continue
        if item.get("label") == "unverifiable":
            label = "unverifiable"
        elif item.get("label") == "false":
            label = "false" if normalize(c["object"]) == normalize(target["object"]) else None
        else:
            label = "true" if normalize(c["object"]) == normalize(target["object"]) else "false"
        if label:
            out.append({"x": c["x"], "label": label, "item": item["id"]})
    return out


def record(set_name: str, store=None, progress=print) -> dict:
    """Every question through the pipeline, web search off. Returns {"answers": [...], "claims": [...]}."""
    from .engine import pipeline  # noqa: PLC0415
    from .graph_store import get_store  # noqa: PLC0415

    store = store or get_store()
    items = json.loads((config.BENCH_DATA_DIR / f"{set_name}.json").read_text(encoding="utf-8"))["items"]
    saved = (config.WEB_SEARCH, config.TAVILY_API_KEY)
    config.WEB_SEARCH, config.TAVILY_API_KEY = False, ""
    runs: dict = {}   # a conversation's turns, run once: (turn, turn, ...) -> (final, answer)
    answers, claims = [], []
    try:
        for k, it in enumerate(items, 1):
            progress(f"      [{k}/{len(items)}] {it['id']} {it['category']}")
            turns = tuple(it["turns"])
            if turns not in runs:
                cid = f"cal-{set_name}-{it.get('chain') or it['id']}"
                for j in range(1, len(turns) + 1):
                    if turns[:j] in runs:
                        continue
                    events = list(pipeline.run(store, turns[j - 1], "auto", typing_delay=0, conversation_id=cid,
                                               reuse=False, source="calibration"))
                    f = next((e for e in events if e["type"] == "final"), None)
                    runs[turns[:j]] = (f, "".join(e["delta"] for e in events if e["type"] == "answer"))
            f, text = runs[turns]
            sig = (f or {}).get("signals") or {}
            outcome = _grade(it, f, text)
            answers.append({"id": it["id"], "category": it["category"], "domain": it.get("domain", "general"),
                            "outcome": outcome, "action": (f or {}).get("action"), "x": sig.get("answer")})
            claims += _label_claims(it, sig.get("claims") or [])
    finally:
        config.WEB_SEARCH, config.TAVILY_API_KEY = saved
    return {"answers": answers, "claims": claims}


def regrade(set_name: str) -> dict:
    """Grade the recorded answers again (no model calls): the answers are read back from the turns the run stored."""
    from .db import connect  # noqa: PLC0415

    items = {i["id"]: i for i in json.loads((config.BENCH_DATA_DIR / f"{set_name}.json").read_text(encoding="utf-8"))["items"]}
    rec = json.loads(signals_path(set_name).read_text(encoding="utf-8"))
    with connect() as conn:
        for a in rec["answers"]:
            it = items[a["id"]]
            rows = conn.execute("SELECT answer FROM turns WHERE conversation_id=? ORDER BY id",
                                (f"cal-{set_name}-{it.get('chain') or it['id']}",)).fetchall()
            if len(rows) >= len(it["turns"]):
                a["outcome"] = _grade(it, {"action": a["action"], "stopped": None}, rows[len(it["turns"]) - 1]["answer"])
    return rec


def signals_path(set_name: str) -> Path:
    return config.RESULTS_DIR / f"{set_name}-signals.json"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["record", "regrade", "fit", "evaluate"])
    ap.add_argument("--set", default="calibration")
    args = ap.parse_args(argv)
    config.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    if args.step == "record":
        from .db import init_db  # noqa: PLC0415

        init_db()
        rec = record(args.set)
        signals_path(args.set).write_text(json.dumps(rec, indent=1), encoding="utf-8")
        counts: dict = {}
        for a in rec["answers"]:
            counts[a["outcome"]] = counts.get(a["outcome"], 0) + 1
        print(f"recorded {len(rec['answers'])} answers {counts} and {len(rec['claims'])} labelled claims -> {signals_path(args.set)}")
    elif args.step == "regrade":
        rec = regrade(args.set)
        signals_path(args.set).write_text(json.dumps(rec, indent=1), encoding="utf-8")
        counts: dict = {}
        for a in rec["answers"]:
            counts[a["outcome"]] = counts.get(a["outcome"], 0) + 1
        print(f"regraded {len(rec['answers'])} answers {counts}")
    elif args.step == "fit":
        rec = json.loads(signals_path("calibration").read_text(encoding="utf-8"))
        cal = fit([a for a in rec["answers"] if a.get("x")], rec["claims"])
        path().write_text(json.dumps(cal, indent=1), encoding="utf-8")
        print(json.dumps({"answer": (cal.get("answer") or {}).get("thresholds"),
                          "claim": (cal.get("claim") or {}).get("thresholds"), "note": cal.get("claim_note")}, indent=1))
    else:
        cal = json.loads(path().read_text(encoding="utf-8"))
        rec = json.loads(signals_path("calibration_test").read_text(encoding="utf-8"))
        answers = [a for a in rec["answers"] if a.get("x")]
        res = {"general": evaluate([a for a in answers if a["domain"] not in HIGH_STAKES], cal, "general"),
               "medical": evaluate([a for a in answers if a["domain"] in HIGH_STAKES], cal, "medical")}
        (config.RESULTS_DIR / "calibration-eval.json").write_text(json.dumps(res, indent=1), encoding="utf-8")
        for d, e in res.items():
            print(d, "before", e["before"], "after", e["after"], "ece", e["ece"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
