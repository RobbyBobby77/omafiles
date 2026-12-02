"""Small helpers shared across the app."""

import datetime
import os
import shutil

from gi.repository import Gio, GLib

ATTRS = ",".join([
    "standard::*",
    "time::modified",
    "time::access",
    "time::created",
    "unix::mode",
    "unix::uid",
    "access::*",
    "owner::user",
    "owner::group",
    "thumbnail::path",
    "thumbnail::failed",
    "thumbnail::is-valid",
    "trash::orig-path",
    "trash::deletion-date",
    "trash::item-count",
    "recent::modified",
])

HOME = os.path.expanduser("~")

ARCHIVE_SUFFIXES = (
    ".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz",
    ".tar.zst", ".tzst", ".7z", ".rar", ".gz", ".xz", ".bz2", ".zst", ".iso",
    ".cpio", ".xar", ".cab", ".lzma", ".deb", ".rpm", ".jar", ".apk",
)

COMPRESS_FORMATS = [(".zip", "Zip"), (".tar.gz", "Tar (gzip)"), (".tar.xz", "Tar (xz)"),
                    (".tar.zst", "Tar (zstd)"), (".7z", "7-Zip")]


def human_size(n):
    return GLib.format_size(int(n))


def format_mtime(ts):
    if not ts:
        return ""
    dt = datetime.datetime.fromtimestamp(ts)
    now = datetime.datetime.now()
    clock = dt.strftime("%-I:%M %p")
    if dt.date() == now.date():
        return clock
    if dt.date() == (now - datetime.timedelta(days=1)).date():
        return f"Yesterday {clock}"
    if now - dt < datetime.timedelta(days=6) and dt < now:
        return dt.strftime("%a ") + clock
    if dt.year == now.year:
        return dt.strftime("%b %-d")
    return dt.strftime("%b %-d %Y")


def format_full_date(ts):
    if not ts:
        return "Unknown"
    return datetime.datetime.fromtimestamp(ts).strftime("%A, %B %-d %Y, %-I:%M:%S %p")


def pretty_path(gfile):
    path = gfile.get_path()
    if path is None:
        return gfile.get_uri()
    if path == HOME:
        return "~"
    if path.startswith(HOME + "/"):
        return "~" + path[len(HOME):]
    return path


def display_name_for(gfile):
    uri = gfile.get_uri()
    if uri.startswith("trash:///") and uri.rstrip("/") == "trash:":
        return "Trash"
    if uri in ("trash:///", "trash:"):
        return "Trash"
    if uri in ("recent:///", "recent:"):
        return "Recent"
    if uri in ("network:///",):
        return "Network"
    path = gfile.get_path()
    if path == HOME:
        return "Home"
    if path == "/":
        return "Computer"
    try:
        info = gfile.query_info("standard::display-name", Gio.FileQueryInfoFlags.NONE, None)
        return info.get_display_name()
    except GLib.Error:
        base = gfile.get_basename()
        return base or uri


def location_icon_name(gfile):
    uri = gfile.get_uri()
    if uri.startswith("trash:"):
        return "user-trash-symbolic"
    if uri.startswith("recent:"):
        return "document-open-recent-symbolic"
    if uri.startswith("network:"):
        return "network-workgroup-symbolic"
    path = gfile.get_path()
    if path == HOME:
        return "user-home-symbolic"
    if path == "/":
        return "drive-harddisk-symbolic"
    special = {
        GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DESKTOP): "user-desktop-symbolic",
        GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOCUMENTS): "folder-documents-symbolic",
        GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD): "folder-download-symbolic",
        GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_MUSIC): "folder-music-symbolic",
        GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES): "folder-pictures-symbolic",
        GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_VIDEOS): "folder-videos-symbolic",
    }
    if path and path in special and path != HOME:
        return special[path]
    if not gfile.is_native():
        return "folder-remote-symbolic"
    return "folder-symbolic"


def parse_location(text, base=None):
    """Turn user input from the location entry into a Gio.File."""
    text = text.strip()
    if not text:
        return None
    if "://" in text or text.startswith(("trash:", "recent:", "network:", "computer:")):
        return Gio.File.new_for_uri(text)
    text = os.path.expanduser(text)
    if not os.path.isabs(text) and base is not None:
        return base.resolve_relative_path(text)
    return Gio.File.new_for_path(text)


def split_ext(name):
    lower = name.lower()
    for suffix in (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst"):
        if lower.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)], name[-len(suffix):]
    stem, ext = os.path.splitext(name)
    if not stem:  # dotfile like ".bashrc"
        return name, ""
    return stem, ext


def unique_child(dir_file, name, is_copy=False):
    """Return a child of dir_file named like `name` that does not yet exist."""
    child = dir_file.get_child(name)
    if not child.query_exists(None):
        return child
    stem, ext = split_ext(name)
    if is_copy:
        candidate = dir_file.get_child(f"{stem} (copy){ext}")
        if not candidate.query_exists(None):
            return candidate
    n = 2
    while True:
        candidate = dir_file.get_child(f"{stem} ({n}){ext}")
        if not candidate.query_exists(None):
            return candidate
        n += 1


def is_archive(name, content_type=""):
    lower = name.lower()
    if lower.endswith(ARCHIVE_SUFFIXES):
        return True
    return content_type in (
        "application/zip", "application/x-7z-compressed", "application/x-tar",
        "application/vnd.rar", "application/x-rar", "application/x-compressed-tar",
        "application/x-xz-compressed-tar", "application/x-bzip2-compressed-tar",
        "application/x-zstd-compressed-tar",
    )


TERMINALS = [
    ("xdg-terminal-exec", []),
    ("alacritty", ["--working-directory"]),
    ("kitty", ["--directory"]),
    ("foot", ["--working-directory"]),
    ("ghostty", []),
    ("wezterm", ["start", "--cwd"]),
    ("ptyxis", ["--new-window", "--working-directory"]),
    ("gnome-terminal", ["--working-directory"]),
    ("konsole", ["--workdir"]),
    ("xterm", []),
]


def terminal_command(directory, preferred=""):
    """Build an argv that opens a terminal in `directory`."""
    if preferred:
        return preferred.split() if "{}" not in preferred else [
            part.replace("{}", directory) for part in preferred.split()]
    env = os.environ.get("TERMINAL")
    if env and shutil.which(env.split()[0]):
        return env.split()
    for exe, flag in TERMINALS:
        if shutil.which(exe):
            return [exe] + flag + ([directory] if flag else [])
    return None


def is_ancestor_or_same(parent, child):
    return parent.equal(child) or child.has_prefix(parent)


def is_trash(gfile):
    return gfile.get_uri().startswith("trash:")
