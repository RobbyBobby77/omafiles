"""Background thumbnail loading using the freedesktop thumbnail cache.

Existing thumbnails are read from ~/.cache/thumbnails; missing ones are generated
with the system thumbnailers (glycin, ffmpegthumbnailer, ...) via
GnomeDesktop.DesktopThumbnailFactory, so the cache is shared with every other
file manager and file chooser.
"""

import collections
import threading

import gi

gi.require_version("GnomeDesktop", "4.0")
from gi.repository import Gdk, GLib, GnomeDesktop  # noqa: E402

MAX_GENERATE_SIZE = 512 * 1024 * 1024


class Thumbnailer:
    def __init__(self, workers=3):
        self._queue = collections.deque()
        self._cond = threading.Condition()
        self._factory = GnomeDesktop.DesktopThumbnailFactory.new(
            GnomeDesktop.DesktopThumbnailSize.LARGE)
        for _ in range(workers):
            threading.Thread(target=self._worker, daemon=True).start()

    def request(self, item):
        if item.thumb_state != 0 or not item.can_thumbnail():
            return
        if item.thumb_failed and not item.thumb_path:
            item.thumb_state = 2
            return
        item.thumb_state = 1
        with self._cond:
            self._queue.append(item)  # LIFO: most recently shown first
            self._cond.notify()

    def _worker(self):
        while True:
            with self._cond:
                while not self._queue:
                    self._cond.wait()
                item = self._queue.pop()
            if item.bound <= 0:
                item.thumb_state = 0  # scrolled away; retry when shown again
                continue
            texture = None
            try:
                texture = self._load(item)
            except Exception:  # thumbnailers can fail in many ways
                texture = None
            GLib.idle_add(self._deliver, item, texture)

    def _load(self, item):
        if item.thumb_path and item.thumb_valid:
            return Gdk.Texture.new_from_filename(item.thumb_path)
        gfile = item.file
        if not gfile.is_native() or item.size > MAX_GENERATE_SIZE:
            return None
        uri = gfile.get_uri()
        factory = self._factory
        existing = factory.lookup(uri, item.mtime)
        if existing:
            return Gdk.Texture.new_from_filename(existing)
        if factory.has_valid_failed_thumbnail(uri, item.mtime):
            return None
        if not factory.can_thumbnail(uri, item.content_type, item.mtime):
            return None
        try:
            pixbuf = factory.generate_thumbnail(uri, item.content_type, None)
        except GLib.Error:
            pixbuf = None
        if pixbuf is None:
            try:
                factory.create_failed_thumbnail(uri, item.mtime, None)
            except GLib.Error:
                pass
            return None
        try:
            factory.save_thumbnail(pixbuf, uri, item.mtime, None)
        except GLib.Error:
            pass
        return Gdk.Texture.new_for_pixbuf(pixbuf)

    @staticmethod
    def _deliver(item, texture):
        item.thumb_state = 2
        if texture is not None:
            item.thumbnail = texture
        return GLib.SOURCE_REMOVE
