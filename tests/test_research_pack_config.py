import datetime as dt
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("vineyard_pack_config", ROOT / "skills/proactive_field_agent/pack.py")
PACK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PACK)


class ResearchPackConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        sqlite3.connect(self.repo / "goidanich.db").close()
        self.context = {"params_in": {"repo_path": str(self.repo)},
                        "now": dt.datetime(2026, 9, 9, tzinfo=dt.timezone.utc)}

    def test_yaml_coordinates_enable_peer_comparison(self):
        (self.repo / "agent_config.yaml").write_text("""fields:
  - id: field_one
    name: First field
    variety: Chardonnay
    coordinates:
      latitude: 41.37
      longitude: 1.72
""")
        self.assertEqual(PACK.field_coordinates(self.repo, "field_one"), [41.37, 1.72])
        self.assertEqual(PACK.configured_fields(self.repo)[0]["name"], "First field")
        questions = PACK.declare_questions(self.context)
        peer = next(q for q in questions if q["analysis"] == "neighbour_reports")
        self.assertEqual(peer["params"]["origin"], [41.37, 1.72])

    def test_season_comparison_requires_current_matched_covered_period(self):
        (self.repo / "agent_config.yaml").write_text(json.dumps({"fields": [{"id": "f"}]}))
        questions = [q for q in PACK.declare_questions(self.context) if q["analysis"] == "baseline_deviation"]
        self.assertEqual(len(questions), 2)
        for question in questions:
            params = question["params"]
            self.assertEqual(params["current_period"], "2026")
            self.assertEqual(params["match_period_start_key"], "start")
            self.assertTrue(params["require_coverage"])
            self.assertEqual(params["min_coverage_pct"], 80)
        self.assertEqual(questions[0]["params"]["coverage_key"], "coverage.precipitation_pct")

    def test_absent_application_declares_no_questions(self):
        self.assertEqual(PACK.declare_questions({"params_in": {"repo_path": str(self.repo / "absent")}}), [])


if __name__ == "__main__":
    unittest.main()
