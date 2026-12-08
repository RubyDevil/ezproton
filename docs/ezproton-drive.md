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

> This is a third-party application not officially supported by Proton.

It's compiled on your computer, which needs `git` and [Bun](https://bun.sh) 1.4.2.
`sdk/install.sh --uninstall --user` signs out and removes it.

ezproton uses it when it's installed and signed in, and `proton-drive` otherwise. A sync never switches
halfway. Set `EZPROTON_DRIVE` to `proton-drive` or `ezproton-drive` to choose yourself.

## What it's made of

The files in [`sdk/`](../sdk), and the source of Proton's own command-line tool at a fixed commit. Signing
in, keys and the local cache are Proton's code, with the small changes in `sdk/proton.patch`, under
[Proton's MIT license](../sdk/LICENSE.proton.md). It sends no telemetry.

## Proton's rules

Proton has [guidelines](https://github.com/ProtonDriveApps/sdk#usage-guidelines-for-personal-projects) for
programs that use the SDK:

| Proton asks | Here |
|---|---|
| Only personal, non-commercial projects | ezproton is one. **Don't use `ezproton-drive` commercially** |
| Use the SDK and the official addresses | Everything goes through the SDK, and its addresses aren't changed |
| Say honestly which program it is | It identifies itself as `external-drive-ezproton`, with its version |
| Follow Drive's events instead of looking through folders often | It asks for events every 30 seconds, and normally looks through everything once a day |
| No Proton logos, trademarks or design | The logo, colors and design are ezproton's own, and it says everywhere that it's unofficial |
| Say that it's not Proton's when signing in | `ezproton-drive login` starts with that |

Proton says the SDK isn't ready for production use by others yet, and plans to change Drive's encryption
around the end of 2026 or early 2027. From then on, `ezproton-drive` won't work until it's updated to an SDK
that supports it. `EZPROTON_DRIVE=proton-drive` goes back to Proton's own tool, which needs its own update
then.
