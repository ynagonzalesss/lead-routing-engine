"""Vercel serverless entry point for the Triagely demo.

GET  /api/triage                -> run the 40-lead eval set, return traces
POST /api/triage {"lead": {...}} -> run one custom lead
POST /api/triage {"rubric": {...}} -> re-run the eval set under a tuned rubric

Runs the real lead_engine pipeline with the zero-cost RulesExtractor in the LLM
slot. No API keys, no network calls, no per-lead cost.
"""

from __future__ import annotations

import hashlib
import json
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from lead_engine import scoring  # noqa: E402
from lead_engine.config import Settings  # noqa: E402
from lead_engine.dedup import InMemoryDedupStore  # noqa: E402
from lead_engine.domain import EmailClass, normalize_website, parse_email  # noqa: E402
from lead_engine.eval import load_eval_rows  # noqa: E402
from lead_engine.grounding import check_grounding  # noqa: E402
from lead_engine.models import Lead, Route  # noqa: E402
from lead_engine.owners import OwnerAssigner  # noqa: E402
from lead_engine.pipeline import PipelineDeps, run_lead  # noqa: E402
from lead_engine.rules_extractor import extract_signals, RulesExtractor  # noqa: E402
from lead_engine.sanitize import build_user_content, clean_text, detect_injection  # noqa: E402

OWNERS = ROOT / "config" / "owners.example.json"
MAX_BODY = 20_000
LEAD_FIELDS = ("email", "name", "company_name", "website", "job_title", "message", "enrichment_text")
EXPLAINED_MISSES = {
    "L029": "Urgency appears after the 2,000-character safety limit, so it is trimmed by design.",
    "L039": "Same person as L001. With dedup switched on it is correctly caught as a duplicate.",
}


@contextmanager
def tuned_rubric(rubric: dict | None):
    """Temporarily override rubric weights for one request, then restore them."""
    saved = {k: dict(getattr(scoring, k)) for k in ("INDUSTRY_POINTS", "SIZE_POINTS", "URGENCY_POINTS")}
    saved_scalars = {k: getattr(scoring, k) for k in ("TIMELINE_POINTS", "PAIN_POINTS_MAX")}
    try:
        if rubric:
            for key, table in (("industry", "INDUSTRY_POINTS"), ("size", "SIZE_POINTS"), ("urgency", "URGENCY_POINTS")):
                for k, v in (rubric.get(key) or {}).items():
                    if k in getattr(scoring, table):
                        getattr(scoring, table)[k] = max(0, min(5, int(v)))
            if "timeline" in rubric:
                scoring.TIMELINE_POINTS = max(0, min(5, int(rubric["timeline"])))
            if "pain_max" in rubric:
                scoring.PAIN_POINTS_MAX = max(0, min(5, int(rubric["pain_max"])))
        yield
    finally:
        for k, v in saved.items():
            getattr(scoring, k).clear()
            getattr(scoring, k).update(v)
        for k, v in saved_scalars.items():
            setattr(scoring, k, v)


def trace(lead: Lead, deps: PipelineDeps) -> dict:
    """Run the real pipeline, plus the stage-by-stage detail the UI animates."""
    settings = deps.settings
    parsed = parse_email(lead.email)
    msg = clean_text(lead.message, settings.max_input_chars)
    enr = clean_text(lead.enrichment_text, settings.max_input_chars)
    flags = detect_injection(msg) + detect_injection(enr)
    decision = run_lead(lead, deps)

    preflight = parsed.email_class in (EmailClass.INVALID, EmailClass.DISPOSABLE)
    dup = decision.route is Route.DUPLICATE
    sig = grounding = None
    if not preflight and not dup:
        content = build_user_content({
            "name": lead.name, "company_name": lead.company_name, "job_title": lead.job_title,
            "email_domain": parsed.registered_domain, "website_domain": normalize_website(lead.website),
            "message": msg, "enrichment_text": enr,
        })
        sig = extract_signals(content)
        from lead_engine.signals import Signals
        grounding = check_grounding(Signals.from_dict(sig), f"{msg}\n{enr}")

    return {
        "lead": {k: getattr(lead, k) for k in ("lead_id",) + LEAD_FIELDS},
        "clean": {"message": msg, "enrichment_text": enr, "truncated": len(lead.message or "") > settings.max_input_chars},
        "email": {"class": parsed.email_class.value, "domain": parsed.registered_domain, "host": parsed.host},
        "injection_flags": flags,
        "duplicate": dup,
        "preflight_stop": preflight,
        "signals": sig,
        "grounding_problems": grounding,
        "decision": {
            "route": decision.route.value, "score": decision.score, "raw_score": decision.raw_score,
            "segment": decision.segment.value, "owner": decision.owner, "reason": decision.reason,
            "breakdown": decision.breakdown, "caps": decision.caps_applied, "flags": decision.flags,
            "pitch": decision.pitch, "latency_ms": round(decision.latency_ms or 0, 3),
        },
    }


def make_deps(threshold: int = 7) -> PipelineDeps:
    return PipelineDeps(
        llm=RulesExtractor(), schema={}, system_prompt="",
        settings=Settings(priority_threshold=threshold),
        dedup_store=InMemoryDedupStore(),
        owner_assigner=OwnerAssigner.from_file(OWNERS),
    )


def run_eval(rubric: dict | None = None) -> dict:
    threshold = int((rubric or {}).get("threshold", 7))
    threshold = max(1, min(10, threshold))
    deps = make_deps(threshold)
    out, correct = [], 0
    with tuned_rubric(rubric):
        for row in load_eval_rows():
            lead = Lead(lead_id=row["lead_id"], **{k: row.get(k, "") for k in LEAD_FIELDS})
            t = trace(lead, deps)
            expected = row["expected_route"].strip()
            match = t["decision"]["route"] == expected
            correct += match
            t["expected"] = {"route": expected, "category": row["category"], "notes": row["notes"],
                             "match": match, "explained": EXPLAINED_MISSES.get(row["lead_id"])}
            out.append(t)
    return {"leads": out, "correct": correct, "total": len(out), "threshold": threshold}


def run_one(data: dict) -> dict:
    fields = {k: str(data.get(k, ""))[:4000] for k in LEAD_FIELDS}
    # Stable id per email, so the same person is always routed to the same owner.
    key = fields["email"].strip().lower() or fields["name"].strip().lower()
    lead_id = "C-" + hashlib.sha256(key.encode()).hexdigest()[:8] if key else "CUSTOM"
    lead = Lead(lead_id=lead_id, **fields)
    return trace(lead, make_deps())


class handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self._send(200, run_eval())

    def do_POST(self) -> None:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                return self._send(413, {"error": "payload too large"})
            data = json.loads(self.rfile.read(n) or b"{}")
            if "lead" in data:
                return self._send(200, run_one(data["lead"] or {}))
            return self._send(200, run_eval(data.get("rubric")))
        except (ValueError, TypeError) as exc:
            self._send(400, {"error": f"bad request: {exc}"})
