"""Folder icons drawn from the live desktop palette.

Folders are rendered from an SVG template filled with the current palette (or the
libadwaita accent color without a desktop palette). Special XDG folders get a small glyph.
Textures are cached per (kind, pixel size) and the cache is dropped whenever the
palette changes, so every view recolors live.
"""

import os

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, Gdk, Gio, GdkPixbuf, GLib  # noqa: E402

from omafiles.util import HOME  # noqa: E402

# Glyphs live in a 16x16 box; stroked with the "ink" color unless marked fill.
_S = 'fill="none" stroke="{ink}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"'
_F = 'fill="{ink}"'
GLYPHS = {
    "home": f'<path d="M2 8.2 8 2.8l6 5.4M4 7v6.5h8V7" {_S}/><path d="M6.6 13.5v-3.6h2.8v3.6" {_S}/>',
    "desktop": f'<rect x="1.5" y="2" width="13" height="9" rx="1.6" {_S}/><path d="M5.5 14.2h5M8 11v3.2" {_S}/>',
    "documents": f'<path d="M3.5 1.8h6l3 3v9.4h-9z" {_S}/><path d="M6 8h4.5M6 11h4.5" {_S}/>',
    "downloads": f'<path d="M8 1.8v8.4M4.3 6.8 8 10.5l3.7-3.7M2.5 14h11" {_S}/>',
    "music": f'<path d="M6.2 12.2V3.4l7.3-1.8v8.8" {_S}/><circle cx="4.4" cy="12.3" r="2.1" {_F}/>'
             f'<circle cx="11.7" cy="10.5" r="2.1" {_F}/>',
    "pictures": f'<rect x="1.5" y="2.5" width="13" height="11" rx="2" {_S}/>'
                f'<path d="M3.2 11.8l3.4-3.6 2.6 2.6 1.6-1.6 2.2 2.6" {_S}/><circle cx="10.8" cy="5.8" r="1.4" {_F}/>',
    "videos": f'<rect x="1.5" y="2.5" width="13" height="11" rx="2" {_S}/><path d="M6.4 5.4v5.2L10.8 8z" {_F}/>',
    "templates": f'<rect x="2.6" y="1.6" width="10.8" height="12.8" rx="1.6" {_S} stroke-dasharray="2.2 1.8"/>',
    "projects": f'<path d="M5.4 3.8 1.8 8l3.6 4.2M10.6 3.8 14.2 8l-3.6 4.2M9.2 2.6 6.8 13.4" {_S}/>',
    "public": f'<circle cx="8" cy="5.2" r="2.6" {_S}/><path d="M2.8 14.2c0-3 2.3-5.2 5.2-5.2s5.2 2.2 5.2 5.2" {_S}/>',
}

TEMPLATE = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="{px}" height="{px}">
  <defs>
    <linearGradient id="f" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="{front_top}"/>
      <stop offset="1" stop-color="{front_bottom}"/>
    </linearGradient>
  </defs>
  <path d="M9 11h14.6c1.1 0 2.1.4 2.9 1.2l3.6 3.6c.8.8 1.8 1.2 2.9 1.2H55c2.8 0 5 2.2 5 5v26c0 2.8-2.2 5-5 5H9c-2.8 0-5-2.2-5-5V16c0-2.8 2.2-5 5-5z" fill="{back}"/>
  <path d="M4 26c0-2.8 2.2-5 5-5h46c2.8 0 5 2.2 5 5v22c0 2.8-2.2 5-5 5H9c-2.8 0-5-2.2-5-5z" fill="url(#f)"/>
  <path d="M9 21h46c2.8 0 5 2.2 5 5v.8c0-2.8-2.2-5-5-5H9c-2.8 0-5 2.2-5 5V26c0-2.8 2.2-5 5-5z" fill="#ffffff" opacity=".28"/>
  {glyph}
</svg>"""


def _rgb(hex_color):
    h = hex_color.lstrip("#")[:6]
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _hex(rgb):
    return "#" + "".join(f"{max(0, min(255, round(c))):02x}" for c in rgb)


def _mix(a, b, t):
    """Blend hex color a toward b by t (0..1)."""
    ra, rb = _rgb(a), _rgb(b)
    return _hex(tuple(x + (y - x) * t for x, y in zip(ra, rb)))


def _luminance(hex_color):
    r, g, b = (c / 255 for c in _rgb(hex_color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


class FolderIcons:
    def __init__(self, theme):
        self.theme = theme
        self._cache = {}
        self._special = None
        theme.connect("changed", lambda *_: self._cache.clear())
        style = Adw.StyleManager.get_default()
        style.connect("notify::accent-color", lambda *_: self._cache.clear())
        style.connect("notify::dark", lambda *_: self._cache.clear())

    # ------------------------------------------------------------ colors
    def _colors(self):
        p = self.theme.palette
        if p and isinstance(p.get("primary"), str):
            primary = p["primary"]
            ink = p.get("on_primary") or ("#000000" if _luminance(primary) > 0.5 else "#ffffff")
        else:
            rgba = Adw.StyleManager.get_default().get_accent_color_rgba()
            primary = _hex((rgba.red * 255, rgba.green * 255, rgba.blue * 255))
            ink = "#1b1b1b" if _luminance(primary) > 0.5 else "#ffffff"
        return {
            "front_top": primary,
            "front_bottom": _mix(primary, "#000000", 0.10),
            "back": _mix(primary, "#000000", 0.30),
            "ink": ink,
        }

    # ------------------------------------------------------------ kinds
    def _special_dirs(self):
        if self._special is None:
            special = {HOME: "home"}
            for udir, kind in (
                    (GLib.UserDirectory.DIRECTORY_DESKTOP, "desktop"),
                    (GLib.UserDirectory.DIRECTORY_DOCUMENTS, "documents"),
                    (GLib.UserDirectory.DIRECTORY_DOWNLOAD, "downloads"),
                    (GLib.UserDirectory.DIRECTORY_MUSIC, "music"),
                    (GLib.UserDirectory.DIRECTORY_PICTURES, "pictures"),
                    (GLib.UserDirectory.DIRECTORY_VIDEOS, "videos"),
                    (GLib.UserDirectory.DIRECTORY_TEMPLATES, "templates"),
                    (GLib.UserDirectory.DIRECTORY_PUBLIC_SHARE, "public")):
                path = GLib.get_user_special_dir(udir)
                if path and path != HOME:
                    special[os.path.normpath(path)] = kind
            projects = _user_dir_entry("XDG_PROJECTS_DIR")  # not known to GLib
            if projects and projects != HOME:
                special.setdefault(os.path.normpath(projects), "projects")
            self._special = special
        return self._special

    def kind_for(self, gfile):
        path = gfile.get_path()
        if path:
            return self._special_dirs().get(os.path.normpath(path), "folder")
        return "folder"

    # ------------------------------------------------------------ rendering
    def texture(self, gfile, size, scale=1):
        """A palette-tinted folder texture for `gfile`, or None on failure."""
        kind = self.kind_for(gfile)
        px = max(16, int(size * max(1, scale)))
        key = (kind, px)
        tex = self._cache.get(key)
        if tex is None:
            tex = self._render(kind, px, size)
            if tex is not None:
                self._cache[key] = tex
        return tex

    def _render(self, kind, px, logical_size):
        colors = self._colors()
        glyph = ""
        if kind in GLYPHS and logical_size >= 32:
            # Centre a 16-unit glyph on the folder front (x 4..60, y 21..53).
            glyph = ('<g transform="translate(22 27) scale(1.25)" opacity=".9">'
                     + GLYPHS[kind].format(ink=colors["ink"]) + "</g>")
        svg = TEMPLATE.format(px=px, glyph=glyph, **colors)
        try:
            loader = GdkPixbuf.PixbufLoader.new_with_type("svg")
            loader.set_size(px, px)
            loader.write(svg.encode())
            loader.close()
            pixbuf = loader.get_pixbuf()
        except GLib.Error:
            return None
        return Gdk.Texture.new_for_pixbuf(pixbuf) if pixbuf is not None else None


def _user_dir_entry(key):
    """Read a key GLib doesn't expose from user-dirs.dirs (e.g. XDG_PROJECTS_DIR)."""
    path = os.path.join(GLib.get_user_config_dir(), "user-dirs.dirs")
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                name, _, value = line.strip().partition("=")
                if name == key and value:
                    return value.strip('"').replace("$HOME", HOME)
    except OSError:
        pass
    return None


def is_plain_dir(item):
    """Real directories only — not mounts, network shares or trash roots."""
    return item.is_dir and item.info.get_file_type() == Gio.FileType.DIRECTORY
