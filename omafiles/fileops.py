"""Threaded file operations with progress, conflict resolution and undo."""

import os
import shutil
import subprocess
import threading
import time

from gi.repository import Adw, Gio, GLib, GObject, Gtk

from omafiles.util import is_ancestor_or_same, split_ext, unique_child

COPY_FLAGS = Gio.FileCopyFlags.NOFOLLOW_SYMLINKS | Gio.FileCopyFlags.ALL_METADATA
INFO_FLAGS = Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS
IOE = Gio.IOErrorEnum


def _is(err, code):
    return isinstance(err, GLib.Error) and err.matches(Gio.io_error_quark(), code)


def _plural(n, one, many):
    return one if n == 1 else many.format(n=n)


class Cancelled(Exception):
    pass


class Operation(GObject.Object):
    __gtype_name__ = "OmafilesOperation"

    title = GObject.Property(type=str, default="")
    detail = GObject.Property(type=str, default="")
    fraction = GObject.Property(type=float, default=-1.0)  # < 0: indeterminate

    def __init__(self, manager, title):
        super().__init__()
        self.manager = manager
        self.title = title
        self.cancellable = Gio.Cancellable()
        self.errors = []
        self.undo = None
        self.summary = ""
        self.result_files = []  # files created, used to select them afterwards
        self.total = 0
        self.done = 0
        self.counting = False  # True: total/done are item counts, not bytes
        self.started = time.monotonic()
        self._apply_all = {}
        self._last_push = 0.0
        self._pending_push = False
        self.process = None

    # ----- worker side -----
    def check(self):
        if self.cancellable.is_cancelled():
            raise Cancelled()

    def progress(self, detail=None, force=False):
        now = time.monotonic()
        if detail is not None:
            self._detail = detail
        if not force and now - self._last_push < 0.1:
            return
        self._last_push = now
        if self._pending_push:
            return
        self._pending_push = True
        GLib.idle_add(self._push)

    def _push(self):
        self._pending_push = False
        detail = getattr(self, "_detail", "")
        if self.total > 0 and self.counting:
            self.fraction = min(1.0, self.done / self.total)
            extra = f"{min(self.done + 1, self.total)} of {self.total}"
            self.detail = f"{detail}\n{extra}" if detail else extra
        elif self.total > 0:
            self.fraction = min(1.0, self.done / self.total)
            elapsed = time.monotonic() - self.started
            rate = self.done / elapsed if elapsed > 0.5 else 0
            extra = f"{GLib.format_size(self.done)} of {GLib.format_size(self.total)}"
            if rate > 0 and self.done < self.total:
                remaining = int((self.total - self.done) / rate)
                extra += f" — {_fmt_eta(remaining)} left"
            self.detail = f"{detail}\n{extra}" if detail else extra
        else:
            self.fraction = -1.0
            self.detail = detail
        return GLib.SOURCE_REMOVE

    def ask(self, key, heading, body, responses, default, apply_all_label=None):
        """Block the worker until the user answers a dialog on the main thread."""
        if key and key in self._apply_all:
            return self._apply_all[key]
        event = threading.Event()
        box = {}

        def show():
            self.manager.show_question(heading, body, responses, default, apply_all_label, box, event)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(show)
        while not event.wait(0.2):
            if self.cancellable.is_cancelled():
                raise Cancelled()
        answer = box.get("response", "cancel")
        if answer == "cancel":
            self.cancellable.cancel()
            raise Cancelled()
        if key and box.get("apply_all"):
            self._apply_all[key] = answer
        return answer

    def error(self, gfile, err):
        msg = err.message if isinstance(err, GLib.Error) else str(err)
        name = gfile.get_parse_name() if gfile is not None else ""
        self.errors.append(f"{name}: {msg}" if name else msg)


def _fmt_eta(seconds):
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"


class OperationManager(GObject.Object):
    __gtype_name__ = "OmafilesOperationManager"

    __gsignals__ = {
        "operation-finished": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "undo-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.operations = Gio.ListStore(item_type=Operation)
        self.undo_stack = []

    # ----- dialogs (main thread) -----
    def _parent(self):
        return self.app.get_active_window()

    def show_question(self, heading, body, responses, default, apply_all_label, box, event):
        dialog = Adw.AlertDialog(heading=heading, body=body)
        for rid, label, appearance in responses:
            dialog.add_response(rid, label)
            if appearance:
                dialog.set_response_appearance(rid, appearance)
        dialog.set_default_response(default)
        dialog.set_close_response("cancel")
        check = None
        if apply_all_label:
            check = Gtk.CheckButton(label=apply_all_label)
            dialog.set_extra_child(check)

        def on_response(_d, response):
            box["response"] = response
            box["apply_all"] = bool(check and check.get_active())
            event.set()

        dialog.connect("response", on_response)
        dialog.present(self._parent())

    def show_errors(self, op):
        listing = "\n".join(op.errors[:12])
        if len(op.errors) > 12:
            listing += f"\n…and {len(op.errors) - 12} more"
        dialog = Adw.AlertDialog(heading=f"{op.title} — some items failed", body=listing)
        dialog.add_response("ok", "OK")
        dialog.present(self._parent())

    # ----- running -----
    def _run(self, op, func, *args):
        self.operations.append(op)

        def target():
            try:
                func(op, *args)
            except Cancelled:
                op.summary = ""
            except Exception as exc:  # keep the UI alive no matter what
                op.error(None, exc)
            GLib.idle_add(self._finish, op)

        threading.Thread(target=target, daemon=True).start()
        return op

    def _finish(self, op):
        found, pos = self.operations.find(op)
        if found:
            self.operations.remove(pos)
        if op.undo and not op.cancellable.is_cancelled():
            self.undo_stack.append(op.undo)
            del self.undo_stack[:-30]
            self.emit("undo-changed")
        self.emit("operation-finished", op)
        if op.errors:
            self.show_errors(op)
        return GLib.SOURCE_REMOVE

    # ----- public API -----
    def copy(self, sources, dest_dir):
        n = len(sources)
        op = Operation(self, _plural(n, f"Copying “{sources[0].get_basename()}”", "Copying {n} items"))
        return self._run(op, self._transfer, list(sources), dest_dir, False)

    def move(self, sources, dest_dir):
        sources = [s for s in sources if not (s.get_parent() and s.get_parent().equal(dest_dir))]
        if not sources:
            return None
        n = len(sources)
        op = Operation(self, _plural(n, f"Moving “{sources[0].get_basename()}”", "Moving {n} items"))
        return self._run(op, self._transfer, list(sources), dest_dir, True)

    def trash(self, files):
        n = len(files)
        op = Operation(self, _plural(n, f"Trashing “{files[0].get_basename()}”", "Trashing {n} items"))
        return self._run(op, self._trash, list(files))

    def delete(self, files):
        n = len(files)
        op = Operation(self, _plural(n, f"Deleting “{files[0].get_basename()}”", "Deleting {n} items"))
        return self._run(op, self._delete, list(files))

    def restore(self, items):
        """items: list of (trash_file, orig_path)."""
        n = len(items)
        op = Operation(self, _plural(n, "Restoring 1 item", "Restoring {n} items"))
        return self._run(op, self._restore, list(items))

    def empty_trash(self):
        op = Operation(self, "Emptying Trash")
        return self._run(op, self._empty_trash)

    def rename(self, gfile, new_name):
        """Synchronous rename (fast); returns the new file or raises GLib.Error."""
        new_file = gfile.set_display_name(new_name, None)
        self.undo_stack.append({"kind": "rename", "label": "Rename",
                                "file": new_file, "name": gfile.get_basename()})
        self.emit("undo-changed")
        return new_file

    def batch_rename(self, pairs):
        """pairs: list of (file, new_name). Runs threaded; returns the Operation."""
        pairs = [(f, name) for f, name in pairs if f.get_basename() != name]
        if not pairs:
            return None
        op = Operation(self, _plural(len(pairs), "Renaming 1 item", "Renaming {n} items"))
        return self._run(op, self._batch_rename, pairs, True)

    def record_created(self, files, label):
        self.undo_stack.append({"kind": "create", "label": label, "files": list(files)})
        self.emit("undo-changed")

    def compress(self, files, dest):
        op = Operation(self, f"Compressing to “{dest.get_basename()}”")
        return self._run(op, self._compress, list(files), dest)

    def extract(self, archives):
        n = len(archives)
        op = Operation(self, _plural(n, f"Extracting “{archives[0].get_basename()}”", "Extracting {n} archives"))
        return self._run(op, self._extract, list(archives))

    @property
    def can_undo(self):
        return bool(self.undo_stack)

    def undo(self):
        if not self.undo_stack:
            return None
        entry = self.undo_stack.pop()
        self.emit("undo-changed")
        kind = entry["kind"]
        if kind == "rename":
            try:
                entry["file"].set_display_name(entry["name"], None)
            except GLib.Error as err:
                self._simple_error("Could not undo rename", err.message)
        elif kind == "batch-rename":
            op = Operation(self, "Undoing rename")
            self._run(op, self._batch_rename, entry["pairs"], False)
        elif kind == "move":
            op = Operation(self, "Undoing move")
            self._run(op, self._undo_move, entry["pairs"])
        elif kind in ("copy", "create"):
            op = Operation(self, "Undoing " + entry["label"].lower())
            self._run(op, self._trash, entry["files"], False)
        elif kind == "trash":
            op = Operation(self, "Restoring from Trash")
            self._run(op, self._undo_trash, entry["paths"])
        return entry["label"]

    def _simple_error(self, heading, body):
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("ok", "OK")
        dialog.present(self._parent())

    # ----- workers -----
    def _measure(self, op, gfile):
        """Total bytes and item count below gfile (best effort)."""
        path = gfile.get_path()
        if path is not None:
            total = count = 0
            try:
                st = os.lstat(path)
            except OSError:
                return 0, 1
            if not os.path.isdir(path) or os.path.islink(path):
                return st.st_size, 1
            for root, dirs, files in os.walk(path):
                op.check()
                count += 1 + len(files)
                for name in files:
                    try:
                        total += os.lstat(os.path.join(root, name)).st_size
                    except OSError:
                        pass
            return total, count
        try:
            info = gfile.query_info("standard::type,standard::size", INFO_FLAGS, op.cancellable)
        except GLib.Error:
            return 0, 1
        if info.get_file_type() != Gio.FileType.DIRECTORY:
            return info.get_size(), 1
        total = 0
        count = 1
        try:
            for child in gfile.enumerate_children("standard::name,standard::type,standard::size",
                                                  INFO_FLAGS, op.cancellable):
                op.check()
                if child.get_file_type() == Gio.FileType.DIRECTORY:
                    t, c = self._measure(op, gfile.get_child(child.get_name()))
                    total += t
                    count += c
                else:
                    total += child.get_size()
                    count += 1
        except GLib.Error:
            pass
        return total, count

    def _transfer(self, op, sources, dest_dir, move):
        op.progress("Preparing…", force=True)
        total = 0
        for src in sources:
            t, _ = self._measure(op, src)
            total += t
        op.total = total
        pairs = []
        for src in sources:
            op.check()
            name = src.get_basename()
            if src.get_uri_scheme() in ("trash", "recent"):
                try:
                    name = src.query_info("standard::display-name", 0, None).get_display_name()
                except GLib.Error:
                    pass
            dest = dest_dir.get_child(name)
            if is_ancestor_or_same(src, dest_dir):
                if src.equal(dest_dir) or not src.equal(dest):
                    op.error(src, "Cannot place a folder inside itself")
                    continue
            if src.equal(dest):
                if move:
                    continue
                dest = unique_child(dest_dir, name, is_copy=True)
            op.progress(f"“{name}”")
            if move:
                result = self._move_one(op, src, dest)
            else:
                result = self._copy_tree(op, src, dest, top=True)
            if result is not None:
                pairs.append((src, result))
                op.result_files.append(result)
        n = len(pairs)
        if move:
            op.summary = _plural(n, "Moved 1 item", "Moved {n} items")
            if pairs:
                op.undo = {"kind": "move", "label": "Move", "pairs": [(d, s) for s, d in pairs]}
        else:
            op.summary = _plural(n, "Copied 1 item", "Copied {n} items")
            if pairs:
                op.undo = {"kind": "copy", "label": "Copy", "files": [d for _, d in pairs]}

    def _query_type(self, gfile, cancellable=None):
        try:
            info = gfile.query_info("standard::type", INFO_FLAGS, cancellable)
            return info.get_file_type()
        except GLib.Error:
            return None

    def _conflict(self, op, src, dest, src_is_dir, dest_is_dir):
        name = dest.get_basename()
        folder = dest.get_parent().get_parse_name() if dest.get_parent() else ""
        if src_is_dir and dest_is_dir:
            return op.ask("dir", f"Merge folder “{name}”?",
                          f"A folder with the same name already exists in “{folder}”. "
                          "Merging will ask before replacing any files inside it.",
                          [("cancel", "Cancel", None), ("skip", "Skip", None),
                           ("rename", "Keep Both", None),
                           ("merge", "Merge", Adw.ResponseAppearance.SUGGESTED)],
                          "merge", "Apply this action to all folders")
        return op.ask("file", f"Replace “{name}”?",
                      f"An item with the same name already exists in “{folder}”. "
                      "Replacing it will overwrite its content.",
                      [("cancel", "Cancel", None), ("skip", "Skip", None),
                       ("rename", "Keep Both", None),
                       ("replace", "Replace", Adw.ResponseAppearance.DESTRUCTIVE)],
                      "rename", "Apply this action to all files")

    def _move_one(self, op, src, dest):
        flags = Gio.FileCopyFlags.NOFOLLOW_SYMLINKS | Gio.FileCopyFlags.ALL_METADATA
        size_before = op.done
        src_type = self._query_type(src)
        while True:
            op.check()
            base = op.done

            def cb(current, _total, *_):
                op.done = base + current
                op.progress()

            try:
                src.move(dest, flags, op.cancellable, cb)
                if op.done == size_before:  # instant rename: count its size as done
                    op.done += self._measure(op, dest)[0]
                op.progress()
                return dest
            except GLib.Error as err:
                if _is(err, IOE.CANCELLED):
                    raise Cancelled()
                if _is(err, IOE.EXISTS) or _is(err, IOE.IS_DIRECTORY):
                    dest_type = self._query_type(dest)
                    src_is_dir = src_type == Gio.FileType.DIRECTORY
                    dest_is_dir = dest_type == Gio.FileType.DIRECTORY
                    choice = self._conflict(op, src, dest, src_is_dir, dest_is_dir)
                    if choice == "skip":
                        return None
                    if choice == "rename":
                        dest = unique_child(dest.get_parent(), dest.get_basename())
                        continue
                    if choice == "merge":
                        result = self._copy_tree(op, src, dest, merge=True)
                        if result is not None and not op.errors:
                            self._delete_tree(op, src)
                        return result
                    if choice == "replace":
                        if dest_is_dir:
                            self._delete_tree(op, dest)
                        else:
                            flags |= Gio.FileCopyFlags.OVERWRITE
                        continue
                if _is(err, IOE.WOULD_RECURSE) or _is(err, IOE.NOT_SUPPORTED) \
                        or _is(err, IOE.WOULD_MERGE):
                    errors_before = len(op.errors)
                    result = self._copy_tree(op, src, dest)
                    if result is not None and len(op.errors) == errors_before:
                        self._delete_tree(op, src)
                    return result
                op.error(src, err)
                return None

    def _copy_tree(self, op, src, dest, merge=False, top=False):
        op.check()
        try:
            info = src.query_info("standard::type,standard::size,standard::name", INFO_FLAGS,
                                  op.cancellable)
        except GLib.Error as err:
            op.error(src, err)
            return None
        if info.get_file_type() == Gio.FileType.DIRECTORY:
            while True:
                try:
                    dest.make_directory(op.cancellable)
                    break
                except GLib.Error as err:
                    if _is(err, IOE.CANCELLED):
                        raise Cancelled()
                    if not _is(err, IOE.EXISTS):
                        op.error(dest, err)
                        return None
                    if merge:
                        break
                    dest_is_dir = self._query_type(dest) == Gio.FileType.DIRECTORY
                    choice = self._conflict(op, src, dest, True, dest_is_dir)
                    if choice == "skip":
                        return None
                    if choice == "rename":
                        dest = unique_child(dest.get_parent(), dest.get_basename())
                        continue
                    if choice == "merge":
                        merge = True
                        break
                    if choice == "replace":
                        self._delete_tree(op, dest)
                        continue
            try:
                src.copy_attributes(dest, Gio.FileCopyFlags.NOFOLLOW_SYMLINKS, op.cancellable)
            except GLib.Error:
                pass
            try:
                children = list(src.enumerate_children("standard::name", INFO_FLAGS, op.cancellable))
            except GLib.Error as err:
                op.error(src, err)
                return dest
            for child in children:
                name = child.get_name()
                self._copy_tree(op, src.get_child(name), dest.get_child(name), merge=merge)
            return dest

        flags = COPY_FLAGS
        size = info.get_size()
        while True:
            op.check()
            base = op.done

            def cb(current, _total, *_):
                op.done = base + current
                op.progress()

            try:
                src.copy(dest, flags, op.cancellable, cb)
                op.done = base + size
                op.progress()
                return dest
            except GLib.Error as err:
                op.done = base
                if _is(err, IOE.CANCELLED):
                    try:
                        dest.delete(None)
                    except GLib.Error:
                        pass
                    raise Cancelled()
                if _is(err, IOE.EXISTS) or _is(err, IOE.IS_DIRECTORY):
                    dest_is_dir = self._query_type(dest) == Gio.FileType.DIRECTORY
                    choice = self._conflict(op, src, dest, False, dest_is_dir)
                    if choice == "skip":
                        op.done = base + size
                        return None
                    if choice == "rename":
                        dest = unique_child(dest.get_parent(), dest.get_basename())
                        continue
                    if choice == "replace":
                        if dest_is_dir:
                            self._delete_tree(op, dest)
                        else:
                            flags |= Gio.FileCopyFlags.OVERWRITE
                        continue
                op.error(src, err)
                return None

    def _delete_tree(self, op, gfile):
        path = gfile.get_path()
        if path is not None and gfile.get_uri_scheme() == "file":
            try:
                if os.path.isdir(path) and not os.path.islink(path):
                    def onerror(_func, p, exc):
                        op.errors.append(f"{p}: {exc[1]}")
                    shutil.rmtree(path, onerror=onerror)
                else:
                    os.unlink(path)
            except OSError as exc:
                op.error(gfile, exc.strerror or str(exc))
            return
        try:
            gfile.delete(op.cancellable)
            return
        except GLib.Error as err:
            if _is(err, IOE.CANCELLED):
                raise Cancelled()
            if not _is(err, IOE.NOT_EMPTY):
                op.error(gfile, err)
                return
        try:
            for child in gfile.enumerate_children("standard::name", INFO_FLAGS, op.cancellable):
                op.check()
                self._delete_tree(op, gfile.get_child(child.get_name()))
            gfile.delete(op.cancellable)
        except GLib.Error as err:
            if _is(err, IOE.CANCELLED):
                raise Cancelled()
            op.error(gfile, err)

    def _trash(self, op, files, record_undo=True):
        paths = []
        total = len(files)
        op.counting = True
        for i, f in enumerate(files):
            op.check()
            op.total = total
            op.done = i
            op.progress(f"“{f.get_basename()}”")
            try:
                f.trash(op.cancellable)
                if f.get_path():
                    paths.append(f.get_path())
            except GLib.Error as err:
                if _is(err, IOE.CANCELLED):
                    raise Cancelled()
                if _is(err, IOE.NOT_SUPPORTED):
                    choice = op.ask("notrash", f"“{f.get_basename()}” can’t be put in the Trash",
                                    "This location does not support the Trash. "
                                    "Do you want to delete it permanently?",
                                    [("cancel", "Cancel", None), ("skip", "Skip", None),
                                     ("delete", "Delete", Adw.ResponseAppearance.DESTRUCTIVE)],
                                    "skip", "Apply to all")
                    if choice == "delete":
                        self._delete_tree(op, f)
                    continue
                op.error(f, err)
        n = len(paths)
        if n:
            op.summary = _plural(n, f"“{os.path.basename(paths[0])}” moved to Trash",
                                 "{n} items moved to Trash")
        if record_undo and paths:
            op.undo = {"kind": "trash", "label": "Trash", "paths": paths}

    def _delete(self, op, files):
        op.counting = True
        for i, f in enumerate(files):
            op.check()
            op.total = len(files)
            op.done = i
            op.progress(f"“{f.get_basename()}”")
            self._delete_tree(op, f)
        op.summary = _plural(len(files), "Deleted 1 item", "Deleted {n} items")

    def _find_in_trash(self, op, wanted_paths):
        """Map orig-path -> newest trash:/// file for the given paths."""
        wanted = set(wanted_paths)
        found = {}
        trash = Gio.File.new_for_uri("trash:///")
        try:
            enum = trash.enumerate_children("standard::name,trash::orig-path,trash::deletion-date",
                                            Gio.FileQueryInfoFlags.NONE, op.cancellable)
        except GLib.Error as err:
            op.error(trash, err)
            return found
        for info in enum:
            orig = info.get_attribute_byte_string("trash::orig-path")
            if orig in wanted:
                date = info.get_attribute_string("trash::deletion-date") or ""
                if orig not in found or date > found[orig][1]:
                    found[orig] = (trash.get_child(info.get_name()), date)
        return {k: v[0] for k, v in found.items()}

    def _undo_trash(self, op, paths):
        matches = self._find_in_trash(op, paths)
        self._restore(op, [(f, p) for p, f in matches.items()])

    def _restore(self, op, items):
        restored = 0
        for trash_file, orig_path in items:
            op.check()
            if not orig_path:
                op.error(trash_file, "Original location unknown")
                continue
            dest = Gio.File.new_for_path(orig_path)
            parent = dest.get_parent()
            try:
                parent.make_directory_with_parents(None)
            except GLib.Error:
                pass
            if dest.query_exists(None):
                dest = unique_child(parent, dest.get_basename())
            try:
                trash_file.move(dest, Gio.FileCopyFlags.NOFOLLOW_SYMLINKS, op.cancellable, None)
                restored += 1
                op.result_files.append(dest)
            except GLib.Error as err:
                if _is(err, IOE.CANCELLED):
                    raise Cancelled()
                op.error(trash_file, err)
        op.summary = _plural(restored, "Restored 1 item", "Restored {n} items")

    def _empty_trash(self, op):
        trash = Gio.File.new_for_uri("trash:///")
        children = list(trash.enumerate_children("standard::name", Gio.FileQueryInfoFlags.NONE,
                                                 op.cancellable))
        op.total = len(children)
        op.counting = True
        for i, info in enumerate(children):
            op.check()
            op.done = i
            op.progress(f"“{info.get_name()}”")
            child = trash.get_child(info.get_name())
            try:
                child.delete(op.cancellable)
            except GLib.Error as err:
                if _is(err, IOE.CANCELLED):
                    raise Cancelled()
                self._delete_tree(op, child)
        op.summary = "Trash emptied"

    def _undo_move(self, op, pairs):
        for current, original in pairs:
            op.check()
            self._move_one(op, current, original)
        op.summary = "Move undone"

    def _batch_rename(self, op, pairs, record_undo):
        """Rename many files. If any new name is currently used by another file in
        the batch (a swap or a chain like a→b, b→c), go through temporary names so
        nothing is overwritten on the way."""
        op.counting = True
        op.total = len(pairs)
        in_use = {(f.get_parent().get_uri() if f.get_parent() else "", f.get_basename())
                  for f, _ in pairs}
        two_phase = any(((f.get_parent().get_uri() if f.get_parent() else ""), name) in in_use
                        for f, name in pairs)
        staged = []  # (current_file, original_name, new_name)
        if two_phase:
            try:
                for i, (f, name) in enumerate(pairs):
                    op.check()
                    original = f.get_basename()
                    tmp = f.set_display_name(f".omafiles-rename-{os.getpid()}-{i}", None)
                    staged.append((tmp, original, name))
            except (Cancelled, GLib.Error) as exc:
                for tmp, original, _name in staged:  # put everything back
                    try:
                        tmp.set_display_name(original, None)
                    except GLib.Error as err:
                        op.error(tmp, err)
                if isinstance(exc, Cancelled):
                    raise
                op.error(f, exc)
                return
        else:
            staged = [(f, f.get_basename(), name) for f, name in pairs]

        done = []  # (renamed_file, original_name)
        for i, (f, original, name) in enumerate(staged):
            if not two_phase:
                op.check()  # mid-way cancel is only safe when no temp names exist
            op.done = i
            op.progress(f"“{original}” → “{name}”")
            try:
                renamed = f.set_display_name(name, None)
                done.append((renamed, original))
                op.result_files.append(renamed)
            except GLib.Error as err:
                op.error(f.get_parent().get_child(original) if f.get_parent() else f, err)
                if two_phase:
                    try:
                        f.set_display_name(original, None)
                    except GLib.Error as err2:
                        op.error(f, err2)
        op.summary = _plural(len(done), "Renamed 1 item", "Renamed {n} items")
        if record_undo and done:
            op.undo = {"kind": "batch-rename", "label": "Rename", "pairs": done}

    def _run_process(self, op, argv, cwd=None):
        op.check()
        proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)
        op.process = proc
        cancel_id = op.cancellable.connect(lambda *_: proc.terminate())
        _, err = proc.communicate()
        op.cancellable.disconnect(cancel_id)
        if op.cancellable.is_cancelled():
            raise Cancelled()
        if proc.returncode != 0:
            raise RuntimeError((err or "").strip().splitlines()[-1] if err and err.strip()
                               else f"{argv[0]} exited with status {proc.returncode}")

    def _compress(self, op, files, dest):
        if not shutil.which("bsdtar"):
            op.error(None, "bsdtar (libarchive) is required to create archives")
            return
        op.progress(f"{len(files)} items", force=True)
        parent = files[0].get_parent().get_path()
        names = ["./" + f.get_basename() for f in files]
        try:
            self._run_process(op, ["bsdtar", "-a", "-cf", dest.get_path(), "-C", parent, "--"] + names)
        except Cancelled:
            try:
                os.unlink(dest.get_path())
            except OSError:
                pass
            raise
        except RuntimeError as exc:
            op.error(dest, str(exc))
            return
        op.result_files.append(dest)
        op.summary = f"Created “{dest.get_basename()}”"
        op.undo = {"kind": "create", "label": "Compress", "files": [dest]}

    def _extract(self, op, archives):
        if not shutil.which("bsdtar"):
            op.error(None, "bsdtar (libarchive) is required to extract archives")
            return
        created = []
        op.counting = True
        for i, archive in enumerate(archives):
            op.check()
            op.total = len(archives)
            op.done = i
            op.progress(f"“{archive.get_basename()}”", force=True)
            parent = archive.get_parent()
            stem, _ = split_ext(archive.get_basename())
            target = unique_child(parent, stem or "Extracted")
            try:
                os.makedirs(target.get_path())
                self._run_process(op, ["bsdtar", "-xf", archive.get_path(), "-C", target.get_path()])
            except Cancelled:
                shutil.rmtree(target.get_path(), ignore_errors=True)
                raise
            except (RuntimeError, OSError) as exc:
                op.error(archive, str(exc))
                shutil.rmtree(target.get_path(), ignore_errors=True)
                continue
            # Avoid "folder in a folder": hoist a single top-level entry.
            entries = os.listdir(target.get_path())
            if len(entries) == 1:
                inner = target.get_child(entries[0])
                final = unique_child(parent, entries[0]) if entries[0] != target.get_basename() \
                    else None
                if final is not None:
                    try:
                        os.rename(inner.get_path(), final.get_path())
                        os.rmdir(target.get_path())
                        target = final
                    except OSError:
                        pass
                else:
                    tmp = unique_child(parent, f".omafiles-extract-{os.getpid()}")
                    try:
                        os.rename(inner.get_path(), tmp.get_path())
                        os.rmdir(target.get_path())
                        os.rename(tmp.get_path(), target.get_path())
                    except OSError:
                        pass
            created.append(target)
            op.result_files.append(target)
        op.summary = _plural(len(created), "Extracted 1 archive", "Extracted {n} archives")
        if created:
            op.undo = {"kind": "create", "label": "Extract", "files": created}
