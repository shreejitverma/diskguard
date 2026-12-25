# Security policy

diskguard deletes files on a schedule, so a way to make it delete the wrong ones is treated as a security issue, whether or not an attacker is involved.

## Report

Use [private vulnerability reporting](https://github.com/shreejitverma/diskguard/security/advisories/new).
If that page is not available to you, open an issue that says only that you have a security report, and leave the details out.
Include the output of `diskguard doctor` and the smallest directory layout that shows the problem.

## In scope

- Any input that makes a sweep or `diskguard remove` delete data the safety model in the README says it keeps.
- Any way for the contents of a repository, archive or file name to run a command or widen what is deleted.
- An archive reported as verified that cannot be restored byte for byte.

## Design limits

- diskguard runs as you, never as root, and cannot see files that processes of other users, or processes outside its container, hold open. In a container every sweep refuses to run unless configured to.
- diskguard recognises a scheduled job's project by the path in the job itself, absolute or relative to the home directory. It does not follow scripts that the job starts, or a `cd` in several steps.
- Configuration is read only from your home directory or `$DISKGUARD_CONFIG`, never from a repository, so a cloned project cannot declare its own files disposable.
- Archives are not encrypted by diskguard. rclone `crypt` remotes report no MD5, so diskguard cannot verify them and refuses to archive there; encrypt sensitive data before you archive it.

Only the latest release gets fixes.
