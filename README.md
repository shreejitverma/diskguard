# diskguard

Keeps an AI-heavy development Mac's disk healthy.
It reclaims space that is provably regenerable on a schedule, and moves cold data to Google Drive with end-to-end verification.

## Why this exists

On this machine, most disk growth comes from agent tooling, not from user data.

| Source | Mechanism | Handled by |
|---|---|---|
| Chrome `code_sign_clone` dirs in `$TMPDIR/../X` | Chrome clones itself for code-sign checks and deletes the clone only on clean exit; agents that kill Chrome leak about 1.5 GB apparent each, about 30 per hour under load | `sweep --only chrome`, every 30 min |
| Claude Code worktrees (`<repo>/.claude/worktrees/*`) | One full checkout per agent task, never removed | `sweep --only worktrees` |
| treehouse pools (`~/.treehouse`) | Pre-warmed worktrees that outlive their branches | `treehouse prune --all --yes` |
| Per-job `.venv` / `node_modules` in scratch trees | Pipelines create a full environment per job | `sweep --only artifacts` |
| Docker build cache and images, uv, pnpm, npm, Homebrew | Unbounded caches | `sweep --only caches` |

## Safety model

Nothing is deleted unless it is reproducible or verified elsewhere.

- **Worktrees**: removed only if unlocked, clean (no modified or untracked files), idle for at least 3 days, and not the working directory of any process.
  `git worktree remove` keeps the branch, so every commit stays reachable; recreate with `git worktree add <path> <branch>`.
  Dirty worktrees are reported, never touched.
- **treehouse**: delegated to `treehouse prune`, which removes only merged, clean, idle, unleased worktrees.
- **Artifacts**: a directory in the regenerable set is deleted only when the project next to it has evidence it can be rebuilt (for example `pyproject.toml` or `uv.lock` for `.venv`, `package.json` for `node_modules`), nothing in the project changed for 21 days, and no process is working inside it.
  Dependency dirs in a git-tracked part of a repo are also kept while that repo has recent git activity, so idle packages in an active monorepo keep their installs.
  Gitignored scratch trees are judged on their own timestamps.
- **Chrome clones**: removed only if older than 30 minutes and not held open by any process (`lsof`).
- **Archives**: `tar | zstd | rclone rcat` is streamed through diskguard, which MD5-hashes every byte it sends.
  The local copy is deleted only after Drive's server-side MD5 and size match the local hash and the manifest entry is fsynced.
  Any failing pipeline stage (tar, zstd, or rclone) aborts with that stage's stderr and keeps the local copy.

## Commands

```sh
diskguard                          # status: free space, leaked clones, archives, schedule
diskguard sweep --dry-run          # what would be reclaimed
diskguard sweep [--only chrome,worktrees,treehouse,artifacts,caches] [--verbose]
diskguard candidates               # repos idle >= 90d, downloads unused >= 60d
diskguard archive PATH... [--dry-run] [--keep] [--include-regenerable]
diskguard archives                 # what is on Drive
diskguard restore PATH [--to DIR]  # stream back, MD5-verified
diskguard install [--uninstall]    # launchd schedule
```

Archives land at `gdrive:MacArchive/<host>/<path relative to ~>.<UTC stamp>.tar.zst`.
The manifest is `~/.local/share/diskguard/manifest.jsonl`, mirrored to `gdrive:MacArchive/<host>/_manifest.jsonl` after every archive.
By default archives exclude regenerable dirs (`.venv`, `node_modules`, caches, `target`); after a restore, run `uv sync`, `npm ci`, or `cargo build` as needed.

## Setup

```sh
brew install rclone zstd
rclone config create gdrive drive scope=drive   # browser sign-in with the account holding the storage plan
ln -sf ~/github/diskguard/diskguard.py ~/.local/bin/diskguard
diskguard install
```

Environment overrides: `DISKGUARD_REMOTE` (default `gdrive`), `DISKGUARD_REMOTE_ROOT` (`MacArchive`), `DISKGUARD_STATE`, `DISKGUARD_LOW_SPACE_GIB` (`80`).

## Schedule

| Job | When | What |
|---|---|---|
| `com.diskguard.chrome` | every 30 min | Chrome clone sweep |
| `com.diskguard.daily` | 03:30 daily (runs on wake if missed) | full sweep, plus a notification if free space is below the threshold |

Logs: `~/Library/Logs/diskguard/` (`diskguard.log` is the combined history).

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest -q
```

The integration tests exercise the real tar, zstd, and rclone pipeline against rclone's `:local` backend.
CI runs the same ladder on `macos-latest` (`.github/workflows/ci.yml`), because the tool depends on bsdtar, `lsof`, and launchd.
Changes ship only through the `no-mistakes` gate; `.no-mistakes.yaml` pins its prepare, lint, and test commands, and `no-mistakes-required.yml` rejects PRs not raised through it.
