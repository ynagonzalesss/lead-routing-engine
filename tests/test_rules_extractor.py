"""The zero-cost demo extractor must produce grounded, schema-valid signals."""

import json
from pathlib import Path

import jsonschema

from lead_engine.config import Settings
from lead_engine.dedup import InMemoryDedupStore
from lead_engine.eval import _row_to_lead, load_eval_rows
from lead_engine.grounding import check_grounding
from lead_engine.pipeline import PipelineDeps, run_lead
from lead_engine.rules_extractor import RulesExtractor, extract_signals
from lead_engine.sanitize import build_user_content, clean_text
from lead_engine.signals import Signals

SCHEMA = json.loads((Path(__file__).parents[1] / "schemas" / "lead_enrichment_v2.json").read_text())["schema"]


def test_every_eval_lead_is_schema_valid_and_quotes_are_verbatim():
    for row in load_eval_rows():
        msg, enr = clean_text(row["message"]), clean_text(row["enrichment_text"])
        data = extract_signals(build_user_content({"message": msg, "enrichment_text": enr}))
        jsonschema.validate(data, SCHEMA)
        problems = check_grounding(Signals.from_dict(data), f"{msg}\n{enr}")
        assert not [p for p in problems if p.startswith("quote_not_in_input")], (row["lead_id"], problems)


def test_rules_extractor_matches_expected_routes():
    deps = PipelineDeps(llm=RulesExtractor(), schema={}, system_prompt="",
                        settings=Settings(), dedup_store=InMemoryDedupStore())
    rows = load_eval_rows()
    hits = sum(run_lead(_row_to_lead(r), deps).route.value == r["expected_route"] for r in rows)
    assert hits >= 38, hits
