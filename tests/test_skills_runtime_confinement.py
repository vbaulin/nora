"""Targeted hardening tests for skill runtime root confinement and safety."""

import json
import math
import os
import subprocess
import sys
import wave
from pathlib import Path


SKILLS = Path(__file__).resolve().parents[1] / "skills"


def clean_env(**overrides):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("NORA_") or key in (
            "TMPDIR", "TEMP", "TMP", "PICOCLAW_OUTBOX", "PICOCLAW_HOME",
        ):
            env.pop(key, None)
    env.update({k: str(v) for k, v in overrides.items()})
    return env


def run_python_skill(name, payload, env):
    return subprocess.run(
        [sys.executable, str(SKILLS / name / "run.py")],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=20,
    )


def run_shell_skill(name, env):
    return subprocess.run(
        ["sh", str(SKILLS / name / "run.sh")],
        input="{}",
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
    )


def strict_json(text):
    return json.loads(
        text,
        parse_constant=lambda token: (_ for _ in ()).throw(ValueError(token)),
    )


def parse_stdout_json(proc):
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, proc.stdout + proc.stderr
    return strict_json(lines[-1])


def write_wav(path):
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(8000)
        handle.writeframes(b"\x00\x00" * 16)


def write_fake_maix(tmp_path):
    package = tmp_path / "fake_modules" / "maix"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "class _Image:\n"
        "    def save(self, path):\n"
        "        with open(path, 'wb') as fh:\n"
        "            fh.write(b'\\xff\\xd8\\xff\\xd9fakejpeg')\n"
        "class _Camera:\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        pass\n"
        "    def read(self):\n"
        "        return _Image()\n"
        "class _CameraModule:\n"
        "    Camera = _Camera\n"
        "camera = _CameraModule()\n"
        "image = object()\n",
        encoding="utf-8",
    )
    return package.parent


def test_monitor_summary_finite_json_and_symlinks(tmp_path):
    journals = tmp_path / "journals"
    journals.mkdir()
    journal = journals / "growth.jsonl"
    journal.write_text(
        "\n".join([
            '{"timestamp":"t1","result":{"object_count":1}}',
            '{"result":{"object_count":NaN}}',
            '{"result":{"object_count":Infinity}}',
            '{"result":{"object_count":1e400}}',
            '{"result":{"object_count":"NaN"}}',
            '{"timestamp":"t2","result":{"object_count":3}}',
        ]) + "\n",
        encoding="utf-8",
    )
    env = clean_env(NORA_JOURNAL_DIRS=journals)
    proc = run_python_skill(
        "monitor_summary", {"journal_path": str(journal), "tail": 10}, env
    )
    assert proc.returncode == 0
    assert "NaN" not in proc.stdout and "Infinity" not in proc.stdout
    result = parse_stdout_json(proc)
    assert result["status"] == "success"
    trend = result["trends"]["object_count"]
    assert trend["samples"] == 2
    assert all(math.isfinite(value) for value in (
        trend["first"], trend["last"], trend["min"], trend["max"], trend["delta"]
    ))

    zero = run_python_skill(
        "monitor_summary", {"journal_path": str(journal), "tail": 0}, env
    )
    assert zero.returncode == 0
    zero_result = parse_stdout_json(zero)
    assert zero_result["count"] == 0 and zero_result["trends"] == {}

    link_file = journals / "link.jsonl"
    link_file.symlink_to(journal)
    linked = run_python_skill(
        "monitor_summary", {"journal_path": str(link_file), "tail": 10}, env
    )
    assert linked.returncode == 1
    assert parse_stdout_json(linked)["status"] == "error"

    real_root = tmp_path / "real_journals"
    real_root.mkdir()
    real_journal = real_root / "growth.jsonl"
    real_journal.write_text('{"result":{"object_count":2}}\n', encoding="utf-8")
    link_root = tmp_path / "link_journals"
    link_root.symlink_to(real_root, target_is_directory=True)
    proc_link_root = run_python_skill(
        "monitor_summary",
        {"journal_path": str(link_root / "growth.jsonl"), "tail": 10},
        clean_env(NORA_JOURNAL_DIRS=link_root),
    )
    assert proc_link_root.returncode == 1


def test_audio_event_detect_tmpdir_and_symlinks(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    audio = root / "audio.wav"
    write_wav(audio)
    attacker = tmp_path / "attacker"
    (attacker / "nora").mkdir(parents=True)
    evil = attacker / "nora" / "evil.wav"
    write_wav(evil)

    tmpdir_proc = run_python_skill(
        "audio_event_detect",
        {"audio_path": str(evil)},
        clean_env(TMPDIR=attacker),
    )
    assert tmpdir_proc.returncode == 1

    link_file = root / "link.wav"
    link_file.symlink_to(audio)
    file_proc = run_python_skill(
        "audio_event_detect",
        {"audio_path": str(link_file)},
        clean_env(NORA_TRUSTED_ROOTS=root),
    )
    assert file_proc.returncode == 1

    link_root = tmp_path / "rootlink"
    link_root.symlink_to(root, target_is_directory=True)
    root_proc = run_python_skill(
        "audio_event_detect",
        {"audio_path": str(link_root / "audio.wav")},
        clean_env(NORA_TRUSTED_ROOTS=link_root),
    )
    assert root_proc.returncode == 1

    dir_proc = run_python_skill(
        "audio_event_detect",
        {"audio_path": str(root)},
        clean_env(NORA_TRUSTED_ROOTS=root),
    )
    assert dir_proc.returncode == 1

    ok = run_python_skill(
        "audio_event_detect",
        {"audio_path": str(audio)},
        clean_env(NORA_TRUSTED_ROOTS=root),
    )
    assert ok.returncode == 0
    assert parse_stdout_json(ok)["status"] == "success"


def test_audio_interaction_stop_safety_and_validation(tmp_path):
    root = tmp_path / "root"
    root.mkdir()

    (root / "stop.wav.pid").write_text("1\n", encoding="utf-8")
    pid_one = run_shell_skill(
        "audio_interaction",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_ACTION="stop",
            SKILL_OUTPUT_PATH=root / "stop.wav",
        ),
    )
    assert pid_one.returncode == 1
    assert "greater than 1" in parse_stdout_json(pid_one)["message"]

    (root / "huge.wav.pid").write_text("9" * 30, encoding="utf-8")
    huge = run_shell_skill(
        "audio_interaction",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_ACTION="stop",
            SKILL_OUTPUT_PATH=root / "huge.wav",
        ),
    )
    assert huge.returncode == 1

    real_pid = root / "real.pid"
    real_pid.write_text("123\n", encoding="utf-8")
    symlink_pid = root / "sym.wav.pid"
    symlink_pid.symlink_to(real_pid)
    symlink_proc = run_shell_skill(
        "audio_interaction",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_ACTION="stop",
            SKILL_OUTPUT_PATH=root / "sym.wav",
        ),
    )
    assert symlink_proc.returncode == 1
    assert "symlink" in parse_stdout_json(symlink_proc)["message"]

    unicode_duration = run_shell_skill(
        "audio_interaction",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_ACTION="record",
            SKILL_DURATION="\u0663",
            SKILL_OUTPUT_PATH=root / "rec.wav",
        ),
    )
    assert unicode_duration.returncode == 1
    assert "duration" in parse_stdout_json(unicode_duration)["message"]

    root_path = run_shell_skill(
        "audio_interaction",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_ACTION="stop",
            SKILL_OUTPUT_PATH=root,
        ),
    )
    assert root_path.returncode == 1

    missing = root / "new" / "sub" / "rec.wav"
    missing_proc = run_shell_skill(
        "audio_interaction",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_ACTION="stop",
            SKILL_OUTPUT_PATH=missing,
        ),
    )
    assert missing_proc.returncode == 1
    assert missing.parent.is_dir()
    assert "outside allowed" not in parse_stdout_json(missing_proc)["message"]


def test_fast_capture_ascii_dimensions_and_root_checks(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    unicode_proc = run_shell_skill(
        "fast_capture",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_OUTPUT=root / "cap.jpg",
            SKILL_WIDTH="\u00b2",
            SKILL_HEIGHT="1080",
        ),
    )
    assert unicode_proc.returncode == 1
    assert "positive integers" in parse_stdout_json(unicode_proc)["message"]

    root_proc = run_shell_skill(
        "fast_capture",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_OUTPUT=root,
            SKILL_WIDTH="100",
            SKILL_HEIGHT="100",
        ),
    )
    assert root_proc.returncode == 1

    link_root = tmp_path / "rootlink"
    link_root.symlink_to(root, target_is_directory=True)
    link_proc = run_shell_skill(
        "fast_capture",
        clean_env(
            NORA_TRUSTED_ROOTS=link_root,
            SKILL_OUTPUT=link_root / "cap.jpg",
            SKILL_WIDTH="100",
            SKILL_HEIGHT="100",
        ),
    )
    assert link_proc.returncode == 1


def test_native_compile_validates_libs_and_source_before_dirs(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    source = root / "main.cpp"
    source.write_text("int main(){return 0;}\n", encoding="utf-8")
    outdir = root / "created"
    libs_proc = run_shell_skill(
        "native_compile",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_SOURCE_FILE=source,
            SKILL_OUTPUT_BIN=outdir / "bin",
            SKILL_LIBS="-lm;touch /tmp/lib_injection",
        ),
    )
    assert libs_proc.returncode == 1
    assert parse_stdout_json(libs_proc)["status"] == "error"
    assert not outdir.exists()

    symlink_source = root / "link.cpp"
    symlink_source.symlink_to(source)
    source_proc = run_shell_skill(
        "native_compile",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_SOURCE_FILE=symlink_source,
            SKILL_OUTPUT_BIN=root / "bin",
        ),
    )
    assert source_proc.returncode == 1

    root_proc = run_shell_skill(
        "native_compile",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_SOURCE_FILE=root,
            SKILL_OUTPUT_BIN=root / "bin",
        ),
    )
    assert root_proc.returncode == 1


def test_tpu_feature_extract_rejects_tmpdir_and_symlinks(tmp_path):
    root = tmp_path / "root"
    models = root / "models"
    models.mkdir(parents=True)
    image = root / "image.jpg"
    image.write_bytes(b"\xff\xd8\xff\xd9data")
    model = models / "model.cvimodel"
    model.write_bytes(b"model")
    attacker = tmp_path / "attacker"
    (attacker / "nora").mkdir(parents=True)
    evil = attacker / "nora" / "evil.jpg"
    evil.write_bytes(b"\xff\xd8\xff\xd9evil")

    tmpdir_proc = run_shell_skill(
        "tpu_feature_extract",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            TMPDIR=attacker,
            SKILL_IMAGE_PATH=evil,
            SKILL_MODEL_PATH=model,
        ),
    )
    assert tmpdir_proc.returncode == 1

    link_image = root / "link.jpg"
    link_image.symlink_to(image)
    link_proc = run_shell_skill(
        "tpu_feature_extract",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_IMAGE_PATH=link_image,
            SKILL_MODEL_PATH=model,
        ),
    )
    assert link_proc.returncode == 1

    link_model = models / "link.cvimodel"
    link_model.symlink_to(model)
    model_link_proc = run_shell_skill(
        "tpu_feature_extract",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_IMAGE_PATH=image,
            SKILL_MODEL_PATH=link_model,
        ),
    )
    assert model_link_proc.returncode == 1

    root_proc = run_shell_skill(
        "tpu_feature_extract",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_IMAGE_PATH=root,
            SKILL_MODEL_PATH=model,
        ),
    )
    assert root_proc.returncode == 1

    valid_proc = run_shell_skill(
        "tpu_feature_extract",
        clean_env(
            NORA_TRUSTED_ROOTS=root,
            SKILL_IMAGE_PATH=image,
            SKILL_MODEL_PATH=model,
        ),
    )
    assert valid_proc.returncode == 1
    valid = parse_stdout_json(valid_proc)
    assert valid["status"] == "unsupported"


def test_vision_state_sync_confinement_and_atomic_staging(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "real").mkdir()
    (root / "linkdir").symlink_to(root / "real", target_is_directory=True)
    link_root = tmp_path / "rootlink"
    link_root.symlink_to(root, target_is_directory=True)
    attacker = tmp_path / "attacker"
    (attacker / "nora").mkdir(parents=True)

    for image_path, env in (
        (root, clean_env(NORA_TRUSTED_ROOTS=root)),
        (attacker / "nora" / "x.jpg", clean_env(TMPDIR=attacker)),
        (link_root / "x.jpg", clean_env(NORA_TRUSTED_ROOTS=link_root)),
        (root / "linkdir" / "x.jpg", clean_env(NORA_TRUSTED_ROOTS=root)),
    ):
        proc = run_shell_skill(
            "vision_state_sync",
            dict(env, SKILL_IMAGE_PATH=image_path),
        )
        assert proc.returncode == 1
        assert parse_stdout_json(proc)["status"] == "error"

    fake_modules = write_fake_maix(tmp_path)
    target = root / "media" / "custom.jpg"
    env = clean_env(
        NORA_TRUSTED_ROOTS=root,
        PYTHONPATH=fake_modules,
        SKILL_IMAGE_PATH=target,
        SKILL_MODEL_PATH=root / "missing.cvimodel",
    )
    first = run_shell_skill("vision_state_sync", env)
    assert first.returncode == 1
    first_json = parse_stdout_json(first)
    assert first_json["status"] == "partial"
    assert first_json["capture"]["status"] == "success"
    assert first_json["capture"]["path"] == str(target)
    assert target.read_bytes() == b"\xff\xd8\xff\xd9fakejpeg"
    assert [p.name for p in target.parent.iterdir()] == ["custom.jpg"]

    target.write_bytes(b"OLD")
    second = run_shell_skill("vision_state_sync", env)
    assert second.returncode == 1
    second_json = parse_stdout_json(second)
    assert second_json["capture"]["status"] == "success"
    assert target.read_bytes() == b"\xff\xd8\xff\xd9fakejpeg"
    assert [p.name for p in target.parent.iterdir()] == ["custom.jpg"]


def test_observe_scene_confinement_and_atomic_staging(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    link_root = tmp_path / "rootlink"
    link_root.symlink_to(root, target_is_directory=True)

    root_as_output = run_shell_skill(
        "observe_scene",
        clean_env(NORA_TRUSTED_ROOTS=root, SKILL_OUTPUT_DIR=root),
    )
    assert root_as_output.returncode == 1
    assert parse_stdout_json(root_as_output)["status"] == "error"

    link_output = run_shell_skill(
        "observe_scene",
        clean_env(NORA_TRUSTED_ROOTS=link_root, SKILL_OUTPUT_DIR=link_root / "obs"),
    )
    assert link_output.returncode == 1

    fake_modules = write_fake_maix(tmp_path)
    output_dir = root / "obs" / "new"
    env = clean_env(
        NORA_TRUSTED_ROOTS=root,
        PYTHONPATH=fake_modules,
        SKILL_OUTPUT_DIR=output_dir,
        SKILL_MODEL_PATH=root / "missing.cvimodel",
    )
    proc = run_shell_skill("observe_scene", env)
    assert proc.returncode == 1
    result = parse_stdout_json(proc)
    assert result["status"] == "partial"
    assert result["capture"]["status"] == "success"
    image = Path(result["image_path"])
    assert image.is_file()
    assert result["capture"]["path"] == str(image)
    assert [p.name for p in output_dir.iterdir()] == [image.name]
