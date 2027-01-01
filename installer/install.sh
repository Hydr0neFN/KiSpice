#!/bin/sh
# Put the button of KiSpice in KiCad on macOS or Linux, or update, repair or remove it. It needs no administrator rights.
#   curl -LsSf https://github.com/Hydr0neFN/KiSpice/releases/latest/download/install.sh | sh
#   curl -LsSf https://github.com/Hydr0neFN/KiSpice/releases/latest/download/install.sh | sh -s -- uninstall
set -eu

main() {
    what="${1:-install}"
    case "$what" in
        install) ;;
        uninstall|remove) what=uninstall; set -- uninstall --yes ;;
        *) echo "Use: install.sh [install | uninstall]" >&2; exit 2 ;;
    esac
    [ $# -gt 0 ] || set -- install

    python=""
    for p in /Applications/KiCad/KiCad.app /Applications/KiCad.app "$HOME/Applications/KiCad/KiCad.app"; do
        p="$p/Contents/Frameworks/Python.framework/Versions/Current/bin/python3"
        if [ -z "$python" ] && [ -x "$p" ]; then python="$p"; fi
    done
    # macOS without KiCad: /usr/bin/python3 would only ask to install the developer tools
    if [ -z "$python" ] && [ "$(uname)" != Darwin ]; then python="$(command -v python3 || true)"; fi
    if [ -z "$python" ] && [ "$what" = uninstall ] && /usr/bin/xcode-select -p > /dev/null 2>&1; then python=/usr/bin/python3; fi
    if [ -z "$python" ]; then
        echo "KiCad was not found. Install KiCad 9.0.1 or later from https://www.kicad.org/download/, start it once, and run this command again." >&2
        exit 5
    fi

    folder="$(mktemp -d)"
    trap 'rm -rf "$folder"' EXIT
    zip="${KISPICE_ZIP:-}"
    if [ -z "$zip" ]; then
        zip="$folder/KiSpice-kicad.zip"
        curl -LsSf -o "$zip" https://github.com/Hydr0neFN/KiSpice/releases/latest/download/KiSpice-kicad.zip
    fi
    "$python" -I -c 'import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])' "$zip" "$folder/package"
    # -I: no code from the current folder and no packages of the user
    KISPICE_SETUP=1 "$python" -I -B -c 'import sys; sys.path.insert(0, sys.argv.pop(1)); from kispice.__main__ import main; sys.exit(main())' "$folder/package/plugins" "$@"
}

main "$@"
