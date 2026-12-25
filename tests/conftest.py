from __future__ import annotations

import contextlib
import json
import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import diskguard as dg

OLD = time.time() - 60 * 86400


def age(path: Path, ts: float = OLD) -> None:
    """Backdate path and, if a directory, everything directly inside it."""
    targets = [path, *path.iterdir()] if path.is_dir() else [path]
    for p in targets:
        os.utime(p, (ts, ts), follow_symlinks=False)


def fake_tool(folder: Path, name: str, script: str) -> None:
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(f"#!/bin/sh\n{script}\n")
    (folder / name).chmod(0o755)


@contextlib.contextmanager
def running(*command: str, cwd: Path | str = "/") -> Iterator[None]:
    """A process that has printed `up`. diskguard remembers open files for a few
    seconds, so forget them whenever a process comes or goes."""
    with subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, text=True) as proc:
        try:
            assert proc.stdout is not None and proc.stdout.readline() == "up\n"
            dg._OPEN_FILES = None
            yield
        finally:
            proc.kill()
            proc.wait()
            dg._OPEN_FILES = None


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway home with its own config, state, logs and local "remote"."""
    home = tmp_path / "home"
    (home / "github").mkdir(parents=True)
    monkeypatch.setattr(dg, "HOME", home)
    monkeypatch.setattr(
        dg,
        "CFG",
        dg.Config(
            remote=":local",
            remote_root=str(tmp_path / "remote"),
            state_dir=tmp_path / "state",
            log_dir=tmp_path / "logs",
            scan_roots=(home / "github",),
            allow_container=True,
        ),
    )
    monkeypatch.setattr(dg, "CONFIG_ERROR", None)
    monkeypatch.setattr(dg, "_OPEN_FILES", None)
    monkeypatch.setattr(dg, "_JSON_MODE", False)
    monkeypatch.setattr(dg, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(dg, "notify", lambda *a: None)
    monkeypatch.setattr(dg, "UPLOAD_BACKOFF_S", 0.0)
    monkeypatch.setattr(dg, "MIRROR_BACKOFF_S", 0.0)
    monkeypatch.setattr(dg, "LAUNCH_AGENTS", home / "Library/LaunchAgents")
    monkeypatch.setattr(dg, "SYSTEM_JOB_SOURCES", ())
    monkeypatch.setattr(dg, "check_scheduled_program", lambda: "")
    monkeypatch.setattr(dg, "SYSTEMD_UNITS", home / ".config/systemd/user")
    fake_tool(tmp_path / "cron", "crontab", "echo 'no crontab for t' >&2; exit 1")
    monkeypatch.setenv("PATH", f"{tmp_path / 'cron'}{os.pathsep}{os.environ['PATH']}")
    for var in ("HF_HOME", "HF_HUB_CACHE", "OLLAMA_MODELS"):
        monkeypatch.delenv(var, raising=False)
    return home


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, text=True, capture_output=True
    ).stdout


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=path)
    git("config", "user.email", "t@example.com", cwd=path)
    git("config", "user.name", "t", cwd=path)
    # Detached auto-maintenance would run inside the repo and make it look in use.
    git("config", "maintenance.auto", "false", cwd=path)
    (path / "README.md").write_text("hi\n")
    git("add", ".", cwd=path)
    git("commit", "-qm", "init", cwd=path)
    return path


def add_worktree(repo: Path, name: str) -> Path:
    wt = repo / ".claude/worktrees" / name
    git("worktree", "add", "-q", "-b", name, str(wt), cwd=repo)
    return wt


def backdate_worktree(wt: Path, ts: float = OLD) -> None:
    gitdir = Path((wt / ".git").read_text().split(":", 1)[1].strip())
    for p in (gitdir / "HEAD", gitdir / "logs/HEAD", wt):
        os.utime(p, (ts, ts))


def run_json(capsys: pytest.CaptureFixture[str], *argv: str, code: int = 0) -> dict[str, Any]:
    capsys.readouterr()
    assert dg.main([*argv, "--json"]) == code
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema_version"] == 1
    assert doc["command"] == argv[0]
    return doc
