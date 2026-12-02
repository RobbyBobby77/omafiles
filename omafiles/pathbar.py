"""Path bar: breadcrumbs, an editable location entry, and the search field."""

import os

from gi.repository import Gdk, Gio, GLib, GObject, Gtk

from omafiles.util import HOME, display_name_for, location_icon_name, parse_location


def _chain(gfile):
    """Breadcrumb chain from the root of `gfile` down to it."""
    chain = []
    path = gfile.get_path()
    if path is not None and gfile.get_uri_scheme() == "file":
        if path == HOME or path.startswith(HOME + os.sep):
            node = gfile
            home = Gio.File.new_for_path(HOME)
            while node is not None and not node.equal(home):
                chain.append(node)
                node = node.get_parent()
            chain.append(home)
            return list(reversed(chain))
    node = gfile
    while node is not None:
        chain.append(node)
        node = node.get_parent()
    return list(reversed(chain))


def _crumb_label(gfile, is_root):
    if is_root:
        uri = gfile.get_uri()
        scheme = gfile.get_uri_scheme()
        if scheme in ("file", "trash", "recent", "network"):
            return display_name_for(gfile)
        host = uri.split("://", 1)[-1].split("/", 1)[0]
        return host or display_name_for(gfile)
    return gfile.get_basename() if gfile.get_uri_scheme() == "file" else display_name_for(gfile)


class CrumbBox(Gtk.Widget):
    """Lays crumbs out left-to-right, but anchors the current folder to the right
    edge: leading ancestors that don't fit are hidden instead of squashed."""

    __gtype_name__ = "OmafilesCrumbBox"

    def __init__(self):
        super().__init__(hexpand=True, valign=Gtk.Align.CENTER)
        self.set_overflow(Gtk.Overflow.HIDDEN)
        self._children = []

    def add(self, widget):
        widget.set_parent(self)
        self._children.append(widget)
        self.queue_resize()

    def clear(self):
        for widget in self._children:
            widget.unparent()
        self._children = []
        self.queue_resize()

    def do_dispose(self):
        self.clear()
        Gtk.Widget.do_dispose(self)

    def do_measure(self, orientation, for_size):
        kids = self._children
        if not kids:
            return 0, 0, -1, -1
        sizes = [k.measure(orientation, -1) for k in kids]
        if orientation == Gtk.Orientation.HORIZONTAL:
            return sizes[-1][0], sum(s[1] for s in sizes), -1, -1
        return max(s[0] for s in sizes), max(s[1] for s in sizes), -1, -1

    def do_size_allocate(self, width, height, _baseline):
        kids = self._children
        if not kids:
            return
        sizes = [k.measure(Gtk.Orientation.HORIZONTAL, -1) for k in kids]
        first = len(kids) - 1
        used = sizes[-1][1]
        while first > 0 and used + sizes[first - 1][1] <= width:
            first -= 1
            used += sizes[first][1]
        x = 0
        for i, kid in enumerate(kids):
            if i < first:
                kid.set_child_visible(False)
                continue
            kid.set_child_visible(True)
            w = sizes[i][1]
            if i == len(kids) - 1:
                w = max(sizes[i][0], min(w, width - x))
            rect = Gdk.Rectangle()
            rect.x, rect.y, rect.width, rect.height = x, 0, w, height
            kid.size_allocate(rect, -1)
            x += w


class PathBar(Gtk.Stack):
    __gtype_name__ = "OmafilesPathBar"
    __gsignals__ = {
        "navigate": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "open-location": (GObject.SignalFlags.RUN_FIRST, None, (object, str)),
        "search-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "search-stopped": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "drop-files": (GObject.SignalFlags.RUN_FIRST, bool, (object, object, object)),
    }

    def __init__(self):
        super().__init__(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=100,
                         hexpand=True, hhomogeneous=False)
        self.location = None
        self._crumb_dirs = []

        # crumbs
        self.crumb_box = CrumbBox()
        crumbs = Gtk.Box(hexpand=True)
        crumbs.add_css_class("omafiles-pathbar")
        crumbs.append(self.crumb_box)
        edit = Gtk.Button(icon_name="document-edit-symbolic", tooltip_text="Edit Location (Ctrl+L)",
                          valign=Gtk.Align.CENTER, focus_on_click=False)
        edit.add_css_class("flat")
        edit.add_css_class("circular")
        edit.connect("clicked", lambda *_: self.start_editing())
        crumbs.append(edit)
        click = Gtk.GestureClick()
        click.connect("released", self._on_bar_click)
        crumbs.add_controller(click)
        self.add_named(crumbs, "crumbs")

        # location entry
        self.entry = Gtk.Entry(hexpand=True, placeholder_text="Type a path or a URI like sftp://host/")
        self.entry.set_icon_from_icon_name(Gtk.EntryIconPosition.PRIMARY, "folder-symbolic")
        self.entry.connect("activate", self._on_entry_activate)
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_entry_key)
        self.entry.add_controller(keys)
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", lambda *_: GLib.timeout_add(150, self._maybe_stop_editing))
        self.entry.add_controller(focus)
        entry_box = Gtk.Box(hexpand=True)
        entry_box.add_css_class("omafiles-pathbar")
        entry_box.append(self.entry)
        self.add_named(entry_box, "entry")

        # search
        self.search = Gtk.SearchEntry(hexpand=True, placeholder_text="Search files in this folder")
        self.search.add_css_class("omafiles-search")
        self.search.set_search_delay(220)
        self.search.connect("search-changed", lambda e: self.emit("search-changed", e.get_text()))
        self.search.connect("stop-search", lambda *_: self.emit("search-stopped"))
        self.add_named(self.search, "search")
        self.set_visible_child_name("crumbs")

    # ---------------------------------------------------------- crumbs
    def set_location(self, gfile):
        self.location = gfile
        self.crumb_box.clear()
        chain = _chain(gfile)
        for i, node in enumerate(chain):
            unit = Gtk.Box(valign=Gtk.Align.CENTER)
            if i > 0:
                sep = Gtk.Image(icon_name="go-next-symbolic", pixel_size=12)
                sep.add_css_class("crumb-sep")
                unit.append(sep)
            unit.append(self._make_crumb(node, i == 0, i == len(chain) - 1))
            self.crumb_box.add(unit)
        if self.get_visible_child_name() == "entry":
            self.entry.set_text(self._location_text(gfile))

    def _make_crumb(self, node, is_root, is_current):
        button = Gtk.Button(focus_on_click=False, valign=Gtk.Align.CENTER)
        button.add_css_class("flat")
        button.add_css_class("crumb")
        if is_current:
            button.add_css_class("current")
        box = Gtk.Box(spacing=6)
        if is_root:
            box.append(Gtk.Image(icon_name=location_icon_name(node)))
        label = Gtk.Label(label=_crumb_label(node, is_root), ellipsize=2, max_width_chars=28)
        box.append(label)
        button.set_child(box)
        button.set_tooltip_text(node.get_parse_name())
        button.connect("clicked", lambda *_: self.emit("navigate", node))
        middle = Gtk.GestureClick(button=2)
        middle.connect("released", lambda *_: self.emit("open-location", node, "tab"))
        button.add_controller(middle)

        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
        drop.connect("enter", lambda *_: (button.add_css_class("drop-hover"), Gdk.DragAction.MOVE)[1])
        drop.connect("leave", lambda *_: button.remove_css_class("drop-hover"))
        drop.connect("drop", lambda t, v, *_: (button.remove_css_class("drop-hover"),
                                              self.emit("drop-files", v, node,
                                                        t.get_current_drop()))[1])
        button.add_controller(drop)
        return button

    def _on_bar_click(self, gesture, _n, x, y):
        widget = gesture.get_widget().pick(x, y, Gtk.PickFlags.DEFAULT)
        while widget is not None and widget is not gesture.get_widget():
            if isinstance(widget, Gtk.Button):
                return
            widget = widget.get_parent()
        self.start_editing()

    # ---------------------------------------------------------- entry
    @staticmethod
    def _location_text(gfile):
        path = gfile.get_path()
        if path is not None and gfile.get_uri_scheme() == "file":
            if path == HOME:
                return "~/"
            if path.startswith(HOME + "/"):
                return "~" + path[len(HOME):] + "/"
            return path if path.endswith("/") else path + "/"
        return gfile.get_uri()

    def start_editing(self, text=None):
        self.entry.set_text(text if text is not None else self._location_text(self.location))
        self.set_visible_child_name("entry")
        self.entry.grab_focus()
        self.entry.set_position(-1)

    def stop_editing(self):
        if self.get_visible_child_name() == "entry":
            self.set_visible_child_name("crumbs")

    def _maybe_stop_editing(self):
        if self.get_visible_child_name() == "entry" and not self.entry.has_focus() and \
                not (self.entry.get_focus_child() or self.entry.get_delegate().has_focus()):
            self.stop_editing()
        return GLib.SOURCE_REMOVE

    def _on_entry_activate(self, entry):
        gfile = parse_location(entry.get_text(), self.location)
        self.stop_editing()
        if gfile is not None:
            self.emit("navigate", gfile)

    def _on_entry_key(self, _ctrl, keyval, _code, state):
        if keyval == Gdk.KEY_Escape:
            self.stop_editing()
            self.emit("search-stopped")
            return True
        if keyval == Gdk.KEY_Tab and not state & Gdk.ModifierType.SHIFT_MASK:
            self._complete()
            return True
        return False

    def _complete(self):
        text = self.entry.get_text()
        expanded = os.path.expanduser(text)
        if "://" in text:
            return
        if not os.path.isabs(expanded) and self.location and self.location.get_path():
            expanded = os.path.join(self.location.get_path(), expanded)
        directory, prefix = os.path.split(expanded)
        try:
            names = [n for n in os.listdir(directory or "/")
                     if n.startswith(prefix) and os.path.isdir(os.path.join(directory, n))
                     and (prefix.startswith(".") or not n.startswith("."))]
        except OSError:
            return
        if not names:
            self.entry.error_bell()
            return
        common = os.path.commonprefix(names)
        addition = common[len(prefix):]
        if len(names) == 1:
            addition += "/"
        if addition:
            self.entry.set_text(text + addition)
            self.entry.set_position(-1)
        else:
            self.entry.error_bell()

    # ---------------------------------------------------------- search
    def start_search(self, text=None):
        self.set_visible_child_name("search")
        if text is not None:
            self.search.set_text(text)
        self.search.grab_focus()
        self.search.set_position(-1)

    def stop_search(self):
        if self.get_visible_child_name() == "search":
            self.search.set_text("")
            self.set_visible_child_name("crumbs")

    @property
    def searching(self):
        return self.get_visible_child_name() == "search"
