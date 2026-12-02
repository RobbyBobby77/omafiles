#!/usr/bin/env bash
# Install Omafiles for the current user and make it the default file manager.
#
#   ./install.sh            install (copy) and detect the desktop integration
#   ./install.sh --dev      symlink the source tree instead of copying (live edits)
#   ./install.sh --no-omarchy  leave Omarchy keybindings alone
#   ./install.sh --no-niri  don't touch the niri Mod+E keybind
#   ./install.sh --no-default  skip folder defaults, FileManager1 and file-manager shortcuts
#   ./install.sh --no-noctalia don't register the Noctalia theme template
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_ID="io.github.robbybobby77.omafiles"
BIN_DIR="${HOME}/.local/bin"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
LIB_DIR="${DATA_HOME}/omafiles"
LAUNCHER="${BIN_DIR}/omafiles"
FM_SERVICE="${DATA_HOME}/dbus-1/services/org.freedesktop.FileManager1.service"
HYPR_BINDINGS="${CONFIG_HOME}/hypr/bindings.lua"
source "${SRC}/scripts/omarchy-bindings.sh"

DEV=0 NIRI=1 DEFAULT=1 NOCTALIA=1 OMARCHY_BINDINGS=1
for arg in "$@"; do
    case "$arg" in
        --dev) DEV=1 ;;
        --no-omarchy) OMARCHY_BINDINGS=0 ;;
        --no-niri) NIRI=0 ;;
        --no-default) DEFAULT=0 ;;
        --no-noctalia) NOCTALIA=0 ;;
        -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
        *) echo "unknown option: $arg" >&2; exit 2 ;;
    esac
done

say() { printf '\033[1;35m==>\033[0m %s\n' "$*"; }

# --- dependencies -------------------------------------------------------------
python3 - <<'EOF'
import sys

if sys.version_info < (3, 11):
    sys.exit("Omafiles requires Python 3.11 or newer.")
try:
    import gi
except ImportError:
    sys.exit("Omafiles requires PyGObject. On Arch, install python-gobject.")

missing = []
for ns, ver in (("Gtk", "4.0"), ("Adw", "1"), ("GnomeDesktop", "4.0")):
    try:
        gi.require_version(ns, ver)
        __import__("gi.repository." + ns)
    except Exception:
        missing.append(f"{ns}-{ver}")
if missing:
    sys.exit("missing GObject introspection libraries: " + ", ".join(missing) +
             "\n  Arch/CachyOS: sudo pacman -S gtk4 libadwaita gnome-desktop-4 python-gobject")
EOF
command -v bsdtar >/dev/null || echo "note: install libarchive (bsdtar) for compress/extract"

OMARCHY=0
desktop=${XDG_CURRENT_DESKTOP:-}
case ":${desktop,,}:" in
    ::|*:hyprland:*|*:omarchy:*)
        if command -v omarchy >/dev/null && [ -f "$HYPR_BINDINGS" ]; then
            OMARCHY=1
        fi ;;
esac
if [ "$DEFAULT" = 1 ] && [ -e "$FM_SERVICE" ] && ! omafiles_owns_filemanager_service; then
    echo "An existing FileManager1 service is registered at $FM_SERVICE. Use --no-default to keep it." >&2
    exit 1
fi

# --- application files --------------------------------------------------------
say "Installing Omafiles into ${LIB_DIR}"
mkdir -p "${LIB_DIR}" "${BIN_DIR}"
if [ -L "${LIB_DIR}/omafiles" ] || [ -d "${LIB_DIR}/omafiles" ]; then
    rm -rf -- "${LIB_DIR:?}/omafiles"
fi
if [ "$DEV" = 1 ]; then
    ln -s "${SRC}/omafiles" "${LIB_DIR}/omafiles"
else
    cp -r "${SRC}/omafiles" "${LIB_DIR}/omafiles"
    find "${LIB_DIR}/omafiles" -name '__pycache__' -type d -prune -exec rm -rf {} +
fi
cp "${SRC}/data/noctalia-palette.json" "${LIB_DIR}/noctalia-palette.json"

{
    printf '#!/usr/bin/env bash\n'
    printf 'export PYTHONPATH=%q${PYTHONPATH:+:$PYTHONPATH}\n' "$LIB_DIR"
    if [ "$DEFAULT" = 0 ] && ! omafiles_owns_filemanager_service; then
        printf 'export OMAFILES_NO_FM1=1\n'
    fi
    cat <<'EOF'
if [[ ${1:-} == --omarchy-cwd ]]; then
    shift
    directory=$(omarchy-cmd-terminal-cwd 2>/dev/null) || directory=$HOME
    [[ -d $directory ]] || directory=$HOME
    set -- "$directory" "$@"
fi
exec python3 -P -m omafiles "$@"
EOF
} > "${LAUNCHER}"
chmod +x "${LAUNCHER}"

# --- desktop entry, icon, D-Bus activation -------------------------------------
say "Registering desktop entry, icon and D-Bus services"
mkdir -p "${DATA_HOME}/applications" "${DATA_HOME}/icons/hicolor/scalable/apps" \
         "${DATA_HOME}/dbus-1/services"
cp "${SRC}/data/${APP_ID}.svg" "${DATA_HOME}/icons/hicolor/scalable/apps/${APP_ID}.svg"
python3 - "$SRC/data" "$DATA_HOME" "$LAUNCHER" "$APP_ID" "$DEFAULT" <<'EOF'
from pathlib import Path
import sys

src, data_home, launcher, app_id, make_default = sys.argv[1:]
src, data_home = Path(src), Path(data_home)
desktop_exec = launcher
if any(c.isspace() or c in "\"'\\><~|&;$*?#()\x60" for c in launcher):
    desktop_exec = '"' + ''.join('\\' + c if c in '\\"$\x60' else c for c in launcher) + '"'
    desktop_exec = desktop_exec.replace('\\', '\\\\')
desktop_exec = desktop_exec.replace('%', '%%')
desktop = (src / f"{app_id}.desktop.in").read_text().replace("@LAUNCHER@", desktop_exec)
(data_home / "applications" / f"{app_id}.desktop").write_text(desktop)

service_exec = '"' + launcher.replace('\\', '\\\\').replace('"', '\\"') + '"'
template = (src / "dbus.service.in").read_text().replace("@LAUNCHER@", service_exec)
names = [app_id, "org.freedesktop.FileManager1"] if make_default == "1" else [app_id]
for name in names:
    (data_home / "dbus-1/services" / f"{name}.service").write_text(template.replace("@NAME@", name))
EOF
omafiles_reload_dbus
command -v update-desktop-database >/dev/null && \
    update-desktop-database -q "${DATA_HOME}/applications" || true
command -v gtk-update-icon-cache >/dev/null && \
    gtk-update-icon-cache -q -t -f "${DATA_HOME}/icons/hicolor" 2>/dev/null || true

if [ "$DEFAULT" = 1 ]; then
    say "Making Omafiles the default handler for folders"
    mkdir -p "$CONFIG_HOME"
    python3 "${SRC}/scripts/desktop-default.py" install "$CONFIG_HOME" "${LIB_DIR}/mime-defaults.json" "$OMARCHY"
    if [ "$OMARCHY" = 1 ] && [ "$OMARCHY_BINDINGS" = 1 ]; then
        say "Setting the Omarchy file-manager shortcuts to Omafiles"
        omafiles_omarchy_bindings install
    fi
fi

# --- Noctalia theme template -----------------------------------------------------
NOCTALIA_CONF="${CONFIG_HOME}/noctalia/config.toml"
if [ "$NOCTALIA" = 1 ] && command -v noctalia >/dev/null; then
    say "Registering Noctalia theme template"
    mkdir -p "$(dirname "${NOCTALIA_CONF}")" "${CONFIG_HOME}/omafiles"
    touch "${NOCTALIA_CONF}"
    if ! grep -q '^\[theme\.templates\.user\.omafiles\]' "${NOCTALIA_CONF}"; then
        cp "${NOCTALIA_CONF}" "${NOCTALIA_CONF}.bak-omafiles"
        cat >> "${NOCTALIA_CONF}" <<EOF

# Omafiles file manager: re-rendered by Noctalia on every palette / mode change.
[theme.templates.user.omafiles]
input_path = "${LIB_DIR}/noctalia-palette.json"
output_path = "${CONFIG_HOME}/omafiles/palette.json"
EOF
    fi
    # Render once now so Omafiles is themed on first launch.
    noctalia msg config-reload >/dev/null 2>&1 || true
    noctalia msg templates-apply >/dev/null 2>&1 || true
    if [ ! -s "${CONFIG_HOME}/omafiles/palette.json" ]; then
        wallpaper="$(noctalia msg wallpaper-get 2>/dev/null || true)"
        mode="$(noctalia msg theme-mode-get 2>/dev/null || echo dark)"
        scheme="$(noctalia msg config-get theme.wallpaper_scheme 2>/dev/null | tr -d "'\" " || true)"
        if [ -n "$wallpaper" ] && [ -f "$wallpaper" ]; then
            noctalia theme "$wallpaper" ${scheme:+--scheme "$scheme"} --default-mode "${mode:-dark}" \
                -r "${LIB_DIR}/noctalia-palette.json:${CONFIG_HOME}/omafiles/palette.json" \
                >/dev/null 2>&1 || true
        fi
    fi
fi

# --- niri keybind -------------------------------------------------------------------
if [ "$DEFAULT" = 1 ] && [ "$OMARCHY" = 0 ] && [ "$NIRI" = 1 ] && [ -d "${CONFIG_HOME}/niri" ]; then
    file="$(grep -rlE 'spawn[^;]*"nautilus"' "${CONFIG_HOME}/niri" --include='*.kdl' 2>/dev/null | head -1 || true)"
    if [ -n "$file" ]; then
        say "Pointing the niri file-manager keybind at Omafiles (${file})"
        cp "$file" "${file}.bak-omafiles"
        sed -i -e "s|spawn \"nautilus\"|spawn \"${LAUNCHER}\"|" \
               -e 's|File Manager: Nautilus|File Manager: Omafiles|' "$file"
        if command -v niri >/dev/null && ! niri validate >/dev/null 2>&1; then
            echo "niri config failed to validate; restoring ${file}" >&2
            cp "${file}.bak-omafiles" "$file"
        fi
    fi
fi

say "Done. Launch Omafiles from your app launcher or run: ${LAUNCHER}"
