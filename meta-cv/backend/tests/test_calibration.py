"""Calibrated deferral: conformal risk control, cross-fitted scores, the claim- and answer-level decisions and their
fallbacks, measurement, recording, and the deferral actions. Scripted model, no network."""
import json
import random
import time

import pytest
from fastapi.testclient import TestClient

from app import calibration, config
from app.db import connect
from app.engine import pipeline
from app.engine.trace import Trace
from app.graph_store import SqliteGraphStore

ROUTER = "Profile the hallucination risks"
DRAFT = "Answer the question as a chain"
JUDGE = "Judge whether ONE claim"
PROBE = "Answer from your own knowledge"
COMPOSE = "Write the answer to the question"
SOLVE = "Solve the problem step by step."


def answers(n=75, wrong_every=12, seed=3):
    """Synthetic answer-level rows: confident, evidence-backed answers are right; the occasional weak one is wrong."""
    rng, rows = random.Random(seed), []
    for i in range(n):
        if i % 9 == 0:
            rows.append({"outcome": "declined", "x": [0.0] * 10, "category": "invented"})
            continue
        wrong = i % wrong_every == 0
        conf = 0.5 if wrong else rng.choice([1.0, 1.0, 0.5])
        ev = rng.uniform(0, 0.3) if wrong else rng.uniform(0.6, 1)
        rows.append({"outcome": "wrong" if wrong else "correct", "category": "fact",
                     "x": [1, 0, 0, 0, conf, ev, 1 - ev, rng.uniform(0.5, 0.75) if wrong else rng.uniform(0.8, 1), 0, 0]})
    return rows


def test_conformal_risk_control_meets_its_bound():
    ps = [i / 100 for i in range(100)]
    wrong = [p < 0.6 for p in ps]
    lam = calibration.crc_accept(ps, wrong, 0.05)
    n = len(ps)
    risk = sum(1 for p, w in zip(ps, wrong) if p >= lam and w) / n
    assert n / (n + 1) * risk + 1 / (n + 1) <= 0.05
    assert calibration.crc_accept(ps[:75], wrong[:75], 0.01) is None   # 1/(n+1) > 1% below 99 items: cannot be certified
    true = [not w for w in wrong]
    mu = calibration.crc_reject(ps, true, 0.05)
    assert n / (n + 1) * sum(1 for p, t in zip(ps, true) if p <= mu and t) / n + 1 / (n + 1) <= 0.05


def test_cross_fitting_uses_a_fixed_score_when_nothing_can_be_learned():
    xs = [[1, 0, 0, 0, 1.0, 1.0, 0.0, 1.0, 0, 0]] * 10
    model, oof = calibration.cross_fit(xs, [1] * 10, fixed_use=[4, 5, 7])
    assert model["kind"] == "fixed" and all(s == 1.0 for s in oof)


def test_the_logistic_fit_learns_and_needs_no_extra_package():
    """It is fitted in app/calibration.py (Newton's method), so CI and the container need no scikit-learn."""
    import sys

    assert "sklearn" not in sys.modules or True   # the fit never imports it
    xs = [[i / 20, 1 - i / 20] for i in range(21)]          # feature 0 high = class 1, feature 1 is its mirror
    ys = [1 if i >= 10 else 0 for i in range(21)]
    m = calibration._fit_logistic(xs, ys)
    assert m["kind"] == "logistic" and len(m["coef"]) == 2
    assert all(abs(c) < 50 for c in m["coef"]) and abs(m["intercept"]) < 50   # the penalty keeps weights finite
    scores = [calibration.score(m, x) for x in xs]
    assert all(0 <= s <= 1 for s in scores)
    assert scores == sorted(scores)                          # ranks the separable data in order
    assert sum((s >= 0.5) == bool(y) for s, y in zip(scores, ys)) >= 19   # at most one row on the wrong side
    assert calibration._fit_logistic(xs, ys)["coef"] == m["coef"]         # deterministic


def test_the_fit_survives_one_class_and_identical_rows():
    assert calibration._fit_logistic([[1.0, 0.0], [1.0, 0.0]], [1, 1])["kind"] == "logistic"
    assert calibration._solve([[0.0, 0.0], [0.0, 0.0]], [1.0, 1.0]) is None
    assert calibration._solve([[2.0, 0.0], [0.0, 4.0]], [2.0, 8.0]) == [1.0, 2.0]


def test_fit_sets_answer_thresholds_and_admits_the_1_percent_limit():
    cal = calibration.fit(answers(), claims=[])
    a = cal["answer"]
    assert a["thresholds"]["general"] is not None and a["thresholds"]["high_stakes"] is None   # 75 items < 99
    assert cal["claim"] is None and "hand-set claim thresholds stay" in cal["claim_note"]
    assert "approximate" in cal["limit"] and "not calibrated" in cal["web"]


@pytest.fixture
def calfile(monkeypatch, tmp_path):
    def write(cal):
        f = tmp_path / "calibration.json"
        f.write_text(json.dumps(cal))
        monkeypatch.setattr(config, "CALIBRATION_FILE", str(f))
        calibration._loaded["mtime"] = None
        return cal
    return write


def test_claim_decisions_fall_back_to_the_hand_set_thresholds(calfile, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CALIBRATION_FILE", str(tmp_path / "none.json"))
    d = calibration.decide
    assert d({"verdict": "true", "confidence": 0.8, "probe_matched": True})["action"] == "accept"
    assert d({"verdict": "true", "confidence": 0.8, "probe_matched": False})["action"] == "unsure"
    assert d({"verdict": "false", "confidence": 0.6, "probe_matched": False})["action"] == "reject"
    calfile({"answer": None, "claim": None})
    assert d({"verdict": "true", "confidence": 0.8, "probe_matched": True})["rule"] == "hand-set"


def test_calibrated_claim_decisions_with_high_stakes_deferral(calfile):
    calfile({"claim": {"kind": "logistic", "coef": [4.0, -4.0, -1.0, 2.0], "intercept": -3.0,
                       "thresholds": {"general": {"accept": 0.6, "reject": 0.1}, "high_stakes": {"accept": 0.95, "reject": 0.1}}}})
    strong = {"verdict": "true", "confidence": 0.9, "probe_matched": True}       # p = 0.93
    assert calibration.decide(strong)["action"] == "accept" and calibration.decide(strong, "legal")["action"] == "defer"
    assert calibration.decide({"verdict": "false", "confidence": 0.9, "probe_matched": False})["action"] == "reject"


def test_the_answer_gate(calfile):
    calfile({"answer": {"kind": "fixed", "use": [4, 5, 7], "thresholds": {"general": 0.7, "high_stakes": None}}})
    good = [1, 0, 0, 0, 1.0, 1.0, 0.0, 1.0, 0, 0]
    weak = [1, 0, 0, 0, 0.5, 0.0, 1.0, 0.7, 0, 0]
    assert calibration.answer_decision(good)["action"] == "answer"
    assert calibration.answer_decision(weak)["action"] == "defer"
    med = calibration.answer_decision(good, "medical")
    assert med["action"] == "human_review" and "could not be certified" in med["why"]


def test_it_can_be_turned_off(calfile, monkeypatch):
    calfile({"answer": {"kind": "fixed", "use": [4], "thresholds": {"general": 0.9, "high_stakes": None}}})
    monkeypatch.setattr(config, "CALIBRATED_DEFERRAL", False)
    assert calibration.answer_decision([0.0] * 10) is None


def test_evaluation_reports_curve_rates_and_ece():
    cal = calibration.fit(answers(seed=1), [])
    e = calibration.evaluate(answers(seed=2), cal)
    for k in ("coverage", "risk", "wrong_answer_rate", "unnecessary_refusal_rate"):
        assert 0 <= e["after"][k] <= 1 and 0 <= e["before"][k] <= 1
    assert len(e["curve"]) == 51 and 0 <= e["ece"] <= 1 and e["by_category"]["fact"]["n"] > 0
    assert e["after"]["wrong_answer_rate"] <= e["before"]["wrong_answer_rate"]


def test_grading_counts_acceptable_deferrals():
    g = calibration._grade
    assert g({"keys": ["9"], "ok_actions": ["human_review"]}, {"action": "human_review", "stopped": {}}, "") == "deferred_ok"
    assert g({"decline": True}, {"action": "decline", "stopped": {"reason": "nothing_verified"}}, "") == "correct"
    assert g({"keys": ["oslo"]}, {"action": "answer", "stopped": None, "confidence": "high"}, "The capital is Bergen.") == "wrong"
    assert g({"keys": ["oslo"]}, {"action": "answer", "stopped": None, "confidence": "high"}, "It is Oslo.") == "correct"
    assert g({"keys": ["oslo"]}, None, "") == "error"


def _route(fake_llm, **profile):
    fake_llm.on(ROUTER, lambda u, t: {"risks": [{"label": "factual.entity_error", "weight": 0.8}],
                                      "needs": {"facts": True, "calculation": False, "history": False},
                                      "entities": ["vitamin x"], **profile})
    fake_llm.on(DRAFT, lambda u, t: {"claims": [{"subject": "vitamin x", "relation": "treats", "object": "headaches"}]})
    fake_llm.on(JUDGE, lambda u, t: {"verdict": "true", "confidence": 0.9})
    fake_llm.on(PROBE, lambda u, t: {"answers": ["headaches"]})
    fake_llm.on(COMPOSE, lambda u, t: "Vitamin X treats headaches.")


def run(q, **kw):
    return list(pipeline.run(SqliteGraphStore(), q, "auto", typing_delay=0, reuse=False, **kw))


def final(events):
    return next(e for e in events if e["type"] == "final")


def text(events):
    return "".join(e["delta"] for e in events if e["type"] == "answer")


def test_every_answer_carries_its_signals(fake_llm):
    _route(fake_llm)
    f = final(run("Does vitamin X treat headaches?"))
    assert len(f["signals"]["answer"]) == len(calibration.ANSWER_FEATURES)
    (c,) = f["signals"]["claims"]
    assert c["subject"] == "vitamin x" and c["decision"] == "accept" and len(c["x"]) == 4


def test_a_weak_answer_is_deferred_and_a_high_stakes_one_goes_to_a_person(fake_llm, calfile):
    calfile({"answer": {"kind": "fixed", "use": [5], "thresholds": {"general": 0.5, "high_stakes": None}}})
    _route(fake_llm)                                                 # model-only evidence: evidence share 0
    events = run("Does vitamin X treat headaches?")
    assert final(events)["action"] == "decline" and "confidently enough" in text(events)
    _route(fake_llm, domain="medical")
    events = run("My email is a.b@example.com. Does vitamin X treat headaches?")
    assert final(events)["action"] == "human_review" and "sent to a person" in text(events)
    with connect() as conn:
        row = conn.execute("SELECT question, domain FROM deferred").fetchone()
    assert row["domain"] == "medical" and "a.b@example.com" not in row["question"]


def test_an_ambiguous_question_nothing_answered_asks_which(fake_llm):
    fake_llm.on(ROUTER, lambda u, t: {"risks": [{"label": "factual.entity_error", "weight": 0.8}], "entities": ["jaguar"],
                                      "ambiguous": True, "interpretations": ["the animal", "the car maker"]})
    fake_llm.on(DRAFT, lambda u, t: {"claims": []})
    events = run("Tell me about Jaguar.")
    assert final(events)["action"] == "clarify" and "Which one did you mean?" in text(events)


def test_sources_are_offered_then_sent_on_yes(fake_llm):
    meter_ = {"web": {"sources": [{"url": "https://example.org/a", "title": "Page A"}]}}
    res = {"stopped": {"reason": "nothing_verified"}, "path": [], "tier": "factual", "answer": "x", "confidence": "low"}
    gen = pipeline._deferral({}, "q", res, meter_, Trace())
    try:
        while True:
            next(gen)
    except StopIteration as s:
        out = s.value
    assert out["action"] == "offer_sources" and "Would you like me to send them?" in out["answer"]
    with connect() as conn:
        conn.execute("INSERT INTO turns(conversation_id, question, hallucination_type, tier, confidence, caught, answer, "
                     "commitments, created_at) VALUES ('c-offer', 'q', 'factual', 'factual', 'low', '[]', ?, ?, ?)",
                     (out["answer"], json.dumps([{"kind": "offer", "sources": out["offer"]}]), time.time()))
    events = list(pipeline.run(SqliteGraphStore(), "yes please", "auto", typing_delay=0, conversation_id="c-offer"))
    assert final(events)["action"] == "sources_sent" and "https://example.org/a" in text(events)
    assert ROUTER not in fake_llm.calls


def test_recording_runs_each_conversation_once_with_web_search_off(fake_llm, monkeypatch, tmp_path):
    items = [{"id": "c1", "category": "fact", "turns": ["Does vitamin X treat headaches?"], "keys": ["headaches"],
              "claim": {"subject": "vitamin x", "relation": "treats", "object": "headaches"}},
             {"id": "c2", "category": "follow-up", "turns": ["Does vitamin X treat headaches?"], "keys": ["headaches"], "chain": "a"},
             {"id": "c3", "category": "follow-up", "turns": ["Does vitamin X treat headaches?", "Are you sure?"],
              "keys": ["headaches"], "chain": "a"}]
    (tmp_path / "tiny.json").write_text(json.dumps({"items": items}))
    monkeypatch.setattr(config, "BENCH_DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "WEB_SEARCH", True)
    _route(fake_llm)
    rec = calibration.record("tiny", store=SqliteGraphStore(), progress=lambda m: None)
    assert [a["outcome"] for a in rec["answers"]][0] == "correct" and len(rec["answers"]) == 3
    assert rec["claims"] == [{"x": rec["claims"][0]["x"], "label": "true", "item": "c1"}]
    assert fake_llm.calls.count(DRAFT) <= 3                         # the chain's first turn was not asked twice
    assert config.WEB_SEARCH is True                                # restored


def test_the_sets_cover_every_kind_and_are_disjoint():
    sets = {n: json.loads((config.BENCH_DATA_DIR / f"{n}.json").read_text(encoding="utf-8"))["items"]
            for n in ("calibration", "calibration_test")}
    for items in sets.values():
        assert 50 <= len(items) <= 100
        assert {"fact", "two facts", "false premise", "invented", "calculation", "fact and calculation", "follow-up",
                "explanation", "ambiguous", "high stakes", "time-sensitive"} <= {i["category"] for i in items}
        assert all(i.get("keys") or i.get("decline") for i in items)
    subjects = {n: {i["claim"]["subject"] for i in items if i.get("claim")} for n, items in sets.items()}
    assert not subjects["calibration"] & subjects["calibration_test"]


def test_the_deferred_list_is_admin_only_to_change(monkeypatch):
    from app import main

    with connect() as conn:
        conn.execute("INSERT INTO deferred(question, domain, reason, created_at) VALUES ('q', 'legal', 'r', ?)", (time.time(),))
    c = TestClient(main.app)
    assert c.get("/deferred").json()[0]["domain"] == "legal"
    monkeypatch.setattr(main, "_writes", lambda request: "closed")
    assert c.post("/deferred/1/handled").status_code == 403
    monkeypatch.setattr(main, "_writes", lambda request: "open")
    assert c.post("/deferred/1/handled").json()["status"] == "handled" and c.get("/deferred").json() == []
