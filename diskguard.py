#!/usr/bin/env python3
"""diskguard - free and keep free the disk of a machine that runs AI agents.

Look (read-only):
  status      Free space, schedule and archive summary (default).
  report      Where the space is: AI workspace, dev caches, VMs, user data.
  worktrees   Git worktrees: which are merged, which are safe to remove, and why not.
  models      Local model weights by store, size and last use.
  candidates  Cold repos and downloads worth archiving.
  history     What sweeps, scheduled or manual, and `remove` reclaimed.
  doctor      Whether diskguard itself is healthy; exits 1 if not.

Act:
  sweep       Reclaim space that is provably regenerable or redundant.
  remove      Remove the merged, clean, idle git worktrees under a path; keeps branches.
  archive     Move cold data to Google Drive (or any MD5-capable rclone remote);
              the local copy goes only after the remote's MD5 matches.
  restore     Bring an archive back, MD5-verified before it appears.
  install     Schedule sweeps.

Read-only commands except `config` and `worktrees --rules`, and `sweep` and
`remove`, take --json for a stable machine-readable form.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import contextlib
import dataclasses
import datetime as dt
import fcntl
import fnmatch
import functools
import hashlib
import io
import itertools
import json
import math
import os
import plistlib
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import IO, Any

__version__ = "0.2.1"

HOME = Path.home()
IS_MACOS = sys.platform == "darwin"
GiB = 1024**3

# ---------------------------------------------------------------- configuration


def _env_path(var: str, default: Path) -> Path:
    value = os.environ.get(var)
    return Path(value).expanduser() if value else default


CONFIG_PATH = _env_path("DISKGUARD_CONFIG", HOME / ".config/diskguard/config.toml")

# Path fragments that identify a git worktree created by an AI coding agent.
# A linked worktree whose path contains one of these is eligible for the
# worktree sweep; anything else (treehouse pools, hand-made worktrees) is not.
DEFAULT_AGENT_WORKTREE_MARKERS = (
    "/.claude/worktrees/",
    "/.codex/worktrees/",
    "/.cursor/worktrees/",
    "/.gemini/worktrees/",
    "/.worktrees/",
    "/conductor/workspaces/",
)
DEFAULT_SCAN_ROOT_CANDIDATES = ("github", "code", "src", "projects", "dev", "Developer", "repos")


def default_scan_roots() -> tuple[Path, ...]:
    found = tuple(HOME / d for d in DEFAULT_SCAN_ROOT_CANDIDATES if (HOME / d).is_dir())
    return found or (HOME / "github",)


@dataclasses.dataclass(frozen=True)
class Config:
    remote: str = "gdrive"
    remote_root: str = "MacArchive"
    state_dir: Path = HOME / ".local/share/diskguard"
    log_dir: Path = HOME / ("Library/Logs/diskguard" if IS_MACOS else ".local/state/diskguard")
    low_space_gib: float = 80.0
    worktree_idle_days: float = 3.0
    artifact_idle_days: float = 21.0
    derived_data_idle_days: float = 21.0
    chrome_clone_min_age_min: float = 10.0
    partial_download_idle_days: float = 3.0
    npm_cache_cap_gib: float = 8.0
    pip_cache_cap_gib: float = 5.0
    go_cache_cap_gib: float = 5.0
    docker_build_cache_until: str = "168h"
    docker_image_until: str = "336h"
    scan_roots: tuple[Path, ...] = dataclasses.field(default_factory=default_scan_roots)
    agent_worktree_markers: tuple[str, ...] = DEFAULT_AGENT_WORKTREE_MARKERS
    worktree_disposable: tuple[str, ...] = ()
    allow_container: bool = False
    sweeps: tuple[str, ...] = (
        "chrome",
        "worktrees",
        "treehouse",
        "artifacts",
        "partials",
        "xcode",
        "caches",
    )

    @property
    def manifest(self) -> Path:
        return self.state_dir / "manifest.jsonl"

    @property
    def host(self) -> str:
        """The remote folder of this machine's archives: the one it used last. Its
        current name only decides where the first archive goes, because macOS renames
        itself after the network it joins unless a HostName is set."""
        return _recorded_host(self.manifest) or socket.gethostname().split(".")[0]

    @property
    def remote_base(self) -> str:
        return f"{self.remote}:{self.remote_root}/{self.host}"


def _recorded_host(manifest: Path) -> str | None:
    """The host of the newest archive record. Damaged lines are skipped here, because
    read_manifest() reports them and names this host's folder in its message."""
    try:
        lines = manifest.read_text(errors="replace").splitlines()
    except FileNotFoundError:
        return None
    for line in reversed(lines):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        host = record.get("host") if isinstance(record, dict) else None
        if isinstance(host, str) and host:
            return host
    return None


class ConfigError(Exception):
    pass


ENV_OVERRIDES = {
    "DISKGUARD_REMOTE": "remote",
    "DISKGUARD_REMOTE_ROOT": "remote_root",
    "DISKGUARD_STATE": "state_dir",
    "DISKGUARD_LOW_SPACE_GIB": "low_space_gib",
}


def _config_path(name: str, value: str) -> Path:
    """A path from the config file, which scheduled jobs read from another folder."""
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ConfigError(f"{name}: expected an absolute path or one under ~/, got {value!r}")
    return path


def _coerce(name: str, value: object, default: object, *, from_env: bool = False) -> object:
    """Convert a TOML/env value to the type of the field's default, or raise."""
    if isinstance(default, Path):
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{name}: expected a non-empty path string, got {value!r}")
        return Path(value).expanduser() if from_env else _config_path(name, value)
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise ConfigError(f"{name}: expected true or false, got {value!r}")
        return value
    if isinstance(default, float):
        if isinstance(value, bool):
            raise ConfigError(f"{name}: expected a number, got {value!r}")
        if from_env and isinstance(value, str):
            try:
                number = float(value)
            except ValueError:
                raise ConfigError(f"{name}: expected a number, got {value!r}") from None
        elif isinstance(value, int | float):
            number = float(value)
        else:
            raise ConfigError(f"{name}: expected a number, got {value!r}")
        if not math.isfinite(number):
            raise ConfigError(f"{name}: expected a finite number, got {value!r}")
        if number < 0:
            raise ConfigError(f"{name}: must be >= 0, got {number}")
        return number
    if isinstance(default, str):
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{name}: expected a non-empty string, got {value!r}")
        return value
    if isinstance(default, tuple):
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
            raise ConfigError(f"{name}: expected a list of non-empty strings, got {value!r}")
        if name == "scan_roots":
            return tuple(_config_path(name, v) for v in value)
        return tuple(value)
    raise ConfigError(f"{name}: unsupported field type")  # pragma: no cover


def load_config(path: Path = CONFIG_PATH, env: dict[str, str] | None = None) -> Config:
    """Defaults, then the TOML file, then DISKGUARD_* environment variables.
    Unknown keys, wrong types and a missing file that DISKGUARD_CONFIG names are
    errors, never silently ignored."""
    env = dict(os.environ) if env is None else env
    base = Config()
    fields = {f.name: getattr(base, f.name) for f in dataclasses.fields(Config)}
    values: dict[str, object] = {}
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, ValueError) as exc:
        optional = not env.get("DISKGUARD_CONFIG") and not path.is_symlink()
        if not (optional and isinstance(exc, FileNotFoundError)):
            raise ConfigError(f"{path}: {exc}") from None
        data = {}
    unknown = sorted(set(data) - set(fields))
    if unknown:
        raise ConfigError(
            f"{path}: unknown key(s) {', '.join(unknown)}; valid keys: {', '.join(fields)}"
        )
    for key, value in data.items():
        values[key] = _coerce(key, value, fields[key])
    for var, key in ENV_OVERRIDES.items():
        if env.get(var):
            values[key] = _coerce(key, env[var], fields[key], from_env=True)
    sweeps = values.get("sweeps", base.sweeps)
    assert isinstance(sweeps, tuple)
    disposable = values.get("worktree_disposable", ())
    assert isinstance(disposable, tuple)
    for rule in disposable:
        _parse_disposable_rule(rule)
    bad = [s for s in sweeps if s not in SWEEP_NAMES]
    if bad:
        raise ConfigError(f"sweeps: unknown {', '.join(bad)}; choose from {', '.join(SWEEP_NAMES)}")
    return dataclasses.replace(base, **values)  # type: ignore[arg-type]


def _parse_disposable_rule(rule: str) -> tuple[Path | None, tuple[str, ...]]:
    """Split a worktree_disposable rule, `[<repo path>:]<path glob>`, into the repo
    (None = every repo) and its path components. The repo is a path and not a name,
    because two organisations can each have an `api` with different contents. The
    glob is anchored at the worktree root, `*` never crosses a `/`, and a match
    covers everything beneath it. The first folder must be spelled out: `.*` would
    include .env, and `*` everything."""
    repo, sep, pattern = rule.rpartition(":")
    parts = tuple(p for p in pattern.split("/") if p)
    if not parts or pattern.startswith("/") or {".", ".."} & set(parts):
        raise ConfigError(
            f"worktree_disposable: {rule!r} must name a path relative to the worktree root, "
            'such as "build" or "~/github/mysite:public/data"'
        )
    if sep and not repo.startswith(("/", "~/")):
        raise ConfigError(
            f"worktree_disposable: {rule!r} must give the repo as a path, "
            f'such as "~/github/{repo or "mysite"}:{pattern}"'
        )
    if re.search(r"[*?\[]", parts[0]):
        raise ConfigError(f"worktree_disposable: {rule!r} must spell out its first folder")
    return (Path(repo).expanduser() if sep else None), parts


SWEEP_NAMES = ("chrome", "worktrees", "treehouse", "artifacts", "partials", "xcode", "caches")


def _initial_config() -> tuple[Config, str | None]:
    try:
        return load_config(), None
    except ConfigError as exc:
        return Config(), str(exc)


# Directory names that are pure, reproducible build or tool output, mapped to the
# sibling files that prove they can be regenerated. An empty tuple means the
# directory is a cache that any tool recreates on demand.
REGENERABLE: dict[str, tuple[str, ...]] = {
    ".venv": ("pyproject.toml", "uv.lock", "requirements.txt", "setup.py", "setup.cfg"),
    "venv": ("pyproject.toml", "uv.lock", "requirements.txt", "setup.py", "setup.cfg"),
    "node_modules": ("package.json",),
    ".next": ("package.json",),
    ".turbo": ("package.json",),
    ".nuxt": ("package.json",),
    ".svelte-kit": ("package.json",),
    "target": ("Cargo.toml",),
    ".mypy_cache": (),
    ".pytest_cache": (),
    ".ruff_cache": (),
    "__pycache__": (),
    ".tox": ("tox.ini", "pyproject.toml"),
}
NEVER_DESCEND = {".git", ".hg", ".svn"}

CFG, CONFIG_ERROR = _initial_config()

# ---------------------------------------------------------------- utilities


JSON_SCHEMA_VERSION = 1
_JSON_MODE = False  # set by main(): stdout carries one JSON document, progress goes to stderr


def emit_json(command: str, **payload: object) -> None:
    """The --json contract: one object, sizes in bytes, ages in days, times in ISO
    8601. Keys are only added within a schema_version, never renamed or removed."""

    def encode(value: object) -> object:
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            return dataclasses.asdict(value)
        return str(value)

    document = {"schema_version": JSON_SCHEMA_VERSION, "command": command, **payload}
    print(json.dumps(document, indent=2, default=encode))


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def tilde(path: Path | str) -> str:
    """path with the home directory shortened to ~, for display only."""
    text = str(path)
    home = str(HOME)
    return "~" + text[len(home) :] if text == home or text.startswith(home + "/") else text


def log(msg: str) -> None:
    line = f"{dt.datetime.now().isoformat(timespec='seconds')} {msg}"
    print(line, flush=True, file=sys.stderr if _JSON_MODE else sys.stdout)
    try:
        CFG.log_dir.mkdir(parents=True, exist_ok=True)
        path = CFG.log_dir / "diskguard.log"
        with path.open("a", encoding="utf-8", errors="backslashreplace") as fh:
            fh.write(line + "\n")
    except OSError as exc:  # logging must never stop a sweep, but say so
        print(f"warning: cannot write log: {exc}", file=sys.stderr)


LOG_MAX_BYTES = 5 * 1024 * 1024


def rotate(path: Path) -> None:
    """Move path aside as its single previous generation if it is over the cap."""
    if path.stat().st_size > LOG_MAX_BYTES:
        path.replace(path.with_name(path.name + ".1"))


def rotate_logs() -> None:
    """Keep one previous generation of every log above LOG_MAX_BYTES. A lock plus a
    re-stat under it stops two scheduled jobs from rotating the same file twice,
    which would overwrite the old generation with a nearly empty one."""
    with contextlib.suppress(OSError), (CFG.log_dir / ".rotate.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for path in CFG.log_dir.iterdir():
            if path.suffix in {".log", ".out", ".err"}:
                rotate(path)


# macOS mounts a sealed system volume at /; user data lives on this one.
DATA_VOLUME = Path("/System/Volumes/Data") if IS_MACOS else HOME


def free_bytes(path: Path = DATA_VOLUME) -> int:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def fmt(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}"
        n /= 1024
    raise AssertionError("unreachable")


def run(
    cmd: list[str],
    *,
    check: bool = True,
    timeout: float = 600,  # a hung git or mount must surface as a failure, not block forever
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run cmd and capture text. `env` adds to the environment. Undecodable bytes
    (file names are bytes) survive as surrogates instead of raising."""
    return subprocess.run(
        cmd,
        check=check,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        capture_output=True,
        timeout=timeout,
        cwd=cwd,
        env={**os.environ, **env} if env else None,
    )


def have(tool: str) -> bool:
    return shutil.which(tool) is not None


def on_disk(path: Path) -> Path:
    """path as the kernel, and so lsof, spells it: without links and, on macOS, with
    the letter case and accents stored on disk, where ~/projects may be ~/Projects.
    Raises OSError if that cannot be told, because a guess would look unused. So does
    a name that the listings of open files print like another one: lsof shows both a
    control character and a typed caret as ^A, and /proc a line break as \\012."""
    if sys.platform != "darwin":
        real = os.path.realpath(path, strict=True)
        ambiguous = "\n" in real
    else:
        fd = os.open(path, os.O_EVTONLY | os.O_NONBLOCK)
        try:
            real = os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0"))
        finally:
            os.close(fd)
        ambiguous = any(c < " " for c in real)
    if ambiguous:
        raise OSError(f"{real!r} cannot be told apart in the list of open files")
    return Path(real)


def _resolve(path: Path) -> Path:
    """on_disk(path) or, for a path that is gone or closed to us, its best guess."""
    try:
        return on_disk(path)
    except OSError:
        return Path(os.path.realpath(path))


def _fold(text: str) -> str:
    """text without what macOS file systems ignore in names: case and accent form."""
    if not IS_MACOS:
        return text
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", text).casefold())


def remove_tree(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    else:
        shutil.rmtree(path)


def _from_hex_escapes(escapes: str) -> str:
    """The text that a run of \\xNN escapes stands for."""
    return bytes.fromhex(escapes.replace("\\x", "")).decode("utf-8", "surrogateescape")


def _lsof_names(stdout: str) -> tuple[str, ...]:
    """Absolute paths in `lsof -Fn` output, with its \\\\ and \\xNN escapes decoded.
    The others stand for control characters, which on_disk() refuses."""

    def decode(m: re.Match[str]) -> str:
        return _from_hex_escapes(m["hex"]) if m["hex"] else "\\"

    return tuple(
        re.sub(r"\\\\|(?P<hex>(?:\\x[0-9a-f]{2})+)", decode, line[1:])
        for line in stdout.split("\n")
        if line.startswith("n/")
    )


# lsof and ps escape every non-ASCII byte in the C locale, which is what launchd jobs
# get, so without this a busy ~/Projekte/Büro would look idle to a scheduled sweep.
UTF8_ENV = {"LC_ALL": "en_US.UTF-8"}


PROC = Path("/proc")


INITIAL_PID_NAMESPACE = "pid:[4026531836]"  # fixed by the kernel, PROC_PID_INIT_INO


def require_visible_processes() -> None:
    """Raise in a container, where /proc lists only the container's processes: an
    agent working outside it on a shared folder would look like nobody at all."""
    if CFG.allow_container or os.readlink(PROC / "self/ns/pid") == INITIAL_PID_NAMESPACE:
        return
    raise RuntimeError(
        "running in a container or WSL, where processes outside it are invisible, so files "
        "they use would look unused; if nothing outside uses these folders, set "
        f"allow_container = true in {CONFIG_PATH}"
    )


def _proc_cwds() -> set[str]:
    """Working directories from Linux's /proc, which needs no lsof. Processes of
    other users are not readable; neither are they to an unprivileged lsof."""
    found = set()
    for link in PROC.glob("[0-9]*/cwd"):
        with contextlib.suppress(OSError):
            found.add(os.readlink(link))
    return found


def _proc_open_files() -> set[str]:
    """Open and memory-mapped files and working directories from /proc, the same
    evidence as lsof. Mappings matter: a loaded shared library or an mmapped model
    has no file descriptor left."""
    found = _proc_cwds()
    for pid in PROC.glob("[0-9]*"):
        with contextlib.suppress(OSError):
            for fd in os.scandir(pid / "fd"):
                with contextlib.suppress(OSError):
                    found.add(os.readlink(fd.path))
        with contextlib.suppress(OSError):
            for line in (pid / "maps").read_bytes().split(b"\n"):
                fields = line.split(maxsplit=5)
                if len(fields) == 6:
                    found.add(os.fsdecode(fields[5]))
    return {p for p in found if p.startswith("/")}


def _process_table(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run lsof or ps. No in-use check can do without them, so a hang is a
    RuntimeError, which stops the caller instead of skipping one folder."""
    try:
        return run(cmd, check=False, timeout=timeout, env=UTF8_ENV)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"cannot list processes: {exc}") from exc


def process_cwds() -> set[Path]:
    """Current working directories of every process we can see. Raises rather than
    returning an empty set, because an empty set would disable every in-use check."""
    if IS_MACOS:
        r = _process_table(["lsof", "-nP", "-a", "-d", "cwd", "-Fn"], timeout=120)
        names: Iterable[str] = _lsof_names(r.stdout)
    else:
        require_visible_processes()
        names = _proc_cwds()
    cwds = {Path(p) for p in names}
    if not cwds:  # at minimum our own process has a cwd
        raise RuntimeError("found no process working directories")
    return cwds


_OPEN_FILES: tuple[float, tuple[str, ...]] | None = None
_OPEN_FILES_LOCK = threading.Lock()  # threads that ask together share one pass


def open_files(max_age: float = 5.0) -> tuple[str, ...]:
    """Every path any process holds open (one system-wide pass, cached for
    max_age seconds). `lsof +D <dir>` is avoided on purpose: it walks the whole
    tree and took over 10 minutes on a few hundred Chrome clones. Raises rather
    than returning nothing, because an empty result disables in-use checks.
    -nP skips reverse DNS and port names, which can stall for every open socket."""
    global _OPEN_FILES
    with _OPEN_FILES_LOCK:
        now = time.monotonic()
        if _OPEN_FILES is not None and max_age > 0 and now - _OPEN_FILES[0] <= max_age:
            return _OPEN_FILES[1]
        if IS_MACOS:
            r = _process_table(["lsof", "-nP", "-Fn", "-w"], timeout=300)
            paths = _lsof_names(r.stdout)
            if r.returncode not in (0, 1) or not paths:
                raise RuntimeError(f"lsof failed (exit {r.returncode}): {r.stderr.strip()[:200]}")
        else:
            require_visible_processes()
            paths = tuple(_proc_open_files())
            if not paths:  # at minimum our own interpreter is mapped
                raise RuntimeError(f"{PROC} lists no open files")
        _OPEN_FILES = (now, paths)
        return paths


def open_paths_under(root: Path, max_age: float = 5.0) -> set[Path]:
    """Paths under root held open by any process. Raises OSError if root cannot be
    located on disk."""
    top = str(on_disk(root))
    return {Path(p) for p in open_files(max_age) if p == top or p.startswith(top + "/")}


def in_use(path: Path, cwds: set[Path]) -> bool:
    """True if a process works inside path or holds a file under it open. Raises
    OSError if path cannot be located on disk."""
    try:
        top = on_disk(path)
    except FileNotFoundError:
        if path.is_symlink():  # a link to nothing holds nothing to use
            return False
        raise
    return any(is_within(c, top) for c in cwds) or bool(open_paths_under(path))


def is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def age_days(ts: float, now: float | None = None) -> float:
    return ((now or time.time()) - ts) / 86400


def notify(title: str, message: str) -> None:
    if IS_MACOS:
        script = f"display notification {json.dumps(message)} with title {json.dumps(title)}"
        cmd = ["osascript", "-e", script]
    elif have("notify-send"):
        cmd = ["notify-send", title, message]
    else:  # a server has no desktop; the log and `diskguard doctor` carry it
        return
    with contextlib.suppress(subprocess.TimeoutExpired):
        run(cmd, check=False, timeout=10)


@dataclasses.dataclass
class Result:
    name: str
    removed: int = 0
    skipped: int = 0
    notes: list[str] = dataclasses.field(default_factory=list)
    failures: list[str] = dataclasses.field(default_factory=list)
    targets: list[Path] = dataclasses.field(default_factory=list)  # removed, or would be
    bytes: int = 0  # free-space gain of a real run; apparent size of targets in a dry run

    def take(self, path: Path) -> None:
        self.removed += 1
        self.targets.append(path)

    def fail(self, message: str) -> None:
        """Record something that should have worked: shown, and makes the run exit 1."""
        self.failures.append(message)

    def report_unreadable(self, folders: list[str]) -> None:
        """Say which folders a search could not enter: a scan root is a failure."""
        roots = {str(root) for root in CFG.scan_roots}
        for folder in sorted(roots.intersection(folders)):
            self.fail(
                f"cannot read scan root {folder}; on macOS a scheduled job may need disk access"
            )
        if inner := [f for f in folders if f not in roots]:
            self.notes.append(
                f"{len(inner)} folders cannot be read and were not searched: {inner[0]}"
            )

    def print_problems(self) -> None:
        for kind, messages in (("error", self.failures), ("note", self.notes)):
            for message in messages:
                print(f"{kind}: {message}", file=sys.stderr)


# ---------------------------------------------------------------- sweep: chrome


def chrome_clone_roots() -> list[Path]:
    if not IS_MACOS:  # only macOS verifies code signatures, so only there does Chrome clone
        return []
    temp = _resolve(Path(run(["getconf", "DARWIN_USER_TEMP_DIR"]).stdout.strip()))
    x_dir = temp.parent / "X"
    return sorted(x_dir.glob("*code_sign_clone*")) if x_dir.is_dir() else []


def sweep_chrome_clones(dry_run: bool) -> Result:
    """Chrome clones itself to a temp dir for code-sign checks and only deletes
    the clone on a clean exit. Agents that SIGKILL Chrome leak 1.5 GB each."""
    res = Result("chrome-clones")
    now = time.time()
    for root in chrome_clone_roots():
        held = open_paths_under(root, max_age=0)  # always fresh before deleting
        for clone in root.glob("code_sign_clone.*"):
            try:
                clone_r = on_disk(clone)
                mtime = clone.stat().st_mtime
            except FileNotFoundError:
                continue
            except OSError as exc:
                res.fail(f"{clone}: {exc}")
                continue
            busy = any(is_within(p, clone_r) for p in held)
            young = (now - mtime) < CFG.chrome_clone_min_age_min * 60
            if busy or young:
                res.skipped += 1
                continue
            if not dry_run:
                try:
                    remove_tree(clone)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    res.fail(f"{clone}: {exc}")
                    continue
            res.take(clone)
    return res


# ---------------------------------------------------------------- sweep: worktrees


@dataclasses.dataclass
class Worktree:
    path: Path
    branch: str | None
    locked: bool


def list_worktrees(repo: Path) -> list[Worktree]:
    r = run(["git", "-C", str(repo), "worktree", "list", "--porcelain"], check=False)
    if r.returncode != 0:  # an empty answer would read as "no worktrees depend on this"
        raise RuntimeError(f"git cannot list the worktrees of {repo}: {r.stderr.strip()[:200]}")
    out = r.stdout
    trees: list[Worktree] = []
    cur: dict[str, str | bool] = {}
    for line in [*out.splitlines(), ""]:
        if not line:
            if "worktree" in cur:
                branch = cur.get("branch")
                trees.append(
                    Worktree(
                        Path(str(cur["worktree"])),
                        str(branch).removeprefix("refs/heads/") if branch else None,
                        bool(cur.get("locked")),
                    )
                )
            cur = {}
            continue
        key, _, val = line.partition(" ")
        cur[key] = val if val else True
    return trees


def _gitfile_gitdir(gitfile: Path) -> Path | None:
    try:
        text = gitfile.read_text()
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("gitdir:"):
            raw = line.split(":", 1)[1].strip()
            if not raw:
                return None
            target = Path(raw)
            if not target.is_absolute():
                target = gitfile.parent / target
            return _resolve(target)
    return None


def worktree_last_activity(path: Path) -> float:
    """Newest of: the worktree dir, HEAD and its reflog. Not the index: read-only
    commands such as `git status` rewrite it, which would reset the idle clock.
    Uncommitted work is caught separately by worktree_blockers()."""
    stamps = [path.stat().st_mtime]
    gitdir_file = path / ".git"
    if gitdir_file.is_file():
        gitdir = _gitfile_gitdir(gitdir_file)
        if gitdir is not None:
            for name in ("HEAD", "logs/HEAD"):
                with contextlib.suppress(FileNotFoundError):
                    stamps.append((gitdir / name).stat().st_mtime)
    return max(stamps)


DISPOSABLE_IGNORED_FILES = {".DS_Store", ".coverage", "coverage.xml"}
DISPOSABLE_IGNORED_FILE_SUFFIXES = (".pyc", ".pyo", ".tsbuildinfo")
DISPOSABLE_IGNORED_DIRS = {"htmlcov"}
DISPOSABLE_IGNORED_DIR_SUFFIXES = (".egg-info",)
# Generated files that are only disposable next to the manifest of their generator.
DISPOSABLE_IGNORED_FILES_WITH_EVIDENCE = {"next-env.d.ts": "package.json"}


def _is_disposable_dir(path: Path) -> bool:
    return is_regenerable_dir(path) or (
        not path.is_symlink()
        and path.is_dir()
        and (
            path.name in DISPOSABLE_IGNORED_DIRS
            or path.name.endswith(DISPOSABLE_IGNORED_DIR_SUFFIXES)
        )
    )


def _declared_disposable(entry: str, repo: Path, rules: Iterable[str]) -> bool:
    """True if one of these worktree_disposable rules covers this ignored entry."""
    parts = entry.split("/")
    for rule in rules:
        rule_repo, globs = _parse_disposable_rule(rule)
        if (
            (rule_repo is None or _resolve(rule_repo) == _resolve(repo))
            and len(parts) >= len(globs)
            and all(fnmatch.fnmatchcase(p, g) for p, g in zip(parts, globs, strict=False))
        ):
            return True
    return False


def _is_disposable_ignored(root: Path, entry: str, repo: Path) -> bool:
    """Whether losing this gitignored entry (relative to the worktree root) loses
    nothing: it is, or lies inside, regenerable output, or the user declared it so.
    Tools such as ruff put a .gitignore inside their cache, which makes git list
    the cache's contents one by one instead of the directory."""
    if _declared_disposable(entry, repo, CFG.worktree_disposable):
        return True
    path = root / entry
    ancestors = [root.joinpath(*Path(entry).parts[: i + 1]) for i in range(len(Path(entry).parts))]
    if any(_is_disposable_dir(p) for p in ancestors):
        return True
    name = path.name
    if path.is_symlink():
        # e.g. node_modules linked to a shared install: only the link is removed.
        return name in REGENERABLE and regenerable_evidence(path)
    if not path.is_file():
        return False
    needs = DISPOSABLE_IGNORED_FILES_WITH_EVIDENCE.get(name)
    return (
        name in DISPOSABLE_IGNORED_FILES
        or name.endswith(DISPOSABLE_IGNORED_FILE_SUFFIXES)
        or (needs is not None and (path.parent / needs).exists())
    )


def _status_entries(porcelain_z: str) -> Iterator[tuple[str, str]]:
    """(code, path) pairs from `git status --porcelain -z`, whose paths are never
    quoted. A rename or copy is followed by a second field, the old path."""
    fields = iter(porcelain_z.split("\0"))
    for field in fields:
        if len(field) < 4:
            continue
        code, entry = field[:2], field[3:].rstrip("/")
        if "R" in code or "C" in code:
            next(fields, None)
        yield code, entry


GIT_STATUS_FAILED = "git status failed"
IGNORED_DATA = "ignored data: "
# State of an unfinished operation, which can hold commits that no ref names.
GIT_OPERATIONS = (
    ("rebase-merge", "rebase"),
    ("rebase-apply", "rebase or am"),
    ("MERGE_HEAD", "merge"),
    ("CHERRY_PICK_HEAD", "cherry-pick"),
    ("REVERT_HEAD", "revert"),
    ("BISECT_LOG", "bisect"),
)


def _has_submodules(path: Path, gitdir: Path) -> bool:
    """Whether git refuses to remove this worktree because of submodules: one is
    checked out, or its git folder is still there."""
    if (gitdir / "modules").is_dir():
        return True
    staged = run(["git", "-C", str(path), "ls-files", "--stage", "-z"], check=False).stdout
    return any(
        entry.startswith("160000 ") and (path / entry.partition("\t")[2] / ".git").exists()
        for entry in staged.split("\0")
    )


def worktree_blockers(path: Path, repo: Path) -> list[str]:
    """Why removing this worktree could lose data; empty means it is safe.
    `git worktree remove` deletes ignored files, so those count unless they are
    regenerable output (caches, virtualenvs, node_modules, ...) or declared
    disposable for this repo."""
    git = ["git", "-C", str(path)]
    r = run(
        [*git, "status", "--porcelain", "-z", "--untracked-files=normal", "--ignored=matching"],
        check=False,
    )
    if r.returncode != 0:
        return [f"{GIT_STATUS_FAILED}: {r.stderr.strip()[:200]}"]
    blockers = []
    for code, entry in _status_entries(r.stdout):
        if code != "!!":
            blockers.append(f"uncommitted: {entry}")
        elif not _is_disposable_ignored(path, entry, repo):
            blockers.append(f"{IGNORED_DATA}{entry}")
    gitdir = _gitfile_gitdir(path / ".git")
    if gitdir is not None:
        blockers += [f"{what} in progress" for f, what in GIT_OPERATIONS if (gitdir / f).exists()]
        if _has_submodules(path, gitdir):
            blockers.append("has submodules, and git does not remove such worktrees")
    head = run([*git, "symbolic-ref", "-q", "HEAD"], check=False)
    if head.returncode != 0:  # detached: commits may live only in this worktree's reflog
        sha = run([*git, "rev-parse", "HEAD"], check=False).stdout.strip()
        # Only shared refs: refs/worktree, refs/bisect and refs/rewritten go with it.
        shared = ["refs/heads", "refs/tags", "refs/remotes"]
        refs = run(
            [*git, "for-each-ref", "--contains", sha, "--count=1", *shared], check=False
        ).stdout.strip()
        if not refs:
            blockers.append(f"detached HEAD {sha[:12]} not on any branch or tag")
    return blockers


def _is_repo(folder: Path) -> bool:
    """Whether folder has a .git directory. Raises if that cannot be told."""
    try:
        return stat.S_ISDIR((folder / ".git").stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def iter_repos(roots: Iterable[Path], unreadable: list[str], depth: int = 2) -> Iterator[Path]:
    """Git repositories (with a .git directory) at most `depth` levels below each
    root, e.g. ~/github/<repo> and ~/github/<org>/<repo>. Does not enter repos.
    Folders that cannot be searched are appended to unreadable."""
    for root in roots:
        frontier = [root]
        for _ in range(depth):
            nxt = []
            for d in frontier:
                try:
                    with os.scandir(d) as entries:
                        children = sorted(
                            Path(e.path) for e in entries if e.is_dir(follow_symlinks=False)
                        )
                except FileNotFoundError:
                    continue
                except OSError:
                    unreadable.append(str(d))
                    continue
                for child in children:
                    try:
                        repo = _is_repo(child)
                    except OSError:
                        unreadable.append(str(child))
                        continue
                    if repo:
                        yield child
                    elif not child.name.startswith("."):
                        nxt.append(child)
            frontier = nxt


def is_agent_worktree(path: Path) -> bool:
    text = str(path) + "/"
    return any(marker in text for marker in CFG.agent_worktree_markers)


@dataclasses.dataclass(frozen=True)
class WorktreeState:
    repo: Path
    tree: Worktree
    verdict: str  # removable | in-use | locked | recent | unsafe
    idle_days: float
    blockers: tuple[str, ...] = ()
    merged_into: str | None = None  # None: not merged, not known, or not asked

    @property
    def detail(self) -> str:
        more = f" (+{len(self.blockers) - 1} more)" if len(self.blockers) > 1 else ""
        return self.blockers[0] + more if self.blockers else ""


def classify_worktree(
    repo: Path,
    wt: Worktree,
    cwds: set[Path],
    scheduled: str,
    jobs_known: bool,
    now: float,
    idle_days: float,
    ignore_own_arguments: bool = False,
) -> WorktreeState:
    """scheduled is the text of all scheduled commands; without jobs_known some are
    missing from it, so nothing is removable."""
    idle = age_days(worktree_last_activity(wt.path), now)
    if wt.locked:
        return WorktreeState(repo, wt, "locked", idle)
    if used_by({wt.path}, cwds, scheduled, ignore_own_arguments=ignore_own_arguments):
        return WorktreeState(repo, wt, "in-use", idle)
    if idle < idle_days:
        return WorktreeState(repo, wt, "recent", idle)
    blockers = worktree_blockers(wt.path, repo)
    if not jobs_known:
        blockers.append("a scheduled job that cannot be read may use it")
    if blockers:
        return WorktreeState(repo, wt, "unsafe", idle, tuple(blockers))
    return WorktreeState(repo, wt, "removable", idle)


def linked_worktrees(res: Result) -> Iterator[tuple[Path, Worktree]]:
    """Every linked worktree that git has on record, with its repository. It may be gone
    or closed to us: nothing here looks at the worktree itself. Folders and repositories
    that cannot be read go to res, so that they are never mistaken for having none."""
    unreadable: list[str] = []
    seen: set[Path] = set()
    for repo in iter_repos(CFG.scan_roots, unreadable):
        real = _resolve(repo)
        if real in seen:  # scan roots may overlap
            continue
        seen.add(real)
        try:
            trees = list_worktrees(repo) if has_worktrees(repo) else []
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            res.fail(str(exc))
            continue
        for wt in trees[1:]:  # the first is the main checkout
            yield repo, wt
    res.report_unreadable(unreadable)


def _is_present(path: Path) -> bool:
    """Whether path exists. Raises if that cannot be told."""
    try:
        path.stat()
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def worktree_inspector(
    res: Result, now: float, idle_days: float, *, ignore_own_arguments: bool = False
) -> Callable[[Path, Worktree], WorktreeState | None]:
    """A function that gives the verdict on one worktree, or None if it is gone.
    Scheduled jobs that cannot be read go to res."""
    cwds = process_cwds()
    unread_jobs: list[str] = []
    scheduled = scheduled_commands(unread_jobs)
    res.failures += unread_jobs

    def inspect(repo: Path, wt: Worktree) -> WorktreeState | None:
        try:
            if not _is_present(wt.path):
                return None
            return classify_worktree(
                repo,
                wt,
                cwds,
                scheduled,
                not unread_jobs,
                now,
                idle_days,
                ignore_own_arguments,
            )
        except FileNotFoundError:
            return None
        except (OSError, subprocess.TimeoutExpired) as exc:
            return WorktreeState(repo, wt, "unsafe", 0.0, (f"cannot inspect: {exc}",))

    return inspect


def agent_worktrees(
    res: Result, now: float, linked: Iterable[tuple[Path, Worktree]]
) -> Iterator[WorktreeState]:
    """Every agent worktree among linked with its verdict, each formed when it is asked
    for, so that a sweep acts on what holds at that moment."""
    inspect = worktree_inspector(res, now, CFG.worktree_idle_days)
    for repo, wt in linked:
        if is_agent_worktree(wt.path) and (st := inspect(repo, wt)):
            yield st


def base_branches(repo: Path) -> tuple[str, ...]:
    """The refs that finished work of repo ends up in: the default branch of origin, and
    main or master, there and here."""
    git = ["git", "-C", str(repo)]
    try:
        default = run(
            [*git, "symbolic-ref", "-q", "refs/remotes/origin/HEAD"], check=False, timeout=60
        )
        names = [default.stdout.strip()] if default.returncode == 0 else []
        names += [
            f"refs/{at}/{b}" for at in ("remotes/origin", "heads") for b in ("main", "master")
        ]
        listed = run(
            [*git, "for-each-ref", "--format=%(refname)", *names], check=False, timeout=60
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ()  # nothing counts as merged
    return tuple(dict.fromkeys(n for n in names if n in listed.splitlines()))


def merged_into(wt: Worktree, bases: Iterable[str]) -> str | None:
    """The base branch that already has all the committed work of wt, as of the last
    fetch, or None if there is none or it cannot be told. A worktree without commits of
    its own counts as merged. This says that the work is finished, not that removal is
    safe: worktree_blockers decides that."""
    others = [b for b in bases if b != f"refs/heads/{wt.branch}"]
    git = ["git", "-C", str(wt.path)]
    try:
        for base in others:
            r = run([*git, "merge-base", "--is-ancestor", "HEAD", base], check=False, timeout=60)
            if r.returncode == 0:
                return base.removeprefix("refs/remotes/").removeprefix("refs/heads/")
        for base in others:
            if _landed_as_patches(git, base):
                return base.removeprefix("refs/remotes/").removeprefix("refs/heads/")
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None


def _landed_as_patches(git: list[str], base: str) -> bool:
    """Whether base has the changes of HEAD under other commit ids: squashed into one
    commit, or rebased one by one. The squashed commit to compare with is written to a
    temporary object store, so the repository is left as it is."""
    fork = run([*git, "merge-base", base, "HEAD"], check=False, timeout=60).stdout.strip()
    objects = run(
        [*git, "rev-parse", "--path-format=absolute", "--git-path", "objects"], check=False
    ).stdout.removesuffix("\n")
    if not fork or not objects or os.pathsep in objects:
        return False
    with tempfile.TemporaryDirectory(prefix="diskguard-") as scratch:
        env = {
            "GIT_OBJECT_DIRECTORY": scratch,
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects,
            "GIT_NO_LAZY_FETCH": "1",  # in a partial clone, git would download what is missing
            **{f"GIT_{who}_NAME": "diskguard" for who in ("AUTHOR", "COMMITTER")},
            **{f"GIT_{who}_EMAIL": "diskguard@localhost" for who in ("AUTHOR", "COMMITTER")},
        }
        squash = run(
            [*git, "commit-tree", "HEAD^{tree}", "-p", fork, "-m", "squashed"], check=False, env=env
        ).stdout.strip()
        if squash and _patches_in_base(git, base, squash, env):
            return True
        # Merge commits have no patch to compare, and one may hold work of its own.
        merges = run([*git, "rev-list", "--merges", "--count", f"{base}..HEAD"], check=False)
        return merges.stdout.strip() == "0" and _patches_in_base(git, base, "HEAD", env)


def _patches_in_base(git: list[str], base: str, tip: str, env: dict[str, str]) -> bool:
    """Whether every commit that only tip has makes the same change as one that only base
    has. git finds the pairs quickly but ignores whitespace, which can be all that two
    versions of a Python file differ in, so each pair is compared again to the letter."""
    ours = run([*git, "rev-list", f"{base}..{tip}"], check=False, timeout=60, env=env)
    marked = run(
        [*git, "rev-list", "--no-merges", "--cherry-mark", f"{base}...{tip}"],
        check=False,
        timeout=60,
        env=env,
    )
    mine = set(ours.stdout.split())
    pairs = {line[1:] for line in marked.stdout.splitlines() if line.startswith("=")}
    if ours.returncode or marked.returncode or not mine or not mine <= pairs:
        return False
    ids = _exact_patch_ids(git, pairs, env)
    in_base = {ids[c] for c in pairs - mine if c in ids}
    return all(c in ids and ids[c] in in_base for c in mine)


def _exact_patch_ids(git: list[str], commits: set[str], env: dict[str, str]) -> dict[str, str]:
    """A digest of the change of each commit that is the same only if every character is.
    Empty if git is older than 2.39, so that nothing passes for the same."""
    full = {**os.environ, **env}
    patches = subprocess.run(
        [*git, "diff-tree", "-p", "--stdin"],
        input="".join(f"{c}\n" for c in commits).encode(),
        capture_output=True,
        timeout=60,
        env=full,
    )
    digests = subprocess.run(
        [*git, "patch-id", "--verbatim"],
        input=patches.stdout,
        capture_output=True,
        timeout=60,
        env=full,
    )
    if patches.returncode or digests.returncode:
        return {}
    rows = [line.split() for line in digests.stdout.decode().splitlines()]
    return {commit: digest for digest, commit in rows}


def inspect_worktrees(
    res: Result,
    linked: Iterable[tuple[Path, Worktree]],
    idle_days: float,
    *,
    workers: int = 1,
    ignore_own_arguments: bool = False,
) -> Iterator[WorktreeState]:
    """The verdict on each worktree in linked that still exists, and whether its work is
    merged. With one worker each is formed only when it is asked for."""
    inspect = worktree_inspector(
        res, time.time(), idle_days, ignore_own_arguments=ignore_own_arguments
    )
    bases = functools.lru_cache(maxsize=None)(base_branches)

    def one(item: tuple[Path, Worktree]) -> WorktreeState | None:
        repo, wt = item
        st = inspect(repo, wt)
        return st and dataclasses.replace(st, merged_into=merged_into(wt, bases(repo)))

    if workers == 1:
        yield from filter(None, map(one, linked))
        return
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        yield from filter(None, pool.map(one, linked))


def in_managed_pool(path: Path) -> bool:
    """Whether a tool that keeps its own books of worktrees manages this one."""
    pools = (HOME / ".treehouse", HOME / ".no-mistakes/worktrees")
    return any(is_within(_resolve(path), _resolve(pool)) for pool in pools)


@dataclasses.dataclass(frozen=True)
class WorktreeFolder:
    """Worktrees of one repository that sit side by side."""

    repo: Path
    folder: Path
    paths: tuple[Path, ...]

    def size(self, sizes: dict[Path, int | None]) -> dict[str, int | None]:
        known = [b for p in self.paths if (b := sizes[p]) is not None]
        return {"bytes": sum(known) if known else None, "unsized": len(self.paths) - len(known)}


def worktree_folders(
    res: Result, linked: Iterable[tuple[Path, Worktree]], *, agent: bool
) -> list[WorktreeFolder]:
    """The worktrees among linked that an agent marker matches, or those that none does,
    by the folder that holds them, largest group first. Pools that a tool manages itself
    are left out: `report` lists each as one location. Worktrees that cannot be read go
    to res."""
    groups: dict[tuple[Path, Path], list[Path]] = {}
    for repo, wt in linked:
        if is_agent_worktree(wt.path) != agent or in_managed_pool(wt.path):
            continue
        try:
            if _is_present(wt.path):
                groups.setdefault((repo, wt.path.parent), []).append(wt.path)
        except OSError as exc:
            res.notes.append(f"cannot inspect {wt.path}: {exc}")
    folders = [WorktreeFolder(*key, tuple(sorted(paths))) for key, paths in groups.items()]
    return sorted(folders, key=lambda f: (-len(f.paths), f.folder))


def marker_for(folder: Path, linked: Iterable[tuple[Path, Worktree]]) -> str | None:
    """The agent_worktree_markers entry that covers folder, or None unless folder is
    no checkout itself and holds no directory but linked worktrees: any other may be or
    hold a repository, whose worktrees the entry would claim."""
    trees = {_resolve(wt.path) for _, wt in linked}
    try:
        real = on_disk(folder)
        if any(is_within(_resolve(root), real) for root in CFG.scan_roots):
            return None
        if _is_present(real / ".git"):
            return None
        with os.scandir(real) as entries:
            children = [Path(e.path) for e in entries if e.is_dir(follow_symlinks=False)]
        if any(child not in trees or _is_repo(child) for child in children):
            return None
    except OSError:
        return None
    return f"{folder}/"


def git_remove_worktree(st: WorktreeState, res: Result) -> bool:
    """Let git remove the worktree. Without --force it refuses one that has changed."""
    cmd = ["git", "-C", str(st.repo), "worktree", "remove", str(st.tree.path)]
    try:
        r = run(cmd, check=False, timeout=3600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        res.skipped += 1
        res.fail(f"{st.tree.path} may be removed in part: {exc}")
        return False
    if r.returncode != 0:
        res.skipped += 1
        res.fail(f"git refused {st.tree.path}: {r.stderr.strip()}")
    return r.returncode == 0


def sweep_agent_worktrees(dry_run: bool) -> Result:
    """Remove AI-agent worktrees that are unlocked, unused, idle and hold nothing
    that is not in git or regenerable. `git worktree remove` keeps the branch,
    so every commit stays reachable."""
    res = Result("agent-worktrees")
    for st in agent_worktrees(res, time.time(), linked_worktrees(res)):
        if st.verdict != "removable":
            res.skipped += 1
            if st.blockers and st.blockers[0].startswith(GIT_STATUS_FAILED):
                res.fail(f"{st.tree.path}: {st.detail}")
            elif st.verdict == "unsafe":
                res.notes.append(f"kept {st.tree.path}: {st.detail}")
            continue
        if not dry_run and not git_remove_worktree(st, res):
            continue
        res.take(st.tree.path)
        verb = "would remove" if dry_run else "removed"
        res.notes.append(f"{verb} {st.tree.path} (branch {st.tree.branch} kept)")
    return res


def _du_measure(path: Path, timeout: float = 120) -> tuple[int | None, str]:
    """Apparent allocated size via du (fast, C), plus a reason label on failure."""
    if os.path.isdir(path) and not os.access(path, os.R_OK | os.X_OK):
        return None, "permission denied"  # GNU du would print the size of the bare folder
    try:
        r = run(["du", "-sk", str(path)], check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f">{timeout:g}s to size"
    head = r.stdout.split("\t", 1)[0].strip()
    if head.isdigit():
        return int(head) * 1024, ""
    err = r.stderr.strip().lower()
    if "permission denied" in err or "operation not permitted" in err:
        return None, "permission denied"
    return None, "unreadable"


def du_bytes(path: Path, timeout: float = 120) -> int | None:
    """Apparent allocated size via du (fast, C). None if it timed out or failed."""
    return _du_measure(path, timeout=timeout)[0]


def measure(paths: list[Path], timeout: float = 30) -> dict[Path, int | None]:
    """du_bytes of many paths, WALK_THREADS at a time."""
    with concurrent.futures.ThreadPoolExecutor(WALK_THREADS) as pool:
        return dict(zip(paths, pool.map(lambda p: du_bytes(p, timeout), paths), strict=True))


# Names of what is hand-made, secret or the state of a tool, however many worktrees have it.
NEVER_SUGGESTED = (
    *(".env*", "*.env", "*.env.*", ".dev.vars*"),
    *(".npmrc", ".pypirc", ".netrc", ".pgpass", ".htpasswd"),
    *(".ssh", ".aws", ".gnupg", "id_rsa*", "id_ed25519*", "*.pem", "*.key", "*.p12", "*.pfx"),
    *("*.p8", "*.jks", "*.keystore", "*.kdbx", "service*account*.json"),
    *("*.db", "*.db-*", "*.sqlite*", "*.tfstate*", ".terraform", ".wrangler", ".vercel"),
    *(".git", ".claude", ".codex", ".cursor", ".gemini", ".worktrees", "*.local", "*.local.*"),
)
# As a word of its own: a page can be about a secretariat, or a secret-garland.
SECRET_WORD = re.compile(
    r"(?:^|[._-])(?:(?:secret|credential|token)s?(?:[._]|$)|(?:secrets|credentials?|tokens)-)"
)
SHARED_BY = 3  # a path that so many worktrees of one repo have is likely build output


def _is_precious(name: str) -> bool:
    name = name.lower()
    return bool(SECRET_WORD.search(name)) or any(
        fnmatch.fnmatchcase(name, g) for g in NEVER_SUGGESTED
    )


def ignored_blockers(states: Iterable[WorktreeState]) -> list[tuple[str, int]]:
    """The rules that would declare the ignored paths that hold worktrees back, and how
    many worktrees each would help, most frequent first. Names of what may be precious are
    left out, and so are those that a rule would read as a pattern. That is what blocks, not
    what is safe to lose: print_disposable_rules looks inside before it suggests one."""
    found: collections.Counter[str] = collections.Counter()
    for st in states:
        for blocker in st.blockers:
            entry = blocker.removeprefix(IGNORED_DATA)
            if entry == blocker or re.search(r"[*?\[:]", entry) or not entry.isprintable():
                continue
            if not any(_is_precious(part) for part in entry.split("/")):
                found[f"{tilde(st.repo)}:{entry}"] += 1
    return sorted(found.items(), key=lambda kv: (-kv[1], kv[0]))


def _precious_inside(path: Path) -> str:
    """The first thing under path that no build writes, or that cannot be read; "" if
    there is none, or no path."""
    try:
        if not stat.S_ISDIR(path.lstat().st_mode):  # of a link, only the link itself goes
            return ""
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError:
        return f"{path} cannot be read"
    unreadable: list[OSError] = []
    for folder, dirs, files in os.walk(path, onerror=unreadable.append):
        if found := next(filter(_is_precious, [*dirs, *files]), None):
            return str(Path(folder, found).relative_to(path.parent))
        if unreadable:
            break
    return f"{unreadable[0].filename} cannot be read" if unreadable else ""


def print_disposable_rules(
    held: list[tuple[str, int]], linked: list[tuple[Path, Worktree]]
) -> None:
    """A worktree_disposable setting for the config file. It keeps the rules in force,
    and leaves out what too few worktrees share to look generated and what holds
    something precious in any worktree of the repository, because a rule applies to all."""
    shared = {rule: count for rule, count in held if count >= SHARED_BY}
    trees: dict[str, list[Path]] = {}
    for repo, wt in linked:
        trees.setdefault(tilde(repo), []).append(wt.path)
    left_out = {}
    print("# Likely build output, going by its name, its contents and how many worktrees have it.")
    print("# Keep only what a build can write again: removing a worktree deletes these files.")
    print("worktree_disposable = [")
    for rule in CFG.worktree_disposable:
        print(f"  {json.dumps(rule, ensure_ascii=False)},")
    with concurrent.futures.ThreadPoolExecutor(WALK_THREADS) as pool:
        looks = {}
        for rule in shared:
            repo_name, _, entry = rule.rpartition(":")
            looks[rule] = pool.map(_precious_inside, [t / entry for t in trees[repo_name]])
        for rule, look in looks.items():
            if found := next(filter(None, look), ""):
                left_out[rule] = found
            else:
                print(f"  {json.dumps(rule, ensure_ascii=False)},  # in {shared[rule]} worktrees")
    print("]")
    for rule, found in left_out.items():
        print(f"# left out: {json.dumps(rule, ensure_ascii=False)} has {json.dumps(found)}")
    if rare := len(held) - len(shared):
        print(
            f"# {rare} more paths are in fewer than {SHARED_BY} worktrees of a repository and may "
            "be hand-made; `diskguard worktrees --json` lists them under ignored_blockers."
        )


def _worktree_row(st: WorktreeState, sizes: dict[Path, int | None]) -> dict[str, Any]:
    return {
        "repo": st.repo,
        "path": st.tree.path,
        "branch": st.tree.branch,
        "verdict": st.verdict,
        "merged_into": st.merged_into,
        "idle_days": round(st.idle_days, 2),
        "blockers": st.blockers,
        **({"bytes": sizes[st.tree.path]} if st.tree.path in sizes else {}),
    }


def cmd_worktrees(args: argparse.Namespace) -> int:
    res = Result("worktrees")
    states: list[WorktreeState] = []
    linked: list[tuple[Path, Worktree]] = []
    others: list[WorktreeFolder] = []
    inside: dict[Path, WorktreeState] = {}  # those in others, by path
    try:
        linked = list(linked_worktrees(res))
        others = worktree_folders(res, linked, agent=False)
        elsewhere = {p for o in others for p in o.paths}
        shown = [t for t in linked if is_agent_worktree(t[1].path) or t[1].path in elsewhere]
        found = list(inspect_worktrees(res, shown, CFG.worktree_idle_days, workers=WALK_THREADS))
        inside = {st.tree.path: st for st in found if st.tree.path in elsewhere}
        states = sorted(
            (st for st in found if st.tree.path not in elsewhere),
            key=lambda s: (s.verdict != "removable", -s.idle_days),
        )
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        res.fail(str(exc))
    held = ignored_blockers([*states, *inside.values()])
    counts = collections.Counter(st.verdict for st in states)
    paths = [st.tree.path for st in states] + [p for o in others for p in o.paths]
    sizes = measure(paths) if args.sizes else {}
    code = 1 if res.failures else 0
    if args.json:
        emit_json(
            "worktrees",
            counts=counts,
            errors=res.failures,
            notes=res.notes,
            worktrees=[_worktree_row(st, sizes) for st in states],
            other_worktrees=[
                {
                    **dataclasses.asdict(o),
                    **(o.size(sizes) if args.sizes else {}),
                    "worktrees": [_worktree_row(inside[p], sizes) for p in o.paths if p in inside],
                }
                for o in others
            ],
            ignored_blockers=[{"rule": rule, "worktrees": n} for rule, n in held],
        )
        return code
    res.print_problems()
    if args.rules:
        print_disposable_rules(held, linked)
        return code
    if states:
        summary = ", ".join(f"{n} {v}" for v, n in sorted(counts.items()))
        print(f"{len(states)} agent worktrees ({summary})")
        cols = "repo\tworktree\tbranch\tverdict\tidle_days\tmerged_into"
        print(cols + ("\tsize" if args.sizes else "") + "\tdetail")
    elif not res.failures:
        print(f"0 agent worktrees under {', '.join(str(r) for r in CFG.scan_roots)}")
    for st in states:
        size = ""
        if args.sizes:
            b = sizes[st.tree.path]
            size = "\t" + (fmt(b) if b is not None else "?")
        print(
            f"{st.repo.name}\t{st.tree.path.name}\t{st.tree.branch or '(detached)'}\t"
            f"{st.verdict}\t{st.idle_days:.1f}\t{st.merged_into or '-'}{size}\t{st.detail}"
        )
    if held:
        print("held back most by: " + ", ".join(f"{rule} ({n})" for rule, n in held[:5]))
        print(
            "next: `diskguard worktrees --rules` prints those that many worktrees share as a "
            f"worktree_disposable setting for {tilde(CONFIG_PATH)}; keep the generated ones"
        )
    if states:
        print(
            "next: `diskguard sweep --only worktrees --dry-run`; removable = clean, idle "
            f">= {CFG.worktree_idle_days:g}d, unused; branches are always kept"
        )
    print_other_worktrees(others, inside, linked, sizes)
    return code


def print_other_worktrees(
    others: list[WorktreeFolder],
    inside: dict[Path, WorktreeState],
    linked: list[tuple[Path, Worktree]],
    sizes: dict[Path, int | None],
) -> None:
    """Worktrees that no sweep removes, because nothing says an agent made them. The
    artifact sweep still applies inside those under the scan roots."""
    if not others:
        return
    count = sum(len(o.paths) for o in others)
    print(
        f"{count} other worktrees, which no sweep removes because they are outside the agent "
        "folders; dependency folders and caches in those under the scan roots still go after "
        f"{CFG.artifact_idle_days:g} idle days"
    )
    print("repo\tworktrees\tmerged\tready\tfolder" + ("\tsize" if sizes else ""))
    most: tuple[int, Path] | None = None
    for o in others:
        size = ""
        if sizes:
            total = o.size(sizes)
            missing = f"{total['unsized']} not sized"
            if total["bytes"] is None:
                size = f"\t{missing}"
            else:
                size = f"\t{fmt(total['bytes'])}" + (f" ({missing})" if total["unsized"] else "")
        merged = [st for p in o.paths if (st := inside.get(p)) and st.merged_into]
        ready = sum(st.verdict == "removable" for st in merged)
        if merged and (most is None or len(merged) > most[0]):
            most = len(merged), o.folder
        print(f"{tilde(o.repo)}\t{len(o.paths)}\t{len(merged)}\t{ready}\t{tilde(o.folder)}{size}")
    if most:
        print(
            f"next: `diskguard remove --dry-run {shlex.quote(str(most[1]))}` shows which are "
            "ready, which means merged, clean, idle and unused, and what keeps the rest"
        )
    if marker := next((m for o in others if (m := marker_for(o.folder, linked))), None):
        print(
            f'next: if agents made them, add "{marker}" to agent_worktree_markers in '
            f"{tilde(CONFIG_PATH)} (setting it replaces the default list, so keep those entries)"
        )


# ---------------------------------------------------------------- remove: finished worktrees


def _select_worktrees(
    linked: list[tuple[Path, Worktree]], targets: list[Path]
) -> tuple[list[tuple[Path, Worktree]], list[str]]:
    """The linked worktrees at or under targets, and what is wrong with the targets."""
    chosen: dict[Path, tuple[Path, Worktree]] = {}
    problems = []
    located = [(_resolve(wt.path), repo, wt) for repo, wt in linked]
    for target in targets:
        top = _resolve(target)
        under = [(real, repo, wt) for real, repo, wt in located if is_within(real, top)]
        free = [hit for hit in under if not in_managed_pool(hit[2].path)]
        if not under:
            problems.append(f"no worktree of a repository under scan_roots is at or in {target}")
        elif not free:
            problems.append(f"{target} is in a pool that treehouse or no-mistakes manages itself")
        chosen |= {real: (repo, wt) for real, repo, wt in free}
    return list(chosen.values()), problems


def _without(st: WorktreeState, rules: list[str]) -> WorktreeState:
    """st as if these worktree_disposable rules were in force."""
    left = tuple(
        b
        for b in st.blockers
        if not b.startswith(IGNORED_DATA)
        or not _declared_disposable(b.removeprefix(IGNORED_DATA), st.repo, rules)
    )
    verdict = "removable" if st.verdict == "unsafe" and not left else st.verdict
    return dataclasses.replace(st, verdict=verdict, blockers=left)


def cmd_remove(args: argparse.Namespace) -> int:
    """Remove the finished worktrees at or under the given paths. The user names the
    folder, so no agent marker is needed; every other rule of the sweep holds, and the
    work must be merged. Branches stay, so no commit is lost either way."""
    try:
        for rule in args.discard:
            _parse_disposable_rule(rule)
    except ConfigError as exc:
        print(f"error: --discard: {exc}", file=sys.stderr)
        return 2
    idle_days = CFG.worktree_idle_days if args.idle_days is None else args.idle_days
    res = Result("remove")
    linked = list(linked_worktrees(res))
    targets = [Path(p).expanduser().absolute() for p in args.paths]
    chosen, problems = _select_worktrees(linked, targets)
    if problems:
        res.print_problems()
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        print("help: `diskguard worktrees` lists the folders that hold worktrees", file=sys.stderr)
        if not res.failures:
            return 2
        if args.json:
            emit_json("remove", errors=[*res.failures, *problems])
        return 1
    done: list[WorktreeState] = []
    kept: list[tuple[WorktreeState, str]] = []
    missing: list[Path] = []
    before = free_bytes()
    with contextlib.nullcontext(True) if args.dry_run else sweep_lock("worktrees") as acquired:
        if not acquired:
            res.fail("a worktree sweep is running; try again when it is done")
            res.print_problems()
            if args.json:
                emit_json("remove", errors=res.failures)
            return 1
        workers = WALK_THREADS if args.dry_run else 1
        try:
            for seen in inspect_worktrees(
                res, chosen, idle_days, workers=workers, ignore_own_arguments=True
            ):
                st = _without(seen, args.discard)
                if st.verdict != "removable":
                    kept.append((st, st.verdict))
                elif not (st.merged_into or args.unmerged):
                    kept.append((st, "unmerged"))
                elif args.dry_run or git_remove_worktree(st, res):
                    done.append(st)
                    res.take(st.tree.path)
                    if not args.dry_run:  # a large checkout takes a while
                        log(f"removed {st.tree.path} (branch {st.tree.branch} kept)")
                else:
                    kept.append((st, "not removed"))
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            # What is gone by now must still be told and recorded.
            seen_all = f"{len(done) + len(kept)} of {len(chosen)}"
            res.fail(f"stopped after {seen_all} worktrees: {exc}")
        else:
            inspected = {st.tree.path for st in [*done, *(st for st, _ in kept)]}
            missing = [wt.path for _, wt in chosen if wt.path not in inspected]
            res.notes += [
                f"{path} was not checked: git has it on record, but its folder is missing"
                for path in missing
            ]
    after = free_bytes()
    sizes = measure(res.targets) if args.dry_run else {}
    if not args.dry_run:
        res.bytes = max(0, after - before)
        record_history(["remove"], [res], before, after)
    # A worktree that was named itself and stays is not what was asked for.
    named = {_resolve(t) for t in targets}
    refused = any(_resolve(p) in named for p in [*(st.tree.path for st, _ in kept), *missing])
    code = 1 if res.failures or refused else 0
    held = ignored_blockers(st for st, _ in kept)
    if args.json:
        emit_json(
            "remove",
            dry_run=args.dry_run,
            free_bytes_before=before,
            free_bytes=after,
            errors=res.failures,
            notes=res.notes,
            removed=[_worktree_row(st, sizes) for st in done],
            kept=[{**_worktree_row(st, {}), "reason": reason} for st, reason in kept],
            ignored_blockers=[{"rule": rule, "worktrees": n} for rule, n in held],
        )
        return code
    res.print_problems()
    verb = "would remove" if args.dry_run else "removed"
    size = f" ({fmt(sum(b or 0 for b in sizes.values()))} apparent)" if sizes else ""
    print(f"{verb} {len(done)} of {len(chosen)} worktrees{size}; every branch is kept")
    rows = [(st, verb, "") for st in done if args.dry_run]  # a real run has just listed them
    rows += [(st, f"kept: {reason}", st.detail) for st, reason in kept]
    if rows:
        print("action\tworktree\tbranch\tmerged_into\tidle_days\tdetail")
    for st, action, detail in rows:
        print(
            f"{action}\t{tilde(st.tree.path)}\t{st.tree.branch or '(detached)'}\t"
            f"{st.merged_into or '-'}\t{st.idle_days:.1f}\t{detail}"
        )
    if not args.dry_run:
        print(describe_change(before, after))
    print_remove_hints(kept, held, idle_days, dry_run=args.dry_run and bool(done))
    return code


def print_remove_hints(
    kept: list[tuple[WorktreeState, str]],
    held: list[tuple[str, int]],
    idle_days: float,
    *,
    dry_run: bool,
) -> None:
    reasons = collections.Counter(reason for _, reason in kept)
    if dry_run:
        print("next: the same command without --dry-run removes them")
    if held:
        print(
            f"next: {len(held)} ignored paths hold worktrees back; `diskguard worktrees --rules` "
            "prints those that look generated, to declare them or to drop one with --discard"
        )
    if reasons["recent"]:
        print(f"next: {reasons['recent']} idle for less than {idle_days:g} days; see --idle-days")
    if reasons["unmerged"]:
        print(
            f"next: {reasons['unmerged']} have commits that no main branch has, as of the last "
            "fetch; --unmerged removes these too, and their branches keep the commits"
        )


def sweep_treehouse(dry_run: bool) -> Result:
    """Delegate to treehouse: it removes only merged, clean, idle, unleased trees."""
    res = Result("treehouse")
    if not have("treehouse"):
        res.notes.append("treehouse not installed")
        return res
    cmd = ["treehouse", "prune", "--all"] + ([] if dry_run else ["--yes"])
    r = run(cmd, check=False, timeout=1800, cwd=HOME)
    lines = [line.strip() for line in (r.stdout + r.stderr).splitlines() if line.strip()]
    if r.returncode != 0:
        res.fail(f"treehouse prune exited {r.returncode}: {lines[-1] if lines else 'no output'}")
        return res
    # Its summary lines start with an emoji banner; the lines under them list trees.
    summary = [line.lstrip("\U0001f333 ") for line in lines if line.startswith("\U0001f333")]
    res.notes += summary or lines[-1:] or ["no output"]
    return res


# ---------------------------------------------------------------- sweep: artifacts


# Measured over 286,000 directories: 1 thread 30 s, 4 threads 11 s, 8 threads 17 s.
WALK_THREADS = 4


def _scan_for_regenerable(folder: str) -> tuple[list[str], list[str], bool]:
    """(regenerable dirs, other dirs to look into, readable) for one folder."""
    found: list[str] = []
    deeper: list[str] = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name in NEVER_DESCEND or not entry.is_dir(follow_symlinks=False):
                    continue
                (found if entry.name in REGENERABLE else deeper).append(entry.path)
    except FileNotFoundError:
        pass  # removed while we walked
    except OSError:
        return found, deeper, False
    return found, deeper, True


def find_regenerable(roots: Iterable[Path], unreadable: list[str] | None = None) -> Iterator[Path]:
    """Every directory with a regenerable name, breadth first, never looking inside
    one, inside .git, or through a symlink. Folders that cannot be listed are
    appended to unreadable."""
    level = [str(root) for root in roots]
    with concurrent.futures.ThreadPoolExecutor(WALK_THREADS) as pool:
        while level:
            deeper: list[str] = []
            scans = pool.map(_scan_for_regenerable, level)
            for folder, (found, below, readable) in zip(level, scans, strict=True):
                if not readable and unreadable is not None:
                    unreadable.append(folder)
                yield from map(Path, found)
                deeper += below
            level = deeper


def regenerable_evidence(artifact: Path) -> bool:
    required = REGENERABLE[artifact.name]
    return not required or any((artifact.parent / f).exists() for f in required)


def is_regenerable_dir(path: Path) -> bool:
    return (
        not path.is_symlink()
        and path.is_dir()
        and path.name in REGENERABLE
        and regenerable_evidence(path)
    )


def project_last_activity(artifact: Path) -> float:
    """Newest mtime among the artifact's siblings (non-recursive) and its parent."""
    parent = artifact.parent
    stamps = [parent.stat().st_mtime]
    with os.scandir(parent) as it:
        for entry in it:
            if entry.name == artifact.name:
                continue
            with contextlib.suppress(OSError):
                stamps.append(entry.stat(follow_symlinks=False).st_mtime)
    return max(stamps)


def git_toplevel(path: Path) -> Path | None:
    r = run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], check=False, timeout=30)
    return Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None


def tracked_repo_activity(project: Path) -> float | None:
    """Last git activity of the repo enclosing `project`, but only when `project`
    is part of the repo's tracked tree. Gitignored trees (scratch job dirs,
    build outputs) are independent of the repo's activity, so they return None."""
    top = git_toplevel(project)
    if top is None:
        return None
    ignored = run(["git", "-C", str(top), "check-ignore", "-q", str(project)], check=False)
    if ignored.returncode == 0:
        return None
    gitfile = top / ".git"
    if gitfile.is_dir():
        return repo_last_activity(top)
    return worktree_last_activity(top)


def is_linked_worktree(folder: Path) -> bool:
    """Whether folder is the root of a linked git worktree. A submodule also has a
    .git file, but only a worktree's git folder points to a common one."""
    if not (folder / ".git").is_file():
        return False
    gitdir = _gitfile_gitdir(folder / ".git")
    return gitdir is not None and (gitdir / "commondir").exists()


def enclosing_linked_worktree(path: Path) -> Path | None:
    """The linked git worktree that contains path, if any."""
    for parent in path.parents:
        if is_linked_worktree(parent):
            return parent
        if (parent / ".git").is_dir():
            return None
    return None


def _in_idle_agent_worktree(art: Path, now: float) -> bool:
    """True if art sits in an unlocked agent worktree idle for worktree_idle_days.
    Such a worktree may hold work that must stay, but its
    dependency installs are only disk: the agent that made it is gone."""
    if not is_agent_worktree(art):
        return False
    root = enclosing_linked_worktree(art)
    if root is None or not is_agent_worktree(root):
        return False
    gitdir = _gitfile_gitdir(root / ".git")
    if gitdir is None or (gitdir / "locked").exists():
        return False
    return age_days(worktree_last_activity(root), now) >= CFG.worktree_idle_days


SYSTEM_JOB_SOURCES = tuple(
    map(
        Path,
        (
            "/Library/LaunchAgents",
            "/Library/LaunchDaemons",
            "/etc/systemd/system",
            "/etc/systemd/user",
            "/etc/cron.d",
            "/etc/crontab",
        ),
    )
)


def _plist_strings(value: object) -> Iterator[str]:
    if isinstance(value, dict):
        for key, inner in value.items():
            yield str(key)
            yield from _plist_strings(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _plist_strings(inner)
    else:
        yield str(value)


def _job_text(path: Path) -> str:
    raw = path.read_bytes()
    if path.suffix == ".plist":
        return "\n".join(_plist_strings(plistlib.loads(raw)))
    return raw.decode(errors="surrogateescape")


def _job_texts(source: Path, unread: list[str]) -> Iterator[str]:
    """Text of the job file source, or of every one in the folder source. What
    exists but cannot be read or parsed is appended to unread."""

    def failed(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError):
            unread.append(f"{exc.filename}: {exc.strerror}")

    tree = (
        (Path(folder, name) for name in names)
        for folder, _, names in os.walk(source, onerror=failed)
    )
    for path in [source] if os.path.isfile(source) else itertools.chain.from_iterable(tree):
        if path.suffix not in {".plist", ".service", ".conf", ""}:
            continue
        try:
            if stat.S_ISREG(path.stat().st_mode):
                yield _job_text(path)
        except FileNotFoundError:
            continue
        except Exception as exc:  # plistlib leaks whatever its XML parser raises
            unread.append(f"{path}: {exc}")


def _crontab(unread: list[str]) -> str:
    if not have("crontab"):
        return ""
    try:
        r = run(["crontab", "-l"], check=False, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        unread.append(f"crontab -l: {exc}")
        return ""
    if r.returncode != 0 and "no crontab for" not in r.stderr:
        unread.append(f"crontab -l: exit {r.returncode}: {r.stderr.strip()[:200]}")
    return r.stdout


def _unescape(text: str) -> str:
    """Job text as the shell or systemd reads it: `My\\ App`, `My\\x20App` and
    `"My App"` become `My App`, and `%%` and `$$` one character."""

    def plain(m: re.Match[str]) -> str:
        return _from_hex_escapes(m["hex"]) if m["hex"] else m["char"] or m["twice"] or ""

    return re.sub(
        r"""(?P<hex>(?:\\x[0-9a-fA-F]{2})+)|\\(?P<char>.)|(?P<twice>[%$])(?P=twice)|["']""",
        plain,
        text,
    )


def scheduled_commands(failures: list[str]) -> str:
    """Text of every launchd job, systemd unit and cron table we can read, both as
    written and unescaped. A job that runs hourly from a project's .venv leaves no
    process to find between runs, so an artifact of a project named here is in use
    even when nothing has it open. One of the user's own sources that cannot be read
    is appended to failures; jobs of other accounts may be private, and that is fine."""
    unread: list[str] = []
    texts = [_crontab(unread)]
    for folder in (
        HOME / "Library/LaunchAgents",
        HOME / ".config/systemd/user",
        HOME / ".local/share/systemd/user",
    ):
        texts += _job_texts(folder, unread)
    failures += [
        f"cannot read scheduled jobs, so worktrees and dependency installs are kept: {source}"
        for source in unread
    ]
    for source in SYSTEM_JOB_SOURCES:
        texts += _job_texts(source, [])
    text = "\n".join(texts)
    text += "\n" + _unescape(text)
    for spelling in ("${HOME}/", "$HOME/", "%h/"):
        text = text.replace(spelling, f"{HOME}/")
    return re.sub(r"(?<![\w/.])~/", lambda _: f"{HOME}/", text)


# Programs that only start another one and wait for it.
LAUNCHERS = {
    *("sh", "bash", "zsh", "dash", "ksh", "fish", "env", "sudo", "doas", "nice", "nohup"),
    *("time", "timeout", "gtimeout", "caffeinate", "setsid", "xargs", "uv", "uvx", "pipx"),
}


def _own_invocation(processes: dict[int, tuple[int, str]]) -> set[int]:
    """This process and the shells and launchers it was started through, given the parent
    and command line of every process. `diskguard remove /x`, and the `zsh -c` an agent
    wraps it in, name /x without using it. The first ancestor of another kind, such as an
    editor or an agent told to work on /x, still counts, and so does all beyond it."""
    own = {os.getpid()}
    pid = os.getppid()
    while pid in processes and pid not in own:
        parent, command = processes[pid]
        program = command.split(" ", 1)[0].removeprefix("-").rpartition("/")[2]
        if program not in LAUNCHERS:
            break
        own.add(pid)
        pid = parent
    return own


def _all_processes() -> tuple[dict[int, tuple[int, str]], list[str]]:
    """The parent and command line of every visible process by its id, and what else the
    listing says."""
    processes: dict[int, tuple[int, str]] = {}
    rest: list[str] = []
    if IS_MACOS:
        for line in _ps("-axww", "pid=,ppid=,command=").splitlines():
            if row := re.match(r" *(\d+) +(\d+) (.*)", line):
                processes[int(row[1])] = int(row[2]), row[3]
            else:  # the rest of a command line with a line break in it
                rest.append(line)
        return processes, rest
    for folder in PROC.glob("[0-9]*"):
        with contextlib.suppress(OSError, ValueError, IndexError):
            command = os.fsdecode((folder / "cmdline").read_bytes().replace(b"\0", b" "))
            # "pid (name) state ppid ...", and the name may hold spaces and brackets.
            parent = int(
                (folder / "stat").read_text(errors="replace").rpartition(")")[2].split()[1]
            )
            processes[int(folder.name)] = parent, command
    return processes, rest


def _ps(flags: str, columns: str) -> str:
    r = _process_table(["ps", flags, "-o", columns], timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"ps failed (exit {r.returncode}): {r.stderr.strip()[:200]}")
    return r.stdout


def process_commands(*, ignore_own_arguments: bool = False) -> str:
    """Command lines of all visible processes. With ignore_own_arguments, only the
    interpreter and the script of this one, and nothing of the shells and launchers it was
    started through. A program started as /x/.venv/bin/python from another folder may
    hold nothing under .venv open: that path is a link to an interpreter elsewhere. The
    Pythons of Homebrew and python.org even replace it on their command line, and leave it
    only in the variable __PYVENV_LAUNCHER__, which they add at the end of their
    environment."""
    processes, lines = _all_processes()
    if not any(command for _, command in processes.values()):  # at minimum our own
        raise RuntimeError("the list of processes has no command lines")
    own: set[int] = set()
    if ignore_own_arguments:
        own = _own_invocation(processes)
        lines += [sys.executable, os.path.abspath(sys.argv[0])]
    lines += [command for pid, (_, command) in processes.items() if pid not in own]
    if IS_MACOS:  # -E adds the environment
        # Only that variable, because others such as PWD do not tell what is in use.
        lines += re.findall(r"__PYVENV_LAUNCHER__=(.*)", _ps("-axwwE", "command="))
    return "\n".join(lines)


def project_roots(path: Path) -> set[Path]:
    """path's folder and the checkouts around it, from a submodule outwards to its
    repository or worktree. Stops there, so that a home directory under version
    control is not taken for everyone's project."""
    roots = {path.parent}
    for parent in path.parents:
        if parent in CFG.scan_roots:
            break
        if (parent / ".git").exists():
            roots.add(parent)
            if (parent / ".git").is_dir() or is_linked_worktree(parent):
                break
    return roots


def names_path(text: str, path: Path, *, from_home: bool = False) -> bool:
    """Whether text mentions path or anything under it, but not a longer name. With
    from_home also relative to the home directory, where cron and systemd start jobs.
    On macOS in any letter case, because a job works in any."""
    spellings = {re.escape(_fold(str(p))) for p in (path, _resolve(path))}
    if from_home:
        spellings |= {
            r"(?<![\w/.-])(?:\./)?" + re.escape(_fold(str(p.relative_to(home))))
            for p, home in ((path, HOME), (_resolve(path), _resolve(HOME)))
            if p != home and is_within(p, home)
        }
    folded = _fold(text)
    return any(re.search(spelling + r"(?![\w.-])", folded) for spelling in spellings)


def _garbled_by_ps(path: Path) -> bool:
    """Whether macOS ps may not print path as it is. It mangles what the system
    counts as unprintable, which includes emoji newer than its own tables."""
    return IS_MACOS and any(not c.isprintable() or c > "\uffff" for c in str(path))


def used_by(
    roots: set[Path], cwds: set[Path], scheduled: str, *, ignore_own_arguments: bool = False
) -> str:
    """Who uses one of these folders: "a process", "a scheduled job" or, if nobody,
    "". A process does if it works in the folder, has a file in it open or names it
    on its command line, which is read afresh on every call. Both sweeps decide by
    this, for the whole checkout: a program usually starts as a script or in a
    working directory, and reaches .venv or node_modules from there. `remove` is told
    the folders as arguments, so only it ignores its own. Raises OSError if that cannot
    be told for a folder."""
    if any(in_use(root, cwds) for root in roots):
        return "a process"
    if any(names_path(scheduled, root, from_home=True) for root in roots):
        return "a scheduled job"
    commands = process_commands(ignore_own_arguments=ignore_own_arguments)
    if any(names_path(commands, root) for root in roots):
        return "a process"
    for root in roots:
        if _garbled_by_ps(root) or _garbled_by_ps(_resolve(root)):
            raise OSError(f"{str(root)!r} cannot be recognised in the list of processes")
    return ""


def _artifact_is_stale(art: Path, now: float) -> bool:
    if not regenerable_evidence(art):
        return False
    if _in_idle_agent_worktree(art, now):
        return True
    if age_days(project_last_activity(art), now) < CFG.artifact_idle_days:
        return False
    if REGENERABLE[art.name]:
        repo_ts = tracked_repo_activity(art.parent)
        if repo_ts is not None and age_days(repo_ts, now) < CFG.artifact_idle_days:
            return False
    return True


def sweep_stale_artifacts(dry_run: bool) -> Result:
    """Delete regenerable build/tool output in projects idle for artifact_idle_days.
    Dependency dirs (.venv, node_modules, target, ...) inside a tracked part of a
    git repo are also kept while the repo itself has recent git activity, so an
    untouched package in an active monorepo keeps its install. Inside an idle
    agent worktree the shorter worktree_idle_days applies. An artifact whose
    project a process or a scheduled job uses is always kept, and so is every
    dependency dir while some scheduled job cannot be read."""
    res = Result("stale-artifacts")
    cwds = process_cwds()
    scheduled = scheduled_commands(res.failures)
    jobs_known = not res.failures
    now = time.time()
    unreadable: list[str] = []
    for art in find_regenerable(CFG.scan_roots, unreadable):
        try:
            if not _artifact_is_stale(art, now) or (REGENERABLE[art.name] and not jobs_known):
                res.skipped += 1
                continue
            user = used_by(project_roots(art), cwds, scheduled)
        except FileNotFoundError:
            continue
        except (OSError, subprocess.TimeoutExpired) as exc:
            res.skipped += 1
            res.notes.append(f"kept {art}: cannot inspect: {exc}")
            continue
        if user:
            res.skipped += 1
            if REGENERABLE[art.name]:
                res.notes.append(f"kept {art}: its project is used by {user}")
            continue
        if not dry_run:
            try:
                remove_tree(art)
            except FileNotFoundError:
                continue
            except OSError as exc:
                res.fail(f"cannot remove {art}: {exc}")
                continue
        res.take(art)
        if REGENERABLE[art.name]:
            res.notes.append(f"{'would remove' if dry_run else 'removed'} {art}")
    res.report_unreadable(unreadable)
    return res


# ---------------------------------------------------------------- sweep: caches


XCODE_DERIVED_DATA = HOME / "Library/Developer/Xcode/DerivedData"


def _dir_active_since(root: Path, cutoff: float) -> bool:
    if root.stat().st_mtime > cutoff:
        return True
    walk_failed = False

    def on_error(_: OSError) -> None:
        nonlocal walk_failed
        walk_failed = True

    for dirpath, dirnames, filenames in os.walk(root, onerror=on_error):
        if walk_failed:
            return True
        for name in (*dirnames, *filenames):
            try:
                if os.lstat(os.path.join(dirpath, name)).st_mtime > cutoff:
                    return True
            except FileNotFoundError:
                continue
            except OSError:
                return True
    return walk_failed


def sweep_xcode(dry_run: bool) -> Result:
    """Xcode DerivedData folders untouched for derived_data_idle_days (Xcode
    rebuilds them), and simulators whose runtime is no longer installed."""
    res = Result("xcode")
    now = time.time()
    cutoff = now - CFG.derived_data_idle_days * 86400
    if XCODE_DERIVED_DATA.is_dir():
        candidates = [
            d
            for d in sorted(XCODE_DERIVED_DATA.iterdir())
            if not d.is_symlink() and d.is_dir() and d.name != "ModuleCache.noindex"
        ]
        held = open_paths_under(XCODE_DERIVED_DATA, max_age=0) if candidates else set()
        for d in candidates:
            try:
                d_r = on_disk(d)
                active = any(is_within(p, d_r) for p in held) or _dir_active_since(d, cutoff)
            except FileNotFoundError:
                continue
            except OSError as exc:
                res.fail(f"{d}: {exc}")
                continue
            if active:
                res.skipped += 1
                continue
            if not dry_run:
                try:
                    remove_tree(d)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    res.fail(f"{d}: {exc}")
                    continue
            res.take(d)
    if have("xcrun") and Path("/Applications/Xcode.app").exists():
        if dry_run:
            res.notes.append("would run: xcrun simctl delete unavailable")
        else:
            r = run(["xcrun", "simctl", "delete", "unavailable"], check=False, timeout=600)
            if r.returncode != 0:
                res.fail(
                    f"simctl delete unavailable: exit {r.returncode}: {r.stderr.strip()[:200]}"
                )
    return res


def cache_over_cap(path: Path | None, cap_gib: float) -> bool:
    if path is None or not path.exists():
        return False
    try:
        r = run(["du", "-sk", str(path)], check=False, timeout=300)
    except subprocess.TimeoutExpired:
        return cap_gib > 0  # five minutes of files is far over any sensible cap
    size = r.stdout.split("\t", 1)[0]
    return size.isdigit() and int(size) * 1024 > cap_gib * GiB


def tool_output_path(cmd: list[str]) -> Path | None:
    if not have(cmd[0]):
        return None
    try:
        r = run(cmd, check=False, timeout=30)
    except subprocess.TimeoutExpired:
        return None
    out = r.stdout.strip()
    return Path(out) if r.returncode == 0 and out else None


def docker_up() -> bool:
    if not have("docker"):
        return False
    try:
        r = run(["docker", "info", "--format", "{{.ServerVersion}}"], check=False, timeout=15)
    except subprocess.TimeoutExpired:
        return False
    return r.returncode == 0


def sweep_caches(dry_run: bool) -> Result:
    res = Result("tool-caches")
    steps: list[tuple[str, list[str]]] = []
    if docker_up():
        steps += [
            (
                "docker build cache",
                [
                    "docker",
                    "builder",
                    "prune",
                    "-f",
                    "--filter",
                    f"until={CFG.docker_build_cache_until}",
                ],
            ),
            (
                "docker images",
                [
                    "docker",
                    "image",
                    "prune",
                    "-a",
                    "-f",
                    "--filter",
                    f"until={CFG.docker_image_until}",
                ],
            ),
        ]
    elif have("docker"):
        res.notes.append("docker is installed but not answering; its images were not pruned")
    if have("uv"):
        steps.append(("uv cache prune", ["uv", "cache", "prune"]))
    npm_cache = HOME / ".npm/_cacache"
    if have("npm") and cache_over_cap(npm_cache, CFG.npm_cache_cap_gib):
        steps.append(("npm cache", ["npm", "cache", "clean", "--force"]))
    if have("pnpm"):
        steps.append(("pnpm store", ["pnpm", "store", "prune"]))
    go_cache = tool_output_path(["go", "env", "GOCACHE"])
    if have("go") and go_cache is None:
        res.notes.append("`go env GOCACHE` failed; the Go build cache was not checked")
    if cache_over_cap(go_cache, CFG.go_cache_cap_gib):
        steps.append(("go build cache", ["go", "clean", "-cache"]))
    pip_dir = tool_output_path(["python3", "-m", "pip", "cache", "dir"])
    if cache_over_cap(pip_dir, CFG.pip_cache_cap_gib):
        steps.append(("pip cache", ["python3", "-m", "pip", "cache", "purge"]))
    if have("brew"):
        steps.append(("brew cleanup", ["brew", "cleanup", "--prune=30"]))
    for label, cmd in steps:
        if dry_run:
            res.notes.append(f"would run: {' '.join(cmd)}")
            continue
        # From HOME, never the inherited directory: launchd starts jobs in /, which
        # is read-only, and `pnpm store prune` probes for its store by writing there.
        try:
            r = run(cmd, check=False, timeout=1800, cwd=HOME, env={"UV_LOCK_TIMEOUT": "30"})
        except subprocess.TimeoutExpired:
            res.fail(f"{label}: timed out")
            continue
        tail = (r.stdout + r.stderr).strip().splitlines()
        last = f" - {tail[-1]}" if tail else ""
        if r.returncode != 0:
            res.fail(f"{label}: exit {r.returncode}{last}")
            continue
        res.notes.append(f"{label}: ok{last}")
        res.removed += 1
    return res


# ---------------------------------------------------------------- models


def hf_hub_dir() -> Path:
    home = _env_path("HF_HOME", HOME / ".cache/huggingface")
    return _env_path("HF_HUB_CACHE", home / "hub")


def ollama_dir() -> Path:
    return _env_path("OLLAMA_MODELS", HOME / ".ollama/models")


@dataclasses.dataclass(frozen=True)
class Model:
    store: str  # huggingface | ollama | lmstudio | llama.cpp
    name: str
    bytes: int
    last_used: float  # newest access or modification time of its weights
    path: Path
    remove: str


def _weigh(files: Iterable[Path]) -> tuple[int, float]:
    """Allocated bytes and newest access of files, following links to shared blobs
    and counting each inode once."""
    seen: dict[tuple[int, int], tuple[int, float]] = {}
    for f in files:
        with contextlib.suppress(OSError):
            st = f.stat()
            if stat.S_ISREG(st.st_mode):
                seen[(st.st_dev, st.st_ino)] = (st.st_blocks * 512, max(st.st_atime, st.st_mtime))
    return sum(b for b, _ in seen.values()), max((t for _, t in seen.values()), default=0.0)


def _tree_files(root: Path) -> Iterator[Path]:
    for folder, _, names in os.walk(root):
        yield from (Path(folder) / name for name in names)


def huggingface_models() -> Iterator[Model]:
    for repo in sorted(hf_hub_dir().glob("*s--*")):
        kind, _, rest = repo.name.partition("--")
        if kind not in {"models", "datasets", "spaces"} or not repo.is_dir():
            continue
        size, used = _weigh(_tree_files(repo))
        target = f"{kind[:-1]}/{rest.replace('--', '/')}"
        yield Model("huggingface", target, size, used, repo, f"hf cache rm {target}")


def ollama_models() -> Iterator[Model]:
    root = ollama_dir()
    manifests = root / "manifests"
    for manifest in sorted(p for p in _tree_files(manifests) if not p.name.startswith(".")):
        parts = manifest.relative_to(manifests).parts
        if len(parts) < 4:
            continue
        try:
            data = json.loads(manifest.read_text())
            digests = [layer["digest"] for layer in [data["config"], *data["layers"]]]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log(f"warning: cannot read Ollama manifest {manifest}: {exc}")
            continue
        size, used = _weigh(root / "blobs" / d.replace(":", "-") for d in digests)
        registry, *namespace, model, tag = parts
        prefix = [] if registry == "registry.ollama.ai" else [registry]
        prefix += [] if namespace == ["library"] else namespace
        name = "/".join([*prefix, f"{model}:{tag}"])
        yield Model("ollama", name, size, used, manifest, f"ollama rm {name}")


def folder_models() -> Iterator[Model]:
    """Stores that are plain files: LM Studio's <publisher>/<model>/ and llama.cpp."""
    for root in (HOME / ".lmstudio/models", HOME / ".cache/lm-studio/models"):
        for folder in sorted(p for p in root.glob("*/*") if p.is_dir()):
            size, used = _weigh(_tree_files(folder))
            name = str(folder.relative_to(root))
            yield Model("lmstudio", name, size, used, folder, "delete it in LM Studio > My Models")
    for root in (HOME / "Library/Caches/llama.cpp", HOME / ".cache/llama.cpp"):
        for weights in sorted(root.glob("*.gguf")):
            size, used = _weigh([weights])
            remove = f"rm {shlex.quote(str(weights))}"
            yield Model("llama.cpp", weights.name, size, used, weights, remove)


def cmd_models(args: argparse.Namespace) -> int:
    now = time.time()
    found = [*huggingface_models(), *ollama_models(), *folder_models()]
    matching = [m for m in found if age_days(m.last_used, now) >= args.idle_days]
    models = sorted(
        (m for m in matching if m.bytes >= args.min_mib * 1024**2), key=lambda m: -m.bytes
    )
    hidden = len(matching) - len(models)
    if args.json:
        emit_json(
            "models",
            hidden_below_min_size=hidden,
            models=[
                {
                    **dataclasses.asdict(m),
                    "last_used": dt.datetime.fromtimestamp(m.last_used).astimezone().isoformat(),
                    "idle_days": round(age_days(m.last_used, now), 2),
                }
                for m in models
            ],
        )
        return 0
    note = (
        f"; {hidden} below {args.min_mib:g} MiB hidden (--min-mib 0 shows them)" if hidden else ""
    )
    if not models:
        idle_note = f" idle >= {args.idle_days:g}d" if args.idle_days else ""
        print(f"0 local models{idle_note}{note}")
        return 0
    print(
        f"{len(models)} local models, {fmt(sum(m.bytes for m in models))} "
        f"(layers shared between models count once per model){note}"
    )
    print("store\tsize\tidle_days\tmodel\tremove")
    for m in models:
        idle = f"{age_days(m.last_used, now):.0f}"
        print(f"{m.store}\t{fmt(m.bytes)}\t{idle}\t{m.name}\t{m.remove}")
    print(
        "next: diskguard never deletes models, because a fine-tune may exist nowhere else; "
        "run the `remove` command of those you do not need"
    )
    return 0


def partial_downloads() -> Iterator[list[Path]]:
    """Leftovers of interrupted model downloads, as the files of one download each.
    Neither store ever loads one. Ollama keeps the data in sha256-X-partial and a
    small record per part in sha256-X-partial-N."""
    for part in hf_hub_dir().glob("*--*/blobs/*.incomplete"):
        yield [part]
    ollama: dict[str, list[Path]] = {}
    for part in sorted((ollama_dir() / "blobs").glob("sha256-*-partial*")):
        ollama.setdefault(part.name.partition("-partial")[0], []).append(part)
    yield from ollama.values()


def sweep_partial_downloads(dry_run: bool) -> Result:
    """Delete model downloads abandoned for partial_download_idle_days. The only
    loss is the chance to resume. A download counts as a whole: an active one keeps
    writing somewhere, but not to the parts it has finished."""
    res = Result("partial-downloads")
    now = time.time()
    for parts in partial_downloads():
        try:
            idle = age_days(max(p.lstat().st_mtime for p in parts), now)
            fresh = idle < CFG.partial_download_idle_days
            keep = fresh or any(open_paths_under(p) for p in parts)
        except FileNotFoundError:
            continue
        except OSError as exc:
            res.fail(f"{parts[0]}: {exc}")
            continue
        if keep:
            res.skipped += len(parts)
            continue
        for part in parts:
            try:
                if not dry_run:
                    part.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                res.fail(f"{part}: {exc}")
                continue
            res.take(part)
            res.notes.append(f"{'would remove' if dry_run else 'removed'} {part}")
    return res


# ---------------------------------------------------------------- running sweeps


SWEEPS = {
    "chrome": sweep_chrome_clones,
    "worktrees": sweep_agent_worktrees,
    "treehouse": sweep_treehouse,
    "artifacts": sweep_stale_artifacts,
    "partials": sweep_partial_downloads,
    "xcode": sweep_xcode,
    "caches": sweep_caches,
}
assert tuple(SWEEPS) == SWEEP_NAMES


@contextlib.contextmanager
def sweep_lock(name: str) -> Iterator[bool]:
    """Yield False if another process is already running this sweep. Locks are per
    sweep, so an hour-long full sweep never holds back the 5-minute Chrome one.
    If the lock file cannot be created the sweep still runs: a full disk is when
    it is needed most, and every sweep tolerates files vanishing under it."""
    path = CFG.state_dir / "locks" / f"{name}.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("w")
    except OSError as exc:
        log(f"  warning: cannot create {path}: {exc}; continuing without a lock")
        yield True
        return
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


@dataclasses.dataclass(frozen=True)
class SweepState:
    """Outcome of the latest real run of one sweep, kept in state_dir/last/."""

    finished: str
    failures: list[str]
    failing_runs: int  # consecutive runs with failures, this one included


def last_run(name: str) -> SweepState | None:
    """The latest recorded run, or None if there was none. A record that cannot be
    read is itself reported as a failure instead of passing for a clean slate."""
    path = CFG.state_dir / "last" / f"{name}.json"
    try:
        return SweepState(**json.loads(path.read_text()))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError) as exc:
        with contextlib.suppress(OSError):
            when = dt.datetime.fromtimestamp(path.stat().st_mtime).astimezone()
            return SweepState(when.isoformat(timespec="seconds"), [f"cannot read {path}: {exc}"], 1)
        return None


def _save_last_run(name: str, res: Result) -> None:
    before = last_run(name)
    streak = ((before.failing_runs if before else 0) + 1) if res.failures else 0
    path = CFG.state_dir / "last" / f"{name}.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = path.with_suffix(".new")
        state = SweepState(now_iso(), res.failures, streak)
        with fresh.open("w") as fh:
            fh.write(json.dumps(dataclasses.asdict(state)))
            fh.flush()
            os.fsync(fh.fileno())
        fresh.replace(path)
    except OSError as exc:  # a full disk must not stop the sweep that frees it
        log(f"  warning: cannot record the run of {name}: {exc}")


def run_sweep(name: str, dry_run: bool) -> Result:
    """Run one sweep. A crash becomes a failure, so it never stops the others."""
    with contextlib.nullcontext(True) if dry_run else sweep_lock(name) as acquired:
        if not acquired:
            return Result(name, notes=["already running in another process; skipped"])
        before = free_bytes()
        try:
            if not IS_MACOS:
                require_visible_processes()
            res = SWEEPS[name](dry_run)
        except Exception as exc:
            res = Result(name, failures=[f"{type(exc).__name__}: {exc}"])
        if dry_run:
            res.bytes = sum(b or 0 for b in measure(res.targets).values())
        else:
            res.bytes = max(0, free_bytes() - before)
            _save_last_run(name, res)
        return res


def history_path() -> Path:
    return CFG.state_dir / "history.jsonl"


def record_history(names: list[str], results: list[Result], before: int, after: int) -> None:
    """Append one line per run that did or failed something. The Chrome sweep runs
    288 times a day, so runs with nothing to say are left out."""
    if not any(res.removed or res.failures for res in results):
        return
    entry = {
        "finished": now_iso(),
        "free_before": before,
        "free_after": after,
        "sweeps": {
            name: {"removed": res.removed, "bytes": res.bytes, "failures": res.failures}
            for name, res in zip(names, results, strict=True)
        },
    }
    try:
        path = history_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as fh:
            fh.write(json.dumps(entry) + "\n")
        rotate(path)
    except OSError as exc:
        log(f"  warning: cannot record history: {exc}")


def read_history(days: float) -> list[dict[str, Any]]:
    """Recorded runs of the last days, oldest first. History is a convenience, so a
    line torn by a crash is skipped rather than fatal."""
    runs = []
    path = history_path()
    for file in (path.with_name(path.name + ".1"), path):
        with contextlib.suppress(FileNotFoundError):
            for line in file.read_text().splitlines():
                with contextlib.suppress(ValueError, KeyError, TypeError):
                    entry = json.loads(line)
                    finished = dt.datetime.fromisoformat(entry["finished"])
                    if age_days(finished.timestamp()) <= days:
                        runs.append(entry)
    return runs


def cmd_history(args: argparse.Namespace) -> int:
    runs = read_history(args.days)
    totals: dict[str, dict[str, Any]] = {}
    for entry in runs:
        for name, sweep in entry["sweeps"].items():
            row = totals.setdefault(name, {"runs": 0, "removed": 0, "bytes": 0, "failed_runs": 0})
            row["runs"] += 1
            row["removed"] += sweep["removed"]
            row["bytes"] += sweep["bytes"]
            row["failed_runs"] += bool(sweep["failures"])
            row["last"] = entry["finished"]
    if args.json:
        emit_json("history", days=args.days, sweeps=totals, runs=runs)
        return 0
    if not runs:
        print(f"0 sweeps removed or failed anything in the last {args.days:g} days")
        return 0
    freed = sum(row["bytes"] for row in totals.values())
    print(
        f"{len(runs)} runs in {args.days:g} days, about {fmt(freed)} reclaimed "
        "(free space gained while each sweep ran)"
    )
    print("sweep\truns\tremoved\treclaimed\tfailed_runs\tlast")
    for name, row in sorted(totals.items(), key=lambda kv: -kv[1]["bytes"]):
        print(
            f"{name}\t{row['runs']}\t{row['removed']}\t{fmt(row['bytes'])}\t"
            f"{row['failed_runs']}\t{row['last']}"
        )
    print("next: `diskguard doctor` explains failures; runs that had nothing to do are not listed")
    return 0


def log_result(res: Result, *, dry_run: bool, verbose: bool) -> None:
    verb = "would remove" if dry_run else "removed"
    size = f" ({fmt(res.bytes)} apparent)" if dry_run and res.targets else ""
    log(f"sweep {res.name}: {verb} {res.removed}{size}, skipped {res.skipped}")
    for failure in res.failures:
        log(f"  FAILED {failure}")
    shown = res.notes if verbose else res.notes[:8]
    for note in shown:
        log(f"  {note}")
    if len(res.notes) > len(shown):
        log(f"  ... {len(res.notes) - len(shown)} more (use --verbose)")


def describe_change(before: int, after: int) -> str:
    """Free space is shared: other processes write while a sweep runs, so a drop
    is reported as what it is and never as a negative amount reclaimed."""
    delta = after - before
    change = f"{fmt(delta)} reclaimed" if delta >= 0 else f"{fmt(-delta)} used by other processes"
    return f"free: {fmt(before)} -> {fmt(after)} ({change})"


def cmd_sweep(args: argparse.Namespace) -> int:
    if args.if_below is not None and free_bytes() >= args.if_below * GiB:
        log(f"sweep: {fmt(free_bytes())} free >= {args.if_below:g} GiB threshold; nothing to do")
        if args.json:
            free = free_bytes()
            emit_json(
                "sweep",
                dry_run=args.dry_run,
                free_bytes_before=free,
                free_bytes=free,
                sweeps={},
            )
        return 0
    only = args.only.split(",") if args.only else list(CFG.sweeps)
    unknown = [o for o in only if o not in SWEEPS]
    if unknown:
        print(
            f"error: unknown sweep(s): {', '.join(unknown)}; choose from {', '.join(SWEEPS)}",
            file=sys.stderr,
        )
        return 2
    before = free_bytes()
    results = []
    for name in only:
        res = run_sweep(name, args.dry_run)
        log_result(res, dry_run=args.dry_run, verbose=args.verbose)
        results.append(res)
    after = free_bytes()
    if args.dry_run:
        log(f"free: {fmt(after)} (dry run, nothing removed)")
    else:
        log(describe_change(before, after))
        record_history(only, results, before, after)
    if args.json:
        emit_json(
            "sweep",
            dry_run=args.dry_run,
            free_bytes_before=before,
            free_bytes=after,
            sweeps=dict(zip(only, results, strict=True)),
        )
    if not args.dry_run and not args.only and after < CFG.low_space_gib * GiB:
        notify("diskguard: low disk space", f"Only {fmt(after)} free after sweep.")
    if not args.dry_run:
        # Once, when a failure proves to be more than a passing one.
        stuck = [n for n in only if (state := last_run(n)) and state.failing_runs == 2]
        if stuck:
            notify("diskguard: sweeps keep failing", f"{', '.join(stuck)}. Run `diskguard doctor`.")
    return 1 if any(res.failures for res in results) else 0


# ---------------------------------------------------------------- archive / restore


@dataclasses.dataclass
class ArchiveRecord:
    path: str
    remote: str
    md5: str
    bytes: int
    source_bytes: int
    created: str
    host: str
    excludes: list[str]
    state: str = "archived"  # archived | restored


class ManifestError(Exception):
    pass


def read_manifest() -> list[ArchiveRecord]:
    """Every recorded archive. A damaged line is an error, not a skip: it may be
    the only local pointer to data that no longer exists on this machine."""
    if not CFG.manifest.exists():
        return []
    records = []
    for number, line in enumerate(CFG.manifest.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            records.append(ArchiveRecord(**json.loads(line)))
        except (ValueError, TypeError) as exc:
            raise ManifestError(
                f"{CFG.manifest} line {number} is damaged: {exc}\n"
                f"help: compare it with the copy at {CFG.remote_base}/_manifest.jsonl"
            ) from None
    return records


def append_manifest(rec: ArchiveRecord) -> None:
    CFG.state_dir.mkdir(parents=True, exist_ok=True)
    with CFG.manifest.open("a") as fh:
        fh.write(json.dumps(dataclasses.asdict(rec)) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    mirror_manifest()


MIRROR_BACKOFF_S = 1.0
RCLONE_NOT_FOUND = (3, 4)  # exit codes for a missing directory and a missing file


def _remote_manifest_lines(obj: str) -> list[str]:
    r = run(["rclone", "cat", obj], check=False, timeout=300)
    if r.returncode in RCLONE_NOT_FOUND:
        return []
    if r.returncode != 0:
        raise RuntimeError(f"cannot read {obj}: {r.stderr.strip()[-300:]}")
    return [line for line in r.stdout.splitlines() if line.strip()]


def mirror_manifest(attempts: int = 3) -> None:
    """Copy the manifest to the remote so it survives losing this machine. Lines that
    only the remote has are kept: a replacement machine with the same host name
    starts with an empty manifest, and must not erase the record of what the old
    one archived. Raises if every attempt fails, which stops the caller from
    deleting the local copy."""
    obj = f"{CFG.remote_base}/_manifest.jsonl"
    err = ""
    for attempt in range(attempts):
        try:
            local = [line for line in CFG.manifest.read_text().splitlines() if line.strip()]
            known = set(local)
            merged = [line for line in _remote_manifest_lines(obj) if line not in known] + local
            with tempfile.NamedTemporaryFile("w", suffix=".jsonl", encoding="utf-8") as fh:
                fh.write("\n".join(merged) + "\n")
                fh.flush()
                r = run(["rclone", "copyto", fh.name, obj], check=False, timeout=300)
            if r.returncode == 0:
                return
            err = r.stderr.strip()
        except RuntimeError as exc:
            err = str(exc)
        time.sleep(MIRROR_BACKOFF_S * 2**attempt)
    raise RuntimeError(f"manifest mirror to {CFG.remote} failed: {err[:300]}")


def _remote_name(path: Path) -> str:
    """Where path goes below the host folder, without the stamp and suffix."""
    rel = path.relative_to(HOME) if is_within(path, HOME) else Path("_root") / path.relative_to("/")
    return rel.as_posix()


def remote_object(path: Path, stamp: str) -> str:
    return f"{CFG.remote_base}/{_remote_name(path)}.{stamp}.tar.zst"


def remote_md5(obj: str) -> tuple[str, int]:
    r = run(["rclone", "lsjson", "--hash", "--hash-type", "md5", obj], timeout=300)
    items = json.loads(r.stdout)
    if len(items) != 1:
        raise RuntimeError(f"expected one remote object at {obj}, got {len(items)}")
    return items[0]["Hashes"]["md5"], int(items[0]["Size"])


CHUNK = 8 * 1024 * 1024


@dataclasses.dataclass(frozen=True)
class Pumped:
    md5: str
    size: int
    stderr: dict[str, str]  # per stage, keyed by program name
    entries: int = 0  # members tar reports having written, when archiving


@dataclasses.dataclass(frozen=True)
class StageResult:
    name: str
    role: str  # producer | consumer
    returncode: int
    stderr: str


class PumpError(RuntimeError):
    def __init__(self, stages: tuple[StageResult, ...], *, broken_pipe: bool) -> None:
        self.stages = stages
        self.broken_pipe = broken_pipe
        failures = [
            f"{s.name} exit {s.returncode}: {s.stderr.strip()[-500:]}"
            for s in stages
            if s.returncode != 0
        ]
        super().__init__("; ".join(failures))


def pump(
    producers: list[list[str]], consumers: list[list[str]], *, cwd: Path | None = None
) -> Pumped:
    """Run `producers` as one pipeline and `consumers` as another, copying the
    producers' output into the consumers through this process so every byte is
    MD5-hashed and counted exactly once. stderr goes to temp files (no pipe
    deadlock). Raises PumpError naming every stage that exited non-zero."""
    procs: list[tuple[str, str, subprocess.Popen[bytes], IO[bytes]]] = []
    with contextlib.ExitStack() as stack:

        def chain(
            cmds: list[list[str]], first_stdin: int | None, last_stdout: int | None, role: str
        ) -> tuple[subprocess.Popen[bytes], subprocess.Popen[bytes]]:
            first: subprocess.Popen[bytes] | None = None
            prev: subprocess.Popen[bytes] | None = None
            for i, cmd in enumerate(cmds):
                stdin = first_stdin if prev is None else prev.stdout
                stdout = last_stdout if i == len(cmds) - 1 else subprocess.PIPE
                err = stack.enter_context(tempfile.TemporaryFile())
                proc = subprocess.Popen(cmd, stdin=stdin, stdout=stdout, stderr=err, cwd=cwd)
                procs.append((cmd[0], role, proc, err))
                if prev is not None and prev.stdout is not None:
                    prev.stdout.close()  # the child owns it now; lets SIGPIPE propagate
                first = first or proc
                prev = proc
            assert first is not None and prev is not None
            return first, prev

        md5 = hashlib.md5()
        size = 0
        broken_pipe = False
        try:
            _, src = chain(producers, None, subprocess.PIPE, "producer")
            sink, _ = chain(consumers, subprocess.PIPE, None, "consumer")
            assert src.stdout is not None and sink.stdin is not None
            # A dead consumer surfaces as BrokenPipeError (on write or on close);
            # its exit code and stderr are reported below, which says more.
            with src.stdout:
                try:
                    with sink.stdin:
                        while chunk := src.stdout.read(CHUNK):
                            md5.update(chunk)
                            size += len(chunk)
                            sink.stdin.write(chunk)
                except BrokenPipeError:
                    broken_pipe = True
        except BaseException:
            for _, _, proc, _ in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            raise
        results: list[StageResult] = []
        stderr: dict[str, str] = {}
        for name, role, proc, err in procs:
            proc.wait()
            err.seek(0)
            text = err.read().decode(errors="replace")
            stderr[name] = text
            results.append(StageResult(name, role, proc.returncode, text))
        if any(s.returncode != 0 for s in results):
            raise PumpError(tuple(results), broken_pipe=broken_pipe)
        return Pumped(md5.hexdigest(), size, stderr)


@dataclasses.dataclass
class TreeScan:
    entries: list[str]  # paths relative to the archived path's parent, tar order
    excluded: list[str]  # regenerable subtrees left out (same relative form)
    bytes: int
    fingerprint: dict[str, tuple[int, int, int, int, int]]  # entry -> mode, ino, size, mtime, ctime
    problems: list[str]  # reasons the path must not be archived-and-deleted


def scan_tree(path: Path, *, include_regenerable: bool) -> TreeScan:
    """Walk `path` and decide exactly which entries go into the archive.
    Regenerable dirs are excluded only with the same evidence the sweep needs,
    so a data directory that happens to be called `target` is archived."""
    parent = path.parent
    scan = TreeScan([], [], 0, {}, [])

    def add(p: Path, st: os.stat_result) -> None:
        rel = str(p.relative_to(parent))
        scan.entries.append(rel)
        scan.bytes += st.st_blocks * 512
        scan.fingerprint[rel] = (
            st.st_mode,
            st.st_ino,
            st.st_size,
            st.st_mtime_ns,
            st.st_ctime_ns,
        )

    try:
        root_st = path.lstat()
    except OSError as exc:
        scan.problems.append(f"cannot stat {path}: {exc}")
        return scan
    add(path, root_st)
    if not stat.S_ISDIR(root_st.st_mode):
        return scan

    def on_walk_error(exc: OSError) -> None:
        scan.problems.append(f"cannot read {exc.filename or path}: {exc}")

    root_resolved = _resolve(path)
    for dirpath, dirnames, filenames in os.walk(path, onerror=on_walk_error):
        here = Path(dirpath)
        git_entry = here / ".git"
        if not git_entry.is_symlink() and git_entry.is_file():
            gitdir = _gitfile_gitdir(git_entry)
            if gitdir is None or not is_within(gitdir, root_resolved):
                scan.problems.append(f"{here} is a linked git worktree; use `git worktree remove`")
        elif not git_entry.is_symlink() and git_entry.is_dir() and has_worktrees(here):
            scan.problems.append(f"{here} has linked worktrees that depend on its .git")
        keep = []
        for d in sorted(dirnames):
            full = here / d
            try:
                st = full.lstat()
            except OSError as exc:
                scan.problems.append(f"cannot stat {full}: {exc}")
                continue
            if stat.S_ISLNK(st.st_mode):
                add(full, st)  # archived as a link, never followed
                continue
            if not include_regenerable and d in REGENERABLE and regenerable_evidence(full):
                scan.excluded.append(str(full.relative_to(parent)))
                continue
            add(full, st)
            keep.append(d)
        dirnames[:] = keep
        for f in sorted(filenames):
            full = here / f
            try:
                st = full.lstat()
            except OSError as exc:
                scan.problems.append(f"cannot stat {full}: {exc}")
                continue
            if stat.S_ISSOCK(st.st_mode):
                continue  # tar cannot archive sockets; they hold no data
            add(full, st)
    return scan


@functools.cache
def _tar_flavor(executable: str) -> str:
    version = run([executable, "--version"], check=False, timeout=30).stdout
    for name, flavor in (("bsdtar", "bsd"), ("GNU tar", "gnu")):
        if name in version:
            return flavor
    raise RuntimeError(f"{executable} is neither bsdtar nor GNU tar; install one of them")


def tar_flavor() -> str:
    """bsd or gnu. Asked, not assumed: Homebrew can put GNU tar first on a Mac's
    PATH, and there -n means --seek instead of "do not recurse"."""
    return _tar_flavor(shutil.which("tar") or "tar")


def stream_archive(path: Path, obj: str, entries: list[str]) -> Pumped:
    """tar (exact entry list, no recursion) | zstd | (md5 + count) | rclone rcat."""
    zstd_cmd = ["zstd", "-q", "-T0", "-3", "--long=27", "-c"]
    rcat_cmd = ["rclone", "rcat", "--drive-chunk-size", "256M", obj]
    with (
        tempfile.NamedTemporaryFile("wb", suffix=".lst") as lst,
        tempfile.NamedTemporaryFile("rb", suffix=".idx") as index,
    ):
        lst.write(b"".join(os.fsencode(e) + b"\0" for e in entries))
        lst.flush()
        source = ["-C", str(path.parent)]
        if tar_flavor() == "bsd":
            tar_cmd = ["tar", *source, "-n", "--null", "-T", lst.name, "-cvf", "-"]
            pumped = pump([tar_cmd, zstd_cmd], [rcat_cmd])
            return dataclasses.replace(pumped, entries=tar_added(pumped.stderr["tar"]))
        # GNU tar prints bare names to stderr, where they cannot be told from its
        # messages; the index file holds the names alone, one escaped line each.
        tar_cmd = ["tar", *source, "--xattrs", "--no-recursion", "--null", "-T", lst.name]
        tar_cmd += [f"--index-file={index.name}", "-cvf", "-"]
        pumped = pump([tar_cmd, zstd_cmd], [rcat_cmd])
        return dataclasses.replace(pumped, entries=sum(1 for _ in index))


def extract_command(folder: Path) -> list[str]:
    """tar reading an archive from stdin, with --ignore-zeros to the end of the input:
    bsdtar would stop at the end mark, and zstd die of SIGPIPE writing the padding."""
    xattrs = ["--xattrs"] if tar_flavor() == "gnu" else []
    return ["tar", "-C", str(folder), *xattrs, "--ignore-zeros", "-xpf", "-"]


UPLOAD_ATTEMPTS = 4
UPLOAD_BACKOFF_S = 30.0


def _producer_pipe_death(stage: StageResult, broken_pipe: bool) -> bool:
    if stage.returncode == 0:
        return True
    if stage.returncode == -signal.SIGPIPE:
        return True
    if not broken_pipe:
        return False
    err = stage.stderr.lower()
    if "broken pipe" in err or "write error" in err:
        return True
    return stage.name == "zstd" and not err.strip()


def _is_retryable_upload_error(exc: PumpError) -> bool:
    consumers = [s for s in exc.stages if s.role == "consumer"]
    if not any(s.returncode != 0 for s in consumers):
        return False
    producers = [s for s in exc.stages if s.role == "producer"]
    return all(_producer_pipe_death(s, exc.broken_pipe) for s in producers)


def upload_with_retry(path: Path, obj: str, entries: list[str]) -> Pumped:
    """Retry the whole stream when only the upload stage failed (rate limits,
    dropped connections). A tar or zstd failure is a local problem and is raised
    at once. Any partial remote object is removed before the next attempt."""
    for attempt in range(1, UPLOAD_ATTEMPTS + 1):
        try:
            return stream_archive(path, obj, entries)
        except PumpError as exc:
            # obj carries this run's timestamp, so it can only be our own partial upload.
            run(["rclone", "deletefile", obj], check=False, timeout=300)
            if not _is_retryable_upload_error(exc) or attempt == UPLOAD_ATTEMPTS:
                raise
            wait = UPLOAD_BACKOFF_S * 2 ** (attempt - 1)
            log(
                f"archive: upload attempt {attempt} failed ({str(exc).splitlines()[0][:120]}); "
                f"retrying in {wait}s"
            )
            time.sleep(wait)
    raise AssertionError("unreachable")


def tar_added(stderr: str) -> int:
    """Entries bsdtar reports as added in -v mode ("a <path>" lines)."""
    return sum(1 for line in stderr.splitlines() if line.startswith("a "))


def canonical(path: Path) -> Path:
    """Absolute path with symlinks resolved in the parents but not the last part,
    so archiving a symlink archives the link itself."""
    path = path.expanduser().absolute()
    return path.parent.resolve() / path.name


def archive_one(path: Path, *, keep: bool, dry_run: bool, include_regenerable: bool) -> bool:
    path = canonical(path)
    if not path.exists() and not path.is_symlink():
        log(f"archive: {path} does not exist")
        return False
    if path in (HOME, Path("/")) or not is_within(path, HOME):
        log(f"archive: refusing {path}; only paths inside {HOME} are allowed")
        return False
    if not include_regenerable and is_regenerable_dir(path):
        log(
            f"archive: {path} is regenerable output; delete it instead, or pass "
            "--include-regenerable"
        )
        return False
    if in_use(path, process_cwds()):
        log(f"archive: {path} is in use by a running process; skipped")
        return False
    scan = scan_tree(path, include_regenerable=include_regenerable)
    if scan.problems:
        for problem in scan.problems[:5]:
            log(f"archive: refusing {path}: {problem}")
        return False
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    host = CFG.host  # once: the machine may be renamed before a long upload ends
    obj = remote_object(path, stamp)
    summary = (
        f"{len(scan.entries)} entries, {fmt(scan.bytes)}, "
        f"{len(scan.excluded)} regenerable dirs excluded"
    )
    if dry_run:
        log(f"archive (dry run): {path} ({summary}) -> {obj}")
        return True
    log(f"archive: {path} ({summary}) -> {obj}")
    t0 = time.time()
    pumped = upload_with_retry(path, obj, scan.entries)
    added = pumped.entries
    server_md5, server_size = remote_md5(obj)
    if (server_md5, server_size) != (pumped.md5, pumped.size) or added != len(scan.entries):
        log(
            f"archive: VERIFY FAILED {path}: md5 local {pumped.md5}/{pumped.size} remote "
            f"{server_md5}/{server_size}, tar entries {added}/{len(scan.entries)}; local kept"
        )
        run(["rclone", "deletefile", obj], check=False, timeout=300)
        return False
    append_manifest(
        ArchiveRecord(
            path=str(path),
            remote=obj,
            md5=pumped.md5,
            bytes=pumped.size,
            source_bytes=scan.bytes,
            created=stamp,
            host=host,
            excludes=scan.excluded,
        )
    )
    log(
        f"archive: verified md5 {pumped.md5}, {added} entries ({fmt(pumped.size)} compressed, "
        f"{fmt(pumped.size / max(time.time() - t0, 1e-3))}/s)"
    )
    if keep:
        return True
    # Anything written since tar started may be missing from (or torn in) the archive.
    after = scan_tree(path, include_regenerable=include_regenerable)
    if after.problems or after.fingerprint != scan.fingerprint or after.entries != scan.entries:
        log(
            f"archive: {path} changed during upload; archive kept on Drive, local NOT deleted "
            "(re-run to archive the new state)"
        )
        return False
    if in_use(path, process_cwds()):
        log(f"archive: {path} came into use during upload; local NOT deleted")
        return False
    try:
        remove_tree(path)
    except OSError as exc:
        log(f"archive: archived and recorded OK, but local delete is INCOMPLETE: {exc}")
        return False
    log(f"archive: deleted local {path}")
    return True


def cmd_archive(args: argparse.Namespace) -> int:
    if not args.dry_run:
        preflight_remote()
    failed = 0
    for raw in args.paths:
        try:
            ok = archive_one(
                Path(raw),
                keep=args.keep,
                dry_run=args.dry_run,
                include_regenerable=args.include_regenerable,
            )
        except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            log(f"archive: FAILED {raw}: {exc}; local copy kept")
            ok = False
        failed += not ok
    if len(args.paths) > 1:
        log(f"archive: {len(args.paths) - failed}/{len(args.paths)} succeeded")
    return 1 if failed else 0


def preflight_remote() -> None:
    missing = [t for t in ("rclone", "zstd", "tar") if not have(t)]
    if missing:
        installer = "brew install" if IS_MACOS else "sudo apt install"
        sys.exit(f"error: missing tools: {', '.join(missing)} ({installer} {' '.join(missing)})")
    r = run(["rclone", "about", f"{CFG.remote}:", "--json"], check=False, timeout=60)
    if r.returncode != 0:
        sys.exit(
            f"error: rclone remote '{CFG.remote}' unusable: {r.stderr.strip()}\n"
            f"help: run `rclone config create {CFG.remote} drive scope=drive` and sign in "
            f"with the account that holds the storage plan"
        )


def _place(staged: Path, dest: Path) -> None:
    """Move staged to dest on the same volume. Moving a directory to a new parent
    needs write permission on the directory itself, which a restored one may lack."""
    if dest.exists() or dest.is_symlink():
        raise RuntimeError(f"{dest} appeared during the restore")
    st = staged.lstat()
    read_only = stat.S_ISDIR(st.st_mode) and not st.st_mode & stat.S_IWUSR
    if read_only:
        staged.chmod(stat.S_IMODE(st.st_mode) | stat.S_IWUSR)
    staged.rename(dest)
    if read_only:
        dest.chmod(stat.S_IMODE(st.st_mode))


def restore_archive(rec: ArchiveRecord, dest: Path) -> None:
    """Extract into a staging folder beside dest and move the result into place only
    once every byte matched the recorded MD5, so dest is never partial or corrupt."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".diskguard-restore-", dir=dest.parent))
    try:
        got = pump(
            [["rclone", "cat", rec.remote]],
            [["zstd", "-q", "-d", "--long=27", "-c"], extract_command(staging)],
        )
        if got.md5 != rec.md5:
            raise RuntimeError(f"md5 {got.md5} != recorded {rec.md5}")
        staged = staging / Path(rec.path).name
        if not staged.exists() and not staged.is_symlink():
            raise RuntimeError(f"the archive does not contain {staged.name}")
        _place(staged, dest)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        if staging.exists():
            log(f"restore: could not remove the partial copy at {staging}; delete it by hand")


def cmd_restore(args: argparse.Namespace) -> int:
    target = canonical(Path(args.path))
    recs = [r for r in read_manifest() if Path(r.path) == target and r.state == "archived"]
    if not recs:
        print(f"error: no archive recorded for {target}; see `diskguard archives`", file=sys.stderr)
        return 2
    rec = max(recs, key=lambda r: r.created)
    dest_parent = Path(args.to).expanduser().resolve() if args.to else target.parent
    dest = dest_parent / target.name
    if dest.exists() or dest.is_symlink():
        print(f"error: {dest} exists; move it away or pass --to", file=sys.stderr)
        return 2
    volume = next(p for p in (dest_parent, *dest_parent.parents) if p.exists())
    if free_bytes(volume) < rec.source_bytes:
        print(
            f"error: {dest} needs {fmt(rec.source_bytes)} but {volume} has "
            f"{fmt(free_bytes(volume))} free; free some space or pass --to another disk",
            file=sys.stderr,
        )
        return 1
    log(f"restore: {rec.remote} -> {dest}")
    try:
        restore_archive(rec, dest)
    except (RuntimeError, OSError) as exc:
        log(f"restore: FAILED {exc}; nothing was written to {dest}")
        return 1
    log(f"restore: ok, md5 verified {rec.md5}")
    if rec.excludes:
        log(
            f"restore: regenerate excluded dirs if needed ({', '.join(rec.excludes[:4])}"
            f"{', ...' if len(rec.excludes) > 4 else ''}) e.g. `uv sync`, `npm ci`"
        )
    return 0


def archive_folder(rec: ArchiveRecord) -> str:
    """The host folder on the remote that holds rec. The config may name another remote
    or remote_root by now; that is only where new archives go. Other folders can have the
    host's name too, so what follows must be the archived path, best below this home."""
    parts = rec.remote.removesuffix(f".{rec.created}.tar.zst").split("/")
    splits = [
        ("/".join(parts[:i]), "/".join(parts[i:]))
        for i in range(1, len(parts))
        if parts[i - 1] == rec.host
    ]
    if not splits:  # recorded under another host name than the one it was uploaded to
        return rec.remote.rpartition("/")[0] or rec.remote
    own = _remote_name(Path(rec.path))
    return max(splits, key=lambda s: (s[1] == own, rec.path.endswith(f"/{s[1]}")))[0]


def archives_by_folder(recs: list[ArchiveRecord]) -> dict[str, list[ArchiveRecord]]:
    folders: dict[str, list[ArchiveRecord]] = {}
    for rec in recs:
        folders.setdefault(archive_folder(rec), []).append(rec)
    return folders


def verify_archives(recs: list[ArchiveRecord]) -> list[tuple[ArchiveRecord, str]]:
    """Compare every record with what the remote holds now, using its server-side
    checksums (one listing per host folder, no downloads). Returns the problems."""
    problems = []
    for base, group in archives_by_folder(recs).items():
        r = run(
            ["rclone", "lsjson", "-R", "--files-only", "--hash", "--hash-type", "md5", base],
            check=False,
            timeout=1800,
        )
        if r.returncode != 0 and r.returncode not in RCLONE_NOT_FOUND:
            raise RuntimeError(f"cannot list {base}: {r.stderr.strip()[-300:]}")
        held = {
            f"{base}/{i['Path']}": (i.get("Hashes", {}).get("md5"), i["Size"])
            for i in (json.loads(r.stdout) if r.returncode == 0 else [])
        }
        for rec in group:
            if rec.remote not in held:
                problems.append((rec, "missing"))
            elif held[rec.remote] != (rec.md5, rec.bytes):
                problems.append((rec, "checksum or size differs"))
    return problems


def cmd_archives(args: argparse.Namespace) -> int:
    recs = sorted(read_manifest(), key=lambda r: r.created)
    problems: list[tuple[ArchiveRecord, str]] | None = None
    if args.verify and recs:
        if not have("rclone"):
            raise RuntimeError("--verify needs rclone (https://rclone.org/install)")
        try:
            problems = verify_archives(recs)
        except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"could not verify: {exc}") from exc
    if args.json:
        emit_json(
            "archives",
            archives=recs,
            **(
                {}
                if problems is None
                else {"problems": [{"remote": r.remote, "problem": p} for r, p in problems]}
            ),
        )
        return 1 if problems else 0
    if not recs:
        print("0 archives recorded")
        return 0
    print(
        f"{len(recs)} archives, {fmt(sum(r.bytes for r in recs))} "
        f"on {', '.join(archives_by_folder(recs))} "
        f"(from {fmt(sum(r.source_bytes for r in recs))} local)"
    )
    if problems is not None:
        print(f"verified {len(recs) - len(problems)}/{len(recs)} against the remote's MD5")
        for rec, problem in problems:
            print(f"PROBLEM\t{problem}\t{rec.remote}")
        return 1 if problems else 0
    print("path\tsize\tcreated")
    for r in recs:
        print(f"{tilde(r.path)}\t{fmt(r.bytes)}\t{r.created}")
    print("next: `diskguard restore <path>`, or `diskguard archives --verify` to check them all")
    return 0


# ---------------------------------------------------------------- candidates


def last_used(path: Path) -> float:
    """Spotlight last-used date if known, else mtime. Linux has no Spotlight, but
    its default relatime mounts refresh the access time at least daily."""
    if not IS_MACOS:
        st = path.lstat()
        return max(st.st_atime, st.st_mtime)
    try:
        r = run(
            ["mdls", "-raw", "-name", "kMDItemLastUsedDate", str(path)], check=False, timeout=30
        )
    except subprocess.TimeoutExpired:
        return path.lstat().st_mtime
    raw = r.stdout.strip()
    if r.returncode == 0 and raw and raw != "(null)":
        try:
            return dt.datetime.strptime(raw, "%Y-%m-%d %H:%M:%S %z").timestamp()
        except ValueError:
            pass
    return path.lstat().st_mtime


def repo_last_activity(repo: Path) -> float:
    """Newest of HEAD and the reflog (commits, checkouts, pulls)."""
    stamps = [0.0]
    for rel in (".git/HEAD", ".git/logs/HEAD"):
        with contextlib.suppress(FileNotFoundError):
            stamps.append((repo / rel).stat().st_mtime)
    return max(stamps)


def has_file_newer_than(root: Path, cutoff: float) -> bool:
    """True if any real file under root (not .git, regenerable dirs or Finder
    metadata) was modified after cutoff. Directory mtimes are ignored because
    bulk tooling touches them without any real work happening."""
    unreadable: list[OSError] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=unreadable.append):
        if unreadable:
            return True  # what cannot be read cannot be called cold
        here = Path(dirpath)
        dirnames[:] = [
            d for d in dirnames if d not in NEVER_DESCEND and not is_regenerable_dir(here / d)
        ]
        for f in filenames:
            if f == ".DS_Store":
                continue
            with contextlib.suppress(OSError):
                if os.lstat(os.path.join(dirpath, f)).st_mtime > cutoff:
                    return True
    return bool(unreadable)


def has_worktrees(repo: Path) -> bool:
    """Whether linked worktrees depend on repo's .git. Read from git's own registry
    folder, so it also holds for a repository that git refuses to open. Raises if
    the registry cannot be read."""
    try:
        with os.scandir(repo / ".git/worktrees") as registry:
            return any(registry)
    except (FileNotFoundError, NotADirectoryError):
        return False


def cold_candidates(
    repo_days: float, download_days: float, res: Result
) -> list[tuple[Path, float, str]]:
    """Paths worth archiving. Folders that cannot be read go to res."""
    now = time.time()
    out: list[tuple[Path, float, str]] = []
    unreadable: list[str] = []
    for repo in iter_repos(CFG.scan_roots, unreadable):
        try:
            if has_worktrees(repo):
                continue
            idle = age_days(repo_last_activity(repo), now)
        except OSError:
            unreadable.append(str(repo))
            continue
        if idle >= repo_days and not has_file_newer_than(repo, now - repo_days * 86400):
            out.append((repo, idle, "repo"))
    res.report_unreadable(unreadable)
    downloads = HOME / "Downloads"
    if downloads.is_dir():
        for item in sorted(downloads.iterdir()):
            if item.name.startswith("."):
                continue
            try:
                idle = age_days(last_used(item), now)
            except OSError:
                continue
            if idle >= download_days:
                out.append((item, idle, "download"))
    return out


def cmd_candidates(args: argparse.Namespace) -> int:
    res = Result("candidates")
    cands = cold_candidates(args.repo_days, args.download_days, res)
    code = 1 if res.failures else 0
    if args.json:
        emit_json(
            "candidates",
            errors=res.failures,
            notes=res.notes,
            candidates=[
                {"kind": kind, "path": path, "idle_days": round(idle, 1)}
                for path, idle, kind in cands
            ],
        )
        return code
    res.print_problems()
    if not cands:
        print("0 cold candidates")
        return code
    print(
        f"{len(cands)} cold candidates (repos idle >= {args.repo_days:g}d, "
        f"downloads unused >= {args.download_days:g}d)"
    )
    print("kind\tidle_days\tpath")
    for path, idle, kind in cands:
        print(f"{kind}\t{idle:.0f}\t{path}")
    print("next: `diskguard archive <path>...` (add --dry-run to preview)")
    return code


# ---------------------------------------------------------------- status


@dataclasses.dataclass(frozen=True)
class Spot:
    category: str  # ai | dev-cache | vm | user
    label: str
    path: Path
    hint: str


def claude_cleanup_days() -> str:
    try:
        data = json.loads((HOME / ".claude/settings.json").read_text())
    except (OSError, ValueError):
        return "30 (default)"
    value = data.get("cleanupPeriodDays")
    return str(value) if value is not None else "30 (default)"


def known_spots() -> list[Spot]:
    """Well-known places where space accumulates on a developer machine, each with
    the safe way to reclaim it. Only existing paths are reported."""
    lib = HOME / "Library"
    share = HOME / ".local/share"
    cache = HOME / ".cache"
    caches = lib / "Caches" if IS_MACOS else cache  # where well-behaved tools keep caches
    app_data = lib / "Application Support" if IS_MACOS else HOME / ".config"
    transcripts = f"Claude Code deletes these after cleanupPeriodDays={claude_cleanup_days()}"
    ai = [
        ("Claude Code transcripts", HOME / ".claude/projects", transcripts),
        (
            "Claude Code file history",
            HOME / ".claude/file-history",
            "checkpoints for /rewind; pruned with transcripts",
        ),
        ("Codex sessions", HOME / ".codex/sessions", "old sessions are safe to archive"),
        (
            "Gemini CLI temp and chats",
            HOME / ".gemini/tmp",
            "per-project chats/checkpoints; archive old project dirs",
        ),
        ("Copilot CLI sessions", HOME / ".copilot/session-state", "past sessions"),
        ("opencode data", share / "opencode", "sessions and snapshots; `opencode session list`"),
        ("Cursor data", app_data / "Cursor", "chats and workspace state; clear in-app"),
        ("Ollama models", ollama_dir(), "`diskguard models`; `ollama rm <model>`"),
        ("Hugging Face cache", hf_hub_dir().parent, "`diskguard models`; `hf cache rm <repo>`"),
        ("LM Studio models", HOME / ".lmstudio/models", "remove unused models in-app"),
        ("llama.cpp models", caches / "llama.cpp", "`diskguard models`"),
        ("PyTorch hub", cache / "torch", "downloaded checkpoints; safe to delete when idle"),
        ("Weights & Biases cache", caches / "wandb", "`wandb artifact cache cleanup 10GB`"),
        (
            "treehouse worktree pools",
            HOME / ".treehouse",
            "`diskguard sweep --only treehouse`",
        ),
        (
            "no-mistakes run worktrees",
            HOME / ".no-mistakes/worktrees",
            "managed by the no-mistakes daemon",
        ),
        ("Puppeteer browsers", cache / "puppeteer", "old browser versions accumulate"),
        (
            "Playwright browsers",
            caches / "ms-playwright",
            "`npx playwright uninstall` drops unused versions",
        ),
    ]
    dev = [
        ("uv cache", cache / "uv", "`uv cache prune` (sweep caches)"),
        ("npm cache", HOME / ".npm", "`npm cache clean --force` above cap"),
        ("pnpm store", (lib if IS_MACOS else share) / "pnpm", "`pnpm store prune` (sweep caches)"),
        ("Bun cache", HOME / ".bun/install/cache", "`bun pm cache rm`"),
        ("pip cache", caches / "pip", "`pip cache purge` above cap"),
        ("Poetry cache", caches / "pypoetry", "`poetry cache clear --all .`"),
        ("pre-commit environments", cache / "pre-commit", "`pre-commit gc`"),
        ("Go build cache", caches / "go-build", "`go clean -cache` above cap"),
        ("Cargo registry", HOME / ".cargo/registry", "`cargo cache -a` (cargo-cache)"),
        ("Gradle caches", HOME / ".gradle/caches", "safe to delete when idle"),
        *(
            ("conda packages", HOME / name / "pkgs", "`conda clean --all`")
            for name in ("miniconda3", "anaconda3", "miniforge3")
        ),
    ]
    user = [
        ("Downloads", HOME / "Downloads", "`diskguard candidates` lists cold items"),
        ("Trash", HOME / ".Trash" if IS_MACOS else share / "Trash", "empty Trash"),
    ]
    vm = [
        ("Colima", HOME / ".colima", "`colima delete` unused profiles"),
        ("Lima", HOME / ".lima", "`limactl delete` unused instances"),
    ]
    if IS_MACOS:
        dev += [
            ("Homebrew cache", caches / "Homebrew", "`brew cleanup --prune=30`"),
            ("Xcode DerivedData", XCODE_DERIVED_DATA, "`diskguard sweep --only xcode`"),
            (
                "iOS simulators",
                lib / "Developer/CoreSimulator",
                "`xcrun simctl delete unavailable`",
            ),
        ]
        vm += [
            (
                "OrbStack",
                lib / "Group Containers/HUAQ24HBR6.dev.orbstack",
                "`docker system df`; sweep caches prunes old images and build cache",
            ),
            (
                "Docker Desktop",
                lib / "Containers/com.docker.docker",
                "if unused, uninstall; else `docker system prune`",
            ),
            ("Tart VMs and images", HOME / ".tart", "`tart list`, `tart prune`"),
            ("UTM", lib / "Containers/com.utmapp.UTM", "remove unused VMs in-app"),
            ("Parallels", HOME / "Parallels", "remove unused VMs in-app"),
        ]
        user += [
            ("Movies", HOME / "Movies", "`diskguard archive`"),
            (
                "WhatsApp media",
                lib / "Group Containers/group.net.whatsapp.WhatsApp.shared",
                "WhatsApp > Settings > Storage",
            ),
        ]
    else:
        docker = "`docker system df`; sweep caches prunes old images and build cache"
        vm += [
            ("Docker (system)", Path("/var/lib/docker"), docker),
            ("Docker (rootless)", share / "docker", docker),
            ("Podman", share / "containers", "`podman system prune`"),
        ]
    groups = {"ai": ai, "dev-cache": dev, "vm": vm, "user": user}
    return [Spot(category, *spot) for category, spots in groups.items() for spot in spots]


def worktree_spots(res: Result) -> list[tuple[Spot, tuple[Path, ...]]]:
    """The folders that hold worktrees, each with the worktrees to measure: the folder
    itself may hold much more."""
    linked = list(linked_worktrees(res))
    kinds = [
        (True, "agent worktrees", "`diskguard worktrees` says what keeps each"),
        (False, "worktrees", "`diskguard remove --dry-run {}` lists the finished ones"),
    ]
    return [
        (
            Spot(
                "ai",
                f"{label} of {tilde(f.repo)} ({len(f.paths)})",
                f.folder,
                hint.format(shlex.quote(str(f.folder))),
            ),
            f.paths,
        )
        for agent, label, hint in kinds
        for f in worktree_folders(res, linked, agent=agent)
    ]


def _combined(sizes: list[tuple[int | None, str]]) -> tuple[int | None, str]:
    """The total of several _du_measure results; the reason says how many are missing."""
    known = [b for b, _ in sizes if b is not None]
    reasons = [reason for b, reason in sizes if b is None]
    if reasons and len(sizes) > 1:
        return (sum(known) if known else None), f"{len(reasons)} of {len(sizes)}: {reasons[0]}"
    return (None, reasons[0]) if reasons else (sum(known), "")


def cmd_report(args: argparse.Namespace) -> int:
    res = Result("report")
    held: list[tuple[Spot, tuple[Path, ...]]] = [
        (s, (s.path,))
        for s in known_spots()
        if args.category in (None, s.category) and s.path.exists()
    ]
    if args.category in (None, "ai"):
        held += worktree_spots(res)
    # Every path on its own, so that a folder of many worktrees is sized in parallel.
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        sizing = [
            (s, [pool.submit(_du_measure, p, timeout=args.timeout) for p in paths])
            for s, paths in held
        ]
        rows = [(s, *_combined([job.result() for job in jobs])) for s, jobs in sizing]
    rows.sort(key=lambda r: -(r[1] or 0))
    rows = [r for r in rows if (r[1] or 0) >= args.min_mib * 1024**2 or r[2]]
    clones = (
        sum(len(list(r.glob("code_sign_clone.*"))) for r in chrome_clone_roots())
        if args.category in (None, "ai")
        else 0
    )
    total = sum(b for _, b, _ in rows if b)
    code = 1 if res.failures else 0
    if args.json:
        emit_json(
            "report",
            free_bytes=free_bytes(),
            chrome_clones=clones,
            locations=[
                {**dataclasses.asdict(sp), "bytes": b, "unmeasured": reason or None}
                for sp, b, reason in rows
            ],
            errors=res.failures,
            notes=res.notes,
        )
        return code
    res.print_problems()
    print(
        f"disk: {fmt(free_bytes())} free; {len(rows)} known locations hold {fmt(total)} "
        "(apparent size: APFS clones and sparse images can count more than once)"
    )
    if not rows and not clones:
        print("0 locations above the size floor")
        return code
    print("category\tsize\tlocation\tpath\thint")
    for sp, b, reason in rows:
        size = reason if b is None else fmt(b) + (f" ({reason})" if reason else "")
        print(f"{sp.category}\t{size}\t{sp.label}\t{tilde(sp.path)}\t{sp.hint}")
    if clones:
        print(
            f"ai\t{clones} dirs\tleaked Chrome code-sign clones\t$TMPDIR/../X\t"
            "`diskguard sweep --only chrome`"
        )
    print("next: `diskguard worktrees`, `diskguard sweep --dry-run`, `diskguard candidates`")
    return code


def remote_configured() -> bool:
    if not have("rclone"):
        return False
    try:
        r = run(["rclone", "listremotes"], check=False, timeout=30)
    except subprocess.TimeoutExpired:
        return False
    return f"{CFG.remote}:" in r.stdout.splitlines()


def cmd_status(args: argparse.Namespace) -> int:
    free = free_bytes()
    st = os.statvfs(DATA_VOLUME)
    total = st.f_blocks * st.f_frsize
    low = free < CFG.low_space_gib * GiB
    clones = sum(len(list(r.glob("code_sign_clone.*"))) for r in chrome_clone_roots())
    recs = read_manifest()
    archived = sum(r.bytes for r in recs)
    location = archive_folder(recs[-1]) if recs else CFG.remote_base
    locations = list(archives_by_folder(recs))
    remote_ok = remote_configured()
    jobs = installed_jobs()
    failing = {
        name: state.failures
        for name in CFG.sweeps
        if (state := last_run(name)) is not None and state.failures
    }
    if getattr(args, "json", False):
        emit_json(
            "status",
            version=__version__,
            free_bytes=free,
            total_bytes=total,
            low=low,
            low_space_bytes=int(CFG.low_space_gib * GiB),
            chrome_clones=clones,
            archives={
                "count": len(recs),
                "bytes": archived,
                "location": location,
                "locations": locations,
            },
            remote_configured=remote_ok,
            config={"path": CONFIG_PATH, "loaded": CONFIG_PATH.exists()},
            scan_roots=CFG.scan_roots,
            jobs=jobs,
            failing_sweeps=failing,
        )
        return 0
    print(
        f"disk: {fmt(free)} free of {fmt(total)} "
        f"({'LOW' if low else 'ok'}, alert below {CFG.low_space_gib:g} GiB)"
    )
    print(f"chrome clones: {clones} leaked dirs")
    print(f"archives: {len(recs)} on {', '.join(locations) or location} ({fmt(archived)})")
    print(f"remote '{CFG.remote}': {'configured' if remote_ok else 'NOT configured'}")
    cfg_state = "loaded" if CONFIG_PATH.exists() else "defaults (no file)"
    print(
        f"config: {CONFIG_PATH} ({cfg_state}); scan roots: "
        f"{', '.join(tilde(r) for r in CFG.scan_roots)}"
    )
    print(f"schedule: {len(jobs)} jobs installed")
    if failing:
        print(f"failing sweeps: {', '.join(failing)}; run `diskguard doctor`")
    print("next: `diskguard report`, `diskguard worktrees`, `diskguard sweep --dry-run`")
    return 0


@dataclasses.dataclass(frozen=True)
class Check:
    name: str
    status: str  # ok | warn | fail
    detail: str
    fix: str = ""


def check_config() -> Check:
    if CONFIG_ERROR:
        return Check("config", "fail", CONFIG_ERROR, f"edit {CONFIG_PATH}")
    missing = [tilde(r) for r in CFG.scan_roots if not r.is_dir()]
    if missing:
        detail = f"scan roots do not exist: {', '.join(missing)}"
        return Check("config", "warn", detail, f"set scan_roots in {CONFIG_PATH}")
    return Check("config", "ok", f"scanning {', '.join(tilde(r) for r in CFG.scan_roots)}")


def check_space() -> Check:
    free = free_bytes()
    detail = f"{fmt(free)} free, alert below {CFG.low_space_gib:g} GiB"
    if free < CFG.low_space_gib * GiB:
        return Check("space", "warn", detail, "`diskguard report`, then `diskguard sweep`")
    return Check("space", "ok", detail)


def check_in_use_detection() -> Check:
    """Every deletion relies on seeing this very process and its open files."""
    try:
        cwds, files = process_cwds(), open_files(max_age=0)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        return Check("in-use detection", "fail", str(exc), "sweeps refuse to run without it")
    return Check(
        "in-use detection", "ok", f"{len(files)} open files, {len(cwds)} working directories"
    )


MAX_SWEEP_GAP_DAYS = 2.0


def overdue_sweeps(installed_at: float) -> list[str]:
    """Scheduled sweeps that have not finished within MAX_SWEEP_GAP_DAYS of their
    last run or, if they never ran, of being installed. Judged one by one: the
    5-minute Chrome job would otherwise hide a nightly job that hangs or crashes."""
    overdue = []
    for name in CFG.sweeps:
        state = last_run(name)
        since = dt.datetime.fromisoformat(state.finished).timestamp() if state else installed_at
        if age_days(since) > MAX_SWEEP_GAP_DAYS:
            overdue.append(f"{name} ({'last' if state else 'never'} ran, {age_days(since):.0f}d)")
    return overdue


def check_schedule() -> Iterator[Check]:
    installed = installed_jobs()
    if not installed:
        yield Check("schedule", "warn", "no jobs installed", "`diskguard install`")
        return
    stale, not_loaded = stale_jobs(), unloaded_jobs()
    if stale:
        detail = f"out of date with this version or config: {', '.join(stale)}"
        yield Check("schedule files", "warn", detail, "`diskguard install` rewrites them")
    if not_loaded:
        detail = f"not loaded: {', '.join(not_loaded)}"
        yield Check("schedule", "fail", detail, "`diskguard install`")
        return
    # Files from an older version predate run records, so give those until reinstall.
    overdue = overdue_sweeps(time.time() if stale else jobs_installed_at())
    if overdue:
        yield Check(
            "schedule",
            "fail",
            f"overdue: {', '.join(overdue)}",
            f"run `diskguard sweep --dry-run`; errors are in {job_errors_hint()}",
        )
        return
    yield Check("schedule", "ok", f"{len(installed)} jobs loaded, no sweep overdue")


SWEEP_TOOLS = ("git", "docker", "uv", "npm", "pnpm", "go", "brew", "treehouse")


def check_scheduled_tools() -> Check:
    """A tool the scheduler cannot find is a cleanup step that silently never runs."""
    hidden = [t for t in SWEEP_TOOLS if have(t) and not shutil.which(t, path=SCHEDULED_PATH)]
    if hidden:
        detail = f"on your PATH but not on the scheduled jobs' PATH: {', '.join(hidden)}"
        return Check("tools", "warn", detail, f"link them into {tilde(HOME / '.local/bin')}")
    return Check("tools", "ok", "scheduled jobs find the same tools as you")


def check_sweeps() -> Iterator[Check]:
    for name in CFG.sweeps:
        state = last_run(name)
        if state is None or not state.failures:
            continue
        more = f" (+{len(state.failures) - 1} more)" if len(state.failures) > 1 else ""
        yield Check(
            f"sweep {name}",
            "fail" if state.failing_runs > 1 else "warn",
            f"failed {state.failing_runs} run(s) in a row: {state.failures[0]}{more}",
            f"`diskguard sweep --only {name} --dry-run`; log in {tilde(CFG.log_dir)}",
        )


REMOTE_FOLDER_MISSING = "does not exist"


def _remote_folder_problem(folder: str) -> str:
    """Why folder cannot be listed, or "" if it can. Listing it proves that the sign-in
    still works; a revoked token does not show in rclone's config."""
    try:
        r = run(["rclone", "lsf", "--max-depth", "1", folder], check=False, timeout=60)
    except subprocess.TimeoutExpired:
        return "cannot be reached: no answer within 60 s"
    if r.returncode in RCLONE_NOT_FOUND:
        return REMOTE_FOLDER_MISSING
    if r.returncode != 0:
        return f"cannot be reached: {r.stderr.strip()[-200:] or f'rclone exit {r.returncode}'}"
    return ""


def check_archive_folders(recs: list[ArchiveRecord]) -> Check:
    """A missing folder is a failure. One that cannot be reached is only a warning,
    because the machine may be offline."""
    folders = archives_by_folder(recs)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        found = dict(zip(folders, pool.map(_remote_folder_problem, folders), strict=True))
    problems = {folder: problem for folder, problem in found.items() if problem}
    if not problems:
        return Check("archives", "ok", f"{len(recs)} recorded, remote reachable")
    missing = REMOTE_FOLDER_MISSING in problems.values()
    fixes = {
        "look in the trash of the remote; `diskguard archives --verify` lists what is missing"
        if problem == REMOTE_FOLDER_MISSING
        # ":local" starts with a colon
        else f"`rclone config reconnect {folder[:1]}{folder[1:].partition(':')[0]}:`"
        for folder, problem in problems.items()
    }
    listed = "; ".join(f"{f} {p} ({len(folders[f])} archives)" for f, p in problems.items())
    return Check(
        "archives",
        "fail" if missing else "warn",
        f"{len(recs)} recorded, but {listed}",
        "; ".join(sorted(fixes)),
    )


def check_archives() -> Check:
    try:
        recs = read_manifest()
    except ManifestError as exc:
        detail, _, fix = str(exc).partition("\nhelp: ")
        return Check("archives", "fail", detail, fix)
    missing = [t for t in ("rclone", "zstd", "tar") if not have(t)]
    ready = not missing and remote_configured()
    if ready and not recs:
        return Check("archives", "ok", f"0 recorded; remote {CFG.remote!r} is configured")
    if ready:
        return check_archive_folders(recs)
    problem = (
        f"missing {', '.join(missing)}" if missing else f"no rclone remote named {CFG.remote!r}"
    )
    # Never having archived is a choice; being unable to restore is a problem.
    return Check(
        "archives",
        "warn" if recs else "ok",
        f"{len(recs)} recorded; archive and restore unavailable: {problem}",
        "see Archiving in the README",
    )


def cmd_doctor(args: argparse.Namespace) -> int:
    checks = [check_config(), check_space(), check_in_use_detection()]
    checks += [*check_schedule(), check_scheduled_tools(), *check_sweeps(), check_archives()]
    counts = collections.Counter(c.status for c in checks)
    healthy = not counts["fail"]
    if args.json:
        emit_json("doctor", version=__version__, healthy=healthy, checks=checks)
        return 0 if healthy else 1
    print(
        f"diskguard {__version__}: {'healthy' if healthy else 'NOT healthy'} "
        f"({counts['ok']} ok, {counts['warn']} warn, {counts['fail']} fail)"
    )
    print("status\tcheck\tdetail\tfix")
    for c in checks:
        print(f"{c.status}\t{c.name}\t{c.detail}\t{c.fix if c.status != 'ok' else ''}")
    return 0 if healthy else 1


CONFIG_TEMPLATE = """# diskguard configuration. Every key is optional; defaults shown.
# remote = "gdrive"                 # rclone remote for archives
# remote_root = "MacArchive"        # folder on the remote; archives go to <root>/<host>/
# low_space_gib = 80                # notify, and let `sweep --if-below` act, under this
# worktree_idle_days = 3            # agent worktree must be idle this long to be removed
# artifact_idle_days = 21           # .venv/node_modules/target idle this long are removed
# derived_data_idle_days = 21
# chrome_clone_min_age_min = 10
# partial_download_idle_days = 3    # abandoned Hugging Face and Ollama downloads
# npm_cache_cap_gib = 8             # above this cap and the next two, clear the cache
# pip_cache_cap_gib = 5
# go_cache_cap_gib = 5
# docker_build_cache_until = "168h"
# docker_image_until = "336h"
# scan_roots = ["~/github"]         # where your repos live (searched two levels deep)
# agent_worktree_markers = ["/.claude/worktrees/", "/.codex/worktrees/", "/.cursor/worktrees/", \
"/.gemini/worktrees/", "/.worktrees/", "/conductor/workspaces/"]
# Gitignored output that is safe to lose when a sweep or `diskguard remove` takes a worktree, as
# "[<repo path>:]<path from the worktree root>". `diskguard worktrees --rules` suggests entries.
# worktree_disposable = ["~/github/mysite:public/data", "build"]
# allow_container = false           # sweep in a container, where outside processes are invisible
# sweeps = ["chrome", "worktrees", "treehouse", "artifacts", "partials", "xcode", "caches"]
"""


def cmd_config(args: argparse.Namespace) -> int:
    if args.init:
        if CONFIG_PATH.exists() or CONFIG_PATH.is_symlink():
            print(f"error: {CONFIG_PATH} already exists", file=sys.stderr)
            return 2
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(CONFIG_TEMPLATE)
        print(f"wrote {CONFIG_PATH}")
        return 0
    if CONFIG_ERROR:
        print(f"error: invalid config: {CONFIG_ERROR}", file=sys.stderr)
        return 2
    print(f"config: {CONFIG_PATH} ({'loaded' if CONFIG_PATH.exists() else 'defaults'})")
    for f in dataclasses.fields(Config):
        value = getattr(CFG, f.name)
        if isinstance(value, tuple):
            value = [str(v) for v in value]
        print(f"{f.name} = {json.dumps(str(value) if isinstance(value, Path) else value)}")
    print("next: `diskguard config --init` writes a commented template")
    return 0


# ---------------------------------------------------------------- schedule: launchd and systemd

LAUNCH_AGENTS = HOME / "Library/LaunchAgents"
SYSTEMD_UNITS = HOME / ".config/systemd/user"
# Schedulers start jobs with a bare PATH, so name every place these tools live.
SCHEDULED_PATH = ":".join(
    [
        str(HOME / ".local/bin"),
        str(HOME / ".cargo/bin"),
        str(HOME / ".bun/bin"),
        str(HOME / ".volta/bin"),
        str(HOME / ("Library/pnpm" if IS_MACOS else ".local/share/pnpm")),
        str(HOME / "go/bin"),
        str(HOME / ".local/share/mise/shims"),
        f"/etc/profiles/per-user/{os.environ.get('USER', '')}/bin",
        "/run/current-system/sw/bin",
        "/nix/var/nix/profiles/default/bin",
        *(["/opt/homebrew/bin"] if IS_MACOS else ["/home/linuxbrew/.linuxbrew/bin", "/snap/bin"]),
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
)


def scheduled_environment() -> dict[str, str]:
    """What the jobs run with. DISKGUARD_* overrides are carried over, or the jobs
    would sweep and keep state somewhere other than where you look for it. Paths
    become absolute, because schedulers start jobs in another folder."""
    carried = {v: os.environ[v] for v in ("DISKGUARD_CONFIG", *ENV_OVERRIDES) if os.environ.get(v)}
    for var in carried.keys() & {"DISKGUARD_CONFIG", "DISKGUARD_STATE"}:
        carried[var] = str(Path(carried[var]).expanduser().absolute())
    return {"PATH": SCHEDULED_PATH, "HOME": str(HOME), **carried}


def check_scheduled_program() -> str:
    """Start diskguard the way the scheduler will; returns the error, if any."""
    cmd = ["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in scheduled_environment().items())]
    r = run([*cmd, *scheduled_program(), "--version"], check=False, timeout=60, cwd=Path("/"))
    if r.returncode == 0:
        return ""
    return (r.stderr.strip().splitlines() or [f"exit {r.returncode}"])[-1]


def scheduled_program() -> list[str]:
    """Prefer the installed entry point (uv tool / pipx), which pins a suitable
    interpreter. Fall back to running this file with python3 from PATH at run time,
    so a Homebrew upgrade moving sys.executable cannot break the jobs."""
    entry = shutil.which("diskguard")
    return [entry] if entry else ["/usr/bin/env", "python3", str(Path(__file__).resolve())]


def launchd_jobs() -> dict[str, dict[str, object]]:
    program = scheduled_program()
    # ProcessType=Interactive and no LowPriorityIO: per launchd.plist(5) only
    # Interactive jobs get no resource limits; Background, LowPriorityIO and
    # Standard (the same as unset) all throttle this job's disk I/O. Measured on
    # an agent-heavy Mac, deleting 26,960 files (20 Chrome-clone-sized trees)
    # from a launchd job: Background+LowPriorityIO did not finish in 4 minutes,
    # Standard took 63 s, Interactive took 2.3 s, so anything throttled lets the
    # sweep fall behind the leak. Nice 10 keeps CPU polite.
    # stdout is dropped because every line of it is already in diskguard.log.
    base = {
        "EnvironmentVariables": scheduled_environment(),
        "ProcessType": "Interactive",
        "Nice": 10,
    }
    return {
        "com.diskguard.chrome": {
            **base,
            "ProgramArguments": [*program, "sweep", "--only", "chrome"],
            "StartInterval": 300,
            "StandardOutPath": "/dev/null",
            "StandardErrorPath": str(CFG.log_dir / "chrome.err"),
        },
        "com.diskguard.daily": {
            **base,
            "ProgramArguments": [*program, "sweep"],
            "StartCalendarInterval": {"Hour": 3, "Minute": 30},
            "StandardOutPath": "/dev/null",
            "StandardErrorPath": str(CFG.log_dir / "daily.err"),
        },
        "com.diskguard.watch": {
            **base,
            "ProgramArguments": [*program, "sweep", "--if-below", f"{CFG.low_space_gib:g}"],
            "StartInterval": 3600,
            "StandardOutPath": "/dev/null",
            "StandardErrorPath": str(CFG.log_dir / "watch.err"),
        },
    }


def expected_plists() -> dict[str, dict[str, object]]:
    return {label: {"Label": label, **job} for label, job in launchd_jobs().items()}


def systemd_units() -> dict[str, str]:
    """User units, by file name. There is no Chrome job: the leak is macOS-only.
    Persistent=true runs a nightly sweep missed while the machine was off."""

    def quote(arg: str) -> str:
        escaped = arg.replace("\\", "\\\\").replace('"', '\\"')
        return '"' + escaped.replace("%", "%%").replace("$", "$$") + '"'

    environment = "".join(
        f"Environment={quote(f'{k}={v}').replace('$$', '$')}\n"  # $ is literal in Environment=
        for k, v in scheduled_environment().items()
        if k != "HOME"  # systemd sets it
    )
    program = scheduled_program()
    jobs = {
        "daily": ("full sweep", ["sweep"], "OnCalendar=*-*-* 03:30:00\nPersistent=true"),
        "watch": (
            "sweep when free space is low",
            ["sweep", "--if-below", f"{CFG.low_space_gib:g}"],
            "OnActiveSec=1h\nOnUnitActiveSec=1h",
        ),
    }
    units = {}
    for name, (what, args, when) in jobs.items():
        command = " ".join(quote(a) for a in [*program, *args])
        units[f"diskguard-{name}.service"] = (
            f"[Unit]\nDescription=diskguard: {what}\n\n"
            f"[Service]\nType=oneshot\nNice=10\n{environment}"
            # stdout repeats diskguard.log; stderr goes to the journal
            f"StandardOutput=null\nExecStart={command}\n"
        )
        units[f"diskguard-{name}.timer"] = (
            f"[Unit]\nDescription=diskguard: {what}\n\n"
            f"[Timer]\n{when}\n\n[Install]\nWantedBy=timers.target\n"
        )
    return units


def installed_jobs() -> list[str]:
    if IS_MACOS:
        return sorted(p.stem for p in LAUNCH_AGENTS.glob("com.diskguard.*.plist"))
    return sorted(p.name for p in SYSTEMD_UNITS.glob("diskguard-*.timer"))


def jobs_installed_at() -> float:
    folder, pattern = (
        (LAUNCH_AGENTS, "com.diskguard.*.plist") if IS_MACOS else (SYSTEMD_UNITS, "diskguard-*")
    )
    return max((p.stat().st_mtime for p in folder.glob(pattern)), default=0.0)


def job_errors_hint() -> str:
    if IS_MACOS:
        return f"{tilde(CFG.log_dir)}/*.err"
    return "`journalctl --user -u diskguard-daily`"


def stale_jobs() -> list[str]:
    """Job files that are missing or differ from what install would write now."""

    def read(path: Path) -> object:
        try:
            raw = path.read_bytes()
            return plistlib.loads(raw) if path.suffix == ".plist" else raw.decode()
        except Exception:  # plistlib leaks whatever its XML parser raises
            return None

    if IS_MACOS:
        plists = expected_plists().items()
        return [name for name, job in plists if read(LAUNCH_AGENTS / f"{name}.plist") != job]
    return [name for name, text in systemd_units().items() if read(SYSTEMD_UNITS / name) != text]


def unloaded_jobs() -> list[str]:
    if IS_MACOS:
        probe = ["launchctl", "print"]
        names = {f"gui/{os.getuid()}/{label}": label for label in expected_plists()}
    else:
        probe = ["systemctl", "--user", "is-active", "--quiet"]
        names = {unit: unit for unit in systemd_units() if unit.endswith(".timer")}
    return [n for target, n in names.items() if run([*probe, target], check=False).returncode != 0]


def install_launchd(uninstall: bool) -> int:
    LAUNCH_AGENTS.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    for label, job in expected_plists().items():
        plist = LAUNCH_AGENTS / f"{label}.plist"
        run(["launchctl", "bootout", f"{domain}/{label}"], check=False)
        if uninstall:
            plist.unlink(missing_ok=True)
            print(f"removed {label}")
            continue
        plist.write_bytes(plistlib.dumps(job))
        r = run(["launchctl", "bootstrap", domain, str(plist)], check=False)
        if r.returncode != 0:
            print(f"error: launchctl bootstrap {label}: {r.stderr.strip()}", file=sys.stderr)
            return 1
        print(f"installed {label} -> {plist}")
    return 0


def install_systemd(uninstall: bool) -> int:
    if not have("systemctl"):
        nightly = shlex.join([*scheduled_program(), "sweep"])
        print(
            "error: systemctl not found, so there is no scheduler to install into\n"
            f"help: add this line with `crontab -e` instead: 30 3 * * * {nightly}",
            file=sys.stderr,
        )
        return 1
    systemctl = ["systemctl", "--user"]
    units = systemd_units()
    timers = [name for name in units if name.endswith(".timer")]
    if uninstall:
        run([*systemctl, "disable", "--now", *timers], check=False)
        for name in units:
            (SYSTEMD_UNITS / name).unlink(missing_ok=True)
            print(f"removed {name}")
        run([*systemctl, "daemon-reload"], check=False)
        return 0
    SYSTEMD_UNITS.mkdir(parents=True, exist_ok=True)
    for name, text in units.items():
        (SYSTEMD_UNITS / name).write_text(text)
    for cmd in (["daemon-reload"], ["enable", *timers], ["restart", *timers]):
        r = run([*systemctl, *cmd], check=False)
        if r.returncode != 0:
            print(f"error: systemctl --user {cmd[0]}: {r.stderr.strip()}", file=sys.stderr)
            return 1
    for name in timers:
        print(f"installed {name} -> {SYSTEMD_UNITS / name}")
    if have("loginctl"):
        user = str(os.getuid())
        linger = run(["loginctl", "show-user", user, "-p", "Linger", "--value"], check=False)
        if linger.stdout.strip() != "yes":
            print(
                "note: jobs run only while you are logged in; `loginctl enable-linger` on a server"
            )
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    if not args.uninstall and (error := check_scheduled_program()):
        print(
            f"error: diskguard does not start in a scheduled job's environment: {error}\n"
            "help: install it with `uv tool install`, which pins a suitable Python",
            file=sys.stderr,
        )
        return 1
    CFG.log_dir.mkdir(parents=True, exist_ok=True)
    code = install_launchd(args.uninstall) if IS_MACOS else install_systemd(args.uninstall)
    if code == 0 and not args.uninstall:
        print(f"logs: {tilde(CFG.log_dir)}; next: `diskguard doctor`")
    return code


# ---------------------------------------------------------------- main


def _nonneg_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a number, got {raw!r}") from None
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(f"expected a finite number >= 0, got {raw!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="diskguard", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--version", action="version", version=f"diskguard {__version__}")
    as_json = argparse.ArgumentParser(add_help=False)
    as_json.add_argument("--json", action="store_true", help="print one JSON document")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("sweep", parents=[as_json], help="reclaim regenerable space")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--only", help=f"comma list of: {','.join(SWEEPS)}")
    s.add_argument("--verbose", action="store_true")
    s.add_argument(
        "--if-below",
        type=_nonneg_float,
        metavar="GIB",
        help="do nothing unless free space is below GIB",
    )
    s.set_defaults(func=cmd_sweep)
    rp = sub.add_parser(
        "report", parents=[as_json], help="where the space is, by category, with how to reclaim it"
    )
    rp.add_argument("--category", choices=["ai", "dev-cache", "vm", "user"])
    rp.add_argument("--min-mib", type=_nonneg_float, default=100, help="hide smaller locations")
    rp.add_argument(
        "--timeout", type=_nonneg_float, default=120, help="per-location sizing timeout (s)"
    )
    rp.set_defaults(func=cmd_report)
    w = sub.add_parser(
        "worktrees",
        help="list git worktrees: which are merged, which are removable, and why not",
    )
    w.add_argument("--sizes", action="store_true", help="also size each worktree (slower)")
    output = w.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="print one JSON document")
    output.add_argument(
        "--rules",
        action="store_true",
        help="print the ignored paths that hold worktrees back as a worktree_disposable setting",
    )
    w.set_defaults(func=cmd_worktrees)
    rm = sub.add_parser(
        "remove",
        parents=[as_json],
        help="remove the merged, clean, idle git worktrees at or under PATH; keeps branches",
    )
    rm.add_argument("paths", nargs="+", metavar="PATH", help="a worktree, or a folder of them")
    rm.add_argument("--dry-run", action="store_true")
    rm.add_argument(
        "--unmerged", action="store_true", help="also those whose commits are only on their branch"
    )
    rm.add_argument(
        "--idle-days",
        type=_nonneg_float,
        metavar="N",
        help=f"only those idle so long (default: {CFG.worktree_idle_days:g})",
    )
    rm.add_argument(
        "--discard",
        action="append",
        default=[],
        metavar="RULE",
        help="ignored output that is safe to lose, as in worktree_disposable; repeatable",
    )
    rm.set_defaults(func=cmd_remove)
    cf = sub.add_parser("config", help="show effective configuration")
    cf.add_argument("--init", action="store_true", help="write a commented config template")
    cf.set_defaults(func=cmd_config)
    a = sub.add_parser("archive", help="move paths to Drive (verified), then delete locally")
    a.add_argument("paths", nargs="+")
    a.add_argument("--keep", action="store_true", help="upload and verify but keep local copy")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument(
        "--include-regenerable",
        action="store_true",
        help="also archive .venv, node_modules and caches",
    )
    a.set_defaults(func=cmd_archive)
    r = sub.add_parser("restore", help="stream an archived path back from Drive")
    r.add_argument("path")
    r.add_argument("--to", help="restore under this directory instead of the original parent")
    r.set_defaults(func=cmd_restore)
    al = sub.add_parser("archives", parents=[as_json], help="list or verify archived paths")
    al.add_argument(
        "--verify", action="store_true", help="check each against the remote's MD5; 1 on a problem"
    )
    al.set_defaults(func=cmd_archives)
    m = sub.add_parser("models", parents=[as_json], help="list local model weights")
    m.add_argument("--idle-days", type=_nonneg_float, default=0, help="only models unused so long")
    m.add_argument("--min-mib", type=_nonneg_float, default=1, help="hide smaller entries")
    m.set_defaults(func=cmd_models)
    h = sub.add_parser("history", parents=[as_json], help="what past sweeps reclaimed")
    h.add_argument("--days", type=_nonneg_float, default=30)
    h.set_defaults(func=cmd_history)
    d = sub.add_parser(
        "doctor", parents=[as_json], help="check diskguard itself; exits 1 if unhealthy"
    )
    d.set_defaults(func=cmd_doctor)
    c = sub.add_parser("candidates", parents=[as_json], help="list cold repos and old downloads")
    c.add_argument("--repo-days", type=_nonneg_float, default=90)
    c.add_argument("--download-days", type=_nonneg_float, default=60)
    c.set_defaults(func=cmd_candidates)
    st = sub.add_parser("status", parents=[as_json], help="disk status (default)")
    st.set_defaults(func=cmd_status)
    i = sub.add_parser("install", help="install (or --uninstall) the schedule")
    i.add_argument("--uninstall", action="store_true")
    i.set_defaults(func=cmd_install)
    return p


def main(argv: list[str] | None = None) -> int:
    global _JSON_MODE
    args = build_parser().parse_args(argv)
    _JSON_MODE = getattr(args, "json", False)
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")  # file names may not be valid text
    if CONFIG_ERROR and args.cmd not in ("config", "doctor"):
        print(f"error: invalid config: {CONFIG_ERROR}", file=sys.stderr)
        print(
            f"help: fix {CONFIG_PATH} (see `diskguard config --init` for the format)",
            file=sys.stderr,
        )
        return 2
    rotate_logs()
    try:
        return args.func(args) if args.cmd else cmd_status(args)
    except BrokenPipeError:  # `diskguard report | head`
        sys.stdout = open(os.devnull, "w")  # noqa: SIM115 - the interpreter flushes it at exit
        return 0
    except (
        ManifestError,
        RuntimeError,
        OSError,
        OverflowError,
        subprocess.SubprocessError,
    ) as exc:
        if _JSON_MODE:
            emit_json(args.cmd, errors=[str(exc)])
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
