"""The boot script must never delete a skill through its own mount.

A workspace entry is a bind mount of the real skill directory. If the unmount
fails and the entry is then deleted, the skill is deleted with it. The boot
script written by scripts/sync_vineyard_board.sh is run here against a
throwaway tree, with stand-ins for mount, umount and the kernel's mount list.
"""
import os
import re
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SYNC = ROOT / "scripts" / "sync_vineyard_board.sh"


def boot_script():
    text = SYNC.read_text(encoding="utf-8")
    return text.split("<<'MOUNTSH'\n", 1)[1].split("\nMOUNTSH\n", 1)[0] + "\n"


def stage(tmp_path, umount_works=True):
    workspace = tmp_path / "workspace" / "skills"
    real = tmp_path / "real" / "skills"
    mounts = tmp_path / "mounts"
    bin_dir = tmp_path / "bin"
    for folder in (workspace, real, bin_dir):
        folder.mkdir(parents=True)
    mounts.write_text("", encoding="utf-8")
    (real / "observation_time").mkdir()
    (real / "observation_time" / "run.py").write_text("real\n", encoding="utf-8")
    script = boot_script()
    script = script.replace("/root/.picoclaw/workspace/skills", str(workspace))
    script = script.replace("/root/nano-os-agent/skills", str(real))
    script = script.replace("/proc/mounts", str(mounts))
    boot = tmp_path / "S96"
    boot.write_text(script, encoding="utf-8")
    # mount: one more line in the list. umount: one line less, or a failure.
    (bin_dir / "mount").write_text(
        f'#!/bin/sh\necho "card $3 ext4 rw 0 0" >> "{mounts}"\n', encoding="utf-8")
    if umount_works:
        body = (
            f'#!/bin/sh\nawk -v entry="$1" \'$2 == entry && !done {{ done = 1; next }} {{ print }}\' '
            f'"{mounts}" > "{mounts}.new" && mv "{mounts}.new" "{mounts}"\n'
        )
    else:
        body = "#!/bin/sh\nexit 1\n"
    (bin_dir / "umount").write_text(body, encoding="utf-8")
    for name in ("mount", "umount"):
        path = bin_dir / name
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return workspace, real, mounts, boot, bin_dir


def run(boot, bin_dir, action="start"):
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
    return subprocess.run(["sh", str(boot), action], env=env, capture_output=True, text=True, timeout=30)


def mounted(mounts, entry):
    return [line for line in mounts.read_text(encoding="utf-8").splitlines() if line.split()[1] == str(entry)]


def test_an_entry_that_cannot_be_unmounted_is_left_alone(tmp_path):
    workspace, real, mounts, boot, bin_dir = stage(tmp_path, umount_works=False)
    entry = workspace / "observation_time"
    entry.mkdir()
    # What the mount shows: the skill's own file.
    (entry / "run.py").write_text("real\n", encoding="utf-8")
    mounts.write_text(f"card {entry} ext4 rw 0 0\n", encoding="utf-8")

    result = run(boot, bin_dir)

    assert result.returncode == 0, result.stderr
    assert (entry / "run.py").read_text(encoding="utf-8") == "real\n"
    assert "still mounted" in result.stderr
    assert len(mounted(mounts, entry)) == 1


def test_a_stale_copy_is_replaced_by_one_mount(tmp_path):
    workspace, real, mounts, boot, bin_dir = stage(tmp_path)
    entry = workspace / "observation_time"
    entry.mkdir()
    (entry / "old_copy.py").write_text("stale\n", encoding="utf-8")

    result = run(boot, bin_dir)

    assert result.returncode == 0, result.stderr
    assert not (entry / "old_copy.py").exists()
    assert len(mounted(mounts, entry)) == 1
    assert (workspace / "observation-time").is_symlink()


def test_stacked_mounts_are_all_released_before_mounting_again(tmp_path):
    workspace, real, mounts, boot, bin_dir = stage(tmp_path)
    entry = workspace / "observation_time"
    entry.mkdir()
    mounts.write_text(f"card {entry} ext4 rw 0 0\n" * 2, encoding="utf-8")

    result = run(boot, bin_dir)

    assert result.returncode == 0, result.stderr
    assert len(mounted(mounts, entry)) == 1

    assert run(boot, bin_dir, "stop").returncode == 0
    assert mounted(mounts, entry) == []


def test_the_entry_that_is_the_skill_itself_is_never_deleted(tmp_path):
    """No line in the mount list, yet the entry is the very same directory."""
    workspace, real, mounts, boot, bin_dir = stage(tmp_path)
    os.rmdir(workspace)
    os.symlink(real, workspace)

    result = run(boot, bin_dir)

    assert result.returncode == 0, result.stderr
    assert (real / "observation_time" / "run.py").read_text(encoding="utf-8") == "real\n"


def test_both_copies_of_the_loop_ask_before_deleting():
    text = SYNC.read_text(encoding="utf-8")
    deletions = [match.start() for match in re.finditer(r'rm -rf "\$(entry|link)"', text)]
    assert len(deletions) == 4
    for position in deletions:
        assert "shows_real_skill" in text[max(0, position - 260):position]
    assert 'umount "/root/.picoclaw/workspace/skills/$skill" 2>/dev/null || true' not in text
