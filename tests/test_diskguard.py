from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

import diskguard as dg

OLD = time.time() - 60 * 86400


def age(path: Path, ts: float = OLD) -> None:
    """Backdate path and, if a directory, everything directly inside it."""
    targets = [path, *path.iterdir()] if path.is_dir() else [path]
    for p in targets:
        os.utime(p, (ts, ts), follow_symlinks=False)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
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
        ),
    )
    monkeypatch.setattr(dg, "notify", lambda *a: None)
    monkeypatch.setattr(dg, "UPLOAD_BACKOFF_S", 0.0)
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
    (path / "README.md").write_text("hi\n")
    git("add", ".", cwd=path)
    git("commit", "-qm", "init", cwd=path)
    return path


# ------------------------------------------------------------ stale artifacts


@pytest.mark.parametrize(
    ("artifact", "marker", "idle", "expect_removed"),
    [
        ("node_modules", "package.json", True, True),
        (".venv", "pyproject.toml", True, True),
        (".venv", None, True, False),  # no evidence it is regenerable
        ("node_modules", "package.json", False, False),  # project still active
        (".pytest_cache", None, True, True),  # caches need no evidence
    ],
    ids=["node-idle", "venv-idle", "venv-no-evidence", "node-active", "cache-idle"],
)
def test_stale_artifacts(
    env: Path, artifact: str, marker: str | None, idle: bool, expect_removed: bool
) -> None:
    proj = env / "github" / "proj"
    (proj / artifact / "pkg").mkdir(parents=True)
    (proj / artifact / "pkg" / "f").write_text("x")
    if marker:
        (proj / marker).write_text("{}")
    if idle:
        age(proj)

    res = dg.sweep_stale_artifacts(dry_run=False)

    assert (proj / artifact).exists() is not expect_removed
    assert res.removed == int(expect_removed)
    if marker:
        assert (proj / marker).exists()


def test_artifacts_dry_run_removes_nothing(env: Path) -> None:
    proj = env / "github" / "proj"
    (proj / "node_modules").mkdir(parents=True)
    (proj / "package.json").write_text("{}")
    age(proj)
    res = dg.sweep_stale_artifacts(dry_run=True)
    assert res.removed == 1
    assert (proj / "node_modules").exists()


def test_find_regenerable_skips_git_and_nested(env: Path) -> None:
    root = env / "github"
    (root / "a" / ".git" / "node_modules").mkdir(parents=True)
    (root / "a" / "node_modules" / "x" / "node_modules").mkdir(parents=True)
    found = sorted(p.relative_to(root).as_posix() for p in dg.find_regenerable([root]))
    assert found == ["a/node_modules"]


# ------------------------------------------------------------ agent worktrees


def add_worktree(repo: Path, name: str) -> Path:
    wt = repo / ".claude" / "worktrees" / name
    git("worktree", "add", "-q", "-b", name, str(wt), cwd=repo)
    return wt


def backdate_worktree(wt: Path) -> None:
    gitdir = Path((wt / ".git").read_text().split("gitdir:", 1)[1].strip())
    for p in (gitdir / "index", gitdir / "HEAD", gitdir / "logs" / "HEAD"):
        if p.exists():
            os.utime(p, (OLD, OLD))
    os.utime(wt, (OLD, OLD))


def test_worktree_sweep_removes_clean_idle_keeps_branch_and_dirty(env: Path) -> None:
    repo = make_repo(env / "github" / "r")
    clean = add_worktree(repo, "clean")
    (clean / "new.txt").write_text("work\n")
    git("add", ".", cwd=clean)
    git("commit", "-qm", "unmerged work", cwd=clean)
    commit = git("rev-parse", "HEAD", cwd=clean).strip()
    dirty = add_worktree(repo, "dirty")
    (dirty / "README.md").write_text("uncommitted\n")
    recent = add_worktree(repo, "recent")
    for wt in (clean, dirty):
        backdate_worktree(wt)

    res = dg.sweep_agent_worktrees(dry_run=False)

    assert not clean.exists()
    assert git("rev-parse", "clean", cwd=repo).strip() == commit  # branch and commit kept
    assert dirty.exists() and (dirty / "README.md").read_text() == "uncommitted\n"
    assert recent.exists()
    assert res.removed == 1
    assert any("uncommitted: README.md" in n for n in res.notes)


def test_list_worktrees_parses_locked(env: Path) -> None:
    repo = make_repo(env / "github" / "r")
    wt = add_worktree(repo, "w")
    git("worktree", "lock", str(wt), cwd=repo)
    trees = {t.path.name: t for t in dg.list_worktrees(repo)}
    assert trees["w"].locked and trees["w"].branch == "w"
    assert not trees["r"].locked and trees["r"].branch == "main"


# ------------------------------------------------------------ archive / restore

needs_tools = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("rclone", "zstd", "tar")),
    reason="rclone, zstd and tar required",
)


def tree_digest(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


@needs_tools
@pytest.mark.integration
def test_archive_restore_roundtrip(env: Path) -> None:
    src = env / "data" / "proj"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "a.bin").write_bytes(os.urandom(200_000))
    (src / "b.txt").write_text("hello\n")
    (src / ".venv" / "lib").mkdir(parents=True)
    (src / ".venv" / "lib" / "big").write_bytes(b"x" * 1000)
    (src / "pyproject.toml").write_text("[project]\n")
    expected = {k: v for k, v in tree_digest(src).items() if not k.startswith(".venv")}

    assert dg.archive_one(src, keep=False, dry_run=False, include_regenerable=False)
    assert not src.exists()

    recs = dg.read_manifest()
    assert len(recs) == 1 and recs[0].path == str(src.resolve())
    assert recs[0].excludes == ["proj/.venv"]
    mirrored = Path(dg.CFG.remote_root) / dg.CFG.host / "_manifest.jsonl"
    assert json.loads(mirrored.read_text().splitlines()[0])["md5"] == recs[0].md5

    assert dg.main(["restore", str(src)]) == 0
    assert tree_digest(src) == expected


@needs_tools
@pytest.mark.integration
def test_archive_keeps_local_when_verification_fails(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = env / "data" / "f.txt"
    src.parent.mkdir(parents=True)
    src.write_text("precious\n")
    monkeypatch.setattr(dg, "remote_md5", lambda obj: ("0" * 32, 1))

    assert not dg.archive_one(src, keep=False, dry_run=False, include_regenerable=False)
    assert src.read_text() == "precious\n"
    assert dg.read_manifest() == []


def test_archive_refuses_paths_outside_home(env: Path, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    assert not dg.archive_one(outside, keep=False, dry_run=False, include_regenerable=False)
    assert outside.exists()


@needs_tools
@pytest.mark.integration
def test_restore_refuses_existing_target(env: Path) -> None:
    src = env / "data" / "f.txt"
    src.parent.mkdir(parents=True)
    src.write_text("v1\n")
    assert dg.archive_one(src, keep=True, dry_run=False, include_regenerable=False)
    assert dg.main(["restore", str(src)]) == 2
    assert src.read_text() == "v1\n"


def test_restore_unknown_path(env: Path) -> None:
    assert dg.main(["restore", str(env / "nope")]) == 2


def test_remote_object_layout(env: Path) -> None:
    obj = dg.remote_object(env / "Downloads" / "vm", "20260101T000000Z")
    assert obj == f"{dg.CFG.remote_base}/Downloads/vm.20260101T000000Z.tar.zst"


# ------------------------------------------------------------ pipeline failures


def test_pump_reports_failing_producer() -> None:
    with pytest.raises(RuntimeError, match=r"sh exit 3: boom"):
        dg.pump([["sh", "-c", "echo data; echo boom >&2; exit 3"]], [["cat"]])


def test_pump_reports_dead_consumer_instead_of_broken_pipe() -> None:
    with pytest.raises(RuntimeError, match=r"sh exit 4"):
        dg.pump([["yes"]], [["sh", "-c", "head -c 10 >/dev/null; exit 4"]])


def test_pump_hashes_exact_bytes(tmp_path: Path) -> None:
    out = tmp_path / "out"
    got = dg.pump([["printf", "abc"]], [["sh", "-c", f"cat > {out}"]])
    assert (got.md5, got.size) == ("900150983cd24fb0d6963f7d28e17f72", 3)
    assert out.read_bytes() == b"abc"


@needs_tools
@pytest.mark.integration
def test_archive_upload_failure_keeps_local(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = env / "data" / "f.txt"
    src.parent.mkdir(parents=True)
    src.write_text("precious\n")
    monkeypatch.setattr(dg, "remote_object", lambda path, stamp: "nonexistent-remote:x.tar.zst")
    with pytest.raises(RuntimeError, match="rclone exit"):
        dg.archive_one(src, keep=False, dry_run=False, include_regenerable=False)
    assert src.read_text() == "precious\n"
    assert dg.read_manifest() == []


def test_upload_retries_only_rclone_failures(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def flaky(path: Path, obj: str, entries: list[str]) -> dg.Pumped:
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("rclone exit 1: rateLimitExceeded")
        return dg.Pumped("m", 1, {"tar": ""})

    monkeypatch.setattr(dg, "stream_archive", flaky)
    assert dg.upload_with_retry(env, "x", []).md5 == "m"
    assert len(calls) == 3

    calls.clear()

    def tar_broken(path: Path, obj: str, entries: list[str]) -> dg.Pumped:
        calls.append(1)
        raise RuntimeError("tar exit 1: Permission denied")

    monkeypatch.setattr(dg, "stream_archive", tar_broken)
    with pytest.raises(RuntimeError, match="tar exit"):
        dg.upload_with_retry(env, "x", [])
    assert len(calls) == 1


def test_artifacts_kept_in_active_repo_but_swept_in_ignored_tree(env: Path) -> None:
    repo = make_repo(env / "github" / "mono")
    pkg = repo / "apps" / "web"
    (pkg / "node_modules").mkdir(parents=True)
    (pkg / "package.json").write_text("{}")
    job = repo / "build" / "job1"
    (job / ".venv").mkdir(parents=True)
    (job / "uv.lock").write_text("")
    (repo / ".gitignore").write_text("build/\nnode_modules/\n")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "add", cwd=repo)
    age(pkg)
    age(job)
    age(repo / "apps")
    age(repo / "build")

    dg.sweep_stale_artifacts(dry_run=False)

    assert (pkg / "node_modules").exists()  # repo has recent git activity
    assert not (job / ".venv").exists()  # ignored scratch tree is judged on its own


# ------------------------------------------------------------ review regressions


@needs_tools
@pytest.mark.integration
def test_archive_keeps_data_dirs_named_like_artifacts(env: Path) -> None:
    """A `target`/`venv` dir without build evidence is data and must be archived,
    including when a same-named path is nested deeper (bsdtar excludes are unanchored)."""
    src = env / "data" / "p"
    (src / "sub" / "target").mkdir(parents=True)
    (src / "sub" / "target" / "real.txt").write_text("labels\n")
    (src / "a" / "node_modules" / "x").mkdir(parents=True)
    (src / "a" / "node_modules" / "x" / "f").write_text("dep\n")
    (src / "a" / "package.json").write_text("{}")
    (src / "b" / "p" / "a" / "node_modules").mkdir(parents=True)
    (src / "b" / "p" / "a" / "node_modules" / "keep.txt").write_text("not a dep dir\n")
    expected = {k: v for k, v in tree_digest(src).items() if not k.startswith("a/node_modules")}

    assert dg.archive_one(src, keep=False, dry_run=False, include_regenerable=False)
    assert dg.read_manifest()[0].excludes == ["p/a/node_modules"]
    assert dg.main(["restore", str(src)]) == 0
    assert tree_digest(src) == expected


@needs_tools
@pytest.mark.integration
def test_archive_target_named_dir_itself(env: Path) -> None:
    src = env / "data" / "target"
    src.mkdir(parents=True)
    (src / "real.txt").write_text("x\n")
    assert dg.archive_one(src, keep=False, dry_run=False, include_regenerable=False)
    assert dg.main(["restore", str(src)]) == 0
    assert (src / "real.txt").read_text() == "x\n"


def test_archive_refuses_regenerable_path_itself(env: Path) -> None:
    proj = env / "data" / "proj"
    (proj / "node_modules").mkdir(parents=True)
    (proj / "package.json").write_text("{}")
    assert not dg.archive_one(
        proj / "node_modules", keep=False, dry_run=False, include_regenerable=False
    )
    assert (proj / "node_modules").exists()


@needs_tools
@pytest.mark.integration
def test_archive_keeps_local_when_changed_during_upload(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = env / "data" / "proj"
    src.mkdir(parents=True)
    (src / "a.txt").write_text("v1\n")
    age(src)
    real = dg.stream_archive

    def stream_then_write(path: Path, obj: str, entries: list[str]) -> dg.Pumped:
        got = real(path, obj, entries)
        (src / "a.txt").write_text("v2 written mid-upload\n")
        return got

    monkeypatch.setattr(dg, "stream_archive", stream_then_write)
    assert not dg.archive_one(src, keep=False, dry_run=False, include_regenerable=False)
    assert (src / "a.txt").read_text() == "v2 written mid-upload\n"


@needs_tools
@pytest.mark.integration
def test_archive_keeps_local_when_manifest_mirror_fails(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = env / "data" / "f.txt"
    src.parent.mkdir(parents=True)
    src.write_text("precious\n")
    age(src)

    def fail() -> None:
        raise RuntimeError("manifest mirror to Drive failed: offline")

    monkeypatch.setattr(dg, "mirror_manifest", fail)
    assert dg.main(["archive", str(src)]) == 1
    assert src.read_text() == "precious\n"


def test_archive_refuses_repo_with_linked_worktrees(env: Path) -> None:
    repo = make_repo(env / "data" / "repo")
    git("worktree", "add", "-q", "-b", "side", str(env / "data" / "side"), cwd=repo)
    assert not dg.archive_one(repo, keep=False, dry_run=False, include_regenerable=False)
    assert (repo / ".git").is_dir()


def test_worktree_with_ignored_data_is_kept_but_ignored_venv_is_not(env: Path) -> None:
    repo = make_repo(env / "github" / "r")
    (repo / ".gitignore").write_text(".env\n.venv/\n")
    (repo / "pyproject.toml").write_text("[project]\n")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "ignore", cwd=repo)
    secret = add_worktree(repo, "secret")
    (secret / ".env").write_text("TOKEN=only-copy\n")
    venv_only = add_worktree(repo, "venvonly")
    (venv_only / ".venv" / "lib").mkdir(parents=True)
    for wt in (secret, venv_only):
        backdate_worktree(wt)

    res = dg.sweep_agent_worktrees(dry_run=False)

    assert (secret / ".env").read_text() == "TOKEN=only-copy\n"
    assert not venv_only.exists()
    assert any("ignored data: .env" in n for n in res.notes)


def test_detached_worktree_with_unreferenced_commit_is_kept(env: Path) -> None:
    repo = make_repo(env / "github" / "r")
    wt = repo / ".claude" / "worktrees" / "det"
    git("worktree", "add", "-q", "--detach", str(wt), cwd=repo)
    (wt / "x.txt").write_text("orphan\n")
    git("add", ".", cwd=wt)
    git("commit", "-qm", "orphan commit", cwd=wt)
    backdate_worktree(wt)

    res = dg.sweep_agent_worktrees(dry_run=False)

    assert wt.exists()
    assert any("detached HEAD" in n for n in res.notes)
