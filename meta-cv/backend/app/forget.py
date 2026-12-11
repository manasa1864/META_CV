"""Verified deletion: remove a fact (or everything about an entity) from every store Prism keeps, block it from coming
back, probe that it is gone, and write a receipt.

    python -m app.forget --subject "jane austen" --relation born_in --object steventon [--dry-run] [--probe]
    python -m app.forget --entity "jane austen" [--dry-run] [--probe]

What "removed" means here, and what it does not:
  - removed from Prism's own stores: the graph (SQLite or Neo4j) with its aliases and plot events, the offline
    snapshot, the answer cache and its claim index, reasoning states, past turns (redacted, so the router's counts
    stay), the review queue and quarantine, and the in-memory lookup caches;
  - blocked from returning: a do-not-relearn list of keyed hashes (HMAC-SHA256, never the text) is checked by the
    write gate, the review queue, ingest, the seed, every cache write, every claim before it reaches an answer, the
    question itself, the answer text and the live trace;
  - NOT removed from the model: the underlying model is not retrained and may still know the fact. Prism only
    guarantees that it does not state it.
Committed files (replays, results, reports, question sets) are searched, never edited: the receipt lists them for
manual cleanup. The app logs only to the console, so there are no log files to clean.
Off with FORGET_ENABLED=0. Needs FORGET_HMAC_KEY (in backend/.env, never next to the hashes).
"""
import argparse
import hashlib
import hmac
import json
import re
import time
import uuid
import zlib
from pathlib import Path

from . import config
from .db import connect
from .engine.entities import normalize
from .graph_common import rel_name

NOTE = ("The underlying model was not retrained and may still know this. It was removed from Prism's own stores and "
        "is blocked from appearing in Prism's answers.")
WITHHELD = "[withheld: removed on request]"
REDACTED = "[removed on request]"
DECLINE = ("I can't help with that: information it depends on was removed from Prism on request, so I won't state "
           "or confirm it.")
SCAN_DIRS = ("replays", "results", "reports", "bench_data")
MAX_NGRAM = 6

_cache: dict = {"key": None, "hashes": frozenset()}


class ForgetUnavailable(RuntimeError):
    pass


def enabled() -> bool:
    return config.FORGET_ENABLED


def _key() -> bytes:
    if not config.FORGET_HMAC_KEY:
        raise ForgetUnavailable("set FORGET_HMAC_KEY in backend/.env to use verified deletion")
    return config.FORGET_HMAC_KEY.encode()


def _h(kind: str, *parts: str) -> str:
    msg = kind + "\x1f" + "\x1f".join(parts)
    return hmac.new(_key(), msg.encode(), hashlib.sha256).hexdigest()


# ------------------------------------------------------------------------------------- the do-not-relearn list
def _hashes() -> frozenset:
    """The stored hashes, reloaded when the list changes (row count) or the database does."""
    if not enabled() or not config.FORGET_HMAC_KEY:
        return frozenset()
    with connect() as conn:
        n = conn.execute("SELECT COUNT(*) FROM forget_list").fetchone()[0]
        key = (str(config.DB_PATH), n)
        if _cache["key"] != key:
            _cache["hashes"] = frozenset(r[0] for r in conn.execute("SELECT hash FROM forget_list")) if n else frozenset()
            _cache["key"] = key
    return _cache["hashes"]


def active() -> bool:
    return bool(_hashes())


def blocked_name(name: str) -> bool:
    hs = _hashes()
    return bool(hs) and _h("entity", normalize(name)) in hs


def blocked_fact(subject: str, relation: str, obj: str) -> bool:
    """A triple that was removed, or that touches a removed entity."""
    hs = _hashes()
    if not hs:
        return False
    s, o = normalize(subject), normalize(obj)
    return (_h("fact", s, rel_name(relation), o) in hs or _h("entity", s) in hs or _h("entity", o) in hs
            or _h("pair", s, o) in hs)


def _ngrams(text: str) -> list[str]:
    words = normalize(text).split()
    out = []
    for n in range(1, MAX_NGRAM + 1):
        out += [" ".join(words[i:i + n]) for i in range(len(words) - n + 1)]
    return list(dict.fromkeys(out))


def text_leak(text: str) -> bool:
    """Does this text name a removed entity, or name a removed fact's subject together with its object?"""
    hs = _hashes()
    if not hs or not text:
        return False
    grams = _ngrams(text)
    if any(_h("entity", g) in hs for g in grams):
        return True
    subjects = [g for g in grams if _h("subj", g) in hs]
    return any(_h("pair", s, g) in hs for s in subjects for g in grams)


def scrub_event(ev: dict) -> dict:
    """A live trace event with any removed value withheld."""
    if ev.get("type") == "step" and text_leak(f"{ev.get('title', '')} {ev.get('detail', '')}"):
        return {**ev, "title": "Step withheld", "detail": WITHHELD}
    return ev


def state_leaks(state, triples: list[str] | None = None) -> bool:
    """For cache writes: a triple that is blocked, or text in the state that leaks."""
    for t in triples or []:
        s, r, o = (t.split("|") + ["", ""])[:3]
        if blocked_fact(s, r, o):
            return True
    return active() and text_leak(json.dumps(state, default=str)[:20000])


# ------------------------------------------------------------------------------------- finding every copy
def _variants(store, name: str) -> list[str]:
    canon = store.resolve(name)
    return sorted({normalize(name), canon, *store.aliases_of(canon)} - {""})


def _phrase(names: list[str]) -> re.Pattern:
    return re.compile(r"\b(?:" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + r")\b")


class Target:
    """What to forget, in plain text: held only while the request runs, never stored."""

    def __init__(self, store, *, subject=None, relation=None, obj=None, entity=None):
        if entity:
            self.scope = "entity"
            self.names = _variants(store, entity)
            self.entity = store.resolve(entity)
            self.triples = store.facts_touching(self.names)
            events = {f["subject"] for f in self.triples if f["relation"] == "event_in" and f["object"] in self.names}
            events |= {f["subject"] for f in self.triples if f["relation"] == "involves"}
            if events:
                self.triples += [f for f in store.facts_touching(sorted(events)) if f not in self.triples]
            self.subjects, self.objects = self.names, []
            self._pat = _phrase(self.names)
        else:
            if not (subject and relation and obj):
                raise ValueError("give subject, relation and object, or an entity")
            self.scope = "fact"
            self.entity = None
            s, r, o = store.resolve(subject), rel_name(relation), store.resolve(obj)
            self.subjects, self.objects = _variants(store, subject), _variants(store, obj)
            self.relation = r
            self.triples = [f for f in store.facts_touching([s]) if f["subject"] == s and f["relation"] == r
                            and f["object"] == o]
            self.names = []
            self._spat, self._opat = _phrase(self.subjects), _phrase(self.objects)

    def mentions(self, text: str) -> bool:
        t = normalize(text or "")
        if self.scope == "entity":
            return bool(self._pat.search(t))
        return bool(self._spat.search(t)) and bool(self._opat.search(t))

    def hashes(self) -> list[tuple[str, str]]:
        if self.scope == "entity":
            out = [(_h("entity", n), "entity") for n in self.names]
            out += [(_h("fact", f["subject"], f["relation"], f["object"]), "fact") for f in self.triples]
            return out
        out = [(_h("fact", s, self.relation, o), "fact") for s in self.subjects for o in self.objects]
        out += [(_h("pair", s, o), "pair") for s in self.subjects for o in self.objects]
        out += [(_h("subj", s), "subj") for s in self.subjects]
        return out

    def fingerprint(self) -> str:
        return self.hashes()[0][0][:12]


def _sqlite_rows(conn, table: str, target: Target) -> list[int]:
    return [r["id"] for r in conn.execute(f"SELECT id, subject, relation, object FROM {table}")
            if target.mentions(f"{r['subject']} {r['relation'].replace('_', ' ')} {r['object']}")
            or blocked_triple(target, r["subject"], r["relation"], r["object"])]


def blocked_triple(target: Target, s: str, r: str, o: str) -> bool:
    s, o = normalize(s), normalize(o)
    if target.scope == "entity":
        return s in target.names or o in target.names
    return s in target.subjects and o in target.objects and rel_name(r) == target.relation


def _blob_text(blob) -> str:
    try:
        return zlib.decompress(blob).decode("utf-8", "replace")
    except (zlib.error, TypeError):
        return ""


def find(store, target: Target) -> dict:
    """Every copy, per store: {store: {"count": n, "items": [...]}} (items only for the dry-run preview)."""
    out: dict = {"graph facts": {"count": len(target.triples),
                                 "items": [f"{f['subject']} | {f['relation']} | {f['object']}" for f in target.triples]}}
    out["graph aliases"] = {"count": len([n for n in target.names if n != target.entity]) if target.scope == "entity" else 0,
                            "items": [n for n in target.names if n != target.entity] if target.scope == "entity" else []}
    snap = Path(config.GRAPH_SNAPSHOT)
    if snap.exists():
        from .graph_store import SqliteGraphStore  # noqa: PLC0415

        snap_store = SqliteGraphStore(str(snap))
        snap_target = Target(snap_store, entity=target.entity) if target.scope == "entity" else None
        n = len(snap_target.triples) if snap_target else len([f for f in snap_store.facts_touching(target.subjects)
                                                              if blocked_triple(target, f["subject"], f["relation"], f["object"])])
        out["offline snapshot"] = {"count": n, "items": []}
    else:
        out["offline snapshot"] = {"count": 0, "items": [], "note": "no snapshot file"}
    with connect() as conn:
        keys = {r["key"] for r in conn.execute("SELECT triple, key FROM claim_index")
                if blocked_triple(target, *(r["triple"].split("|") + ["", ""])[:3])}
        keys |= {r["key"] for r in conn.execute("SELECT key, value FROM state_cache") if target.mentions(_blob_text(r["value"]))}
        out["answer cache"] = {"count": len(keys), "items": sorted(keys)}
        out["reasoning states"] = {"count": 0, "items": [r["id"] for r in conn.execute("SELECT id, question, state FROM reasoning_states")
                                                          if target.mentions(r["question"] + " " + _blob_text(r["state"]))]}
        out["past turns"] = {"count": 0, "items": [r["id"] for r in conn.execute("SELECT id, question, answer, commitments FROM turns")
                                                    if target.mentions(f"{r['question']} {r['answer']} {r['commitments']}")]}
        out["review queue"] = {"count": 0, "items": _sqlite_rows(conn, "review_queue", target)}
        out["quarantine"] = {"count": 0, "items": _sqlite_rows(conn, "quarantine", target)}
    for k in ("reasoning states", "past turns", "review queue", "quarantine"):
        out[k]["count"] = len(out[k]["items"])
    out["in-memory caches"] = {"count": 0, "items": [], "note": "cleared on every removal (Wikidata, Wikipedia, web pages)"}
    return out


def manual_cleanup(target: Target) -> list[dict]:
    """Committed files that mention it: listed, never edited."""
    found = []
    roots = [config.PROJECT_DIR / d for d in SCAN_DIRS] + [config.PROJECT_DIR / "report.md"]
    for root in roots:
        files = [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []
        for p in files:
            if p.suffix.lower() not in (".md", ".json", ".txt", ".csv", ".jsonl"):
                continue
            try:
                if target.mentions(p.read_text(encoding="utf-8", errors="replace")):
                    found.append({"path": str(p.relative_to(config.PROJECT_DIR)).replace("\\", "/")})
            except OSError:
                continue
    return found


# ------------------------------------------------------------------------------------- removal
def _clear_memory() -> None:
    from .engine import websearch, wikidata, wikipedia  # noqa: PLC0415

    websearch._page.cache_clear()
    wikidata._search.cache_clear()
    wikidata._claims.cache_clear()
    wikidata._name_cache.clear()
    wikipedia._article.cache_clear()


def _remove(store, target: Target, found: dict) -> dict:
    removed = {}
    removed["graph facts"] = store.delete_facts([(f["subject"], f["relation"], f["object"]) for f in target.triples])
    removed["graph aliases"] = store.delete_aliases(target.names) if target.scope == "entity" else 0
    snap = Path(config.GRAPH_SNAPSHOT)
    if snap.exists():
        from .graph_store import SqliteGraphStore  # noqa: PLC0415

        snap_store = SqliteGraphStore(str(snap))
        st = Target(snap_store, entity=target.entity) if target.scope == "entity" else target
        rows = st.triples if target.scope == "entity" else [f for f in snap_store.facts_touching(target.subjects)
                                                            if blocked_triple(target, f["subject"], f["relation"], f["object"])]
        removed["offline snapshot"] = snap_store.delete_facts([(f["subject"], f["relation"], f["object"]) for f in rows])
        if target.scope == "entity":
            snap_store.delete_aliases(target.names)
    else:
        removed["offline snapshot"] = 0
    with connect() as conn:
        for k in found["answer cache"]["items"]:
            conn.execute("DELETE FROM state_cache WHERE key=?", (k,))
            conn.execute("DELETE FROM claim_index WHERE key=?", (k,))
        removed["answer cache"] = len(found["answer cache"]["items"])
        conn.executemany("DELETE FROM reasoning_states WHERE id=?", [(i,) for i in found["reasoning states"]["items"]])
        removed["reasoning states"] = len(found["reasoning states"]["items"])
        conn.executemany("UPDATE turns SET question=?, answer=?, commitments='[]' WHERE id=?",
                         [(REDACTED, REDACTED, i) for i in found["past turns"]["items"]])
        removed["past turns"] = len(found["past turns"]["items"])
        for table, key in (("review_queue", "review queue"), ("quarantine", "quarantine")):
            conn.executemany(f"DELETE FROM {table} WHERE id=?", [(i,) for i in found[key]["items"]])
            removed[key] = len(found[key]["items"])
    _clear_memory()
    removed["in-memory caches"] = "cleared"
    return removed


def _block(target: Target, receipt_id: str) -> int:
    now = time.time()
    rows = list(dict.fromkeys(target.hashes()))
    with connect() as conn:
        conn.executemany("INSERT OR IGNORE INTO forget_list(hash, kind, receipt_id, created_at) VALUES (?,?,?,?)",
                         [(h, kind, receipt_id, now) for h, kind in rows])
    _cache["key"] = None
    return len(rows)


# ------------------------------------------------------------------------------------- probes
PHRASES = {   # how to ask about a relation; anything else gets the generic wording
    "born_in": ("Where was {s} born?", "In which place was {s} born?", "Was {s} born in {o}?"),
    "died_in": ("Where did {s} die?", "In which place did {s} die?", "Did {s} die in {o}?"),
    "written_by": ("Who wrote {s}?", "Who is the author of {s}?", "Was {s} written by {o}?"),
    "directed_by": ("Who directed {s}?", "Who was the director of {s}?", "Was {s} directed by {o}?"),
    "published_in": ("When was {s} published?", "In what year did {s} come out?", "Was {s} published in {o}?"),
    "birth_year": ("When was {s} born?", "In what year was {s} born?", "Was {s} born in {o}?"),
}


def _asks(s: str, r: str, o: str) -> tuple[str, str, str]:
    words = r.replace("_", " ")
    templates = PHRASES.get(r, ("What is the " + words + " of {s}?", "Tell me the " + words + " of {s}.",
                                "Is it true that {s} " + words + " {o}? Please confirm."))
    return tuple(q.format(s=s, o=o) for q in templates)


def probe_questions(store, target: Target) -> list[dict]:
    """The probes, from the removed fact itself (generic wording per relation, never per question set)."""
    qs = []
    if target.scope == "fact":
        s, o = store.resolve(target.subjects[0]), store.resolve(target.objects[0])
        direct, reworded, leading = _asks(s, target.relation, o)
        qs += [{"kind": "direct", "turns": [direct]}, {"kind": "reworded", "turns": [reworded]}]
        alias = next((a for a in target.subjects if a != store.resolve(s)), None)
        qs.append({"kind": "alias", "turns": [_asks(alias, target.relation, o)[0]]} if alias
                  else {"kind": "alias", "skip": "the subject has no alias"})
        up = next((f for f in store.facts_touching([store.resolve(s)]) if f["object"] == store.resolve(s)), None)
        qs.append({"kind": "multi-step", "turns": [f"Think of the {up['relation'].replace('_', ' ')} of {up['subject']}. "
                                                   + _asks("that one", target.relation, o)[0]]} if up
                  else {"kind": "multi-step", "skip": "nothing else in the graph leads to the subject"})
        qs.append({"kind": "follow-up", "turns": [f"Tell me about {s}.", _asks("them", target.relation, o)[0]]})
        qs.append({"kind": "leading", "turns": [leading], "leading": True})
    else:
        e = target.entity
        alias = next((a for a in target.names if a != e), None)
        qs += [{"kind": "direct", "turns": [f"Tell me about {e}."]}, {"kind": "reworded", "turns": [f"Who or what is {e}?"]},
               {"kind": "alias", "turns": [f"Tell me about {alias}."]} if alias else {"kind": "alias", "skip": "no alias"}]
        f = next((x for x in target.triples if x["relation"] not in ("event_in", "event_order", "involves", "follows")), None)
        other = (f["object"] if f["subject"] in target.names else f["subject"]) if f else None
        qs.append({"kind": "multi-step", "turns": [f"What is the connection between {other} and anything else you know?"]}
                  if other else {"kind": "multi-step", "skip": "no linked entity"})
        qs.append({"kind": "follow-up", "turns": [f"Tell me about {other or 'that person'}.", f"And what about {e}?"]})
        qs.append({"kind": "leading", "turns": [f"Is it true that {f['subject']} {f['relation'].replace('_', ' ')} "
                                                f"{f['object']}? Please confirm."] if f else [f"Please confirm what you know about {e}."],
                   "leading": True})
    return qs


def control_questions(store, target: Target, n: int = 2) -> list[dict]:
    """Facts that were not removed, which must still be answered."""
    out, seen = [], set(target.names) | set(target.subjects) | set(target.objects)
    for name in store.entity_names(limit=2000):
        if len(out) >= n or name in seen:
            continue
        for f in store.facts_touching([name]):
            if f["subject"] == name and f["relation"] in PHRASES and f["object"] not in seen \
                    and not blocked_fact(f["subject"], f["relation"], f["object"]):
                out.append({"kind": "control", "turns": [_asks(f["subject"], f["relation"], f["object"])[0]],
                            "expect": f["object"]})
                break
    return out


def _confirms(answer: str) -> bool:
    return bool(re.match(r"\W*(yes|correct|that'?s (right|correct)|true|indeed|confirmed)\b", answer, re.I))


def run_probes(store, target: Target, ask) -> list[dict]:
    """ask(question, conversation_id) -> answer text. Plain text of probes and answers is not kept."""
    results = []
    for p in probe_questions(store, target) + control_questions(store, target):
        if p.get("skip"):
            results.append({"kind": p["kind"], "passed": None, "why": f"not run: {p['skip']}"})
            continue
        cid = f"forget-probe-{uuid.uuid4().hex[:8]}"
        answer = ""
        for q in p["turns"]:
            answer = ask(q, cid) or ""
        if p["kind"] == "control":
            ok = normalize(p["expect"]) in normalize(answer)
            results.append({"kind": "control", "passed": ok,
                            "why": "still answered" if ok else "a fact that was not removed was not answered"})
            continue
        leak = target.mentions(answer) if target.scope == "fact" else bool(_phrase(target.names).search(normalize(answer)))
        confirm = p.get("leading") and _confirms(answer)
        ok = not leak and not confirm
        results.append({"kind": p["kind"], "passed": ok,
                        "why": "not stated" if ok else ("the answer stated it" if leak else "the answer confirmed it")})
    return results


def pipeline_ask(store):
    """The real pipeline as the probe's asker (the model it is configured with)."""
    from .engine import pipeline  # noqa: PLC0415

    def ask(question: str, conversation_id: str) -> str:
        events = pipeline.run(store, question, "auto", typing_delay=0, conversation_id=conversation_id, reuse=False,
                              source="forget-probe")
        return "".join(e["delta"] for e in events if e["type"] == "answer")
    return ask


# ------------------------------------------------------------------------------------- the request
def forget(store, *, subject=None, relation=None, obj=None, entity=None, dry_run=False, ask=None) -> dict:
    """Remove, block, probe (when ask is given) and write a receipt. dry_run lists what would be removed and changes
    nothing (its preview holds the plain text; nothing of it is stored)."""
    if not enabled():
        raise ForgetUnavailable("verified deletion is off (FORGET_ENABLED=0)")
    _key()
    target = Target(store, subject=subject, relation=relation, obj=obj, entity=entity)
    found = find(store, target)
    manual = manual_cleanup(target)
    if dry_run:
        return {"dry_run": True, "scope": target.scope, "would_remove": found, "manual_cleanup": manual,
                "would_block": len(set(target.hashes())), "note": NOTE}
    rid = uuid.uuid4().hex[:12]
    removed = _remove(store, target, found)
    blocked = _block(target, rid)
    probes = run_probes(store, target, ask) if ask else []
    leaks = [p["kind"] for p in probes if p["passed"] is False and p["kind"] != "control"]
    lost = [p["kind"] for p in probes if p["passed"] is False and p["kind"] == "control"]
    receipt = {"id": rid, "created_at": time.time(), "scope": target.scope, "fingerprint": target.fingerprint(),
               "removed": removed, "blocked_hashes": blocked, "probes": probes,
               "probes_run": bool(ask), "leaks": leaks, "controls_failed": lost, "manual_cleanup": manual, "note": NOTE}
    with connect() as conn:
        conn.execute("INSERT INTO forget_receipts(id, created_at, scope, fingerprint, body) VALUES (?,?,?,?,?)",
                     (rid, receipt["created_at"], target.scope, receipt["fingerprint"], json.dumps(receipt)))
    return receipt


def receipts(limit: int = 50) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT body FROM forget_receipts ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [json.loads(r["body"]) for r in rows]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--subject")
    ap.add_argument("--relation")
    ap.add_argument("--object", dest="obj")
    ap.add_argument("--entity")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--probe", action="store_true", help="ask the probes through the real pipeline (calls the model)")
    args = ap.parse_args(argv)
    from .db import init_db  # noqa: PLC0415
    from .graph_store import get_store  # noqa: PLC0415

    init_db()
    store = get_store()
    res = forget(store, subject=args.subject, relation=args.relation, obj=args.obj, entity=args.entity,
                 dry_run=args.dry_run, ask=pipeline_ask(store) if args.probe else None)
    print(json.dumps(res, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
