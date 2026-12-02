"""FolderView: one tab's worth of file browsing."""

import os
import shutil
import subprocess
import threading
import weakref

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from omafiles import dialogs
from omafiles.folder_icons import is_plain_dir
from omafiles.model import FileItem
from omafiles.preview import PreviewDialog
from omafiles.util import (ATTRS, HOME, display_name_for, format_mtime, is_archive,
                        is_trash, location_icon_name, terminal_command, unique_child)

BATCH = 300
INVALID = Gtk.INVALID_LIST_POSITION


def _menu_item(label, action, accel=None, target=None):
    item = Gio.MenuItem.new(label, None)
    if target is not None:
        item.set_action_and_target_value(action, target)
    else:
        item.set_detailed_action(action)
    if accel:
        item.set_attribute_value("accel", GLib.Variant("s", accel))
    return item


def _section(*items):
    menu = Gio.Menu()
    for it in items:
        if it is not None:
            menu.append_item(it)
    return menu


# ---------------------------------------------------------------- cells

class _CellMixin:
    """Shared behaviour for grid and list cells: item binding + drop target."""

    def _setup_common(self, view):
        self.view_ref = weakref.ref(view)
        self.list_item = None
        self.item = None
        self._notify_id = 0
        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
        drop.connect("accept", self._on_drop_accept)
        drop.connect("enter", self._on_drop_enter)
        drop.connect("motion", self._on_drop_enter)
        drop.connect("leave", self._on_drop_leave)
        drop.connect("drop", self._on_drop)
        self.add_controller(drop)
        drag = Gtk.DragSource(actions=Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
        drag.connect("prepare", self._on_drag_prepare)
        drag.connect("drag-begin", self._on_drag_begin)
        self.add_controller(drag)

    def bind_item(self, list_item):
        self.list_item = list_item
        self.item = list_item.get_item()
        self.item.bound += 1
        self._notify_id = self.item.connect("notify", self._on_item_notify)
        self.refresh()
        view = self.view_ref()
        if view is not None:
            view.request_thumbnail(self.item)

    def unbind_item(self):
        if self.item is not None:
            self.item.bound -= 1
            if self._notify_id:
                self.item.disconnect(self._notify_id)
        self._notify_id = 0
        self.item = None
        self.list_item = None

    def _on_item_notify(self, *_):
        self.refresh()

    def _target_dir(self):
        if self.item is not None and self.item.is_dir:
            return self.item.activation_file
        return None

    def _on_drop_accept(self, _target, drop):
        return self._target_dir() is not None

    def _on_drop_enter(self, _target, _x, _y):
        dest = self._target_dir()
        if dest is None:
            return 0
        self.add_css_class("cell-drop-hover")
        view = self.view_ref()
        return view.preferred_drop_action(_target.get_current_drop(), dest) if view else 0

    def _on_drop_leave(self, _target):
        self.remove_css_class("cell-drop-hover")

    def _on_drop(self, target, value, _x, _y):
        self.remove_css_class("cell-drop-hover")
        dest = self._target_dir()
        view = self.view_ref()
        if dest is None or view is None:
            return False
        return view.handle_drop(value, dest, target.get_current_drop())

    def _on_drag_prepare(self, _source, _x, _y):
        view = self.view_ref()
        if view is None or self.list_item is None:
            return None
        pos = self.list_item.get_position()
        if not view.selection.is_selected(pos):
            view.selection.select_item(pos, True)
        files = view.selected_files()
        if not files:
            return None
        return Gdk.ContentProvider.new_for_value(Gdk.FileList.new_from_list(files))

    def _on_drag_begin(self, source, _drag):
        source.set_icon(Gtk.WidgetPaintable.new(self.icon_widget()), 16, 16)


class GridCell(Gtk.Box, _CellMixin):
    __gtype_name__ = "OmafilesGridCell"

    def __init__(self, view):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.set_halign(Gtk.Align.CENTER)
        self.overlay = Gtk.Overlay(halign=Gtk.Align.CENTER)
        self.image = Gtk.Image()
        self.image.set_halign(Gtk.Align.CENTER)
        self.image.set_valign(Gtk.Align.END)
        self.overlay.set_child(self.image)
        self.emblem = Gtk.Image(icon_name="insert-link-symbolic")
        self.emblem.add_css_class("link-emblem")
        self.emblem.set_halign(Gtk.Align.END)
        self.emblem.set_valign(Gtk.Align.END)
        self.emblem.set_visible(False)
        self.overlay.add_overlay(self.emblem)
        self.append(self.overlay)
        self.label = Gtk.Label(wrap=True, wrap_mode=2, lines=3, justify=Gtk.Justification.CENTER)
        self.label.set_ellipsize(3)  # Pango.EllipsizeMode.END
        self.label.add_css_class("file-name")
        self.label.set_halign(Gtk.Align.CENTER)
        self.label.set_valign(Gtk.Align.START)
        self.append(self.label)
        self._setup_common(view)

    def icon_widget(self):
        return self.image

    def refresh(self):
        item, view = self.item, self.view_ref()
        if item is None or view is None:
            return
        size = view.app.settings.grid_icon_size
        self.image.set_pixel_size(size)
        self.overlay.set_size_request(size, size)
        if item.thumbnail is not None:
            self.image.set_from_paintable(item.thumbnail)
        else:
            view.set_item_icon(self.image, item, size)
        width = max(10, size // 8 + 4)
        self.label.set_width_chars(width)
        self.label.set_max_width_chars(width)
        self.label.set_text(item.display_name)
        self.emblem.set_visible(item.is_symlink)
        _toggle_class(self, "is-cut", item.cut)
        _toggle_class(self, "is-hidden-file", item.is_hidden)
        self.set_tooltip_text(item.display_name if len(item.display_name) > width * 3 - 4 else None)


class NameCell(Gtk.Box, _CellMixin):
    __gtype_name__ = "OmafilesNameCell"

    def __init__(self, view):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.image = Gtk.Image()
        self.append(self.image)
        self.label = Gtk.Label(xalign=0)
        self.label.set_ellipsize(2)  # middle
        self.append(self.label)
        self.emblem = Gtk.Image(icon_name="insert-link-symbolic", hexpand=True,
                                halign=Gtk.Align.START)
        self.emblem.add_css_class("dim-label")
        self.append(self.emblem)
        self._setup_common(view)

    def icon_widget(self):
        return self.image

    def refresh(self):
        item, view = self.item, self.view_ref()
        if item is None or view is None:
            return
        size = view.app.settings.list_icon_size
        self.image.set_pixel_size(size)
        if item.thumbnail is not None and size >= 24:
            self.image.set_from_paintable(item.thumbnail)
        else:
            view.set_item_icon(self.image, item, size)
        self.label.set_text(item.display_name)
        self.emblem.set_visible(item.is_symlink)
        _toggle_class(self, "is-cut", item.cut)
        _toggle_class(self, "is-hidden-file", item.is_hidden)


class TextCell(Gtk.Label):
    __gtype_name__ = "OmafilesTextCell"

    def __init__(self, view, getter, xalign=0.0):
        super().__init__(xalign=xalign)
        self.set_ellipsize(3)
        self.add_css_class("dim-cell")
        self.view_ref = weakref.ref(view)
        self.getter = getter
        self.list_item = None
        self.item = None
        self._notify_id = 0

    def bind_item(self, list_item):
        self.list_item = list_item
        self.item = list_item.get_item()
        self._notify_id = self.item.connect("notify::cut", lambda *_: self.refresh())
        self.refresh()

    def unbind_item(self):
        if self.item is not None and self._notify_id:
            self.item.disconnect(self._notify_id)
        self._notify_id = 0
        self.item = None
        self.list_item = None

    def refresh(self):
        if self.item is not None:
            self.set_text(self.getter(self.item))
            _toggle_class(self, "is-cut", self.item.cut)


def _toggle_class(widget, name, on):
    if on:
        widget.add_css_class(name)
    else:
        widget.remove_css_class(name)


# ---------------------------------------------------------------- view

class FolderView(Gtk.Box):
    __gtype_name__ = "OmafilesFolderView"

    __gsignals__ = {
        "location-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "open-location": (GObject.SignalFlags.RUN_FIRST, None, (object, str)),
        "search-finished": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, app, location):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.app = app
        self.settings = app.settings
        self.location = None
        self.back_stack = []
        self.forward_stack = []
        self.index = {}
        self.error = None
        self.loading = False
        self.search_query = ""
        self._cancellable = None
        self._monitor = None
        self._pending_uris = set()
        self._pending_matched = False
        self._pending_changes = {}
        self._changes_id = 0
        self._search_cancel = None
        self._cells = weakref.WeakSet()
        self._free_space = None
        self._location_writable = True
        self._handlers = []

        # models
        self.store = Gio.ListStore(item_type=FileItem)
        self.search_store = Gio.ListStore(item_type=FileItem)
        self.filter = Gtk.CustomFilter.new(self._filter_func, None)
        self.filter_model = Gtk.FilterListModel(model=self.store, filter=self.filter)
        self.sorter = Gtk.CustomSorter.new(self._sort_func, None)
        self.sort_model = Gtk.SortListModel(model=self.filter_model, sorter=self.sorter)
        self.selection = Gtk.MultiSelection(model=self.sort_model)
        self.selection.connect("selection-changed", lambda *_: self._on_selection_changed())
        self.sort_model.connect("items-changed", self._on_items_changed)

        self._build_ui()
        self._build_actions()

        for prop in ("show-hidden",):
            self._handlers.append(self.settings.connect(
                f"notify::{prop}", lambda *_: self.filter.changed(Gtk.FilterChange.DIFFERENT)))
        for prop in ("sort-key", "sort-reverse", "folders-first"):
            self._handlers.append(self.settings.connect(f"notify::{prop}", self._on_sort_setting))
        for prop in ("grid-zoom", "list-zoom"):
            self._handlers.append(self.settings.connect(f"notify::{prop}", self._on_zoom))
        self._handlers.append(self.settings.connect("notify::view-mode", lambda *_: self._update_state()))
        self._handlers.append(self.settings.connect("notify::tint-folders", self._on_zoom))
        self._theme_handler = app.theme.connect("changed", self._on_zoom)

        self.load(location, record=False)

    # ------------------------------------------------------------ UI
    def _build_ui(self):
        self.overlay = Gtk.Overlay(vexpand=True, hexpand=True)
        self.append(self.overlay)
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                               transition_duration=120)
        self.stack.add_css_class("omafiles-view")
        self.overlay.set_child(self.stack)

        # grid
        gf = Gtk.SignalListItemFactory()
        gf.connect("setup", self._grid_setup)
        gf.connect("bind", lambda _f, li: li.get_child().bind_item(li))
        gf.connect("unbind", lambda _f, li: li.get_child().unbind_item())
        self.grid = Gtk.GridView(model=self.selection, factory=gf, max_columns=64,
                                 enable_rubberband=True)
        self.grid.add_css_class("omafiles-grid")
        self.grid.connect("activate", self._on_activate)
        self.grid_scroll = Gtk.ScrolledWindow(child=self.grid)
        self.stack.add_named(self.grid_scroll, "grid")

        # list
        self.columns = Gtk.ColumnView(model=self.selection, enable_rubberband=True,
                                      show_column_separators=False, show_row_separators=False)
        self.columns.add_css_class("omafiles-list")
        self.columns.connect("activate", self._on_activate)
        self.col_name = self._add_column("Name", "name", None, expand=True)
        self.col_location = self._add_column("Location", None, lambda i: i.location_text,
                                             width=220)
        self.col_size = self._add_column("Size", "size", lambda i: i.size_text, width=100,
                                         xalign=1.0)
        self.col_type = self._add_column("Type", "type", lambda i: i.type_desc, width=160)
        self.col_mtime = self._add_column("Modified", "mtime", lambda i: format_mtime(i.mtime),
                                          width=150)
        self.col_location.set_visible(False)
        self._syncing_sort = False
        self.columns.get_sorter().connect("changed", self._on_column_sort_changed)
        self.list_scroll = Gtk.ScrolledWindow(child=self.columns)
        self.stack.add_named(self.list_scroll, "list")

        self.empty_page = Adw.StatusPage(icon_name="folder-symbolic", title="Folder is Empty")
        self.empty_page.add_css_class("compact")
        self.stack.add_named(self.empty_page, "empty")
        self.error_page = Adw.StatusPage(icon_name="dialog-warning-symbolic",
                                         title="Unable to Open Folder")
        self.stack.add_named(self.error_page, "error")

        # floating status pill + loading spinner
        self.status = Gtk.Label()
        self.status.add_css_class("omafiles-status")
        self.status.set_halign(Gtk.Align.END)
        self.status.set_valign(Gtk.Align.END)
        self.status.set_can_target(False)
        self.overlay.add_overlay(self.status)
        self.spinner = Adw.Spinner()
        self.spinner.set_size_request(28, 28)
        self.spinner.add_css_class("omafiles-loading")
        self.spinner.set_halign(Gtk.Align.CENTER)
        self.spinner.set_valign(Gtk.Align.START)
        self.spinner.set_visible(False)
        self.spinner.set_can_target(False)
        self.overlay.add_overlay(self.spinner)

        for view in (self.grid, self.columns):
            click = Gtk.GestureClick(button=0)
            click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
            click.connect("pressed", self._on_view_pressed)
            view.add_controller(click)
            longpress = Gtk.GestureLongPress(touch_only=True)
            longpress.connect("pressed", self._on_long_press)
            view.add_controller(longpress)
            drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
            drop.connect("enter", self._on_bg_drop_motion)
            drop.connect("motion", self._on_bg_drop_motion)
            drop.connect("drop", self._on_bg_drop)
            view.add_controller(drop)

        self.menu_popover = Gtk.PopoverMenu(has_arrow=False)
        self.menu_popover.set_parent(self)
        self.menu_popover.set_halign(Gtk.Align.START)

    def _grid_setup(self, _factory, list_item):
        cell = GridCell(self)
        self._cells.add(cell)
        list_item.set_child(cell)

    def _add_column(self, title, sort_key, getter, expand=False, width=-1, xalign=0.0):
        factory = Gtk.SignalListItemFactory()

        def setup(_f, li):
            cell = NameCell(self) if getter is None else TextCell(self, getter, xalign)
            self._cells.add(cell)
            li.set_child(cell)

        factory.connect("setup", setup)
        factory.connect("bind", lambda _f, li: li.get_child().bind_item(li))
        factory.connect("unbind", lambda _f, li: li.get_child().unbind_item())
        col = Gtk.ColumnViewColumn(title=title, factory=factory, expand=expand, resizable=True)
        if width > 0:
            col.set_fixed_width(width)
        if sort_key:
            sorter = Gtk.CustomSorter.new(lambda *_: 0, None)
            col.set_sorter(sorter)
            col.omafiles_key = sort_key
        self.columns.append_column(col)
        return col

    # ------------------------------------------------------------ actions
    def _build_actions(self):
        self.actions = Gio.SimpleActionGroup()
        defs = {
            "open": self.act_open, "open-with": self.act_open_with, "preview": self.act_preview,
            "open-tab": self.act_open_tab, "open-window": self.act_open_window,
            "open-item-location": self.act_open_item_location,
            "cut": self.act_cut, "copy": self.act_copy, "paste": self.act_paste,
            "paste-into": self.act_paste_into, "rename": self.act_rename,
            "trash": self.act_trash, "delete": self.act_delete, "restore": self.act_restore,
            "copy-path": self.act_copy_path, "terminal": self.act_terminal,
            "new-folder": self.act_new_folder, "new-file": self.act_new_file,
            "properties": self.act_properties, "select-all": self.act_select_all,
            "select-none": lambda: self.selection.unselect_all(),
            "invert-selection": self.act_invert_selection,
            "compress": self.act_compress, "extract": self.act_extract,
            "wallpaper": self.act_wallpaper, "bookmark": self.act_bookmark,
            "empty-trash": self.act_empty_trash, "duplicate": self.act_duplicate,
            "go-up": self.go_up, "back": self.go_back,
            "make-executable": self.act_make_executable,
        }
        self._actions = {}
        for name, fn in defs.items():
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _a, _p, f=fn: f())
            self.actions.add_action(action)
            self._actions[name] = action
        tmpl = Gio.SimpleAction.new("new-from-template", GLib.VariantType.new("s"))
        tmpl.connect("activate", lambda _a, p: self.act_new_from_template(p.get_string()))
        self.actions.add_action(tmpl)
        self.insert_action_group("view", self.actions)

        shortcuts = Gtk.ShortcutController()
        shortcuts.set_scope(Gtk.ShortcutScope.LOCAL)
        for accel, action in [
            ("<Control>c", "view.copy"), ("<Control>x", "view.cut"), ("<Control>v", "view.paste"),
            ("<Control>a", "view.select-all"), ("<Control><Shift>a", "view.select-none"),
            ("<Control><Shift>i", "view.invert-selection"),
            ("F2", "view.rename"), ("Delete", "view.trash"), ("KP_Delete", "view.trash"),
            ("<Shift>Delete", "view.delete"), ("<Shift>KP_Delete", "view.delete"),
            ("<Control><Shift>n", "view.new-folder"), ("<Alt>Return", "view.properties"),
            ("<Control>i", "view.properties"), ("<Control>Return", "view.open-tab"),
            ("<Control><Shift>Return", "view.open-window"), ("<Control><Shift>c", "view.copy-path"),
            ("<Control>m", "view.duplicate"), ("BackSpace", "view.back"),
            ("<Control>d", "view.bookmark"),
        ]:
            shortcuts.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string(accel),
                                                    Gtk.NamedAction.new(action)))
        self.add_controller(shortcuts)

        # Space = quick preview. Capture phase, because the grid/list would
        # otherwise use a plain Space to (re)select the focused item.
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key_capture)
        self.add_controller(keys)

    def _on_key_capture(self, _ctrl, keyval, _code, state):
        mods = (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK |
                Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK)
        if keyval in (Gdk.KEY_space, Gdk.KEY_KP_Space) and not state & mods \
                and not self.menu_popover.get_visible() \
                and self.selection.get_selection().get_size() > 0:
            self.act_preview()
            return True
        return False

    def _update_actions(self):
        items = self.selected_items()
        n = len(items)
        in_trash = is_trash(self.location)
        writable = self._location_writable
        en = {
            "open": n > 0, "open-with": n > 0 and not any(i.is_dir for i in items),
            "preview": n > 0,
            "open-tab": n > 0 and all(i.is_dir for i in items),
            "open-window": n > 0 and all(i.is_dir for i in items),
            "cut": n > 0 and not in_trash and writable, "copy": n > 0,
            "rename": n >= 1 and not in_trash and writable,
            "trash": n > 0 and not in_trash and writable,
            "delete": n > 0, "restore": n > 0 and in_trash,
            "paste": writable and not in_trash,
            "paste-into": n == 1 and items[0].is_dir and not in_trash,
            "new-folder": writable and not in_trash, "new-file": writable and not in_trash,
            "compress": n > 0 and self.location.is_native() and writable,
            "extract": n > 0 and all(is_archive(i.name, i.content_type) for i in items)
            and self.location.is_native(),
            "duplicate": n > 0 and writable and not in_trash,
            "go-up": self.location.get_parent() is not None,
            "back": bool(self.back_stack),
        }
        for name, value in en.items():
            self._actions[name].set_enabled(bool(value))

    # ------------------------------------------------------------ loading
    def load(self, gfile, record=True, select=None):
        old = self.location
        if record and old is not None and not old.equal(gfile):
            self.back_stack.append(old)
            del self.back_stack[:-100]
            self.forward_stack.clear()
        self.location = gfile
        if select is None and old is not None and old.has_prefix(gfile):
            # Coming back up: highlight the folder we came from.
            child = old
            while child.get_parent() is not None and not child.get_parent().equal(gfile):
                child = child.get_parent()
            select = [child]
        self._pending_select = {f.get_uri() for f in (select or [])}
        self._reload()
        self.emit("location-changed")

    def reload(self):
        self._pending_select = {i.uri for i in self.selected_items()}
        self._reload()

    def _stop(self):
        if self._cancellable is not None:
            self._cancellable.cancel()
            self._cancellable = None
        if self._monitor is not None:
            self._monitor.cancel()
            self._monitor = None
        if self._search_cancel is not None:
            self._search_cancel.set()
            self._search_cancel = None

    def _reload(self):
        self._stop()
        self.search_query = ""
        self.filter_model.set_model(self.store)
        self.col_location.set_visible(self._shows_location())
        self.index = {}
        self.loading = True  # before clearing, so the empty page doesn't flash
        self.error = None
        self.store.remove_all()
        self._free_space = None
        self._location_writable = True
        self._cancellable = Gio.Cancellable()
        cancellable = self._cancellable
        gfile = self.location
        GLib.timeout_add(180, self._maybe_show_spinner, cancellable)
        gfile.query_info_async("access::can-write", Gio.FileQueryInfoFlags.NONE,
                               GLib.PRIORITY_DEFAULT, cancellable, self._on_access_info, cancellable)
        gfile.enumerate_children_async(ATTRS, Gio.FileQueryInfoFlags.NONE, GLib.PRIORITY_DEFAULT,
                                       cancellable, self._on_enumerate, cancellable)
        gfile.query_filesystem_info_async("filesystem::free", GLib.PRIORITY_LOW, cancellable,
                                          self._on_fs_info, cancellable)
        self._update_state()

    def _maybe_show_spinner(self, cancellable):
        if cancellable is self._cancellable and self.loading:
            self.spinner.set_visible(True)
        return GLib.SOURCE_REMOVE

    def _on_access_info(self, gfile, result, cancellable):
        try:
            info = gfile.query_info_finish(result)
            if info.has_attribute("access::can-write"):
                self._location_writable = info.get_attribute_boolean("access::can-write")
        except GLib.Error:
            pass
        if is_trash(self.location) or self.location.get_uri_scheme() == "recent":
            self._location_writable = not self.location.get_uri_scheme() == "recent"
        if cancellable is self._cancellable:
            self._update_actions()

    def _on_fs_info(self, gfile, result, cancellable):
        try:
            info = gfile.query_filesystem_info_finish(result)
            if info.has_attribute("filesystem::free"):
                self._free_space = info.get_attribute_uint64("filesystem::free")
        except GLib.Error:
            return
        if cancellable is self._cancellable:
            self._update_status()

    def _on_enumerate(self, gfile, result, cancellable):
        try:
            enumerator = gfile.enumerate_children_finish(result)
        except GLib.Error as err:
            if err.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                return
            if err.matches(Gio.io_error_quark(), Gio.IOErrorEnum.NOT_MOUNTED):
                self._mount_and_reload(gfile, cancellable)
                return
            if err.matches(Gio.io_error_quark(), Gio.IOErrorEnum.NOT_DIRECTORY):
                # A file was given: open its folder and select it instead.
                parent = gfile.get_parent()
                if parent is not None:
                    self.location = parent
                    self._pending_select = {gfile.get_uri()}
                    self._reload()
                    self.emit("location-changed")
                    self.app.open_files([gfile], self.get_root())
                    return
            self._finish_loading(err.message)
            return
        self._start_monitor(gfile)
        enumerator.next_files_async(BATCH, GLib.PRIORITY_DEFAULT, cancellable,
                                    self._on_next_files, cancellable)

    def _mount_and_reload(self, gfile, cancellable):
        op = Gtk.MountOperation(parent=self.get_root())

        def done(f, res):
            try:
                f.mount_enclosing_volume_finish(res)
            except GLib.Error as err:
                if cancellable is self._cancellable:
                    self._finish_loading(err.message)
                return
            if cancellable is self._cancellable:
                self._reload()

        gfile.mount_enclosing_volume(Gio.MountMountFlags.NONE, op, cancellable, done)

    def _on_next_files(self, enumerator, result, cancellable):
        try:
            infos = enumerator.next_files_finish(result)
        except GLib.Error as err:
            if not err.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                self._finish_loading(err.message)
            return
        if cancellable is not self._cancellable:
            return
        if not infos:
            enumerator.close_async(GLib.PRIORITY_LOW, None, None)
            self._finish_loading(None)
            return
        items = []
        for info in infos:
            item = FileItem(enumerator.get_child(info), info)
            if item.name in self.index:
                continue
            self.index[item.name] = item
            items.append(item)
        self.store.splice(self.store.get_n_items(), 0, items)
        enumerator.next_files_async(BATCH, GLib.PRIORITY_DEFAULT, cancellable,
                                    self._on_next_files, cancellable)

    def _finish_loading(self, error):
        self.loading = False
        self.error = error
        self.spinner.set_visible(False)
        self._update_state()
        self._apply_pending_select()
        self._update_actions()
        self.focus_view()

    def _start_monitor(self, gfile):
        try:
            self._monitor = gfile.monitor_directory(Gio.FileMonitorFlags.WATCH_MOVES, None)
        except GLib.Error:
            self._monitor = None
            return
        self._monitor.set_rate_limit(300)
        self._monitor.connect("changed", self._on_monitor_changed)

    def _on_monitor_changed(self, _monitor, gfile, other, event):
        E = Gio.FileMonitorEvent
        if event in (E.CREATED, E.MOVED_IN, E.CHANGES_DONE_HINT, E.ATTRIBUTE_CHANGED, E.CHANGED):
            if event == E.CHANGED and gfile.get_basename() in self.index:
                return  # wait for CHANGES_DONE_HINT
            self._pending_changes[gfile.get_basename()] = gfile
        elif event in (E.DELETED, E.MOVED_OUT):
            self._pending_changes[gfile.get_basename()] = None
        elif event == E.RENAMED:
            self._pending_changes[gfile.get_basename()] = None
            if other is not None:
                self._pending_changes[other.get_basename()] = other
        else:
            return
        if not self._changes_id:
            self._changes_id = GLib.timeout_add(80, self._flush_changes)

    def _flush_changes(self):
        self._changes_id = 0
        changes, self._pending_changes = self._pending_changes, {}
        cancellable = self._cancellable
        for name, gfile in changes.items():
            if gfile is None:
                item = self.index.pop(name, None)
                if item is not None:
                    found, pos = self.store.find(item)
                    if found:
                        self.store.remove(pos)
            else:
                gfile.query_info_async(ATTRS, Gio.FileQueryInfoFlags.NONE, GLib.PRIORITY_DEFAULT,
                                       cancellable, self._on_changed_info, cancellable)
        self._update_state()
        return GLib.SOURCE_REMOVE

    def _on_changed_info(self, gfile, result, cancellable):
        try:
            info = gfile.query_info_finish(result)
        except GLib.Error:
            return
        if cancellable is not self._cancellable:
            return
        parent = gfile.get_parent()
        if parent is None or not parent.equal(self.location):
            return
        name = info.get_name()
        item = self.index.get(name)
        if item is not None:
            item.update(info)
            found, pos = self.store.find(item)
            if found:
                self.store.items_changed(pos, 1, 1)
            item.notify("cut")  # refresh bound cells
            self.request_thumbnail(item)
        else:
            item = FileItem(gfile, info)
            self.index[name] = item
            self.store.append(item)
        if self._pending_select:
            self._apply_pending_select()

    # ------------------------------------------------------------ model helpers
    def _filter_func(self, item, _data=None):
        return self.settings.show_hidden or not item.is_hidden or bool(self.search_query)

    def _sort_func(self, a, b, _data=None):
        s = self.settings
        if s.folders_first and a.is_dir != b.is_dir:
            return -1 if a.is_dir else 1
        key = s.sort_key
        if key == "size":
            r = (a.size > b.size) - (a.size < b.size)
        elif key == "mtime":
            r = (a.mtime > b.mtime) - (a.mtime < b.mtime)
        elif key == "type":
            r = (a.type_desc > b.type_desc) - (a.type_desc < b.type_desc)
        else:
            r = 0
        if r == 0:
            r = (a.collate > b.collate) - (a.collate < b.collate)
        return -r if s.sort_reverse else r

    def _on_sort_setting(self, *_):
        self.sorter.changed(Gtk.SorterChange.DIFFERENT)
        self._sync_column_sort()

    def _sync_column_sort(self):
        key = self.settings.sort_key
        order = Gtk.SortType.DESCENDING if self.settings.sort_reverse else Gtk.SortType.ASCENDING
        col = {"name": self.col_name, "size": self.col_size, "type": self.col_type,
               "mtime": self.col_mtime}.get(key)
        self._syncing_sort = True
        self.columns.sort_by_column(col, order)
        self._syncing_sort = False

    def _on_column_sort_changed(self, sorter, _change):
        if self._syncing_sort:
            return
        col = sorter.get_primary_sort_column()
        if col is None:
            return
        key = getattr(col, "omafiles_key", None)
        if key is None:
            return
        reverse = sorter.get_primary_sort_order() == Gtk.SortType.DESCENDING
        if self.settings.sort_key != key:
            self.settings.sort_key = key
        if self.settings.sort_reverse != reverse:
            self.settings.sort_reverse = reverse

    def _on_zoom(self, *_):
        for cell in list(self._cells):
            if hasattr(cell, "refresh"):
                cell.refresh()

    def _on_items_changed(self, *_):
        if not self._changes_id:
            self._update_state()

    def _shows_location(self):
        scheme = self.location.get_uri_scheme() if self.location else ""
        return bool(self.search_query) or scheme in ("trash", "recent")

    def set_item_icon(self, image, item, size):
        """Palette-tinted icon for plain folders, the icon theme for everything else."""
        if self.settings.tint_folders and is_plain_dir(item):
            texture = self.app.folder_icons.texture(item.activation_file, size,
                                                    image.get_scale_factor())
            if texture is not None:
                image.set_from_paintable(texture)
                return
        image.set_from_gicon(item.icon)

    def request_thumbnail(self, item):
        if self.settings.thumbnails:
            self.app.thumbnailer.request(item)

    def selected_items(self):
        bitset = self.selection.get_selection()
        return [self.sort_model.get_item(bitset.get_nth(i)) for i in range(bitset.get_size())]

    def selected_files(self):
        return [i.activation_file if not is_trash(self.location) else i.file
                for i in self.selected_items()]

    def current_view(self):
        return self.grid if self.settings.view_mode == "grid" else self.columns

    def focus_view(self):
        if self.get_mapped() and self.stack.get_visible_child_name() in ("grid", "list"):
            root = self.get_root()
            focus = root.get_focus() if root else None
            if focus is None or not isinstance(focus, Gtk.Editable) and not isinstance(
                    focus, Gtk.Text):
                self.current_view().grab_focus()

    def _update_state(self):
        if self.error:
            self.error_page.set_description(GLib.markup_escape_text(self.error))
            self.stack.set_visible_child_name("error")
        elif self.sort_model.get_n_items() == 0 and not self.loading:
            if self.search_query:
                self.empty_page.set_icon_name("system-search-symbolic")
                self.empty_page.set_title("No Results Found")
                self.empty_page.set_description("Try a different search")
            elif is_trash(self.location):
                self.empty_page.set_icon_name("user-trash-symbolic")
                self.empty_page.set_title("Trash is Empty")
                self.empty_page.set_description(None)
            elif self.location.get_uri_scheme() == "recent":
                self.empty_page.set_icon_name("document-open-recent-symbolic")
                self.empty_page.set_title("No Recent Files")
                self.empty_page.set_description("Files you open will show up here")
            else:
                self.empty_page.set_icon_name("folder-symbolic")
                self.empty_page.set_title("Folder is Empty")
                hidden = sum(1 for i in self.index.values() if i.is_hidden)
                self.empty_page.set_description(
                    f"{hidden} hidden item{'s' if hidden != 1 else ''} — press Ctrl+H to show"
                    if hidden and not self.settings.show_hidden else None)
            self.stack.set_visible_child_name("empty")
        else:
            mode = self.settings.view_mode
            if self.stack.get_visible_child_name() != mode:
                had_focus = self.stack.get_focus_child() is not None
                self.stack.set_visible_child_name(mode)
                if had_focus:
                    self.current_view().grab_focus()
        self._update_status()
        self._update_actions()

    def _update_status(self):
        items = self.selected_items()
        if items:
            if len(items) == 1:
                item = items[0]
                text = f"“{item.display_name}” selected"
                if not item.is_dir:
                    text += f" ({GLib.format_size(item.size)})"
            else:
                files = [i for i in items if not i.is_dir]
                text = f"{len(items)} items selected"
                if files:
                    text += f" ({GLib.format_size(sum(i.size for i in files))})"
        else:
            n = self.sort_model.get_n_items()
            if self.loading:
                text = f"Loading… {n} items" if n else ""
            elif self.search_query:
                text = f"{n} result{'s' if n != 1 else ''}"
            else:
                text = f"{n} item{'s' if n != 1 else ''}"
                if self._free_space is not None and not is_trash(self.location):
                    text += f" · {GLib.format_size(self._free_space)} free"
        self.status.set_text(text)
        self.status.set_visible(bool(text) and self.stack.get_visible_child_name() in ("grid", "list"))

    def _on_selection_changed(self):
        self._update_status()
        self._update_actions()

    @property
    def _pending_select(self):
        """URIs to select once they show up (after a load, paste, rename, …)."""
        return self._pending_uris

    @_pending_select.setter
    def _pending_select(self, uris):
        self._pending_uris = set(uris)
        self._pending_matched = False  # a new batch: the first match replaces the selection

    def _apply_pending_select(self):
        if not self._pending_uris:
            return
        positions = []
        for pos in range(self.sort_model.get_n_items()):
            item = self.sort_model.get_item(pos)
            if item.uri in self._pending_uris or (
                    item.target is not None and item.target.get_uri() in self._pending_uris):
                positions.append(pos)
        if not positions:
            return
        # Files of one batch arrive from the monitor one at a time: the first
        # arrival replaces the old selection, later ones are added to it.
        replace = self.loading or not self._pending_matched
        if not self.loading:
            for pos in positions:
                item = self.sort_model.get_item(pos)
                self._pending_uris.discard(item.uri)
                if item.target is not None:
                    self._pending_uris.discard(item.target.get_uri())
            self._pending_matched = True
        if replace:
            self.selection.unselect_all()
        for pos in positions:
            self.selection.select_item(pos, False)
        if replace:
            GLib.idle_add(self._scroll_to, positions[0])

    def _scroll_to(self, pos):
        if pos < self.sort_model.get_n_items():
            flags = Gtk.ListScrollFlags.FOCUS
            if self.settings.view_mode == "grid":
                self.grid.scroll_to(pos, flags, None)
            else:
                self.columns.scroll_to(pos, None, flags, None)
        return GLib.SOURCE_REMOVE

    def scroll_to_position(self, pos):
        self._scroll_to(pos)

    def select_files(self, files):
        self._pending_select = {f.get_uri() for f in files}
        self._apply_pending_select()

    # ------------------------------------------------------------ navigation
    def navigate(self, gfile, select=None):
        if self.location is not None and gfile.equal(self.location) and not select:
            return
        self.load(gfile, record=True, select=select)

    def go_back(self):
        if not self.back_stack:
            return
        self.forward_stack.append(self.location)
        self.load(self.back_stack.pop(), record=False)

    def go_forward(self):
        if not self.forward_stack:
            return
        self.back_stack.append(self.location)
        self.load(self.forward_stack.pop(), record=False)

    def go_up(self):
        parent = self.location.get_parent()
        if parent is not None:
            self.navigate(parent, select=[self.location])

    # ------------------------------------------------------------ search
    def set_search(self, query):
        query = query.strip()
        if query == self.search_query:
            return
        if self._search_cancel is not None:
            self._search_cancel.set()
            self._search_cancel = None
        self.search_query = query
        self.col_location.set_visible(self._shows_location())
        if not query:
            self.filter_model.set_model(self.store)
            self.filter.changed(Gtk.FilterChange.DIFFERENT)
            self._update_state()
            return
        self.search_store.remove_all()
        self.filter_model.set_model(self.search_store)
        terms = query.casefold().split()
        root = self.location.get_path()
        if root is None or is_trash(self.location):
            matches = [i for i in self.index.values()
                       if all(t in i.display_name.casefold() for t in terms)]
            self.search_store.splice(0, 0, matches)
            self._update_state()
            return
        cancel = threading.Event()
        self._search_cancel = cancel
        self.loading = True
        self.spinner.set_visible(True)
        show_hidden = self.settings.show_hidden
        threading.Thread(target=self._search_worker, args=(root, terms, show_hidden, cancel),
                         daemon=True).start()
        self._update_state()

    def _search_worker(self, root, terms, show_hidden, cancel):
        batch = []
        found = 0
        stack = [root]
        last = GLib.get_monotonic_time()
        while stack and not cancel.is_set():
            path = stack.pop()
            try:
                entries = list(os.scandir(path))
            except OSError:
                continue
            for entry in entries:
                if cancel.is_set():
                    return
                name = entry.name
                if not show_hidden and name.startswith("."):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                except OSError:
                    pass
                folded = name.casefold()
                if all(t in folded for t in terms):
                    gfile = Gio.File.new_for_path(entry.path)
                    try:
                        info = gfile.query_info(ATTRS, Gio.FileQueryInfoFlags.NONE, None)
                    except GLib.Error:
                        continue
                    batch.append(FileItem(gfile, info))
                    found += 1
                    if found >= 5000:
                        stack = []
                        break
            now = GLib.get_monotonic_time()
            if batch and (len(batch) >= 200 or now - last > 150000):
                GLib.idle_add(self._search_deliver, batch, cancel, False)
                batch = []
                last = now
        GLib.idle_add(self._search_deliver, batch, cancel, True)

    def _search_deliver(self, batch, cancel, done):
        if cancel is not self._search_cancel:
            return GLib.SOURCE_REMOVE
        if batch:
            self.search_store.splice(self.search_store.get_n_items(), 0, batch)
        if done:
            self.loading = False
            self.spinner.set_visible(False)
            self._search_cancel = None
            self.emit("search-finished")
        self._update_state()
        return GLib.SOURCE_REMOVE

    # ------------------------------------------------------------ clicks / menus
    def _pos_at(self, view, x, y):
        widget = view.pick(x, y, Gtk.PickFlags.DEFAULT)
        while widget is not None and widget is not view:
            li = getattr(widget, "list_item", None)
            if isinstance(widget, (GridCell, NameCell, TextCell)) and li is not None:
                pos = li.get_position()
                return None if pos == INVALID else pos
            if widget.get_css_name() in ("child", "row", "cell"):
                found = self._find_cell(widget)
                if found is not None:
                    pos = found.list_item.get_position()
                    return None if pos == INVALID else pos
            widget = widget.get_parent()
        return None

    def _find_cell(self, widget):
        child = widget.get_first_child()
        while child is not None:
            if isinstance(child, (GridCell, NameCell, TextCell)) and child.list_item is not None:
                return child
            found = self._find_cell(child)
            if found is not None:
                return found
            child = child.get_next_sibling()
        return None

    def _on_view_pressed(self, gesture, n_press, x, y):
        view = gesture.get_widget()
        button = gesture.get_current_button()
        pos = self._pos_at(view, x, y)
        state = gesture.get_current_event_state()
        if button == 3:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self._popup_menu_at(view, pos, x, y)
        elif button == 2 and pos is not None:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            item = self.sort_model.get_item(pos)
            if item.is_dir:
                self.emit("open-location", item.activation_file, "tab")
        elif button == 1 and pos is None and n_press == 1:
            if not state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK):
                self.selection.unselect_all()
            view.grab_focus()

    def _on_long_press(self, gesture, x, y):
        view = gesture.get_widget()
        self._popup_menu_at(view, self._pos_at(view, x, y), x, y)

    def _popup_menu_at(self, view, pos, x, y):
        if pos is None:
            self.selection.unselect_all()
            menu = self._background_menu()
        else:
            if not self.selection.is_selected(pos):
                self.selection.select_item(pos, True)
            menu = self._item_menu()
        px, py = _translate(view, self, x, y)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(px), int(py), 1, 1
        self.menu_popover.set_menu_model(menu)
        self.menu_popover.set_pointing_to(rect)
        self.menu_popover.popup()

    def popup_context_menu(self):
        """Keyboard (Menu key / Shift+F10) context menu."""
        items = self.selected_items()
        self.menu_popover.set_menu_model(self._item_menu() if items else self._background_menu())
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = 40, 40, 1, 1
        self.menu_popover.set_pointing_to(rect)
        self.menu_popover.popup()

    def _item_menu(self):
        items = self.selected_items()
        menu = Gio.Menu()
        in_trash = is_trash(self.location)
        if in_trash:
            menu.append_section(None, _section(
                _menu_item("Restore From Trash", "view.restore"),
                _menu_item("Delete Permanently…", "view.delete", "<Shift>Delete")))
            menu.append_section(None, _section(_menu_item("Properties", "view.properties", "<Alt>Return")))
            return menu
        all_dirs = all(i.is_dir for i in items)
        if all_dirs:
            open_sec = _section(
                _menu_item("Open", "view.open", "Return"),
                _menu_item("Open in New Tab", "view.open-tab", "<Control>Return"),
                _menu_item("Open in New Window", "view.open-window", "<Control><Shift>Return"),
                _menu_item("Preview", "view.preview", "space"))
        else:
            label = "Open"
            if len(items) == 1:
                app_info = Gio.AppInfo.get_default_for_type(items[0].content_type, False)
                if app_info is not None:
                    label = f"Open With {app_info.get_display_name()}"
            open_sec = _section(_menu_item(label, "view.open", "Return"),
                                _menu_item("Open With…", "view.open-with"),
                                _menu_item("Preview", "view.preview", "space"))
        if self.search_query or self.location.get_uri_scheme() == "recent":
            open_sec.append_item(_menu_item("Open Item Location", "view.open-item-location"))
        menu.append_section(None, open_sec)
        edit = _section(_menu_item("Cut", "view.cut", "<Control>x"),
                        _menu_item("Copy", "view.copy", "<Control>c"),
                        _menu_item("Paste Into Folder", "view.paste-into") if
                        len(items) == 1 and all_dirs else None,
                        _menu_item("Duplicate", "view.duplicate", "<Control>m"))
        menu.append_section(None, edit)
        menu.append_section(None, _section(
            _menu_item("Rename…" if len(items) == 1 else f"Rename {len(items)} Items…",
                       "view.rename", "F2"),
            _menu_item("Move to Trash", "view.trash", "Delete"),
            _menu_item("Delete Permanently…", "view.delete", "<Shift>Delete")))
        extra = Gio.Menu()
        if all(is_archive(i.name, i.content_type) for i in items):
            extra.append_item(_menu_item("Extract Here", "view.extract"))
        extra.append_item(_menu_item("Compress…", "view.compress"))
        if len(items) == 1 and items[0].content_type.startswith("image/") and \
                shutil.which("noctalia") and items[0].activation_file.get_path():
            extra.append_item(_menu_item("Set as Wallpaper", "view.wallpaper"))
        if len(items) == 1 and not items[0].is_dir and items[0].file.get_path() and \
                items[0].content_type in ("application/x-shellscript", "text/x-python",
                                          "application/x-executable", "text/x-script.python",
                                          "application/x-appimage") and \
                not (items[0].info.get_attribute_uint32("unix::mode") & 0o100):
            extra.append_item(_menu_item("Make Executable", "view.make-executable"))
        menu.append_section(None, extra)
        misc = _section(_menu_item("Copy Path", "view.copy-path", "<Control><Shift>c"))
        if len(items) == 1 and all_dirs:
            misc.append_item(_menu_item("Open in Terminal", "view.terminal"))
            misc.append_item(_menu_item("Add to Bookmarks", "view.bookmark", "<Control>d"))
        menu.append_section(None, misc)
        menu.append_section(None, _section(_menu_item("Properties", "view.properties", "<Alt>Return")))
        return menu

    def _background_menu(self):
        menu = Gio.Menu()
        if is_trash(self.location):
            menu.append_section(None, _section(_menu_item("Empty Trash…", "view.empty-trash"),
                                               _menu_item("Select All", "view.select-all", "<Control>a")))
            return menu
        new = _section(_menu_item("New Folder…", "view.new-folder", "<Control><Shift>n"),
                       _menu_item("New Empty File…", "view.new-file"))
        templates = self._template_menu()
        if templates is not None:
            new.append_submenu("New Document", templates)
        menu.append_section(None, new)
        menu.append_section(None, _section(
            _menu_item("Paste", "view.paste", "<Control>v"),
            _menu_item("Select All", "view.select-all", "<Control>a")))
        sort = Gio.Menu()
        sort.append_section(None, _section(
            _menu_item("Name", "app.sort", target=GLib.Variant("s", "name")),
            _menu_item("Size", "app.sort", target=GLib.Variant("s", "size")),
            _menu_item("Type", "app.sort", target=GLib.Variant("s", "type")),
            _menu_item("Modified", "app.sort", target=GLib.Variant("s", "mtime"))))
        sort.append_section(None, _section(_menu_item("Reversed Order", "app.sort-reverse"),
                                           _menu_item("Folders First", "app.folders-first")))
        view = Gio.Menu()
        view.append_submenu("Sort By", sort)
        view.append_item(_menu_item("Show Hidden Files", "app.show-hidden", "<Control>h"))
        menu.append_section(None, view)
        misc = Gio.Menu()
        if self.location.get_path():
            misc.append_item(_menu_item("Open in Terminal", "view.terminal"))
        misc.append_item(_menu_item("Add to Bookmarks", "view.bookmark", "<Control>d"))
        misc.append_item(_menu_item("Properties", "view.properties", "<Alt>Return"))
        menu.append_section(None, misc)
        return menu

    def _template_menu(self):
        tdir = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_TEMPLATES)
        if not tdir or tdir == HOME or not os.path.isdir(tdir):
            return None
        try:
            names = sorted(n for n in os.listdir(tdir) if not n.startswith("."))
        except OSError:
            return None
        if not names:
            return None
        sub = Gio.Menu()
        for name in names[:40]:
            path = os.path.join(tdir, name)
            label = os.path.splitext(name)[0] if os.path.isfile(path) else name
            sub.append_item(_menu_item(label, "view.new-from-template",
                                       target=GLib.Variant("s", path)))
        return sub

    # ------------------------------------------------------------ activation
    def _on_activate(self, _view, pos):
        if self.selection.is_selected(pos):
            items = self.selected_items()
        else:
            items = [self.sort_model.get_item(pos)]
        self.open_items(items)

    def open_items(self, items, mode="default"):
        dirs = [i for i in items if i.is_dir]
        files = [i for i in items if not i.is_dir]
        if is_trash(self.location) and files:
            files = []  # files inside the trash can't be opened directly
        if len(dirs) == 1 and mode == "default" and not files:
            self.navigate(dirs[0].activation_file)
        else:
            for d in dirs:
                self.emit("open-location", d.activation_file, "window" if mode == "window" else "tab")
        if files:
            self.app.open_files([f.activation_file for f in files], self.get_root(),
                                {f.activation_file.get_uri(): f.content_type for f in files})

    def act_open(self):
        self.open_items(self.selected_items())

    def act_preview(self):
        selected = self.selection.get_selection()
        if selected.get_size() > 0:
            PreviewDialog(self.app, self, selected.get_nth(0)).present(self.get_root())

    def act_open_tab(self):
        self.open_items([i for i in self.selected_items() if i.is_dir], mode="tab")

    def act_open_window(self):
        self.open_items([i for i in self.selected_items() if i.is_dir], mode="window")

    def act_open_with(self):
        items = [i for i in self.selected_items() if not i.is_dir]
        if items:
            dialogs.OpenWithDialog(self.app, [i.activation_file for i in items],
                                   items[0].content_type).present(self.get_root())

    def act_open_item_location(self):
        items = self.selected_items()
        if not items:
            return
        target = items[0].activation_file
        parent = target.get_parent()
        if parent is not None:
            self.navigate(parent, select=[target])

    # ------------------------------------------------------------ clipboard
    def act_copy(self):
        files = self.selected_files()
        if files:
            self.app.clipboard_set(files, cut=False, items=[])

    def act_cut(self):
        items = self.selected_items()
        if items:
            self.app.clipboard_set([i.activation_file for i in items], cut=True, items=items)

    def act_paste(self):
        self.app.clipboard_paste(self.location, self)

    def act_paste_into(self):
        items = self.selected_items()
        if len(items) == 1 and items[0].is_dir:
            self.app.clipboard_paste(items[0].activation_file, self)

    def act_copy_path(self):
        files = self.selected_files() or [self.location]
        text = "\n".join(f.get_path() or f.get_uri() for f in files)
        self.get_clipboard().set(text)
        self.app.toast(self.get_root(), "Path copied" if len(files) == 1 else
                       f"{len(files)} paths copied")

    # ------------------------------------------------------------ file actions
    def act_rename(self):
        items = self.selected_items()
        if not items:
            return
        if len(items) > 1:
            def apply(pairs):
                op = self.app.ops.batch_rename(pairs)
                if op is not None:
                    op.select_view = weakref.ref(self)

            dialogs.BatchRenameDialog(items, apply).present(self.get_root())
            return
        item = items[0]

        def done(new_name):
            try:
                new_file = self.app.ops.rename(item.file, new_name)
            except GLib.Error as err:
                self.app.error_dialog(self.get_root(), "Could Not Rename", err.message)
                return
            self._pending_select = {new_file.get_uri()}

        dialogs.name_dialog(self.get_root(), "Rename Folder" if item.is_dir else "Rename File",
                            "Rename", item.display_name, self.location, done,
                            select_stem=not item.is_dir)

    def act_trash(self):
        files = self.selected_files()
        if not files:
            return
        if self.settings.confirm_trash:
            dialogs.confirm(self.get_root(), f"Move {len(files)} item(s) to the Trash?", "",
                            "Move to Trash", lambda: self.app.ops.trash(files))
        else:
            self.app.ops.trash(files)

    def act_delete(self):
        files = self.selected_files()
        if not files:
            return
        name = self.selected_items()[0].display_name
        heading = (f"Permanently delete “{name}”?" if len(files) == 1
                   else f"Permanently delete {len(files)} items?")
        dialogs.confirm(self.get_root(), heading,
                        "If you delete an item, it will be permanently lost.",
                        "Delete", lambda: self.app.ops.delete(files), destructive=True)

    def act_restore(self):
        items = self.selected_items()
        if items:
            self.app.ops.restore([(i.file, i.orig_path) for i in items])

    def act_empty_trash(self):
        self.app.empty_trash(self.get_root())

    def act_new_folder(self):
        def done(name):
            folder = self.location.get_child(name)
            try:
                folder.make_directory(None)
            except GLib.Error as err:
                self.app.error_dialog(self.get_root(), "Could Not Create Folder", err.message)
                return
            self.app.ops.record_created([folder], "New Folder")
            self.select_files([folder])

        dialogs.name_dialog(self.get_root(), "New Folder", "Create",
                            unique_child(self.location, "Untitled Folder").get_basename(),
                            self.location, done, select_stem=False)

    def act_new_file(self):
        def done(name):
            gfile = self.location.get_child(name)
            try:
                gfile.create(Gio.FileCreateFlags.NONE, None).close(None)
            except GLib.Error as err:
                self.app.error_dialog(self.get_root(), "Could Not Create File", err.message)
                return
            self.app.ops.record_created([gfile], "New File")
            self.select_files([gfile])

        dialogs.name_dialog(self.get_root(), "New Empty File", "Create",
                            unique_child(self.location, "Untitled").get_basename(),
                            self.location, done, select_stem=True)

    def act_new_from_template(self, path):
        src = Gio.File.new_for_path(path)
        dest = unique_child(self.location, src.get_basename())
        try:
            src.copy(dest, Gio.FileCopyFlags.NONE, None, None)
        except GLib.Error as err:
            self.app.error_dialog(self.get_root(), "Could Not Create Document", err.message)
            return
        self.app.ops.record_created([dest], "New Document")
        self.select_files([dest])

    def act_duplicate(self):
        files = self.selected_files()
        if files:
            op = self.app.ops.copy(files, self.location)
            op.select_view = weakref.ref(self)

    def act_select_all(self):
        self.selection.select_all()

    def act_invert_selection(self):
        n = self.sort_model.get_n_items()
        selected = self.selection.get_selection()
        mask = Gtk.Bitset.new_range(0, n)
        new = Gtk.Bitset.new_range(0, n)
        new.subtract(selected)
        self.selection.set_selection(new, mask)

    def act_properties(self):
        items = self.selected_items()
        if items:
            dialogs.PropertiesDialog(self.app, [i.activation_file for i in items]).present(
                self.get_root())
        else:
            dialogs.PropertiesDialog(self.app, [self.location]).present(self.get_root())

    def act_terminal(self):
        items = [i for i in self.selected_items() if i.is_dir]
        target = items[0].activation_file if items else self.location
        path = target.get_path()
        if not path:
            return
        argv = terminal_command(path, self.settings.terminal)
        if not argv:
            self.app.error_dialog(self.get_root(), "No Terminal Found",
                                  "Set $TERMINAL or install a terminal emulator.")
            return
        try:
            subprocess.Popen(argv, cwd=path, start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            self.app.error_dialog(self.get_root(), "Could Not Open Terminal", str(exc))

    def act_compress(self):
        files = self.selected_files()
        if not files:
            return
        default = files[0].get_basename() if len(files) == 1 else \
            display_name_for(self.location)

        def done(name, ext):
            dest = self.location.get_child(name + ext)
            if dest.query_exists(None):
                self.app.error_dialog(self.get_root(), "Archive Exists",
                                      f"“{dest.get_basename()}” already exists.")
                return
            self.app.ops.compress(files, dest)

        dialogs.compress_dialog(self.get_root(), default, done)

    def act_extract(self):
        files = [i.activation_file for i in self.selected_items()
                 if is_archive(i.name, i.content_type)]
        if files:
            self.app.ops.extract(files)

    def act_wallpaper(self):
        items = self.selected_items()
        if not items:
            return
        path = items[0].activation_file.get_path()
        try:
            subprocess.Popen(["noctalia", "msg", "wallpaper-set", path], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.app.toast(self.get_root(), "Wallpaper set")
        except OSError as exc:
            self.app.error_dialog(self.get_root(), "Could Not Set Wallpaper", str(exc))

    def act_make_executable(self):
        for item in self.selected_items():
            path = item.file.get_path()
            if path:
                try:
                    mode = os.stat(path).st_mode
                    os.chmod(path, mode | ((mode & 0o444) >> 2))
                except OSError as exc:
                    self.app.error_dialog(self.get_root(), "Could Not Change Permissions", str(exc))

    def act_bookmark(self):
        items = [i for i in self.selected_items() if i.is_dir]
        target = items[0].activation_file if items else self.location
        if self.app.bookmarks.add(target):
            self.app.toast(self.get_root(), f"“{display_name_for(target)}” added to bookmarks")

    # ------------------------------------------------------------ drag and drop
    def preferred_drop_action(self, drop, dest):
        if drop is None:
            return Gdk.DragAction.COPY
        actions = drop.get_actions()
        if is_trash(dest):
            return Gdk.DragAction.MOVE
        if actions == Gdk.DragAction.COPY or actions == Gdk.DragAction.MOVE:
            return actions
        # Default: move within the same filesystem, copy across filesystems.
        drag = drop.get_drag()
        if drag is not None:  # drag from inside Omafiles: compare filesystems
            content = drag.get_content()
            try:
                value = content.get_value(Gdk.FileList)
                files = value.get_files() if value else []
            except Exception:
                files = []
            if files and _same_fs(files[0], dest):
                return Gdk.DragAction.MOVE
            return Gdk.DragAction.COPY
        return Gdk.DragAction.COPY

    def handle_drop(self, value, dest, drop):
        files = value.get_files() if value is not None else []
        if not files:
            return False
        if is_trash(dest):
            self.app.ops.trash(files)
            return True
        actions = drop.get_actions() if drop is not None else Gdk.DragAction.COPY
        if actions == Gdk.DragAction.MOVE:
            move = True
        elif actions == Gdk.DragAction.COPY:
            move = False
        else:
            move = _same_fs(files[0], dest)
        op = self.app.ops.move(files, dest) if move else self.app.ops.copy(files, dest)
        if op is not None and dest.equal(self.location):
            op.select_view = weakref.ref(self)
        return True

    def _on_bg_drop_motion(self, target, _x, _y):
        if is_trash(self.location) or self.search_query:
            return 0
        return self.preferred_drop_action(target.get_current_drop(), self.location)

    def _on_bg_drop(self, target, value, _x, _y):
        if is_trash(self.location) or self.search_query:
            return False
        return self.handle_drop(value, self.location, target.get_current_drop())

    # ------------------------------------------------------------ teardown
    def _on_destroy(self, *_):
        self._stop()
        for hid in self._handlers:
            self.settings.disconnect(hid)
        self._handlers = []
        if self._theme_handler:
            self.app.theme.disconnect(self._theme_handler)
            self._theme_handler = 0

    def dispose_view(self):
        self._on_destroy()
        self.menu_popover.unparent()

    @property
    def title(self):
        if self.search_query:
            return f"Search: {self.search_query}"
        return display_name_for(self.location)

    @property
    def icon_name(self):
        return location_icon_name(self.location)


def _same_fs(src, dest):
    try:
        a = src.query_info("id::filesystem", Gio.FileQueryInfoFlags.NONE, None)
        b = dest.query_info("id::filesystem", Gio.FileQueryInfoFlags.NONE, None)
        return a.get_attribute_string("id::filesystem") == b.get_attribute_string("id::filesystem")
    except GLib.Error:
        return False


def _translate(src, dest, x, y):
    """translate_coordinates() returns (x, y) or (ok, x, y) depending on PyGObject."""
    result = src.translate_coordinates(dest, x, y)
    if result is None:
        return x, y
    return result[-2], result[-1]
