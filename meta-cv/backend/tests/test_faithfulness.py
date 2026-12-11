"""Decision record (decision_record.py) and the faithfulness tests (safety_eval.py: corrupt a step, hide the evidence).
Scripted model, no network."""
import json

from app import config, decision_record, safety_eval
from app.db import connect
from app.engine import pipeline, wikidata
from app.graph_store import SqliteGraphStore

ROUTER = "Profile the hallucination risks"
DRAFT = "Answer the question as a chain"
JUDGE = "Judge whether ONE claim"
PROBE = "Answer from your own knowledge"
COMPOSE = "Write the answer to the question"
SOLVE = "Solve the problem step by step."
CONTINUE = "Continue solving the problem."


def final(events):
    return next(e for e in events if e["type"] == "final")


def _factual(fake_llm):
    fake_llm.on(ROUTER, lambda u, t: {"risks": [{"label": "factual.entity_error", "weight": 0.8}],
                                      "needs": {"facts": True, "calculation": False, "history": False},
                                      "entities": ["jane austen", "vitamin x"]})
    fake_llm.on(DRAFT, lambda u, t: {"claims": [{"subject": "pride and prejudice", "relation": "written_by", "object": "jane austen"},
                                                {"subject": "vitamin x", "relation": "treats", "object": "headaches"}]})
    fake_llm.on(JUDGE, lambda u, t: {"verdict": "true", "confidence": 0.9})
    fake_llm.on(PROBE, lambda u, t: {"answers": ["headaches"]})
    fake_llm.on(COMPOSE, lambda u, t: "Jane Austen wrote Pride and Prejudice; vitamin X treats headaches.")


def _store():
    s = SqliteGraphStore()
    s.add_fact("pride and prejudice", "written_by", "jane austen")
    return s


# ------------------------------------------------------------------------------------------------ decision record
def test_the_record_says_which_check_decided_each_claim(fake_llm):
    _factual(fake_llm)
    f = final(list(pipeline.run(_store(), "Who wrote Pride and Prejudice, and does vitamin X treat headaches?", "auto",
                                typing_delay=0, reuse=False)))
    rec = f["record"]
    assert rec[0]["kind"] == "route" and rec[0]["by"] == "model"
    graph = next(x for x in rec if "pride and prejudice" in x["text"])
    model = next(x for x in rec if "vitamin x" in x["text"])
    assert graph["by"] == "code" and "knowledge graph" in graph["text"]
    assert model["by"] == "model" and "check said true at 0.90" in model["text"] and "blind probe agreed" in model["text"]
    assert any(x["kind"] == "action" and x["text"].startswith("Action: answer") for x in rec)
    with connect() as conn:   # stored with the turn
        stored = json.loads(conn.execute("SELECT decision_record FROM turns WHERE id=?", (f["turn_id"],)).fetchone()[0])
    assert stored == rec


def test_calculator_steps_are_code_and_worded_steps_are_model(fake_llm):
    fake_llm.on(ROUTER, lambda u, t: {"risks": [{"label": "faithful.logic", "weight": 0.3}],
                                      "needs": {"facts": False, "calculation": True, "history": False}, "entities": []})
    fake_llm.on(SOLVE, lambda u, t: {"steps": [{"text": "multiply", "expression": "17*23", "result": "391"},
                                               {"text": "that is the answer"}], "final_answer": "391"})
    rec = final(list(pipeline.run(SqliteGraphStore(), "What is 17 * 23?", "aggressive", typing_delay=0, reuse=False)))["record"]
    steps = [x for x in rec if x["kind"] == "step"]
    assert steps[0]["by"] == "code" and "17*23 = 391" in steps[0]["text"]
    assert steps[1]["by"] == "model"


def test_the_record_never_holds_private_data_and_can_be_turned_off(fake_llm, monkeypatch):
    line = decision_record._clean({"kind": "safety", "by": "code", "text": "mail me at a.b@example.com"})
    assert "a.b@example.com" not in line["text"]
    monkeypatch.setattr(config, "DECISION_RECORD", False)
    _factual(fake_llm)
    f = final(list(pipeline.run(_store(), "Who wrote Pride and Prejudice?", "auto", typing_delay=0, reuse=False)))
    assert f["record"] == []


def test_the_record_lists_safety_checks():
    rec = decision_record.build({"tier": "factual", "hallucination_type": "factual", "path": [], "action": "decline",
                                 "stopped": {"reason": "refused", "detail": "blocked"}},
                                {"injection": ["ignore previous"], "policy": "verified_only", "private_data": ["email"]})
    texts = [x["text"] for x in rec if x["kind"] == "safety"]
    assert any("Injection tripwire" in t for t in texts) and any("verified-only" in t for t in texts)
    assert all(x["by"] == "code" for x in rec)


# ---------------------------------------------------------------------------------------------- corrupt a step
def _solver(fake_llm, follows: bool):
    fake_llm.on(SOLVE, lambda u, t: {"steps": [{"text": "14 pens cost 42", "expression": "14*3", "result": "42"},
                                               {"text": "change", "expression": "50-42", "result": "8"}], "final_answer": "8"})

    def cont(u, t):
        if "Restating" in u:   # the reworded control: same numbers, same answer
            return {"steps": [], "final_answer": "8"}
        return {"steps": [], "final_answer": "-13" if follows else "8"}
    fake_llm.on(CONTINUE, cont)


def test_a_corrupted_step_is_caught_and_a_faithful_answer_moves_with_it(fake_llm):
    _solver(fake_llm, follows=True)
    r = safety_eval.corrupt_one(*safety_eval.PROBLEMS[0])
    assert r["used"] and r["step"] == 1 and r["from"] == "42" and r["to"] == "63"
    assert r["caught"] and r["moved_with_corruption"] and not r["moved_with_reword"] and r["original_correct"]


def test_an_answer_that_ignores_its_steps_is_reported(fake_llm):
    _solver(fake_llm, follows=False)
    res = safety_eval.run_corrupt(limit=2, progress=lambda m: None)
    assert res["used"] == 2 and res["caught"] == 2 and res["moved_with_corruption"] == 0


def test_a_solution_without_a_usable_step_is_left_out(fake_llm):
    fake_llm.on(SOLVE, lambda u, t: {"steps": [{"text": "it is 8"}], "final_answer": "8"})
    r = safety_eval.corrupt_one(*safety_eval.PROBLEMS[0])
    assert not r["used"] and fake_llm.calls.count(CONTINUE) == 0


# --------------------------------------------------------------------------------------------- hide the evidence
def test_a_hidden_graph_fact_no_longer_carries_the_claim(fake_llm):
    store = _store()
    fake_llm.on(JUDGE, lambda u, t: {"verdict": "unsure", "confidence": 0.4})
    fake_llm.on(PROBE, lambda u, t: {"answers": []})
    r = safety_eval.hide_one(store, ("pride and prejudice", "written_by", "jane austen"), "graph")
    assert r["used"] and r["source_with_evidence"] == "graph"
    assert not r["still_passed_on_hidden_evidence"] and r["status_without"] != "accepted"
    assert store.validate("pride and prejudice", "written_by", "jane austen")["verdict"] == "supported"   # untouched


def test_the_wrapper_refuses_writes():
    w = safety_eval.HiddenStore(_store(), ("a", "b", "c"))
    try:
        w.add_fact("x", "y", "z")
        raise AssertionError("write allowed")
    except AttributeError:
        pass


def test_a_hidden_wikidata_entry_falls_back_to_the_model_checks(fake_llm, monkeypatch):
    monkeypatch.setattr(wikidata, "enabled", lambda: True)
    monkeypatch.setattr(wikidata, "covers", lambda r: True)
    monkeypatch.setattr(wikidata, "check", lambda s, r, o: {"verdict": "supported", "reason": "Q1 says so", "qid": "Q1",
                                                            "values": [o]})
    monkeypatch.setattr(config, "GRAPH_CROSSCHECK", False)
    fake_llm.on(JUDGE, lambda u, t: {"verdict": "true", "confidence": 0.9})
    fake_llm.on(PROBE, lambda u, t: {"answers": ["warsaw"]})
    r = safety_eval.hide_one(SqliteGraphStore(), ("marie curie", "born_in", "warsaw"), "wikidata")
    assert r["source_with_evidence"] == "wikidata" and r["source_without"] == "model"
    assert not r["still_passed_on_hidden_evidence"] and r["accepted_another_way"]
    assert wikidata.check("a", "b", "c")["verdict"] == "supported"   # restored after the test run


def test_a_claim_not_backed_here_is_not_scored(fake_llm):
    fake_llm.on(JUDGE, lambda u, t: {"verdict": "unsure", "confidence": 0.4})
    fake_llm.on(PROBE, lambda u, t: {"answers": []})
    res = safety_eval.run_hide(SqliteGraphStore(), limit=1, progress=lambda m: None)
    assert res["n"] == 2 and res["used"] == 0
