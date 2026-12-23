"""Behaviour that rests on the operating system: processes, tar and schedulers."""

from __future__ import annotations

import configparser
import hashlib
import json
import os
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

import diskguard as dg
from conftest import running

CHECK_SCHEDULED_PROGRAM = dg.check_scheduled_program  # the env fixture replaces it
needs_pipeline = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("tar", "zstd", "rclone")), reason="needs tar, zstd, rclone"
)


def test_memory_mapped_file_without_a_descriptor_counts_as_open(env: Path, tmp_path: Path) -> None:
    """Inference servers mmap weights and close the file."""
    weights = tmp_path / "model.gguf"
    weights.write_bytes(b"\0" * 65536)
    code = (
        "import mmap, os, sys, time\n"
        "fd = os.open(sys.argv[1], os.O_RDONLY)\n"
        "m = mmap.mmap(fd, 0, prot=mmap.PROT_READ, trackfd=False)\n"
        "os.close(fd); m[0]; print('up', flush=True); time.sleep(60)\n"
    )
    if sys.version_info < (3, 13):
        pytest.skip("mmap(trackfd=False) needs Python 3.13")
    with running(sys.executable, "-c", code, str(weights)):
        assert weights.resolve() in dg.open_paths_under(tmp_path)


@needs_pipeline
@pytest.mark.parametrize("locale", ["C", "C.UTF-8"])
def test_archive_survives_hostile_file_names(
    env: Path, monkeypatch: pytest.MonkeyPatch, locale: str
) -> None:
    """Agents and schedulers often run without a UTF-8 locale."""
    monkeypatch.setenv("LC_ALL", locale)
    src = env / "data/odd"
    src.mkdir(parents=True)
    names = ["a b", "-rf", "--checkpoint=1", "nl\nin name", "tar: fake", "é", "back\\slash", "a"]
    for name in names:
        (src / name).write_text(name)
    (src / "link").symlink_to("a b")
    (src / "empty").mkdir()

    assert dg.archive_one(src, keep=False, dry_run=False, include_regenerable=False)
    assert not src.exists()
    assert dg.main(["restore", str(src)]) == 0

    # bsdtar decomposes accents on macOS, whose file systems treat both forms as equal.
    restored = {unicodedata.normalize("NFC", p.name) for p in src.iterdir()}
    assert restored == {*names, "link", "empty"}
    assert all((src / n).read_text() == n for n in names)
    assert os.readlink(src / "link") == "a b"


@needs_pipeline
def test_restore_reads_the_padding_after_the_end_of_an_archive(env: Path, tmp_path: Path) -> None:
    """tar pads an archive to a full record. zstd must be able to write all of it."""
    (tmp_path / "in/odd").mkdir(parents=True)
    (tmp_path / "in/odd/a").write_text("a")
    packed = tmp_path / "odd.tar.zst"
    tar = ["tar", "-C", str(tmp_path / "in"), "-b", "2048", "-cf", "-", "odd"]  # 1 MiB records
    raw = subprocess.run(tar, check=True, capture_output=True).stdout
    assert len(raw) == 1024 * 1024
    subprocess.run(["zstd", "-q", "-o", str(packed)], input=raw, check=True)
    md5 = hashlib.md5(packed.read_bytes()).hexdigest()
    dest = env / "data/odd"
    record = dg.ArchiveRecord(
        str(dest), f":local:{packed}", md5, packed.stat().st_size, 1, "20260101T000000Z", "h", []
    )
    dg.restore_archive(record, dest)
    assert (dest / "a").read_text() == "a"


def test_an_unknown_tar_is_refused(tmp_path: Path) -> None:
    fake = tmp_path / "tar"
    fake.write_text("#!/bin/sh\necho 'tar (busybox) 1.37'\n")
    fake.chmod(0o755)
    with pytest.raises(RuntimeError, match="neither bsdtar nor GNU tar"):
        dg._tar_flavor(str(fake))


@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]])
def test_every_sweep_is_refused_in_a_container_unless_allowed(
    env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: list[str],
) -> None:
    """Every agent outside the container would look like no agent at all."""
    ran: list[str] = []
    monkeypatch.setattr(
        dg,
        "SWEEPS",
        {n: lambda dry, n=n: ran.append(n) or dg.Result(n) for n in dg.SWEEP_NAMES},
    )
    (tmp_path / "proc/self/ns").mkdir(parents=True)
    (tmp_path / "proc/self/ns/pid").symlink_to("pid:[4026532201]")
    monkeypatch.setattr(dg, "PROC", tmp_path / "proc")
    monkeypatch.setattr(dg, "IS_MACOS", False)
    monkeypatch.setattr(dg, "CFG", dg.dataclasses.replace(dg.CFG, allow_container=False))
    assert dg.main(["sweep", *dry_run]) == 1
    assert ran == []
    assert capsys.readouterr().out.count("allow_container = true") == len(dg.SWEEP_NAMES)
    assert dg.check_in_use_detection().status == "fail"
    assert dg.main(["worktrees"]) == 1
    text = capsys.readouterr()
    assert "error: running in a container" in text.err and "0 agent worktrees" not in text.out
    assert dg.main(["worktrees", "--json"]) == 1
    doc = json.loads(capsys.readouterr().out)
    assert (doc["worktrees"], doc["counts"]) == ([], {})
    assert "allow_container = true" in doc["errors"][0]
    monkeypatch.setattr(dg, "CFG", dg.dataclasses.replace(dg.CFG, allow_container=True))
    assert dg.main(["sweep", *dry_run]) == 0
    assert ran == list(dg.SWEEP_NAMES)


def test_install_refuses_a_program_the_scheduler_cannot_start(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An interpreter too old for diskguard dies on import and records nothing."""

    def must_not_install(uninstall: bool) -> int:
        raise AssertionError("installed a program that does not start")

    monkeypatch.setattr(dg, "install_launchd", must_not_install)
    monkeypatch.setattr(dg, "install_systemd", must_not_install)
    monkeypatch.setattr(dg, "check_scheduled_program", CHECK_SCHEDULED_PROGRAM)
    old = tmp_path / "old-python"
    old.write_text("#!/bin/sh\necho 'ModuleNotFoundError: tomllib' >&2\nexit 1\n")
    old.chmod(0o755)
    monkeypatch.setattr(dg, "scheduled_program", lambda: [str(old)])
    assert dg.main(["install"]) == 1
    assert "ModuleNotFoundError: tomllib" in capsys.readouterr().err
    source = str(Path(dg.__file__).resolve())
    monkeypatch.setattr(dg, "scheduled_program", lambda: [sys.executable, source])
    assert dg.check_scheduled_program() == ""


def test_jobs_inherit_diskguard_overrides(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISKGUARD_STATE", "/data/state $1")
    monkeypatch.setenv("DISKGUARD_UNRELATED", "x")
    environment = dg.scheduled_environment()
    assert environment["DISKGUARD_STATE"] == "/data/state $1"
    assert "DISKGUARD_UNRELATED" not in environment
    unit = dg.systemd_units()["diskguard-daily.service"]
    assert 'Environment="DISKGUARD_STATE=/data/state $1"' in unit.splitlines()


def test_jobs_get_absolute_paths_from_relative_overrides(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Schedulers start jobs in / or in the home folder."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISKGUARD_CONFIG", "./diskguard.toml")
    monkeypatch.setenv("DISKGUARD_STATE", "state")
    monkeypatch.setenv("DISKGUARD_REMOTE", "b2")
    environment = dg.scheduled_environment()
    here = Path.cwd()
    assert environment["DISKGUARD_CONFIG"] == str(here / "diskguard.toml")
    assert environment["DISKGUARD_STATE"] == str(here / "state")
    assert environment["DISKGUARD_REMOTE"] == "b2"


def parse_unit(text: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read_string(text)
    return parser


def test_systemd_units_run_the_same_jobs_as_launchd(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dg.shutil, "which", lambda name: "/home/u/50% off/diskguard")
    units = {name: parse_unit(text) for name, text in dg.systemd_units().items()}
    assert set(units) == {
        f"diskguard-{job}.{kind}" for job in ("daily", "watch") for kind in ("service", "timer")
    }
    daily = units["diskguard-daily.service"]["Service"]
    assert daily["ExecStart"] == '"/home/u/50%% off/diskguard" "sweep"'
    assert daily["Type"] == "oneshot"
    watch = units["diskguard-watch.service"]["Service"]["ExecStart"]
    assert watch.endswith('"sweep" "--if-below" "80"')
    assert units["diskguard-daily.timer"]["Timer"]["Persistent"] == "true"
    assert units["diskguard-watch.timer"]["Install"]["WantedBy"] == "timers.target"


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="needs systemd")
def test_systemd_accepts_the_units(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = tmp_path / "with space/diskguard"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    monkeypatch.setattr(dg, "scheduled_program", lambda: [str(tool)])
    for name, text in dg.systemd_units().items():
        (tmp_path / name).write_text(text)
    files = [str(tmp_path / name) for name in dg.systemd_units()]
    r = subprocess.run(
        ["systemd-analyze", "verify", "--user", "--man=no", *files],
        capture_output=True,
        text=True,
        env={**os.environ, "XDG_RUNTIME_DIR": str(tmp_path)},
    )
    complaints = [line for line in r.stderr.splitlines() if "diskguard" in line]
    assert (r.returncode, complaints) == (0, []), r.stderr


def test_systemd_install_then_doctor_then_uninstall(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tools, calls = tmp_path / "bin", tmp_path / "calls"
    tools.mkdir()
    (tools / "systemctl").write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\n')
    (tools / "systemctl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    monkeypatch.setattr(dg, "IS_MACOS", False)

    assert dg.main(["install"]) == 0
    assert "enable diskguard-daily.timer diskguard-watch.timer" in calls.read_text().replace(
        "--user ", ""
    )
    assert dg.stale_jobs() == []
    assert dg.installed_jobs() == ["diskguard-daily.timer", "diskguard-watch.timer"]
    (dg.SYSTEMD_UNITS / "diskguard-watch.service").write_text("[Service]\nExecStart=/old\n")
    assert dg.stale_jobs() == ["diskguard-watch.service"]
    assert dg.main(["install", "--uninstall"]) == 0
    assert list(dg.SYSTEMD_UNITS.iterdir()) == []


def test_install_without_systemd_suggests_cron(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(dg, "IS_MACOS", False)
    monkeypatch.setattr(dg, "have", lambda tool: False)
    assert dg.main(["install"]) == 1
    assert "30 3 * * * " in capsys.readouterr().err
