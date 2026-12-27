#!/bin/sh
# promote_skill/run.sh — validate a snapshot of a draft skill, then install it atomically.
set -eu

CANDIDATE="${SKILL_CANDIDATE_PATH:-}"
TARGET_NAME="${SKILL_TARGET_NAME:-}"
BASE_DIR="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
VALIDATOR="${BASE_DIR}/validate_skill/run.py"

fail() {
    python3 - "$1" "${2:-}" "${3:-}" <<'PY'
import json, sys
payload = {"status": "error", "message": sys.argv[1]}
if sys.argv[2]:
    payload["target_path"] = sys.argv[2]
if sys.argv[3]:
    payload["target_name"] = sys.argv[3]
print(json.dumps(payload))
PY
    exit 1
}

# Strip trailing slashes before checking -L: "link/" is not reported as a link.
while [ "$CANDIDATE" != "/" ] && [ "${CANDIDATE%/}" != "$CANDIDATE" ]; do
    CANDIDATE="${CANDIDATE%/}"
done

if [ -z "$CANDIDATE" ] || [ -z "$TARGET_NAME" ]; then
    fail "candidate_path and target_name are required"
fi

case "$TARGET_NAME" in
    ""|-*|.*|*[!A-Za-z0-9_-]*)
        fail "target_name must be alphanumeric/underscore/hyphen"
        ;;
esac

if [ ! -e "$CANDIDATE" ] || [ -L "$CANDIDATE" ] || [ ! -d "$CANDIDATE" ]; then
    fail "candidate skill directory or SKILL.md missing"
fi
if [ ! -f "$CANDIDATE/SKILL.md" ] || [ -L "$CANDIDATE/SKILL.md" ]; then
    fail "candidate skill directory or SKILL.md missing"
fi

exec python3 - "$CANDIDATE" "$TARGET_NAME" "$BASE_DIR" "$VALIDATOR" <<'PY'
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile

CANDIDATE, TARGET_NAME, BASE_DIR, VALIDATOR = sys.argv[1:5]
TARGET = os.path.join(BASE_DIR, TARGET_NAME)
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DIRECTORY = getattr(os, "O_DIRECTORY", 0)
NONBLOCK = getattr(os, "O_NONBLOCK", 0)
MAX_FILE_BYTES = 16 * 1024 * 1024


class PromoteError(Exception):
    pass


def fail_json(message):
    payload = {"status": "error", "message": message, "target_path": TARGET, "target_name": TARGET_NAME}
    print(json.dumps(payload))
    raise SystemExit(1)


def digest_tree(root):
    digest = hashlib.sha256()
    for base, dirs, files in os.walk(root, followlinks=False):
        dirs.sort()
        files.sort()
        rel_base = os.path.relpath(base, root)
        digest.update(b"D:" + rel_base.encode("utf-8", "surrogateescape") + b"\0")
        for name in dirs:
            path = os.path.join(base, name)
            if os.path.islink(path):
                raise PromoteError("symlink in tree: " + os.path.relpath(path, root))
        for name in files:
            path = os.path.join(base, name)
            rel = os.path.relpath(path, root)
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise PromoteError("non-regular file in tree: " + rel)
            digest.update(
                b"F:" + rel.encode("utf-8", "surrogateescape") + b":"
                + oct(stat.S_IMODE(info.st_mode)).encode() + b"\0"
            )
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(65536), b""):
                    digest.update(chunk)
    return digest.hexdigest()


def copy_tree(source_fd, destination, relative=""):
    with os.scandir(source_fd) as scan:
        entries = sorted(scan, key=lambda item: item.name)
    for entry in entries:
        name = entry.name
        rel = os.path.join(relative, name) if relative else name
        if name == "__pycache__" or name.lower().endswith((".pyc", ".pyo")):
            raise PromoteError(f"candidate contains forbidden file: {rel}")
        try:
            info = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
        except OSError as exc:
            raise PromoteError(f"could not inspect candidate file {rel}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise PromoteError(f"candidate contains symlinks: {rel}")
        destination_path = os.path.join(destination, name)
        if stat.S_ISDIR(info.st_mode):
            try:
                child_fd = os.open(name, os.O_RDONLY | DIRECTORY | NOFOLLOW, dir_fd=source_fd)
            except OSError as exc:
                raise PromoteError(f"could not read candidate directory {rel}: {exc}") from exc
            try:
                os.mkdir(destination_path, 0o700)
                os.chmod(destination_path, 0o755)
                copy_tree(child_fd, destination_path, rel)
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(info.st_mode):
            if info.st_size > MAX_FILE_BYTES:
                raise PromoteError(f"candidate file is too large: {rel}")
            try:
                input_fd = os.open(name, os.O_RDONLY | NOFOLLOW | NONBLOCK, dir_fd=source_fd)
            except OSError as exc:
                raise PromoteError(f"could not read candidate file {rel}: {exc}") from exc
            try:
                opened = os.fstat(input_fd)
                if not stat.S_ISREG(opened.st_mode):
                    raise PromoteError(f"candidate contains special files: {rel}")
                try:
                    output_fd = os.open(
                        destination_path,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW,
                        0o600,
                    )
                except OSError as exc:
                    raise PromoteError(f"could not copy candidate snapshot: {exc}") from exc
                try:
                    while True:
                        chunk = os.read(input_fd, 65536)
                        if not chunk:
                            break
                        view = memoryview(chunk)
                        while view:
                            written = os.write(output_fd, view)
                            view = view[written:]
                    os.fsync(output_fd)
                finally:
                    os.close(output_fd)
            finally:
                os.close(input_fd)
            mode = 0o755 if os.path.splitext(name)[1].lower() in {".sh", ".py"} else (
                stat.S_IMODE(info.st_mode) & 0o755
            )
            os.chmod(destination_path, mode)
        else:
            raise PromoteError(f"candidate contains special files: {rel}")


def frontmatter_name(skill_md):
    try:
        with open(skill_md, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        raise PromoteError(f"could not read SKILL.md: {exc}") from exc
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise PromoteError("SKILL.md name does not match target_name: missing frontmatter")
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            end = index
            break
    if end is None:
        raise PromoteError("SKILL.md name does not match target_name: missing closing frontmatter")
    meta = {}
    for line in lines[1:end]:
        if not line or line[0].isspace():
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "-")) or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if key:
            meta[key] = value.strip().strip('"').strip("'")
    return meta.get("name", "")


def rename_noreplace(source, destination):
    libc = None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        libc = None
    if libc is not None:
        if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
            libc.renameat2.argtypes = [
                ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint,
            ]
            libc.renameat2.restype = ctypes.c_int
            result = libc.renameat2(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
            if result == 0:
                return
            error = ctypes.get_errno()
            if error not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
                raise OSError(error, os.strerror(error), destination)
        elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
            libc.renamex_np.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
            libc.renamex_np.restype = ctypes.c_int
            result = libc.renamex_np(os.fsencode(source), os.fsencode(destination), 4)
            if result == 0:
                return
            error = ctypes.get_errno()
            if error not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
                raise OSError(error, os.strerror(error), destination)
    if os.path.lexists(destination):
        raise FileExistsError(errno.EEXIST, "target already exists", destination)
    os.rename(source, destination)


def run_validator(stage):
    try:
        check = subprocess.run(
            [sys.executable, VALIDATOR],
            input=json.dumps({"candidate_path": stage}).encode(),
            capture_output=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise PromoteError("validation failed: timed out") from exc
    raw = (check.stdout or b"").decode("utf-8", "replace")
    if check.returncode == 0:
        try:
            verdict = json.loads(raw)
        except ValueError:
            verdict = {}
        if verdict.get("status") == "success":
            return
    try:
        data = json.loads(raw)
        failed = data.get("failed_checks") or data.get("message") or "validation failed"
        if isinstance(failed, list):
            failed = ", ".join(str(item) for item in failed)
        message = "validation failed: " + str(failed)
    except ValueError:
        detail = raw or (check.stderr or b"").decode("utf-8", "replace")
        message = "validation failed: " + detail[:500]
    raise PromoteError(message)


stage = None
lock_fd = None
try:
    try:
        root_flags = os.O_RDONLY | DIRECTORY | NOFOLLOW
        candidate_fd = os.open(CANDIDATE, root_flags)
    except OSError as exc:
        raise PromoteError("candidate skill directory or SKILL.md missing") from exc
    try:
        try:
            info = os.lstat(CANDIDATE)
        except OSError as exc:
            raise PromoteError("candidate skill directory or SKILL.md missing") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise PromoteError("candidate skill directory or SKILL.md missing")
        try:
            skill_info = os.stat("SKILL.md", dir_fd=candidate_fd, follow_symlinks=False)
        except OSError as exc:
            raise PromoteError("candidate skill directory or SKILL.md missing") from exc
        if stat.S_ISLNK(skill_info.st_mode):
            raise PromoteError("candidate contains symlinks")
        if not stat.S_ISREG(skill_info.st_mode):
            raise PromoteError("candidate skill directory or SKILL.md missing")

        try:
            lock_fd = os.open(BASE_DIR, os.O_RDONLY | DIRECTORY)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        except OSError as exc:
            raise PromoteError(f"could not lock skills directory: {exc}") from exc

        if os.path.lexists(TARGET):
            raise PromoteError("target already exists")

        try:
            stage = tempfile.mkdtemp(prefix=f".{TARGET_NAME}.stage.", dir=BASE_DIR)
            os.chmod(stage, 0o700)
        except OSError as exc:
            raise PromoteError("could not create staging directory") from exc
        try:
            copy_tree(candidate_fd, stage)
        except PromoteError:
            raise
        except Exception as exc:
            raise PromoteError(f"could not copy candidate snapshot: {exc}") from exc
        finally:
            os.close(candidate_fd)
            candidate_fd = None
        os.chmod(stage, 0o755)

        before = digest_tree(stage)
        run_validator(stage)
        after = digest_tree(stage)
        if before != after:
            raise PromoteError("candidate changed during validation")

        name = frontmatter_name(os.path.join(stage, "SKILL.md"))
        if name != TARGET_NAME:
            raise PromoteError("SKILL.md name does not match target_name")

        if os.path.lexists(TARGET):
            raise PromoteError("target already exists")
        try:
            rename_noreplace(stage, TARGET)
        except OSError as exc:
            if os.path.lexists(TARGET) or exc.errno in {errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR}:
                raise PromoteError("target already exists") from exc
            raise PromoteError(f"could not install candidate snapshot: {exc}") from exc
        stage = None
        try:
            target_info = os.lstat(TARGET)
            skill_md = os.path.join(TARGET, "SKILL.md")
            md_info = os.lstat(skill_md)
        except OSError as exc:
            raise PromoteError("installed target is incomplete") from exc
        if (
            not stat.S_ISDIR(target_info.st_mode)
            or stat.S_ISLNK(target_info.st_mode)
            or not stat.S_ISREG(md_info.st_mode)
            or stat.S_ISLNK(md_info.st_mode)
        ):
            raise PromoteError("installed target is incomplete")
    finally:
        if candidate_fd is not None:
            try:
                os.close(candidate_fd)
            except OSError:
                pass
    print(json.dumps({"status": "success", "target_path": TARGET, "target_name": TARGET_NAME}))
except PromoteError as exc:
    fail_json(str(exc))
except Exception as exc:
    fail_json(str(exc))
finally:
    if stage is not None:
        shutil.rmtree(stage, ignore_errors=True)
    if lock_fd is not None:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(lock_fd)
        except OSError:
            pass
PY
