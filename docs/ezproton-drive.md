# ezproton-drive

Experimental and optional. ezproton normally reaches Drive through Proton's command-line tool,
`proton-drive`. `ezproton-drive` is a second way, built on
[Proton's SDK](https://github.com/ProtonDriveApps/sdk):

- Drive tells the [service](how-it-works.md#the-service) what changed, so changes made elsewhere arrive
  within a minute instead of at the next look through everything.
- One program does everything at once, instead of one for each transfer.
- `undo` restores trashed items by their ID.

The first time it looks through your folders is slower than with `proton-drive`, because it starts with
an empty cache.

## Install

```sh
sdk/install.sh --user       # or without --user, for everyone (uses sudo)
ezproton-drive login        # it has its own login, next to that of proton-drive
ezproton check              # says which program is used
```

It's compiled on your computer, which needs `git` and [Bun](https://bun.sh) 1.4.2.
`sdk/install.sh --uninstall --user` signs out and removes it.

ezproton uses it when it's installed and signed in, and `proton-drive` otherwise. A sync never switches
halfway. Set `EZPROTON_DRIVE` to `proton-drive` or `ezproton-drive` to choose yourself.

## What it's made of

The files in [`sdk/`](../sdk), and the source of Proton's own command-line tool at a fixed commit. Signing
in, keys and the local cache are Proton's code, with the small changes in `sdk/proton.patch`. It
identifies itself to Proton as ezproton, and sends no telemetry.

Proton doesn't support it, and says the SDK isn't ready for use by others yet.
