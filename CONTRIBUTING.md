# Contributing

## Set up

```sh
brew install rclone zstd      # or: sudo apt install rclone zstd
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest -q
```

Tests run in throwaway homes and use rclone's `:local` backend, so they touch neither your files nor any remote.

## Rules for changes

- **One file, standard library only.** `diskguard.py` can be read in full before it is trusted with `rm`, and an upgrade of a dependency can never change what is deleted.
- **A new deletion needs evidence.** It must be reproducible (name the file that proves it) or redundant, unused by any process, and idle for a configurable time. When a check cannot run, keep the data and say why.
- **A failure is never a note.** Use `Result.fail`, so that the run exits 1 and `diskguard doctor` reports it.
- **Bug fixes start with a failing test** that reproduces the real situation: a real git worktree, a real process holding the file, the real tar.
- **`--json` keys are a contract.** Add keys freely; renaming or removing one needs a new `schema_version`.
- Measure before claiming a speedup, and put the numbers in the commit message.

Pull requests go through the [no-mistakes](https://github.com/kunchenguid/no-mistakes) gate.

## Release

1. Set `__version__` in `diskguard.py` and merge.
2. Tag that commit `vX.Y.Z` and push the tag.

`release.yml` runs CI, checks the tag against the version, builds, attests provenance, and creates the GitHub release with generated notes.
It also publishes to PyPI once `release.yml` is registered there as a trusted publisher and the repository variable `PYPI_PUBLISH` is `true`.
