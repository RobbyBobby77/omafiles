#!/usr/bin/env bash
# Remove Omafiles and restore the previous folder and shortcut defaults.
set -euo pipefail

APP_ID="io.github.robbybobby77.omafiles"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
LAUNCHER="${HOME}/.local/bin/omafiles"
FM_SERVICE="${DATA_HOME}/dbus-1/services/org.freedesktop.FileManager1.service"
HYPR_BINDINGS="${CONFIG_HOME}/hypr/bindings.lua"
source "${SRC}/scripts/omarchy-bindings.sh"

omafiles_omarchy_bindings uninstall
python3 "${SRC}/scripts/desktop-default.py" uninstall "$CONFIG_HOME" "${DATA_HOME}/omafiles/mime-defaults.json"
if omafiles_owns_filemanager_service; then
    rm -f -- "$FM_SERVICE"
fi

rm -f -- "${LAUNCHER}" \
    "${DATA_HOME}/applications/${APP_ID}.desktop" \
    "${DATA_HOME}/icons/hicolor/scalable/apps/${APP_ID}.svg" \
    "${DATA_HOME}/dbus-1/services/${APP_ID}.service"
rm -rf -- "${DATA_HOME:?}/omafiles"
omafiles_reload_dbus
command -v update-desktop-database >/dev/null && \
    update-desktop-database -q "${DATA_HOME}/applications" || true

# Drop the Noctalia template block we appended.
conf="${CONFIG_HOME}/noctalia/config.toml"
if [ -f "$conf" ] && grep -q '^\[theme\.templates\.user\.omafiles\]' "$conf"; then
    python3 - "$conf" <<'EOF'
import re, sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
text = re.sub(r"\n*# Omafiles file manager:[^\n]*\n\[theme\.templates\.user\.omafiles\]\n(?:[^\[\n][^\n]*\n?)*",
              "\n", text)
open(path, "w", encoding="utf-8").write(text.rstrip("\n") + "\n")
EOF
fi

# Point Mod+E back at Nautilus.
if [ -d "${CONFIG_HOME}/niri" ]; then
    file="$(grep -rlF "spawn \"${LAUNCHER}\"" "${CONFIG_HOME}/niri" --include='*.kdl' 2>/dev/null | head -1 || true)"
    if [ -n "$file" ]; then
        sed -i -e "s|spawn \"${LAUNCHER}\"|spawn \"nautilus\"|" \
               -e 's|File Manager: Omafiles|File Manager: Nautilus|' "$file"
    fi
fi

echo "Omafiles removed. Your settings remain in ${CONFIG_HOME}/omafiles (delete it if you like)."
