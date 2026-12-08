# Contributing

Bug reports, ideas and pull requests are welcome. For anything bigger than a fix, open an issue first, so
that we agree on what it should do before you build it.

## The code

| Where | What |
|---|---|
| `ezproton` | The whole program: one Python file that uses only the standard library |
| `sdk/` | [`ezproton-drive`](docs/ezproton-drive.md), in TypeScript |
| `integrations/` | The optional Folio menu and Omarchy widget |
| `docs/how-it-works.md` | What ezproton promises to do. Change it together with the behavior |

## Tests

```sh
python3 -m unittest discover tests                        # through proton-drive
EZPROTON_TEST_SDK=1 python3 -m unittest discover tests    # through ezproton-drive
node --test tests/sdk.test.ts                             # ezproton-drive itself (Node 24 or newer)
```

With `pytest` and `pytest-xdist` installed, `pytest -n auto tests` is a lot faster.

The tests use stand-ins for Drive, and never touch a real account. Some make random changes on both sides
and check that no content is lost: `EZPROTON_RANDOM=50` tries more of them.

A change in behavior needs a test. Anything that deletes, moves or overwrites files also needs one for when
it fails halfway.

## Commits

Commit messages follow [Conventional Commits](https://www.conventionalcommits.org), such as
`fix(service): retry after a lost connection`. Add what users will notice to [CHANGELOG.md](CHANGELOG.md).
