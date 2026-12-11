"""Token savers that must not change a decision: Wikidata first (WIKIDATA_FIRST), the calculator shortcut
(ARITHMETIC_SHORTCUT), the shorter first-message router instructions (COMPACT_ROUTER), and the cached-token count.
Each is compared with the same run switched off. Scripted model, no network."""
from types import SimpleNamespace

import pytest

from app import config, llm, meter
from app.engine import factual, parallel, pipeline, router, wikidata
from app.engine.trace import Trace
from app.graph_store import SqliteGraphStore

ROUTER = "Profile the hallucination risks"
DRAFT = "Answer the question as a chain"
JUDGE = "Judge whether ONE claim"
PROBE = "Answer from your own knowledge"
COMPOSE = "Write the answer to the question"
SOLVE = "Solve the problem step by step."


def final(events):
    return next(e for e in events if e["type"] == "final")


def text(events):
    return "".join(e["delta"] for e in events if e["type"] == "answer")


def _verify(c):
    gen = factual.verify_node(SqliteGraphStore(), c, Trace(), "claim")
    while True:
        try:
            next(gen)
        except StopIteration as stop:
            return stop.value


def _wikidata(monkeypatch, verdict):
    monkeypatch.setattr(factual.state_cache, "get", lambda key: None)   # each run decides afresh
    monkeypatch.setattr(factual.state_cache, "put", lambda *a, **k: None)
    monkeypatch.setattr(factual, "_queue_for_review", lambda *a, **k: None)
    monkeypatch.setattr(wikidata, "enabled", lambda: True)
    monkeypatch.setattr(wikidata, "covers", lambda r: True)
    monkeypatch.setattr(wikidata, "check", lambda s, r, o: {"verdict": verdict, "reason": f"Q1: {verdict}", "qid": "Q1",
                                                            "values": ["warsaw"]})


@pytest.fixture(params=[1, 4], ids=["inline", "parallel"])
def workers(request, monkeypatch):
    monkeypatch.setattr(config, "CHECK_WORKERS", request.param)


@pytest.mark.parametrize("verdict", ["supported", "contradicted", "unknown"])
def test_wikidata_first_makes_the_same_decision(fake_llm, monkeypatch, workers, verdict):
    _wikidata(monkeypatch, verdict)
    fake_llm.on(JUDGE, lambda u, t: {"verdict": "true", "confidence": 0.9})
    fake_llm.on(PROBE, lambda u, t: {"answers": ["warsaw"]})
    c = {"subject": "marie curie", "relation": "born_in", "object": "warsaw"}
    out = {}
    for first in (False, True):
        monkeypatch.setattr(config, "WIKIDATA_FIRST", first)
        fake_llm.calls.clear()
        m = meter.new_meter()
        with meter.metering(m):
            node = _verify(c)
        if parallel._pool:   # cancelled pool calls may still finish: wait for them before counting
            parallel._pool.shutdown(wait=True)
            parallel._pool = None
        out[first] = ({k: node.get(k) for k in ("status", "source", "object")}, list(fake_llm.calls), m["calls"])
    assert out[True][0] == out[False][0]                       # same decision
    if verdict == "unknown":
        assert sorted(out[True][1]) == sorted([JUDGE, PROBE])   # the model checks still run when Wikidata is silent
    else:
        assert out[True][1] == [] and out[True][2] == 0         # settled by Wikidata: no model call
        assert out[False][2] <= 2                               # off: the calls may already have started


def test_model_checks_started_early_still_count_against_the_question(fake_llm, monkeypatch, workers):
    _wikidata(monkeypatch, "unknown")
    monkeypatch.setattr(config, "WIKIDATA_FIRST", True)
    fake_llm.on(JUDGE, lambda u, t: {"verdict": "true", "confidence": 0.9})
    fake_llm.on(PROBE, lambda u, t: {"answers": ["warsaw"]})
    m = meter.new_meter()
    with meter.metering(m):
        node = _verify({"subject": "marie curie", "relation": "born_in", "object": "warsaw"})
    assert node["source"] == "model" and m["calls"] == 2


# ------------------------------------------------------------------------------------------- calculator shortcut
def _solver(fake_llm):
    fake_llm.on(ROUTER, lambda u, t: {"risks": [{"label": "faithful.logic", "weight": 0.3}],
                                      "needs": {"facts": False, "calculation": True, "history": False}, "entities": []})
    fake_llm.on(SOLVE, lambda u, t: {"steps": [{"text": "multiply", "expression": "17*23", "result": "391"}],
                                     "final_answer": "391"})


def _ask(q):
    return list(pipeline.run(SqliteGraphStore(), q, "auto", typing_delay=0, reuse=False))


def test_pure_arithmetic_is_answered_by_the_calculator_with_no_model_call(fake_llm, monkeypatch):
    _solver(fake_llm)
    monkeypatch.setattr(config, "ARITHMETIC_SHORTCUT", False)
    off = _ask("What is 17 * 23?")
    monkeypatch.setattr(config, "ARITHMETIC_SHORTCUT", True)
    fake_llm.calls.clear()
    on = _ask("What is 17 * 23?")
    assert fake_llm.calls == [] and final(on)["tokens"]["total"] == 0 and final(off)["tokens"]["total"] > 0
    assert final(on)["path"][0]["result"] == final(off)["path"][0]["result"] == "391"
    assert final(on)["confidence"] == "high" and "**Answer: 391**" in text(on)
    assert any(x["by"] == "code" and "17 * 23 = 391" in x["text"] for x in final(on)["record"])


@pytest.mark.parametrize("q,value", [("2+2?", "4"), ("calculate (1,200 - 200) / 4", "250"), ("3 × 4 ^ 2 =", "48"),
                                     ("what's 7.5 * 2", "15")])
def test_shortcut_values(monkeypatch, q, value):
    monkeypatch.setattr(config, "ARITHMETIC_SHORTCUT", True)
    assert pipeline._calculated(q)["final_answer"] == value


@pytest.mark.parametrize("q", ["What is 20% of 50?", "What is 17 apples times 3?", "1/0", "What is 42?", "x + 2 = 5",
                               "17 * 23 in binary?", "2 ** 999"])
def test_anything_with_words_or_no_operation_goes_to_the_reasoning_tier(monkeypatch, q):
    monkeypatch.setattr(config, "ARITHMETIC_SHORTCUT", True)
    assert pipeline._calculated(q) is None


# -------------------------------------------------------------------------------------- shorter router instructions
def test_the_first_message_leaves_out_only_the_earlier_turn_rules(fake_llm):
    fake_llm.on(ROUTER, lambda u, t: {"risks": [{"label": "factual.entity_error", "weight": 0.5}], "conversation_risk": 0.9})
    seen = []
    orig = llm.chat_json
    llm.chat_json = lambda s, u, t=0: (seen.append(s), orig(s, u, t))[1]
    try:
        first = router.classify("Who wrote Emma?")
        later = router.classify("And when?", "Q1: Who wrote Emma?\nA1: Jane Austen")
    finally:
        llm.chat_json = orig
    assert "conversation_risk" not in seen[0] and "faithful.context" not in seen[0]
    assert "conversation_risk" in seen[1] and "faithful.context" in seen[1]
    assert len(seen[0]) < len(seen[1])
    assert first["conversation_risk"] == 0.0 and later["conversation_risk"] == 0.9
    for line in ("factual.fabrication", "adversarial.injection", "domain:", "ambiguous:", "open_ended:", "Return only JSON"):
        assert line in seen[0]


def test_the_compact_router_can_be_turned_off(fake_llm, monkeypatch):
    monkeypatch.setattr(config, "COMPACT_ROUTER", False)
    fake_llm.on(ROUTER, lambda u, t: {"risks": [{"label": "factual.entity_error", "weight": 0.5}]})
    seen = []
    orig = llm.chat_json
    monkeypatch.setattr(llm, "chat_json", lambda s, u, t=0: (seen.append(s), orig(s, u, t))[1])
    router.classify("Who wrote Emma?")
    assert seen[0] == router.CLASSIFY_SYSTEM


# ------------------------------------------------------------------------------------------------- cached tokens
def test_cached_prompt_tokens_are_counted_when_the_provider_reports_them():
    u = SimpleNamespace(prompt_tokens=1000, completion_tokens=50, prompt_tokens_details=SimpleNamespace(cached_tokens=800))
    assert llm._cached(u) == 800
    assert llm._cached(SimpleNamespace(prompt_tokens=10)) == 0
    m = meter.new_meter()
    with meter.metering(m):
        llm.record_usage(1000, 50, 800)
    assert (m["prompt"], m["cached"]) == (1000, 800)


# ------------------------------------------------------------------------------------------ measured on / off part
def test_the_savers_part_compares_the_two_modes_in_separate_databases(fake_llm, monkeypatch):
    from app import safety_eval

    _solver(fake_llm)
    db_before = config.DB_PATH
    monkeypatch.setattr(safety_eval, "SAVER_QUESTIONS", [("arithmetic", "What is 17 * 23?")])
    res = safety_eval.run_savers(SqliteGraphStore(), progress=lambda m: None)
    (row,) = res["rows"]
    assert row["off"]["tokens"] > 0 and row["on"]["tokens"] == 0 and row["same"]
    assert res["same"] == 1 and res["saved"] == 1.0 and res["by_kind"]["arithmetic"]["n"] == 1
    assert config.DB_PATH == db_before and config.ARITHMETIC_SHORTCUT is False   # settings restored
