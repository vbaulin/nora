import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote, urlparse
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]


class ResearchDocumentationTest(unittest.TestCase):
    def test_readme_shows_current_hardware_before_setup_example(self):
        readme = (ROOT / "README.md").read_text()
        introduction = readme.split("## Try the Research Engine", 1)[0]
        self.assertIn('src="assets/readme/licheerv-nano.jpg"', introduction)
        self.assertIn("current hardware implementation", introduction)
        self.assertIn("**LicheeRV Nano (SG2002, 256 MB RAM)**", introduction)
        self.assertTrue((ROOT / "assets/readme/licheerv-nano.jpg").is_file())

    def test_readme_links_and_diagram_sources_resolve(self):
        readme = (ROOT / "README.md").read_text()
        targets = re.findall(r"\[[^\]]*\]\(([^\s)]+)\)", readme)
        targets += re.findall(r'(?:href|src|srcset)="([^"]+)"', readme)
        for target in targets:
            parsed = urlparse(target)
            if parsed.scheme or parsed.netloc or not parsed.path:
                continue
            path = (ROOT / unquote(parsed.path)).resolve()
            with self.subTest(target=target):
                self.assertTrue(path.exists(), target)
                if path.suffix == ".svg":
                    root = ET.parse(path).getroot()
                    self.assertIn("viewBox", root.attrib)
                    self.assertIsNotNone(root.find("{http://www.w3.org/2000/svg}title"))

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
