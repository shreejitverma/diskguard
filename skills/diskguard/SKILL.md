---
name: diskguard
description: Diagnose and reclaim disk space with diskguard on a macOS or Linux machine that runs AI agents. Use for low disk space, "No space left on device" or ENOSPC, leftover agent git worktrees, large caches, node_modules or model weights, abandoned downloads, and archiving or restoring cold projects.
---

# diskguard

## Look first

These only read. Add `--json` to any of them for one JSON document with sizes in bytes.

| Command | Answers |
|---|---|
| `diskguard status` | free space, schedule, archives, failing sweeps |
| `diskguard report [--category ai\|dev-cache\|vm\|user]` | what is big and how to reclaim it |
| `diskguard worktrees [--sizes]` | each agent worktree, whether it is merged and removable, and why not; then the folders of other worktrees with how many are merged and ready, without the treehouse and no-mistakes pools, which `report` shows as one location each |
| `diskguard remove --dry-run PATH...` | each worktree at or under a path, and why it would go or stay |
| `diskguard models [--idle-days N]` | local model weights and the command that removes each |
| `diskguard candidates` | cold repos and downloads worth archiving |
| `diskguard sweep --dry-run` | what a sweep would remove, with sizes |
| `diskguard history`, `diskguard doctor` | what sweeps reclaimed; whether diskguard is healthy |

## Act only with the user's yes

1. Show the dry run: `diskguard sweep --dry-run`, `diskguard remove --dry-run PATH...` or `diskguard archive --dry-run PATH...`.
2. After they agree, run the same command without `--dry-run`. Narrow a sweep with `--only`.
3. Report the `free:` line, which is measured on the volume, not the sum of sizes.

- `remove` takes only merged, clean, idle, unused worktrees and keeps every branch. Run `git fetch` in the repository first. Add `--unmerged`, `--idle-days` or `--discard` only if the user agrees to that flag.
- `archive` deletes the local copy once the remote's MD5 matches. Name every path before you run it.
- `models` never deletes. Ask before you run a `remove` command, because a fine-tune may exist nowhere else.
- Leave `install`, `install --uninstall` and `config --init` to the user unless they ask for exactly that.

## Do not work around a verdict

A worktree that is not `removable` holds something: uncommitted files, ignored data, a detached commit, a submodule, or something a running process or a scheduled job uses.
Never force it with `git worktree remove --force` or `rm -rf`.
If a scheduled job cannot be read, nothing is removable; show the user the file that the error names.
Worktrees under "other worktrees" are outside the agent folders and no sweep removes them.
In those under `scan_roots`, idle dependency folders and caches still go after `artifact_idle_days`.
Clear finished ones with `diskguard remove`, after a yes for that folder or worktree.
If the blocker is generated output, show the user `diskguard worktrees --rules` and let them decide which paths go into `worktree_disposable`: an ignored file may be the only copy of someone's notes.

## When a build failed on disk space

Confirm it with `diskguard`, show `diskguard sweep --dry-run`, sweep after a yes, then rerun the build.
If most of the space is in models, VMs or downloads, say so and point to `models` and `candidates`; sweeping harder will not help.
