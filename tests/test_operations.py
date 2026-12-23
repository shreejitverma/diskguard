"""The operator's view: JSON, history, doctor, models, and archive integrity."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import plistlib
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

import diskguard as dg
from conftest import OLD, add_worktree, age, backdate_worktree, fake_tool, git, make_repo

needs_pipeline = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("tar", "zstd", "rclone")), reason="needs tar, zstd, rclone"
)


def run_json(capsys: pytest.CaptureFixture[str], *argv: str, code: int = 0) -> dict[str, Any]:
    capsys.readouterr()
    assert dg.main([*argv, "--json"]) == code
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema_version"] == 1
    assert doc["command"] == argv[0]
    return doc


def fake_sweeps(monkeypatch: pytest.MonkeyPatch, **results: dg.Result) -> None:
    sweeps = {n: (lambda dry, n=n: results.get(n) or dg.Result(n)) for n in dg.SWEEP_NAMES}
    monkeypatch.setattr(dg, "SWEEPS", sweeps)


# ------------------------------------------------------------ JSON


def test_every_read_command_prints_exactly_one_json_document(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_repo(env / "github/r")
    for command in ("status", "worktrees", "models", "candidates", "history", "archives"):
        run_json(capsys, command)
    run_json(capsys, "report", "--min-mib", "0")


@pytest.mark.parametrize(
    ("command", "probe"),
    [
        ("status", "chrome_clone_roots"),
        ("report", "known_spots"),
        ("models", "hf_hub_dir"),
        ("candidates", "has_file_newer_than"),
        ("history", "read_history"),
        ("archives", "read_manifest"),
        ("doctor", "installed_jobs"),
        ("worktrees", "process_cwds"),
    ],
)
@pytest.mark.parametrize(
    "error",
    [
        PermissionError(1, "Operation not permitted"),
        RuntimeError("Operation not permitted"),
        subprocess.CalledProcessError(1, ["Operation not permitted"]),
        subprocess.TimeoutExpired(["Operation not permitted"], 1),
    ],
    ids=lambda e: type(e).__name__,
)
def test_failed_probe_ends_a_read_command_in_a_message_not_a_traceback(
    env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    probe: str,
    error: Exception,
) -> None:
    make_repo(env / "github/r")

    def broken(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(dg, probe, broken)
    options = ["--repo-days", "0"] if command == "candidates" else []
    assert dg.main([command, *options]) == 1
    assert "error: " in (err := capsys.readouterr().err) and "Operation not permitted" in err
    assert "Operation not permitted" in run_json(capsys, command, *options, code=1)["errors"][0]


@pytest.mark.parametrize("tool", ["ps", "lsof"])
@pytest.mark.parametrize("trouble", ["hangs", "fails"])
@pytest.mark.skipif(not dg.IS_MACOS, reason="Linux reads /proc")
def test_unlisted_processes_fail_the_sweeps_and_keep_everything(
    env: Path, monkeypatch: pytest.MonkeyPatch, tool: str, trouble: str
) -> None:
    wt = add_worktree(make_repo(env / "github/r"), "w")
    backdate_worktree(wt)
    project = env / "github/web"
    (project / "node_modules").mkdir(parents=True)
    (project / "package.json").write_text("{}")
    age(project)
    real_run = dg.run

    def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] != tool:
            return real_run(cmd, **kwargs)
        if trouble == "hangs":
            raise subprocess.TimeoutExpired(cmd, 1)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="denied")

    monkeypatch.setattr(dg, "run", run)
    assert dg.main(["sweep", "--only", "worktrees,artifacts"]) == 1
    assert all(dg.last_run(name).failures for name in ("worktrees", "artifacts"))  # type: ignore[union-attr]
    assert wt.exists() and (project / "node_modules").exists()
    assert dg.main(["worktrees"]) == 1


def test_sweep_json_keeps_progress_off_stdout_and_sizes_a_dry_run(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = env / "github/web"
    (project / "node_modules").mkdir(parents=True)
    (project / "node_modules/a.js").write_bytes(os.urandom(3 * 1024 * 1024))
    (project / "package.json").write_text("{}")
    age(project)

    doc = run_json(capsys, "sweep", "--only", "artifacts", "--dry-run")

    sweep = doc["sweeps"]["artifacts"]
    assert doc["dry_run"] is True
    assert sweep["targets"] == [str(project / "node_modules")]
    assert 3 * 1024**2 <= sweep["bytes"] < 4 * 1024**2
    assert (project / "node_modules").exists()
    assert not dg.history_path().exists()  # a dry run is not history


def test_worktrees_json_lists_every_blocker(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(env / "github/r")
    (repo / ".git/info").mkdir(exist_ok=True)
    (repo / ".git/info/exclude").write_text("out\n.env\n")
    wt = add_worktree(repo, "w")
    (wt / "out").mkdir()
    (wt / "out/x").write_text("x")
    (wt / ".env").write_text("SECRET=1")
    backdate_worktree(wt)

    doc = run_json(capsys, "worktrees", "--sizes")

    assert doc["counts"] == {"unsafe": 1}
    (row,) = doc["worktrees"]
    assert sorted(row["blockers"]) == ["ignored data: .env", "ignored data: out"]
    assert row["bytes"] > 0

    assert dg.main(["worktrees"]) == 0
    assert "worktree_disposable = [" in capsys.readouterr().out


def test_worktrees_outside_the_agent_folders_are_listed_and_never_swept(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One session kept 85 worktrees, 146 GiB, beside the repo, and nothing showed them."""
    repo = make_repo(env / "github/r")
    backdate_worktree(add_worktree(repo, "agent"))
    beside = [env / "github/r-wt" / n for n in ("a", "b")]
    single = env / "github/r-fix"
    pool = env / ".treehouse/r/1"
    gone = env / "github/r-wt/gone"
    for wt in (*beside, single, pool, gone):
        git("worktree", "add", "-q", "--detach", str(wt), cwd=repo)
        backdate_worktree(wt)
    shutil.rmtree(gone)
    (beside[0] / "big").write_bytes(b"x" * 300_000)

    doc = run_json(capsys, "worktrees", "--sizes")
    assert [w["path"] for w in doc["worktrees"]] == [str(repo / ".claude/worktrees/agent")]
    others = {o["folder"]: o for o in doc["other_worktrees"]}
    assert set(others) == {str(env / "github/r-wt"), str(env / "github")}
    assert others[str(env / "github/r-wt")]["paths"] == [str(p) for p in beside]
    assert others[str(env / "github/r-wt")]["bytes"] >= 300_000
    # Its folder also holds the repo itself, which must not count.
    assert others[str(env / "github")]["paths"] == [str(single)]

    assert dg.main(["worktrees"]) == 0
    out = capsys.readouterr().out
    assert "3 other worktrees" in out
    marker = f"{env / 'github/r-wt'}/"
    assert f'"{marker}"' in out
    assert f'"{env / "github"}/"' not in out  # it would claim every worktree there

    report = run_json(capsys, "report", "--category", "ai", "--min-mib", "0")
    rows = {r["path"]: r for r in report["locations"] if r["label"].startswith("worktrees of")}
    assert set(rows) == {str(env / "github/r-wt"), str(env / "github")}
    assert rows[str(env / "github/r-wt")]["bytes"] >= 300_000

    assert dg.main(["sweep", "--only", "worktrees"]) == 0
    assert not (repo / ".claude/worktrees/agent").exists()
    assert all(wt.exists() for wt in (*beside, single, pool))


def test_a_worktree_that_cannot_be_sized_is_counted_not_taken_as_empty(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One slow worktree must neither hide the size of its folder nor pass for 0 bytes."""
    repo = make_repo(env / "github/r")
    for name in ("a", "slow"):
        git("worktree", "add", "-q", "--detach", str(env / "github/r-wt" / name), cwd=repo)
    real = dg._du_measure

    def measure(path: Path, timeout: float = 120) -> tuple[int | None, str]:
        return (None, ">1s to size") if path.name == "slow" else real(path, timeout)

    monkeypatch.setattr(dg, "_du_measure", measure)
    (other,) = run_json(capsys, "worktrees", "--sizes")["other_worktrees"]
    assert other["bytes"] > 0 and other["unsized"] == 1
    assert dg.main(["worktrees", "--sizes"]) == 0
    assert "(1 not sized)" in capsys.readouterr().out

    # A partial size may be under the floor only because of what it lacks.
    (row,) = run_json(capsys, "report", "--category", "ai", "--min-mib", "999")["locations"]
    assert row["bytes"] > 0 and row["unmeasured"] == "1 of 2: >1s to size"
    assert dg.main(["report", "--category", "ai", "--min-mib", "0"]) == 0
    assert "(1 of 2: >1s to size)" in capsys.readouterr().out


def add_detached(repo: Path, wt: Path) -> Path:
    git("worktree", "add", "-q", "--detach", str(wt), cwd=repo)
    backdate_worktree(wt)
    return wt


def test_a_folder_with_nothing_measured_has_no_size(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(env / "github/r")
    add_detached(repo, env / "github/r-wt/slow")
    monkeypatch.setattr(dg, "_du_measure", lambda path, timeout=120: (None, ">1s to size"))
    (other,) = run_json(capsys, "worktrees", "--sizes")["other_worktrees"]
    assert (other["bytes"], other["unsized"]) == (None, 1)
    assert dg.main(["worktrees", "--sizes"]) == 0
    (row,) = [r for r in capsys.readouterr().out.splitlines() if "github/r-wt\t" in r]
    assert row.split("\t")[-1] == "1 not sized"


@pytest.mark.parametrize("neighbour", ["other", "org/other", "other.git", "scan root", "unlisted"])
def test_no_marker_is_suggested_for_a_folder_that_may_hold_repositories(
    env: Path,
    neighbour: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Following the hint would let a sweep take hand-made worktrees of that folder."""
    folder = env / "work"
    add_detached(make_repo(env / "github/r"), folder / "r-fix")
    assert dg.main(["worktrees"]) == 0
    assert f'"{folder}/"' in capsys.readouterr().out

    if neighbour == "scan root":
        roots = (env / "github", folder / "r-fix/src")
        monkeypatch.setattr(dg, "CFG", dataclasses.replace(dg.CFG, scan_roots=roots))
    elif neighbour == "unlisted":
        if os.geteuid() == 0:
            pytest.skip("root can read everything")
        folder.chmod(0o311)
    elif neighbour == "other.git":
        git("init", "-q", "--bare", str(folder / neighbour), cwd=env)
    else:
        make_repo(folder / neighbour)
    try:
        dg.main(["worktrees"])
    finally:
        folder.chmod(0o755)
    out = capsys.readouterr().out
    assert "1 other worktrees" in out and "agent_worktree_markers" not in out


def test_no_marker_is_suggested_for_a_folder_that_is_a_worktree_itself(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(env / "github/r")
    outer = add_detached(repo, env / "work")
    add_detached(repo, outer / "inner")
    assert dg.main(["worktrees"]) == 0
    out = capsys.readouterr().out
    assert "2 other worktrees" in out and "agent_worktree_markers" not in out


def test_no_marker_is_suggested_for_a_scan_root_reached_by_a_link(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """git prints the real path of a worktree, the scan the path in the config."""
    (env / "code").symlink_to(env / "github")
    monkeypatch.setattr(dg, "CFG", dataclasses.replace(dg.CFG, scan_roots=(env / "code",)))
    repo = make_repo(env / "github/r")
    add_detached(repo, env / "github/r-fix")
    assert dg.main(["worktrees"]) == 0
    assert "agent_worktree_markers" not in capsys.readouterr().out
    add_detached(repo, env / "github/r-wt/a")
    assert dg.main(["worktrees"]) == 0
    assert f'"{env / "github/r-wt"}/"' in capsys.readouterr().out


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_an_unreadable_worktree_stops_neither_the_sweep_nor_the_lists(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(env / "github/r")
    hidden = add_detached(repo, env / "closed/hand-made")
    hidden_agent = add_detached(repo, env / "shut/.claude/worktrees/w")
    beside = add_detached(repo, env / "github/r-wt/a")
    agent = add_worktree(repo, "agent")
    backdate_worktree(agent)
    closed = (env / "closed", env / "shut")
    for folder in closed:
        folder.chmod(0)
    try:
        doc = run_json(capsys, "worktrees")
        assert {w["path"]: w["verdict"] for w in doc["worktrees"]} == {
            str(agent): "removable",
            str(hidden_agent): "unsafe",
        }
        assert [o["paths"] for o in doc["other_worktrees"]] == [[str(beside)]]
        assert [n for n in doc["notes"] if str(hidden) in n]
        sized = run_json(capsys, "worktrees", "--sizes")
        sizes = {w["path"]: w["bytes"] for w in sized["worktrees"]}
        assert sizes[str(hidden_agent)] is None and sizes[str(agent)] > 0
        assert sized["other_worktrees"][0]["bytes"] > 0

        report = run_json(capsys, "report", "--category", "ai", "--min-mib", "0")
        assert str(beside.parent) in [r["path"] for r in report["locations"]]
        assert [n for n in report["notes"] if str(hidden) in n]

        res = dg.sweep_agent_worktrees(dry_run=True)
        assert (res.targets, res.failures) == ([agent], [])
        assert [n for n in res.notes if str(hidden_agent) in n and "cannot inspect" in n]
        assert not [n for n in res.notes if str(hidden) in n]
    finally:
        for folder in closed:
            folder.chmod(0o755)


def test_report_keeps_same_named_repos_that_share_a_folder_apart(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for org in ("x", "y"):
        add_detached(make_repo(env / "github" / org / "api"), env / "wt" / org)
    report = run_json(capsys, "report", "--category", "ai", "--min-mib", "0")
    rows = [r for r in report["locations"] if r["path"] == str(env / "wt")]
    assert len({r["label"] for r in rows}) == 2
    assert all(r["bytes"] > 0 for r in rows)

    assert dg.main(["worktrees"]) == 0
    out = capsys.readouterr().out
    assert "~/github/x/api\t" in out and "~/github/y/api\t" in out


def test_overlapping_scan_roots_count_each_worktree_once(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (env / "link").symlink_to(env / "github/org")
    roots = (env / "github", env / "github/org", env / "link")
    monkeypatch.setattr(dg, "CFG", dataclasses.replace(dg.CFG, scan_roots=roots))
    repo = make_repo(env / "github/org/a")
    beside = add_detached(repo, env / "wt/one")
    agent = add_worktree(repo, "agent")
    doc = run_json(capsys, "worktrees")
    assert [w["path"] for w in doc["worktrees"]] == [str(agent)]
    assert [o["paths"] for o in doc["other_worktrees"]] == [[str(beside)]]


def test_report_fails_when_a_repo_cannot_list_its_worktrees(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(env / "github/r")
    add_worktree(repo, "w")
    (repo / ".git/HEAD").write_text("broken")
    assert run_json(capsys, "report", code=1)["errors"]
    run_json(capsys, "report", "--category", "vm")  # looks at no repo


# ------------------------------------------------------------ history and doctor


def test_history_totals_runs_and_leaves_out_idle_ones(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_sweeps(monkeypatch)
    dg.main(["sweep", "--only", "chrome"])
    assert run_json(capsys, "history")["runs"] == []

    free = iter([10, 10, 13, 13] * 2)
    monkeypatch.setattr(dg, "free_bytes", lambda *a: next(free) * dg.GiB)
    fake_sweeps(monkeypatch, chrome=dg.Result("chrome", removed=2))
    dg.main(["sweep", "--only", "chrome"])
    dg.main(["sweep", "--only", "chrome"])
    with dg.history_path().open("a") as fh:
        fh.write('{"finished": "2026-')  # torn by a crash
    doc = run_json(capsys, "history")
    row = doc["sweeps"]["chrome"]
    assert (row["runs"], row["removed"], row["bytes"]) == (2, 4, 6 * dg.GiB)
    assert run_json(capsys, "history", "--days", "0")["runs"] == []


@pytest.mark.parametrize("days", ["999999", "1e300"])
def test_history_of_any_number_of_days_is_everything(
    env: Path, capsys: pytest.CaptureFixture[str], days: str
) -> None:
    dg.record_history(["chrome"], [dg.Result("chrome", removed=1)], 0, 0)
    assert len(run_json(capsys, "history", "--days", days)["runs"]) == 1
    assert dg.main(["history", "--days", days]) == 0
    assert "Traceback" not in capsys.readouterr().err


def test_absurd_timeout_ends_in_a_message(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (env / ".npm").mkdir()
    assert run_json(capsys, "report", "--timeout", "1e300", code=1)["errors"]


def healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dg, "remote_configured", lambda: True)
    monkeypatch.setattr(dg, "unloaded_jobs", lambda: [])
    monkeypatch.setattr(dg, "free_bytes", lambda *a: 500 * dg.GiB)


def write_schedule() -> None:
    dg.LAUNCH_AGENTS.mkdir(parents=True, exist_ok=True)
    for label, job in dg.expected_plists().items():
        (dg.LAUNCH_AGENTS / f"{label}.plist").write_bytes(plistlib.dumps(job))


def checks(doc: dict[str, Any]) -> dict[str, str]:
    return {c["name"]: c["status"] for c in doc["checks"]}


@pytest.mark.skipif(not dg.IS_MACOS, reason="launchd")
def test_doctor_reports_schedule_drift_after_a_config_change(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(monkeypatch)
    assert checks(run_json(capsys, "doctor"))["schedule"] == "warn"
    write_schedule()
    assert checks(run_json(capsys, "doctor"))["schedule"] == "ok"
    # The threshold is baked into the watch job, so editing the config is not enough.
    monkeypatch.setattr(dg, "CFG", dg.dataclasses.replace(dg.CFG, low_space_gib=120.0))
    doc = run_json(capsys, "doctor")
    (schedule,) = [c for c in doc["checks"] if c["name"] == "schedule files"]
    assert schedule["status"] == "warn"
    assert "watch" in schedule["detail"] and "daily" not in schedule["detail"]


def test_doctor_turns_unhealthy_when_a_sweep_keeps_failing_and_recovers(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """pnpm failed five nights running and nothing said so."""
    healthy(monkeypatch)
    fake_sweeps(monkeypatch, caches=dg.Result("tool-caches", failures=["pnpm store: exit 226"]))
    assert dg.main(["sweep", "--only", "caches"]) == 1
    assert checks(run_json(capsys, "doctor"))["sweep caches"] == "warn"
    assert dg.main(["sweep", "--only", "caches"]) == 1
    doc = run_json(capsys, "doctor", code=1)
    assert doc["healthy"] is False
    assert "2 run(s) in a row: pnpm store" in str(doc["checks"])
    assert "failing sweeps: caches" in (dg.main(["status"]), capsys.readouterr().out)[1]
    dg.main(["sweep", "--only", "caches", "--dry-run"])  # must not clear the record
    assert "sweep caches" in checks(run_json(capsys, "doctor", code=1))
    fake_sweeps(monkeypatch)
    assert dg.main(["sweep", "--only", "caches"]) == 0
    assert "sweep caches" not in checks(run_json(capsys, "doctor"))


def test_doctor_runs_with_a_broken_config(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(monkeypatch)
    monkeypatch.setattr(dg, "CONFIG_ERROR", "config.toml: unknown key(s) remot")
    assert checks(run_json(capsys, "doctor", code=1))["config"] == "fail"


def test_damaged_manifest_is_reported_never_skipped(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(monkeypatch)
    dg.CFG.state_dir.mkdir()
    dg.CFG.manifest.write_text('{"path": "/x", "remo\n')
    assert dg.main(["archives"]) == 1
    assert "line 1 is damaged" in capsys.readouterr().err
    assert checks(run_json(capsys, "doctor", code=1))["archives"] == "fail"


# ------------------------------------------------------------ models


def hf_blob(hub: Path, repo: str, name: str, mib: int) -> Path:
    blob = hub / repo / "blobs" / name
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(os.urandom(mib * 1024 * 1024))
    return blob


def test_models_are_sized_once_per_blob_with_the_command_to_remove_them(
    env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hub = env / ".cache/huggingface/hub"
    blob = hf_blob(hub, "models--org--big", "abc", 3)
    for revision in ("r1", "r2"):  # two snapshots share one blob
        snapshot = hub / "models--org--big/snapshots" / revision
        snapshot.mkdir(parents=True)
        (snapshot / "model.safetensors").symlink_to(blob)
    shared = hub / "blobs/ab/shared"  # newer layout: blobs/ link to a store-wide folder
    shared.parent.mkdir(parents=True)
    shared.write_bytes(os.urandom(2 * 1024 * 1024))
    (hub / "datasets--org--d/blobs").mkdir(parents=True)
    (hub / "datasets--org--d/blobs/x").symlink_to(shared)
    os.utime(shared, (OLD, OLD))

    ollama = env / ".ollama/models"
    (ollama / "blobs").mkdir(parents=True)
    (ollama / "blobs/sha256-aa").write_bytes(os.urandom(1024 * 1024))
    layer = {"digest": "sha256:aa", "size": 1}
    for path in ("registry.ollama.ai/library/qwen/8b", "hf.co/me/tuned/latest"):
        manifest = ollama / "manifests" / path
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"config": layer, "layers": [layer]}))
    (ollama / "manifests/registry.ollama.ai/library/qwen/bad").write_text("{")

    models = run_json(capsys, "models")["models"]

    assert [(m["remove"], round(m["bytes"] / 1024**2)) for m in models] == [
        ("hf cache rm model/org/big", 3),
        ("hf cache rm dataset/org/d", 2),
        ("ollama rm hf.co/me/tuned:latest", 1),
        ("ollama rm qwen:8b", 1),
    ]
    idle = run_json(capsys, "models", "--idle-days", "30")["models"]
    assert [m["name"] for m in idle] == ["dataset/org/d"]


def test_partial_download_sweep_takes_only_abandoned_partials(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = env / ".cache/huggingface/hub"
    whole = hf_blob(hub, "models--o--m", "whole", 1)
    old = hf_blob(hub, "models--o--m", "a.incomplete", 1)
    fresh = hf_blob(hub, "models--o--m", "b.incomplete", 1)
    held = hf_blob(hub, "models--o--m", "c.incomplete", 1)
    ollama = env / ".ollama/models/blobs"
    ollama.mkdir(parents=True)
    partial, layer = ollama / "sha256-aa-partial-0", ollama / "sha256-aa"
    partial.write_text("x")
    layer.write_text("x")
    for path in (whole, old, held, partial, layer):
        os.utime(path, (OLD, OLD))
    monkeypatch.setattr(dg, "open_files", lambda max_age=5.0: (str(held.resolve()),))

    res = dg.sweep_partial_downloads(dry_run=False)

    assert (res.removed, res.skipped) == (2, 2)
    assert not old.exists() and not partial.exists()
    assert all(p.exists() for p in (whole, fresh, held, layer))


@pytest.mark.parametrize("sign_of_life", ["fresh", "open", None])
def test_ollama_download_is_kept_or_removed_as_a_whole(
    env: Path, monkeypatch: pytest.MonkeyPatch, sign_of_life: str | None
) -> None:
    """A part that finished early is never written again while the rest downloads."""
    blobs = env / ".ollama/models/blobs"
    blobs.mkdir(parents=True)
    parts = [blobs / f"sha256-aa-partial{suffix}" for suffix in ("", "-0", "-1")]
    other = blobs / "sha256-bb-partial-0"
    for path in (*parts, other):
        path.write_text("x")
        os.utime(path, (OLD, OLD))
    if sign_of_life == "fresh":
        os.utime(parts[0])
    held = (str(parts[0].resolve()),) if sign_of_life == "open" else ()
    monkeypatch.setattr(dg, "open_files", lambda max_age=5.0: held)

    res = dg.sweep_partial_downloads(dry_run=False)

    assert [p.exists() for p in parts] == [sign_of_life is not None] * 3
    assert not other.exists()
    assert res.failures == []


# ------------------------------------------------------------ archives


@pytest.fixture
def archived(env: Path) -> Path:
    src = env / "data/proj"
    (src / "sub").mkdir(parents=True)
    (src / "sub/run.sh").write_text("#!/bin/sh\n")
    (src / "sub/run.sh").chmod(0o750)
    os.utime(src / "sub/run.sh", (OLD, OLD))
    os.utime(src, (OLD, OLD))
    src.chmod(0o555)
    assert dg.archive_one(src, keep=True, dry_run=False, include_regenerable=False)
    src.chmod(0o755)
    shutil.rmtree(src)
    return src


@needs_pipeline
def test_restore_brings_back_modes_and_times_and_leaves_no_staging(archived: Path) -> None:
    assert dg.main(["restore", str(archived)]) == 0
    assert (archived / "sub/run.sh").stat().st_mode & 0o777 == 0o750
    assert (archived / "sub/run.sh").stat().st_mtime == pytest.approx(OLD, abs=1)
    assert archived.stat().st_mode & 0o777 == 0o555
    assert archived.stat().st_mtime == pytest.approx(OLD, abs=1)
    assert [p.name for p in archived.parent.iterdir()] == ["proj"]
    archived.chmod(0o755)


@needs_pipeline
def test_restore_of_a_corrupt_archive_writes_nothing(
    archived: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (rec,) = dg.read_manifest()
    remote = Path(rec.remote.removeprefix(":local:"))
    data = bytearray(remote.read_bytes())
    data[-1] ^= 0xFF
    remote.write_bytes(data)
    assert dg.main(["restore", str(archived)]) == 1
    assert "nothing was written" in capsys.readouterr().out
    assert list(archived.parent.iterdir()) == []


@needs_pipeline
def test_restore_refuses_when_the_disk_cannot_hold_it(
    archived: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(dg, "free_bytes", lambda *a: 0)
    assert dg.main(["restore", str(archived)]) == 1
    assert "free some space" in capsys.readouterr().err
    assert not archived.exists()


@needs_pipeline
def test_archives_verify_finds_missing_and_altered_objects(
    archived: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_json(capsys, "archives", "--verify")["problems"] == []
    (rec,) = dg.read_manifest()
    remote = Path(rec.remote.removeprefix(":local:"))
    remote.write_bytes(b"other")
    doc = run_json(capsys, "archives", "--verify", code=1)
    assert [p["problem"] for p in doc["problems"]] == ["checksum or size differs"]
    remote.unlink()
    assert dg.main(["archives", "--verify"]) == 1
    assert "PROBLEM\tmissing" in capsys.readouterr().out
    shutil.rmtree(dg.CFG.remote_root)  # the whole folder gone is each archive missing
    assert run_json(capsys, "archives", "--verify", code=1)["problems"]
    fake_tool(tmp_path / "offline", "rclone", "echo 'no route' >&2; exit 1")
    monkeypatch.setenv("PATH", f"{tmp_path / 'offline'}{os.pathsep}{os.environ['PATH']}")
    assert dg.main(["archives", "--verify"]) == 1  # unreachable is not "0 problems"
    assert "could not verify" in capsys.readouterr().err


def test_archives_lists_every_record(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    dg.CFG.state_dir.mkdir()
    with dg.CFG.manifest.open("w") as fh:
        for i in range(60):
            rec = dg.ArchiveRecord(f"/h/Proj{i}", f"r:{i}", "m", 1, 2, f"202601{i:02}", "h", [])
            fh.write(json.dumps(dg.dataclasses.asdict(rec)) + "\n")
    assert dg.main(["archives"]) == 0
    listed = [x.split("\t")[0] for x in capsys.readouterr().out.splitlines() if x[0] == "/"]
    assert listed == [f"/h/Proj{i}" for i in range(60)]


def test_history_timestamps_carry_a_zone(env: Path) -> None:
    assert dt.datetime.fromisoformat(dg.now_iso()).tzinfo is not None
    assert abs(dt.datetime.fromisoformat(dg.now_iso()).timestamp() - time.time()) < 5


# ------------------------------------------------------------ findings of the 0.2.0 safety review


def set_last_run(name: str, days_ago: float, streak: int = 0) -> None:
    finished = dt.datetime.now().astimezone() - dt.timedelta(days=days_ago)
    path = dg.CFG.state_dir / "last" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    state = {"finished": finished.isoformat(), "failures": [], "failing_runs": streak}
    path.write_text(json.dumps(state))


def schedule_check(doc: dict[str, Any]) -> dict[str, Any]:
    return next(c for c in doc["checks"] if c["name"] == "schedule")


@pytest.mark.skipif(not dg.IS_MACOS, reason="launchd")
def test_doctor_sees_a_dead_nightly_job_behind_a_busy_chrome_job(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(monkeypatch)
    write_schedule()
    for name in dg.CFG.sweeps:
        set_last_run(name, 0.1)
    assert schedule_check(run_json(capsys, "doctor"))["status"] == "ok"
    set_last_run("artifacts", 9)
    check = schedule_check(run_json(capsys, "doctor", code=1))
    assert "artifacts (last ran, 9d)" in check["detail"] and "chrome" not in check["detail"]


@pytest.mark.skipif(not dg.IS_MACOS, reason="launchd")
def test_doctor_sees_jobs_that_never_recorded_a_run(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(monkeypatch)
    write_schedule()
    assert schedule_check(run_json(capsys, "doctor"))["status"] == "ok"  # just installed
    for plist in dg.LAUNCH_AGENTS.iterdir():
        os.utime(plist, (OLD, OLD))
    assert "never ran" in schedule_check(run_json(capsys, "doctor", code=1))["detail"]


@pytest.mark.skipif(not dg.IS_MACOS, reason="launchd")
def test_outdated_files_do_not_hide_unloaded_jobs(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(monkeypatch)
    write_schedule()
    monkeypatch.setattr(dg, "CFG", dg.dataclasses.replace(dg.CFG, low_space_gib=120.0))
    monkeypatch.setattr(dg, "unloaded_jobs", lambda: ["com.diskguard.daily"])
    found = checks(run_json(capsys, "doctor", code=1))
    assert (found["schedule files"], found["schedule"]) == ("warn", "fail")


def test_repeated_failure_notifies_once(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notices: list[str] = []
    monkeypatch.setattr(dg, "notify", lambda title, message: notices.append(message))
    fake_sweeps(monkeypatch, caches=dg.Result("tool-caches", failures=["pnpm store: exit 226"]))
    for expected in (0, 1, 1):
        dg.main(["sweep", "--only", "caches"])
        assert len(notices) == expected
    assert "caches" in notices[0]


def test_damaged_run_record_is_a_failure_not_a_clean_slate(env: Path) -> None:
    set_last_run("caches", 0)
    (dg.CFG.state_dir / "last/caches.json").write_text('{"finished": "20')
    assert [c.name for c in dg.check_sweeps()] == ["sweep caches"]


def test_doctor_warns_about_tools_the_scheduler_cannot_find(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = tmp_path / "shims/pnpm"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}:/usr/bin:/bin")
    monkeypatch.setattr(dg, "SCHEDULED_PATH", "/usr/bin:/bin")
    check = dg.check_scheduled_tools()
    assert check.status == "warn" and check.detail.endswith(": pnpm")


def rename_host(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setattr(dg.socket, "gethostname", lambda: name)


@needs_pipeline
def test_doctor_tells_a_missing_archive_folder_from_an_unreachable_remote(
    archived: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dg, "remote_configured", lambda: True)
    assert dg.check_archives().status == "ok"

    shutil.rmtree(dg.CFG.remote_root)
    missing = dg.check_archives()
    assert missing.status == "fail" and "does not exist" in missing.detail
    assert "reconnect" not in missing.fix
    assert dg.main(["archives", "--verify"]) == 1

    fake_tool(tmp_path / "signed-out", "rclone", "echo 'token expired' >&2; exit 1")
    monkeypatch.setenv("PATH", f"{tmp_path / 'signed-out'}{os.pathsep}{os.environ['PATH']}")
    unreachable = dg.check_archives()
    assert unreachable.status == "warn" and "cannot be reached: token expired" in unreachable.detail
    assert "rclone config reconnect" in unreachable.fix


@needs_pipeline
def test_archives_stay_in_one_folder_when_the_machine_is_renamed(
    archived: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """macOS renames itself after the network it joins when no HostName is set."""
    monkeypatch.setattr(dg, "remote_configured", lambda: True)
    folder = dg.CFG.remote_base
    rename_host(monkeypatch, "renamed.local")

    assert dg.check_archives().status == "ok"
    assert run_json(capsys, "status")["archives"]["location"] == folder
    new = archived.parent / "new"
    new.write_text("x")
    assert dg.archive_one(new, keep=True, dry_run=False, include_regenerable=False)
    assert {r.remote.startswith(f"{folder}/") for r in dg.read_manifest()} == {True}
    assert len(list(Path(dg.CFG.remote_root).iterdir())) == 1
    assert dg.main(["archives", "--verify"]) == 0


@needs_pipeline
@pytest.mark.parametrize("change", ["remote_root", "remote"])
def test_archives_are_looked_for_where_they_were_put_after_a_config_change(
    archived: Path,
    tmp_path: Path,
    change: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(dg, "remote_configured", lambda: True)
    folder = dg.CFG.remote_base
    value = {"remote_root": str(tmp_path / "elsewhere"), "remote": "another"}[change]
    monkeypatch.setattr(dg, "CFG", dataclasses.replace(dg.CFG, **{change: value}))

    assert dg.check_archives().status == "ok"
    assert run_json(capsys, "status")["archives"]["location"] == folder
    assert dg.main(["status"]) == 0
    assert f"1 on {folder} " in capsys.readouterr().out
    assert dg.main(["archives", "--verify"]) == 0
    assert f" on {folder} " in capsys.readouterr().out

    shutil.rmtree(tmp_path / "remote")
    missing = dg.check_archives()
    assert missing.status == "fail" and f"{folder} does not exist" in missing.detail
    fake_tool(tmp_path / "signed-out", "rclone", "echo 'token expired' >&2; exit 1")
    monkeypatch.setenv("PATH", f"{tmp_path / 'signed-out'}{os.pathsep}{os.environ['PATH']}")
    assert "reconnect :local:" in dg.check_archives().fix


@needs_pipeline
def test_doctor_checks_every_folder_that_holds_archives(
    archived: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Up to 0.2.0 a renamed machine started a second folder beside the first."""
    monkeypatch.setattr(dg, "remote_configured", lambda: True)
    first = dg.CFG.remote_base
    root = tmp_path / "second-root"
    monkeypatch.setattr(dg, "CFG", dataclasses.replace(dg.CFG, remote_root=str(root)))
    second = dg.CFG.remote_base
    new = archived.parent / "new"
    new.write_text("x")
    assert dg.archive_one(new, keep=True, dry_run=False, include_regenerable=False)

    assert dg.check_archives().status == "ok"
    archives = run_json(capsys, "status")["archives"]
    assert (archives["location"], archives["locations"]) == (second, [first, second])
    assert dg.main(["status"]) == 0
    assert f"2 on {first}, {second} " in capsys.readouterr().out

    shutil.rmtree(tmp_path / "remote")
    older_gone = dg.check_archives()
    assert older_gone.status == "fail"
    assert f"{first} does not exist (1 archives)" in older_gone.detail
    assert second not in older_gone.detail

    script = f"case \"$*\" in *{root}*) echo 'token expired' >&2; exit 1;; *) exit 3;; esac"
    fake_tool(tmp_path / "half", "rclone", script)
    monkeypatch.setenv("PATH", f"{tmp_path / 'half'}{os.pathsep}{os.environ['PATH']}")
    both = dg.check_archives()
    assert both.status == "fail" and f"{first} does not exist" in both.detail
    assert f"{second} cannot be reached: token expired" in both.detail

    fake_tool(tmp_path / "half", "rclone", "exit 1")
    silent = dg.check_archives()
    assert silent.status == "warn" and "cannot be reached" in silent.detail


@needs_pipeline
def test_a_remote_root_named_like_the_host_is_not_taken_for_the_host_folder(
    env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(dg, "remote_configured", lambda: True)
    rename_host(monkeypatch, "box")
    root = tmp_path / "backups/box"
    monkeypatch.setattr(dg, "CFG", dataclasses.replace(dg.CFG, remote_root=str(root)))
    src = env / "file"
    src.write_text("x")
    assert dg.archive_one(src, keep=True, dry_run=False, include_regenerable=False)
    assert run_json(capsys, "status")["archives"]["location"] == f":local:{root}/box"
    assert dg.check_archives().status == "ok"
    assert dg.main(["archives", "--verify"]) == 0
    shutil.rmtree(root / "box")
    assert dg.check_archives().status == "fail"


@pytest.mark.parametrize(
    ("home", "path", "remote", "folder"),
    [
        ("/Users/me", "/Users/me/a", "g:Backups/box/a", "g:Backups/box"),
        ("/Users/me", "/Users/me/a", "g:Backups/box/box/a", "g:Backups/box/box"),
        ("/Users/me", "/Users/me/box/a", "g:Backups/box/box/a", "g:Backups/box"),
        ("/Users/box", "/Users/box/a", "g:Backups/box/box/a", "g:Backups/box/box"),
        ("/Users/me", "/Users/gone/a", "g:Backups/box/box/a", "g:Backups/box/box"),
        ("/Users/me", "/data/a", "g:Backups/box/box/_root/data/a", "g:Backups/box/box"),
        ("/Users/me", "/Users/me/a", "g:Backups/box/elsewhere", "g:Backups/box"),
        ("/Users/me", "/Users/me/a", "g:Backups/renamed/a", "g:Backups/renamed"),
    ],
)
def test_archive_folder_is_what_precedes_the_archived_path(
    home: str, path: str, remote: str, folder: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Archives land at <remote_root>/<host>/<path relative to ~>.<stamp>.tar.zst."""
    monkeypatch.setattr(dg, "HOME", Path(home))
    stamp = "20260101T000000Z"
    rec = dg.ArchiveRecord(path, f"{remote}.{stamp}.tar.zst", "m", 1, 1, stamp, "box", [])
    assert dg.archive_folder(rec) == folder


@needs_pipeline
def test_rename_during_the_first_upload_leaves_a_verifiable_record(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rename_host(monkeypatch, "before")
    upload = dg.upload_with_retry

    def rename_while_uploading(*args: Any) -> dg.Pumped:
        rename_host(monkeypatch, "after")
        return upload(*args)

    monkeypatch.setattr(dg, "upload_with_retry", rename_while_uploading)
    src = env / "file"
    src.write_text("x")
    assert dg.archive_one(src, keep=True, dry_run=False, include_regenerable=False)
    assert [p.name for p in Path(dg.CFG.remote_root).iterdir()] == ["before"]
    assert dg.main(["archives", "--verify"]) == 0


def test_damaged_manifest_is_reported_with_the_folder_of_its_intact_records(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rename_host(monkeypatch, "renamed")
    dg.CFG.state_dir.mkdir()
    dg.CFG.manifest.write_text('{"host": "first"}\n{"host": "Mac"}\n[]\n{"host": \n')
    assert dg.CFG.host == "Mac"
    with pytest.raises(dg.ManifestError, match=r"/Mac/_manifest\.jsonl"):
        dg.read_manifest()


@needs_pipeline
def test_replacement_machine_keeps_the_old_manifest_on_the_remote(archived: Path) -> None:
    """Same host name, new disk: the first archive must not erase the old records."""
    (old,) = dg.read_manifest()
    dg.CFG.manifest.unlink()
    new = archived.parent / "new"
    new.write_text("x")
    for _ in range(2):  # the second mirror must not duplicate what the first kept
        assert dg.archive_one(new, keep=True, dry_run=False, include_regenerable=False)
    mirror = Path(dg.CFG.remote_base.removeprefix(":local:")) / "_manifest.jsonl"
    paths = [json.loads(line)["path"] for line in mirror.read_text().splitlines()]
    assert paths == [old.path, str(new), str(new)]
