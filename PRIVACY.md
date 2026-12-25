# Privacy policy

diskguard is a command-line tool that runs entirely on your own computer.
It has no server, no telemetry, no analytics, and no account with its authors.

## What diskguard reads

It reads file metadata (names, sizes, timestamps, permissions) and git state in the locations it sweeps, reports on, or archives.
It reads the contents of the files you archive only when you run `diskguard archive`, to stream them into the archive you asked for.
Other commands read only small local files needed to decide what is safe to clean:

- its own config, history and manifest;
- git metadata and `.git` worktree pointer files (directly and through `git`);
- launchd jobs, systemd units and cron tables, your own and the system's, to keep the worktrees and the files of projects that a scheduled job uses;
- the list of running processes with their command lines, working directories and open file names, never the contents;
- on macOS, also the environment variables of running processes, which `ps` prints together, to recognise programs started from a virtualenv.
  Environments can hold secrets, so diskguard keeps only the value of `__PYVENV_LAUNCHER__`, along with any variables `ps` happens to print after it on the same line.
  It holds them in memory only, to compare them with the folders it checks, and discards the rest at once.
  It never logs, stores or sends any of it, and its error messages never include it;
- Ollama's model manifests, for `diskguard models`;
- `~/.claude/settings.json`, for a cleanup hint in `diskguard report`.

`diskguard restore` downloads an archive you choose and writes its contents back to the original location (or the folder you pass with `--to`).

## Where your data goes

Archives are uploaded only to the rclone remote you configure (by default your own Google Drive), under the folder you configure (default `MacArchive/<host>/`).
Nothing is sent anywhere else.

## Google user data

When you connect Google Drive, the OAuth sign-in is performed by rclone, and the resulting token is stored only on your computer in `~/.config/rclone/rclone.conf`.
diskguard uses that access solely to check that the remote is reachable (which reads your Drive storage quota), to upload, list with MD5 checksums, download, and delete the archive files it created in your Drive, and to read and update the copy of its archive manifest there.
It touches Drive only when you run `diskguard archive`, `diskguard restore`, `diskguard archives --verify`, or `diskguard doctor` once you have archives (it lists every folder that holds a recorded archive, to check the sign-in and that the folder still exists); the scheduled jobs installed by `diskguard install` only sweep local files and never contact Drive.
The authors of diskguard never receive, store, or share your Google data or tokens, and the data is not used for advertising, profiling, or any purpose other than the archive and restore features you run.
You can revoke access at any time at https://myaccount.google.com/permissions and by deleting the remote from `rclone.conf`.

## Local records

diskguard keeps a manifest of your archives in `~/.local/share/diskguard/manifest.jsonl` (mirrored to your own remote), a history of sweeps and `diskguard remove` runs beside it, and logs in `~/Library/Logs/diskguard/` (`~/.local/state/diskguard/` on Linux).
They contain file and folder names, and stay under your control.

## Contact

Questions: open an issue at https://github.com/shreejitverma/diskguard/issues.
