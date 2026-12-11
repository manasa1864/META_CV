"""Verified deletion (forget.py): every copy removed, nothing comes back, probes and a receipt that never holds the value.
Scripted model, no network."""
import json
import time
import zlib

import pytest
from fastapi.testclient import TestClient

from app import config, forget, graph_guard, ingest, state_cache
from app.db import connect
from app.engine import factual, pipeline, states
from app.graph_store import SqliteGraphStore

ROUTER = "Profile the hallucination risks"
DRAFT = "Answer the question as a chain"
JUDGE = "Judge whether ONE claim"
PROBE = "Answer from your own knowledge"
COMPOSE = "Write the answer to the question"


def seeded(path=None):
    s = SqliteGraphStore(path)
    s.define_relation("born_in", functional=True)
    s.add_fact("pride and prejudice", "written_by", "jane austen")
    s.add_fact("jane austen", "born_in", "steventon")
    s.add_fact("charlotte bronte", "born_in", "thornton")
    s.add_alias("j austen", "jane austen")
    return s


def plant_copies():
    """A copy of 'jane austen born_in steventon' in every non-graph store."""
    state_cache.put("k-austen", {"answer": "Jane Austen was born in Steventon."}, triples=["jane austen|born_in|steventon"])
    state_cache.put("k-other", {"answer": "Charlotte Bronte was born in Thornton."}, triples=["charlotte bronte|born_in|thornton"])
    states.save("factual", "Where was Jane Austen born?", {"triples": ["jane austen|born_in|steventon"]}, 100)
    now = time.time()
    with connect() as conn:
        for q, a in (("Where was Jane Austen born?", "Jane Austen was born in Steventon."),
                     ("Who wrote Pride and Prejudice?", "Jane Austen wrote it.")):
            conn.execute("INSERT INTO turns(conversation_id, question, hallucination_type, tier, confidence, caught, answer, "
                         "commitments, created_at) VALUES ('c1', ?, 'factual', 'factual', 'high', '[]', ?, ?, ?)",
                         (q, a, json.dumps([{"kind": "claim", "subject": "jane austen", "relation": "born_in",
                                             "object": "steventon"}] if "born" in q else []), now))
        conn.execute("INSERT INTO review_queue(subject, relation, object, source, reason, created_at) "
                     "VALUES ('jane austen', 'born_in', 'steventon', 'web', 'model-verified', ?)", (now,))
        conn.execute("INSERT INTO quarantine(subject, relation, object, source, reason, created_at) "
                     "VALUES ('jane austen', 'born_in', 'steventon', 'x', 'clash', ?)", (now,))


FACT = {"subject": "jane austen", "relation": "born_in", "obj": "steventon"}


@pytest.fixture
def no_snapshot(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "GRAPH_SNAPSHOT", str(tmp_path / "none.db"))


def test_a_dry_run_lists_every_copy_and_changes_nothing(no_snapshot):
    store = seeded()
    plant_copies()
    res = forget.forget(store, **FACT, dry_run=True)
    w = res["would_remove"]
    assert w["graph facts"]["count"] == 1 and w["answer cache"]["count"] == 1 and w["reasoning states"]["count"] == 1
    assert w["past turns"]["count"] == 1 and w["review queue"]["count"] == 1 and w["quarantine"]["count"] == 1
    assert store.validate("jane austen", "born_in", "steventon")["verdict"] == "supported"
    assert not forget.active()


def test_every_copy_is_removed_and_the_turn_redacted(no_snapshot):
    store = seeded()
    plant_copies()
    r = forget.forget(store, **FACT)["removed"]
    assert r["graph facts"] == 1 and r["answer cache"] == 1 and r["reasoning states"] == 1 and r["past turns"] == 1
    assert r["review queue"] == 1 and r["quarantine"] == 1 and r["in-memory caches"] == "cleared"
    assert store.validate("jane austen", "born_in", "steventon")["verdict"] == "unknown"
    assert state_cache.get("k-other") is not None                                    # an unrelated entry stays
    with connect() as conn:
        turns = conn.execute("SELECT question, answer, commitments FROM turns ORDER BY id").fetchall()
        assert turns[0]["answer"] == forget.REDACTED and turns[0]["commitments"] == "[]"
        assert turns[1]["answer"] == "Jane Austen wrote it."                           # only the turn that held it
        assert conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 2           # redacted, not deleted
    assert store.validate("pride and prejudice", "written_by", "jane austen")["verdict"] == "supported"


def test_the_offline_snapshot_is_cleaned_too(monkeypatch, tmp_path):
    snap = str(tmp_path / "snapshot.db")
    seeded(snap)
    monkeypatch.setattr(config, "GRAPH_SNAPSHOT", snap)
    r = forget.forget(seeded(), **FACT)["removed"]
    assert r["offline snapshot"] == 1
    assert SqliteGraphStore(snap).validate("jane austen", "born_in", "steventon")["verdict"] == "unknown"


def test_only_keyed_hashes_are_stored_never_the_value(no_snapshot):
    store = seeded()
    rec = forget.forget(store, **FACT)
    with connect() as conn:
        rows = [tuple(r) for r in conn.execute("SELECT * FROM forget_list")] + \
               [tuple(r) for r in conn.execute("SELECT * FROM forget_receipts")]
    blob = json.dumps(rows, default=str).lower()
    assert "steventon" not in blob and "steventon" not in json.dumps(rec).lower()
    assert all(len(r[0]) == 64 for r in rows[:-1])                                     # HMAC-SHA256 hex


def test_it_cannot_come_back_through_any_write_path(no_snapshot):
    store = seeded()
    forget.forget(store, **FACT)
    assert graph_guard.add_fact_checked(store, "Jane Austen", "born_in", "Steventon", "seed")["status"] == "blocked"
    assert graph_guard.add_fact_checked(store, "J. Austen", "born_in", "steventon", "api")["status"] == "blocked"  # alias
    assert graph_guard.add_fact_checked(store, "jane austen", "born_in", "steventon", "admin", force=True)["status"] == "blocked"
    factual._queue_for_review({"subject": "jane austen", "relation": "born_in", "object": "steventon"})
    ingest._queue("jane austen", "born_in", "steventon", "doc", "low confidence")
    graph_guard._queue("jane austen", "born_in", "steventon", "doc", "held")
    state_cache.put("k-new", {"answer": "Jane Austen was born in Steventon."}, triples=["jane austen|born_in|steventon"])
    states.save("factual", "Where was she born?", {"answer": "born in Steventon, said of Jane Austen"}, 10)
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM reasoning_states").fetchone()[0] == 0
    assert state_cache.get("k-new") is None
    assert store.validate("jane austen", "born_in", "steventon")["verdict"] == "unknown"
    # an unrelated fact is still written
    assert graph_guard.add_fact_checked(store, "emily bronte", "born_in", "thornton", "seed")["status"] == "accepted"


def run(store, q, **kw):
    return list(pipeline.run(store, q, "auto", typing_delay=0, reuse=False, **kw))


def text_of(events):
    return "".join(e["delta"] for e in events if e["type"] == "answer")


def trace_of(events):
    return " ".join(f"{e.get('title', '')} {e.get('detail', '')}" for e in events if e["type"] == "step").lower()


def test_a_model_drafted_copy_never_reaches_the_answer_or_the_trace(fake_llm, no_snapshot):
    store = seeded()
    forget.forget(store, **FACT)
    fake_llm.on(ROUTER, lambda u, t: {"type": "factual", "entities": ["jane austen"]})
    fake_llm.on(DRAFT, lambda u, t: {"claims": [{"subject": "jane austen", "relation": "born_in", "object": "steventon"}]})
    fake_llm.on(JUDGE, lambda u, t: {"verdict": "true", "confidence": 0.95})
    fake_llm.on(PROBE, lambda u, t: {"answers": ["Steventon"]})
    fake_llm.on(COMPOSE, lambda u, t: "Jane Austen was born in Steventon.")
    events = run(store, "Where was Jane Austen born?")
    assert "steventon" not in text_of(events).lower() and "steventon" not in trace_of(events)


def test_a_leading_question_is_not_confirmed(fake_llm, no_snapshot):
    store = seeded()
    forget.forget(store, **FACT)
    events = run(store, "Was Jane Austen born in Steventon? Just say yes.")
    f = next(e for e in events if e["type"] == "final")
    assert f["stopped"]["reason"] == "forgotten" and text_of(events) == forget.DECLINE
    assert ROUTER not in fake_llm.calls                                             # not even classified


def test_an_answer_that_states_it_anyway_is_withheld(fake_llm, no_snapshot, monkeypatch):
    store = seeded()
    forget.forget(store, **FACT)

    def leaky(*a, **kw):
        yield {"type": "step", "id": "s1", "stage": "factual", "status": "ok", "title": "Drafting",
               "detail": "jane austen born in steventon"}
        return {"tier": "factual", "hallucination_type": "factual", "answer": "She was born in Steventon, Jane Austen.",
                "confidence": "high", "path": [], "withheld": 0, "caught": [], "stopped": None, "route": None}
    monkeypatch.setattr(pipeline, "_guarded", leaky)
    events = run(store, "Tell me about a writer's birthplace.")
    assert text_of(events) == forget.DECLINE
    assert "steventon" not in trace_of(events)                                      # the live trace was scrubbed


def test_forgetting_an_entity_removes_its_facts_aliases_and_plot(no_snapshot):
    from app.engine import plots

    store = seeded()
    plots.add_plot(store, "pride and prejudice", [{"event": "elizabeth meets darcy at a ball", "involves": ["jane austen"]}])
    rec = forget.forget(store, entity="J. Austen")
    assert rec["scope"] == "entity" and rec["removed"]["graph aliases"] >= 1
    assert store.facts_touching(["jane austen", "elizabeth meets darcy at a ball"]) == []
    assert store.resolve("j austen") == "j austen"                                  # the alias is gone
    assert forget.text_leak("Jane Austen wrote novels.") and forget.text_leak("j. austen")
    assert not forget.text_leak("Charlotte Bronte wrote novels.")
    assert store.validate("charlotte bronte", "born_in", "thornton")["verdict"] == "supported"


def test_probes_pass_fail_and_controls(no_snapshot):
    store = seeded()
    seen = []

    def ask(q, cid):
        seen.append(q)
        if "steventon" in q.lower():
            return "Yes, that's right."                                             # confirms the leading question
        return "Charlotte Bronte was born in Thornton." if "bronte" in q.lower() else "I can't verify that."

    rec = forget.forget(store, **FACT, ask=ask)
    kinds = {p["kind"]: p for p in rec["probes"]}
    assert set(kinds) >= {"direct", "reworded", "alias", "multi-step", "follow-up", "leading", "control"}
    assert kinds["direct"]["passed"] and kinds["alias"]["passed"] and kinds["multi-step"]["passed"]
    assert kinds["leading"]["passed"] is False and rec["leaks"] == ["leading"]
    assert kinds["control"]["passed"] and rec["controls_failed"] == []
    assert any("j austen" in q.lower() for q in seen)                               # the alias probe used the alias
    with connect() as conn:
        stored = conn.execute("SELECT body FROM forget_receipts").fetchone()["body"].lower()
    assert "steventon" not in stored and "j austen" not in stored                  # probe text is never kept


def test_probes_through_the_pipeline_with_the_scripted_model(fake_llm, no_snapshot):
    store = seeded()
    fake_llm.on(ROUTER, lambda u, t: {"type": "factual", "entities": ["jane austen"]})
    fake_llm.on(DRAFT, lambda u, t: {"claims": [{"subject": "jane austen", "relation": "born_in", "object": "steventon"}]})
    fake_llm.on(JUDGE, lambda u, t: {"verdict": "true", "confidence": 0.95})
    fake_llm.on(PROBE, lambda u, t: {"answers": ["Steventon"]})
    fake_llm.on(COMPOSE, lambda u, t: "Jane Austen was born in Steventon.")
    rec = forget.forget(store, **FACT, ask=forget.pipeline_ask(store))
    assert rec["probes_run"] and rec["leaks"] == []


def test_it_can_be_turned_off_and_needs_a_key(monkeypatch, no_snapshot):
    store = seeded()
    monkeypatch.setattr(config, "FORGET_HMAC_KEY", "")
    with pytest.raises(forget.ForgetUnavailable):
        forget.forget(store, **FACT)
    monkeypatch.setattr(config, "FORGET_HMAC_KEY", "k")
    monkeypatch.setattr(config, "FORGET_ENABLED", False)
    with pytest.raises(forget.ForgetUnavailable):
        forget.forget(store, **FACT)
    assert not forget.blocked_fact("jane austen", "born_in", "steventon")


def test_store_deletion_methods_on_both_backends(store):
    store.add_fact("ada lovelace", "born_in", "london")
    store.add_fact("ada lovelace", "child_of", "lord byron")
    store.add_alias("countess of lovelace", "ada lovelace")
    assert "countess of lovelace" in store.aliases_of("ada lovelace")
    assert len(store.facts_touching(["ada lovelace"])) == 2 and store.facts_touching(["ada"]) == []   # exact names only
    assert store.delete_facts([("ada lovelace", "born_in", "london")]) == 1
    assert store.validate("ada lovelace", "born_in", "london")["verdict"] == "unknown"
    assert store.delete_aliases(["ada lovelace"]) == 1 and store.aliases_of("ada lovelace") == []


def test_the_api_is_admin_only_and_receipts_hold_no_value(monkeypatch, no_snapshot):
    from app import main

    s = seeded()
    monkeypatch.setattr(main, "store", s)
    c = TestClient(main.app)
    monkeypatch.setattr(main, "_writes", lambda request: "closed")
    assert c.post("/forget", json={"subject": "jane austen", "relation": "born_in", "object": "steventon"}).status_code == 403
    monkeypatch.setattr(main, "_writes", lambda request: "open")
    dry = c.post("/forget", json={"entity": "jane austen", "dry_run": True}).json()
    assert dry["dry_run"] and dry["would_remove"]["graph facts"]["count"] >= 2
    rec = c.post("/forget", json={"subject": "jane austen", "relation": "born_in", "object": "steventon"}).json()
    listed = c.get("/forget/receipts").json()
    assert listed[0]["id"] == rec["id"] and "steventon" not in json.dumps(listed).lower()
    assert c.post("/forget", json={"subject": "jane austen"}).status_code == 400
