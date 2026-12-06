# diskguard

Free your Mac's disk, and keep it free, when AI coding agents are building, testing, and browsing on it all day.

diskguard finds where the space went, reclaims what is provably regenerable on a schedule, manages the git worktrees your agents leave behind, and moves cold data to Google Drive (or any MD5-capable rclone remote) with end-to-end verification.
It is a single stdlib-only Python file with no runtime dependencies.

```text
$ diskguard report --category ai
disk: 196.2 GiB free; 9 known locations hold 82.3 GiB (apparent size: ...)
category  size      location                        path                hint
ai        46.7 GiB  treehouse worktree pools        ~/.treehouse        `diskguard sweep --only treehouse`
ai        10.2 GiB  Ollama models                   ~/.ollama/models    `ollama list`, `ollama rm <model>`
ai        7.8 GiB   Gemini CLI temp and chats       ~/.gemini/tmp       per-project chats/checkpoints
ai        7.1 GiB   Claude Code transcripts         ~/.claude/projects  deleted after cleanupPeriodDays=30 (default)
ai        217 dirs  leaked Chrome code-sign clones  $TMPDIR/../X        `diskguard sweep --only chrome`
```

## Why your disk fills up

On an agent-heavy machine, most growth is tooling output, not your files.
These are the patterns diskguard was built from, measured on a 1 TB Mac that went from 25 GiB to over 200 GiB free:

| Source | Mechanism | What diskguard does |
|---|---|---|
| Chrome `code_sign_clone` dirs | Chrome copies its app bundle to a temp dir for code-sign checks and deletes it only on a clean exit. Agent browser sessions (for example `chrome-devtools-mcp`) that kill Chrome leak one per launch, about 1.5 GB apparent each, at several per minute under load | `sweep --only chrome` every 5 minutes |
| Agent git worktrees | Claude Code, Codex, Cursor, Gemini and Conductor create a full checkout per task and rarely remove it | `worktrees` lists them; the sweep removes clean, idle ones and keeps the branch |
| Per-job virtualenvs and `node_modules` | Pipelines create a full environment per job | `sweep --only artifacts` removes them from idle projects |
| Docker images and build cache | Unbounded | `sweep --only caches` prunes by age |
| uv, npm, pnpm, pip, Go, Homebrew, Xcode | Unbounded caches | Pruned, or cleared above a size cap |

`du` overstates usage on APFS: clones and sparse VM images are counted once per copy.
diskguard reports reclaimed space from the volume's free-space counter before and after, which is the number that matters.

## Install

```sh
uv tool install git+https://github.com/shreejitverma/diskguard   # or: pipx install git+...
brew install rclone zstd                                           # only needed for archive/restore
diskguard                                                          # status
diskguard install                                                  # launchd schedule
```

Requires macOS and Python 3.12+.
It relies on bsdtar, `lsof`, `getconf DARWIN_USER_TEMP_DIR`, and launchd.

## Commands

```sh
diskguard                          # status: free space, leaked clones, archives, schedule
diskguard report [--category ai|dev-cache|vm|user]   # where the space is, and how to reclaim it
diskguard worktrees [--sizes]      # every AI-agent worktree and whether it is removable
diskguard sweep --dry-run          # what would be reclaimed
diskguard sweep [--only chrome,worktrees,treehouse,artifacts,xcode,caches] [--if-below GIB] [--verbose]
diskguard candidates               # repos idle >= 90 days, downloads unused >= 60 days
diskguard archive PATH... [--dry-run] [--keep] [--include-regenerable]
diskguard archives                 # what is on the remote
diskguard restore PATH [--to DIR]  # stream back, MD5-verified
diskguard config [--init]          # effective configuration, or write a template
diskguard install [--uninstall]    # launchd schedule
```

Output is tab-separated with a summary line first and a `next:` hint last, so it reads well for people and for agents.

## Safety model

Nothing is deleted unless it is reproducible or verified elsewhere.
When in doubt, diskguard keeps the data and says why.

- **Agent worktrees** are removed only when all of these hold:
  - the path matches an agent marker (default `/.claude/worktrees/`, `/.codex/worktrees/`, `/.cursor/worktrees/`, `/.gemini/worktrees/`, `/.worktrees/`, `/conductor/workspaces/`), so hand-made worktrees are never touched;
  - it is unlocked, and not the working directory of any process;
  - it has been idle for 3 days by HEAD and reflog (not the index, which read-only `git status` rewrites);
  - it has no modified or untracked files, and every gitignored entry is regenerable output (`.venv`, `node_modules`, caches), because `git worktree remove` deletes ignored files and an ignored `.env` or `data/` must keep the worktree;
  - HEAD is on a branch or contained in some ref, so detached commits are never orphaned.

  The branch is kept; recreate the checkout with `git worktree add <path> <branch>`.
- **treehouse** pools are delegated to `treehouse prune`, which removes only merged, clean, idle, unleased worktrees.
- **Artifacts** (`.venv`, `node_modules`, `target`, `.next`, caches, ...) are removed only with evidence they can be rebuilt (a lockfile or manifest beside them), after 21 idle days, outside any process's working directory.
  Dependency dirs in a git-tracked part of a repo are also kept while that repo has recent git activity.
- **Chrome clones** are removed only when older than 10 minutes and not held open by any process.
- **Archives**:
  - diskguard walks the tree itself and passes tar an exact entry list (`-n --null -T`), because bsdtar's `--exclude` is unanchored and would silently drop nested directories that share a name.
  - Regenerable dirs are left out only with the same evidence the artifact sweep requires, so a data folder named `target` is archived.
  - `tar | zstd | rclone rcat` is streamed through diskguard, which MD5-hashes every byte.
  - The local copy is deleted only after Drive's server-side MD5 and size match, tar's verbose entry count matches the planned list, a rescan shows nothing changed during the upload, nothing came into use, and the manifest is fsynced locally and mirrored to the remote.
  - A failure in any stage keeps the local copy and names the stage.
  - Uploads that fail only in rclone (rate limits, dropped connections) are retried with backoff.

## Archiving to Google Drive

```sh
rclone config create gdrive drive scope=drive   # browser sign-in with the account that has the storage
diskguard candidates                            # what is cold
diskguard archive --dry-run ~/Downloads/old-vm.vmwarevm ~/github/old-project
diskguard archive ~/Downloads/old-vm.vmwarevm ~/github/old-project
diskguard restore ~/github/old-project
```

Archives land at `<remote>:<remote_root>/<host>/<path relative to ~>.<UTC stamp>.tar.zst`.
The manifest is `~/.local/share/diskguard/manifest.jsonl`, mirrored to `<remote>:<remote_root>/<host>/_manifest.jsonl` after every archive.
Archives are ordinary files, so they stay reachable from the Drive web UI without diskguard.

Use your own Google OAuth client.
rclone's shared client ID is heavily rate-limited and is being retired.
Create a Google Cloud project, enable the Drive API, publish an OAuth consent screen, create a "Desktop app" OAuth client, then run:

```sh
rclone config update gdrive client_id=YOUR_ID client_secret=YOUR_SECRET
rclone config reconnect gdrive:
```

Any rclone remote that reports an MD5 for streamed uploads works; diskguard refuses to delete when the remote cannot verify.

## Schedule

`diskguard install` writes three launchd agents:

| Job | When | What |
|---|---|---|
| `com.diskguard.chrome` | every 5 min | Chrome clone sweep |
| `com.diskguard.watch` | hourly | full sweep, only if free space is below `low_space_gib` |
| `com.diskguard.daily` | 03:30 (runs on wake if missed) | full sweep, then a notification if still below `low_space_gib` |

The jobs run with `ProcessType` `Interactive` (unthrottled I/O) and `Nice` 10 to keep CPU use polite.
Per launchd.plist(5), `Background`, `LowPriorityIO` and `Standard` (the same as leaving `ProcessType` unset) all throttle a job's disk I/O, and only `Interactive` has no resource limits.
Measured on an agent-heavy Mac, deleting 26,960 files (20 Chrome-clone-sized trees) from a launchd job: `Background` with `LowPriorityIO` did not finish within 4 minutes, `Standard` took 63 s, and `Interactive` took 2.3 s.
Any throttled setting lets the Chrome clone leak outrun the 5-minute sweep.

Logs are in `~/Library/Logs/diskguard/` (`diskguard.log` is the combined history).

## Configuration

Optional TOML at `~/.config/diskguard/config.toml` (or `$DISKGUARD_CONFIG`); `diskguard config --init` writes a commented template.
Unknown keys and wrong types are errors, never silently ignored.

| Key | Default | Meaning |
|---|---|---|
| `remote`, `remote_root` | `gdrive`, `MacArchive` | archive destination |
| `low_space_gib` | 80 | notification and `--if-below` threshold |
| `scan_roots` | existing of `~/github`, `~/code`, `~/src`, `~/projects`, `~/dev`, `~/Developer`, `~/repos` | where repos live (two levels deep) |
| `agent_worktree_markers` | see Safety model | path fragments that identify agent worktrees |
| `worktree_idle_days`, `artifact_idle_days`, `derived_data_idle_days` | 3, 21, 21 | idle thresholds |
| `npm_cache_cap_gib`, `pip_cache_cap_gib`, `go_cache_cap_gib` | 8, 5, 5 | clear these caches above the cap |
| `docker_build_cache_until`, `docker_image_until` | `168h`, `336h` | Docker prune age filters |
| `sweeps` | all | which sweeps a bare `diskguard sweep` runs |

Environment overrides: `DISKGUARD_REMOTE`, `DISKGUARD_REMOTE_ROOT`, `DISKGUARD_STATE`, `DISKGUARD_LOW_SPACE_GIB`.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest -q
```

The integration tests drive the real tar, zstd, and rclone pipeline against rclone's `:local` backend.
CI runs the same ladder on `macos-latest`.
Changes ship through the [no-mistakes](https://github.com/kunchenguid/no-mistakes) gate: `.no-mistakes.yaml` pins its commands, and `no-mistakes-required.yml` rejects PRs not raised through it.

## Privacy

diskguard runs locally and sends archives only to the remote you configure; see [PRIVACY.md](PRIVACY.md).

## License

MIT
