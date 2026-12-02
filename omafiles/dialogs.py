"""Dialogs: naming, confirmation, compress, open-with and properties."""

import datetime
import grp
import os
import pwd
import re
import threading

from gi.repository import Adw, Gio, GLib, Gtk

from omafiles.util import (COMPRESS_FORMATS, format_full_date, pretty_path, split_ext)


def _invalid_name(name, directory, initial):
    if not name.strip():
        return ""
    if "/" in name:
        return "File names can’t contain “/”"
    if name in (".", ".."):
        return f"“{name}” is not a valid name"
    if len(name.encode()) > 255:
        return "Name is too long"
    if name != initial and directory is not None and directory.get_child(name).query_exists(None):
        return "An item with that name already exists"
    return None


def name_dialog(parent, heading, action_label, initial, directory, on_done, select_stem=True):
    dialog = Adw.AlertDialog(heading=heading)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    entry = Gtk.Entry(text=initial, activates_default=True)
    error = Gtk.Label(xalign=0, wrap=True)
    error.add_css_class("caption")
    error.add_css_class("error")
    error.set_visible(False)
    box.append(entry)
    box.append(error)
    dialog.set_extra_child(box)
    dialog.add_response("cancel", "Cancel")
    dialog.add_response("ok", action_label)
    dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("ok")
    dialog.set_close_response("cancel")

    is_rename = action_label == "Rename"
    original = initial if is_rename else None

    def problem_for(name):
        problem = _invalid_name(name, directory, original)
        if problem is None and is_rename and name == initial:
            return ""  # unchanged: nothing to do, but not an error
        return problem

    def validate(*_):
        problem = problem_for(entry.get_text())
        dialog.set_response_enabled("ok", problem is None)
        error.set_visible(bool(problem))
        error.set_text(problem or "")

    entry.connect("changed", validate)
    validate()

    def on_response(_d, response):
        if response == "ok" and problem_for(entry.get_text()) is None:
            on_done(entry.get_text())

    dialog.connect("response", on_response)
    dialog.present(parent)

    def focus():
        entry.grab_focus()
        if select_stem:
            stem, _ = split_ext(initial)
            entry.select_region(0, len(stem))
        else:
            entry.select_region(0, -1)
        return GLib.SOURCE_REMOVE

    # After the dialog maps and grabs focus (which selects everything), select the stem.
    GLib.timeout_add(60, focus)
    return dialog


def confirm(parent, heading, body, action_label, on_yes, destructive=False):
    dialog = Adw.AlertDialog(heading=heading, body=body)
    dialog.add_response("cancel", "Cancel")
    dialog.add_response("ok", action_label)
    dialog.set_response_appearance(
        "ok", Adw.ResponseAppearance.DESTRUCTIVE if destructive else Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("cancel" if destructive else "ok")
    dialog.set_close_response("cancel")
    dialog.connect("response", lambda _d, r: on_yes() if r == "ok" else None)
    dialog.present(parent)
    return dialog


def compress_dialog(parent, default_name, on_done):
    dialog = Adw.AlertDialog(heading="Create Archive")
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    stem, _ = split_ext(default_name)
    entry = Gtk.Entry(text=stem, activates_default=True, hexpand=True)
    formats = Gtk.DropDown.new_from_strings([ext for ext, _ in COMPRESS_FORMATS])
    formats.set_tooltip_text(", ".join(f"{e}: {label}" for e, label in COMPRESS_FORMATS))
    box.append(entry)
    box.append(formats)
    dialog.set_extra_child(box)
    dialog.add_response("cancel", "Cancel")
    dialog.add_response("ok", "Create")
    dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("ok")
    dialog.set_close_response("cancel")
    entry.connect("changed", lambda e: dialog.set_response_enabled(
        "ok", bool(e.get_text().strip()) and "/" not in e.get_text()))

    def on_response(_d, response):
        if response == "ok":
            on_done(entry.get_text().strip(), COMPRESS_FORMATS[formats.get_selected()][0])

    dialog.connect("response", on_response)
    dialog.present(parent)
    GLib.idle_add(lambda: (entry.grab_focus(), entry.select_region(0, -1)) and GLib.SOURCE_REMOVE)


# ---------------------------------------------------------------- open with

class OpenWithDialog(Adw.Dialog):
    def __init__(self, app, files, content_type):
        super().__init__(title="Open With", content_width=420, content_height=560)
        self.app = app
        self.files = files
        self.content_type = content_type
        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        view.add_top_bar(header)
        self.search = Gtk.SearchEntry(placeholder_text="Search apps")
        self.search.set_margin_start(12)
        self.search.set_margin_end(12)
        self.search.set_margin_bottom(6)
        view.add_top_bar(self.search)
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.listbox.add_css_class("boxed-list")
        self.listbox.set_margin_start(12)
        self.listbox.set_margin_end(12)
        self.listbox.set_margin_top(6)
        self.listbox.set_margin_bottom(12)
        self.listbox.set_valign(Gtk.Align.START)
        self.listbox.set_filter_func(self._filter)
        self.listbox.connect("row-activated", self._on_row)
        scroll = Gtk.ScrolledWindow(child=self.listbox, vexpand=True,
                                    hscrollbar_policy=Gtk.PolicyType.NEVER)
        view.set_content(scroll)
        desc = Gio.content_type_get_description(content_type) if content_type else "this type"
        self.default_switch = Adw.SwitchRow(title=f"Always use for {desc}")
        bottom = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        bottom.add_css_class("boxed-list")
        bottom.set_margin_start(12)
        bottom.set_margin_end(12)
        bottom.set_margin_bottom(12)
        bottom.append(self.default_switch)
        view.add_bottom_bar(bottom)
        self.set_child(view)
        self.search.connect("search-changed", lambda *_: self.listbox.invalidate_filter())
        self.search.set_key_capture_widget(self)

        seen = set()
        recommended = Gio.AppInfo.get_recommended_for_type(content_type) if content_type else []
        default = Gio.AppInfo.get_default_for_type(content_type, False) if content_type else None
        apps = []
        if default is not None:
            apps.append((default, "Default"))
            seen.add(default.get_id())
        for a in recommended:
            if a.get_id() not in seen:
                apps.append((a, "Recommended"))
                seen.add(a.get_id())
        others = sorted((a for a in Gio.AppInfo.get_all()
                         if a.should_show() and a.get_id() not in seen),
                        key=lambda a: a.get_display_name().casefold())
        apps += [(a, None) for a in others]
        for app_info, tag in apps:
            row = Adw.ActionRow(title=GLib.markup_escape_text(app_info.get_display_name()),
                                activatable=True)
            if tag:
                row.set_subtitle(tag)
            icon = Gtk.Image.new_from_gicon(app_info.get_icon() or
                                            Gio.ThemedIcon.new("application-x-executable"))
            icon.set_pixel_size(32)
            row.add_prefix(icon)
            row.app_info = app_info
            self.listbox.append(row)

    def _filter(self, row):
        text = self.search.get_text().casefold().strip()
        return not text or text in row.app_info.get_display_name().casefold()

    def _on_row(self, _lb, row):
        app_info = row.app_info
        if self.default_switch.get_active() and self.content_type:
            try:
                app_info.set_as_default_for_type(self.content_type)
            except GLib.Error:
                pass
        self.app.launch_with(app_info, self.files, self.get_root())
        self.close()


# ---------------------------------------------------------------- properties

FILE_LEVELS = [("None", 0), ("Read-only", 4), ("Read and Write", 6)]
DIR_LEVELS = [("None", 0), ("List Files Only", 4), ("Access Files", 5),
              ("Create and Delete Files", 7)]


class PropertiesDialog(Adw.Dialog):
    def __init__(self, app, files):
        super().__init__(content_width=440, content_height=640)
        self.app = app
        self.files = files
        self._cancel = threading.Event()
        self.connect("closed", lambda *_: self._cancel.set())
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        self.page = Adw.PreferencesPage()
        view.set_content(self.page)
        self.set_child(view)
        if len(files) == 1:
            self._build_single(files[0])
        else:
            self._build_multi(files)

    def _row(self, group, title, value, copyable=False):
        row = Adw.ActionRow(title=title, subtitle=GLib.markup_escape_text(value or "—"))
        row.add_css_class("property")
        row.set_subtitle_selectable(True)
        group.add(row)
        return row

    def _header(self, gicon, name, subtitle):
        group = Adw.PreferencesGroup()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, halign=Gtk.Align.CENTER)
        image = Gtk.Image.new_from_gicon(gicon) if gicon else Gtk.Image(icon_name="text-x-generic")
        image.set_pixel_size(96)
        box.append(image)
        title = Gtk.Label(label=name, wrap=True, justify=Gtk.Justification.CENTER,
                          max_width_chars=30)
        title.add_css_class("title-2")
        box.append(title)
        sub = Gtk.Label(label=subtitle)
        sub.add_css_class("dim-label")
        box.append(sub)
        group.add(box)
        self.page.add(group)
        return image

    def _build_single(self, gfile):
        try:
            info = gfile.query_info("standard::*,time::*,unix::*,owner::*,access::*,"
                                    "thumbnail::path,filesystem::*", Gio.FileQueryInfoFlags.NONE, None)
        except GLib.Error as err:
            self.set_title("Properties")
            group = Adw.PreferencesGroup()
            self._row(group, "Error", err.message)
            self.page.add(group)
            return
        name = info.get_display_name()
        self.set_title(name)
        is_dir = info.get_file_type() == Gio.FileType.DIRECTORY
        ctype = info.get_content_type() or ""
        desc = "Folder" if is_dir else (Gio.content_type_get_description(ctype) or "File")
        image = self._header(info.get_icon(), name, desc)
        if is_dir and self.app.settings.tint_folders:
            texture = self.app.folder_icons.texture(gfile, 96, image.get_scale_factor())
            if texture is not None:
                image.set_from_paintable(texture)
        thumb = info.get_attribute_byte_string("thumbnail::path")
        if thumb:
            try:
                from gi.repository import Gdk
                image.set_from_paintable(Gdk.Texture.new_from_filename(thumb))
            except GLib.Error:
                pass

        general = Adw.PreferencesGroup(title="General")
        self.page.add(general)
        self._row(general, "Type", f"{desc} ({ctype})" if ctype else desc)
        self.size_row = self._row(general, "Size", "Calculating…" if is_dir else
                                  f"{GLib.format_size(info.get_size())} "
                                  f"({info.get_size():,} bytes)")
        parent = gfile.get_parent()
        if parent is not None:
            loc = self._row(general, "Parent Folder", pretty_path(parent))
            btn = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER,
                             tooltip_text="Open Parent Folder")
            btn.add_css_class("flat")
            btn.connect("clicked", lambda *_: (self.app.open_location(parent, select=[gfile]),
                                               self.close()))
            loc.add_suffix(btn)
        if info.get_is_symlink():
            self._row(general, "Link Target", info.get_symlink_target())
        for title, attr in (("Modified", "time::modified"), ("Accessed", "time::access"),
                            ("Created", "time::created")):
            if info.has_attribute(attr):
                self._row(general, title, format_full_date(info.get_attribute_uint64(attr)))
        if is_dir:
            self._start_size([gfile])
            try:
                fs = gfile.query_filesystem_info("filesystem::*", None)
                size = fs.get_attribute_uint64("filesystem::size")
                free = fs.get_attribute_uint64("filesystem::free")
                if size:
                    row = self._row(general, "Free Space",
                                    f"{GLib.format_size(free)} free of {GLib.format_size(size)}"
                                    f" ({fs.get_attribute_string('filesystem::type') or '?'})")
                    bar = Gtk.LevelBar(min_value=0, max_value=1, value=(size - free) / size,
                                       valign=Gtk.Align.CENTER, width_request=90)
                    row.add_suffix(bar)
            except GLib.Error:
                pass

        path = gfile.get_path()
        if path and info.has_attribute("unix::mode"):
            self._build_permissions(path, info, is_dir)
        if not is_dir and ctype:
            self._build_open_with(ctype)

    def _build_permissions(self, path, info, is_dir):
        group = Adw.PreferencesGroup(title="Permissions")
        self.page.add(group)
        mode = info.get_attribute_uint32("unix::mode")
        uid = info.get_attribute_uint32("unix::uid")
        gid = info.get_attribute_uint32("unix::gid")
        try:
            owner = pwd.getpwuid(uid).pw_name
        except KeyError:
            owner = str(uid)
        try:
            group_name = grp.getgrgid(gid).gr_name
        except KeyError:
            group_name = str(gid)
        mine = uid == os.getuid()
        levels = DIR_LEVELS if is_dir else FILE_LEVELS
        state = {"mode": mode & 0o7777}

        def level_index(bits):
            if is_dir:
                for i, (_, v) in reversed(list(enumerate(levels))):
                    if bits & v == v and v:
                        return i
                return 0
            bits &= 6
            return {6: 2, 4: 1}.get(bits, 0)

        def apply(shift, value):
            m = state["mode"]
            keep_x = 0 if is_dir else (m >> shift) & 1
            m = (m & ~(7 << shift)) | ((value | keep_x) << shift)
            try:
                os.chmod(path, m)
                state["mode"] = m
            except OSError as exc:
                self.app.error_dialog(self.get_root(), "Could Not Change Permissions", str(exc))

        for title, who, shift in (("Owner", owner, 6), ("Group", group_name, 3),
                                  ("Others", None, 0)):
            row = Adw.ComboRow(title=title, subtitle=who or "",
                               model=Gtk.StringList.new([label for label, _ in levels]))
            row.set_selected(level_index((mode >> shift) & 7))
            row.set_sensitive(mine)
            row.connect("notify::selected",
                        lambda r, _p, s=shift: apply(s, levels[r.get_selected()][1]))
            group.add(row)
        if not is_dir:
            exe = Adw.SwitchRow(title="Executable as Program", active=bool(mode & 0o111))
            exe.set_sensitive(mine)

            def on_exe(row, _p):
                m = state["mode"]
                if row.get_active():
                    m |= (m & 0o444) >> 2
                else:
                    m &= ~0o111
                try:
                    os.chmod(path, m)
                    state["mode"] = m
                except OSError as exc:
                    self.app.error_dialog(self.get_root(), "Could Not Change Permissions", str(exc))

            exe.connect("notify::active", on_exe)
            group.add(exe)

    def _build_open_with(self, ctype):
        apps = Gio.AppInfo.get_all_for_type(ctype)
        if not apps:
            return
        group = Adw.PreferencesGroup(title="Open With")
        self.page.add(group)
        default = Gio.AppInfo.get_default_for_type(ctype, False)
        names = [a.get_display_name() for a in apps]
        row = Adw.ComboRow(title="Default App", model=Gtk.StringList.new(names))
        if default is not None:
            for i, a in enumerate(apps):
                if a.get_id() == default.get_id():
                    row.set_selected(i)
                    break

        def on_selected(r, _p):
            try:
                apps[r.get_selected()].set_as_default_for_type(ctype)
            except GLib.Error:
                pass

        row.connect("notify::selected", on_selected)
        group.add(row)

    def _build_multi(self, files):
        self.set_title(f"{len(files)} Items")
        self._header(Gio.ThemedIcon.new("folder-documents"), f"{len(files)} items", "Selection")
        general = Adw.PreferencesGroup(title="General")
        self.page.add(general)
        self.size_row = self._row(general, "Total Size", "Calculating…")
        parent = files[0].get_parent()
        if parent is not None:
            self._row(general, "Parent Folder", pretty_path(parent))
        self._start_size(files)

    def _start_size(self, files):
        cancel = self._cancel

        def work():
            total = 0
            count = 0
            unreadable = 0
            for gfile in files:
                path = gfile.get_path()
                if path is None:
                    continue
                if not os.path.isdir(path) or os.path.islink(path):
                    try:
                        total += os.lstat(path).st_size
                        count += 1
                    except OSError:
                        unreadable += 1
                    continue
                for root, dirs, names in os.walk(path, onerror=lambda e: None):
                    if cancel.is_set():
                        return
                    count += len(dirs) + len(names)
                    for n in names:
                        try:
                            total += os.lstat(os.path.join(root, n)).st_size
                        except OSError:
                            unreadable += 1
                    if count % 2000 < len(names) + len(dirs):
                        GLib.idle_add(self._set_size, total, count, unreadable, False)
            GLib.idle_add(self._set_size, total, count, unreadable, True)

        threading.Thread(target=work, daemon=True).start()

    def _set_size(self, total, count, unreadable, done):
        if self._cancel.is_set():
            return GLib.SOURCE_REMOVE
        text = f"{GLib.format_size(total)} — {count:,} item{'s' if count != 1 else ''}"
        if unreadable:
            text += f" ({unreadable} unreadable)"
        if not done:
            text += " …"
        self.size_row.set_subtitle(text)
        return GLib.SOURCE_REMOVE


# ---------------------------------------------------------------- batch rename

TOKEN_BUTTONS = [("Original name", "[name]"), ("1, 2, 3", "[n]"), ("01, 02", "[nn]"),
                 ("001, 002", "[nnn]"), ("Date modified", "[date]")]
PREVIEW_ROWS = 300


class BatchRenameDialog(Adw.Dialog):
    """Rename several files at once, by template or by find-and-replace."""

    def __init__(self, items, on_apply):
        super().__init__(title=f"Rename {len(items)} Items", content_width=600, content_height=680)
        self.items = items
        self.on_apply = on_apply
        self._names = [i.name for i in items]
        self._check_id = 0
        self.add_css_class("omafiles-batch-rename")

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar(show_start_title_buttons=False, show_end_title_buttons=False)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        header.pack_start(cancel)
        self.apply_button = Gtk.Button(label="Rename")
        self.apply_button.add_css_class("suggested-action")
        self.apply_button.connect("clicked", lambda *_: self._apply())
        header.pack_end(self.apply_button)
        toolbar.add_top_bar(header)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=6,
                       margin_bottom=12, margin_start=12, margin_end=12)
        toolbar.set_content(body)
        self.set_child(toolbar)

        group = Adw.PreferencesGroup()
        self.mode = Adw.ComboRow(title="Method",
                                 model=Gtk.StringList.new(["Name template", "Find and replace"]))
        group.add(self.mode)
        self.template = Adw.EntryRow(title="New name", text="[name]")
        group.add(self.template)
        self.start = Adw.SpinRow.new_with_range(0, 999999, 1)
        self.start.set_title("Start numbering at")
        self.start.set_value(1)
        group.add(self.start)
        self.find = Adw.EntryRow(title="Find")
        group.add(self.find)
        self.replace = Adw.EntryRow(title="Replace with")
        group.add(self.replace)
        self.match_case = Adw.SwitchRow(title="Match case", active=True)
        group.add(self.match_case)
        body.append(group)

        self.tokens = Gtk.Box(spacing=6, halign=Gtk.Align.START)
        for label, token in TOKEN_BUTTONS:
            button = Gtk.Button(label=label, tooltip_text=f"Insert {token}", focus_on_click=False)
            button.add_css_class("pill-token")
            button.connect("clicked", lambda _b, t=token: self._insert_token(t))
            self.tokens.append(button)
        token_scroll = Gtk.ScrolledWindow(child=self.tokens, vscrollbar_policy=Gtk.PolicyType.NEVER,
                                          hscrollbar_policy=Gtk.PolicyType.EXTERNAL)
        self.token_scroll = token_scroll
        body.append(token_scroll)

        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.listbox.add_css_class("boxed-list")
        self.listbox.set_valign(Gtk.Align.START)
        self._rows = []
        for item in items[:PREVIEW_ROWS]:
            # Two equal halves so the arrows line up down the list.
            row = Gtk.Box(spacing=10, homogeneous=True, margin_top=8, margin_bottom=8,
                          margin_start=12, margin_end=12)
            old = Gtk.Label(label=item.name, xalign=0, ellipsize=2, width_chars=8)
            old.add_css_class("dim-label")
            right = Gtk.Box(spacing=10)
            arrow = Gtk.Image(icon_name="go-next-symbolic")
            arrow.add_css_class("dim-label")
            new = Gtk.Label(xalign=0, ellipsize=2, hexpand=True, width_chars=8)
            right.append(arrow)
            right.append(new)
            row.append(old)
            row.append(right)
            self.listbox.append(row)
            self._rows.append(new)
        if len(items) > PREVIEW_ROWS:
            more = Gtk.Label(label=f"… and {len(items) - PREVIEW_ROWS} more", margin_top=8,
                             margin_bottom=8)
            more.add_css_class("dim-label")
            self.listbox.append(more)
        body.append(Gtk.ScrolledWindow(child=self.listbox, vexpand=True,
                                       hscrollbar_policy=Gtk.PolicyType.NEVER))

        self.status = Gtk.Label(xalign=0, wrap=True)
        self.status.add_css_class("caption")
        body.append(self.status)

        self.mode.connect("notify::selected", lambda *_: self._on_mode())
        for widget in (self.template, self.find, self.replace):
            widget.connect("changed", lambda *_: self._refresh())
            widget.connect("entry-activated", lambda *_: self._apply())
        self.start.connect("notify::value", lambda *_: self._refresh())
        self.match_case.connect("notify::active", lambda *_: self._refresh())
        self._on_mode()
        GLib.timeout_add(80, self._focus_first)

    def _focus_first(self):
        entry = self.template if self.mode.get_selected() == 0 else self.find
        entry.grab_focus()
        if entry is self.template:
            entry.set_position(-1)
        return GLib.SOURCE_REMOVE

    def _on_mode(self):
        template = self.mode.get_selected() == 0
        self.template.set_visible(template)
        self.start.set_visible(template)
        self.token_scroll.set_visible(template)
        self.find.set_visible(not template)
        self.replace.set_visible(not template)
        self.match_case.set_visible(not template)
        self._refresh()

    def _insert_token(self, token):
        entry = self.template
        pos = entry.get_position()
        text = entry.get_text()
        entry.set_text(text[:pos] + token + text[pos:])
        entry.grab_focus()
        entry.set_position(pos + len(token))

    # ---------------------------------------------------------- name computation
    def _compute(self):
        names = []
        if self.mode.get_selected() == 0:
            template = self.template.get_text()
            start = int(self.start.get_value())
            for index, item in enumerate(self.items):
                stem, ext = (item.name, "") if item.is_dir else split_ext(item.name)

                def token(match, stem=stem, index=index, item=item):
                    name = match.group(1).lower()
                    if name == "name":
                        return stem
                    if set(name) == {"n"}:
                        return str(start + index).zfill(len(name))
                    if name == "date":
                        return (datetime.datetime.fromtimestamp(item.mtime).strftime("%Y-%m-%d")
                                if item.mtime else "")
                    return match.group(0)

                names.append(re.sub(r"\[([A-Za-z]+)\]", token, template) + ext)
        else:
            find, replace = self.find.get_text(), self.replace.get_text()
            for item in self.items:
                if not find:
                    names.append(item.name)
                elif self.match_case.get_active():
                    names.append(item.name.replace(find, replace))
                else:
                    names.append(re.sub(re.escape(find), lambda _m: replace, item.name,
                                        flags=re.IGNORECASE))
        return names

    def _refresh(self):
        names = self._compute()
        self._names = names
        parents = [(i.file.get_parent().get_uri() if i.file.get_parent() else "") for i in self.items]
        targets = {}
        for index, name in enumerate(names):
            targets.setdefault((parents[index], name), []).append(index)
        sources = {(parents[i], item.name) for i, item in enumerate(self.items)}

        bad = {}
        for index, (item, name) in enumerate(zip(self.items, names)):
            stem = name if item.is_dir else split_ext(name)[0]
            if not name.strip() or not stem.strip() or name in (".", ".."):
                bad[index] = "empty name"
            elif "/" in name:
                bad[index] = "names can’t contain “/”"
            elif len(name.encode()) > 255:
                bad[index] = "name too long"
            elif len(targets[(parents[index], name)]) > 1:
                bad[index] = "duplicate"
        changed = [i for i, (item, name) in enumerate(zip(self.items, names)) if item.name != name]
        self._bad, self._changed = bad, changed
        self._taken = set()
        self._update_rows()

        # Check for collisions with files outside the selection (debounced: it stats files).
        if self._check_id:
            GLib.source_remove(self._check_id)
            self._check_id = 0
        if changed and not bad:
            self._check_id = GLib.timeout_add(150, self._check_existing, sources, parents)

    def _check_existing(self, sources, parents):
        self._check_id = 0
        taken = set()
        for index in self._changed:
            name = self._names[index]
            if (parents[index], name) in sources:
                continue  # that name is being freed by this same rename
            parent = self.items[index].file.get_parent()
            if parent is not None and parent.get_child(name).query_exists(None):
                taken.add(index)
        self._taken = taken
        self._update_rows()
        return GLib.SOURCE_REMOVE

    def _update_rows(self):
        bad, taken = self._bad, self._taken
        for index, label in enumerate(self._rows):
            label.set_text(self._names[index])
            problem = index in bad or index in taken
            if problem:
                label.add_css_class("error")
            else:
                label.remove_css_class("error")
            label.set_tooltip_text(bad.get(index) or ("already exists" if index in taken else None))
        self.status.remove_css_class("error")
        ok = False
        if bad:
            kinds = sorted(set(bad.values()))
            if kinds == ["duplicate"]:
                text = (f"{len(bad)} files would get the same name. "
                        "Add a number like [n] or [nn] to tell them apart.")
            else:
                text = f"{len(bad)} names aren’t valid ({', '.join(kinds)})."
            self.status.add_css_class("error")
        elif taken:
            text = (f"{len(taken)} name{'s' if len(taken) != 1 else ''} already "
                    f"exist{'' if len(taken) != 1 else 's'} in the folder.")
            self.status.add_css_class("error")
        elif not self._changed:
            text = "Nothing changes yet."
        else:
            n = len(self._changed)
            text = f"{n} of {len(self.items)} item{'s' if len(self.items) != 1 else ''} will be renamed."
            ok = True
        self.status.set_text(text)
        self.apply_button.set_sensitive(ok)

    def _apply(self):
        if not self.apply_button.get_sensitive():
            return
        if self._check_id:  # run the pending existence check now
            GLib.source_remove(self._check_id)
            self._check_id = 0
            parents = [(i.file.get_parent().get_uri() if i.file.get_parent() else "")
                       for i in self.items]
            sources = {(parents[i], item.name) for i, item in enumerate(self.items)}
            self._check_existing(sources, parents)
            if not self.apply_button.get_sensitive():
                return
        pairs = [(self.items[i].file, self._names[i]) for i in self._changed]
        self.close()
        self.on_apply(pairs)
