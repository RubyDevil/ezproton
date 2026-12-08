#!/usr/bin/env bash
# Optional extras for ezproton, each on its own and only for you. ezproton needs none of them.
#
#   integrations/install.sh folio      a Proton Drive menu in the Folio file manager
#   integrations/install.sh omarchy    an icon with the sync status on the Omarchy bar
#   integrations/install.sh --uninstall folio|omarchy
#
# Run "folio" again after changing the sync pairs: the menu only shows inside those folders.

set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
folio_dir=${XDG_DATA_HOME:-$HOME/.local/share}/folio/plugins/proton-drive
omarchy_dir=${XDG_CONFIG_HOME:-$HOME/.config}/omarchy/plugins/rubydevil.proton

uninstall=false
if [[ "${1:-}" == --uninstall ]]; then
    uninstall=true
    shift
fi
[[ $# -gt 0 ]] || { sed -n '2,8p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 1; }
for part in "$@"; do
    [[ "$part" == folio || "$part" == omarchy ]] || { echo "Choose folio or omarchy, not \"$part\"." >&2; exit 1; }
done

install_folio() {
    local manifest
    manifest=$(ezproton status --json | python3 -c '
import json, os, sys
folders = [row["path"] + "/" for row in json.load(sys.stdin)["paths"] if not os.path.isfile(row["path"])]
if not folders:
    sys.exit("No folders to sync yet. Add some with \"ezproton edit sync\" first.")
manifest = json.load(open(sys.argv[1]))
manifest["actions"][0]["under"] = manifest["details"]["under"] = folders
print(json.dumps(manifest, indent=2))
' "$here/folio/proton-drive/manifest.json")
    install -d -m 755 -- "$folio_dir"
    install -m 755 -- "$here/folio/proton-drive/proton-drive" "$folio_dir/proton-drive"
    printf '%s\n' "$manifest" >"$folio_dir/manifest.json"
    chmod 644 -- "$folio_dir/manifest.json"
    echo "Folio: right-click something in a synced folder > Proton Drive. Press F5 if Folio is open."
}

install_omarchy() {
    local updated=false
    if [[ -e "$omarchy_dir" ]] && ! diff -rq -- "$here/omarchy/rubydevil.proton" "$omarchy_dir" >/dev/null; then
        updated=true
    fi
    install -d -m 755 -- "$omarchy_dir" "$omarchy_dir/i18n"
    install -m 644 -- "$here/omarchy/rubydevil.proton/"{manifest.json,BarWidget.qml} "$omarchy_dir/"
    install -m 644 -- "$here/omarchy/rubydevil.proton/i18n/"*.json "$omarchy_dir/i18n/"
    # The running shell has to find the new plugin before the bar can take it.
    omarchy-shell shell rescanPlugins >/dev/null
    for _ in {1..20}; do
        omarchy plugin list | grep -q '^rubydevil\.proton ' && break
        sleep 0.25
    done
    omarchy bar put rubydevil.proton --section right
    echo "Omarchy: the cloud on the bar. Click for details, right-click to pause or resume."
    # The shell keeps the code of a widget it has loaded before.
    if $updated; then
        echo "The bar shows the new version after: omarchy restart shell"
    fi
}

for part in "$@"; do
    if ! $uninstall; then
        "install_$part"
    elif [[ "$part" == folio ]]; then
        rm -rf -- "$folio_dir"
        echo "Removed the Folio menu."
    else
        omarchy plugin remove rubydevil.proton --yes
    fi
done
