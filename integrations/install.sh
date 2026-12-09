#!/usr/bin/env bash
# Optional extras for ezproton, each on its own and only for you. ezproton needs none of them.
# "ezproton integrations" runs this, and is the easier way.
#
#   integrations/install.sh folio      an ezproton menu in the Folio file manager
#   integrations/install.sh omarchy    an icon with the sync status on the Omarchy bar
#   integrations/install.sh --update folio|omarchy       only replace its files
#   integrations/install.sh --uninstall folio|omarchy
#   integrations/install.sh --check folio|omarchy        unavailable, absent, current or outdated
#
# The Folio menu only shows inside the folders that are synced, so it's outdated once those change.

set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
folio_dir=${XDG_DATA_HOME:-$HOME/.local/share}/folio/plugins/proton-drive
omarchy_dir=${XDG_CONFIG_HOME:-$HOME/.config}/omarchy/plugins/rubydevil.proton

action=install
case "${1:-}" in
    --update | --uninstall | --check) action=${1#--}; shift ;;
esac
[[ $# -gt 0 ]] || { sed -n '2,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 1; }
for part in "$@"; do
    [[ "$part" == folio || "$part" == omarchy ]] || { echo "Choose folio or omarchy, not \"$part\"." >&2; exit 1; }
done

# --- Folio ------------------------------------------------------------------------------

# Its manifest, for the folders that are synced now. Without any there's nothing to show it in.
folio_manifest() {
    # ezproton passes them on. Asking for its status takes longer.
    local folders=${EZPROTON_FOLDERS:-}
    [[ -n "$folders" ]] || folders=$(ezproton status --json | python3 -c '
import json, os, sys
print(json.dumps([row["path"] for row in json.load(sys.stdin)["paths"] if not os.path.isfile(row["path"])]))')
    python3 -c '
import json, sys
folders = [path + "/" for path in json.loads(sys.argv[2])]
if not folders:
    sys.exit("No folders to sync yet. Add some with \"ezproton edit sync\" first.")
manifest = json.load(open(sys.argv[1]))
manifest["actions"][0]["under"] = manifest["details"]["under"] = folders
print(json.dumps(manifest, indent=2))
' "$here/folio/proton-drive/manifest.json" "$folders"
}

folio_installed() { [[ -e "$folio_dir/manifest.json" ]]; }
folio_available() { command -v folio >/dev/null; }

folio_current() {
    local manifest
    cmp -s -- "$here/folio/proton-drive/proton-drive" "$folio_dir/proton-drive" || return
    manifest=$(folio_manifest 2>/dev/null) || return 0
    [[ "$manifest" == "$(cat -- "$folio_dir/manifest.json")" ]]
}

folio_put() {
    local manifest
    manifest=$(folio_manifest)
    install -d -m 755 -- "$folio_dir"
    install -m 755 -- "$here/folio/proton-drive/proton-drive" "$folio_dir/proton-drive"
    printf '%s\n' "$manifest" >"$folio_dir/manifest.json"
    chmod 644 -- "$folio_dir/manifest.json"
}

folio_install() {
    folio_put
    echo "Folio: right-click something in a synced folder > ezproton. Press F5 if Folio is open."
}

folio_update() {
    folio_put
    echo "Updated the Folio menu. Press F5 if Folio is open."
}

folio_uninstall() {
    rm -rf -- "$folio_dir"
    echo "Removed the Folio menu."
}

# --- Omarchy ----------------------------------------------------------------------------

omarchy_installed() { [[ -e "$omarchy_dir/manifest.json" ]]; }
omarchy_available() { command -v omarchy >/dev/null; }
omarchy_current() { diff -rq -- "$here/omarchy/rubydevil.proton" "$omarchy_dir" >/dev/null; }

omarchy_put() {
    install -d -m 755 -- "$omarchy_dir" "$omarchy_dir/i18n"
    install -m 644 -- "$here/omarchy/rubydevil.proton/"{manifest.json,BarWidget.qml} "$omarchy_dir/"
    install -m 644 -- "$here/omarchy/rubydevil.proton/i18n/"*.json "$omarchy_dir/i18n/"
    omarchy-shell shell rescanPlugins >/dev/null
}

# The shell keeps the code of a widget it has loaded before.
omarchy_restart="The bar shows the new version after: omarchy restart shell"

omarchy_install() {
    local updated=false
    if omarchy_installed && ! omarchy_current; then
        updated=true
    fi
    omarchy_put
    # The running shell has to find the new plugin before the bar can take it.
    for _ in {1..20}; do
        omarchy plugin list | grep -q '^rubydevil\.proton ' && break
        sleep 0.25
    done
    omarchy bar put rubydevil.proton --section right
    echo "Omarchy: the cloud on the bar. Click for details, right-click to pause or resume."
    if $updated; then
        echo "$omarchy_restart"
    fi
}

# Leaves it where it is on the bar, or off it.
omarchy_update() {
    omarchy_put || true   # without a running shell, the next one finds it
    echo "Updated the Omarchy widget. $omarchy_restart"
}

omarchy_uninstall() { omarchy plugin remove rubydevil.proton --yes; }

# ----------------------------------------------------------------------------------------

for part in "$@"; do
    if [[ "$action" != check ]]; then
        "${part}_$action"
    elif "${part}_installed"; then
        if "${part}_current"; then echo current; else echo outdated; fi
    elif "${part}_available"; then
        echo absent
    else
        echo unavailable
    fi
done
