"""What a sweep must keep, what it may take, and how it reports trouble."""

from __future__ import annotations

import fcntl
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

import pytest

import diskguard as dg
from conftest import OLD, add_worktree, age, backdate_worktree, git, make_repo


def ignoring_repo(env: Path, *patterns: str) -> Path:
    repo = make_repo(env / "github" / "r")
    (repo / ".gitignore").write_text("\n".join(patterns) + "\n")
    (repo / "package.json").write_text("{}")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "ignore", cwd=repo)
    return repo


# ------------------------------------------------------------ in-use detection


def test_in_use_sees_non_ascii_paths_in_the_c_locale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """launchd jobs run without LANG, where lsof prints `B\\xc3\\xbcro`."""
    project = tmp_path / "Büro"
    project.mkdir()
    held = project / "notizen.txt"
    for var in ("LANG", "LC_ALL", "LC_CTYPE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(dg, "_OPEN_FILES", None)
    code = "import sys, time; f = open(sys.argv[1], 'w'); print('up', flush=True); time.sleep(60)"
    with subprocess.Popen(
        [sys.executable, "-X", "utf8", "-c", code, str(held)],
        cwd=project,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stdout is not None and proc.stdout.readline() == "up\n"
            assert held.resolve() in dg.open_paths_under(project, max_age=0)
            assert project.resolve() in dg.process_cwds()
        finally:
            proc.kill()


def test_lsof_escapes_are_decoded() -> None:
    assert dg._lsof_names("p1\nn/a/B\\xc3\\xbcro\nn/b\nnpipe\n") == ("/a/Büro", "/b")


def test_artifact_open_in_a_process_is_kept(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A daemon started from a venv with cwd / is invisible to the cwd check."""
    project = env / "github" / "daemon"
    (project / ".venv/lib").mkdir(parents=True)
    (project / "pyproject.toml").write_text("")
    age(project)
    lib = (project / ".venv/lib/x.so").resolve()
    monkeypatch.setattr(dg, "open_files", lambda max_age=60.0: (str(lib),))

    res = dg.sweep_stale_artifacts(dry_run=False)

    assert (project / ".venv").exists()
    assert res.removed == 0
    assert any("used by a process" in n for n in res.notes)


def test_artifact_named_by_a_launch_agent_is_kept(env: Path) -> None:
    for name in ("nightly", "plain"):
        (env / "github" / name / ".venv").mkdir(parents=True)
        (env / "github" / name / "pyproject.toml").write_text("")
        age(env / "github" / name)
    agents = env / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    python = env / "github/nightly/.venv/bin/python"
    (agents / "job.plist").write_bytes(
        plistlib.dumps({"Label": "job", "ProgramArguments": [str(python), "run.py"]})
    )
    (agents / "broken.plist").write_text("not a plist")

    res = dg.sweep_stale_artifacts(dry_run=False)

    assert (env / "github/nightly/.venv").exists()
    assert not (env / "github/plain/.venv").exists()
    assert any("used by a scheduled job" in n for n in res.notes)


# ------------------------------------------------------------ worktrees


def test_worktree_with_only_generated_ignored_files_is_removed(env: Path) -> None:
    repo = ignoring_repo(env, "*.tsbuildinfo", "next-env.d.ts", "node_modules")
    wt = add_worktree(repo, "web")
    (wt / "tsconfig.tsbuildinfo").write_text("{}")
    (wt / "next-env.d.ts").write_text("//")
    shared = env / "shared_modules"
    shared.mkdir()
    (shared / "keep.js").write_text("x")
    (wt / "node_modules").symlink_to(shared)
    # ruff writes `*` into .ruff_cache/.gitignore, so git lists its contents.
    (wt / ".ruff_cache/0.1").mkdir(parents=True)
    (wt / ".ruff_cache/.gitignore").write_text("*\n")
    (wt / ".ruff_cache/CACHEDIR.TAG").write_text("x")
    (wt / ".ruff_cache/0.1/data").write_text("x")
    backdate_worktree(wt)

    res = dg.sweep_agent_worktrees(dry_run=False)

    assert (res.removed, res.notes[0].startswith("removed")) == (1, True), res
    assert not wt.exists()
    assert (shared / "keep.js").exists()


@pytest.mark.parametrize(
    ("ignored", "blocked"),
    [
        (".env", True),
        ("public/data/items.json", True),
        ("sub/next-env.d.ts", True),  # no package.json beside it
        ("Büro notes.txt", True),  # git quotes such names unless -z is used
        ("a b/.ruff_cache/x", False),
    ],
)
def test_worktree_blockers_for_ignored_entries(env: Path, ignored: str, blocked: bool) -> None:
    repo = ignoring_repo(env, *(["/" + ignored] if "ruff" not in ignored else [".ruff_cache"]))
    wt = add_worktree(repo, "w")
    (wt / ignored).parent.mkdir(parents=True, exist_ok=True)
    (wt / ignored).write_text("x")
    expected = [f"ignored data: {ignored}"] if blocked else []
    assert dg.worktree_blockers(wt, "r") == expected


def test_worktree_blockers_names_both_sides_of_a_rename_once(env: Path) -> None:
    repo = ignoring_repo(env, "x")
    wt = add_worktree(repo, "w")
    git("mv", "README.md", "READ ME.md", cwd=wt)
    assert dg.worktree_blockers(wt, "r") == ["uncommitted: READ ME.md"]


@pytest.mark.parametrize(
    ("rule", "clear"),
    [
        ("public/data", True),
        ("public", True),
        ("pub*/da?a", True),
        ("r:public/data", True),
        ("other:public/data", False),
        ("public/data/deeper", False),  # narrower than what git reports as ignored
        ("data", False),  # anchored at the worktree root
    ],
)
def test_declared_disposable_output_unblocks_only_what_it_names(
    env: Path, monkeypatch: pytest.MonkeyPatch, rule: str, clear: bool
) -> None:
    repo = ignoring_repo(env, "public/data")
    wt = add_worktree(repo, "w")
    (wt / "public/data").mkdir(parents=True)
    (wt / "public/data/items.json").write_text("x")
    monkeypatch.setattr(dg, "CFG", dg.dataclasses.replace(dg.CFG, worktree_disposable=(rule,)))
    assert (dg.worktree_blockers(wt, "r") == []) is clear


@pytest.mark.parametrize("rule", ["*", "**/x", "r:*", "/abs", "../up", ":x", "r:", "/"])
def test_overbroad_disposable_rules_are_config_errors(tmp_path: Path, rule: str) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'worktree_disposable = ["{rule}"]\n')
    with pytest.raises(dg.ConfigError, match="worktree_disposable"):
        dg.load_config(cfg, env={})


@pytest.mark.parametrize(
    ("case", "removed"), [("idle", True), ("locked", False), ("active", False), ("cwd", False)]
)
def test_dependencies_of_a_kept_worktree_go_once_its_agent_is_gone(
    env: Path, monkeypatch: pytest.MonkeyPatch, case: str, removed: bool
) -> None:
    """The worktree holds uncommitted work and must stay. Its install need not,
    and goes after worktree_idle_days (3) rather than artifact_idle_days (21)."""
    repo = ignoring_repo(env, "node_modules")
    wt = add_worktree(repo, "w")
    (wt / "node_modules").mkdir()
    (wt / "draft.md").write_text("unsaved work")
    five_days_ago = time.time() - 5 * 86400
    age(wt, five_days_ago)
    backdate_worktree(wt, time.time() if case == "active" else five_days_ago)
    if case == "locked":
        git("worktree", "lock", str(wt), cwd=repo)
    (wt / "docs").mkdir()
    os.utime(wt, (five_days_ago, five_days_ago))
    cwds = {wt / "docs"} if case == "cwd" else {Path("/")}
    monkeypatch.setattr(dg, "process_cwds", lambda: cwds)

    dg.sweep_agent_worktrees(dry_run=False)
    dg.sweep_stale_artifacts(dry_run=False)

    assert (wt / "draft.md").read_text() == "unsaved work"
    assert (wt / "node_modules").exists() is not removed


# ------------------------------------------------------------ failures, locks, logs


def fake_tool(folder: Path, name: str, script: str) -> None:
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(f"#!/bin/sh\n{script}\n")
    (folder / name).chmod(0o755)


def test_cache_tools_run_in_home_and_failures_fail_the_run(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """pnpm writes a probe file to its working directory. launchd starts jobs in
    the read-only /, so every scheduled prune failed, and the run still exited 0."""
    tools = tmp_path / "bin"
    fake_tool(tools, "pnpm", 'pwd > "$PNPM_CWD"')
    fake_tool(tools, "uv", "echo cache is locked >&2; exit 7")
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    monkeypatch.setenv("PNPM_CWD", str(tmp_path / "cwd"))
    monkeypatch.chdir("/")

    assert dg.main(["sweep", "--only", "caches"]) == 1

    assert Path((tmp_path / "cwd").read_text().strip()).resolve() == env.resolve()
    out = capsys.readouterr().out
    assert "FAILED uv cache prune: exit 7 - cache is locked" in out
    assert "pnpm store: ok" in out


def test_treehouse_note_is_its_summary_not_an_arbitrary_tree(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = tmp_path / "bin"
    fake_tool(
        tools,
        "treehouse",
        "echo '\U0001f333 No stale worktrees to prune across 21 pools.'\n"
        "echo '\U0001f333 Skipped 1 unsafe idle worktrees:'\n"
        "echo '  11  HEAD not merged  ~/.treehouse/x/11'",
    )
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    assert dg.sweep_treehouse(dry_run=True).notes == [
        "No stale worktrees to prune across 21 pools.",
        "Skipped 1 unsafe idle worktrees:",
    ]


def test_sweep_already_running_elsewhere_is_skipped(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(
        dg,
        "SWEEPS",
        {n: lambda dry, n=n: ran.append(n) or dg.Result(n) for n in dg.SWEEP_NAMES},
    )
    lock = dg.CFG.state_dir / "locks/chrome.lock"
    lock.parent.mkdir(parents=True)
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert dg.main(["sweep", "--only", "chrome,xcode"]) == 0
    assert ran == ["xcode"]
    assert "already running" in capsys.readouterr().out
    assert dg.main(["sweep", "--only", "chrome"]) == 0
    assert ran == ["xcode", "chrome"]


def test_sweep_still_runs_when_no_lock_can_be_created(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The state folder cannot be written on a full disk, when sweeping matters most."""
    ran: list[bool] = []
    monkeypatch.setattr(
        dg, "SWEEPS", dict.fromkeys(dg.SWEEP_NAMES, lambda d: ran.append(d) or dg.Result("x"))
    )
    dg.CFG.state_dir.write_text("a file where the folder should be")
    assert dg.main(["sweep", "--only", "chrome"]) == 0
    assert ran == [False]


def test_free_space_lost_to_other_processes_is_not_negative_reclaim() -> None:
    assert dg.describe_change(3 * dg.GiB, 2 * dg.GiB).endswith("(1.0 GiB used by other processes)")
    assert dg.describe_change(2 * dg.GiB, 3 * dg.GiB).endswith("(1.0 GiB reclaimed)")


def test_logs_rotate_above_the_cap_and_keep_one_generation(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dg, "LOG_MAX_BYTES", 100)
    dg.CFG.log_dir.mkdir()
    big, small = dg.CFG.log_dir / "chrome.out", dg.CFG.log_dir / "diskguard.log"
    big.write_text("x" * 101)
    small.write_text("short")
    dg.rotate_logs()
    assert not big.exists() and (dg.CFG.log_dir / "chrome.out.1").stat().st_size == 101
    assert small.read_text() == "short"


def test_undecodable_file_names_do_not_break_logging(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dg.main(["status"])
    dg.log("kept " + os.fsdecode(b"/x/\xff.txt"))
    assert "\\udcff" in (dg.CFG.log_dir / "diskguard.log").read_text()


def test_old_is_older_than_every_default_threshold() -> None:
    assert dg.age_days(OLD) > max(dg.CFG.artifact_idle_days, dg.CFG.worktree_idle_days)
