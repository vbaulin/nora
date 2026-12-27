#!/usr/bin/env python3
"""Bring a measured value to a target, using what was learned by experiment.

``equipment.json`` beside this file holds the control, the reader, the range
that was tried and the measured response. A request outside that range is
refused: nothing is known there.
"""

import json
import math
import os
import pwd
import re
import resource
import secrets
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path


DEFAULT_OUTPUT_LIMIT = 4 * 1024 * 1024


class SandboxViolation(RuntimeError):
    fatal = True


def unprivileged_identity():
    """Return an unprivileged (uid, gid) when running as root, else None."""
    if os.geteuid() != 0:
        return None
    for name in ("nobody", "nogroup", "daemon"):
        try:
            entry = pwd.getpwnam(name)
        except KeyError:
            continue
        uid, gid = int(entry.pw_uid), int(entry.pw_gid)
        if uid == 0 or gid == 0:
            continue
        if uid < 0 or gid < 0:
            uid, gid = 65534, 65534
        return uid, gid
    raise SandboxViolation("refusing to run candidate skill as root: no unprivileged user is available")


def _apply_sandbox(spec):
    os.umask(0o077)
    try:
        _, hard = resource.getrlimit(resource.RLIMIT_CORE)
        resource.setrlimit(resource.RLIMIT_CORE, (0, hard if hard != resource.RLIM_INFINITY else 0))
    except (ValueError, OSError, AttributeError):
        pass

    def lower(kind, value):
        try:
            _, hard = resource.getrlimit(kind)
            if hard != resource.RLIM_INFINITY:
                value = min(value, hard)
            resource.setrlimit(kind, (value, value))
        except (ValueError, OSError, AttributeError):
            pass

    if spec.get("cpu_seconds"):
        lower(resource.RLIMIT_CPU, max(1, int(spec["cpu_seconds"])))
    if spec.get("memory_bytes"):
        lower(resource.RLIMIT_AS, int(spec["memory_bytes"]))
    if spec.get("fsize_bytes"):
        lower(resource.RLIMIT_FSIZE, int(spec["fsize_bytes"]))
    if spec.get("max_processes"):
        limit = spec.get("_nproc_limit")
        if limit is None:
            raise RuntimeError("could not apply the process limit")
        try:
            _, hard = resource.getrlimit(resource.RLIMIT_NPROC)
            value = int(limit)
            if hard != resource.RLIM_INFINITY:
                value = min(value, int(hard))
            resource.setrlimit(resource.RLIMIT_NPROC, (value, value))
        except (ValueError, OSError, AttributeError) as exc:
            raise RuntimeError("could not apply the process limit") from exc
    uid, gid = spec.get("uid"), spec.get("gid")
    if uid is not None or gid is not None:
        if os.geteuid() != 0:
            raise RuntimeError("cannot separate candidate privileges without root")
        if uid is None or gid is None or int(uid) == 0 or int(gid) == 0:
            raise RuntimeError("invalid unprivileged identity")
        try:
            os.setgroups([])
        except (AttributeError, OSError) as exc:
            raise RuntimeError("could not clear supplementary groups") from exc
        os.setgid(int(gid))
        os.setuid(int(uid))


def _kill_process_group(pgid, wait=1.0):
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.01)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _read_proc_processes():
    if not os.path.isdir("/proc"):
        return None
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    processes = []
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open(f"/proc/{pid}/stat", "rb") as handle:
                raw = handle.read()
            closing = raw.rfind(b")")
            if closing < 0:
                continue
            fields = raw[closing + 2:].split()
            ppid = int(fields[1])
            pgrp = int(fields[2])
            session = int(fields[3])
        except (OSError, ValueError, IndexError):
            continue
        uid = None
        try:
            with open(f"/proc/{pid}/status", "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if line.startswith("Uid:"):
                        parts = line.split()
                        if len(parts) > 1:
                            uid = int(parts[1])
                        break
        except (OSError, ValueError, IndexError):
            pass
        if uid is None:
            try:
                uid = os.stat(f"/proc/{pid}").st_uid
            except OSError:
                pass
        environ = b""
        try:
            with open(f"/proc/{pid}/environ", "rb") as handle:
                environ = handle.read()
        except OSError:
            pass
        cwd = None
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            pass
        processes.append({
            "pid": pid, "ppid": ppid, "pgrp": pgrp, "session": session,
            "uid": uid, "environ": environ, "cwd": cwd,
        })
    return processes or None


def _ps_processes():
    try:
        proc = subprocess.Popen(
            ["ps", "eww", "-axo", "pid=,ppid=,pgid=,uid=,command="],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, close_fds=True,
        )
    except OSError:
        return None
    helper_pid = proc.pid
    try:
        stdout, _ = proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.communicate(timeout=1)
        except Exception:
            pass
        return None
    if proc.returncode != 0 or not stdout.strip():
        return None
    processes = []
    for line in stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        try:
            pid, ppid, pgid, uid = (int(parts[index]) for index in range(4))
        except ValueError:
            continue
        if pid == helper_pid:
            continue
        processes.append({
            "pid": pid, "ppid": ppid, "pgrp": pgid, "session": None, "uid": uid,
            "environ": parts[4].encode("utf-8", "replace"), "cwd": None,
        })
    return processes or None


def _list_processes():
    processes = _read_proc_processes()
    if processes is not None:
        return processes
    return _ps_processes()


def _enable_subreaper():
    if not sys.platform.startswith("linux"):
        return
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(36, 1, 0, 0, 0)
    except Exception:
        pass


def _has_ancestor(pid, ancestor, by_pid):
    current = pid
    seen = set()
    while current in by_pid and current not in seen:
        seen.add(current)
        current = by_pid[current]["ppid"]
        if current == ancestor:
            return True
    return False


def _find_survivors(processes, baseline, root_pid, marker, cwd):
    by_pid = {item["pid"]: item for item in processes}
    own = os.getpid()
    cwd_prefix = None
    if cwd:
        try:
            cwd_prefix = os.path.realpath(str(cwd))
        except OSError:
            cwd_prefix = None
    matched = set()
    for pid, info in by_pid.items():
        if pid in (own, root_pid):
            continue
        found = bool(marker and marker in info.get("environ", b""))
        if not found and pid not in baseline:
            if info["pgrp"] == root_pid:
                found = True
            elif root_pid in (info.get("session"),):
                found = True
            elif info["ppid"] == own or info["ppid"] == root_pid:
                found = True
            elif _has_ancestor(pid, root_pid, by_pid):
                found = True
            elif cwd_prefix and info.get("cwd"):
                child_cwd = info["cwd"]
                try:
                    child_cwd = os.path.realpath(child_cwd)
                except OSError:
                    pass
                if child_cwd == cwd_prefix or child_cwd.startswith(cwd_prefix + os.sep):
                    found = True
        if found:
            matched.add(pid)
    return matched


def _reap_child(pid):
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass


def _stop_survivors(initial, root_pid, baseline, marker, cwd, wait=2.0):
    remaining = set(initial)
    processes = _list_processes()
    if processes is None:
        return True, False
    if not remaining:
        remaining = _find_survivors(processes, baseline, root_pid, marker, cwd)
    if not remaining:
        return False, True
    found_any = True
    deadline = time.monotonic() + wait
    while remaining and time.monotonic() < deadline:
        for pid in list(remaining):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                remaining.discard(pid)
            except PermissionError:
                pass
        for pid in list(remaining):
            _reap_child(pid)
        time.sleep(0.01)
        processes = _list_processes()
        if processes is None:
            return found_any, False
        visible = {item["pid"] for item in processes}
        remaining &= visible
        remaining |= _find_survivors(processes, baseline, root_pid, marker, cwd)
    for pid in remaining:
        _reap_child(pid)
    return found_any, not remaining


def _run_process(arguments, stdin_data, cwd, environment, timeout, sandbox):
    output_limit = int((sandbox or {}).get("output_limit") or DEFAULT_OUTPUT_LIMIT)
    stdin_file = tempfile.TemporaryFile()
    stdout_file = tempfile.TemporaryFile()
    stderr_file = tempfile.TemporaryFile()
    try:
        stdin_file.write(stdin_data)
        stdin_file.seek(0)
        sandbox_spec = dict(sandbox) if sandbox is not None else None
        marker = None
        baseline = set()
        if sandbox_spec is not None:
            marker = secrets.token_hex(16).encode("ascii")
            environment = dict(environment or {})
            environment["NORA_SANDBOX_TOKEN"] = marker.decode("ascii")
            maximum = sandbox_spec.get("max_processes")
            if not maximum:
                raise SandboxViolation("sandbox requires a maximum process count")
            uid, gid = sandbox_spec.get("uid"), sandbox_spec.get("gid")
            if uid is not None or gid is not None:
                if os.geteuid() != 0:
                    raise SandboxViolation("cannot separate candidate privileges without root")
                if uid is None or gid is None or int(uid) == 0 or int(gid) == 0:
                    raise SandboxViolation("invalid unprivileged identity for the sandbox")
                target_uid = int(uid)
            else:
                target_uid = os.getuid()
            processes = _list_processes()
            if processes is None:
                raise SandboxViolation("cannot inspect processes to sandbox the candidate")
            current_count = sum(1 for item in processes if item.get("uid") == target_uid)
            try:
                _, hard = resource.getrlimit(resource.RLIMIT_NPROC)
            except (ValueError, OSError, AttributeError) as exc:
                raise SandboxViolation("could not read the process limit") from exc
            limit = int(current_count) + int(maximum)
            if hard != resource.RLIM_INFINITY:
                limit = min(limit, int(hard))
            if limit <= 0:
                raise SandboxViolation("could not apply a process limit")
            sandbox_spec["_nproc_limit"] = limit
            baseline = {item["pid"] for item in processes}
            _enable_subreaper()
        preexec_fn = None
        if sandbox_spec is not None:
            def preexec_fn():
                _apply_sandbox(sandbox_spec)
        try:
            proc = subprocess.Popen(
                arguments,
                stdin=stdin_file,
                stdout=stdout_file,
                stderr=stderr_file,
                cwd=cwd,
                env=environment,
                start_new_session=True,
                preexec_fn=preexec_fn,
                close_fds=True,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            if sandbox_spec is not None:
                raise SandboxViolation(f"could not start the skill in the sandbox: {exc}") from exc
            raise
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                proc.wait()
            _kill_process_group(proc.pid, wait=2.0)
            if sandbox_spec is not None:
                found, stopped = _stop_survivors(set(), proc.pid, baseline, marker, cwd)
                if found and not stopped:
                    raise SandboxViolation(
                        "skill left a surviving child process that could not be stopped")
            exc = subprocess.TimeoutExpired(arguments, timeout)
            exc.fatal = True
            raise exc
        except BaseException:
            _kill_process_group(proc.pid, wait=2.0)
            if sandbox_spec is not None:
                _stop_survivors(set(), proc.pid, baseline, marker, cwd)
            raise
        try:
            os.killpg(proc.pid, 0)
            group_alive = True
        except ProcessLookupError:
            group_alive = False
        except PermissionError:
            group_alive = True
        group_stopped = True
        if group_alive:
            group_stopped = _kill_process_group(proc.pid)
        survivors_found = False
        survivors_stopped = True
        if sandbox_spec is not None:
            survivors_found, survivors_stopped = _stop_survivors(
                set(), proc.pid, baseline, marker, cwd
            )
        if sandbox_spec is not None and (group_alive or survivors_found):
            if not (group_stopped and survivors_stopped):
                raise SandboxViolation(
                    "skill left a surviving child process that could not be stopped")
            raise SandboxViolation("skill left a surviving child process")
        returncode = proc.returncode
        stdout_file.seek(0)
        stdout_data = stdout_file.read(output_limit + 1)
        stderr_file.seek(0)
        stderr_data = stderr_file.read(output_limit + 1)
        if len(stdout_data) > output_limit or len(stderr_data) > output_limit:
            raise SandboxViolation(f"skill output exceeded {output_limit} bytes")
        return returncode, stdout_data, stderr_data
    finally:
        for handle in (stdin_file, stdout_file, stderr_file):
            try:
                handle.close()
            except OSError:
                pass


def frontmatter(path):
    meta = {}
    for line in path.read_text(encoding="utf-8").split("---", 2)[1].splitlines():
        if ":" in line and not line.startswith((" ", "-", "#")):
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip().strip("\"'")
    return meta


def call_skill(skills_dir, name, params, timeout=60, sandbox=None):
    """Run an installed skill the way the executor does."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", str(name)):
        raise ValueError(f"unsafe skill name: {name}")
    folder = Path(skills_dir) / name
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError(f"the skill {name} is not a real directory")
    if (folder / "SKILL.md").is_symlink():
        raise ValueError(f"the SKILL.md of {name} must not be a symlink")
    meta = frontmatter(folder / "SKILL.md")
    requested = folder / meta.get("command", "./run.sh")
    if requested.is_symlink():
        raise ValueError(f"the command of {name} must not be a symlink")
    command = requested.resolve()
    if folder.resolve() not in command.parents:
        raise ValueError(f"the command of {name} is outside its folder")
    if sandbox is None:
        environment = dict(os.environ)
    else:
        environment = dict(sandbox.get("env") or {})
    data, arguments = b"", [str(command)]
    if meta.get("exec_type") == "python":
        arguments = [sys.executable, str(command)]
    if meta.get("input_format", "env") == "stdin" or meta.get("exec_type") == "python":
        data = json.dumps(params).encode()
    elif meta.get("input_format") == "args":
        arguments += [f"--{key}={value}" for key, value in params.items()]
    else:
        environment.update({f"SKILL_{key.upper()}": str(value) for key, value in params.items()})
    returncode, stdout_data, stderr_data = _run_process(
        arguments, data, folder, environment, timeout, sandbox
    )
    text = stdout_data.decode("utf-8", "replace")
    try:
        result = json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        detail = stderr_data.decode("utf-8", "replace").strip()[-200:]
        raise ValueError(f"{name} answered without JSON{': ' + detail if detail else ''}")
    if returncode or str(result.get("status")) in {"error", "failed", "skipped"}:
        raise ValueError(f"{name}: {result.get('error') or result.get('reason') or result.get('status')}")
    return result


def pluck(record, key):
    for part in str(key).split("."):
        record = record[part]
    return float(record)


class Bench:
    """One control and one reading, used the same way in learning and in use."""

    def __init__(self, skills_dir, spec, sleep=time.sleep):
        self.skills_dir, self.spec, self.sleep = skills_dir, spec, sleep

    def set(self, value):
        control = self.spec["control"]
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{value!r} is not a number")
        if not math.isfinite(number):
            raise ValueError(f"{value!r} is not a finite number")
        low, high = float(control["min"]), float(control["max"])
        if control.get("whole_numbers"):
            rounded = int(round(number))
            if not (low <= rounded <= high):
                raise ValueError(
                    f"{number:g} rounds to {rounded}, outside the allowed range"
                )
            value = rounded
        else:
            if not (low <= number <= high):
                raise ValueError(f"{number:g} is outside the allowed range")
            value = number
        call_skill(self.skills_dir, control["skill"],
                   {**(control.get("params") or {}), control["parameter"]: value})
        return value

    def measure(self, settle=True):
        observe = self.spec["observe"]
        if settle:
            self.sleep(float(self.spec.get("settle_seconds", 2)))
        return statistics.median(
            pluck(call_skill(self.skills_dir, observe["skill"], observe.get("params") or {}),
                  observe["key"])
            for _ in range(int(self.spec.get("readings", 3))))


def interpolate(points, x):
    """Piecewise straight line through (x, y) points sorted by x."""
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x0 <= x <= x1:
            return y0 if x1 == x0 else y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    raise ValueError(f"{x:g} is outside what was learned "
                     f"({points[0][0]:g} to {points[-1][0]:g})")


def main():
    try:
        folder = Path(__file__).resolve().parent
        equipment_path = folder / "equipment.json"
        if equipment_path.is_symlink():
            raise ValueError("equipment.json must not be a symlink")
        saved = json.loads(equipment_path.read_text())
        params = json.loads(sys.stdin.read() or "{}")
        bench = Bench(folder.parent, saved["bench"])
        if params.get("target") is not None:
            if not saved["one_direction"]:
                raise ValueError("this response turns back on itself: give a setting, not a target")
            setting = interpolate(saved["setting_for"], float(params["target"]))
        elif params.get("setting") is not None:
            setting = float(params["setting"])
        else:
            raise ValueError("give a target or a setting")
        expected = interpolate(saved["response"], setting)
        setting = bench.set(setting)
        value = bench.measure()
        print(json.dumps({
            "status": "success", "setting": setting, "expected": round(expected, 6),
            "measured": value, "as_learned": abs(value - expected) <= saved["tolerance"],
        }))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
