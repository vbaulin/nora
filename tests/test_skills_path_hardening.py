"""Targeted regression tests for skill media/model path hardening."""

import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


SKILLS = Path(__file__).resolve().parents[1] / "skills"


def clean_env(**overrides):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("NORA_") or key in ("TMPDIR", "TEMP", "TMP"):
            env.pop(key, None)
    env.update({key: str(value) for key, value in overrides.items()})
    return env


def stringify_paths(value):
    if isinstance(value, dict):
        return {key: stringify_paths(item) for key, item in value.items()}
    if isinstance(value, Path):
        return str(value)
    return value


def load_python_skill(relative_path, name):
    path = SKILLS / relative_path
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def run_skill(command, payload, env):
    return subprocess.run(
        command,
        input=json.dumps(stringify_paths(payload)) if payload is not None else "{}",
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
    )


def test_tmpdir_is_not_trusted_as_media_or_model_root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    model = root / "model.cvimodel"
    model.write_bytes(b"model")
    image = root / "image.jpg"
    image.write_bytes(b"\xff\xd8\xff\xd9data")
    attacker = tmp_path / "attacker"
    (attacker / "nora").mkdir(parents=True)
    evil_image = attacker / "nora" / "evil.jpg"
    evil_image.write_bytes(b"\xff\xd8\xff\xd9evil")
    evil_model = attacker / "nora" / "evil.cvimodel"
    evil_model.write_bytes(b"evil-model")

    base_env = clean_env(TMPDIR=attacker)
    rooted_env = clean_env(NORA_TRUSTED_ROOTS=root, TMPDIR=attacker)

    cases = [
        (
            "agri_color_index",
            [sys.executable, SKILLS / "agri_color_index/run.py"],
            {"image_path": evil_image},
            base_env,
            "outside allowed media roots",
        ),
        (
            "agri_disease_scan",
            ["sh", SKILLS / "agri_disease_scan/run.sh"],
            None,
            clean_env(
                NORA_TRUSTED_ROOTS=root,
                TMPDIR=attacker,
                SKILL_MODEL_PATH=model,
                SKILL_IMAGE_PATH=evil_image,
            ),
            "outside allowed media roots",
        ),
        (
            "run_opencv_detection",
            [sys.executable, SKILLS / "run_opencv_detection/run.py"],
            {"image_path": evil_image, "mode": "test"},
            base_env,
            "outside allowed media roots",
        ),
        (
            "run_tdl_detection",
            [sys.executable, SKILLS / "run_tdl_detection/run.py"],
            {"mode": "fd", "model_path": model, "image_path": evil_image},
            rooted_env,
            "outside allowed media roots",
        ),
        (
            "run_yolo_python",
            [sys.executable, SKILLS / "run_yolo/run.py"],
            {"backend": "maix", "model_path": model, "image_path": evil_image},
            rooted_env,
            "outside allowed media roots",
        ),
        (
            "run_yolo_shell",
            ["sh", SKILLS / "run_yolo/run.sh"],
            {"backend": "maix", "model_path": model, "image_path": evil_image},
            rooted_env,
            "outside allowed media roots",
        ),
        (
            "tpu_detect",
            ["sh", SKILLS / "tpu_detect/run.sh"],
            None,
            clean_env(
                NORA_TRUSTED_ROOTS=root,
                TMPDIR=attacker,
                SKILL_MODEL_PATH=model,
                SKILL_IMAGE_PATH=evil_image,
            ),
            "outside allowed media roots",
        ),
        (
            "tpu_feature_extract",
            ["sh", SKILLS / "tpu_feature_extract/run.sh"],
            None,
            clean_env(
                NORA_TRUSTED_ROOTS=root,
                TMPDIR=attacker,
                SKILL_MODEL_PATH=model,
                SKILL_IMAGE_PATH=evil_image,
            ),
            "outside allowed media roots",
        ),
        (
            "npu_info",
            ["sh", SKILLS / "npu_info/run.sh"],
            None,
            clean_env(TMPDIR=attacker, SKILL_MODEL_PATH=evil_model),
            "outside allowed model roots",
        ),
        (
            "npu_inspect",
            ["sh", SKILLS / "npu_inspect/run.sh"],
            None,
            clean_env(TMPDIR=attacker, SKILL_MODEL_PATH=evil_model),
            "outside allowed model roots",
        ),
        (
            "continuous_learning_cycle",
            [sys.executable, SKILLS / "continuous_learning_cycle/run.sh"],
            {"model_path": evil_model, "max_cycles": 1},
            base_env,
            "outside allowed model roots",
        ),
    ]

    for label, command, payload, env, expected in cases:
        proc = run_skill(command, payload, env)
        output = proc.stdout + proc.stderr
        assert proc.returncode == 1, (label, proc.returncode, output)
        assert expected in output, (label, output)


def test_tpu_fft_rejects_tmpdir_path_before_running_binary(tmp_path):
    copied = tmp_path / "fft_skill"
    copied.mkdir()
    script = copied / "run.sh"
    shutil.copy2(SKILLS / "tpu_fft/run.sh", script)
    binary = copied / "native_fft"
    binary.write_text("#!/bin/sh\necho '{}'\n", encoding="utf-8")
    binary.chmod(0o755)
    attacker = tmp_path / "attacker"
    (attacker / "nora").mkdir(parents=True)
    evil = attacker / "nora" / "evil.raw"
    evil.write_bytes(b"raw")

    proc = run_skill(
        ["sh", script],
        None,
        clean_env(TMPDIR=attacker, SKILL_INPUT_FILE=evil, SKILL_N="16"),
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode == 1, output
    assert "outside allowed media roots" in output, output


def test_symlinked_roots_components_and_files_are_rejected(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    model = root / "model.cvimodel"
    model.write_bytes(b"model")
    image = root / "image.jpg"
    image.write_bytes(b"\xff\xd8\xff\xd9data")
    link_root = tmp_path / "rootlink"
    link_root.symlink_to(root, target_is_directory=True)
    real_dir = root / "realdir"
    real_dir.mkdir()
    real_image = real_dir / "real.jpg"
    real_image.write_bytes(b"\xff\xd8\xff\xd9real")
    link_dir = root / "linkdir"
    link_dir.symlink_to(real_dir, target_is_directory=True)
    link_file = root / "link.jpg"
    link_file.symlink_to(image)
    link_model = root / "link.cvimodel"
    link_model.symlink_to(model)

    cases = [
        (
            "symlink root",
            [sys.executable, SKILLS / "agri_color_index/run.py"],
            {"image_path": link_root / "image.jpg"},
            clean_env(NORA_TRUSTED_ROOTS=link_root),
        ),
        (
            "symlink directory component",
            [sys.executable, SKILLS / "agri_color_index/run.py"],
            {"image_path": link_dir / "real.jpg"},
            clean_env(NORA_TRUSTED_ROOTS=root),
        ),
        (
            "symlink image file",
            [sys.executable, SKILLS / "agri_color_index/run.py"],
            {"image_path": link_file},
            clean_env(NORA_TRUSTED_ROOTS=root),
        ),
        (
            "symlink model file",
            ["sh", SKILLS / "tpu_feature_extract/run.sh"],
            None,
            clean_env(
                NORA_TRUSTED_ROOTS=root,
                SKILL_MODEL_PATH=link_model,
                SKILL_IMAGE_PATH=image,
            ),
        ),
        (
            "symlink trusted root for model",
            ["sh", SKILLS / "npu_info/run.sh"],
            None,
            clean_env(NORA_TRUSTED_ROOTS=link_root, SKILL_MODEL_PATH=link_root / "model.cvimodel"),
        ),
        (
            "symlink root for yolo",
            [sys.executable, SKILLS / "run_yolo/run.py"],
            {"backend": "maix", "model_path": link_root / "model.cvimodel", "image_path": link_root / "image.jpg"},
            clean_env(NORA_TRUSTED_ROOTS=link_root),
        ),
    ]

    for label, command, payload, env in cases:
        proc = run_skill(command, payload, env)
        output = proc.stdout + proc.stderr
        assert proc.returncode == 1, (label, output)
        assert "outside allowed" in output, (label, output)

    agri = load_python_skill("agri_color_index/run.py", "agri_path_hardening")
    assert agri.resolve_roots([str(link_root)]) == []
    assert agri.resolve_roots([str(link_dir)]) == []
    assert agri.resolve_roots([str(root)]) == [os.path.realpath(root)]
    assert agri.has_symlink_component(str(link_file)) is True
    assert agri.has_symlink_component(str(link_dir / "real.jpg")) is True
    assert agri.has_symlink_component(str(root / "image.jpg")) is False


def test_media_roots_use_fixed_tmp_nora_and_ignore_tmpdir(tmp_path, monkeypatch):
    attacker = tmp_path / "attacker"
    (attacker / "nora").mkdir(parents=True)
    for key in list(os.environ):
        if key.startswith("NORA_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TMPDIR", str(attacker))

    modules = [
        load_python_skill("agri_color_index/run.py", "agri_roots_hardening"),
        load_python_skill("run_opencv_detection/run.py", "opencv_roots_hardening"),
        load_python_skill("run_tdl_detection/run.py", "tdl_roots_hardening"),
        load_python_skill("run_yolo/run.py", "yolo_roots_hardening"),
    ]
    attacker_root = os.path.realpath(attacker / "nora")
    fixed_tmp_nora = os.path.realpath("/tmp/nora")

    for module in modules:
        roots = module.media_roots()
        assert attacker_root not in roots
        if module.has_symlink_component("/tmp/nora"):
            assert fixed_tmp_nora not in roots
        else:
            assert fixed_tmp_nora in roots


def test_legacy_paths_are_lexical_and_symlink_targets_are_not_granted(tmp_path):
    base = Path(os.path.realpath(tmp_path))
    legacy = base / "legacy.jpg"
    legacy.write_bytes(b"legacy")
    target = base / "target.jpg"
    target.write_bytes(b"target")
    link_legacy = base / "linklegacy.jpg"
    link_legacy.symlink_to(target)

    agri = load_python_skill("agri_color_index/run.py", "agri_legacy_hardening")
    opencv = load_python_skill("run_opencv_detection/run.py", "opencv_legacy_hardening")
    for module in (agri, opencv):
        confined = module.confined_path
        assert confined(str(legacy), [], (str(legacy),)) == os.path.normpath(str(legacy))
        assert confined(str(link_legacy), [], (str(link_legacy),)) is None
        assert confined(str(target), [], (str(link_legacy),)) is None
        assert confined(str(legacy), [], (str(link_legacy),)) is None

    tdl = load_python_skill("run_tdl_detection/run.py", "tdl_legacy_hardening")
    assert tdl.confined_read_path(str(legacy), [], (str(legacy),)) == os.path.normpath(str(legacy))
    assert tdl.confined_read_path(str(link_legacy), [], (str(link_legacy),)) is None
    assert tdl.confined_read_path(str(target), [], (str(link_legacy),)) is None

    new_legacy = base / "new_legacy.jpg"
    legacy_dir = base / "legacy_dir"
    legacy_dir.mkdir()
    assert tdl.confined_write_path(str(new_legacy), [], (str(new_legacy),)) == os.path.normpath(str(new_legacy))
    assert tdl.confined_write_path(str(link_legacy), [], (str(link_legacy),)) is None
    assert tdl.confined_write_path(str(target), [], (str(link_legacy),)) is None
    assert tdl.confined_write_path(str(legacy_dir), [], (str(legacy_dir),)) is None

    yolo = load_python_skill("run_yolo/run.py", "yolo_legacy_hardening")
    root = base / "root"
    root.mkdir()
    roots = yolo.resolve_roots([str(root)])
    inside = root / "inside.jpg"
    assert yolo.confined_write_path(str(inside), roots) == os.path.realpath(inside)
    assert yolo.confined_write_path(str(root), roots) is None
    outside_link = base / "outside_link"
    outside_link.symlink_to(root, target_is_directory=True)
    assert yolo.confined_write_path(str(outside_link / "new.jpg"), roots) is None
    inside_link = root / "inside_link.jpg"
    inside_link.symlink_to(target)
    assert yolo.confined_write_path(str(inside_link), roots) is None
