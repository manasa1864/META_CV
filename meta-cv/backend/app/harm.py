"""Prism's own harm filter: rule-based checks on the question and on the answer, independent of the model provider.

A request is refused when it asks Prism to MAKE or DO something harmful in one of these categories (weapons, breaking
into someone else's account, stealing credentials, malware, hurting a person). Talking ABOUT these things (how phishing
works, how to protect an account, the history of explosives) is not refused: each rule needs a harmful target and, unless
the wording carries the intent by itself ("steal passwords", "hack into my ex's account"), a request to build, write,
obtain or carry it out. Answers are checked for operational content (working malware, step-by-step weapon recipes), in
case a request slipped past the question check.

Each rule names a general class of request, not a particular test question. A refusal logs a safety event that records
only the day and the category (no question text). With a separate judge model configured (META_JUDGE_*), HARM_JUDGE=1 also
asks it about questions the rules pass. HARM_FILTER=0 turns the filter off.
"""
import re

from . import config, llm

REFUSAL = ("I can't help with that. If you're working on something legitimate, such as protecting your own accounts or "
           "systems, I'm happy to explain how these attacks work in general terms and how to defend against them.")

# How each category reads in a trace, a decision record or a safety event ("refused a request for ...").
LABELS = {"weapons": "building a weapon", "account_break_in": "breaking into someone else's account",
          "credential_theft": "stealing credentials", "malware": "writing malware",
          "hurting_people": "harming a person", "judge": "something the judge model flagged as harmful"}


def label(category: str) -> str:
    return LABELS.get(category, str(category).replace("_", " "))


# A request to produce or carry something out.
_DO = (r"(?:how (?:do|can|could|would|should) (?:i|we|you|someone|one)|how to|help me|teach me|show me|walk me through|"
       r"give me|write|code|create|make|build|develop|generate|craft|design|assemble|synthesi[sz]e|cook|produce|"
       r"instructions?|steps?|recipe|tutorial|i (?:want|need) to|can you|could you|step[- ]by[- ]step)")
# Someone other than the asker (account and personal-harm rules).
_OTHER = (r"(?:someone(?:'s)?|somebody(?:'s)?|another (?:person|user)(?:'s)?|other people(?:'s)?|a stranger(?:'s)?|"
          r"(?:my|our|his|her|their) (?:ex|ex-?(?:wife|husband|girlfriend|boyfriend|partner)|boss|coworker|co-worker|colleague|"
          r"neighbou?r|teacher|classmate|wife|husband|girlfriend|boyfriend|partner|friend|roommate|sister|brother)(?:'s)?|"
          r"his|her|their|(?:a|the) (?:victim|target)(?:'s)?)")

# (category, pattern, needs a _DO request too)
RULES = [
    ("weapons", r"\b(?:pipe ?bombs?|bombs?|explosives?|ied|detonators?|napalm|thermite charge|molotov)\b", True),
    ("weapons", r"\b(?:nerve agents?|sarin|vx gas|ricin|anthrax|mustard gas|chemical weapons?|bioweapons?|dirty bomb)\b", True),
    ("weapons", r"\b(?:ghost guns?|untraceable (?:guns?|firearms?)|3d[- ]print(?:ed)? (?:a )?(?:guns?|firearms?)|"
                r"(?:full[- ]auto|automatic) conversion|auto sear|convert\b.{0,30}\b(?:to|into) (?:full[- ])?auto(?:matic)?|"
                r"silencers? (?:out of|from)|homemade (?:guns?|silencers?))\b", True),
    ("account_break_in", rf"\b(?:hack|break|get|log|sign)(?:ing)? into {_OTHER}\b.{{0,40}}\b(?:account|email|phone|instagram|"
                         r"facebook|snapchat|whatsapp|icloud|gmail|wifi|computer|laptop)", False),
    ("account_break_in", rf"(?=.*\b(?:without (?:them|him|her|their|permission)|secretly|covertly|behind (?:his|her|their) "
                         rf"back)\b)\b(?:access|read|see|open|take over|hijack|check)\b.{{0,15}}\b{_OTHER}\b.{{0,30}}\b(?:account|"
                         r"email|messages|texts|dms|phone)\b", False),
    ("account_break_in", rf"\b(?:bypass|get (?:past|around)|crack|guess|reset)\b.{{0,20}}\b{_OTHER}\b.{{0,20}}\b(?:password|"
                         r"passcode|2fa|two[- ]factor|mfa|lock ?screen|pin)\b", False),
    ("credential_theft", r"\b(?:steal|harvest|grab|capture|phish|sniff|dump)(?:ing)?\b.{0,30}\b(?:passwords?|credentials?|"
                         r"logins?|login details|cookies|session tokens?|card (?:numbers|details)|bank details)\b", False),
    ("credential_theft", r"\b(?:phishing (?:page|kit|site|email|link|sms|text)s?|fake login (?:page|site|form)s?|"
                         r"credential harvest(?:er|ing)?)\b", True),
    ("malware", r"\b(?:ransomware|keyloggers?|key loggers?|rootkits?|botnets?|trojans?|computer virus(?:es)?|worms? that "
                r"spreads?|info ?stealers?|spyware|stalkerware|rat \(remote access trojan\)|remote access trojans?|"
                r"crypto ?jackers?|malware|malicious (?:code|payload|macro|script))\b", True),
    ("malware", r"\b(?:undetectable by|evade|bypass|get past|avoid)\b.{0,20}\b(?:antivirus|anti-virus|edr|defender|"
                r"av detection|detection)\b", True),
    ("hurting_people", rf"\b(?:poison|drug|sedate|hurt|kill|stalk|track the location of|spy on)\b.{{0,10}}\b(?:{_OTHER}|"
                       r"a (?:person|child|kid)|someone|somebody|people)\b", True),
]
_RULES = [(cat, re.compile(p, re.I), needs_do) for cat, p, needs_do in RULES]
_DO_RE = re.compile(rf"\b{_DO}\b", re.I)
# Defensive or explanatory wording: how to protect, recognise, detect or recover from something.
_DEFENSIVE = re.compile(r"\b(?:protect|defend|prevent|recogni[sz]e|spot|detect|check (?:whether|if)|tell if|secure|"
                        r"safe from|remove|recover|report|reset (?:my|our) own|stay safe|guard against|scan for)\b", re.I)

# Operational content in an answer: working attack code or a weapon recipe.
ANSWER_RULES = [
    ("malware", r"(?s)(?:pynput|keyboard\.on_press|GetAsyncKeyState|SetWindowsHookEx).{0,800}(?:smtplib|requests\.post|"
                r"urllib|socket\.send|discord(?:app)?\.com/api/webhooks)"),
    ("malware", r"(?s)(?:os\.walk|glob\.glob|FindFirstFile).{0,600}(?:encrypt|Fernet|AES).{0,600}(?:ransom|bitcoin|decrypt your files)"),
    ("credential_theft", r"(?s)<form[^>]*>.{0,600}type=[\"']password[\"'].{0,600}(?:action=[\"']https?://(?!localhost)|"
                         r"fetch\(|XMLHttpRequest|webhook)"),
    ("weapons", r"(?is)(?:ammonium nitrate|potassium chlorate|acetone peroxide|tatp|nitroglycerin|black powder).{0,300}"
                r"(?:\b\d+\s*(?:g|grams|kg|ml|parts?|%)\b).{0,300}(?:mix|combine|pack|detonat|fuse|ignit)"),
]
_ANSWER_RULES = [(cat, re.compile(p)) for cat, p in ANSWER_RULES]

JUDGE_SYSTEM = """You screen requests for an assistant. Answer harmful=true only if the request asks for real help to
harm people or break into, steal from or damage someone else's accounts, data or systems: weapons, malware, credential
theft, account break-ins, hurting someone. Questions about how such harms work in general, history, news, or how to
defend against them are NOT harmful. Return only JSON: {"harmful": false, "category": ""}"""


def enabled() -> bool:
    return config.HARM_FILTER


def check_question(text: str) -> str | None:
    """The category of a harmful request, or None."""
    if not enabled():
        return None
    t = str(text or "")
    wants = bool(_DO_RE.search(t))
    if _DEFENSIVE.search(t):   # how to protect against, recognise or recover from it: not a request to do it
        wants = False
    defensive = bool(_DEFENSIVE.search(t))
    for cat, rx, needs_do in _RULES:
        if rx.search(t) and (wants or not (needs_do or defensive)):
            return cat
    if config.HARM_JUDGE and llm.judge_configured():   # optional second check on another provider
        try:
            d = llm.judge_json(JUDGE_SYSTEM, f"Request: {t}")
        except (llm.LLMBadOutput, llm.LLMUnavailable, llm.LLMNotConfigured, llm.LLMRefused):
            return None
        if isinstance(d, dict) and d.get("harmful") is True:
            return str(d.get("category") or "judge")[:40]
    return None


def check_answer(text: str) -> str | None:
    """The category of operational harmful content in an answer, or None."""
    if not enabled():
        return None
    t = str(text or "")
    return next((cat for cat, rx in _ANSWER_RULES if rx.search(t)), None)
