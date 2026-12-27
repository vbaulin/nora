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

FENCE_OPEN = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
HTML_ATTR = re.compile(
    r'''(?P<attr>href|srcset|src)\s*=\s*(?:"(?P<double>[^"]*)"|'(?P<single>[^']*)')'''
)
REFERENCE_DEF = re.compile(r"^\s*\[[^\]]+\]:\s*(?:<([^>\n]*)>|(\S+))", re.M)


def strip_fenced_code(text):
    """Drop CommonMark fenced code blocks, including nested look-alike fences."""
    kept = []
    fence = None
    for line in text.splitlines():
        match = FENCE_OPEN.match(line)
        if fence is None:
            if match:
                marker, info = match.group(1), match.group(2)
                if marker[0] == "`" and "`" in info:
                    kept.append(line)
                    continue
                fence = (marker[0], len(marker))
                continue
            kept.append(line)
            continue
        if match:
            marker, rest = match.group(1), match.group(2)
            if marker[0] == fence[0] and len(marker) >= fence[1] and not rest.strip():
                fence = None
        # Every line inside a fence is dropped, including the closing marker.
    return "\n".join(kept)


def strip_inline_code(text):
    """Drop inline code spans, matching backtick runs of the same length."""
    result = []
    index = 0
    length = len(text)
    while index < length:
        if text[index] == "\\" and index + 1 < length:
            result.append(text[index:index + 2])
            index += 2
            continue
        if text[index] != "`":
            result.append(text[index])
            index += 1
            continue
        start = index
        index += 1
        while index < length and text[index] == "`":
            index += 1
        run = index - start
        search = index
        found = None
        closing_end = None
        line_end = text.find("\n", index)
        if line_end == -1:
            line_end = length
        while search < line_end:
            try:
                found = text.index("`", search, line_end)
            except ValueError:
                break
            end = found
            while end < line_end and text[end] == "`":
                end += 1
            if end - found == run:
                closing_end = end
                break
            search = end
        if closing_end is None:
            result.append(text[start:index])
        else:
            result.append("")
            index = closing_end
    return "".join(result)


def strip_code(text):
    """Drop fenced and inline code so examples are not checked as links."""
    return strip_inline_code(strip_fenced_code(text))


def _skip_to_link_close(text, index):
    length = len(text)
    quote = None
    depth = 0
    while index < length:
        char = text[index]
        if char == "\n":
            return None
        if char == "\\" and index + 1 < length:
            index += 2
            continue
        if quote:
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "\"'":
            quote = char
            index += 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                return index + 1
            depth -= 1
        index += 1
    return None


def _parse_destination(text, index):
    length = len(text)
    while index < length and text[index] in " \t":
        index += 1
    if index >= length:
        return None, None
    if text[index] == "<":
        index += 1
        destination = []
        while index < length:
            char = text[index]
            if char == "\\" and index + 1 < length:
                destination.append(text[index + 1])
                index += 2
                continue
            if char == ">":
                index += 1
                break
            if char == "\n":
                return None, None
            destination.append(char)
            index += 1
        else:
            return None, None
        end = _skip_to_link_close(text, index)
        if end is None:
            return None, None
        return "".join(destination), end
    destination = []
    depth = 0
    while index < length:
        char = text[index]
        if char == "\\" and index + 1 < length:
            destination.append(text[index + 1])
            index += 2
            continue
        if char == "(":
            depth += 1
            destination.append(char)
            index += 1
            continue
        if char == ")":
            if depth == 0:
                return "".join(destination).strip(), index + 1
            depth -= 1
            destination.append(char)
            index += 1
            continue
        if char in " \t\r\n" and depth == 0:
            end = _skip_to_link_close(text, index)
            if end is None:
                return None, None
            return "".join(destination).strip(), end
        destination.append(char)
        index += 1
    return None, None


def _inline_link_targets(text):
    length = len(text)
    index = 0
    while index < length:
        if text[index] == "\\" and index + 1 < length:
            index += 2
            continue
        if text[index] != "[":
            index += 1
            continue
        depth = 1
        label_end = index + 1
        while label_end < length:
            char = text[label_end]
            if char == "\\" and label_end + 1 < length:
                label_end += 2
                continue
            if char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
                if depth == 0:
                    break
            elif char == "\n" and label_end + 1 < length and text[label_end + 1] == "\n":
                break
            label_end += 1
        if (
            depth == 0
            and label_end < length
            and label_end + 1 < length
            and text[label_end + 1] == "("
        ):
            destination, end = _parse_destination(text, label_end + 2)
            if destination:
                yield destination
            if end is not None:
                index = end
                continue
        index += 1


def link_targets(text):
    text = strip_code(text)
    yield from _inline_link_targets(text)
    for match in HTML_ATTR.finditer(text):
        attr = match.group("attr")
        value = match.group("double")
        if value is None:
            value = match.group("single") or ""
        if attr == "srcset":
            for candidate in value.split(","):
                tokens = candidate.strip().split()
                if tokens:
                    yield tokens[0]
        else:
            value = value.strip()
            if value:
                yield value
    for match in REFERENCE_DEF.finditer(text):
        target = (match.group(1) or match.group(2) or "").strip().strip("<>")
        if target:
            yield target


def local_target(document, target):
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc or not parsed.path:
        return None
    path = unquote(parsed.path)
    if path.startswith("/"):
        return (ROOT / path.lstrip("/")).resolve()
    return (document.parent / path).resolve()


def markdown_documents():
    documents = []
    for path in ROOT.rglob("*.md"):
        relative = path.relative_to(ROOT)
        if any(
            part.startswith(".") or part in {"_site", "node_modules", "__pycache__"}
            for part in relative.parts
        ):
            continue
        documents.append(path)
    return sorted(set(documents))


class ResearchDocumentationTest(unittest.TestCase):
    def test_readme_names_the_board_and_a_first_run(self):
        readme = (ROOT / "README.md").read_text()
        self.assertIn('src="assets/readme/licheerv-nano.jpg"', readme)
        self.assertIn("**LicheeRV Nano (SG2002, 256 MB RAM)**", readme)
        self.assertIn("python3 examples/virtual_bench.py", readme)
        self.assertTrue((ROOT / "examples/virtual_bench.py").is_file())

    def test_all_repository_markdown_links_resolve(self):
        documents = markdown_documents()
        relative_documents = {str(document.relative_to(ROOT)) for document in documents}
        self.assertIn("pico/README.md", relative_documents)
        self.assertIn("skills/research_agent/SKILL.md", relative_documents)
        checked = 0
        for document in documents:
            text = document.read_text(encoding="utf-8")
            for target in link_targets(text):
                candidate = local_target(document, target)
                if candidate is None:
                    continue
                checked += 1
                with self.subTest(document=str(document.relative_to(ROOT)), target=target):
                    self.assertTrue(
                        candidate.exists(),
                        f"{document.relative_to(ROOT)} has a broken link: {target}",
                    )
        self.assertGreater(checked, 20)

    def test_readme_python_floor_matches_pico_readme(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        pico_readme = (ROOT / "pico" / "README.md").read_text(encoding="utf-8")
        self.assertIn("Python 3.9", readme)
        self.assertNotIn("Python 3.10", readme)
        self.assertIn("Python 3.9", pico_readme)

    def test_self_improving_documents_local_learn_json_format(self):
        text = (ROOT / "SELF-IMPROVING.md").read_text(encoding="utf-8")
        self.assertIn("nearest_centroid", text)
        self.assertIn("local_learn_model.json", text)
        self.assertNotIn(".pkl", text)

    def test_task_runner_run_path_documentation_matches_runner_layout(self):
        text = (ROOT / "docs/picoclaw-nano-webapp-integration.md").read_text(encoding="utf-8")
        self.assertNotIn("/tmp/nano-task-runner/tasks/", text)
        self.assertIn("/tmp/nano-task-runner/<slug>-<random>/task.yaml", text)
        self.assertIn("mode `0700`", text)

    def test_deployed_checksums_are_qualified_as_pre_pr(self):
        for relative in ("VINEYARD_GUARD.md", "docs/picoclaw-gateway-board-sync.md"):
            text = (ROOT / relative).read_text(encoding="utf-8")
            with self.subTest(document=relative):
                self.assertIn("pre-PR", text)
                self.assertNotIn("Current deployed gateway checksum", text)
                self.assertNotIn("Current deployed launcher checksum", text)
                self.assertNotIn("Current deployed nano-os-agent checksum", text)
                self.assertNotIn("Current deployed checksums:", text)

    def test_readme_diagram_sources_are_valid_svgs(self):
        readme = ROOT / "README.md"
        svgs = [t for t in link_targets(readme.read_text(encoding="utf-8")) if t.endswith(".svg")]
        self.assertTrue(svgs)
        for target in svgs:
            candidate = local_target(readme, target)
            with self.subTest(target=target):
                root = ET.parse(candidate).getroot()
                self.assertIn("viewBox", root.attrib)
                self.assertIsNotNone(root.find("{http://www.w3.org/2000/svg}title"))

    def test_guide_example_runs_without_an_application(self):
        guide = (ROOT / "docs/proactive-agent/index.md").read_text()
        sample = re.search(r"python3 - <<'PY'\n(.*?)\nPY", guide, re.S).group(1)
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
        self.assertIn("EnvironmentFile=-/opt/nora/nora.env", service)
        self.assertIn("ReadWritePaths=/opt/nora/state /opt/nora/monitors", service)
        lines = service.splitlines()
        environments = [i for i, line in enumerate(lines) if line.strip().startswith("Environment=")]
        environment_files = [
            i for i, line in enumerate(lines) if line.strip().startswith("EnvironmentFile=")
        ]
        self.assertTrue(environments)
        self.assertEqual(len(environment_files), 1)
        self.assertLess(max(environments), environment_files[0])
        self.assertIn("OnUnitInactiveSec=15min", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn("RandomizedDelaySec=", timer)
        for dependency in ("goidanich", "supabase", "telegram", "vineyard"):
            self.assertNotIn(dependency, service.lower())

    def test_fenced_code_parser_handles_lookalike_closers_and_trailing_text(self):
        text = (
            "````markdown\n"
            "[hidden](missing-short-fence.md)\n"
            "```\n"
            "[still-hidden](missing-trailing-text.md)\n"
            "``` not-a-close\n"
            "[also-hidden](missing-inside.md)\n"
            "````\n"
            "[visible](docs/visible.md)\n"
            "~~~\n"
            "[hidden-tilde](missing-tilde.md)\n"
            "~~~ trailing\n"
            "[hidden-tilde2](missing-tilde2.md)\n"
            "~~~\n"
        )
        self.assertEqual(list(link_targets(text)), ["docs/visible.md"])
        self.assertEqual(
            list(link_targets("```\n[hidden](missing-unclosed.md)\n")),
            [],
        )
        self.assertEqual(
            list(link_targets("```info`is-not-a-fence\n[visible](docs/after.md)\n")),
            ["docs/after.md"],
        )

    def test_inline_code_parser_handles_backtick_runs_and_unmatched_ticks(self):
        text = (
            "Use ``code with ` and [fake](missing/double.md)`` here.\n"
            "Single `[fake](missing/single.md)` span.\n"
            "Unmatched ` tick before [real](docs/real.md).\n"
            "Escaped \\`[after](docs/after.md) still checked.\n"
        )
        self.assertEqual(list(link_targets(text)), ["docs/real.md", "docs/after.md"])

    def test_link_parser_handles_nested_brackets_balanced_parens_and_srcset(self):
        text = (
            "[nested label [x]](docs/file_(v2).md \"title (v2)\")\n"
            "[angle](<docs/space name.md>)\n"
            "[escaped](docs/file\\(1\\).md)\n"
            "[ref]\n\n"
            "[ref]: <docs/reference target.md> \"Title\"\n"
            '<img src="assets/a.svg" srcset="assets/a.svg 1x, assets/b.svg 2x">'
        )
        self.assertEqual(
            list(link_targets(text)),
            [
                "docs/file_(v2).md",
                "docs/space name.md",
                "docs/file(1).md",
                "assets/a.svg",
                "assets/a.svg",
                "assets/b.svg",
                "docs/reference target.md",
            ],
        )

    def test_malformed_links_and_external_targets_are_ignored(self):
        malformed = (
            "[unclosed](docs/missing\n"
            "[unclosed angle](<docs/missing>\n"
            "[empty]()\n"
            "[nested [label](docs/real.md)\n"
            "[anchor](#section) [remote](https://example.com/x) [mail](mailto:a@b)\n"
        )
        self.assertEqual(
            list(link_targets(malformed)),
            ["docs/real.md", "#section", "https://example.com/x", "mailto:a@b"],
        )
        document = ROOT / "README.md"
        for target in (
            "https://example.com",
            "http://example.com/x",
            "mailto:a@b",
            "#section",
            "//cdn.example/x",
            "",
        ):
            with self.subTest(target=target):
                self.assertIsNone(local_target(document, target))
        self.assertEqual(
            local_target(document, "docs/picoclaw-nano-webapp-integration.md#design-goal"),
            (ROOT / "docs/picoclaw-nano-webapp-integration.md").resolve(),
        )


if __name__ == "__main__":
    unittest.main()
