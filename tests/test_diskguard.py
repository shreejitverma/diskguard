from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Iterable, Iterator
from pathlib import Path

import pytest

import diskguard as dg
from conftest import OLD, add_worktree, age, backdate_worktree, git, make_repo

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


@pytest.mark.skipif(
    not all(shutil.which(t) for t in ("tar", "zstd")),
    reason="tar and zstd required",
)
def test_upload_retries_only_rclone_failures(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = env / "data" / "big"
    src.mkdir(parents=True)
    (src / "blob.bin").write_bytes(os.urandom(4 * 1024 * 1024))
    scan = dg.scan_tree(src, include_regenerable=False)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    counter = tmp_path / "rcat_calls"
    fake_rclone = fake_bin / "rclone"
    fake_rclone.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "deletefile" ]; then exit 0; fi\n'
        f'n=$(cat "{counter}" 2>/dev/null || echo 0)\n'
        "n=$((n + 1))\n"
        f'echo "$n" > "{counter}"\n'
        'if [ "$n" -lt 3 ]; then\n'
        "  dd bs=128 count=1 >/dev/null 2>&1\n"
        '  echo "rateLimitExceeded" >&2\n'
        "  exit 1\n"
        "fi\n"
        "cat >/dev/null\n"
        "exit 0\n"
    )
    fake_rclone.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")

    pumped = dg.upload_with_retry(src, "fake:out.tar.zst", scan.entries)
    assert pumped.size > 0
    assert int(counter.read_text().strip()) == 3

    counter.write_text("0\n")
    fake_rclone.write_text(
        "#!/bin/sh\n"
        '[ "$1" = rcat ] || exit 0\n'
        f'n=$(cat "{counter}" 2>/dev/null || echo 0)\n'
        f'echo "$((n + 1))" > "{counter}"\n'
        "cat >/dev/null\n"
        "exit 0\n"
    )
    fake_rclone.chmod(0o755)
    with pytest.raises(dg.PumpError, match="tar exit"):
        dg.upload_with_retry(src, "fake:out.tar.zst", ["big/nonexistent-entry"])
    assert int(counter.read_text().strip()) == 1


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


# ------------------------------------------------------------ configuration


def test_load_config_file_then_env_precedence(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        'remote = "b2"\nlow_space_gib = 50\nscan_roots = ["~/work"]\n'
        'agent_worktree_markers = ["/.mytool/wt/"]\nsweeps = ["chrome", "caches"]\n'
    )
    cfg = dg.load_config(cfg_file, env={"DISKGUARD_LOW_SPACE_GIB": "120"})
    assert cfg.remote == "b2"
    assert cfg.low_space_gib == 120.0  # env beats file
    assert cfg.scan_roots == (Path.home() / "work",)
    assert cfg.agent_worktree_markers == ("/.mytool/wt/",)
    assert cfg.sweeps == ("chrome", "caches")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("remot = 'x'\n", "unknown key"),
        ("low_space_gib = 'lots'\n", "expected a number"),
        ("low_space_gib = '80'\n", "expected a number"),
        ("low_space_gib = true\n", "expected a number"),
        ("worktree_idle_days = false\n", "expected a number"),
        ("worktree_idle_days = nan\n", "finite number"),
        ("worktree_idle_days = inf\n", "finite number"),
        ("low_space_gib = -1\n", "must be >= 0"),
        ("state_dir = ''\n", "non-empty path"),
        ("scan_roots = '~/github'\n", "list of non-empty strings"),
        ("scan_roots = ['']\n", "list of non-empty strings"),
        ("scan_roots = ['github']\n", "absolute path"),
        ("log_dir = './logs'\n", "absolute path"),
        ("agent_worktree_markers = ['']\n", "list of non-empty strings"),
        ("sweeps = ['chrome', 'everything']\n", "unknown everything"),
        ("remote = \n", r"config\.toml: "),  # TOML syntax error names the file
    ],
    ids=[
        "unknown-key",
        "bad-number",
        "string-number",
        "bool-true",
        "bool-false",
        "nan",
        "inf",
        "negative",
        "empty-path",
        "not-a-list",
        "empty-scan-root",
        "relative-scan-root",
        "relative-path",
        "empty-marker",
        "bad-sweep",
        "syntax",
    ],
)
def test_load_config_rejects_bad_input(tmp_path: Path, body: str, message: str) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(body)
    with pytest.raises(dg.ConfigError, match=message):
        dg.load_config(cfg_file, env={})


@pytest.mark.parametrize("raw", ["nan", "inf", "-5", "abc"])
def test_load_config_rejects_bad_env_number(tmp_path: Path, raw: str) -> None:
    with pytest.raises(dg.ConfigError):
        dg.load_config(tmp_path / "absent.toml", env={"DISKGUARD_LOW_SPACE_GIB": raw})


def test_missing_config_file_gives_defaults(tmp_path: Path) -> None:
    cfg = dg.load_config(tmp_path / "absent.toml", env={})
    assert cfg.remote == "gdrive" and cfg.sweeps == dg.SWEEP_NAMES


def test_missing_config_file_named_by_the_environment_is_an_error(tmp_path: Path) -> None:
    """Sweeping with the defaults could delete what that file says to keep."""
    absent = tmp_path / "absent.toml"
    with pytest.raises(dg.ConfigError, match=r"absent\.toml"):
        dg.load_config(absent, env={"DISKGUARD_CONFIG": str(absent)})


def test_cli_refuses_to_run_with_invalid_config(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(dg, "CONFIG_ERROR", "config.toml: unknown key(s) remot")
    assert dg.main(["sweep", "--dry-run"]) == 2
    assert "invalid config" in capsys.readouterr().err


# ------------------------------------------------------------ AI workspace


def test_iter_repos_finds_org_level_repos_without_entering_repos(env: Path) -> None:
    root = env / "github"
    make_repo(root / "solo")
    make_repo(root / "org" / "inner")
    make_repo(root / "solo" / "vendored")  # inside a repo: not a separate hit
    found = [p.relative_to(root).as_posix() for p in dg.iter_repos([root], [])]
    assert found == ["solo", "org/inner"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_unreadable_folder_hides_neither_its_siblings_nor_itself(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = env / "github"
    make_repo(root / "a")
    (root / "m").mkdir()
    wt = add_worktree(make_repo(root / "z"), "w")
    backdate_worktree(wt)
    (root / "m").chmod(0)
    try:
        res = dg.sweep_agent_worktrees(dry_run=True)
        assert (res.targets, res.failures) == ([wt], [])
        assert any("1 folders cannot be read" in n and n.endswith("/m") for n in res.notes)
        (root / "z/.git").chmod(0)
        assert dg.main(["candidates", "--repo-days", "0"]) == 0
        assert "2 folders cannot be read" in capsys.readouterr().err
        root.chmod(0)
        assert "cannot read scan root" in dg.sweep_agent_worktrees(dry_run=True).failures[0]
        for command in ("worktrees", "candidates"):
            assert dg.main([command]) == 1
            assert "cannot read scan root" in capsys.readouterr().err
    finally:
        root.chmod(0o755)
        (root / "z/.git").chmod(0o755)
        (root / "m").chmod(0o755)


def test_worktree_sweep_covers_other_agents_but_not_plain_worktrees(env: Path) -> None:
    repo = make_repo(env / "github" / "r")
    codex = repo / ".codex" / "worktrees" / "task"
    git("worktree", "add", "-q", "-b", "codex-task", str(codex), cwd=repo)
    plain = env / "github" / "r-side"
    git("worktree", "add", "-q", "-b", "side", str(plain), cwd=repo)
    for wt in (codex, plain):
        backdate_worktree(wt)

    dg.sweep_agent_worktrees(dry_run=False)

    assert not codex.exists()
    assert plain.exists()  # not created by an agent, never touched
    assert git("rev-parse", "--verify", "codex-task", cwd=repo)


def test_worktrees_command_reports_verdicts(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(env / "github" / "r")
    idle = add_worktree(repo, "idle")
    add_worktree(repo, "fresh")
    backdate_worktree(idle)

    assert dg.main(["worktrees"]) == 0

    out = capsys.readouterr().out
    assert out.startswith("2 agent worktrees (1 recent, 1 removable)")
    rows = {line.split("\t")[1]: line.split("\t")[3] for line in out.splitlines()[2:-1]}
    assert rows == {"idle": "removable", "fresh": "recent"}


# ------------------------------------------------------------ sweeps and report


def test_sweep_if_below_does_nothing_when_space_is_plentiful(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dg, "free_bytes", lambda *a: 500 * dg.GiB)

    def boom(dry_run: bool) -> dg.Result:
        raise AssertionError("no sweep may run above the threshold")

    monkeypatch.setattr(dg, "SWEEPS", dict.fromkeys(dg.SWEEP_NAMES, boom))
    assert dg.main(["sweep", "--if-below", "80"]) == 0


def test_xcode_sweep_removes_only_idle_derived_data(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dd = env / "DerivedData"
    for name in ("Old-abc", "New-def", "ModuleCache.noindex"):
        (dd / name).mkdir(parents=True)
    os.utime(dd / "Old-abc", (OLD, OLD))
    os.utime(dd / "ModuleCache.noindex", (OLD, OLD))
    monkeypatch.setattr(dg, "XCODE_DERIVED_DATA", dd)
    monkeypatch.setattr(dg, "have", lambda tool: False)

    res = dg.sweep_xcode(dry_run=False)

    assert sorted(p.name for p in dd.iterdir()) == ["ModuleCache.noindex", "New-def"]
    assert (res.removed, res.skipped) == (1, 1)


def test_cache_over_cap_uses_real_size(tmp_path: Path) -> None:
    d = tmp_path / "cache"
    d.mkdir()
    (d / "blob").write_bytes(os.urandom(3 * 1024 * 1024))
    assert dg.cache_over_cap(d, cap_gib=1 / 1024)  # 3 MiB > 1 MiB
    assert not dg.cache_over_cap(d, cap_gib=1)
    assert not dg.cache_over_cap(None, cap_gib=0)


def test_report_sorts_by_size_and_skips_missing(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    big, small = env / "big", env / "small"
    big.mkdir()
    small.mkdir()
    (big / "f").write_bytes(os.urandom(4 * 1024 * 1024))
    (small / "f").write_bytes(os.urandom(2 * 1024 * 1024))
    monkeypatch.setattr(
        dg,
        "known_spots",
        lambda: [
            dg.Spot("dev-cache", "small cache", small, "hint s"),
            dg.Spot("ai", "big models", big, "hint b"),
            dg.Spot("ai", "absent", env / "nope", "hint n"),
        ],
    )
    monkeypatch.setattr(dg, "chrome_clone_roots", lambda: [])

    assert dg.main(["report", "--min-mib", "1"]) == 0

    lines = capsys.readouterr().out.splitlines()
    table = [line.split("\t") for line in lines[2:-1]]
    assert [row[2] for row in table] == ["big models", "small cache"]
    assert lines[0].startswith("disk:") and "2 known locations" in lines[0]


def test_launchd_jobs_use_entry_point_and_low_space_watch(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dg.shutil, "which", lambda name: "/opt/bin/diskguard")
    jobs = dg.launchd_jobs()
    assert set(jobs) == {"com.diskguard.chrome", "com.diskguard.daily", "com.diskguard.watch"}
    assert jobs["com.diskguard.watch"]["ProgramArguments"] == [
        "/opt/bin/diskguard",
        "sweep",
        "--if-below",
        "80",
    ]
    assert jobs["com.diskguard.chrome"]["StartInterval"] == 300


def test_launchd_jobs_do_not_request_throttled_io(env: Path) -> None:
    """launchd.plist(5): only ProcessType=Interactive has no resource limits;
    Background, LowPriorityIO=true and Standard (same as unset) all throttle a
    job's I/O, which let Chrome clones accumulate faster than the sweep could
    unlink them."""
    for label, job in dg.launchd_jobs().items():
        assert job.get("ProcessType") == "Interactive", label
        assert not job.get("LowPriorityIO", False), label
        assert job["Nice"] == 10, label


# ------------------------------------------------------------ additional regressions


def test_chrome_sweep_detects_open_file_across_symlink_root(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_base = tmp_path / "private_var"
    clone_dir_real = real_base / "X" / "com.google.Chrome.code_sign_clone"
    busy_clone = clone_dir_real / "code_sign_clone.busy"
    idle_clone = clone_dir_real / "code_sign_clone.idle"
    busy_clone.mkdir(parents=True)
    idle_clone.mkdir(parents=True)
    (busy_clone / "app").write_text("x")
    os.utime(busy_clone, (OLD, OLD))
    os.utime(idle_clone, (OLD, OLD))

    var_link = tmp_path / "var_alias"
    var_link.symlink_to(real_base)
    unresolved_root = var_link / "X" / "com.google.Chrome.code_sign_clone"

    monkeypatch.setattr(dg, "chrome_clone_roots", lambda: [unresolved_root])
    monkeypatch.setattr(
        dg,
        "open_files",
        lambda max_age=60.0: (str(busy_clone.resolve() / "app"),),
    )

    res = dg.sweep_chrome_clones(dry_run=False)

    assert busy_clone.exists()
    assert not idle_clone.exists()
    assert (res.removed, res.skipped) == (1, 1)


def test_open_files_max_age_zero_bypasses_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(cmd, 0, stdout=f"n/tmp/file-{calls}\n", stderr="")

    monkeypatch.setattr(dg, "_OPEN_FILES", None)
    monkeypatch.setattr(dg, "IS_MACOS", True)
    monkeypatch.setattr(dg, "run", fake_run)
    monkeypatch.setattr(dg.time, "monotonic", lambda: 100.0)

    assert dg.open_files(max_age=0) == ("/tmp/file-1",)
    assert dg.open_files(max_age=0) == ("/tmp/file-2",)
    assert calls == 2


def test_in_use_matches_resolved_cwd_against_symlink_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real" / "proj"
    real.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / "real")
    monkeypatch.setattr(dg, "open_files", lambda max_age=60.0: ())
    assert dg.in_use(alias / "proj", {real.resolve()})


def test_archive_refuses_unreadable_subdirectory_and_keeps_local(env: Path) -> None:
    src = env / "data" / "proj"
    secret = src / "locked"
    secret.mkdir(parents=True)
    (secret / "keep.txt").write_text("important\n")
    secret.chmod(0o000)
    try:
        assert not dg.archive_one(src, keep=False, dry_run=False, include_regenerable=False)
        assert src.exists()
    finally:
        secret.chmod(0o700)
    assert (secret / "keep.txt").read_text() == "important\n"


@needs_tools
@pytest.mark.integration
def test_archive_post_upload_rescan_keeps_local_on_walk_error(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = env / "data" / "proj"
    sub = src / "empty_sub"
    sub.mkdir(parents=True)
    age(src)
    real = dg.stream_archive

    def lock_after_upload(path: Path, obj: str, entries: list[str]) -> dg.Pumped:
        got = real(path, obj, entries)
        sub.chmod(0o000)
        return got

    monkeypatch.setattr(dg, "stream_archive", lock_after_upload)
    try:
        assert not dg.archive_one(src, keep=False, dry_run=False, include_regenerable=False)
        assert src.exists()
    finally:
        sub.chmod(0o700)


def test_worktree_keeps_ignored_target_without_cargo_toml(env: Path) -> None:
    repo = make_repo(env / "github" / "r")
    (repo / ".gitignore").write_text("target\n.pytest_cache/\n.DS_Store\n*.pyc\n")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "ignore", cwd=repo)

    data_wt = add_worktree(repo, "data-target")
    (data_wt / "target").mkdir()
    (data_wt / "target" / "labels.csv").write_text("a,b\n")

    file_wt = add_worktree(repo, "file-target")
    (file_wt / "Cargo.toml").write_text("[package]\n")
    git("add", "Cargo.toml", cwd=file_wt)
    git("commit", "-qm", "cargo", cwd=file_wt)
    (file_wt / "target").write_text("not a dir\n")

    cache_wt = add_worktree(repo, "caches-only")
    (cache_wt / ".pytest_cache").mkdir()
    (cache_wt / ".DS_Store").write_bytes(b"x")
    (cache_wt / "m.pyc").write_bytes(b"y")

    for wt in (data_wt, file_wt, cache_wt):
        backdate_worktree(wt)

    res = dg.sweep_agent_worktrees(dry_run=False)

    assert (data_wt / "target" / "labels.csv").read_text() == "a,b\n"
    assert (file_wt / "target").read_text() == "not a dir\n"
    assert not cache_wt.exists()
    assert res.removed == 1
    assert sum("ignored data: target" in n for n in res.notes) == 2


def test_has_file_newer_than_checks_regenerable_evidence(env: Path) -> None:
    repo = env / "github" / "ml"
    (repo / "target").mkdir(parents=True)
    (repo / "target" / "recent.csv").write_text("1,2\n")
    cutoff = time.time() - 86400
    assert dg.has_file_newer_than(repo, cutoff)
    (repo / "Cargo.toml").write_text("[package]\n")
    os.utime(repo / "Cargo.toml", (OLD, OLD))
    assert not dg.has_file_newer_than(repo, cutoff)


def test_cold_candidates_handles_missing_root_org_repos_and_broken_symlink(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    org_repo = make_repo(env / "github" / "acme" / "old-service")
    for p in (
        org_repo,
        org_repo / "README.md",
        org_repo / ".git" / "HEAD",
        org_repo / ".git" / "logs" / "HEAD",
    ):
        if p.exists():
            os.utime(p, (OLD, OLD))

    downloads = env / "Downloads"
    downloads.mkdir()
    broken = downloads / "dangling.dmg"
    broken.symlink_to(env / "gone")
    os.utime(broken, (OLD, OLD), follow_symlinks=False)

    monkeypatch.setattr(
        dg,
        "CFG",
        dg.Config(scan_roots=(env / "does-not-exist", env / "github")),
    )
    monkeypatch.setattr(
        dg,
        "run",
        lambda cmd, **kw: (
            subprocess.CompletedProcess(cmd, 0, stdout="(null)\n", stderr="")
            if cmd[0] == "mdls"
            else subprocess.run(
                cmd, check=bool(kw.get("check", True)), text=True, capture_output=True
            )
        ),
    )

    cands = dg.cold_candidates(repo_days=30, download_days=30, res=dg.Result("c"))
    found = {(p, kind) for p, _, kind in cands}
    assert (org_repo, "repo") in found
    assert (broken, "download") in found


def test_sweep_suppresses_low_space_notify_on_dry_run_and_only(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notices: list[tuple[str, str]] = []
    monkeypatch.setattr(dg, "notify", lambda title, msg: notices.append((title, msg)))
    monkeypatch.setattr(dg, "free_bytes", lambda *a: 10 * dg.GiB)
    monkeypatch.setattr(
        dg, "SWEEPS", dict.fromkeys(dg.SWEEP_NAMES, lambda dry_run: dg.Result("noop"))
    )

    assert dg.main(["sweep", "--dry-run"]) == 0
    assert notices == []

    assert dg.main(["sweep", "--only", "chrome"]) == 0
    assert notices == []

    assert dg.main(["sweep"]) == 0
    assert len(notices) == 1


def test_report_filters_chrome_clones_by_category_and_labels_permission_error(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clone_root = env / "clones" / "com.google.Chrome.code_sign_clone"
    (clone_root / "code_sign_clone.1").mkdir(parents=True)
    monkeypatch.setattr(dg, "chrome_clone_roots", lambda: [clone_root])

    locked = env / "locked"
    locked.mkdir()
    locked.chmod(0o000)
    monkeypatch.setattr(
        dg,
        "known_spots",
        lambda: [dg.Spot("user", "Trash", locked, "empty Trash")],
    )
    try:
        assert dg.main(["report", "--category", "user", "--min-mib", "100"]) == 0
        out = capsys.readouterr().out
        assert "leaked Chrome code-sign clones" not in out
        assert "permission denied" in out
        assert ">120s to size" not in out

        assert dg.main(["report", "--category", "ai", "--min-mib", "100"]) == 0
        out_ai = capsys.readouterr().out
        assert "leaked Chrome code-sign clones" in out_ai
    finally:
        locked.chmod(0o700)


def test_cmd_config_reports_error_instead_of_loaded(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(dg, "CONFIG_ERROR", "config.toml: low_space_gib: expected a number")
    assert dg.main(["config"]) == 2
    captured = capsys.readouterr()
    assert "invalid config" in captured.err
    assert "(loaded)" not in captured.out


def test_xcode_sweep_skips_inner_activity_and_open_files(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dd = env / "DerivedData"
    active_inner = dd / "ActiveInner-1"
    (active_inner / "Logs").mkdir(parents=True)
    (active_inner / "Logs" / "build.log").write_text("building\n")
    os.utime(active_inner, (OLD, OLD))

    busy = dd / "Busy-2"
    busy.mkdir(parents=True)
    (busy / "lock").write_text("open\n")
    os.utime(busy / "lock", (OLD, OLD))
    os.utime(busy, (OLD, OLD))

    idle = dd / "Idle-3"
    idle.mkdir(parents=True)
    (idle / "old.o").write_text("x\n")
    os.utime(idle / "old.o", (OLD, OLD))
    os.utime(idle, (OLD, OLD))

    monkeypatch.setattr(dg, "XCODE_DERIVED_DATA", dd)
    monkeypatch.setattr(dg, "have", lambda tool: False)
    monkeypatch.setattr(dg, "open_files", lambda max_age=60.0: (str(busy.resolve() / "lock"),))

    res = dg.sweep_xcode(dry_run=False)

    assert sorted(p.name for p in dd.iterdir()) == ["ActiveInner-1", "Busy-2"]
    assert (res.removed, res.skipped) == (1, 2)


def test_chrome_sweep_handles_vanished_clone(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = env / "clones" / "com.google.Chrome.code_sign_clone"
    c1 = root / "code_sign_clone.1"
    c2 = root / "code_sign_clone.2"
    c1.mkdir(parents=True)
    c2.mkdir(parents=True)
    os.utime(c1, (OLD, OLD))
    os.utime(c2, (OLD, OLD))

    monkeypatch.setattr(dg, "chrome_clone_roots", lambda: [root])
    monkeypatch.setattr(dg, "open_files", lambda max_age=60.0: ())
    real_remove = dg.remove_tree

    def vanish_first(p: Path) -> None:
        if p == c1:
            real_remove(p)
            raise FileNotFoundError(p)
        real_remove(p)

    monkeypatch.setattr(dg, "remove_tree", vanish_first)

    res = dg.sweep_chrome_clones(dry_run=False)

    assert not c1.exists() and not c2.exists()
    assert res.removed == 1


def test_scan_tree_allows_git_submodules_but_rejects_worktrees(env: Path) -> None:
    sub_src = make_repo(env / "sub_origin")
    main_repo = make_repo(env / "data" / "main_repo")
    git(
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(sub_src),
        "vendor/sub",
        cwd=main_repo,
    )
    git("commit", "-qm", "add submodule", cwd=main_repo)

    scan = dg.scan_tree(main_repo, include_regenerable=False)
    assert scan.problems == []

    wt = add_worktree(main_repo, "linked")
    wt_scan = dg.scan_tree(wt, include_regenerable=False)
    assert any("linked git worktree" in p for p in wt_scan.problems)


def test_status_matches_exact_rclone_remote_name(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(dg, "CFG", dg.Config(remote="gdrive", state_dir=env / "state"))
    monkeypatch.setattr(dg, "chrome_clone_roots", lambda: [])
    monkeypatch.setattr(dg, "have", lambda tool: tool == "rclone")
    monkeypatch.setattr(
        dg,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="mygdrive:\n", stderr=""),
    )
    assert dg.main(["status"]) == 0
    assert "remote 'gdrive': NOT configured" in capsys.readouterr().out

    monkeypatch.setattr(
        dg,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 0, stdout="mygdrive:\ngdrive:\n", stderr=""
        ),
    )
    assert dg.main(["status"]) == 0
    assert "remote 'gdrive': configured" in capsys.readouterr().out


def test_restore_refuses_to_overwrite_broken_symlink(env: Path) -> None:
    src = env / "data" / "f.txt"
    src.parent.mkdir(parents=True)
    src.symlink_to(env / "does-not-exist")
    dg.CFG.state_dir.mkdir(parents=True, exist_ok=True)
    rec = dg.ArchiveRecord(
        path=str(dg.canonical(src)),
        remote=":local:/tmp/fake.tar.zst",
        md5="0" * 32,
        bytes=10,
        source_bytes=10,
        created="20260101T000000Z",
        host=dg.CFG.host,
        excludes=[],
    )
    dg.CFG.manifest.write_text(json.dumps(dg.dataclasses.asdict(rec)) + "\n")

    assert dg.main(["restore", str(src)]) == 2
    assert src.is_symlink() and not src.exists()


@needs_tools
@pytest.mark.integration
def test_archive_detects_change_hidden_behind_future_mtime(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = env / "data" / "dl"
    src.mkdir(parents=True)
    (src / "a.txt").write_text("v1\n")
    (src / "from-zip.bin").write_text("skewed\n")
    age(src)
    future = time.time() + 30 * 86400
    os.utime(src / "from-zip.bin", (future, future))
    real = dg.stream_archive

    def stream_then_write(path: Path, obj: str, entries: list[str]) -> dg.Pumped:
        got = real(path, obj, entries)
        (src / "a.txt").write_text("v2\n")
        return got

    monkeypatch.setattr(dg, "stream_archive", stream_then_write)
    assert not dg.archive_one(src, keep=False, dry_run=False, include_regenerable=False)
    assert (src / "a.txt").read_text() == "v2\n"


def test_artifact_sweep_survives_vanished_and_unreadable_projects(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    projects = {}
    for name, artifact in (
        ("gone", ".pytest_cache"),
        ("locked", "node_modules"),
        ("hung", "node_modules"),
        ("ok", "node_modules"),
    ):
        proj = env / "github" / name
        (proj / artifact).mkdir(parents=True)
        (proj / "package.json").write_text("{}")
        age(proj)
        projects[name] = proj
    real_find = dg.find_regenerable
    real_activity = dg.project_last_activity
    real_toplevel = dg.git_toplevel

    def racing_find(roots: Iterable[Path], unreadable: list[str]) -> Iterator[Path]:
        for art in real_find(roots):
            if art.parent == projects["gone"]:
                shutil.rmtree(art.parent)
            yield art

    def activity(art: Path) -> float:
        if art.parent == projects["locked"]:
            raise PermissionError(13, "Operation not permitted", str(art.parent))
        return real_activity(art)

    def toplevel(path: Path) -> Path | None:
        if path == projects["hung"]:
            raise subprocess.TimeoutExpired(["git"], 30)
        return real_toplevel(path)

    monkeypatch.setattr(dg, "find_regenerable", racing_find)
    monkeypatch.setattr(dg, "project_last_activity", activity)
    monkeypatch.setattr(dg, "git_toplevel", toplevel)

    res = dg.sweep_stale_artifacts(dry_run=False)

    assert not (projects["ok"] / "node_modules").exists()
    assert (projects["locked"] / "node_modules").exists()
    assert (projects["hung"] / "node_modules").exists()
    assert res.removed == 1
    assert any("locked" in n and "cannot inspect" in n for n in res.notes)
    assert any("hung" in n and "cannot inspect" in n for n in res.notes)


def test_artifact_sweep_ignores_artifact_removed_concurrently(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = env / "github" / "p"
    (proj / "node_modules").mkdir(parents=True)
    (proj / "package.json").write_text("{}")
    age(proj)

    def already_gone(path: Path) -> None:
        shutil.rmtree(path)
        raise FileNotFoundError(2, "No such file or directory", str(path))

    monkeypatch.setattr(dg, "remove_tree", already_gone)
    res = dg.sweep_stale_artifacts(dry_run=False)
    assert not (proj / "node_modules").exists()
    assert not any(n.startswith("failed") for n in res.notes)


def test_worktree_listing_survives_vanished_and_unreadable_worktrees(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(env / "github" / "r")
    gone = add_worktree(repo, "gone")
    locked = add_worktree(repo, "locked")
    ok = add_worktree(repo, "ok")
    for wt in (gone, locked, ok):
        backdate_worktree(wt)
    real = dg.worktree_last_activity

    def racing(path: Path) -> float:
        if path.name == "gone" and path.exists():
            shutil.rmtree(path)
        if path.name == "locked":
            raise PermissionError(13, "Operation not permitted", str(path))
        return real(path)

    monkeypatch.setattr(dg, "worktree_last_activity", racing)

    assert dg.main(["worktrees"]) == 0
    out = capsys.readouterr().out
    assert "2 agent worktrees" in out
    assert "cannot inspect" in out

    res = dg.sweep_agent_worktrees(dry_run=False)
    assert not ok.exists()
    assert locked.exists()
    assert res.removed == 1
    assert any("locked" in n and "cannot inspect" in n for n in res.notes)


def test_cache_sweep_continues_when_probes_time_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dg, "have", lambda tool: tool in {"docker", "go", "uv"})

    def hung(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, float(kwargs.get("timeout") or 0))

    monkeypatch.setattr(dg, "run", hung)

    res = dg.sweep_caches(dry_run=True)

    assert [n for n in res.notes if n.startswith("would run")] == ["would run: uv cache prune"]
    assert any(n.startswith("docker is installed but not answering") for n in res.notes)
    assert any("go env GOCACHE" in n for n in res.notes)


def test_last_used_and_notify_tolerate_hung_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = tmp_path / "old.zip"
    item.write_text("x")
    os.utime(item, (OLD, OLD))

    def hung(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, float(kwargs.get("timeout") or 0))

    monkeypatch.setattr(dg, "run", hung)
    assert dg.last_used(item) == pytest.approx(OLD)
    dg.notify("diskguard", "low space")


def test_worktree_with_regenerable_python_output_is_removed(env: Path) -> None:
    repo = make_repo(env / "github" / "r")
    (repo / ".gitignore").write_text("htmlcov\n*.egg-info/\n.coverage\ncoverage.xml\n")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "ignore", cwd=repo)

    outputs = add_worktree(repo, "outputs")
    (outputs / "htmlcov").mkdir()
    (outputs / "htmlcov" / "index.html").write_text("<html/>")
    (outputs / "src" / "pkg.egg-info").mkdir(parents=True)
    (outputs / "src" / "pkg.egg-info" / "PKG-INFO").write_text("Name: pkg\n")
    (outputs / ".coverage").write_bytes(b"db")
    (outputs / "coverage.xml").write_text("<coverage/>")

    file_named_dir = add_worktree(repo, "file-htmlcov")
    (file_named_dir / "htmlcov").write_text("notes, not a report\n")

    for wt in (outputs, file_named_dir):
        backdate_worktree(wt)

    res = dg.sweep_agent_worktrees(dry_run=False)

    assert not outputs.exists()
    assert (file_named_dir / "htmlcov").read_text() == "notes, not a report\n"
    assert res.removed == 1
    assert any("ignored data: htmlcov" in n for n in res.notes)
