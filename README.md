# ezproton

Back up and sync folders on a Linux computer with Proton Drive, using Proton's official
command-line tool ([`proton-drive`](https://proton.me/support/drive-cli)).

- **Backup:** a one-way copy of chosen folders into one Drive folder (by default
  `My files › Backups › <hostname>`). Deleting a file on the computer deletes it from the backup too.
- **Sync:** two-way pairs. Each laptop folder is kept in sync with its own Drive folder, and the
  pairs can map to any place on Drive (`~/School` ↔ `/my-files/Cégep/Session 3`). Any file or
  folder inside a pair can have [its own mode](#modes): one-way, offloaded or ignored.
- **Offload:** keep old folders [on Drive only](#offloading) and get the disk space back. Their
  files stay visible as small placeholders, and come back for good or for a few days when asked.
- **Background service:** syncs [by itself](#running-it-automatically) as files change.

Everything ends up as normal files on Drive, so you can browse and download them on
drive.proton.me or in Proton's apps. Anything ezproton removes goes to a trash (Drive's trash, or
your desktop trash), never straight to permanent deletion. The one exception is the laptop copy of
an offloaded file, once Drive is confirmed to have the same content.

> **Unofficial.** ezproton is not made by or affiliated with Proton.

---

## Install

```sh
git clone https://github.com/RubyDevil/ezproton.git
cd ezproton
./install.sh            # for everyone: installs into /usr/local/bin (asks for your sudo password)
./install.sh --user     # just for you: installs into ~/.local/bin (no sudo)
```

Or without cloning:

```sh
curl -fsSL https://raw.githubusercontent.com/RubyDevil/ezproton/main/install.sh | bash -s -- --user
```

After installing, `ezproton` is a normal command you can run from any folder. Check it with
`ezproton --version`.

The installer:

- copies `ezproton` into the chosen folder as an executable named `ezproton`, with no `.py`. It's
  fetched from GitHub when the installer isn't run from a clone.
- installs Proton's `proton-drive` into the same folder, unless an equal or newer version is
  already there. It installs the newest stable release listed in Proton's `version.json`, checked
  against the SHA-512 published there. If that fails, it installs the release pinned in
  `install.sh`, checked against the SHA-512 recorded in this repository. Add `--no-proton-drive`
  to skip this step.
- adds a systemd user service for [syncing in the background](#running-it-automatically), without
  turning it on.
- warns if the folder isn't on your `PATH`, which can happen with `~/.local/bin`.

**Update:** run the installer again. It replaces `ezproton` and updates `proton-drive` if a newer
stable release exists.

**Uninstall:** `./install.sh --uninstall`, or `./install.sh --uninstall --user`. This removes
`ezproton`. Your settings, your Drive files and `proton-drive` are left alone. The installer
prints how to remove those too.

### Requirements

- Proton's `proton-drive` command-line tool. The installer installs it. ezproton is tested with
  `proton-drive` 0.9.0.
- Linux with Python 3.9 or newer. Every current desktop distribution has it, and ezproton uses
  only Python's built-in modules.
- Standard command-line tools (coreutils), and `curl` for the installer.
- A Proton account with Drive.
- Files ezproton removes from the computer go to your desktop trash, the standard one your file
  manager shows. ezproton writes it itself (the freedesktop.org trash standard), so it knows
  where each file went for [undo](#undo).

### First steps

```sh
proton-drive auth login     # once: opens a browser to sign in (2FA included)
ezproton edit backup        # list folders to back up
ezproton edit sync          # list folder pairs to sync
ezproton check              # see that everything is set up right
ezproton preview            # see what a run would do, without changing anything
ezproton backup             # back up
ezproton sync               # sync
```

The Proton login is stored in your desktop keyring.

### Optional: `ezproton-drive`

Experimental. A second way to reach Drive, built on
[Proton's SDK](https://github.com/ProtonDriveApps/sdk). One program does everything at once, tells the
[background service](#running-it-automatically) what changed on Drive, reports progress during
uploads and [restores trashed items by ID](#restoring-from-drives-trash).

```sh
sdk/install.sh --user       # or without --user, for everyone (uses sudo)
ezproton-drive login        # once: it has its own login, next to that of proton-drive
ezproton check              # says which program is used
```

It's compiled on your computer, from the files in `sdk/` and the source of Proton's own
command-line tool at a fixed version. That needs `git` and [Bun](https://bun.sh) 1.4.2. Signing in, keys and the
local cache are Proton's code; it identifies itself to Proton as ezproton and sends no telemetry.
Proton doesn't support it, and says that the SDK isn't ready for use by others yet.

ezproton uses it when it's installed and signed in, and `proton-drive` otherwise. To choose, set the
environment variable `EZPROTON_DRIVE` to `proton-drive` or `ezproton-drive`. A run never switches
halfway. `sdk/install.sh --uninstall --user` signs out and removes it.

---

## Commands

```
ezproton backup  [PATH...] [--yes] [--quiet]
ezproton sync    [PATH...] [--full] [--yes] [--quiet]
ezproton offload PATH... [--now | --after TIME]
ezproton restore PATH... [--for TIME]
ezproton mode    PATH [two-way|upload|download|offload|ignore|default] [OPTION]
ezproton status  [PATH...] [--json]
ezproton service [on|off]
ezproton pause   [--for TIME]
ezproton resume
ezproton check   [backup|sync] [PATH...]
ezproton preview [backup|sync] [PATH...] [--list] [--excluded]
ezproton last    [backup|sync] [PATH...] [--log]
ezproton undo last [backup|sync] [PATH...] [--yes] [--quiet]
ezproton edit    [backup|sync|rules|exclude|settings] [--editor COMMAND]
ezproton --help | --version
```

Without `backup` or `sync`, `check`, `preview`, `last` and `undo` cover both. Without `PATH`, a
command covers everything configured. `ezproton` on its own shows the help and does nothing
else.

| Command | What it does |
|---|---|
| `backup` | Runs the backup. |
| `sync` | Runs the sync. With a `PATH` inside a pair, only that part is synced, and nothing is deleted or moved: that takes a look at the whole pair. `--full` also looks through offloaded folders on Drive. |
| `offload` | Keeps files or folders on Drive only (see [Offloading](#offloading)). |
| `restore` | Brings offloaded files or folders back, for good or only `--for` a while. |
| `mode` | Shows how a file or folder is synced, or sets it (see [Modes](#modes)). `default` removes its own rule. |
| `status` | How every pair and every folder with a rule stands: what's here, on Drive only, waiting to be synced or about to be offloaded, and what the service is doing. It only reads this computer, so it's quick and works offline. `--json` is for scripts and plugins. |
| `service` | `on` syncs by itself in the background from now on, and `off` ends that; without either, it syncs by itself in this terminal until stopped (see [Running it automatically](#running-it-automatically)). `pause` stops the sync it's doing and makes it wait, and `resume` ends that. |
| `check` | Shows what's set up, and changes nothing. One line per backup folder: whether it exists, file count, size, excluded paths, its Drive folder, and the last backup. One line per sync pair: both folders, whether each exists, and the last sync. Before those it shows the login status and any config problems. It exits with 1 when it finds a problem (such as a missing folder), so scripts can rely on it. |
| `preview` | A dry run. It reads Drive but changes nothing. Shows what `backup` or `sync` would do: for each kind of action (upload, download, conflict, what goes to which trash) the number of files, their size and a few example paths. `--list` prints every path instead; the full list is also saved in `~/.local/state/ezproton/preview.txt`. Warns if the deletion limit would be hit. `--excluded` also lists every skipped path and why. |
| `last` | How the last run went for each folder or pair: the result, when, how long, what was transferred, and what was skipped. `--log` prints the full output of that run. |
| `undo last` | Reverses the last run, as far as possible (see [Undo](#undo)). It shows what it will do and asks first, unless `--yes` is given. Without a terminal to ask in, `--yes` is required. |
| `edit` | Opens a config file in a terminal editor (see [Editing the config](#editing-the-config)). With no file named, it shows a short menu (in a terminal). |

**`TIME`** is a number and a unit: `30m`, `24h`, `7d`, `2w`.

**`PATH` arguments** must match a configured backup folder, or the laptop folder of a sync pair.
For `sync`, `offload`, `restore`, `mode` and `status`, anything inside a pair works too, and a
placeholder (`notes.pdf.offloaded`) stands for its file.
Relative paths work and are resolved from the current folder, so `cd ~/Music && ezproton sync .`
works. A path that matches nothing is an error that lists what's configured. A path from the wrong
list is an error that says so, for example `ezproton backup ~/Music` when `~/Music` is a sync pair.
`--` ends the options, so the path arguments after it may start with `-`.

**Progress:** in a terminal, `backup`, `sync`, `preview` and `undo` show each step as it happens,
with progress bars where the total is known:

```
sync ~/Music  →  /my-files/Music: checking
  Scanning laptop   [████████████████████] 12340 files
  Listing Drive     ⠹ 248 listed  ·  512 found so far  ·  1 min 10 s
sync ~/Music: running
  Uploading         [███████░░░░░░░░░░░░░] 1.2 GiB / 3.4 GiB  ·  14/37 files  ·  2 min 5 s left
```

How many folders Drive holds is only known once they've all been opened, so "Listing Drive"
shows what's been found so far and the elapsed time, but no bar or time left. `proton-drive`
sends a whole batch of files in one go and says nothing until it's done, so the number of files
moves when a batch finishes. The bar and the bytes move as data is sent (this needs `ss`, part of
iproute2). `ezproton status` shows the same from another terminal. Without a terminal (a timer, or `| tee`), each step
gets one plain line instead, with no bars or redrawing. **`--quiet`** shows only errors and the
final summary.

**`--yes`** lets a run go ahead when it would delete more than the deletion limit (see
[Safety](#safety)).

---

## Configuration

All config files live in `~/.config/ezproton/`. They are plain text, one entry per line. In all of
them:

- blank lines and lines starting with `#` are ignored
- spaces around entries are ignored
- Windows line endings are ignored
- repeated lines are ignored

Paths in config files must start with `/` or `~/`. Relative paths are refused there, so the
result doesn't depend on where ezproton runs.

### `backup`: folders to back up

```
# folder        [: mode]
~/Documents
~/Work          : mirror
/srv/projects
```

Each folder is copied to `<backup root>/<folder name>` on Drive: `~/Documents` goes to
`/my-files/Backups/<hostname>/Documents`. A file can be listed too, such as `~/notes.md`.

The optional mode decides what may be deleted from that folder's backup:

| Mode | Behaviour |
|---|---|
| `own` (default) | Only files and folders that ezproton uploaded are moved to Drive's trash when they're gone from the computer. Anything else in that Drive folder is left alone. |
| `mirror` | The Drive folder is made to match the computer exactly. Anything that isn't on the computer goes to Drive's trash, even files added by hand. Drive files whose content differs from the computer's are replaced. This needs a scan of the Drive folder on every run, which is slower. |

### `sync`: folder pairs to keep in sync

```
# laptop folder : Drive folder
~/Music         : /my-files/Music
~/Pictures      : /my-files/Photos/Laptop
~/School        : /my-files/Cégep/Session 3
```

Drive folders must be inside `/my-files`. They're created if missing.

### `rules`: how parts of a pair are synced

```
# path inside a pair             : mode     [: option]
~/School/2024                    : offload
~/School/2025                    : offload  : 14d
~/School/Course/Virtual machines : ignore
~/School/Scans                   : upload   : delete
```

`ezproton mode`, `offload` and `restore` write these lines, and you can edit them yourself. See
[Modes](#modes) for what they mean. A rule outside every pair is ignored with a warning.

### `exclude`: names to skip

```
node_modules
.venv
*.iso
```

Names or wildcards (`*`, `?`, `[...]`) matched against file and folder names, anywhere inside
backup folders and sync pairs. These are names, not paths, so a line containing `/` is ignored
with a warning. An excluded name is never uploaded. In sync it's never downloaded, and it's never
deleted on either side. Excluded folders on Drive aren't even opened, so excluding big tool
folders (`node_modules`, `.venv`…) also makes listing Drive much faster.

### `settings`

```
backup-root  = /my-files/Backups/<hostname>   # Drive folder that backups go into
separator    = :                              # separator used in the backup and sync files
delete-limit = 50                             # most deletions a run may make without --yes
offload-after = 3d                            # how long offloaded files stay on this computer first
drive-check  = 30m                            # how often the service looks for changes on Drive
```

All of them are optional. `<hostname>` is replaced with the computer's hostname, so renaming the
computer starts a new backup folder unless `backup-root` is set to a fixed path.

**`separator`** splits the fields in `backup` and `sync` lines. It defaults to `:`. Windows doesn't
allow `:` in names, and it's rare in Linux folder names. If a configured path contains the
separator, write it as `\:` (backslash, then the separator), or choose another separator. It can't
be empty, whitespace, `/`, `~` or `#`.

### Rules checked before every run

A run stops before changing anything if:

- a path doesn't start with `/` or `~/`, or a Drive path isn't inside `/my-files`
- the same folder is listed in both `backup` and `sync`
- two backup folders have the same name, such as `~/Work/notes` and `~/School/notes`, so they
  would share one Drive folder
- a rule can't be understood, a path has two rules, or a rule is inside an ignored folder
- folders overlap: a backup folder or sync pair inside another, on the laptop or on Drive. This
  includes the backup root inside a synced Drive folder, or a synced Drive folder inside the
  backup root.
- a listed laptop folder doesn't exist. A missing folder never counts as "everything was
  deleted".

### Editing the config

`ezproton edit <file>` opens the file in an editor, chosen in this order:

1. `--editor COMMAND`
2. `$VISUAL`
3. `$EDITOR`
4. the first found of `nvim`, `vim`, `nano`, `vi`

A missing file is created with a commented example. You edit a temporary copy. When the editor
closes, the copy is checked against the rules above. If there are problems, ezproton lists them
and asks: **e**dit again, **k**eep anyway, or **d**iscard. The real file only changes once you
accept. Without a terminal to ask in, a file with problems is not saved.

---

## How backup works

**The backup folder on Drive is a one-way copy of your computer. Don't add or change files in it
by hand:** a `mirror` folder deletes them on the next run, and an `own` folder may replace them.
Keep anything you add by hand elsewhere on Drive, or in a sync pair.

Each run, for each backup folder:

| On the computer | On Drive |
|---|---|
| New file | Uploaded |
| Changed file (different size or modification time) | Uploaded as a new version. Drive keeps the old versions. |
| Unchanged file | Nothing. It isn't read again. |
| Moved or renamed file or folder | Moved or renamed on Drive too, so nothing is uploaded again (see [Moves and renames](#moves-and-renames)) |
| Deleted file or folder | Moved to Drive's trash. In `own` mode, only if ezproton uploaded it. |
| File that now matches an `exclude` rule | Moved to Drive's trash, because it's no longer part of the backup |
| File that can't be read | Skipped and reported. The copy already on Drive is kept. |
| Symlink | Skipped |

ezproton remembers what it uploaded, in `~/.local/state/ezproton/`. If that record is lost, the
next run uploads again (Proton skips content it already has) and deletes nothing, then carries on
normally.

---

## How sync works

ezproton remembers what both sides of a pair looked like after the last sync. Each run compares
the laptop and Drive against that memory:

| Since the last sync | What sync does |
|---|---|
| Changed or new on the laptop only | Uploads it. On Drive it becomes a new version. |
| Changed or new on Drive only | Downloads it. The laptop's old copy goes to the desktop trash. |
| Changed on both, to the same content | Nothing to transfer |
| Changed on both, differently | **Conflict.** Both copies are kept: the laptop's copy is renamed `name (conflict <hostname> <date>).ext`, and both copies end up on both sides. |
| Deleted on the laptop | Moved to Drive's trash |
| Deleted on Drive | The laptop copy is moved to the desktop trash |
| Deleted on one side, changed on the other | The changed copy is kept and copied back |
| Moved or renamed on one side | The same move on the other side, with nothing transferred again. A change made on the other side meanwhile still comes across, at the new path. |
| Folder created or deleted | The same happens on the other side |

- **First sync of a pair:** it only merges. Whatever is missing on either side is copied over,
  identical files are matched up, and files with the same name but different content become
  conflicts. Nothing is deleted. It's also the slowest sync: the whole Drive folder is listed,
  and files present on both sides are read to compare them. When a pair is big (20,000 files or
  20 GiB and up), `sync` and `preview` say so before starting, with a rough time for the
  listing and a reminder to exclude tool folders first.
- **Content check:** files are compared by size and modification time first. When those differ,
  by SHA-1, the fingerprint Drive stores for every file. So a file touched without being changed
  isn't transferred.
- **Downloads** keep the original modification time.
- **Excluded names and symlinks** are ignored on both sides.
- **Names this computer can't hold:** Linux allows file names up to 255 bytes, without `/`. A
  Drive item with a longer name (invisible characters can make a short-looking name long) is
  left out and reported each run, with a suggestion to rename it on drive.proton.me; `preview`
  lists them too. Downloading them would only hang.

### Moves and renames

ezproton recognises an item that was moved or renamed since the last run, and makes the same move
on the other side instead of trashing the old path and copying everything again. Moving a folder
is one call, whatever it holds, and doesn't count toward the deletion limit.

- **How it knows:** it remembers each item's inode on the laptop (which a move or rename keeps)
  and its node ID on Drive (which Drive keeps too). Records made by older versions have neither:
  the next run adds them. Until then, a moved file is still recognised when exactly one new file
  has the same size, modification time and SHA-1.
- **A move plus an edit** on the other side: the move is made, then the edit comes across as
  usual.
- **Anything unclear isn't treated as a move**, and the old path counts as deleted and the new
  one as new, just as before:
  - moved to different places on the two sides (both copies are kept)
  - moved on one side and deleted on the other (the moved copy is kept)
  - the new path is already taken on the other side (a conflict, as usual)
  - more than one file that could be the moved one
- **A move that fails** (Drive refused it, or something appeared in the way) is reported, and
  everything inside it waits for the next run, which tries again.
- `preview` lists them as `move on Drive` and `move locally`. For a backup, ezproton first checks
  that the Drive copy is still where it left it; if not, the file is uploaded as before.

---

## Modes

Everything in a pair is two-way unless a rule says otherwise. A rule covers a file, or a folder
with everything inside, and the closest rule wins.

| Mode | New and changed files | Deleted files |
|---|---|---|
| `two-way` | Both ways | Both ways |
| `upload` | Laptop → Drive only. Changes made on Drive are never downloaded, and an edit here replaces them (Drive keeps the old versions). | Nothing is deleted on Drive. With the option `delete`, what you delete here goes to Drive's trash. |
| `download` | Drive → laptop only. If you edited a file here and Drive gets a newer one, your copy is kept as `name (conflict …)`. | Nothing is deleted here. With `delete`, what's deleted on Drive goes to the desktop trash, unless you edited it. |
| `offload` | Kept on Drive only: see below | Deleting here never deletes from Drive |
| `ignore` | Left alone on both sides | Left alone on both sides |

- **Changing a mode only merges.** A file that's on one side at that moment is copied or left
  where it is, according to the new mode. It never counts as deleted.
- **Renaming a folder that has a rule** keeps the rule, whether you rename it here or on Drive.
- A file on one side and a folder of the same name on the other are skipped and reported.

### Offloading

```sh
ezproton offload ~/School/2024               # on Drive only, once the files have been here 3 more days
ezproton offload ~/School/2024 --now         # free the space right away
ezproton offload ~/School/2024 --after 14d   # its own waiting time
ezproton restore ~/School/2024/notes.pdf --for 7d    # here for 7 days, then offloaded again
ezproton restore ~/School/2024               # back for good
```

- **Placeholders:** `notes.pdf` becomes `notes.pdf.offloaded`, a tiny text file with the real
  file's date. The folders stay. It has a name of its own so that no program can mistake it for
  the real document and save over it. Placeholders are never uploaded, and deleting or moving one
  does nothing to the real file: it reappears the next time that folder is looked at.
- **The wait** (`offload-after`, 3 days) counts from when you offload the folder, or from when a
  file arrives in it or last changes.
- **New and edited files** in an offloaded folder are uploaded like any other, and leave after
  the wait. A new file with the name of an offloaded one is uploaded under a conflict name, so
  both are kept.
- **Before a laptop copy is deleted,** it's read in full and its SHA-1 compared with what Drive
  lists for it at that moment. If it differs, isn't there, or is open in a program, it stays.
  The copy doesn't go to the desktop trash, since it would still take up the space. File system
  snapshots, if you have them, also hold on to the space until they expire.
- **`--for` a while:** edits made meanwhile are uploaded first, and an edited file stays at least
  the usual wait after the edit.
- **To delete an offloaded file for good,** delete it on drive.proton.me.
- **Offloaded folders aren't looked through on Drive every time,** which makes syncs faster: once
  a week, or with `sync --full`. Files added there from another device get their placeholder then.
- **Downloads that don't fit** are skipped and reported: 1 GiB of the disk is always left free.

---

## Undo

`ezproton undo last [backup|sync] [PATH...]` reverses the most recent run of each backup folder or
sync pair it covers, using the record that run left in `~/.local/state/ezproton/`.

- It lists what it will do and asks before starting. `--yes` skips the question, but not the
  prompts described below. Without a terminal to ask in, `--yes` is required.
- A run can be undone once. An undo can't be undone.
- **Anything changed since the run is left alone.** If you edited a downloaded file afterwards, or
  a newer run already touched a file, that item is skipped and reported. Undo never throws away
  newer work.

| The run did this | Undo does this |
|---|---|
| Uploaded a new file or folder | Moves it to Drive's trash |
| Moved something to Drive's trash | Restores it to its original folder (see below) |
| Uploaded a new version of a file | **Can't be reversed by ezproton.** `proton-drive` has no command for older versions. Undo lists these files, so you can pick the previous version in the file's version history on drive.proton.me. |
| Downloaded a file over a laptop file | Puts the old laptop copy back from the desktop trash |
| Downloaded a new file | Moves it to the desktop trash |
| Moved a laptop file to the desktop trash | Restores it |
| Created a conflict copy | Removes the extra copy on both sides, to the trashes, and restores the original names |
| Moved or renamed something on Drive or on the laptop | Moves it back. Moves you made yourself stay as they are. |
| Offloaded a file | Nothing. Undo lists it: `ezproton restore` brings it back. |

### Restoring from Drive's trash

[`ezproton-drive`](#optional-ezproton-drive) restores exactly the right item. `proton-drive`
restores trashed items by name only, so ezproton records each trashed item's ID and checks it
before restoring:

- **Our item is first in line for its name:** restored. That's always the case when no other
  trashed item has the same name.
- **Other trashed items with the same name are ahead of it:** the order isn't predictable, so
  ezproton asks:

  ```
  3 other files named "essay.docx" are in the Drive trash ahead of yours.
    [m] I'll restore it myself on drive.proton.me   (default)
    [s] Move the others aside, restore mine, then put them back in the trash
    [d] Permanently delete the others, then restore mine
  ```

  - `[s]` restores the others to their original folders one at a time until ours is first,
    restores ours, then puts the others back in the trash. Nothing is lost, but those files
    reappear in their folders for a few seconds, so Proton apps on other devices may briefly
    sync them. If one of them can't be restored, for example because its folder is gone or the
    name is taken, ezproton stops and leaves the rest to you.
  - `[d]` lists the other items with their dates and sizes, and only goes ahead if you type
    `delete`. Those items are gone for good.
  - Without a terminal to ask in (for example a timer), the answer is `[m]`.
- **A file with that name is already back in the original folder:** the restore is refused and
  reported. Nothing is overwritten.

---

## Safety

- **Nothing is permanently deleted,** except laptop copies of [offloaded files](#offloading) that
  Drive has. Drive files go to Drive's trash, and laptop files go to the desktop trash. Restore from drive.proton.me or your file manager. Drive's trash counts toward
  your storage until you empty it.
- **Deletion limit:** a run that would delete more than `delete-limit` items in total (default 50)
  stops before changing anything. Run `ezproton preview` to see the list, then repeat with `--yes`.
- **Drive is asked twice:** before a laptop file goes to the trash because it's gone from Drive,
  ezproton asks Drive for that item itself, so an incomplete listing never deletes anything.
- **The login is checked first,** so a logged-out or offline run fails before doing anything.
- **One run at a time:** a second ezproton run while one is working stops right away.
- **Temporary files:** sync downloads into a hidden `.ezproton-tmp` folder inside the pair, then
  moves each file into place. If a sync is killed before it can clean up, the next sync removes
  the leftover folder, and `check` points it out in the meantime.
- **Read-only folders:** if ezproton can't change something on the laptop (a read-only folder, for
  example), it skips that item, says why, and carries on; the run ends as partial. A conflict it
  can't rename is left exactly as it is. An unexpected error ends the run with a short message,
  records it as failed (so `undo last` still works) and keeps the details in the log.
- **Files changed during a run** (between scanning and transferring) are left for the next run.
- **Interrupted runs:** on Ctrl-C or shutdown, ezproton abandons the current transfer and saves
  what it finished, so `last` shows the run as interrupted and `undo last` can reverse it. Even if
  ezproton is killed outright, each finished action is already on disk. A second Ctrl-C quits at
  once.
- **Partial runs:** if some files fail, the rest still go through. The failures are reported, and
  nothing is deleted because of them.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | Error or usage error. Nothing was changed, or the run stopped early. |
| 2 | Partial: some files were skipped or failed, or an undo left items for you to finish |
| 3 | Stopped by the deletion limit. Repeat with `--yes` to go ahead. |
| 130 | Interrupted (Ctrl-C, or the system shutting down). What finished is saved. |

---

## Running it automatically

### Sync: the service

```sh
ezproton service on         # start it now and at every login
ezproton service off        # stop it for good
ezproton status             # what it's doing
ezproton pause --for 2h     # or without --for, until "ezproton resume"
```

`off` is refused while a sync is running or changes here are still to be synced, also during a
pause or without a connection. `systemctl --user disable --now ezproton` stops it anyway; whatever
wasn't finished is picked up by the next sync.

- **Changes here** are synced a few seconds after they stop.
- **Changes on Drive** are found by looking through it, since `proton-drive` can't announce them:
  every `drive-check` (30 minutes), or less often when looking takes long (it rests four times as
  long as the last look took). [`ezproton-drive`](#optional-ezproton-drive) can: with that, the
  service asks every 30 seconds what changed, and syncs only those folders. It still looks through
  everything when it starts, once a day, and whenever something was skipped.
- **A pause** takes a few seconds, also in the middle of an upload. Files that were done stay done;
  a file that was halfway, and looking through Drive, start again after `resume`.
- **`offload` and `restore`** are handed to the service while it runs, so they return at once.
  They go before everything else, even during a pause.
- **The deletion limit** still holds: it stops, says so in a notification and in `status`, and
  waits for you to run `ezproton sync --yes`. Without a connection it tries again later.
- **Skipped files** show as a warning in `status`, except Drive names this computer can't hold:
  those would warn forever. `ezproton preview` lists them.
- `last` and `undo last` are about the last sync that did something, which may be a small one.

Run `ezproton preview` before turning it on, and set an `ignore` rule on anything big that keeps
changing, such as virtual machines: every change means uploading the whole file again.

### Backup: a timer

The service doesn't run backups. For those, use a systemd user timer:

`~/.config/systemd/user/ezproton-backup.service`
```ini
[Unit]
Description=ezproton backup

[Service]
Type=oneshot
ExecStart=ezproton backup --quiet
```

`~/.config/systemd/user/ezproton-backup.timer`
```ini
[Unit]
Description=Daily ezproton backup

[Timer]
OnCalendar=daily
RandomizedDelaySec=30min
Persistent=true

[Install]
WantedBy=timers.target
```

```sh
systemctl --user enable --now ezproton-backup.timer
```

A run stopped by the deletion limit exits with code 3 and waits for you to run it with `--yes`.

---

## Optional extras

ezproton is complete without these, and `install.sh` never installs them. Each is separate, needs
no `sudo`, and is removed with `--uninstall`:

```sh
integrations/install.sh folio       # for the Folio file manager
integrations/install.sh omarchy     # for the Omarchy bar
integrations/install.sh --uninstall folio
```

- **Folio:** a *Proton Drive* submenu on files and folders in your sync pairs: download an
  offloaded one for 24 hours, 7 days, 30 days or for good, offload it, or change its mode. In the
  columns layout, the details of a selected file say how it stands. Run it again after changing
  the sync pairs.
- **Omarchy:** a cloud on the bar that shows whether the service is up to date, syncing, paused,
  off or needs a look. Click it for how far the current run is, also one you started by hand, and
  for every pair and every folder with its own mode, and to turn the service on or off;
  right-click to pause or resume.

Both only call the `ezproton` command, so other programs can do the same: `ezproton status --json`
has everything they show.

---

## Good to know

- **Speed:** ezproton lists about 36 Drive folders a second, so 20,000 folders take about 10
  minutes. It asks 8 copies of `proton-drive` at the same time (about 50 MB of memory each) and
  closes them when they aren't needed. With more, set with `EZPROTON_LIST_WORKERS`, Proton soon
  refuses requests. If Proton throttles the listings ("too many requests") or the network blips,
  ezproton waits and retries a few times (2, 4, 8… seconds, set with `EZPROTON_RETRY_DELAY`, with
  some randomness), says so on the progress line, and halves how many it lists at once before
  ramping back up. A listing that fails for good stops the whole walk straight away. `proton-drive`
  keeps a local cache in `~/.cache/proton-drive-cli/`; when many calls run at once, one occasionally
  finds it locked ("database is locked") as it starts, and ezproton simply tries that call again.
  The first upload of video and music collections takes as long as your connection needs.
- **No time limit on transfers:** uploads and downloads take as long as your connection needs.
  Up to 6 Drive folders download at the same time, and the progress bar moves as data arrives. A
  download that stops making progress for 5 minutes (`EZPROTON_STALL_TIMEOUT`) is restarted, up to
  twice; after that it's reported and tried again on the next run.
  Quick calls to `proton-drive` (listing, checking, trashing) count as hung after 300 seconds;
  change that with the `EZPROTON_CALL_TIMEOUT` environment variable.
- **Thumbnails:** Proton makes a preview image for pictures as they upload. If it can't (a file
  named `.png` that isn't really one, for example), that file is uploaded again without a
  preview instead of failing.
- **Not kept:** permissions, ownership and symlinks. This is a file backup, not a system image.
- **The Proton login** in your keyring can reach your whole Drive, and so can anything running as
  your user. Revoke it with `proton-drive auth logout`, or in your Proton account's session list.
- **`proton-drive` is young** (0.x). If an update changes its behaviour, ezproton fails with an
  error rather than reporting success. Tested with 0.9.0.
- **Logs:** everything `proton-drive` said is saved in `~/.local/state/ezproton/`: `backup.log`,
  `sync.log`, `preview.log` and `check.log` for the latest run of each command, including runs that
  failed before transferring anything. Error messages quote `proton-drive`'s actual message and
  point to the log; `ezproton last --log` shows each folder's or pair's part of the last run. A
  listing that fails with an unfamiliar error is tried twice more before ezproton gives up.
- **Your files:** ezproton writes config to `~/.config/ezproton/`, its records to
  `~/.local/state/ezproton/`, and nothing else outside your folders and your Drive. If the records
  are lost, the next sync merges, as on a first sync. If the `rules` file is lost, offloaded files
  are downloaded again. Neither deletes anything.

---

## Development

```sh
python3 -m unittest discover tests                        # through proton-drive
EZPROTON_TEST_SDK=1 python3 -m unittest discover tests    # the same, through ezproton-drive
node --test tests/sdk.test.ts                             # ezproton-drive itself
```

The tests use a fake `proton-drive`, `ezproton-drive` and SDK, which keep their "Drive" in a
temporary folder or in memory. They never touch a real Proton account. One of them makes random changes on both sides and checks that no content
is ever lost; `EZPROTON_RANDOM=50` makes it try 50 scenarios instead of 2.
