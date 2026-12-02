"""Apply live Omarchy or Noctalia colors to GTK and libadwaita."""

import json
import os
from pathlib import Path
import re
import tomllib

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from omafiles.settings import config_dir

PALETTE_PATH = os.path.join(config_dir(), "palette.json")
STYLE_PATH = os.path.join(os.path.dirname(__file__), "style.css")
HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?")


def _hex_to_rgb(value):
    value = value.lstrip("#")
    if len(value) == 8:
        value = value[:6]
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def _rgba(value, alpha):
    r, g, b = _hex_to_rgb(value)
    return f"rgba({r}, {g}, {b}, {alpha})"


def _ink(color):
    channels = [value / 255 for value in _hex_to_rgb(color)]
    linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
              for v in channels]
    luminance = sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722)))
    return "#000000" if luminance >= 0.179 else "#ffffff"


def _omarchy_palette(theme_dir):
    with (theme_dir / "colors.toml").open("rb") as fh:
        colors = tomllib.load(fh)
    mode = colors.get("mode")
    colors = {key: value for key, value in colors.items()
              if isinstance(value, str) and HEX_COLOR.fullmatch(value)}
    background = colors["background"]
    foreground = colors["foreground"]
    accent = colors.get("accent", foreground)
    raised = colors.get("lighter_background", background)
    inset = colors.get("dark_background", background)
    selection = colors.get("selection", raised)
    red = colors.get("red", "#e06c75")
    if mode not in ("light", "dark"):
        light = (theme_dir / "light.mode").exists() or _ink(background) == "#000000"
        mode = "light" if light else "dark"
    return {
        "mode": mode,
        "primary": accent, "on_primary": _ink(accent),
        "primary_container": selection, "on_primary_container": foreground,
        "selection": selection,
        "secondary": colors.get("cyan", accent),
        "secondary_container": raised, "on_secondary_container": foreground,
        "tertiary": colors.get("magenta", accent),
        "surface": background, "on_surface": foreground,
        "on_surface_variant": colors.get("light_foreground", foreground),
        "surface_container_lowest": colors.get("darker_background", inset),
        "surface_container_low": inset, "surface_container": raised,
        "surface_container_high": raised, "surface_container_highest": raised,
        "outline": colors.get("muted", foreground), "outline_variant": colors.get("muted", raised),
        "error": red, "on_error": _ink(red),
    }


class ThemeManager(GObject.Object):
    __gtype_name__ = "OmafilesThemeManager"
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_FIRST, None, ())}

    def __init__(self):
        super().__init__()
        self.palette = None
        self._display = Gdk.Display.get_default()
        self._base = Gtk.CssProvider()
        self._base.load_from_path(STYLE_PATH)
        Gtk.StyleContext.add_provider_for_display(
            self._display, self._base, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self._palette_provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(
            self._display, self._palette_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        self._reload_id = 0
        os.makedirs(config_dir(), exist_ok=True)
        gfile = Gio.File.new_for_path(PALETTE_PATH)
        self._monitor = gfile.monitor_file(Gio.FileMonitorFlags.WATCH_MOVES, None)
        self._monitor.connect("changed", self._on_changed)
        # Also watch the directory: some writers replace the file atomically.
        self._dir_monitor = Gio.File.new_for_path(config_dir()).monitor_directory(
            Gio.FileMonitorFlags.WATCH_MOVES, None)
        self._dir_monitor.connect("changed", self._on_dir_changed)
        self._omarchy_current = self._find_omarchy_theme()
        self._omarchy_theme_monitor = None
        if self._omarchy_current is not None:
            self._omarchy_monitor = Gio.File.new_for_path(str(self._omarchy_current)).monitor_directory(
                Gio.FileMonitorFlags.WATCH_MOVES, None)
            self._omarchy_monitor.connect("changed", self._on_omarchy_changed)
            self._watch_omarchy_theme()
        self.reload()

    @staticmethod
    def _find_omarchy_theme():
        desktops = os.environ.get("XDG_CURRENT_DESKTOP", "").lower().split(":")
        if not {"hyprland", "omarchy"}.intersection(desktops):
            return None
        state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        for root in (state_home, Path.home() / ".local/state", Path(config_dir()).parent):
            current = root / "omarchy/current"
            if current.is_dir():
                return current
        return None

    def _watch_omarchy_theme(self):
        if self._omarchy_theme_monitor is not None:
            self._omarchy_theme_monitor.cancel()
        self._omarchy_theme_monitor = None
        try:
            theme = Gio.File.new_for_path(str(self._omarchy_current / "theme"))
            self._omarchy_theme_monitor = theme.monitor_directory(Gio.FileMonitorFlags.WATCH_MOVES, None)
            self._omarchy_theme_monitor.connect("changed", self._on_changed)
        except GLib.Error:
            pass  # The parent monitor will reattach when Omarchy swaps the theme directory.

    def _on_omarchy_changed(self, _mon, gfile, other, _event):
        if any(f is not None and f.get_basename() in ("theme", "theme.generation")
               for f in (gfile, other)):
            self._watch_omarchy_theme()
            self._queue_reload()

    def _on_changed(self, *_):
        self._queue_reload()

    def _on_dir_changed(self, _mon, gfile, other, _event):
        for f in (gfile, other):
            if f is not None and f.get_basename() == "palette.json":
                self._queue_reload()
                return

    def _queue_reload(self):
        if self._reload_id:
            GLib.source_remove(self._reload_id)
        self._reload_id = GLib.timeout_add(120, self._do_reload)

    def _do_reload(self):
        self._reload_id = 0
        self.reload()
        return GLib.SOURCE_REMOVE

    def reload(self):
        style = Adw.StyleManager.get_default()
        try:
            if self._omarchy_current is not None:
                palette = _omarchy_palette(self._omarchy_current / "theme")
            else:
                with open(PALETTE_PATH, encoding="utf-8") as fh:
                    palette = json.load(fh)
            if not isinstance(palette, dict) or not HEX_COLOR.fullmatch(palette.get("primary") or ""):
                raise ValueError("palette has no primary color")
        except (OSError, ValueError, KeyError, TypeError):
            self.palette = None
            self._palette_provider.load_from_string("")
            style.set_color_scheme(Adw.ColorScheme.DEFAULT)
            self.emit("changed")
            return
        self.palette = palette
        dark = palette.get("mode", "dark") != "light"
        style.set_color_scheme(Adw.ColorScheme.FORCE_DARK if dark else Adw.ColorScheme.FORCE_LIGHT)
        self._palette_provider.load_from_string(self.build_css(palette, dark))
        self.emit("changed")

    @staticmethod
    def build_css(p, dark):
        def c(name, fallback="#808080"):
            value = p.get(name)
            return value if isinstance(value, str) and HEX_COLOR.fullmatch(value) else fallback

        selection = c("selection", _rgba(c("primary"), 0.22))
        shade = "rgba(0, 0, 0, 0.36)" if dark else "rgba(0, 0, 0, 0.07)"
        lines = [
            ":root {",
            # libadwaita named colors
            f"  --accent-color: {c('primary')};",
            f"  --accent-bg-color: {c('primary')};",
            f"  --accent-fg-color: {c('on_primary')};",
            f"  --destructive-color: {c('error')};",
            f"  --destructive-bg-color: {c('error')};",
            f"  --destructive-fg-color: {c('on_error')};",
            f"  --error-color: {c('error')};",
            f"  --error-bg-color: {c('error')};",
            f"  --error-fg-color: {c('on_error')};",
            f"  --window-bg-color: {c('surface')};",
            f"  --window-fg-color: {c('on_surface')};",
            f"  --view-bg-color: {c('surface')};",
            f"  --view-fg-color: {c('on_surface')};",
            f"  --headerbar-bg-color: {c('surface')};",
            f"  --headerbar-fg-color: {c('on_surface')};",
            f"  --headerbar-backdrop-color: {c('surface')};",
            f"  --headerbar-border-color: {c('outline_variant')};",
            f"  --headerbar-shade-color: {shade};",
            f"  --headerbar-darker-shade-color: {shade};",
            f"  --sidebar-bg-color: {c('surface_container_low')};",
            f"  --sidebar-fg-color: {c('on_surface')};",
            f"  --sidebar-backdrop-color: {c('surface_container_low')};",
            f"  --sidebar-border-color: {c('outline_variant')};",
            f"  --sidebar-shade-color: {shade};",
            f"  --secondary-sidebar-bg-color: {c('surface_container_lowest')};",
            f"  --secondary-sidebar-fg-color: {c('on_surface')};",
            f"  --secondary-sidebar-backdrop-color: {c('surface_container_lowest')};",
            f"  --card-bg-color: {c('surface_container')};",
            f"  --card-fg-color: {c('on_surface')};",
            f"  --card-shade-color: {shade};",
            f"  --dialog-bg-color: {c('surface_container')};",
            f"  --dialog-fg-color: {c('on_surface')};",
            f"  --popover-bg-color: {c('surface_container_high')};",
            f"  --popover-fg-color: {c('on_surface')};",
            f"  --popover-shade-color: {shade};",
            f"  --overview-bg-color: {c('surface_container_lowest')};",
            f"  --overview-fg-color: {c('on_surface')};",
            f"  --thumbnail-bg-color: {c('surface_container_high')};",
            f"  --thumbnail-fg-color: {c('on_surface')};",
            f"  --shade-color: {shade};",
            f"  --border-color: {_rgba(c('outline'), 0.25)};",
            # Palette roles used by style.css
            f"  --omafiles-primary: {c('primary')};",
            f"  --omafiles-on-primary: {c('on_primary')};",
            f"  --omafiles-primary-container: {c('primary_container')};",
            f"  --omafiles-on-primary-container: {c('on_primary_container')};",
            f"  --omafiles-secondary: {c('secondary')};",
            f"  --omafiles-secondary-container: {c('secondary_container')};",
            f"  --omafiles-on-secondary-container: {c('on_secondary_container')};",
            f"  --omafiles-tertiary: {c('tertiary')};",
            f"  --omafiles-surface: {c('surface')};",
            f"  --omafiles-on-surface: {c('on_surface')};",
            f"  --omafiles-on-surface-variant: {c('on_surface_variant')};",
            f"  --omafiles-surface-container-lowest: {c('surface_container_lowest')};",
            f"  --omafiles-surface-container-low: {c('surface_container_low')};",
            f"  --omafiles-surface-container: {c('surface_container')};",
            f"  --omafiles-surface-container-high: {c('surface_container_high')};",
            f"  --omafiles-surface-container-highest: {c('surface_container_highest')};",
            f"  --omafiles-outline: {c('outline')};",
            f"  --omafiles-outline-variant: {_rgba(c('outline_variant'), 0.35)};",
            f"  --omafiles-hover: {_rgba(c('on_surface'), 0.08)};",
            f"  --omafiles-selection: {selection};",
            f"  --omafiles-selection-strong: {_rgba(c('primary'), 0.34)};",
            "}",
        ]
        return "\n".join(lines)
