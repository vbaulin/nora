import importlib.util
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("picoclaw_instruction_loading", ROOT / "pico/picoclaw.py")
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules.setdefault("websockets", types.SimpleNamespace())
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class InstructionLoadingTest(unittest.TestCase):
    def test_complete_local_skill_catalogue(self):
        with mock.patch.object(MODULE, "SKILL_DIRS", [ROOT / "skills"]):
            skills = MODULE._list_local_skills()["skills"]
            index = MODULE._load_skill_index()
        self.assertGreater(len(index), 12000)
        for skill in skills:
            with self.subTest(skill=skill["name"]):
                self.assertIn(f'- {skill["name"]}:', index)
                self.assertIn(f'path={skill["path"]}', index)
        self.assertNotIn("[skills truncated]", index)

    def test_long_frontmatter_does_not_hide_body_or_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            skill = root / "long"
            skill.mkdir()
            (skill / "SKILL.md").write_text(
                "---\nname: long-metadata\n" + "# parameter detail\n" * 750
                + "command: ./native-helper\ninput_format: stdin\n---\nFull capability description.\n",
                encoding="utf-8",
            )
            with mock.patch.object(MODULE, "SKILL_DIRS", [root]):
                index = MODULE._load_skill_index()
                item = MODULE._list_local_skills()["skills"][0]
                self.assertEqual(MODULE._find_skill_dir("long-metadata"), skill)
            self.assertIn("Full capability description.", index)
            self.assertEqual(item["command"], "./native-helper")
            self.assertEqual(item["input_format"], "stdin")

    def test_full_runtime_contracts_and_catalogue_survive_outer_budget(self):
        names = ["AGENTS.md", "PICOCLAW_ORCHESTRATOR_PROMPT.md", "AGENT.md", "USER.md", "SOUL.md"]
        paths = [ROOT / name for name in names]
        with mock.patch.object(MODULE, "CONTRACT_PATHS", paths), \
             mock.patch.object(MODULE, "_contract_candidates", side_effect=lambda path: [path]), \
             mock.patch.object(MODULE, "SKILL_DIRS", [ROOT / "skills"]), \
             mock.patch.object(MODULE, "CONTEXT_MAX_CHARS", MODULE.CONTEXT_HARD_MAX_CHARS):
            context = MODULE._load_contract_context()
            index = MODULE._load_skill_index()
        self.assertGreater(len(context), 22000)
        self.assertLessEqual(len(context), MODULE.CONTEXT_HARD_MAX_CHARS)
        for path in paths:
            self.assertIn(path.read_text(encoding="utf-8"), context)
        self.assertIn(index, context)
        self.assertNotIn("[context truncated]", context)

    def test_small_explicit_budget_fails_instead_of_sending_partial_context(self):
        with mock.patch.object(MODULE, "SKILL_DIRS", [ROOT / "skills"]):
            with self.assertRaisesRegex(ValueError, "No partial context"):
                MODULE._load_skill_index(limit=100)
        with mock.patch.object(MODULE, "CONTRACT_PATHS", [ROOT / "AGENTS.md"]), \
             mock.patch.object(MODULE, "_contract_candidates", side_effect=lambda path: [path]), \
             mock.patch.object(MODULE, "CONTEXT_MAX_CHARS", 100):
            with self.assertRaisesRegex(ValueError, "No partial context"):
                MODULE._load_contract_context()

    def test_oversized_file_is_rejected_without_unbounded_read(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "SKILL.md"
            path.write_text("x" * (MODULE.INSTRUCTION_MAX_CHARS + 1), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "no partial instructions"):
                MODULE._read_instruction(path)
            self.assertEqual(MODULE._read_instruction(path.parent / "missing"), "")

    def test_catalogue_includes_root_skill_and_duplicate_names_at_distinct_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child = root / "nested"
            child.mkdir()
            for location in (root, child):
                (location / "SKILL.md").write_text("---\nname: shared\n---\nCapability.\n", encoding="utf-8")
            with mock.patch.object(MODULE, "SKILL_DIRS", [root, root]):
                index = MODULE._load_skill_index()
            self.assertEqual(index.count("- shared:"), 2)
            self.assertIn(f"path={root}", index)
            self.assertIn(f"path={child}", index)

    def test_symlinked_discovery_roots_do_not_repeat_the_same_skill(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "skills"
            skill = root / "one"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("---\nname: one\n---\nCapability.\n", encoding="utf-8")
            alias = Path(directory) / "alias"
            alias.symlink_to(root, target_is_directory=True)
            with mock.patch.object(MODULE, "SKILL_DIRS", [root, alias]):
                self.assertEqual(MODULE._load_skill_index().count("- one:"), 1)
                self.assertEqual(len(MODULE._list_local_skills()["skills"]), 1)


if __name__ == "__main__":
    unittest.main()
