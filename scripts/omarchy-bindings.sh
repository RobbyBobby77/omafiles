# Shared by the installer and uninstaller.

omafiles_owns_filemanager_service() {
    local escaped=${LAUNCHER//\\/\\\\}
    escaped=${escaped//\"/\\\"}
    grep -Fqx -e "Exec=$LAUNCHER --gapplication-service" \
        -e "Exec=\"$escaped\" --gapplication-service" "$FM_SERVICE" 2>/dev/null
}

omafiles_reload_dbus() {
    gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
        --method org.freedesktop.DBus.ReloadConfig >/dev/null 2>&1 || true
}

omafiles_omarchy_bindings() {
    local action=$1 start='-- BEGIN Omafiles file-manager shortcuts' end='-- END Omafiles file-manager shortcuts'
    local backup before after
    [ -f "$HYPR_BINDINGS" ] || return 0
    if [ "$action" = install ]; then
        if grep -Fqx -- "$start" "$HYPR_BINDINGS"; then
            return 0
        fi
    elif ! grep -Fqx -- "$start" "$HYPR_BINDINGS"; then
        return 0
    fi

    backup=$(mktemp "${HYPR_BINDINGS}.bak-omafiles.XXXXXX")
    cp -p -- "$HYPR_BINDINGS" "$backup"
    before=$(hyprctl configerrors 2>/dev/null) || before=
    if [ "$action" = install ]; then
        if [ -s "$HYPR_BINDINGS" ] && [ -n "$(tail -c 1 "$HYPR_BINDINGS")" ]; then
            printf '\n' >> "$HYPR_BINDINGS"
        fi
        cat >> "$HYPR_BINDINGS" <<'EOF'
-- BEGIN Omafiles file-manager shortcuts
o.rebind("SUPER + SHIFT + F", "File manager", { launch = '"$HOME/.local/bin/omafiles"' })
o.rebind("SUPER + ALT + SHIFT + F", "File manager (cwd)", { launch = '"$HOME/.local/bin/omafiles" --omarchy-cwd' })
-- END Omafiles file-manager shortcuts
EOF
    elif grep -Fqx -- "$end" "$HYPR_BINDINGS"; then
        sed -n '/^-- BEGIN Omafiles file-manager shortcuts$/,/^-- END Omafiles file-manager shortcuts$/!p' \
            "$backup" > "$HYPR_BINDINGS"
    else
        echo "Omafiles's shortcut block is missing its end marker in $HYPR_BINDINGS." >&2
        return 1
    fi

    if [ -n "${HYPRLAND_INSTANCE_SIGNATURE:-}" ]; then
        if ! hyprctl reload >/dev/null || ! after=$(hyprctl configerrors) || {
            [ -n "${after//[[:space:]]/}" ] && [ "$before" != "$after" ];
        }; then
            cp -p -- "$backup" "$HYPR_BINDINGS"
            hyprctl reload >/dev/null || true
            echo "Hyprland could not apply the change. Restored $HYPR_BINDINGS." >&2
            printf '%s\n' "${after:-}" >&2
            return 1
        fi
    fi
}
