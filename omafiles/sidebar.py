"""Sidebar: places, bookmarks (shared with GTK via gtk-3.0/bookmarks) and devices."""

import os
from urllib.parse import unquote

from gi.repository import Gdk, Gio, GLib, GObject, Gtk

from omafiles.util import HOME, display_name_for, is_trash


class Bookmarks(GObject.Object):
    __gtype_name__ = "OmafilesBookmarks"
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_FIRST, None, ())}

    def __init__(self):
        super().__init__()
        self.path = os.path.join(GLib.get_user_config_dir(), "gtk-3.0", "bookmarks")
        self.items = []  # list of (uri, label or None)
        self._load()
        self._monitor = Gio.File.new_for_path(self.path).monitor_file(Gio.FileMonitorFlags.NONE, None)
        self._monitor.connect("changed", self._on_changed)

    def _load(self):
        items = []
        try:
            with open(self.path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    uri, _, label = line.partition(" ")
                    items.append((uri, label or None))
        except OSError:
            pass
        self.items = items

    def _on_changed(self, _m, _f, _o, event):
        if event in (Gio.FileMonitorEvent.CHANGES_DONE_HINT, Gio.FileMonitorEvent.CREATED,
                     Gio.FileMonitorEvent.DELETED):
            self._load()
            self.emit("changed")

    def _save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".omafiles-tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            for uri, label in self.items:
                fh.write(f"{uri} {label}\n" if label else f"{uri}\n")
        os.replace(tmp, self.path)
        self.emit("changed")

    def contains(self, gfile):
        uri = gfile.get_uri()
        return any(u == uri for u, _ in self.items)

    def add(self, gfile):
        if self.contains(gfile):
            return False
        self.items.append((gfile.get_uri(), None))
        self._save()
        return True

    def remove(self, uri):
        self.items = [(u, l) for u, l in self.items if u != uri]
        self._save()


class SidebarRow(Gtk.ListBoxRow):
    __gtype_name__ = "OmafilesSidebarRow"

    def __init__(self, section, label, icon, target=None, kind="place", mount=None,
                 volume=None, tooltip=None):
        super().__init__()
        self.section = section
        self.kind = kind
        self.target = target
        self.mount = mount
        self.volume = volume
        box = Gtk.Box(spacing=12, margin_start=10, margin_end=6, margin_top=2, margin_bottom=2)
        self.icon = Gtk.Image.new_from_gicon(icon) if isinstance(icon, Gio.Icon) else \
            Gtk.Image(icon_name=icon)
        self.icon.add_css_class("row-icon")
        box.append(self.icon)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, hexpand=True,
                       spacing=3)
        self.label = Gtk.Label(label=label, xalign=0, ellipsize=3)
        text.append(self.label)
        self.usage = None
        if kind == "device" and mount is not None:
            self.usage = Gtk.LevelBar(min_value=0, max_value=1, visible=False)
            self.usage.add_css_class("disk-usage")
            text.append(self.usage)
        box.append(text)
        self.eject = None
        if mount is not None and (mount.can_eject() or mount.can_unmount()):
            self.eject = Gtk.Button(icon_name="media-eject-symbolic", valign=Gtk.Align.CENTER,
                                    tooltip_text="Eject" if mount.can_eject() else "Unmount")
            self.eject.add_css_class("flat")
            self.eject.add_css_class("eject-button")
            box.append(self.eject)
        self.set_child(box)
        self.set_tooltip_text(tooltip or (target.get_parse_name() if target is not None else label))
        if self.usage is not None and target is not None:
            target.query_filesystem_info_async("filesystem::size,filesystem::free",
                                               GLib.PRIORITY_LOW, None, self._on_fs)

    def _on_fs(self, gfile, result):
        try:
            info = gfile.query_filesystem_info_finish(result)
        except GLib.Error:
            return
        size = info.get_attribute_uint64("filesystem::size")
        free = info.get_attribute_uint64("filesystem::free")
        if size:
            self.usage.set_value((size - free) / size)
            self.usage.set_visible(True)
            self.set_tooltip_text(f"{self.get_tooltip_text()}\n{GLib.format_size(free)} free of "
                                  f"{GLib.format_size(size)}")


SECTION_TITLES = {"places": None, "bookmarks": "Bookmarks", "devices": "Devices",
                  "network": "Network"}


class Sidebar(Gtk.Box):
    __gtype_name__ = "OmafilesSidebar"
    __gsignals__ = {
        "open-location": (GObject.SignalFlags.RUN_FIRST, None, (object, str)),
    }

    def __init__(self, app):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.app = app
        self.current = None
        # No selection: the current location is marked with a CSS class instead,
        # so focus moving through the list never fakes a "current" place.
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.listbox.add_css_class("navigation-sidebar")
        self.listbox.add_css_class("omafiles-sidebar")
        self.listbox.set_header_func(self._header_func)
        self.listbox.connect("row-activated", self._on_row_activated)
        scroll = Gtk.ScrolledWindow(child=self.listbox, vexpand=True,
                                    hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.append(scroll)

        click = Gtk.GestureClick(button=0)
        click.connect("pressed", self._on_pressed)
        self.listbox.add_controller(click)

        self.menu = Gtk.PopoverMenu(has_arrow=False, halign=Gtk.Align.START)
        self.menu.set_parent(self)  # not the listbox: remove_all() would try to remove it
        self._menu_row = None
        group = Gio.SimpleActionGroup()
        for name, fn in (("open-tab", lambda: self._open_menu_row("tab")),
                         ("open-window", lambda: self._open_menu_row("window")),
                         ("remove-bookmark", self._remove_bookmark),
                         ("empty-trash", lambda: self.app.empty_trash(self.get_root())),
                         ("unmount", lambda: self._unmount(self._menu_row, eject=False)),
                         ("eject", lambda: self._unmount(self._menu_row, eject=True)),
                         ("properties", self._properties)):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _a, _p, f=fn: f())
            group.add_action(action)
        self.insert_action_group("sidebar", group)

        self.volumes = Gio.VolumeMonitor.get()
        self._vm_handlers = [self.volumes.connect(sig, lambda *_: self._queue_rebuild())
                             for sig in ("mount-added", "mount-removed", "mount-changed",
                                         "volume-added", "volume-removed", "volume-changed")]
        self._bm_handler = app.bookmarks.connect("changed", lambda *_: self._queue_rebuild())
        self._trash_full = False
        self._trash_monitor = Gio.File.new_for_uri("trash:///").monitor_directory(
            Gio.FileMonitorFlags.NONE, None)
        self._trash_monitor.connect("changed", lambda *_: self._check_trash())
        self._rebuild_id = 0
        self.rebuild()
        self._check_trash()

    def shutdown(self):
        for hid in self._vm_handlers:
            self.volumes.disconnect(hid)
        self.app.bookmarks.disconnect(self._bm_handler)
        self._trash_monitor.cancel()
        self.menu.unparent()

    # ---------------------------------------------------------- building
    def _queue_rebuild(self):
        if not self._rebuild_id:
            self._rebuild_id = GLib.timeout_add(100, self._do_rebuild)

    def _do_rebuild(self):
        self._rebuild_id = 0
        self.rebuild()
        return GLib.SOURCE_REMOVE

    def _header_func(self, row, before):
        if before is None or before.section != row.section:
            title = SECTION_TITLES.get(row.section)
            if title:
                label = Gtk.Label(label=title.upper(), xalign=0)
                label.add_css_class("section-header")
                row.set_header(label)
                return
            if before is not None:
                sep = Gtk.Separator()
                sep.set_margin_top(6)
                sep.set_margin_bottom(6)
                row.set_header(sep)
                return
        row.set_header(None)

    def rebuild(self):
        self.listbox.remove_all()
        add = self.listbox.append
        add(SidebarRow("places", "Recent", "document-open-recent-symbolic",
                       Gio.File.new_for_uri("recent:///"), tooltip="Recent files"))
        add(SidebarRow("places", "Home", "user-home-symbolic", Gio.File.new_for_path(HOME)))
        for udir, icon in (
                (GLib.UserDirectory.DIRECTORY_DESKTOP, "user-desktop-symbolic"),
                (GLib.UserDirectory.DIRECTORY_DOCUMENTS, "folder-documents-symbolic"),
                (GLib.UserDirectory.DIRECTORY_DOWNLOAD, "folder-download-symbolic"),
                (GLib.UserDirectory.DIRECTORY_MUSIC, "folder-music-symbolic"),
                (GLib.UserDirectory.DIRECTORY_PICTURES, "folder-pictures-symbolic"),
                (GLib.UserDirectory.DIRECTORY_VIDEOS, "folder-videos-symbolic")):
            path = GLib.get_user_special_dir(udir)
            if path and path != HOME and os.path.isdir(path):
                add(SidebarRow("places", os.path.basename(path), icon, Gio.File.new_for_path(path)))
        self.trash_row = SidebarRow("places", "Trash",
                                    "user-trash-full-symbolic" if self._trash_full
                                    else "user-trash-symbolic",
                                    Gio.File.new_for_uri("trash:///"), kind="trash")
        add(self.trash_row)

        for uri, label in self.app.bookmarks.items:
            gfile = Gio.File.new_for_uri(uri)
            name = label or (unquote(os.path.basename(uri.rstrip("/"))) or uri)
            icon = "folder-remote-symbolic" if not gfile.is_native() else "folder-symbolic"
            if gfile.is_native() and gfile.get_path() and not os.path.exists(gfile.get_path()):
                icon = "dialog-warning-symbolic"
            add(SidebarRow("bookmarks", name, icon, gfile, kind="bookmark"))

        add(SidebarRow("devices", "Computer", "drive-harddisk-system-symbolic",
                       Gio.File.new_for_path("/"), kind="device-root", tooltip="File System (/)"))
        mounted_volumes = set()
        for mount in self.volumes.get_mounts():
            if mount.is_shadowed():
                continue
            root = mount.get_root()
            if root.get_path() == "/":
                continue
            vol = mount.get_volume()
            if vol is not None:
                mounted_volumes.add(vol)
            row = SidebarRow("network" if not root.is_native() else "devices", mount.get_name(),
                             mount.get_symbolic_icon(), root, kind="device", mount=mount)
            if row.eject is not None:
                row.eject.connect("clicked", lambda _b, r=row: self._unmount(r, r.mount.can_eject()))
            add(row)
        for vol in self.volumes.get_volumes():
            if vol in mounted_volumes or vol.get_mount() is not None:
                continue
            if not vol.can_mount():
                continue
            add(SidebarRow("devices", vol.get_name(), vol.get_symbolic_icon(), None,
                           kind="volume", volume=vol, tooltip=f"{vol.get_name()} (not mounted)"))
        add(SidebarRow("network", "Network", "network-workgroup-symbolic",
                       Gio.File.new_for_uri("network:///"), kind="network",
                       tooltip="Browse the network — or type sftp://, smb://… in the location bar"))

        row = self.listbox.get_first_child()
        while row is not None:
            if isinstance(row, SidebarRow) and row.target is not None and row.kind not in (
                    "network",) and row.target.get_uri_scheme() != "recent":
                self._add_drop(row)
            row = row.get_next_sibling()
        self.set_current(self.current)

    def _add_drop(self, row):
        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY | Gdk.DragAction.MOVE)

        def enter(target, _x, _y):
            row.add_css_class("drop-hover")
            if is_trash(row.target):
                return Gdk.DragAction.MOVE
            view = self._active_view()
            return view.preferred_drop_action(target.get_current_drop(), row.target) if view \
                else Gdk.DragAction.COPY

        def leave(_t):
            row.remove_css_class("drop-hover")

        def on_drop(target, value, _x, _y):
            row.remove_css_class("drop-hover")
            view = self._active_view()
            if view is None:
                return False
            return view.handle_drop(value, row.target, target.get_current_drop())

        drop.connect("enter", enter)
        drop.connect("motion", enter)
        drop.connect("leave", leave)
        drop.connect("drop", on_drop)
        row.add_controller(drop)

    def _active_view(self):
        root = self.get_root()
        return root.current_view() if root is not None and hasattr(root, "current_view") else None

    def _check_trash(self):
        trash = Gio.File.new_for_uri("trash:///")

        def done(f, res):
            try:
                info = f.query_info_finish(res)
                full = info.get_attribute_uint32("trash::item-count") > 0
            except GLib.Error:
                return
            if full != self._trash_full:
                self._trash_full = full
                self.trash_row.icon.set_from_icon_name(
                    "user-trash-full-symbolic" if full else "user-trash-symbolic")

        trash.query_info_async("trash::item-count", Gio.FileQueryInfoFlags.NONE,
                               GLib.PRIORITY_LOW, None, done)

    # ---------------------------------------------------------- state
    def set_current(self, gfile):
        self.current = gfile
        row = self.listbox.get_first_child()
        while row is not None:
            if isinstance(row, SidebarRow):
                on = gfile is not None and row.target is not None and row.target.equal(gfile)
                if on:
                    row.add_css_class("current")
                else:
                    row.remove_css_class("current")
            row = row.get_next_sibling()

    # ---------------------------------------------------------- interaction
    def _on_row_activated(self, _lb, row):
        self._open_row(row, "default")

    def _open_row(self, row, mode):
        if row.kind == "volume" and row.volume is not None:
            op = Gtk.MountOperation(parent=self.get_root())

            def mounted(vol, res):
                try:
                    vol.mount_finish(res)
                except GLib.Error as err:
                    self.app.error_dialog(self.get_root(), f"Unable to mount {vol.get_name()}",
                                          err.message)
                    return
                mount = vol.get_mount()
                if mount is not None:
                    self.emit("open-location", mount.get_root(), mode)

            row.volume.mount(Gio.MountMountFlags.NONE, op, None, mounted)
            return
        if row.target is not None:
            self.emit("open-location", row.target, mode)
            if mode != "default":
                self.set_current(self.current)

    def _on_pressed(self, gesture, _n, x, y):
        button = gesture.get_current_button()
        row = self.listbox.get_row_at_y(int(y))
        if not isinstance(row, SidebarRow):
            return
        if button == 2:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self._open_row(row, "tab")
        elif button == 3:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self._menu_row = row
            menu = Gio.Menu()
            sec = Gio.Menu()
            if row.target is not None or row.kind == "volume":
                sec.append("Open in New Tab", "sidebar.open-tab")
                sec.append("Open in New Window", "sidebar.open-window")
            menu.append_section(None, sec)
            sec = Gio.Menu()
            if row.kind == "bookmark":
                sec.append("Remove from Bookmarks", "sidebar.remove-bookmark")
            if row.kind == "trash":
                sec.append("Empty Trash…", "sidebar.empty-trash")
            if row.mount is not None:
                if row.mount.can_unmount():
                    sec.append("Unmount", "sidebar.unmount")
                if row.mount.can_eject():
                    sec.append("Eject", "sidebar.eject")
            if row.target is not None and row.target.get_uri_scheme() not in ("recent", "network"):
                sec.append("Properties", "sidebar.properties")
            menu.append_section(None, sec)
            self.menu.set_menu_model(menu)
            px, py = _translate(self.listbox, self, x, y)
            rect = Gdk.Rectangle()
            rect.x, rect.y, rect.width, rect.height = int(px), int(py), 1, 1
            self.menu.set_pointing_to(rect)
            self.menu.popup()

    def _open_menu_row(self, mode):
        if self._menu_row is not None:
            self._open_row(self._menu_row, mode)

    def _remove_bookmark(self):
        if self._menu_row is not None and self._menu_row.target is not None:
            self.app.bookmarks.remove(self._menu_row.target.get_uri())

    def _properties(self):
        from omafiles.dialogs import PropertiesDialog
        if self._menu_row is not None and self._menu_row.target is not None:
            PropertiesDialog(self.app, [self._menu_row.target]).present(self.get_root())

    def _unmount(self, row, eject):
        if row is None or row.mount is None:
            return
        mount = row.mount
        op = Gtk.MountOperation(parent=self.get_root())
        name = mount.get_name()

        def done(m, res):
            try:
                if eject:
                    m.eject_with_operation_finish(res)
                else:
                    m.unmount_with_operation_finish(res)
                self.app.toast(self.get_root(), f"“{name}” can be safely removed" if eject
                               else f"“{name}” unmounted")
            except GLib.Error as err:
                if not err.matches(Gio.io_error_quark(), Gio.IOErrorEnum.FAILED_HANDLED):
                    self.app.error_dialog(self.get_root(), f"Unable to {'eject' if eject else 'unmount'} {name}",
                                          err.message)

        # Leave the mount first so we don't keep it busy.
        root = mount.get_root()
        win = self.get_root()
        if win is not None and hasattr(win, "leave_location"):
            win.leave_location(root)
        if eject:
            mount.eject_with_operation(Gio.MountUnmountFlags.NONE, op, None, done)
        else:
            mount.unmount_with_operation(Gio.MountUnmountFlags.NONE, op, None, done)


def location_label(gfile):
    return display_name_for(gfile)


def _translate(src, dest, x, y):
    """translate_coordinates() returns (x, y) or (ok, x, y) depending on PyGObject."""
    result = src.translate_coordinates(dest, x, y)
    if result is None:
        return x, y
    return result[-2], result[-1]
