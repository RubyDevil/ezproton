# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com), and versions follow
[Semantic Versioning](https://semver.org).

## [1.1.1] - 2026-12-18

### Fixed
- A folder could be deleted here and on Drive by mistake ([#45](https://github.com/RubyDevil/ezproton/issues/45)):
  - A new pair inside another on Drive downloaded a second copy when its folder existed but was empty,
    while the old one was still in its place. It now waits until the old one is moved, and
    `ezproton edit sync` offers to move it.
  - The symlink to such a pair was put back as soon as it was deleted, also where a real folder had just
    been deleted, so it looked like that folder. It's now made only once, and never where something else was.
  - Over the deletion limit, a sync that leaves a pair empty on one side now says so, with the size, and
    `--yes` isn't enough: you're asked to type the folder's name.

## [1.1.0] - 2026-12-08

### Added
- `ezproton update` shows what's new and installs the latest release. It checks the download against the
  checksum published with the release.
- The service asks GitHub once a day for a newer version, and notifies you. It's on by default because Proton
  plans to change Drive's encryption around the end of 2026 or early 2027, and older versions stop working
  then. The installer asks about it, and `ezproton update notify off` or the `update-check` setting turns it
  off.
- `ezproton uninstall` says what it removes, warns about offloaded files, and asks. It also removes the
  integrations and the symlinks ezproton made, and with `--purge` the settings and records.
- `ezproton integrations` shows, installs, updates and uninstalls the Folio menu and the Omarchy widget,
  without a clone. They're also updated together with ezproton, and the Folio menu when the pairs change.

### Changed
- `install.sh --uninstall` does the same as `ezproton uninstall`, so it asks first. In a script, add `--yes`.

## [1.0.2] - 2026-12-08

### Fixed
- After a power cut or a system crash, files that weren't completely on the disk yet could look edited or
  deleted here, and the next sync could copy that to Drive. Files are now on the disk before they count as
  synced.

## [1.0.1] - 2026-12-08

### Fixed
- Files and folders whose names on Drive can't be decrypted counted as deleted, and the copies here went to
  the desktop trash. If it was the Drive folder of a pair, the pair was also changed to another folder. They're
  now left alone on both sides, and reported.
- Names on Drive that this computer can't hold were also reported for the pairs synced after theirs, and those
  of more than 255 characters weren't reported at all.

## [1.0.0] - 2026-12-08

The first stable release.

### Removed
- Proton's command-line tool, `proton-drive`. ezproton now reaches Drive only through its own
  [`ezproton-drive`](docs/ezproton-drive.md), built on Proton's SDK, which the installer compiles. **After
  updating, sign in once with `ezproton-drive login`.** If you don't use `proton-drive` for anything else,
  sign out of it and delete it.
- `ezproton backup`, with its `backup` file and the `backup-root` setting. A pair in `upload` mode
  [does the same](README.md#one-way-backups). What was backed up stays on Drive.
- The word `backup` or `sync` after `check`, `preview`, `last` and `undo`: there's only sync now.
- The `separator` setting. Write `\:` for a `:` in a path.
- `edit --editor`. Set `$EDITOR`.

ezproton stops with a message if the settings file still has `backup-root` or `separator`: delete those lines.

### Changed
- The installer also installs the background service and turns it on. `--no-service` leaves it out, and an
  update leaves it on or off, as it was.
- Changes on Drive arrive within a minute: the service asks what changed, instead of looking through Drive
  every 30 minutes. It looks through everything once a day, or `drive-check` (now 6 hours) after something was
  skipped.
- The service goes on as soon as you're signed in or online again.
- `undo` restores exactly the right item from Drive's trash, also if others there have the same name.
- The Folio menu, the Omarchy widget and notifications are called ezproton instead of Proton Drive.
- `undo last` is now `undo`.
- `ezproton COMMAND --help` explains that command, and `ezproton --help` is a short list.
- `check` exits with 1 when it can't reach Drive.
- Listing Drive is more than twice as fast, except for the very first time.
- A pause, or Ctrl-C, also stops an upload that's running.
- When a pair's folder is missing, the other pairs are still synced.
- When a pair's Drive folder is moved or renamed, ezproton changes its line in `sync` and goes on.

### Added
- A pair's Drive folder can be [inside another's](docs/configuration.md#folders-inside-each-other-on-drive),
  and is shown there with a symlink (`autolink`). `/my-files` itself can be synced too.
- [Single files](docs/configuration.md#single-files) as pairs, such as `~/.bashrc`.

### Fixed
- Trash and restore actions that Drive refused counted as done.
- Names with characters such as `:` were changed when downloading.
- A file that was moved and renamed at once could fail to move on Drive, again in every sync.
- A file that disappeared from a new folder just before its upload stopped the whole sync.
- Ctrl-C could hang while Drive was being listed.
- Renaming a folder around an offloaded file brought the file back, and one that was also deleted here could
  end up in Drive's trash. Rules now follow the folder around them, also for what isn't on this computer.
- A sync could stop with an error after a file was moved out of a folder inside an offloaded one.

## 0.2.0 - 2026-12-06

- Modes per file or folder: two-way, upload, download, offload or ignore.
- Offloading: files on Drive only, with placeholders here.
- The background service, `status`, and the optional Folio and Omarchy integrations.

[1.1.1]: https://github.com/RubyDevil/ezproton/releases/tag/v1.1.1
[1.1.0]: https://github.com/RubyDevil/ezproton/releases/tag/v1.1.0
[1.0.2]: https://github.com/RubyDevil/ezproton/releases/tag/v1.0.2
[1.0.1]: https://github.com/RubyDevil/ezproton/releases/tag/v1.0.1
[1.0.0]: https://github.com/RubyDevil/ezproton/releases/tag/v1.0.0
