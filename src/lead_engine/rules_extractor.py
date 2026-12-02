"""Zero-cost, deterministic stand-in for the LLM extraction step.

Implements the same `LLMClient.extract` contract as the OpenAI client, so the rest
of the pipeline (grounding, scoring, routing, owners) runs unchanged. Every signal
it returns is backed by a verbatim quote copied from the submission, which means it
passes the same grounding check the LLM has to pass.

Used by the public demo (no API key, no per-lead cost) and as the automatic
fallback when the LLM is unavailable, so a lead is never stuck waiting.
"""

from __future__ import annotations

import html
import re
import time
from typing import Any

from .llm import LLMResult
from .sanitize import detect_injection

_FIELD = re.compile(r'<field name="([a-z_]+)">(.*?)</field>', re.S)

INDUSTRY_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("fintech", re.compile(r"\b(fintech|payments?|payment infrastructure|lending|neobank|banking|insurtech|payroll)\b", re.I)),
    ("digital_agency", re.compile(r"\b(digital (marketing )?agency|marketing agency|creative agency|agency)\b", re.I)),
    ("b2b_saas", re.compile(r"\b(b2b saas|saas|software company|software platform|software for|platform for|subscription software|workflow automation software)\b", re.I)),
    ("other", re.compile(r"\b(cafe|coffee shop|restaurant|bakery|retail store|conglomerate|manufactur\w*|construction|clinic|salon|nonprofit|school|industrial)\b", re.I)),
]

SIZE_RE = re.compile(r"\b(\d{1,3}(?:,\d{3})*|\d+)\s*(?:\+\s*)?(?:-\s*)?(?:person|people|employees|staff|reps|headcount|ftes?)\b", re.I)

PAIN_RULES: dict[str, re.Pattern[str]] = {
    "manual_workflows": re.compile(r"\b(drowning in \w+|manual(ly)?\w*|copy(ing)? (data|leads)|spreadsheets?|by hand|data entry|copy-paste)\b[^.]{0,60}", re.I),
    "scaling_sales_ops": re.compile(r"\b(scal(e|ing)|grow(ing)? (our|the) (sales|team)|hiring \w+ reps|doubl(e|ing) the team|sales ops)\b[^.]{0,50}", re.I),
    "data_silos": re.compile(r"\b(data silos?|silo(ed|s)|disconnected tools|don'?t talk to each other|out of sync|between our marketing and sales)\b[^.]{0,40}", re.I),
    "slow_lead_response": re.compile(r"\b(slow (follow[- ]?up|response)|losing deals|leads? (go|going) cold|response times?|follow[- ]up)\b[^.]{0,40}", re.I),
}

URGENCY_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("high", re.compile(r"\b(urgent\w*|asap|immediately|this (week|month|quarter)|next month|before (our|the) [^.]{0,30}(kickoff|year end|launch|deadline)|budget (is )?approved|rfp|need this (live|running|done)|before next \w+|fiscal year end)\b[^.]{0,40}", re.I)),
    ("low", re.compile(r"\b(just (curious|looking|browsing)|curious|exploring options|still exploring|no (hard )?deadline|no rush|maybe next year|not (a )?priority)\b[^.]{0,30}", re.I)),
    ("medium", re.compile(r"\b(soon|this year|next quarter|q[1-4]|in the coming months|evaluating|planning to)\b[^.]{0,40}", re.I)),
]

TIMELINE_RE = re.compile(r"\b(evaluating (vendors|tools|options)|comparing (tools|vendors)|actively (comparing|evaluating)[^.]{0,30}|rfp[^.]{0,30}|vendor selection|q[1-4] rollout|before (our|the) [^.]{0,30}(kickoff|year end|launch)|need this (live|running|done)[^.]{0,30}|budget (is )?approved[^.]{0,30})", re.I)

KEYBOARD_MASH = re.compile(r"\b\w*(asdf|qwer|zxcv|hjkl|uiop)\w*\b", re.I)
SPAM_RE = re.compile(r"\b(seo services|backlinks?|buy now|casino|crypto (signals|investment)|viagra|lorem ipsum|guest post|click here|make money)\b", re.I)


def _fields(user_content: str) -> dict[str, str]:
    return {k: html.unescape(v) for k, v in _FIELD.findall(user_content)}


def _quote(m: re.Match[str]) -> str:
    """Return the match extended to a whole-word boundary, so the quote is a clean,
    verbatim span of the source (the grounding check compares whole words)."""
    src, end = m.string, m.end()
    while end < len(src) and src[end].isalnum():
        end += 1
    q = src[m.start():end]
    for stop in (" and ", " but ", " — ", " - ", ", "):
        i = q.find(stop, 12)
        if i != -1:
            q = q[:i]
    return q.strip().rstrip(",;:—-– ")


def _size_band(n: int) -> str:
    if n < 20:
        return "1-19"
    if n < 100:
        return "20-99"
    if n <= 500:
        return "100-500"
    return "501+"


def _is_garbage(msg: str, enr: str) -> bool:
    text = f"{msg} {enr}".strip()
    if not text:
        return False  # empty is "minimal input", not garbage: let it nurture
    if SPAM_RE.search(text) or KEYBOARD_MASH.search(text):
        return True
    letters = sum(ch.isalpha() for ch in text)
    if not text or letters < 8:
        return True
    words = re.findall(r"[A-Za-z]{2,}", text)
    vowelless = [w for w in words if not re.search(r"[aeiouy]", w, re.I)]
    return len(words) >= 3 and len(vowelless) / len(words) > 0.5


def extract_signals(user_content: str) -> dict[str, Any]:
    f = _fields(user_content)
    msg, enr = f.get("message", ""), f.get("enrichment_text", "")
    text = f"{msg}\n{enr}"
    evidence: list[dict[str, str]] = []

    industry = "unknown"
    for name, pat in INDUSTRY_RULES:
        m = pat.search(text)
        if m:
            industry = name
            evidence.append({"signal": "industry", "quote": _quote(m)})
            break

    size = "unknown"
    m = SIZE_RE.search(text)
    if m:
        size = _size_band(int(m.group(1).replace(",", "")))
        evidence.append({"signal": "company_size", "quote": _quote(m)})

    tags: list[str] = []
    pains: list[str] = []
    for tag, pat in PAIN_RULES.items():
        m = pat.search(text)
        if m:
            tags.append(tag)
            q = _quote(m)
            pains.append(q)
            evidence.append({"signal": "pain_point", "quote": q})

    urgency = "unknown"
    for level, pat in URGENCY_RULES:
        m = pat.search(text)
        if m:
            urgency = level
            if level in ("high", "medium"):
                evidence.append({"signal": "urgency", "quote": _quote(m)})
            break

    tm = TIMELINE_RE.search(text)
    has_timeline = bool(tm)
    if tm:
        evidence.append({"signal": "timeline", "quote": _quote(tm)})

    known = sum(x != "unknown" for x in (industry, size))
    confidence = "high" if known == 2 else "medium" if known == 1 else "low"
    garbage = _is_garbage(msg, enr)
    injection = bool(detect_injection(text))

    lead_pain = {
        "manual_workflows": "cut the hours reps spend on manual data entry",
        "scaling_sales_ops": "scale sales ops without adding headcount",
        "data_silos": "connect marketing and sales data in one flow",
        "slow_lead_response": "respond to every lead in minutes, not days",
    }
    pitch = lead_pain[tags[0]] if tags else "share a short overview and qualify needs on a call"

    return {
        "company_name": f.get("company_name", "") or "",
        "industry": industry,
        "company_size_band": size,
        "pain_point_tags": tags,
        "key_pain_points": pains[:3],
        "urgency": urgency,
        "has_evaluation_timeline": has_timeline,
        "evidence": evidence,
        "confidence": confidence,
        "prompt_injection_detected": injection,
        "is_spam_or_garbage": garbage,
        "recommended_pitch": pitch[:1].upper() + pitch[1:],
        "data_quality_notes": "rule-based extraction (demo mode)",
    }


class RulesExtractor:
    """Drop-in LLMClient. No network, no key, no cost."""

    model = "rules-v1"

    def extract(self, *, system_prompt: str, user_content: str, schema: dict[str, Any]) -> LLMResult:
        t0 = time.perf_counter()
        data = extract_signals(user_content)
        return LLMResult(data=data, latency_ms=(time.perf_counter() - t0) * 1000,
                         input_tokens=0, output_tokens=0, model=self.model)
