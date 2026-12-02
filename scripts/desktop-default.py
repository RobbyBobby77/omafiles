"""Set and restore the folder default without replacing other MIME associations."""

import json
import os
from pathlib import Path
import sys

from gi.repository import GLib

APP = "io.github.robbybobby77.omafiles.desktop"
GROUP = "Default Applications"
FOLDERS = "inode/directory"


def read_mimeapps(path):
    mimeapps = GLib.KeyFile()
    if path.exists():
        mimeapps.load_from_file(str(path), GLib.KeyFileFlags.KEEP_COMMENTS)
    return mimeapps


def get_default(mimeapps, mime_type):
    if not mimeapps.has_group(GROUP) or mime_type not in mimeapps.get_keys(GROUP)[0]:
        return None
    return mimeapps.get_value(GROUP, mime_type)


def set_default(config, state, omarchy):
    desktops = os.environ.get("XDG_CURRENT_DESKTOP", "").lower().split(":")
    filename = "hyprland-mimeapps.list" if omarchy else "mimeapps.list"
    if omarchy and desktops[0] in ("omarchy", "hyprland"):
        filename = desktops[0] + "-mimeapps.list"

    path = config / filename
    mimeapps = read_mimeapps(path)
    previous = get_default(mimeapps, FOLDERS)
    if previous and previous.rstrip(";") == APP:
        return
    saved = json.loads(state.read_text()) if state.exists() else {}
    saved[filename] = previous
    state.write_text(json.dumps(saved) + "\n")
    mimeapps.set_string_list(GROUP, FOLDERS, [APP])
    mimeapps.save_to_file(str(path.resolve()))


def restore_default(config, state):
    saved = json.loads(state.read_text()) if state.exists() else {}
    for filename, previous in saved.items():
        path = config / filename
        mimeapps = read_mimeapps(path)
        current = get_default(mimeapps, FOLDERS)
        if current is None or current.rstrip(";") != APP:
            continue
        if previous is None:
            mimeapps.remove_key(GROUP, FOLDERS)
        else:
            mimeapps.set_value(GROUP, FOLDERS, previous)
        mimeapps.save_to_file(str(path.resolve()))


action, config_path, state_path, *args = sys.argv[1:]
config = Path(config_path)
state = Path(state_path)
if action == "install":
    set_default(config, state, args[0] == "1")
else:
    restore_default(config, state)
