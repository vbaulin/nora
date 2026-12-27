import importlib.util
import json
import os
import pathlib
import stat
import subprocess
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
RUNNER = ROOT / "skills" / "farmer_notify" / "run.py"
SENDER_PATH = ROOT / "scripts" / "telegram_outbox_sender.py"
SENDER_SPEC = importlib.util.spec_from_file_location("telegram_outbox_sender_test", SENDER_PATH)
SENDER = importlib.util.module_from_spec(SENDER_SPEC)
SENDER_SPEC.loader.exec_module(SENDER)


class FarmerNotifyTest(unittest.TestCase):
    def run_notify(self, payload, check=True, env_updates=None):
        env = os.environ.copy()
        env.update({key: str(value) for key, value in (env_updates or {}).items()})
        return subprocess.run(
            [str(RUNNER)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=check,
            env=env,
        )

    def test_notifications_with_the_same_title_in_one_second_do_not_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            outbox = pathlib.Path(tmp) / "picoclaw_outbox"
            for message in ("first message", "second message"):
                proc = self.run_notify({
                    "title": "Same Title",
                    "message": message,
                    "outbox_dir": str(outbox),
                }, env_updates={"PICOCLAW_OUTBOX": str(outbox)})
                self.assertEqual(json.loads(proc.stdout)["status"], "success")
            json_files = sorted(outbox.glob("*.json"))
            self.assertEqual(len(json_files), 2)
            self.assertEqual(
                {json.loads(path.read_text())["message"] for path in json_files},
                {"first message", "second message"},
            )
            self.assertEqual(stat.S_IMODE(outbox.stat().st_mode), 0o700)
            for path in list(outbox.glob("*.json")) + list(outbox.glob("*.md")):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_symlinked_or_untrusted_media_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = pathlib.Path(tmp) / "plot.png"
            real.write_bytes(b"png-smoke-test")
            link = pathlib.Path(tmp) / "plot-link.png"
            link.symlink_to(real)
            for media_path in (str(link), "/etc/hosts"):
                outbox = pathlib.Path(tmp) / "picoclaw_outbox"
                proc = self.run_notify({
                    "title": "Rejected",
                    "message": "Should not be packaged",
                    "media": [{"type": "photo", "path": media_path}],
                    "outbox_dir": str(outbox),
                }, check=False, env_updates={
                    "NORA_TRUSTED_ROOTS": tmp,
                    "PICOCLAW_OUTBOX": str(outbox),
                })
                self.assertNotEqual(proc.returncode, 0)
                result = json.loads(proc.stdout)
                self.assertEqual(result["status"], "error")
                self.assertFalse(outbox.exists() and any(outbox.iterdir()))

    def test_symlinked_outbox_and_traversal_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = pathlib.Path(tmp) / "outside"
            target.mkdir()
            link = pathlib.Path(tmp) / "outbox"
            link.symlink_to(target)
            proc = self.run_notify({
                "title": "Rejected",
                "message": "Should not be written",
                "outbox_dir": str(link),
            }, check=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertEqual(list(target.iterdir()), [])
            proc = self.run_notify({
                "title": "Rejected",
                "message": "Should not be written",
                "outbox_dir": str(pathlib.Path(tmp) / "a" / ".." / "outbox"),
            }, check=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["status"], "error")

    def test_outbox_dir_equal_to_tempdir_or_shared_roots_is_rejected_without_chmod(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state = root / "state"
            state.mkdir()
            home = root / "home"
            workspace = home / "workspace"
            workspace.mkdir(parents=True)
            tempdir = pathlib.Path(tempfile.gettempdir())
            before_temp = stat.S_IMODE(tempdir.stat().st_mode)
            before_workspace = stat.S_IMODE(workspace.stat().st_mode)
            env = {
                "NORA_STATE_DIR": str(state),
                "PICOCLAW_HOME": str(home),
                "NORA_TRUSTED_ROOTS": tmp,
            }
            for bad in (tempdir, pathlib.Path("/tmp"), state, workspace, root / "outbox"):
                with self.subTest(outbox_dir=str(bad)):
                    proc = self.run_notify({
                        "title": "Rejected",
                        "message": "Must not chmod a shared root",
                        "outbox_dir": str(bad),
                    }, check=False, env_updates=env)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertEqual(stat.S_IMODE(tempdir.stat().st_mode), before_temp)
            self.assertEqual(stat.S_IMODE(workspace.stat().st_mode), before_workspace)

    def test_tmpdir_subdirs_are_not_trusted_for_outbox_or_media(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            attacker = root / "attacker"
            (attacker / "nora").mkdir(parents=True)
            image = attacker / "nora" / "plot.png"
            image.write_bytes(b"png-smoke-test")
            outbox = root / "outbox"
            env = {
                "TMPDIR": str(attacker),
                "TMP": str(attacker),
                "TEMP": str(attacker),
            }
            for bad_outbox in (
                attacker / "picoclaw_outbox",
                attacker / "nora" / "picoclaw_outbox",
            ):
                with self.subTest(outbox_dir=str(bad_outbox)):
                    proc = self.run_notify({
                        "title": "Tempdir outbox",
                        "message": "Must not trust tempdir subdirs",
                        "outbox_dir": str(bad_outbox),
                    }, check=False, env_updates=env)
                    self.assertNotEqual(proc.returncode, 0, proc.stdout)
                    self.assertEqual(json.loads(proc.stdout)["status"], "error")
                    self.assertFalse(bad_outbox.exists())
            proc = self.run_notify({
                "title": "Tempdir media",
                "message": "Must not trust tempdir media",
                "media": [{"type": "photo", "path": str(image)}],
                "outbox_dir": str(outbox),
            }, check=False, env_updates={
                **env,
                "PICOCLAW_OUTBOX": str(outbox),
            })
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertFalse(outbox.exists())

    def test_state_delivery_outbox_is_allowed_and_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state = root / "state"
            state.mkdir()
            before_state = stat.S_IMODE(state.stat().st_mode)
            outbox = state / "delivery" / "proposal_1_0"
            proc = self.run_notify({
                "title": "Delivery",
                "message": "Durable package",
                "outbox_dir": str(outbox),
            }, env_updates={"NORA_STATE_DIR": str(state)})
            self.assertEqual(json.loads(proc.stdout)["status"], "success")
            self.assertTrue(outbox.is_dir())
            self.assertEqual(stat.S_IMODE(outbox.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), before_state)

    def test_media_notification_preserves_followup_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "plot.png"
            image.write_bytes(b"png-smoke-test")
            message = "Evidence-based report text"
            outbox = pathlib.Path(tmp) / "picoclaw_outbox"
            payload = {
                "title": "Black-rot infection watch",
                "message": message,
                "text_after_photo": message,
                "media": [{"type": "photo", "path": str(image)}],
                "outbox_dir": str(outbox),
            }
            env = os.environ.copy()
            env.update({"NORA_TRUSTED_ROOTS": tmp, "PICOCLAW_OUTBOX": str(outbox)})
            proc = subprocess.run(
                [str(RUNNER)],
                input=json.dumps(payload),
                text=True,
                capture_output=True,
                check=True,
                env=env,
            )
            result = json.loads(proc.stdout)
            saved = json.loads(pathlib.Path(result["outbox_json"]).read_text())
            self.assertEqual(saved["telegram"]["method"], "sendPhoto")
            self.assertEqual(saved["telegram"]["text_after_photo"], message)

    def test_three_disease_plots_are_packaged_as_one_media_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = []
            for disease in ("downy_mildew", "powdery_mildew", "black_rot"):
                image = pathlib.Path(tmp) / f"{disease}.png"
                image.write_bytes(f"{disease}-png-smoke-test".encode())
                media.append({
                    "type": "photo",
                    "path": str(image),
                    "disease": disease,
                    "caption": disease,
                })
            outbox = pathlib.Path(tmp) / "picoclaw_outbox"
            env = os.environ.copy()
            env.update({"NORA_TRUSTED_ROOTS": tmp, "PICOCLAW_OUTBOX": str(outbox)})
            proc = subprocess.run(
                [str(RUNNER)],
                input=json.dumps({
                    "title": "Three-disease report",
                    "message": "Current vineyard evidence",
                    "text_after_photo": "Current vineyard evidence",
                    "media": media,
                    "outbox_dir": str(outbox),
                }),
                text=True,
                capture_output=True,
                check=True,
                env=env,
            )
            result = json.loads(proc.stdout)
            saved = json.loads(pathlib.Path(result["outbox_json"]).read_text())
            self.assertEqual(saved["telegram"]["method"], "sendMediaGroup")
            self.assertEqual(len(saved["telegram"]["media"]), 3)
            self.assertEqual(
                {item["disease"] for item in saved["telegram"]["media"]},
                {"downy_mildew", "powdery_mildew", "black_rot"},
            )
            self.assertTrue(all(pathlib.Path(item["path"]).exists() for item in saved["telegram"]["media"]))
            dispatched = SENDER.send_payload(
                result["outbox_json"],
                token="dry-run-token",
                chat_id="1",
                dry_run=True,
                save_status=False,
            )
            self.assertEqual(dispatched["telegram_result"][0]["method"], "sendMediaGroup")
            self.assertEqual(dispatched["telegram_result"][0]["media_count"], 3)

    def test_symlinked_trusted_roots_and_components_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            real = root / "real_media"
            real.mkdir()
            image = real / "plot.png"
            image.write_bytes(b"png-smoke-test")
            trusted_link = root / "trusted_link"
            trusted_link.symlink_to(real)
            outbox = root / "picoclaw_outbox"
            env_updates = {
                "NORA_TRUSTED_ROOTS": str(trusted_link),
                "PICOCLAW_OUTBOX": str(outbox),
            }
            for media_path in (trusted_link / "plot.png", real / "plot.png"):
                with self.subTest(media_path=str(media_path)):
                    proc = self.run_notify({
                        "title": "Rejected root",
                        "message": "Should not be packaged",
                        "media": [{"type": "photo", "path": str(media_path)}],
                        "outbox_dir": str(outbox),
                    }, check=False, env_updates=env_updates)
                    self.assertNotEqual(proc.returncode, 0, proc.stdout)
                    self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertFalse(outbox.exists())

            trusted = root / "trusted"
            inner = trusted / "inner"
            inner.mkdir(parents=True)
            inner_image = inner / "plot.png"
            inner_image.write_bytes(b"png-smoke-test")
            alias = trusted / "alias"
            alias.symlink_to(inner)
            proc = self.run_notify({
                "title": "Rejected component",
                "message": "Should not be packaged",
                "media": [{"type": "photo", "path": str(alias / "plot.png")}],
                "outbox_dir": str(outbox),
            }, check=False, env_updates={
                "NORA_TRUSTED_ROOTS": str(trusted),
                "PICOCLAW_OUTBOX": str(outbox),
            })
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertFalse(outbox.exists())

    def test_dedupe_minutes_zero_disables_duplicate_suppression(self):
        with tempfile.TemporaryDirectory() as tmp:
            outbox = pathlib.Path(tmp) / "picoclaw_outbox"
            payload = {
                "title": "Repeated alert",
                "message": "same body",
                "outbox_dir": str(outbox),
                "dedupe_minutes": 0,
            }
            env_updates = {
                "PICOCLAW_OUTBOX": str(outbox),
                "PICOCLAW_NOTIFY_DEDUPE_MINUTES": "360",
            }
            for _ in range(2):
                proc = self.run_notify(payload, env_updates=env_updates)
                self.assertEqual(json.loads(proc.stdout)["status"], "success", proc.stdout)
            self.assertEqual(len(list(outbox.glob("*.json"))), 2)

            env_payload = {
                "title": "Repeated alert",
                "message": "zero from environment",
                "outbox_dir": str(outbox),
            }
            env_zero = {
                "PICOCLAW_OUTBOX": str(outbox),
                "PICOCLAW_NOTIFY_DEDUPE_MINUTES": "0",
            }
            for _ in range(2):
                proc = self.run_notify(env_payload, env_updates=env_zero)
                self.assertEqual(json.loads(proc.stdout)["status"], "success", proc.stdout)
            self.assertEqual(len(list(outbox.glob("*.json"))), 4)

            proc = self.run_notify({
                "title": "Repeated alert",
                "message": "negative window",
                "outbox_dir": str(outbox),
                "dedupe_minutes": -1,
            }, check=False, env_updates=env_updates)
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertEqual(len(list(outbox.glob("*.json"))), 4)

    def test_non_dict_media_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            outbox = root / "picoclaw_outbox"
            image = root / "plot.png"
            image.write_bytes(b"png-smoke-test")
            env_updates = {
                "NORA_TRUSTED_ROOTS": str(root),
                "PICOCLAW_OUTBOX": str(outbox),
            }
            for media in (
                ["not-an-object"],
                [123],
                [{"path": str(image)}, "bad"],
                {"path": str(image)},
            ):
                with self.subTest(media=media):
                    proc = self.run_notify({
                        "title": "Bad media",
                        "message": "Should be rejected",
                        "media": media,
                        "outbox_dir": str(outbox),
                    }, check=False, env_updates=env_updates)
                    self.assertNotEqual(proc.returncode, 0, proc.stdout)
                    self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertFalse(outbox.exists())

    def test_media_mime_types_are_derived_from_extension(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            outbox = root / "picoclaw_outbox"
            expected = {}
            media = []
            for index, (ext, mime) in enumerate((
                (".png", "image/png"),
                (".jpg", "image/jpeg"),
                (".jpeg", "image/jpeg"),
                (".gif", "image/gif"),
                (".webp", "image/webp"),
                (".bmp", "image/bmp"),
            )):
                image = root / f"plot_{index}{ext}"
                image.write_bytes(b"image-smoke-test")
                item = {"type": "photo", "path": str(image), "caption": ext}
                if index == 0:
                    item["mime_type"] = "text/html"
                media.append(item)
                expected[str(image)] = mime
            proc = self.run_notify({
                "title": "Mime types",
                "message": "mime check",
                "media": media,
                "outbox_dir": str(outbox),
            }, env_updates={
                "NORA_TRUSTED_ROOTS": str(root),
                "PICOCLAW_OUTBOX": str(outbox),
            })
            result = json.loads(proc.stdout)
            saved = json.loads(pathlib.Path(result["outbox_json"]).read_text())
            self.assertEqual(len(saved["media"]), len(media))
            for item in saved["media"]:
                self.assertEqual(item["mime_type"], expected[item["source_path"]])

    def test_protected_workspace_and_state_outbox_targets_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / "home"
            workspace = home / "workspace"
            workspace.mkdir(parents=True)
            state = root / "state"
            state.mkdir()
            protected = state / "proposals.db"
            protected.write_bytes(b"original-db")
            env_base = {
                "PICOCLAW_HOME": str(home),
                "NORA_STATE_DIR": str(state),
                "NORA_TRUSTED_ROOTS": tmp,
            }

            workspace_outbox = workspace / "nested_outbox"
            proc = self.run_notify({
                "title": "Workspace",
                "message": "Should not write here",
                "outbox_dir": str(workspace_outbox),
            }, check=False, env_updates={
                **env_base,
                "PICOCLAW_OUTBOX": str(workspace_outbox),
            })
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertFalse(workspace_outbox.exists())

            state_outbox = state / "private_outbox"
            proc = self.run_notify({
                "title": "State",
                "message": "Should not write here",
                "outbox_dir": str(state_outbox),
            }, check=False, env_updates={
                **env_base,
                "PICOCLAW_OUTBOX": str(state_outbox),
            })
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertFalse(state_outbox.exists())

            proc = self.run_notify({
                "title": "Protected file",
                "message": "Should not overwrite",
                "outbox_dir": str(protected),
            }, check=False, env_updates=env_base)
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertEqual(protected.read_bytes(), b"original-db")

            delivery = state / "delivery" / "proposal_1_0"
            delivery.mkdir(parents=True)
            existing = delivery / "existing.txt"
            existing.write_bytes(b"keep")
            proc = self.run_notify({
                "title": "Proposal package",
                "message": "New package",
                "outbox_dir": str(delivery),
                "dedupe_minutes": 0,
            }, env_updates={"NORA_STATE_DIR": str(state)})
            self.assertEqual(json.loads(proc.stdout)["status"], "success", proc.stdout)
            self.assertEqual(existing.read_bytes(), b"keep")
            self.assertTrue(any(delivery.glob("*.json")))


CAPTURE_IMAGE = ROOT / "skills" / "capture_image" / "run.py"
CAPTURE_AUDIO_MAIX = ROOT / "skills" / "capture_audio_maix" / "run.py"
CAPTURE_AUDIO = ROOT / "skills" / "capture_audio" / "run.sh"
CAPTURE_VIDEO = ROOT / "skills" / "capture_video" / "run.sh"


class CapturePathPolicyTest(unittest.TestCase):
    def run_capture(self, command, payload, env_updates=None):
        env = os.environ.copy()
        env.update({key: str(value) for key, value in (env_updates or {}).items()})
        return subprocess.run(
            [str(command)],
            input=json.dumps(payload) if payload is not None else None,
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )

    def test_capture_skills_reject_state_workspace_and_skill_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state = root / "state"
            state.mkdir()
            workspace = root / "home" / "workspace"
            workspace.mkdir(parents=True)
            skill_file = ROOT / "skills" / "capture_audio" / "run.sh"
            cases = [
                (CAPTURE_IMAGE, {"output_path": str(state / "config.json")}, {"NORA_STATE_DIR": str(state)}),
                (CAPTURE_IMAGE, {"output_path": str(state / "frame.jpg")}, {"NORA_STATE_DIR": str(state)}),
                (CAPTURE_IMAGE, {"output_path": str(workspace / "frame.jpg")}, {"PICOCLAW_HOME": str(root / "home")}),
                (CAPTURE_IMAGE, {"output_path": str(skill_file)}, {}),
                (CAPTURE_AUDIO_MAIX, {}, {"SKILL_OUTPUT_PATH": str(state / "capture.wav"), "NORA_STATE_DIR": str(state)}),
                (CAPTURE_AUDIO, {}, {"SKILL_OUTPUT_PATH": str(state / "capture.wav"), "NORA_STATE_DIR": str(state)}),
                (CAPTURE_VIDEO, {}, {"SKILL_OUTPUT_PATH": str(state / "clip.mp4"), "NORA_STATE_DIR": str(state)}),
            ]
            for command, payload, env_updates in cases:
                with self.subTest(command=command.name, env=env_updates):
                    proc = self.run_capture(command, payload, env_updates)
                    self.assertNotEqual(proc.returncode, 0, proc.stdout)
                    self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertFalse((state / "config.json").exists())
            self.assertFalse((workspace / "frame.jpg").exists())

    def test_capture_image_writes_only_to_dedicated_media_and_refuses_overwrite_or_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake = root / "fake"
            (fake / "maix").mkdir(parents=True)
            (fake / "maix" / "__init__.py").write_text(
                "class _Image:\n"
                "    def save(self, path):\n"
                "        with open(path, 'wb') as handle: handle.write(b'jpeg')\n"
                "class _Camera:\n"
                "    def __init__(self, *args, **kwargs): pass\n"
                "    def read(self): return _Image()\n"
                "class _Cam: Camera = _Camera\n"
                "camera = _Cam()\n"
                "image = type('Image', (), {})()\n")
            state = root / "state"
            media = state / "media"
            media.mkdir(parents=True)
            env = {"NORA_STATE_DIR": str(state), "PYTHONPATH": str(fake)}
            out = media / "frame.jpg"
            proc = self.run_capture(CAPTURE_IMAGE, {"output_path": str(out)}, env)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["status"], "success")
            self.assertEqual(out.read_bytes(), b"jpeg")
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)

            again = self.run_capture(CAPTURE_IMAGE, {"output_path": str(out)}, env)
            self.assertNotEqual(again.returncode, 0)
            self.assertEqual(out.read_bytes(), b"jpeg")

            victim = root / "victim.jpg"
            victim.write_bytes(b"original")
            link = media / "link.jpg"
            link.symlink_to(victim)
            symlink = self.run_capture(CAPTURE_IMAGE, {"output_path": str(link)}, env)
            self.assertNotEqual(symlink.returncode, 0)
            self.assertEqual(victim.read_bytes(), b"original")

    def test_capture_video_uses_capture_root_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            ffmpeg = bin_dir / "ffmpeg"
            ffmpeg.write_text("#!/bin/sh\nfor last; do :; done\nprintf video > \"$last\"\nexit 0\n")
            ffmpeg.chmod(0o755)
            capture_dir = root / "capture"
            capture_dir.mkdir()
            out = capture_dir / "clip.mp4"
            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "NORA_CAPTURE_DIR": str(capture_dir),
                "SKILL_DURATION": "1",
                "SKILL_FPS": "5",
                "SKILL_OUTPUT_PATH": str(out),
            }
            proc = self.run_capture(CAPTURE_VIDEO, {}, env)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["status"], "success")
            self.assertEqual(out.read_bytes(), b"video")
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
            self.assertEqual(
                [path.name for path in capture_dir.iterdir() if path.name.endswith(".log")],
                [],
            )
            again = self.run_capture(CAPTURE_VIDEO, {}, env)
            self.assertNotEqual(again.returncode, 0)
            self.assertEqual(out.read_bytes(), b"video")

    def test_capture_rejects_symlinked_trusted_roots_and_components(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake = self.make_fake_maix(root)
            real = root / "real_capture"
            real.mkdir()
            link = root / "capture_link"
            link.symlink_to(real)
            env = {"NORA_TRUSTED_ROOTS": str(link), "PYTHONPATH": str(fake)}
            for out in (link / "frame.jpg", real / "frame.jpg"):
                with self.subTest(out=str(out)):
                    proc = self.run_capture(CAPTURE_IMAGE, {"output_path": str(out)}, env)
                    self.assertNotEqual(proc.returncode, 0, proc.stdout)
                    self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertFalse((real / "frame.jpg").exists())

            trusted = root / "trusted"
            trusted.mkdir()
            loop = trusted / "loop"
            loop.symlink_to(trusted)
            env = {"NORA_TRUSTED_ROOTS": str(trusted), "PYTHONPATH": str(fake)}
            proc = self.run_capture(CAPTURE_IMAGE, {"output_path": str(loop / "frame.jpg")}, env)
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertFalse((trusted / "frame.jpg").exists())

    def test_capture_skills_do_not_trust_tmpdir_nora(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake = self.make_fake_maix(root)
            attacker = root / "attacker"
            (attacker / "nora").mkdir(parents=True)
            base_env = {
                "TMPDIR": str(attacker),
                "TMP": str(attacker),
                "TEMP": str(attacker),
                "PYTHONPATH": str(fake),
            }
            cases = (
                (CAPTURE_IMAGE, {"output_path": str(attacker / "nora" / "frame.jpg")}, {}),
                (CAPTURE_IMAGE, {"output_path": str(attacker / "nora" / "vision_sync.jpg")}, {}),
                (CAPTURE_AUDIO_MAIX, {}, {"SKILL_OUTPUT_PATH": str(attacker / "nora" / "audio.wav")}),
                (CAPTURE_AUDIO, {}, {"SKILL_OUTPUT_PATH": str(attacker / "nora" / "audio.wav")}),
                (CAPTURE_VIDEO, {}, {"SKILL_OUTPUT_PATH": str(attacker / "nora" / "clip.mp4")}),
            )
            for command, payload, env_updates in cases:
                with self.subTest(command=command.name, payload=payload, env=env_updates):
                    proc = self.run_capture(
                        command, payload, {**base_env, **env_updates},
                    )
                    self.assertNotEqual(proc.returncode, 0, proc.stdout)
                    result = json.loads(proc.stdout)
                    self.assertEqual(result["status"], "error")
                    self.assertIn("outside the allowed capture directories", result["message"])
            self.assertEqual(
                sorted(path.name for path in (attacker / "nora").iterdir()),
                [],
            )

    def test_capture_creates_missing_subdirs_inside_trusted_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake = self.make_fake_maix(root)
            capture_root = root / "capture_root"
            out = capture_root / "nested" / "deeper" / "frame.jpg"
            env = {"NORA_CAPTURE_DIR": str(capture_root), "PYTHONPATH": str(fake)}
            proc = self.run_capture(CAPTURE_IMAGE, {"output_path": str(out)}, env)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["status"], "success")
            self.assertEqual(out.read_bytes(), b"jpeg")
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
            self.assertEqual(
                stat.S_IMODE((capture_root / "nested" / "deeper").stat().st_mode),
                0o700,
            )

    def test_capture_legacy_symlink_cannot_invert_into_protected_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake = self.make_fake_maix(root)
            state = root / "state"
            delivery = state / "delivery" / "proposal_1_0"
            delivery.mkdir(parents=True)
            victim = delivery / "victim.jpg"
            victim.write_bytes(b"original")
            legacy_candidates = (
                "/tmp/test_capture.jpg",
                "/tmp/test_photo.jpg",
                "/tmp/sync_frame.jpg",
                "/tmp/frame.jpg",
            )
            legacy = next(
                (path for path in legacy_candidates if not os.path.lexists(path)),
                None,
            )
            if legacy is None:
                self.skipTest("all capture legacy paths are in use")
            os.symlink(victim, legacy)
            try:
                env = {"NORA_TRUSTED_ROOTS": str(state), "PYTHONPATH": str(fake)}
                proc = self.run_capture(CAPTURE_IMAGE, {"output_path": str(victim)}, env)
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertEqual(json.loads(proc.stdout)["status"], "error")
                self.assertEqual(victim.read_bytes(), b"original")
                proc = self.run_capture(CAPTURE_IMAGE, {"output_path": legacy}, env)
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertEqual(json.loads(proc.stdout)["status"], "error")
                self.assertEqual(victim.read_bytes(), b"original")
            finally:
                if os.path.lexists(legacy):
                    os.unlink(legacy)

    def test_capture_video_rejects_bad_duration_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            capture_dir = root / "capture"
            capture_dir.mkdir()
            out = capture_dir / "clip.mp4"
            base_env = {
                "NORA_CAPTURE_DIR": str(capture_dir),
                "SKILL_FPS": "5",
                "SKILL_OUTPUT_PATH": str(out),
            }
            for duration in ("0", "51", "300", "1.5", "1e1", "1_0"):
                with self.subTest(duration=duration):
                    env = dict(base_env, SKILL_DURATION=duration)
                    proc = self.run_capture(CAPTURE_VIDEO, {}, env)
                    self.assertNotEqual(proc.returncode, 0, proc.stdout)
                    result = json.loads(proc.stdout)
                    self.assertEqual(result["status"], "error")
                    self.assertIn("duration", result["message"])
                    self.assertFalse(out.exists())

    def make_fake_maix(self, root):
        fake = root / "fake"
        (fake / "maix").mkdir(parents=True)
        (fake / "maix" / "__init__.py").write_text(
            "class _Image:\n"
            "    def save(self, path):\n"
            "        with open(path, 'wb') as handle: handle.write(b'jpeg')\n"
            "class _Camera:\n"
            "    def __init__(self, *args, **kwargs): pass\n"
            "    def read(self): return _Image()\n"
            "class _Cam: Camera = _Camera\n"
            "camera = _Cam()\n"
            "image = type('Image', (), {})()\n")
        return fake


LOCAL_LEARN = ROOT / "skills" / "local_learn" / "run.py"


class LocalLearnPolicyTest(unittest.TestCase):
    def run_learn(self, payload, env_updates=None):
        env = os.environ.copy()
        env.update({key: str(value) for key, value in (env_updates or {}).items()})
        return subprocess.run(
            [str(LOCAL_LEARN)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )

    def test_local_learn_confines_writes_and_rejects_protected_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state = root / "state"
            state.mkdir()
            home = root / "home"
            workspace = home / "workspace"
            workspace.mkdir(parents=True)
            env = {
                "NORA_STATE_DIR": str(state),
                "NORA_TRUSTED_ROOTS": str(root),
                "PICOCLAW_HOME": str(home),
            }
            samples = [[1.0, 2.0], [2.0, 3.0]]
            labels = ["healthy", "diseased"]
            good = state / "local_learn" / "models" / "nested" / "model.json"
            proc = self.run_learn({
                "samples": samples,
                "labels": labels,
                "save_path": str(good),
            }, env)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["status"], "success")
            self.assertTrue(good.is_file())
            self.assertEqual(stat.S_IMODE(good.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((state / "local_learn").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((state / "local_learn" / "models").stat().st_mode), 0o700)

            proposals_db = state / "proposals.db"
            proposals_db.write_bytes(b"original-db")
            program_yaml = workspace / "program.yaml"
            program_yaml.write_bytes(b"original-yaml")
            equipment = workspace / "equipment.json"
            equipment.write_bytes(b"original-json")
            model_root = state / "local_learn" / "models"
            nested_equipment = model_root / "equipment.json"
            nested_equipment.write_bytes(b"original-equipment")
            bad_paths = (
                state / "model.json",
                proposals_db,
                state / "delivery" / "proposal_1_0" / "victim.json",
                workspace / "model.json",
                program_yaml,
                equipment,
                nested_equipment,
                model_root / "program.yaml",
                model_root / "config.json",
                model_root,
            )
            for bad in bad_paths:
                with self.subTest(save_path=str(bad)):
                    proc = self.run_learn({
                        "samples": samples,
                        "labels": labels,
                        "save_path": str(bad),
                    }, env)
                    self.assertNotEqual(proc.returncode, 0, proc.stdout)
                    self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertEqual(proposals_db.read_bytes(), b"original-db")
            self.assertEqual(program_yaml.read_bytes(), b"original-yaml")
            self.assertEqual(equipment.read_bytes(), b"original-json")
            self.assertEqual(nested_equipment.read_bytes(), b"original-equipment")
            self.assertFalse((state / "model.json").exists())
            self.assertFalse((state / "delivery").exists())
            self.assertFalse((workspace / "model.json").exists())
            self.assertFalse((model_root / "program.yaml").exists())
            self.assertFalse((model_root / "config.json").exists())

    def test_local_learn_validates_samples_before_mkdir_and_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state = root / "state"
            state.mkdir()
            env = {"NORA_STATE_DIR": str(state)}
            save = state / "local_learn" / "models" / "model.json"
            invalid_payloads = (
                {"samples": [], "labels": [], "save_path": str(save)},
                {"samples": "abc", "labels": "abc", "save_path": str(save)},
                {"samples": [[1.0]], "labels": ["a", "b"], "save_path": str(save)},
                {"samples": [["bad"]], "labels": ["a"], "save_path": str(save)},
                {"samples": [[float("nan")]], "labels": ["a"], "save_path": str(save)},
                {"samples": [[1.0], [2.0, 3.0]], "labels": ["a", "b"], "save_path": str(save)},
            )
            for payload in invalid_payloads:
                with self.subTest(payload=payload):
                    proc = self.run_learn(payload, env)
                    self.assertNotEqual(proc.returncode, 0, proc.stdout)
                    self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertFalse((state / "local_learn").exists())

            link_state = root / "link_state"
            real_dir = link_state / "real"
            real_dir.mkdir(parents=True)
            (link_state / "local_learn").symlink_to(real_dir)
            linked_save = link_state / "local_learn" / "models" / "model.json"
            proc = self.run_learn({
                "samples": [[1.0]],
                "labels": ["a"],
                "save_path": str(linked_save),
            }, {"NORA_STATE_DIR": str(link_state)})
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertFalse((real_dir / "models").exists())

            state_target = root / "state_target"
            models = state_target / "local_learn" / "models"
            models.mkdir(parents=True)
            target = models / "target.json"
            target.write_bytes(b"original-target")
            model_link = models / "model.json"
            model_link.symlink_to(target)
            proc = self.run_learn({
                "samples": [[1.0]],
                "labels": ["a"],
                "save_path": str(model_link),
            }, {"NORA_STATE_DIR": str(state_target)})
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertEqual(json.loads(proc.stdout)["status"], "error")
            self.assertEqual(target.read_bytes(), b"original-target")

    def test_local_learn_default_path_uses_fixed_nora_directory_not_tmpdir(self):
        expected = pathlib.Path("/tmp/nora/local_learn/models/local_learn_model.json")
        existing = expected.is_file()
        original = expected.read_bytes() if existing else None
        original_mode = stat.S_IMODE(expected.stat().st_mode) if existing else None
        parents = (
            pathlib.Path("/tmp/nora/local_learn/models"),
            pathlib.Path("/tmp/nora/local_learn"),
            pathlib.Path("/tmp/nora"),
        )
        missing_parents = [path for path in parents if not path.exists()]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                attacker = pathlib.Path(tmp) / "attacker"
                (attacker / "nora").mkdir(parents=True)
                env = {"TMPDIR": str(attacker), "TMP": str(attacker), "TEMP": str(attacker)}
                proc = self.run_learn({"samples": [[1.0]], "labels": ["a"]}, env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                result = json.loads(proc.stdout)
                self.assertEqual(result["status"], "success")
                self.assertEqual(result["model_path"], str(expected))
                self.assertTrue(expected.is_file())
                self.assertFalse((attacker / "nora" / "local_learn").exists())

                bad_path = attacker / "nora" / "local_learn" / "models" / "model.json"
                proc = self.run_learn({
                    "samples": [[1.0]],
                    "labels": ["a"],
                    "save_path": str(bad_path),
                }, env)
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertEqual(json.loads(proc.stdout)["status"], "error")
                self.assertFalse(bad_path.exists())
        finally:
            if existing:
                expected.write_bytes(original)
                if original_mode is not None:
                    os.chmod(expected, original_mode)
            else:
                if expected.is_file() or expected.is_symlink():
                    expected.unlink()
                for path in missing_parents:
                    try:
                        path.rmdir()
                    except OSError:
                        pass


if __name__ == "__main__":
    unittest.main()
