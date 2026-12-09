#!/usr/bin/env bash
# Install, update or uninstall ezproton.
#
#   ./install.sh                 install for everyone into /usr/local/bin (uses sudo)
#   ./install.sh --user          install just for you into ~/.local/bin
#   ./install.sh --no-service    don't install the background service
#   ./install.sh --uninstall [--user]
#
# Without a clone:  curl -fsSL https://raw.githubusercontent.com/RubyDevil/ezproton/main/install.sh | bash -s -- --user
#
# ezproton-drive, the program that gives it access to Drive, is built on this computer: see sdk/build.sh.

set -euo pipefail

usage() {
    sed -n '2,10p' "${BASH_SOURCE[0]:-/dev/null}" 2>/dev/null | sed 's/^# \{0,1\}//' ||
        echo "Usage: install.sh [--user] [--no-service] [--uninstall]"
}

user=false service=true uninstall=false
for arg in "$@"; do
    case "$arg" in
        --user) user=true ;;
        --no-service) service=false ;;
        --uninstall) uninstall=true ;;
        -h | --help) usage; exit 0 ;;
        *) echo "install.sh: unknown option: $arg" >&2; usage >&2; exit 1 ;;
    esac
done

if $user; then
    bin_dir=${XDG_BIN_HOME:-$HOME/.local/bin}
    unit_dir=${XDG_DATA_HOME:-$HOME/.local/share}/systemd/user
    share_dir=${XDG_DATA_HOME:-$HOME/.local/share}/ezproton
    sudo=()
else
    bin_dir=/usr/local/bin
    unit_dir=/usr/local/lib/systemd/user
    share_dir=/usr/local/share/ezproton
    sudo=()
    if ((EUID != 0)); then
        command -v sudo >/dev/null || { echo "sudo is needed to install into $bin_dir (or use --user)." >&2; exit 1; }
        sudo=(sudo)
    fi
fi

say() { printf '%s\n' "$*"; }

if $uninstall; then
    if [[ -e "$bin_dir/ezproton" ]]; then
        systemctl --user disable --now ezproton.service 2>/dev/null || true
        if [[ -e "$bin_dir/ezproton-drive" ]]; then
            # Nothing else could sign out or clear its cache afterwards.
            "$bin_dir/ezproton-drive" logout ||
                echo "Couldn't sign out; you can still do that in your Proton account's list of sessions." >&2
        fi
        "${sudo[@]}" rm -f -- "$bin_dir/ezproton" "$bin_dir/ezproton-drive" "$unit_dir/ezproton.service"
        "${sudo[@]}" rm -rf -- "$share_dir"
        say "Removed ezproton and ezproton-drive from $bin_dir."
    else
        say "ezproton isn't installed in $bin_dir."
    fi
    say "Your files, and your settings and records in ~/.config/ezproton and ~/.local/state/ezproton, are still there."
    exit 0
fi

temporary=$(mktemp -d)
trap 'rm -rf -- "$temporary"' EXIT

# --- The programs -----------------------------------------------------------------------

command -v python3 >/dev/null || { echo "ezproton needs Python 3.9 or newer (python3 was not found)." >&2; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' ||
    { echo "ezproton needs Python 3.9 or newer; this is $(python3 --version)." >&2; exit 1; }

here=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
    here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
fi
if [[ -z "$here" || ! -f "$here/ezproton" ]]; then
    command -v git >/dev/null || { echo "git is needed to download ezproton." >&2; exit 1; }
    say "Downloading ezproton..."
    here=$temporary/source
    git clone -q --depth 1 --branch "${EZPROTON_REF:-main}" https://github.com/RubyDevil/ezproton "$here"
fi

first=true
[[ ! -e "$bin_dir/ezproton-drive" ]] || first=false
new_drive=false
drive_version=$("$here/sdk/build.sh" --version)
if [[ "$("$bin_dir/ezproton-drive" version 2>/dev/null)" != "$drive_version" ]]; then
    new_drive=true
    "$here/sdk/build.sh" "$temporary/ezproton-drive" || { echo "Nothing was installed." >&2; exit 1; }
fi

put() {
    "${sudo[@]}" install -m 755 -- "$1" "$bin_dir/$2.new"
    "${sudo[@]}" mv -f -- "$bin_dir/$2.new" "$bin_dir/$2"
}
"${sudo[@]}" mkdir -p -- "$bin_dir"
if $new_drive; then
    put "$temporary/ezproton-drive" ezproton-drive
fi
put "$here/ezproton" ezproton
# What "ezproton integrations" needs. With a strict umask, only root could read it without chmod.
"${sudo[@]}" rm -rf -- "$share_dir"
"${sudo[@]}" mkdir -p -- "$share_dir"
"${sudo[@]}" cp -r -- "$here/integrations" "$share_dir/"
printf '%s\n' "$bin_dir" | "${sudo[@]}" tee -- "$share_dir/installed-in" >/dev/null   # for "ezproton update"
"${sudo[@]}" chmod -R u=rwX,go=rX -- "$share_dir"
say "Installed $("$bin_dir/ezproton" --version) in $bin_dir."

# --- News about updates -----------------------------------------------------------------

# Asked once, and before the service starts. Without a terminal to ask in, it's on.
ask_about_updates() {
    local answer
    if grep -qsE '^[[:space:]]*update-check[[:space:]]*=' "${XDG_CONFIG_HOME:-$HOME/.config}/ezproton/settings" ||
        [[ ! -t 1 ]] || ! { : </dev/tty; } 2>/dev/null; then
        return
    fi
    say ""
    say "Proton plans to change Drive's encryption around the end of 2026 or early 2027. Versions of"
    say "ezproton from before that will stop working, so it's recommended to let it tell you about new"
    say "ones. The service then asks GitHub once a day. It never installs anything by itself."
    read -r -p "Tell you about new versions? [Y/n] " answer </dev/tty || answer=""
    case "$answer" in
        [nN]*) "$bin_dir/ezproton" update notify off ;;
        *) "$bin_dir/ezproton" update notify on ;;
    esac
    say ""
}

if $service && [[ -z "${EZPROTON_UPDATING:-}" ]] && { ((EUID != 0)) || $user; }; then
    ask_about_updates
fi

# --- The service ------------------------------------------------------------------------

install_service() {
    local unit=$unit_dir/ezproton.service new=true
    [[ ! -e "$unit" ]] || new=false
    sed "s|@BIN@|$bin_dir|g" "$here/ezproton.service" >"$temporary/ezproton.service"
    if $user; then
        mkdir -p -- "$unit_dir"
    else
        # With a strict umask, mkdir would make folders that only root can open.
        "${sudo[@]}" install -d -m 755 -- "$(dirname -- "$unit_dir")" "$unit_dir"
    fi
    "${sudo[@]}" install -m 644 -- "$temporary/ezproton.service" "$unit"
    if ! $user && ((EUID == 0)); then
        say "Installed the background service. Everyone turns on their own: ezproton service on"
    elif ! systemctl --user daemon-reload 2>/dev/null; then
        say "The background service needs systemd. Without it, run \"ezproton service\" yourself."
    elif $new; then
        "$bin_dir/ezproton" service on || true
    fi
}

if $service; then
    install_service
fi
# An update leaves the service on or off, as it was.
systemctl --user try-restart ezproton.service 2>/dev/null || true

if ((EUID != 0)) || $user; then
    "$bin_dir/ezproton" integrations update --quiet || true
fi

case ":$PATH:" in
    *":$bin_dir:"*) ;;
    *)
        say ""
        say "Note: $bin_dir is not on your PATH, so typing \"ezproton\" won't find it yet."
        say "Add this line to your shell's startup file (such as ~/.bashrc), then open a new terminal:"
        say "  export PATH=\"$bin_dir:\$PATH\""
        ;;
esac

if $first; then
    say ""
    say "Next: ezproton-drive login, then ezproton edit sync."
    say "ezproton is unofficial: not made by, affiliated with or supported by Proton."
fi
