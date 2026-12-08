#!/usr/bin/env bash
# Build ezproton-drive, the program that gives ezproton access to Drive.
#
#   sdk/build.sh FILE         build it, and save it as FILE
#   sdk/build.sh --version    only show what its "version" command will say
#
# It's compiled from this folder and the source of Proton's own CLI, at the commit below. That needs
# git. Bun, which compiles it, is downloaded for the moment if this version of it isn't installed.

set -euo pipefail

proton_commit=df581d96a1eae92afdf088e684f5244fab6da75d   # cli/v0.9.0
sdk_version=0.22.2
bun_version=1.4.2   # the one Proton's build asks for

if (($# != 1)) || [[ "$1" == -* && "$1" != --version ]]; then
    sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//' >&2
    exit 1
fi

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
version=$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' "$here/../ezproton")
# The last part changes with this folder, so that install.sh knows when to build it again.
version+=-stable+$(cat -- "$here"/*.ts "$here/proton.patch" "$here/build.sh" | sha256sum | cut -c 1-8)
if [[ "$1" == --version ]]; then
    echo "external-drive-ezproton@$version js@$sdk_version"
    exit
fi

command -v git >/dev/null || { echo "Building ezproton-drive needs git, which was not found." >&2; exit 1; }
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

get_bun() {
    local platform sha256
    platform=$(uname -m)
    platform=${platform/x86_64/x64}
    ! compgen -G '/lib/ld-musl-*' >/dev/null || platform+=-musl
    [[ "$platform" != x64* ]] || grep -qw avx2 /proc/cpuinfo || platform+=-baseline
    case "$platform" in
        x64) sha256=36368faef7527875d5ffa52e53cd48021741f2a83eb6208a8dd64068d422a913 ;;
        x64-baseline) sha256=c678040f14fe0440eb839d37cbd0ce4c051a32da72806ac97de6a6aab6bf728f ;;
        x64-musl) sha256=4835eca59d6da70f4674f5642f6e459dcadab773695b2ed9922d131057989742 ;;
        x64-musl-baseline) sha256=76e1db84e98f22f78de0a87e309bfbbf297732847f9720db36750646c85c8c18 ;;
        aarch64) sha256=54328bbc2d9c8e0c9f892c544d66c57a83b84139e34909e5ee81758f1ac8fda7 ;;
        aarch64-musl) sha256=71760b6c8ea30623b81a4907cb815d48e2ea266f2e73e751534a44a0607950df ;;
        *) echo "ezproton-drive can't be built for $platform." >&2; exit 1 ;;
    esac
    command -v curl >/dev/null || { echo "curl is needed to download Bun." >&2; exit 1; }
    echo "Downloading Bun $bun_version, to build with..."
    curl -fsSL --max-time 900 -o "$work/bun.zip" \
        "https://github.com/oven-sh/bun/releases/download/bun-v$bun_version/bun-linux-$platform.zip" ||
        { echo "Couldn't download Bun." >&2; exit 1; }
    echo "$sha256  $work/bun.zip" | sha256sum -c >/dev/null 2>&1 || { echo "Bun failed its SHA-256 check." >&2; exit 1; }
    python3 -m zipfile -e "$work/bun.zip" "$work"
    chmod +x "$work/bun-linux-$platform/bun"
    PATH=$work/bun-linux-$platform:$PATH
}
if [[ "$(bun --version 2>/dev/null)" != "$bun_version" ]]; then
    get_bun
fi

echo "Getting the source of Proton's CLI..."
source=$work/source
git init -q "$source"
git -C "$source" fetch -q --depth 1 https://github.com/ProtonDriveApps/sdk "$proton_commit"
git -C "$source" checkout -q FETCH_HEAD
git -C "$source" apply "$here/proton.patch"
mkdir "$source/cli/src/ezproton"
cp -- "$here"/*.ts "$source/cli/src/ezproton/"

echo "Building ezproton-drive..."
build() {
    # So that Bun leaves nothing behind.
    export TMPDIR=$work BUN_INSTALL=$work/bun BUN_INSTALL_CACHE_DIR=$work/bun/cache BUN_RUNTIME_TRANSPILER_CACHE_PATH=0
    cd "$source/cli" &&
        bun install --frozen-lockfile --production &&
        # The source of the SDK itself, next to cli/, uses the same packages.
        ln -s cli/node_modules ../node_modules &&
        # Proton asks every program to say honestly what it is.
        CLI_APP_VERSION_NAME=external-drive-ezproton CLI_VERSION=$version JS_VERSION=$sdk_version \
            SENTRY_DSN='' CLI_OUTPUT_DIR=release bun scripts/build-cli.mjs src/ezproton/ezproton-drive.ts &&
        release/ezproton-drive version
}
(build) >"$work/build.log" 2>&1 || { cat "$work/build.log" >&2; echo "The build failed." >&2; exit 1; }
install -m 755 -- "$source/cli/release/ezproton-drive" "$1"
