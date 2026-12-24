"""Finished worktrees: telling what is merged, and `diskguard remove`."""

from __future__ import annotations

import dataclasses
import json
import os
import tomllib
from pathlib import Path
from typing import Any

import pytest

import diskguard as dg
from conftest import add_worktree, backdate_worktree, git, make_repo, run_json, running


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


def test_remove_waits_for_no_sweep(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    done = beside(make_repo(env / "github/r"), "done")
    with dg.sweep_lock("worktrees") as acquired:
        assert acquired
        assert dg.main(["remove", str(done)]) == 1
        assert "sweep is running" in capsys.readouterr().err
        assert dg.main(["remove", "--dry-run", str(done)]) == 0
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
    assert "/github/r:build (1)" in out and "--discard" in out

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


def test_report_counts_the_agent_worktrees(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """They live inside the repository, which no other location covers."""
    repo = make_repo(env / "github/r")
    wt = add_worktree(repo, "w")
    (wt / "big").write_bytes(b"x" * 300_000)
    doc = run_json(capsys, "report", "--category", "ai", "--min-mib", "0")
    (row,) = [r for r in doc["locations"] if r["label"].startswith("agent worktrees of")]
    assert row["path"] == str(wt.parent) and row["bytes"] >= 300_000
