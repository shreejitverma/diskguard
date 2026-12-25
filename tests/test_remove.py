"""Finished worktrees: telling what is merged, and `diskguard remove`."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

import diskguard as dg
from conftest import OLD, add_worktree, backdate_worktree, git, make_repo, run_json, running


def commit(cwd: Path, name: str, text: str = "x\n") -> None:
    (cwd / name).write_text(text)
    git("add", "-A", cwd=cwd)
    git("-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", name, cwd=cwd)


def beside(repo: Path, name: str, *, idle: bool = True) -> Path:
    """A hand-made worktree in <repo>-wt/, on a branch of the same name."""
    wt = repo.with_name(f"{repo.name}-wt") / name
    git("worktree", "add", "-q", "-b", name, str(wt), cwd=repo)
    if idle:
        backdate_worktree(wt)
    return wt


def ignore(repo: Path, *patterns: str) -> None:
    (repo / ".git/info").mkdir(exist_ok=True)
    (repo / ".git/info/exclude").write_text("".join(f"{p}\n" for p in patterns))


def branches(repo: Path) -> set[str]:
    return set(git("branch", "--format=%(refname:short)", cwd=repo).split())


def actions(doc: dict[str, Any]) -> dict[str, str]:
    """What `remove --json` did with each worktree, by folder name."""
    return {Path(w["path"]).name: "removed" for w in doc["removed"]} | {
        Path(w["path"]).name: w["reason"] for w in doc["kept"]
    }


# ------------------------------------------------------------ merged or not


def test_merged_work_is_recognised_however_it_landed(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """GitHub merges by merge commit, squash or rebase; only the first keeps the ids."""
    repo = make_repo(env / "github/r")
    trees = {n: beside(repo, n) for n in ("merge", "squash", "rebase", "open", "part", "empty")}
    for name in ("merge", "squash", "rebase", "open", "part"):
        for i in (1, 2):
            commit(trees[name], f"{name}{i}")
    commit(repo, "elsewhere")
    git("merge", "-q", "--no-ff", "-m", "m", "merge", cwd=repo)
    git("merge", "-q", "--squash", "squash", cwd=repo)
    git("commit", "-qm", "squashed", cwd=repo)
    git("cherry-pick", "rebase~1", "rebase", "part~1", cwd=repo)
    # What landed may have been edited since, so comparing the files would not do.
    commit(repo, "squash1", "edited later\n")
    before = git("count-objects", "-v", cwd=repo)

    (folder,) = run_json(capsys, "worktrees")["other_worktrees"]

    merged = {w["branch"]: w["merged_into"] for w in folder["worktrees"]}
    done = dict.fromkeys(("merge", "squash", "rebase", "empty"), "main")
    assert merged == {**done, "open": None, "part": None}
    assert git("count-objects", "-v", cwd=repo) == before  # a read-only command


def test_work_inside_a_merge_commit_is_not_taken_for_merged(env: Path) -> None:
    """`git cherry` skips merge commits, so changes made while merging would go unseen."""
    repo = make_repo(env / "github/r")
    wt, side = beside(repo, "w"), beside(repo, "side")
    commit(wt, "landed")
    commit(side, "landed-too")
    commit(repo, "other")
    git("cherry-pick", "w", "side", cwd=repo)
    git("merge", "-q", "--no-ff", "--no-commit", "side", cwd=wt)
    commit(wt, "only-here")
    assert {line[0] for line in git("cherry", "main", "w", cwd=repo).splitlines()} == {"-"}

    (tree,) = [t for t in dg.list_worktrees(repo) if t.branch == "w"]
    assert dg.merged_into(tree, dg.base_branches(repo)) is None


def test_a_change_that_differs_in_whitespace_only_is_not_the_same(env: Path) -> None:
    """git ignores whitespace when it pairs commits, and Python does not."""
    repo = make_repo(env / "github/r")
    wt = beside(repo, "w")
    commit(wt, "a.py", "if a:\n    b()\n    c()\n")
    commit(repo, "a.py", "if a:\n    b()\nc()\n")
    assert git("cherry", "main", "w", cwd=repo).startswith("- ")
    (tree,) = dg.list_worktrees(repo)[1:]
    assert dg.merged_into(tree, dg.base_branches(repo)) is None


def test_merged_is_judged_by_the_default_branch_of_origin(env: Path, tmp_path: Path) -> None:
    upstream = make_repo(tmp_path / "upstream")
    git("branch", "-m", "trunk", cwd=upstream)
    repo = env / "github/r"
    git("clone", "-q", str(upstream), str(repo), cwd=tmp_path)
    wt = beside(repo, "w")
    commit(wt, "new")
    (tree,) = dg.list_worktrees(repo)[1:]
    assert dg.merged_into(tree, dg.base_branches(repo)) is None

    git("fetch", "-q", str(repo), "w:w", cwd=upstream)
    git("merge", "-q", "--no-ff", "-m", "m", "w", cwd=upstream)
    git("fetch", "-q", cwd=repo)
    assert dg.merged_into(tree, dg.base_branches(repo)) == "origin/trunk"


def test_a_worktree_of_main_is_not_merged_into_itself(env: Path) -> None:
    repo = make_repo(env / "github/r")
    git("checkout", "-q", "-b", "dev", cwd=repo)
    git("worktree", "add", "-q", str(env / "github/r-main"), "main", cwd=repo)
    (tree,) = dg.list_worktrees(repo)[1:]
    assert tree.branch == "main"
    assert dg.merged_into(tree, dg.base_branches(repo)) is None


# ------------------------------------------------------------ remove


def test_remove_takes_finished_worktrees_and_keeps_every_branch(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(env / "github/r")
    ignore(repo, "data")
    names = ("done", "dirty", "ignored", "open", "locked", "used")
    trees = {n: beside(repo, n) for n in names}
    beside(repo, "recent", idle=False)
    outside = add_worktree(repo, "agent")
    (trees["dirty"] / "note").write_text("x")
    (trees["ignored"] / "data").write_text("x")
    commit(trees["open"], "work")
    git("worktree", "lock", str(trees["locked"]), cwd=repo)
    for wt in (*trees.values(), outside):
        backdate_worktree(wt)
    expected = {
        "done": "removed",
        "dirty": "unsafe",
        "ignored": "unsafe",
        "open": "unmerged",
        "locked": "locked",
        "used": "in-use",
        "recent": "recent",
    }
    folder = str(env / "github/r-wt")
    with running("sh", "-c", "echo up; exec sleep 60", cwd=trees["used"]):
        planned = run_json(capsys, "remove", "--dry-run", folder)
        assert planned["dry_run"] is True
        assert actions(planned) == expected
        assert planned["removed"][0]["bytes"] > 0
        assert all(wt.exists() for wt in trees.values())

        assert actions(run_json(capsys, "remove", folder)) == expected

    assert not trees["done"].exists()
    assert all(wt.exists() for n, wt in trees.items() if n != "done")
    assert outside.exists()  # not under the path that was named
    assert branches(repo) == {"main", "agent", "recent", *names}
    assert run_json(capsys, "history")["sweeps"]["remove"]["removed"] == 1


def test_remove_widens_only_as_told(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(env / "github/r")
    ignore(repo, "build", ".env")
    built, secret, opened, fresh = (beside(repo, n) for n in ("built", "secret", "open", "fresh"))
    for wt in (built, secret):
        (wt / "build").mkdir()
        (wt / "build/x").write_text("x")
    (secret / ".env").write_text("KEY=1")
    commit(opened, "work")
    for wt in (built, secret, opened):
        backdate_worktree(wt)
    os.utime(fresh)
    folder = str(env / "github/r-wt")

    assert actions(run_json(capsys, "remove", folder))["built"] == "unsafe"
    doc = run_json(capsys, "remove", "--discard", "build", folder)
    assert actions(doc) == {
        "built": "removed",
        "secret": "unsafe",
        "open": "unmerged",
        "fresh": "recent",
    }
    (kept,) = [w for w in doc["kept"] if w["branch"] == "secret"]
    assert kept["blockers"] == ["ignored data: .env"]

    doc = run_json(capsys, "remove", "--unmerged", "--idle-days", "0", folder)
    assert actions(doc) == {"secret": "unsafe", "open": "removed", "fresh": "removed"}
    assert git("log", "-1", "--format=%s", "open", cwd=repo).strip() == "work"


def test_remove_says_when_it_did_not_do_what_was_named(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(env / "github/r")
    dirty = beside(repo, "dirty")
    (dirty / "note").write_text("x")
    pooled = env / ".treehouse/r/1"
    git("worktree", "add", "-q", "--detach", str(pooled), cwd=repo)
    backdate_worktree(dirty)
    backdate_worktree(pooled)

    run_json(capsys, "remove", str(dirty), code=1)
    run_json(capsys, "remove", str(dirty.parent), code=0)
    for argv, message in (
        ([str(repo / "README.md")], "no worktree"),
        ([str(env / "missing")], "no worktree"),
        ([str(pooled)], "treehouse"),
        (["--discard", "*", str(dirty)], "--discard"),
        (["--discard", "../x", str(dirty)], "--discard"),
    ):
        assert dg.main(["remove", *argv]) == 2
        assert message in capsys.readouterr().err
    assert dirty.exists() and pooled.exists() and (repo / "README.md").exists()

    # Naming the repository means its linked worktrees, never the checkout itself.
    done = add_worktree(repo, "done")
    backdate_worktree(done)
    assert actions(run_json(capsys, "remove", str(repo))) == {"done": "removed"}
    assert (repo / "README.md").exists()


def test_remove_accepts_a_path_through_a_link(
    env: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(env / "github/r")
    done = beside(repo, "done")
    (tmp_path / "link").symlink_to(done.parent)
    assert actions(run_json(capsys, "remove", str(tmp_path / "link"))) == {"done": "removed"}
    assert not done.exists()


@pytest.mark.parametrize("dry_run", [True, False])
def test_remove_tells_which_folders_are_missing(
    env: Path, tmp_path: Path, dry_run: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """Deleted by hand or on a disk that is not mounted: nothing was checked, so it is
    neither removed nor finished, and git keeps its record."""
    repo = make_repo(env / "github/r")
    done, gone = beside(repo, "done"), beside(repo, "gone")
    gone.rename(tmp_path / "elsewhere")
    flags = ["--dry-run"] if dry_run else []

    doc = run_json(capsys, "remove", *flags, str(gone), code=1)
    assert doc["removed"] == doc["kept"] == doc["errors"] == []
    (note,) = doc["notes"]
    assert str(gone) in note and "missing" in note

    assert dg.main(["remove", *flags, str(gone.parent)]) == 0  # not named itself
    captured = capsys.readouterr()
    assert "remove" in captured.out and " 1 of 2 worktrees" in captured.out
    assert str(gone) in captured.err and str(done) not in captured.err
    assert done.exists() == dry_run
    assert str(gone) in git("worktree", "list", cwd=repo)


def test_remove_waits_for_no_sweep(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    done = beside(make_repo(env / "github/r"), "done")
    with dg.sweep_lock("worktrees") as acquired:
        assert acquired
        assert dg.main(["remove", str(done)]) == 1
        assert "sweep is running" in capsys.readouterr().err
        (error,) = run_json(capsys, "remove", str(done), code=1)["errors"]
        assert "sweep is running" in error
        assert dg.main(["remove", "--dry-run", str(done)]) == 0
    assert done.exists()


def test_remove_says_in_json_that_a_repo_cannot_be_read(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The path may well be a worktree of that repository, so this is no wrong usage."""
    repo = make_repo(env / "github/r")
    done = beside(repo, "done")
    (repo / ".git/config").write_text("[broken")
    unread, unmatched = run_json(capsys, "remove", str(done), code=1)["errors"]
    assert f"cannot list the worktrees of {repo}" in unread
    assert str(done) in unmatched
    assert done.exists()


def test_remove_text_ends_in_what_to_do_next(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(env / "github/r")
    ignore(repo, "build")
    done, built, opened = (beside(repo, n) for n in ("done", "built", "open"))
    (built / "build").write_text("x")
    commit(opened, "work")
    beside(repo, "recent", idle=False)
    for wt in (done, built, opened):
        backdate_worktree(wt)

    assert dg.main(["remove", "--dry-run", str(done.parent)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("would remove 1 of 4 worktrees (")
    assert "without --dry-run" in out and "--idle-days" in out and "--unmerged" in out
    assert "1 ignored paths hold worktrees back" in out and "--discard" in out

    assert dg.main(["remove", str(done.parent)]) == 0
    out = capsys.readouterr().out
    progress, summary, _, *rest = out.splitlines()
    assert progress.endswith(f"removed {done} (branch done kept)")
    assert summary == "removed 1 of 4 worktrees; every branch is kept"
    assert [row.split("\t")[0] for row in rest[:3]] == [
        "kept: unsafe",
        "kept: unmerged",
        "kept: recent",
    ]
    assert "free: " in out and "without --dry-run" not in out


def cli(env: Path, *command: str) -> subprocess.CompletedProcess[str]:
    """Run a command that has {dg} for the real program, in a process of its own."""
    config = env / "config.toml"
    config.write_text(
        f'scan_roots = ["{env / "github"}"]\nstate_dir = "{env / "state"}"\n'
        f'log_dir = "{env / "logs"}"\nallow_container = true\n'
    )
    program = f"{sys.executable} {Path(dg.__file__)}"
    return subprocess.run(
        [part.replace("{dg}", program) for part in command],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "HOME": str(env), "DISKGUARD_CONFIG": str(config)},
    )


@pytest.mark.parametrize("wrapped", [False, True])
def test_naming_a_worktree_to_diskguard_is_not_using_it(env: Path, wrapped: bool) -> None:
    """The shell hands over the full path, and agents wrap the command in `zsh -c`."""
    done = beside(make_repo(env / "github/r"), "done")
    if wrapped:
        r = cli(env, "sh", "-c", f"{{dg}} remove {done}; exit $?")
    else:
        r = cli(env, sys.executable, str(Path(dg.__file__)), "remove", str(done))
    assert r.returncode == 0, r.stdout + r.stderr
    assert not done.exists()


def test_remove_keeps_the_worktree_that_diskguard_runs_from(env: Path) -> None:
    """Only what follows the script is ignored, not the path of the script itself."""
    done = beside(make_repo(env / "github/r"), "done")
    ignore(env / "github/r", "tool.py")
    (done / "tool.py").write_text(Path(dg.__file__).read_text())
    backdate_worktree(done)
    script = os.path.relpath(done / "tool.py", env)
    call = f"cd {env}; {sys.executable} {script} remove --discard tool.py {done}; exit $?"
    r = cli(env, "sh", "-c", call)
    assert r.returncode == 1 and "kept: in-use" in r.stdout, r.stdout + r.stderr
    assert done.exists()


def test_a_sweep_keeps_a_worktree_that_its_own_command_line_names(env: Path) -> None:
    """Only `remove` is given worktrees as arguments."""
    wt = add_worktree(make_repo(env / "github/r"), "w")
    backdate_worktree(wt)
    r = cli(env, "sh", "-c", f": {wt}; {{dg}} sweep --only worktrees; exit $?")
    assert r.returncode == 0, r.stdout + r.stderr
    assert wt.exists()
    r = cli(env, "sh", "-c", "{dg} sweep --only worktrees; exit $?")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not wt.exists()


def test_a_sweep_keeps_the_environment_it_runs_from(env: Path) -> None:
    project = env / "github/p"
    (project / ".venv/bin").mkdir(parents=True)
    (project / "pyproject.toml").write_text("")
    (project / "uv.lock").write_text("")
    (project / ".venv/pyvenv.cfg").write_text("")
    (project / ".venv/bin/tool.py").write_text(Path(dg.__file__).read_text())
    for path in sorted(project.rglob("*"), reverse=True):
        os.utime(path, (OLD, OLD))
    os.utime(project, (OLD, OLD))
    sweep = ("sweep", "--only", "artifacts", "--dry-run")
    r = cli(env, sys.executable, str(project / ".venv/bin/tool.py"), *sweep)
    assert f"kept {project / '.venv'}: its project is used by a process" in r.stdout, r.stdout
    r = cli(env, "sh", "-c", f"{{dg}} {' '.join(sweep)}; exit $?")
    assert f"would remove {project / '.venv'}" in r.stdout, r.stdout


@pytest.mark.parametrize("command", ["remove", "sweep"])
def test_a_worktree_that_was_moved_away_can_still_be_repaired(
    env: Path, tmp_path: Path, command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its folder is missing for now, as on a disk that is not mounted. Without the record
    of git, commits on a detached HEAD would be lost."""
    repo = make_repo(env / "github/r")
    done, moved = add_worktree(repo, "done"), add_worktree(repo, "moved")
    git("checkout", "-q", "--detach", cwd=moved)
    commit(moved, "only-here")
    backdate_worktree(done)
    moved.rename(tmp_path / "moved")
    argv = ["remove", str(done)] if command == "remove" else ["sweep", "--only", "worktrees"]
    assert dg.main(argv) == 0
    assert not done.exists()
    assert str(done) not in git("worktree", "list", cwd=repo)
    git("worktree", "repair", str(tmp_path / "moved"), cwd=repo)
    assert git("log", "-1", "--format=%s", cwd=tmp_path / "moved").strip() == "only-here"


def test_a_program_that_names_the_worktree_and_runs_diskguard_still_uses_it(env: Path) -> None:
    """An agent told to work on a worktree may call diskguard itself."""
    done = beside(make_repo(env / "github/r"), "done")
    agent = "import subprocess, sys; sys.exit(subprocess.run(sys.argv[2:]).returncode)"
    call = [sys.executable, str(Path(dg.__file__)), "remove", str(done)]
    r = cli(env, sys.executable, "-c", agent, str(done), *call)
    assert r.returncode == 1 and "kept: in-use" in r.stdout
    assert done.exists()


def test_remove_that_stops_halfway_tells_what_is_gone(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(env / "github/r")
    trees = [beside(repo, n) for n in ("a", "b", "c")]
    real, calls = dg.process_commands, iter(range(9))

    def failing(**kwargs: bool) -> str:
        if next(calls) == 2:
            raise RuntimeError("ps failed")
        return real(**kwargs)

    monkeypatch.setattr(dg, "process_commands", failing)
    doc = run_json(capsys, "remove", str(trees[0].parent), code=1)
    assert actions(doc) == {"a": "removed", "b": "removed"}
    assert doc["errors"] == ["stopped after 2 of 3 worktrees: ps failed"]
    assert [wt.exists() for wt in trees] == [False, False, True]
    assert run_json(capsys, "history")["sweeps"]["remove"]["removed"] == 2


def test_a_repo_whose_branches_cannot_be_listed_has_nothing_merged(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    done = beside(make_repo(env / "github/r"), "done")
    real = dg.run

    def slow(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "for-each-ref" in cmd:
            raise subprocess.TimeoutExpired(cmd, 60)
        return real(cmd, **kwargs)

    monkeypatch.setattr(dg, "run", slow)
    assert actions(run_json(capsys, "remove", str(done.parent))) == {"done": "unmerged"}


# ------------------------------------------------------------ listing and rules


def test_folder_of_worktrees_shows_merged_and_ready_with_the_command(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(env / "github/r")
    done = beside(repo, "done")
    dirty = beside(repo, "dirty")
    opened = beside(repo, "open")
    (dirty / "note").write_text("x")
    commit(opened, "work")
    for wt in (dirty, opened):
        backdate_worktree(wt)

    assert dg.main(["worktrees"]) == 0
    out = capsys.readouterr().out
    (row,) = [line for line in out.splitlines() if line.endswith("github/r-wt")]
    assert row.split("\t")[1:4] == ["3", "2", "1"]  # worktrees, merged, ready
    assert f"diskguard remove --dry-run {done.parent}" in out


def test_no_rule_is_suggested_for_secrets_or_state(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Following the old hint could declare .env disposable, and a sweep would take it."""
    repo = make_repo(env / "github/r")
    secrets = [".env", ".env.local", "certs/site.pem", "app.db", ".wrangler"]
    ignore(repo, *secrets, "dist", "notes", "odd[1]")
    for i in range(3):
        wt = add_worktree(repo, f"w{i}")
        (wt / "certs").mkdir()
        for name in (*secrets, "dist", "odd[1]"):
            (wt / name).write_text("x")
        if i == 0:
            (wt / "notes").write_text("x")
        backdate_worktree(wt)
    monkeypatch.setattr(dg, "CFG", dataclasses.replace(dg.CFG, worktree_disposable=("site",)))
    rule = f"{dg.tilde(repo)}:dist"

    held = run_json(capsys, "worktrees")["ignored_blockers"]
    assert held == [
        {"rule": rule, "worktrees": 3},
        {"rule": f"{dg.tilde(repo)}:notes", "worktrees": 1},
    ]
    assert dg.main(["worktrees"]) == 0
    assert ".env" not in capsys.readouterr().out.split("held back most by")[1]

    assert dg.main(["worktrees", "--rules"]) == 0
    out = capsys.readouterr().out
    assert tomllib.loads(out) == {"worktree_disposable": ["site", rule]}
    assert "# 1 more paths" in out
    (env / "c.toml").write_text(out)
    loaded = dg.load_config(env / "c.toml", {})
    assert json.loads(json.dumps(loaded.worktree_disposable)) == ["site", rule]


@pytest.mark.parametrize(
    "precious",
    [".env", "prod.env", ".claude/x", "app.db-wal", "x/terraform.tfstate", "nested/.git/HEAD"],
)
def test_a_folder_with_something_precious_in_one_worktree_is_no_rule(
    env: Path, precious: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """git reports an ignored folder as one entry and does not say what is in it."""
    repo = make_repo(env / "github/r")
    ignore(repo, "out", "dist")
    for i in range(4):
        wt = add_worktree(repo, f"w{i}")
        for name in ("out/page.html", "dist/app.js", *([f"out/{precious}"] if i == 3 else [])):
            (wt / name).parent.mkdir(parents=True, exist_ok=True)
            (wt / name).write_text("x")
        backdate_worktree(wt)
    assert dg.main(["worktrees", "--rules"]) == 0
    out = capsys.readouterr().out
    assert tomllib.loads(out) == {"worktree_disposable": [f"{dg.tilde(repo)}:dist"]}
    assert f'# left out: "{dg.tilde(repo)}:out" has "out/' in out


@pytest.mark.parametrize("why", ["recent", "locked", "in-use", "listed by itself"])
def test_a_rule_is_checked_in_worktrees_that_it_does_not_hold_back(
    env: Path, why: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The rule would apply there too, once the worktree is idle."""
    repo = make_repo(env / "github/r")
    ignore(repo, "out", "dist")
    for name in ("a", "b", "c", "d"):
        wt = add_worktree(repo, name)
        for folder in ("out", "dist") if name != "d" else ("out",):
            (wt / folder).mkdir()
            (wt / folder / "page.html").write_text("x")
        backdate_worktree(wt)
    (wt / "out/.env").write_text("KEY=1")
    if why == "listed by itself":
        git("add", "-f", "out/page.html", cwd=wt)
        git("commit", "-qm", "page", cwd=wt)
        backdate_worktree(wt)
    elif why == "recent":
        os.utime(wt)
    elif why == "locked":
        git("worktree", "lock", str(wt), cwd=repo)
    with running("sh", "-c", "echo up; exec sleep 60", cwd=wt if why == "in-use" else "/"):
        assert dg.main(["worktrees", "--rules"]) == 0
    out = capsys.readouterr().out
    assert tomllib.loads(out) == {"worktree_disposable": [f"{dg.tilde(repo)}:dist"]}
    assert f'# left out: "{dg.tilde(repo)}:out" has "out/.env"' in out


def test_rules_are_not_available_as_json(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The JSON lists what blocks without a look inside, which is no suggestion."""
    with pytest.raises(SystemExit) as stopped:
        dg.main(["worktrees", "--rules", "--json"])
    assert stopped.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "not allowed with" in captured.err


def test_precious_names_are_told_from_pages_about_secrets() -> None:
    kept = (".env", ".env.local", "secrets", "secrets.yaml", "client_secret_1.json", "api.token")
    kept += ("credentials.json", ".credentials", "GITHUB_TOKEN", "app-secrets.json", "Server.KEY")
    kept += ("prod.env", "local.env", "prod.env.bak", "credentials-prod.json", "secrets-prod.yml")
    kept += ("credential-prod.json", "tokens-prod.json", "AuthKey_1.p8")
    kept += ("service-account.json", "service_account-prod.json", "serviceAccountKey.json")
    page = ("2010-secret-garland.md", "president-secretariat-photo", "tokenizer", "environment")
    assert [n for n in (*kept, *page) if dg._is_precious(n)] == list(kept)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_a_folder_that_cannot_be_read_is_no_rule(tmp_path: Path) -> None:
    (tmp_path / "out/closed").mkdir(parents=True)
    (tmp_path / "out/closed").chmod(0)
    try:
        assert "cannot be read" in dg._precious_inside(tmp_path / "out")
    finally:
        (tmp_path / "out/closed").chmod(0o755)


def test_report_counts_the_agent_worktrees(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """They live inside the repository, which no other location covers."""
    repo = make_repo(env / "github/r")
    wt = add_worktree(repo, "w")
    (wt / "big").write_bytes(b"x" * 300_000)
    doc = run_json(capsys, "report", "--category", "ai", "--min-mib", "0")
    (row,) = [r for r in doc["locations"] if r["label"].startswith("agent worktrees of")]
    assert row["path"] == str(wt.parent) and row["bytes"] >= 300_000
