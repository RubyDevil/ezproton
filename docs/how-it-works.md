# How it works

- [Syncing](#syncing)
- [Modes](#modes)
- [Offloading](#offloading)
- [The service](#the-service)
- [Undo](#undo)
- [Safety](#safety)
- [Limits and speed](#limits-and-speed)

## Syncing

ezproton remembers what both sides of a pair looked like after the last sync, and compares each side
with that:

| Since the last sync | What happens |
|---|---|
| New or changed here | Uploaded. A changed file becomes a new version on Drive. |
| New or changed on Drive | Downloaded. The old copy here goes to the desktop trash. |
| Changed on both sides, to the same content | Nothing |
| Changed on both sides, differently | **Conflict:** the copy here is renamed `name (conflict <hostname> <date>).ext`, and both end up on both sides |
| Deleted here | Moved to Drive's trash |
| Deleted on Drive | Moved to the desktop trash |
| Deleted on one side, changed on the other | The changed file is kept, and copied back |
| Moved or renamed on one side | Moved or renamed on the other, with nothing transferred again |

- **The first sync only merges.** What's missing on either side is copied, identical files are matched
  up, different files with the same name become conflicts, and nothing is deleted. It's also the
  slowest one: everything on Drive is listed.
- **What counts as changed:** size and modification time are compared first, and when those differ,
  the SHA-1 that Drive keeps for every file. A file that was only touched isn't transferred.
- **Not synced:** symlinks, permissions and ownership; [excluded names](configuration.md#exclude-names-to-skip);
  and Drive names longer than the 255 bytes Linux allows, which are reported.

### Moves and renames

An item is recognised by its inode here and its ID on Drive, which both survive a move. Moving a
folder is one call to Drive, whatever it holds, and doesn't count toward the deletion limit.

Anything unclear isn't treated as a move: an item moved to different places on both sides, moved on
one side and deleted on the other, or moved to a path that's already taken. The old path then counts
as deleted and the new one as new, and no content is lost. A move that fails is tried again in the
next sync, together with everything inside it.

### Pairs inside each other

With `~/School : /my-files/School` and `~/CEGEP : /my-files/School/CEGEP`, the first pair never touches
what belongs to the second, on either side. Deleting the folder around it here doesn't delete it on Drive.

- **The symlink** `~/School/CEGEP` is only there for you: ezproton never syncs through it. It follows the
  config, but it's made only once: deleted, it isn't put back. It's also never made where something else
  was, because it would look like what you deleted, and what you delete in it is deleted in `~/CEGEP`.
  Symlinks you made yourself are left alone. `autolink = off` removes the ones ezproton made; turned on
  again, it makes them all again.
- **A real file or folder in its place** isn't synced. `sync`, `status` and `check` say so.
- **A new pair whose folder is still in its old place** isn't synced until it's moved, so that there's never
  a second copy. `ezproton edit sync` offers to move it, also into an empty folder.
- **Paths** such as `~/School/CEGEP/notes.pdf` in a command or a rule mean `~/CEGEP/notes.pdf`.
- **Moved or renamed on Drive:** a pair's Drive folder is recognised by its ID. If it, or a folder around
  it, gets another name or place, ezproton changes the line in `sync` and goes on.

## Modes

Everything in a pair is two-way unless a rule says otherwise. A rule covers a file, or a folder with
everything inside, and the closest rule wins. A whole pair can have one too.

| Mode | New and changed files | Deleted files |
|---|---|---|
| `two-way` | Both ways | Both ways |
| `upload` | Only to Drive. What changes there is never downloaded, and an edit here replaces it (Drive keeps the old versions). | Nothing is deleted on Drive. With `delete`, what you delete here goes to Drive's trash. |
| `download` | Only from Drive. If a file changed on both sides, yours is kept as `name (conflict …)`. | Nothing is deleted here. With `delete`, what's deleted on Drive goes to the desktop trash, unless you edited it. |
| `offload` | [Kept on Drive only](#offloading) | Deleting here never deletes from Drive |
| `ignore` | Left alone | Left alone |

Changing a mode only merges: a file that's on one side at that moment never counts as deleted. A rule
follows its folder when that is moved or renamed.

## Offloading

```sh
ezproton offload ~/School/2024                     # once its files have been here 3 more days
ezproton offload ~/School/2024 --now               # right away
ezproton restore ~/School/2024/notes.pdf --for 7d  # back for 7 days, then offloaded again
ezproton restore ~/School/2024                     # back for good
```

- **Placeholders:** `notes.pdf` becomes `notes.pdf.offloaded`, a tiny text file. The different name
  keeps programs from saving over the real document. Deleting or moving a placeholder does nothing to
  the real file. To delete an offloaded file for good, delete it on drive.proton.me.
- **The wait** (`offload-after`) counts from when you offload a folder, or from when a file in it
  arrives or last changes. New and edited files are uploaded like any other, and leave after the wait.
- **Before a local copy is removed,** it's read in full and its SHA-1 compared with what Drive lists at
  that moment. If that differs, or the file is open in a program, it stays. The copy doesn't go to the
  desktop trash, which would still take up the space.
- **Offloaded folders are looked through on Drive once a week,** or with `sync --full`. Files added
  there from elsewhere get their placeholder then.

## The service

A systemd user service that syncs by itself. The installer turns it on, and `ezproton service on` and `off`
switch it, now and for every login. Until there are folders to sync, it only waits for them.

- **Changes here** are synced a few seconds after they stop.
- **Changes on Drive** arrive within a minute: Drive is asked every 30 seconds what changed, and only those
  folders are synced. After a restart the service goes on from where it was, with what changed here and on
  Drive in the meantime.
- **It looks through everything** once a day, when the config changed while it was off, and `drive-check`
  (6 hours) after something was skipped. Proton asks programs not to do that often.
- **`pause`** takes a few seconds, also in the middle of an upload. A file that was halfway starts again
  after `resume`.
- **`offload` and `restore`** are handed to the service while it runs. They go first, even during a pause.
- **At the deletion limit** it stops, sends a notification, and waits for `ezproton sync --yes`.
- **`off` is refused** while something is still to be synced. `systemctl --user disable --now ezproton`
  stops it anyway; the next sync picks up what's left.

A new pair is synced as soon as it's saved. To run `ezproton preview` first, `pause` before adding it. Set big files that keep changing, such as virtual
machines, to `ignore`: every change uploads the whole file again.

## Undo

`ezproton undo` reverses the last sync of each pair. It shows what it will do and asks first. Without a
terminal to ask in, it needs `--yes`. A sync can be undone once, and anything that changed since is left
alone and reported.

| The sync did this | Undo does this |
|---|---|
| Uploaded a new file or folder | Moves it to Drive's trash |
| Uploaded a new version | Lists it: pick the previous version on drive.proton.me |
| Downloaded a file | Moves it to the desktop trash, and puts back the copy it replaced |
| Moved something to a trash | Restores it |
| Kept both copies of a conflict | Removes the extra copy and restores the name |
| Moved or renamed something | Moves it back |
| Offloaded a file | Lists it: `ezproton restore` brings it back |

## Safety

- **Nothing is deleted for good,** except local copies of offloaded files that Drive has. Everything else
  goes to Drive's trash or the desktop trash.
- **Deletion limit:** a sync that would delete more than `delete-limit` items stops before changing
  anything. If it would also leave a pair empty on one side, `--yes` isn't enough: you're asked to type
  the folder's name, in a terminal.
- **A single file is never deleted** because it's gone from the other side.
- **A missing folder never counts as emptied.** If a pair's folder doesn't exist, that pair isn't synced, and
  the others are.
- **Drive is asked twice** before something is deleted here because it's gone from Drive.
- **Names that can't be decrypted:** Drive lists such items, so they never count as deleted. They're left
  alone on both sides and reported, and the rest is synced. If it's the Drive folder of a pair, that pair
  isn't synced.
- **Interrupted syncs:** each finished step is saved at once, also when ezproton is killed. The next sync
  goes on from there, and `undo` can reverse it. A second Ctrl-C quits without waiting.
- **Power cuts:** files are on the disk before they get their real names, and before ezproton records that
  they're in sync. What's lost in a power cut isn't taken for something you edited or deleted.
- **Files that change during a sync** are left for the next one. Files that can't be read or written are
  skipped and reported, and the rest goes on.
- **One at a time:** a second sync refuses to start while one is running.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | Error. Nothing was changed, or the sync stopped early |
| 2 | Partial: something was skipped or failed, or an undo left something to you |
| 3 | Stopped by the deletion limit |
| 130 | Interrupted. What finished is saved |

## Limits and speed

- **Listing:** about 35 Drive folders a second, so 20,000 folders take about 10 minutes. The very first time
  is slower, at about 5 a second. If Proton refuses requests, ezproton slows down and tries again.
- **Transfers** have no time limit. A download that stops making progress is restarted.
- **The disk is never filled:** 1 GiB always stays free, and downloads that don't fit are skipped and
  reported.
- **Thumbnails:** a picture Proton can't make a preview of is uploaded without one.
- **The login** in your keyring can reach your whole Drive, and so can anything running as your user. To
  revoke it: `ezproton-drive logout`, or the session list of your Proton account.
