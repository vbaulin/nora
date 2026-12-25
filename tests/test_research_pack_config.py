import datetime as dt
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("vineyard_pack_config", ROOT / "skills/proactive_field_agent/pack.py")
PACK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PACK)

SKILL = ROOT / "skills/research_agent"
sys.path.insert(0, str(SKILL))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ENGINE = sys.modules.get("engine") or load("engine", SKILL / "engine.py")
ANALYSES = sys.modules.get("analyses") or load("analyses", SKILL / "analyses.py")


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

    def history(self, fields, stations=()):
        with sqlite3.connect(self.repo / "season_history.db") as connection:
            connection.execute(
                "CREATE TABLE history_entities(entity_id TEXT, kind TEXT, label TEXT, station TEXT, "
                "station_name TEXT, group_key TEXT, latitude REAL, longitude REAL, distance_km REAL, "
                "updated_at TEXT)"
            )
            for entity_id, station in fields:
                connection.execute(
                    "INSERT INTO history_entities VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (entity_id, "field", entity_id, station, station, f"{station}|04-01|09-30",
                     None, None, 0.0, "now"),
                )
            for code, label in stations:
                connection.execute(
                    "INSERT INTO history_entities VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (f"station:{code}", "comparison_station", label, code, label,
                     f"{code}|04-01|09-30", None, None, 24.5, "now"),
                )

    def test_fields_sharing_a_station_are_studied_once_against_periods_and_sites(self):
        (self.repo / "agent_config.yaml").write_text(json.dumps({"fields": [
            {"id": "n1", "name": "N1", "station_code": "W4"},
            {"id": "n2", "name": "N2", "station_code": "W4"},
        ]}))
        self.history([("n1", "W4"), ("n2", "W4")], [("D9", "el Vendrell")])
        questions = [
            q for q in PACK.declare_questions(self.context)
            if q["analysis"] in {"period_comparison", "explain_difference", "daily_completeness"}
        ]
        self.assertEqual({q["subject"] for q in questions}, {"vineyard:n1"})
        self.assertFalse([q for q in PACK.declare_questions(self.context)
                          if q["analysis"] == "baseline_deviation"])
        comparisons = {q["params"]["comparison"] for q in questions
                       if q["analysis"] == "explain_difference"}
        self.assertEqual(comparisons, {"sites", "seasons", "record_vs_archive"})
        windows = {q["params"].get("window") for q in questions
                   if q["analysis"] == "period_comparison"}
        self.assertEqual(windows, {None, "month", "season_to_date:04-01"})
        self.assertTrue(all(q["params"]["recurring"] for q in questions))
        record = next(q for q in questions if q["params"].get("comparison") == "record_vs_archive")
        self.assertEqual(record["params"]["option_causes"], ["incomplete_record"])
        self.assertEqual(record["params"]["sides"][0]["coverage"]["mode"], "readings")
        stations = {q["params"]["entity"] for q in questions
                    if q["analysis"] == "period_comparison" and q["params"].get("entity")}
        self.assertIn("station:D9", stations)
        self.assertEqual(record["params"]["entities"], ["n1", "n2"])

    def test_differences_are_broken_down_by_month_and_explained_by_replay(self):
        (self.repo / "agent_config.yaml").write_text(json.dumps({"fields": [
            {"id": "n1", "name": "N1", "station_code": "W4"},
        ]}))
        self.history([("n1", "W4")], [("D9", "el Vendrell")])
        questions = [q for q in PACK.declare_questions(self.context)
                     if q["analysis"] == "explain_difference"]
        powdery = {q["params"]["comparison"]: q["params"] for q in questions
                   if q["params"]["study"] == "powdery_mildew"}
        sites = powdery["sites"]
        self.assertEqual(sites["breakdown"], "month")
        own, other = sites["sides"]
        self.assertNotIn("counterfactuals", own)
        # The station is replayed with this field's conditions, one at a time.
        self.assertEqual(
            set(other["counterfactuals"]),
            {"self", "all", "favourable_hours", "hot_stress", "ascospore"},
        )
        replay = other["counterfactuals"]["favourable_hours"]
        self.assertEqual(replay["table"], "daily_counterfactual_history")
        self.assertEqual(
            replay["where_values"],
            ["sites", "D9|04-01|09-30", "W4|04-01|09-30", "powdery_mildew", "favourable_hours"],
        )
        self.assertNotIn("replay", sites["drivers"][0])
        seasons = powdery["seasons"]
        self.assertEqual(seasons["breakdown"], "month")
        this, last = seasons["sides"]
        self.assertEqual((this["window"], last["window"]), ("season_to_date:04-01",) * 2)
        self.assertEqual(last["shift_years"], -1)
        self.assertEqual(last["name"], "n1@previous_year")
        self.assertEqual(last["counterfactuals"]["self"]["where_values"][:3],
                         ["seasons", "W4|04-01|09-30", "W4|04-01|09-30"])
        # A treatment resets the board's index but not the weather-only replay.
        event = powdery["record_vs_archive"]["known_events"][0]
        self.assertEqual(event["name"], "treatment")
        self.assertEqual(event["source"]["where_values"], ["n1", "treatment"])
        downy = next(q["params"] for q in questions
                     if q["params"]["study"] == "downy_mildew"
                     and q["params"]["comparison"] == "sites")
        self.assertEqual(
            set(downy["sides"][1]["counterfactuals"]), {"self", "all", "moisture", "temperature"},
        )

    def test_model_tables_are_declared_modelled_and_weather_only_drives(self):
        (self.repo / "agent_config.yaml").write_text(json.dumps({"fields": [{"id": "f"}]}))
        catalogue = PACK.catalog_sources(self.context)[0]
        metadata = catalogue["table_metadata"]
        self.assertEqual(metadata["goidanich_daily"]["provenance"], "modelled")
        self.assertEqual(metadata["weather_forecast_daily"]["provenance"], "forecast")
        self.assertEqual(metadata["meteo_raw"]["role"], "driver")
        self.assertEqual(metadata["farmer_feedback"]["role"], "response")
        self.assertIn("sync_state", catalogue["exclude_tables"])

    def test_the_boards_own_bookkeeping_is_not_studied_as_a_measurement(self):
        """Which weather days were re-checked is not something that happens in a vineyard."""
        (self.repo / "agent_config.yaml").write_text(json.dumps({"fields": [{"id": "f"}]}))
        start = dt.date(2026, 6, 1)
        with sqlite3.connect(self.repo / "goidanich.db") as connection:
            connection.execute(
                "CREATE TABLE meteo_raw(codi_estacio TEXT, codi_variable INTEGER, "
                "data_lectura TEXT, valor_lectura REAL)"
            )
            connection.execute(
                "CREATE TABLE weather_validation(station TEXT, day TEXT, checked_at TEXT, "
                "corrected INTEGER, PRIMARY KEY(station, day))"
            )
            # A table a later version adds, which nobody has classified yet.
            connection.execute(
                "CREATE TABLE upload_queue(station TEXT, day TEXT, waiting INTEGER, "
                "PRIMARY KEY(station, day))"
            )
            for offset in range(60):
                day = (start + dt.timedelta(days=offset)).isoformat()
                connection.execute(
                    "INSERT INTO meteo_raw VALUES('W4', 32, ?, ?)",
                    (f"{day}T12:00:00", 18.0 + offset % 9),
                )
                connection.execute(
                    "INSERT INTO weather_validation VALUES('W4', ?, '2026-12-24T18:00:00', ?)",
                    (day, offset % 7),
                )
                connection.execute(
                    "INSERT INTO upload_queue VALUES('W4', ?, ?)", (day, offset % 5),
                )
        catalogue = dict(PACK.catalog_sources(self.context)[0], cache=False)
        tables = {item["source"]["table"] for item in ANALYSES.discover_sqlite_series(catalogue)}
        self.assertEqual(tables, {"meteo_raw"})
        self.assertIn("weather_validation", PACK.NON_MEASUREMENT_TABLES)

    def test_absent_application_declares_no_questions(self):
        self.assertEqual(PACK.declare_questions({"params_in": {"repo_path": str(self.repo / "absent")}}), [])


if __name__ == "__main__":
    unittest.main()
