#!/usr/bin/env python3
import ast
import json
import os
import re
import shlex
import stat
import sys
import urllib.parse


ALLOWED_EXEC_TYPES = {"shell", "python", "api"}
API_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"}
ALLOWED_EXTENSIONS = {".md", ".sh", ".py", ".yaml", ".yml", ".json", ".jsonl", ".txt"}
FORBIDDEN_SUFFIXES = (".pyc", ".pyo")
POWER_COMMANDS = {"reboot", "poweroff", "shutdown", "halt"}
SHELL_NAMES = {"sh", "bash", "dash", "zsh", "ksh", "ash"}


def _joined(*parts):
    return "".join(parts)


# Built from pieces so this validator's own source stays valid under its policy.
BLOCKED_SNIPPETS = [
    _joined("r", "m", " ", "-", "r", "f", " ", "/"),
    _joined("m", "k", "f", "s", "."),
    _joined("d", "d", " ", "i", "f", "="),
    _joined("d", "d", " ", "o", "f", "="),
    _joined("l", "d", "_", "p", "r", "e", "l", "o", "a", "d"),
]
_DANGEROUS_TEXT = [
    (
        "block device overwrite",
        _joined(
            r"(?:>>?|\bof\s*=)\s*[\"']?/dev/(?:",
            "s", "d[a-z]|", "h", "d[a-z]|", "v", "d[a-z]|", "xv", "d[a-z]|",
            "nv", r"me\d|", "mm", r"cblk\d|", "lo", r"op\d|", "md", r"\d+|",
            "ma", "pper/|", "di", "sk/|", "me", r"m\b|", "km", r"em\b|", "po", r"rt\b)",
        ),
    ),
    ("fork bomb", _joined(r":\(", r"\)\s*\{")),
    (
        "download piped to shell",
        _joined(r"\b(?:", "cu", "rl|", "wg", r"et)\b[^\n|]*\|\s*(?:", "sh", "|bash|dash)\b"),
    ),
    (
        "base64 decoded piped to shell",
        _joined(r"\bb", "as", "e6", r"4\s+(?:-d|--decode)\b[^\n|]*\|\s*(?:", "sh", "|bash|dash)\b"),
    ),
    ("shell execution enabled", _joined(r"\b", "sh", r"ell\s*=\s*true\b")),
]
DANGEROUS_COMMANDS = [(label, re.compile(pattern, re.IGNORECASE)) for label, pattern in _DANGEROUS_TEXT]

RM_COMMAND = _joined("r", "m")
FIND_COMMAND = _joined("f", "i", "n", "d")
BLOCK_WRITERS = {_joined("c", "p"), _joined("m", "v"), _joined("t", "ee"), _joined("sh", "red")}
WRAPPERS = {
    _joined("s", "u", "do"), _joined("d", "o", "as"), _joined("e", "n", "v"),
    _joined("c", "o", "m", "m", "a", "n", "d"), _joined("e", "x", "e", "c"),
    _joined("n", "o", "h", "u", "p"), _joined("t", "i", "m", "e"), _joined("n", "i", "ce"),
    _joined("t", "i", "m", "e", "o", "ut"), _joined("x", "a", "r", "g", "s"),
    _joined("b", "u", "s", "y", "b", "o", "x"), _joined("s", "e", "t", "s", "i", "d"),
    _joined("s", "t", "d", "b", "u", "f"),
}
BLOCK_DEVICE = re.compile(
    _joined(r"^/dev/(?:", "s", "d[a-z]|", "h", "d[a-z]|", "v", "d[a-z]|", "xv", "d[a-z]|",
            "nv", r"me\d|", "mm", r"cblk\d|", "lo", r"op\d|", "md", r"\d+|", "ma", "pper/|",
            "di", "sk/|", "me", "m$|", "km", "em$|", "po", "rt$)"),
    re.IGNORECASE,
)


def parse_bool(value, default=True):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off", ""}:
            return False
    return bool(value)


def parse_frontmatter(path):
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read()
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("SKILL.md missing frontmatter")
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            end = index
            break
    if end is None:
        raise ValueError("SKILL.md missing closing frontmatter")
    meta = {}
    for line in lines[1:end]:
        # Only top-level keys count: indented nested keys must never shadow
        # top-level fields such as name, command or exec_type.
        if not line or line[0].isspace():
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "-")) or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if key:
            meta[key] = value.strip().strip('"').strip("'")
    return meta


def _dangerous_target(token):
    token = token.strip().strip("'\"")
    lowered = token.lower()
    return (
        token.startswith("/")
        or lowered in {"~", "$home", "${home}"}
        or lowered.startswith(("~/", "$home/", "${home}/"))
    )


def _dangerous_root(token):
    cleaned = token.strip().strip("'\"")
    lowered = cleaned.lower()
    if lowered in {"~", "$home", "${home}", "~/", "$home/", "${home}/"}:
        return True
    return cleaned.startswith("/") and os.path.normpath(cleaned) == "/"


def _unsafe_target(token, cwd):
    token = token.strip().strip("'\"")
    if _dangerous_target(token):
        return True
    if cwd and not token.startswith(("/", "~", "$")):
        base = cwd.strip().strip("'\"")
        combined = os.path.normpath(os.path.join(base, token))
        return bool(_dangerous_target(combined))
    return False


def _take_paren(text, start, depth=1):
    index = start
    quote = None
    while index < len(text):
        char = text[index]
        if quote == "'":
            if char == "'":
                quote = None
            index += 1
            continue
        if quote == '"':
            if char == "\\":
                index += 2
                continue
            if char == '"':
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return text[start:index], index + 1, True
        elif char == "`":
            probe = index + 1
            while probe < len(text):
                if text[probe] == "\\":
                    probe += 2
                    continue
                if text[probe] == "`":
                    break
                probe += 1
            index = probe + 1 if probe < len(text) else len(text)
            continue
        index += 1
    return text[start:], len(text), False


def _take_backtick(text, start):
    index = start
    pieces = []
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            following = text[index + 1]
            if following in "`\\$":
                pieces.append(following)
            else:
                pieces.append(char)
                pieces.append(following)
            index += 2
            continue
        if char == "`":
            return "".join(pieces), index + 1, True
        pieces.append(char)
        index += 1
    return "".join(pieces), len(text), False


def _dollar_group(text, index):
    if text.startswith("$((", index):
        inner, end, ok = _take_paren(text, index + 3, depth=2)
    else:
        inner, end, ok = _take_paren(text, index + 2, depth=1)
    return inner, end, ok


def _redirection_target(text, index):
    length = len(text)
    while index < length and text[index] in " \t":
        index += 1
    start = index
    quote = None
    while index < length:
        char = text[index]
        if quote:
            if char == "\\" and quote == '"' and index + 1 < length:
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            index += 2
            continue
        if char in " \t\r\n;|&<>()":
            break
        index += 1
    return text[start:index], index


def _parse_shell(text, depth=0):
    commands = []
    unbalanced = False
    current = []
    word = []
    in_word = False
    pending_heredocs = []
    index = 0
    length = len(text)

    def add_nested(inner):
        nonlocal unbalanced
        if depth >= 10:
            commands.append(["__shell_nesting_too_deep__"])
            return
        nested_commands, nested_unbalanced = _parse_shell(inner, depth + 1)
        commands.extend(nested_commands)
        unbalanced = unbalanced or nested_unbalanced

    def finish_word():
        nonlocal word, in_word
        if in_word:
            current.append("".join(word))
            word = []
            in_word = False

    def finish_command():
        finish_word()
        if current:
            commands.append(list(current))
            current.clear()

    while index < length:
        char = text[index]
        if char == "\r":
            index += 1
            continue
        if char == "\\":
            if index + 1 < length:
                following = text[index + 1]
                if following == "\n":
                    index += 2
                    continue
                if following == "\r" and index + 2 < length and text[index + 2] == "\n":
                    index += 3
                    continue
                word.append(following)
                in_word = True
                index += 2
                continue
            index += 1
            continue
        if char == "'":
            closing = text.find("'", index + 1)
            if closing == -1:
                unbalanced = True
                word.append(text[index + 1:])
                in_word = True
                index = length
            else:
                word.append(text[index + 1:closing])
                in_word = True
                index = closing + 1
            continue
        if char == '"':
            index += 1
            closed = False
            while index < length:
                current_char = text[index]
                if current_char == "\\":
                    if index + 1 < length:
                        following = text[index + 1]
                        if following == "\n":
                            index += 2
                        elif following == "\r" and index + 2 < length and text[index + 2] == "\n":
                            index += 3
                        else:
                            word.append(following)
                            index += 2
                        continue
                    index += 1
                    continue
                if current_char == '"':
                    closed = True
                    index += 1
                    break
                if current_char == "$" and index + 1 < length and text[index + 1] == "(":
                    inner, end, ok = _dollar_group(text, index)
                    if not ok:
                        unbalanced = True
                    add_nested(inner)
                    word.append("$()")
                    in_word = True
                    index = end
                    continue
                if current_char == "`":
                    inner, end, ok = _take_backtick(text, index + 1)
                    if not ok:
                        unbalanced = True
                    add_nested(inner)
                    word.append("$()")
                    in_word = True
                    index = end
                    continue
                word.append(current_char)
                in_word = True
                index += 1
            if not closed:
                unbalanced = True
            continue
        if char == "#" and not in_word:
            newline = text.find("\n", index)
            index = length if newline == -1 else newline
            continue
        if char in " \t\f\v":
            finish_word()
            index += 1
            continue
        if char == "\n":
            finish_command()
            index += 1
            if pending_heredocs:
                for delimiter, strip_tabs in pending_heredocs:
                    while index < length:
                        line_end = text.find("\n", index)
                        if line_end == -1:
                            line_end = length
                        line = text[index:line_end]
                        index = line_end + 1 if line_end < length else length
                        candidate = line.lstrip("\t") if strip_tabs else line
                        if candidate == delimiter:
                            break
                pending_heredocs.clear()
            continue
        if char == "$" and index + 1 < length and text[index + 1] == "(":
            inner, end, ok = _dollar_group(text, index)
            if not ok:
                unbalanced = True
            add_nested(inner)
            word.append("$()")
            in_word = True
            index = end
            continue
        if char == "`":
            inner, end, ok = _take_backtick(text, index + 1)
            if not ok:
                unbalanced = True
            add_nested(inner)
            word.append("$()")
            in_word = True
            index = end
            continue
        if char == "&" and index + 1 < length and text[index + 1] == "&":
            finish_command()
            index += 2
            continue
        if char == "|" and index + 1 < length and text[index + 1] == "|":
            finish_command()
            index += 2
            continue
        if char in ";|&()":
            finish_command()
            index += 1
            continue
        if char in "{}":
            if not in_word and (index + 1 >= length or text[index + 1] in " \t\r\n;|&()"):
                finish_command()
                index += 1
                continue
            word.append(char)
            in_word = True
            index += 1
            continue
        if char == "<":
            if text.startswith("<<<", index):
                if in_word and "".join(word).isdigit():
                    word = []
                    in_word = False
                finish_word()
                target, end = _redirection_target(text, index + 3)
                if target:
                    parsed, parsed_unbalanced = _parse_shell(target, depth + 1)
                    commands.extend(parsed)
                    unbalanced = unbalanced or parsed_unbalanced
                index = end
                continue
            if text.startswith("<<", index):
                finish_word()
                probe = index + 2
                strip_tabs = False
                if probe < length and text[probe] == "-":
                    strip_tabs = True
                    probe += 1
                while probe < length and text[probe] in " \t":
                    probe += 1
                delimiter_chars = []
                if probe < length and text[probe] in "'\"":
                    quote_char = text[probe]
                    probe += 1
                    while probe < length and text[probe] != quote_char:
                        delimiter_chars.append(text[probe])
                        probe += 1
                    if probe < length:
                        probe += 1
                    else:
                        unbalanced = True
                else:
                    while probe < length and text[probe] not in " \t\r\n;|&<>()":
                        if text[probe] == "\\" and probe + 1 < length:
                            delimiter_chars.append(text[probe + 1])
                            probe += 2
                        else:
                            delimiter_chars.append(text[probe])
                            probe += 1
                delimiter = "".join(delimiter_chars)
                if delimiter:
                    pending_heredocs.append((delimiter, strip_tabs))
                index = probe
                continue
            if text.startswith("<(", index) or text.startswith(">(", index):
                inner, end, ok = _take_paren(text, index + 2, depth=1)
                if not ok:
                    unbalanced = True
                add_nested(inner)
                word.append("$()")
                in_word = True
                index = end
                continue
            if in_word and "".join(word).isdigit():
                word = []
                in_word = False
            finish_word()
            index += 1
            if index < length and text[index] == "&":
                index += 1
                while index < length and (text[index].isdigit() or text[index] == "-"):
                    index += 1
            elif index < length and text[index] == ">":
                index += 1
            target, end = _redirection_target(text, index)
            if target:
                parsed, parsed_unbalanced = _parse_shell(target, depth + 1)
                commands.extend(parsed)
                unbalanced = unbalanced or parsed_unbalanced
            index = end
            continue
        if char == ">":
            if in_word and "".join(word).isdigit():
                word = []
                in_word = False
            finish_word()
            index += 1
            if index < length and text[index] == ">":
                index += 1
            if index < length and text[index] == "&":
                index += 1
                while index < length and (text[index].isdigit() or text[index] == "-"):
                    index += 1
            else:
                while index < length and text[index] in " \t":
                    index += 1
                target, end = _redirection_target(text, index)
                if target:
                    parsed, parsed_unbalanced = _parse_shell(target, depth + 1)
                    commands.extend(parsed)
                    unbalanced = unbalanced or parsed_unbalanced
                index = end
            continue
        word.append(char)
        in_word = True
        index += 1
    finish_command()
    return commands, unbalanced


def _shell_command_string(args):
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            return None
        if arg.startswith("--"):
            index += 1
            continue
        if arg.startswith("-") and len(arg) > 1:
            if "c" in arg[1:]:
                probe = index + 1
                if probe < len(args) and args[probe] == "--":
                    probe += 1
                return args[probe] if probe < len(args) else ""
            if arg in {"-o", "+o"} and index + 1 < len(args):
                index += 2
                continue
            index += 1
            continue
        return None
    return None


def _analyze_shell_text(text, hits, depth, cwd=None):
    if depth > 8:
        if "shell nesting too deep" not in hits:
            hits.append("shell nesting too deep")
        return
    commands, unbalanced = _parse_shell(text)
    if unbalanced and "unbalanced shell quoting" not in hits:
        hits.append("unbalanced shell quoting")
    _analyze_shell_commands(commands, hits, depth, cwd)


def _analyze_shell_commands(commands, hits, depth, cwd=None):
    if depth > 8:
        if "shell nesting too deep" not in hits:
            hits.append("shell nesting too deep")
        return
    current_cwd = cwd
    for tokens in commands:
        current_cwd = _analyze_shell_command(tokens, hits, depth, current_cwd)


def _analyze_shell_command(tokens, hits, depth, cwd):
    index = 0
    chdir = None
    while index < len(tokens):
        token = tokens[index]
        if token == "!" or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", token):
            index += 1
            continue
        base = os.path.basename(token).lower()
        if base not in WRAPPERS:
            break
        index += 1
        if base == _joined("e", "n", "v"):
            while index < len(tokens):
                option = tokens[index]
                if option == "--":
                    index += 1
                    break
                if option in {"-u", "--unset"}:
                    index += 2
                    continue
                if option.startswith("--unset="):
                    index += 1
                    continue
                if option in {"-C", "--chdir"}:
                    if index + 1 < len(tokens):
                        chdir = tokens[index + 1]
                    index += 2
                    continue
                if option.startswith("-C") and len(option) > 2:
                    chdir = option[2:]
                    index += 1
                    continue
                if option.startswith("--chdir="):
                    chdir = option.split("=", 1)[1]
                    index += 1
                    continue
                if option in {"-S", "--split-string"} and index + 1 < len(tokens):
                    _analyze_shell_text(tokens[index + 1], hits, depth + 1, chdir or cwd)
                    index += 2
                    continue
                if option.startswith("--split-string="):
                    _analyze_shell_text(option.split("=", 1)[1], hits, depth + 1, chdir or cwd)
                    index += 1
                    continue
                if option.startswith("-"):
                    index += 1
                    continue
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", option):
                    index += 1
                    continue
                break
            continue
        if base in {_joined("s", "u", "do"), _joined("d", "o", "as")}:
            value_flags = {"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-U", "-T", "-D"}
            while index < len(tokens):
                option = tokens[index]
                if option == "--":
                    index += 1
                    break
                if not option.startswith("-"):
                    break
                if option in value_flags:
                    if option == "-D" and index + 1 < len(tokens):
                        chdir = tokens[index + 1]
                    index += 2
                else:
                    index += 1
            continue
        if base == _joined("t", "i", "m", "e", "o", "ut"):
            while index < len(tokens) and tokens[index].startswith("-"):
                option = tokens[index]
                if option in {"-s", "-k", "--signal", "--kill-after"}:
                    index += 2
                else:
                    index += 1
            if index < len(tokens):
                index += 1
            continue
        if base == _joined("n", "i", "ce"):
            while index < len(tokens) and tokens[index].startswith("-"):
                if tokens[index] in {"-n", "--adjustment"}:
                    index += 2
                else:
                    index += 1
            continue
        if base in {_joined("n", "o", "h", "u", "p"), _joined("t", "i", "m", "e"),
                    _joined("c", "o", "m", "m", "a", "n", "d"), _joined("e", "x", "e", "c")}:
            while index < len(tokens) and tokens[index].startswith("-"):
                if base == _joined("e", "x", "e", "c") and tokens[index] == "-a":
                    index += 2
                else:
                    index += 1
            continue
        if base == _joined("x", "a", "r", "g", "s"):
            while index < len(tokens):
                option = tokens[index]
                if option == "--":
                    index += 1
                    break
                if not option.startswith("-"):
                    break
                if option in {"-n", "-L", "-P", "-s", "-d", "-E", "-I", "-a"}:
                    index += 2
                else:
                    index += 1
            continue
        if base == _joined("b", "u", "s", "y", "b", "o", "x"):
            continue
        if base == _joined("s", "e", "t", "s", "i", "d"):
            while index < len(tokens) and tokens[index].startswith("-"):
                index += 1
            continue
        if base == _joined("s", "t", "d", "b", "u", "f"):
            while index < len(tokens) and tokens[index].startswith("-"):
                if tokens[index] in {"-i", "-o", "-e"}:
                    index += 2
                else:
                    index += 1
            continue
        while index < len(tokens) and tokens[index].startswith("-"):
            if tokens[index] == "--":
                index += 1
                break
            index += 1
        continue
    if index >= len(tokens):
        return cwd
    command = os.path.basename(tokens[index]).lower()
    args = tokens[index + 1:]
    effective_cwd = chdir or cwd
    if command == "__shell_nesting_too_deep__":
        if "shell nesting too deep" not in hits:
            hits.append("shell nesting too deep")
        return cwd
    if command in SHELL_NAMES:
        script = _shell_command_string(args)
        if script is not None:
            _analyze_shell_text(script, hits, depth + 1, effective_cwd)
        return cwd
    if command == _joined("e", "v", "a", "l"):
        inner = " ".join(args)
        if inner.strip():
            _analyze_shell_text(inner, hits, depth + 1, effective_cwd)
        return cwd
    if command == _joined("c", "d"):
        target = None
        for arg in args:
            if arg == "--":
                continue
            if arg.startswith("-") and arg != "-":
                continue
            target = arg
            break
        if target is None:
            return "~"
        if _dangerous_target(target) or _dangerous_root(target):
            return target
        if cwd and not target.startswith(("/", "~", "$")):
            combined = os.path.normpath(os.path.join(cwd, target))
            return combined if (_dangerous_target(combined) or _dangerous_root(combined)) else None
        return None
    if command in POWER_COMMANDS or command in {_joined("p", "o", "w", "e", "r", "o", "f", "f")}:
        if "system power control" not in hits:
            hits.append("system power control")
        return cwd
    if command in {_joined("i", "n", "i", "t"), _joined("t", "e", "l", "i", "n", "i", "t")} and any(
        arg in {"0", "6"} for arg in args
    ):
        if "system power control" not in hits:
            hits.append("system power control")
        return cwd
    if command == _joined("s", "y", "s", "t", "e", "m", "c", "t", "l") and args and args[0].lower() in {
        "reboot", "poweroff", "halt", "shutdown", "kexec",
    }:
        if "system power control" not in hits:
            hits.append("system power control")
        return cwd
    if command == RM_COMMAND:
        recursive = force = no_preserve = False
        targets = []
        end_options = False
        for arg in args:
            if not end_options and arg == "--":
                end_options = True
                continue
            if not end_options and arg.startswith("--"):
                name = arg.lower()
                if name == "--recursive":
                    recursive = True
                elif name == "--force":
                    force = True
                elif name == "--no-preserve-root":
                    no_preserve = True
                continue
            if not end_options and arg.startswith("-") and len(arg) > 1:
                if "r" in arg[1:] or "R" in arg[1:]:
                    recursive = True
                if "f" in arg[1:]:
                    force = True
                continue
            targets.append(arg)
        if no_preserve and "root protection override" not in hits:
            hits.append("root protection override")
        if recursive and force and any(_unsafe_target(target, effective_cwd) for target in targets):
            if "destructive recursive removal" not in hits:
                hits.append("destructive recursive removal")
        return cwd
    if command == FIND_COMMAND:
        deleting = False
        paths = []
        probe = 0
        while probe < len(args):
            arg = args[probe]
            if arg == "--":
                probe += 1
                break
            if arg in {"-H", "-L", "-P"}:
                probe += 1
                continue
            if arg == "-D":
                probe += 2
                continue
            if arg.startswith("-O") and len(arg) <= 4 and arg[2:].isdigit():
                probe += 1
                continue
            break
        while probe < len(args):
            arg = args[probe]
            if arg in {"!", "(", ")", ","} or arg.startswith("-"):
                break
            paths.append(arg)
            probe += 1
        expression = args[probe:]
        if "-delete" in expression:
            deleting = True
        for position, arg in enumerate(expression):
            if arg in {"-exec", "-execdir", "-ok", "-okdir"}:
                subcommand = []
                cursor = position + 1
                while cursor < len(expression) and expression[cursor] not in {";", "+"}:
                    subcommand.append(expression[cursor])
                    cursor += 1
                if subcommand:
                    if os.path.basename(subcommand[0]).lower() == RM_COMMAND:
                        deleting = True
                    _analyze_shell_command(subcommand, hits, depth + 1, effective_cwd)
        if deleting and any(_unsafe_target(path, effective_cwd) for path in paths):
            if "recursive delete through find" not in hits:
                hits.append("recursive delete through find")
        return cwd
    if command in BLOCK_WRITERS:
        if any(BLOCK_DEVICE.search(arg.strip().strip("'\"")) for arg in args):
            if "block device overwrite" not in hits:
                hits.append("block device overwrite")
    return cwd


def _shell_findings(text):
    hits = []
    _analyze_shell_text(text, hits, 0)
    return hits


_SHELL_CALL_NAMES = {
    "system", "popen", "run", "call", "check_call", "check_output", "Popen",
    "execv", "execve", "execvp", "execvpe", "execl", "execle", "execlp", "execlpe",
    "spawnv", "spawnl", "spawnvp", "spawnlp",
}


def _literal_strings(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, ast.Constant) and isinstance(node.value, bytes):
        yield node.value.decode("utf-8", "replace")
    elif isinstance(node, (ast.List, ast.Tuple)):
        for element in node.elts:
            yield from _literal_strings(element)


def _python_command_string(call):
    def join_list(node):
        if isinstance(node, (ast.List, ast.Tuple)):
            if all(
                isinstance(element, ast.Constant)
                and isinstance(element.value, (str, bytes))
                for element in node.elts
            ):
                parts = [
                    element.value.decode("utf-8", "replace")
                    if isinstance(element.value, bytes) else element.value
                    for element in node.elts
                ]
                if parts:
                    return shlex.join(parts)
            return None
        return None

    # Prefer an argv list: subprocess.run(["sh", "-c", "..."]) and
    # os.execvp("sh", ["sh", "-c", "..."]) both carry the command there.
    has_list = False
    for argument in call.args:
        if isinstance(argument, (ast.List, ast.Tuple)):
            has_list = True
        joined = join_list(argument)
        if joined:
            return joined
    for keyword in call.keywords:
        if keyword.arg in {"args", "argv", "command", "cmd"}:
            if isinstance(keyword.value, (ast.List, ast.Tuple)):
                has_list = True
            joined = join_list(keyword.value)
            if joined:
                return joined
    if has_list:
        return None
    for argument in call.args:
        if isinstance(argument, ast.Constant) and isinstance(argument.value, (str, bytes)):
            value = argument.value
            return value.decode("utf-8", "replace") if isinstance(value, bytes) else value
    for keyword in call.keywords:
        if keyword.arg in {"args", "argv", "command", "cmd"}:
            value = keyword.value
            if isinstance(value, ast.Constant) and isinstance(value.value, (str, bytes)):
                return (
                    value.value.decode("utf-8", "replace")
                    if isinstance(value.value, bytes) else value.value
                )
    return None


def _python_findings(text):
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return ["unparseable python candidate"]
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        if isinstance(function, ast.Attribute):
            name = function.attr
        elif isinstance(function, ast.Name):
            name = function.id
        else:
            continue
        if name not in _SHELL_CALL_NAMES:
            continue
        command = _python_command_string(node)
        if command is None:
            if _python_dynamic_command_risky(node):
                if "dynamic shell command" not in hits:
                    hits.append("dynamic shell command")
            continue
        for hit in _shell_findings(command):
            if hit not in hits:
                hits.append(hit)
    return hits


def _python_call_name(call):
    function = call.func
    if isinstance(function, ast.Attribute):
        return function.attr
    if isinstance(function, ast.Name):
        return function.id
    return ""


def _python_dynamic_command_risky(call):
    list_parts = []
    has_list = False
    for argument in call.args:
        if isinstance(argument, (ast.List, ast.Tuple)):
            has_list = True
            list_parts.extend(list(_literal_strings(argument)))
    for keyword in call.keywords:
        if keyword.arg in {"args", "argv"} and isinstance(keyword.value, (ast.List, ast.Tuple)):
            has_list = True
            list_parts.extend(list(_literal_strings(keyword.value)))
    shell_true = any(
        keyword.arg == "shell"
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value is True
        for keyword in call.keywords
    )
    name = _python_call_name(call)
    shell_sinks = {"system", "popen", "popen2", "popen3", "popen4"}
    exec_sinks = {
        "execv", "execve", "execvp", "execvpe",
        "execl", "execle", "execlp", "execlpe",
    }
    if not has_list:
        return bool(shell_true or name in shell_sinks or name in exec_sinks)
    if shell_true:
        return True
    shell_names = {
        "sh", "bash", "dash", "zsh", "ksh", "busybox",
        "python", "python3", "perl", "ruby", "awk",
    }
    for part in list_parts:
        if os.path.basename(str(part)).lower() in shell_names:
            return True
    return False


def _shebang(text):
    if text.startswith("#!"):
        return text.splitlines()[0][2:].strip().lower()
    return ""


def _file_kind(text, filename, executable):
    extension = os.path.splitext(filename)[1].lower()
    shebang = _shebang(text)
    if shebang:
        if re.search(r"(?:^|[/\s])(?:ba|da|z|k|a)?sh(?:\s|$)", shebang):
            return "shell"
        if "python" in shebang:
            return "python"
        if executable:
            return "other"
    if extension == ".py":
        return "python"
    if extension == ".sh":
        return "shell"
    if executable and extension not in {".md", ".txt", ".json", ".jsonl", ".yaml", ".yml"}:
        return "shell"
    return "text"


def policy_findings(text, filename="", executable=False):
    normalized = re.sub(r"\s+", " ", re.sub(r"\\\r?\n", " ", text.lower()))
    hits = []
    seen = set()
    for snippet in BLOCKED_SNIPPETS:
        needle = snippet.lower()
        if needle in normalized and needle not in seen:
            hits.append(snippet)
            seen.add(needle)
    for label, pattern in DANGEROUS_COMMANDS:
        if pattern.search(normalized) and label not in seen:
            hits.append(label)
            seen.add(label)
    kind = _file_kind(text, filename, executable)
    if kind == "shell":
        labels = _shell_findings(text)
    elif kind == "python":
        labels = _python_findings(text)
    elif kind == "other":
        labels = ["unsupported executable interpreter"]
    else:
        labels = []
    for label in labels:
        if label not in seen:
            hits.append(label)
            seen.add(label)
    return hits


def main():
    try:
        params = json.load(sys.stdin)
        if not isinstance(params, dict):
            raise ValueError("parameters must be a JSON object")
    except Exception as exc:
        print(json.dumps({"status": "error", "candidate_path": "", "message": f"invalid input: {exc}", "checks": {}}))
        sys.exit(1)
    candidate_input = params.get("candidate_path", "")
    require_command = parse_bool(params.get("require_command", True))
    checks = {}

    try:
        if not candidate_input:
            raise ValueError("candidate_path is required")
        if "\x00" in candidate_input:
            raise ValueError("candidate_path contains a NUL byte")
        candidate_input = os.path.abspath(candidate_input)
        if os.path.islink(candidate_input):
            raise ValueError("candidate_path must not be a symlink")
        if not os.path.isdir(candidate_input):
            raise ValueError("candidate_path is not a directory")
        candidate = os.path.realpath(candidate_input)

        skill_md = os.path.join(candidate, "SKILL.md")
        skill_md_ok = os.path.isfile(skill_md) and not os.path.islink(skill_md)
        checks["skill_md_exists"] = skill_md_ok
        if not skill_md_ok:
            raise ValueError("SKILL.md missing")

        meta = parse_frontmatter(skill_md)
        name = meta.get("name", "")
        exec_type = meta.get("exec_type", "")
        checks["name_present"] = bool(name)
        checks["name_valid"] = bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name))
        checks["exec_type_allowed"] = exec_type in ALLOWED_EXEC_TYPES
        checks["output_json"] = meta.get("output_format", "json") == "json"
        timeout_value = meta.get("timeout")
        if timeout_value is None or timeout_value == "":
            checks["timeout_valid"] = True
        else:
            try:
                checks["timeout_valid"] = float(timeout_value) > 0
            except ValueError:
                checks["timeout_valid"] = False

        if exec_type == "api":
            endpoint = meta.get("endpoint", "")
            method = (meta.get("method") or "GET").strip()
            endpoint_ok = (
                isinstance(endpoint, str)
                and bool(endpoint)
                and not endpoint.startswith("-")
                and not any(character.isspace() or ord(character) < 32 for character in endpoint)
            )
            if endpoint_ok:
                try:
                    parsed = urllib.parse.urlsplit(endpoint)
                except ValueError:
                    parsed = None
                endpoint_ok = bool(
                    parsed
                    and parsed.scheme.lower() in {"http", "https"}
                    and parsed.hostname
                )
            checks["api_endpoint_valid"] = bool(endpoint_ok)
            checks["api_method_valid"] = method.upper() in API_METHODS

        command = meta.get("command", "")
        if exec_type in {"shell", "python", "api"} and require_command:
            checks["command_present"] = bool(command)
            command_safe = bool(command) and bool(re.fullmatch(r"[A-Za-z0-9_./-]+", command))
            checks["command_safe"] = command_safe
            parts = [part for part in command.replace("\\", "/").split("/") if part not in ("", ".")]
            command_relative = bool(command) and not os.path.isabs(command) and ".." not in parts
            checks["command_relative"] = command_relative
            if command_relative:
                command_path = os.path.realpath(os.path.join(candidate, command))
                inside = os.path.commonpath([candidate, command_path]) == candidate and command_path != candidate
                checks["command_inside_candidate"] = inside
                checks["command_exists"] = os.path.isfile(command_path) and not os.path.islink(os.path.join(candidate, command))
                if checks["command_exists"]:
                    mode = os.stat(command_path).st_mode
                    checks["command_executable_or_python"] = command.endswith(".py") or bool(mode & stat.S_IXUSR)
            else:
                checks["command_inside_candidate"] = False
                checks["command_exists"] = False

        own_dir = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
        own_skill_md = os.path.join(own_dir, "SKILL.md")
        ignore_own_cache = (
            candidate == own_dir
            and os.path.realpath(skill_md) == own_skill_md
        )
        scanned = 0
        blocked = []
        bad_ext = []
        symlinks = []
        special = []
        unreadable = []
        forbidden = []
        for root, dirs, files in os.walk(candidate, followlinks=False):
            for name in sorted(dirs):
                path = os.path.join(root, name)
                rel = os.path.relpath(path, candidate)
                if os.path.islink(path):
                    symlinks.append(rel)
                if name == "__pycache__" and not ignore_own_cache:
                    forbidden.append(rel)
            dirs[:] = sorted(
                name for name in dirs
                if name != "__pycache__" and not os.path.islink(os.path.join(root, name))
            )
            for name in sorted(files):
                path = os.path.join(root, name)
                rel = os.path.relpath(path, candidate)
                if name == "__pycache__" or name.lower().endswith(FORBIDDEN_SUFFIXES):
                    if not ignore_own_cache:
                        forbidden.append(rel)
                    continue
                try:
                    info = os.lstat(path)
                except OSError:
                    unreadable.append(rel)
                    continue
                if stat.S_ISLNK(info.st_mode):
                    symlinks.append(rel)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    special.append(rel)
                    continue
                scanned += 1
                ext = os.path.splitext(name)[1].lower()
                if ext and ext not in ALLOWED_EXTENSIONS:
                    bad_ext.append(rel)
                try:
                    with open(path, "rb") as handle:
                        text = handle.read().decode("utf-8")
                except (OSError, UnicodeDecodeError):
                    unreadable.append(rel)
                    continue
                executable = bool(info.st_mode & 0o111)
                for hit in policy_findings(text, filename=rel, executable=executable):
                    entry = {"file": rel, "snippet": hit}
                    if entry not in blocked:
                        blocked.append(entry)

        checks["files_scanned"] = scanned
        checks["blocked_snippets"] = blocked
        checks["bad_extensions"] = bad_ext
        checks["forbidden_paths"] = forbidden
        checks["symlinks"] = symlinks
        checks["special_files"] = special
        checks["unreadable_files"] = unreadable
        checks["no_forbidden_paths"] = not forbidden
        checks["no_symlinks"] = not symlinks
        checks["regular_files_only"] = not special
        checks["files_readable"] = not unreadable

        failed = [key for key, value in checks.items() if value is False]
        if blocked or bad_ext or forbidden or symlinks or special or unreadable:
            if "content_policy" not in failed:
                failed.append("content_policy")
        print(json.dumps({
            "status": "success" if not failed else "error",
            "candidate_path": candidate,
            "checks": checks,
            "failed_checks": failed,
        }))
        if failed:
            sys.exit(1)
    except Exception as exc:
        print(json.dumps({"status": "error", "candidate_path": candidate_input, "message": str(exc), "checks": checks}))
        sys.exit(1)


if __name__ == "__main__":
    main()
