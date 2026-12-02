"""FileItem: one row in a folder listing."""

from gi.repository import Gdk, Gio, GLib, GObject

from omafiles.util import pretty_path


class FileItem(GObject.Object):
    __gtype_name__ = "OmafilesFileItem"

    thumbnail = GObject.Property(type=Gdk.Paintable)
    cut = GObject.Property(type=bool, default=False)

    def __init__(self, gfile, info):
        super().__init__()
        self.file = gfile
        self.thumb_state = 0  # 0 = not requested, 1 = pending, 2 = done/failed
        self.bound = 0
        self.update(info)

    def update(self, info):
        self.info = info
        self.name = info.get_name() or self.file.get_basename() or ""
        self.display_name = info.get_display_name() or self.name
        self.collate = GLib.utf8_collate_key_for_filename(self.display_name, -1)
        ftype = info.get_file_type()
        target_uri = info.get_attribute_string(Gio.FILE_ATTRIBUTE_STANDARD_TARGET_URI)
        self.target = Gio.File.new_for_uri(target_uri) if target_uri else None
        self.content_type = info.get_content_type() or ""
        self.is_dir = ftype == Gio.FileType.DIRECTORY or (
            ftype in (Gio.FileType.MOUNTABLE, Gio.FileType.SHORTCUT)
            and (self.content_type == "inode/directory" or self.target is not None))
        if self.target is not None and self.content_type == "inode/directory":
            self.is_dir = True
        self.is_symlink = info.get_is_symlink()
        self.is_hidden = info.get_is_hidden() or info.get_is_backup() or self.name.startswith(".")
        self.size = info.get_size() if info.has_attribute(Gio.FILE_ATTRIBUTE_STANDARD_SIZE) else 0
        dt = info.get_modification_date_time()
        self.mtime = dt.to_unix() if dt else 0
        self.icon = info.get_icon()
        self.symbolic_icon = info.get_symbolic_icon()
        desc = Gio.content_type_get_description(self.content_type) if self.content_type else ""
        self.type_desc = "Folder" if self.is_dir else (desc or "File")
        self.thumb_path = info.get_attribute_byte_string(Gio.FILE_ATTRIBUTE_THUMBNAIL_PATH)
        self.thumb_failed = info.get_attribute_boolean(Gio.FILE_ATTRIBUTE_THUMBNAILING_FAILED)
        self.thumb_valid = (info.get_attribute_boolean(Gio.FILE_ATTRIBUTE_THUMBNAIL_IS_VALID)
                            if info.has_attribute(Gio.FILE_ATTRIBUTE_THUMBNAIL_IS_VALID) else True)
        self.orig_path = info.get_attribute_byte_string("trash::orig-path")
        if self.thumb_state == 2:
            self.thumb_state = 0  # file changed: allow a fresh thumbnail

    @property
    def activation_file(self):
        """The file to open: recent:// and network entries point elsewhere."""
        return self.target or self.file

    @property
    def uri(self):
        return self.file.get_uri()

    @property
    def location_text(self):
        parent = (self.target or self.file).get_parent()
        if self.orig_path:
            parent = Gio.File.new_for_path(self.orig_path).get_parent()
        return pretty_path(parent) if parent else ""

    @property
    def size_text(self):
        if self.is_dir:
            return ""
        return GLib.format_size(self.size)

    def can_thumbnail(self):
        if self.is_dir:
            return False
        ct = self.content_type
        return ct.startswith(("image/", "video/", "audio/")) or ct in (
            "application/pdf", "application/x-ms-dos-executable",
            "application/vnd.oasis.opendocument.text",
        ) or bool(self.thumb_path)
