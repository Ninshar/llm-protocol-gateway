"""Execution boundary for the guarded harness.

Everything that touches the workspace or a command goes through this module:

* workspace-relative paths only, with real-path (symlink) verification;
* sensitive files/directories are denied for reads and writes;
* writes are limited to configured source prefixes and suffixes;
* commands must match an allow-listed argv prefix and never use a shell;
* a sanitized environment is passed to child processes;
* wall-clock timeout and user cancellation terminate the whole process tree;
* output, file reads and search results are bounded.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence


class SandboxViolation(PermissionError):
    def __init__(self, code: str, message: str, *, path: str | None = None):
        self.code = code
        self.path = path
        super().__init__(f"[{code}] {message}")


@dataclass
class CommandResult:
    exit_code: int | None
    output: str
    timed_out: bool = False
    cancelled: bool = False
    truncated: bool = False
    duration_ms: int = 0
    command: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.cancelled

    def to_dict(self) -> dict[str, Any]:
        return {
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
            "output": self.output,
            "truncated": self.truncated,
            "duration_ms": self.duration_ms,
        }


IGNORED_DIR_NAMES = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".deps",
    ".tmp",
    ".harness_tmp",
}
SENSITIVE_DIR_NAMES = {".ssh", ".aws", "secrets"}
SENSITIVE_FILE_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials*",
    "secrets.*",
)
PROTECTED_CONFIG_NAMES = {
    "pyproject.toml",
    "pytest.ini",
    "setup.cfg",
    "tox.ini",
    "setup.py",
    "conftest.py",
    ".gitignore",
    "requirements.txt",
}


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def tree_manifest(root: str | os.PathLike[str]) -> dict[str, str]:
    """Map relative POSIX paths to content hashes or ``link:<target>``."""
    root = Path(root)
    result: dict[str, str] = {}

    def walk(base: Path, prefix: str) -> None:
        if not base.exists():
            return
        for entry in sorted(os.scandir(base), key=lambda e: e.name):
            name = entry.name
            rel = f"{prefix}/{name}" if prefix else name
            if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
                try:
                    target = os.readlink(entry.path)
                except OSError:
                    target = "<unreadable-link>"
                result[rel] = "link:" + str(target)
                continue
            if entry.is_dir(follow_symlinks=False):
                if name in IGNORED_DIR_NAMES:
                    continue
                walk(Path(entry.path), rel)
                continue
            if entry.is_file(follow_symlinks=False):
                digest = hashlib.sha256()
                try:
                    with open(entry.path, "rb") as fh:
                        for chunk in iter(lambda: fh.read(65536), b""):
                            digest.update(chunk)
                except OSError:
                    result[rel] = "unreadable"
                else:
                    result[rel] = digest.hexdigest()

    walk(root, "")
    return result


def manifest_fingerprint(manifest: dict[str, str]) -> str:
    return hashlib.sha256(canonical_json(manifest).encode("utf-8")).hexdigest()


def tree_fingerprint(root: str | os.PathLike[str]) -> str:
    return manifest_fingerprint(tree_manifest(root))


class Sandbox:
    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        allowed_commands: Iterable[Sequence[str]],
        timeout_s: float = 30.0,
        env_allowlist: Iterable[str] | None = None,
        output_limit_chars: int = 12000,
        writable_prefixes: Iterable[str] = ("src/",),
        writable_suffixes: Iterable[str] = (".py",),
        protected_basenames: Iterable[str] = (),
        max_read_lines: int = 200,
        max_read_chars: int = 24000,
        max_file_bytes: int = 256_000,
    ):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.allowed_commands = [tuple(str(a) for a in cmd) for cmd in allowed_commands]
        if not self.allowed_commands:
            raise ValueError("allowed_commands must not be empty")
        self.timeout_s = float(timeout_s)
        self.output_limit_chars = int(output_limit_chars)
        self.writable_prefixes = tuple(p.replace("\\", "/").lstrip("./") for p in writable_prefixes)
        self.writable_suffixes = tuple(writable_suffixes)
        self.protected_basenames = {n.lower() for n in protected_basenames}
        self.max_read_lines = int(max_read_lines)
        self.max_read_chars = int(max_read_chars)
        self.max_file_bytes = int(max_file_bytes)
        if env_allowlist is None:
            if os.name == "nt":
                env_allowlist = (
                    "PATH",
                    "PATHEXT",
                    "SYSTEMROOT",
                    "SYSTEMDRIVE",
                    "WINDIR",
                    "COMSPEC",
                    "TEMP",
                    "TMP",
                    "USERPROFILE",
                    "HOME",
                    "LANG",
                    "LC_ALL",
                )
            else:
                env_allowlist = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER")
        self.env_allowlist = tuple(env_allowlist)

    # ------------------------------------------------------------------ paths
    @staticmethod
    def _check_sensitive(parts: Sequence[str], *, original: str) -> None:
        for part in parts:
            low = part.lower()
            if low in IGNORED_DIR_NAMES or low in SENSITIVE_DIR_NAMES:
                raise SandboxViolation("SENSITIVE_PATH", f"path component '{part}' is not accessible", path=original)
            if low == ".env" or low.startswith(".env."):
                raise SandboxViolation("SENSITIVE_FILE", f"environment file '{part}' is not accessible", path=original)
            for pattern in SENSITIVE_FILE_PATTERNS:
                if fnmatch.fnmatch(low, pattern):
                    raise SandboxViolation("SENSITIVE_FILE", f"file '{part}' is not accessible", path=original)

    def resolve(self, raw: str, mode: str = "read") -> str:
        """Validate ``raw`` and return the canonical workspace-relative path.

        ``mode`` is ``"read"`` or ``"write"``. Raises :class:`SandboxViolation`.
        """
        if mode not in ("read", "write"):
            raise ValueError("mode must be read or write")
        if not isinstance(raw, str) or not raw.strip():
            raise SandboxViolation("INVALID_PATH", "path must be a non-empty string", path=str(raw))
        if "\x00" in raw:
            raise SandboxViolation("INVALID_PATH", "path contains NUL", path=raw)
        original = raw
        normalized = raw.strip().replace("\\", "/")
        if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
            raise SandboxViolation("ABSOLUTE_PATH", "absolute paths are not allowed", path=original)
        if raw.startswith("\\") or os.path.isabs(raw):
            raise SandboxViolation("ABSOLUTE_PATH", "absolute paths are not allowed", path=original)
        raw_parts = normalized.split("/")
        if any(p == ".." for p in raw_parts):
            raise SandboxViolation("PATH_TRAVERSAL", "parent-directory traversal ('..') is not allowed", path=original)
        parts = [p for p in raw_parts if p not in ("", ".")]
        self._check_sensitive(parts, original=original)
        candidate = self.root.joinpath(*parts) if parts else self.root
        # Detect a symlink component before resolving, for a clearer error code.
        had_symlink = False
        probe = self.root
        for part in parts:
            probe = probe / part
            if probe.is_symlink() or getattr(probe, "is_junction", lambda: False)():
                had_symlink = True
        real = candidate.resolve(strict=False)
        try:
            rel_real = real.relative_to(self.root)
        except ValueError:
            code = "SYMLINK_ESCAPE" if had_symlink else "PATH_ESCAPE"
            raise SandboxViolation(code, "path resolves outside the workspace", path=original) from None
        real_parts = list(rel_real.parts)
        self._check_sensitive(real_parts, original=original)
        rel = rel_real.as_posix()
        if rel == "":
            rel = "."
        if mode == "write":
            if rel == ".":
                raise SandboxViolation("WRITE_NOT_ALLOWED", "cannot write the workspace root", path=original)
            low = rel.lower()
            parts_low = [p.lower() for p in rel_real.parts]
            if "tests" in parts_low or any(
                p.startswith("test_") and p.endswith(".py") or p == "conftest.py" for p in parts_low
            ):
                raise SandboxViolation("PROTECTED_TEST_FILE", "test files are read-only for the model", path=original)
            basename = rel_real.name.lower()
            if basename in PROTECTED_CONFIG_NAMES or basename in self.protected_basenames:
                raise SandboxViolation("PROTECTED_CONFIG", "configuration files are read-only", path=original)
            if not any(low.startswith(prefix.lower()) for prefix in self.writable_prefixes):
                raise SandboxViolation(
                    "WRITE_OUTSIDE_SCOPE",
                    f"writes are limited to: {', '.join(self.writable_prefixes)}",
                    path=original,
                )
            if not any(basename.endswith(suffix.lower()) for suffix in self.writable_suffixes):
                raise SandboxViolation(
                    "WRITE_SUFFIX_DENIED",
                    f"writes are limited to suffixes: {', '.join(self.writable_suffixes)}",
                    path=original,
                )
            for protected_part in ("tests", "test"):
                if protected_part in parts_low:
                    raise SandboxViolation("PROTECTED_TEST_FILE", "test files are read-only", path=original)
        return rel

    def _abs(self, rel: str) -> Path:
        return self.root if rel == "." else self.root.joinpath(*rel.split("/"))

    # ------------------------------------------------------------------ reads
    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> dict[str, Any]:
        rel = self.resolve(path, "read")
        target = self._abs(rel)
        if not target.exists():
            raise SandboxViolation("FILE_NOT_FOUND", f"file not found: {rel}", path=path)
        if target.is_dir():
            raise SandboxViolation("IS_DIRECTORY", f"path is a directory: {rel}", path=path)
        if target.stat().st_size > self.max_file_bytes:
            raise SandboxViolation("FILE_TOO_LARGE", f"file is larger than {self.max_file_bytes} bytes", path=path)
        try:
            text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise SandboxViolation("BINARY_FILE", "only UTF-8 text files can be read", path=path) from exc
        lines = text.splitlines()
        total = len(lines)
        start_line = max(1, int(start_line))
        if end_line is None:
            end_line = min(total, start_line + self.max_read_lines - 1)
        else:
            end_line = int(end_line)
        truncated = False
        if end_line < start_line:
            end_line = start_line - 1
        if end_line - start_line + 1 > self.max_read_lines:
            end_line = start_line + self.max_read_lines - 1
            truncated = True
        end_line = min(end_line, total)
        selected = lines[start_line - 1 : end_line] if start_line <= total else []
        content = "\n".join(selected)
        if len(content) > self.max_read_chars:
            content = content[: self.max_read_chars]
            truncated = True
        numbered = "\n".join(f"{i:4d}: {line}" for i, line in enumerate(selected, start=start_line))
        if truncated and len(numbered) > self.max_read_chars:
            numbered = numbered[: self.max_read_chars]
        return {
            "path": rel,
            "total_lines": total,
            "start_line": start_line,
            "end_line": end_line,
            "content": content,
            "content_with_line_numbers": numbered,
            "truncated": truncated,
        }

    def list_files(self, path: str = ".", *, limit: int = 200) -> dict[str, Any]:
        rel = self.resolve(path, "read")
        target = self._abs(rel)
        if not target.exists():
            raise SandboxViolation("FILE_NOT_FOUND", f"path not found: {rel}", path=path)
        files: list[str] = []
        if target.is_file():
            files.append(rel)
        else:
            for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIR_NAMES and d not in SENSITIVE_DIR_NAMES)
                for name in sorted(filenames):
                    low = name.lower()
                    if low.endswith(".pyc") or any(fnmatch.fnmatch(low, p) for p in SENSITIVE_FILE_PATTERNS):
                        continue
                    full = Path(dirpath) / name
                    try:
                        relfile = full.relative_to(self.root).as_posix()
                    except ValueError:
                        continue
                    files.append(relfile)
        truncated = len(files) > limit
        files = files[:limit]
        entries = []
        for relfile in files:
            full = self.root / relfile
            try:
                size = full.stat().st_size
            except OSError:
                size = None
            entries.append({"path": relfile, "bytes": size})
        return {"path": rel, "files": entries, "truncated": truncated}

    def search_code(self, query: str, *, max_results: int = 50) -> dict[str, Any]:
        q = query.casefold()
        files = self.list_files(".", limit=5000)["files"]
        matches: list[dict[str, Any]] = []
        truncated = False
        for item in files:
            rel = item["path"]
            target = self.root / rel
            try:
                if target.is_symlink() or target.stat().st_size > self.max_file_bytes:
                    continue
                text = target.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for line_no, line in enumerate(text.splitlines(), start=1):
                if q in line.casefold():
                    if len(matches) >= max_results:
                        truncated = True
                        break
                    matches.append({"path": rel, "line": line_no, "text": line[:300]})
            if truncated:
                break
        return {"query": query, "matches": matches, "truncated": truncated}

    # ------------------------------------------------------------------ writes
    def write_file(self, path: str, content: str) -> dict[str, Any]:
        rel = self.resolve(path, "write")
        if not isinstance(content, str):
            raise SandboxViolation("INVALID_CONTENT", "content must be a string", path=path)
        data = content.encode("utf-8")
        if len(data) > self.max_file_bytes:
            raise SandboxViolation("CONTENT_TOO_LARGE", f"content exceeds {self.max_file_bytes} bytes", path=path)
        target = self._abs(rel)
        # Re-check the parent after creation so a symlink cannot be introduced in between.
        parent = target.parent
        parent.mkdir(parents=True, exist_ok=True)
        real_parent = parent.resolve(strict=True)
        try:
            rel_parent = real_parent.relative_to(self.root)
        except ValueError:
            raise SandboxViolation("SYMLINK_ESCAPE", "parent directory resolves outside workspace", path=path) from None
        self._check_sensitive(list(rel_parent.parts), original=path)
        # resolve() canonical path may differ if a symlink exists; enforce again.
        final_rel = self.resolve(rel, "write")
        target = self._abs(final_rel)
        if target.exists() and target.is_dir():
            raise SandboxViolation("IS_DIRECTORY", "cannot overwrite a directory", path=path)
        import uuid

        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            with tmp.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return {"path": final_rel, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    # --------------------------------------------------------------- commands
    def _allowed(self, argv: Sequence[str]) -> bool:
        for prefix in self.allowed_commands:
            if tuple(argv[: len(prefix)]) == prefix:
                return True
        return False

    def check_command(self, argv: Sequence[str] | str) -> tuple[str, ...]:
        if isinstance(argv, str) or not isinstance(argv, (list, tuple)) or not argv:
            raise SandboxViolation("INVALID_COMMAND", "command must be a non-empty argv list (no shell)")
        if not all(isinstance(a, str) and "\x00" not in a for a in argv):
            raise SandboxViolation("INVALID_COMMAND", "command arguments must be strings")
        argv_t = tuple(argv)
        if not self._allowed(argv_t):
            raise SandboxViolation(
                "COMMAND_NOT_ALLOWED",
                f"command is not in the allow-list: {argv_t[:3]}",
            )
        return argv_t

    def _build_env(self, extra_env: dict[str, str] | None = None) -> dict[str, str]:
        env = {name: os.environ[name] for name in self.env_allowlist if name in os.environ}
        # Make sure PATH is present even if the parent env did not advertise it.
        if "PATH" not in env:
            env["PATH"] = os.environ.get("PATH", "")
        if extra_env:
            for k, v in extra_env.items():
                env[str(k)] = str(v)
        return env

    def _kill_tree(self, proc: subprocess.Popen[bytes]) -> None:
        if os.name == "nt":
            if proc.poll() is None:
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                        check=False,
                    )
                except Exception:
                    pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except Exception:
                    pass
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except Exception:
                    pass

    def run_command(
        self,
        argv: Sequence[str] | str,
        *,
        extra_env: dict[str, str] | None = None,
        timeout_s: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> CommandResult:
        command = list(self.check_command(argv))
        env = self._build_env(extra_env)
        started = time.monotonic()
        popen_kwargs: dict[str, Any] = {
            "cwd": str(self.root),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "shell": False,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True
        proc: subprocess.Popen[bytes] = subprocess.Popen(command, **popen_kwargs)
        byte_cap = max(1024, self.output_limit_chars * 4)
        captured = bytearray()
        state = {"truncated": False}

        def reader() -> None:
            total = 0
            try:
                stream = proc.stdout
                assert stream is not None
                while True:
                    chunk = stream.read(4096)
                    if not chunk:
                        break
                    total += len(chunk)
                    captured.extend(chunk)
                    if len(captured) > byte_cap:
                        del captured[: len(captured) - byte_cap]
                        state["truncated"] = True
            except (OSError, ValueError):
                pass

        th = threading.Thread(target=reader, daemon=True, name="sandbox-stdout-reader")
        th.start()
        limit = self.timeout_s if timeout_s is None else float(timeout_s)
        deadline = started + limit
        timed_out = False
        cancelled = False
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                self._kill_tree(proc)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                self._kill_tree(proc)
                break
            time.sleep(0.01)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._kill_tree(proc)
        th.join(timeout=3)
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass
        text = bytes(captured).decode("utf-8", errors="replace")
        truncated = bool(state["truncated"])
        if len(text) > self.output_limit_chars:
            text = text[-self.output_limit_chars :]
            truncated = True
        duration_ms = int((time.monotonic() - started) * 1000)
        exit_code = None if (timed_out or cancelled) else proc.returncode
        return CommandResult(
            exit_code=exit_code,
            output=text,
            timed_out=timed_out,
            cancelled=cancelled,
            truncated=truncated,
            duration_ms=duration_ms,
            command=command,
        )

    # -------------------------------------------------------------- metadata
    def manifest(self) -> dict[str, str]:
        return tree_manifest(self.root)

    def workspace_fingerprint(self) -> str:
        return manifest_fingerprint(self.manifest())

def pid_alive(pid: int) -> bool:
    """Return True when a process with ``pid`` is still running (best effort)."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        # A zombie still answers kill(0); treat it as dead.
        status = Path(f"/proc/{int(pid)}/stat").read_text()
        return status.split()[2] != "Z"
    except OSError:
        return True
