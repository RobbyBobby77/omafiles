"""Persistent user settings stored as JSON in $XDG_CONFIG_HOME/omafiles/settings.json."""

import json
import os

from gi.repository import GLib, GObject


def config_dir():
    return os.path.join(GLib.get_user_config_dir(), "omafiles")


GRID_ZOOM = [48, 64, 96, 128, 192]
LIST_ZOOM = [16, 24, 32, 48]


class Settings(GObject.Object):
    __gtype_name__ = "OmafilesSettings"

    show_hidden = GObject.Property(type=bool, default=False)
    folders_first = GObject.Property(type=bool, default=True)
    sort_key = GObject.Property(type=str, default="name")  # name|size|mtime|type
    sort_reverse = GObject.Property(type=bool, default=False)
    view_mode = GObject.Property(type=str, default="grid")  # grid|list
    grid_zoom = GObject.Property(type=int, default=2)
    list_zoom = GObject.Property(type=int, default=1)
    sidebar_visible = GObject.Property(type=bool, default=True)
    window_width = GObject.Property(type=int, default=1100)
    window_height = GObject.Property(type=int, default=720)
    thumbnails = GObject.Property(type=bool, default=True)
    terminal = GObject.Property(type=str, default="")
    confirm_trash = GObject.Property(type=bool, default=False)
    tint_folders = GObject.Property(type=bool, default=True)

    _KEYS = (
        "show_hidden", "folders_first", "sort_key", "sort_reverse", "view_mode",
        "grid_zoom", "list_zoom", "sidebar_visible", "window_width", "window_height",
        "thumbnails", "terminal", "confirm_trash", "tint_folders",
    )

    def __init__(self):
        super().__init__()
        self._path = os.path.join(config_dir(), "settings.json")
        self._save_id = 0
        self._load()
        self.connect("notify", self._on_notify)

    def _load(self):
        try:
            with open(self._path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        for key in self._KEYS:
            if key in data:
                try:
                    self.set_property(key.replace("_", "-"), data[key])
                except (TypeError, ValueError):
                    pass
        self.grid_zoom = max(0, min(len(GRID_ZOOM) - 1, self.grid_zoom))
        self.list_zoom = max(0, min(len(LIST_ZOOM) - 1, self.list_zoom))
        if self.sort_key not in ("name", "size", "mtime", "type"):
            self.sort_key = "name"
        if self.view_mode not in ("grid", "list"):
            self.view_mode = "grid"

    def _on_notify(self, *_):
        if self._save_id:
            GLib.source_remove(self._save_id)
        self._save_id = GLib.timeout_add(400, self._save)

    def _save(self):
        self._save_id = 0
        data = {key: self.get_property(key.replace("_", "-")) for key in self._KEYS}
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            tmp = self._path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp, self._path)
        except OSError:
            pass
        return GLib.SOURCE_REMOVE

    def flush(self):
        if self._save_id:
            GLib.source_remove(self._save_id)
            self._save()

    @property
    def grid_icon_size(self):
        return GRID_ZOOM[self.grid_zoom]

    @property
    def list_icon_size(self):
        return LIST_ZOOM[self.list_zoom]
