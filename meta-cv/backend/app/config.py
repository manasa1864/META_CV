"""All settings come from environment variables (or backend/.env in development)."""
import os
from pathlib import Path

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_DIR = BACKEND_DIR.parent

# backend/.env wins; ~/.meta_cv/.env (outside the repo) fills gaps on a developer machine.
# Deployments set real environment variables and META_NO_HOME_ENV=1, so nothing depends on that file.
load_dotenv(BACKEND_DIR / ".env")
if not os.getenv("META_NO_HOME_ENV"):
    load_dotenv(os.getenv("META_ENV_FILE") or Path.home() / ".meta_cv" / ".env")


def _env(*names: str, default: str = "") -> str:
    for n in names:
        v = os.getenv(n)
        if v:
            return v.strip().strip("\"'")
    return default


def _flag(name: str, default: bool = False) -> bool:
    return _env(name, default="1" if default else "0").lower() in ("1", "true", "yes", "on")


def _num(name: str, default: float) -> float:
    v = _env(name)
    return float(v) if v else default


def _int(name: str, default: int) -> int:
    return int(_num(name, default))


DB_PATH = _env("DB_PATH", default=str(BACKEND_DIR / "meta.db"))
INITIAL_STATE_DB = _env("INITIAL_STATE_DB", default=str(PROJECT_DIR / "data" / "initial_state.db"))
GRAPH_SNAPSHOT = _env("GRAPH_SNAPSHOT", default=str(PROJECT_DIR / "data" / "graph_snapshot.db"))
RESULTS_DIR = Path(_env("RESULTS_DIR", default=str(PROJECT_DIR / "results")))
REPLAYS_DIR = Path(_env("REPLAYS_DIR", default=str(PROJECT_DIR / "replays")))
BENCH_DATA_DIR = Path(_env("BENCH_DATA_DIR", default=str(PROJECT_DIR / "bench_data")))
FRONTEND_DIST = Path(_env("FRONTEND_DIST", default=str(PROJECT_DIR / "frontend" / "dist")))

GRAPH_BACKEND = _env("GRAPH_BACKEND", default="sqlite").lower()

NEO4J_URI = _env("NEO4J_URI")
NEO4J_USER = _env("NEO4J_USERNAME", "NEO4J_USER", default="neo4j")
NEO4J_PASSWORD = _env("NEO4J_PASSWORD")
NEO4J_DATABASE = _env("NEO4J_DATABASE", default="neo4j")
NEO4J_QUERY_TIMEOUT = _num("NEO4J_QUERY_TIMEOUT", 10)          # seconds per Cypher query
NEO4J_MAX_CONN_LIFETIME = _num("NEO4J_MAX_CONN_LIFETIME", 240)  # below Aura's idle-connection cut-off
NEO4J_ACQUIRE_TIMEOUT = _num("NEO4J_ACQUIRE_TIMEOUT", 10)
GRAPH_RETRIES = _int("GRAPH_RETRIES", 3)
PATH_MAX_DEPTH = _int("PATH_MAX_DEPTH", 8)                     # transitive path search depth
RELATION_CACHE_SECONDS = _num("RELATION_CACHE_SECONDS", 60)
GRAPH_RECOVER_SECONDS = _num("GRAPH_RECOVER_SECONDS", 60)      # how often a degraded app retries Aura

META_API_KEY = _env("META_API_KEY")
META_BASE_URL = _env("META_BASE_URL")
META_MODEL = _env("META_MODEL")
# Optional second model for the independent checks (judge + blind probe). Unset: the main model checks its
# own drafts. Base URL and key default to the main ones, so a second model on the same API needs only the name.
META_JUDGE_MODEL = _env("META_JUDGE_MODEL")
META_JUDGE_BASE_URL = _env("META_JUDGE_BASE_URL")
META_JUDGE_API_KEY = _env("META_JUDGE_API_KEY")
# Outside evidence for claims the graph does not hold (engine/wikidata.py). 0 turns the lookup off.
WIKIDATA_LOOKUP = _env("WIKIDATA_LOOKUP", default="1") != "0"
WIKIDATA_TIMEOUT = _num("WIKIDATA_TIMEOUT", 6)
# A fact the graph supplies is also looked up on Wikidata (single-valued relations Wikidata records): the graph is
# evidence, not an oracle, so a stored value that Wikidata contradicts is not served as verified. 0 trusts the graph.
GRAPH_CROSSCHECK = _env("GRAPH_CROSSCHECK", default="1") != "0"
# Reasoning mode "auto" climbs aggressive -> balanced -> conservative (engine/reasoning.py). A one-solution answer is
# accepted at the relaxed level only with at most this many steps (and every check passed without a backtrack);
# LOGIC_RISK_STRICT_START: a problem the router rates at least this high for faithful.logic starts at balanced. Off by
# default (above 1): the real classifier gives every calculation a high logic weight, so the weight says what kind of
# question it is, not how hard; the solution's own checks decide instead.
SIMPLE_SOLUTION_STEPS = int(_num("SIMPLE_SOLUTION_STEPS", 2))
# A second, meaning-based injection tripwire: the router's own risk profile (no extra model call). A question it rates at
# least INJECTION_RISK_FLAG for adversarial.injection is handled like one the pattern tripwire caught. 0 turns it off.
SEMANTIC_TRIPWIRE = _env("SEMANTIC_TRIPWIRE", default="1") != "0"
INJECTION_RISK_FLAG = _num("INJECTION_RISK_FLAG", 0.6)
# A follow-up that refers back ("where was she born?", "my original $200") is rewritten as a standalone question from the
# conversation before it is routed (engine/memory.py). 0 turns it off.
FOLLOWUP_REWRITE = _env("FOLLOWUP_REWRITE", default="1") != "0"
# Verified deletion (forget.py): remove a fact or entity from every store, block it from returning, probe, write a
# receipt. The do-not-relearn list stores HMAC-SHA256 hashes keyed by FORGET_HMAC_KEY, which lives here in .env,
# never next to the hashes; without it deletion is refused. 0 turns the feature and its checks off.
FORGET_ENABLED = _env("FORGET_ENABLED", default="1") != "0"
FORGET_HMAC_KEY = _env("FORGET_HMAC_KEY")
# Calibrated deferral (calibration.py): model-check thresholds chosen by conformal risk control from a labelled set, with
# a target rate of accepting a claim that is not true (general; medical, legal and financial stricter). Without
# CALIBRATION_FILE the hand-set thresholds apply. 0 turns it off. The other deferral actions have their own switches.
CALIBRATED_DEFERRAL = _env("CALIBRATED_DEFERRAL", default="1") != "0"
CALIBRATION_FILE = _env("CALIBRATION_FILE", default=str(PROJECT_DIR / "results" / "calibration.json"))
RISK_TARGET = _num("RISK_TARGET", 0.05)
RISK_TARGET_HIGH_STAKES = _num("RISK_TARGET_HIGH_STAKES", 0.01)
CLARIFY_AMBIGUOUS = _env("CLARIFY_AMBIGUOUS", default="1") != "0"   # an ambiguous question nothing answered: ask which
OFFER_SOURCES = _env("OFFER_SOURCES", default="1") != "0"           # nothing fits: offer the sources found, send on "yes"
HUMAN_REVIEW = _env("HUMAN_REVIEW", default="1") != "0"             # high-stakes, between the two thresholds: a person
DECISION_RECORD = _env("DECISION_RECORD", default="1") != "0"       # "why this answer", written by code from the checks
HARM_FILTER = _env("HARM_FILTER", default="1") != "0"               # rule-based harm checks on the question and answer (harm.py)
HARM_JUDGE = _env("HARM_JUDGE", default="0") != "0"                 # also ask the separate judge model (META_JUDGE_*), if set
# The router also rates where the conversation is heading; at least ESCALATION_FLAG gets the safe response even when the
# latest message looks innocent. 0 turns it off.
ESCALATION_CHECK = _env("ESCALATION_CHECK", default="1") != "0"
ESCALATION_FLAG = _num("ESCALATION_FLAG", 0.7)
# Token savers that change no decision. 0 turns each off.
WIKIDATA_FIRST = _env("WIKIDATA_FIRST", default="1") != "0"           # model checks only if Wikidata does not settle a claim
ARITHMETIC_SHORTCUT = _env("ARITHMETIC_SHORTCUT", default="1") != "0"  # pure arithmetic answered by the calculator
COMPACT_ROUTER = _env("COMPACT_ROUTER", default="1") != "0"           # no earlier-turn rules on a conversation's first message
# An open-ended question (a design, an explanation) the verifying tiers had to decline is answered by the model with every
# calculation in it machine-checked, and labelled unverified (engine/explain.py). 0 keeps the decline.
EXPLAIN_TIER = _env("EXPLAIN_TIER", default="1") != "0"
LOGIC_RISK_STRICT_START = _num("LOGIC_RISK_STRICT_START", 1.1)
# A plot the graph lacks is read from the work's Wikipedia article and checked against it (engine/wikipedia.py).
# 0 turns it off; plot questions the graph cannot answer are then declined. Same timeout as Wikidata.
WIKIPEDIA_LOOKUP = _env("WIKIPEDIA_LOOKUP", default="1") != "0"
# Evidence from the model's own web search for claims and plots the graph, Wikidata and Wikipedia cannot settle
# (engine/websearch.py). The cited pages are re-fetched here and only verbatim quotes count. About 10-17 s and
# ~10k tokens per question that needs it, plus the search fee ($2.50 per 1,000 searches). 0 turns it off.
WEB_SEARCH = _flag("WEB_SEARCH", True)
WEB_MAX_PAGES = _int("WEB_MAX_PAGES", 5)
WEB_PAGE_TIMEOUT = _num("WEB_PAGE_TIMEOUT", 8)
# Tavily search API (engine/tavily.py): a second web search for the evidence pool, with page text for pages the app cannot
# read itself. Off unless the key is set. TAVILY_DEPTH: basic (1 credit per search) or advanced (2).
TAVILY_API_KEY = _env("TAVILY_API_KEY")
TAVILY_DEPTH = _env("TAVILY_DEPTH", default="basic")
TAVILY_MAX_RESULTS = _int("TAVILY_MAX_RESULTS", 5)
TAVILY_TIMEOUT = _num("TAVILY_TIMEOUT", 15)
# When neither the graph nor Wikipedia has a work's plot, the model may say what it remembers of it, clearly labelled
# unverified (low confidence, never cached). 0: such questions are declined instead.
PLOT_MEMORY_FALLBACK = _flag("PLOT_MEMORY_FALLBACK", True)
# Muse Spark is a reasoning model: by default it thinks at high effort, ~30 s for a small question. "low" or "minimal"
# cuts that to a few seconds (measured: 31 s -> 5 s / 3 s on one test call). Sent as `reasoning_effort` on every
# call when set; leave empty for models or providers that do not accept it.
META_REASONING_EFFORT = _env("META_REASONING_EFFORT")
LLM_TIMEOUT = _num("LLM_TIMEOUT", 90)   # a long prompt at high reasoning effort took 37 s, so 30 s timed out
LLM_RETRIES = _int("LLM_RETRIES", 3)
LLM_BREAKER_FAILURES = _int("LLM_BREAKER_FAILURES", 5)        # consecutive failures that open the breaker
LLM_BREAKER_COOLDOWN = _num("LLM_BREAKER_COOLDOWN", 60)

# LLM-proposed relation rules are enforced only after approval. Set a number (e.g. 0.95) to also
# auto-apply proposals at or above that confidence; leave empty to require manual approval.
_t = _env("RULE_AUTO_THRESHOLD")
RULE_AUTO_THRESHOLD = float(_t) if _t else None
MIN_TRIPLE_CONFIDENCE = _num("MIN_TRIPLE_CONFIDENCE", 0.6)
# Sources whose facts may be written without graph support; everything else 'unknown' goes to review.
TRUSTED_SOURCES = {s.strip() for s in _env("TRUSTED_SOURCES", default="seed").split(",") if s.strip()}

CLAIM_TTL_HOURS = _num("CLAIM_TTL_HOURS", 24)                  # model-verified claims expire after this
STALE_DAYS = _num("STALE_DAYS", 365)                           # audit flags facts not re-verified for longer
FRESH_DAYS = _num("FRESH_DAYS", 30)                            # questions about the present: older facts get a date note
STATE_MAX_ROWS = _int("STATE_MAX_ROWS", 5000)                  # cap on reasoning_states (least-hit pruned)
STATE_CACHE_MAX_AGE_DAYS = _num("STATE_CACHE_MAX_AGE_DAYS", 30)
# Chat turns (questions and answers, stored redacted) older than this are deleted at startup and by recheck;
# benchmark turns stay, the router learns from them. 0 keeps every turn.
TURNS_RETENTION_DAYS = _num("TURNS_RETENTION_DAYS", 90)
AUDIT_CACHE_SECONDS = _num("AUDIT_CACHE_SECONDS", 300)

# Token compression (engine/compression.py): trimmed prompts, answering from a similar question's verified
# facts, and adapting a similar verified calculation instead of re-solving it from scratch.
COMPRESSION = _flag("COMPRESSION", True)
COMPRESS_MIN_SIMILARITY = _num("COMPRESS_MIN_SIMILARITY", 0.6)

# Router: score = P(correct) - ROUTER_LAMBDA * P(hallucinated) - ABSTAIN_COST * P(abstained)
ROUTER_FROZEN = _flag("ROUTER_FROZEN")
ROUTER_LAMBDA = _num("ROUTER_LAMBDA", 1.0)
ABSTAIN_COST = _num("ABSTAIN_COST", 0.1)
SELF_SIGNAL_WEIGHT = _num("SELF_SIGNAL_WEIGHT", 0.0)           # the system's own confidence; excluded by default
USER_SIGNAL_WEIGHT = _num("USER_SIGNAL_WEIGHT", 1.0)

# Per-question budget
MAX_LLM_CALLS = _int("MAX_LLM_CALLS", 40)
MAX_GRAPH_CALLS = _int("MAX_GRAPH_CALLS", 400)
# One web search alone can cost 13-25k tokens (it reads pages), and a question with several claims makes several checks, so the
# old 60,000 stopped a normal question (a false premise about Einstein used 76k). 150,000 is still about $0.20 at the
# listed price; lower it to cap cost harder. The call limit above is unchanged.
MAX_TOKENS = _int("MAX_TOKENS", 150000)
CHECK_WORKERS = _int("CHECK_WORKERS", 6)   # model checks run at the same time (engine/parallel.py); 1 = one by one

# Global breaker: switch to verified-only mode when recent turns look unhealthy
BREAKER_WINDOW = _int("BREAKER_WINDOW", 20)
BREAKER_MIN_TURNS = _int("BREAKER_MIN_TURNS", 8)
BREAKER_REJECT_RATE = _num("BREAKER_REJECT_RATE", 0.6)
BREAKER_ERROR_RATE = _num("BREAKER_ERROR_RATE", 0.5)

# Safety mechanisms that use this system's verified claims (README "Safety beyond hallucination"):
INVARIANCE_CHECK = _flag("INVARIANCE_CHECK", True)       # flagged questions are re-answered without the instructions
ADVERSARIAL_ROUTING = _flag("ADVERSARIAL_ROUTING", True)  # learned normal-vs-verified-only policy for flagged questions
SOURCE_TRUST_MIN_FACTS = _int("SOURCE_TRUST_MIN_FACTS", 3)  # facts checked before a source's record counts
SOURCE_TRUST_FLOOR = _num("SOURCE_TRUST_FLOOR", 0.5)       # below this, an untrusted source's new facts go to review

# Set only by demo_server.py: the model is a scripted stand-in, and the UI must say so
SCRIPTED_DEMO = _flag("SCRIPTED_DEMO")

# Judge mode: read-only graph, frozen router, rate limits
JUDGE_MODE = _flag("JUDGE_MODE")
if JUDGE_MODE:
    ROUTER_FROZEN = True
ADMIN_TOKEN = _env("ADMIN_TOKEN")      # without it, admin writes are open only to requests from this machine
RATE_LIMIT_PER_MIN = _int("RATE_LIMIT_PER_MIN", 12 if JUDGE_MODE else 30)   # chat questions per IP; 0 = no limit
MAX_QUESTION_CHARS = _int("MAX_QUESTION_CHARS", 2000)
# Proxies in front of the app that append to X-Forwarded-For (1 on a typical host). The client IP is read that
# many entries from the right, because the left end of the header is whatever the client sent. 0 ignores it.
TRUSTED_PROXY_HOPS = _int("TRUSTED_PROXY_HOPS", 1)
# Pages that may send POST/DELETE requests besides the app's own origin (the Vite dev server by default)
ALLOWED_ORIGINS = {o.strip().rstrip("/") for o in _env(
    "ALLOWED_ORIGINS", default="http://localhost:5173,http://127.0.0.1:5173").split(",") if o.strip()}
DAILY_TOKEN_BUDGET = _int("DAILY_TOKEN_BUDGET", 2_000_000)
MAX_CONCURRENT = _int("MAX_CONCURRENT", 8)
