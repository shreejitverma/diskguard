#!/usr/bin/env python3
"""diskguard - free and keep free the disk of an AI-heavy development Mac.

  report     Where the space is: AI workspace, dev caches, VMs, user data.
  worktrees  Every AI-agent git worktree and whether it is safe to remove.
  sweep      Reclaim space that is provably regenerable or redundant: leaked
             Chrome code-sign clones, idle clean agent worktrees, stale build
             artifacts, Xcode DerivedData, and capped tool caches.
  archive    Move cold data to Google Drive (or any MD5-capable rclone remote) as
             a streamed tar.zst; the local copy is deleted only after Drive's
             server-side MD5 matches the bytes sent and nothing changed.
  restore    Stream an archive back, MD5-verified.
  install    Schedule sweeps with launchd.

Running with no arguments prints disk status.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import dataclasses
import datetime as dt
import fcntl
import fnmatch
import hashlib
import io
import json
import math
import os
import plistlib
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import IO

HOME = Path.home()
GiB = 1024**3

# ---------------------------------------------------------------- configuration

CONFIG_PATH = Path(os.environ.get("DISKGUARD_CONFIG", HOME / ".config/diskguard/config.toml"))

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
    log_dir: Path = HOME / "Library/Logs/diskguard"
    low_space_gib: float = 80.0
    worktree_idle_days: float = 3.0
    artifact_idle_days: float = 21.0
    derived_data_idle_days: float = 21.0
    chrome_clone_min_age_min: float = 10.0
    npm_cache_cap_gib: float = 8.0
    pip_cache_cap_gib: float = 5.0
    go_cache_cap_gib: float = 5.0
    docker_build_cache_until: str = "168h"
    docker_image_until: str = "336h"
    scan_roots: tuple[Path, ...] = dataclasses.field(default_factory=default_scan_roots)
    agent_worktree_markers: tuple[str, ...] = DEFAULT_AGENT_WORKTREE_MARKERS
    worktree_disposable: tuple[str, ...] = ()
    sweeps: tuple[str, ...] = ("chrome", "worktrees", "treehouse", "artifacts", "xcode", "caches")

    @property
    def manifest(self) -> Path:
        return self.state_dir / "manifest.jsonl"

    @property
    def host(self) -> str:
        return socket.gethostname().split(".")[0]

    @property
    def remote_base(self) -> str:
        return f"{self.remote}:{self.remote_root}/{self.host}"


class ConfigError(Exception):
    pass


ENV_OVERRIDES = {
    "DISKGUARD_REMOTE": "remote",
    "DISKGUARD_REMOTE_ROOT": "remote_root",
    "DISKGUARD_STATE": "state_dir",
    "DISKGUARD_LOW_SPACE_GIB": "low_space_gib",
}


def _coerce(name: str, value: object, default: object, *, from_env: bool = False) -> object:
    """Convert a TOML/env value to the type of the field's default, or raise."""
    if isinstance(default, Path):
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{name}: expected a non-empty path string, got {value!r}")
        return Path(value).expanduser()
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
            return tuple(Path(v).expanduser() for v in value)
        return tuple(value)
    raise ConfigError(f"{name}: unsupported field type")  # pragma: no cover


def load_config(path: Path = CONFIG_PATH, env: dict[str, str] | None = None) -> Config:
    """Defaults, then the TOML file, then DISKGUARD_* environment variables.
    Unknown keys and wrong types are errors, never silently ignored."""
    env = dict(os.environ) if env is None else env
    base = Config()
    fields = {f.name: getattr(base, f.name) for f in dataclasses.fields(Config)}
    values: dict[str, object] = {}
    if path.exists() or path.is_symlink():
        try:
            data = tomllib.loads(path.read_text())
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"{path}: {exc}") from None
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


def _parse_disposable_rule(rule: str) -> tuple[str | None, tuple[str, ...]]:
    """Split a worktree_disposable rule, `[<repo>:]<path glob>`, into the repo name
    (None = every repo) and its path components. The glob is anchored at the
    worktree root; `*` never crosses a `/`; a match covers everything beneath it.
    Rules broad enough to declare a whole worktree disposable are rejected."""
    repo, sep, pattern = rule.rpartition(":")
    parts = tuple(p for p in pattern.split("/") if p)
    if (sep and not repo) or not parts or pattern.startswith("/") or {".", ".."} & set(parts):
        raise ConfigError(
            f"worktree_disposable: {rule!r} must be a path relative to the worktree root, "
            'such as "public/data" or "myrepo:build"'
        )
    if not re.search(r"[^*?]", parts[0]):
        raise ConfigError(
            f"worktree_disposable: {rule!r} would match everything; name the first folder"
        )
    return (repo or None), parts


SWEEP_NAMES = ("chrome", "worktrees", "treehouse", "artifacts", "xcode", "caches")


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


def log(msg: str) -> None:
    line = f"{dt.datetime.now().isoformat(timespec='seconds')} {msg}"
    print(line, flush=True)
    try:
        CFG.log_dir.mkdir(parents=True, exist_ok=True)
        path = CFG.log_dir / "diskguard.log"
        with path.open("a", encoding="utf-8", errors="backslashreplace") as fh:
            fh.write(line + "\n")
    except OSError as exc:  # logging must never stop a sweep, but say so
        print(f"warning: cannot write log: {exc}", file=sys.stderr)


LOG_MAX_BYTES = 5 * 1024 * 1024


def rotate_logs() -> None:
    """Keep one previous generation of every log above LOG_MAX_BYTES. A lock plus a
    re-stat under it stops two scheduled jobs from rotating the same file twice,
    which would overwrite the old generation with a nearly empty one."""
    with contextlib.suppress(OSError), (CFG.log_dir / ".rotate.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for path in CFG.log_dir.iterdir():
            if path.suffix in {".log", ".out", ".err"} and path.stat().st_size > LOG_MAX_BYTES:
                path.replace(path.with_name(path.name + ".1"))


def free_bytes(path: Path = Path("/System/Volumes/Data")) -> int:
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
    timeout: float | None = None,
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


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def remove_tree(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    else:
        shutil.rmtree(path)


def _lsof_names(stdout: str) -> tuple[str, ...]:
    """Absolute paths in `lsof -Fn` output, with lsof's \\xNN escapes decoded."""

    def decode(m: re.Match[str]) -> str:
        return bytes.fromhex(m[0].replace("\\x", "")).decode("utf-8", "surrogateescape")

    return tuple(
        re.sub(r"(?:\\x[0-9a-f]{2})+", decode, line[1:])
        for line in stdout.splitlines()
        if line.startswith("n/")
    )


# lsof escapes every non-ASCII byte in the C locale, which is what launchd jobs
# get, so without this a busy ~/Projekte/Büro would look idle to a scheduled sweep.
LSOF_ENV = {"LC_ALL": "en_US.UTF-8"}


def process_cwds() -> set[Path]:
    """Current working directories of every process we can see. Raises rather than
    returning an empty set, because an empty set would disable every in-use check."""
    r = run(["lsof", "-nP", "-a", "-d", "cwd", "-Fn"], check=False, timeout=120, env=LSOF_ENV)
    cwds = {_resolve(Path(p)) for p in _lsof_names(r.stdout)}
    if not cwds:  # at minimum our own process has a cwd
        raise RuntimeError("lsof returned no process working directories")
    return cwds


_OPEN_FILES: tuple[float, tuple[str, ...]] | None = None


def open_files(max_age: float = 5.0) -> tuple[str, ...]:
    """Every path any process holds open (one system-wide lsof pass, cached for
    max_age seconds). `lsof +D <dir>` is avoided on purpose: it walks the whole
    tree and took over 10 minutes on a few hundred Chrome clones. Raises rather
    than returning nothing, because an empty result disables in-use checks.
    -nP skips reverse DNS and port names, which can stall for every open socket."""
    global _OPEN_FILES
    now = time.monotonic()
    if _OPEN_FILES is not None and max_age > 0 and now - _OPEN_FILES[0] <= max_age:
        return _OPEN_FILES[1]
    r = run(["lsof", "-nP", "-Fn", "-w"], check=False, timeout=300, env=LSOF_ENV)
    paths = _lsof_names(r.stdout)
    if r.returncode not in (0, 1) or not paths:
        raise RuntimeError(f"lsof failed (exit {r.returncode}): {r.stderr.strip()[:200]}")
    _OPEN_FILES = (now, paths)
    return paths


def open_paths_under(root: Path, max_age: float = 5.0) -> set[Path]:
    """Paths under root held open by any process (lsof reports resolved paths,
    so /var/... roots are matched through /private/var/... too)."""
    prefixes = {str(root), str(_resolve(root))}
    return {
        _resolve(Path(p))
        for p in open_files(max_age)
        if any(p == pre or p.startswith(pre + "/") for pre in prefixes)
    }


def in_use(path: Path, cwds: set[Path]) -> bool:
    """True if a process works inside path or holds a file under it open."""
    resolved = _resolve(path)
    return any(is_within(_resolve(c), resolved) for c in cwds) or bool(open_paths_under(path))


def is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def age_days(ts: float, now: float | None = None) -> float:
    return ((now or time.time()) - ts) / 86400


def notify(title: str, message: str) -> None:
    script = f"display notification {json.dumps(message)} with title {json.dumps(title)}"
    with contextlib.suppress(subprocess.TimeoutExpired):
        run(["osascript", "-e", script], check=False, timeout=10)


@dataclasses.dataclass
class Result:
    name: str
    removed: int = 0
    skipped: int = 0
    notes: list[str] = dataclasses.field(default_factory=list)
    failures: list[str] = dataclasses.field(default_factory=list)

    def fail(self, message: str) -> None:
        """Record something that should have worked: shown, and makes the run exit 1."""
        self.failures.append(message)


# ---------------------------------------------------------------- sweep: chrome


def chrome_clone_roots() -> list[Path]:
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
            clone_r = _resolve(clone)
            busy = any(is_within(p, clone_r) for p in held)
            try:
                mtime = clone.stat().st_mtime
            except FileNotFoundError:
                continue
            except OSError as exc:
                res.fail(f"{clone}: {exc}")
                continue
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
            res.removed += 1
    return res


# ---------------------------------------------------------------- sweep: worktrees


@dataclasses.dataclass
class Worktree:
    path: Path
    branch: str | None
    locked: bool


def list_worktrees(repo: Path) -> list[Worktree]:
    out = run(["git", "-C", str(repo), "worktree", "list", "--porcelain"], check=False).stdout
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


def _declared_disposable(entry: str, repo: str) -> bool:
    """True if a worktree_disposable rule covers this ignored entry."""
    parts = entry.split("/")
    for rule in CFG.worktree_disposable:
        rule_repo, globs = _parse_disposable_rule(rule)
        if (
            rule_repo in (None, repo)
            and len(parts) >= len(globs)
            and all(fnmatch.fnmatchcase(p, g) for p, g in zip(parts, globs, strict=False))
        ):
            return True
    return False


def _is_disposable_ignored(root: Path, entry: str, repo: str) -> bool:
    """Whether losing this gitignored entry (relative to the worktree root) loses
    nothing: it is, or lies inside, regenerable output, or the user declared it so.
    Tools such as ruff put a .gitignore inside their cache, which makes git list
    the cache's contents one by one instead of the directory."""
    if _declared_disposable(entry, repo):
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


def worktree_blockers(path: Path, repo: str = "") -> list[str]:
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
        return [f"git status failed: {r.stderr.strip()[:200]}"]
    blockers = []
    for code, entry in _status_entries(r.stdout):
        if code != "!!":
            blockers.append(f"uncommitted: {entry}")
        elif not _is_disposable_ignored(path, entry, repo):
            blockers.append(f"ignored data: {entry}")
    head = run([*git, "symbolic-ref", "-q", "HEAD"], check=False)
    if head.returncode != 0:  # detached: commits may live only in this worktree's reflog
        sha = run([*git, "rev-parse", "HEAD"], check=False).stdout.strip()
        refs = run(
            [*git, "for-each-ref", "--contains", sha, "--count=1"], check=False
        ).stdout.strip()
        if not refs:
            blockers.append(f"detached HEAD {sha[:12]} not on any branch or tag")
    return blockers


def iter_repos(roots: Iterable[Path], depth: int = 2) -> Iterator[Path]:
    """Git repositories (with a .git directory) at most `depth` levels below each
    root, e.g. ~/github/<repo> and ~/github/<org>/<repo>. Does not enter repos."""
    for root in roots:
        if not root.is_dir():
            continue
        frontier = [root]
        for _ in range(depth):
            nxt = []
            for d in frontier:
                with contextlib.suppress(OSError):
                    for child in sorted(d.iterdir()):
                        if not child.is_dir() or child.is_symlink():
                            continue
                        if (child / ".git").is_dir():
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
    detail: str = ""


def classify_worktree(repo: Path, wt: Worktree, cwds: set[Path], now: float) -> WorktreeState:
    idle = age_days(worktree_last_activity(wt.path), now)
    if wt.locked:
        return WorktreeState(repo, wt, "locked", idle)
    wt_r = _resolve(wt.path)
    if any(is_within(_resolve(c), wt_r) for c in cwds):
        return WorktreeState(repo, wt, "in-use", idle)
    if idle < CFG.worktree_idle_days:
        return WorktreeState(repo, wt, "recent", idle)
    blockers = worktree_blockers(wt.path, repo.name)
    if blockers:
        extra = f" (+{len(blockers) - 1} more)" if len(blockers) > 1 else ""
        return WorktreeState(repo, wt, "unsafe", idle, blockers[0] + extra)
    return WorktreeState(repo, wt, "removable", idle)


def agent_worktrees(cwds: set[Path], now: float) -> Iterator[WorktreeState]:
    for repo in iter_repos(CFG.scan_roots):
        for wt in list_worktrees(repo):
            if wt.path == repo or not is_agent_worktree(wt.path) or not wt.path.exists():
                continue
            try:
                yield classify_worktree(repo, wt, cwds, now)
            except FileNotFoundError:
                continue
            except OSError as exc:
                yield WorktreeState(repo, wt, "unsafe", 0.0, f"cannot inspect: {exc}")


def sweep_agent_worktrees(dry_run: bool) -> Result:
    """Remove AI-agent worktrees that are unlocked, unused, idle and hold nothing
    that is not in git or regenerable. `git worktree remove` keeps the branch,
    so every commit stays reachable."""
    res = Result("agent-worktrees")
    touched: set[Path] = set()
    for st in agent_worktrees(process_cwds(), time.time()):
        if st.verdict != "removable":
            res.skipped += 1
            if st.verdict == "unsafe":
                res.notes.append(f"kept {st.tree.path}: {st.detail}")
            continue
        if not dry_run:
            r = run(
                ["git", "-C", str(st.repo), "worktree", "remove", str(st.tree.path)], check=False
            )
            if r.returncode != 0:
                res.skipped += 1
                res.fail(f"git refused {st.tree.path}: {r.stderr.strip()}")
                continue
            touched.add(st.repo)
        res.removed += 1
        verb = "would remove" if dry_run else "removed"
        res.notes.append(f"{verb} {st.tree.path} (branch {st.tree.branch} kept)")
    for repo in touched:
        run(["git", "-C", str(repo), "worktree", "prune"], check=False)
    return res


def _du_measure(path: Path, timeout: float = 120) -> tuple[int | None, str]:
    """Apparent allocated size via du (fast, C), plus a reason label on failure."""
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


def cmd_worktrees(args: argparse.Namespace) -> int:
    states = list(agent_worktrees(process_cwds(), time.time()))
    if not states:
        print(f"0 agent worktrees under {', '.join(str(r) for r in CFG.scan_roots)}")
        return 0
    counts: dict[str, int] = {}
    for st in states:
        counts[st.verdict] = counts.get(st.verdict, 0) + 1
    summary = ", ".join(f"{n} {v}" for v, n in sorted(counts.items()))
    print(f"{len(states)} agent worktrees ({summary})")
    cols = "repo\tworktree\tbranch\tverdict\tidle_days" + ("\tsize" if args.sizes else "")
    print(cols + "\tdetail")
    for st in sorted(states, key=lambda s: (s.verdict != "removable", -s.idle_days)):
        size = ""
        if args.sizes:
            b = du_bytes(st.tree.path)
            size = "\t" + (fmt(b) if b is not None else "?")
        print(
            f"{st.repo.name}\t{st.tree.path.name}\t{st.tree.branch or '(detached)'}\t"
            f"{st.verdict}\t{st.idle_days:.1f}{size}\t{st.detail}"
        )
    print(
        "next: `diskguard sweep --only worktrees --dry-run`; removable = clean, idle "
        f">= {CFG.worktree_idle_days:g}d, unused; branches are always kept"
    )
    return 0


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


def _scan_for_regenerable(folder: str) -> tuple[list[str], list[str]]:
    """(regenerable dirs, other dirs to look into) directly inside folder."""
    found: list[str] = []
    deeper: list[str] = []
    with contextlib.suppress(OSError), os.scandir(folder) as entries:
        for entry in entries:
            if entry.name in NEVER_DESCEND or not entry.is_dir(follow_symlinks=False):
                continue
            (found if entry.name in REGENERABLE else deeper).append(entry.path)
    return found, deeper


def find_regenerable(roots: Iterable[Path]) -> Iterator[Path]:
    """Every directory with a regenerable name, breadth first, never looking inside
    one, inside .git, or through a symlink."""
    level = [str(root) for root in roots]
    with concurrent.futures.ThreadPoolExecutor(WALK_THREADS) as pool:
        while level:
            deeper: list[str] = []
            for found, below in pool.map(_scan_for_regenerable, level):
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


def enclosing_linked_worktree(path: Path) -> Path | None:
    """The linked git worktree (its .git is a file) that contains path, if any."""
    for parent in path.parents:
        entry = parent / ".git"
        if entry.is_file():
            return parent
        if entry.is_dir():
            return None
    return None


def _in_idle_agent_worktree(art: Path, cwds: set[Path], now: float) -> bool:
    """True if art sits in an unlocked, unused agent worktree idle for
    worktree_idle_days. Such a worktree may hold work that must stay, but its
    dependency installs are only disk: the agent that made it is gone."""
    if not is_agent_worktree(art):
        return False
    root = enclosing_linked_worktree(art)
    if root is None or not is_agent_worktree(root):
        return False
    gitdir = _gitfile_gitdir(root / ".git")
    if gitdir is None or (gitdir / "locked").exists():
        return False
    root_r = _resolve(root)
    if any(is_within(c, root_r) for c in cwds):
        return False
    return age_days(worktree_last_activity(root), now) >= CFG.worktree_idle_days


def scheduled_commands() -> str:
    """Text of the user's launchd agents, systemd user units and crontab. A job
    that runs hourly from a project's .venv leaves no process to find between
    runs, so an artifact named here is in use even when nothing has it open."""
    texts: list[str] = []
    for folder, pattern in (
        (HOME / "Library/LaunchAgents", "*.plist"),
        (HOME / ".config/systemd/user", "*.service"),
    ):
        for unit in folder.glob(pattern):
            try:
                raw = unit.read_bytes()
                texts.append(
                    json.dumps(plistlib.loads(raw), default=str, ensure_ascii=False)
                    if unit.suffix == ".plist"
                    else raw.decode(errors="replace")
                )
            except (OSError, ValueError, plistlib.InvalidFileException) as exc:
                log(f"  warning: cannot read {unit}: {exc}")
    if have("crontab"):
        with contextlib.suppress(subprocess.TimeoutExpired):
            texts.append(run(["crontab", "-l"], check=False, timeout=30).stdout)
    return "\n".join(texts)


def _artifact_is_stale(art: Path, cwds: set[Path], now: float) -> bool:
    if not regenerable_evidence(art):
        return False
    if _in_idle_agent_worktree(art, cwds, now):
        return True
    if age_days(project_last_activity(art), now) < CFG.artifact_idle_days:
        return False
    parent_r = _resolve(art.parent)
    if any(is_within(c, parent_r) for c in cwds):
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
    agent worktree the shorter worktree_idle_days applies. An artifact that a
    process has open or a scheduled job names is always kept."""
    res = Result("stale-artifacts")
    cwds = {_resolve(c) for c in process_cwds()}
    scheduled = scheduled_commands()
    now = time.time()
    for art in find_regenerable(CFG.scan_roots):
        try:
            stale = _artifact_is_stale(art, cwds, now)
        except FileNotFoundError:
            continue
        except (OSError, subprocess.TimeoutExpired) as exc:
            res.skipped += 1
            res.notes.append(f"kept {art}: cannot inspect: {exc}")
            continue
        if not stale:
            res.skipped += 1
            continue
        used_by = (
            "a process"
            if open_paths_under(art)
            else "a scheduled job"
            if str(art) in scheduled
            else ""
        )
        if used_by:
            res.skipped += 1
            res.notes.append(f"kept {art}: used by {used_by}")
            continue
        if not dry_run:
            try:
                remove_tree(art)
            except FileNotFoundError:
                continue
            except OSError as exc:
                res.fail(f"cannot remove {art}: {exc}")
                continue
        res.removed += 1
        if REGENERABLE[art.name]:
            res.notes.append(f"{'would remove' if dry_run else 'removed'} {art}")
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
            d_r = _resolve(d)
            if any(is_within(p, d_r) for p in held):
                res.skipped += 1
                continue
            try:
                active = _dir_active_since(d, cutoff)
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
            res.removed += 1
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
    size = du_bytes(path, timeout=300)
    return size is not None and size > cap_gib * GiB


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
    if have("uv"):
        steps.append(("uv cache prune", ["uv", "cache", "prune"]))
    npm_cache = HOME / ".npm/_cacache"
    if have("npm") and cache_over_cap(npm_cache, CFG.npm_cache_cap_gib):
        steps.append(("npm cache", ["npm", "cache", "clean", "--force"]))
    if have("pnpm"):
        steps.append(("pnpm store", ["pnpm", "store", "prune"]))
    if cache_over_cap(tool_output_path(["go", "env", "GOCACHE"]), CFG.go_cache_cap_gib):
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


SWEEPS = {
    "chrome": sweep_chrome_clones,
    "worktrees": sweep_agent_worktrees,
    "treehouse": sweep_treehouse,
    "artifacts": sweep_stale_artifacts,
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


def run_sweep(name: str, dry_run: bool) -> Result:
    """Run one sweep. A crash becomes a failure, so it never stops the others."""
    with contextlib.nullcontext(True) if dry_run else sweep_lock(name) as acquired:
        if not acquired:
            return Result(name, notes=["already running in another process; skipped"])
        try:
            return SWEEPS[name](dry_run)
        except Exception as exc:
            return Result(name, failures=[f"{type(exc).__name__}: {exc}"])


def log_result(res: Result, *, dry_run: bool, verbose: bool) -> None:
    verb = "would remove" if dry_run else "removed"
    log(f"sweep {res.name}: {verb} {res.removed}, skipped {res.skipped}")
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
    if not args.dry_run and not args.only and after < CFG.low_space_gib * GiB:
        notify("diskguard: low disk space", f"Only {fmt(after)} free after sweep.")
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


def read_manifest() -> list[ArchiveRecord]:
    if not CFG.manifest.exists():
        return []
    return [
        ArchiveRecord(**json.loads(line))
        for line in CFG.manifest.read_text().splitlines()
        if line.strip()
    ]


def append_manifest(rec: ArchiveRecord) -> None:
    CFG.state_dir.mkdir(parents=True, exist_ok=True)
    with CFG.manifest.open("a") as fh:
        fh.write(json.dumps(dataclasses.asdict(rec)) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    mirror_manifest()


def mirror_manifest(attempts: int = 3) -> None:
    """Copy the manifest to Drive so it survives losing this machine. Raises if
    every attempt fails, which stops the caller from deleting the local copy."""
    err = ""
    for attempt in range(attempts):
        r = run(
            ["rclone", "copyto", str(CFG.manifest), f"{CFG.remote_base}/_manifest.jsonl"],
            check=False,
            timeout=300,
        )
        if r.returncode == 0:
            return
        err = r.stderr.strip()
        time.sleep(2**attempt)
    raise RuntimeError(f"manifest mirror to Drive failed: {err[:300]}")


def remote_object(path: Path, stamp: str) -> str:
    rel = path.relative_to(HOME) if is_within(path, HOME) else Path("_root") / path.relative_to("/")
    return f"{CFG.remote_base}/{rel.as_posix()}.{stamp}.tar.zst"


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


def stream_archive(path: Path, obj: str, entries: list[str]) -> Pumped:
    """tar (exact entry list, no recursion) | zstd | (md5 + count) | rclone rcat."""
    with tempfile.NamedTemporaryFile("wb", suffix=".lst") as lst:
        lst.write(b"".join(os.fsencode(e) + b"\0" for e in entries))
        lst.flush()
        tar_cmd = ["tar", "-C", str(path.parent), "-n", "--null", "-T", lst.name, "-cvf", "-"]
        zstd_cmd = ["zstd", "-q", "-T0", "-3", "--long=27", "-c"]
        rcat_cmd = ["rclone", "rcat", "--drive-chunk-size", "256M", obj]
        return pump([tar_cmd, zstd_cmd], [rcat_cmd])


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
            if not _is_retryable_upload_error(exc) or attempt == UPLOAD_ATTEMPTS:
                raise
            run(["rclone", "deletefile", obj], check=False, timeout=300)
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
    added = tar_added(pumped.stderr["tar"])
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
            host=CFG.host,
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
        sys.exit(f"error: missing tools: {', '.join(missing)} (brew install {' '.join(missing)})")
    r = run(["rclone", "about", f"{CFG.remote}:", "--json"], check=False, timeout=60)
    if r.returncode != 0:
        sys.exit(
            f"error: rclone remote '{CFG.remote}' unusable: {r.stderr.strip()}\n"
            f"help: run `rclone config create {CFG.remote} drive scope=drive` and sign in "
            f"with the account that holds the storage plan"
        )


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
    dest_parent.mkdir(parents=True, exist_ok=True)
    log(f"restore: {rec.remote} -> {dest_parent / target.name}")
    try:
        got = pump(
            [["rclone", "cat", rec.remote]],
            [["zstd", "-q", "-d", "--long=27", "-c"], ["tar", "-C", str(dest_parent), "-xf", "-"]],
        )
        error = "" if got.md5 == rec.md5 else f"md5 {got.md5} != recorded {rec.md5}"
    except RuntimeError as exc:
        error = str(exc)
    if error:
        log(
            f"restore: FAILED {error}; "
            f"partial output may exist at {dest_parent / target.name}, delete it and retry"
        )
        return 1
    log(f"restore: ok, md5 verified {rec.md5}")
    if rec.excludes:
        log(
            f"restore: regenerate excluded dirs if needed ({', '.join(rec.excludes[:4])}...)"
            " e.g. `uv sync`, `npm ci`"
        )
    return 0


def cmd_archives(_: argparse.Namespace) -> int:
    recs = read_manifest()
    if not recs:
        print("0 archives recorded")
        return 0
    total = sum(r.bytes for r in recs)
    print(
        f"{len(recs)} archives, {fmt(total)} on Drive "
        f"(from {fmt(sum(r.source_bytes for r in recs))} local)"
    )
    print("path\tsize\tcreated")
    for r in sorted(recs, key=lambda r: r.created):
        print(f"{r.path.replace(str(HOME), '~')}\t{fmt(r.bytes)}\t{r.created}")
    print("next: `diskguard restore <path>` to bring one back")
    return 0


# ---------------------------------------------------------------- candidates


def last_used(path: Path) -> float:
    """Spotlight last-used date if known, else mtime."""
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
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: None):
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
    return False


def has_worktrees(repo: Path) -> bool:
    return len(list_worktrees(repo)) > 1


def cold_candidates(repo_days: float, download_days: float) -> list[tuple[Path, float, str]]:
    now = time.time()
    out: list[tuple[Path, float, str]] = []
    for repo in iter_repos(CFG.scan_roots):
        if has_worktrees(repo):
            continue
        idle = age_days(repo_last_activity(repo), now)
        if idle >= repo_days and not has_file_newer_than(repo, now - repo_days * 86400):
            out.append((repo, idle, "repo"))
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
    cands = cold_candidates(args.repo_days, args.download_days)
    if not cands:
        print("0 cold candidates")
        return 0
    print(
        f"{len(cands)} cold candidates (repos idle >= {args.repo_days:g}d, "
        f"downloads unused >= {args.download_days:g}d)"
    )
    print("kind\tidle_days\tpath")
    for path, idle, kind in cands:
        print(f"{kind}\t{idle:.0f}\t{path}")
    print("next: `diskguard archive <path>...` (add --dry-run to preview)")
    return 0


# ---------------------------------------------------------------- status


@dataclasses.dataclass(frozen=True)
class Spot:
    category: str  # ai | dev-cache | vm | user | system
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
    """Well-known places where space accumulates on a developer Mac, each with
    the safe way to reclaim it. Only existing paths are reported."""
    lib = HOME / "Library"
    cache = HOME / ".cache"
    return [
        # AI workspace
        Spot(
            "ai",
            "Claude Code transcripts",
            HOME / ".claude/projects",
            f"Claude Code deletes transcripts older than cleanupPeriodDays={claude_cleanup_days()}",
        ),
        Spot(
            "ai",
            "Claude Code file history",
            HOME / ".claude/file-history",
            "checkpoints for /rewind; pruned with transcripts",
        ),
        Spot("ai", "Codex sessions", HOME / ".codex/sessions", "old sessions are safe to archive"),
        Spot(
            "ai",
            "Gemini CLI temp and chats",
            HOME / ".gemini/tmp",
            "per-project chats/checkpoints; archive old project dirs",
        ),
        Spot("ai", "Ollama models", HOME / ".ollama/models", "`ollama list`, `ollama rm <model>`"),
        Spot(
            "ai", "Hugging Face cache", cache / "huggingface", "`hf cache scan` / `hf cache delete`"
        ),
        Spot("ai", "LM Studio models", HOME / ".lmstudio/models", "remove unused models in-app"),
        Spot(
            "ai",
            "treehouse worktree pools",
            HOME / ".treehouse",
            "`diskguard sweep --only treehouse`",
        ),
        Spot(
            "ai",
            "no-mistakes run worktrees",
            HOME / ".no-mistakes/worktrees",
            "managed by the no-mistakes daemon",
        ),
        Spot("ai", "Puppeteer browsers", cache / "puppeteer", "old browser versions accumulate"),
        Spot(
            "ai",
            "Playwright browsers",
            lib / "Caches/ms-playwright",
            "`npx playwright uninstall` drops unused versions",
        ),
        # Dev caches
        Spot("dev-cache", "uv cache", cache / "uv", "`uv cache prune` (sweep caches)"),
        Spot("dev-cache", "npm cache", HOME / ".npm", "`npm cache clean --force` above cap"),
        Spot("dev-cache", "pnpm store", lib / "pnpm", "`pnpm store prune` (sweep caches)"),
        Spot("dev-cache", "pip cache", lib / "Caches/pip", "`pip cache purge` above cap"),
        Spot("dev-cache", "Go build cache", lib / "Caches/go-build", "`go clean -cache` above cap"),
        Spot(
            "dev-cache",
            "Cargo registry",
            HOME / ".cargo/registry",
            "`cargo cache -a` (cargo-cache)",
        ),
        Spot("dev-cache", "Gradle caches", HOME / ".gradle/caches", "safe to delete when idle"),
        Spot("dev-cache", "Homebrew cache", lib / "Caches/Homebrew", "`brew cleanup --prune=30`"),
        Spot(
            "dev-cache", "Xcode DerivedData", XCODE_DERIVED_DATA, "`diskguard sweep --only xcode`"
        ),
        Spot(
            "dev-cache",
            "iOS simulators",
            lib / "Developer/CoreSimulator",
            "`xcrun simctl delete unavailable`",
        ),
        # VMs and containers
        Spot(
            "vm",
            "OrbStack",
            lib / "Group Containers/HUAQ24HBR6.dev.orbstack",
            "`docker system df`; sweep caches prunes old images and build cache",
        ),
        Spot(
            "vm",
            "Docker Desktop",
            lib / "Containers/com.docker.docker",
            "if unused, uninstall; else `docker system prune`",
        ),
        Spot("vm", "Colima", HOME / ".colima", "`colima delete` unused profiles"),
        Spot("vm", "Lima", HOME / ".lima", "`limactl delete` unused instances"),
        Spot("vm", "Tart VMs and images", HOME / ".tart", "`tart list`, `tart prune`"),
        Spot("vm", "UTM", lib / "Containers/com.utmapp.UTM", "remove unused VMs in-app"),
        Spot("vm", "Parallels", HOME / "Parallels", "remove unused VMs in-app"),
        # User data (candidates for `diskguard archive`)
        Spot("user", "Downloads", HOME / "Downloads", "`diskguard candidates` lists cold items"),
        Spot("user", "Movies", HOME / "Movies", "archive to Drive"),
        Spot(
            "user",
            "WhatsApp media",
            lib / "Group Containers/group.net.whatsapp.WhatsApp.shared",
            "WhatsApp > Settings > Storage",
        ),
        Spot("user", "Trash", HOME / ".Trash", "empty Trash"),
    ]


def cmd_report(args: argparse.Namespace) -> int:
    spots = [s for s in known_spots() if s.path.exists()]
    if args.category:
        spots = [s for s in spots if s.category == args.category]
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        measured = list(pool.map(lambda sp: _du_measure(sp.path, timeout=args.timeout), spots))
    rows = sorted(
        ((sp, b, reason) for sp, (b, reason) in zip(spots, measured, strict=True)),
        key=lambda r: -(r[1] or 0),
    )
    rows = [r for r in rows if (r[1] or 0) >= args.min_mib * 1024**2 or r[1] is None]
    clones = (
        sum(len(list(r.glob("code_sign_clone.*"))) for r in chrome_clone_roots())
        if args.category in (None, "ai")
        else 0
    )
    total = sum(b for _, b, _ in rows if b)
    print(
        f"disk: {fmt(free_bytes())} free; {len(rows)} known locations hold {fmt(total)} "
        "(apparent size: APFS clones and sparse images can count more than once)"
    )
    if not rows and not clones:
        print("0 locations above the size floor")
        return 0
    print("category\tsize\tlocation\tpath\thint")
    for sp, b, reason in rows:
        size = fmt(b) if b is not None else reason
        path = str(sp.path).replace(str(HOME), "~")
        print(f"{sp.category}\t{size}\t{sp.label}\t{path}\t{sp.hint}")
    if clones:
        print(
            f"ai\t{clones} dirs\tleaked Chrome code-sign clones\t$TMPDIR/../X\t"
            "`diskguard sweep --only chrome`"
        )
    print("next: `diskguard worktrees`, `diskguard sweep --dry-run`, `diskguard candidates`")
    return 0


def cmd_status(_: argparse.Namespace) -> int:
    free = free_bytes()
    st = os.statvfs("/System/Volumes/Data")
    total = st.f_blocks * st.f_frsize
    level = "LOW" if free < CFG.low_space_gib * GiB else "ok"
    print(
        f"disk: {fmt(free)} free of {fmt(total)} ({level}, alert below {CFG.low_space_gib:g} GiB)"
    )
    clones = sum(len(list(r.glob("code_sign_clone.*"))) for r in chrome_clone_roots())
    print(f"chrome clones: {clones} leaked dirs")
    recs = read_manifest()
    print(f"archives: {len(recs)} on {CFG.remote_base} ({fmt(sum(r.bytes for r in recs))})")
    remote_ok = (
        have("rclone")
        and f"{CFG.remote}:" in run(["rclone", "listremotes"], check=False).stdout.splitlines()
    )
    print(f"remote '{CFG.remote}': {'configured' if remote_ok else 'NOT configured'}")
    cfg_state = "loaded" if CONFIG_PATH.exists() else "defaults (no file)"
    print(
        f"config: {CONFIG_PATH} ({cfg_state}); scan roots: "
        f"{', '.join(str(r).replace(str(HOME), '~') for r in CFG.scan_roots)}"
    )
    agents = [p for p in (HOME / "Library/LaunchAgents").glob("com.diskguard.*.plist")]
    print(f"launchd jobs: {len(agents)} installed")
    print("next: `diskguard report`, `diskguard worktrees`, `diskguard sweep --dry-run`")
    return 0


CONFIG_TEMPLATE = """# diskguard configuration. Every key is optional; defaults shown.
# remote = "gdrive"                 # rclone remote for archives
# remote_root = "MacArchive"        # folder on the remote; archives go to <root>/<host>/
# low_space_gib = 80                # notify, and let `sweep --if-below` act, under this
# worktree_idle_days = 3            # agent worktree must be idle this long to be removed
# artifact_idle_days = 21           # .venv/node_modules/target idle this long are removed
# derived_data_idle_days = 21
# chrome_clone_min_age_min = 10
# npm_cache_cap_gib = 8
# pip_cache_cap_gib = 5
# go_cache_cap_gib = 5
# docker_build_cache_until = "168h"
# docker_image_until = "336h"
# scan_roots = ["~/github"]         # where your repos live (searched two levels deep)
# agent_worktree_markers = ["/.claude/worktrees/", "/.codex/worktrees/", "/.worktrees/"]
# sweeps = ["chrome", "worktrees", "treehouse", "artifacts", "xcode", "caches"]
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


# ---------------------------------------------------------------- launchd

LAUNCH_AGENTS = HOME / "Library/LaunchAgents"
LAUNCHD_PATH = ":".join(
    [
        str(HOME / ".local/bin"),
        str(HOME / "go/bin"),
        str(HOME / ".local/share/mise/shims"),
        f"/etc/profiles/per-user/{os.environ.get('USER', '')}/bin",
        "/nix/var/nix/profiles/default/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
)


def launchd_jobs() -> dict[str, dict[str, object]]:
    # Prefer the installed entry point (uv tool / pipx), which pins a suitable
    # interpreter. Fall back to running this file with python3 from PATH at run
    # time, so a Homebrew upgrade moving sys.executable cannot break the jobs.
    entry = shutil.which("diskguard")
    program = [entry] if entry else ["/usr/bin/env", "python3", str(Path(__file__).resolve())]
    # ProcessType=Interactive and no LowPriorityIO: per launchd.plist(5) only
    # Interactive jobs get no resource limits; Background, LowPriorityIO and
    # Standard (the same as unset) all throttle this job's disk I/O. Measured on
    # an agent-heavy Mac, deleting 26,960 files (20 Chrome-clone-sized trees)
    # from a launchd job: Background+LowPriorityIO did not finish in 4 minutes,
    # Standard took 63 s, Interactive took 2.3 s, so anything throttled lets the
    # sweep fall behind the leak. Nice 10 keeps CPU polite.
    base = {
        "EnvironmentVariables": {"PATH": LAUNCHD_PATH, "HOME": str(HOME)},
        "ProcessType": "Interactive",
        "Nice": 10,
    }
    return {
        "com.diskguard.chrome": {
            **base,
            "ProgramArguments": [*program, "sweep", "--only", "chrome"],
            "StartInterval": 300,
            "StandardOutPath": str(CFG.log_dir / "chrome.out"),
            "StandardErrorPath": str(CFG.log_dir / "chrome.err"),
        },
        "com.diskguard.daily": {
            **base,
            "ProgramArguments": [*program, "sweep"],
            "StartCalendarInterval": {"Hour": 3, "Minute": 30},
            "StandardOutPath": str(CFG.log_dir / "daily.out"),
            "StandardErrorPath": str(CFG.log_dir / "daily.err"),
        },
        "com.diskguard.watch": {
            **base,
            "ProgramArguments": [*program, "sweep", "--if-below", f"{CFG.low_space_gib:g}"],
            "StartInterval": 3600,
            "StandardOutPath": str(CFG.log_dir / "watch.out"),
            "StandardErrorPath": str(CFG.log_dir / "watch.err"),
        },
    }


def cmd_install(args: argparse.Namespace) -> int:
    CFG.log_dir.mkdir(parents=True, exist_ok=True)
    LAUNCH_AGENTS.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    for label, job in launchd_jobs().items():
        plist = LAUNCH_AGENTS / f"{label}.plist"
        run(["launchctl", "bootout", f"{domain}/{label}"], check=False)
        if args.uninstall:
            plist.unlink(missing_ok=True)
            print(f"removed {label}")
            continue
        plist.write_bytes(plistlib.dumps({"Label": label, **job}))
        r = run(["launchctl", "bootstrap", domain, str(plist)], check=False)
        if r.returncode != 0:
            print(f"error: launchctl bootstrap {label}: {r.stderr.strip()}", file=sys.stderr)
            return 1
        print(f"installed {label} -> {plist}")
    if not args.uninstall:
        print(f"logs: {CFG.log_dir}; next: `launchctl kickstart {domain}/com.diskguard.chrome`")
    return 0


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
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("sweep", help="reclaim regenerable space")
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
    rp = sub.add_parser("report", help="where the space is, by category, with how to reclaim it")
    rp.add_argument("--category", choices=["ai", "dev-cache", "vm", "user"])
    rp.add_argument("--min-mib", type=_nonneg_float, default=100, help="hide smaller locations")
    rp.add_argument(
        "--timeout", type=_nonneg_float, default=120, help="per-location sizing timeout (s)"
    )
    rp.set_defaults(func=cmd_report)
    w = sub.add_parser("worktrees", help="list AI-agent worktrees and whether each is removable")
    w.add_argument("--sizes", action="store_true", help="also size each worktree (slower)")
    w.set_defaults(func=cmd_worktrees)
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
    sub.add_parser("archives", help="list archived paths").set_defaults(func=cmd_archives)
    c = sub.add_parser("candidates", help="list cold repos and old downloads")
    c.add_argument("--repo-days", type=_nonneg_float, default=90)
    c.add_argument("--download-days", type=_nonneg_float, default=60)
    c.set_defaults(func=cmd_candidates)
    sub.add_parser("status", help="disk status (default)").set_defaults(func=cmd_status)
    i = sub.add_parser("install", help="install (or --uninstall) the launchd schedule")
    i.add_argument("--uninstall", action="store_true")
    i.set_defaults(func=cmd_install)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")  # file names may not be valid text
    rotate_logs()
    if CONFIG_ERROR and args.cmd != "config":
        print(f"error: invalid config: {CONFIG_ERROR}", file=sys.stderr)
        print(
            f"help: fix {CONFIG_PATH} (see `diskguard config --init` for the format)",
            file=sys.stderr,
        )
        return 2
    return args.func(args) if args.cmd else cmd_status(args)


if __name__ == "__main__":
    sys.exit(main())
