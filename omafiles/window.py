"""Main window: sidebar + tabbed folder views."""

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from omafiles import APP_ID, APP_NAME
from omafiles.folder_view import FolderView
from omafiles.pathbar import PathBar
from omafiles.sidebar import Sidebar
from omafiles.settings import GRID_ZOOM, LIST_ZOOM
from omafiles.util import HOME, is_ancestor_or_same


class OperationRow(Gtk.Box):
    def __init__(self, op):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.add_css_class("omafiles-op-row")
        self.op = op
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        self.title = Gtk.Label(xalign=0, ellipsize=3, max_width_chars=36)
        self.title.add_css_class("heading")
        self.detail = Gtk.Label(xalign=0, ellipsize=3, max_width_chars=40, lines=2, wrap=True)
        self.detail.add_css_class("caption")
        self.detail.add_css_class("dim-label")
        self.bar = Gtk.ProgressBar()
        texts.append(self.title)
        texts.append(self.bar)
        texts.append(self.detail)
        self.append(texts)
        cancel = Gtk.Button(icon_name="process-stop-symbolic", valign=Gtk.Align.CENTER,
                            tooltip_text="Cancel")
        cancel.add_css_class("flat")
        cancel.add_css_class("circular")
        cancel.connect("clicked", lambda *_: op.cancellable.cancel())
        self.append(cancel)
        self._hid = op.connect("notify", lambda *_: self.refresh())
        self.refresh()

    def refresh(self):
        self.title.set_text(self.op.title)
        self.detail.set_text(self.op.detail or "")
        if self.op.fraction < 0:
            self.bar.pulse()
        else:
            self.bar.set_fraction(self.op.fraction)

    def detach(self):
        self.op.disconnect(self._hid)


class Window(Adw.ApplicationWindow):
    __gtype_name__ = "OmafilesWindow"

    def __init__(self, app, locations=None, select=None, empty=False):
        super().__init__(application=app, title=APP_NAME)
        self.app = app
        self.settings = app.settings
        self.set_icon_name(APP_ID)
        self.add_css_class("omafiles-window")
        self.set_default_size(self.settings.window_width, self.settings.window_height)
        self.set_size_request(360, 300)
        self._search_guard = False
        self._op_rows = {}

        self.toasts = Adw.ToastOverlay()
        self.split = Adw.OverlaySplitView(min_sidebar_width=176, max_sidebar_width=232,
                                          sidebar_width_fraction=0.22)
        self.toasts.set_child(self.split)
        self.set_content(self.toasts)

        # sidebar
        side = Adw.ToolbarView(top_bar_style=Adw.ToolbarStyle.FLAT)
        side.add_css_class("sidebar-pane")
        places = Gtk.Label(label="Places", xalign=0)
        places.add_css_class("omafiles-places-title")
        side.add_top_bar(Gtk.WindowHandle(child=places))
        self.sidebar = Sidebar(app)
        self.sidebar.connect("open-location", self._on_sidebar_open)
        side.set_content(self.sidebar)
        self.split.set_sidebar(side)

        # content
        content = Adw.ToolbarView()
        content.add_css_class("content-pane")
        header = Adw.HeaderBar(show_start_title_buttons=False)
        header.add_css_class("omafiles-toolbar")
        title = Gtk.Label(label=APP_NAME)
        title.add_css_class("omafiles-window-title")
        header.set_title_widget(title)
        self.sidebar_button = Gtk.ToggleButton(icon_name="sidebar-show-symbolic",
                                               tooltip_text="Toggle Sidebar (F9)",
                                               focus_on_click=False)
        self.split.bind_property("show-sidebar", self.sidebar_button, "active",
                                 GObject.BindingFlags.BIDIRECTIONAL |
                                 GObject.BindingFlags.SYNC_CREATE)
        self.sidebar_button.connect("clicked", lambda *_: self._remember_sidebar())
        header.pack_start(self.sidebar_button)
        nav = Gtk.Box(spacing=4)
        self.back_button = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Back (Alt+←)",
                                      action_name="win.back", focus_on_click=False)
        self.forward_button = Gtk.Button(icon_name="go-next-symbolic",
                                         tooltip_text="Forward (Alt+→)",
                                         action_name="win.forward", focus_on_click=False)
        for b in (self.back_button, self.forward_button):
            b.add_css_class("flat")
            nav.append(b)
        header.pack_start(nav)

        self.pathbar = PathBar()
        self.pathbar.connect("navigate", lambda _p, f: self._navigate_current(f))
        self.pathbar.connect("open-location", lambda _p, f, m: self.open_location(f, m))
        self.pathbar.connect("search-changed", self._on_search_changed)
        self.pathbar.connect("search-stopped", lambda *_: self.stop_search())
        self.pathbar.connect("drop-files", self._on_pathbar_drop)
        menu_button = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=self._main_menu(),
                                     tooltip_text="Main Menu", primary=True, focus_on_click=False)
        header.pack_end(menu_button)
        self.view_button = Gtk.Button(action_name="win.toggle-view", focus_on_click=False)
        header.pack_end(self.view_button)
        self.search_button = Gtk.ToggleButton(icon_name="system-search-symbolic",
                                              tooltip_text="Search (Ctrl+F)", focus_on_click=False)
        self.search_button.connect("toggled", self._on_search_toggled)
        header.pack_end(self.search_button)
        new_tab = Gtk.Button(icon_name="tab-new-symbolic", action_name="win.new-tab",
                             tooltip_text="New Tab (Ctrl+T)", focus_on_click=False)
        header.pack_end(new_tab)

        self.ops_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.ops_box.set_size_request(320, -1)
        ops_popover = Gtk.Popover(child=self.ops_box)
        ops_popover.add_css_class("omafiles-ops-popover")
        self.ops_button = Gtk.MenuButton(popover=ops_popover, tooltip_text="File Operations",
                                         focus_on_click=False, visible=False)
        self.ops_button.add_css_class("omafiles-ops-button")
        self.ops_spinner = Adw.Spinner()
        self.ops_button.set_child(self.ops_spinner)
        header.pack_end(self.ops_button)
        content.add_top_bar(header)
        location_row = Gtk.Box()
        location_row.add_css_class("omafiles-location-row")
        location_row.append(self.pathbar)
        content.add_top_bar(location_row)

        self.tabview = Adw.TabView()
        self.tabbar = Adw.TabBar(view=self.tabview, autohide=True)
        content.add_top_bar(self.tabbar)
        content.set_content(self.tabview)
        self.split.set_content(content)

        self.tabview.connect("notify::selected-page", lambda *_: self._on_page_switched())
        self.tabview.connect("page-attached", self._on_page_attached)
        self.tabview.connect("page-detached", self._on_page_detached)
        self.tabview.connect("close-page", self._on_close_page)
        self.tabview.connect("create-window", self._on_create_window)
        self.tabview.connect("notify::n-pages", self._on_n_pages)

        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 640sp"))
        bp.add_setter(self.split, "collapsed", True)
        bp.add_setter(self.split, "show-sidebar", False)
        bp.add_setter(header, "show-title", False)
        self.add_breakpoint(bp)
        self.split.set_show_sidebar(self.settings.sidebar_visible)

        self._build_actions()
        self._update_view_button()
        self.settings.connect("notify::view-mode", lambda *_: self._update_view_button())

        # mouse back/forward buttons + type-to-search
        click = Gtk.GestureClick(button=0)
        click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click.connect("pressed", self._on_any_click)
        self.add_controller(click)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.tabview.add_controller(keys)

        self._ops_handlers = [
            app.ops.operations.connect("items-changed", self._on_ops_changed),
            app.ops.connect("operation-finished", self._on_op_finished),
            app.ops.connect("undo-changed", lambda *_: self._update_undo()),
        ]
        self._on_ops_changed(app.ops.operations, 0, 0, 0)
        self._update_undo()
        self.connect("close-request", self._on_close_request)

        if not empty:
            locations = locations or [Gio.File.new_for_path(HOME)]
            for i, loc in enumerate(locations):
                self.add_tab(loc, select=(i == 0), select_files=select if i == 0 else None)

    # ---------------------------------------------------------- menus & actions
    def _main_menu(self):
        menu = Gio.Menu()
        sec = Gio.Menu()
        sec.append("New Window", "app.new-window")
        sec.append("New Tab", "win.new-tab")
        menu.append_section(None, sec)
        zoom_section = Gio.Menu()
        for label, action, icon in (("Zoom Out", "win.zoom-out", "zoom-out-symbolic"),
                                    ("Reset Zoom", "win.zoom-reset", "zoom-original-symbolic"),
                                    ("Zoom In", "win.zoom-in", "zoom-in-symbolic")):
            item = Gio.MenuItem.new(label, action)
            item.set_attribute_value("verb-icon", GLib.Variant("s", icon))
            zoom_section.append_item(item)
        zoom_item = Gio.MenuItem.new_section(None, zoom_section)
        zoom_item.set_attribute_value("display-hint", GLib.Variant("s", "horizontal-buttons"))
        menu.append_item(zoom_item)
        sec = Gio.Menu()
        sec.append("Undo", "win.undo")
        menu.append_section(None, sec)
        sort = Gio.Menu()
        s1 = Gio.Menu()
        for label, key in (("Name", "name"), ("Size", "size"), ("Type", "type"),
                           ("Modified", "mtime")):
            item = Gio.MenuItem.new(label, None)
            item.set_action_and_target_value("app.sort", GLib.Variant("s", key))
            s1.append_item(item)
        sort.append_section(None, s1)
        s2 = Gio.Menu()
        s2.append("Reversed Order", "app.sort-reverse")
        s2.append("Folders First", "app.folders-first")
        sort.append_section(None, s2)
        sec = Gio.Menu()
        sec.append_submenu("Sort By", sort)
        sec.append("Show Hidden Files", "app.show-hidden")
        sec.append("Show Thumbnails", "app.thumbnails")
        sec.append("Tint Folders With Theme", "app.tint-folders")
        sec.append("Show Sidebar", "win.toggle-sidebar")
        sec.append("Confirm Before Trashing", "app.confirm-trash")
        menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append("Keyboard Shortcuts", "win.shortcuts")
        sec.append("About Omafiles", "app.about")
        menu.append_section(None, sec)
        return menu

    def _build_actions(self):
        defs = {
            "new-tab": lambda: self.add_tab(self.current_location()),
            "close-tab": self._close_current_tab,
            "back": lambda: self._with_view(lambda v: v.go_back()),
            "forward": lambda: self._with_view(lambda v: v.go_forward()),
            "up": lambda: self._with_view(lambda v: v.go_up()),
            "home": lambda: self._navigate_current(Gio.File.new_for_path(HOME)),
            "location": lambda: self.pathbar.start_editing(),
            "search": self.start_search,
            "reload": lambda: self._with_view(lambda v: v.reload()),
            "view-grid": lambda: self._set_view_mode("grid"),
            "view-list": lambda: self._set_view_mode("list"),
            "toggle-view": lambda: self._set_view_mode(
                "list" if self.settings.view_mode == "grid" else "grid"),
            "zoom-in": lambda: self._zoom(1),
            "zoom-out": lambda: self._zoom(-1),
            "zoom-reset": lambda: self._zoom(0),
            "toggle-sidebar": self._toggle_sidebar,
            "undo": self._undo,
            "context-menu": lambda: self._with_view(lambda v: v.popup_context_menu()),
            "shortcuts": self._show_shortcuts,
            "close-window": self.close,
            "trash-view": lambda: self._navigate_current(Gio.File.new_for_uri("trash:///")),
        }
        self._actions = {}
        for name, fn in defs.items():
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _a, _p, f=fn: f())
            self.add_action(action)
            self._actions[name] = action

    def _with_view(self, fn):
        view = self.current_view()
        if view is not None:
            fn(view)

    def _set_view_mode(self, mode):
        self.settings.view_mode = mode

    def _update_view_button(self):
        grid = self.settings.view_mode == "grid"
        self.view_button.set_icon_name("view-list-symbolic" if grid else "view-grid-symbolic")
        self.view_button.set_tooltip_text("List View (Ctrl+2)" if grid else "Grid View (Ctrl+1)")

    def _zoom(self, delta):
        s = self.settings
        if s.view_mode == "grid":
            s.grid_zoom = 2 if delta == 0 else max(0, min(len(GRID_ZOOM) - 1, s.grid_zoom + delta))
        else:
            s.list_zoom = 1 if delta == 0 else max(0, min(len(LIST_ZOOM) - 1, s.list_zoom + delta))

    def _toggle_sidebar(self):
        self.split.set_show_sidebar(not self.split.get_show_sidebar())
        self._remember_sidebar()

    def _remember_sidebar(self):
        # Only remember explicit choices made while the sidebar is docked;
        # auto-collapsing on narrow niri columns shouldn't stick.
        if not self.split.get_collapsed():
            self.settings.sidebar_visible = self.split.get_show_sidebar()

    def _undo(self):
        label = self.app.ops.undo()
        if label:
            self.toast(f"Undid {label.lower()}")

    def _update_undo(self):
        self._actions["undo"].set_enabled(self.app.ops.can_undo)

    def _show_shortcuts(self):
        dialog = Adw.ShortcutsDialog()
        groups = [
            ("Navigation", [
                ("Back", "<Alt>Left"), ("Forward", "<Alt>Right"), ("Parent Folder", "<Alt>Up"),
                ("Home Folder", "<Alt>Home"), ("Edit Location", "<Control>l"),
                ("Search", "<Control>f"), ("Reload", "F5"), ("Back (in view)", "BackSpace"),
            ]),
            ("Tabs & Windows", [
                ("New Tab", "<Control>t"), ("Close Tab", "<Control>w"),
                ("Next Tab", "<Control>Page_Down"), ("Previous Tab", "<Control>Page_Up"),
                ("New Window", "<Control>n"), ("Toggle Sidebar", "F9"),
            ]),
            ("Files", [
                ("Open", "Return"), ("Quick Preview", "space"),
                ("Open in New Tab", "<Control>Return"),
                ("Rename", "F2"), ("Move to Trash", "Delete"), ("Delete Permanently", "<Shift>Delete"),
                ("Copy", "<Control>c"), ("Cut", "<Control>x"), ("Paste", "<Control>v"),
                ("Duplicate", "<Control>m"), ("Select All", "<Control>a"),
                ("Invert Selection", "<Control><Shift>i"), ("New Folder", "<Control><Shift>n"),
                ("Copy Path", "<Control><Shift>c"), ("Properties", "<Alt>Return"),
                ("Bookmark Folder", "<Control>d"), ("Undo", "<Control>z"),
                ("Context Menu", "<Shift>F10"),
            ]),
            ("View", [
                ("Grid View", "<Control>1"), ("List View", "<Control>2"),
                ("Zoom In", "<Control>plus"), ("Zoom Out", "<Control>minus"),
                ("Reset Zoom", "<Control>0"), ("Show Hidden Files", "<Control>h"),
            ]),
        ]
        for title, items in groups:
            section = Adw.ShortcutsSection(title=title)
            for label, accel in items:
                section.add(Adw.ShortcutsItem(title=label, accelerator=accel))
            dialog.add(section)
        dialog.present(self)

    # ---------------------------------------------------------- tabs
    def add_tab(self, location, select=True, select_files=None):
        view = FolderView(self.app, location)
        if select_files:
            view.select_files(select_files)
        current = self.tabview.get_selected_page()
        if current is not None:
            page = self.tabview.add_page(view, current)
        else:
            page = self.tabview.append(view)
        self._sync_page(page)
        if select:
            self.tabview.set_selected_page(page)
            GLib.idle_add(lambda: view.focus_view() and False)
        return view

    def current_view(self):
        page = self.tabview.get_selected_page()
        return page.get_child() if page is not None else None

    def current_location(self):
        view = self.current_view()
        return view.location if view is not None else Gio.File.new_for_path(HOME)

    def open_location(self, gfile, mode="default", select=None):
        if mode == "tab":
            self.add_tab(gfile, select=False, select_files=select)
        elif mode == "window":
            self.app.new_window([gfile], select=select)
        else:
            view = self.current_view()
            if view is None:
                self.add_tab(gfile, select_files=select)
            else:
                view.navigate(gfile, select=select)
                view.focus_view()

    def _on_sidebar_open(self, _sidebar, gfile, mode):
        self.stop_search()
        self.open_location(gfile, mode)
        if self.split.get_collapsed():
            self.split.set_show_sidebar(False)

    def _navigate_current(self, gfile):
        self.stop_search()
        self.open_location(gfile)

    def leave_location(self, root):
        for i in range(self.tabview.get_n_pages()):
            view = self.tabview.get_nth_page(i).get_child()
            if view.location is not None and is_ancestor_or_same(root, view.location):
                view.navigate(Gio.File.new_for_path(HOME))

    def _close_current_tab(self):
        page = self.tabview.get_selected_page()
        if page is not None:
            self.tabview.close_page(page)

    def _on_page_attached(self, _tv, page, _pos):
        view = page.get_child()
        view._win_handlers = [
            view.connect("location-changed", lambda v: self._on_view_location(v)),
            view.connect("open-location", lambda _v, f, m: self.open_location(f, m)),
        ]

    def _on_page_detached(self, _tv, page, _pos):
        view = page.get_child()
        for hid in getattr(view, "_win_handlers", []):
            view.disconnect(hid)
        view._win_handlers = []

    def _on_close_page(self, tv, page):
        page.get_child().dispose_view()
        tv.close_page_finish(page, True)
        return True

    def _on_create_window(self, _tv):
        window = Window(self.app, empty=True)
        window.present()
        return window.tabview

    def _on_n_pages(self, *_):
        if self.tabview.get_n_pages() == 0:
            self.close()

    def _sync_page(self, page):
        view = page.get_child()
        page.set_title(view.title)
        page.set_tooltip(view.location.get_parse_name())
        page.set_icon(Gio.ThemedIcon.new(view.icon_name))

    def _on_view_location(self, view):
        for i in range(self.tabview.get_n_pages()):
            page = self.tabview.get_nth_page(i)
            if page.get_child() is view:
                self._sync_page(page)
        if view is self.current_view():
            self._update_header()

    def _on_page_switched(self):
        view = self.current_view()
        if view is None:
            return
        self._search_guard = True
        if view.search_query:
            self.pathbar.start_search(view.search_query)
            self.search_button.set_active(True)
        else:
            self.pathbar.stop_search()
            self.search_button.set_active(False)
        self._search_guard = False
        self._update_header()

    def _update_header(self):
        view = self.current_view()
        if view is None:
            return
        self.pathbar.set_location(view.location)
        self.sidebar.set_current(view.location)
        self._actions["back"].set_enabled(bool(view.back_stack))
        self._actions["forward"].set_enabled(bool(view.forward_stack))
        self._actions["up"].set_enabled(view.location.get_parent() is not None)
        self.set_title(f"{view.title} — Omafiles")
        if self.pathbar.searching and not view.search_query:
            self._search_guard = True
            self.pathbar.stop_search()
            self.search_button.set_active(False)
            self._search_guard = False

    # ---------------------------------------------------------- search
    def start_search(self, text=None):
        self._search_guard = True
        self.search_button.set_active(True)
        self._search_guard = False
        self.pathbar.start_search(text)

    def stop_search(self):
        self._search_guard = True
        self.search_button.set_active(False)
        self.pathbar.stop_search()
        self._search_guard = False
        view = self.current_view()
        if view is not None:
            view.set_search("")
            view.focus_view()
            self._update_header()

    def _on_search_toggled(self, button):
        if self._search_guard:
            return
        if button.get_active():
            self.start_search()
        else:
            self.stop_search()

    def _on_search_changed(self, _pb, text):
        if self._search_guard:
            return
        view = self.current_view()
        if view is not None:
            view.set_search(text)
            self.set_title(f"{view.title} — Omafiles")

    def _on_key(self, _ctrl, keyval, _code, state):
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK |
                    Gdk.ModifierType.SUPER_MASK):
            return False
        if keyval in (Gdk.KEY_Menu,) or (keyval == Gdk.KEY_F10 and state & Gdk.ModifierType.SHIFT_MASK):
            self._with_view(lambda v: v.popup_context_menu())
            return True
        if keyval == Gdk.KEY_Escape:
            view = self.current_view()
            if view is not None and view.search_query:
                self.stop_search()
                return True
            if view is not None:
                view.selection.unselect_all()
            return False
        focus = self.get_focus()
        if isinstance(focus, (Gtk.Text, Gtk.Editable)):
            return False
        ch = Gdk.keyval_to_unicode(keyval)
        if ch and chr(ch).isprintable() and not chr(ch).isspace():
            self.start_search(chr(ch))
            return True
        return False

    def _on_any_click(self, gesture, _n, _x, _y):
        button = gesture.get_current_button()
        if button == 8:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self._with_view(lambda v: v.go_back())
        elif button == 9:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self._with_view(lambda v: v.go_forward())

    def _on_pathbar_drop(self, _pb, value, dest, drop):
        view = self.current_view()
        return view.handle_drop(value, dest, drop) if view is not None else False

    # ---------------------------------------------------------- operations
    def _on_ops_changed(self, store, _pos, _removed, _added):
        live = set()
        for i in range(store.get_n_items()):
            op = store.get_item(i)
            live.add(op)
            if op not in self._op_rows:
                row = OperationRow(op)
                self._op_rows[op] = row
                self.ops_box.append(row)
        for op in list(self._op_rows):
            if op not in live:
                row = self._op_rows.pop(op)
                row.detach()
                self.ops_box.remove(row)
        busy = bool(live)
        if busy and not self.ops_button.get_visible():
            self.ops_button.set_visible(True)
            GLib.timeout_add(120, self._pulse_ops)
        if not busy:
            self.ops_button.set_visible(False)
            self.ops_button.popdown()

    def _pulse_ops(self):
        if not self._op_rows:
            return GLib.SOURCE_REMOVE
        for row in self._op_rows.values():
            if row.op.fraction < 0:
                row.bar.pulse()
        return GLib.SOURCE_CONTINUE

    def _on_op_finished(self, _mgr, op):
        target = getattr(op, "select_view", None)
        view = target() if target else None
        if view is not None and op.result_files and not op.cancellable.is_cancelled():
            here = [f for f in op.result_files
                    if f.get_parent() is not None and view.location is not None
                    and f.get_parent().equal(view.location)]
            if here:
                view.select_files(here)
        if not self.is_active() or not op.summary:
            return
        toast = Adw.Toast(title=GLib.markup_escape_text(op.summary), timeout=4)
        if op.undo and self.app.ops.undo_stack and self.app.ops.undo_stack[-1] is op.undo:
            toast.set_button_label("Undo")
            toast.set_action_name("win.undo")
        self.toasts.add_toast(toast)

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=3))

    # ---------------------------------------------------------- lifecycle
    def _on_close_request(self, *_):
        if not self.is_maximized() and not self.is_fullscreen():
            w, h = self.get_default_size()
            if w > 0 and h > 0:
                self.settings.window_width = w
                self.settings.window_height = h
        for i in range(self.tabview.get_n_pages()):
            self.tabview.get_nth_page(i).get_child().dispose_view()
        for hid in self._ops_handlers[:1]:
            self.app.ops.operations.disconnect(hid)
        for hid in self._ops_handlers[1:]:
            self.app.ops.disconnect(hid)
        self._ops_handlers = []
        self.sidebar.shutdown()
        self.settings.flush()
        return False
