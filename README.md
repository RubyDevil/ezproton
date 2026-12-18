<div align="center">

<img src="assets/banner.svg" alt="ezproton: unofficial folder sync between Linux and Proton Drive" width="100%">

[![CI](https://img.shields.io/github/actions/workflow/status/RubyDevil/ezproton/ci.yml?branch=main&label=CI&color=2a9d7f)](https://github.com/RubyDevil/ezproton/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/RubyDevil/ezproton?color=f6ae2d)](https://github.com/RubyDevil/ezproton/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-12302b)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-12302b?logo=python&logoColor=white)](#install)
[![Platform: Linux](https://img.shields.io/badge/platform-Linux-12302b?logo=linux&logoColor=white)](#install)
[![Conventional Commits](https://img.shields.io/badge/commits-conventional-12302b)](https://www.conventionalcommits.org)

[Install](#install) · [Get started](#get-started) · [Commands](#commands) · [Documentation](#documentation) · [Contributing](CONTRIBUTING.md)

</div>

ezproton keeps folders on a Linux computer in sync with Proton Drive. Your files stay normal files on Drive,
so Proton's website and apps can open them.

> [!IMPORTANT]
> This is a third-party application not officially supported by Proton. See the [disclaimer](#disclaimer).

## Features

- **Two-way sync** between any local folder and any Drive folder, also one inside another on Drive, and of
  single files.
- **In the background:** a service syncs files as they change.
- **A mode for every file or folder:** both ways, upload only, download only, or not at all.
- **Offloading:** keep old files on Drive only and get the disk space back. They stay visible as small
  placeholders, and come back when you ask.
- **Careful with your files:** deletions go to a trash, big ones need your approval, and the last sync can
  be undone.
- **Built on Proton's own SDK,** which does the encryption and the transfers. Drive reports changes made
  elsewhere, so they arrive within a minute.

## Install

You need Linux, Python 3.9 or newer, `git`, `curl`, and a Proton account with Drive.

```sh
git clone https://github.com/RubyDevil/ezproton.git
cd ezproton
./install.sh --user     # into ~/.local/bin; without --user, into /usr/local/bin for everyone (uses sudo)
```

This also installs:

- **The background service,** a systemd user service, and turns it on. It does nothing until you choose
  folders. `--no-service` leaves it out, and `ezproton service off` turns it off later.
- **[`ezproton-drive`](docs/ezproton-drive.md),** which gives ezproton access to Drive. It's compiled on your
  computer, with Proton's SDK, and takes up 90 MB.

`ezproton uninstall` signs out and removes ezproton. Your files stay where they are, and so do your settings,
unless you add `--purge`. Files you offloaded are only on Drive, so it warns you about those first.

### Updates

`ezproton update` shows what's new, asks, and installs the latest release.

The service also asks GitHub once a day whether there's a newer version, and notifies you. It never installs
anything by itself. **This is on by default because of a breaking change at Proton:** around the end of 2026
or early 2027, Proton plans to [change Drive's encryption](docs/ezproton-drive.md#protons-rules), and versions
of ezproton from before that will stop working. GitHub sees your IP address when it's asked, and nothing about
you or your files. The installer asks whether you want this, and `ezproton update notify off` turns it off
later.

## Get started

```sh
ezproton-drive login        # sign in, in your browser
ezproton edit sync          # choose the folders, such as  ~/Music : /my-files/Music
ezproton status             # see how it's going
```

The service starts syncing when you save. To see what would happen first, run `ezproton pause` before
`edit`, then `ezproton preview`, and `ezproton resume` when you're happy with it. Without the service,
`ezproton sync` syncs once.

The first sync only merges both sides: nothing is deleted.

## Commands

| Command | |
|---|---|
| `ezproton sync [PATH...]` | Sync now: everything, some pairs, or only a part of one. `--yes` goes past the deletion limit (to leave a pair empty you also type its name), `--full` also looks through offloaded folders on Drive, `--quiet` shows only the result |
| `ezproton preview [PAIR...]` | Show what a sync would do. `--list` shows every path, `--excluded` also what's skipped |
| `ezproton last [PAIR...]` | Show how the last sync went. `--log` shows its full log |
| `ezproton undo [PAIR...]` | Reverse the last sync. `--yes` doesn't ask first, `--quiet` shows only the result |
| `ezproton mode PATH [MODE]` | Show or set how a file or folder is synced |
| `ezproton offload PATH...` | Keep files on Drive only, after a few days, `--after` a time, or `--now` |
| `ezproton restore PATH...` | Bring offloaded files back, for good or `--for` a time |
| `ezproton status [PATH...]` | Show how everything stands. Works offline; `--json` is for other programs |
| `ezproton service [on\|off]` | Sync by itself in the background |
| `ezproton pause`, `ezproton resume` | Make the service wait, until resumed or `--for` a time |
| `ezproton check [PAIR...]` | Check the login and the configuration. Exits with 1 if there's a problem |
| `ezproton edit [FILE]` | Edit the `sync`, `rules`, `exclude` or `settings` file |
| `ezproton update` | Update ezproton. `--check` only shows what's new, `--yes` doesn't ask first. `notify on` or `notify off` sets whether the service [tells you](#updates) about new versions |
| `ezproton uninstall` | Remove ezproton, but not your files. `--purge` also removes the settings and records, `--yes` doesn't ask first |
| `ezproton integrations [install\|uninstall NAME]` | Add ezproton to [other programs](#integrations). `update` replaces outdated ones, and with `--quiet` says nothing if there are none |

A *pair* is a local folder and its Drive folder, or a file and its copy on Drive. `ezproton COMMAND --help` says more about each command.

## Modes

Everything is synced both ways unless you say otherwise:

```sh
ezproton mode ~/School/Scans upload          # only to Drive
ezproton mode ~/School/Shared download       # only from Drive
ezproton mode ~/School/VMs ignore            # not at all
ezproton offload ~/School/2024               # on Drive only
ezproton mode ~/School/2024 default          # like the rest again
```

### One-way backups

For a folder that's only copied to Drive, give the whole pair the `upload` mode. With `delete`, what you
delete here also goes to Drive's trash:

```sh
ezproton mode ~/Documents upload delete
```

Only some parts of your computer? Give each its own line in `ezproton edit sync`. The files stay where your
programs expect them:

```
~/.bashrc        : /my-files/Laptop/.bashrc
~/.config/nvim   : /my-files/Laptop/nvim
```

## Integrations

Optional, and installed separately. Both only use the `ezproton` command.

```sh
ezproton integrations                      # which ones are installed
ezproton integrations install folio        # an ezproton menu in the Folio file manager
ezproton integrations install omarchy      # the sync status on the Omarchy bar
ezproton integrations uninstall folio
```

They're updated together with ezproton, and the Folio menu also when you change your pairs with
`ezproton edit`. If you change them some other way, run `ezproton integrations update`.

## Documentation

- [Configuration](docs/configuration.md): the config files, settings and environment variables
- [How it works](docs/how-it-works.md): conflicts, moves, offloading, undo, safety and exit codes
- [ezproton-drive](docs/ezproton-drive.md): how ezproton reaches Drive, and Proton's rules for that
- [Changelog](CHANGELOG.md)

## Contributing

Bug reports, ideas and pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md). Report
vulnerabilities [privately](SECURITY.md).

## Disclaimer

**For personal use.** Proton allows its SDK [only in personal, non-commercial projects](docs/ezproton-drive.md#protons-rules)
for now, and says it isn't ready for production use by others yet. Don't use ezproton commercially.

**Not affiliated with Proton.** ezproton is an independent project. It's not made, endorsed, sponsored or
supported by Proton AG. "Proton" and "Proton Drive" are trademarks of Proton AG, and are only used here to
say what ezproton works with. For help with ezproton, open an issue here instead of asking Proton. Your use
of Proton Drive is still subject to [Proton's terms](https://proton.me/legal/terms).

**No responsibility for lost data.** Keeping your files safe comes first: hundreds of tests cover how
ezproton syncs, fails and recovers, and random ones check that no content gets lost. Still, no software is
free of bugs. ezproton comes as it is, without any warranty, and its authors are not responsible for lost or
damaged data. Sync is not a backup: keep another copy of everything you can't afford to lose.

## License

[MIT](LICENSE). `ezproton-drive` is compiled on your computer together with Proton's SDK, which has
[its own MIT license](sdk/LICENSE.proton.md), and other packages with licenses of their own.
