# Configuration

The config files are in `~/.config/ezproton/`, one entry per line. `ezproton edit FILE` opens one in
`$VISUAL`, `$EDITOR`, or the first of `nvim`, `vim`, `nano` and `vi`, and checks it before saving.
Without a terminal to ask in, a file with problems is not saved.

Blank lines, repeated lines and lines starting with `#` are ignored. Paths start with `/` or `~/`.

## `sync`: the folders to sync

```
# local folder  : Drive folder
~/Music         : /my-files/Music
~/Pictures      : /my-files/Photos/Laptop
~/School        : /my-files/Cégep/Session 3
```

Each line is a *pair*. Drive folders are `/my-files` or inside it, and are created if missing. Write
`\:` for a `:` in a path.

### Single files

```
~/.bashrc       : /my-files/Laptop/.bashrc
```

A file needs the same name on both sides. Nothing else in its folder is touched, and the `exclude` file
doesn't apply to it. Deleted on one side, it comes back from the other: to stop syncing a file, remove its
line. A symlink isn't synced; use the file it leads to.

### Folders inside each other on Drive

A folder can be inside another pair's on Drive, and somewhere else here:

```
~/School        : /my-files/School
~/CEGEP         : /my-files/School/CEGEP
```

`~/School` then leaves `CEGEP` to the second line, and shows it with a symlink, `~/School/CEGEP`. If that
folder already exists, `ezproton edit sync` offers to move it to `~/CEGEP`, and `~/CEGEP` isn't synced
until it's there. See
[how it works](how-it-works.md#pairs-inside-each-other). This works for single files too. On this computer,
pairs can't be inside each other.

## `rules`: how parts of a pair are synced

```
# path inside a pair             : mode     [: option]
~/School/2024                    : offload
~/School/2025                    : offload  : 14d
~/School/Course/Virtual machines : ignore
~/School/Scans                   : upload   : delete
```

`ezproton mode`, `offload` and `restore` write these lines; you can also edit them yourself.
[Modes](how-it-works.md#modes) explains what they do. A rule outside every pair is ignored with a
warning.

## `exclude`: names to skip

```
node_modules
.venv
*.iso
```

Names or wildcards (`*`, `?`, `[...]`), matched against file and folder names anywhere inside your
pairs. They're names, not paths: a line with a `/` is ignored with a warning.

Excluded items are never uploaded, downloaded or deleted, on either side. Excluded folders on Drive
aren't opened either, so excluding big tool folders makes syncs much faster.

## `settings`

| Setting | Default | |
|---|---|---|
| `delete-limit` | `50` | Most deletions a sync may make without `--yes` |
| `offload-after` | `3d` | How long offloaded files stay on this computer first |
| `drive-check` | `6h` | How soon [the service](how-it-works.md#the-service) looks through everything again after something was skipped, at least `1h` |
| `autolink` | `on` | Whether a pair [inside another on Drive](#folders-inside-each-other-on-drive) is shown there with a symlink |
| `update-check` | `on` | Whether the service asks GitHub once a day for a newer ezproton, and notifies you. It's on because older versions [stop working](ezproton-drive.md#protons-rules) when Proton changes Drive's encryption. `ezproton update notify off` turns it off |

Write them as `delete-limit = 100`. Times are a number and a unit: `30m`, `24h`, `7d`, `2w`.

## Environment variables

| Variable | Default | |
|---|---|---|
| `EZPROTON_LIST_WORKERS` | `8` | How many Drive folders to list at once. With many more, Proton refuses requests |
| `EZPROTON_RETRY_DELAY` | `2` | Seconds before a failed listing is tried again; each retry waits twice as long |
| `EZPROTON_CALL_TIMEOUT` | `300` | Seconds before a call to Drive, other than a transfer, counts as hung |
| `EZPROTON_STALL_TIMEOUT` | `300` | Seconds a download may make no progress before it's restarted |
| `NO_COLOR` | | Set it to turn colors off |

## Files ezproton writes

| Where | What |
|---|---|
| `~/.config/ezproton/` | The files above |
| `~/.local/state/ezproton/` | What it remembers between syncs, and logs of the latest `sync`, `preview` and `check` |

If the records are lost, the next sync merges, as a first sync does. If `rules` is lost, offloaded
files are downloaded again. Neither deletes anything.
