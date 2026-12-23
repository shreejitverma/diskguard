"""What a sweep must keep, what it may take, and how it reports trouble."""

from __future__ import annotations

import fcntl
import os
import plistlib
import re
import subprocess
import sys
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import diskguard as dg
from conftest import OLD, add_worktree, age, backdate_worktree, fake_tool, git, make_repo, running


def ignoring_repo(env: Path, *patterns: str) -> Path:
    repo = make_repo(env / "github" / "r")
    (repo / ".gitignore").write_text("\n".join(patterns) + "\n")
    (repo / "package.json").write_text("{}")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "ignore", cwd=repo)
    return repo


SERVER = "import time\nprint('up', flush=True)\ntime.sleep(60)\n"


def job_uses(art: Path, scheduled: str) -> bool:
    art.parent.mkdir(parents=True, exist_ok=True)
    return dg.used_by(dg.project_roots(art), {Path("/")}, scheduled) == "a scheduled job"


# ------------------------------------------------------------ in-use detection


def test_in_use_sees_non_ascii_paths_in_the_c_locale(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """launchd jobs run without LANG, where lsof prints `B\\xc3\\xbcro`."""
    project = tmp_path / "Büro"
    project.mkdir()
    held = project / "notizen.txt"
    for var in ("LANG", "LC_ALL", "LC_CTYPE"):
        monkeypatch.delenv(var, raising=False)
    code = "import sys, time; f = open(sys.argv[1], 'w'); print('up', flush=True); time.sleep(60)"
    with running(sys.executable, "-X", "utf8", "-c", code, str(held), cwd=project):
        assert held.resolve() in dg.open_paths_under(project)
        assert project.resolve() in dg.process_cwds()


def test_open_files_include_working_directories(env: Path, tmp_path: Path) -> None:
    """The check right before a deletion must see a shell that only sits in a folder."""
    project = tmp_path / "project"
    project.mkdir()
    with running(sys.executable, "-c", SERVER, cwd=project):
        assert project.resolve() in dg.open_paths_under(project)


def test_lsof_escapes_are_decoded() -> None:
    assert dg._lsof_names("p1\nn/a/B\\xc3\\xbcro\nn/b\nnpipe\n") == ("/a/Büro", "/b")
    # As lsof on macOS prints folders named back\\slash and lit\\x41.
    assert dg._lsof_names("n/back\\\\slash\nn/lit\\\\x41\n") == ("/back\\slash", "/lit\\x41")


ODD_NAMES = [
    "back\\slash",
    "lit\\x41",
    "caret^A",
    "tab\tx",
    "nl\nx",
    "cr\rx",
    "esc\x01x",
    "zwj\u200dx",
]


@pytest.mark.parametrize("name", [*ODD_NAMES, "new\U0001fae9x"])
@pytest.mark.parametrize("evidence", ["cwd", "command"])
def test_program_in_a_folder_with_an_odd_name_keeps_its_install(
    env: Path, name: str, evidence: str
) -> None:
    """lsof and ps each escape such names in their own way, some beyond recognition."""
    install = idle_install(env / "github" / name)
    by_name = evidence == "command"
    argv = [str(install.parent / "server.js")] if by_name else []
    with running(sys.executable, "-c", SERVER, *argv, cwd="/" if by_name else install.parent):
        assert dg.sweep_stale_artifacts(dry_run=False).removed == 0
    assert install.exists()


@pytest.mark.parametrize("name", ["back\\slash", "lit\\x41", "caret^A", "Büro"])
def test_idle_install_in_a_folder_with_a_clear_name_goes(env: Path, name: str) -> None:
    install = idle_install(env / "github" / name)
    assert dg.sweep_stale_artifacts(dry_run=False).targets == [install]


def test_folder_that_no_listing_shows_reliably_is_kept_with_the_reason(env: Path) -> None:
    install = idle_install(env / "github/nl\nx")
    res = dg.sweep_stale_artifacts(dry_run=False)
    assert install.exists()
    assert any("cannot be told apart in the list of open files" in n for n in res.notes)


@pytest.mark.skipif(sys.version_info < (3, 13), reason="mmap(trackfd=False) needs Python 3.13")
@pytest.mark.parametrize("name", ["plain", "back\\slash", "cr\rx", "nl\nx"])
def test_library_that_is_only_mapped_keeps_its_install(env: Path, name: str) -> None:
    install = idle_install(env / "github" / name)
    library = install / "x.so"
    library.write_bytes(b"\0" * 65536)
    age(install.parent)
    code = (
        "import mmap, os, sys, time\n"
        "fd = os.open('x.so', os.O_RDONLY)\n"
        "m = mmap.mmap(fd, 0, prot=mmap.PROT_READ, trackfd=False)\n"
        "os.close(fd); os.chdir('/'); m[0]; print('up', flush=True); time.sleep(60)\n"
    )
    with running(sys.executable, "-c", code, cwd=install):
        assert dg.sweep_stale_artifacts(dry_run=False).removed == 0


def test_screenshot_with_a_narrow_space_in_its_name_can_be_archived(env: Path) -> None:
    """macOS puts U+202F before PM in the name of every screenshot."""
    shot = env / "Screenshot 2026-01-02 at 3.04.05\u202fPM.png"
    shot.write_bytes(b"x")
    assert dg.archive_one(shot, keep=False, dry_run=True, include_regenerable=False)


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

    res = dg.sweep_stale_artifacts(dry_run=False)

    assert (env / "github/nightly/.venv").exists()
    assert not (env / "github/plain/.venv").exists()
    assert any("used by a scheduled job" in n for n in res.notes)
    assert res.failures == []


def broken_plist(env: Path, tmp_path: Path) -> str:
    path = env / "Library/LaunchAgents/broken.plist"
    path.parent.mkdir(parents=True)
    path.write_text("not a plist")
    return str(path)


def torn_plist(env: Path, tmp_path: Path) -> str:
    path = env / "Library/LaunchAgents/torn.plist"
    path.parent.mkdir(parents=True)
    path.write_bytes(plistlib.dumps({"Label": "job"})[:-20])
    return str(path)


def unreadable_unit(env: Path, tmp_path: Path) -> str:
    path = env / ".config/systemd/user/job.service"
    path.parent.mkdir(parents=True)
    path.write_text("[Service]\n")
    path.chmod(0)
    return str(path)


def unreadable_folder(env: Path, tmp_path: Path) -> str:
    path = env / ".config/systemd/user"
    path.mkdir(parents=True)
    path.chmod(0)
    return str(path)


def denied_crontab(env: Path, tmp_path: Path) -> str:
    fake_tool(tmp_path / "cron", "crontab", "echo 'Operation not permitted' >&2; exit 1")
    return "crontab -l: exit 1: Operation not permitted"


def hung_crontab(env: Path, tmp_path: Path) -> str:
    fake_tool(tmp_path / "cron", "crontab", "exec sleep 30")
    return "timed out"


@pytest.mark.parametrize(
    "source",
    [broken_plist, torn_plist, unreadable_unit, unreadable_folder, denied_crontab, hung_crontab],
)
def test_unreadable_schedule_keeps_installs_and_worktrees_and_fails(
    env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: Callable[[Path, Path], str],
) -> None:
    """The job nobody can read may be the one that runs from this .venv."""
    if source in (unreadable_unit, unreadable_folder) and os.geteuid() == 0:
        pytest.skip("root can read everything")
    project = env / "github/proj"
    for name in (".venv", "__pycache__"):
        (project / name).mkdir(parents=True)
    (project / "pyproject.toml").write_text("")
    age(project)
    wt = add_worktree(make_repo(env / "github/r"), "w")
    backdate_worktree(wt)
    named = source(env, tmp_path)
    real_run = dg.run

    def impatient(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "crontab" and source is hung_crontab:
            kwargs["timeout"] = 0.2
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(dg, "run", impatient)
    try:
        res = dg.sweep_stale_artifacts(dry_run=False)
        assert (project / ".venv").exists()
        assert not (project / "__pycache__").exists()
        assert len(res.failures) == 1 and named in res.failures[0]

        res = dg.sweep_agent_worktrees(dry_run=False)
        assert wt.exists()
        assert len(res.failures) == 1 and named in res.failures[0]
        assert dg.main(["worktrees"]) == 1
        assert named in capsys.readouterr().err
    finally:
        for path in (env / ".config/systemd/user").glob("*"):
            path.chmod(0o644)
        if source is unreadable_folder:
            (env / ".config/systemd/user").chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_system_jobs_are_read_where_allowed_and_tolerated_where_not(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crontab, private = tmp_path / "crontab", tmp_path / "private.plist"
    monkeypatch.setattr(dg, "SYSTEM_JOB_SOURCES", (crontab, private, tmp_path / "absent"))
    crontab.write_text(f"0 * * * * root {env}/github/proj/run.sh\n")
    private.write_text("secret")
    private.chmod(0)
    failures: list[str] = []
    assert job_uses(env / "github/proj/.venv", dg.scheduled_commands(failures))
    assert failures == []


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
    assert dg.worktree_blockers(wt, repo) == expected


def test_worktree_blockers_names_both_sides_of_a_rename_once(env: Path) -> None:
    repo = ignoring_repo(env, "x")
    wt = add_worktree(repo, "w")
    git("mv", "README.md", "READ ME.md", cwd=wt)
    assert dg.worktree_blockers(wt, repo) == ["uncommitted: READ ME.md"]


@pytest.mark.parametrize(
    ("rule", "clear"),
    [
        ("public/data", True),
        ("public", True),
        ("public/da?a", True),
        ("{repo}:public/data", True),
        ("{repo}-other:public/data", False),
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
    monkeypatch.setattr(
        dg, "CFG", dg.dataclasses.replace(dg.CFG, worktree_disposable=(rule.format(repo=repo),))
    )
    assert (dg.worktree_blockers(wt, repo) == []) is clear


@pytest.mark.parametrize(
    "rule", ["*", "**/x", ".*", "[a-z]*", "~/r:*", "/abs", "../up", ":x", "~/r:", "/", "api:data"]
)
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


# ------------------------------------------------------------ findings of the 0.2.0 safety review


@pytest.mark.parametrize(
    ("job", "kept"),
    [
        ("0 * * * * {p}/.venv/bin/python x.py", True),
        ("0 * * * * cd ~/github/proj && .venv/bin/python x.py", True),
        ("0 * * * * $HOME/github/proj/run.sh", True),
        ("ExecStart=%h/github/proj/run.sh", True),
        ("0 * * * * cd github/proj && .venv/bin/python x.py", True),
        ("0 * * * * github/proj/run.sh", True),
        ("0 * * * * ./github/proj/run.sh", True),
        ("0 * * * * {p}-other/run.sh", False),
        ("0 * * * * {p}.old/run.sh", False),
        ("0 * * * * github/proj-other/run.sh", False),
        ("0 * * * * my-github/proj/run.sh", False),
        ("0 * * * * /srv/github/proj/run.sh", False),
        ("0 * * * * ls ~/github", False),
        ("0 * * * * ls ~/", False),
    ],
)
def test_project_of_a_scheduled_job_keeps_its_install(env: Path, job: str, kept: bool) -> None:
    """Jobs rarely spell out the absolute path of the interpreter."""
    project = make_repo(env / "github/proj")
    unit = env / ".config/systemd/user/job.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(job.format(p=project))
    for art in (project / ".venv", project / "sub/node_modules"):
        assert job_uses(art, dg.scheduled_commands([])) is kept


@pytest.mark.parametrize(
    ("name", "job"),
    [
        ("My App", "0 * * * * cd ~/github/My\\ App && .venv/bin/python x.py"),
        ("My App", '0 * * * * "$HOME"/github/"My App"/run.sh'),
        ("My App", "ExecStart=%h/github/My\\x20App/run.sh"),
        ("Büro", "ExecStart=%h/github/B\\xc3\\xbcro/run.sh"),
        ("50% off", 'ExecStart="%h/github/50%% off/run.sh"'),
        ("It's", "0 * * * * ~/github/It\\'s/run.sh"),
    ],
)
def test_escaped_spelling_of_a_path_in_a_job_is_recognised(env: Path, name: str, job: str) -> None:
    unit = env / ".config/systemd/user/job.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(job)
    scheduled = dg.scheduled_commands([])
    assert job_uses(env / "github" / name / ".venv", scheduled)
    assert not job_uses(env / f"github/{name}-other/.venv", scheduled)


@pytest.mark.parametrize("name", ['say "hi"', "back\\slash"])
@pytest.mark.parametrize("shell", [False, True])
def test_path_with_quotes_or_backslashes_in_a_plist_is_recognised(
    env: Path, name: str, shell: bool
) -> None:
    script = str(env / "github" / name / "run.sh")
    agents = env / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    command = ["/bin/sh", "-c", re.sub(r"([^\w/.-])", r"\\\1", script)] if shell else [script]
    (agents / "job.plist").write_bytes(plistlib.dumps({"ProgramArguments": command}))
    assert job_uses(env / "github" / name / ".venv", dg.scheduled_commands([]))


def test_a_job_naming_the_main_checkout_does_not_pin_its_worktrees(env: Path) -> None:
    repo = make_repo(env / "github/r")
    wt = add_worktree(repo, "w")
    assert not job_uses(wt / "node_modules", f"{repo}/run.sh")
    assert job_uses(repo / "node_modules", f"{repo}/run.sh")


def test_a_home_directory_under_git_does_not_pin_every_project(env: Path) -> None:
    (env / ".git").mkdir()
    project = env / "github/loose"
    project.mkdir()
    assert not job_uses(project / ".venv", f"{env}/bin/backup.sh")


@pytest.mark.parametrize("name", ["service", "Büro"])
def test_venv_of_a_running_program_is_kept(
    env: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """.venv/bin/python links to an interpreter elsewhere, so nothing under .venv
    need be open and the working directory can be anywhere. launchd sets no locale,
    and ps then garbles `Büro`."""
    for var in ("LANG", "LC_ALL", "LC_CTYPE"):
        monkeypatch.delenv(var, raising=False)
    project = env / "github" / name
    (project / ".venv/bin").mkdir(parents=True)
    (project / "pyproject.toml").write_text("")
    python = project / ".venv/bin/python"
    python.symlink_to(sys.executable)
    age(project)
    with running(str(python), "-c", SERVER):
        dg.sweep_stale_artifacts(dry_run=False)
        assert python.exists()
    dg.sweep_stale_artifacts(dry_run=False)
    assert not python.exists()


@pytest.mark.parametrize("kind", ["worktree", "plain", "monorepo"])
@pytest.mark.parametrize("evidence", ["command", "cwd"])
def test_running_program_keeps_every_install_of_its_project(
    env: Path, kind: str, evidence: str
) -> None:
    """A Node server closes its modules once loaded, so only its command line or
    working directory tells that it still needs node_modules."""
    if kind == "plain":
        project = env / "github/plain"
        project.mkdir()
    else:
        project = make_repo(env / "github/r")
        if kind == "worktree":
            project = add_worktree(project, "w")
    package = project / "packages/a" if kind == "monorepo" else project
    (package / "node_modules").mkdir(parents=True)
    (package / "package.json").write_text("{}")
    (project / "server.py").write_text(SERVER)
    age(package)
    if kind == "worktree":
        backdate_worktree(project)
    if kind == "monorepo":
        for name in ("HEAD", "logs/HEAD"):
            os.utime(project / ".git" / name, (OLD, OLD))
    by_name = evidence == "command"
    argv = [str(project / "server.py")] if by_name else ["-c", SERVER]
    with running(sys.executable, *argv, cwd="/" if by_name else project):
        res = dg.sweep_stale_artifacts(dry_run=False)
        assert (res.removed, res.failures) == (0, [])
        assert (package / "node_modules").exists()
        assert any("used by a process" in n for n in res.notes)
    assert dg.sweep_stale_artifacts(dry_run=False).removed == 1


def test_program_of_the_main_checkout_or_the_scan_root_does_not_pin_a_worktree(env: Path) -> None:
    repo = ignoring_repo(env, "node_modules")
    (repo / "server.py").write_text(SERVER)
    wt = add_worktree(repo, "w")
    (wt / "node_modules").mkdir()
    (wt / "draft.md").write_text("unsaved work")
    age(wt)
    backdate_worktree(wt)
    with (
        running(sys.executable, str(repo / "server.py"), cwd=repo),
        running(sys.executable, "-c", SERVER, str(env / "github"), cwd=env / "github"),
    ):
        assert dg.sweep_stale_artifacts(dry_run=False).targets == [wt / "node_modules"]


def test_relative_path_on_a_command_line_is_not_taken_for_one_in_the_home_folder(
    env: Path,
) -> None:
    """It is relative to the process's own working directory."""
    project = env / "github/proj"
    (project / "node_modules").mkdir(parents=True)
    (project / "package.json").write_text("{}")
    age(project)
    with running(sys.executable, "-c", SERVER, "github/proj/server.js"):
        assert dg.sweep_stale_artifacts(dry_run=False).removed == 1


def test_worktree_named_relative_to_home_by_a_job_is_kept(env: Path, tmp_path: Path) -> None:
    wt = add_worktree(make_repo(env / "github/r"), "w")
    backdate_worktree(wt)
    line = f"0 * * * * cd {wt.relative_to(env)} && ./run.sh"
    fake_tool(tmp_path / "cron", "crontab", f"echo '{line}'")
    assert dg.sweep_agent_worktrees(dry_run=False).removed == 0
    assert wt.exists()


def test_worktree_that_a_program_was_started_from_is_kept(env: Path) -> None:
    repo = ignoring_repo(env, ".venv")
    (repo / "pyproject.toml").write_text("")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "python", cwd=repo)
    wt = add_worktree(repo, "w")
    python = wt / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    backdate_worktree(wt)
    with running(str(python), "-c", SERVER):
        assert dg.sweep_agent_worktrees(dry_run=False).removed == 0
        assert python.exists()
    assert dg.sweep_agent_worktrees(dry_run=False).removed == 1


def test_only_the_worktree_that_a_scheduled_job_names_is_kept(
    env: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(env / "github/r")
    named, other = add_worktree(repo, "named"), add_worktree(repo, "other")
    for wt in (named, other):
        backdate_worktree(wt)
    jobs = tmp_path / "jobs"
    jobs.write_text(f"0 * * * * {repo}/run.sh\n5 * * * * {named}/.venv/bin/python x.py\n")
    fake_tool(tmp_path / "cron", "crontab", f'cat "{jobs}"')

    assert dg.main(["worktrees"]) == 0
    rows = [line.split("\t") for line in capsys.readouterr().out.splitlines()]
    assert {r[1]: r[3] for r in rows if r[0] == "r"} == {"named": "in-use", "other": "removable"}
    dg.sweep_agent_worktrees(dry_run=False)
    assert named.exists() and not other.exists()


@pytest.mark.parametrize("kind", ["submodule", "deinitialised", "embedded"])
def test_worktree_git_will_not_remove_is_not_called_removable(env: Path, kind: str) -> None:
    """Git refuses these every night, which must not fail every run."""
    repo, library = make_repo(env / "github/r"), make_repo(env / "lib")
    wt = add_worktree(repo, "w")
    if kind == "embedded":
        git("clone", "-q", str(library), "sub", cwd=wt)
        git("-c", "advice.addEmbeddedRepo=false", "add", "sub", cwd=wt)
    else:
        allow = ("-c", "protocol.file.allow=always")
        git(*allow, "submodule", "add", "-q", str(library), "sub", cwd=wt)
    git("commit", "-qm", "sub", cwd=wt)
    if kind == "deinitialised":
        git("submodule", "deinit", "-q", "-f", "sub", cwd=wt)
    backdate_worktree(wt)
    with pytest.raises(subprocess.CalledProcessError):
        git("worktree", "remove", str(wt), cwd=repo)

    res = dg.sweep_agent_worktrees(dry_run=False)

    assert (res.removed, res.failures) == (0, [])
    assert any("submodules" in n for n in res.notes)


def test_submodule_of_a_locked_worktree_keeps_its_install(env: Path) -> None:
    """A submodule's .git is a file too, but the lock is on the worktree."""
    repo, library = make_repo(env / "github/r"), make_repo(env / "lib")
    allow = ("-c", "protocol.file.allow=always")
    git(*allow, "submodule", "add", "-q", str(library), "sub", cwd=repo)
    git("commit", "-qm", "sub", cwd=repo)
    wt = add_worktree(repo, "w")
    git(*allow, "submodule", "update", "-q", "--init", cwd=wt)
    art = wt / "sub/node_modules"
    assert (wt / "sub/.git").is_file()
    assert dg.enclosing_linked_worktree(art) == wt
    backdate_worktree(wt)
    os.utime(wt, (OLD, OLD))
    assert dg._in_idle_agent_worktree(art, time.time())
    git("worktree", "lock", str(wt), cwd=repo)
    assert not dg._in_idle_agent_worktree(art, time.time())


@pytest.mark.parametrize("ref", ["refs/worktree/keep", "refs/bisect/bad"])
def test_commit_named_only_by_a_private_ref_blocks_removal(env: Path, ref: str) -> None:
    """Git deletes per-worktree refs together with the worktree."""
    repo = make_repo(env / "github/r")
    wt = add_worktree(repo, "w")
    git("checkout", "-q", "--detach", cwd=wt)
    git("commit", "-q", "--allow-empty", "-m", "only here", cwd=wt)
    git("update-ref", ref, "HEAD", cwd=wt)
    assert "detached HEAD" in dg.worktree_blockers(wt, repo)[0]
    git("branch", "saved", cwd=wt)
    assert dg.worktree_blockers(wt, repo) == []


def test_unfinished_rebase_blocks_removal(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GIT_SEQUENCE_EDITOR", raising=False)  # it beats sequence.editor
    repo = make_repo(env / "github/r")
    wt = add_worktree(repo, "w")
    git("commit", "-q", "--allow-empty", "-m", "a", cwd=wt)
    git("-c", "sequence.editor=echo break >", "rebase", "-q", "-i", "HEAD~1", cwd=wt)
    assert "rebase in progress" in dg.worktree_blockers(wt, repo)


def test_repository_git_cannot_read_is_a_failure_not_zero_worktrees(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(env / "github/r")
    add_worktree(repo, "w")
    with (repo / ".git/config").open("a") as fh:
        fh.write("[broken\n")
    assert dg.main(["sweep", "--only", "worktrees"]) == 1
    assert "git cannot list the worktrees" in capsys.readouterr().out
    assert dg.main(["worktrees"]) == 1
    assert dg.has_worktrees(repo)
    problems = dg.scan_tree(repo, include_regenerable=False).problems
    assert any("linked worktrees" in p for p in problems)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_unreadable_scan_root_fails_and_inner_folder_is_noted(env: Path) -> None:
    root = env / "github"
    inner = root / "private"
    inner.mkdir()
    inner.chmod(0)
    try:
        res = dg.sweep_stale_artifacts(dry_run=True)
        assert res.failures == [] and "1 folders cannot be read" in res.notes[0]
        root.chmod(0)
        assert "cannot read scan root" in dg.sweep_stale_artifacts(dry_run=True).failures[0]
    finally:
        root.chmod(0o755)
        inner.chmod(0o755)


# ------------------------------------------------------------ spelling of paths


@pytest.fixture
def any_case(env: Path) -> Path:
    """A home whose file system takes ~/projects for ~/Projects, like most Macs."""
    (env / "Projects").mkdir()
    if not (env / "projects").exists():
        pytest.skip("needs a case-insensitive file system")
    return env


def idle_install(project: Path) -> Path:
    (project / ".venv").mkdir(parents=True)
    (project / "pyproject.toml").write_text("")
    age(project)
    return project / ".venv"


@pytest.mark.skipif(not dg.IS_MACOS, reason="other systems compare names exactly")
def test_scan_root_in_another_letter_case_protects_what_is_in_use(
    any_case: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default scan root is ~/projects, and a Mac opens ~/Projects for it."""
    (any_case / "github").rmdir()
    monkeypatch.setattr(
        dg, "CFG", dg.dataclasses.replace(dg.CFG, scan_roots=dg.default_scan_roots())
    )
    root = any_case / "Projects"
    installs = {n: idle_install(root / n) for n in ("cwd", "typed", "command", "job", "idle")}
    wt = add_worktree(make_repo(root / "r"), "w")
    backdate_worktree(wt)
    agents = any_case / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "job.plist").write_bytes(plistlib.dumps({"WorkingDirectory": str(root / "job")}))
    shout = str(any_case / "PROJECTS/Command/server.js")
    with (
        running(sys.executable, "-c", SERVER, cwd=root / "cwd"),
        running(sys.executable, "-c", SERVER, cwd=any_case / "projects/TYPED"),
        running(sys.executable, "-c", SERVER, shout),
        running(sys.executable, "-c", SERVER, cwd=wt),
    ):
        artifacts = dg.sweep_stale_artifacts(dry_run=False)
        worktrees = dg.sweep_agent_worktrees(dry_run=False)
    assert artifacts.failures == worktrees.failures == []
    assert {n for n, venv in installs.items() if not venv.exists()} == {"idle"}
    assert wt.exists()


@pytest.mark.skipif(not dg.IS_MACOS, reason="other systems compare names exactly")
def test_scan_root_in_another_accent_form_protects_what_is_in_use(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    composed, decomposed = (unicodedata.normalize(f, "Büro") for f in ("NFC", "NFD"))
    running_in, scheduled = (idle_install(env / composed / n) for n in ("cwd", "job"))
    monkeypatch.setattr(dg, "CFG", dg.dataclasses.replace(dg.CFG, scan_roots=(env / decomposed,)))
    unit = env / ".config/systemd/user/job.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f"ExecStart=%h/{composed}/job/run.sh")
    with running(sys.executable, "-c", SERVER, cwd=running_in.parent):
        assert dg.sweep_stale_artifacts(dry_run=False).removed == 0
    assert running_in.exists() and scheduled.exists()


def test_archive_of_a_folder_in_use_is_refused_in_any_letter_case(
    any_case: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = any_case / "Projects/Service"
    project.mkdir()
    typed = any_case / "projects/service"
    with running(sys.executable, "-c", SERVER, cwd=project):
        assert not dg.archive_one(typed, keep=False, dry_run=True, include_regenerable=False)
        assert "in use by a running process" in capsys.readouterr().out
    assert dg.archive_one(typed, keep=False, dry_run=True, include_regenerable=False)


def test_letter_case_in_a_job_matters_only_where_the_file_system_ignores_it(env: Path) -> None:
    """On Linux ~/github/App and ~/github/app are two projects."""
    install = idle_install(env / "github/app")
    assert job_uses(install, f"0 * * * * {env}/github/App/run.sh") is dg.IS_MACOS
    assert job_uses(install, f"0 * * * * {env}/github/app/run.sh")


def test_folder_that_cannot_be_located_on_disk_is_kept(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = idle_install(env / "github/web")
    wt = add_worktree(make_repo(env / "github/r"), "w")
    backdate_worktree(wt)
    partial = env / ".ollama/models/blobs/sha256-aa-partial"
    partial.parent.mkdir(parents=True)
    partial.write_text("x")
    os.utime(partial, (OLD, OLD))

    def denied(path: Path) -> Path:
        raise PermissionError(1, "Operation not permitted", str(path))

    monkeypatch.setattr(dg, "on_disk", denied)
    artifacts = dg.sweep_stale_artifacts(dry_run=False)
    worktrees = dg.sweep_agent_worktrees(dry_run=False)
    partials = dg.sweep_partial_downloads(dry_run=False)

    assert install.exists() and wt.exists() and partial.exists()
    assert any(str(install) in n and "cannot inspect" in n for n in artifacts.notes)
    assert any(str(wt) in n and "cannot inspect" in n for n in worktrees.notes)
    assert "Operation not permitted" in partials.failures[0]
    assert dg.main(["archive", "--dry-run", str(install.parent)]) == 1


def test_dangling_link_can_be_archived(env: Path) -> None:
    link = env / "old-link"
    link.symlink_to(env / "gone")
    assert dg.archive_one(link, keep=False, dry_run=True, include_regenerable=False)


def test_main_checkout_reached_through_a_link_is_not_taken_for_a_worktree(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git prints the real path, here one with an agent marker, not the scanned one."""
    repo = make_repo(env / "real/.worktrees/r")
    git("worktree", "add", "-q", "-b", "side", str(env / "side"), cwd=repo)
    for path in (repo / ".git/HEAD", repo / ".git/logs/HEAD", repo):
        os.utime(path, (OLD, OLD))
    (env / "link").symlink_to(env / "real/.worktrees")
    monkeypatch.setattr(dg, "CFG", dg.dataclasses.replace(dg.CFG, scan_roots=(env / "link",)))
    res = dg.sweep_agent_worktrees(dry_run=False)
    assert (res.removed, res.skipped, res.failures) == (0, 0, [])
