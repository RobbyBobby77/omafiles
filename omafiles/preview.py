"""Quick preview (Space): images, text, PDFs, media, archives and folders.

The preview is an in-window Adw.Dialog rather than a separate toplevel, so it
never becomes an extra niri column and adapts to narrow windows on its own.
Everything heavy is loaded on a worker thread; a generation counter drops
results that arrive after the user has already moved to another file.
"""

import os
import subprocess
import threading
import weakref

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango  # noqa: E402

from omafiles.folder_icons import is_plain_dir  # noqa: E402
from omafiles.util import format_full_date, is_archive  # noqa: E402

try:
    gi.require_version("Poppler", "0.18")
    gi.require_foreign("cairo")
    import cairo
    from gi.repository import Poppler
except (ValueError, ImportError):
    Poppler = None

# Full decodes are fast; only shrink images big enough to strain GPU texture limits.
MAX_IMAGE_EDGE = 8192
MEDIA_TIMEOUT_MS = 4500
MAX_TEXT_BYTES = 400 * 1024
MAX_PDF_PAGES = 12
PDF_RENDER_WIDTH = 1400
MAX_ARCHIVE_LINES = 2000

TEXT_TYPES = {
    "application/json", "application/xml", "application/x-shellscript", "application/javascript",
    "application/toml", "application/yaml", "application/x-yaml", "application/x-desktop",
    "application/x-php", "application/sql", "application/x-perl", "application/x-ruby",
    "application/x-subrip", "application/x-zerosize", "application/x-kdl", "application/x-wine-extension-ini",
    "application/x-gnome-saved-search", "application/xhtml+xml", "application/x-m4",
}


def _is_text_type(ctype):
    return bool(ctype) and (ctype in TEXT_TYPES or ctype.startswith("text/")
                            or Gio.content_type_is_a(ctype, "text/plain"))


def _media_hint():
    """Explain missing playback support, if we can tell why."""
    try:
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst
        Gst.init(None)
        if Gst.ElementFactory.find("qtdemux") is None:
            return ("Playing media here needs the GStreamer “good” plugins.\n"
                    "Install gst-plugins-good, then reopen Omafiles.")
    except (ValueError, ImportError, GLib.Error):
        pass
    return "This file can’t be played in the preview."


class PreviewDialog(Adw.Dialog):
    __gtype_name__ = "OmafilesPreviewDialog"

    def __init__(self, app, view, position):
        super().__init__(content_width=960, content_height=720)
        self.app = app
        self.view_ref = weakref.ref(view)
        self.position = position
        self.item = None
        self._gen = 0
        self._cancellable = None
        self._stream = None
        self._stream_handler = 0
        self._shown_gen = -1
        self.add_css_class("omafiles-preview")

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.title = Adw.WindowTitle()
        header.set_title_widget(self.title)
        nav = Gtk.Box()
        nav.add_css_class("linked")
        self.prev_button = Gtk.Button(icon_name="go-previous-symbolic",
                                      tooltip_text="Previous (←)", focus_on_click=False)
        self.next_button = Gtk.Button(icon_name="go-next-symbolic",
                                      tooltip_text="Next (→)", focus_on_click=False)
        self.prev_button.connect("clicked", lambda *_: self.step(-1))
        self.next_button.connect("clicked", lambda *_: self.step(1))
        nav.append(self.prev_button)
        nav.append(self.next_button)
        header.pack_start(nav)
        self.open_button = Gtk.Button(label="Open", tooltip_text="Open (Enter)",
                                      focus_on_click=False)
        self.open_button.add_css_class("suggested-action")
        self.open_button.connect("clicked", lambda *_: self.open_current())
        header.pack_end(self.open_button)
        toolbar.add_top_bar(header)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                               transition_duration=90, vexpand=True, hexpand=True)
        toolbar.set_content(self.stack)
        self.set_child(toolbar)

        # loading
        spinner = Adw.Spinner(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        spinner.set_size_request(36, 36)
        self.stack.add_named(spinner, "loading")

        # image
        # Centered: small images stay at their real size instead of being blown up.
        self.picture = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.CONTAIN,
                                   halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.picture.add_css_class("omafiles-preview-image")
        self.stack.add_named(self.picture, "image")

        # text / archive listing
        self.textview = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                                     wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=16,
                                     bottom_margin=16, left_margin=20, right_margin=20)
        self.textview.add_css_class("omafiles-preview-text")
        self.stack.add_named(Gtk.ScrolledWindow(child=self.textview), "text")

        # pdf pages
        self.pages = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, margin_top=16,
                             margin_bottom=16, margin_start=16, margin_end=16)
        clamp = Adw.Clamp(maximum_size=900, child=self.pages)
        pdf_scroll = Gtk.ScrolledWindow(child=clamp, hscrollbar_policy=Gtk.PolicyType.NEVER)
        # Pages may shrink, so without this the viewport squeezes them all into view.
        pdf_scroll.get_child().set_vscroll_policy(Gtk.ScrollablePolicy.NATURAL)
        self.stack.add_named(pdf_scroll, "pdf")

        # video
        self.video = Gtk.Video(autoplay=True)
        self.stack.add_named(self.video, "video")

        # generic info (folders, unknown files, audio, fallbacks)
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                       halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                       margin_start=24, margin_end=24, margin_top=24, margin_bottom=24)
        self.info_icon = Gtk.Image(pixel_size=160)
        info.append(self.info_icon)
        self.info_name = Gtk.Label(wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                                   justify=Gtk.Justification.CENTER, max_width_chars=44)
        self.info_name.add_css_class("title-1")
        info.append(self.info_name)
        self.info_detail = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                                     max_width_chars=50)
        self.info_detail.add_css_class("dim-label")
        info.append(self.info_detail)
        self.info_note = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=50,
                                   visible=False, margin_top=6)
        self.info_note.add_css_class("caption")
        self.info_note.add_css_class("dim-label")
        info.append(self.info_note)
        self.audio_controls = Gtk.MediaControls(visible=False, margin_top=10)
        self.audio_controls.set_size_request(380, -1)
        info.append(self.audio_controls)
        self.stack.add_named(info, "info")

        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        self.connect("closed", self._on_closed)
        self._show_position()

    # ---------------------------------------------------------- navigation
    def _model(self):
        view = self.view_ref()
        return view.sort_model if view is not None else None

    def _on_key(self, _ctrl, keyval, _code, state):
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False
        if keyval in (Gdk.KEY_space, Gdk.KEY_KP_Space):
            self.close()
            return True
        if keyval in (Gdk.KEY_Left, Gdk.KEY_KP_Left):
            self.step(-1)
            return True
        if keyval in (Gdk.KEY_Right, Gdk.KEY_KP_Right):
            self.step(1)
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self.open_current()
            return True
        return False

    def step(self, delta):
        model = self._model()
        if model is None:
            return
        new = self.position + delta
        if 0 <= new < model.get_n_items():
            self.position = new
            self._show_position(sync_selection=True)

    def _show_position(self, sync_selection=False):
        model = self._model()
        view = self.view_ref()
        if model is None or view is None or self.position >= model.get_n_items():
            self.close()
            return
        n = model.get_n_items()
        self.prev_button.set_sensitive(self.position > 0)
        self.next_button.set_sensitive(self.position < n - 1)
        item = model.get_item(self.position)
        if sync_selection:
            # Keep the view's selection in step so closing lands on the same file.
            view.selection.select_item(self.position, True)
            view.scroll_to_position(self.position)
        self.show_item(item)

    def open_current(self):
        view = self.view_ref()
        item = self.item
        self.close()
        if view is not None and item is not None:
            view.open_items([item])

    # ---------------------------------------------------------- display
    def _stop(self):
        self._gen += 1
        if self._cancellable is not None:
            self._cancellable.cancel()
        self._cancellable = Gio.Cancellable()
        if self._stream is not None:
            if self._stream_handler:
                self._stream.disconnect(self._stream_handler)
                self._stream_handler = 0
            self._stream.pause()
            self._stream = None
        self.video.set_media_stream(None)
        self.audio_controls.set_media_stream(None)
        self.audio_controls.set_visible(False)
        self.info_note.set_visible(False)
        self._clear_pages()
        return self._gen

    def _subtitle(self, item, extra=None):
        parts = [item.type_desc]
        if not item.is_dir:
            parts.append(GLib.format_size(item.size))
        if extra:
            parts.append(extra)
        self.title.set_subtitle(" · ".join(parts))

    def show_item(self, item):
        gen = self._stop()
        self.item = item
        gfile = item.activation_file
        ctype = item.content_type
        self.title.set_title(item.display_name)
        self._subtitle(item)
        self.set_title(item.display_name)
        self.open_button.set_label("Open Folder" if item.is_dir else "Open")
        cancellable = self._cancellable

        if item.is_dir:
            self._show_info(item, gen)
            if gfile.get_path():
                self._spawn(self._count_folder, gen, gfile.get_path(), item)
        elif ctype.startswith("image/"):
            self._spawn(self._load_image, gen, gfile, cancellable, item)
        elif ctype == "application/pdf" and Poppler is not None:
            self._spawn(self._load_pdf, gen, gfile, cancellable, item)
        elif ctype.startswith("video/"):
            self._play(item, gfile, gen, video=True)
        elif ctype.startswith("audio/"):
            self._play(item, gfile, gen, video=False)
        elif is_archive(item.name, ctype) and gfile.get_path():
            self._spawn(self._load_archive, gen, gfile.get_path(), item)
        else:
            # Known text types are shown as text; anything else is sniffed.
            self._spawn(self._load_text, gen, gfile, cancellable, item, _is_text_type(ctype))

    def _spawn(self, fn, gen, *args):
        """Run a loader thread; show the spinner only if it is slow."""
        def slow():
            if gen == self._gen and self._shown_gen != gen:
                self.stack.set_visible_child_name("loading")
            return GLib.SOURCE_REMOVE
        GLib.timeout_add(180, slow)
        threading.Thread(target=fn, args=(gen,) + args, daemon=True).start()

    def _present(self, page):
        self._shown_gen = self._gen
        self.stack.set_visible_child_name(page)

    def _deliver(self, gen, fn, *args):
        def run():
            if gen == self._gen:
                fn(*args)
            return GLib.SOURCE_REMOVE
        GLib.idle_add(run)

    # ---------------------------------------------------------- info page
    def _show_info(self, item, gen, note=None):
        if gen != self._gen:
            return
        view = self.view_ref()
        icon_set = False
        if item.thumbnail is not None:
            self.info_icon.set_from_paintable(item.thumbnail)
            icon_set = True
        elif view is not None and view.settings.tint_folders and is_plain_dir(item):
            texture = self.app.folder_icons.texture(item.activation_file, 160,
                                                    self.info_icon.get_scale_factor())
            if texture is not None:
                self.info_icon.set_from_paintable(texture)
                icon_set = True
        if not icon_set:
            self.info_icon.set_from_gicon(item.icon)
        self.info_name.set_text(item.display_name)
        lines = [item.type_desc if item.is_dir else f"{item.type_desc} · {GLib.format_size(item.size)}"]
        if item.mtime:
            lines.append("Modified " + format_full_date(item.mtime))
        self.info_detail.set_text("\n".join(lines))
        self.info_note.set_visible(bool(note))
        self.info_note.set_text(note or "")
        self._present("info")

    def _count_folder(self, gen, path, item):
        try:
            with os.scandir(path) as it:
                names = [e.name for e in it]
        except OSError as exc:
            self._deliver(gen, self._subtitle, item, exc.strerror or "unreadable")
            return
        hidden = sum(1 for n in names if n.startswith("."))
        shown = len(names) - hidden
        text = f"{shown} item{'s' if shown != 1 else ''}"
        if hidden:
            text += f" ({hidden} hidden)"
        self._deliver(gen, self._subtitle, item, text)

    # ---------------------------------------------------------- image
    def _load_image(self, gen, gfile, cancellable, item):
        dims = None
        path = gfile.get_path()
        if path:
            try:
                fmt, w, h = GdkPixbuf.Pixbuf.get_file_info(path)
                if fmt is not None:
                    dims = (w, h)
            except GLib.Error:
                pass
        vector = item.content_type == "image/svg+xml"
        big = (dims is None and item.size > 64 * 1024 * 1024) or (
            dims is not None and max(dims) > MAX_IMAGE_EDGE)
        try:
            stream = gfile.read(cancellable)
            if vector:  # render vectors large enough to stay crisp
                pixbuf = GdkPixbuf.Pixbuf.new_from_stream_at_scale(stream, 1400, 1400, True,
                                                                   cancellable)
            elif big:   # panoramas and the like: decode at a size the GPU can hold
                pixbuf = GdkPixbuf.Pixbuf.new_from_stream_at_scale(
                    stream, MAX_IMAGE_EDGE, MAX_IMAGE_EDGE, True, cancellable)
            else:
                pixbuf = GdkPixbuf.Pixbuf.new_from_stream(stream, cancellable)
            stream.close(None)
            if pixbuf is None:
                raise GLib.Error("no image data")
            pixbuf = pixbuf.apply_embedded_orientation() or pixbuf
            if dims and (pixbuf.get_width() > pixbuf.get_height()) != (dims[0] > dims[1]):
                dims = (dims[1], dims[0])  # rotated by EXIF
            texture = Gdk.Texture.new_for_pixbuf(pixbuf)
        except GLib.Error:
            self._deliver(gen, self._show_info, item, gen, "This image couldn’t be loaded.")
            return
        if dims is None:
            dims = (texture.get_width(), texture.get_height())
        self._deliver(gen, self._show_image, item, texture, dims)

    def _show_image(self, item, texture, dims):
        self.picture.set_paintable(texture)
        self._subtitle(item, f"{dims[0]} × {dims[1]}")
        self._present("image")

    # ---------------------------------------------------------- text
    def _load_text(self, gen, gfile, cancellable, item, known_text):
        try:
            stream = gfile.read(cancellable)
            data = stream.read_bytes(MAX_TEXT_BYTES + 1, cancellable).get_data() or b""
            stream.close(None)
        except GLib.Error:
            self._deliver(gen, self._show_info, item, gen)
            return
        if b"\x00" in data[:8192]:
            self._deliver(gen, self._show_info, item, gen)
            return
        truncated = len(data) > MAX_TEXT_BYTES
        data = data[:MAX_TEXT_BYTES]
        if not known_text:
            try:
                data.decode("utf-8")
            except UnicodeDecodeError as exc:
                # A multi-byte character cut by the size limit is fine; real binary isn't.
                if not (truncated and exc.start > len(data) - 4):
                    self._deliver(gen, self._show_info, item, gen)
                    return
        text = data.decode("utf-8", "replace")
        if truncated:
            text += "\n\n… preview shortened; open the file to see the rest."
        if not text.strip():
            self._deliver(gen, self._show_info, item, gen, "This file is empty.")
            return
        lines = text.count("\n") + (0 if text.endswith("\n") else 1)
        extra = None if truncated else f"{lines} line{'s' if lines != 1 else ''}"
        self._deliver(gen, self._show_text, item, text, extra)

    def _show_text(self, item, text, extra):
        self.textview.get_buffer().set_text(text)
        self.textview.get_parent().get_vadjustment().set_value(0)
        self._subtitle(item, extra)
        self._present("text")

    # ---------------------------------------------------------- archive
    def _load_archive(self, gen, path, item):
        try:
            result = subprocess.run(["bsdtar", "-tf", path], capture_output=True, text=True,
                                    timeout=8, errors="replace")
        except (OSError, subprocess.TimeoutExpired):
            self._deliver(gen, self._show_info, item, gen)
            return
        names = [ln for ln in result.stdout.splitlines() if ln]
        if result.returncode != 0 or not names:
            self._deliver(gen, self._show_info, item, gen)
            return
        count = len(names)
        text = "\n".join(names[:MAX_ARCHIVE_LINES])
        if count > MAX_ARCHIVE_LINES:
            text += f"\n\n… and {count - MAX_ARCHIVE_LINES} more"
        self._deliver(gen, self._show_text, item, text, f"{count} entr{'ies' if count != 1 else 'y'}")

    # ---------------------------------------------------------- pdf
    def _load_pdf(self, gen, gfile, cancellable, item):
        try:
            doc = Poppler.Document.new_from_gfile(gfile, None, cancellable)
        except GLib.Error as err:
            note = ("This PDF is password protected." if "ncrypt" in (err.message or "")
                    else "This PDF couldn’t be opened.")
            self._deliver(gen, self._show_info, item, gen, note)
            return
        total = doc.get_n_pages()
        for index in range(min(total, MAX_PDF_PAGES)):
            if gen != self._gen:
                return
            page = doc.get_page(index)
            pw, ph = page.get_size()
            if pw <= 0 or ph <= 0:
                continue
            scale = PDF_RENDER_WIDTH / pw
            width, height = int(pw * scale), int(ph * scale)
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
            ctx = cairo.Context(surface)
            ctx.set_source_rgb(1, 1, 1)
            ctx.paint()
            ctx.scale(scale, scale)
            page.render(ctx)
            surface.flush()
            texture = Gdk.MemoryTexture.new(
                width, height, Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED,
                GLib.Bytes.new(bytes(surface.get_data())), surface.get_stride())
            self._deliver(gen, self._add_pdf_page, item, texture, total)
        self._deliver(gen, self._finish_pdf, item, total)

    def _add_pdf_page(self, item, texture, total):
        pic = Gtk.Picture(paintable=texture, can_shrink=True, content_fit=Gtk.ContentFit.CONTAIN)
        pic.add_css_class("omafiles-preview-page")
        first = self.pages.get_first_child() is None
        self.pages.append(pic)
        if first:
            self.stack.get_child_by_name("pdf").get_vadjustment().set_value(0)
            self._subtitle(item, f"{total} page{'s' if total != 1 else ''}")
            self._present("pdf")

    def _finish_pdf(self, item, total):
        if self.pages.get_first_child() is None:
            self._show_info(item, self._gen, "This PDF has no pages to show.")
        elif total > MAX_PDF_PAGES:
            more = Gtk.Label(label=f"… {total - MAX_PDF_PAGES} more pages — open the file to read on")
            more.add_css_class("dim-label")
            self.pages.append(more)

    def _clear_pages(self):
        child = self.pages.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.pages.remove(child)
            child = nxt

    # ---------------------------------------------------------- media
    def _play(self, item, gfile, gen, video):
        stream = Gtk.MediaFile.new_for_file(gfile)
        self._stream = stream
        self._stream_handler = stream.connect(
            "notify::error", lambda st, _p: self._media_failed(st, item, gen)
            if st.get_error() is not None else None)
        if video:
            self.video.set_media_stream(stream)
            self._present("video")
        else:
            self._show_info(item, gen)
            self.audio_controls.set_media_stream(stream)
            self.audio_controls.set_visible(True)
            stream.play()
        if stream.get_error() is not None:
            self._media_failed(stream, item, gen)
            return
        # Some missing-decoder cases never report an error; they just never start.
        GLib.timeout_add(MEDIA_TIMEOUT_MS, self._media_watchdog, stream, item, gen)

    def _media_watchdog(self, stream, item, gen):
        if gen == self._gen and self._stream is stream and not stream.is_prepared():
            self._media_failed(stream, item, gen)
        return GLib.SOURCE_REMOVE

    def _media_failed(self, stream, item, gen):
        if gen != self._gen or self._stream is not stream:
            return
        if self._stream_handler:
            stream.disconnect(self._stream_handler)
            self._stream_handler = 0
        stream.pause()
        self._stream = None
        self.video.set_media_stream(None)
        self.audio_controls.set_media_stream(None)
        self.audio_controls.set_visible(False)
        self._show_info(item, gen, _media_hint())

    # ---------------------------------------------------------- teardown
    def _on_closed(self, *_):
        self._stop()
        self.picture.set_paintable(None)
        self.textview.get_buffer().set_text("")
        view = self.view_ref()
        if view is not None:
            view.focus_view()
