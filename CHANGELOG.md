# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com), and versions follow
[Semantic Versioning](https://semver.org).

## [1.0.0] - 2026-12-07

The first stable release.

### Removed
- `ezproton backup`, with its `backup` file and the `backup-root` setting. A pair in `upload` mode
  [does the same](README.md#one-way-backups). What was backed up stays on Drive.
- The word `backup` or `sync` after `check`, `preview`, `last` and `undo`: there's only sync now.
- The `separator` setting. Write `\:` for a `:` in a path.
- `edit --editor`. Set `$EDITOR`.

ezproton stops with a message if the settings file still has `backup-root` or `separator`: delete those lines.

### Changed
- The installer also installs the background service and turns it on. `--no-service` leaves it out, and an
  update leaves it on or off, as it was.
- The service looks through Drive every 6 hours instead of every 30 minutes (`drive-check`), as Proton asks
  programs not to do that often. With `ezproton-drive` it still hears about changes within a minute.
- The Folio menu, the Omarchy widget and notifications are called ezproton instead of Proton Drive.
- `undo last` is now `undo`.
- `ezproton COMMAND --help` explains that command, and `ezproton --help` is a short list.
- `check` exits with 1 when it can't reach Drive.
- Listing Drive is more than twice as fast.
- A pause, or Ctrl-C, also stops an upload that's running.
- When a pair's folder is missing, the other pairs are still synced.
- When a pair's Drive folder is moved or renamed, ezproton changes its line in `sync` and goes on.

### Added
- A pair's Drive folder can be [inside another's](docs/configuration.md#folders-inside-each-other-on-drive),
  and is shown there with a symlink (`autolink`). `/my-files` itself can be synced too.
- [Single files](docs/configuration.md#single-files) as pairs, such as `~/.bashrc`.
- `ezproton-drive`, an optional and experimental way to reach Drive, with which the service hears about
  changes within a minute. See [docs/ezproton-drive.md](docs/ezproton-drive.md).

### Fixed
- Trash and restore actions that Drive refused counted as done.
- Names with characters such as `:` were changed when downloading.
- A file that was moved and renamed at once could fail to move on Drive, again in every sync.
- A file that disappeared from a new folder just before its upload stopped the whole sync.
- Ctrl-C could hang while Drive was being listed.

## 0.2.0 - 2026-12-06

- Modes per file or folder: two-way, upload, download, offload or ignore.
- Offloading: files on Drive only, with placeholders here.
- The background service, `status`, and the optional Folio and Omarchy integrations.

[1.0.0]: https://github.com/RubyDevil/ezproton/releases/tag/v1.0.0
