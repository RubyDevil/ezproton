# ezproton-drive

The program that gives ezproton access to Drive, built on
[Proton's SDK](https://github.com/ProtonDriveApps/sdk). ezproton starts it when needed, and it stops
together with ezproton.

```sh
ezproton-drive login        # sign in, in your browser
ezproton-drive logout       # sign out, and forget what it knows about your Drive
ezproton-drive version
```

> This is a third-party application not officially supported by Proton.

The first time it looks through your folders is slow, at about 5 folders a second, because it starts with an
empty cache.

## Building

`install.sh` compiles it on your computer with [`sdk/build.sh`](../sdk/build.sh), and again after an update
that changed it. [Bun](https://bun.sh), which compiles it, is downloaded for that, checked, and deleted
afterwards, unless you already have the right version. To build it yourself: `sdk/build.sh FILE`.

There are no ready-made downloads: not all packages that Proton's SDK uses are clear about the license they
could be passed on under.

## What it's made of

The files in [`sdk/`](../sdk), and the source of Proton's own command-line tool at a fixed commit. Signing
in, keys and the local cache are Proton's code, with the small changes in `sdk/proton.patch`, under
[Proton's MIT license](../sdk/LICENSE.proton.md). It sends no telemetry.

## Proton's rules

Proton has [guidelines](https://github.com/ProtonDriveApps/sdk#usage-guidelines-for-personal-projects) for
programs that use the SDK:

| Proton asks | Here |
|---|---|
| Only personal, non-commercial projects | ezproton is one. **Don't use it commercially,** although its code has the MIT license |
| Use the SDK and the official addresses | Everything goes through the SDK, and its addresses aren't changed |
| Say honestly which program it is | It identifies itself as `external-drive-ezproton`, with its version |
| Follow Drive's events instead of looking through folders often | It asks for events every 30 seconds, and normally looks through everything once a day |
| No Proton logos, trademarks or design | The logo, colors and design are ezproton's own, and it says everywhere that it's unofficial |
| Say that it's not Proton's when signing in | `ezproton-drive login` starts with that |

Proton says the SDK isn't ready for production use by others yet, and plans to change Drive's encryption
around the end of 2026 or early 2027. From then on, ezproton can't reach Drive until it's updated to an SDK
that supports it. Your files stay where they are, here and on Drive. That's why ezproton
[tells you about new versions](../README.md#updates) by default.
