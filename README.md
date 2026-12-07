# ezproton

Sync folders on a Linux computer with Proton Drive.

- **Two-way sync** between any local folder and any Drive folder, also one inside another on Drive, and of
  single files.
- **A mode for every file or folder:** both ways, upload only, download only, or not at all.
- **Offloading:** keep old files on Drive only and get the disk space back. They stay visible as small
  placeholders, and come back when you ask.
- **A background service** that syncs as files change.
- **Careful with your files:** deletions go to a trash, big ones need your approval, and the last sync can
  be undone.

Your files stay normal files on Drive, so Proton's website and apps can open them.

> Unofficial: not made by or affiliated with Proton.

## Install

You need Linux, Python 3.9 or newer, `curl`, and a Proton account with Drive.

```sh
git clone https://github.com/RubyDevil/ezproton.git
cd ezproton
./install.sh --user     # into ~/.local/bin; without --user, into /usr/local/bin for everyone (uses sudo)
```

This also installs Proton's command-line tool, [`proton-drive`](https://proton.me/support/drive-cli), after
checking its SHA-512. Add `--no-proton-drive` to skip that. ezproton is tested with `proton-drive` 0.9.0.

Run the installer again to update. `./install.sh --uninstall --user` removes ezproton, and leaves your
settings and files alone.

## Get started

```sh
proton-drive auth login     # sign in, in your browser
ezproton edit sync          # choose the folders, such as  ~/Music : /my-files/Music
ezproton preview            # see what would happen
ezproton sync               # do it
ezproton service on         # from now on, sync by itself
```

The first sync only merges both sides: nothing is deleted.

## Commands

| Command | |
|---|---|
| `ezproton sync [PATH...]` | Sync now: everything, some pairs, or only a part of one. `--yes` goes past the deletion limit, `--full` also looks through offloaded folders on Drive, `--quiet` shows only the result |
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
integrations/install.sh folio       # a Proton Drive menu in the Folio file manager
integrations/install.sh omarchy     # the sync status on the Omarchy bar
integrations/install.sh --uninstall folio
```

Run the first one again after changing your pairs.

## Documentation

- [Configuration](docs/configuration.md): the config files, settings and environment variables
- [How it works](docs/how-it-works.md): conflicts, moves, offloading, undo, safety and exit codes
- [ezproton-drive](docs/ezproton-drive.md): an experimental, faster way to hear about changes on Drive
- [Changelog](CHANGELOG.md)

## Development

ezproton is one Python file that uses only the standard library.

```sh
python3 -m unittest discover tests                        # through proton-drive
EZPROTON_TEST_SDK=1 python3 -m unittest discover tests    # through ezproton-drive
node --test tests/sdk.test.ts                             # ezproton-drive itself
```

The tests use stand-ins for Drive and never touch a real account. Some make random changes on both sides
and check that no content is lost; `EZPROTON_RANDOM=50` tries more of them.
