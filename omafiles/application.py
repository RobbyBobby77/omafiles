"""Omafiles application: windows, D-Bus FileManager1, clipboard and launching."""

import datetime
import os
import sys
import time
import weakref

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk  # noqa: E402

from omafiles import APP_ID, APP_NAME, VERSION  # noqa: E402
from omafiles.fileops import OperationManager  # noqa: E402
from omafiles.settings import Settings  # noqa: E402
from omafiles.sidebar import Bookmarks  # noqa: E402

FM1_XML = """
<node>
  <interface name="org.freedesktop.FileManager1">
    <method name="ShowFolders">
      <arg type="as" name="URIs" direction="in"/>
      <arg type="s" name="StartupId" direction="in"/>
    </method>
    <method name="ShowItems">
      <arg type="as" name="URIs" direction="in"/>
      <arg type="s" name="StartupId" direction="in"/>
    </method>
    <method name="ShowItemProperties">
      <arg type="as" name="URIs" direction="in"/>
      <arg type="s" name="StartupId" direction="in"/>
    </method>
  </interface>
</node>
"""

GNOME_COPIED = "x-special/gnome-copied-files"
KDE_CUT = "application/x-kde-cutselection"


class OmafilesApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID,
                         flags=Gio.ApplicationFlags.HANDLES_OPEN)
        GLib.set_application_name(APP_NAME)
        self._fm_reg = 0
        self._fm_owner = 0
        self._cut_items = []
        self.settings = None

    # ---------------------------------------------------------- lifecycle
    def do_startup(self):
        Adw.Application.do_startup(self)
        Gtk.Window.set_default_icon_name(APP_ID)
        from omafiles.theme import ThemeManager
        from omafiles.thumbnails import Thumbnailer
        self.settings = Settings()
        self.theme = ThemeManager()
        self.bookmarks = Bookmarks()
        self.ops = OperationManager(self)
        self.ops.connect("operation-finished", self._on_op_finished)
        self.thumbnailer = Thumbnailer()
        from omafiles.folder_icons import FolderIcons
        self.folder_icons = FolderIcons(self.theme)
        self.clipboard = Gdk.Display.get_default().get_clipboard()
        self.clipboard.connect("changed", self._on_clipboard_changed)
        self._build_actions()

    def do_activate(self):
        self.new_window()

    def do_open(self, files, _n_files, _hint):
        folders, select = [], []
        for f in files:
            ftype = f.query_file_type(Gio.FileQueryInfoFlags.NONE, None)
            if ftype == Gio.FileType.DIRECTORY or (not f.is_native() and
                                                   ftype == Gio.FileType.UNKNOWN):
                folders.append(f)
            elif f.get_parent() is not None:
                parent = f.get_parent()
                if not any(parent.equal(x) for x in folders):
                    folders.append(parent)
                select.append(f)
        self.new_window(folders or None, select=select or None)

    def do_dbus_register(self, connection, object_path):
        if not Adw.Application.do_dbus_register(self, connection, object_path):
            return False
        if os.environ.get("OMAFILES_NO_FM1"):
            return True
        try:
            node = Gio.DBusNodeInfo.new_for_xml(FM1_XML)
            self._fm_reg = connection.register_object(
                "/org/freedesktop/FileManager1", node.interfaces[0], self._on_fm_call, None, None)
            self._fm_owner = Gio.bus_own_name_on_connection(
                connection, "org.freedesktop.FileManager1",
                Gio.BusNameOwnerFlags.REPLACE | Gio.BusNameOwnerFlags.ALLOW_REPLACEMENT, None, None)
        except GLib.Error as err:
            print(f"omafiles: FileManager1 unavailable: {err.message}", file=sys.stderr)
        return True

    def do_dbus_unregister(self, connection, object_path):
        if self._fm_reg:
            connection.unregister_object(self._fm_reg)
            self._fm_reg = 0
        if self._fm_owner:
            Gio.bus_unown_name(self._fm_owner)
            self._fm_owner = 0
        Adw.Application.do_dbus_unregister(self, connection, object_path)

    def do_shutdown(self):
        if self.settings is not None:
            self.settings.flush()
        Adw.Application.do_shutdown(self)

    # ---------------------------------------------------------- D-Bus
    def _on_fm_call(self, _conn, _sender, _path, _iface, method, params, invocation):
        uris, startup_id = params.unpack()
        files = [Gio.File.new_for_uri(u) if "://" in u or u.startswith("trash:")
                 else Gio.File.new_for_path(u) for u in uris]
        if method == "ShowFolders":
            self.new_window(files or None, startup_id=startup_id)
        elif method == "ShowItems":
            parents, select = [], []
            for f in files:
                parent = f.get_parent() or f
                if not any(parent.equal(p) for p in parents):
                    parents.append(parent)
                select.append(f)
            self.new_window(parents or None, select=select, startup_id=startup_id)
        elif method == "ShowItemProperties":
            from omafiles.dialogs import PropertiesDialog
            parent = files[0].get_parent() if files else None
            window = self.new_window([parent] if parent else None, select=files,
                                     startup_id=startup_id)
            if files:
                PropertiesDialog(self, files).present(window)
        invocation.return_value(None)

    # ---------------------------------------------------------- windows
    def new_window(self, locations=None, select=None, startup_id=None):
        from omafiles.window import Window
        window = Window(self, locations, select=select)
        if startup_id:
            window.set_startup_id(startup_id)
        window.present()
        return window

    def open_location(self, gfile, select=None):
        window = self.get_active_window()
        if window is None or not hasattr(window, "open_location"):
            self.new_window([gfile], select=select)
        else:
            window.open_location(gfile, select=select)

    # ---------------------------------------------------------- actions
    def _build_actions(self):
        for name, fn in (("new-window", lambda: self.new_window()),
                         ("about", self._show_about),
                         ("quit", self.quit)):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _a, _p, f=fn: f())
            self.add_action(action)
        for name, prop in (("show-hidden", "show-hidden"), ("sort", "sort-key"),
                           ("sort-reverse", "sort-reverse"), ("folders-first", "folders-first"),
                           ("thumbnails", "thumbnails"), ("confirm-trash", "confirm-trash"),
                           ("tint-folders", "tint-folders")):
            self.add_action(Gio.PropertyAction.new(name, self.settings, prop))

        accels = {
            "app.new-window": ["<Control>n"],
            "app.show-hidden": ["<Control>h"],
            "app.quit": ["<Control>q"],
            "win.new-tab": ["<Control>t"],
            "win.close-tab": ["<Control>w"],
            "win.back": ["<Alt>Left", "<Alt>KP_Left"],
            "win.forward": ["<Alt>Right", "<Alt>KP_Right"],
            "win.up": ["<Alt>Up", "<Alt>KP_Up"],
            "win.home": ["<Alt>Home"],
            "win.location": ["<Control>l"],
            "win.search": ["<Control>f"],
            "win.reload": ["F5", "<Control>r"],
            "win.view-grid": ["<Control>1"],
            "win.view-list": ["<Control>2"],
            "win.zoom-in": ["<Control>plus", "<Control>equal", "<Control>KP_Add"],
            "win.zoom-out": ["<Control>minus", "<Control>KP_Subtract"],
            "win.zoom-reset": ["<Control>0", "<Control>KP_0"],
            "win.toggle-sidebar": ["F9"],
            "win.shortcuts": ["<Control>question", "<Control>F1"],
        }
        for action, keys in accels.items():
            self.set_accels_for_action(action, keys)

    def _show_about(self):
        about = Adw.AboutDialog(
            application_name=APP_NAME,
            application_icon=APP_ID,
            version=VERSION,
            comments="A keyboard-friendly file manager with live Omarchy and Noctalia themes.",
            license_type=Gtk.License.MIT_X11,
            developer_name="Omafiles contributors",
        )
        about.present(self.get_active_window())

    # ---------------------------------------------------------- helpers
    def toast(self, window, text):
        if window is not None and hasattr(window, "toast"):
            window.toast(text)

    def error_dialog(self, parent, heading, body):
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("ok", "OK")
        dialog.present(parent or self.get_active_window())

    def empty_trash(self, parent):
        from omafiles.dialogs import confirm
        confirm(parent, "Empty all items from Trash?",
                "All items in the Trash will be permanently deleted.", "Empty Trash",
                self.ops.empty_trash, destructive=True)

    def _on_op_finished(self, _ops, op):
        if op.summary and time.monotonic() - op.started > 4 and not any(
                w.is_active() for w in self.get_windows()):
            note = Gio.Notification.new(op.summary)
            note.set_body(op.title)
            note.set_icon(Gio.ThemedIcon.new(APP_ID))
            self.send_notification(None, note)

    # ---------------------------------------------------------- launching
    def _launch_context(self, parent=None):
        display = parent.get_display() if parent is not None else Gdk.Display.get_default()
        return display.get_app_launch_context()

    def open_files(self, files, parent=None, content_types=None):
        groups = {}
        missing = []
        for f in files:
            ctype = (content_types or {}).get(f.get_uri())
            if not ctype:
                try:
                    ctype = f.query_info("standard::content-type", 0, None).get_content_type()
                except GLib.Error:
                    ctype = "application/octet-stream"
            app_info = Gio.AppInfo.get_default_for_type(ctype, not f.is_native())
            if app_info is None:
                missing.append((f, ctype))
                continue
            groups.setdefault(app_info.get_id(), (app_info, []))[1].append(f)
        for app_info, fs in groups.values():
            self.launch_with(app_info, fs, parent)
        if missing:
            from omafiles.dialogs import OpenWithDialog
            OpenWithDialog(self, [m[0] for m in missing], missing[0][1]).present(
                parent or self.get_active_window())

    def launch_with(self, app_info, files, parent=None):
        ctx = self._launch_context(parent)
        try:
            if app_info.supports_uris() and not all(f.is_native() for f in files):
                app_info.launch_uris([f.get_uri() for f in files], ctx)
            else:
                app_info.launch(files, ctx)  # GIO spawns one process per file for %f apps
        except GLib.Error as err:
            self.error_dialog(parent, f"Could not open with {app_info.get_display_name()}",
                              err.message)
            return
        recent = Gtk.RecentManager.get_default()
        for f in files:
            if f.is_native():
                recent.add_item(f.get_uri())

    # ---------------------------------------------------------- clipboard
    def _mark_cut(self, items):
        for item in self._cut_items:
            item.cut = False
        self._cut_items = list(items)
        for item in self._cut_items:
            item.cut = True

    def _on_clipboard_changed(self, clipboard):
        if not clipboard.is_local():
            self._mark_cut([])

    def clipboard_set(self, files, cut, items):
        uris = [f.get_uri() for f in files]
        gnome = ("cut" if cut else "copy") + "\n" + "\n".join(uris)
        uri_list = "\r\n".join(uris) + "\r\n"
        text = "\n".join(f.get_path() or f.get_uri() for f in files)
        providers = [
            Gdk.ContentProvider.new_for_bytes(GNOME_COPIED, GLib.Bytes.new(gnome.encode())),
            Gdk.ContentProvider.new_for_bytes("text/uri-list", GLib.Bytes.new(uri_list.encode())),
            Gdk.ContentProvider.new_for_bytes(KDE_CUT, GLib.Bytes.new(b"1" if cut else b"0")),
            Gdk.ContentProvider.new_for_bytes("text/plain;charset=utf-8",
                                              GLib.Bytes.new(text.encode())),
            Gdk.ContentProvider.new_for_bytes("text/plain", GLib.Bytes.new(text.encode())),
        ]
        self.clipboard.set_content(Gdk.ContentProvider.new_union(providers))
        self._mark_cut(items if cut else [])

    def clipboard_paste(self, dest, view):
        formats = self.clipboard.get_formats()
        window = view.get_root()
        if formats.contain_mime_type(GNOME_COPIED) or formats.contain_mime_type("text/uri-list"):
            mimes = [GNOME_COPIED, "text/uri-list"]
            self.clipboard.read_async(mimes, GLib.PRIORITY_DEFAULT, None,
                                      self._on_clip_read, (dest, view))
        elif formats.contain_gtype(Gdk.Texture) or any(
                formats.contain_mime_type(m) for m in ("image/png", "image/jpeg")):
            self.clipboard.read_texture_async(None, self._on_clip_texture, (dest, view))
        elif formats.contain_gtype(GObject.TYPE_STRING) or formats.contain_mime_type("text/plain"):
            self.clipboard.read_text_async(None, self._on_clip_text, (dest, view))
        else:
            self.toast(window, "Nothing to paste")

    def _on_clip_read(self, clipboard, result, data):
        dest, view = data
        try:
            stream, mime = clipboard.read_finish(result)
        except GLib.Error as err:
            self.error_dialog(view.get_root(), "Could Not Paste", err.message)
            return
        out = Gio.MemoryOutputStream.new_resizable()

        def spliced(o, res):
            try:
                o.splice_finish(res)
            except GLib.Error as err:
                self.error_dialog(view.get_root(), "Could Not Paste", err.message)
                return
            text = o.steal_as_bytes().get_data().decode("utf-8", "replace")
            self._paste_uris(text, mime, dest, view)

        out.splice_async(stream, Gio.OutputStreamSpliceFlags.CLOSE_SOURCE |
                         Gio.OutputStreamSpliceFlags.CLOSE_TARGET, GLib.PRIORITY_DEFAULT, None,
                         spliced)

    def _paste_uris(self, text, mime, dest, view):
        cut = False
        lines = [line.strip() for line in text.replace("\r", "").split("\n")]
        if mime == GNOME_COPIED and lines:
            cut = lines[0] == "cut"
            lines = lines[1:]
        uris = [line for line in lines if line and not line.startswith("#")]
        files = [Gio.File.new_for_uri(u) for u in uris]
        if not files:
            self.toast(view.get_root(), "Nothing to paste")
            return
        if cut:
            op = self.ops.move(files, dest)
            self.clipboard.set_content(None)
            self._mark_cut([])
        else:
            op = self.ops.copy(files, dest)
        if op is not None:
            op.select_view = weakref.ref(view)

    def _on_clip_texture(self, clipboard, result, data):
        dest, view = data
        try:
            texture = clipboard.read_texture_finish(result)
        except GLib.Error as err:
            self.error_dialog(view.get_root(), "Could Not Paste Image", err.message)
            return
        if texture is None:
            return
        from omafiles.util import unique_child
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H-%M-%S")
        target = unique_child(dest, f"Pasted image {stamp}.png")
        try:
            data_bytes = texture.save_to_png_bytes()
            target.replace_contents(data_bytes.get_data(), None, False,
                                    Gio.FileCreateFlags.NONE, None)
        except GLib.Error as err:
            self.error_dialog(view.get_root(), "Could Not Paste Image", err.message)
            return
        self.ops.record_created([target], "Paste")
        view.select_files([target])

    def _on_clip_text(self, clipboard, result, data):
        dest, view = data
        try:
            text = clipboard.read_text_finish(result)
        except GLib.Error:
            return
        if not text:
            return
        lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
        paths = [os.path.expanduser(ln) for ln in lines]
        if lines and all(os.path.isabs(p) and os.path.exists(p) for p in paths):
            op = self.ops.copy([Gio.File.new_for_path(p) for p in paths], dest)
            if op is not None:
                op.select_view = weakref.ref(view)
            return
        from omafiles.util import unique_child
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H-%M-%S")
        target = unique_child(dest, f"Pasted text {stamp}.txt")
        try:
            target.replace_contents(text.encode(), None, False, Gio.FileCreateFlags.NONE, None)
        except GLib.Error as err:
            self.error_dialog(view.get_root(), "Could Not Paste Text", err.message)
            return
        self.ops.record_created([target], "Paste")
        view.select_files([target])


def main(argv):
    app = OmafilesApp()
    return app.run(argv)
