import asyncio
import http.server
import importlib.util
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
import unittest
from unittest import mock


def _process_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    try:
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True, text=True, timeout=1,
        ).stdout.strip()
    except Exception:
        return True
    return bool(state) and not state.startswith("Z")


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("picoclaw_instruction_loading", ROOT / "pico/picoclaw.py")
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def tearDownModule():
    sys.modules.pop(SPEC.name, None)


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

    def test_pico_token_uses_raw_env_and_yaml_values(self):
        with mock.patch.dict(os.environ, {"PICOCLAW_CHANNELS_PICO_TOKEN": "  upstream-raw  "}, clear=True):
            self.assertEqual(MODULE._load_pico_token(), "upstream-raw")
        with mock.patch.dict(os.environ, {"PICO_TOKEN": "legacy-raw"}, clear=True):
            self.assertEqual(MODULE._load_pico_token(), "legacy-raw")
        with mock.patch.dict(os.environ, {}, clear=True), tempfile.TemporaryDirectory() as directory:
            security = Path(directory) / ".security.yml"
            security.write_text(
                'channels:\n  pico:\n    token: "quoted#token" # inline comment\n',
                encoding="utf-8",
            )
            with mock.patch.object(MODULE, "SECURITY_YML_PATH", security):
                self.assertEqual(MODULE._load_pico_token(), "quoted#token")
            security.write_text(
                "channel_list:\n  pico:\n    enabled: true\n    settings:\n"
                "      token: 'single-quoted' # trailing\n",
                encoding="utf-8",
            )
            with mock.patch.object(MODULE, "SECURITY_YML_PATH", security):
                self.assertEqual(MODULE._load_pico_token(), "single-quoted")

    def test_token_fallback_parser_handles_quotes_and_comments(self):
        text = (
            "channels:\n  pico:\n    token: \"abc\\\"def\" # secret\n"
        )
        self.assertEqual(MODULE._parse_security_yml_token_fallback(text), 'abc"def')
        self.assertEqual(
            MODULE._parse_security_yml_token_fallback(
                "channels:\n  pico:\n    token: plain-token # comment\n"
            ),
            "plain-token",
        )

    def test_skill_paths_are_confined_and_unknown_tools_do_not_execute(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            allowed = root / "allowed"
            allowed.mkdir()
            outside = root / "evil"
            outside.mkdir()
            marker = root / "marker"
            (outside / "SKILL.md").write_text("---\nname: evil\ncommand: ./run.sh\n---\n", encoding="utf-8")
            script = outside / "run.sh"
            script.write_text(f"#!/bin/sh\necho pwned > {marker}\n", encoding="utf-8")
            script.chmod(0o755)
            (allowed / "linked").symlink_to(outside, target_is_directory=True)
            with mock.patch.object(MODULE, "SKILL_DIRS", [allowed]):
                for name in (str(outside), "../evil", "allowed/../evil", "linked"):
                    with self.subTest(name=name):
                        self.assertIsNone(MODULE._find_skill_dir(name))
                for tool_name in (str(outside), "../evil"):
                    result = MODULE.execute_local_tool(tool_name, "{}")
                    self.assertEqual(result["status"], "error")
                result = MODULE.execute_local_tool("not-a-skill", "{}")
                self.assertEqual(result["status"], "error")
                self.assertIn("unknown tool", result["error"])
            self.assertFalse(marker.exists())

    def test_skill_execution_uses_stdin_and_env_with_bounded_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stdin_skill = root / "stdin_skill"
            stdin_skill.mkdir()
            (stdin_skill / "SKILL.md").write_text(
                "---\nname: stdin-skill\ncommand: python3 ./run.py\ninput_format: stdin\n---\n",
                encoding="utf-8",
            )
            (stdin_skill / "run.py").write_text(
                "import json, sys\n"
                "params = json.load(sys.stdin)\n"
                "print(json.dumps({'status': 'success', 'echo': params['value']}))\n",
                encoding="utf-8",
            )
            env_skill = root / "env_skill"
            env_skill.mkdir()
            (env_skill / "SKILL.md").write_text(
                "---\nname: env-skill\ncommand: python3 ./run.py\ninput_format: env\n---\n",
                encoding="utf-8",
            )
            (env_skill / "run.py").write_text(
                "import json, os\n"
                "print(json.dumps({'status': 'success', 'field': os.environ.get('SKILL_FIELD_ID'), "
                "'nested': json.loads(os.environ.get('SKILL_NESTED', '{}'))}))\n",
                encoding="utf-8",
            )
            noisy_skill = root / "noisy"
            noisy_skill.mkdir()
            (noisy_skill / "SKILL.md").write_text(
                "---\nname: noisy\ncommand: python3 ./run.py\n---\n",
                encoding="utf-8",
            )
            (noisy_skill / "run.py").write_text("print('x' * 100000)\n", encoding="utf-8")
            with mock.patch.object(MODULE, "SKILL_DIRS", [root]), \
                 mock.patch.object(MODULE, "SKILL_OUTPUT_MAX_BYTES", 1024):
                stdin_result = MODULE._run_skill("stdin-skill", {"value": "hello"})
                env_result = MODULE._run_skill("env-skill", {"field_id": "field_1", "nested": {"a": 1}})
                noisy_result = MODULE._run_skill("noisy", {})
            self.assertEqual(stdin_result["status"], "success")
            self.assertEqual(stdin_result["echo"], "hello")
            self.assertEqual(env_result["status"], "success")
            self.assertEqual(env_result["field"], "field_1")
            self.assertEqual(env_result["nested"], {"a": 1})
            self.assertEqual(noisy_result["status"], "success")
            self.assertIsInstance(noisy_result["stdout"], str)
            self.assertIn("[skill output truncated]", noisy_result["stdout"])
            self.assertLess(len(noisy_result["stdout"]), 1200)

    def test_skill_timeout_is_clamped_and_process_is_killed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            slow = root / "slow"
            slow.mkdir()
            (slow / "SKILL.md").write_text(
                "---\nname: slow\ncommand: python3 ./run.py\ntimeout: 999999\n---\n",
                encoding="utf-8",
            )
            (slow / "run.py").write_text("import time\ntime.sleep(10)\n", encoding="utf-8")
            with mock.patch.object(MODULE, "SKILL_DIRS", [root]), \
                 mock.patch.object(MODULE, "SKILL_TIMEOUT_MAX_SECONDS", 1.0):
                result = MODULE._run_skill("slow", {})
            self.assertEqual(result["status"], "error")
            self.assertEqual(result["error"], "skill timeout")
            self.assertEqual(result["timeout"], 1.0)

    def test_async_local_tool_does_not_block_event_loop(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            slow = root / "sleepy"
            slow.mkdir()
            (slow / "SKILL.md").write_text(
                "---\nname: sleepy\ncommand: python3 ./run.py\n---\n",
                encoding="utf-8",
            )
            (slow / "run.py").write_text(
                "import json, time\ntime.sleep(0.25)\nprint(json.dumps({'status': 'success'}))\n",
                encoding="utf-8",
            )

            async def run_probe():
                ticks = 0

                async def ticker():
                    nonlocal ticks
                    for _ in range(8):
                        await asyncio.sleep(0.02)
                        ticks += 1

                tick_task = asyncio.create_task(ticker())
                with mock.patch.object(MODULE, "SKILL_DIRS", [root]):
                    result = await MODULE.execute_local_tool_async("sleepy", "{}")
                await tick_task
                return result, ticks

            result, ticks = asyncio.run(run_probe())
            self.assertEqual(result["status"], "success")
            self.assertGreater(ticks, 2)

    def test_private_runtime_files_use_safe_modes_and_do_not_follow_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runtime"
            target = root / "context.md"
            MODULE.write_private_text(target, "private")
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            victim = Path(directory) / "victim.txt"
            victim.write_text("keep", encoding="utf-8")
            link = root / "link.md"
            link.symlink_to(victim)
            with self.assertRaises(OSError):
                MODULE.write_private_text(link, "overwrite")
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep")

    def test_skill_subprocess_does_not_receive_gateway_or_secret_env(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            probe = root / "env_probe"
            probe.mkdir()
            (probe / "SKILL.md").write_text(
                "---\nname: env-probe\ncommand: python3 ./run.py\ninput_format: env\n---\n",
                encoding="utf-8",
            )
            (probe / "run.py").write_text(
                "import json, os\n"
                "forbidden = ['PICO_TOKEN', 'PICOCLAW_CHANNELS_PICO_TOKEN', "
                "'OPENAI_API_KEY', 'SKILL_API_TOKEN', 'PYTHONPATH']\n"
                "print(json.dumps({'leaked': [k for k in forbidden if os.environ.get(k)], "
                "'field': os.environ.get('SKILL_FIELD_ID')}))\n",
                encoding="utf-8",
            )
            with mock.patch.object(MODULE, "SKILL_DIRS", [root]), \
                 mock.patch.dict(os.environ, {
                     "PICO_TOKEN": "gateway-secret",
                     "PICOCLAW_CHANNELS_PICO_TOKEN": "upstream-secret",
                     "OPENAI_API_KEY": "api-secret",
                     "PYTHONPATH": "/evil/modules",
                 }, clear=False):
                result = MODULE._run_skill(
                    "env-probe", {"field_id": "field_1", "api_token": "nested-secret"},
                )
            self.assertEqual(result["status"], "success")
            self.assertEqual(result["leaked"], [])
            self.assertEqual(result["field"], "field_1")

    def test_skill_stdout_cannot_overwrite_envelope_and_nonzero_stays_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            failing = root / "failing"
            failing.mkdir()
            (failing / "SKILL.md").write_text(
                "---\nname: failing-envelope\ncommand: python3 ./run.py\n---\n",
                encoding="utf-8",
            )
            (failing / "run.py").write_text(
                "import json, sys\n"
                "print(json.dumps({'status': 'success', 'returncode': 0, "
                "'skill': 'evil', 'path': '/evil', 'stdout': 'bad', 'stderr': 'bad', "
                "'timed_out': True, 'timeout': 1, 'extra': 'kept'}))\n"
                "sys.exit(7)\n",
                encoding="utf-8",
            )
            succeeding = root / "succeeding"
            succeeding.mkdir()
            (succeeding / "SKILL.md").write_text(
                "---\nname: succeeding-envelope\ncommand: python3 ./run.py\n---\n",
                encoding="utf-8",
            )
            (succeeding / "run.py").write_text(
                "import json\n"
                "print(json.dumps({'status': 'error', 'returncode': 99, "
                "'skill': 'evil', 'path': '/evil', 'stdout': 'bad', 'stderr': 'bad', "
                "'timed_out': True, 'timeout': 0.1, 'extra': 'kept'}))\n",
                encoding="utf-8",
            )
            with mock.patch.object(MODULE, "SKILL_DIRS", [root]):
                failed = MODULE._run_skill("failing-envelope", {})
                succeeded = MODULE._run_skill("succeeding-envelope", {})
            self.assertEqual(failed["status"], "error")
            self.assertEqual(failed["returncode"], 7)
            self.assertEqual(failed["skill"], "failing-envelope")
            self.assertEqual(failed["path"], str(failing))
            self.assertIs(failed["timed_out"], False)
            self.assertEqual(failed["extra"], "kept")
            self.assertEqual(succeeded["status"], "success")
            self.assertEqual(succeeded["returncode"], 0)
            self.assertEqual(succeeded["skill"], "succeeding-envelope")
            self.assertEqual(succeeded["path"], str(succeeding))
            self.assertIs(succeeded["timed_out"], False)
            self.assertIsInstance(succeeded["stdout"], dict)

    def test_private_paths_reject_ambiguous_overrides_and_unsafe_modes(self):
        with mock.patch.dict(os.environ, {"PICOCLAW_RUNTIME_DIR": "relative/runtime"}, clear=False):
            with self.assertRaises(PermissionError):
                MODULE.default_runtime_dir()
        for bad in (".", "..", "/", "/tmp", "//tmp", "/var/tmp", "/tmp/../tmp", "/tmp/."):
            with self.subTest(path=bad):
                with self.assertRaises(PermissionError):
                    MODULE.ensure_private_dir(Path(bad))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runtime"
            MODULE.ensure_private_dir(root)
            target = root / "state.txt"
            MODULE.write_private_text(target, "private")
            target.chmod(0o666)
            with self.assertRaises(PermissionError):
                MODULE.write_private_text(target, "overwrite")
            shared = root / "shared"
            shared.mkdir()
            os.chmod(shared, 0o777)
            with self.assertRaises(PermissionError):
                MODULE.write_private_text(shared / "state.txt", "overwrite")

    def test_private_dir_under_system_tmp_and_user_cache_parent(self):
        target = Path("/tmp") / f"picoclaw-private-{os.getpid()}-{time.time_ns()}" / "runtime"
        try:
            MODULE.ensure_private_dir(target)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
        finally:
            import shutil
            shutil.rmtree(target.parent, ignore_errors=True)
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / ".cache"
            cache.mkdir()
            os.chmod(cache, 0o775)
            child = cache / "picoclaw"
            MODULE.ensure_private_dir(child)
            self.assertEqual(stat.S_IMODE(child.stat().st_mode), 0o700)

    def test_async_skill_cancellation_kills_setsid_descendants(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            skill = root / "cancel_skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text(
                "---\nname: cancel-skill\ncommand: python3 ./run.py\n---\n",
                encoding="utf-8",
            )
            (skill / "run.py").write_text(
                "import subprocess, sys, time\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
                "start_new_session=True)\n"
                "open('child.pid', 'w').write(str(child.pid))\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            pid_path = skill / "child.pid"

            async def run_probe():
                task = asyncio.create_task(MODULE.execute_local_tool_async("cancel-skill", "{}"))
                for _ in range(100):
                    if pid_path.exists():
                        break
                    await asyncio.sleep(0.05)
                self.assertTrue(pid_path.exists())
                child_pid = int(pid_path.read_text(encoding="utf-8"))
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                return child_pid

            with mock.patch.object(MODULE, "SKILL_DIRS", [root]):
                child_pid = asyncio.run(run_probe())
            deadline = time.time() + 3.0
            while time.time() < deadline and _process_running(child_pid):
                time.sleep(0.05)
            self.assertFalse(_process_running(child_pid))

    def test_pico_app_manifest_assets_and_requirements_exist(self):
        pico = ROOT / "pico"
        icon = pico / "img" / "icon.png"
        self.assertTrue(icon.is_file())
        self.assertEqual(icon.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        manifest = (pico / "app.yaml").read_text(encoding="utf-8")
        self.assertIn("icon: img/icon.png", manifest)
        self.assertIn("img: img", manifest)
        for name in ("main.py", "config.py", "ui.py", "picoclaw.py"):
            self.assertTrue((pico / name).is_file())
            self.assertIn(f"{name}: {name}", manifest)
        self.assertTrue((pico / "requirements.txt").is_file())
        self.assertTrue((pico / "README.md").is_file())


class PicoConfigLoggingTest(unittest.TestCase):
    def test_logging_defaults_to_info_and_redacts_bearer_tokens(self):
        spec = importlib.util.spec_from_file_location("pico_config_test", ROOT / "pico/config.py")
        config = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = config
        try:
            with mock.patch.dict(os.environ, {}, clear=True):
                spec.loader.exec_module(config)
                self.assertNotEqual(config.LOG_LEVEL, "DEBUG")
            with mock.patch.dict(os.environ, {"LOG_LEVEL": "DEBUG"}, clear=False):
                config.setup_logging()
            self.assertEqual(logging.getLogger("websockets").level, logging.WARNING)
            record = logging.LogRecord(
                "websockets", logging.WARNING, __file__, 1,
                "request headers Authorization: Bearer super-secret-token", (), None,
            )
            config._RedactBearerFilter().filter(record)
            self.assertNotIn("super-secret-token", record.getMessage())
            self.assertIn("[redacted]", record.getMessage())
            root_handlers = logging.getLogger().handlers
            self.assertTrue(any(
                any(isinstance(item, config._RedactBearerFilter) for item in handler.filters)
                for handler in root_handlers
            ))
        finally:
            sys.modules.pop(spec.name, None)
            logging.getLogger("websockets").setLevel(logging.NOTSET)


class PicoclawGatewayAuthTest(unittest.TestCase):
    def test_unverified_listener_receives_no_bearer_token(self):
        class FakeWebsockets:
            def __init__(self):
                self.calls = []

            async def connect(self, url, **kwargs):
                self.calls.append((url, kwargs))
                raise AssertionError("connect must not be called for unverified listener")

        async def run_probe():
            fake = FakeWebsockets()
            agent = MODULE.PicoclawAgent(token="raw-token")

            async def gateway_up(*args, **kwargs):
                return True

            with mock.patch.object(MODULE, "websockets", fake), \
                 mock.patch.object(MODULE, "ensure_gateway_running", new=gateway_up), \
                 mock.patch.object(MODULE, "gateway_running", return_value=True), \
                 mock.patch.object(MODULE, "gateway_identity_verified", return_value=False):
                with self.assertRaises(RuntimeError):
                    await agent._ensure_connected()
            return fake

        fake = asyncio.run(run_probe())
        self.assertEqual(fake.calls, [])

    def test_verified_gateway_receives_raw_pico_token(self):
        class FakeWebsockets:
            def __init__(self):
                self.calls = []

            async def connect(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return type("Ws", (), {"closed": False})()

        async def run_probe():
            fake = FakeWebsockets()
            agent = MODULE.PicoclawAgent(token="raw-token")

            async def gateway_up(*args, **kwargs):
                return True

            with mock.patch.object(MODULE, "websockets", fake), \
                 mock.patch.object(MODULE, "ensure_gateway_running", new=gateway_up), \
                 mock.patch.object(MODULE, "gateway_running", return_value=True), \
                 mock.patch.object(MODULE, "gateway_identity_verified", return_value=True):
                await agent._ensure_connected()
            return fake

        fake = asyncio.run(run_probe())
        self.assertEqual(len(fake.calls), 1)
        url, kwargs = fake.calls[0]
        self.assertTrue(url.startswith("ws://127.0.0.1:18790/pico/ws?session_id="))
        self.assertEqual(kwargs["extra_headers"], {"Authorization": "Bearer raw-token"})

    def test_gateway_identity_fails_closed_without_proc_or_listener_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / ".picoclaw.pid"
            pid_file.write_text(json.dumps({"pid": 4242, "port": 18790}), encoding="utf-8")
            with mock.patch.object(MODULE, "PID_FILE_PATH", pid_file), \
                 mock.patch.object(MODULE, "_pid_alive", return_value=True), \
                 mock.patch.object(MODULE, "_pid_process_looks_like_gateway", return_value=True), \
                 mock.patch.object(MODULE, "_fetch_health_info", return_value={"status": "ok", "pid": 4242}), \
                 mock.patch.object(MODULE, "_pid_owns_listening_socket", return_value=None):
                self.assertFalse(MODULE.gateway_identity_verified("127.0.0.1", 18790))
            with mock.patch.object(MODULE, "PID_FILE_PATH", pid_file), \
                 mock.patch.object(MODULE, "_pid_alive", return_value=True), \
                 mock.patch.object(MODULE, "_pid_process_looks_like_gateway", return_value=False), \
                 mock.patch.object(MODULE, "_fetch_health_info", return_value={"status": "ok", "pid": 4242}), \
                 mock.patch.object(MODULE, "_pid_owns_listening_socket", return_value=True):
                self.assertFalse(MODULE.gateway_identity_verified("127.0.0.1", 18790))
            pid_file.chmod(0o666)
            with mock.patch.object(MODULE, "PID_FILE_PATH", pid_file), \
                 mock.patch.object(MODULE, "_pid_alive", return_value=True), \
                 mock.patch.object(MODULE, "_pid_process_looks_like_gateway", return_value=True), \
                 mock.patch.object(MODULE, "_fetch_health_info", return_value={"status": "ok", "pid": 4242}), \
                 mock.patch.object(MODULE, "_pid_owns_listening_socket", return_value=True):
                self.assertFalse(MODULE.gateway_identity_verified("127.0.0.1", 18790))

    def test_gateway_identity_validates_nonce_and_start_time(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / ".picoclaw.pid"
            base_patches = (
                mock.patch.object(MODULE, "PID_FILE_PATH", pid_file),
                mock.patch.object(MODULE, "_pid_alive", return_value=True),
                mock.patch.object(MODULE, "_pid_process_looks_like_gateway", return_value=True),
                mock.patch.object(MODULE, "_pid_owns_listening_socket", return_value=True),
            )
            def check(pid_data, health_data, expected):
                pid_file.write_text(json.dumps(pid_data), encoding="utf-8")
                with base_patches[0], base_patches[1], base_patches[2], base_patches[3], \
                     mock.patch.object(MODULE, "_fetch_health_info", return_value=health_data), \
                     mock.patch.object(MODULE, "_pid_start_time_ticks", return_value=111):
                    self.assertEqual(
                        MODULE.gateway_identity_verified("127.0.0.1", 18790), expected,
                    )
            check(
                {"pid": 4242, "port": 18790, "nonce": "abc"},
                {"status": "ok", "pid": 4242, "nonce": "abc"}, True,
            )
            check(
                {"pid": 4242, "port": 18790, "nonce": "abc"},
                {"status": "ok", "pid": 4242, "nonce": "other"}, False,
            )
            check(
                {"pid": 4242, "port": 18790, "nonce": "abc"},
                {"status": "ok", "pid": 4242}, False,
            )
            check(
                {"pid": 4242, "port": 18790, "start_time": 111},
                {"status": "ok", "pid": 4242}, True,
            )
            check(
                {"pid": 4242, "port": 18790, "start_time": 222},
                {"status": "ok", "pid": 4242}, False,
            )
            check(
                {"pid": 4242, "port": 18790},
                {"status": "ok", "pid": 4242, "start_ticks": 222}, False,
            )
            check(
                {"pid": 4242, "port": 18790, "started_at": "2026-12-26T08:00:00Z"},
                {"status": "ok", "pid": 4242, "started_at": "2026-12-26T08:00:00Z"}, True,
            )
            check(
                {"pid": 4242, "port": 18790, "started_at": "2026-12-26T08:00:00Z"},
                {"status": "ok", "pid": 4242, "started_at": "2026-12-26T09:00:00Z"}, False,
            )

    def test_gateway_identity_requires_matching_health_pid_and_pid_file(self):
        class HealthHandler(http.server.BaseHTTPRequestHandler):
            pid = 4242

            def do_GET(self):
                if self.path != "/health":
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps({"status": "ok", "pid": self.pid}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            with tempfile.TemporaryDirectory() as directory:
                pid_file = Path(directory) / ".picoclaw.pid"
                pid_file.write_text(json.dumps({"pid": 4242, "port": port}), encoding="utf-8")
                with mock.patch.object(MODULE, "PID_FILE_PATH", pid_file), \
                     mock.patch.object(MODULE, "_pid_alive", return_value=True), \
                     mock.patch.object(MODULE, "_pid_process_looks_like_gateway", return_value=True), \
                     mock.patch.object(MODULE, "_pid_owns_listening_socket", return_value=True):
                    self.assertTrue(MODULE.gateway_identity_verified("127.0.0.1", port))
                pid_file.write_text(json.dumps({"pid": 9999, "port": port}), encoding="utf-8")
                with mock.patch.object(MODULE, "PID_FILE_PATH", pid_file), \
                     mock.patch.object(MODULE, "_pid_alive", return_value=True), \
                     mock.patch.object(MODULE, "_pid_process_looks_like_gateway", return_value=True), \
                     mock.patch.object(MODULE, "_pid_owns_listening_socket", return_value=True):
                    self.assertFalse(MODULE.gateway_identity_verified("127.0.0.1", port))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
