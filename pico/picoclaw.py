from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import json
import logging
import math
import os
import re
import signal
import socket
import stat
import subprocess
import threading
import time
import unicodedata
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path

try:
    import websockets
except ImportError:  # pragma: no cover - board image ships websockets
    websockets = None

logger = logging.getLogger(__name__)
# websockets debug records include Authorization headers; never enable those
# by importing the client. config.setup_logging() also enforces this globally.
logging.getLogger("websockets").setLevel(logging.WARNING)
logging.getLogger("websockets.client").setLevel(logging.WARNING)

GATEWAY_HOST = "127.0.0.1"
GATEWAY_PORT = 18790
GATEWAY_VERIFY_TIMEOUT_SECONDS = 10.0
GATEWAY_VERIFY_DELAY = 0.2
GATEWAY_CMD = os.environ.get("PICOCLAW_GATEWAY_CMD", "/opt/picoclaw/picoclaw gateway -E")
SECURITY_YML_PATH = Path(os.environ.get("PICOCLAW_SECURITY_YML", "/root/.picoclaw/.security.yml"))
PID_FILE_PATH = Path(os.environ.get("PICOCLAW_PID_FILE", "/root/.picoclaw/.picoclaw.pid"))


_SHARED_DIRS = frozenset(("/", "/tmp", "/var/tmp", "/dev/shm", "/run"))


def _normalize_private_path(path: Path) -> Path:
    """Reject relative/ambiguous overrides and shared-directory roots."""
    try:
        raw = os.fspath(path)
    except TypeError as exc:
        raise PermissionError(f"invalid private path: {path!r}") from exc
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise PermissionError(f"invalid private path: {path!r}")
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise PermissionError(f"private path must be absolute: {path}")
    if any(part in {".", ".."} for part in candidate.parts):
        raise PermissionError(f"private path must not contain '.' or '..': {path}")
    normalized = re.sub(r"/{2,}", "/", os.path.normpath(raw))
    if normalized in _SHARED_DIRS:
        raise PermissionError(f"refusing to use shared directory as private path: {path}")
    return Path(normalized)


def _owner_allowed(info: os.stat_result) -> bool:
    return info.st_uid in {os.geteuid(), 0}


def _validate_private_dir_info(path: Path, info: os.stat_result) -> None:
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise PermissionError(f"refusing non-directory or symlink private dir: {path}")
    if not _owner_allowed(info):
        raise PermissionError(f"refusing private dir owned by another user: {path}")
    if info.st_mode & 0o022:
        raise PermissionError(f"refusing group/world-writable private dir: {path}")


def _system_temp_parent(parent: Path) -> bool:
    """Allow a private child under the standard sticky system temp dirs."""
    try:
        raw = os.path.normpath(os.path.abspath(str(parent)))
        resolved = Path(os.path.realpath(raw))
    except OSError:
        return False
    if raw not in {"/tmp", "/var/tmp", "/private/tmp", "/private/var/tmp"}:
        return False
    if resolved not in {Path("/tmp"), Path("/var/tmp"), Path("/private/tmp"), Path("/private/var/tmp")}:
        return False
    try:
        info = os.stat(resolved)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode) or not (info.st_mode & stat.S_ISVTX):
        return False
    return info.st_uid in {0, os.geteuid()}


def _validate_private_parent(path: Path) -> None:
    _normalize_private_path(path)
    parent = path.parent
    if not parent.exists():
        ensure_private_dir(parent)
        return
    try:
        info = os.lstat(parent)
    except OSError as exc:
        raise PermissionError(f"unsafe parent directory for private file: {parent}") from exc
    if _system_temp_parent(parent):
        return
    # A user-owned cache/home parent (for example ~/.cache created under
    # umask 0002) is safe for creating a 0700 child as long as it is not
    # world-writable and is not a symlink.
    if (
        not stat.S_ISLNK(info.st_mode)
        and stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and not (info.st_mode & 0o002)
    ):
        return
    _validate_private_dir_info(parent, info)


def default_runtime_dir() -> Path:
    override = os.environ.get("PICOCLAW_RUNTIME_DIR", "").strip()
    if override:
        return _normalize_private_path(Path(override))
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg_runtime:
        return _normalize_private_path(Path(xdg_runtime) / "picoclaw")
    return Path.home() / ".cache" / "picoclaw"


RUNTIME_DIR = default_runtime_dir()
GATEWAY_LOG_PATH = Path(os.environ.get("PICOCLAW_GATEWAY_LOG") or RUNTIME_DIR / "picoclaw_gateway.log")


def _ensure_not_special_parent(path: Path) -> None:
    _normalize_private_path(path)


def ensure_private_dir(path: Path) -> Path:
    path = _normalize_private_path(Path(path))
    _validate_private_parent(path)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        path.mkdir(mode=0o700)
        os.chmod(path, 0o700)
        return path
    _validate_private_dir_info(path, info)
    if info.st_uid == os.geteuid():
        os.chmod(path, 0o700)
    return path


def _prepare_private_parent(path: Path) -> None:
    _validate_private_parent(path)


def _open_private_file(path: Path, flags: int):
    path = _normalize_private_path(Path(path))
    _prepare_private_parent(path)
    existed = path.exists()
    if existed:
        try:
            current = os.lstat(path)
        except OSError as exc:
            raise PermissionError(f"unsafe private file: {path}") from exc
        if stat.S_ISLNK(current.st_mode) or not stat.S_ISREG(current.st_mode):
            raise PermissionError(f"refusing non-regular or symlink private file: {path}")
        if not _owner_allowed(current):
            raise PermissionError(f"refusing private file owned by another user: {path}")
        if current.st_mode & 0o022:
            raise PermissionError(f"refusing group/world-writable private file: {path}")
    flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError(f"refusing non-regular private file: {path}")
        if not _owner_allowed(info):
            raise PermissionError(f"refusing private file owned by another user: {path}")
        if info.st_mode & 0o022:
            raise PermissionError(f"refusing group/world-writable private file: {path}")
        os.fchmod(fd, 0o600)
    except Exception:
        os.close(fd)
        raise
    return fd


def open_private_write(path: Path):
    fd = _open_private_file(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    return os.fdopen(fd, "w", encoding="utf-8")


def write_private_text(path: Path, text: str) -> None:
    with open_private_write(path) as handle:
        handle.write(text)


def open_private_append(path: Path):
    fd = _open_private_file(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    return os.fdopen(fd, "ab", buffering=0)


def _read_regular_text(path: Path, max_bytes: int = 65536) -> str:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"not a regular file: {path}")
        data = os.read(fd, max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"file exceeds {max_bytes} bytes: {path}")
        return data.decode("utf-8", errors="replace")
    finally:
        os.close(fd)


CONTRACT_PATHS = [
    Path(p) for p in os.environ.get(
        "PICOCLAW_CONTRACT_PATHS",
        "/root/.picoclaw/AGENTS.md:"
        "/root/.picoclaw/PICOCLAW_ORCHESTRATOR_PROMPT.md:"
        "/root/.picoclaw/AGENT.md:"
        "/root/.picoclaw/USER.md:"
        "/root/.picoclaw/SOUL.md",
    ).split(":") if p
]
SKILL_DIRS = [
    Path(p) for p in os.environ.get(
        "PICOCLAW_SKILL_DIRS",
        "/root/.picoclaw/workspace/general:"
        "/root/.picoclaw/workspace/skills:"
        "/root/.picoclaw/workplace/general:"
        "/root/.picoclaw/workplace/skills:"
        "/root/.picoclaw/general:"
        "/root/.picoclaw/skills:"
        "/root/nano-os-agent/skills",
    ).split(":") if p
]
# Complete instructions within bounded buffers; never silently drop a tail.
INSTRUCTION_MAX_CHARS = 65536
SKILL_INDEX_MAX_CHARS = 65536
CONTEXT_HARD_MAX_CHARS = 131072
CONTEXT_MAX_CHARS = int(os.environ.get("PICOCLAW_CONTEXT_MAX_CHARS", str(CONTEXT_HARD_MAX_CHARS)))
if not 0 < CONTEXT_MAX_CHARS <= CONTEXT_HARD_MAX_CHARS:
    raise ValueError(f"PICOCLAW_CONTEXT_MAX_CHARS must be between 1 and {CONTEXT_HARD_MAX_CHARS}")
DEBUG_CONTEXT_PATH = Path(os.environ.get("PICOCLAW_DEBUG_CONTEXT") or RUNTIME_DIR / "picoclaw_loaded_context.md")
DEBUG_STARTUP_PATH = Path(os.environ.get("PICOCLAW_DEBUG_STARTUP") or RUNTIME_DIR / "picoclaw_startup_diagnostics.json")
MAX_TOOL_CALLS = int(os.environ.get("PICOCLAW_MAX_TOOL_CALLS", "8"))
GOIDANICH_REPO_PATH = Path(os.environ.get("PICOCLAW_GOIDANICH_REPO", "/root/.picoclaw/workspace/goidanich"))
SKILL_DEFAULT_TIMEOUT_SECONDS = 60.0
try:
    _skill_timeout_max = float(os.environ.get("PICOCLAW_SKILL_TIMEOUT_MAX_SECONDS", "60"))
except ValueError:
    _skill_timeout_max = 60.0
SKILL_TIMEOUT_MAX_SECONDS = (
    _skill_timeout_max if math.isfinite(_skill_timeout_max) and _skill_timeout_max > 0 else 60.0
)
try:
    _skill_output_max = int(os.environ.get("PICOCLAW_SKILL_OUTPUT_MAX_BYTES", "65536"))
except ValueError:
    _skill_output_max = 65536
SKILL_OUTPUT_MAX_BYTES = _skill_output_max if _skill_output_max > 0 else 65536
PLOT_REQUEST_TERMS = (
    "plot", "plots", "graph", "graphs", "dashboard", "dashboards",
    "grafico", "graficos", "grafica", "graficas", "grafic", "grafics",
    "grafiques", "panel", "panell", "tauler",
)
PLOT_REQUEST_VERBS = (
    "show", "send", "display", "open", "view", "give", "make", "generate",
    "mostrar", "muestra", "muestrame", "ensena", "ensename", "ver", "veure",
    "mostra", "envia", "enviar", "manda", "mandar", "dame", "dona",
)


def _strip_yaml_scalar(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if value[0] in ("'", '"'):
        quote = value[0]
        output = []
        index = 1
        while index < len(value):
            char = value[index]
            if quote == '"' and char == "\\" and index + 1 < len(value):
                escaped = value[index + 1]
                output.append({"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}.get(escaped, escaped))
                index += 2
                continue
            if char == quote:
                if quote == "'" and index + 1 < len(value) and value[index + 1] == "'":
                    output.append("'")
                    index += 2
                    continue
                return "".join(output)
            output.append(char)
            index += 1
        return "".join(output)
    return re.split(r"\s+#", value, 1)[0].strip()


def _split_yaml_key_value(line: str) -> tuple[str, str] | None:
    in_single = False
    in_double = False
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double and char == "\\":
            escaped = True
            continue
        if char == "'" and not in_double:
            in_single = not in_single
            continue
        if char == '"' and not in_single:
            in_double = not in_double
            continue
        if char == ":" and not in_single and not in_double:
            return line[:index].strip().strip("'\""), line[index + 1:].strip()
    return None


def _parse_security_yml_token_fallback(text: str) -> str:
    wanted_paths = {
        ("channels", "pico", "token"),
        ("channels", "pico", "settings", "token"),
        ("channel_list", "pico", "token"),
        ("channel_list", "pico", "settings", "token"),
    }
    stack: list[tuple[int, str]] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        parsed = _split_yaml_key_value(raw.rstrip())
        if parsed is None:
            continue
        key, value = parsed
        if not key:
            continue
        while stack and indent <= stack[-1][0]:
            stack.pop()
        path = tuple(item[1] for item in stack) + (key,)
        if value:
            if path in wanted_paths:
                token = _strip_yaml_scalar(value)
                if token:
                    return token
            continue
        stack.append((indent, key))
    return ""


def _yaml_token_from_data(data: object) -> str:
    if not isinstance(data, dict):
        return ""
    for path in (
        ("channels", "pico", "token"),
        ("channels", "pico", "settings", "token"),
        ("channel_list", "pico", "token"),
        ("channel_list", "pico", "settings", "token"),
    ):
        node: object = data
        for key in path:
            if not isinstance(node, dict):
                node = None
                break
            node = node.get(key)
        if isinstance(node, str) and node.strip():
            return node.strip()
    return ""


def _load_pico_token_from_yml() -> str:
    for env_name in ("PICOCLAW_CHANNELS_PICO_TOKEN", "PICO_TOKEN"):
        env_token = os.environ.get(env_name, "").strip()
        if env_token:
            return env_token

    try:
        text = SECURITY_YML_PATH.read_text(encoding="utf-8")
    except OSError:
        return ""

    try:
        import yaml  # optional dependency; fall back to the strict parser below
        token = _yaml_token_from_data(yaml.safe_load(text))
        if token:
            return token
    except Exception:
        pass
    return _parse_security_yml_token_fallback(text)


def _load_pico_token() -> str:
    return _load_pico_token_from_yml()


@dataclass
class ToolCall:
    name: str
    args: str


@dataclass
class PicoResponse:
    tool_calls: list[ToolCall] = field(default_factory=list)
    text: str = ""
    payload: dict | None = None


# Parse tool call format: 🔧 `tool_name`\n```\nargs\n```
_TOOL_RE = re.compile(r'^🔧\s*`([^`]+)`\s*\n```\n(.*?)\n```\s*$', re.DOTALL)


def _parse_message(content: str) -> ToolCall | None:
    m = _TOOL_RE.match(content.strip())
    if m:
        return ToolCall(name=m.group(1), args=m.group(2).strip())
    return None


def _normalize_intent_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", (text or "").lower())
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def _plot_delivery_intent(question: str) -> bool:
    lower = _normalize_intent_text(question).strip()
    if not lower:
        return False
    if not any(term in lower for term in PLOT_REQUEST_TERMS):
        return False

    vineyard_context_terms = (
        "vineyard", "goidanich", "mildew", "mildiu", "oidi", "oïdi",
        "oidium", "disease", "risk", "risc", "forecast", "pmi", "rossi",
        "downy", "powdery", "vinya", "vina", "vinedo", "enfermedad",
        "malaltia", "riesgo", "black rot", "black-rot", "blackrot",
        "podridura negra", "podredumbre negra", "guignardia", "bidwellii",
    )
    has_request_verb = any(term in lower for term in PLOT_REQUEST_VERBS)
    if any(term in lower for term in vineyard_context_terms):
        return has_request_verb or lower in PLOT_REQUEST_TERMS

    simple_plot_terms = (
        "plot", "plots", "dashboard", "dashboards", "grafica", "graficas",
        "grafic", "grafics", "grafiques", "panel", "panell", "tauler",
    )
    if not any(term in lower for term in simple_plot_terms):
        return False

    tokens = re.findall(r"\w+", lower)
    allowed_simple_terms = {
        "show", "send", "display", "open", "view", "give", "make", "generate",
        "plot", "plots", "graph", "graphs", "dashboard", "dashboards",
        "mostrar", "muestra", "muestrame", "ensena", "ensename", "ver", "veure",
        "mostra", "envia", "enviar", "manda", "mandar", "dame", "dona",
        "grafico", "graficos", "grafica", "graficas", "grafic", "grafics",
        "grafiques", "panel", "panell", "tauler",
        "the", "me", "my", "current", "latest", "last", "please", "pls",
        "can", "could", "you",
        "el", "la", "los", "las", "les", "els", "un", "una", "mis", "meus",
        "meves", "por", "favor", "si", "us", "plau",
    }
    return bool(tokens) and has_request_verb and all(token in allowed_simple_terms for token in tokens)


def _read_text(path: Path, limit: int = 8000) -> str:
    try:
        if not path.exists():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
        if len(text) > limit:
            return text[:limit] + "\n...[truncated]\n"
        return text
    except Exception:
        return ""


def _read_instruction(path: Path) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            text = handle.read(INSTRUCTION_MAX_CHARS + 1)
    except OSError:
        return ""
    if len(text) > INSTRUCTION_MAX_CHARS:
        raise ValueError(
            f"Instruction file exceeds {INSTRUCTION_MAX_CHARS} characters: {path}. "
            "Split task-specific details into references; no partial instructions were loaded."
        )
    return text


def _append_complete_section(parts: list[str], text: str, limit: int, label: str,
                             separator: str = "\n") -> None:
    size = sum(map(len, parts)) + len(separator) * len(parts) + len(text)
    if size > limit:
        raise ValueError(
            f"Complete {label} needs at least {size} characters; budget is {limit}. "
            "No partial context will be sent. Check the configured budget and skill summaries."
        )
    parts.append(text)


def _contract_candidates(path: Path) -> list[Path]:
    here = Path(__file__).resolve()
    return [
        path,
        Path("/root/.picoclaw") / path.name,
        Path("/root/.picoclaw/workplace") / path.name,
        Path("/root/.picoclaw/workspace") / path.name,
        Path.cwd() / path.name,
        here.parent / path.name,
        here.parent.parent / path.name,
    ]


def _extract_frontmatter_value(text: str, key: str) -> str:
    m = re.search(rf"(?m)^{re.escape(key)}:\s*(.+?)\s*$", text)
    return m.group(1).strip().strip('"').strip("'") if m else ""


def _parse_frontmatter(text: str) -> dict:
    if not text.startswith("---"):
        return {}
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}
    values: dict[str, str] = {}
    for raw in parts[1].splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _is_within(path: Path, root: Path) -> bool:
    try:
        return Path(path).resolve().is_relative_to(Path(root).resolve())
    except OSError:
        return False


def _skill_markdown_files(skills_dir: Path) -> list[Path]:
    base = Path(skills_dir)
    try:
        if not base.is_dir():
            return []
        root = base.resolve()
    except OSError:
        return []
    candidates = []
    direct = base / "SKILL.md"
    try:
        if direct.exists():
            candidates.append(direct)
        candidates.extend(sorted(base.glob("*/SKILL.md")))
    except OSError:
        pass
    files = []
    seen = set()
    for skill_md in candidates:
        try:
            resolved = skill_md.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(root) or not resolved.is_file():
            continue
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        files.append(skill_md)
    return files


def _load_skill_index(limit: int = SKILL_INDEX_MAX_CHARS) -> str:
    if not 0 < limit <= SKILL_INDEX_MAX_CHARS:
        raise ValueError(f"Skill index budget must be between 1 and {SKILL_INDEX_MAX_CHARS}")
    entries = []
    seen = set()
    for skills_dir in SKILL_DIRS:
        if not skills_dir.exists():
            _append_complete_section(entries, f"## Skill directory missing: {skills_dir}", limit, "skill index")
            continue
        group = "picoClaw/orchestrator skills" if ".picoclaw" in str(skills_dir) else "nano-os-agent executor skills"
        _append_complete_section(entries, f"## {group}: {skills_dir}", limit, "skill index")
        for skill_md in _skill_markdown_files(skills_dir):
            text = _read_instruction(skill_md)
            name = _extract_frontmatter_value(text, "name") or skill_md.parent.name
            key = (name, str(skill_md.parent.resolve()))
            if key in seen:
                continue
            seen.add(key)
            command = _extract_frontmatter_value(text, "command")
            input_format = _extract_frontmatter_value(text, "input_format")
            lines = []
            in_frontmatter = False
            for line in text.splitlines():
                if line.strip() == "---":
                    in_frontmatter = not in_frontmatter
                    continue
                if in_frontmatter:
                    continue
                if line.strip():
                    lines.append(line.strip())
                if len(" ".join(lines)) > 350:
                    break
            summary = " ".join(lines)[:450]
            _append_complete_section(
                entries,
                f"- {name}: command={command or '?'} input={input_format or '?'} path={skill_md.parent}\n  {summary}",
                limit, "skill index",
            )
    return "\n".join(entries)


def _find_skill_dir(name: str) -> Path | None:
    normalized = (name or "").strip()
    if not normalized or "\x00" in normalized:
        return None
    if normalized in {".", ".."} or "/" in normalized or "\\" in normalized:
        return None
    try:
        if Path(normalized).is_absolute():
            return None
    except Exception:
        return None
    for skills_dir in SKILL_DIRS:
        root = Path(skills_dir)
        if not root.is_dir():
            continue
        for skill_md in _skill_markdown_files(root):
            text = _read_instruction(skill_md)
            skill_name = _extract_frontmatter_value(text, "name") or skill_md.parent.name
            if skill_name == normalized or skill_md.parent.name == normalized:
                if not _is_within(skill_md.parent, root) or not _is_within(skill_md, root):
                    continue
                return skill_md.parent
    return None


def _json_or_text(raw: str) -> dict:
    stripped = (raw or "").strip()
    if not stripped:
        return {}
    try:
        value = json.loads(stripped)
        if isinstance(value, dict):
            return value
        return {"value": value}
    except Exception:
        return {"text": stripped}


_SKILL_ENV_ALLOWLIST = frozenset((
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TZ",
    "TMPDIR", "TEMP", "TMP", "VIRTUAL_ENV", "XDG_RUNTIME_DIR",
    "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONUNBUFFERED", "PYTHONHASHSEED",
    "PYTHONDONTWRITEBYTECODE", "PYTHONNOUSERSITE",
))
_SECRET_ENV_RE = re.compile(
    r"(?i)(token|secret|password|passwd|api[_-]?key|access[_-]?key|"
    r"credential|authorization|bearer|cookie|private[_-]?key|session)"
)


def _safe_skill_base_env() -> dict:
    env = {}
    for key, value in os.environ.items():
        if key in _SKILL_ENV_ALLOWLIST or key.startswith("LC_"):
            if _SECRET_ENV_RE.search(key):
                continue
            env[key] = value
    return env


def _skill_env(params: dict) -> dict:
    env = _safe_skill_base_env()
    for key, value in params.items():
        env_key = "SKILL_" + re.sub(r"[^A-Za-z0-9]+", "_", str(key)).upper().strip("_")
        if _SECRET_ENV_RE.search(env_key):
            continue
        if isinstance(value, (dict, list)):
            env[env_key] = json.dumps(value, ensure_ascii=False)
        elif value is None:
            env[env_key] = ""
        else:
            env[env_key] = str(value)
    return env


class _SkillCancelled(Exception):
    pass


class _SkillProcessTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: list[subprocess.Popen] = []
        self._cancelled = False

    def register(self, proc: subprocess.Popen) -> None:
        with self._lock:
            if not self._cancelled:
                self._procs.append(proc)
                return
        _kill_skill_process_tree(proc)
        raise _SkillCancelled("skill execution cancelled")

    def unregister(self, proc: subprocess.Popen) -> None:
        with self._lock:
            try:
                self._procs.remove(proc)
            except ValueError:
                pass

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            procs = list(self._procs)
        for proc in procs:
            _kill_skill_process_tree(proc)


_SKILL_TLS = threading.local()


def _decode_skill_output(output: str) -> object:
    stripped = (output or "").strip()
    if not stripped:
        return ""
    try:
        return json.loads(stripped)
    except Exception:
        return stripped


def _resolve_skill_command(skill_dir: Path, metadata: dict) -> tuple[list[str] | None, str]:
    command = str(metadata.get("command") or "./run.sh").strip() or "./run.sh"
    command_parts = command.split()
    if not command_parts:
        return None, "skill command missing"
    for part in command_parts:
        if part.startswith("/") or ".." in Path(part).parts:
            return None, "skill command must stay inside the skill directory"
    try:
        skill_root = skill_dir.resolve()
    except OSError:
        return None, "skill command missing"

    def _safe_file(candidate: Path) -> Path | None:
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        if not resolved.is_relative_to(skill_root) or not resolved.is_file():
            return None
        return resolved

    first = command_parts[0]
    if first in {"python3", "python"}:
        if len(command_parts) < 2:
            return None, "skill command missing"
        script = _safe_file(skill_dir / command_parts[1])
        if script is None:
            return None, "skill command missing"
        relative_script = "./" + script.relative_to(skill_root).as_posix()
        return [first, relative_script, *command_parts[2:]], ""

    raw_candidate = skill_dir / (first[2:] if first.startswith("./") else first)
    executable = _safe_file(raw_candidate)
    if executable is not None:
        relative_executable = "./" + executable.relative_to(skill_root).as_posix()
        if executable.suffix == ".py":
            return ["python3", relative_executable, *command_parts[1:]], ""
        return [relative_executable, *command_parts[1:]], ""

    fallback_sh = _safe_file(skill_dir / "run.sh")
    if fallback_sh is not None:
        return ["./run.sh", *command_parts[1:]], ""
    fallback_py = _safe_file(skill_dir / "run.py")
    if fallback_py is not None:
        return ["python3", "./run.py", *command_parts[1:]], ""
    return None, "skill command missing"


def _read_bounded_stream(stream, chunks: list[bytes], truncated: list[bool], limit: int) -> None:
    total = 0
    try:
        while True:
            data = os.read(stream.fileno(), 8192)
            if not data:
                break
            if total >= limit:
                truncated[0] = True
                continue
            remaining = limit - total
            if len(data) > remaining:
                chunks.append(data[:remaining])
                total = limit
                truncated[0] = True
            else:
                chunks.append(data)
                total += len(data)
    except OSError:
        pass


def _descendant_pids(root_pid: int) -> list[int]:
    """Find descendants even when a child called setsid()."""
    children: dict[int, list[int]] = {}
    proc_root = Path("/proc")
    if proc_root.is_dir():
        try:
            entries = list(proc_root.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                text = _read_regular_text(entry / "stat", 4096)
                close = text.rfind(")")
                fields = text[close + 2:].split() if close >= 0 else []
                ppid = int(fields[1])
                child = int(entry.name)
            except Exception:
                continue
            children.setdefault(ppid, []).append(child)
    else:
        try:
            output = subprocess.run(
                ["ps", "-A", "-o", "pid=", "-o", "ppid="],
                capture_output=True, text=True, timeout=1,
            ).stdout
        except Exception:
            output = ""
        for line in output.splitlines():
            parts = line.split()
            if len(parts) != 2:
                continue
            try:
                child, ppid = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            children.setdefault(ppid, []).append(child)
    descendants: list[int] = []
    seen = {root_pid}
    pending = list(children.get(root_pid, ()))
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        descendants.append(pid)
        pending.extend(children.get(pid, ()))
    return descendants


def _kill_skill_process_tree(proc: subprocess.Popen) -> None:
    descendants = _descendant_pids(proc.pid)
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    for pid in descendants:
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass


def _kill_skill_process_group(proc: subprocess.Popen) -> None:
    _kill_skill_process_tree(proc)


def _execute_skill_process(
    command_parts: list[str],
    cwd: Path,
    env: dict,
    stdin_text: str | None,
    timeout: float,
) -> tuple[int, bytes, bytes, bool, bool, bool]:
    proc = subprocess.Popen(
        command_parts,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        close_fds=True,
    )
    tracker = getattr(_SKILL_TLS, "tracker", None)
    if tracker is not None:
        try:
            tracker.register(proc)
        except Exception:
            _kill_skill_process_tree(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except OSError:
                    pass
            raise
    limit = SKILL_OUTPUT_MAX_BYTES
    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    stdout_truncated = [False]
    stderr_truncated = [False]
    stdout_reader = threading.Thread(
        target=_read_bounded_stream,
        args=(proc.stdout, stdout_chunks, stdout_truncated, limit),
        daemon=True,
    )
    stderr_reader = threading.Thread(
        target=_read_bounded_stream,
        args=(proc.stderr, stderr_chunks, stderr_truncated, limit),
        daemon=True,
    )

    def _write_stdin() -> None:
        if proc.stdin is None:
            return
        try:
            proc.stdin.write((stdin_text or "").encode("utf-8"))
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    writer_thread = None
    if stdin_text is not None:
        writer_thread = threading.Thread(target=_write_stdin, daemon=True)
        writer_thread.start()
    stdout_reader.start()
    stderr_reader.start()
    timed_out = False
    try:
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_skill_process_group(proc)
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
    finally:
        if tracker is not None:
            tracker.unregister(proc)
        if writer_thread is not None:
            writer_thread.join(timeout=2)
        stdout_reader.join(timeout=2)
        stderr_reader.join(timeout=2)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
    returncode = proc.returncode if proc.returncode is not None else -1
    return (
        returncode,
        b"".join(stdout_chunks),
        b"".join(stderr_chunks),
        stdout_truncated[0],
        stderr_truncated[0],
        timed_out,
    )


def _decode_bounded_output(data: bytes, truncated: bool) -> str:
    text = data.decode("utf-8", errors="replace")
    if truncated:
        text += "\n...[skill output truncated]\n"
    return text


def _run_skill(skill_name: str, params: dict | None = None) -> dict:
    params = params or {}
    skill_dir = _find_skill_dir(skill_name)
    if not skill_dir:
        return {
            "status": "error",
            "error": f"skill not found: {skill_name}",
            "searched_dirs": [str(path) for path in SKILL_DIRS],
        }

    skill_md = skill_dir / "SKILL.md"
    metadata = _parse_frontmatter(_read_instruction(skill_md))
    input_format = (metadata.get("input_format") or "stdin").lower()
    timeout_raw = metadata.get("timeout") or str(SKILL_DEFAULT_TIMEOUT_SECONDS)
    try:
        timeout = float(timeout_raw)
    except Exception:
        timeout = SKILL_DEFAULT_TIMEOUT_SECONDS
    if not math.isfinite(timeout):
        timeout = SKILL_DEFAULT_TIMEOUT_SECONDS
    timeout = max(1.0, min(timeout, float(SKILL_TIMEOUT_MAX_SECONDS)))

    command_parts, command_error = _resolve_skill_command(skill_dir, metadata)
    if not command_parts:
        return {
            "status": "error",
            "error": command_error or "skill command missing",
            "skill": skill_name,
            "path": str(skill_dir),
        }

    env = _safe_skill_base_env()
    stdin_text = None
    if input_format == "env":
        env = _skill_env(params)
    else:
        try:
            stdin_text = json.dumps(params, ensure_ascii=False)
        except Exception as exc:
            return {"status": "error", "error": str(exc), "skill": skill_name, "path": str(skill_dir)}

    try:
        skill_root = skill_dir.resolve()
        returncode, stdout_bytes, stderr_bytes, stdout_trunc, stderr_trunc, timed_out = _execute_skill_process(
            command_parts,
            skill_root,
            env,
            stdin_text,
            timeout,
        )
    except Exception as exc:
        return {"status": "error", "error": str(exc), "skill": skill_name, "path": str(skill_dir)}

    stdout_text = _decode_bounded_output(stdout_bytes, stdout_trunc)
    stderr_text = _decode_bounded_output(stderr_bytes, stderr_trunc).strip()
    if timed_out:
        return {
            "status": "error",
            "error": "skill timeout",
            "skill": skill_name,
            "timeout": timeout,
            "timed_out": True,
            "returncode": returncode,
            "stdout": stdout_text,
            "stderr": stderr_text,
        }

    envelope = {
        "status": "success" if returncode == 0 else "error",
        "skill": skill_name,
        "path": str(skill_dir),
        "returncode": returncode,
        "stdout": _decode_skill_output(stdout_text),
        "stderr": stderr_text,
        "timed_out": False,
    }
    result = dict(envelope)
    if isinstance(envelope["stdout"], dict):
        reserved = {
            "status", "skill", "path", "returncode", "stdout", "stderr",
            "timed_out", "timeout",
        }
        for key, value in envelope["stdout"].items():
            if key not in reserved:
                result[key] = value
    return result


def _list_local_skills() -> dict:
    skills = []
    seen = set()
    for skills_dir in SKILL_DIRS:
        for skill_md in _skill_markdown_files(skills_dir):
            text = _read_instruction(skill_md)
            metadata = _parse_frontmatter(text)
            name = metadata.get("name") or skill_md.parent.name
            key = (name, str(skill_md.parent.resolve()))
            if key in seen:
                continue
            seen.add(key)
            skills.append({
                "name": name,
                "path": str(skill_md.parent),
                "command": metadata.get("command") or "",
                "input_format": metadata.get("input_format") or "",
            })
    return {"status": "success", "skills": skills, "skill_dirs": [str(path) for path in SKILL_DIRS]}


def execute_local_tool(name: str, args: str) -> dict:
    tool_name = name.strip()
    params = _json_or_text(args)
    if tool_name in {"list_skills", "skills.list"}:
        return _list_local_skills()

    if tool_name in {"call_skill", "run_skill", "skill"}:
        skill_name = (
            params.pop("skill_name", None)
            or params.pop("skill", None)
            or params.pop("name", None)
        )
        nested = params.pop("parameters", None)
        if isinstance(nested, dict):
            params.update(nested)
        if not skill_name:
            return {"status": "error", "error": "call_skill requires skill_name", "args": params}
        return _run_skill(str(skill_name), params)

    if _find_skill_dir(tool_name) is None:
        return {"status": "error", "error": f"unknown tool: {tool_name}", "args": params}
    return _run_skill(tool_name, params)


async def _run_with_skill_tracker(func, *args):
    """Run a synchronous helper that may call skills, cancelling its process tree."""
    loop = asyncio.get_running_loop()
    tracker = _SkillProcessTracker()

    def _worker():
        previous = getattr(_SKILL_TLS, "tracker", None)
        _SKILL_TLS.tracker = tracker
        try:
            return func(*args)
        finally:
            _SKILL_TLS.tracker = previous

    try:
        return await loop.run_in_executor(None, _worker)
    except asyncio.CancelledError:
        tracker.cancel()
        raise


async def execute_local_tool_async(name: str, args: str) -> dict:
    return await _run_with_skill_tracker(execute_local_tool, name, args)


def _load_contract_context() -> str:
    chunks = []
    loaded_paths = []
    for path in CONTRACT_PATHS:
        for candidate in _contract_candidates(path):
            text = _read_instruction(candidate)
            if text:
                loaded_paths.append(str(candidate))
                _append_complete_section(chunks, f"## Loaded Contract: {candidate}\n{text}",
                                         CONTEXT_MAX_CHARS, "runtime context", "\n\n")
                break
    chunks.insert(0, (
        "## Runtime Identity Audit\n"
        "Resolved identity: PicoClaw 🍇.\n"
        "Forbidden identity: lobster / 🦞.\n"
        "Loaded contract files:\n"
        + "\n".join(f"- {path}" for path in loaded_paths)
    ))
    _append_complete_section(chunks, f"## Loaded Skill Index\n{_load_skill_index()}",
                             CONTEXT_MAX_CHARS, "runtime context", "\n\n")
    return "\n\n".join(chunks)


def write_startup_diagnostics() -> None:
    loaded_contracts = []
    for path in CONTRACT_PATHS:
        resolved = ""
        for candidate in _contract_candidates(path):
            if candidate.exists():
                resolved = str(candidate)
                break
        loaded_contracts.append({"requested": str(path), "resolved": resolved})
    diagnostics = {
        "status": "ok",
        "module_file": __file__,
        "cwd": str(Path.cwd()),
        "identity": "PicoClaw 🍇",
        "forbidden_identity": "🦞",
        "contract_paths": loaded_contracts,
        "skill_dirs": [
            {
                "path": str(path),
                "exists": path.exists(),
                "skill_count": len(_skill_markdown_files(path)),
            }
            for path in SKILL_DIRS
        ],
        "goidanich_repo_path": str(GOIDANICH_REPO_PATH),
        "goidanich_agent_config_exists": (GOIDANICH_REPO_PATH / "agent_config.yaml").exists(),
        "default_field_id": _default_goidanich_field_id(),
        "gateway_running": gateway_running(),
        "gateway_cmd": GATEWAY_CMD,
    }
    try:
        write_private_text(DEBUG_STARTUP_PATH, json.dumps(diagnostics, indent=2, ensure_ascii=False))
    except Exception:
        pass


def _default_goidanich_field_id() -> str:
    config_path = GOIDANICH_REPO_PATH / "agent_config.yaml"
    text = _read_text(config_path, 12000)
    if not text:
        return ""
    in_fields = False
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if stripped == "fields:":
            in_fields = True
            continue
        if in_fields:
            m = re.match(r"-\s+id:\s*['\"]?([^'\"]+)['\"]?\s*$", stripped)
            if m:
                return m.group(1).strip()
            if stripped and not line.startswith(" ") and not stripped.startswith("-"):
                break
    m = re.search(r"(?ms)^local_agent:\s+.*?^\s+id:\s*['\"]?([^'\"\n]+)['\"]?", text)
    return m.group(1).strip() if m else ""


def _build_orchestrated_question(question: str) -> str:
    lower = question.lower()
    report_terms = (
        "vineyard", "goidanich", "mildew", "mildiu", "oidi", "oïdi",
        "oidium", "black rot", "black-rot", "blackrot", "podridura negra",
        "podredumbre negra", "guignardia", "bidwellii", "disease model",
        "disease report", "risk report",
        "risc", "forecast", "pmi", "rossi",
    )
    action_terms = (
        "risk", "alert", "warning", "status", "today", "now", "plot",
        "graph", "dashboard", "report", "summary", "update", "check",
        "predict", "prediction", "spray", "treat", "treatment",
        "feedback", "inspection", "detected", "clean", "false alarm",
    )
    product_or_treatment_advice = (
        any(term in lower for term in (
            "what product", "which product", "product should", "need to apply",
            "should i apply", "should i spray", "what should i spray",
            "i applied", "i have applied", "i sprayed", "we applied", "we sprayed",
            "used product", "applied product", "spray applied",
            "recommend product", "recommend treatment", "prescribe",
            "what product do i need", "what do i need to apply",
            "producto", "producte", "aplicar", "aplico", "aplicar", "tractament",
            "tractat", "he aplicat", "he tratado", "apliqué", "aplique",
            "tratamiento", "traté", "trate", "qué producto", "que producto", "quin producte",
            "pulverizar", "sulfatar",
        ))
        and not any(term in lower for term in ("plot", "graph", "dashboard", "report", "risc", "risk report"))
    )
    plot_intent = _plot_delivery_intent(question)
    vineyard_intent = (
        (
            any(term in lower for term in report_terms)
            and any(term in lower for term in action_terms)
        )
        or plot_intent
    )
    explicit_disease = _mildew_disease_intent_text(question)
    explicit_powdery = explicit_disease == "powdery_mildew"
    explicit_downy = explicit_disease == "downy_mildew"
    explicit_black_rot = _black_rot_intent_text(question)
    ambiguous_rot = _ambiguous_rot_intent_text(question)
    secondary_bunch_rot = _secondary_bunch_rot_intent_text(question)
    deterministic_route = ""
    weather_intent = any(term in lower for term in (
        "weather", "forecast", "temperature", "rain", "humidity", "meteo",
        "wind", "heatwave", "hot", "cold",
    ))
    if ambiguous_rot:
        deterministic_route = (
            "\n\n## Deterministic Rot Clarification Route\n"
            "The local phrase `podridura negra` / `podredumbre negra` is ambiguous. "
            "Do not call the Guignardia model, the mildew report, or any treatment route. "
            "Call nano-os-agent skill `vineyard-model-explainer` once with:\n"
            f"{{\"disease\":\"rot_clarification\",\"raw_text\":{json.dumps(question, ensure_ascii=False)}}}\n"
            "Return its top-level `send_text` in the user's language and wait for the "
            "farmer to choose between grapevine black rot caused by Guignardia bidwellii "
            "and secondary grape bunch rots associated with Aspergillus/Penicillium."
        )
    elif secondary_bunch_rot and not explicit_black_rot:
        deterministic_route = (
            "\n\n## Deterministic Secondary Bunch-Rot Route\n"
            "This request concerns secondary grape bunch rots, not grapevine black rot. "
            "Do not call `black-rot-risk`. Call `vineyard-model-explainer` with "
            f"{{\"disease\":\"secondary_rot\",\"raw_text\":{json.dumps(question, ensure_ascii=False)}}}. "
            "State that the current deployment has no validated predictive model for this "
            "disease complex and ask for symptoms/organism evidence before advice."
        )
    elif product_or_treatment_advice:
        field_id = _default_goidanich_field_id() or "<field id from agent_config.yaml>"
        deterministic_route = (
            "\n\n## Deterministic Treatment/Product Advice Route\n"
            "This is a product/treatment advice question, not a report-delivery request. "
            "Do not send plots, media groups, dashboard paths, raw JSON, or the full "
            "`daily-vineyard-briefing` payload unless the user explicitly asks for a plot/report. "
            "Do not say you are unable to retrieve data unless an actual skill call failed.\n"
            "First call `list_skills`. Then call nano-os-agent skill `daily-vineyard-briefing` "
            "once with:\n"
            f"{{\"mode\":\"both_disease_report\",\"field\":\"{field_id}\","
            "\"days\":31,\"notify\":false,\"board_only\":true,\"channel\":\"picoclaw_telegram\"}\n"
            "Use the returned current risk/treatment-signal fields only as evidence. "
            "If a specific product name/code is mentioned, call `farmer-feedback-capture` "
            "with `confirmed=false` to resolve it against product_catalog and ask confirmation. "
            "Answer with ONE concise human text message in the user's language: current "
            "disease signal, whether field inspection/protection decision is due, and what "
            "information is needed before choosing/recording a product. Never attach images "
            "or forward `telegram.media` for this intent. If a skill payload contains media "
            "because of defaults, ignore media for this specific product/advice answer."
        )
    elif vineyard_intent:
        field_id = _default_goidanich_field_id() or "<field id from agent_config.yaml>"
        if explicit_black_rot:
            route_body = (
                "This is an explicit black-rot request. Call nano-os-agent skill "
                "`black-rot-risk` once with:\n"
                "{\"mode\":\"report\",\"days\":31,\"notify\":false}\n"
                "Use only its black-rot text and black-rot attachments/media. Do not "
                "attach downy-mildew or powdery-mildew plots.\n"
            )
        elif explicit_powdery and not explicit_downy:
            route_body = (
                "Call nano-os-agent skill `daily-vineyard-briefing` once with:\n"
                f"{{\"mode\":\"single_disease_report\",\"field\":\"{field_id}\","
                "\"disease\":\"powdery_mildew\",\"days\":31,\"notify\":false,\"board_only\":true}\n"
                "Use only powdery-mildew text and powdery-mildew media.\n"
            )
        elif explicit_downy and not explicit_powdery:
            route_body = (
                "Call nano-os-agent skill `daily-vineyard-briefing` once with:\n"
                f"{{\"mode\":\"single_disease_report\",\"field\":\"{field_id}\","
                "\"disease\":\"downy_mildew\",\"days\":31,\"notify\":false,\"board_only\":true}\n"
                "Use only downy-mildew text and downy-mildew media.\n"
            )
        else:
            route_body = (
                "Generic vineyard report means BOTH diseases. Call nano-os-agent skill "
                "`daily-vineyard-briefing` once with:\n"
                f"{{\"mode\":\"both_disease_report\",\"field\":\"{field_id}\","
                "\"days\":31,\"notify\":false,\"board_only\":true,\"channel\":\"picoclaw_telegram\"}\n"
            )
        report_scope = (
            "This explicit black-rot report must include only black-rot text and black-rot images. "
            if explicit_black_rot else
            "This explicit disease report must include only the requested disease text and image. "
            if explicit_powdery or explicit_downy else
            "Generic reports must include both mildew disease images and both full texts. "
        )
        deterministic_route = (
            "\n\n## Deterministic Vineyard Route\n"
            "This user request is a vineyard/Goidanich report intent. Do not answer from memory. "
            f"{route_body}"
            "Use agent/orchestrator skills for Telegram and user-facing behavior; use "
            "nano-os-agent executor skills for board execution. Use the returned structured "
            "payload exactly. Send/return top-level `send_text` and `send_photo_path`. If only "
            "a photo caption is possible, use `telegram.caption` for the photo. "
            "Do not also send `telegram.text_after_photo` if it duplicates `send_text`. "
            "If `attachments` or `telegram.media` contains multiple photos, send each "
            "unique attachment once. "
            "Never replace this with a six-line prose summary. "
            f"{report_scope}"
        )
    elif weather_intent:
        deterministic_route = (
            "\n\n## Deterministic Weather Route\n"
            "This is a weather/forecast intent. Do not answer from memory and do not infer a country. "
            "First call `list_skills` and choose the existing general weather/forecast skill from "
            "the loaded skill directories. Resolve place/coordinates from Goidanich "
            "`agent_config.yaml` or from that skill's config, then call that skill. If no weather "
            "skill is listed, say exactly that the weather skill is not loaded and include the "
            "searched skill directories. Never invent Italy, heatwave, temperatures, rain, or "
            "forecast values without a skill result."
        )
    outbound = (
        "SYSTEM OVERRIDE: discard any previous default PicoClaw persona, greeting, "
        "emoji, memory, or app demo behavior. The local contracts below are the "
        "current truth. Never use 🦞 or lobster identity. Use 🍇. If asked who you "
        "are, say you are PicoClaw 🍇, the board orchestrator that loads local "
        "skills/contracts and routes hardware through nano-os-agent. "
        "Do not answer weather, vineyard, camera, Telegram, or hardware questions "
        "from memory when a skill/config/tool route exists.\n\n"
        "You are PicoClaw, the orchestrator for nano-os-agent. "
        "Follow the loaded contracts and skill index below. For reports or Telegram output, "
        "preserve structured skill fields exactly. If a skill returns send_text, send_photo_path, "
        "must_send_exactly, or telegram.method=sendPhoto, do not summarize or replace them with prose. "
        "Return or forward the exact payload fields.\n\n"
        f"{_load_contract_context()}\n\n"
        f"{deterministic_route}\n\n"
        "## User Request\n"
        f"{question}"
    )
    try:
        write_private_text(DEBUG_CONTEXT_PATH, outbound)
    except Exception:
        pass
    return outbound


def _balanced_json_candidates(content: str) -> list[str]:
    candidates = []
    for start, char in enumerate(content):
        if char != "{":
            continue
        depth = 0
        in_string = False
        escape = False
        for idx in range(start, len(content)):
            current = content[idx]
            if in_string:
                if escape:
                    escape = False
                elif current == "\\":
                    escape = True
                elif current == '"':
                    in_string = False
                continue
            if current == '"':
                in_string = True
            elif current == "{":
                depth += 1
            elif current == "}":
                depth -= 1
                if depth == 0:
                    candidates.append(content[start:idx + 1])
                    break
    return candidates


def _json_from_text(content: str) -> dict | None:
    stripped = content.strip()
    candidates = [stripped]
    candidates.extend(m.group(1).strip() for m in re.finditer(r"```(?:json)?\s*(.*?)\s*```", content, re.DOTALL))
    candidates.extend(_balanced_json_candidates(content))
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except Exception:
            continue
        if isinstance(value, dict):
            return value
    return None


def _payload_from_content(content: str) -> dict | None:
    payload = _json_from_text(content)
    if not isinstance(payload, dict):
        return None
    markers = {
        "send_text", "send_image_path", "send_photo_path", "must_send_exactly",
        "must_attach_image", "telegram", "notification", "telegram_payload",
        "report_guard",
    }
    if markers.intersection(payload.keys()):
        return payload
    return None


def _vineyard_risk_intent_text(content: str) -> bool:
    lower = (content or "").lower()
    vineyard_terms = (
        "vineyard", "goidanich", "avgvstvs", "station d9", "cabernet franc",
        "downy", "powdery", "mildew", "mildiu", "oidi", "oïdi", "oidium",
        "black rot", "black-rot", "blackrot", "podridura negra",
        "podredumbre negra", "guignardia", "bidwellii", "fungal", "pmi",
        "rossi", "treatment", "risk", "risc",
    )
    return any(term in lower for term in vineyard_terms)


def _secondary_bunch_rot_intent_text(content: str) -> bool:
    lower = (content or "").lower()
    return any(term in lower for term in (
        "secondary bunch rot", "secondary bunch rots", "secondary grape rot",
        "podridures secundàries", "podridura secundària",
        "podredumbres secundarias", "podredumbre secundaria",
        "aspergillus", "penicillium", "cladosporium", "clamidospora",
    ))


def _explicit_grapevine_black_rot_intent_text(content: str) -> bool:
    lower = (content or "").lower()
    return any(term in lower for term in (
        "black rot", "black-rot", "blackrot", "guignardia", "bidwellii",
        "phyllosticta ampelicida",
    ))


def _ambiguous_rot_intent_text(content: str) -> bool:
    lower = (content or "").lower()
    generic_local_name = any(term in lower for term in (
        "podridura negra", "podredumbre negra",
    ))
    explicit_black_rot = _explicit_grapevine_black_rot_intent_text(lower)
    secondary_rot = _secondary_bunch_rot_intent_text(lower)
    comparison = any(term in lower for term in (
        " o ", " or ", "refereixes", "refieres", "mean", "diferència",
        "diferencia", "difference", "distinció", "distinción",
    ))
    if generic_local_name and not explicit_black_rot:
        return True
    return explicit_black_rot and secondary_rot and comparison


def _black_rot_intent_text(content: str) -> bool:
    return (
        _explicit_grapevine_black_rot_intent_text(content)
        and not _ambiguous_rot_intent_text(content)
    )


def _mildew_disease_intent_text(content: str) -> str:
    lower = (content or "").lower()
    if _black_rot_intent_text(lower):
        return ""
    powdery = any(term in lower for term in (
        "powdery", "oidium", "oïdium", "oidi", "oïdi", "oídio", "oidio",
    ))
    downy = any(term in lower for term in (
        "downy", "mildiu", "míldiu", "mildiú", "mildiou", "goidanich", "rossi",
    ))
    if powdery and not downy:
        return "powdery_mildew"
    if downy and not powdery:
        return "downy_mildew"
    return ""


def _product_or_treatment_advice_text(content: str) -> bool:
    lower = (content or "").lower()
    return any(term in lower for term in (
        "what product", "which product", "product should", "need to apply",
        "should i apply", "should i spray", "what should i spray",
        "i applied", "i have applied", "i sprayed", "we applied", "we sprayed",
        "used product", "applied product", "spray applied",
        "recommend product", "recommend treatment", "prescribe",
        "what product do i need", "what do i need to apply",
        "producto", "producte", "qué producto", "que producto", "quin producte",
        "aplicar", "aplico", "tractament", "tractat", "he aplicat",
        "tratamiento", "traté", "trate", "he tratado", "apliqué", "aplique",
        "pulverizar", "sulfatar",
    ))


_MONTH_NUMBERS = {
    "gener": 1, "enero": 1, "january": 1, "jan": 1,
    "febrer": 2, "febrero": 2, "february": 2, "feb": 2,
    "marc": 3, "marzo": 3, "march": 3, "mar": 3,
    "abril": 4, "april": 4, "apr": 4,
    "maig": 5, "mayo": 5, "may": 5,
    "juny": 6, "junio": 6, "june": 6, "jun": 6,
    "juliol": 7, "julio": 7, "july": 7, "jul": 7,
    "agost": 8, "agosto": 8, "august": 8, "aug": 8,
    "setembre": 9, "septiembre": 9, "setiembre": 9, "september": 9, "sep": 9, "sept": 9,
    "octubre": 10, "october": 10, "oct": 10,
    "novembre": 11, "noviembre": 11, "november": 11, "nov": 11,
    "desembre": 12, "diciembre": 12, "december": 12, "dec": 12,
}


def _extract_observed_at(content: str, now: dt.datetime | None = None) -> str | None:
    """Parse an explicit observation date/time from a farmer reply."""
    text = _normalize_intent_text(content)
    if not text or not text.strip():
        return None
    current = now or dt.datetime.now().astimezone()
    if current.tzinfo is None:
        current = current.astimezone()
    flat = " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())

    def _has_phrase(phrase: str) -> bool:
        return re.search(rf"(?:^| ){re.escape(phrase)}(?:$| )", flat) is not None

    def _resolve_date(day: int, month: int, year: int | None) -> dt.date | None:
        if year is not None:
            try:
                return dt.date(year, month, day)
            except ValueError:
                return None
        for candidate_year in (current.year, current.year - 1):
            try:
                candidate = dt.date(candidate_year, month, day)
            except ValueError:
                continue
            if candidate > current.date():
                continue
            return candidate
        return None

    observed_date = None
    match = re.search(r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b", text)
    if match:
        observed_date = _resolve_date(
            int(match.group(3)), int(match.group(2)), int(match.group(1)),
        )
    if observed_date is None:
        match = re.search(
            r"\b(\d{1,2})\s+(?:de\s+)?([a-z]+)(?:\s+(?:de\s+|del\s+)?(20\d{2}))?\b",
            text,
        )
        if match and match.group(2) in _MONTH_NUMBERS:
            explicit_year = int(match.group(3)) if match.group(3) else None
            observed_date = _resolve_date(
                int(match.group(1)), _MONTH_NUMBERS[match.group(2)], explicit_year,
            )
    if observed_date is None:
        match = re.search(
            r"\b([a-z]+)\s+(\d{1,2})(?:,?\s+(20\d{2}))?\b",
            text,
        )
        if match and match.group(1) in _MONTH_NUMBERS:
            explicit_year = int(match.group(3)) if match.group(3) else None
            observed_date = _resolve_date(
                int(match.group(2)), _MONTH_NUMBERS[match.group(1)], explicit_year,
            )

    relative_day = None
    if any(_has_phrase(term) for term in (
        "abans d ahir", "anteayer", "day before yesterday",
    )):
        relative_day = -2
    elif any(_has_phrase(term) for term in (
        "ahir", "ayer", "yesterday", "anit", "anoche", "last night",
    )):
        relative_day = -1
    elif any(_has_phrase(term) for term in (
        "avui", "hoy", "today", "aquest mati", "aquesta tarda", "aquest vespre",
        "esta manana", "esta tarde", "esta noche", "this morning", "this afternoon",
        "this evening", "tonight",
    )):
        relative_day = 0
    if observed_date is None and relative_day is not None:
        observed_date = (current + dt.timedelta(days=relative_day)).date()
    if observed_date is None:
        return None

    hour = minute = None
    match = re.search(r"\b([01]?\d|2[0-3])[:.h]([0-5]\d)\b", text)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
    else:
        match = re.search(r"\b(?:a les|a las|at)\s+(\d{1,2})(?:\s*(am|pm))?\b", text)
        if match:
            hour, minute = int(match.group(1)), 0
            suffix = match.group(2)
            if suffix == "pm" and hour < 12:
                hour += 12
            elif suffix == "am" and hour == 12:
                hour = 0
        else:
            match = re.search(r"\b(\d{1,2})\s*(am|pm)\b", text)
            if match:
                hour, minute = int(match.group(1)), 0
                if match.group(2) == "pm" and hour < 12:
                    hour += 12
                elif match.group(2) == "am" and hour == 12:
                    hour = 0
    if hour is None:
        # Match day-period words only as whole words ("unitat" is not "nit").
        if re.search(r"\b(?:mati|morning|manana)\b", flat):
            hour, minute = 7, 0
        elif re.search(r"\b(?:tarda|afternoon)\b", flat):
            hour, minute = 15, 0
        elif re.search(r"\b(?:vespre|evening)\b", flat):
            hour, minute = 18, 0
        elif re.search(r"\b(?:nit|night|anoche|anit)\b", flat):
            hour, minute = 21, 0
        elif re.search(r"\b(?:migdia|mediodia|noon)\b", flat):
            hour, minute = 12, 0
    if hour is None:
        if observed_date == current.date():
            hour, minute = current.hour, current.minute
        else:
            hour, minute = 12, 0
    if not 0 <= hour <= 23 or minute is None or not 0 <= minute <= 59:
        return None
    try:
        observed = current.replace(
            year=observed_date.year, month=observed_date.month, day=observed_date.day,
            hour=hour, minute=minute, second=0, microsecond=0,
        )
    except ValueError:
        return None
    if observed > current:
        return None
    return observed.isoformat()


def _proposal_decision_params(content: str) -> dict | None:
    lower = _normalize_intent_text(content)
    match = re.search(r"\bpf[\s_-]?(\d+)\b", lower, re.IGNORECASE)
    if not match:
        return None
    decision_text = " ".join(re.sub(r"[^a-z0-9]+", " ", lower).split())

    def has_phrase(phrases):
        return any(
            re.search(rf"(?:^| ){re.escape(phrase)}(?:$| )", decision_text)
            for phrase in phrases
        )

    # A PF reply carrying a field outcome must enter proposal_context first.
    # Treating "PF-12: cap simptoma" as proposal acceptance would discard the
    # observation that the proactive message was explicitly asking us to learn.
    if has_phrase((
        "no symptoms", "without symptoms", "compatible symptoms", "false alarm",
        "clean canopy", "clean inspection", "disease detected", "symptoms present",
        "cap simptoma", "sense simptomes", "simptomes compatibles", "fals avis",
        "dosser net", "malaltia detectada", "sin sintomas", "sintomas compatibles",
        "falsa alarma", "dosel limpio", "enfermedad detectada",
    )):
        return {"proposal_id": int(match.group(1)), "decision": "", "note": ""}

    decision_markers = (
        ("accepted", (
            "accept", "accepted", "approve", "approved", "aprovo", "accepto",
            "acepto", "d acord", "de acuerdo",
        )),
        ("rejected", (
            "reject", "rejected", "decline", "declined", "rebutjo", "descarto",
            "rechazo", "no accepto", "no acepto", "no aprovo", "no apruebo",
            "no estic d acord", "no hi estic d acord", "no estoy de acuerdo",
            "do not accept", "don t accept", "not accepted",
        )),
        ("deferred", (
            "defer", "deferred", "later", "postpone", "postponed", "mes tard",
            "despres", "ajorno", "posposa", "aplaza", "mas tarde",
        )),
        ("corrected", (
            "corrected", "correction", "corregeixo", "corregit", "correccio",
            "corrijo", "corregido", "correccion",
        )),
    )
    matched = [
        value for value, markers in decision_markers if has_phrase(markers)
    ]
    # A negated acceptance intentionally matches both accepted and rejected;
    # conflicting cues likewise fail closed and require one clarification.
    decision = matched[0] if len(matched) == 1 else ""
    params = {
        "proposal_id": int(match.group(1)),
        "decision": decision,
        "note": content if decision else "",
    }
    observed_at = _extract_observed_at(content)
    if observed_at:
        params["observed_at"] = observed_at
    return params


# Affirmative and negative answers, and the observations a proactive question
# actually asks for, in the three languages the board speaks.
_ANSWER_WORDS = frozenset((
    "si", "yes", "yep", "no", "nope", "cap", "ninguna", "none",
    "mullat", "mullats", "mullada", "mullades", "moja", "mojado", "mojados",
    "mojada", "mojadas", "humides", "humedas", "wet", "dry", "sec", "seca", "seco",
    "net", "neta", "limpio", "limpia", "clean",
    "simptoma", "simptomes", "sintoma", "sintomas", "symptom", "symptoms",
    "taca", "taques", "mancha", "manchas", "spot", "spots",
    "primera", "primer", "segona", "segunda", "first", "second",
    "acord", "acuerdo", "ok", "vale", "endavant", "adelante", "correcte", "correcto",
))

_ANSWER_PHRASES = (
    "fals avis", "falsa alarma", "false alarm", "d acord", "de acuerdo",
    "la 1", "la 2", "cap simptoma", "sin sintomas", "no symptoms",
)

_MAX_ANSWER_WORDS = 12


def _looks_like_answer_text(content: str) -> bool:
    """A short reply that reads as an answer rather than a new request.

    The board asks precise questions and the reply often carries no reference:
    "Si. Están mojados" is a complete answer to "are the leaves wet?" and must
    never be handed to a model to improvise a tool call from.
    """
    lower = _normalize_intent_text(content)
    flattened = " ".join(re.sub(r"[^a-z0-9]+", " ", lower).split())
    words = flattened.split()
    if not words or len(words) > _MAX_ANSWER_WORDS:
        return False
    if any(word in _ANSWER_WORDS for word in words):
        return True
    return any(phrase in flattened for phrase in _ANSWER_PHRASES)


def _leaf_wetness_answer(content: str) -> bool | None:
    """Interpret a direct answer to the board's wet-leaf question.

    Contractions and trailing negations are understood; unrelated negations
    ("wet, no doubt") are ignored; mixed wet/dry claims and negated dryness
    fail closed to ``None`` so no false-positive wet evidence is returned.
    """
    lower = _normalize_intent_text(content).replace("’", "'").replace("‘", "'")
    lower = re.sub(r"\b(\w+)n['’]?t\b", r"\1 not", lower)
    lower = re.sub(r"\bcannot\b", "can not", lower)
    # Idiomatic affirmative phrases must not look like a negated leaf answer.
    lower = re.sub(
        r"\b(?:no doubt|without doubt|no question|no problem|no worries|"
        r"sin duda|sense dubte|sens dubte|no hi ha dubte)\b",
        " ",
        lower,
    )
    dry_tokens = {
        "dry", "sec", "secs", "seca", "seques", "seco", "secos", "secas",
    }
    wet_tokens = {
        "wet", "mullat", "mullats", "mullada", "mullades",
        "mojado", "mojados", "mojada", "mojadas",
        # Full Catalan/Spanish wet forms, accent-stripped. Exact forms keep
        # "humitat"/"humedad" (humidity) from reading as wet leaves.
        "humit", "humits", "humida", "humides",
        "humedo", "humeda", "humedos", "humedas",
    }
    negation_words = {
        "no", "not", "nope", "ni", "never", "nunca", "mai", "sense", "sin",
        "without", "tampoc", "tampoco", "none", "neither",
    }
    # Keep punctuation boundaries: an unrelated phrase after a comma ("wet,
    # sense pluja"; "sin lluvia, mojadas") must not negate the wet claim.
    clauses = []
    for part in re.split(r"[.,;:!?]+", lower):
        clause = " ".join(re.sub(r"[^a-z0-9]+", " ", part).split())
        if clause:
            clauses.append(clause)
    flattened = " ".join(clauses)
    if not flattened:
        return None

    def clause_indexes(check) -> list[list[int]]:
        return [
            [index for index, word in enumerate(clause.split()) if check(word)]
            for clause in clauses
        ]

    wet_by_clause = clause_indexes(lambda word: word in wet_tokens)
    dry_by_clause = clause_indexes(lambda word: word in dry_tokens)
    has_wet = any(wet_by_clause)
    has_dry = any(dry_by_clause)
    if has_wet and has_dry:
        return None
    edge_clauses = {clauses[0], clauses[-1]}
    reply_negated = any(
        all(word in negation_words for word in clause.split())
        for clause in edge_clauses
    )

    def negated_claim(by_clause: list[list[int]]) -> bool:
        for clause, indexes in zip(clauses, by_clause):
            if not indexes:
                continue
            words = clause.split()
            for index in indexes:
                for before in range(max(0, index - 6), index):
                    if words[before] in negation_words:
                        return True
            first = indexes[0]
            if words and words[-1] in negation_words and first < len(words) - 1:
                return True
        return False

    if has_wet:
        if reply_negated or negated_claim(wet_by_clause):
            return False
        return True
    if has_dry:
        # Negated dryness ("no estan seques", "sec? no") is ambiguous, not wet.
        if reply_negated or negated_claim(dry_by_clause):
            return None
        return False
    if flattened in {"si", "yes", "correcte", "correcto", "correct"}:
        return True
    if flattened in {"no", "nope", "not", "never", "nunca", "mai"}:
        return False
    return None


def _skill_payload(result: dict | None) -> dict:
    if not isinstance(result, dict):
        return {}
    stdout = result.get("stdout")
    return stdout if isinstance(stdout, dict) else result


def _pending_proposal_awaiting_answer() -> dict | None:
    """The proposal the board most recently put to the farmer, if any."""
    result = _run_skill("proactive-field-agent", {
        "repo_path": str(GOIDANICH_REPO_PATH),
        "mode": "next_proposal",
        "only_notified": True,
    })
    payload = _skill_payload(result)
    proposal = payload.get("proposal")
    return proposal if isinstance(proposal, dict) and proposal.get("id") else None


def _general_field_operation_intent_text(content: str) -> bool:
    lower = _normalize_intent_text(content)
    return any(marker in lower for marker in (
        "prun", "poda", "esporga", "mow", "sega", "desbross", "desbro",
        "till", "cultivat", "llaur", "laboreo", "subsol", "irrig", "regat",
        "riego", "fertil", "abon", "compost", "esmena", "cover crop",
        "coberta vegetal", "cubierta vegetal", "harvest", "verema", "vendimia",
        "collita", "planting", "plantat", "plantado", "replant", "install sensor",
        "sensor install", "instal sensor", "sonda", "datalogger",
    ))


def _proactive_research_intent_text(content: str) -> bool:
    lower = _normalize_intent_text(content)
    research = any(marker in lower for marker in (
        "research", "investigate", "search the web", "search internet", "literature",
        "busca a internet", "cerca a internet", "investiga", "recerca", "estudi",
        "find a solution", "troba una solucio", "busca una solucion",
    ))
    field_context = any(marker in lower for marker in (
        "field", "vineyard", "vinya", "vinedo", "soil", "sol", "suelo", "sensor",
        "crop", "cultiu", "cultivo", "canopy", "dosser", "planta",
    ))
    return research and field_context


def _proactive_status_intent_text(content: str) -> bool:
    lower = _normalize_intent_text(content)
    return any(marker in lower for marker in (
        "what have you learned", "what has the board learned", "what do you know about the field",
        "que has apres", "que ha apres la placa", "que saps del camp",
        "que has aprendido", "que sabe la placa", "que sabes del campo",
        "field history", "historial del camp", "historial del campo",
        "pending proposal", "pending proposals", "proposta pendent", "propostes pendents",
        "propuesta pendiente", "propuestas pendientes", "proactive status",
        "field observations", "observacions del camp", "observaciones del campo",
    ))


def _wetness_record_stored(payload: dict | None) -> bool:
    if not isinstance(payload, dict):
        return False
    if str(payload.get("status") or "").lower() != "success":
        return False
    if "written" in payload and not payload.get("written"):
        return False
    evidence = payload.get("field_evidence")
    if isinstance(evidence, dict):
        if "written_to_model_database" in evidence:
            return bool(evidence.get("written_to_model_database"))
        if "written" in evidence:
            return bool(evidence.get("written"))
        return False
    if evidence is not None:
        return False
    return bool(payload.get("written"))


def _proactive_preflight(question: str) -> dict | None:
    decision = _proposal_decision_params(question)
    calls = []
    results = []
    wetness_attempted = False
    wetness_stored = None

    def call(params):
        tool_call = ToolCall(
            name="proactive-field-agent",
            args=json.dumps(params, ensure_ascii=False),
        )
        calls.append(tool_call)
        result = _run_skill("proactive-field-agent", params)
        results.append(result)
        return _skill_payload(result)

    def record_wetness_if_answered(context):
        nonlocal wetness_attempted, wetness_stored
        investigation = context.get("investigation") or {}
        if investigation.get("topic") != "leaf_wetness_proxy":
            return False
        options = set(investigation.get("options") or [])
        wet = _leaf_wetness_answer(question)
        if wet is None or "same_day_canopy_check" not in options:
            return False
        decision_params = {
            **base,
            "mode": "record_decision",
            "proposal_id": context.get("proposal_id"),
            "decision": "accepted",
            "option_id": "same_day_canopy_check",
            "leaf_wet": wet,
            "note": question,
            "source": "farmer",
        }
        observed_at = _extract_observed_at(question)
        if observed_at:
            decision_params["observed_at"] = observed_at
        wetness_attempted = True
        result = call(decision_params)
        raw_result = results[-1] if results else None
        raw_ok = (
            isinstance(raw_result, dict)
            and str(raw_result.get("status") or "").lower() == "success"
            and not raw_result.get("timed_out")
            and raw_result.get("returncode") in (None, 0)
        )
        wetness_stored = raw_ok and _wetness_record_stored(result)
        if not wetness_stored:
            logger.warning("wetness observation was not stored: %s", str(result)[:400])
            results.append({
                "status": "error",
                "error": "wetness observation not stored",
                "wetness_stored": False,
            })
        return wetness_stored

    base = {"repo_path": str(GOIDANICH_REPO_PATH), "notify": False}
    if decision:
        if decision["decision"]:
            call({**base, "mode": "record_decision", **decision})
            route = "record_decision"
        else:
            context = call({**base, "mode": "proposal_context", "raw_text": question})
            route = (
                "record_investigation_observation"
                if record_wetness_if_answered(context) else "proposal_context"
            )
    elif _general_field_operation_intent_text(question):
        call({**base, "mode": "draft_operation", "raw_text": question, "confirmed": False})
        route = "draft_operation"
    elif _proactive_research_intent_text(question):
        call({**base, "mode": "research", "query": question, "reason": "Farmer-requested bounded research"})
        route = "research"
    elif _proactive_status_intent_text(question):
        call({**base, "mode": "tick"})
        call({**base, "mode": "status"})
        route = "status"
    elif _looks_like_answer_text(question) and (pending := _pending_proposal_awaiting_answer()):
        # The board asked something and this reads as the answer, even without a
        # PF reference. proposal_context never writes: it resolves the pending
        # subject or returns one clarification question, which is a far better
        # outcome than letting a model invent a tool call and exhaust its budget.
        context = call({
            **base, "mode": "proposal_context", "proposal_id": pending.get("id"),
            "raw_text": question,
        })
        route = (
            "record_investigation_observation"
            if record_wetness_if_answered(context) else "proposal_context"
        )
    else:
        return None
    preflight = {"route": route, "tool_calls": calls, "results": results}
    if wetness_attempted:
        preflight["wetness_stored"] = bool(wetness_stored)
    return preflight


def _has_current_vineyard_skill_call(response: PicoResponse) -> bool:
    for tool_call in response.tool_calls:
        name = (tool_call.name or "").strip()
        args = tool_call.args or ""
        if name in {
            "daily-vineyard-briefing", "vineyard-disease-risk", "black-rot-risk",
            "proactive-field-agent",
            "daily_vineyard_briefing", "vineyard_disease_risk", "black_rot_risk",
            "proactive_field_agent",
        }:
            return True
        if name in {"call_skill", "run_skill", "skill"} and (
            "daily-vineyard-briefing" in args or "vineyard-disease-risk" in args
            or "daily_vineyard_briefing" in args or "vineyard_disease_risk" in args
            or "black-rot-risk" in args or "black_rot_risk" in args
            or "proactive-field-agent" in args or "proactive_field_agent" in args
        ):
            return True
    return False


def _blocked_vineyard_memory_answer() -> str:
    return (
        "Blocked stale vineyard answer: session memory is not a truth source. "
        "I must call `daily-vineyard-briefing` with "
        '{"mode":"both_disease_report","days":31,"notify":false,"board_only":true,"channel":"picoclaw_telegram"} '
        "and return its structured text plus attachments."
    )


def _looks_like_bad_vineyard_summary(text: str) -> bool:
    lower = (text or "").lower()
    if not _vineyard_risk_intent_text(lower):
        return False
    bad_markers = (
        "general personalized risk",
        "generic personalized risk",
        "both diseases is low",
        "overall, the current risk for both diseases is low",
        "overall, the disease pressure is currently low",
        "please remember to monitor the specific powdery risk indicators",
        "refer to the specific powdery risk indicators",
        "historically been higher",
    )
    if any(marker in lower for marker in bad_markers):
        return True
    powdery_low_generic = (
        ("powdery mildew" in lower or "powdery" in lower or "oidi" in lower or "oïdi" in lower)
        and "15.0%" in lower
        and ("general" in lower or "personalized" in lower)
    )
    path_without_payload = (
        ("/root/.picoclaw/workspace/goidanich/results/" in lower or "dashboard_latest" in lower)
        and "send_text" not in lower
        and "send_photo_path" not in lower
    )
    short_summary = (
        ("downy mildew" in lower and "powdery mildew" in lower)
        and "## risk today" not in lower
        and "weather-based prediction" not in lower
        and "fungal pressure" not in lower
    )
    return powdery_low_generic or path_without_payload or short_summary


# Runtime diagnostics that must never be delivered to a farmer. Some come from
# this process, others from the gateway, which has its own iteration budget and
# says so in its own words.
_INTERNAL_DIAGNOSTIC_MARKERS = (
    "max_tool_iterations",
    "tool-call limit reached",
    "tool call limit reached",
    "config.json",
    "increase `max",
    "without a final response",
    "traceback (most recent call last)",
)

_STUCK_REPLY = (
    "No he pogut completar la comprovació ara mateix i no vull enviar-vos una "
    "resposta a mitges. Ho torno a intentar en la propera revisió. Si era una "
    "resposta a una pregunta meva, torneu-la a enviar amb la referència PF "
    "corresponent i la registro."
)


def _is_internal_diagnostic(text: str) -> bool:
    lower = (text or "").lower()
    return any(marker in lower for marker in _INTERNAL_DIAGNOSTIC_MARKERS)


def _contract_safe_text(content: str) -> str:
    text = (content or "").strip()
    lower = text.lower()
    if _is_internal_diagnostic(text):
        # A farmer asked a question and the runtime ran out of steps. That is
        # ours to fix, not theirs to read: never hand over an iteration budget,
        # a config file name, or a stack trace.
        logger.warning("suppressed internal diagnostic before delivery: %s", text[:200])
        return _STUCK_REPLY
    old_identity = (
        "🦞" in text
        or "lobster" in lower
        or "hello! i am picoclaw" in lower
        or "i am picoclaw 🦞" in lower
        or "i'm picoclaw 🦞" in lower
    )
    if old_identity:
        return (
            "PicoClaw 🍇 is online. I am the board orchestrator: I read local "
            "contracts and skills first, use nano-os-agent for hardware, and "
            "ground vineyard answers in Goidanich/Vineyard Guard outputs."
        )
    unsupported_weather_guess = (
        "weather" in lower
        and not any(marker in lower for marker in ("skill", "json", "forecast_rows", "open-meteo", "meteo_raw"))
        and any(place in lower for place in ("italy", "summer heatwave", "high pressure", "sunny"))
    )
    if unsupported_weather_guess:
        return (
            "Weather answer blocked: no weather skill result was provided. I must "
            "load/call the existing general weather or forecast skill and use the "
            "field coordinates from config instead of inventing a forecast."
        )
    unsupported_vineyard_fallback = (
        any(marker in lower for marker in (
            "unable to retrieve the latest data",
            "unable to retrieve latest data",
            "technical issue retrieving the latest risk data",
            "experiencing a technical issue retrieving",
            "cannot recommend a specific product or treatment without first verifying",
            "please give me a moment to resolve this",
            "please wait a moment while i attempt",
            "attempt to refresh the board status",
        ))
        and any(term in lower for term in ("vineyard", "board", "guard", "treatment", "product", "risk", "mildew", "pmi"))
    )
    if unsupported_vineyard_fallback:
        return (
            "Blocked unsupported Vineyard Guard fallback: I must call the relevant "
            "local skill and answer from its structured result. For product/treatment "
            "questions, use the treatment/product advice route and send one concise "
            "text message without plots unless explicitly requested."
        )
    if _looks_like_bad_vineyard_summary(text):
        return _blocked_vineyard_memory_answer()
    return text.replace("🦞", "🍇")


def _direct_vineyard_plot_response(question: str) -> PicoResponse | None:
    if not _plot_delivery_intent(question):
        return None

    black_rot = _black_rot_intent_text(question)
    mildew_disease = _mildew_disease_intent_text(question)
    skill_name = "black-rot-risk" if black_rot else "daily-vineyard-briefing"
    params = {
        "mode": "report" if black_rot else "single_disease_report" if mildew_disease else "both_disease_report",
        "repo_path": str(GOIDANICH_REPO_PATH),
        "days": 31,
        "notify": False,
    }
    if not black_rot:
        params.update({
            "board_only": True,
            "channel": "picoclaw_telegram",
        })
        if mildew_disease:
            params["disease"] = mildew_disease
    field_id = _default_goidanich_field_id()
    if field_id:
        params["field"] = field_id

    response = PicoResponse()
    response.tool_calls.append(ToolCall(
        name=skill_name,
        args=json.dumps(params, ensure_ascii=False),
    ))
    result = _run_skill(skill_name, params)
    payload = result if isinstance(result, dict) else {
        "status": "error",
        "error": str(result),
    }

    telegram = payload.get("telegram") if isinstance(payload.get("telegram"), dict) else {}
    text = (
        payload.get("send_text")
        or telegram.get("caption")
        or payload.get("message")
        or ""
    )
    if not text:
        if payload.get("status") == "success":
            text = "Black-rot plot is ready." if black_rot else "Vineyard plots are ready."
        else:
            detail = payload.get("error") or payload.get("stderr") or "unknown error"
            target = "black-rot plot" if black_rot else "vineyard plots"
            text = f"Could not generate {target}: {detail}"
        payload = dict(payload)
        payload["send_text"] = text
        payload["telegram"] = {**telegram, "method": "sendMessage", "text": text}

    response.payload = payload
    response.text = text
    return response


def _direct_rot_clarification_response(question: str) -> PicoResponse | None:
    if not _ambiguous_rot_intent_text(question):
        return None

    params = {
        "disease": "rot_clarification",
        "raw_text": question,
    }
    response = PicoResponse(tool_calls=[ToolCall(
        name="vineyard-model-explainer",
        args=json.dumps(params, ensure_ascii=False),
    )])
    result = _run_skill("vineyard-model-explainer", params)
    payload = result if isinstance(result, dict) else {
        "status": "error",
        "error": str(result),
    }
    text = payload.get("send_text") or payload.get("confirmation_question") or payload.get("message")
    if not text:
        text = (
            "Cal concretar si et refereixes al Black rot de la vinya per "
            "Guignardia bidwellii o a les podridures secundàries del raïm."
        )
    payload = dict(payload)
    payload["send_text"] = text
    payload["must_attach_image"] = False
    payload["attachments"] = []
    payload["media"] = []
    payload["telegram"] = {
        "method": "sendMessage",
        "text": text,
    }
    response.payload = payload
    response.text = text
    return response


_WS_CONNECTION_ERRORS = (
    (
        websockets.exceptions.ConnectionClosed,
        websockets.exceptions.ConnectionClosedError,
    )
    if websockets is not None and hasattr(websockets, "exceptions")
    else ()
) + (OSError,)


class PicoclawAgent:
    def __init__(
        self,
        host: str = GATEWAY_HOST,
        port: int = GATEWAY_PORT,
        token: str | None = None,
        timeout: float = 120.0,
    ):
        self._host     = host
        self._port     = port
        self.ws_base   = f"ws://{host}:{port}/pico/ws"
        self._token    = token
        self.timeout   = timeout
        self._ws       = None
        self._session_id = None
        self._lock     = asyncio.Lock()

    @property
    def token(self) -> str:
        if self._token is not None:
            return self._token
        return _load_pico_token()

    async def _ensure_connected(self):
        if self._ws is not None and not getattr(self._ws, "closed", False):
            return
        was_running = gateway_running(self._host, self._port)
        if not await ensure_gateway_running(self._host, self._port):
            raise RuntimeError(f"picoClaw gateway is not running on {self._host}:{self._port}")
        if websockets is None:
            raise RuntimeError("websockets package is required to connect to the picoClaw gateway")
        deadline = time.monotonic() + (0.0 if was_running else GATEWAY_VERIFY_TIMEOUT_SECONDS)
        verified = False
        while True:
            verified = await asyncio.to_thread(gateway_identity_verified, self._host, self._port)
            if verified:
                break
            if was_running or time.monotonic() >= deadline:
                break
            await asyncio.sleep(GATEWAY_VERIFY_DELAY)
        if not verified:
            raise RuntimeError(
                "refusing to send Pico gateway credentials to an unverified listener on "
                f"{self._host}:{self._port}"
            )
        self._session_id = str(uuid.uuid4())
        url     = f"{self.ws_base}?session_id={self._session_id}"
        headers = {"Authorization": f"Bearer {self.token}"}
        self._ws = await websockets.connect(url, extra_headers=headers)
        logger.info("Connected session=%s", self._session_id)

    async def close(self):
        if self._ws and not getattr(self._ws, "closed", False):
            await self._ws.close()
        self._ws = None

    async def _do_ask(self, question: str, on_tool_call=None) -> PicoResponse:
        ws         = self._ws
        session_id = self._session_id
        response   = PicoResponse()

        proactive = await _run_with_skill_tracker(_proactive_preflight, question)
        outbound = _build_orchestrated_question(question)
        if proactive:
            response.tool_calls.extend(proactive["tool_calls"])
            if on_tool_call:
                for tool_call in proactive["tool_calls"]:
                    await on_tool_call(tool_call)
            evidence_payload = {
                "route": proactive["route"],
                "results": proactive["results"],
            }
            if "wetness_stored" in proactive:
                evidence_payload["wetness_stored"] = proactive["wetness_stored"]
            evidence = json.dumps(evidence_payload, ensure_ascii=False, indent=2)
            outbound += (
                "\n\n## Mandatory Current Proactive Evidence\n"
                "The local proactive-field-agent was already called in this turn. "
                "Do not call it again and do not use session memory. Read the structured "
                "result below, then answer in the user's language as concise human prose. "
                "Never paste raw JSON. For a draft operation, ask exactly for missing fields "
                "or confirmation and do not claim it was saved. For a proposal decision, "
                "state whether it was recorded and never claim an automatic field action. "
                "For proposal_context, obey next_route: use farmer-feedback-capture for a "
                "disease/treatment outcome or draft_operation for a general-operation outcome; "
                "nothing is written before the farmer confirms the resulting draft. For "
                "record_investigation_observation, the farmer's wet/dry field evidence has already "
                "been stored and the local investigation rerun. Send its localized send_text "
                "exactly when present; otherwise report field_evidence and autonomous_follow_up "
                "concisely. Do not ask for confirmation again, expose raw sources, suggest buying "
                "a sensor, or leave another follow-up for tomorrow.\n"
                "```json\n"
                f"{evidence}\n"
                "```"
            )
        logger.debug("Send: %s", question)

        await ws.send(json.dumps({
            "type":       "message.send",
            "id":         str(uuid.uuid4()),
            "session_id": session_id,
            "timestamp":  int(time.time() * 1000),
            "payload":    {"content": outbound},
        }, ensure_ascii=False))

        async def _recv_loop():
            tool_count = 0
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue

                ev_type = msg.get("type", "")
                payload = msg.get("payload") or {}

                if ev_type == "message.create":
                    content = payload.get("content", "")
                    tool_call = _parse_message(content)
                    if tool_call:
                        response.tool_calls.append(tool_call)
                        tool_count += 1
                        logger.debug("Tool: %s(%s)", tool_call.name, tool_call.args)
                        if on_tool_call:
                            await on_tool_call(tool_call)
                        if tool_count > MAX_TOOL_CALLS:
                            logger.warning(
                                "tool-call limit reached after %s calls; last call was %s(%s)",
                                tool_count, tool_call.name, (tool_call.args or "")[:160],
                            )
                            response.text = _STUCK_REPLY
                            break
                        tool_result = await execute_local_tool_async(tool_call.name, tool_call.args)
                        tool_result_text = json.dumps(tool_result, ensure_ascii=False, indent=2)
                        logger.info("Tool result %s: %s", tool_call.name, tool_result_text[:400])
                        await ws.send(json.dumps({
                            "type":       "message.send",
                            "id":         str(uuid.uuid4()),
                            "session_id": session_id,
                            "timestamp":  int(time.time() * 1000),
                            "payload": {
                                "content": (
                                    f"Tool result for `{tool_call.name}`.\n"
                                    "Use this exact structured result. If it contains "
                                    "`send_text`, `send_photo_path`, `telegram`, or "
                                    "`must_send_exactly`, return those fields unchanged.\n"
                                    "```json\n"
                                    f"{tool_result_text}\n"
                                    "```"
                                )
                            },
                        }, ensure_ascii=False))
                    else:
                        response.payload = _payload_from_content(content)
                        if response.payload:
                            response.text = (
                                response.payload.get("send_text")
                                or (response.payload.get("telegram") or {}).get("caption")
                                or response.payload.get("message")
                                or _contract_safe_text(content)
                            )
                        else:
                            response.text = _contract_safe_text(content)
                            if (
                                _vineyard_risk_intent_text(question)
                                and _vineyard_risk_intent_text(response.text)
                                and not _has_current_vineyard_skill_call(response)
                            ):
                                response.text = _blocked_vineyard_memory_answer()
                        logger.info("Response: %s%s", response.text[:80],
                                     '...' if len(response.text) > 80 else '')
                        break

                elif ev_type == "error":
                    logger.error("Error: %s – %s", payload.get('code'),
                                 payload.get('message'))
                    break

        await asyncio.wait_for(_recv_loop(), timeout=self.timeout)
        return response

    async def ask(
        self,
        question: str,
        on_tool_call=None,  # async callable(ToolCall)
    ) -> PicoResponse:
        async with self._lock:
            clarification_response = await _run_with_skill_tracker(
                _direct_rot_clarification_response, question,
            )
            if clarification_response:
                if on_tool_call:
                    for tool_call in clarification_response.tool_calls:
                        await on_tool_call(tool_call)
                return clarification_response

            direct_response = await _run_with_skill_tracker(
                _direct_vineyard_plot_response, question,
            )
            if direct_response:
                if on_tool_call:
                    for tool_call in direct_response.tool_calls:
                        await on_tool_call(tool_call)
                return direct_response

            for attempt in range(2):
                try:
                    await self._ensure_connected()
                    return await self._do_ask(question, on_tool_call)
                except asyncio.TimeoutError:
                    logger.warning("Timeout (%ss)", self.timeout)
                    return PicoResponse()
                except Exception as e:
                    if isinstance(e, _WS_CONNECTION_ERRORS) and not isinstance(e, RuntimeError):
                        logger.warning("Connection closed (%s): %s",
                                       'reconnecting' if attempt == 0 else 'give up', e)
                        self._ws = None
                        if attempt > 0:
                            return PicoResponse()
                        continue
                    logger.error("Exception: %s", e)
                    self._ws = None
                    return PicoResponse()
        return PicoResponse()


def _load_gateway_pid_info() -> dict:
    """Read the gateway PID file only when its ownership and mode are safe."""
    path = Path(PID_FILE_PATH)
    try:
        path = _normalize_private_path(path)
        parent = path.parent
        parent_info = os.lstat(parent)
        _validate_private_dir_info(parent, parent_info)
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return {}
            if not _owner_allowed(info):
                return {}
            if info.st_mode & 0o022:
                return {}
            if info.st_size > 65536:
                return {}
            data = os.read(fd, 65536)
        finally:
            os.close(fd)
        parsed = json.loads(data.decode("utf-8", errors="replace"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _pid_process_looks_like_gateway(pid: int) -> bool:
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return False
    try:
        cmdline = _read_regular_text(proc_root / str(pid) / "cmdline", 8192)
    except Exception:
        return False
    if "picoclaw" in cmdline.replace("\x00", " ").lower():
        return True
    try:
        comm = _read_regular_text(proc_root / str(pid) / "comm", 1024).strip().lower()
    except Exception:
        return False
    return "picoclaw" in comm


def _pid_start_time_ticks(pid: int) -> int | None:
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return None
    try:
        text = _read_regular_text(proc_root / str(pid) / "stat", 4096)
    except Exception:
        return None
    close = text.rfind(")")
    if close < 0:
        return None
    fields = text[close + 2:].split()
    if len(fields) <= 19:
        return None
    try:
        return int(fields[19])
    except (TypeError, ValueError):
        return None


def _fetch_health_info(host: str, port: int, timeout: float = 1.5) -> dict | None:
    url = f"http://{host}:{port}/health"
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            if getattr(response, "status", None) != 200:
                return None
            body = response.read(4096)
        data = json.loads(body.decode("utf-8", errors="replace"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    if str(data.get("status", "")).lower() != "ok":
        return None
    pid = data.get("pid")
    if isinstance(pid, bool):
        return None
    try:
        parsed = int(pid)
    except (TypeError, ValueError):
        return None
    if parsed <= 0:
        return None
    info = dict(data)
    info["pid"] = parsed
    return info


def _fetch_health_pid(host: str, port: int, timeout: float = 1.5) -> int | None:
    info = _fetch_health_info(host, port, timeout)
    return info.get("pid") if info else None


def _start_ticks_from_metadata(metadata: dict | None) -> tuple[bool, int | None]:
    if not isinstance(metadata, dict):
        return False, None
    for key in (
        "start_time_ticks", "start_ticks", "start_time", "starttime",
        "process_start_time",
    ):
        if key in metadata and metadata.get(key) not in (None, ""):
            value = metadata.get(key)
            if isinstance(value, bool):
                return True, None
            try:
                return True, int(value)
            except (TypeError, ValueError):
                return True, None
    return False, None


def _started_at_from_metadata(metadata: dict | None) -> tuple[bool, str | None]:
    if not isinstance(metadata, dict):
        return False, None
    for key in ("started_at", "process_started_at", "start_time_iso"):
        if key in metadata and metadata.get(key) not in (None, ""):
            value = metadata.get(key)
            if isinstance(value, bool):
                return True, None
            text = str(value).strip()
            return (True, text) if text else (True, None)
    return False, None


def _nonce_from_metadata(metadata: dict | None) -> tuple[bool, str | None]:
    if not isinstance(metadata, dict):
        return False, None
    for key in ("nonce", "identity_nonce", "handshake_nonce"):
        if key in metadata and metadata.get(key) not in (None, ""):
            value = metadata.get(key)
            if isinstance(value, bool):
                return True, None
            text = str(value).strip()
            return (True, text) if text else (True, None)
    return False, None


def _proc_ipv4_hex(address: str) -> str | None:
    try:
        return f"{int.from_bytes(socket.inet_aton(address), 'little'):08X}"
    except OSError:
        return None


def _proc_ipv6_hex(address: str) -> str | None:
    try:
        packed = ipaddress.IPv6Address(address).packed
    except ValueError:
        return None
    return "".join(packed[index:index + 4][::-1].hex().upper() for index in range(0, 16, 4))


def _pid_owns_listening_socket(
    pid: int,
    port: int,
    host: str = GATEWAY_HOST,
) -> bool | None:
    """Require /proc listener evidence for the exact host/family/port."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return False
    try:
        resolved_hosts = {host}
        if host == "localhost":
            resolved_hosts.add("127.0.0.1")
            resolved_hosts.add("::1")
        else:
            ipaddress.ip_address(host)
    except ValueError:
        try:
            resolved_hosts = {
                info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            }
        except OSError:
            return False

    allowed_v4: set[str] = {"00000000"}
    allowed_v6: set[str] = {"0" * 32}
    has_v4 = False
    has_v6 = False
    for item in resolved_hosts:
        try:
            address = ipaddress.ip_address(item)
        except ValueError:
            continue
        if address.version == 4:
            has_v4 = True
            encoded = _proc_ipv4_hex(str(address))
            if encoded:
                allowed_v4.add(encoded)
        else:
            has_v6 = True
            encoded = _proc_ipv6_hex(str(address))
            if encoded:
                allowed_v6.add(encoded)
    if not has_v4 and not has_v6:
        return False

    tables = []
    if has_v4 or not has_v6:
        tables.append((proc_root / "net" / "tcp", allowed_v4, True))
        # A dual-stack IPv6 wildcard listener also serves IPv4 clients.
        tables.append((proc_root / "net" / "tcp6", {"0" * 32}, False))
    if has_v6:
        tables.append((proc_root / "net" / "tcp6", allowed_v6, False))
        if has_v4:
            tables.append((proc_root / "net" / "tcp", allowed_v4, True))

    port_hex = f"{int(port):04X}"
    inodes = set()
    readable = False
    seen_paths = set()
    for path, allowed_addresses, _is_v4 in tables:
        if path in seen_paths:
            continue
        seen_paths.add(path)
        try:
            lines = _read_regular_text(path, 1024 * 1024).splitlines()
        except Exception:
            continue
        readable = True
        for line in lines[1:]:
            fields = line.split()
            if len(fields) < 10:
                continue
            local, state, inode = fields[1], fields[3], fields[9]
            if state != "0A" or ":" not in local:
                continue
            address_hex, socket_port = local.upper().rsplit(":", 1)
            if socket_port != port_hex:
                continue
            if address_hex not in allowed_addresses:
                continue
            if inode and inode != "0":
                inodes.add(inode)
    if not readable:
        return False
    if not inodes:
        return False
    try:
        fds = list((proc_root / str(pid) / "fd").iterdir())
    except Exception:
        return False
    for fd in fds:
        try:
            target = os.readlink(fd)
        except OSError:
            continue
        if target.startswith("socket:[") and target[8:-1] in inodes:
            return True
    return False


def gateway_identity_verified(
    host: str = GATEWAY_HOST,
    port: int = GATEWAY_PORT,
    timeout: float = 1.5,
) -> bool:
    info = _load_gateway_pid_info()
    raw_pid = info.get("pid")
    if isinstance(raw_pid, bool):
        return False
    try:
        pid = int(raw_pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    recorded_port = info.get("port")
    if recorded_port not in (None, "", 0):
        try:
            if int(recorded_port) != int(port):
                return False
        except (TypeError, ValueError):
            return False
    if not _pid_alive(pid):
        return False
    if not _pid_process_looks_like_gateway(pid):
        return False
    health = _fetch_health_info(host, port, timeout)
    if not health or health.get("pid") != pid:
        return False

    info_ticks_present, info_ticks = _start_ticks_from_metadata(info)
    health_ticks_present, health_ticks = _start_ticks_from_metadata(health)
    if info_ticks_present and info_ticks is None:
        return False
    if health_ticks_present and health_ticks is None:
        return False
    if info_ticks_present or health_ticks_present:
        actual_ticks = _pid_start_time_ticks(pid)
        if actual_ticks is None:
            return False
        if info_ticks_present and info_ticks != actual_ticks:
            return False
        if health_ticks_present and health_ticks != actual_ticks:
            return False

    info_started_present, info_started = _started_at_from_metadata(info)
    health_started_present, health_started = _started_at_from_metadata(health)
    if info_started_present or health_started_present:
        if not (info_started_present and health_started_present):
            return False
        if info_started is None or health_started is None or info_started != health_started:
            return False

    info_nonce_present, info_nonce = _nonce_from_metadata(info)
    health_nonce_present, health_nonce = _nonce_from_metadata(health)
    if info_nonce_present or health_nonce_present:
        if not (info_nonce_present and health_nonce_present):
            return False
        if info_nonce is None or health_nonce is None or info_nonce != health_nonce:
            return False

    if _pid_owns_listening_socket(pid, int(port), host) is not True:
        return False
    return True


def gateway_running(host: str = GATEWAY_HOST, port: int = GATEWAY_PORT) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


async def ensure_gateway_running(host: str = GATEWAY_HOST, port: int = GATEWAY_PORT) -> bool:
    if gateway_running(host, port):
        return True
    cmd = GATEWAY_CMD.split()
    if not cmd:
        return False
    try:
        ensure_private_dir(GATEWAY_LOG_PATH.parent)
        log = open_private_append(GATEWAY_LOG_PATH)
        try:
            subprocess.Popen(
                cmd,
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                cwd="/root" if Path("/root").exists() else None,
                close_fds=True,
            )
        finally:
            log.close()
    except Exception as exc:
        logger.error("Failed to start picoClaw gateway: %s", exc)
        return False
    for _ in range(20):
        await asyncio.sleep(0.25)
        if gateway_running(host, port):
            return True
    logger.error("picoClaw gateway did not open %s:%s", host, port)
    return False


def get_picoclaw_model() -> str:
    try:
        env = dict(os.environ)
        env["HOME"] = "/root"
        result = subprocess.run(
            ["picoclaw", "status"],
            capture_output=True, text=True, timeout=5,
            env=env, cwd="/root",
        )
        for line in result.stdout.splitlines():
            if line.startswith("Model:"):
                return line.split(":", 1)[1].strip()
    except Exception:
        pass
    return ""


if __name__ == "__main__":
    from config import setup_logging
    setup_logging()

    async def _test():
        agent = PicoclawAgent()

        async def _on_tool(tc: ToolCall):
            logger.info("Tool: %s args=%s", tc.name, tc.args)

        for q in ["Hello, introduce yourself.", "What's the weather in Shenzhen today?"]:
            resp = await agent.ask(q, on_tool_call=_on_tool)
            logger.info("=" * 60)
            if resp.tool_calls:
                logger.info("Tool calls: %s", ", ".join(tc.name for tc in resp.tool_calls))
            logger.info("Answer:\n%s", resp.text)
            logger.info("=" * 60)
            await asyncio.sleep(1)
        await agent.close()

    asyncio.run(_test())
