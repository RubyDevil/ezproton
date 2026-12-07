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

Each line is a *pair*. Drive folders must be inside `/my-files`, and are created if missing. Write
`\:` for a `:` in a path. Pairs can't overlap, on either side.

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
| `drive-check` | `30m` | How often the service looks through Drive for changes |

Write them as `delete-limit = 100`. Times are a number and a unit: `30m`, `24h`, `7d`, `2w`.

## Environment variables

| Variable | Default | |
|---|---|---|
| `EZPROTON_DRIVE` | | `proton-drive` or `ezproton-drive`: the program to [reach Drive with](ezproton-drive.md) |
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
