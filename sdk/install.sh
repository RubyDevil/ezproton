#!/usr/bin/env bash
# Build and install ezproton-drive, the optional program that gives ezproton faster access to Drive.
#
#   sdk/install.sh               install for everyone into /usr/local/bin (uses sudo)
#   sdk/install.sh --user        install just for you into ~/.local/bin
#   sdk/install.sh --uninstall [--user]
#
# It's compiled on this computer, from this folder and the source of Proton's own CLI at the commit
# below. That needs git, and Bun in the version Proton's build asks for (https://bun.sh).

set -euo pipefail

proton_repo=${EZPROTON_SDK_REPO:-https://github.com/ProtonDriveApps/sdk}
proton_commit=df581d96a1eae92afdf088e684f5244fab6da75d   # cli/v0.9.0
sdk_version=0.22.2

user=false uninstall=false
for arg in "$@"; do
    case "$arg" in
        --user) user=true ;;
        --uninstall) uninstall=true ;;
        -h | --help) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "sdk/install.sh: unknown option: $arg" >&2; exit 1 ;;
    esac
done

sudo=()
if $user; then
    bin_dir=${XDG_BIN_HOME:-$HOME/.local/bin}
else
    bin_dir=/usr/local/bin
    ((EUID == 0)) || sudo=(sudo)
fi
target=$bin_dir/ezproton-drive

if $uninstall; then
    if [[ ! -e "$target" ]]; then
        echo "ezproton-drive isn't installed in $bin_dir."
        exit 0
    fi
    # Nothing else could sign out or clear its cache afterwards.
    "$target" logout || echo "Couldn't sign out; you can still do that in your Proton account's list of sessions." >&2
    "${sudo[@]}" rm -f -- "$target"
    echo "Removed $target. ezproton uses proton-drive again."
    exit 0
fi

for tool in git bun; do
    command -v "$tool" >/dev/null || { echo "Building ezproton-drive needs $tool, which was not found." >&2; exit 1; }
done

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
version=$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' "$here/../ezproton")
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

echo "Getting the source of Proton's CLI..."
git init -q "$work"
git -C "$work" fetch -q --depth 1 "$proton_repo" "$proton_commit"
git -C "$work" checkout -q FETCH_HEAD
git -C "$work" apply "$here/proton.patch"
mkdir "$work/cli/src/ezproton"
cp -- "$here"/*.ts "$work/cli/src/ezproton/"

echo "Building ezproton-drive $version..."
build() {
    cd "$work/cli" &&
        bun install --frozen-lockfile &&
        # The source of the SDK itself, next to cli/, uses the same packages.
        ln -s cli/node_modules ../node_modules &&
        # Proton asks every program to say honestly what it is.
        CLI_APP_VERSION_NAME=external-drive-ezproton CLI_VERSION="$version-beta" JS_VERSION="$sdk_version" \
            SENTRY_DSN='' CLI_OUTPUT_DIR=release bun scripts/build-cli.mjs src/ezproton/ezproton-drive.ts
}
(build) >"$work/build.log" 2>&1 || { cat "$work/build.log" >&2; echo "The build failed; nothing was installed." >&2; exit 1; }
built=$work/cli/release/ezproton-drive
"$built" version

"${sudo[@]}" mkdir -p -- "$bin_dir"
"${sudo[@]}" install -m 755 -- "$built" "$target.new"
"${sudo[@]}" mv -f -- "$target.new" "$target"
echo "Installed $target. Next: ezproton-drive login. From then on, ezproton uses it."
