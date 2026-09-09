import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class ResearchDocumentationTest(unittest.TestCase):
    def test_readme_demo_runs_without_an_application(self):
        readme = (ROOT / "README.md").read_text()
        sample = re.search(r"python3 - <<'PY'\n(.*?)\nPY", readme, re.S).group(1)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "monitors").mkdir()
            subprocess.run([sys.executable, "-c", sample.replace("/tmp/nora-demo", directory)],
                           check=True, timeout=15)
            params = {"mode": "cycle", "state_dir": str(root / "state"),
                      "journal_dirs": str(root / "monitors"), "pack_dirs": [],
                      "evidence_journal": str(root / "experiments.jsonl")}
            result = subprocess.run([sys.executable, str(ROOT / "skills/research_agent/run.py")],
                                    input=json.dumps(params), text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["packs"], [])
            self.assertTrue(any(f["analysis"] == "ceiling_saturation" and f["sample_size"] == 48
                                for f in payload["investigated"]), payload)

    def test_research_service_has_independent_schedule_and_process_limit(self):
        service = (ROOT / "deploy/nora-research.service").read_text()
        timer = (ROOT / "deploy/nora-research.timer").read_text()
        self.assertIn("Type=oneshot", service)
        self.assertIn("TimeoutStartSec=120", service)
        self.assertIn("KillMode=control-group", service)
        self.assertIn("--pack-dirs=/opt/nora/packs", service)
        self.assertIn("OnUnitInactiveSec=15min", timer)
        for dependency in ("goidanich", "supabase", "telegram", "vineyard"):
            self.assertNotIn(dependency, service.lower())


if __name__ == "__main__":
    unittest.main()
