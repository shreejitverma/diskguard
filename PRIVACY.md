# Privacy policy

diskguard is a command-line tool that runs entirely on your own Mac.
It has no server, no telemetry, no analytics, and no account with its authors.

## What diskguard reads

It reads file metadata (names, sizes, timestamps, permissions) and git state in the locations it sweeps, reports on, or archives.
It reads file contents only when you run `diskguard archive`, to stream them into the archive you asked for.

## Where your data goes

Archives are uploaded only to the rclone remote you configure (by default your own Google Drive), under the folder you configure (default `MacArchive/<host>/`).
Nothing is sent anywhere else.

## Google user data

When you connect Google Drive, the OAuth sign-in is performed by rclone, and the resulting token is stored only on your Mac in `~/.config/rclone/rclone.conf`.
diskguard uses that access solely to upload, list, verify (MD5), download, and delete the archive files it created in your Drive, on your command or schedule.
The authors of diskguard never receive, store, or share your Google data or tokens, and the data is not used for advertising, profiling, or any purpose other than the archive and restore features you run.
You can revoke access at any time at https://myaccount.google.com/permissions and by deleting the remote from `rclone.conf`.

## Local records

diskguard keeps a manifest of your archives in `~/.local/share/diskguard/manifest.jsonl` (mirrored to your own remote) and logs in `~/Library/Logs/diskguard/`.
Both stay under your control.

## Contact

Questions: open an issue at https://github.com/shreejitverma/diskguard/issues.
