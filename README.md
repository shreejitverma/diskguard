# diskguard

Keep the disk of a machine that runs AI agents free, without losing anything you cannot rebuild.

Coding agents leave full git checkouts, virtualenvs, browser copies, model weights and caches behind all day.
diskguard finds where the space went, reclaims what is provably regenerable on a schedule, and moves cold data to Google Drive (or any MD5-capable rclone remote) with end-to-end verification.
It runs on macOS and Linux, and is a single Python file with no runtime dependencies, so you can read all of it before you trust it with your disk.

```text
$ diskguard report --category ai
disk: 196.2 GiB free; 9 known locations hold 82.3 GiB (apparent size: ...)
category  size      location                        path                hint
ai        46.7 GiB  treehouse worktree pools        ~/.treehouse        `diskguard sweep --only treehouse`
ai        10.2 GiB  Ollama models                   ~/.ollama/models    `diskguard models`; `ollama rm <model>`
ai        7.8 GiB   Gemini CLI temp and chats       ~/.gemini/tmp       per-project chats/checkpoints
ai        7.1 GiB   Claude Code transcripts         ~/.claude/projects  deleted after cleanupPeriodDays=30 (default)
ai        217 dirs  leaked Chrome code-sign clones  $TMPDIR/../X        `diskguard sweep --only chrome`
```

## Why your disk fills up

On an agent-heavy machine, most growth is tooling output, not your files.
These are the patterns diskguard was built from, measured on a 1 TB Mac that went from 25 GiB to over 200 GiB free:

| Source | Mechanism | What diskguard does |
|---|---|---|
| Chrome `code_sign_clone` dirs (macOS) | Chrome copies its app bundle to a temp dir for code-sign checks and deletes it only on a clean exit. Agent browser sessions (for example `chrome-devtools-mcp`) that kill Chrome leak one per launch, about 1.5 GB apparent each, at several per minute under load | `sweep --only chrome` every 5 minutes |
| Agent git worktrees | Claude Code, Codex, Cursor, Gemini and Conductor create a full checkout per task and rarely remove it | `worktrees` lists them; the sweep removes clean, idle ones and keeps the branch; `remove` clears a folder of merged ones |
| Per-job virtualenvs and `node_modules` | Pipelines create a full environment per job | `sweep --only artifacts` removes them from idle projects, and sooner from idle agent worktrees |
| Model weights | Hugging Face, Ollama, LM Studio and llama.cpp keep every model ever tried | `models` lists them by size and last use; it never deletes one |
| Abandoned model downloads | An interrupted download leaves its partial file | `sweep --only partials` removes those idle for 3 days |
| Docker images and build cache | Unbounded | `sweep --only caches` prunes by age |
| uv, npm, pnpm, pip, Go, Homebrew, Xcode | Unbounded caches | Pruned, or cleared above a size cap |

`du` overstates usage on APFS: clones and sparse VM images are counted once per copy.
diskguard reports reclaimed space from the volume's free-space counter before and after, which is the number that matters.

## Install

```sh
uv tool install git+https://github.com/shreejitverma/diskguard   # or: pipx install git+...
diskguard                    # status
diskguard sweep --dry-run    # what it would reclaim, with sizes
diskguard install            # schedule it: launchd on macOS, systemd user timers on Linux
diskguard doctor             # check that everything works
```

It needs Python 3.12+ and git.
Archiving also needs `rclone` and `zstd` (`brew install rclone zstd` or `sudo apt install rclone zstd`).
After an upgrade, run `diskguard doctor`; it says when the schedule should be reinstalled.

## Commands

Look (read-only):

```sh
diskguard status                   # free space, schedule, archives, failing sweeps; the default
diskguard report [--category ai|dev-cache|vm|user]   # where the space is, and how to reclaim it
diskguard worktrees [--sizes]      # git worktrees: which are merged, which are removable, and what keeps the rest
diskguard worktrees --rules        # the generated paths that hold worktrees back, as a config setting
diskguard models [--idle-days N]   # local model weights by size and last use
diskguard candidates               # repos idle >= 90 days, downloads unused >= 60 days
diskguard archives [--verify]      # what is archived; --verify checks every MD5 on the remote
diskguard history [--days N]       # what sweeps and `remove` reclaimed, and how often each failed
diskguard doctor                   # is diskguard itself healthy? exits 1 if not
diskguard config                   # effective configuration
```

Act:

```sh
diskguard sweep [--dry-run] [--only chrome,worktrees,treehouse,artifacts,partials,xcode,caches]
                [--if-below GIB] [--verbose]
diskguard remove PATH... [--dry-run] [--unmerged] [--idle-days N] [--discard RULE]   # finished worktrees
diskguard archive PATH... [--dry-run] [--keep] [--include-regenerable]
diskguard restore PATH [--to DIR]
diskguard install [--uninstall]
diskguard config --init            # write a commented config template
```

Exit codes: 0 success, 1 something failed or is unhealthy, 2 wrong usage or configuration.

## For agents and scripts

Text output is tab-separated with a summary line first and a `next:` hint last, so it reads well for people and for agents.
`--json` on any read-only command except `config` and `worktrees --rules`, and on `sweep` and `remove`, prints one document to stdout and sends progress to stderr:

```sh
diskguard status --json | jq '.free_bytes, .low, .failing_sweeps'
diskguard worktrees --json | jq -r '.worktrees[] | select(.verdict == "removable") | .path'
diskguard doctor --json || echo "needs attention"
```

Sizes are in bytes, ages in days, and times in ISO 8601.
Within one `schema_version`, keys are added but never renamed or removed.
When a check cannot run, the exit code is 1 and the document has the reason in `errors`; its other keys may then be empty or missing.
`sweep` reports it in the `failures` of each entry under `sweeps` instead, and `doctor` in `checks`.
Wrong usage or an invalid configuration exits 2 with a message on stderr and no document, except that `doctor` reports an invalid configuration as a failed check and exits 1.

[`skills/diskguard/SKILL.md`](skills/diskguard/SKILL.md) teaches an agent to look first, ask before deleting, and never force past a verdict.
Copy the folder to `~/.claude/skills/` or wherever your agent loads skills from.

## Safety model

Nothing is deleted unless it is reproducible or verified elsewhere.
When in doubt, diskguard keeps the data and says why.

- **Agent worktrees** are removed only when all of these hold:
  - the path matches an agent marker (default `/.claude/worktrees/`, `/.codex/worktrees/`, `/.cursor/worktrees/`, `/.gemini/worktrees/`, `/.worktrees/`, `/conductor/workspaces/`), so no sweep removes a hand-made worktree: `diskguard worktrees` lists it, `diskguard report` sizes it, [`diskguard remove`](#finished-worktrees) removes it when you name it, and only the artifact rule below applies inside it, if it lies under `scan_roots`;
  - it is unlocked, no process works in it, has a file in it open or names it on its command line, and no launchd job, systemd unit or cron table names it;
  - it has been idle for 3 days by HEAD and reflog (not the index, which read-only `git status` rewrites);
  - it has no modified or untracked files, and every gitignored entry is regenerable output (`.venv`, `node_modules`, caches) or [declared disposable](#project-output-in-worktrees), because `git worktree remove` deletes ignored files and an ignored `.env` or `data/` must keep the worktree;
  - HEAD is on a branch or contained in a branch, tag or remote ref, and no rebase, merge or bisect is unfinished, so commits are never orphaned;
  - it has no checked-out submodule, because git refuses to remove such a worktree.

  The branch is kept; recreate the checkout with `git worktree add <path> <branch>`.
- **treehouse** pools are delegated to `treehouse prune`, which removes only merged, clean, idle, unleased worktrees.
- **Artifacts** (`.venv`, `node_modules`, `target`, `.next`, caches, ...) are removed only with evidence they can be rebuilt (a lockfile or manifest beside them), after 21 idle days.
  They are always kept while their project is in use, by the same test as for worktrees: a process or job that works in or names any part of the git checkout protects every install in it.
  One that names only the main checkout does not protect its linked worktrees, and one that names only a scan root or your home directory does not protect the projects in it.
  Jobs may spell the path from `/`, `~`, `$HOME` or relative to your home directory, where cron and systemd start them.
  If your crontab, or a job file in your own `~/Library/LaunchAgents` or systemd user folders, cannot be read or parsed, every dependency install and every agent worktree is kept and the sweep fails, naming the file.
  Only `crontab -l` answering "no crontab for" you counts as an empty table.
  Caches such as `__pycache__` still go, and job files of the system that you may not read are ignored.
  Dependency dirs in a git-tracked part of a repo are also kept while that repo has recent git activity.
  In an unlocked, unused agent worktree they go after 3 idle days instead, even when the worktree itself must stay.
- **Partial downloads** are only the files Hugging Face (`*.incomplete`) and Ollama (`*-partial*`) never load, once idle for 3 days and not open.
  The files of one Ollama download are judged together, because its finished parts look idle while the rest still arrives.
- **Docker** is the one exception to the rule above: images that no container uses and that were created more than `docker_image_until` ago are pruned, including images you built and never pushed.
  Raise `docker_image_until`, or leave `caches` out of `sweeps`, if you keep such images.
- **Chrome clones** are removed only when older than 10 minutes and not held open by any process.
- **Archives**:
  - diskguard walks the tree itself and passes tar an exact entry list because tar's `--exclude` is unanchored and would silently drop nested directories that share a name.
  - Regenerable dirs are left out only with the same evidence the artifact sweep requires, so a data folder named `target` is archived.
  - `tar | zstd | rclone rcat` is streamed through diskguard, which MD5-hashes every byte.
  - The local copy is deleted only after Drive's server-side MD5 and size match, tar's verbose entry count matches the planned list, a rescan shows nothing changed during the upload, nothing came into use, and the manifest is fsynced locally and mirrored to the remote.
  - A failure in any stage keeps the local copy and names the stage.
  - `restore` extracts beside the target and renames it into place only after the MD5 matches, so a failed restore leaves nothing behind.
  - Uploads that fail only in rclone (rate limits, dropped connections) are retried with backoff.
- **In-use checks** read every process you can see (`lsof` on macOS, `/proc` on Linux). If that fails, the sweep fails; it never assumes that nothing is in use.
  On macOS, paths are compared as they are stored on disk and job and command texts in any letter case, so `~/projects` in your config protects what runs in `~/Projects`.
  A folder that cannot be located on disk, or whose name the process list does not print reliably (control characters, and on macOS some emoji), is kept.
  In a container or WSL, outside processes are invisible, so every sweep, `remove` and `archive`, dry runs included, refuse to run there unless you set `allow_container = true`.
  Processes of other users are invisible to an unprivileged user, so do not point `scan_roots` at folders that other accounts work in.
- **Failures are loud.** A step that fails makes the run exit 1, shows in `diskguard status`, and when it repeats, sends a desktop notification and turns `diskguard doctor` unhealthy.
  `doctor` also notices jobs that stopped running, one sweep at a time.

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
`<host>` is the name the machine had when it first archived something: later archives follow the newest record in the manifest, because macOS can rename itself on another network.
`diskguard doctor` checks every folder that holds a recorded archive, also after you change `remote` or `remote_root`.
The mirror keeps records that only it has, so a replacement machine with the same host name does not erase them; copy the mirror to the local path to restore from it there.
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

`diskguard install` writes user-level jobs, never system ones:

| Job | When | What |
|---|---|---|
| `chrome` (macOS only) | every 5 min | Chrome clone sweep |
| `watch` | hourly | full sweep, only if free space is below `low_space_gib` |
| `daily` | 03:30 (caught up later if missed) | full sweep, then a notification if still below `low_space_gib` |

Each sweep takes its own lock, so overlapping jobs never run the same sweep twice.
Except with `--dry-run`, `diskguard remove` takes the lock of the worktree sweep, and exits 1 without removing anything while that sweep runs.
Logs are in `~/Library/Logs/diskguard/` on macOS and `~/.local/state/diskguard/` on Linux; `diskguard.log` is the combined history, and each log is rotated at 5 MiB.

**macOS.**
The jobs are launchd agents named `com.diskguard.*`.
They run with `ProcessType` `Interactive` (unthrottled I/O) and `Nice` 10 to keep CPU use polite.
Per launchd.plist(5), `Background`, `LowPriorityIO` and `Standard` (the same as leaving `ProcessType` unset) all throttle a job's disk I/O, and only `Interactive` has no resource limits.
Measured on an agent-heavy Mac, deleting 26,960 files (20 Chrome-clone-sized trees) from a launchd job: `Background` with `LowPriorityIO` did not finish within 4 minutes, `Standard` took 63 s, and `Interactive` took 2.3 s.
Any throttled setting lets the Chrome clone leak outrun the 5-minute sweep.

**Linux.**
The jobs are systemd user timers named `diskguard-*`.
On a server, run `loginctl enable-linger` once so that they also run while you are logged out.
Without systemd, `diskguard install` prints a crontab line to use instead.

## Configuration

Optional TOML at `~/.config/diskguard/config.toml` (or `$DISKGUARD_CONFIG`); `diskguard config --init` writes a commented template.
Unknown keys, wrong types and relative paths are errors, never silently ignored, and so is a `$DISKGUARD_CONFIG` that names a missing file.

| Key | Default | Meaning |
|---|---|---|
| `remote`, `remote_root` | `gdrive`, `MacArchive` | archive destination |
| `low_space_gib` | 80 | notification and `--if-below` threshold |
| `partial_download_idle_days` | 3 | idle threshold for abandoned model downloads |
| `worktree_disposable` | none | ignored output that is safe to lose; see below |
| `allow_container` | false | sweep, remove and archive inside a container or WSL |
| `scan_roots` | existing of `~/github`, `~/code`, `~/src`, `~/projects`, `~/dev`, `~/Developer`, `~/repos` | where repos live (two levels deep) |
| `agent_worktree_markers` | see Safety model | path fragments that identify agent worktrees |
| `worktree_idle_days`, `artifact_idle_days`, `derived_data_idle_days` | 3, 21, 21 | idle thresholds |
| `npm_cache_cap_gib`, `pip_cache_cap_gib`, `go_cache_cap_gib` | 8, 5, 5 | clear these caches above the cap |
| `docker_build_cache_until`, `docker_image_until` | `168h`, `336h` | Docker prune age filters |
| `sweeps` | all | which sweeps a bare `diskguard sweep` runs |

After changing `low_space_gib`, run `diskguard install` again, because the hourly job carries the value.

### Finished worktrees

`diskguard remove PATH...` removes the finished worktrees at or under each path.
They may be anywhere, but their repository must be under `scan_roots`.
Naming the path replaces the agent marker; every other rule of the sweep holds, and the work must also be merged.
Naming a worktree to `diskguard remove` does not count as using it, nor does a shell or launcher around the command that names it; any other process that names it does, and so does running diskguard from inside it.
Run it with `--dry-run` first: it lists each worktree with the reason it would stay.

```sh
diskguard remove --dry-run ~/github/mysite-wt
diskguard remove ~/github/mysite-wt
```

Merged means that the default branch of `origin`, or `main` or `master`, has all of the worktree's commits, or the same changes squashed into one commit or rebased.
It is judged offline as of your last `git fetch`, so fetch first.
A squash that was edited while merging, even in whitespace only, is not recognised, and the worktree is kept.
Recognising squashed and rebased work needs git 2.39 or later.
A worktree without commits of its own counts as merged.

- `--unmerged` also removes worktrees whose commits are only on their branch.
  The branch is kept, so no commit is lost.
- `--idle-days N` replaces `worktree_idle_days` for this run.
- `--discard RULE` treats an ignored path as [generated](#project-output-in-worktrees) for this run, and can be repeated.

Worktrees in the treehouse and no-mistakes pools are left to those tools.
The exit code is 1 if a worktree that you named itself was kept or its folder is missing, and 0 if only others in a folder were.

### Worktrees in other folders

If your agents keep worktrees somewhere else, such as `~/github/mysite-wt/`, `diskguard worktrees` lists the folder but no sweep removes the worktrees in it.
[`diskguard remove`](#finished-worktrees) clears it once.
Under `scan_roots`, idle dependency folders and caches inside them still go after `artifact_idle_days`.
To have the folder swept by the same rules as the agent folders, add the absolute path that the last line of `diskguard worktrees` suggests to `agent_worktree_markers`.
The key is a list of text to find in the worktree's absolute path, so `~` never matches.
No path is suggested for a folder that holds any directory besides worktrees, because that may be a repository whose own worktrees the entry would claim.
Setting the key replaces the default list, so start from the line that `diskguard config --init` writes.

Worktrees in the treehouse (`~/.treehouse`) and no-mistakes (`~/.no-mistakes/worktrees`) pools are left out of the list; `diskguard report` shows each pool as one location.

### Project output in worktrees

An idle worktree is kept if it holds ignored files that diskguard cannot prove are generated, such as a site exported to `public/`.
`diskguard worktrees` shows what holds back the most worktrees, and `diskguard worktrees --rules` prints the paths that at least 3 worktrees of a repository share as a setting to paste into the config.
It leaves out a path if, in any worktree of the repository, even one that is recent, locked or in use, its name or anything inside it looks like a secret, the state of a tool or a repository (`.env*`, `*.env`, `*.pem`, `*.db`, `*.tfstate`, `.claude`, `.git` and similar), or cannot be read.
That is a guess from names, so keep only the paths that a build can write again:

```toml
worktree_disposable = ["~/github/mysite:public/data", "build"]   # "[<repo path>:]<path in the worktree>"
```

A rule covers everything beneath the path.
The first folder must be spelled out; after it, `*` matches within one folder name.
Without a repo path, the rule applies to the worktrees of every repo, so give one unless the name is always generated.
It applies only to files that git ignores in worktrees, never to tracked or untracked work, both in sweeps of agent worktrees and in `diskguard remove`.
Rules come only from your own config or `--discard`; a repository cannot declare its files disposable.

Environment overrides: `DISKGUARD_REMOTE`, `DISKGUARD_REMOTE_ROOT`, `DISKGUARD_STATE`, `DISKGUARD_LOW_SPACE_GIB`.
`diskguard install` copies these and `DISKGUARD_CONFIG` into the scheduled jobs, so run it again after changing one.

## Limits

- It frees space on the volume that holds your home directory; it does not manage other disks, or system caches that need root.
- It lists agent transcripts, model weights and VMs but does not delete them, because it cannot prove that you can get them back.
- `du` sizes, including those of a dry run, count shared APFS or Btrfs blocks once per copy. The `free:` line of a real sweep and `history` are measured on the volume, so they include what other processes freed or wrote meanwhile.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup and the rules for changes, and [SECURITY.md](SECURITY.md) to report a way to make diskguard delete the wrong thing.
The tests drive real git worktrees, processes and the real tar, zstd and rclone pipeline, on macOS and Linux.

## Privacy

diskguard runs locally and sends archives only to the remote you configure; see [PRIVACY.md](PRIVACY.md).

## License

MIT
